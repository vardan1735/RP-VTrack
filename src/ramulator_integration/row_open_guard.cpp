// RP-VTrack exploratory duration guard, single-channel DDR4, Open row policy.
// A soft scheduling target, NOT a physically justified safe exposure limit.
#include <algorithm>
#include <array>
#include <cstdint>
#include <map>
#include <stdexcept>
#include <vector>

namespace rpvt_guard {
using U=std::uint64_t;
using Bank=std::array<int,4>;
using Row=std::array<int,5>;
Bank bank(const Row& r) { return {r[0],r[1],r[2],r[3]}; }
struct Open { Row row; U at; bool internal; };
struct Observation {
  std::map<Bank,Open> opened;
  U closed=0, max_closed=0, over_target=0, total_closed_age=0;
  void act(const Row& r,U at,bool internal) {
    if (!opened.emplace(bank(r),Open{r,at,internal}).second)
      throw std::runtime_error("ACT with an already-open logical bank");
  }
  bool close(const Bank& b,U at,U target) {
    auto it=opened.find(b);
    if (it==opened.end()) return false; // permitted redundant PRE
    if (at<it->second.at) throw std::runtime_error("Negative row duration");
    if (!it->second.internal) {
      U age=at-it->second.at;
      ++closed; total_closed_age+=age;
      max_closed=std::max(max_closed,age);
      if (target && age>target) ++over_target;
    }
    opened.erase(it);
    return true;
  }
  void close_rank(int channel,int rank,U at,U target) {
    std::vector<Bank> keys;
    for (const auto& [b,o]:opened)
      if (b[0]==channel && b[1]==rank) keys.push_back(b);
    for (const auto& b:keys) close(b,at,target);
  }
  bool due(const Open& o,U at,U target) const {
    if (at<o.at) throw std::runtime_error("Negative row age");
    return target && !o.internal && at-o.at>=target;
  }
};
}
#ifdef RPVTRACK_GUARD_SELF_TEST
#include <cassert>
#include <iostream>
int main() {
  using namespace rpvt_guard;
  Observation o; Row a{0,0,0,0,1}, b{0,0,1,0,2};
  o.act(a,10,false); o.act(b,15,true);
  assert(!o.due(o.opened.at(bank(a)),19,10));
  assert(o.due(o.opened.at(bank(a)),20,10));
  assert(!o.due(o.opened.at(bank(a)),100,0));
  assert(!o.due(o.opened.at(bank(b)),100,10));
  bool caught=false;
  try { o.act(a,11,false); } catch(const std::runtime_error&) {caught=true;}
  assert(caught);
  assert(o.close(bank(a),21,10));
  assert(!o.close(bank(a),22,10));
  assert(o.closed==1 && o.max_closed==11 && o.over_target==1);
  o.close_rank(0,0,30,10);
  assert(o.opened.empty() && o.closed==1);
  o.act(a,31,false); o.close_rank(0,0,41,10);
  assert(o.closed==2 && o.total_closed_age==21 && o.over_target==1);
  std::cout<<"Guard observation self-test passed\n";
}
#else
#include "ramulator/base/base.h"
#include "ramulator/base/param.h"
#include "ramulator/controller/controller_base.h"
#include "ramulator/controller/plugin/i_controller_plugin.h"
#include "ramulator/dram/dram_spec.h"

namespace Ramulator {
class RPVTrackOpenGuard : public IControllerPlugin, public Implementation {
  RAMULATOR_REGISTER_IMPLEMENTATION(IControllerPlugin, RPVTrackOpenGuard, "RPVTrackOpenGuard")
  using U=rpvt_guard::U;
  using Bank=rpvt_guard::Bank;
  using Row=rpvt_guard::Row;
  ControllerBase* ctrl_=nullptr;
  rpvt_guard::Observation obs_;
  struct Pending { int64_t id; U submitted; };
  std::map<Bank,Pending> pending_;
  std::map<Bank,U> recovery_;
  int target_=0,nras_=0,nrp_=0,tck_=0;
  int act_=-1,pre_=-1,prea_=-1,rda_=-1,wra_=-1,ref_=-1,rd_=-1,wr_=-1;
  U submitted_=0,issued_=0,redundant_=0,max_wait_=0,queue_retries_=0;
  U pending_count_=0,recovery_count_=0,censored_=0,max_censored_=0;
  U workload_acts_=0,internal_acts_=0;
  U now() const { return static_cast<U>(ctrl_->m_clk); }
  Row row(const Request& req) {
    if (req.addr_vec.size()!=6) throw std::runtime_error("Unsupported address shape");
    Row r{}; std::copy_n(req.addr_vec.begin(),5,r.begin()); return r;
  }
  void snapshot() {
    pending_count_=pending_.size(); recovery_count_=recovery_.size();
    censored_=0; max_censored_=0;
    for (const auto& [b,o]:obs_.opened) if (!o.internal) {
      ++censored_; max_censored_=std::max(max_censored_,now()-o.at);
    }
  }
 public:
  void init() override {
    RAMULATOR_PARSE_PARAM(target_,int,"target_cycles").default_val(0);
  }
  void setup(IFrontEnd*,IMemorySystem*) override {
    ctrl_=cast_parent<ControllerBase>();
    const auto& spec=*ctrl_->m_device.m_spec;
    if (spec.standard_name!="DDR4" || ctrl_->m_channel_id!=0 ||
        spec.level_names!=std::vector<std::string>{"Channel","Rank","BankGroup","Bank","Row","Column"})
      throw std::runtime_error("Guard requires reviewed single-channel DDR4");
    act_=spec.get_command_id("ACT"); pre_=spec.get_command_id("PREpb");
    prea_=spec.get_command_id("PREab"); rda_=spec.get_command_id("RDA");
    wra_=spec.get_command_id("WRA"); ref_=spec.get_command_id("REFab");
    rd_=spec.get_command_id("RD"); wr_=spec.get_command_id("WR");
    nras_=spec.get_timing_value("nRAS"); nrp_=spec.get_timing_value("nRP");
    tck_=spec.get_timing_value("tCK_ps");
    if (nras_<=0 || nrp_<=0 || tck_<=0 || target_<0 || (target_ && target_<nras_))
      throw std::runtime_error("Invalid experimental open-duration target");
    m_stats.add("target_cycles",target_); m_stats.add("nRAS",nras_);
    m_stats.add("nRP",nrp_); m_stats.add("tck_ps",tck_);
    m_stats.add("guard_submitted",submitted_); m_stats.add("guard_issued",issued_);
    m_stats.add("guard_redundant",redundant_); m_stats.add("guard_queue_retries",queue_retries_);
    m_stats.add("max_guard_wait_cycles",max_wait_);
    m_stats.add("pending_guard",pending_count_); m_stats.add("pending_recovery",recovery_count_);
    m_stats.add("workload_acts",workload_acts_); m_stats.add("internal_acts",internal_acts_);
    m_stats.add("closed_workload_intervals",obs_.closed);
    m_stats.add("sum_closed_workload_cycles",obs_.total_closed_age);
    m_stats.add("max_closed_workload_cycles",obs_.max_closed);
    m_stats.add("closed_over_target",obs_.over_target);
    m_stats.add("censored_workload_intervals",censored_);
    m_stats.add("max_censored_workload_cycles",max_censored_);
  }
  bool rpvt_pending() const override { return !pending_.empty() || !recovery_.empty(); }
  void pre_schedule() override {
    for (auto it=recovery_.begin();it!=recovery_.end();) {
      if (it->second<=now()) it=recovery_.erase(it); else ++it;
    }
    for (const auto& [b,o]:obs_.opened) {
      if (!obs_.due(o,now(),target_) || pending_.count(b)) continue;
      AddrVec_t addr(o.row.begin(),o.row.end()); addr.push_back(0);
      Request req(addr,Request::Cmd,pre_); req.source_id=-3;
      // Existing priority FIFO + active-request and timing checks remain authoritative.
      // Queue rejection is retried on later ticks; never bypass legality checks.
      if (!ctrl_->priority_send(req)) { ++queue_retries_; continue; }
      pending_[b]={req.id,now()}; ++submitted_;
    }
  }
  void on_issue(const Request& req) override {
    if (req.command==rda_ || req.command==wra_)
      throw std::runtime_error("Guard does not support auto-precharge");
    Row r=row(req); Bank b=rpvt_guard::bank(r);
    if (req.source_id==-3) {
      auto it=pending_.find(b);
      if (it==pending_.end() || req.id!=it->second.id ||
          req.type_id!=-1 || req.command!=pre_ || req.final_command!=pre_)
        throw std::runtime_error("Unmatched guard request");
      max_wait_=std::max(max_wait_,now()-it->second.submitted);
      pending_.erase(it); ++issued_;
      recovery_[b]=now()+nrp_;
      auto open=obs_.opened.find(b);
      if (open==obs_.opened.end()) ++redundant_;
      else if (open->second.internal || !obs_.due(open->second,now(),target_))
        throw std::runtime_error("Guard would close an unrelated or under-target row");
    }
    if (req.command==act_) {
      bool internal=req.type_id==-1;
      if (internal) ++internal_acts_; else ++workload_acts_;
      obs_.act(r,now(),internal);
    } else if (req.command==pre_) {
      auto it=obs_.opened.find(b);
      if (it!=obs_.opened.end() && now()-it->second.at<static_cast<U>(nras_))
        throw std::runtime_error("PRE before nRAS");
      obs_.close(b,now(),target_);
    } else if (req.command==prea_) {
      for (const auto& [k,o]:obs_.opened)
        if (k[0]==b[0] && k[1]==b[1] && now()-o.at<static_cast<U>(nras_))
          throw std::runtime_error("PREab before nRAS");
      obs_.close_rank(b[0],b[1],now(),target_);
    } else if (req.command==ref_) {
      for (const auto& [k,o]:obs_.opened)
        if (k[0]==b[0] && k[1]==b[1])
          throw std::runtime_error("REFab encountered open logical bank");
    } else if (req.command==rd_ || req.command==wr_) {
      auto it=obs_.opened.find(b);
      if (it==obs_.opened.end() || it->second.row!=r)
        throw std::runtime_error("Column command without matching open logical row");
    } else throw std::runtime_error("Unexpected DDR4 command");
  }
  void post_schedule() override { snapshot(); }
};
}
#endif
