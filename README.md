# DoomHouse v0.2 — Doom that runs entirely inside ClickHouse

**v0.2:** the game loop and the renderer are *persistent queries* — each planned once and kept running — instead of thousands of
one-shot queries that each paid ClickHouse's parsing, analysis and planning. The game runs on the server clock at Doom's 35 tics/s,
an input takes effect on the next tic, and frames stream out of the database at the FPS limit (35–240 or unlimited).
How and why: [docs/V02_ENGINE.md](docs/V02_ENGINE.md) · measured comparison with v0.1: [bench/RESULTS.md](bench/RESULTS.md).

A single ClickHouse database *is* the game. All of it lives in the `doom` database as tables, Dictionaries and SQL:

- the map data, textures, sprites, sounds and music
- the game logic and the renderer, which computes every pixel (3D view, status bar, automap, menus, intermission and ending screens)
- Freedoom's own strings (messages, level names, ending texts), the web page and the license texts

The browser sends key presses (one tiny INSERT each), paints the frames the database streams to it, and acts as the sound card: it plays the sound effects and MIDI music that the database serves, when the database says so.

It plays all 36 maps of [Freedoom: Phase 1](https://freedoom.github.io/) (E1M1–E4M9, BSD-3-Clause). The commercial DOOM.WAD is not used.

![Playing E1M1 in the web page: every frame, the status bar and the game logic come from ClickHouse queries (320×200, 6-core Docker VM)](docs/gameplay.gif)

| | |
|---|---|
| ![Grates and fences are transparent mid-textures](docs/grates.png) | ![Blood when a shot hits](docs/combat.png) |
| Masked mid-textures (grates and fences) let you see what is behind them | Hits show Doom's blood and bullet puffs |
| ![A shotgun guy dropped his shotgun](docs/drop.png) | ![All 36 maps](docs/freedoom-36maps.png) |
| Killed monsters drop items you can pick up | Start positions of all 36 maps, 160×100 |

---

## Quick start

You need Docker. The build downloads Freedoom 0.13.0 and checks its SHA-256.

```bash
docker build -t doomhouse .
docker run -d --name doomhouse -p 127.0.0.1:9090:8123 \
  -e CLICKHOUSE_SKIP_USER_SETUP=1 --ulimit nofile=262144:262144 \
  --mount type=tmpfs,destination=/var/lib/clickhouse \
  doomhouse
docker logs -f doomhouse     # wait for "[DoomHouse] Done" (about 30 s), then Ctrl-C
```

Open **http://localhost:9090**, pick a map and a skill and click **Start game** (or press `Esc` for Doom's own menu). Then use the keyboard.

- On first start, the init script turns `freedoom1.wad` into the `doom` database using SQL only (`load.sh`). The steps are listed under [Project layout](#project-layout).
- The data directory is a `tmpfs`, so the container uses **no Docker volumes**. Each start reloads the WAD, which takes about 30 seconds (save games are lost with it).
- To keep the data across restarts, replace the `--mount` line with `-v doomhouse-data:/var/lib/clickhouse`.

Stop and remove:

```bash
docker rm -f doomhouse
```

### Controls

| Key | Action |
|---|---|
| `↑` `↓` (or `W` `S`) | move forward / back |
| `←` `→` | turn |
| `A` `D` (or `,` `.`) | strafe |
| `Shift` | run |
| `Space` / `E` | use (doors, switches, lifts) |
| `Ctrl` / `F` | fire |
| `1`–`8` | choose a weapon (fist, pistol, shotgun, chaingun, rocket launcher, plasma rifle, BFG 9000, chainsaw) |
| `Esc` | Doom's menu (new game → episode → skill, options, load, save, read this, quit); arrows, `Enter`, `Backspace` |
| `Tab` | automap (`+` / `-` zoom) |
| `F6` / `F9` | quicksave / quickload |

Exits show Doom's intermission (kills, items, secrets, time, par) and then the next map in the original order. After M8 comes the episode's ending text and picture, then the next episode's M1. Secret exits go E1M3→E1M9→E1M4, E2M5→E2M9→E2M6, E3M6→E3M9→E3M7 and E4M2→E4M9→E4M3. Health, armor, ammo and weapons carry over to the next map. If you die, you restart the map, or pick another map and skill on the same screen.

### The web page

- **Layout:** The game view and the Doom status bar fill the left side and always fit in the window. The right panel shows live metrics and scrolls on its own: SQL-rendered vs displayed frames per second, the game loop's tic rate and how far it is behind its clock, pixels per second, input → display latency (P50/P95/P99), frames streamed vs shown, queries per second, the cost of each program from `system.query_log` (analysis and planning time), server CPU and memory, the player state and a log. On narrow screens everything stacks.
- **Resolution:** 320×200, the original Doom resolution, by default. You can change it by hand in the settings panel (presets or any custom size up to 1920×1200; resolution is just a query parameter), and the browser remembers it. Nothing is ever lowered or switched off automatically: weapons, monsters, projectiles and effects are always drawn, and on a slow server the frame rate drops instead.
- **Settings:** resolution, FPS limit (35 / 60 / 120 / 144 / 240 / unlimited) and sound. Everything else is fixed: one game loop query per session, and render stream queries that start at one and are added while the frames shown stay below 90 % of the FPS limit for 3 s, up to (server cores − 2), the number of cores being what the server reports.
- **Frames:** each frame shows its own moment of game time, with positions, doors and lifts interpolated in SQL between tics — a higher frame rate means more, different images; the game speed never depends on it.
- **Sound:** Browsers only allow audio after a click or key press, so sound starts with the game and is resumed on any later click or key if the browser suspends it. Every sound event carries the tic it happened on, and the page plays a batch's events spaced 1/35 s per tic, so a chaingun burst keeps Doom's rhythm however often the combat query runs. Effects are resampled to the browser's output rate and mixed through a compressor. The settings panel shows the audio state next to **Sound**, and **Test** plays a gunshot at once. Music is scheduled 0.6 s ahead at a time, so only a few hundred audio nodes exist at once and the browser's shared audio thread is never overloaded.

---

## What is ported

Everything below runs as SQL inside ClickHouse. Numbers and rules follow the Doom 1.9 source (`p_*.c`, `r_*.c`, `st_stuff.c`, `wi_stuff.c`, `f_finale.c`, `m_menu.c`, `info.c`) unless noted.

### Coverage of Freedoom: Phase 1

Measured against the 36 maps' data:

| content | handled |
|---|---|
| thing types | **93 / 93** (10 monster types, barrels, 22 items, 6 powerups, 6 keys, decorations, starts, teleport targets) |
| line specials | **79 / 79 kinds, 2,929 / 2,929 lines** (doors, lifts, floors, ceilings, stairs, crushers, teleporters incl. monster-only, light changes, exits) |
| sector specials | **1,387 / 1,387 sectors** (8 light effects, 4 damaging floors, secrets) |

The engine features are listed below; the [approximations](#approximations-and-whats-left) section lists where it deviates from Doom.

### Data loading (`sql/01`–`09`, `13`, `14`)
- WAD directory, PLAYPAL (all 14 palettes), COLORMAP, PNAMES, TEXTURE1/2, flats, patches, sprites, menu/intermission graphics, the HU font, DMX sounds and MIDI music are read with `file()` + `RawBLOB` and `reinterpretAs*`. Patch column posts are decoded with a recursive CTE.
- Freedoom's DEHACKED `[STRINGS]` section is parsed in SQL, so pickup and door messages, level names, quit messages and ending texts are Freedoom's own.
- All 36 maps (THINGS, LINEDEFS, SIDEDEFS, VERTEXES, SECTORS, REJECT) are loaded with the map number as the first sort key. One server can host players on different maps at the same time.

### Renderer (`sql/programs/render.sql`)
- **Walls and flats:** rays × wall sides as vector maths, culled by REJECT, back-face and the 90° view; per-column occlusion by a window function ordered far → near (painter's order). Texture pegging, scrolling walls (48), per-episode skies.
- **Lighting:** COLORMAP diminishing light (walls by distance, flats by depth, fake contrast); sector light effects 1, 2, 3, 4, 8, 12, 13, 17 (`p_lights.c`); light-change lines (12, 13, 35, 79–81, 104, 138, 139).
- **Animated textures** (the full `animdefs` list) on the wall clock, **switch textures** (SW1 ↔ SW2, repeatable ones for 1 s).
- **Masked mid-textures** (grates, fences, bars): transparent, non-occluding, clipped to the opening.
- **Sprites:** 8 rotations and mirroring; monsters walk, attack, hurt, die; spectres drawn with a dark shimmering fuzz; flying missiles (imp/cacodemon/baron balls, rockets, plasma, BFG) with their explosion frames; barrel explosions; blood and bullet puffs; teleport fog; dropped items.
- **First-person view:** each weapon plays Doom's firing sequence (frames and tic durations from `info.c`, e.g. the pistol's recoil, the shotgun's pump, the chainsaw's idle) with a fullbright muzzle flash drawn over it; Doom's weapon bob and view bob; the eye sinks when you die.
- **Powerup colormaps:** invulnerability (inverse grey) and light amplification, blinking in the last 4 seconds; the page switches PLAYPAL for damage (red), pickups (yellow), berserk and the radiation suit (green).
- **Screens:** status bar (numbers, arms, keys, ammo table, the face with pain levels, god face), automap (seen lines in Doom's colours, the computer map, player arrow), menus (`M_*` graphics, skull cursor, thermometers, save slots), HUD messages in the HU font, intermission (WIMAP/INTERPIC, level names, kills/items/secret %, time and par), ending text over the episode's flat and the ending picture, the title picture.

### Player and world (`programs['tick']`, `tick_move`)
- **Movement:** Doom's thrust, friction 0.90625, radius 16, step 24; you stand on the highest floor under your body (`tmfloorz`), so narrow crate stairs are climbable. Collision against a precomputed 16-unit grid (the BLOCKMAP idea) with wall sliding.
- **Line specials as data** (`sql/07`): walk, switch, door and gun triggers, once or repeatable, keys (Freedoom's key messages). Doors, lifts, floors, ceilings, stairs and crushers as a state machine over per-sector arrays; teleporters; normal and secret exits.
- **Items:** health, armor, ammo (doubled caps with a backpack), weapons (auto-switch), keys, powerups.
- **Sector specials:** damaging floors (5, 7, 16, 4; the radiation suit protects), secrets counted on entry, crushers hurt (10 every 4 tics).

### Combat and monsters (`programs['tick_combat']`)
- **Weapons:** 8 weapons with Doom's ammo, damage and spread, and Doom's psprite timing: the shot goes off a few tics after the trigger (pistol 4, shotgun 3, rocket 8, BFG 30) and the whole firing sequence must finish before the next (pistol 19 tics, shotgun 44, chaingun and chainsaw every 4). Rockets, plasma and BFG fire real projectiles; rockets and barrels do splash damage (128 − distance; the cyberdemon and spider mastermind are immune); the BFG's tracers hit visible monsters in the 90° view.
- **Monsters:** 10 types with Doom's health, speed, pain chance and attacks. Hitscan uses Doom's spread odds; imps, cacodemons, barons and the cyberdemon fire missiles you can see and sidestep, and claw/bite in melee range; lost souls charge.
- **AI:** idle monsters see only in front of them (or within melee range), ambush monsters must see you, others also wake on gunfire; chase with wall sliding and no overlapping other monsters; attack rarer with distance (`P_CheckMissileRange`); pain, death.
- **Infighting:** a monster hurt by another monster (a stray bullet or missile) turns on it, and they fight until one dies.
- **Monsters use lines:** they open manual doors that block them, ride walk-over lifts and use teleporters (including the monster-only ones).
- **Boss deaths:** E1M8 lowers the tag-666 floor when all barons are dead; the cyberdemon (E2M8) and the spider mastermind (E3M8) end the level.
- **Exploding barrels** chain-react. Zombiemen drop clips, shotgun guys drop shotguns.
- **Powerups:** invulnerability, berserk (×10 fist, health 100), invisibility (monsters aim worse), radiation suit, computer map, light amplification visor.
- **Skills 1–5:** each skill's things; double ammo and half damage on skill 1; Nightmare doubles ammo, speeds up monster attacks and missiles, and respawns the dead.
- **Sound events:** weapons, monster sight/attack/pain/death, explosions, the player's pain and death, pickups, switches, doors, lifts, floors and teleports; the page plays them with Doom's distance attenuation and stereo separation, and plays each map's music.
- **Save games:** 6 slots per browser (`saves_player`, `saves_mon`); the menu and F6/F9.

---

## How it works

```
browser (web/index.html = doom.web)
  ├─ boot:   SELECT name, sql FROM doom.programs        ← the "program" is SQL text stored in a table
  ├─ game:   programs['new_game'] / ['next_level'] / load, then ['mon_init'] / ['mon_carry'];  ['predict_live'] seeds the timeline
  ├─ loop:   programs['engine_live']   ONE persistent INSERT … SELECT per session: on the server clock, 35 tics/s, it steps the game with
  │                                    the keys held now (doom.eng_input) and writes every tic into doom.sim_tl (timeline ring, Join engine)
  ├─ input:  programs['eng_input_set'] one row: the keys held now (applied on the next tic)
  ├─ frames: programs['render_live']   1 … (cores − 2) persistent SELECTs per session: each frame period, the frame for the newest tics,
  │                                    streamed out of the HTTP response as (n, t, W·H palette indices); the page paints on arrival
  ├─ HUD:    programs['stbar_tl'] / ['state_tl'] / ['automap_tl'] on the tic on screen; menus, intermission, finale as in v0.1
  ├─ audio:  programs['sfx'], ['music']; the tic's state carries the sound events to play
  ├─ saves:  programs['commit_pl'] / ['commit_mon'] (tic on screen → live rows), then ['save_pl'] / ['save_mon'] / ['load_pl'] / ['load_mon']
  └─ panels: programs['eng_where'] / ['metrics'] / ['sysinfo'], system.query_log, doom.licenses
```

- **Persistent queries.** ClickHouse has no plan cache, and v0.1 spent most of its server time preparing queries. A query whose source is
  endless (`system.numbers` read one row every 1–2 ms with `sleepEachRow`) is planned once and keeps running; on every row it reads the
  current input and clock (`joinGet`, `nowInBlock64`) and does the work that is due. Details: [docs/V02_ENGINE.md](docs/V02_ENGINE.md).
- **The game loop** steps the v0.1 rules (same expressions, generated by `gen/gen_sim.py` from `gen/gen_programs.py`), one tic at a time,
  with the tick as its clock: the same state and input always give the same next state, and its tics equal the one-shot step program's.
- **The renderer** is an array renderer: a frame is computed inside one row (per column: hits sorted and clipped with array functions,
  per pixel: the nearest opaque span), which draws exactly what `sql/programs/render.sql` draws, pixel for pixel, without the window
  function that kept that renderer from running inside an endless query.
- **Static data** is held in Dictionaries (texels, grids, per-map arrays, about 0.5 GB for all 36 maps); **session state** in `Join` tables
  (`sim_tl` keeps the last 1024 tics of every session; `eng_clock`, `eng_input`), read with `joinGet`, overwritten by `INSERT`.

## What changed in v0.2, and how it got there

v0.2 changes **how the SQL is run**, not what it computes: the game rules and the picture are the v0.1 ones (tested tic for tic and
pixel for pixel), but the server no longer prepares thousands of queries a minute. The full design write-up with every measurement is
[docs/V02_ENGINE.md](docs/V02_ENGINE.md); this section is the story in short.

### The problem v0.1 had

ClickHouse has **no query plan cache**. Every query is parsed, analysed and planned before it runs, and DoomHouse's queries are large
(the combat tick alone is ~34 KB of SQL). In v0.1:

| program (6 vCPU) | total per call | of which analysis + planning |
|---|---|---|
| `tick` (player) | 84 ms | 59 ms |
| `tick_combat` (monsters) | 170 ms | 117 ms |
| `render` 320×200 | 90 ms | ~60 ms |

So most of the server's work was *preparing* queries. That is also why v0.1's frame rate barely depended on the resolution: a fixed
~60 ms of planning dwarfed the drawing. The result was 15–18 fps at 320×200 on 5+ cores, and 330–450 ms from a key press to the screen.

### What was tried (and measured) before the final design

| # | attempt | what happened | kept? |
|---|---|---|---|
| 1 | **Predict N tics in one query** (`arrayFold` over the step, 35-tic windows, re-predict on input) | correct — identical to the v0.1 programs tic for tic — but each input change still waits ≥ 250 ms for its prediction query, and predicting *every possible* input is hopeless (~11 distinct inputs per tic → 11¹⁰ ≈ 2.6 × 10¹⁰ branches for 10 tics ahead) | no |
| 2 | **Flatten the step's lambdas** | analysis grows with the *square* of lambda nesting (60 levels: 249 ms, flat: 14 ms); restructuring cut the step's analysis 296 → 130 ms | yes (in the step) |
| 3 | **Batched rendering** (K frames per query) | +5.8 ms per extra frame, ~90 ms fixed per query: cheap per frame, but a batch still waits ~200 ms for its query | no |
| 4 | **Input preview** (extrapolate the view in SQL while the prediction is in flight) | 250 ms input → display, frames only approximate | no |
| 5 | **Speculative branches** (all one-key changes as rows of one fold) | 16 branches cost only 1.2 × one, but it needs idle cores and still waits for a planned query; 0 hits on 6 vCPU under load | no |
| 6 | **A persistent query** — one query planned once and kept running | a quick mock-up: event → 8 tics in the timeline in 80 ms (one-shot: 319 ms), idle at 5 % of a core | **yes — the key** |

Attempts 1–5 all fought the same fixed cost from different angles. Attempt 6 removed it, and with it the reason to predict at all:
a tic costs ~7 ms and a tic period is 28.6 ms, so the game can simply be stepped **live**, on the server clock, with the keys held
right now — nothing guessed, nothing thrown away. v0.2 therefore has **one** way of computing; the prediction, batching, preview and
speculation code and their settings were removed.

### The final design

- **Game loop (`engine_live`)** — one `INSERT INTO sim_tl SELECT …` per session that never ends. Its source is
  `SELECT number FROM system.numbers WHERE sleepEachRow(0.002) = 0` with `max_block_size = 1`: a row every 2 ms, each pushed through the
  whole pipeline at once. On each row it reads the clock and the keys held (`joinGet` on Join tables), works out which tic is due
  (`35 × (now − w0)`), and if it is behind, steps the game 1–8 tics and inserts them into the timeline ring `sim_tl`.
- **Renderer (`render_live`)** — persistent `SELECT`s whose HTTP response never ends. On the first wake-up of every frame period it draws
  the frame for the newest tics and emits it as one row `(n, t, W·H palette indices)`; the page reads frames off the `fetch` stream and
  paints them as they arrive.
- **Input** — one tiny `INSERT` into `eng_input` per key change, picked up by the next wake-up of the loop (25 ms P50 into a computed tic).

### Rewriting the renderer as arrays

v0.1's `render.sql` orders each column's wall and sprite hits with a **window function**. A window function sorts its whole input before
emitting anything — on an endless source it would never emit. So the renderer was rewritten to compute a whole frame **inside one row**
with array functions: per screen column, hits are sorted far → near with `arraySort` and clipped with a suffix max; per pixel, only the
spans covering that row are evaluated and the nearest opaque one wins. It draws exactly what `render.sql` draws (tested pixel for pixel
on maps 1, 9, 18, 27 and 33) at ~15–18 ms per 320×200 frame on one core.

Pitfalls met on the way, each measured:

- **A `WITH` alias, scalar subquery or view used many times is cloned** — with large per-frame state this hit "Query tree is too big".
  Per-frame state now lives in a Join table read with `joinGet` (a tiny expression).
- **Several `groupArray(...)` columns are not guaranteed to share one row order** → `groupArray(tuple(...))`.
- **Indexing a nested `Array(Array)` per row is ~200 ns; a flat constant array ~9 ns** → flat arrays only.
- **Lambda captures are copied for every element.** The first pixel stage copied each column's spans into every pixel: 192 MiB per
  320×200 stream, out of memory at 640×400. The pixel stage now scatters `(row, order, colour)` entries per span and keeps the first per
  row: 57–69 MiB at 320×200, ~220 MiB at 640×400.

### Making a query run forever (what ClickHouse needed)

- `sleep` / `sleepEachRow` accept constants only, so the cadence is fixed and the query decides per row whether there is work.
- A column nothing reads is pruned — **including the `sleep` call** (the query then spins at 100 % CPU); the sleep is referenced downstream.
- `now64()` is fixed when the query is planned → `nowInBlock64(3)`. A `joinGet` with a constant key is folded once at planning →
  the key is derived from the row (`{sess} + 0 * number`).
- Browsers send `Accept-Encoding`; a gzip response holds frames back until its buffer fills → `enable_http_compression = 0`.
- A query running for minutes fills `system.trace_log` unless the query profiler is off for it.
- `max_execution_time` + `timeout_overflow_mode = 'break'` ends a query cleanly after its lifetime; the page starts it again.
- A killed streaming response gets the error text appended to its body → the page validates every frame before painting it.
- A game loop that starts more than a few tics late used to stall → it searches 64 slots back, and the page re-anchors the clock if the
  loop falls > 48 tics behind.

### Why an unbounded query and not `SELECT … STREAM`

ClickHouse 26.11 has streaming queries (`SELECT … FROM t STREAM`, with `enable_streaming_queries = 1`): the query stays open and emits
rows as they are inserted into `t`. It was tested for v0.2 and **not used**, for four measured reasons:

1. **It only tails MergeTree tables.** The game state lives in `Join` tables — read in O(1) per key with `joinGet` and replaced in
   place by `INSERT`, all in memory. `Memory` and `Join` tables do not support `STREAM`. Moving the per-tic state to MergeTree would
   create a new part 35 times a second per session and keep the merge threads busy.
2. **It is driven by new rows; the game is driven by the clock.** Doom ticks 35 times a second whether or not a key changes, and a frame
   is due every 1/FPS s whether or not a tic was inserted. A `STREAM` query sleeps until data arrives, so something would still have to
   insert a row every tic — that "something" is exactly an endless clock query, the thing `STREAM` was supposed to replace.
3. **Latency.** Rows reached the `STREAM` reader 12–35 ms after the `INSERT` here. The polling loop sees a key change on its next wake-up,
   1–2 ms later, so `STREAM` would have added most of a tic period to every input.
4. **What it would save is already gone.** The point of either approach is to plan once. The unbounded query is planned once too, and
   costs ~5 % of a core while idle.

An unbounded query (`system.numbers` + `sleepEachRow` + `max_block_size = 1`) gives a fixed clock, reads any table type, and keeps the
plan — so v0.2 uses it for both the game loop and the renderer.

### Why several render streams, if the game is sequential

The **game** is sequential: tic *n + 1* needs tic *n*, so there is exactly one game loop per session. **Frames** are not: a frame only
reads the tics already in the timeline, so frame *n + 1* does not wait for frame *n*. One stream draws one frame at a time on one core,
so when a frame takes longer than the frame period (e.g. 640×400 at 60 fps), stream *i* draws the frames with *n* mod *S* = *i*. The page
starts with **one** stream and adds one only while the frames shown stay below 90 % of the FPS limit for 3 s, up to cores − 2.

Because the planning cost is gone, the frame time now follows the pixel count (one stream, measured): 160×100 **9 ms** (110 fps) ·
320×200 **18 ms** (54 fps) · 640×400 **63 ms** (15.5 fps). In v0.1 the same three resolutions were all ~90–96 ms per frame.

### Fixes made during v0.2 (they apply to v0.1's programs too)

- **Infighting pain loop:** a monster's current target was recorded as a hit every tic even when it did not shoot (damage 0), so two
  monsters that had hurt each other once flinched and re-targeted each other forever (pain sound every ~9 tics). A monster-on-monster
  hit is now recorded only when it does damage.
- The death screen keeps the map and skill pickers.

### Backup → restore → play

`BACKUP DATABASE doom` → ~103 MB. Restored into a stock `clickhouse/clickhouse-server:26.11` container (no WAD, no repository) in 0.7 s:
112 tables, 52 programs, the page served by the stock HTTP interface, the game loop at 34.7 tics/s, the renderer pixel-exact
(`bench/restore_check.log`).

## Performance

v0.2 vs v0.1 on the same 6-vCPU Docker VM, ClickHouse 26.11, 320×200, FPS limit 60, scripted input (`tools/bench_v02.py`; all tables in
[bench/RESULTS.md](bench/RESULTS.md)):

| | v0.1 walk | v0.2 walk | v0.1 zigzag | v0.2 zigzag |
|---|---|---|---|---|
| frames shown /s | 14.7 | 51.6 | 14.5 | 47.2 |
| game tics /s (35 = real time) | 32.9 | 34.9 | 32.0 | 34.9 |
| key press → screen, P50 / P95 | 347 / 520 ms | 96 / 118 ms | 421 / 550 ms | 102 / 125 ms |
| server CPU | 5.1 cores | 1.5 cores | 5.3 cores | 1.7 cores |

In a browser (Chrome, same VM): 61.5 fps at a 60 fps limit, key press → screen 92 / 104 / 113 ms (P50/P95/P99). With FPS limit 120 the
server delivers ~107 frames/s at 320×200 (2.8 cores).

v0.1's cost was mostly ClickHouse parsing, analysing and planning each query (there is no plan cache): `tick` ~85 ms, `tick_combat`
~170 ms, `render` ~96 ms per call, of which most was analysis. v0.2 plans each query **once** and keeps it running (see
[docs/V02_ENGINE.md](docs/V02_ENGINE.md)): a tic costs ~7 ms, a 320×200 frame ~15 ms of one core. The picture is never cut down to save
time; on a busy server the frame rate gives way, and more cores buy more render streams.

### What was tuned, and what was not worth it

Each change was measured against the same load (`tools/loadtest_play.py`) and kept only if it helped:

| change | result |
|---|---|
| `query_plan_enable_optimizations = 0` on `render` | **5–20 % faster**, with byte-identical output. Plan optimisation alone was ~18 ms per frame. |
| Integer screen centre (`intDiv(H, 2)`, like Doom's `centery`) | fixes a black horizon line at odd heights |
| Turning off `query_log`, processor profiles and the query profiler | no measurable change |
| `max_threads` 2–6 for one render query | no change: the pipeline is a single stream |
| Old analyzer, JIT off, short-circuit evaluation off | no change |

### ClickHouse lessons from building this

1. **Analysis and planning dominate.** Only shorter query text helped. Rendering 1×1 pixel still costs 30–40 ms.
2. **Aliases are macros.** An alias used *n* times is analysed *n* times, and nested aliases explode the query tree (once "Query tree is too big", 500k nodes). Two workarounds keep a value computed once:
   - Freeze it as a column in a subquery layer.
   - Bind it with `arrayMap(x -> …, [expr])[1]`, because lambda arguments are not copied.
3. **Every column you carry through a layer costs analysis time.** Even a few small expressions in the combat tick added 6–8 ms each. List only the columns each layer needs, and avoid `SELECT *` across many layers.
4. **JOIN, UNION ALL and GROUP BY are expensive to plan.** A z-buffer built with `UNION ALL + GROUP BY argMin` cost +40 ms per frame. All render sources are therefore one table, and a window function's output order is the painter's algorithm.
5. **Parameterised views are analysed twice.** The SQL is instead stored in `doom.programs` and run as a parameterised query.
6. **`async_insert` defaults to 1** and makes ticks wait tens to hundreds of ms. Ticks send `async_insert = 0`.
7. **`optimize_inverse_dictionary_lookup`** turned `dictGet(...) != 0` into an IN-set that read the whole dictionary every frame (56k rows). It is off in the hot queries.
8. **Lambdas or ARRAY JOIN that reference a large column copy it per element.** This caused 3.6 GB and 20 GB OOMs. Byte data lives in FLAT dictionaries keyed by integers instead.
9. **Doom's own algorithmic shortcuts barely help here.**
   - REJECT culling made frames only 4–10 % faster.
   - Projecting walls to their column range, as in `R_StoreWallRange`, made frames **2× slower**. Plan optimisation jumped from 30 to 150 ms once the `ARRAY JOIN` range depended on an expression. A constant `range(W)` plus a filter is faster.
10. **Dictionaries accept `Array(Tuple(...))` attributes but not `Tuple`.**
11. **`toUInt64` of a negative float returns 0 in 26.11.** A negative view angle silently broke the "use" lookup. Wrap the value in `positiveModulo`.

---

## Move it to any ClickHouse (logical backup)

Everything is in one database, so one backup moves the whole game. The target server needs no WAD file, no repository and no special configuration.

```bash
docker exec doomhouse clickhouse client -q "BACKUP DATABASE doom TO File('/backups/doom.zip')"   # ~105 MB
docker cp doomhouse:/backups/doom.zip .
```

```sql
-- on the target (needs backups.allowed_path; the database must be called doom)
RESTORE DATABASE doom FROM File('/backups/doom.zip');
```

On the restored server, play through ClickHouse's stock HTTP interface. The page itself is stored in `doom.web`:

```
http://<host>:8123/?query=SELECT+body+FROM+doom.web+WHERE+path='index.html'+FORMAT+RawBLOB&http_response_headers={'Content-Type':'text/html;+charset=utf-8'}
```

To log in as another user, append `&user=…&password=…`. The page reuses those credentials for its queries.

## Testing

`tools/doomtest.py` runs the stored SQL programs over HTTP, without a browser. The default host is `127.0.0.1:9090`. Use `--host`, `--user` and `--password` to change it.

```bash
python3 tools/doomtest.py smoke          # all 36 maps: new game → tick → combat → render → status bar
python3 tools/doomtest.py exits          # normal and secret exits, next-map rules
python3 tools/doomtest.py combat         # kill, die, weapon pickup/switch, carry-over, monster drops
python3 tools/doomtest.py missiles       # fireball hits / is sidestepped, rocket kills, barrel explodes
python3 tools/doomtest.py powerups       # damaging floors, radiation suit, invulnerability, secrets, berserk, backpack
python3 tools/doomtest.py monsters       # infighting, sight cone, monsters opening doors, E1M8 boss death, lost soul charge
python3 tools/doomtest.py skills         # things per skill, double ammo, Nightmare respawn, switch textures
python3 tools/doomtest.py ui             # automap, menus, HUD text, intermission/ending screens, save/load, sounds
python3 tools/doomtest.py lines 1 2      # trigger every special line of E1M1 and E1M2
python3 tools/doomtest.py bench 1        # server-side time (and analysis time) per program
python3 tools/doomtest.py png 18 a.png   # render a start position to PNG
python3 tools/loadtest_play.py 127.0.0.1:9090 render 640 400 4 15 5   # v0.1 play load: frames + ticks + combat in parallel
python3 tools/doomtest.py sim            # v0.2 step: deterministic, = the v0.1 programs tic for tic (combat included)
python3 tools/doomtest.py render2        # reference batched renderer: batch = single frames, tiles = full width, interpolation
python3 tools/doomtest.py sim36          # the step and a render on all 36 maps
python3 tools/doomtest.py live           # v0.2 persistent game loop (real time, input latency, exactness), array renderer = render.sql, stream
python3 tools/bench_v02.py run --engine v02 --scenario zigzag --seconds 20    # one measured run (v01 or v02, idle/hold/walk/zigzag/combat/extreme)
python3 tools/bench_v02.py --seconds 15 matrix bench/matrix.json              # the v0.1 vs v0.2 comparison (bench/RESULTS.md)
```

All checks pass (smoke 36, exits 4, combat 8, missiles 4, powerups 6, monsters 5, skills 4, ui 18). `lines` reports some lines as MISS when the test position cannot physically reach them (95 of the 101 special lines on E1M1–E1M2 trigger).

## Project layout

| Path | Contents |
|---|---|
| `Dockerfile`, `docker/` | ClickHouse 26.11 image. The setup lets the HTTP handler serve the page at `/`, sets `user_files` (WAD) and `/backups`, and uses a passwordless `default` user. An init script runs `load.sh` on an empty data directory. |
| `load.sh` | Builds the `doom` database from `freedoom1.wad` by running `sql/*.sql` in order |
| `sql/01–04` | WAD directory, palette, COLORMAP, patch decoding, texture atlas, Dictionaries |
| `sql/02` | All 36 maps (generated by `gen/gen_maps.py`) |
| `sql/05–06` | Wall sides for rendering (back sides stored reversed, pegging, sky, scroll) as span templates |
| `sql/07` | Line special table and the sector heights each special resolves to |
| `sql/08` | Collision, trigger and use grids, teleport targets, monster and weapon tables, session tables |
| `sql/09` | Sprites, masked mid-textures, and `render_objs`: walls, sprites, weapons, hit effects and drops in one table |
| `sql/10` | `doom.programs`, generated by `gen/gen_programs.py` from `sql/programs/*.sql` and the tick SQL in the generator |
| `sql/11–12` | `doom.web` (the page) and `doom.licenses`, generated by `gen/gen_web.py` |
| `sql/13` | Status bar, intermission, title, ending and menu pictures and the HU font → `dict_sbar` |
| `sql/14` | Animated textures, light effects, sector specials, palettes, monster teleporters and usable lines, automap lines, switch textures, sound tables, save tables |
| `sql/15` | v0.2: timeline ring `sim_tl`, `eng_clock`, `eng_input`, `rframe`, and the v0.2 programs (`engine_live`, `render_live`, `render_arr`, the step `predict`/`predict_live`, `*_tl` readers, commits). Generated by `gen/gen_sim.py` |
| `docs/V02_ENGINE.md` | v0.2 design, measurements and ClickHouse lessons |
| `bench/` | measured v0.1 vs v0.2 results (`RESULTS.md`) and the backup → restore check (`restore_check.log`) |
| `web/index.html` | The web client (source for `sql/11`) |
| `tools/` | Test (`doomtest.py`), load (`loadtest_play.py`) and v0.1 vs v0.2 benchmark (`bench_v02.py`, `bench_report.py`) scripts |

After editing `web/index.html`, `gen/gen_programs.py` or `sql/programs/*.sql`, regenerate the SQL and rebuild the image:

```bash
python3 gen/gen_programs.py && python3 gen/gen_sim.py && python3 gen/gen_web.py && docker build -t doomhouse .
```

## Approximations and what's left

- **Line of sight** between monsters (infighting) is approximated by range, and splash damage ignores walls.
- **Sound** propagates by distance, not through connected sectors; the music synthesizer is a simple oscillator/noise "sound card", not an OPL or General MIDI synth.
- **Monster movement** heads straight for its target and slides along walls (Doom picks among 8 directions); lost souls charge in one step.
- **Faces** don't turn toward the attacker or grin at a new weapon; crushed corpses don't turn into gibs; no screen melt between screens, no intermission count-up animation.
- **Menus:** detail, screen size and mouse sensitivity are shown but do nothing; Quit returns to the title.
- No demos, multiplayer or cheats.

## Security

The Docker setup is a demo. The `default` user has no password, and the port is published on `127.0.0.1` only. Set a password and restrict privileges before exposing it anywhere else.

## Licenses

- This repository: **GPL-2.0-or-later** (`LICENSE`)
- Freedoom data (`freedoom1.wad`, downloaded at build time): BSD-3-Clause (`FREEDOOM-COPYING.txt`). Both texts are also stored in the `doom.licenses` table, so they travel with every backup. The web page links to them.
- ClickHouse: Apache-2.0 (not included)
- The combat logic was written from Doom's published constants. No code from other SQL Doom projects is included.
