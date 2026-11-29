# DoomHouse — Doom that runs entirely inside ClickHouse

A single ClickHouse database *is* the game. All of it lives in the `doom` database as tables, Dictionaries and SQL:

- the map data, textures, sprites, sounds and music
- the game logic and the renderer, which computes every pixel (3D view, status bar, automap, menus, intermission and ending screens)
- Freedoom's own strings (messages, level names, ending texts), the web page and the license texts

The browser sends key presses, paints the palette indices it gets back, and acts as the sound card: it plays the sound effects and MIDI music that the database serves, when the database says so.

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

Exits show Doom's intermission (kills, items, secrets, time, par) and then the next map in the original order. After M8 comes the episode's ending text and picture, then the next episode's M1. Secret exits go E1M3→E1M9→E1M4, E2M5→E2M9→E2M6, E3M6→E3M9→E3M7 and E4M2→E4M9→E4M3. Health, armor, ammo and weapons carry over to the next map. If you die, you restart the map.

### The web page

- **Layout:** The game view and the Doom status bar fill the left side and always fit in the window. The right panel shows live metrics and scrolls on its own. These are frame rate, query latency, the input → database round trip, the player row in `doom.player_live`, server CPU and memory, and a log. On narrow screens everything stacks.
- **Resolution:** 320×200, the original Doom resolution, by default. You can change it by hand in the settings panel (presets or any custom size up to 1920×1200; resolution is just a query parameter), and the browser remembers it. Nothing is ever lowered or switched off automatically: weapons, monsters, projectiles and effects are always drawn, and on a slow server the frame rate drops instead.
- **Pipelining:** At start-up the page times the frame query at the chosen resolution and keeps enough frame requests in flight to cover that latency. This only overlaps requests; it does not change what is drawn. Ticks are interpolated between calls, so movement stays smooth.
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
  ├─ game:   programs['new_game'] / ['next_level'], then ['mon_init'] / ['mon_carry']
  ├─ tick:   programs['tick'] or ['tick_move']   INSERT … SELECT (key bits, dt) → doom.player_live (Join engine, 1 row/session)
  ├─ combat: programs['tick_combat']             INSERT … SELECT (fire bit, weapon, dt) → doom.mon_live
  ├─ frame:  programs['render'] SELECT → (pixel UInt32, palette UInt8) RowBinary, several in flight
  ├─ HUD:    programs['stbar'] → 320×32 status bar in the same format, only when its values change
  ├─ layers: programs['automap'] (Tab), ['menu'] / ['hudtext'] on a transparent layer, ['wi_stats'] / ['wi_enter'] / ['finale_text'] / ['finale_pic'] / ['title']
  ├─ audio:  programs['sfx'] (DMX lumps once), ['music'] (the map's MIDI); state carries the sound events to play
  ├─ saves:  programs['save_pl'] / ['save_mon'] / ['load_pl'] / ['load_mon'] / ['saves']
  └─ panels: programs['state'] / ['metrics'] / ['sysinfo'], doom.licenses
```

- **Session state** lives in two `Join` engine tables. `joinGet` reads them, and an `INSERT` overwrites a row instantly (`join_any_take_last_row = 1`). Each table has exactly one writer: the player tick writes `player_live` and the combat tick writes `mon_live`.
- **Static data** is held in Dictionaries. They act as random-access memory for texels, grids and per-map arrays, about 0.5 GB for all 36 maps.
- **Two tick programs:**
  - `tick_move` is cheap, about a third of `tick`. It is used whenever no trigger or item can be reached within one call.
  - The combat tick runs every 4 tics or so while anything is happening, and every 0.5 s while it is calm. Each call simulates all the tics since the last one **tic by tic**, like Doom's thinkers (`arrayFold`): every monster's state machine and the weapon step once per tic, and missiles sweep their whole path. So the outcome does not depend on how often it is called (a test checks that 40 tics of chaingun fire give the same shots in batches of 1 or 8); a slow server only delays when you see it. Each extra tic in a call costs about 1–2 ms.

## Performance

Per-query costs, measured on Docker Desktop with 6 vCPUs and ClickHouse 26.11 (`python3 tools/doomtest.py bench 1`):

| program | time |
|---|---|
| tick / tick_move | ~85 / ~23 ms |
| tick_combat (E1M1, 29 monsters + barrels) | ~170 ms (every ≥ 4 tics; ~200 ms for 18 tics with every monster awake) |
| render 160×100 / 320×200 | ~95 / ~96 ms |

Going from 160×100 to 320×200 is 4× the pixels but costs about the same. **Most of the cost is ClickHouse parsing, analysing and planning each query**, because there is no plan cache. That is why higher resolutions cost little extra.

The picture is never cut down to save time, so on a slow server the frame rate gives way instead. On a 6-vCPU Docker VM, 320×200 runs at about 25–28 fps. More cores buy more frames per second.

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
python3 tools/loadtest_play.py 127.0.0.1:9090 render 640 400 4 15 5   # play load: frames + ticks + combat in parallel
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
| `web/index.html` | The web client (source for `sql/11`) |
| `tools/` | Test and load scripts |

After editing `web/index.html`, `gen/gen_programs.py` or `sql/programs/*.sql`, regenerate the SQL and rebuild the image:

```bash
python3 gen/gen_programs.py && python3 gen/gen_web.py && docker build -t doomhouse .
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
