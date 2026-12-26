#pragma once
// Assumed serialized metadata service budget. Not a measured LLC latency,
// asynchronous hardware engine, or physical safety deadline model.
#include "vtrack_llc_native.h"
#include <limits>
namespace rpvt_llc_timing {
using U=std::uint64_t;
struct Costs { U lookup=0,rmw=0,remap=0,reserve=0; };
struct Metrics {
  U lookups=0,rmw=0,remapped=0,reserved_additions=0;
  U service_cycles=0,charge_events=0,finish_cycle=0,max_backlog=0;
  U blocked_rw_checks=0,remaining=0;
};
class Server {
  Costs costs_;
  U clock_=0;
  static U plus(U a,U b){
    if(b>std::numeric_limits<U>::max()-a) throw std::overflow_error("Metadata service overflow");
    return a+b;
  }
  static U times(U a,U b){
    if(a && b>std::numeric_limits<U>::max()/a) throw std::overflow_error("Metadata service overflow");
    return a*b;
  }
  static U delta(U a,U b){
    if(a<b) throw std::runtime_error("Metadata statistic regressed");
    return a-b;
  }
 public:
  Metrics m;
  void configure(Costs c) { costs_=c; }
  void advance(U at) {
    if(at<clock_) throw std::runtime_error("Metadata service clock regressed");
    clock_=at; m.remaining=m.finish_cycle>at?m.finish_cycle-at:0;
  }
  void observe(U at,const rpvt_llc::Stats& s) {
    advance(at);
    if(s.transfer_bytes) throw std::runtime_error("No timed VCT transaction support in direct LLC profile");
    U lookup=plus(s.updates,s.clear_requests);
    U reserved=plus(plus(s.transition01,s.transition12),times(s.transition28,6));
    U work=plus(plus(times(delta(lookup,m.lookups),costs_.lookup),
                    times(delta(s.rmw,m.rmw),costs_.rmw)),
                plus(times(delta(s.remapped,m.remapped),costs_.remap),
                     times(delta(reserved,m.reserved_additions),costs_.reserve)));
    m.lookups=lookup; m.rmw=s.rmw; m.remapped=s.remapped; m.reserved_additions=reserved;
    if(work) {
      m.finish_cycle=plus(std::max(at,m.finish_cycle),work);
      m.service_cycles=plus(m.service_cycles,work); ++m.charge_events;
      m.remaining=m.finish_cycle-at; m.max_backlog=std::max(m.max_backlog,m.remaining);
    }
  }
  bool pending(U at) const { return at<m.finish_cycle; }
  bool allow_new_rw(U at) {
    advance(at);
    if(pending(at)){++m.blocked_rw_checks; return false;}
    return true;
  }
};
}
