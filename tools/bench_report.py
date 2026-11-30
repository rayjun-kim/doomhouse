#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Turns the JSON of tools/bench_v02.py matrix runs into the tables of bench/RESULTS.md.
usage: tools/bench_report.py OUT.md RUN.json [RUN.json …]   (each RUN.json may carry a label: name=path)"""
import json, sys

out, runs = sys.argv[1], sys.argv[2:]
lines = ["# DoomHouse v0.1 vs v0.2 — measured", "",
         "Every number below was measured by `tools/bench_v02.py` (headless clients that run the same SQL programs as the web page, with "
         "scripted input) against the same server; per-program costs come from `system.query_log`. Nothing is estimated.", ""]
COLS = [("engine", "engine"), ("scenario", "input"), ("res", "resolution"), ("fps_limit", "FPS limit"), ("sessions", "sessions"),
        ("display_fps", "display fps"), ("sql_render_fps", "SQL frames/s"), ("sim_tps", "game tics/s"),
        ("i2d_p50", "input→display P50 ms"), ("i2d_p95", "P95"), ("i2d_p99", "P99"), ("frames_wasted_pct", "frames not shown %"),
        ("cpu_cores_used", "server CPU (cores)"), ("queries_per_s", "queries/s"), ("errors", "errors")]
for run in runs:
    label, path = run.split('=', 1) if '=' in run else (run, run)
    rs = json.load(open(path))
    if not rs: continue
    lines += [f"## {label}", "", f"ClickHouse server: {rs[0]['cores']} cores · {rs[0]['seconds']} s per run", ""]
    lines.append("| " + " | ".join(h for _, h in COLS) + " |")
    lines.append("|" + "---|" * len(COLS))
    for r in rs:
        cells = []
        for k, _ in COLS:
            v = r.get(k)
            if k == 'fps_limit' and v == 0: v = 'unlimited'
            if k == 'engine': v = {'v01': 'v0.1', 'v02': 'v0.2'}.get(v, v)
            if k in ('i2d_p50', 'i2d_p95', 'i2d_p99') and (v in (0, None)): v = '–'
            cells.append(str(v))
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    # per-program cost for one representative pair
    for eng in ('v01', 'v02'):
        r = next((x for x in rs if x['engine'] == eng and x['scenario'] == 'walk' and x.get('sessions', 1) == 1 and x['res'] == '320x200' and x['fps_limit'] == 60), None)
        if not r: continue
        lines += [f"Per-program cost, {'v0.1' if eng == 'v01' else 'v0.2'} · walk · 320×200 (average per query):", "",
                  "| program | queries | avg ms | analysis ms | planning ms | parse ms | CPU s | max memory |", "|---|---|---|---|---|---|---|---|"]
        for p in r['programs']:
            lines.append(f"| {p['prog']} | {p['n']} | {p['avg_ms']} | {p['analysis_ms']} | {p['planning_ms']} | {p['parse_ms']} | {p['cpu_s']} | {p['max_mem'] / 1e6:.0f} MB |")
        lines.append("")
open(out, 'w').write("\n".join(lines) + "\n")
print('written', out)
