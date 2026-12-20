// Controlled Off-CPU & Lock-Contention Reproduction Lab (C++17, Linux)
// Reproduces the three classic high-concurrency low-CPU bottlenecks seen in
// OLAP / query-engine worker pools without requiring root or eBPF privileges:
//   1. global_mutex          : Global lock on short-lived fragment init/teardown
//   2. biased_sharded_rwlock : 64-shard rwlock with stride-colliding low-bit hash
//   3. mixed_sharded_rwlock  : 64-shard rwlock with SplitMix64 avalanche hash mix
//   4. passed_ctx_local      : Pre-bound context passed at prepare + per-thread stats
//
// Build: g++ -O2 -std=c++17 -pthread offcpu_bench.cpp -o offcpu_bench
// Run:   ./offcpu_bench [--work-iters 3500] [--duration-ms 1500]

#include <pthread.h>
#include <sys/resource.h>
#include <sys/syscall.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <mutex>
#include <numeric>
#include <string>
#include <thread>
#include <vector>

namespace {

using Clock = std::chrono::steady_clock;

inline uint64_t splitmix64(uint64_t x) {
  x += 0x9e3779b97f4a7c15ULL;
  x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9ULL;
  x = (x ^ (x >> 27)) * 0x94d049bb133111ebULL;
  return x ^ (x >> 31);
}

struct SchedStat {
  uint64_t run_ns = 0;
  uint64_t wait_ns = 0;
  uint64_t slices = 0;
};

SchedStat read_thread_schedstat(pid_t tid) {
  SchedStat s;
  char path[128];
  std::snprintf(path, sizeof(path), "/proc/self/task/%d/schedstat", static_cast<int>(tid));
  std::ifstream in(path);
  if (in) {
    in >> s.run_ns >> s.wait_ns >> s.slices;
  }
  return s;
}

inline uint64_t do_short_query_work(uint64_t seed, int iters) {
  // Simulates ~4-6 us of short vectorized operator work (non-elidable).
  uint64_t acc = seed ^ 0x517cc1b727220a95ULL;
  for (int i = 0; i < iters; ++i) {
    acc = (acc * 2862933555777941757ULL) + 3037000493ULL;
    acc ^= (acc >> 17);
  }
  return acc;
}

// Cache-line padded shard to avoid unrelated false sharing when comparing hash quality.
struct alignas(64) Shard {
  pthread_rwlock_t lock = PTHREAD_RWLOCK_INITIALIZER;
  uint64_t entries = 0;
  uint64_t checksum = 0;
};

enum class Mode {
  GlobalMutex,
  BiasedShardedRwLock,
  MixedShardedRwLock,
  PassedCtxLocal,
};

const char* mode_name(Mode m) {
  switch (m) {
    case Mode::GlobalMutex:
      return "global_mutex";
    case Mode::BiasedShardedRwLock:
      return "biased_sharded_rwlock";
    case Mode::MixedShardedRwLock:
      return "mixed_sharded_rwlock";
    case Mode::PassedCtxLocal:
      return "passed_ctx_local";
  }
  return "unknown";
}

struct BenchResult {
  std::string mode;
  int threads = 0;
  double wall_s = 0.0;
  uint64_t ops = 0;
  double qps = 0.0;
  double p50_us = 0.0;
  double p99_us = 0.0;
  double cpu_util_pct = 0.0;
  double offcpu_pct = 0.0;
  double rq_wait_ms = 0.0;
  double nvcsw_per_sec = 0.0;
  double nivcsw_per_sec = 0.0;
};

BenchResult run_case(Mode mode, int num_threads, int work_iters, int duration_ms) {
  constexpr size_t kNumShards = 64;
  std::mutex global_mtx;
  uint64_t global_pool_active = 0;
  uint64_t global_profile_updates = 0;
  std::vector<Shard> shards(kNumShards);

  std::atomic<bool> start_flag{false};
  std::atomic<bool> stop_flag{false};
  std::atomic<int> ready_count{0};

  struct alignas(64) WorkerStats {
    uint64_t ops = 0;
    uint64_t sink = 0;
    uint64_t run_ns = 0;
    uint64_t wait_ns = 0;
    std::vector<double> lat_us;
  };
  std::vector<WorkerStats> wstats(num_threads);
  std::vector<std::thread> workers;
  workers.reserve(num_threads);

  auto run_worker = [&](int tid_idx) {
    pid_t ktid = static_cast<pid_t>(syscall(SYS_gettid));
    auto& st = wstats[tid_idx];
    st.lat_us.reserve(16384);

    ready_count.fetch_add(1, std::memory_order_release);
    while (!start_flag.load(std::memory_order_acquire)) {
      std::this_thread::yield();
    }

    SchedStat s0 = read_thread_schedstat(ktid);
    uint64_t seq = 0;
    while (!stop_flag.load(std::memory_order_relaxed)) {
      auto t0 = Clock::now();
      // Short-interval IDs with 6-bit low alignment (stride 64), modeling monotonic /
      // aligned low-bit UUIDs that collapse modulo-64 masking into a single hot shard.
      uint64_t query_id = ((static_cast<uint64_t>(tid_idx) << 20) + seq) << 6;
      uint64_t res = 0;

      if (mode == Mode::GlobalMutex) {
        // Fragment init registers in global ResourcePool; teardown unregisters & updates global profile.
        {
          std::lock_guard<std::mutex> lk(global_mtx);
          global_pool_active += 1;
          res ^= do_short_query_work(query_id, 60);  // critical-section map/bookkeeping (~150ns)
        }
        res ^= do_short_query_work(query_id ^ res, work_iters);
        {
          std::lock_guard<std::mutex> lk(global_mtx);
          global_pool_active -= 1;
          global_profile_updates += 1;
          res ^= do_short_query_work(res, 60);
        }
      } else if (mode == Mode::BiasedShardedRwLock || mode == Mode::MixedShardedRwLock) {
        size_t idx = (mode == Mode::BiasedShardedRwLock)
                         ? (query_id & (kNumShards - 1))
                         : (splitmix64(query_id) & (kNumShards - 1));
        Shard& sh = shards[idx];
        // Prepare registers QueryContext (wrlock), ScanOperator looks up twice (rdlock), finalize removes (wrlock).
        pthread_rwlock_wrlock(&sh.lock);
        sh.entries += 1;
        sh.checksum ^= query_id;
        pthread_rwlock_unlock(&sh.lock);

        pthread_rwlock_rdlock(&sh.lock);
        res ^= sh.checksum;
        pthread_rwlock_unlock(&sh.lock);

        res ^= do_short_query_work(query_id ^ res, work_iters);

        pthread_rwlock_wrlock(&sh.lock);
        sh.entries -= 1;
        sh.checksum ^= res;
        pthread_rwlock_unlock(&sh.lock);
      } else {
        // PassedCtxLocal: pre-bound context passed to ScanOperator + lock-free thread-local metrics.
        res ^= do_short_query_work(query_id, work_iters);
      }

      auto t1 = Clock::now();
      st.sink ^= res;
      st.ops += 1;
      seq += 1;
      if ((seq & 15ULL) == 0) {
        double us = std::chrono::duration<double, std::micro>(t1 - t0).count();
        st.lat_us.push_back(us);
      }
    }
    SchedStat s1 = read_thread_schedstat(ktid);
    st.run_ns = (s1.run_ns >= s0.run_ns) ? (s1.run_ns - s0.run_ns) : 0;
    st.wait_ns = (s1.wait_ns >= s0.wait_ns) ? (s1.wait_ns - s0.wait_ns) : 0;
  };

  for (int i = 0; i < num_threads; ++i) {
    workers.emplace_back(run_worker, i);
  }
  while (ready_count.load(std::memory_order_acquire) < num_threads) {
    std::this_thread::yield();
  }

  rusage ru0{};
  getrusage(RUSAGE_SELF, &ru0);
  auto wall0 = Clock::now();
  start_flag.store(true, std::memory_order_release);

  std::this_thread::sleep_for(std::chrono::milliseconds(duration_ms));
  stop_flag.store(true, std::memory_order_release);

  for (auto& w : workers) {
    w.join();
  }
  auto wall1 = Clock::now();
  rusage ru1{};
  getrusage(RUSAGE_SELF, &ru1);

  double wall_s = std::chrono::duration<double>(wall1 - wall0).count();
  double usr_s = (ru1.ru_utime.tv_sec - ru0.ru_utime.tv_sec) +
                 (ru1.ru_utime.tv_usec - ru0.ru_utime.tv_usec) * 1e-6;
  double sys_s = (ru1.ru_stime.tv_sec - ru0.ru_stime.tv_sec) +
                 (ru1.ru_stime.tv_usec - ru0.ru_stime.tv_usec) * 1e-6;
  double cpu_s = usr_s + sys_s;
  long nvcsw = ru1.ru_nvcsw - ru0.ru_nvcsw;
  long nivcsw = ru1.ru_nivcsw - ru0.ru_nivcsw;

  uint64_t total_ops = 0;
  uint64_t total_wait_ns = 0;
  uint64_t total_sink = 0;
  std::vector<double> all_lat;
  for (const auto& st : wstats) {
    total_ops += st.ops;
    total_wait_ns += st.wait_ns;
    total_sink ^= st.sink;
    all_lat.insert(all_lat.end(), st.lat_us.begin(), st.lat_us.end());
  }
  if (total_sink == 0xdeadbeefULL) {
    std::cerr << "unreachable\n";
  }
  std::sort(all_lat.begin(), all_lat.end());
  auto pct = [&](double q) -> double {
    if (all_lat.empty()) return 0.0;
    size_t idx = static_cast<size_t>(std::min<double>(all_lat.size() - 1, std::floor(q * all_lat.size())));
    return all_lat[idx];
  };

  double util = std::min(100.0, (cpu_s / (wall_s * num_threads)) * 100.0);
  BenchResult out;
  out.mode = mode_name(mode);
  out.threads = num_threads;
  out.wall_s = wall_s;
  out.ops = total_ops;
  out.qps = total_ops / wall_s;
  out.p50_us = pct(0.50);
  out.p99_us = pct(0.99);
  out.cpu_util_pct = util;
  out.offcpu_pct = std::max(0.0, 100.0 - util);
  out.rq_wait_ms = total_wait_ns * 1e-6;
  out.nvcsw_per_sec = nvcsw / wall_s;
  out.nivcsw_per_sec = nivcsw / wall_s;
  return out;
}

}  // namespace

int main(int argc, char** argv) {
  int work_iters = 2500;
  int duration_ms = 1200;
  for (int i = 1; i + 1 < argc; i += 2) {
    if (std::strcmp(argv[i], "--work-iters") == 0) {
      work_iters = std::atoi(argv[i + 1]);
    } else if (std::strcmp(argv[i], "--duration-ms") == 0) {
      duration_ms = std::atoi(argv[i + 1]);
    }
  }

  // Warmup
  (void)run_case(Mode::PassedCtxLocal, 4, work_iters, 200);

  std::cout << "mode,threads,qps,p50_us,p99_us,cpu_util_pct,offcpu_pct,nvcsw_per_sec,nivcsw_per_sec,rq_wait_ms\n";
  std::vector<int> thread_counts = {1, 4, 8, 16, 32, 64};
  std::vector<Mode> modes = {
      Mode::GlobalMutex,
      Mode::BiasedShardedRwLock,
      Mode::MixedShardedRwLock,
      Mode::PassedCtxLocal,
  };

  for (Mode m : modes) {
    for (int t : thread_counts) {
      BenchResult r = run_case(m, t, work_iters, duration_ms);
      std::cout << r.mode << "," << r.threads << ","
                << std::fixed << std::setprecision(1) << r.qps << ","
                << std::setprecision(2) << r.p50_us << "," << r.p99_us << ","
                << std::setprecision(1) << r.cpu_util_pct << "," << r.offcpu_pct << ","
                << std::setprecision(0) << r.nvcsw_per_sec << "," << r.nivcsw_per_sec << ","
                << std::setprecision(1) << r.rq_wait_ms << "\n"
                << std::flush;
    }
  }
  return 0;
}
