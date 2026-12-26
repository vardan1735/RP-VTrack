// RP-VTrack H06: native *shadow* implementation of Group D's ideal logical
// baseline. Logical contiguous row numbers are a synthetic modeling assumption.
// Abstract maintenance is never sent to the actual controller. No physical
// restoration, performance effect, cache cost or security claim follows.
#include <algorithm>
#include <array>
#include <cstdint>
#include <deque>
#include <limits>
#include <map>
#include <set>
#include <stdexcept>

namespace rpvt_shadow {

using U = std::uint64_t;
using Row = std::array<int, 5>;

struct Metrics {
  U external_ACT_count = 0;
  U mitigation_ACT_count = 0;
  U mitigation_deduplicated = 0;
  U counter_increments = 0;
  U nonzero_restorations = 0;
  U epoch_resets = 0;
  U trigger_crossings = 0;
  U full_threshold_crossings = 0;
  U max_trigger_overshoot_scaled = 0;
  U peak_counter_scaled = 0;
  U peak_active_rows = 0;
  U peak_pending_requests = 0;
  U final_active_rows = 0;
};

class LogicalTracker {
  std::array<int, 5> bounds_{};
  int radius_ = 1;
  U full_ = 64, trigger_ = 32, tck_ps_ = 1, epoch_ps_ = 64000000000ULL;
  U now_ = 0, epoch_ = 0;
  std::map<Row, U> counters_;
  std::deque<Row> queued_;
  std::set<Row> pending_;

  void validate(const Row& row) const {
    for (std::size_t i = 0; i < row.size(); ++i)
      if (row[i] < 0 || row[i] >= bounds_[i])
        throw std::runtime_error("RPV shadow row outside synthetic geometry");
  }

  void reset(const Row& row) {
    stats.nonzero_restorations += counters_.erase(row);
  }

  void increment_neighbors(const Row& row) {
    for (int d = 1; d <= radius_; ++d) {
      const U increment = U{1} << (radius_ - d);
      for (int sign : {-1, 1}) {
        const auto target = static_cast<std::int64_t>(row[4]) + sign*d;
        if (target < 0 || target >= bounds_[4]) continue;
        Row victim = row;
        victim[4] = static_cast<int>(target);
        U& count = counters_[victim];
        U old = count;
        if (count > std::numeric_limits<U>::max() - increment)
          throw std::overflow_error("RPV shadow counter overflow");
        count += increment;
        ++stats.counter_increments;
        stats.trigger_crossings += old < trigger_ && count >= trigger_;
        stats.full_threshold_crossings += old < full_ && count >= full_;
        stats.peak_counter_scaled = std::max(stats.peak_counter_scaled, count);
        stats.peak_active_rows = std::max(stats.peak_active_rows, static_cast<U>(counters_.size()));
        if (count >= trigger_) {
          stats.max_trigger_overshoot_scaled =
              std::max(stats.max_trigger_overshoot_scaled, count - trigger_);
          if (pending_.insert(victim).second) queued_.push_back(victim);
          else ++stats.mitigation_deduplicated;
          stats.peak_pending_requests =
              std::max(stats.peak_pending_requests, static_cast<U>(pending_.size()));
        }
      }
    }
  }

 public:
  Metrics stats;
  void setup(std::array<int,5> bounds, U tck_ps, int trh = 64, int radius = 1,
             U epoch_ps = 64000000000ULL) {
    for (auto bound : bounds) if (bound <= 0) throw std::runtime_error("Invalid geometry");
    if (!tck_ps || !epoch_ps || trh < 2 || radius < 1 || radius > 4)
      throw std::runtime_error("Invalid shadow model settings");
    bounds_ = bounds; tck_ps_ = tck_ps; epoch_ps_ = epoch_ps; radius_ = radius;
    full_ = static_cast<U>(trh) * (U{1} << (radius-1));
    trigger_ = full_ / 2;
  }

  void advance(U cycle) {
    if (cycle < now_ || cycle > std::numeric_limits<U>::max()/tck_ps_)
      throw std::runtime_error("Invalid native cycle");
    now_ = cycle;
    U next_epoch = cycle*tck_ps_/epoch_ps_;
    if (next_epoch > epoch_) {
      stats.epoch_resets += next_epoch - epoch_;
      counters_.clear();
      epoch_ = next_epoch;
    }
    stats.final_active_rows = counters_.size();
  }

  void act(U cycle, const Row& row) {
    advance(cycle);
    validate(row);
    ++stats.external_ACT_count;
    reset(row); // abstract paper ACT-restoration rule, not real restoration
    increment_neighbors(row);
    U drained = 0;
    while (!queued_.empty()) {
      if (drained++ >= 4096)
        throw std::runtime_error("RPV shadow logical cascade bound exceeded");
      const Row victim = queued_.front();
      queued_.pop_front();
      pending_.erase(victim);
      reset(victim);
      ++stats.mitigation_ACT_count;
      increment_neighbors(victim); // abstract FIFO paper semantics
    }
    stats.final_active_rows = counters_.size();
  }
};

} // namespace rpvt_shadow

#ifdef RPVTRACK_SHADOW_SELF_TEST
#include <cassert>
#include <iostream>
int main() {
  using namespace rpvt_shadow;
  LogicalTracker a;
  a.setup({1,1,1,1,8}, 1);
  a.act(1,{0,0,0,0,0});
  assert(a.stats.counter_increments == 1);
  a.act(2,{0,0,0,0,1});
  assert(a.stats.nonzero_restorations == 1);
  assert(a.stats.counter_increments == 3);
  assert(a.stats.external_ACT_count == 2);
  a.advance(64000000000ULL);
  assert(a.stats.epoch_resets == 1 && a.stats.final_active_rows == 0);
  LogicalTracker b;
  // Tiny synthetic counter fixture, not a physical threshold.
  b.setup({1,1,1,1,4}, 1, 4, 1);
  b.act(1,{0,0,0,0,0});
  b.act(2,{0,0,0,0,0});
  assert(b.stats.mitigation_ACT_count == 1 && b.stats.trigger_crossings == 1);
  assert(b.stats.external_ACT_count == 2 && b.stats.counter_increments == 4);
  std::cout << "Standalone shadow accounting tests passed\n";
}
#else
#include "ramulator/base/base.h"
#include "ramulator/base/param.h"
#include "ramulator/controller/controller_base.h"
#include "ramulator/controller/plugin/i_controller_plugin.h"
#include "ramulator/dram/dram_spec.h"

namespace Ramulator {

class RPVTrackShadow : public IControllerPlugin, public Implementation {
  RAMULATOR_REGISTER_IMPLEMENTATION(IControllerPlugin, RPVTrackShadow, "RPVTrackShadow")
 private:
  ControllerBase* ctrl_ = nullptr;
  rpvt_shadow::LogicalTracker tracker_;
  int act_id_ = -1;
  int trh_ = 64, radius_ = 1;
  int rows_ = 0, groups_ = 0, banks_ = 0, ranks_ = 0, tck_ps_ = 0;
 public:
  void init() override {
    RAMULATOR_PARSE_PARAM(trh_, int, "trh").default_val(64);
    RAMULATOR_PARSE_PARAM(radius_, int, "radius").default_val(1);
  }
  void setup(IFrontEnd*, IMemorySystem*) override {
    ctrl_ = cast_parent<ControllerBase>();
    const auto& spec = *ctrl_->m_device.m_spec;
    if (spec.standard_name != "DDR4" ||
        spec.level_names != std::vector<std::string>{"Channel","Rank","BankGroup","Bank","Row","Column"} ||
        ctrl_->m_channel_id != 0)
      throw std::runtime_error("RPV shadow supports the reviewed single-channel DDR4 layout only");
    act_id_ = spec.get_command_id("ACT");
    ranks_ = spec.get_level_size("Rank");
    groups_ = spec.get_level_size("BankGroup");
    banks_ = spec.get_level_size("Bank");
    rows_ = spec.get_level_size("Row");
    tck_ps_ = spec.get_timing_value("tCK_ps");
    if (tck_ps_ <= 0) throw std::runtime_error("Unresolved clock period");
    tracker_.setup({1,ranks_,groups_,banks_,rows_}, tck_ps_, trh_, radius_);
    auto& s = tracker_.stats;
    m_stats.add("trh", trh_); m_stats.add("blast_radius", radius_);
    m_stats.add("ranks", ranks_); m_stats.add("groups", groups_);
    m_stats.add("banks", banks_); m_stats.add("rows", rows_);
    m_stats.add("tck_ps", tck_ps_);
    m_stats.add("external_ACT_count", s.external_ACT_count);
    m_stats.add("mitigation_ACT_count", s.mitigation_ACT_count);
    m_stats.add("mitigation_deduplicated", s.mitigation_deduplicated);
    m_stats.add("counter_increments", s.counter_increments);
    m_stats.add("nonzero_restorations", s.nonzero_restorations);
    m_stats.add("epoch_resets", s.epoch_resets);
    m_stats.add("trigger_crossings", s.trigger_crossings);
    m_stats.add("full_threshold_crossings", s.full_threshold_crossings);
    m_stats.add("max_trigger_overshoot_scaled", s.max_trigger_overshoot_scaled);
    m_stats.add("peak_counter_scaled", s.peak_counter_scaled);
    m_stats.add("peak_active_rows", s.peak_active_rows);
    m_stats.add("peak_pending_requests", s.peak_pending_requests);
    m_stats.add("final_active_rows", s.final_active_rows);
  }
  void pre_schedule() override {
    tracker_.advance(ctrl_->m_clk);
  }
  void on_issue(const Request& req) override {
    if (req.command != act_id_) return;
    if (req.addr_vec.size() != 6)
      throw std::runtime_error("Unexpected native ACT address width");
    rpvt_shadow::Row row{};
    std::copy_n(req.addr_vec.begin(), row.size(), row.begin());
    tracker_.act(ctrl_->m_clk, row);
  }
  // Explicitly no Request construction, priority_send, or controller modification.
};

} // namespace Ramulator
#endif
