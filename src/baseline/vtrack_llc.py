"""Functional LLC counter-storage model inspired by VTrack, HOST 2026, §V.

Metadata transactions only; no physical disturbance, protection or timing
guarantee. Cache data uses deterministic write-allocate LRU as an explicit
modeling choice. Backing-store membership is abstract/oracle metadata; its
lookup, VCT protection, and DRAM transaction scheduling are not implemented.
"""
from __future__ import annotations
from collections import Counter
from dataclasses import dataclass, field
import random

def power2(x: int) -> bool:
    return type(x) is int and x>0 and x&(x-1)==0

@dataclass(frozen=True)
class LLCConfig:
    victim_ids: int=1<<23
    sets: int=1<<14
    ways: int=16
    line_bytes: int=64
    counter_bits: int=7
    seed: int=1735
    def __post_init__(self):
        if not power2(self.victim_ids) or not power2(self.sets) or self.victim_ids//self.sets<8:
            raise ValueError("Expected power-of-two geometry and at least eight victim IDs per set")
        if self.ways<9 or not power2(self.line_bytes) or not 1<=self.counter_bits<=64:
            raise ValueError("Unsupported cache geometry or counter width")
        if self.tag_bits+self.counter_bits>self.line_bits:
            raise ValueError("A tagged counter must fit within a cache line")
    @property
    def rows_per_set(self): return self.victim_ids//self.sets
    @property
    def tag_bits(self): return self.rows_per_set.bit_length()-1
    @property
    def line_bits(self): return 8*self.line_bytes
    @property
    def s1_capacity(self): return self.line_bits//(self.tag_bits+self.counter_bits)
    @property
    def s2_capacity_per_way(self): return self.line_bits//(self.tag_bits-1+self.counter_bits)
    @property
    def direct(self): return (self.rows_per_set//8)*self.counter_bits<=self.line_bits
    @property
    def mm_capacity_per_way(self): return self.s1_capacity

@dataclass
class DataLine:
    tag: int
    dirty: bool
    used: int

@dataclass
class SetState:
    reserved: int=0
    # each local victim tag maps to (reserved way, value); nonzero only.
    counters: dict[int,tuple[int,int]]=field(default_factory=dict)
    data: dict[int,DataLine]=field(default_factory=dict)
    # backing values are represented separately, not counted as LLC capacity.
    backing: dict[int,int]=field(default_factory=dict)

class VTrackLLC:
    def __init__(self,cfg: LLCConfig=LLCConfig()):
        self.cfg=cfg
        self.sets: dict[int,SetState]={}
        self.stats=Counter()
        self.clock=0
        self.rng=random.Random(cfg.seed)
    def split(self,victim_id: int):
        if type(victim_id) is not int or not 0<=victim_id<self.cfg.victim_ids:
            raise ValueError("Victim ID out of configured geometry")
        return divmod(victim_id,self.cfg.rows_per_set)
    def _get(self,index):
        return self.sets.setdefault(index,SetState())
    def _count(self,s:SetState,way:int):
        return sum(w==way for w,_ in s.counters.values())
    def _way(self,s:SetState,tag:int):
        # In tagged states use the paper's mapping. In S3-MM, search
        # tagged ways and use the first free slot (packing choice).
        if s.reserved==1: return 0
        if s.reserved==2: return tag&1
        if s.reserved==8 and self.cfg.direct:
            return tag>>(self.cfg.tag_bits-3)
        if s.reserved==8:
            return next((w for w in range(8) if self._count(s,w)<self.cfg.mm_capacity_per_way),None)
        return None
    def _fits(self,s:SetState,w:int|None):
        if w is None: return False
        if s.reserved==1: return self._count(s,w)<self.cfg.s1_capacity
        if s.reserved==2: return self._count(s,w)<self.cfg.s2_capacity_per_way
        if s.reserved==8 and self.cfg.direct: return self._count(s,w)<self.cfg.rows_per_set//8
        if s.reserved==8: return self._count(s,w)<self.cfg.mm_capacity_per_way
        return False
    def _reserve(self,s:SetState,n:int):
        old=s.reserved
        if (old,n) not in ((0,1),(1,2),(2,8)):
            raise RuntimeError("Invalid reservation transition")
        for w in range(old,n):
            line=s.data.pop(w,None)
            if line is not None:
                self.stats["reservation_data_evictions"]+=1
                self.stats["reservation_dirty_writebacks"]+=int(line.dirty)
        existing=sorted(s.counters.items())
        s.counters.clear()
        s.reserved=n
        self.stats[f"transition_{old}_to_{n}"]+=1
        self.stats["ways_newly_reserved"]+=n-old
        self.stats["counter_entries_remapped"]+=len(existing)
        for tag,(previous,value) in existing:
            w=self._way(s,tag)
            if not self._fits(s,w): raise RuntimeError("Remap exceeds capacity")
            s.counters[tag]=(w,value)
            self.stats["counter_entries_moved"]+=int(w!=previous)
    def _make_room(self,s:SetState,tag:int):
        if s.reserved==0: self._reserve(s,1)
        while True:
            w=self._way(s,tag)
            if self._fits(s,w): return w
            if s.reserved<8:
                self._reserve(s,2 if s.reserved==1 else 8)
                continue
            if self.cfg.direct:
                raise RuntimeError("Direct-mapped allocation unexpectedly full")
            # Random replacement, deterministic seed; this is metadata storage,
            # not a generated DRAM access pattern.
            victim=self.rng.choice(sorted(s.counters))
            w,value=s.counters.pop(victim)
            if victim in s.backing: raise RuntimeError("Duplicate counter ownership")
            s.backing[victim]=value
            self.stats["vct_counter_evictions"]+=1
            self.stats["vct_writebacks"]+=1
            return w
    def add(self,victim_id:int,amount:int=1)->int:
        index,tag=self.split(victim_id)
        if type(amount) is not int or amount<=0: raise ValueError("Increment must be positive integer")
        s=self._get(index)
        old=self.peek(victim_id) # functional lookup, not an implemented hardware oracle
        value=old+amount
        if value>=(1<<self.cfg.counter_bits):
            raise OverflowError("Counter width exceeded; no silent wrap or saturation")
        self.stats["counter_updates"]+=1
        if tag in s.counters:
            w,_=s.counters[tag]; self.stats["counter_hits"]+=1
        else:
            self.stats["counter_misses"]+=1
            w=self._make_room(s,tag)
            if tag in s.backing:
                saved=s.backing.pop(tag)
                if saved!=old: raise RuntimeError("Backing ownership inconsistency")
                self.stats["vct_reads"]+=1
                self.stats["counter_refills"]+=1
            else:
                self.stats["cold_counter_allocations"]+=1
        s.counters[tag]=(w,value)
        self.stats["logical_counter_rmw"]+=1
        return value
    def clear(self,victim_id:int):
        index,tag=self.split(victim_id)
        s=self.sets.get(index)
        self.stats["counter_clear_requests"]+=1
        if s is None: return
        if tag in s.counters:
            s.counters.pop(tag)
            self.stats["counter_clears"]+=1
            self.stats["logical_counter_rmw"]+=1
        elif tag in s.backing:
            s.backing.pop(tag)
            # Conservative logical write of zero; address scheduling and
            # membership lookup remain abstract.
            self.stats["counter_clears"]+=1
            self.stats["vct_clear_writes"]+=1
    def peek(self,victim_id:int)->int:
        """Functional inspection; does not represent a timed hardware access."""
        index,tag=self.split(victim_id)
        s=self.sets.get(index)
        if s is None: return 0
        if tag in s.counters: return s.counters[tag][1]
        return s.backing.get(tag,0)
    def data_access(self,byte_address:int,write:bool=False)->bool:
        if type(byte_address) is not int or byte_address<0 or type(write) is not bool:
            raise ValueError("Invalid data request")
        line=byte_address//self.cfg.line_bytes
        tag,index=divmod(line,self.cfg.sets)
        s=self._get(index); self.clock+=1
        self.stats["data_accesses"]+=1
        for d in s.data.values():
            if d.tag==tag:
                d.used=self.clock; d.dirty|=write
                self.stats["data_hits"]+=1
                return True
        self.stats["data_misses"]+=1
        self.stats["data_line_fills"]+=1
        w=next((w for w in range(s.reserved,self.cfg.ways) if w not in s.data),None)
        if w is None:
            w=min(s.data,key=lambda k:(s.data[k].used,k))
            self.stats["data_replacement_evictions"]+=1
            self.stats["data_replacement_writebacks"]+=int(s.data[w].dirty)
        s.data[w]=DataLine(tag,write,self.clock)
        return False
    def epoch_reset(self):
        """Logical epoch invalidation, not a physical VCT zeroing mechanism."""
        for s in self.sets.values():
            s.reserved=0
            s.counters.clear()
            s.backing.clear()
        self.stats["epoch_resets"]+=1
    def verify(self):
        for s in self.sets.values():
            assert s.reserved in (0,1,2,8)
            assert all(s.reserved<=w<self.cfg.ways for w in s.data)
            assert len({d.tag for d in s.data.values()})==len(s.data)
            assert not set(s.counters)&set(s.backing)
            assert not self.cfg.direct or not s.backing
            assert all(0<=t<self.cfg.rows_per_set and 0<v<(1<<self.cfg.counter_bits)
                       for t,v in s.backing.items())
            for t,(w,v) in s.counters.items():
                assert 0<=t<self.cfg.rows_per_set and 0<=w<s.reserved and 0<v<(1<<self.cfg.counter_bits)
                if s.reserved in (1,2) or self.cfg.direct: assert w==self._way(s,t)
            for w in range(s.reserved):
                cap=(self.cfg.s1_capacity if s.reserved==1 else self.cfg.s2_capacity_per_way
                     if s.reserved==2 else self.cfg.rows_per_set//8 if self.cfg.direct
                     else self.cfg.mm_capacity_per_way)
                assert self._count(s,w)<=cap
        assert self.stats["data_accesses"]==self.stats["data_hits"]+self.stats["data_misses"]
        assert self.stats["counter_updates"]==self.stats["counter_hits"]+self.stats["counter_misses"]
        assert self.stats["counter_misses"]==self.stats["cold_counter_allocations"]+self.stats["counter_refills"]
    def snapshot(self):
        self.verify()
        states=Counter(s.reserved for s in self.sets.values())
        states[0]+=self.cfg.sets-len(self.sets)
        return {
            "mode":"direct" if self.cfg.direct else "VTrack-MM functional proxy",
            "sets_by_reserved_ways":{str(k):states[k] for k in (0,1,2,8)},
            "reserved_ways":sum(s.reserved for s in self.sets.values()),
            "reserved_capacity_bytes":sum(s.reserved for s in self.sets.values())*self.cfg.line_bytes,
            "resident_nonzero_counters":sum(len(s.counters) for s in self.sets.values()),
            "backed_nonzero_counters":sum(len(s.backing) for s in self.sets.values()),
            "statistics":dict(sorted(self.stats.items())),
            "cycle_accurate":False,"physical_safety_certified":False,
        }
