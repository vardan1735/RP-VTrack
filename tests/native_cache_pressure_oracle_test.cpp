// Independent functional check of the fixed capacity cases (no DRAM or timing).
#include "vtrack_data_cache.h"
#include <cassert>
#include <iostream>
using namespace rpvt_data;
int main(){
  for (int mib : {16,18}) {
    Cache c;
    std::vector<U> wb;
    U n=U(mib)*1024*1024/64, dirty=0;
    for(U p=0;p<2;++p) for(U i=0;i<n;++i) {
      bool wr=mib==16&&(i+p)%3==0;
      if(!c.access(i*64,wr)) c.fill(i*64,wr,0,wb);
    }
    c.flush(wb);
    if(mib==16) for(U i=0;i<n;++i) dirty+=i%3!=1;
    assert(c.stats.hits==(mib==16?n:0));
    assert(c.stats.misses==(mib==16?n:2*n));
    assert(c.stats.replacements==(mib==16?0:2*n-16*1024*1024/64));
    assert(c.stats.flush_dirty==dirty&&wb.size()==dirty);
    assert(c.stats.reserved_evictions==0&&c.stats.replacement_dirty==0);
    std::cout<<mib<<" MiB: hits="<<c.stats.hits<<" misses="<<c.stats.misses
             <<" replacements="<<c.stats.replacements<<" writes="<<wb.size()<<" PASS\n";
  }
}
