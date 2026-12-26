#pragma once
// Functional counter-store only. No CPU cache filtering, VCT physical
// placement, metadata timing, or physical mitigation claim.
#include <algorithm>
#include <array>
#include <cstdint>
#include <map>
#include <random>
#include <stdexcept>
#include <utility>

namespace rpvt_llc {
using U=std::uint64_t;
inline bool pow2(U x) { return x && !(x&(x-1)); }
inline int bits(U x) { int n=0; while(x) {++n; x>>=1;} return n; }
struct Stats {
  U updates=0,hits=0,misses=0,cold=0,refill=0,writeback=0,clear_write=0;
  U clear_requests=0,clears=0,rmw=0,transition01=0,transition12=0,transition28=0;
  U remapped=0,moved=0,reserved=0,peak_reserved=0,resident=0,backed=0,epochs=0;
  U transfer_bytes=0;
};
class Store {
  struct Entry { int way; U value; };
  struct Set { int reserved=0; std::map<U,Entry> entries; std::map<U,U> backing; };
  std::map<U,Set> sets_;
  std::mt19937_64 rng_{1735};
  U ids_=0,sets_count_=0,per_set_=0;
  unsigned count_bits_=0,tag_bits_=0;
  U line_bits_=512,cap1_=0,cap2_=0,max_=0;
  bool direct_=false;
  std::pair<U,U> split(U id) const {
    if (!per_set_ || id>=ids_) throw std::runtime_error("Native LLC ID out of range");
    return {id/per_set_,id%per_set_};
  }
  static U count(const Set& s,int w) {
    return std::count_if(s.entries.begin(),s.entries.end(),[&](const auto& x){return x.second.way==w;});
  }
  int way(const Set& s,U tag) const {
    if (s.reserved==1) return 0;
    if (s.reserved==2) return static_cast<int>(tag&1);
    if (s.reserved==8 && direct_) return static_cast<int>(tag>>(tag_bits_-3));
    if (s.reserved==8)
      for (int w=0;w<8;++w) if (count(s,w)<cap1_) return w;
    return -1;
  }
  U capacity(int reserved) const {
    if (reserved==1) return cap1_;
    if (reserved==2) return cap2_;
    if (reserved==8) return direct_?per_set_/8:cap1_;
    return 0;
  }
  bool fits(const Set& s,int w) const { return w>=0 && count(s,w)<capacity(s.reserved); }
  void reserve(Set& s,int n) {
    int prior=s.reserved;
    if (prior==0 && n==1) ++stats.transition01;
    else if (prior==1 && n==2) ++stats.transition12;
    else if (prior==2 && n==8) ++stats.transition28;
    else throw std::runtime_error("Invalid native LLC transition");
    auto old=std::move(s.entries); s.entries.clear(); s.reserved=n;
    stats.reserved+=n-prior; stats.peak_reserved=std::max(stats.peak_reserved,stats.reserved);
    stats.remapped+=old.size();
    for (const auto& [tag,e]:old) {
      int w=way(s,tag);
      if (!fits(s,w)) throw std::runtime_error("Native LLC remap too large");
      s.entries[tag]={w,e.value}; stats.moved+=(w!=e.way);
    }
  }
  int room(Set& s,U tag) {
    if (!s.reserved) reserve(s,1);
    for (;;) {
      int w=way(s,tag);
      if (fits(s,w)) return w;
      if (s.reserved<8) { reserve(s,s.reserved==1?2:8); continue; }
      if (direct_ || s.entries.empty()) throw std::runtime_error("Unexpected LLC allocation");
      std::uniform_int_distribution<size_t> choose(0,s.entries.size()-1);
      auto it=s.entries.begin(); std::advance(it,choose(rng_));
      w=it->second.way;
      if (!s.backing.emplace(it->first,it->second.value).second)
        throw std::runtime_error("Duplicate native VCT ownership");
      s.entries.erase(it); --stats.resident; ++stats.backed;
      ++stats.writeback; stats.transfer_bytes+=64;
      return w;
    }
  }
 public:
  Stats stats;
  void configure(U ids,U sets,unsigned cb) {
    if (ids_ || !pow2(ids) || !pow2(sets) || ids/sets<8 || !cb || cb>63)
      throw std::runtime_error("Invalid native LLC configuration");
    ids_=ids; sets_count_=sets; per_set_=ids/sets;
    tag_bits_=bits(per_set_-1); count_bits_=cb;
    if (tag_bits_+cb>line_bits_) throw std::runtime_error("Counter entry too large");
    cap1_=line_bits_/(tag_bits_+cb); cap2_=line_bits_/(tag_bits_-1+cb);
    direct_=(per_set_/8)<=line_bits_/cb;
    max_=(U(1)<<cb)-1;
  }
  U ids() const { return ids_; }
  U sets_count() const { return sets_count_; }
  U rows_per_set() const { return per_set_; }
  U tag_bits() const { return tag_bits_; }
  U counter_bits() const { return count_bits_; }
  U direct() const { return direct_; }
  U get(U id) const {
    auto [index,tag]=split(id);
    auto is=sets_.find(index); if (is==sets_.end()) return 0;
    const auto& s=is->second;
    auto i=s.entries.find(tag); if (i!=s.entries.end()) return i->second.value;
    auto b=s.backing.find(tag); return b==s.backing.end()?0:b->second;
  }
  U increment(U id,U delta=1) {
    auto [index,tag]=split(id);
    U old=get(id);
    if (!delta || delta>max_-old) throw std::overflow_error("Native LLC counter overflow");
    auto& s=sets_[index];
    auto it=s.entries.find(tag);
    ++stats.updates; ++stats.rmw;
    if (it!=s.entries.end()) {
      ++stats.hits; it->second.value=old+delta;
    } else {
      ++stats.misses; int w=room(s,tag);
      auto b=s.backing.find(tag);
      if (b!=s.backing.end()) {
        if (b->second!=old) throw std::runtime_error("Native VCT refill mismatch");
        s.backing.erase(b); --stats.backed; ++stats.refill; stats.transfer_bytes+=64;
      } else ++stats.cold;
      s.entries.emplace(tag,Entry{w,old+delta}); ++stats.resident;
    }
    return old+delta;
  }
  bool erase(U id) {
    auto [index,tag]=split(id); ++stats.clear_requests;
    auto it=sets_.find(index); if (it==sets_.end()) return false;
    auto& s=it->second;
    if (s.entries.erase(tag)) { --stats.resident; ++stats.clears; ++stats.rmw; return true; }
    if (s.backing.erase(tag)) {
      --stats.backed; ++stats.clears; ++stats.clear_write; stats.transfer_bytes+=64; return true;
    }
    return false;
  }
  void reset() {
    sets_.clear(); stats.reserved=stats.resident=stats.backed=0; ++stats.epochs;
  }
  void verify() const {
    U resident=0,backed=0,reserved=0;
    for (const auto& [index,s]:sets_) {
      if(index>=sets_count_) throw std::runtime_error("Invalid set index");
      reserved+=s.reserved; resident+=s.entries.size(); backed+=s.backing.size();
      for(const auto& [t,e]:s.entries) {
        if(t>=per_set_ || e.way<0 || e.way>=s.reserved || !e.value || e.value>max_
            || s.backing.count(t)) throw std::runtime_error("Invalid native LLC entry");
        if((s.reserved<8 || direct_) && e.way!=way(s,t)) throw std::runtime_error("Invalid way mapping");
      }
      for(const auto& [t,v]:s.backing)
        if(direct_ || t>=per_set_ || !v || v>max_) throw std::runtime_error("Invalid native VCT entry");
      for(int w=0;w<s.reserved;++w)
        if(count(s,w)>capacity(s.reserved)) throw std::runtime_error("Native LLC capacity violated");
    }
    if (resident!=stats.resident || backed!=stats.backed || reserved!=stats.reserved ||
        stats.updates!=stats.hits+stats.misses || stats.misses!=stats.cold+stats.refill ||
        stats.transfer_bytes!=64*(stats.refill+stats.writeback+stats.clear_write))
      throw std::runtime_error("Native LLC accounting mismatch");
  }
};
}
