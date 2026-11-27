# DoomHouse — Doom that runs entirely inside ClickHouse

A single ClickHouse database *is* the game. All of it lives in the `doom` database as tables, Dictionaries and SQL:

- the map data, textures and sprites
- the game logic and the renderer, which computes every pixel
- the web page and the license texts

The browser only sends key presses and paints the palette indices it gets back.

It plays all 36 maps of [Freedoom: Phase 1](https://freedoom.github.io/) (E1M1–E4M9, BSD-3-Clause). The commercial DOOM.WAD is not used.

![E1M1, rendered by ClickHouse at 640×400 with the status bar](docs/gameplay.png)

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
docker logs -f doomhouse     # wait for "[DoomHouse] Done" (about 35 s), then Ctrl-C
```

Open **http://localhost:9090**, pick a map and click **Start game**. Then use the keyboard.

- On first start, the init script turns `freedoom1.wad` into the `doom` database using SQL only (`load.sh`). The steps are listed under [Project layout](#project-layout).
- The data directory is a `tmpfs`, so the container uses **no Docker volumes**. Each start reloads the WAD, which takes about 35 seconds.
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

Exits lead to the next map in the original order. M8 is followed by the next episode's M1. Secret exits go E1M3→E1M9→E1M4, E2M5→E2M9→E2M6, E3M6→E3M9→E3M7 and E4M2→E4M9→E4M3. Health, armor, ammo and weapons carry over to the next map. If you die, you restart the map.

### The web page

- **Layout:** The game view and the Doom status bar fill the left side and always fit in the window. The right panel shows live metrics and scrolls on its own. These are frame rate, query latency, the input → database round trip, the player row in `doom.player_live`, server CPU and memory, and a log. On narrow screens everything stacks.
- **Start-up calibration:** At start-up the page measures this server. It times the frame, tick and combat queries at two resolutions and splits frame cost into a fixed part and a per-pixel part. Then it picks the highest quality and number of in-flight frames that should hold 35 fps on about 60 % of the server's cores. The log shows what was measured and chosen.
- **While playing:** The controller keeps adjusting. It raises in-flight frames, then the tick interval, then lowers quality if fps drops. It raises quality again when there is headroom. Ticks are interpolated between calls, so movement stays smooth.
- **Manual settings:** You can switch mode (with sprites / scene only) and resolution by hand, up to 1920×1200. Any value works, because resolution is just a query parameter.

---

## What is ported

Everything below runs as SQL inside ClickHouse. Numbers and rules follow the Doom 1.9 source (`p_*.c`, `r_*.c`, `st_stuff.c`, `info.c`) unless noted.

### Data loading (`sql/01`–`09`, `13`, `14`)
- WAD directory, PLAYPAL, COLORMAP, PNAMES, TEXTURE1/2, flats, patches and sprites are parsed with `file()` + `RawBLOB` and `reinterpretAs*`. Patch column posts are decoded with a recursive CTE.
- All 36 maps (THINGS, LINEDEFS, SIDEDEFS, VERTEXES, SECTORS, REJECT) are loaded with the map number as the first sort key. One server can host players on different maps at the same time.

### Renderer (`sql/programs/render.sql`, `render_lite.sql`)
- **Walls:** Rays are intersected with wall sides as vector maths. Sides are culled by the REJECT table, back-face and the 90° view.
- **Occlusion:** Each screen column uses a window function ordered far → near, so rows come out in painter's order.
- **Textures:** Doom's texture pegging (upper and lower unpegged, offsets) is supported, and so are scrolling walls (special 48) and per-episode skies.
- **Lighting:** Diminishing light uses COLORMAP: walls by distance, flats by depth, with Doom's fake contrast on axis-aligned walls.
- **Sector light effects:** random flash (1), strobes (2, 3, 4, 12, 13), glow (8) and fire flicker (17). Light levels come from the neighbouring sectors, as in `p_lights.c`.
- **Animated textures:** the full `animdefs` list. Nukage, water, slime, lava and blood flats, plus falls, fire walls and similar wall textures, advance every 8 tics on the wall clock. They keep moving even when you stand still.
- **Masked mid-textures** on two-sided lines (grates, fences, bars): they are transparent, do not occlude, and are clipped to the opening between the two sectors.
- **Sprites:** things and monsters use 8 rotations and mirrored frames. Monsters show walk, attack, pain and death frames.
- **Weapons:** the first-person weapon with its firing frame.
- **Hit effects:** blood (BLUD) on monsters and bullet puffs (PUFF) on walls.
- **Status bar:** STBAR, big red numbers, arms, keys, the ammo table and the Doom face. The face shows 5 pain levels, looks left and right, winces when hurt and has a dead face. All of it is composed from WAD patches by `programs['stbar']`.

### Player and world (`programs['tick']`, `tick_move`)
- **Movement:** Doom's thrust (0.78125, 1.5625 when running), friction 0.90625, radius 16 and step 24. Several tics are integrated in closed form.
- **Standing height:** You stand on the highest floor under your body, as with Doom's `tmfloorz`. Narrow crate stairs can be climbed one 16-unit step at a time.
- **Collision:** checked against nearby lines on a precomputed 16-unit grid, which is the same idea as BLOCKMAP. You slide along walls.
- **Line specials:** about 100 linedef types, stored as data in `sql/07`. That covers walk, switch, door and gun triggers, once or repeatable, and keys. Doors, lifts, floors, ceilings, stairs and crushers run as a state machine over per-sector arrays. Also teleporters, key doors (with a "need a key" message), and normal and secret exits.
- **Items:** health, armor, ammo, backpack, weapons (you switch automatically to a new weapon) and keys.

### Combat (`programs['tick_combat']`)
- **Weapons:** 8 weapons with Doom's ammo costs, refire tics, damage ranges and shotgun pellets.
- **Monsters:** 10 types (zombieman, shotgun guy, imp, demon, spectre, cacodemon, lost soul, baron, cyberdemon, spider mastermind) with Doom's health, speed, pain chance and attacks.
- **Monster AI:** sleep → wake on sight (REJECT plus a grid line-of-sight test) or on gunfire → chase with wall sliding → attack windup → attack, plus pain and death.
- **Ranged attacks follow Doom:** a monster attacks less often the farther away it is (`P_CheckMissileRange`). Hitscan pellets hit with Doom's spread odds. A zombie 1,000 units away hits about 8 % of the time.
- **Damage:** armor absorbs a third of incoming damage. You see a red flash when hit, and dying stops movement.
- **Drops:** zombiemen drop a clip (5 bullets) and shotgun guys drop a shotgun (4 shells). You pick them up by walking over them.
- **Randomness:** random numbers are `cityHash64(session, tick, monster, purpose)`, so the same inputs give the same results.

---

## How it works

```
browser (web/index.html = doom.web)
  ├─ boot:   SELECT name, sql FROM doom.programs        ← the "program" is SQL text stored in a table
  ├─ game:   programs['new_game'] / ['next_level'], then ['mon_init'] / ['mon_carry']
  ├─ tick:   programs['tick'] or ['tick_move']   INSERT … SELECT (key bits, dt) → doom.player_live (Join engine, 1 row/session)
  ├─ combat: programs['tick_combat']             INSERT … SELECT (fire bit, weapon, dt) → doom.mon_live
  ├─ frame:  programs['render'] SELECT → (pixel UInt32, palette UInt8) RowBinary, several in flight
  ├─ HUD:    programs['stbar'] → 320×32 status bar in the same format, only when its values change
  └─ panels: programs['state'] / ['metrics'] / ['sysinfo'], doom.licenses
```

- **Session state** lives in two `Join` engine tables. `joinGet` reads them, and an `INSERT` overwrites a row instantly (`join_any_take_last_row = 1`). Each table has exactly one writer: the player tick writes `player_live` and the combat tick writes `mon_live`.
- **Static data** is held in Dictionaries. They act as random-access memory for texels, grids and per-map arrays, about 0.5 GB for all 36 maps.
- **Two tick programs:**
  - `tick_move` is cheap, about a third of `tick`. It is used whenever no trigger or item can be reached within one call.
  - The combat tick runs every 0.5 s while no monster is awake.

## Performance

Per-query costs, measured on Docker Desktop with 6 vCPUs and ClickHouse 26.11 (`python3 tools/doomtest.py bench 1`):

| program | time |
|---|---|
| tick / tick_move | ~50 / ~16 ms |
| tick_combat (E1M1, 29 monsters) | ~50–65 ms |
| render_lite 160×100 (scene only) | ~27 ms |
| render 160×100 / 320×200 / 640×400 / 960×600 | ~62 / ~69 / ~78 / ~89 ms |

Going from 320×200 to 960×600 is 9× the pixels but only about +20 ms. **Most of the cost is ClickHouse parsing, analysing and planning each query**, because there is no plan cache. That is why the start-up calibration models frame cost as "fixed + per pixel".

On a 6-vCPU machine the page starts at 256×160 with sprites. It holds about 33–35 fps even in combat, with ~4 frames in flight. More cores buy higher resolution almost for free.

### What was tuned, and what was not worth it

Each change was measured against the same load (`tools/loadtest_play.py`) and kept only if it helped:

| change | result |
|---|---|
| `query_plan_enable_optimizations = 0` on `render` | **5–20 % faster**, with byte-identical output. Plan optimisation alone was ~18 ms per frame. It stays on for `render_lite`, which gets slower without it at high resolution. |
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
python3 tools/doomtest.py lines 1 2      # trigger every special line of E1M1 and E1M2
python3 tools/doomtest.py bench 1        # server-side time (and analysis time) per program
python3 tools/doomtest.py png 18 a.png   # render a start position to PNG
python3 tools/loadtest_play.py 127.0.0.1:9090 render 640 400 4 15 5   # play load: frames + ticks + combat in parallel
```

All `smoke`, `exits` and `combat` checks pass. `lines` reports some lines as MISS when the test position cannot physically reach them (95 of the 101 special lines on E1M1–E1M2 trigger).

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
| `sql/13` | Status bar patches → `dict_sbar` |
| `sql/14` | Animated texture table and sector light effects |
| `web/index.html` | The web client (source for `sql/11`) |
| `tools/` | Test and load scripts |

After editing `web/index.html`, `gen/gen_programs.py` or `sql/programs/*.sql`, regenerate the SQL and rebuild the image:

```bash
python3 gen/gen_programs.py && python3 gen/gen_web.py && docker build -t doomhouse .
```

## Not implemented

- **Projectiles:** fireballs, rockets and plasma are not shown as flying objects. Monster projectiles are approximated as delayed instant hits with distance-based accuracy. There is no splash damage.
- **Monsters:** no infighting, no monster–monster collision, monsters don't open doors, and there is no chaingunner (so no chaingun drop). Pathing is "walk at the player, slide along walls".
- **Other:** no damaging floors, power-up effects (invisibility, invulnerability, radiation suit), sound, switch texture swap, secret counter or difficulty selection.
- **Bullet puffs** are Doom-sized, so they are only a few pixels at low resolutions.

## Security

The Docker setup is a demo. The `default` user has no password, and the port is published on `127.0.0.1` only. Set a password and restrict privileges before exposing it anywhere else.

## Licenses

- This repository: **GPL-2.0-or-later** (`LICENSE`)
- Freedoom data (`freedoom1.wad`, downloaded at build time): BSD-3-Clause (`FREEDOOM-COPYING.txt`). Both texts are also stored in the `doom.licenses` table, so they travel with every backup. The web page links to them.
- ClickHouse: Apache-2.0 (not included)
- The combat logic was written from Doom's published constants. No code from other SQL Doom projects is included.
