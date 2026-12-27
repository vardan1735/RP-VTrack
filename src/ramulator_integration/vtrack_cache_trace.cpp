#include <fstream>
#include <sstream>
#include <deque>
#include <limits>
#include "ramulator/base/param.h"
#include "ramulator/frontend/i_frontend.h"
#include "vtrack_data_cache.h"
namespace Ramulator {
class RPVTrackCacheTrace : public IFrontEnd, public Implementation {
  RAMULATOR_REGISTER_IMPLEMENTATION(IFrontEnd, RPVTrackCacheTrace, "RPVTrackCacheTrace")
  using U=rpvt_data::U;
  struct Access { U addr; bool write; };
  std::vector<Access> trace_;
  rpvt_data::Cache cache_;
  std::deque<U> wb_;
  std::string path_;
  bool shared_=true,active_=false,done_=false,writeback_=false,flushed_=false;
  size_t index_=0;
  U epoch_=std::numeric_limits<U>::max(),looked_=0,fill_sent_=0,fill_done_=0,wb_sent_=0,wb_done_=0;
  U reads_=0,writes_=0,app_done_=0,shared_flag_=0,retries_=0;
  bool waiting_fill_=false;
  int reserved(U i) const {return shared_?m_memory_system->rpvt_reserved_ways(i):0;}
  void append(const std::vector<U>& writes){for(U a:writes) wb_.push_back(a);}
  void complete_app(){++index_;if(index_==trace_.size()) app_done_=m_clk;}
  bool issue(U addr,bool wb){
    Request req(addr,wb?Request::Type::Write:Request::Type::Read);
    req.size_bytes=64;
    req.callback=[this](Request&){done_=true;};
    active_=true;done_=false;writeback_=wb;
    if(!m_memory_system->send(req)){active_=false;++retries_;return false;}
    if(wb)++wb_sent_;else ++fill_sent_;
    return true;
  }
 public:
  void init() override {
    RAMULATOR_PARSE_PARAM(m_clock_ratio,unsigned int,"clock_ratio").required();
    RAMULATOR_PARSE_PARAM(path_,std::string,"path").required();
    RAMULATOR_PARSE_PARAM(shared_,bool,"shared_reservations").default_val(true);
    if(m_clock_ratio!=1) throw std::runtime_error("Cache frontend requires clock_ratio=1");
    shared_flag_=shared_;
    std::ifstream f(path_); if(!f)throw std::runtime_error("Cannot open cache trace");
    std::string line;
    while(std::getline(f,line)){
      std::istringstream s(line);std::string op,a,extra;
      if(!(s>>op>>a)||(s>>extra)||(op!="LD"&&op!="ST")||a.empty()||a[0]=='-')
        throw std::runtime_error("Bad cache trace row");
      size_t n=0;U addr=std::stoull(a,&n,0);
      if(n!=a.size()||addr%64||addr>static_cast<U>(std::numeric_limits<Addr_t>::max()))throw std::runtime_error("Bad cache address");
      trace_.push_back({addr,op=="ST"});
    }
    if(trace_.empty())throw std::runtime_error("Empty cache trace");
  }
  void setup(IFrontEnd*,IMemorySystem*) override {
    if(m_memory_system->get_tx_bytes()!=64)throw std::runtime_error("64-byte transactions required");
    auto& s=cache_.stats;
    m_stats.add("app_completed",index_);m_stats.add("app_lookups",looked_);
    m_stats.add("app_reads",reads_);m_stats.add("app_writes",writes_);
    m_stats.add("app_done_cycle",app_done_);m_stats.add("frontend_cycles",m_clk);
    m_stats.add("shared_reservations",shared_flag_);m_stats.add("hits",s.hits);m_stats.add("misses",s.misses);
    m_stats.add("replacements",s.replacements);m_stats.add("reserved_evictions",s.reserved_evictions);
    m_stats.add("replacement_dirty",s.replacement_dirty);m_stats.add("reserved_dirty",s.reserved_dirty);
    m_stats.add("flush_dirty",s.flush_dirty);m_stats.add("dirty_episodes",s.dirty_episodes);
    m_stats.add("fills_issued",fill_sent_);m_stats.add("fills_completed",fill_done_);
    m_stats.add("writebacks_issued",wb_sent_);m_stats.add("writebacks_completed",wb_done_);
    m_stats.add("send_retries",retries_);
  }
  void tick() override {
    ++m_clk;
    std::vector<U> writes;
    U e=shared_?m_memory_system->rpvt_reservation_revision():0;
    if(e!=epoch_){cache_.sync([this](U i){return reserved(i);},writes);epoch_=e;append(writes);writes.clear();}
    if(active_){
      if(!done_)return;
      active_=false;done_=false;
      if(writeback_){++wb_done_;}
      else {
        ++fill_done_;auto a=trace_.at(index_);
        cache_.fill(a.addr,a.write,reserved(rpvt_data::Cache::set_index(a.addr)),writes);
        append(writes);writes.clear();waiting_fill_=false;complete_app();
      }
    }
    if(index_==trace_.size()&&!flushed_){cache_.flush(writes);append(writes);flushed_=true;}
    if(!wb_.empty()){if(issue(wb_.front(),true))wb_.pop_front();return;}
    if(index_==trace_.size())return;
    auto a=trace_[index_];
    if(!waiting_fill_){
      ++looked_;if(a.write)++writes_;else ++reads_;
      if(cache_.access(a.addr,a.write)){complete_app();return;}
      waiting_fill_=true;
    }
    issue(a.addr,false);
  }
  bool is_finished() override {
    return index_==trace_.size()&&flushed_&&!active_&&wb_.empty()&&!m_memory_system->rpvt_pending();
  }
};
}
