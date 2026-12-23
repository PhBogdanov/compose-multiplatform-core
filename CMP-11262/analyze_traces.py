#!/usr/bin/env python3
"""Parallel analyzer for Apple xctrace Metal System Trace & Animation Hitches bundles (CMP-11262).

Applies a single consistent steady-state time window [start_s, end_s) (default [0.5, 5.5) seconds)
across all exported xctrace schemas, reports device thermal state, separates Vertex+Fragment GPU
work from Compute, and breaks GPU time down by process (MetalBench vs backboardd).
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import os
import re
import statistics
import subprocess
import sys
import xml.etree.ElementTree as ET


def export_table(trace_path: str, schema: str) -> list[dict[str, str]]:
    cmd = [
        "xcrun", "xctrace", "export",
        "--input", trace_path,
        "--xpath", f'/trace-toc/run[@number="1"]/data/table[@schema="{schema}"]',
    ]
    out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL)
    root = ET.fromstring(out)
    node = root.find("node")
    if node is None:
        return []
    schema_el = node.find("schema")
    if schema_el is None:
        return []
    cols = [c.findtext("mnemonic") or f"col{i}" for i, c in enumerate(schema_el.findall("col"))]
    id_map: dict[str, tuple[str, str]] = {}
    rows: list[dict[str, str]] = []
    for row_el in node.findall("row"):
        rec: dict[str, str] = {}
        for col_name, cell in zip(cols, list(row_el)):
            ref = cell.attrib.get("ref")
            if ref is not None and ref in id_map:
                raw, fmt = id_map[ref]
            else:
                raw = (cell.text or "").strip()
                fmt = cell.attrib.get("fmt", raw)
                cid = cell.attrib.get("id")
                if cid is not None:
                    id_map[cid] = (raw, fmt)
            rec[col_name] = raw
            rec[f"{col_name}__fmt"] = fmt
        rows.append(rec)
    return rows


def pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return s[idx]


def in_win(row: dict[str, str], key: str, start_ns: int, end_ns: int) -> bool:
    raw = row.get(key) or ""
    if not raw.lstrip("-").isdigit():
        return False
    ts = int(raw)
    return start_ns <= ts < end_ns


def thermal_summary(trace_path: str) -> list[tuple[str, float]]:
    rows = export_table(trace_path, "device-thermal-state-intervals")
    out: list[tuple[str, float]] = []
    for r in rows:
        state = r.get("thermal-state__fmt") or r.get("state__fmt") or r.get("thermal-state") or "Unknown"
        t_s = round(int(r.get("start") or 0) / 1e9, 2) if (r.get("start") or "").isdigit() else 0.0
        if not out or out[-1][0] != state:
            out.append((state, t_s))
    return out


def fmt_stats(vals: list[float]) -> str:
    return (
        f"n={len(vals)} avg={statistics.mean(vals):.2f} "
        f"med={statistics.median(vals):.2f} p95={pct(vals, 95):.2f} max={max(vals):.2f}"
    )


def extract_gpu_process(r: dict[str, str]) -> str:
    p = (r.get("process__fmt") or "").strip()
    if p:
        return re.sub(r"\s*\(\d+\)\s*$", "", p)
    lbl = r.get("event-label__fmt") or ""
    m = re.search(r"\(([A-Za-z0-9_.-]+)\s+\(\d+\)\)", lbl)
    if m:
        return m.group(1)
    return "unknown"


def analyze_mst(trace_path: str, start_ns: int, end_ns: int) -> str:
    lines: list[str] = []
    name = os.path.basename(trace_path)
    therm = thermal_summary(trace_path)

    dsi = export_table(trace_path, "displayed-surfaces-interval")
    steady = [r for r in dsi if in_win(r, "start", start_ns, end_ns)]

    dtd_true = sum(
        1 for r in steady
        if r.get("direct-to-display") in ("1", "true") or r.get("direct-to-display__fmt") == "Yes"
    )
    dtd_false = len(steady) - dtd_true

    lats_ms = [
        int(r["cpu-to-display-latency"]) / 1e6
        for r in steady
        if r.get("cpu-to-display-latency", "").isdigit() and int(r["cpu-to-display-latency"]) > 0
    ]
    durs_ms = [
        int(r["duration"]) / 1e6
        for r in steady
        if r.get("duration", "").isdigit() and int(r["duration"]) > 0
    ]

    swaps = export_table(trace_path, "display-surface-swap")
    swaps_steady = [r for r in swaps if in_win(r, "timestamp", start_ns, end_ns)]
    swap_delays_ms = [
        int(r["delay"]) / 1e6
        for r in swaps_steady
        if r.get("delay", "").isdigit() and int(r["delay"]) > 0
    ]
    gen_to_swap_ms = [
        (int(r["timestamp"]) - int(r["generation-time"])) / 1e6
        for r in swaps_steady
        if r.get("timestamp", "").isdigit()
        and r.get("generation-time", "").isdigit()
        and int(r["generation-time"]) > 0
        and int(r["timestamp"]) >= int(r["generation-time"])
    ]

    dtd_transitions: list[tuple[float, bool]] = []
    prev_dtd = None
    for r in steady:
        d = r.get("direct-to-display") in ("1", "true") or r.get("direct-to-display__fmt") == "Yes"
        if d != prev_dtd:
            dtd_transitions.append((round(int(r.get("start") or 0) / 1e9, 3), d))
            prev_dtd = d

    gpu_rows = export_table(trace_path, "metal-gpu-intervals")
    frag_vert_by_proc: dict[str, float] = {}
    by_channel: dict[str, float] = {}
    for r in gpu_rows:
        if not in_win(r, "start", start_ns, end_ns):
            continue
        dur_ms = int(r.get("duration") or 0) / 1e6 if (r.get("duration") or "").isdigit() else 0.0
        chan = r.get("channel-name__fmt") or r.get("channel__fmt") or "unknown"
        proc = extract_gpu_process(r)
        by_channel[chan] = by_channel.get(chan, 0.0) + dur_ms
        if chan in ("Vertex", "Fragment"):
            frag_vert_by_proc[proc] = frag_vert_by_proc.get(proc, 0.0) + dur_ms

    waits = [
        r for r in export_table(trace_path, "ca-client-buffer-wait-interval")
        if in_win(r, "start", start_ns, end_ns) and (r.get("duration") or "").isdigit()
    ]
    waits_ms = [int(r["duration"]) / 1e6 for r in waits]
    waits_main = Counter(
        "Yes" if "Main Thread" in (r.get("thread__fmt") or "") else "No"
        for r in waits
    )

    comp_steady = [
        r for r in export_table(trace_path, "display-compositor-interval")
        if in_win(r, "start", start_ns, end_ns)
    ]

    lines.append(f"=== {name} [window {start_ns/1e9:.1f}s..{end_ns/1e9:.1f}s] thermal={therm} ===")
    lines.append(
        f"  Direct to Display: {dtd_true}/{len(steady)} "
        f"({(100.0 * dtd_true / len(steady) if steady else 0.0):.2f}%), NO={dtd_false}"
    )
    if lats_ms:
        lines.append(f"  CPU -> Display (ms): {fmt_stats(lats_ms)}")
    else:
        lines.append(f"  CPU -> Display (ms): sentinel ({len(steady)} swaps)")
    if durs_ms:
        gt_12 = sum(1 for d in durs_ms if d > 12.0)
        lines.append(f"  Displayed duration (ms): {fmt_stats(durs_ms)} (>12ms={gt_12})")
    if swap_delays_ms:
        lines.append(f"  swap.delay (ms): {fmt_stats(swap_delays_ms)}")
    if gen_to_swap_ms:
        lines.append(f"  swap.timestamp - generation-time (ms): {fmt_stats(gen_to_swap_ms)}")
    if waits_ms:
        lines.append(f"  ca-client-buffer-wait (ms): {fmt_stats(waits_ms)} main?={dict(waits_main)}")
    else:
        lines.append("  ca-client-buffer-wait (ms): n=0")
    if frag_vert_by_proc or by_channel:
        fv_total = sum(frag_vert_by_proc.values())
        proc_str = ", ".join(
            f"{k}={v:.1f}ms" for k, v in sorted(frag_vert_by_proc.items(), key=lambda kv: -kv[1])
        )
        chan_str = ", ".join(
            f"{k}={v:.1f}ms" for k, v in sorted(by_channel.items(), key=lambda kv: -kv[1])
        )
        lines.append(f"  GPU Vertex+Fragment: {fv_total:.1f}ms ({proc_str}) | channels: {chan_str}")
    lines.append(
        f"  display-compositor-interval: {len(comp_steady)} | dtd-transitions: {dtd_transitions[:10]}"
    )
    return "\n".join(lines)


def analyze_ah(trace_path: str, start_ns: int, end_ns: int) -> str:
    lines: list[str] = []
    name = os.path.basename(trace_path)
    therm = thermal_summary(trace_path)
    toc = subprocess.check_output(
        ["xcrun", "xctrace", "export", "--input", trace_path, "--toc"],
        stderr=subprocess.DEVNULL,
    ).decode()
    schemas = sorted(set(re.findall(r'schema="([^"]+)"', toc)))
    lines.append(f"=== {name} (Animation Hitches) [window {start_ns/1e9:.1f}s..{end_ns/1e9:.1f}s] thermal={therm} ===")

    if "displayed-surfaces-interval" in schemas:
        dsi = [
            r for r in export_table(trace_path, "displayed-surfaces-interval")
            if in_win(r, "start", start_ns, end_ns)
        ]
        dtd_true = sum(
            1 for r in dsi
            if r.get("direct-to-display") in ("1", "true") or r.get("direct-to-display__fmt") == "Yes"
        )
        lines.append(
            f"  Direct to Display: {dtd_true}/{len(dsi)} "
            f"({(100.0 * dtd_true / len(dsi) if dsi else 0.0):.2f}%)"
        )

    for schema in ("hitches-frame-lifetimes", "frame-lifetimes", "hitches-gpu", "hitches-updates", "hitches-renders", "hitches"):
        if schema not in schemas:
            continue
        rows = export_table(trace_path, schema)
        ts_key = "start" if any("start" in r for r in rows[:1]) else "timestamp"
        steady = [r for r in rows if in_win(r, ts_key, start_ns, end_ns)]
        durs = [
            int(r.get("duration") or 0) / 1e6
            for r in steady
            if (r.get("duration") or "").isdigit() and int(r.get("duration") or 0) >= 0
        ]
        if durs:
            lines.append(f"  {schema} (ms): {fmt_stats(durs)}")
        else:
            lines.append(f"  {schema}: n={len(steady)}")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Analyze xctrace bundles over a consistent [start_s, end_s) window.")
    ap.add_argument("--start-s", type=float, default=0.5, help="Window start in seconds (inclusive, default 0.5)")
    ap.add_argument("--end-s", type=float, default=5.5, help="Window end in seconds (exclusive, default 5.5)")
    ap.add_argument("traces", nargs="+", help="Paths to .trace bundles")
    args = ap.parse_args()

    start_ns = int(round(args.start_s * 1e9))
    end_ns = int(round(args.end_s * 1e9))
    paths = sorted(args.traces)

    def run_one(p: str) -> str:
        if os.path.basename(p).startswith("ah_"):
            return analyze_ah(p, start_ns, end_ns)
        return analyze_mst(p, start_ns, end_ns)

    with ThreadPoolExecutor(max_workers=6) as ex:
        for res in ex.map(run_one, paths):
            print(res)
            print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
