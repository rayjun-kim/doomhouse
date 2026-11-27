#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Generator for 10_programs.sql — fills the doom.programs table (name → SQL text).

The tick programs (one INSERT … SELECT = dt tics) are generated here; the render programs are sql/programs/*.sql taken as-is.
The client (web page) fetches the SQL from this table at start-up and only changes parameters — all the logic is in the database.

ClickHouse query cost rules learned by measuring (the basis for the tick design, on 2 vCPUs):
  * With the default async_insert=1, INSERTs are buffered and wait tens to hundreds of ms → tick INSERTs use async_insert=0.
  * Analysis (query text → plan) costs more than execution. Big lambdas and long expressions cost the same even with no data.
    (writing the tick as 'general geometry' took 80 ms+ for analysis alone) → geometry moved into the precomputed grids of 08_grid.sql,
    and the runtime tick does only a few dictGets plus small integer/array operations.
  * No JOIN or GROUP BY. Alias chains are cut with subquery layers (a layer itself costs ~1 ms).
  * One MV = the fixed cost of one more query → sector state lives in the player row as arrays, so there is a single MV.
  * The runtime is plain SQL only: SQL UDFs are global objects that a logical database backup does not include, so they are not used.
"""

import os
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + '/'
STEP, HEIGHT, F = 24, 56, 0.90625

ACT = "Tuple(UInt16, Float64, Float64, Float64, Float64, Float64, UInt16, UInt8, UInt8, UInt8)"
NONE = 4294967295

def key16(x, y):   # 16-unit grid cell key (map origin X0, Y0 and cells per row NX are passed down through the layers)
    return (f"(M * 16777216 + toUInt64(greatest(0, floor(({x} - X0) / 16))) "
            f"+ toUInt64(greatest(0, floor(({y} - Y0) / 16))) * NX)")

def d2(x, y, l):   # squared distance from point (x, y) to line l = (x1, y1, dx, dy, …). The projection ratio t is computed once with a 1-element array lambda
    return (f"arrayMin(t -> pow({x} - {l}.1 - t * {l}.3, 2) + pow({y} - {l}.2 - t * {l}.4, 2), "
            f"[greatest(0, least(1, (({x} - {l}.1) * {l}.3 + ({y} - {l}.2) * {l}.4) / ({l}.3 * {l}.3 + {l}.4 * {l}.4)))])")

def portal_blocks(l):  # two-sided line: blocks if the opening is lower than the player, the step is too high, or there is not enough headroom
    a, b = f"{l}.6", f"{l}.7"
    return (f"(least(cl[{a}], cl[{b}]) - greatest(fl[{a}], fl[{b}]) < {HEIGHT} "
            f"OR greatest(fl[{a}], fl[{b}]) - oz > {STEP} OR least(cl[{a}], cl[{b}]) - oz < {HEIGHT})")

def blocked(c):    # blocking lines within radius 16 of each of 4 points (every 1/4, at most 22.5 units apart) on the path to candidate c.
    #   A line already within 16 (teleport arrival, start position, …) only blocks moves that get 'closer' → you never get stuck to a wall forever
    return (f"arrayExists(q -> arrayExists(l -> {d2('q.1', 'q.2', 'l')} < least(256, {d2('ox', 'oy', 'l')} - 0.01) AND (l.5 = 1 OR {portal_blocks('l')}), "
            f"dictGet('doom.dict_fine', 'lines', {key16('q.1', 'q.2')})), "
            f"arrayMap(f -> (ox + ({c}.1 - ox) * f, oy + ({c}.2 - oy) * f), [0.25, 0.5, 0.75, 1.]))")

def stand_z(x, y, sec, fls):  # standing height = Doom's tmfloorz: the highest floor of all sectors the body (radius 16) overlaps.
    #   One foot on a low step is enough to stand at its height, so narrow crate stairs (16 each) can be climbed one step at a time
    return (f"greatest({fls}[{sec} + 1], arrayMax(arrayPushBack(arrayMap(l -> if(l.5 = 0 AND {d2(x, y, 'l')} < 256, greatest({fls}[l.6], {fls}[l.7]), -1e9), "
            f"dictGet('doom.dict_fine', 'lines', {key16(x, y)})), -1e9)))")

def side(x, y, w):  # which side of line w = (id, x1, y1, dx, dy): < 0 means front (right)
    return f"({w}.4 * ({y} - {w}.3) - {w}.5 * ({x} - {w}.2))"

def crossed(w):    # the move (ox,oy)→(nx,ny) crosses line w
    return (f"(({side('ox', 'oy', w)} < 0) != ({side('nx', 'ny', w)} < 0) "
            f"AND (((nx - ox) * ({w}.3 - oy) - (ny - oy) * ({w}.2 - ox)) < 0) "
            f"!= (((nx - ox) * ({w}.3 + {w}.5 - oy) - (ny - oy) * ({w}.2 + {w}.4 - ox)) < 0))")

def mvto(cur, tgt, v):
    return f"{cur} + greatest(-({v}), least({v}, {tgt} - {cur}))"

KEY_MSG = "multiIf(dk = 1, 'You need a blue key to activate this object', dk = 2, 'You need a yellow key to activate this object', dk = 4, 'You need a red key to activate this object', '')"
P0 = "session, keys, dt, dtf, M, X0, Y0, NX, NX8, tick, ox, oy, oz, okeys, ex0, fl, cl, mv, mp, inv, used, picked, omsg, omsg_tick, use_edge, angle"
PM = "session, keys, dt, dtf, M, X0, Y0, NX, tick, ox, oy, oz, okeys, ex0, fl, cl, angle"
P1 = "session, keys, dt, dtf, M, X0, Y0, NX, tick, okeys, fl, cl, mv, mp, omsg, omsg_tick"

def open_path(e):
    pts = [(f"(fx + fmx * {e * f})", f"(fy + fmy * {e * f})") for f in (1 / 3, 2 / 3, 1)]
    return " AND ".join(f"dictGetUInt8('doom.dict_fine', 'open', {key16(x, y)}) = 1" for x, y in pts)

def bind(name, expr, body):  # compute an expression once and bind it to a name: aliases are copied on every reference, lambda arguments are not
    return f"arrayMap({name} -> {body}, [{expr}])[1]"

# State machine of one active sector (args: m phase, h number of the fired action, p action, sec sector, f/c current floor/ceiling)
SECTOR = bind("m1", """multiIf(h = 0, m,
            acts[h].10 = 6, if(p.9 = 1, (toUInt8(0), toUInt16(0)), m),
            acts[h].10 = 1 AND p.10 = 1 AND m.1 IN (1, 2), (toUInt8(3), toUInt16(0)),
            acts[h].10 = 1 AND p.10 = 1 AND m.1 = 3, (toUInt8(1), toUInt16(0)),
            m.1 = 0, (toUInt8(1), toUInt16(0)), m)""",
  bind("p1", "if(h > 0 AND m.1 = 0 AND acts[h].10 != 6, acts[h], p)",
    bind("hh", f"({mvto('f', 'if(m1.1 = 1, p1.2, p1.4)', 'if(m1.1 IN (1, 3), p1.6 * dtf, 0)')}, "
               f"{mvto('c', 'if(m1.1 = 1, p1.3, p1.5)', 'if(m1.1 IN (1, 3), p1.6 * dtf, 0)')})",
      bind("sq", f"sec = fsec AND hh.2 < c AND hh.2 < greatest(hh.1, pfl) + {HEIGHT}",
        """(if(sq, f, hh.1), if(sq, c, hh.2),
            multiIf(sq AND p1.10 IN (1, 2), (toUInt8(1), toUInt16(0)), sq, m1,
                    m1.1 = 1 AND hh.1 = p1.2 AND hh.2 = p1.3, (toUInt8(if(p1.8 = 1, 2, 0)), p1.7),
                    m1.1 = 3 AND hh.1 = p1.4 AND hh.2 = p1.5, (toUInt8(if(p1.9 = 1, 4, 0)), p1.7),
                    m1.1 IN (2, 4) AND m1.2 <= dt, (toUInt8(if(m1.1 = 4, 1, 3)), toUInt16(0)),
                    m1.1 IN (2, 4), (m1.1, toUInt16(m1.2 - dt)), m1), p1)"""))))

tick = f"""-- Tick program (doom.programs 'tick'). parameters: sess, seq, keys (bits), dt (tics to advance, at most 5)
-- key bits: 1 forward 2 back 4 turn left 8 turn right 16 strafe left 32 strafe right 64 run 128 use 256 fire
-- Doom's own values: forward thrust 0.78125 (run 1.5625)/tic, strafe 0.75 (1.25), friction {F}, turn 640·1280 BAM/tic, radius 16, step {STEP}, height {HEIGHT}.
-- Flow: A integrate movement (closed form) → B collision (candidates [diagonal, x, y, stay], exact distance to 16-unit grid lines at 4 path points)
--       → C exact sector of the new position, crossed walk lines, use (Space) target, item pickup → D key check and triggers → teleport/exit
--       → E state machine of moving sectors (doors, lifts, floors, ceilings, crushers, stairs) → F write back the height arrays
-- Line special actions were unpacked into data in 07/08 (acts in dict_trig), so this query does not know line types.
-- Planning cost rules: one subquery layer ≈ 1–2 ms (more when deeper), aliases are copied on every reference
--   → only 9 layers, and intermediate values used more than once are 'bound' with arrayMap(x -> …, [expr])[1] so they are computed once.
INSERT INTO doom.player_live
-- F) final: write the moved sector heights into the map-wide sector arrays
SELECT session, toUInt8(M) AS map, tick, fx AS x, fy AS y, {stand_z('fx', 'fy', 'fsec', 'fl2')} AS z, fa AS angle, fmx AS momx, fmy AS momy,
       keys, okeys AS prev_keys, fsec AS sector, ex AS exited, now64(3) AS ts,
       arrayMap((v, a) -> if(a > 0, res[a].1, v), fl, dictGet('doom.dict_map', 'actmap', M)) AS fl2,
       arrayMap((v, a) -> if(a > 0, res[a].2, v), cl, dictGet('doom.dict_map', 'actmap', M)) AS cl2,
       arrayMap(r -> r.3, res) AS mv2, arrayMap(r -> r.4, res) AS mp2,
       ninv AS inv, nused AS used, npicked AS picked, if(nmsg != '', nmsg, omsg) AS msg, if(nmsg != '', tick, omsg_tick) AS msg_tick, ext,
       -- may the next tick be the light tick_move: quiet cell (no walk line or item within 100) + no moving sector + not exiting
       toUInt8(dictGetUInt8('doom.dict_fine', 'calm', {key16('fx', 'fy')}) = 1 AND arrayAll(r -> r.3.1 = 0, res) AND ex = 0) AS quiet
FROM (
  -- E) per active sector: fire (new action if stopped, manual doors toggle open↔closed, stop command) → move for dt tics → stop or reopen when blocked by something below → phase transition
  --    phase 0 stopped / 1 to target A / 2 waiting / 3 to target B / 4 repeat wait
  SELECT {P1}, fx, fy, fa, fsec, fmx, fmy, ex, nused, npicked, ninv, nmsg,
    arrayMap((m, h, p, sec, f, c) -> {SECTOR}, mv, hv, mp, dictGet('doom.dict_map', 'actsec', M), secf, secc) AS res,
    -- render extrapolation limit: if the 1/3, 2/3 and end points of a 4-tic path along the momentum are all 'cells without lines', the renderer may draw that far ahead without passing through walls
    if({open_path(4)}, 4., 0.) AS ext
  FROM (
    -- D2) assign fired actions to active sectors, teleport result, messages
    SELECT {P1}, acts, arrayMap(a -> arrayFirstIndex(x -> x.1 = a, acts), arrayEnumerate(mv)) AS hv,
      arrayMap(s -> fl[s + 1], dictGet('doom.dict_map', 'actsec', M)) AS secf, arrayMap(s -> cl[s + 1], dictGet('doom.dict_map', 'actsec', M)) AS secc,
      if(ti > 0, dst.1, nx) AS fx, if(ti > 0, dst.2, ny) AS fy, if(ti > 0, dst.3, angle) AS fa, if(ti > 0, vt[ti].4.5, nsec) AS fsec,
      fl[fsec + 1] AS pfl, if(ti > 0, 0., momx) AS fmx, if(ti > 0, 0., momy) AS fmy, ex, nused, npicked, ninv,
      multiIf(ex > ex0, 'Level complete!', dk != 0, {KEY_MSG},
              bitAnd(ninv, bitNot(inv)) = 1, 'Picked up a blue keycard.', bitAnd(ninv, bitNot(inv)) = 2, 'Picked up a yellow keycard.',
              bitAnd(ninv, bitNot(inv)) = 4, 'Picked up a red keycard.', length(npicked) > length(picked), 'Picked up an item.', '') AS nmsg
    FROM (
      -- D) trigger checks (type, single use, key) → action list, teleport, exit
      SELECT {P1}, nx, ny, nsec, momx, momy, angle, inv, picked, npicked, ninv, ex0,
        arrayFilter(t -> (t.4.1 = 1) = (t.2 = 1) AND NOT (t.4.2 = 1 AND has(used, t.1))
                         AND (t.4.3 = 0 OR bitAnd(ninv, t.4.3) != 0) AND (t.4.4 != 1 OR (t.3 AND t.4.5 > 0)), tli) AS vt,
        arrayFlatten(arrayMap(t -> dictGet('doom.dict_trig', 'acts', M * 65536 + t.1), vt)) AS acts,
        arrayFirstIndex(t -> t.4.4 = 1, vt) AS ti,
        dictGet('doom.dict_trig', ('dx', 'dy', 'da'), M * 65536 + vt[ti].1) AS dst,
        if(ex0 > 0, ex0, arrayMax(arrayPushBack(arrayMap(t -> if(t.4.4 IN (2, 3), t.4.4 - 1, 0), vt), 0))) AS ex,
        arrayConcat(used, arrayMap(t -> t.1, arrayFilter(t -> t.4.2 = 1, vt))) AS nused,
        {bind('u', 'tli[1]', 'if(u.2 = 0 AND u.4.1 != 1 AND u.4.3 != 0 AND bitAnd(ninv, u.4.3) = 0, u.4.3, 0)')} AS dk
      FROM (
        -- C) exact sector of the new position (which side of the nearest line; cells without lines use the cell sector), item pickup (box of radius 16+20) → keys,
        --    trigger candidates (line, walk?, crossed front→back?, definition): the use target (precomputed 8-unit cells × 64 directions) first, then crossed walk lines
        SELECT {P1}, nx, ny, momx, momy, angle, inv, used, picked, ex0,
          {bind('cell', f"dictGet('doom.dict_fine', ('sector', 'lines'), {key16('nx', 'ny')})",
                f"if(empty(cell.2), cell.1, toUInt64(arraySort(arrayMap(l -> ({d2('nx', 'ny', 'l')}, if(l.3 * (ny - l.2) - l.4 * (nx - l.1) < 0, l.6, l.7)), cell.2))[1].2 - 1))")} AS nsec,
          arrayFilter(it -> abs(it.2 - nx) < 36 AND abs(it.3 - ny) < 36 AND NOT has(picked, it.1), dictGet('doom.dict_map', 'items', M)) AS got,
          arrayConcat(picked, arrayMap(it -> it.1, got)) AS npicked,
          toUInt8(bitOr(inv, arrayFold((acc, it) -> bitOr(acc, it.4), got, toUInt8(0)))) AS ninv,
          arrayMap(t -> (t.1, t.2, t.3, dictGet('doom.dict_trig', ('trig', 'once', 'keyreq', 'special_kind', 'dsec'), M * 65536 + t.1)),
            arrayConcat(
              {bind('ul', f"if(use_edge, dictGetUInt32('doom.dict_use', 'line', (M * 16777216 + toUInt64(greatest(0, floor((nx - X0) / 8))) + toUInt64(greatest(0, floor((ny - Y0) / 8))) * NX8) * 64 + toUInt64(positiveModulo(toInt64(round(angle / (2 * pi()) * 64)), 64))), {NONE})",
                    f"if(ul != {NONE}, [(ul, toUInt8(0), true)], [])")},
              arrayMap(w -> (w.1, toUInt8(1), {side('ox', 'oy', 'w')} < 0), arrayFilter(w -> {crossed('w')},
                arrayDistinct(arrayConcat(dictGet('doom.dict_fine', 'walk', {key16('ox', 'oy')}),
                                          dictGet('doom.dict_fine', 'walk', {key16('(ox + nx) / 2', '(oy + ny) / 2')}),
                                          dictGet('doom.dict_fine', 'walk', {key16('nx', 'ny')}))))))) AS tli
        FROM (
          SELECT {P0}, sel.1 AS nx, sel.2 AS ny,
            if(abs(sel.3) + abs(sel.4) < 0.0625 AND bitAnd(keys, 51) = 0, 0, sel.3) AS momx,
            if(abs(sel.3) + abs(sel.4) < 0.0625 AND bitAnd(keys, 51) = 0, 0, sel.4) AS momy
          FROM (
            -- B) first unblocked candidate of [diagonal, x only, y only] (4 = stay if all are blocked) → (x, y, momentum x, momentum y)
            SELECT {P0},
              {bind('k', f"if(ex0 > 0, 4, arrayFirstIndex(b -> NOT b, arrayPushBack(arrayMap(c -> {blocked('c')}, arrayResize(cands, 3)), false)))",
                    "(cands[k].1, cands[k].2, cmom[k].1, cmom[k].2)")} AS sel
            FROM (
              -- A) movement over dt tics: each tic a = m + T, position += a, m = {F}·a, integrated in closed form → 4 candidates
              SELECT {P0},
                [(ox + dtf * tx / {1 - F} + (a1x - tx / {1 - F}) * gsum, oy + dtf * ty / {1 - F} + (a1y - ty / {1 - F}) * gsum),
                 (ox + dtf * tx / {1 - F} + (a1x - tx / {1 - F}) * gsum, oy),
                 (ox, oy + dtf * ty / {1 - F} + (a1y - ty / {1 - F}) * gsum),
                 (ox, oy)] AS cands,
                [({F} * (tx / {1 - F} + (a1x - tx / {1 - F}) * glast), {F} * (ty / {1 - F} + (a1y - ty / {1 - F}) * glast)),
                 ({F} * (tx / {1 - F} + (a1x - tx / {1 - F}) * glast), 0.),
                 (0., {F} * (ty / {1 - F} + (a1y - ty / {1 - F}) * glast)),
                 (0., 0.)] AS cmom
              FROM (
                SELECT {P0},
                  fwd * cos(angle) - side * sin(angle) AS tx, fwd * sin(angle) + side * cos(angle) AS ty,
                  greatest(-30, least(30, omx + tx)) AS a1x, greatest(-30, least(30, omy + ty)) AS a1y,
                  (1 - pow({F}, dtf)) / {1 - F} AS gsum, pow({F}, dtf - 1) AS glast
                FROM (
                  SELECT session, keys, least(greatest(dt0, 1), 5) AS dt, toFloat64(dt) AS dtf,
                    toUInt64(joinGet('doom.player_live', 'map', session)) AS M,
                    dictGetFloat64('doom.dict_mapinfo', 'x0', M) AS X0, dictGetFloat64('doom.dict_mapinfo', 'y0', M) AS Y0,
                    toUInt64(dictGetUInt32('doom.dict_mapinfo', 'nx16', M)) AS NX, toUInt64(dictGetUInt32('doom.dict_mapinfo', 'nx8', M)) AS NX8,
                    joinGet('doom.player_live', 'tick', session) + dt AS tick,
                    joinGet('doom.player_live', 'x', session) AS ox, joinGet('doom.player_live', 'y', session) AS oy,
                    joinGet('doom.player_live', 'z', session) AS oz,
                    joinGet('doom.player_live', 'momx', session) AS omx, joinGet('doom.player_live', 'momy', session) AS omy,
                    joinGet('doom.player_live', 'keys', session) AS okeys, joinGet('doom.player_live', 'exited', session) AS ex0,
                    joinGet('doom.player_live', 'fl', session) AS fl, joinGet('doom.player_live', 'cl', session) AS cl,
                    joinGet('doom.player_live', 'mv', session) AS mv, joinGet('doom.player_live', 'mp', session) AS mp,
                    joinGet('doom.player_live', 'inv', session) AS inv,
                    joinGet('doom.player_live', 'used', session) AS used, joinGet('doom.player_live', 'picked', session) AS picked,
                    joinGet('doom.player_live', 'msg', session) AS omsg, joinGet('doom.player_live', 'msg_tick', session) AS omsg_tick,
                    bitTest(keys, 6) AS run,
                    bitTest(keys, 7) AND NOT bitTest(okeys, 7) AS use_edge,
                    (toInt8(bitTest(keys, 0)) - toInt8(bitTest(keys, 1))) * if(run, 1.5625, 0.78125) AS fwd,
                    (toInt8(bitTest(keys, 4)) - toInt8(bitTest(keys, 5))) * if(run, 1.25, 0.75) AS side,
                    joinGet('doom.player_live', 'angle', session)
                      + (toInt8(bitTest(keys, 2)) - toInt8(bitTest(keys, 3))) * if(run, 0.1227, 0.0614) * dtf AS angle
                  FROM (SELECT {{sess:UInt64}} AS session, {{seq:UInt64}} AS seq, if(joinGet('doom.mon_live', 'dead', toUInt64({{sess:UInt64}})) = 1, toUInt16(0), {{keys:UInt16}}) AS keys, {{dt:UInt8}} AS dt0)
                )
              )
            )
          )
        )
      )
    )
  )
)
SETTINGS max_threads = 1, optimize_inverse_dictionary_lookup = 0
"""


def tick_move():
    """Lightweight movement-only tick: the web page uses it instead when the cell is 'quiet', no sector is moving and use is not pressed.
    It computes only movement, collision, sector and the extrapolation limit, and copies the rest of the state (sector heights, keys, items, …)."""
    i = tick.index("            -- B) first unblocked candidate of [diagonal, x only, y only]")
    j = tick.index("                  FROM (SELECT {sess:UInt64} AS session")
    ab = tick[i:j].replace("{P0}", "PM").replace(P0, PM)
    return f"""-- Movement-only tick (doom.programs 'tick_move'). Same parameters as tick. The web page uses it only when the previous tick set quiet=1 and use is not pressed.
--   quiet = no walk trigger line or pickable item within 100 of the current cell (hot_cells in 08), and no sector is moving.
--   One call moves at most 5 tics × ~17 units = 85 units, so it cannot reach a trigger or an item. The query is about 1/3 the size of tick.
INSERT INTO doom.player_live
SELECT session, toUInt8(M) AS map, tick, nx AS x, ny AS y, {stand_z('nx', 'ny', 'nsec', 'fl')} AS z, angle, momx, momy, keys, okeys AS prev_keys, nsec AS sector,
       toUInt8(0) AS exited, now64(3) AS ts, fl, cl,
       joinGet('doom.player_live', 'mv', session) AS mv, joinGet('doom.player_live', 'mp', session) AS mp, joinGet('doom.player_live', 'inv', session) AS inv,
       joinGet('doom.player_live', 'used', session) AS used, joinGet('doom.player_live', 'picked', session) AS picked,
       joinGet('doom.player_live', 'msg', session) AS msg, joinGet('doom.player_live', 'msg_tick', session) AS msg_tick,
       if({open_path(4).replace('fx', 'nx').replace('fy', 'ny').replace('fmx', 'momx').replace('fmy', 'momy')}, 4., 0.) AS ext,
       dictGetUInt8('doom.dict_fine', 'calm', {key16('nx', 'ny')}) AS quiet
FROM (
  SELECT {PM}, nx, ny, momx, momy,
    {bind('cell', f"dictGet('doom.dict_fine', ('sector', 'lines'), {key16('nx', 'ny')})",
          f"if(empty(cell.2), cell.1, toUInt64(arraySort(arrayMap(l -> ({d2('nx', 'ny', 'l')}, if(l.3 * (ny - l.2) - l.4 * (nx - l.1) < 0, l.6, l.7)), cell.2))[1].2 - 1))")} AS nsec
  FROM (
    SELECT {PM}, sel.1 AS nx, sel.2 AS ny,
      if(abs(sel.3) + abs(sel.4) < 0.0625 AND bitAnd(keys, 51) = 0, 0, sel.3) AS momx,
      if(abs(sel.3) + abs(sel.4) < 0.0625 AND bitAnd(keys, 51) = 0, 0, sel.4) AS momy
    FROM (
{ab}                  FROM (SELECT {{sess:UInt64}} AS session, {{seq:UInt64}} AS seq, if(joinGet('doom.mon_live', 'dead', toUInt64({{sess:UInt64}})) = 1, toUInt16(0), {{keys:UInt16}}) AS keys, {{dt:UInt8}} AS dt0)
                  )
                )
              )
            )
          )
        )
SETTINGS max_threads = 1, optimize_inverse_dictionary_lookup = 0
"""

def rnd(i, salt):  # deterministic random number in [0, 1): hash of session, combat tick, monster number and a per-purpose salt
    return f"(cityHash64(session, mtick, {i}, {salt}) % 65536) / 65536"

def seg_cross(ax, ay, bx, by, l):  # does segment A→B cross line l (x1, y1, dx, dy)
    return (f"((({bx} - {ax}) * ({l}.2 - {ay}) - ({by} - {ay}) * ({l}.1 - {ax}) < 0) "
            f"!= (({bx} - {ax}) * ({l}.2 + {l}.4 - {ay}) - ({by} - {ay}) * ({l}.1 + {l}.3 - {ax}) < 0) "
            f"AND ({l}.3 * ({ay} - {l}.2) - {l}.4 * ({ax} - {l}.1) < 0) != ({l}.3 * ({by} - {l}.2) - {l}.4 * ({bx} - {l}.1) < 0))")

def sight(x, y, d):  # line of sight player → (x, y): every 24 units, test the 16-unit cell's lines for a crossing 'sight blocker' (one-sided wall, blocking line, closed door)
    blk = "(l.5 = 1 OR least(cl[l.6], cl[l.7]) <= greatest(fl[l.6], fl[l.7]))"
    return (f"NOT arrayExists(q -> arrayExists(l -> {blk} AND {seg_cross('px', 'py', x, y, 'l')}, dictGet('doom.dict_fine', 'lines', {key16('q.1', 'q.2')})), "
            f"arrayMap(f -> (px + ({x} - px) * f, py + ({y} - py) * f), arrayMap(i -> i / ceil({d} / 24), range(toUInt32(ceil({d} / 24)) + 1))))")

def mon_blocked(cx, cy, x, y, r, fly, sec):  # is the monster move candidate (cx, cy) blocked (radius capped at 24 because of the grid range)
    portal = f"(least(cl[l.6], cl[l.7]) - greatest(fl[l.6], fl[l.7]) < 56 OR greatest(fl[l.6], fl[l.7]) - fl[{sec} + 1] > 24)"
    return (f"arrayExists(l -> {d2(cx, cy, 'l')} < least(pow(least({r}, 24), 2), {d2(x, y, 'l')} - 0.01) AND (l.5 = 1 OR ({fly} = 0 AND {portal})), "
            f"dictGet('doom.dict_fine', 'lines', {key16(cx, cy)}))")

MON = "Tuple(Int32, Float64, Float64, UInt32, UInt8, Int16, Int32, UInt8)"
# State machine of one monster. args: i number, t type, h health (after this tick's shot), x y position, sec sector, s state, tm timer, d distance, L line of sight
FXT = "CAST([], 'Array(Tuple(Float64, Float64, Float64, UInt8, DateTime64(3)))')"
DRT = "CAST([], 'Array(Tuple(Float64, Float64, UInt32, UInt8))')"   # dropped items (x, y, sector, 1 clip / 2 shotgun)

def wall_hit(rng):  # distance to the first line within rng on the player's aim line (px, py, pa) that 'blocks bullet height (z+36)' (1e9 if none)
    blk = "(l.5 = 1 OR least(cl[l.6], cl[l.7]) <= greatest(fl[l.6], fl[l.7]) OR pz + 36 < greatest(fl[l.6], fl[l.7]) OR pz + 36 > least(cl[l.6], cl[l.7]))"
    return (f"arrayMin(arrayPushBack(arrayMap(l -> ((l.1 - px) * l.4 - (l.2 - py) * l.3) / (cos(pa) * l.4 - sin(pa) * l.3), "
            f"arrayFilter(l -> {blk} AND {seg_cross('px', 'py', f'(px + cos(pa) * {rng})', f'(py + sin(pa) * {rng})', 'l')}, "
            f"arrayFlatten(arrayMap(q -> dictGet('doom.dict_fine', 'lines', {key16('q.1', 'q.2')}), "
            f"arrayMap(f -> (px + cos(pa) * f, py + sin(pa) * f), range(0, toUInt32({rng}) + 16, 16)))))), 1e9))")

MONSTER = bind("md", "dictGet('doom.dict_mtype', ('radius', 'speed', 'pain', 'atk', 'dmin', 'dmax', 'pellets', 'windup', 'cool', 'fly'), t)",
  bind("s1", f"""multiIf(s = 4, 4, h <= 0, 4, i = tgt AND {rnd('i', 1)} * 256 < md.3, 3,
                        s = 0 AND ((L AND d < 1500) OR (fired AND d < 1200) OR i = tgt), 1, s)""",
    bind("tm1", "if(s1 != s, multiIf(s1 = 3, 8, s1 = 1, 15, 0), tm - dt)",
      bind("mv", f"""if(s1 = 1 AND d > md.1 + 30,
                 arrayMap(st -> arrayFirst(c -> NOT {mon_blocked('c.1', 'c.2', 'x', 'y', 'md.1', 'md.10', 'sec')},
                     [(x + (px - x) / d * st, y + (py - y) / d * st), (x + (px - x) / d * st, y), (x, y + (py - y) / d * st), (x, y)]),
                   [md.2 * dt])[1], (x, y))""",
        # ranged attack decisions get rarer with distance, like Doom's P_CheckMissileRange: pass chance (256 - min(200, distance - 64 [- 128 without melee])) / 256
        # (spider mastermind and cyberdemon halve the distance)
        bind("atk_go", f"""s1 = 1 AND tm1 <= 0 AND L AND (md.4 != 2 OR d < md.1 + 50)
                         AND {rnd('i', 2)} < 0.07 * dt * if(md.4 = 2, 1, (256 - least(200, greatest(0, d - 64 - if(md.4 = 1, 128, 0)) / if(t IN (7, 16), 2, 1))) / 256)""",
          bind("shoot", "s1 = 2 AND tm1 <= 0",
            # hitscan (atk 1) is checked per pellet like the original: aim angle += (P_Random() - P_Random()) × 2^20 (triangular, ±22°);
            # chance it lands within the player's radius 16 = 1 - (1 - tolerance/256)^2. About 8 % beyond 1,000 units, about 25 % at 300.
            # projectiles (atk 3) have no flying missile, so they use a distance-based hit chance; melee (atk 2) always hits
            bind("dmg", f"""if(shoot AND L, toInt32(arraySum(arrayMap(k -> if(multiIf(md.4 = 2, true,
                              md.4 = 1, {rnd('i * 8 + k', 5)} < 1 - pow(1 - least(1, atan(16 / greatest(d, 1)) / (2 * pi()) * 4096 / 256), 2),
                              {rnd('i', 3)} < greatest(0.25, least(0.85, 1 - d / 1600))), md.5 + {rnd('i * 8 + k', 4)} * (md.6 - md.5), 0), range(md.7)))), 0)""",
              f"""CAST((h, mv.1, mv.2,
                   toUInt32(if(mv.1 = x AND mv.2 = y, sec, if(dictGet('doom.dict_fine', 'sector', {key16('mv.1', 'mv.2')}) = 65535, sec,
                                                              dictGet('doom.dict_fine', 'sector', {key16('mv.1', 'mv.2')})))),
                   toUInt8(multiIf(atk_go, 2, shoot, 1, s1 = 3 AND tm1 <= 0, 1, s1)),
                   toInt16(multiIf(atk_go, md.8, shoot, md.9, s1 = 3 AND tm1 <= 0, 0, greatest(-100, tm1))),
                   dmg, toUInt8(s != 4 AND s1 = 4)), '{MON}')""")))))))

PC = "session, dt, M, X0, Y0, NX, px, py, pa, fl, cl, mtick, fired, tgt, types, hp2, mx, my, msec, ms, mt, dist, los, health1, armor1, ammo2, weapons1, wcur1, wcd2, kills, dead0, fire_ts2, hurt_ts, cmsg1, pseen2, fx2, dkeep"

tick_combat = f"""-- Combat tick (doom.programs 'tick_combat'). parameters: sess, keys (bit 256 = fire), wpn (weapon to switch to 1–8, 0 = keep), dt (tics to advance, at most 18)
-- Runs separately from the player tick (tick/tick_move): only this query writes doom.mon_live and it only reads player_live (one writer per table, no contention).
-- Flow: A effects of newly picked items (health, armor, ammo, weapons, caps) + weapon switch + distance and sight per monster (grid line crossing test every 24 units)
--       → B shooting: instant damage to the 'visible' monster nearest the aim line (random per pellet for the shotgun) → C state machine per monster
--         (idle → wakes when in sight within 1500 or gunfire within 1200 → chase (wall sliding) → attack windup → attack (distance-based hit chance) / pain / dead)
--       → D damage to the player (armor absorbs 1/3), kill count, death
-- Random numbers are cityHash64(session, combat tick, monster, purpose), so the same inputs give the same results.
INSERT INTO doom.mon_live
SELECT session, toUInt8(M) AS map, mtick, arrayMap(r -> r.1, res) AS hp, arrayMap(r -> r.2, res) AS mx, arrayMap(r -> r.3, res) AS my,
       arrayMap(r -> r.4, res) AS msec, arrayMap(r -> r.5, res) AS ms, arrayMap(r -> r.6, res) AS mt,
       toInt16(if(dead0 = 1, health1, health1 - dmg_in + absorb)) AS health, toInt16(armor1 - absorb) AS armor, ammo2 AS ammo, weapons1 AS weapons,
       wcur1 AS wcur, wcd2 AS wcd, pseen2 AS pseen, toUInt16(kills + arrayCount(r -> r.8 = 1, res)) AS kills,
       toUInt8(dead0 = 1 OR health1 - dmg_in + absorb <= 0) AS dead, fire_ts2 AS fire_ts, if(dmg_in > 0, now64(3), hurt_ts) AS hurt_ts,
       toUInt8(NOT arrayExists(r -> r.5 IN (1, 2, 3), res) AND NOT fired AND NOT arrayExists(d -> abs(d.1 - px) < 160 AND abs(d.2 - py) < 160, dkeep)) AS calm,
       if(dead0 = 0 AND health1 - dmg_in + absorb <= 0, 'You died.', cmsg1) AS cmsg, fx2 AS fx,
       -- like the original, zombiemen (3004) killed this tick drop a clip and shotgun guys (9) a shotgun where they fell (last 64 kept)
       arraySlice(arrayConcat(dkeep, arrayFilter(d -> d.4 > 0, arrayMap((r, t) -> (r.2, r.3, r.4, toUInt8(multiIf(r.8 = 1 AND t = 3004, 1, r.8 = 1 AND t = 9, 2, 0))), res, types))), -64) AS drops
FROM (
  SELECT {PC}, res, arraySum(arrayMap(r -> r.7, res)) AS dmg_in, least(armor1, intDiv(dmg_in, 3)) AS absorb
  FROM (
    -- C) state machine per monster (tuple: health, x, y, sector, state, timer, damage dealt this tick, died this tick)
    SELECT {PC},
      arrayMap((i, t, h, x, y, sec, s, tm, d, L) -> {MONSTER}, arrayEnumerate(types), types, hp2, mx, my, msec, ms, mt, dist, los) AS res
    FROM (
      -- B) shooting: fire if the refire wait is over and there is ammo. Damage the nearest visible monster within (radius + spread × distance) of the aim line
      SELECT session, dt, M, X0, Y0, NX, px, py, pa, fl, cl, mtick, types, mx, my, msec, ms, mt, dist, los, health1, armor1, weapons1, wcur1,
        kills, dead0, hurt_ts, cmsg1, pseen2, dkeep,
        fire AND dead0 = 0 AND wcd - dt <= 0 AND (wd.1 = 0 OR ammo1[wd.1] >= wd.2) AS fired,
        if(fired, arrayFirst(i -> los[i] AND al[i] > 0 AND al[i] < wd.7 + dictGetFloat64('doom.dict_mtype', 'radius', types[i])
                              AND abs(pp[i]) < dictGetFloat64('doom.dict_mtype', 'radius', types[i]) + 6 + al[i] * wd.6,
                           arraySort(i -> al[i], arrayEnumerate(al))), 0) AS tgt,
        toInt32(arraySum(arrayMap(k -> wd.3 + {rnd('k', 9)} * (wd.4 - wd.3), range(wd.5)))) AS shot,
        arrayMap((h, i) -> if(i = tgt, h - shot, h), hp, arrayEnumerate(hp)) AS hp2,
        arrayMap((a, k) -> if(fired AND k = wd.1, a - wd.2, a), ammo1, [1, 2, 3, 4]) AS ammo2,
        toInt16(if(fired, wd.8, greatest(0, wcd - dt))) AS wcd2, if(fired, now64(3), fire_ts) AS fire_ts2,
        -- hit effects (last 8, dropped after 1.5 s): blood in front of a hit monster (radius + 4 toward the player); a missed hitscan or melee weapon puffs on the first wall on the aim line.
        -- The wall is found by scanning the same grid lines as sight() (16-unit cells) up to the weapon range: the nearest crossing of a line that blocks bullet height (about eye level, z+36)
        arraySlice(arrayConcat(arrayFilter(e -> dateDiff('millisecond', e.5, now64(3)) < 1500, fx0),
            if(fired AND tgt > 0, [{bind('br', "(dictGetFloat64('doom.dict_mtype', 'radius', types[tgt]) + 4) / greatest(dist[tgt], 1)",
                                          "(mx[tgt] + (px - mx[tgt]) * br, my[tgt] + (py - my[tgt]) * br, fl[msec[tgt] + 1] + 32., toUInt8(2), now64(3))")}], {FXT}),
            if(fired AND tgt = 0 AND wcur1 IN (1, 2, 3, 4, 8),
               arrayMap(t -> (px + cos(pa) * (t - 4), py + sin(pa) * (t - 4), pz + 36., toUInt8(1), now64(3)), arrayFilter(t -> t <= wd.7, [{wall_hit('wd.7')}])),
               {FXT})), -8) AS fx2
      FROM (
        SELECT *, dictGet('doom.dict_weapon', ('ammo_t', 'cost', 'dmin', 'dmax', 'pellets', 'spread', 'range', 'cool'), toUInt64(wcur1)) AS wd,
          arrayMap((x, y) -> (x - px) * cos(pa) + (y - py) * sin(pa), mx, my) AS al,
          arrayMap((x, y) -> (y - py) * cos(pa) - (x - px) * sin(pa), mx, my) AS pp
        FROM (
          -- A) new item effects → weapon switch → distance and sight
          SELECT session, dt, fire, M, X0, Y0, NX, px, py, pz, pa, fl, cl, mtick, types, hp, mx, my, msec, ms, mt, wcd, kills, dead0, fire_ts, hurt_ts, fx0,
            length(picked) AS pseen2,
            -- dropped item pickup: the original touch test (player radius 16 + item 20 = box of 36). A dropped clip gives half like the original (5 bullets), a shotgun 4 shells.
            --   added straight to ammo and weapons instead of into fx (an alias referenced many times) — analysis cost
            arrayFilter(d -> dead0 = 0 AND abs(d.1 - px) < 36 AND abs(d.2 - py) < 36, drops0) AS dpick,
            arrayFilter(d -> NOT (dead0 = 0 AND abs(d.1 - px) < 36 AND abs(d.2 - py) < 36), drops0) AS dkeep,
            arrayCount(d -> d.4 = 2, dpick) AS dshot,
            arrayMap(t -> dictGet('doom.dict_itemfx', ('hp', 'hpmax', 'armor', 'armormax', 'ammo', 'wbit'),
                                  dictGet('doom.dict_thing', 'type', M * 65536 + t)), arraySlice(picked, pseen + 1)) AS fx,
            toInt16(if(dead0 = 1, health, arrayFold((v, f) -> toInt64(if(f.1 > 0, greatest(v, least(v + f.1, f.2)), v)), fx, toInt64(health)))) AS health1,
            toInt16(arrayFold((v, f) -> toInt64(if(f.3 > 0, greatest(v, least(v + f.3, f.4)), v)), fx, toInt64(armor))) AS armor1,
            arrayMap((a, k, cap, dr) -> toInt16(least(cap, a + arraySum(arrayMap(f -> f.5[k], fx)) + dr)), ammo, [1, 2, 3, 4], [200, 50, 50, 300],
                     [5 * (length(dpick) - dshot), 4 * dshot, 0, 0]) AS ammo1,
            toUInt16(bitOr(arrayFold((v, f) -> toUInt64(bitOr(v, f.6)), fx, toUInt64(weapons)), if(dshot > 0, 8, 0))) AS weapons1,
            greatest(arrayMax(arrayPushBack(arrayMap(f -> if(f.6 > 0 AND bitAnd(weapons, f.6) = 0, toUInt8(log2(f.6)), toUInt8(0)), fx), toUInt8(0))),
                     toUInt8(if(dshot > 0 AND NOT bitTest(weapons, 3), 3, 0))) AS wnew,
            toUInt8(multiIf(wreq > 0 AND bitTest(weapons1, wreq), wreq, wnew > 0, wnew, wcur)) AS wcur1,
            multiIf(wnew > 0, 'You got the ' || dictGet('doom.dict_weapon', 'name', toUInt64(wnew)) || '!', wreq > 0 AND NOT bitTest(weapons1, wreq), 'You don''t have that weapon yet.',
                    arrayExists(d -> d.4 = 2, dpick), 'Picked up shotgun shells.', notEmpty(dpick), 'Picked up a clip.', '') AS cmsg1,
            arrayMap((x, y) -> sqrt(pow(x - px, 2) + pow(y - py, 2)), mx, my) AS dist,
            -- like the original, check the REJECT table first (can the player's sector see the monster's sector), then test walls only for monsters that pass
            arrayMap((x, y, h, d, ms_) -> h > 0 AND d < 2000 AND VIS[ms_ + 1] = 1 AND {sight('x', 'y', 'd')}, mx, my, hp, dist, msec) AS los
          FROM (
            SELECT session, least(greatest(dt0, 1), 18) AS dt, fire, wreq,
              toUInt64(joinGet('doom.player_live', 'map', session)) AS M,
              dictGetFloat64('doom.dict_mapinfo', 'x0', M) AS X0, dictGetFloat64('doom.dict_mapinfo', 'y0', M) AS Y0,
              toUInt64(dictGetUInt32('doom.dict_mapinfo', 'nx16', M)) AS NX,
              joinGet('doom.player_live', 'x', session) AS px, joinGet('doom.player_live', 'y', session) AS py, joinGet('doom.player_live', 'z', session) AS pz,
              joinGet('doom.player_live', 'angle', session) AS pa, joinGet('doom.player_live', 'picked', session) AS picked,
              joinGet('doom.player_live', 'fl', session) AS fl, joinGet('doom.player_live', 'cl', session) AS cl,
              dictGet('doom.dict_vis', 'vis', M * 65536 + joinGet('doom.player_live', 'sector', session)) AS VIS,
              joinGet('doom.mon_live', 'mtick', session) + dt AS mtick, dictGet('doom.dict_mon', 'types', M) AS types,
              joinGet('doom.mon_live', 'hp', session) AS hp, joinGet('doom.mon_live', 'mx', session) AS mx, joinGet('doom.mon_live', 'my', session) AS my,
              joinGet('doom.mon_live', 'msec', session) AS msec, joinGet('doom.mon_live', 'ms', session) AS ms, joinGet('doom.mon_live', 'mt', session) AS mt,
              joinGet('doom.mon_live', 'health', session) AS health, joinGet('doom.mon_live', 'armor', session) AS armor,
              joinGet('doom.mon_live', 'ammo', session) AS ammo, joinGet('doom.mon_live', 'weapons', session) AS weapons,
              joinGet('doom.mon_live', 'wcur', session) AS wcur, joinGet('doom.mon_live', 'wcd', session) AS wcd,
              joinGet('doom.mon_live', 'pseen', session) AS pseen, joinGet('doom.mon_live', 'kills', session) AS kills,
              joinGet('doom.mon_live', 'dead', session) AS dead0, joinGet('doom.mon_live', 'fire_ts', session) AS fire_ts,
              joinGet('doom.mon_live', 'hurt_ts', session) AS hurt_ts, joinGet('doom.mon_live', 'fx', session) AS fx0,
              joinGet('doom.mon_live', 'drops', session) AS drops0
            FROM (SELECT {{sess:UInt64}} AS session, {{dt:UInt8}} AS dt0, bitTest({{keys:UInt16}}, 8) AS fire, {{wpn:UInt8}} AS wreq)
          )
        )
      )
    )
  )
)
SETTINGS max_threads = 1, optimize_inverse_dictionary_lookup = 0
"""

# Combat state init: a new game starts with 100 health, pistol and 50 bullets; the next map carries over health, armor, ammo and weapons (as in the original). Runs after new_game/next_level
def mon_init(carry):
    keep = (lambda col, dflt: f"if(c, joinGet('doom.mon_live', '{col}', session), {dflt})") if carry else (lambda col, dflt: dflt)
    return f"""INSERT INTO doom.mon_live
SELECT session, toUInt8(M) AS map, toUInt64(0) AS mtick, dictGet('doom.dict_mon', 'hps', M) AS hp, dictGet('doom.dict_mon', 'xs', M) AS mx,
       dictGet('doom.dict_mon', 'ys', M) AS my, dictGet('doom.dict_mon', 'secs', M) AS msec,
       arrayMap(i -> toUInt8(0), dictGet('doom.dict_mon', 'hps', M)) AS ms, arrayMap(i -> toInt16(0), dictGet('doom.dict_mon', 'hps', M)) AS mt,
       toInt16({keep('health', '100')}) AS health, toInt16({keep('armor', '0')}) AS armor,
       CAST({keep('ammo', '[50, 0, 0, 0]')}, 'Array(Int16)') AS ammo, toUInt16({keep('weapons', '6')}) AS weapons, toUInt8({keep('wcur', '2')}) AS wcur,
       toInt16(0) AS wcd, toUInt32(0) AS pseen, toUInt16(0) AS kills, toUInt8(0) AS dead, now64(3) AS fire_ts, toDateTime64(0, 3) AS hurt_ts,
       toUInt8(0) AS calm, '' AS cmsg, {FXT} AS fx, {DRT} AS drops
FROM (SELECT session, toUInt64(joinGet('doom.player_live', 'map', session)) AS M,
             {'joinGet(' + "'doom.mon_live', 'dead', session) = 0 AND joinGet('doom.mon_live', 'health', session) > 0" + ')' if False else ("joinGet('doom.mon_live', 'dead', session) = 0 AND joinGet('doom.mon_live', 'health', session) > 0" if carry else 'false')} AS c
      FROM (SELECT toUInt64({{sess:UInt64}}) AS session))"""

def new_game(mapexpr, where="1"):
    return f"""INSERT INTO doom.player_live
SELECT session, toUInt8(M) AS map, toUInt64(0) AS tick, dictGetFloat64('doom.dict_mapinfo', 'sx', M) AS x,
       dictGetFloat64('doom.dict_mapinfo', 'sy', M) AS y, fl[sec + 1] AS z, dictGetFloat64('doom.dict_mapinfo', 'sa', M) AS angle,
       0. AS momx, 0. AS momy, toUInt16(0) AS keys, toUInt16(0) AS prev_keys, sec AS sector, toUInt8(0) AS exited, now64(3) AS ts,
       fl, dictGet('doom.dict_map', 'ceils', M) AS cl,
       arrayMap(i -> (toUInt8(0), toUInt16(0)), range(dictGet('doom.dict_map', 'nact', M))) AS mv,
       arrayMap(i -> CAST((0, 0., 0., 0., 0., 0., 0, 0, 0, 0), '{ACT}'), range(dictGet('doom.dict_map', 'nact', M))) AS mp,
       toUInt8(0) AS inv, CAST([], 'Array(UInt32)') AS used, CAST([], 'Array(UInt32)') AS picked,
       dictGet('doom.dict_mapinfo', 'name', M) || ' start' AS msg, toUInt64(0) AS msg_tick, 0. AS ext, toUInt8(0) AS quiet
FROM (SELECT session, M, dictGet('doom.dict_start', 'sector', M) AS sec, dictGet('doom.dict_map', 'floors', M) AS fl
      FROM (SELECT toUInt64({{sess:UInt64}}) AS session, toUInt64({mapexpr}) AS M))
WHERE {where}"""

# Status bar 320×32: build the list of patches to place [(name, x, y)] from the session state and expand the dict_sbar pixels (same RowBinary format as render).
# Coordinates and layout match Doom's st_stuff.c (relative to the bar at y=168). Numbers are right-aligned; 0 is a single '0'.
# The browser only supplies face animation timing: look (0–2 eye direction), ouch (just got hit)
def sb_num(font, n, x, y):
    return (f"arrayMap(di -> ('{font}' || toString(intDiv({n}, intExp10(di)) % 10), toInt32({x}) - toInt32(dictGet('doom.dict_sbar', 'w', tuple('{font}0'))) * (di + 1), toInt32({y})), "
            f"range(length(toString({n}))))")

STBAR = f"""SELECT toUInt32((pl.3 + p.2) * 320 + pl.2 + p.1) AS pix, p.3 AS c
FROM (SELECT arrayJoin(arrayEnumerate(pls)) AS ord, pls[ord] AS pl FROM (
  SELECT arrayConcat([('STBAR', toInt32(0), toInt32(0)), ('STARMS', 104, 0)],
           if(at = 0, [], {sb_num('STTNUM', 'toUInt32(greatest(0, ammo[at]))', 44, 3)}),
           {sb_num('STTNUM', 'h', 90, 3)}, [('STTPRCNT', 90, 3)],
           arrayMap(i -> (if(bitTest(weapons, i + 2), 'STYSNUM', 'STGNUM') || toString(i + 2), toInt32(111 + (i % 3) * 12), toInt32(4 + intDiv(i, 3) * 10)), range(6)),
           [(multiIf(h = 0, 'STFDEAD0', {{ouch:UInt8}} = 1, 'STFOUCH' || toString(pain), 'STFST' || toString(pain) || toString({{look:UInt8}} % 3)), 143, 0)],
           {sb_num('STTNUM', 'ar', 221, 3)}, [('STTPRCNT', 221, 3)],
           arrayMap(i -> ('STKEYS' || toString(i), 239, toInt32(3 + i * 10)), arrayFilter(i -> bitTest(inv, i), range(3))),
           arrayFlatten(arrayMap(i -> arrayConcat({sb_num('STYSNUM', 'toUInt32(greatest(0, ammo[i + 1]))', 288, 'toInt32(5 + i * 6)')},
                                                  {sb_num('STYSNUM', '[200, 50, 50, 300][i + 1]', 314, 'toInt32(5 + i * 6)')}), range(4)))) AS pls
  FROM (SELECT toUInt32(greatest(0, joinGet('doom.mon_live', 'health', s))) AS h, toUInt32(greatest(0, joinGet('doom.mon_live', 'armor', s))) AS ar,
               joinGet('doom.mon_live', 'ammo', s) AS ammo, joinGet('doom.mon_live', 'weapons', s) AS weapons,
               dictGet('doom.dict_weapon', 'ammo_t', toUInt64(greatest(1, joinGet('doom.mon_live', 'wcur', s)))) AS at,
               joinGet('doom.player_live', 'inv', s) AS inv, least(4, intDiv((100 - least(100, h)) * 5, 101)) AS pain
        FROM (SELECT toUInt64({{sess:UInt64}}) AS s))))
ARRAY JOIN dictGet('doom.dict_sbar', 'px', tuple(pl.1)) AS p
WHERE pl.2 + p.1 BETWEEN 0 AND 319 AND pl.3 + p.2 BETWEEN 0 AND 31
ORDER BY ord"""

OTHERS = {
 "new_game": new_game("{map:UInt8}", "M BETWEEN 1 AND 36"),
 # session past an exit → next map (the secret level after a secret exit). After the last map (E4M8) it is 0 → do nothing
 "next_level": new_game("if(joinGet('doom.player_live', 'exited', toUInt64({sess:UInt64})) = 2, "
                        "dictGet('doom.dict_mapinfo', 'secret_map', toUInt64(joinGet('doom.player_live', 'map', toUInt64({sess:UInt64})))), "
                        "dictGet('doom.dict_mapinfo', 'next_map', toUInt64(joinGet('doom.player_live', 'map', toUInt64({sess:UInt64})))))",
                        "M != 0 AND joinGet('doom.player_live', 'exited', session) != 0"),
 "maps": "SELECT map, name, next_map, secret_map, nsec FROM doom.mapinfo ORDER BY map",
 "state": """SELECT joinGet('doom.player_live', 'tick', s) AS tick, round(joinGet('doom.player_live', 'x', s), 1) AS x,
       round(joinGet('doom.player_live', 'y', s), 1) AS y, joinGet('doom.player_live', 'z', s) AS z,
       positiveModulo(toInt64(round(joinGet('doom.player_live', 'angle', s) * 180 / pi())), 360) AS angle_deg,
       joinGet('doom.player_live', 'keys', s) AS keys, joinGet('doom.player_live', 'sector', s) AS sector,
       joinGet('doom.player_live', 'exited', s) AS exited, joinGet('doom.player_live', 'map', s) AS map,
       dictGet('doom.dict_mapinfo', 'name', toUInt64(map)) AS map_name, joinGet('doom.player_live', 'inv', s) AS inv,
       length(joinGet('doom.player_live', 'picked', s)) AS items, length(dictGet('doom.dict_map', 'items', toUInt64(map))) AS items_total,
       joinGet('doom.player_live', 'msg', s) AS msg, joinGet('doom.player_live', 'msg_tick', s) AS msg_tick,
       arraySum(arrayMap(m -> m.1 != 0, joinGet('doom.player_live', 'mv', s))) AS moving_sectors,
       round(hypot(joinGet('doom.player_live', 'momx', s), joinGet('doom.player_live', 'momy', s)), 2) AS speed,
       joinGet('doom.player_live', 'ts', s) AS ts,
       joinGet('doom.mon_live', 'health', s) AS health, joinGet('doom.mon_live', 'armor', s) AS armor,
       joinGet('doom.mon_live', 'wcur', s) AS wcur, dictGet('doom.dict_weapon', 'name', toUInt64(greatest(1, wcur))) AS weapon,
       if(dictGet('doom.dict_weapon', 'ammo_t', toUInt64(greatest(1, wcur))) = 0, -1,
          joinGet('doom.mon_live', 'ammo', s)[dictGet('doom.dict_weapon', 'ammo_t', toUInt64(greatest(1, wcur)))]) AS ammo,
       joinGet('doom.mon_live', 'ammo', s) AS ammo_all, joinGet('doom.mon_live', 'weapons', s) AS weapons,
       joinGet('doom.mon_live', 'kills', s) AS kills, length(dictGet('doom.dict_mon', 'types', toUInt64(map))) AS monsters,
       arrayCount(x -> x IN (1, 2, 3), joinGet('doom.mon_live', 'ms', s)) AS awake,
       joinGet('doom.mon_live', 'dead', s) AS dead, joinGet('doom.mon_live', 'cmsg', s) AS cmsg, joinGet('doom.mon_live', 'mtick', s) AS mtick,
       dateDiff('millisecond', joinGet('doom.mon_live', 'hurt_ts', s), now64(3)) AS hurt_ms
FROM (SELECT toUInt64({sess:UInt64}) AS s)""",
 "sysinfo": """SELECT version() AS version, toUInt32(getSetting('max_threads')) AS cores,
       (SELECT value FROM system.asynchronous_metrics WHERE metric = 'OSMemoryTotal') AS mem_total,
       (SELECT value FROM system.asynchronous_metrics WHERE metric = 'OSMemoryAvailable') AS mem_avail,
       (SELECT value FROM system.asynchronous_metrics WHERE metric = 'CGroupMemoryTotal') AS cgroup_mem,
       uptime() AS uptime, hostName() AS host""",
 "metrics": """SELECT
  (SELECT sumIf(value, metric IN ('OSUserTimeNormalized', 'OSSystemTimeNormalized', 'OSIrqTimeNormalized', 'OSSoftIrqTimeNormalized', 'OSNiceTimeNormalized'))
     FROM system.asynchronous_metrics) AS cpu,
  (SELECT value FROM system.asynchronous_metrics WHERE metric = 'MemoryResident') AS rss,
  (SELECT value FROM system.asynchronous_metrics WHERE metric = 'OSMemoryAvailable') AS mem_avail,
  (SELECT value FROM system.asynchronous_metrics WHERE metric = 'LoadAverage1') AS load1,
  (SELECT value FROM system.metrics WHERE metric = 'Query') AS running,
  (SELECT value FROM system.metrics WHERE metric = 'MemoryTracking') AS mem_tracked,
  (SELECT value FROM system.events WHERE event = 'Query') AS q_total,
  (SELECT value FROM system.events WHERE event = 'SelectedRows') AS rows_total,
  (SELECT value FROM system.events WHERE event = 'SelectedBytes') AS bytes_total,
  (SELECT value FROM system.events WHERE event = 'InsertedRows') AS ins_total,
  (SELECT value FROM system.events WHERE event = 'DictCacheKeysHit') AS dk,
  (SELECT sum(total_rows) FROM system.tables WHERE database = 'doom') AS doom_rows,
  (SELECT sum(total_bytes) FROM system.tables WHERE database = 'doom') AS doom_bytes,
  (SELECT sum(bytes_allocated) FROM system.dictionaries WHERE database = 'doom') AS dict_bytes""",
 "palette": "SELECT r, g, b FROM doom.palette ORDER BY idx",
 "stbar": STBAR,
}

def lit(x):
    assert "$doomsql$" not in x
    return "$doomsql$" + x + "$doomsql$"

def strip(sql):  # keep the leading comment of the file, trim trailing whitespace and semicolons
    return sql.strip().rstrip(';')

# Load Dictionaries into memory before the first game (by default they load on first use → the first tick takes seconds)
WARMUP = """SELECT toString(dictGet('doom.dict_sprtex', 'c', toUInt64(1))), toString(dictGet('doom.dict_mtype', 'hp', toUInt64(1))), toString(dictGet('doom.dict_cmap', 'c', toUInt64(1))), toString(dictGet('doom.dict_itemfx', 'hp', toUInt64(1))), toString(dictGet('doom.dict_texel', 'c', toUInt64(1))), toString(dictGet('doom.dict_fine', 'sector', toUInt64(1))), toString(dictGet('doom.dict_mon', 'types', toUInt64(1))), toString(dictGet('doom.dict_weapon', 'name', toUInt64(1))), toString(dictGet('doom.dict_mapinfo', 'name', toUInt64(1))), toString(dictGet('doom.dict_use', 'line', toUInt64(1))), toString(dictGet('doom.dict_thing', 'type', toUInt64(1))), toString(dictGet('doom.dict_map', 'floors', toUInt64(1))), toString(dictGet('doom.dict_vis', 'vis', toUInt64(1))), toString(dictGet('doom.dict_trig', 'special', toUInt64(1))), toString(dictGet('doom.dict_start', 'sector', toUInt64(1))), toString(dictGet('doom.dict_sector', 'floorh', toUInt64(1))) FORMAT Null"""
progs = {"warmup": WARMUP, "tick": tick, "tick_move": tick_move(), "tick_combat": tick_combat,
         "mon_init": mon_init(False), "mon_carry": mon_init(True),
         "combat_calm": "SELECT joinGet('doom.mon_live', 'calm', toUInt64({sess:UInt64})) AS calm",
         "tick_quiet": "SELECT joinGet('doom.player_live', 'quiet', toUInt64({sess:UInt64})) AS quiet",
         "render": open('' + ROOT + 'sql/programs/render.sql').read(),
         "render_lite": open('' + ROOT + 'sql/programs/render_lite.sql').read()}
progs.update(OTHERS)
out = ["-- 10: programs table (generated by gen/gen_programs.py). The web client fetches these SQL texts and runs them with new parameters.",
       "DROP TABLE IF EXISTS programs;",
       "CREATE TABLE programs (name String, sql String) ENGINE = MergeTree ORDER BY name;"]
for k, v in progs.items():
    out.append(f"INSERT INTO programs SELECT '{k}', {lit(strip(v))};")
open('' + ROOT + 'sql/10_programs.sql', 'w').write("\n".join(out) + "\n")
print("ok", list(progs))
