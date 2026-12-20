#!/usr/bin/env python3
"""
Reproducible micro-benchmarks for Coding Agent Runtime horizontal scaling & latency hiding:
  1. Streaming Tool Execution vs. Wait-for-End Waterfall (real asyncio wall-clock execution)
  2. Multi-Agent Fan-Out: Byte-Identical Fork KV Sharing vs. Prefix-Broken Fork vs. Cold Delegate
  3. Deferred MCP Tool Discovery (ToolSearch) vs. Eager Full-Schema Injection (N = 5..200 tools)

Zero third-party dependencies (Python 3.8+). Run:
  python3 static/code/agent-runtime-lab/streaming_multiagent_mcp_bench.py
  python3 static/code/agent-runtime-lab/streaming_multiagent_mcp_bench.py --json-out results.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from dataclasses import dataclass
from typing import Dict, List, Tuple


# ---------------------------------------------------------------------------
# Benchmark 1: Streaming Tool Execution vs. Wait-for-End Waterfall (asyncio)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class StreamedToolCall:
    call_id: str
    name: str
    is_read_only: bool
    emit_tokens: int        # tokens emitted by LLM for this tool_use JSON block
    exec_latency_ms: float  # realistic host tool execution time (I/O / grep / build)
    fail_fast: bool = False


async def sleep_until(deadline: float) -> None:
    rem = deadline - time.perf_counter()
    if rem > 0:
        await asyncio.sleep(rem)


async def run_waterfall_turn(
    calls: List[StreamedToolCall],
    ms_per_token: float,
    pre_tool_tokens: int,
    read_parallel: bool = True,
) -> Tuple[float, Dict[str, float]]:
    """Wait until LLM finishes full stream, then execute tools (serial or read-parallel)."""
    t0 = time.perf_counter()
    total_tokens = pre_tool_tokens + sum(c.emit_tokens for c in calls)
    await sleep_until(t0 + (total_tokens * ms_per_token) / 1000.0)
    stream_done_ms = (time.perf_counter() - t0) * 1000.0

    # Partition into contiguous read-only batches separated by write barriers
    batches: List[List[StreamedToolCall]] = []
    if not read_parallel:
        batches = [[c] for c in calls]
    else:
        for c in calls:
            if c.is_read_only and batches and batches[-1][0].is_read_only:
                batches[-1].append(c)
            else:
                batches.append([c])

    for batch in batches:
        await asyncio.gather(*(asyncio.sleep(c.exec_latency_ms / 1000.0) for c in batch))

    total_ms = (time.perf_counter() - t0) * 1000.0
    return total_ms, {
        "stream_ms": stream_done_ms,
        "post_stream_tool_ms": total_ms - stream_done_ms,
    }


async def run_streaming_turn(
    calls: List[StreamedToolCall],
    ms_per_token: float,
    pre_tool_tokens: int,
) -> Tuple[float, Dict[str, float]]:
    """
    Overlap LLM token streaming with eager concurrency-safe tool execution:
      - As soon as a read-only tool_use block finishes streaming, dispatch it immediately
        unless a prior write barrier is still pending/running.
      - When a mutating tool arrives, wait for all prior in-flight tools (write barrier),
        execute it exclusively, and hold subsequent tools behind it until it completes.
      - Results are collected in original call_id order (protocol invariant).
    """
    t0 = time.perf_counter()
    emitted_tokens = pre_tool_tokens
    await sleep_until(t0 + (emitted_tokens * ms_per_token) / 1000.0)

    # Track tasks in submission order; enforce read/write causality with an async lock/barrier
    in_flight_readers: List[asyncio.Task] = []
    pending_write_chain: asyncio.Task | None = None
    all_tasks: List[Tuple[str, asyncio.Task]] = []

    async def _run_read(call: StreamedToolCall, wait_for: asyncio.Task | None) -> str:
        if wait_for is not None:
            await wait_for
        await asyncio.sleep(call.exec_latency_ms / 1000.0)
        return f"ok:{call.call_id}"

    async def _run_write(
        call: StreamedToolCall,
        wait_readers: List[asyncio.Task],
        wait_write: asyncio.Task | None,
    ) -> str:
        if wait_write is not None:
            await wait_write
        if wait_readers:
            await asyncio.gather(*wait_readers)
        await asyncio.sleep(call.exec_latency_ms / 1000.0)
        return f"ok:{call.call_id}"

    for call in calls:
        # Simulate LLM streaming this tool_use JSON block with cumulative deadline (no timer drift)
        emitted_tokens += call.emit_tokens
        await sleep_until(t0 + (emitted_tokens * ms_per_token) / 1000.0)
        if call.is_read_only:
            task = asyncio.create_task(_run_read(call, pending_write_chain))
            in_flight_readers.append(task)
            all_tasks.append((call.call_id, task))
        else:
            readers_snapshot = list(in_flight_readers)
            in_flight_readers.clear()
            prev_write = pending_write_chain
            task = asyncio.create_task(_run_write(call, readers_snapshot, prev_write))
            pending_write_chain = task
            all_tasks.append((call.call_id, task))

    stream_done_ms = (time.perf_counter() - t0) * 1000.0

    # Collect in original call_id order
    ordered_results = []
    for cid, task in all_tasks:
        ordered_results.append((cid, await task))
    assert [cid for cid, _ in ordered_results] == [c.call_id for c in calls]

    total_ms = (time.perf_counter() - t0) * 1000.0
    return total_ms, {
        "stream_ms": stream_done_ms,
        "post_stream_tool_ms": max(0.0, total_ms - stream_done_ms),
    }


def benchmark_streaming_execution(repeats: int = 5) -> Dict[str, object]:
    """
    Three realistic Coding Agent turn shapes (scaled 15x faster than wall-clock seconds for crisp
    ~5s local reproduction while keeping every asyncio sleep >= 10 ms; 1 sim-ms = 15 real-ms,
    equivalent to 18 ms/token (~55 tok/s) and 150-800 ms tool I/O latencies):
      - uniform_5_reads:          5 similar-latency Read/Grep/Glob calls (bounded by last tool)
      - slow_head_grep_4_reads:   1 slow 800 ms Grep/Search first + 4 fast 150 ms Reads
      - mixed_read_write_verify:  4 Reads -> 1 Edit write barrier -> 2 Read verifications
    """
    scale = 15.0
    ms_per_tok_sim = 18.0 / scale  # 1.2 ms/tok in sim => 18 ms/tok (~55 tok/s) real equivalent
    pre_tokens = 30

    workloads = {
        "uniform_5_reads": [
            StreamedToolCall("t1", "Grep", True, 34, 240.0 / scale),
            StreamedToolCall("t2", "Read", True, 30, 180.0 / scale),
            StreamedToolCall("t3", "Read", True, 32, 210.0 / scale),
            StreamedToolCall("t4", "Glob", True, 26, 150.0 / scale),
            StreamedToolCall("t5", "Read", True, 30, 190.0 / scale),
        ],
        "slow_head_grep_4_reads": [
            StreamedToolCall("t1", "Grep", True, 36, 800.0 / scale),
            StreamedToolCall("t2", "Read", True, 28, 160.0 / scale),
            StreamedToolCall("t3", "Read", True, 28, 150.0 / scale),
            StreamedToolCall("t4", "Read", True, 28, 150.0 / scale),
            StreamedToolCall("t5", "Read", True, 28, 160.0 / scale),
        ],
        "mixed_read_write_verify": [
            StreamedToolCall("t1", "Grep", True, 32, 220.0 / scale),
            StreamedToolCall("t2", "Read", True, 28, 180.0 / scale),
            StreamedToolCall("t3", "Read", True, 28, 170.0 / scale),
            StreamedToolCall("t4", "Read", True, 28, 160.0 / scale),
            StreamedToolCall("t5", "Edit", False, 55, 190.0 / scale),
            StreamedToolCall("t6", "Read", True, 26, 150.0 / scale),
            StreamedToolCall("t7", "Grep", True, 28, 160.0 / scale),
        ],
    }

    async def _run_all() -> Dict[str, object]:
        out: Dict[str, object] = {}
        for name, calls in workloads.items():
            serial_tot, wf_par_tot, stream_tot = [], [], []
            wf_post, stream_post = [], []
            stream_only = []
            for _ in range(repeats):
                t_ser, _ = await run_waterfall_turn(calls, ms_per_tok_sim, pre_tokens, read_parallel=False)
                t_wf, d_wf = await run_waterfall_turn(calls, ms_per_tok_sim, pre_tokens, read_parallel=True)
                t_st, d_st = await run_streaming_turn(calls, ms_per_tok_sim, pre_tokens)
                serial_tot.append(t_ser * scale)
                wf_par_tot.append(t_wf * scale)
                stream_tot.append(t_st * scale)
                wf_post.append(d_wf["post_stream_tool_ms"] * scale)
                stream_post.append(d_st["post_stream_tool_ms"] * scale)
                stream_only.append(d_st["stream_ms"] * scale)

            med_ser = statistics.median(serial_tot)
            med_wf = statistics.median(wf_par_tot)
            med_st = statistics.median(stream_tot)
            med_wf_post = statistics.median(wf_post)
            med_st_post = statistics.median(stream_post)
            out[name] = {
                "tool_count": len(calls),
                "stream_time_ms": round(statistics.median(stream_only), 1),
                "waterfall_serial_ms": round(med_ser, 1),
                "waterfall_parallel_ms": round(med_wf, 1),
                "streaming_pipeline_ms": round(med_st, 1),
                "waterfall_post_stream_tail_ms": round(med_wf_post, 1),
                "streaming_post_stream_tail_ms": round(med_st_post, 1),
                "post_stream_tail_reduction_pct": round((1.0 - med_st_post / med_wf_post) * 100.0, 1),
                "speedup_vs_serial": round(med_ser / med_st, 2),
                "speedup_vs_waterfall_parallel": round(med_wf / med_st, 2),
            }
        return out

    return asyncio.run(_run_all())


# ---------------------------------------------------------------------------
# Benchmark 2: Multi-Agent Topology & Byte-Identical Fork KV Prefix Sharing
# ---------------------------------------------------------------------------
def longest_common_prefix_len(a: List[str], b: List[str]) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def make_block_tokens(prefix: str, token_count: int, block_size: int = 16) -> List[str]:
    """Represent KV cache blocks (16 tokens/block, matching vLLM/SGLang paged blocks)."""
    n_blocks = max(1, token_count // block_size)
    return [f"{prefix}:b{i}" for i in range(n_blocks)]


def benchmark_multiagent_kv_sharing() -> Dict[str, object]:
    """
    Model a K-worker fan-out (K = 1, 2, 4, 8, 12, 16) launched after a parent session has
    accumulated 40,000 tokens (4,000 static system/tools + 36,000 codebase investigation history).
    Each worker executes 4 turns of its assigned slice (+1,200 new tokens/turn).

    Compare 4 topologies (exact 16-token KV block Longest Common Prefix against shared pool):
      1. fork_byte_identical:
         All K workers inherit the exact byte-identical 40,000-token parent block sequence;
         worker-specific task slice (400 tokens) is appended strictly AFTER the shared prefix.
         Parent prefix is already hot in the inference pool's KV cache.
      2. fork_broken_prefix:
         Anti-pattern: runtime injects a 200-token worker role header BEFORE the shared history
         (e.g., mutating System Prompt per worker). Destroys cross-worker KV sharing for all 36K history!
      3. delegate_cold_fresh:
         Each worker starts with a clean 4,000-token shared static system prefix + 1,200-token
         distilled task brief, but must spend 2 extra discovery turns (+4,500 tokens each)
         re-reading context the parent already had.
      4. coordinator_mailbox_parent_growth:
         Also track parent context bloat: raw tool outputs pushed to parent vs. 600-token
         distilled worker summaries returned over mailbox.
    """
    block_size = 16
    cached_cost_factor = 0.10  # standard 10x cheaper cached input (Anthropic/OpenAI/vLLM prefill)

    static_sys = make_block_tokens("sys_static", 4000, block_size)
    parent_hist = make_block_tokens("parent_hist", 36000, block_size)
    parent_full = static_sys + parent_hist  # 40,000 tokens (2,500 blocks), hot in KV pool

    worker_counts = [1, 2, 4, 8, 12, 16]
    rows = []

    for k in worker_counts:
        # --- Mode A: Byte-Identical Fork (KV cache pool initialized with parent_full) ---
        pool_a: List[List[str]] = [parent_full]
        uncached_a = 0
        cached_a = 0
        total_in_a = 0
        for w in range(k):
            seq = list(parent_full) + make_block_tokens(f"fork_task_{w}", 400, block_size)
            for turn in range(4):
                if turn > 0:
                    seq = seq + make_block_tokens(f"fork_w{w}_t{turn}", 1200, block_size)
                lcp = max(longest_common_prefix_len(seq, p) for p in pool_a)
                c_tok = lcp * block_size
                u_tok = (len(seq) - lcp) * block_size
                cached_a += c_tok
                uncached_a += u_tok
                total_in_a += c_tok + u_tok
                pool_a.append(list(seq))

        # --- Mode B: Broken-Prefix Fork (per-worker role mutated right after static_sys? Even worse: at index 0!) ---
        # Realistic bug: injecting "You are worker-w..." into System Prompt after 800-token fixed preamble
        preamble = static_sys[:50]  # 800 tokens
        rest_sys = static_sys[50:]  # 3,200 tokens
        pool_b: List[List[str]] = [parent_full]
        uncached_b = 0
        cached_b = 0
        total_in_b = 0
        for w in range(k):
            role_hdr = make_block_tokens(f"worker_role_hdr_{w}", 208, block_size)
            seq = (
                list(preamble)
                + role_hdr
                + list(rest_sys)
                + list(parent_hist)
                + make_block_tokens(f"fork_task_{w}", 400, block_size)
            )
            for turn in range(4):
                if turn > 0:
                    seq = seq + make_block_tokens(f"broken_w{w}_t{turn}", 1200, block_size)
                lcp = max(longest_common_prefix_len(seq, p) for p in pool_b)
                c_tok = lcp * block_size
                u_tok = (len(seq) - lcp) * block_size
                cached_b += c_tok
                uncached_b += u_tok
                total_in_b += c_tok + u_tok
                pool_b.append(list(seq))

        # --- Mode C: Clean Delegate (shares static_sys only; concise 1,200-tok brief + 2 discovery turns of 4,500 tok) ---
        pool_c: List[List[str]] = [static_sys]
        uncached_c = 0
        cached_c = 0
        total_in_c = 0
        for w in range(k):
            seq = list(static_sys) + make_block_tokens(f"delegate_brief_{w}", 1200, block_size)
            turn_deltas = [0, 4500, 4500, 1200, 1200, 1200]  # 2 extra discovery turns + 4 work turns
            for t_idx, delta in enumerate(turn_deltas):
                if delta > 0:
                    seq = seq + make_block_tokens(f"del_w{w}_t{t_idx}", delta, block_size)
                lcp = max(longest_common_prefix_len(seq, p) for p in pool_c)
                c_tok = lcp * block_size
                u_tok = (len(seq) - lcp) * block_size
                cached_c += c_tok
                uncached_c += u_tok
                total_in_c += c_tok + u_tok
                pool_c.append(list(seq))

        def eff_cost(uncached: int, cached: int) -> float:
            return round((uncached + cached * cached_cost_factor) / 1000.0, 1)

        rows.append({
            "workers": k,
            "fork_identical_uncached_k": round(uncached_a / 1000.0, 1),
            "fork_identical_hit_pct": round((cached_a / total_in_a) * 100.0, 2),
            "fork_identical_eff_cost_k": eff_cost(uncached_a, cached_a),
            "fork_broken_uncached_k": round(uncached_b / 1000.0, 1),
            "fork_broken_hit_pct": round((cached_b / total_in_b) * 100.0, 2),
            "fork_broken_eff_cost_k": eff_cost(uncached_b, cached_b),
            "delegate_cold_uncached_k": round(uncached_c / 1000.0, 1),
            "delegate_cold_hit_pct": round((cached_c / total_in_c) * 100.0, 2),
            "delegate_cold_eff_cost_k": eff_cost(uncached_c, cached_c),
            "broken_vs_identical_uncached_ratio": round(uncached_b / uncached_a, 2),
            "parent_bloat_inline_raw_k": round(40.0 + k * 4 * 1.2, 1),
            "parent_bloat_mailbox_distilled_k": round(40.0 + k * 0.6, 1),
        })

    # Also compute turn-horizon crossover at K = 8 workers (2, 4, 8, 12, 16 work turns/worker)
    horizon_rows = []
    for work_turns in [2, 4, 8, 12, 16]:
        # Fork identical (8 workers, work_turns each)
        pool_f: List[List[str]] = [parent_full]
        u_f = c_f = 0
        for w in range(8):
            seq = list(parent_full) + make_block_tokens(f"hf_{w}", 400, block_size)
            for t in range(work_turns):
                if t > 0:
                    seq = seq + make_block_tokens(f"hf_{w}_{t}", 1200, block_size)
                lcp = max(longest_common_prefix_len(seq, p) for p in pool_f)
                c_f += lcp * block_size
                u_f += (len(seq) - lcp) * block_size
                pool_f.append(list(seq))
        # Clean delegate (8 workers, 2 discovery turns + work_turns)
        pool_d: List[List[str]] = [static_sys]
        u_d = c_d = 0
        for w in range(8):
            seq = list(static_sys) + make_block_tokens(f"hd_{w}", 1200, block_size)
            deltas = [0, 4500, 4500] + [1200] * (work_turns - 1)
            for idx, delta in enumerate(deltas):
                if delta > 0:
                    seq = seq + make_block_tokens(f"hd_{w}_{idx}", delta, block_size)
                lcp = max(longest_common_prefix_len(seq, p) for p in pool_d)
                c_d += lcp * block_size
                u_d += (len(seq) - lcp) * block_size
                pool_d.append(list(seq))
        horizon_rows.append({
            "work_turns_per_worker": work_turns,
            "fork_eff_cost_k": round((u_f + c_f * cached_cost_factor) / 1000.0, 1),
            "fork_hit_pct": round((c_f / (c_f + u_f)) * 100.0, 2),
            "delegate_eff_cost_k": round((u_d + c_d * cached_cost_factor) / 1000.0, 1),
            "delegate_hit_pct": round((c_d / (c_d + u_d)) * 100.0, 2),
            "fork_uncached_k": round(u_f / 1000.0, 1),
            "delegate_uncached_k": round(u_d / 1000.0, 1),
        })

    return {
        "parent_prefix_tokens": len(parent_full) * block_size,
        "static_sys_tokens": len(static_sys) * block_size,
        "cached_cost_factor": cached_cost_factor,
        "scaling": rows,
        "horizon_k8": horizon_rows,
    }


# ---------------------------------------------------------------------------
# Benchmark 3: Deferred MCP Tool Discovery (ToolSearch) vs. Eager Full Injection
# ---------------------------------------------------------------------------
def benchmark_deferred_mcp_discovery() -> Dict[str, object]:
    """
    Model a Coding Agent with 8 always-on core local tools + N external MCP tools
    (N = 5, 10, 20, 40, 60, 100, 150, 200).
    Realistic JSON Schema sizes (measured from typical GitHub/SQL/Docs/Calendar MCP servers):
      - Core always-on tool full schema: 260 tokens/tool (8 tools = 2,080 tokens)
      - External MCP tool full schema:   310 tokens/tool
      - Compact deferred index line:      18 tokens/tool ("server.tool_name: 1-line summary")
      - ToolSearch meta-tool schema:     240 tokens
      - On-demand loaded tools in a 20-turn session: k_used = min(N, 5) tools,
        loaded progressively across turns 1..6 via ToolSearch (placed AFTER static prefix
        boundary as tool_result so existing KV cache is NOT invalidated!).
    """
    core_tools = 8
    core_tok = core_tools * 260
    mcp_full_tok = 310
    mcp_stub_tok = 18
    tool_search_meta_tok = 240
    session_turns = 20
    # Assume 200K total context window
    window_budget = 200_000

    tool_counts = [5, 10, 20, 40, 60, 100, 150, 200]
    rows = []
    for n in tool_counts:
        k_used = min(n, 5)

        # Eager: all N MCP full schemas injected in Turn-1 System Prompt
        eager_baseline_tok = core_tok + n * mcp_full_tok
        # Cumulative tool-schema footprint paid across 20 turns (in context window)
        eager_cum_20t_tok = eager_baseline_tok * session_turns

        # Deferred: core tools + ToolSearch meta-tool + compact 1-line stubs for N tools
        # Plus on-demand loading of k_used tools (each ~310 schema + ~60 search overhead)
        # Note: turn 1 pays baseline stubs; k_used schemas load by turn 3 on average (active for 18 turns)
        deferred_baseline_tok = core_tok + tool_search_meta_tok + n * mcp_stub_tok
        deferred_active_peak_tok = deferred_baseline_tok + k_used * (mcp_full_tok + 60)
        deferred_cum_20t_tok = (
            deferred_baseline_tok * session_turns + k_used * (mcp_full_tok + 60) * 18
        )

        # Turn-1 cold prefill tokens attributable purely to tool definitions
        turn1_saving_pct = (1.0 - deferred_baseline_tok / eager_baseline_tok) * 100.0
        peak_saving_pct = (1.0 - deferred_active_peak_tok / eager_baseline_tok) * 100.0

        rows.append({
            "mcp_tools": n,
            "used_tools": k_used,
            "eager_baseline_tokens": eager_baseline_tok,
            "deferred_baseline_tokens": deferred_baseline_tok,
            "deferred_peak_tokens": deferred_active_peak_tok,
            "eager_window_pct_200k": round((eager_baseline_tok / window_budget) * 100.0, 2),
            "deferred_window_pct_200k": round((deferred_active_peak_tok / window_budget) * 100.0, 2),
            "turn1_saving_pct": round(turn1_saving_pct, 1),
            "peak_saving_pct": round(peak_saving_pct, 1),
            "eager_cum_20t_k": round(eager_cum_20t_tok / 1000.0, 1),
            "deferred_cum_20t_k": round(deferred_cum_20t_tok / 1000.0, 1),
        })

    return {
        "core_tools": core_tools,
        "mcp_full_schema_tokens": mcp_full_tok,
        "mcp_stub_tokens": mcp_stub_tok,
        "tool_search_meta_tokens": tool_search_meta_tok,
        "rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Coding Agent Part-2 micro-benchmarks")
    parser.add_argument("--json-out", type=str, default="", help="Optional path to save JSON")
    args = parser.parse_args()

    results = {
        "exp1_streaming_tools": benchmark_streaming_execution(),
        "exp2_multiagent_kv": benchmark_multiagent_kv_sharing(),
        "exp3_deferred_mcp": benchmark_deferred_mcp_discovery(),
    }

    print("=== Exp 1: Streaming Tool Execution vs. Waterfall (ms, 55 tok/s equiv) ===")
    for name, d in results["exp1_streaming_tools"].items():
        print(
            f"  {name:24s} | stream={d['stream_time_ms']:6.1f} | "
            f"wf_serial={d['waterfall_serial_ms']:6.1f} | "
            f"wf_parallel={d['waterfall_parallel_ms']:6.1f} | "
            f"streaming={d['streaming_pipeline_ms']:6.1f} | "
            f"tail_cut={d['post_stream_tail_reduction_pct']:5.1f}% | "
            f"speedup_vs_ser={d['speedup_vs_serial']:.2f}x"
        )

    print("\n=== Exp 2: Multi-Agent Fan-Out KV Sharing (40K parent prefix, 4 turns/worker) ===")
    for r in results["exp2_multiagent_kv"]["scaling"]:
        print(
            f"  K={r['workers']:2d} | fork_id_uncached={r['fork_identical_uncached_k']:6.1f}K "
            f"(hit {r['fork_identical_hit_pct']:5.2f}%, eff {r['fork_identical_eff_cost_k']:5.1f}K) | "
            f"fork_broken_uncached={r['fork_broken_uncached_k']:6.1f}K "
            f"({r['broken_vs_identical_uncached_ratio']:4.2f}x worse) | "
            f"delegate_cold_uncached={r['delegate_cold_uncached_k']:6.1f}K "
            f"(eff {r['delegate_cold_eff_cost_k']:5.1f}K) | "
            f"parent_ctx raw={r['parent_bloat_inline_raw_k']:5.1f}K vs mailbox={r['parent_bloat_mailbox_distilled_k']:4.1f}K"
        )

    print("\n=== Exp 2b: Fork vs. Delegate Turn-Horizon Crossover (K=8 workers, 40K parent) ===")
    for h in results["exp2_multiagent_kv"]["horizon_k8"]:
        print(
            f"  turns={h['work_turns_per_worker']:2d} | "
            f"fork_eff={h['fork_eff_cost_k']:6.1f}K (hit {h['fork_hit_pct']:5.2f}%, uncached {h['fork_uncached_k']:5.1f}K) | "
            f"delegate_eff={h['delegate_eff_cost_k']:6.1f}K (hit {h['delegate_hit_pct']:5.2f}%, uncached {h['delegate_uncached_k']:5.1f}K)"
        )

    print("\n=== Exp 3: Deferred MCP Tool Discovery (N external MCP tools, 200K window) ===")
    for r in results["exp3_deferred_mcp"]["rows"]:
        print(
            f"  N={r['mcp_tools']:3d} | eager={r['eager_baseline_tokens']:6d} tok "
            f"({r['eager_window_pct_200k']:5.2f}%) | "
            f"deferred_base={r['deferred_baseline_tokens']:5d} tok | "
            f"deferred_peak={r['deferred_peak_tokens']:5d} tok "
            f"({r['deferred_window_pct_200k']:4.2f}%) | "
            f"peak_saving={r['peak_saving_pct']:5.1f}%"
        )

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(results, fh, ensure_ascii=False, indent=2)
        print(f"\nSaved JSON -> {args.json_out}")


if __name__ == "__main__":
    main()
