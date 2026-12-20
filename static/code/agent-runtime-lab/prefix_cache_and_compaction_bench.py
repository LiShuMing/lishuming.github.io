#!/usr/bin/env python3
"""Reproducible Agent Runtime Micro-Benchmark (zero external deps, Python 3.8+).

Quantifies two core engineering invariants in long-horizon Coding Agent runtimes:
  1. Prefix Cache Survival Across 40 Turns:
     - Layout A (Dynamic Head): mutating timestamp/status at prompt head breaks KV prefix every turn.
     - Layout B (Static/Dynamic Split + Append-Only): static prefix + append-only transcript maximizes KV hit rate.
     - Layout C (Split + Compact Boundary @ turn 20): periodic structured compaction bounds peak context while preserving high cumulative KV reuse.
  2. Concurrency-Safe Tool Batch Partitioning:
     - Serial execution vs. Read-Batch Parallel / Write-Barrier partitioning over realistic mixed tool batches.
"""

from __future__ import annotations

import concurrent.futures
import json
import statistics
import time
from dataclasses import dataclass


@dataclass
class TurnSpec:
    user_tokens: int
    assistant_tokens: int
    tool_output_tokens: int


def simulate_prefix_cache(turns: list[TurnSpec], static_sys_tokens: int = 3200, dyn_sys_tokens: int = 600) -> dict:
    """Exact token-prefix accounting modeling standard longest-common-prefix KV caching."""
    results = {}

    # Strategy 1: Dynamic header placed BEFORE static prompt (changes every turn -> 0 prefix cache reuse)
    total_in, cached_in, peak_ctx = 0, 0, 0
    hist = 0
    for t in turns:
        ctx = dyn_sys_tokens + static_sys_tokens + hist + t.user_tokens
        total_in += ctx
        cached_in += 0  # head mutated every turn
        peak_ctx = max(peak_ctx, ctx)
        hist += t.user_tokens + t.assistant_tokens + t.tool_output_tokens
    results["dynamic_head_mutating"] = {
        "total_input_tokens": total_in,
        "cached_tokens": cached_in,
        "uncached_prefill_tokens": total_in - cached_in,
        "cache_hit_pct": round(cached_in / total_in * 100.0, 2),
        "peak_context_tokens": peak_ctx,
    }

    # Strategy 2: Static/Dynamic boundary + append-only history (no compaction)
    total_in, cached_in, peak_ctx = 0, 0, 0
    prev_prefix = 0
    hist = 0
    for i, t in enumerate(turns):
        ctx = static_sys_tokens + dyn_sys_tokens + hist + t.user_tokens
        hit = prev_prefix if i > 0 else 0
        total_in += ctx
        cached_in += hit
        peak_ctx = max(peak_ctx, ctx)
        prev_prefix = static_sys_tokens + dyn_sys_tokens + hist + t.user_tokens
        hist += t.user_tokens + t.assistant_tokens + t.tool_output_tokens
    results["split_append_only"] = {
        "total_input_tokens": total_in,
        "cached_tokens": cached_in,
        "uncached_prefill_tokens": total_in - cached_in,
        "cache_hit_pct": round(cached_in / total_in * 100.0, 2),
        "peak_context_tokens": peak_ctx,
    }

    # Strategy 3: Sliding-window truncation every turn once > 24k tokens (drops oldest turn -> breaks KV prefix every turn!)
    total_in, cached_in, peak_ctx = 0, 0, 0
    window_turns: list[int] = []
    limit = 24000
    prev_dropped = False
    prev_prefix = 0
    for i, t in enumerate(turns):
        dropped = False
        while static_sys_tokens + dyn_sys_tokens + sum(window_turns) + t.user_tokens > limit and window_turns:
            window_turns.pop(0)
            dropped = True
        ctx = static_sys_tokens + dyn_sys_tokens + sum(window_turns) + t.user_tokens
        # If oldest history dropped, only static+dyn prefix survives; history prefix invalidated!
        if i == 0:
            hit = 0
        elif dropped:
            hit = static_sys_tokens + dyn_sys_tokens
        else:
            hit = prev_prefix
        total_in += ctx
        cached_in += hit
        peak_ctx = max(peak_ctx, ctx)
        prev_prefix = ctx
        prev_dropped = dropped
        window_turns.append(t.user_tokens + t.assistant_tokens + t.tool_output_tokens)
    results["sliding_window_drop_head"] = {
        "total_input_tokens": total_in,
        "cached_tokens": cached_in,
        "uncached_prefill_tokens": total_in - cached_in,
        "cache_hit_pct": round(cached_in / total_in * 100.0, 2),
        "peak_context_tokens": peak_ctx,
    }

    # Strategy 4: Structured Compact Boundary (triggers only when context > 24k; summarizes old prefix into 1.8k summary, keeps last 3 turns)
    total_in, cached_in, peak_ctx = 0, 0, 0
    hist_blocks: list[int] = []
    prev_prefix = 0
    compactions = 0
    for i, t in enumerate(turns):
        compacted_this_turn = False
        if static_sys_tokens + dyn_sys_tokens + sum(hist_blocks) + t.user_tokens > limit:
            tail = hist_blocks[-3:] if len(hist_blocks) >= 3 else hist_blocks
            hist_blocks = [1800] + tail  # compact_boundary + structured summary + recent 3 turns
            compacted_this_turn = True
            compactions += 1
        ctx = static_sys_tokens + dyn_sys_tokens + sum(hist_blocks) + t.user_tokens
        if i == 0:
            hit = 0
        elif compacted_this_turn:
            # Static + dynamic system prompt still cached; compacted transcript rebuilds once
            hit = static_sys_tokens + dyn_sys_tokens
        else:
            hit = prev_prefix
        total_in += ctx
        cached_in += hit
        peak_ctx = max(peak_ctx, ctx)
        prev_prefix = ctx
        hist_blocks.append(t.user_tokens + t.assistant_tokens + t.tool_output_tokens)
    results["compact_boundary_reset"] = {
        "total_input_tokens": total_in,
        "cached_tokens": cached_in,
        "uncached_prefill_tokens": total_in - cached_in,
        "cache_hit_pct": round(cached_in / total_in * 100.0, 2),
        "peak_context_tokens": peak_ctx,
        "compactions": compactions,
    }

    return results


def benchmark_tool_partitioning(rounds: int = 12) -> dict:
    """Measure real wall-clock latency of serial vs. concurrency-safe partitioned tool batches."""
    # Realistic agent turn calling 6 read-only tools (Read/Grep/Glob) + 1 mutating Edit + 2 read verifications + 1 Bash test
    batch = [
        ("Read", True, 0.018),
        ("Grep", True, 0.025),
        ("Glob", True, 0.014),
        ("Read", True, 0.022),
        ("Read", True, 0.019),
        ("Grep", True, 0.028),
        ("Edit", False, 0.015),
        ("Read", True, 0.016),
        ("Grep", True, 0.020),
        ("Bash", False, 0.035),
    ]

    def exec_tool(delay_s: float) -> float:
        t0 = time.perf_counter()
        time.sleep(delay_s)
        return time.perf_counter() - t0

    def partition(calls):
        groups = []
        cur_read = []
        for item in calls:
            if item[1]:
                cur_read.append(item)
            else:
                if cur_read:
                    groups.append(("parallel_read", cur_read))
                    cur_read = []
                groups.append(("serial_write", [item]))
        if cur_read:
            groups.append(("parallel_read", cur_read))
        return groups

    serial_ms = []
    partitioned_ms = []
    groups = partition(batch)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for _ in range(rounds):
            t0 = time.perf_counter()
            for _, _, d in batch:
                exec_tool(d)
            serial_ms.append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            for kind, items in groups:
                if kind == "parallel_read":
                    futs = [pool.submit(exec_tool, d) for _, _, d in items]
                    for f in futs:
                        f.result()
                else:
                    for _, _, d in items:
                        exec_tool(d)
            partitioned_ms.append((time.perf_counter() - t0) * 1000.0)

    s_med = statistics.median(serial_ms)
    p_med = statistics.median(partitioned_ms)
    return {
        "batch_calls": len(batch),
        "read_calls": sum(1 for x in batch if x[1]),
        "write_calls": sum(1 for x in batch if not x[1]),
        "partitions": len(groups),
        "serial_median_ms": round(s_med, 2),
        "partitioned_median_ms": round(p_med, 2),
        "speedup": round(s_med / p_med, 2),
        "serial_p95_ms": round(sorted(serial_ms)[int(0.95 * len(serial_ms))], 2),
        "partitioned_p95_ms": round(sorted(partitioned_ms)[int(0.95 * len(partitioned_ms))], 2),
    }


def main() -> None:
    # 40-turn realistic coding session (tool outputs average ~1,100 tokens)
    turns = [
        TurnSpec(
            user_tokens=180 if i == 0 else 60,
            assistant_tokens=220 + (i % 4) * 45,
            tool_output_tokens=900 + (i % 5) * 240,
        )
        for i in range(40)
    ]
    out = {
        "prefix_cache_40_turns": simulate_prefix_cache(turns),
        "tool_partitioning_wallclock": benchmark_tool_partitioning(),
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
