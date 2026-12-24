// H05: RP-VTrack temporal observer core (standalone C++17).
//
// Intended integration: pre_schedule advances the accounting clock;
// on_issue supplies ACT and *effective* PRE; post_schedule observes progress.
// Native registration and command scheduling require the pinned upstream
// source and a validated incremental model. This core computes temporal
// features only; it never assigns disturbance coefficients or issues a PRE.
//
// g++ -std=c++17 -Wall -Wextra -Werror -DRPVTRACK_SELF_TEST rp_vtrack_plugin.cpp -o rp_test
#include <array>
#include <cassert>
#include <cstdint>
#include <functional>
#include <map>
#include <optional>
#include <stdexcept>
#include <utility>
#include <vector>

namespace rpvt::temporal_bridge {
using Cycle = std::uint64_t;
using Id = std::uint64_t;
using Row = std::array<std::uint32_t, 5>;
using Bank = std::array<std::uint32_t, 4>;

Bank bank_of(const Row& row) { return {row[0], row[1], row[2], row[3]}; }

struct Activation {
    Row row;
    Id source_act;
    Cycle opened_at;
    std::optional<Cycle> previous_off_cycles;
};

struct Slice {
    Activation active;
    Cycle start_age;
    Cycle end_age;
};

class TemporalObserver {
    Cycle now_ = 0;
    std::map<Bank, Activation> open_;
    std::map<Row, Cycle> last_close_;
    std::function<void(const Activation&)> activation_sink_;
    std::function<void(const Slice&)> interval_sink_;

public:
    TemporalObserver(std::function<void(const Activation&)> act,
                     std::function<void(const Slice&)> interval)
        : activation_sink_(std::move(act)), interval_sink_(std::move(interval)) {
        if (!activation_sink_ || !interval_sink_)
            throw std::invalid_argument("both observation sinks required");
    }

    // Call on every observed clock advance, including gaps with no commands.
    // Cycles are preserved; conversion to ns requires the resolved native tCK.
    void advance(Cycle at) {
        if (at < now_) throw std::logic_error("clock moved backward");
        if (at == now_) return;
        const Cycle before = now_;
        for (const auto& [key, active] : open_) {
            (void)key;
            interval_sink_({active, before - active.opened_at, at - active.opened_at});
        }
        now_ = at;
    }

    void on_act(Cycle at, Id source_act, const Row& row) {
        const auto bank = bank_of(row);
        if (open_.count(bank)) throw std::logic_error("ACT on open bank");
        advance(at);
        std::optional<Cycle> off;
        auto old = last_close_.find(row);
        if (old != last_close_.end()) off = at - old->second;
        Activation active{row, source_act, at, off};
        open_.emplace(bank, active);
        activation_sink_(active);
    }

    // PRE request time is NOT necessarily effective closure time.
    void on_effective_pre(Cycle at, const Bank& bank) {
        advance(at);
        auto old = open_.find(bank);
        if (old != open_.end()) {
            last_close_[old->second.row] = at;
            open_.erase(old);
        }
    }

    // Report the observed age at END without inventing a final PRE.
    std::vector<std::pair<Activation, Cycle>> censored(Cycle at) {
        advance(at);
        std::vector<std::pair<Activation, Cycle>> result;
        for (const auto& [bank, active] : open_) {
            (void)bank;
            result.emplace_back(active, at - active.opened_at);
        }
        return result;
    }
};
}  // namespace rpvt::temporal_bridge

#ifdef RPVTRACK_SELF_TEST
int main() {
    using namespace rpvt::temporal_bridge;
    std::vector<Activation> acts;
    std::vector<Slice> slices;
    TemporalObserver obs([&](const Activation& a) { acts.push_back(a); },
                         [&](const Slice& s) { slices.push_back(s); });
    Row r{0,0,0,0,2};
    obs.on_act(0, 0, r);
    assert(!acts.back().previous_off_cycles);
    obs.advance(2);
    obs.advance(2);  // same timestamp, no double-accounting
    obs.on_effective_pre(4, bank_of(r));
    assert(slices.size() == 2 && slices[0].start_age == 0 && slices[0].end_age == 2);
    assert(slices[1].start_age == 2 && slices[1].end_age == 4);
    obs.on_act(7, 1, r);
    assert(acts.back().previous_off_cycles == 3);
    auto open_at_end = obs.censored(9);
    assert(open_at_end.size() == 1 && open_at_end[0].second == 2);
    bool rejected = false;
    try { obs.advance(8); } catch (const std::logic_error&) { rejected = true; }
    assert(rejected);
}
#endif
