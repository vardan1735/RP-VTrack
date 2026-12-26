#include "llc_metadata_timing.h"
#include <cassert>
#include <iostream>
int main(){
 using namespace rpvt_llc_timing;
 rpvt_llc::Stats s;
 Server zero; s.updates=2; s.rmw=2; s.transition01=1;
 zero.observe(1,s); assert(zero.allow_new_rw(1) && !zero.pending(1));
 assert(zero.m.service_cycles==0 && zero.m.lookups==2);
 Server timed; timed.configure({1,2,1,2});
 timed.observe(10,s); // two lookups, two RMW, one way reserved = 8 cycles
 assert(timed.m.service_cycles==8 && timed.m.finish_cycle==18);
 assert(!timed.allow_new_rw(10) && timed.pending(17));
 timed.observe(12,s); assert(timed.m.service_cycles==8);
 ++s.clear_requests; ++s.rmw; timed.observe(13,s);
 assert(timed.m.service_cycles==11 && timed.m.finish_cycle==21);
 assert(!timed.allow_new_rw(20)); assert(timed.allow_new_rw(21));
 assert(!timed.m.remaining && timed.m.blocked_rw_checks==2);
 s.transition12=1; s.remapped=4; timed.observe(24,s);
 assert(timed.m.service_cycles==17 && timed.m.finish_cycle==30);
 assert(timed.allow_new_rw(30));
 s.transfer_bytes=64; bool rejected=false;
 try{timed.observe(31,s);}catch(const std::runtime_error&){rejected=true;}
 assert(rejected);
 std::cout<<"Metadata service tests passed\n";
}
