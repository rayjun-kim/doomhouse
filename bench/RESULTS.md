# DoomHouse v0.1 vs v0.2 — measured

Every number below was measured by `tools/bench_v02.py` (headless clients that run the same SQL programs as the web page, with scripted input) against the same server; per-program costs come from `system.query_log`. Nothing is estimated.

## Final engine (adaptive streams, 10 s runs)

ClickHouse server: 6 cores · 10.0 s per run

| engine | input | resolution | FPS limit | sessions | display fps | SQL frames/s | game tics/s | input→display P50 ms | P95 | P99 | frames not shown % | server CPU (cores) | queries/s | errors |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| v0.1 | walk | 320x200 | 60 | 1 | 14.7 | 22.3 | 32.9 | 347 | 520 | 520 | 33.9 | 5.08 | 52.1 | 0 |
| v0.2 | walk | 320x200 | 60 | 1 | 51.6 | 51.6 | 34.9 | 96 | 118 | 118 | 0.0 | 1.45 | 15.5 | 0 |
| v0.1 | zigzag | 320x200 | 60 | 1 | 14.5 | 24.3 | 32.0 | 421 | 550 | 615 | 40.3 | 5.29 | 49.8 | 0 |
| v0.2 | zigzag | 320x200 | 60 | 1 | 47.2 | 47.2 | 34.9 | 102 | 125 | 183 | 0.0 | 1.65 | 17.7 | 0 |

Per-program cost, v0.1 · walk · 320×200 (average per query):

| program | queries | avg ms | analysis ms | planning ms | parse ms | CPU s | max memory |
|---|---|---|---|---|---|---|---|
| render | 227 | 220.8 | 93.2 | 50.5 | 10.2 | 37.75 | 31 MB |
| tick_combat | 27 | 366.8 | 228.4 | 65.3 | 20.7 | 8.79 | 31 MB |
| tick | 102 | 74.4 | 46.5 | 14 | 8 | 4.72 | 11 MB |
| state | 46 | 15.5 | 5.6 | 5.2 | 1.2 | 0.33 | 2 MB |
| tick_quiet | 102 | 1.7 | 0.4 | 0.2 | 0.1 | 0.12 | 5 MB |
| combat_calm | 27 | 1.5 | 0.2 | 0.2 | 0.1 | 0.03 | 5 MB |

Per-program cost, v0.2 · walk · 320×200 (average per query):

| program | queries | avg ms | analysis ms | planning ms | parse ms | CPU s | max memory |
|---|---|---|---|---|---|---|---|
| render_live | 3 | 5495.3 | 63.9 | 33.3 | 10.4 | 10.2 | 68 MB |
| engine_live | 1 | 10007 | 175.5 | 72.6 | 22.9 | 3.81 | 86 MB |
| state | 46 | 6.4 | 2.9 | 1.6 | 1.1 | 0.29 | 3 MB |
| eng_where | 95 | 2 | 0.8 | 0.5 | 0.3 | 0.22 | 6 MB |
| eng_input_set | 10 | 0.9 | 0.2 | 0.2 | 0.1 | 0.01 | 1 MB |

## Full matrix (earlier build: fixed streams, before the pixel-stage memory fix)

ClickHouse server: 6 cores · 15.0 s per run

| engine | input | resolution | FPS limit | sessions | display fps | SQL frames/s | game tics/s | input→display P50 ms | P95 | P99 | frames not shown % | server CPU (cores) | queries/s | errors |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| v0.1 | idle | 320x200 | 60 | 1 | 9.9 | 16.9 | 32.5 | 551 | 551 | 551 | 41.1 | 4.06 | 43.6 | 0 |
| v0.2 | idle | 320x200 | 60 | 1 | 42.5 | 43.6 | 35.0 | – | – | – | 2.4 | 2.54 | 13.7 | 0 |
| v0.1 | hold | 320x200 | 60 | 1 | 11.2 | 18.5 | 31.0 | 608 | 608 | 608 | 39.4 | 4.34 | 45.2 | 0 |
| v0.2 | hold | 320x200 | 60 | 1 | 34.2 | 35.5 | 34.9 | – | – | – | 3.6 | 2.31 | 13.6 | 0 |
| v0.1 | walk | 320x200 | 60 | 1 | 10.3 | 16.1 | 19.7 | 778 | 1295 | 1295 | 35.9 | 4.38 | 32.2 | 0 |
| v0.2 | walk | 320x200 | 60 | 1 | 48.2 | 49.0 | 34.9 | 94 | 119 | 119 | 1.6 | 1.9 | 14.7 | 0 |
| v0.1 | zigzag | 320x200 | 60 | 1 | 8.3 | 15.5 | 23.2 | 612 | 1028 | 1295 | 46.4 | 4.34 | 33.2 | 0 |
| v0.2 | zigzag | 320x200 | 60 | 1 | 43.9 | 44.9 | 34.9 | 110 | 198 | 518 | 2.4 | 2.14 | 17.2 | 0 |
| v0.1 | combat | 320x200 | 60 | 1 | 11.0 | 17.1 | 33.3 | 464 | 716 | 800 | 35.9 | 4.31 | 45.2 | 0 |
| v0.2 | combat | 320x200 | 60 | 1 | 38.3 | 39.1 | 34.9 | 128 | 178 | 520 | 2.0 | 2.57 | 15.1 | 0 |
| v0.1 | extreme | 320x200 | 60 | 1 | 10.6 | 16.6 | 26.8 | 933 | 4277 | 7297 | 35.8 | 4.24 | 39.9 | 0 |
| v0.2 | extreme | 320x200 | 60 | 1 | 37.5 | 38.2 | 34.9 | 111 | 203 | 802 | 1.7 | 2.07 | 32.5 | 0 |
| v0.2 | walk | 320x200 | 35 | 1 | 32.2 | 32.7 | 34.9 | 100 | 481 | 481 | 1.4 | 1.17 | 15.1 | 0 |
| v0.2 | walk | 320x200 | 60 | 1 | 57.7 | 58.2 | 35.0 | 93 | 113 | 113 | 0.8 | 1.75 | 15.3 | 0 |
| v0.2 | walk | 320x200 | 120 | 1 | 107.0 | 107.6 | 35.0 | 89 | 107 | 107 | 0.5 | 2.8 | 15.2 | 0 |
| v0.2 | walk | 320x200 | unlimited | 1 | 106.2 | 147.1 | 34.9 | 98 | 186 | 186 | 27.8 | 4.2 | 14.9 | 0 |
| v0.1 | walk | 160x100 | 60 | 1 | 18.4 | 26.8 | 33.4 | 313 | 461 | 461 | 31.2 | 5.19 | 58.3 | 0 |
| v0.2 | walk | 160x100 | 60 | 1 | 60.7 | 61.1 | 34.9 | 84 | 89 | 89 | 0.7 | 1.1 | 15.5 | 0 |
| v0.1 | walk | 640x400 | 60 | 1 | 15.0 | 21.7 | 33.0 | 404 | 597 | 597 | 31.0 | 5.16 | 52.5 | 0 |
| v0.2 | walk | 640x400 | 60 | 1 | 0.8 | 30.1 | 34.9 | 200 | 200 | 200 | 97.3 | 2.16 | 15.1 | 2 |
| v0.1 | walk | 320x200 | 60 | 2 | 4.7 | 7.9 | 10.6 | 1355 | 1932 | 1996 | 41.0 | 4.31 | 35.9 | 0 |
| v0.2 | walk | 320x200 | 60 | 2 | 50.5 | 51.3 | 34.9 | 94 | 127 | 133 | 1.6 | 3.67 | 30.0 | 0 |

Per-program cost, v0.1 · walk · 320×200 (average per query):

| program | queries | avg ms | analysis ms | planning ms | parse ms | CPU s | max memory |
|---|---|---|---|---|---|---|---|
| render | 245 | 304.5 | 140.4 | 72.1 | 13.2 | 45.74 | 31 MB |
| tick_combat | 27 | 547.1 | 343.5 | 88.5 | 24.3 | 11.12 | 33 MB |
| tick | 62 | 233.9 | 168.9 | 37.3 | 14.2 | 9.16 | 11 MB |
| state | 67 | 22 | 7.6 | 7 | 2.1 | 0.57 | 2 MB |
| tick_quiet | 62 | 2.1 | 0.3 | 0.2 | 0.1 | 0.08 | 5 MB |
| combat_calm | 27 | 2.1 | 0.3 | 0.2 | 0.1 | 0.03 | 5 MB |

Per-program cost, v0.2 · walk · 320×200 (average per query):

| program | queries | avg ms | analysis ms | planning ms | parse ms | CPU s | max memory |
|---|---|---|---|---|---|---|---|
| render_live | 4 | 15263.5 | 137.9 | 56.7 | 18.6 | 19.39 | 183 MB |
| engine_live | 1 | 15005 | 323.1 | 116.3 | 53.6 | 8.05 | 84 MB |
| state | 64 | 11.8 | 5.6 | 3.1 | 1.5 | 0.61 | 3 MB |
| eng_where | 137 | 3.7 | 1.5 | 0.9 | 0.4 | 0.46 | 6 MB |
| eng_input_set | 15 | 1.3 | 0.3 | 0.2 | 0.2 | 0.02 | 1 MB |

## Notes

* 6 vCPU Docker Desktop VM, ClickHouse 26.11. Runs were kept short (10 s) because the host was shared with other workloads; numbers
  measured while another container used ~2.3 cores are marked as such in `restore_check.log` and are not mixed into these tables.
* The full matrix was taken with an earlier build of v0.2 (a fixed 4 render streams, and a pixel stage that replicated lambda captures):
  640×400 ran out of memory there (`errors = 2`, 0.8 fps). The current pixel stage peaks at ~57 MiB per 320×200 stream and ~200 MiB
  at 640×400 with no errors; the stream count now adapts (starts at 1, adds one while the shown rate is below 90 % of the limit for 3 s,
  up to cores − 2).
* Input → display for v0.2 is dominated by the frame pipeline (tic at 35 Hz + one frame period + transport), not by query planning.
