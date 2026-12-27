#include "vtrack_data_cache.h"
#include <cassert>
#include <iostream>
int main(){
  using namespace rpvt_data;
  Cache c;std::vector<U>w;
  assert(!c.access(0,true));c.fill(0,true,0,w);
  assert(c.access(0,false));assert(w.empty());
  c.sync([](U){return 1;},w);
  assert(w.size()==1&&w[0]==0&&c.stats.reserved_dirty==1);
  assert(!c.access(0,false));c.fill(0,false,1,w);
  assert(c.access(0,true));c.sync([](U){return 2;},w);
  assert(w.size()==2&&c.stats.reserved_evictions==2);
  c.sync([](U){return 0;},w);
  for(U i=0;i<16;++i)c.fill(i*64*16384,i==0,0,w);
  assert(c.access(0,false));
  c.fill(16*64*16384,false,0,w);
  assert(c.stats.replacements==1&&c.stats.replacement_dirty==0);
  assert(!c.access(64*16384,false));
  c.sync([](U){return 8;},w);
  c.flush(w);
  assert(c.stats.dirty_episodes==c.stats.reserved_dirty+c.stats.replacement_dirty+c.stats.flush_dirty);
  assert(w.size()==c.stats.dirty_episodes);
  std::cout<<"Data cache unit test PASS\n";
}
