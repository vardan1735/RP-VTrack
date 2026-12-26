"""Functional VCT transaction accounting + independent metadata SRAM ledger.

No physical address mapping, timing, or empirically calibrated protection.
VCT requests use table-relative byte offsets, not host/DRAM physical addresses.
The parent LLC's abstract nonresident dictionary is mirrored by the table.
This is NOT a hardware membership directory or epoch-zeroing implementation.
"""
from __future__ import annotations
from collections import Counter,deque
from dataclasses import dataclass,asdict
from .vtrack_llc import LLCConfig,VTrackLLC,power2

@dataclass(frozen=True)
class VCTGeometry:
    victim_ids:int
    counter_bits:int
    row_bytes:int=8192
    line_bytes:int=64
    sram_counter_bits:int=16
    def __post_init__(self):
        if not power2(self.victim_ids) or not 1<=self.counter_bits<=64:
            raise ValueError("Invalid table geometry")
        if not power2(self.row_bytes) or not power2(self.line_bytes) or self.row_bytes<self.line_bytes:
            raise ValueError("Invalid row or line size")
        if self.line_bytes%self.entry_bytes or not 1<=self.sram_counter_bits<=64:
            raise ValueError("Unsupported entry size or SRAM width")
    @property
    def entry_bytes(self):
        # byte-aligned, power-of-two padded entries (explicit layout choice)
        return 1<<(((self.counter_bits+7)//8)-1).bit_length()
    @property
    def table_bytes(self): return self.victim_ids*self.entry_bytes
    @property
    def metadata_rows(self): return (self.table_bytes+self.row_bytes-1)//self.row_bytes
    @property
    def sram_bits(self): return self.metadata_rows*self.sram_counter_bits
    def locate(self,victim_id):
        if type(victim_id) is not int or not 0<=victim_id<self.victim_ids:
            raise ValueError("Invalid VCT index")
        offset=victim_id*self.entry_bytes
        return offset,offset//self.line_bytes*self.line_bytes,offset//self.row_bytes
    def snapshot(self):
        return {**asdict(self),"entry_bytes":self.entry_bytes,"table_bytes":self.table_bytes,
                "metadata_rows":self.metadata_rows,"sram_counter_payload_bits":self.sram_bits,
                "sram_counter_payload_bytes":self.sram_bits/8}

@dataclass(frozen=True)
class VCTEvent:
    sequence:int
    operation:str
    epoch:int
    victim_id:int
    entry_offset:int
    line_offset:int
    logical_metadata_row:int
    payload_bytes:int
    transfer_bytes:int

class MetadataSRAM:
    """Dedicated, nonrecursive ledger for explicitly supplied metadata events.

    'updates' consume already-resolved abstract row update events. They do not
    infer adjacency or derive exposures from VCT line accesses. A request
    threshold is a diagnostic only; request completion is explicitly injected.
    Pending flags/queue and control logic are excluded from payload bit count.
    """
    def __init__(self,geometry:VCTGeometry,fixture_trigger:int|None=None):
        self.geometry=geometry
        self.values=[0]*geometry.metadata_rows
        self.stats=Counter()
        self.pending=set()
        self.queue=deque()
        self.inflight=set()
        if fixture_trigger is not None and (type(fixture_trigger) is not int or
             not 1<=fixture_trigger<(1<<geometry.sram_counter_bits)):
            raise ValueError("Invalid fixture trigger")
        self.fixture_trigger=fixture_trigger
    def _row(self,row):
        if type(row) is not int or not 0<=row<len(self.values):
            raise ValueError("Invalid logical metadata row")
        return row
    def increment(self,row,amount=1):
        row=self._row(row)
        if type(amount) is not int or amount<=0: raise ValueError("Invalid metadata increment")
        n=self.values[row]+amount
        if n>=(1<<self.geometry.sram_counter_bits): raise OverflowError("SRAM counter overflow")
        self.values[row]=n; self.stats["updates"]+=1
        if self.fixture_trigger is not None and n>=self.fixture_trigger:
            if row not in self.pending:
                self.pending.add(row); self.queue.append(row); self.stats["requested"]+=1
            else: self.stats["deduplicated"]+=1
        return n
    def restore(self,row):
        row=self._row(row); self.values[row]=0; self.stats["restores"]+=1
    def dispatch(self):
        if not self.queue: return None
        row=self.queue.popleft(); self.inflight.add(row); self.stats["dispatched"]+=1
        return row
    def complete(self,row):
        row=self._row(row)
        if row not in self.inflight: raise RuntimeError("No dispatched SRAM fixture action")
        self.inflight.remove(row); self.pending.remove(row)
        self.restore(row); self.stats["completed"]+=1
    def epoch_reset(self):
        self.values[:]=[0]*len(self.values); self.stats["epoch_resets"]+=1
        # Do not silently discard previously requested work.
    def snapshot(self):
        assert self.pending==set(self.queue)|self.inflight
        assert not set(self.queue)&self.inflight and len(self.queue)==len(set(self.queue))
        assert self.stats["requested"]==self.stats["completed"]+len(self.pending)
        assert self.stats["dispatched"]==self.stats["completed"]+len(self.inflight)
        return {"payload_bits":self.geometry.sram_bits,
                "nonzero_counters":sum(v!=0 for v in self.values),
                "pending":len(self.pending),"inflight":len(self.inflight),
                "statistics":dict(sorted(self.stats.items())),
                "fixture_trigger":self.fixture_trigger,"physical_safety_certified":False}

class VCT:
    """Nonresident ownership and line-transaction record; abstract synchronous service.

    A writeback creates a nonresident value, a refill reads and transfers
    ownership back to LLC, a clear writes zero and invalidates ownership.
    Stale old DRAM contents are not equated with authoritative counters;
    locating present entries and epoch invalidation still need hardware design.
    Each entry write is modeled as one masked line transfer (no bus RMW).
    """
    def __init__(self,geometry:VCTGeometry):
        self.geometry=geometry
        self.values={}
        self.events=[]
        self.epoch=0
        self.stats=Counter()
        self.sram=MetadataSRAM(geometry)
    def _record(self,op,victim_id):
        offset,line,row=self.geometry.locate(victim_id)
        e=VCTEvent(len(self.events)+1,op,self.epoch,victim_id,offset,line,row,
                   self.geometry.entry_bytes,self.geometry.line_bytes)
        self.events.append(e)
        self.stats[op]+=1
        self.stats["line_transfer_bytes"]+=e.transfer_bytes
        self.stats["payload_bytes"]+=e.payload_bytes
    def writeback(self,victim_id,value):
        self.geometry.locate(victim_id)
        if victim_id in self.values or type(value) is not int or not 0<value<(1<<self.geometry.counter_bits):
            raise RuntimeError("Invalid VCT writeback ownership or value")
        self.values[victim_id]=value; self._record("writeback",victim_id)
    def refill(self,victim_id):
        self.geometry.locate(victim_id)
        if victim_id not in self.values: raise RuntimeError("Refill of non-authoritative VCT entry")
        v=self.values.pop(victim_id); self._record("refill",victim_id)
        return v
    def clear(self,victim_id):
        self.geometry.locate(victim_id)
        if victim_id not in self.values: raise RuntimeError("Clear of non-authoritative VCT entry")
        self.values.pop(victim_id); self._record("clear",victim_id)
    def epoch_reset(self):
        self.values.clear(); self.epoch+=1; self.stats["epoch_resets"]+=1
        self.sram.epoch_reset()
        # No full-table transfer is fabricated; the physical reset cost is unresolved.
    def snapshot(self):
        assert len(self.events)==sum(self.stats[k] for k in ("writeback","refill","clear"))
        assert self.stats["line_transfer_bytes"]==len(self.events)*self.geometry.line_bytes
        assert self.stats["payload_bytes"]==len(self.events)*self.geometry.entry_bytes
        return {"geometry":self.geometry.snapshot(),"epoch":self.epoch,
                "nonresident_values":len(self.values),"events":len(self.events),
                "statistics":dict(sorted(self.stats.items())),
                "metadata_sram":self.sram.snapshot(),
                "physical_reset_implemented":False,"timed_dram_service":False,
                "physical_safety_certified":False}

class VTrackVCT(VTrackLLC):
    """Adapter preserving the verified LLC implementation without editing it.

    Emits VCT operations after applying the parent's functional transaction.
    The observed differences are checked against parent counters. This is
    suitable for transaction-level accounting, not causal DRAM scheduling.
    """
    def __init__(self,cfg=LLCConfig(),row_bytes=8192):
        super().__init__(cfg)
        self.vct=VCT(VCTGeometry(cfg.victim_ids,cfg.counter_bits,row_bytes,cfg.line_bytes))
    def _before(self,index):
        s=self.sets.get(index)
        return dict(s.backing) if s else {}
    def add(self,victim_id,amount=1):
        index,tag=self.split(victim_id)
        before=self._before(index)
        result=super().add(victim_id,amount)
        after=self._before(index)
        # Parent allocates/evicts first, then consumes a backed value.
        added=sorted(set(after)-set(before)); removed=sorted(set(before)-set(after))
        if len(added)>1 or len(removed)>1 or (removed and removed!=[tag]):
            raise RuntimeError("Unexpected parent backing transaction")
        base=index*self.cfg.rows_per_set
        for t in added: self.vct.writeback(base+t,after[t])
        for t in removed:
            if self.vct.refill(base+t)!=before[t]: raise RuntimeError("VCT refill value mismatch")
        if any(before[t]!=after[t] for t in set(before)&set(after)):
            raise RuntimeError("Unexpected retained VCT value update")
        return result
    def clear(self,victim_id):
        index,tag=self.split(victim_id)
        before=self._before(index)
        super().clear(victim_id)
        if tag in before:
            self.vct.clear(victim_id)
    def epoch_reset(self):
        super().epoch_reset()
        self.vct.epoch_reset()
    def verify(self):
        super().verify()
        expected={index*self.cfg.rows_per_set+t:v for index,s in self.sets.items() for t,v in s.backing.items()}
        assert self.vct.values==expected
        for lk,vk in (("vct_writebacks","writeback"),("vct_reads","refill"),("vct_clear_writes","clear")):
            assert self.stats[lk]==self.vct.stats[vk]
        self.vct.snapshot()
    def snapshot(self):
        d=super().snapshot(); d["vct"]=self.vct.snapshot()
        d["physical_safety_certified"]=False
        return d
