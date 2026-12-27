#!/usr/bin/env python3
"""Compare historical session gates with the current reviewed runtime gate.

The two historical arms are frozen independent classes. Neither inherits from
runtime code, so later changes to ``_SessionGate`` cannot alter a baseline. The
third arm imports the reviewed runtime class. Alternating adjacent pairs compare
it separately with each historical arm. This measures single-loop admission
under deliberate contention, without sockets, HTTP, or WebSocket work.
"""

import argparse
import asyncio
from collections import OrderedDict
import datetime
import hashlib
import inspect
import json
import os
from pathlib import Path
import platform
import statistics
import sys
import threading
import time

from chrome_client._python_impl.sessions import _SessionGate


class _CombinedLockGate(object):
    """Frozen pre-review gate: FIFO notifications scheduled under one lock."""

    __slots__ = ("_value", "_waiters", "_lock")

    def __init__(self, value):
        if value < 0:
            raise ValueError("Semaphore initial value must be >= 0")
        self._value = value
        self._waiters = OrderedDict()
        self._lock = threading.Lock()

    async def acquire(self, loop):
        with self._lock:
            if self._value:
                if not self._waiters:
                    self._value -= 1
                    return
                self._prune_waiters_locked()
                if not self._waiters:
                    self._value -= 1
                    return
            waiter = loop.create_future()
            self._waiters[waiter] = (loop, False)
            self._wake_waiter_locked()
        try:
            await waiter
        except BaseException:
            with self._lock:
                self._waiters.pop(waiter, None)
                self._wake_waiter_locked()
            raise
        with self._lock:
            self._waiters.pop(waiter, None)
            if self._value <= 0:
                raise RuntimeError("session gate wakeup without an available permit")
            self._value -= 1
            self._wake_waiter_locked()

    def _prune_waiters_locked(self):
        while self._waiters:
            waiter = next(iter(self._waiters))
            loop, _notified = self._waiters[waiter]
            if not waiter.cancelled() and not loop.is_closed():
                return
            self._waiters.pop(waiter, None)

    def _wake_waiter_locked(self):
        while self._value > 0:
            self._prune_waiters_locked()
            if not self._waiters:
                return
            waiter = next(iter(self._waiters))
            loop, notified = self._waiters[waiter]
            if notified or waiter.done():
                return
            self._waiters[waiter] = (loop, True)
            try:
                running = getattr(asyncio, "get_running_loop", None)
                current = running() if running is not None else None
            except RuntimeError:
                current = None
            if current is loop:
                waiter.set_result(None)
            else:
                try:
                    loop.call_soon_threadsafe(self._deliver, waiter)
                except RuntimeError:
                    self._waiters[waiter] = (loop, False)
                    if loop.is_closed():
                        self._waiters.pop(waiter, None)
                        continue
                    raise
            return

    def _deliver(self, waiter):
        with self._lock:
            entry = self._waiters.get(waiter)
            if entry is None:
                return
            if waiter.cancelled():
                self._waiters.pop(waiter, None)
            elif not waiter.done():
                waiter.set_result(None)
                return
            self._wake_waiter_locked()

    def release(self):
        with self._lock:
            self._value += 1
            self._wake_waiter_locked()


class _SplitLockGate(object):
    """Frozen old benchmark arm: release/reacquire before scheduling a waiter."""

    __slots__ = ("_value", "_waiters", "_lock")

    def __init__(self, value):
        if value < 0:
            raise ValueError("Semaphore initial value must be >= 0")
        self._value = value
        self._waiters = OrderedDict()
        self._lock = threading.Lock()

    async def acquire(self, loop):
        with self._lock:
            if self._value:
                if not self._waiters:
                    self._value -= 1
                    return
                self._prune_waiters_locked()
                if not self._waiters:
                    self._value -= 1
                    return
            waiter = loop.create_future()
            self._waiters[waiter] = (loop, False)
        self._wake()
        try:
            await waiter
        except BaseException:
            with self._lock:
                self._waiters.pop(waiter, None)
            self._wake()
            raise
        with self._lock:
            self._waiters.pop(waiter, None)
            if self._value <= 0:
                raise RuntimeError("session gate wakeup without an available permit")
            self._value -= 1
        self._wake()

    def _prune_waiters_locked(self):
        while self._waiters:
            waiter = next(iter(self._waiters))
            loop, _notified = self._waiters[waiter]
            if not waiter.cancelled() and not loop.is_closed():
                return
            self._waiters.pop(waiter, None)

    def _wake_waiter_locked(self):
        while self._value > 0:
            self._prune_waiters_locked()
            if not self._waiters:
                return
            waiter = next(iter(self._waiters))
            loop, notified = self._waiters[waiter]
            if notified or waiter.done():
                return
            self._waiters[waiter] = (loop, True)
            try:
                running = getattr(asyncio, "get_running_loop", None)
                current = running() if running is not None else None
            except RuntimeError:
                current = None
            if current is loop:
                waiter.set_result(None)
            else:
                try:
                    loop.call_soon_threadsafe(self._deliver, waiter)
                except RuntimeError:
                    self._waiters[waiter] = (loop, False)
                    if loop.is_closed():
                        self._waiters.pop(waiter, None)
                        continue
                    raise
            return

    def _wake(self):
        with self._lock:
            self._wake_waiter_locked()

    def _deliver(self, waiter):
        with self._lock:
            entry = self._waiters.get(waiter)
            if entry is None:
                return
            if waiter.cancelled():
                self._waiters.pop(waiter, None)
            elif not waiter.done():
                waiter.set_result(None)
                return
        self._wake()

    def release(self):
        with self._lock:
            self._value += 1
        self._wake()


ARMS = {
    "combined_lock": _CombinedLockGate,
    "split_lock": _SplitLockGate,
    "reviewed_gate": _SessionGate,
}


async def _trial(name, workers, iterations, capacity):
    gate = ARMS[name](capacity)
    loop = asyncio.get_running_loop()
    completed = 0
    active = 0
    peak_active = 0
    per_worker_completed = [0] * workers

    async def worker(index):
        nonlocal completed, active, peak_active
        for _ in range(iterations):
            await gate.acquire(loop)
            active += 1
            peak_active = max(peak_active, active)
            if not 0 <= gate._value <= capacity or active > capacity:
                raise RuntimeError("capacity invariant violated")
            try:
                # This is the old benchmark's deliberate contention point.
                await asyncio.sleep(0)
            finally:
                active -= 1
                gate.release()
                if not 0 <= gate._value <= capacity:
                    raise RuntimeError("available-permit invariant violated after release")
            completed += 1
            per_worker_completed[index] += 1

    cpu_started = time.process_time()
    started = time.perf_counter()
    await asyncio.gather(*(worker(index) for index in range(workers)))
    elapsed = time.perf_counter() - started
    cpu_elapsed = time.process_time() - cpu_started
    expected = workers * iterations
    if (completed != expected or any(value != iterations for value in per_worker_completed)
            or active != 0 or gate._value != capacity or gate._waiters):
        raise RuntimeError("gate did not finish every worker and restore its initial state")
    return {
        "arm": name,
        "elapsed_ms": round(elapsed * 1000, 6),
        "process_cpu_ms": round(cpu_elapsed * 1000, 6),
        "operations_per_second": round(expected / elapsed, 3),
        "completed": completed,
        "minimum_worker_completions": min(per_worker_completed),
        "maximum_worker_completions": max(per_worker_completed),
        "peak_active": peak_active,
        "final_active": active,
        "final_available_permits": gate._value,
        "final_waiter_buckets_or_waiters": len(gate._waiters),
    }


def _percent(new, baseline):
    return round((new / baseline - 1) * 100, 3)


async def _paired_workload(workers, iterations, capacity, pairs):
    # Every comparison has adjacent trials and alternates A/B and B/A. The two
    # comparison groups also reverse order on alternate rounds.
    comparisons = ("combined_lock", "split_lock")
    for name in ARMS:
        await _trial(name, workers, min(iterations, 10), capacity)
    rows = []
    samples = {name: [] for name in ARMS}
    paired = {name: [] for name in comparisons}
    for pair_index in range(pairs):
        baselines = comparisons if pair_index % 2 == 0 else comparisons[::-1]
        for baseline in baselines:
            names = (baseline, "reviewed_gate")
            if pair_index % 2:
                names = names[::-1]
            pair = []
            for name in names:
                observation = await _trial(name, workers, iterations, capacity)
                observation.update(pair_index=pair_index, comparison_baseline=baseline)
                pair.append(observation)
                samples[name].append(observation["elapsed_ms"])
                rows.append(observation)
            paired[baseline].append(pair)
    comparison_summary = {}
    for baseline, pair_rows in paired.items():
        baseline_samples, reviewed_samples, pair_changes = [], [], []
        for pair in pair_rows:
            by_arm = {row["arm"]: row["elapsed_ms"] for row in pair}
            baseline_samples.append(by_arm[baseline])
            reviewed_samples.append(by_arm["reviewed_gate"])
            pair_changes.append(_percent(by_arm["reviewed_gate"], by_arm[baseline]))
        baseline_median = statistics.median(baseline_samples)
        reviewed_median = statistics.median(reviewed_samples)
        comparison_summary[baseline] = {
            "baseline_median_ms": round(baseline_median, 6),
            "reviewed_median_ms": round(reviewed_median, 6),
            "reviewed_elapsed_change_percent": _percent(reviewed_median, baseline_median),
            "median_adjacent_pair_elapsed_change_percent": statistics.median(pair_changes),
            "adjacent_pair_elapsed_change_percent": pair_changes,
        }
    return {
        "workload": {
            "workers": workers,
            "iterations_per_worker": iterations,
            "capacity": capacity,
            "pairs_per_baseline": pairs,
            "reviewed_trials": 2 * pairs,
            "historical_trials_per_arm": pairs,
            "yield_while_holding_permit": True,
            "event_loops": 1,
            "pattern": "adjacent pairs, A/B then B/A; baseline groups reverse each round",
        },
        "median_ms": {name: round(statistics.median(values), 6)
                      for name, values in samples.items()},
        "comparisons": comparison_summary,
        "samples": rows,
        "invariants": {
            "status": "pass",
            "all_workers_completed_exact_iterations": True,
            "active_permits_never_above_capacity": True,
            "available_permits_within_zero_and_capacity_at_acquire_and_release": True,
            "all_trials_end_with_no_active_holders_and_no_waiters": True,
            "all_trials_restore_available_permits_to_capacity": True,
            "observed_peak_active": sorted(set(row["peak_active"] for row in rows)),
        },
    }


async def _run(args):
    runtime_source = inspect.getsource(_SessionGate).encode("utf-8")
    primary = await _paired_workload(args.workers, args.iterations, args.capacity, args.pairs)
    stress = None
    if args.stress_workers:
        stress = await _paired_workload(args.stress_workers, args.stress_iterations,
                                        args.capacity, args.pairs)
    if inspect.getsource(_SessionGate).encode("utf-8") != runtime_source:
        raise RuntimeError("runtime gate source changed during benchmark")
    return {
        "schema": 2,
        "recorded_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "environment": {
            "python": sys.version.split()[0],
            "implementation": platform.python_implementation(),
            "platform": platform.platform(),
            "logical_cpus": os.cpu_count(),
            "cpu_affinity": sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None,
        },
        "arms": {
            "combined_lock": "frozen pre-review FIFO notification/claim gate; scheduling under state lock",
            "split_lock": "frozen original benchmark reference; separate state mutation and scheduling lock sections",
            "reviewed_gate": "runtime _SessionGate imported from sessions.py; loop-bucketed notifications and claims",
        },
        "provenance": {
            "benchmark_path": "tools/bench-session-gate.py",
            "benchmark_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "runtime_class_path": "bindings/python/chrome_client/_python_impl/sessions.py::_SessionGate",
            "runtime_class_sha256": hashlib.sha256(runtime_source).hexdigest(),
            "historical_arms": "frozen from the pre-review combined-lock gate and initial split-lock benchmark; independent of runtime class",
            "historical_json_preserved": "docs/perf/session-gate-20261227.json",
        },
        "primary": primary,
        "shorter_512_worker_stress": stress,
        "scope": {
            "description": "local single-loop gate microbenchmark only; not end-to-end HTTP or WebSocket throughput",
            "timed_instrumentation": "identical active/completion counters and capacity checks in all arms",
            "no_claims": ["cross-loop stopped/closed-loop correctness", "task cancellation races",
                          "network or WebSocket throughput", "other machines, interpreters, or target platforms"],
            "comparison": "reviewed gate versus historical combined_lock is the primary comparison; historical JSON timings are not cross-run baselines",
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=128)
    parser.add_argument("--iterations", type=int, default=250)
    parser.add_argument("--capacity", type=int, default=8)
    parser.add_argument("--pairs", type=int, default=6)
    parser.add_argument("--stress-workers", type=int, default=512,
                        help="worker count for shorter paired stress; 0 disables it")
    parser.add_argument("--stress-iterations", type=int, default=50)
    args = parser.parse_args()
    if min(args.workers, args.iterations, args.capacity, args.pairs, args.stress_iterations) < 1:
        parser.error("workers, iterations, capacity, pairs and stress-iterations must be positive")
    if args.stress_workers < 0:
        parser.error("stress-workers must be non-negative")
    print(json.dumps(asyncio.run(_run(args)), indent=2))


if __name__ == "__main__":
    main()
