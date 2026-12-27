#pragma once
#include <array>
#include <cstdint>
#include <map>
#include <stdexcept>
#include <vector>
namespace rpvt_data {
using U=std::uint64_t;
struct Stats { U hits=0,misses=0,replacements=0,reserved_evictions=0,
  replacement_dirty=0,reserved_dirty=0,flush_dirty=0,dirty_episodes=0; };
class Cache {
  struct Line { U addr=0,age=0; bool valid=false,dirty=false; };
  struct Set { std::array<Line,16> ways{}; int reserved=0; };
  std::map<U,Set> sets_;
  U age_=0;
  static U index(U addr) { return (addr/64)%16384; }
  void evict(Line& line,U& count,U& dirty,std::vector<U>& writes) {
    if(!line.valid) return;
    ++count;
    if(line.dirty){++dirty;writes.push_back(line.addr);}
    line={};
  }
  void mark(Line& l,bool write) {
    l.age=++age_;
    if(write&&!l.dirty){l.dirty=true;++stats.dirty_episodes;}
  }
 public:
  Stats stats;
  template<class Query> void sync(Query query,std::vector<U>& writes) {
    for(auto& [i,s]:sets_) {
      int n=query(i);
      if(n!=0&&n!=1&&n!=2&&n!=8) throw std::runtime_error("Invalid reservation");
      for(int w=0;w<n;++w) evict(s.ways[w],stats.reserved_evictions,stats.reserved_dirty,writes);
      s.reserved=n;
    }
  }
  bool access(U addr,bool write) {
    auto it=sets_.find(index(addr));
    if(it!=sets_.end()) for(auto& l:it->second.ways)
      if(l.valid&&l.addr==addr){++stats.hits;mark(l,write);return true;}
    ++stats.misses;return false;
  }
  void fill(U addr,bool write,int reserved,std::vector<U>& writes) {
    if(reserved!=0&&reserved!=1&&reserved!=2&&reserved!=8) throw std::runtime_error("Invalid fill reservation");
    auto& s=sets_[index(addr)];
    for(int w=0;w<reserved;++w) evict(s.ways[w],stats.reserved_evictions,stats.reserved_dirty,writes);
    s.reserved=reserved;
    int choice=-1;
    for(int w=reserved;w<16;++w) {
      if(s.ways[w].valid&&s.ways[w].addr==addr) throw std::runtime_error("Duplicate fill");
      if(!s.ways[w].valid) {if(choice<0||s.ways[choice].valid) choice=w;}
      else if(choice<0||(s.ways[choice].valid&&s.ways[w].age<s.ways[choice].age)) choice=w;
    }
    auto& l=s.ways[choice];evict(l,stats.replacements,stats.replacement_dirty,writes);
    l={addr,0,true,false};mark(l,write);
  }
  static U set_index(U addr){return index(addr);}
  void flush(std::vector<U>& writes){
    for(auto& [i,s]:sets_) for(auto& l:s.ways) {
      if(l.valid&&l.dirty){++stats.flush_dirty;writes.push_back(l.addr);}
      l={};
    }
    sets_.clear();
  }
};
}
