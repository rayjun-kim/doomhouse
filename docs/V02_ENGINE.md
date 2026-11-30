# DoomHouse v0.2 — the game loop and the renderer as persistent ClickHouse queries

v0.2 keeps everything v0.1 is: all game logic, AI, physics, collision, interpolation and rendering run as SQL inside ClickHouse;
the official binary only; one database (`doom`) that is backed up, restored and played. What changes is **how the SQL is run**.

## 1. Where v0.1's time went

ClickHouse has no query plan cache. Every query is parsed, analysed and planned before it runs, and DoomHouse's queries are large:

| v0.1 program (6 vCPU, ClickHouse 26.11) | total | of which analysis |
|---|---|---|
| `tick` (player, 3 tics) | 84 ms | 59 ms |
| `tick_combat` (monsters, 3 tics) | 170 ms | 117 ms |
| `render` 320×200 (one frame) | 90 ms | 41 ms (+ ~20 ms planning) |

Most of the work the server did was *preparing* queries, many times a second. On 6 vCPUs v0.1 shows 16–18 frames/s at 320×200 using
5.2 cores, and a key press reaches the screen in 330–450 ms (P50).

## 2. What was tried, measured, and kept or dropped

The directive asked for an event-driven predictive engine (N tics computed ahead in one batch, re-predicted on input changes) and
multi-frame batched rendering. Both were built, tested and measured before the final design replaced them:

| step | measured | outcome |
|---|---|---|
| N-tic prediction in one `arrayFold` (player + combat tick per step) | identical to the v0.1 programs tic for tic (120 tics of combat, float deviation ≤ 7e-13); 245 ms fixed + 6–8 ms per tic | correct, but every input change costs ≥ 250 ms before its first tic exists |
| analysis vs lambda nesting | 60 nested bindings: 249 ms analysis; the same expressions flat: 14 ms | the step was restructured to two shallow chains: 296 → 130 ms analysis |
| batched rendering (K frames per query) | +5.8 ms per frame, ~90 ms fixed per query | far cheaper per frame than v0.1, but a batch still waits ~200 ms for its query |
| input preview (extrapolated view in SQL) | input → display 250 ms P50 | approximate frames; replaced |
| speculative branches (all one-key changes as rows of one fold) | 16 branches cost 1.2× one branch; promotion 5 ms | correct, but needs spare cores and still waits for a planned query; 0 hits on 6 vCPU under load |
| **persistent query** (one query planned once, kept running) | event → 8 tics in the timeline: 80 ms (one-shot: 319 ms); idle 5 % of a core | **the key** — planning disappears from the loop |

The predictive window existed to spread the planning cost over many tics. Once the planning cost is gone, a real-time loop is
simpler and better: one tic costs ~7 ms, a tic period is 28.6 ms, so the game can be stepped live, on the server clock, with the keys
held right now — nothing predicted, nothing invalidated. v0.2 therefore has **one way of computing**: the real-time loop below.

## 3. Architecture

```
browser                                   ClickHouse (database doom)
───────                                   ──────────────────────────
key change ── INSERT 1 row ──────────────▶ eng_input (keys held now)          ┐
                                          eng_clock (tic t0 at time w0)       │ read on every wake-up
                                                                              │
                     ┌───────────────── engine_live  (1 persistent INSERT … SELECT per session)
                     │                    every 2 ms: due tic = t0 + 35/s · (now − w0);
                     │                    behind? step the game (the v0.1 rules, 1–8 tics) with the keys held now
                     ▼                    → INSERT the tics into
                  sim_tl  (Join engine, ring of 1024 tics per session: the whole game state per tic)
                     │
                     ├───────────────── render_live (S persistent SELECTs per session, S adaptive: 1 … cores − 2)
                     │                    each frame period: the frame for the newest tics (array renderer)
◀── HTTP stream ─────┘                    → one row (n, t, W·H palette indices) straight out of the response
paint on arrival

status bar / HUD / sounds / automap: small queries on the tic on screen (state_tl, stbar_tl, automap_tl)
save / next map: commit_pl / commit_mon copy that tic into the v0.1 live rows; new_game / next_level / load reuse the v0.1 programs
```

### 3.1 How a query is made to run forever

* **Source:** `SELECT number FROM system.numbers WHERE sleepEachRow(0.002) = 0` with `max_block_size = 1`: one row every 2 ms, and every
  block runs through the whole pipeline immediately. `sleepEachRow` (and `sleep`) take constants only, so the cadence is fixed and the
  query decides on each row whether there is work (a frame is drawn only on the first wake-up after its time).
* **Fresh state on every row:** `joinGet` reads the Join tables (`eng_clock`, `eng_input`, `sim_tl`) at execution time. Its key is
  derived from the row (`{sess} + 0 * number`), otherwise the analyzer would fold it into a constant once, at planning time.
  The clock is `nowInBlock64(3)` — evaluated per block; `now64()` is fixed when the query is planned.
* **Output:** the game loop is an `INSERT INTO sim_tl SELECT …`: every block is inserted as it is produced, and other queries see it at
  once. The renderer is a plain `SELECT`: ClickHouse's HTTP interface sends each block as soon as it exists (measured: rows produced
  200 ms apart arrive 200 ms apart), so `fetch` reads frames off the response stream.
* **Life:** `max_execution_time = 600, timeout_overflow_mode = 'break'` ends a query cleanly; the page starts it again. The page also
  stops its queries when it leaves (`eng_stop`, `KILL QUERY`) and frees its timeline rows (`ALTER TABLE … DELETE`).
* **Pitfalls found on the way:** a column that nothing downstream reads is pruned — including a `sleep()` call (the query then spins);
  a gzip-compressed HTTP response (browsers send `Accept-Encoding`) holds frames back until its buffer fills, so the stream sets
  `enable_http_compression = 0`; a query that runs for minutes fills `system.trace_log` unless the query profiler is off for it;
  mixed integer types in `if()` produce a `Variant` and joinGet chains can produce `Nullable` — the stream casts its columns.

### 3.2 The game loop (`engine_live`)

The step is the v0.1 game: player tick then combat tick, one tic each, generated from the same expression helpers as the v0.1
programs (`gen/gen_programs.py`) by `gen/gen_sim.py`. Differences from v0.1, both deliberate:

* the clock is the tick (`SIMNOW = toDateTime64(tick / 35, 3)`), not the server's wall clock, so the same state and input always give
  the same next state;
* the player step and the monster step both start from the previous tic's state (v0.1 runs the two ticks concurrently, each reading the
  other's last row — this is the same model, made exact).

Measured on E1M1: 34.9–35.0 tics/s, at most 1–2 tics behind its clock, an input is in a computed tic 25 ms (P50) after the INSERT,
~0.4 core with monsters awake, and the tics are identical (every state field) to the one-shot step program's.

### 3.3 The renderer (`render_live`, `render_arr`)

`render.sql` (v0.1) draws a frame as rows: rays × objects → hits → a window function that orders each column's hits far → near and
clips them → spans → pixels. A window function sorts its whole input, which never ends on an endless source, so the renderer could
not be persistent as it was. v0.2's array renderer computes a frame **inside one row** with the same expressions:

1. objects: placement and culling for every object of the map (cheap), then rotation frames, animated/switch textures and light effects
   for the visible ones only;
2. per screen column: the ray maths on plain per-object arrays, the hits sorted far → near **within the row** (`arraySort`), each hit
   clipped by the opening the nearer hits leave (a suffix max), → spans;
3. per pixel: only the spans covering the row are evaluated (usually 1–3); the nearest opaque one wins (sprite transparency, spectre fuzz).

The frame comes out packed: one `Array(UInt8)` of W·H palette indices (column-major). The array renderer draws **exactly** what
`render.sql` draws (tested pixel for pixel on maps 1, 9, 18, 27 and 33, moving and shooting) and costs ~15 ms per 320×200 frame on one
core. Several streams share the frames (stream *i* draws frames with *n* mod S = *i*). The page starts with one stream and adds one while
the frames shown stay below 90 % of the FPS limit for 3 s, up to cores − 2 — streams are only added when one core cannot draw frames
fast enough. The pixel stage scatters (row, order, colour) entries per span and keeps the first per row, so a stream needs ~57 MiB at
320×200 and ~200 MiB at 640×400.

## 4. ClickHouse lessons from v0.2

1. **Planning is the cost; keep the plan.** One persistent query replaced thousands of one-shot queries per minute. 26.11 has no plan
   cache, and no setting changed that (JIT off, plan optimisation off, short-circuit off: within noise).
2. **Nested lambdas are analysed in time that grows with the square of the nesting depth** (60 levels: 249 ms; flat: 14 ms).
3. **A WITH alias, a scalar subquery or a parameterised view referenced many times is cloned many times** — with big per-frame state this
   reached "Query tree is too big". A Join table read with `joinGet` is a tiny expression.
4. **A constant flat array indexed per row costs ~9 ns; a nested `Array(Array)` indexed per row is materialised (~200 ns).**
5. **Columns of several `groupArray(...)` aggregates are not guaranteed to be in the same row order**; `groupArray(tuple(...))` is.
6. **FLAT Dictionaries are fast inside lambdas** (texel + colormap for 64 000 pixels: 0.4 ms).
7. **Many rows in one `arrayFold` cost little more than one** (16 rows: 1.2×): the fold evaluates each step over a column.
8. **`SELECT … FROM t STREAM`** (26.11, `enable_streaming_queries = 1`) tails new rows of a MergeTree table (12–35 ms after the INSERT
   here); Memory and Join tables do not support it. The game loop must tick without input, its state lives in Join tables, and the
   polling loop reacts in 1–2 ms, so v0.2 does not use it.

## 5. Tests

`tools/doomtest.py` (all against the running server):

* v0.1 groups (smoke, exits, combat, missiles, powerups, monsters, skills, ui): unchanged programs, still pass;
* `sim`: determinism, rolling windows, generation guard, and the step = the v0.1 programs tic for tic (3 scenarios incl. combat);
* `render2`: the batched renderer = single-frame renders, tiles = full width, interpolation, complete frames;
* `sim36`: the step and the renderer on all 36 maps;
* `live`: the game loop's real-time rate, input latency and exactness; the array renderer = `render.sql` on 5 maps; the stream.

`tools/bench_v02.py` measures v0.1 vs v0.2 under scripted input (see `bench/RESULTS.md`).

## 6. Backup → restore → play

`BACKUP DATABASE doom` → a 103 MB archive; restored into a stock `clickhouse/clickhouse-server:26.11` container (no WAD, no project files)
in 0.7 s: 112 tables, 52 programs, the page served by the stock HTTP handler, `ui` and `live` checks pass (game loop 34.7 tics/s, input
in a tic within 31–52 ms, pixel-exact renderer). The stream-rate check fell short there (21 vs ≥ 24 frames/s) while an unrelated
container took ~2.3 of the VM's 6 cores; see `bench/restore_check.log`.

## 7. Known limits

* One frame is drawn by one core (~15 ms at 320×200); higher resolutions need more streams (cores). Resolution and quality are never
  lowered automatically.
* Each session runs 1 + S persistent queries; many sessions on one server share its cores.
* The status bar, HUD messages and sounds are read by small one-shot queries at the tic on screen (cheap, not per frame).
