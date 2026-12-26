#include "vtrack_llc_native.h"
#include <cassert>
#include <iostream>
int main() {
  using namespace rpvt_llc;
  for(unsigned bits : {7U,8U}) {
    Store m; m.configure(1<<23,1<<14,bits);
    assert(m.direct() && m.tag_bits()==9);
    for(U i=0;i<512;++i) assert(m.increment(i,1+i%3)==1+i%3);
    m.verify();
    assert(m.stats.resident==512 && m.stats.reserved==8 && !m.stats.backed);
    assert(m.stats.transition01==1 && m.stats.transition12==1 && m.stats.transition28==1);
    for(U i=0;i<512;++i) assert(m.get(i)==1+i%3);
    assert(m.erase(0) && !m.erase(0));
    m.reset(); m.verify(); assert(!m.get(1) && !m.stats.reserved);
  }
  Store m; m.configure(1<<23,1<<14,16);
  assert(!m.direct());
  for(U i=0;i<200;++i) m.increment(i);
  m.verify();
  assert(m.stats.resident==160 && m.stats.backed==40 && m.stats.writeback==40);
  // Reference value preservation over functional metadata refills.
  for(U i=0;i<200;++i) assert(m.get(i)==1);
  for(U i=0;i<200;++i) m.increment(i);
  m.verify(); assert(m.stats.refill>0);
  for(U i=0;i<200;++i) assert(m.get(i)==2);
  for(U i=0;i<200;++i) assert(m.erase(i));
  m.verify(); assert(!m.stats.resident && !m.stats.backed);
  Store d; d.configure(1<<20,1<<14,8);
  assert(d.direct() && d.rows_per_set()==64 && d.tag_bits()==6);
  d.increment(0,255); bool rejected=false;
  try {d.increment(0);} catch(const std::overflow_error&) {rejected=true;}
  assert(rejected && d.get(0)==255);
  d.verify();
  std::cout<<"Native LLC store tests passed (7/8/16-bit fixtures, DDR4 geometry)\n";
}
