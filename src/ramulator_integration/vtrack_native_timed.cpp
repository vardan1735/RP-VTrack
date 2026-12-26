// RP-VTrack: ideal timed victim accounting and DDR4 maintenance timing proxy.
// Explicit synthetic contiguous-row model only. No physical adjacency,
// restoration probability, deadline guarantee, or LLC hardware claim.
#include <algorithm>
#include <array>
#include <cstdint>
#include <deque>
#include <limits>
#include <map>
#include <optional>
#include <set>
#include <stdexcept>
#include <vector>

namespace rpvt_timed {
using U = std::uint64_t;
using Row = std::array<int,5>;
using Bank = std::array<int,4>;
Bank bank_of(const Row& r) { return {r[0],r[1],r[2],r[3]}; }

struct Counters {
  // Paper-functional profile fixed here: BR=1, TRH=64, decay=2.
  static constexpr U threshold = 32;
  static constexpr U epoch_ps = 64000000000ULL;
  std::map<Row,U> values;
  std::deque<Row> queue;
  std::set<Row> pending;
  U workload_acts=0, maintenance_acts=0, increments=0, requested=0;
  U dedup=0, completed=0, epochs=0, peak=0, threshold_crossings=0;
  U fixture_requests=0, restores=0;
  int rows=0;
  U tck=0, cycle=0, epoch=0;

  void advance(U at) {
    if (!tck || at<cycle || at>std::numeric_limits<U>::max()/tck)
      throw std::runtime_error("Invalid timed accounting clock");
    cycle=at;
    U next=at*tck/epoch_ps;
    if (next>epoch) { values.clear(); epochs+=next-epoch; epoch=next; }
  }
  void request(const Row& r) {
    if (pending.insert(r).second) { queue.push_back(r); ++requested; }
    else ++dedup;
  }
  void restore(const Row& r) { restores+=values.erase(r); }
  void act(const Row& r, bool internal) {
    if (r[4]<0 || r[4]>=rows) throw std::runtime_error("Invalid logical row");
    if (internal) ++maintenance_acts; else ++workload_acts;
    for (int offset : {-1,1}) {
      Row victim=r; victim[4]+=offset;
      if (victim[4]<0 || victim[4]>=rows) continue;
      U& n=values[victim];
      if (n==std::numeric_limits<U>::max()) throw std::overflow_error("Counter overflow");
      ++n; ++increments; peak=std::max(peak,n);
      if (n==threshold) ++threshold_crossings;
      if (n>=threshold) request(victim);
    }
  }
  void complete(const Row& r) {
    if (pending.erase(r)!=1) throw std::runtime_error("Unmatched maintenance completion");
    restore(r); ++completed;
  }
};
}

#ifdef RPVTRACK_TIMED_SELF_TEST
#include <cassert>
#include <iostream>
int main() {
  using namespace rpvt_timed;
  Counters c; c.rows=8; c.tck=1;
  Row r{0,0,0,0,0};
  c.advance(1); c.act(r,false);
  assert(c.workload_acts==1 && c.increments==1 && c.queue.empty());
  Row v{0,0,0,0,1};
  c.request(v); c.request(v);
  assert(c.queue.size()==1 && c.dedup==1);
  c.queue.pop_front(); c.act(v,true);
  assert(c.pending.count(v)==1 && c.completed==0);
  c.complete(v);
  assert(c.pending.empty() && c.completed==1);
  c.advance(Counters::epoch_ps);
  assert(c.values.empty() && c.epochs==1);
  // A seeded software counter fixture tests the predicate, not a workload
  // or a physical disturbance pattern.
  Counters d; d.rows=8; d.tck=1;
  d.values[v]=Counters::threshold-1;
  d.act(r,false);
  assert(d.threshold_crossings==1 && d.pending.count(v)==1 && d.queue.size()==1);
  d.advance(Counters::epoch_ps);
  assert(d.values.empty() && d.pending.count(v)==1);
  std::cout<<"Timed accounting self-test passed\n";
}
#else
#include "ramulator/base/base.h"
#include "ramulator/base/param.h"
#include "ramulator/controller/controller_base.h"
#include "ramulator/controller/plugin/i_controller_plugin.h"
#include "ramulator/dram/dram_spec.h"
#include "ramulator/dram/node.h"

namespace Ramulator {
class RPVTrackTimed : public IControllerPlugin, public Implementation {
  RAMULATOR_REGISTER_IMPLEMENTATION(IControllerPlugin, RPVTrackTimed, "RPVTrackTimed")
  using U=rpvt_timed::U;
  using Row=rpvt_timed::Row;
  using Bank=rpvt_timed::Bank;
  struct WorkRestore { Row row; U due; };
  struct Action {
    Row row;
    std::array<int64_t,3> ids{};
    unsigned stage=0;
    U dispatch=0, first_pre=0, act=0, final_pre=0, due=0;
  };
  ControllerBase* ctrl_=nullptr;
  rpvt_timed::Counters c_;
  std::map<Bank,WorkRestore> restores_;
  std::optional<Action> action_;
  int act_=-1, pre_=-1, prea_=-1, rd_=-1, wr_=-1;
  int rda_=-1,wra_=-1, ref_=-1, nras_=0,nrp_=0;
  int ranks_=0, groups_=0,banks_=0,tck_ps_=0;
  bool fixture_once_=false, fixture_injected_=false;
  U submitted_commands_=0, issued_commands_=0, actions_dispatched_=0;
  U modeled_completion_cycles_=0, max_dispatch_to_completion_=0;
  U pending_actions_=0, censored_workload_restores_=0, ref_issues_=0;

  Row row_from(const Request& req) {
    if (req.addr_vec.size()!=6) throw std::runtime_error("Invalid DDR4 address shape");
    Row r{}; std::copy_n(req.addr_vec.begin(),r.size(),r.begin());
    const std::array<int,5> bounds{1,ranks_,groups_,banks_,c_.rows};
    for (size_t i=0;i<r.size();++i)
      if (r[i]<0 || r[i]>=bounds[i]) throw std::runtime_error("Invalid logical row");
    return r;
  }
  U now() const { return static_cast<U>(ctrl_->m_clk); }
  void refresh_stats() {
    pending_actions_=c_.pending.size();
    censored_workload_restores_=restores_.size();
  }
  void dispatch() {
    if (action_ || c_.queue.empty()) return;
    Action a; a.row=c_.queue.front(); a.dispatch=now();
    AddrVec_t addr(a.row.begin(),a.row.end()); addr.push_back(0);
    // Enqueue one contiguous compound maintenance operation. The pinned
    // priority FIFO reserves its bank; failure is fatal rather than accepting
    // a partial sequence. PRE before ACT avoids opening an already-open bank.
    const std::array<int,3> cmds{pre_,act_,pre_};
    for (size_t i=0;i<cmds.size();++i) {
      Request req(addr, Request::Cmd, cmds[i]);
      req.source_id=-2; // distinct internal marker; type_id remains -1
      if (!ctrl_->priority_send(req))
        throw std::runtime_error("Timed maintenance queue rejected compound request");
      a.ids[i]=req.id;
      ++submitted_commands_;
    }
    c_.queue.pop_front();
    action_=a;
    ++actions_dispatched_;
  }
 public:
  void init() override {
    RAMULATOR_PARSE_PARAM(fixture_once_, bool, "fixture_once").default_val(false);
  }
  void setup(IFrontEnd*,IMemorySystem*) override {
    ctrl_=cast_parent<ControllerBase>();
    const auto& spec=*ctrl_->m_device.m_spec;
    if (spec.standard_name!="DDR4" || ctrl_->m_channel_id!=0 ||
        spec.level_names!=std::vector<std::string>{"Channel","Rank","BankGroup","Bank","Row","Column"})
      throw std::runtime_error("Timed proxy requires reviewed single-channel DDR4 layout");
    act_=spec.get_command_id("ACT"); pre_=spec.get_command_id("PREpb");
    prea_=spec.get_command_id("PREab"); rd_=spec.get_command_id("RD"); wr_=spec.get_command_id("WR");
    rda_=spec.get_command_id("RDA"); wra_=spec.get_command_id("WRA"); ref_=spec.get_command_id("REFab");
    nras_=spec.get_timing_value("nRAS"); nrp_=spec.get_timing_value("nRP");
    tck_ps_=spec.get_timing_value("tCK_ps");
    ranks_=spec.get_level_size("Rank"); groups_=spec.get_level_size("BankGroup");
    banks_=spec.get_level_size("Bank"); c_.rows=spec.get_level_size("Row");
    if (nras_<=0 || nrp_<=0 || tck_ps_<=0 || c_.rows<=0)
      throw std::runtime_error("Missing resolved timings or geometry");
    c_.tck=tck_ps_;
    m_stats.add("nRAS",nras_); m_stats.add("nRP",nrp_); m_stats.add("tck_ps",tck_ps_);
    m_stats.add("workload_acts",c_.workload_acts); m_stats.add("maintenance_acts",c_.maintenance_acts);
    m_stats.add("increments",c_.increments); m_stats.add("requests",c_.requested);
    m_stats.add("deduplicated",c_.dedup); m_stats.add("completed",c_.completed);
    m_stats.add("epoch_resets",c_.epochs); m_stats.add("peak_counter",c_.peak);
    m_stats.add("threshold_crossings",c_.threshold_crossings);
    m_stats.add("fixture_requests",c_.fixture_requests); m_stats.add("nonzero_resets",c_.restores);
    m_stats.add("submitted_maintenance_commands",submitted_commands_);
    m_stats.add("issued_maintenance_commands",issued_commands_);
    m_stats.add("actions_dispatched",actions_dispatched_);
    m_stats.add("modeled_completion_cycles_sum",modeled_completion_cycles_);
    m_stats.add("max_dispatch_to_completion_cycles",max_dispatch_to_completion_);
    m_stats.add("pending_actions",pending_actions_);
    m_stats.add("censored_workload_restores",censored_workload_restores_);
    m_stats.add("rank_refresh_issues",ref_issues_);
  }
  bool rpvt_pending() const override { return action_.has_value() || !c_.queue.empty(); }
  void pre_schedule() override {
    c_.advance(now());
    for (auto it=restores_.begin();it!=restores_.end();) {
      if (it->second.due<=now()) {
        c_.restore(it->second.row);
        it=restores_.erase(it);
      } else ++it;
    }
    if (action_ && action_->stage==3 && now()>=action_->due) {
      auto a=*action_;
      c_.complete(a.row);
      U duration=now()-a.dispatch;
      modeled_completion_cycles_+=duration;
      max_dispatch_to_completion_=std::max(max_dispatch_to_completion_,duration);
      action_.reset();
    }
    dispatch();
    refresh_stats();
  }
  void on_issue(const Request& req) override {
    if (req.command==rda_ || req.command==wra_)
      throw std::runtime_error("Unsupported auto-precharge in timed proxy");
    if (req.source_id==-2) {
      if (!action_ || action_->stage>=3 || req.type_id!=-1 ||
          req.id!=action_->ids[action_->stage] || row_from(req)!=action_->row)
        throw std::runtime_error("Unmatched maintenance identity");
      auto& a=*action_;
      const std::array<int,3> expected{pre_,act_,pre_};
      if (req.command!=expected[a.stage] || req.final_command!=expected[a.stage])
        throw std::runtime_error("Unexpected compound maintenance command");
      if (a.stage==0) {
        if (restores_.count(rpvt_timed::bank_of(a.row)))
          throw std::runtime_error("Closing row before modeled workload restore");
        a.first_pre=now();
      } else if (a.stage==1) {
        if (now()-a.first_pre<static_cast<U>(nrp_))
          throw std::runtime_error("ACT before modeled precharge recovery");
        a.act=now(); c_.act(a.row,true);
      } else {
        if (now()-a.act<static_cast<U>(nras_))
          throw std::runtime_error("PRE before modeled ACT restore interval");
        a.final_pre=now(); a.due=now()+nrp_;
      }
      ++a.stage; ++issued_commands_;
    } else if (req.command==act_) {
      Row r=row_from(req);
      Bank bank=rpvt_timed::bank_of(r);
      if (restores_.count(bank)) throw std::runtime_error("Overlapping workload ACT restoration");
      if (action_ && action_->stage>0 && action_->stage<3 &&
          bank==rpvt_timed::bank_of(action_->row))
        throw std::runtime_error("Workload ACT inside maintenance sequence");
      c_.act(r,false);
      restores_[bank]={r,now()+static_cast<U>(nras_)};
      // Explicitly requested, single benign maintenance fixture.
      // It is not evidence of a disturbance threshold crossing.
      if (fixture_once_ && !fixture_injected_) {
        c_.request(r); ++c_.fixture_requests; fixture_injected_=true;
      }
    } else if (req.command==pre_) {
      if (req.addr_vec.size()!=6) throw std::runtime_error("Missing PRE address");
      Bank b{}; std::copy_n(req.addr_vec.begin(),b.size(),b.begin());
      if (restores_.count(b)) throw std::runtime_error("Early workload PRE");
    } else if (req.command==prea_) {
      if (req.addr_vec.size()!=6) throw std::runtime_error("Missing PREab address");
      for (const auto& [b,r] : restores_)
        if (b[0]==req.addr_vec[0] && b[1]==req.addr_vec[1])
          throw std::runtime_error("Early workload PREab");
    } else if (req.command==ref_) {
      ++ref_issues_; // never infer refreshed rows from rank REF
    } else if (req.command!=rd_ && req.command!=wr_) {
      throw std::runtime_error("Unexpected DDR4 command");
    }
    refresh_stats();
  }
};
} // namespace Ramulator
#endif
