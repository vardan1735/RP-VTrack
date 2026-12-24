// H04: VTrack controller-observer core (standalone C++17).
//
// Native Ramulator2 2.1 hookup is deliberately NOT registered: its actual
// pinned Request/address fields, completion semantics, and build targets
// must be inspected before attaching this core to on_issue/post_schedule.
// No synthetic physical adjacency, reset-on-REF assumption, or command
// insertion. Group D remains the reference policy implementation.
//
// Compile the software regression:
// g++ -std=c++17 -Wall -Wextra -Werror -DRPVTRACK_SELF_TEST vtrack_plugin.cpp -o vtrack_test
#include <array>
#include <cassert>
#include <cstdint>
#include <functional>
#include <map>
#include <optional>
#include <stdexcept>
#include <string>
#include <tuple>
#include <utility>
#include <vector>

namespace rpvt::vtrack_bridge {
using Cycle = std::uint64_t;
using Id = std::uint64_t;
using Bank = std::array<std::uint32_t, 4>;
using Row = std::array<std::uint32_t, 5>;
using Rank = std::array<std::uint32_t, 2>;

Bank bank_of(const Row& row) { return {row[0], row[1], row[2], row[3]}; }

enum class Kind { Act, EffectivePre, KnownRestore, KnownRefreshRows, UnknownRefreshRows };

struct Observation {
    Kind kind;
    Cycle cycle;
    Id source_id;  // assigned in observed command/completion order
    std::optional<Row> row;
    std::optional<Id> parent_act;
    std::string action_id;
    std::vector<Row> affected_rows;
};

class Observer {
    struct Active { Row row; Id act_id; std::string action_id; bool restored; };
    std::map<Bank, Active> active_;
    std::function<void(const Observation&)> emit_;
    Cycle now_ = 0;
    std::optional<Id> last_id_;
    void order(Cycle cycle, Id source_id) {
        if (cycle < now_ || (last_id_ && source_id <= *last_id_))
            throw std::logic_error("out-of-order observation");
        now_ = cycle;
        last_id_ = source_id;
    }

public:
    explicit Observer(std::function<void(const Observation&)> emit)
        : emit_(std::move(emit)) {
        if (!emit_) throw std::invalid_argument("observer requires a sink");
    }
    // Adapter must supply full decoded identities, not inferred physical rows.
    void on_act(Cycle at, Id id, const Row& row, const std::string& action = "") {
        auto bank = bank_of(row);
        if (active_.count(bank)) throw std::logic_error("ACT on open bank");
        order(at, id);
        active_.emplace(bank, Active{row, id, action, false});
        emit_({Kind::Act, at, id, row, std::nullopt, action, {}});
    }

    // Called only on observed effective closure (including auto-precharge
    // if actually resolved by the future native adapter).
    void on_effective_pre(Cycle at, Id id, const Bank& bank) {
        order(at, id);
        auto it = active_.find(bank);
        if (it == active_.end()) return;
        Active old = it->second;
        active_.erase(it);
        emit_({Kind::EffectivePre, at, id, old.row, old.act_id, old.action_id, {}});
    }

    // No restoration timing is invented from ACT or PRE. The adapter must
    // provide a physically justified explicit completion record.
    void on_restore(Cycle at, Id id, const Row& row, Id parent_act,
                    const std::string& action = "") {
        auto it = active_.find(bank_of(row));
        if (it == active_.end() || it->second.row != row ||
            it->second.act_id != parent_act || it->second.action_id != action ||
            it->second.restored)
            throw std::logic_error("unmatched/duplicate restoration");
        order(at, id);
        it->second.restored = true;
        emit_({Kind::KnownRestore, at, id, row, parent_act, action, {}});
    }

    void on_refresh_complete(Cycle at, Id id, const Rank& rank,
                             const std::vector<Row>& known_rows) {
        std::map<Row, bool> seen;
        for (const auto& row : known_rows) {
            if (row[0] != rank[0] || row[1] != rank[1] || !seen.emplace(row, true).second)
                throw std::logic_error("invalid refresh row identities");
        }
        for (const auto& [bank, active] : active_) {
            (void)active;
            if (bank[0] == rank[0] && bank[1] == rank[1])
                throw std::logic_error("rank refresh completion with open bank");
        }
        order(at, id);
        emit_({known_rows.empty() ? Kind::UnknownRefreshRows : Kind::KnownRefreshRows,
               at, id, std::nullopt, std::nullopt, "", known_rows});
    }

    bool has_open_rows() const { return !active_.empty(); }
};
}  // namespace rpvt::vtrack_bridge

#ifdef RPVTRACK_SELF_TEST
int main() {
    using namespace rpvt::vtrack_bridge;
    std::vector<Observation> log;
    Observer obs([&](const Observation& x) { log.push_back(x); });
    Row r{0,0,0,0,2};
    obs.on_act(0, 0, r);
    assert(log.size() == 1 && log.back().kind == Kind::Act);
    obs.on_restore(4, 1, r, 0);
    bool rejected = false;
    try { obs.on_restore(4, 2, r, 0); }
    catch (const std::logic_error&) { rejected = true; }
    assert(rejected);
    obs.on_effective_pre(4, 2, bank_of(r));
    obs.on_refresh_complete(12, 3, {0,0}, {});
    assert(log.back().kind == Kind::UnknownRefreshRows && log.back().affected_rows.empty());
    obs.on_refresh_complete(20, 4, {0,0}, {r});
    assert(log.back().kind == Kind::KnownRefreshRows && log.back().affected_rows.size() == 1);
    assert(!obs.has_open_rows());
}
#endif
