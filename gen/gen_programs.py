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
       toUInt8(dictGetUInt8('doom.dict_fine', 'calm', {key16('fx', 'fy')}) = 1 AND arrayAll(r -> r.3.1 = 0, res) AND ex = 0) AS quiet,
       nlt AS lt,
       greatest(joinGet('doom.player_live', 'mdseen', session), arrayMax(arrayPushBack(arrayMap(l -> l.2, joinGet('doom.mon_live', 'mdoor', session)), toUInt64(0)))) AS mdseen,
       nsw AS sw, joinGet('doom.player_live', 'skill', session) AS skill,
       -- sound events (sequence = tick × 64 + n): this tick's switches/teleports/pickups plus doors, lifts and floors starting or stopping
       {bind('sn', """arrayConcat(pev, arrayFilter(e -> e.1 != '', arrayMap((r, m0, a) -> arrayMap(ph -> (multiIf(
            r.4.10 IN (1, 2) AND ph IN (1, 3) AND ph != m0.1, if(if(ph = 1, r.4.3, r.4.5) > r.2, if(r.4.6 >= 8, 'DSBDOPN', 'DSDOROPN'), if(r.4.6 >= 8, 'DSBDCLS', 'DSDORCLS')),
            r.4.10 = 3 AND ph IN (1, 3) AND ph != m0.1, 'DSPSTART', r.4.10 = 3 AND ph IN (0, 2) AND m0.1 IN (1, 3), 'DSPSTOP',
            r.4.10 IN (4, 5) AND ph IN (1, 3) AND (ph != m0.1 OR intDiv(tick, 8) != intDiv(tick - dt, 8)), 'DSSTNMOV',
            r.4.10 = 4 AND ph = 0 AND m0.1 IN (1, 3), 'DSPSTOP', ''),
          dictGet('doom.dict_actxy', 'xy', M)[a].1, dictGet('doom.dict_actxy', 'xy', M)[a].2), [r.3.1])[1], res, mv, arrayEnumerate(res))))""",
        "arraySlice(arrayConcat(joinGet('doom.player_live', 'psnd', session), arrayMap((e, k) -> (tick * 64 + k, e.1, e.2, e.3), sn, arrayEnumerate(sn))), -24)")} AS psnd,
       -- sectors seen: everything visible (REJECT) from the sector the player is in
       arrayMap((a, v) -> toUInt8(a OR v), if(length(joinGet('doom.player_live', 'seen', session)) = length(dictGet('doom.dict_vis', 'vis', M * 65536 + fsec)), joinGet('doom.player_live', 'seen', session), arrayMap(v -> toUInt8(0), dictGet('doom.dict_vis', 'vis', M * 65536 + fsec))), dictGet('doom.dict_vis', 'vis', M * 65536 + fsec)) AS seen,
       ntfog AS tfog, toUInt8(cl2[fsec + 1] - fl2[fsec + 1] < 56) AS crush
FROM (
  -- E) per active sector: fire (new action if stopped, manual doors toggle open↔closed, stop command) → move for dt tics → stop or reopen when blocked by something below → phase transition
  --    phase 0 stopped / 1 to target A / 2 waiting / 3 to target B / 4 repeat wait
  SELECT {P1}, fx, fy, fa, fsec, fmx, fmy, ex, nused, npicked, ninv, nmsg, nlt, nsw, pev, ntfog,
    arrayMap((m, h, p, sec, f, c) -> {SECTOR}, mv, hv, mp, dictGet('doom.dict_map', 'actsec', M), secf, secc) AS res,
    -- render extrapolation limit: if the 1/3, 2/3 and end points of a 4-tic path along the momentum are all 'cells without lines', the renderer may draw that far ahead without passing through walls
    if({open_path(4)}, 4., 0.) AS ext
  FROM (
    -- D2) assign fired actions to active sectors, teleport result, messages
    SELECT {P1}, acts, nlt, nsw, pev, arrayMap(a -> arrayFirstIndex(x -> x.1 = a, acts), arrayEnumerate(mv)) AS hv,
      arrayMap(s -> fl[s + 1], dictGet('doom.dict_map', 'actsec', M)) AS secf, arrayMap(s -> cl[s + 1], dictGet('doom.dict_map', 'actsec', M)) AS secc,
      if(ti > 0, dst.1, nx) AS fx, if(ti > 0, dst.2, ny) AS fy, if(ti > 0, dst.3, angle) AS fa, if(ti > 0, vt[ti].4.5, nsec) AS fsec,
      if(ti > 0, [(nx, ny, fl[nsec + 1] + 0., toUInt8(3), now64(3)), (dst.1 + 20 * cos(dst.3), dst.2 + 20 * sin(dst.3), fl[vt[ti].4.5 + 1] + 0., toUInt8(3), now64(3))],
         arrayFilter(e -> dateDiff('millisecond', e.5, now64(3)) < 1710, joinGet('doom.player_live', 'tfog', session))) AS ntfog,
      fl[fsec + 1] AS pfl, if(ti > 0, 0., momx) AS fmx, if(ti > 0, 0., momy) AS fmy, ex, nused, npicked, ninv,
      multiIf(dk != 0, dkm,
              length(npicked) > length(picked), dictGet('doom.dict_itemfx', 'msg', dictGet('doom.dict_thing', 'type', M * 65536 + npicked[-1])), '') AS nmsg
    FROM (
      -- D) trigger checks (type, single use, key) → action list, teleport, exit
      SELECT {P1}, nx, ny, nsec, momx, momy, angle, inv, picked, npicked, ninv, ex0,
        arrayFilter(t -> (t.4.1 = 1) = (t.2 = 1) AND NOT (t.4.2 = 1 AND has(used, t.1))
                         AND (t.4.3 = 0 OR bitAnd(ninv, t.4.3) != 0) AND (t.4.4 != 1 OR (t.3 AND t.4.5 > 0)), tli) AS vt,
        arrayFlatten(arrayMap(t -> dictGet('doom.dict_trig', 'acts', M * 65536 + t.1), vt)) AS acts,
        arrayFirstIndex(t -> t.4.4 = 1, vt) AS ti,
        dictGet('doom.dict_trig', ('dx', 'dy', 'da'), M * 65536 + vt[ti].1) AS dst,
        if(ex0 > 0, ex0, greatest(if(joinGet('doom.mon_live', 'boss', session) = 2, 1, 0), arrayMax(arrayPushBack(arrayMap(t -> if(t.4.4 IN (2, 3), t.4.4 - 1, 0), vt), 0)))) AS ex,
        arrayConcat(used, arrayMap(t -> t.1, arrayFilter(t -> t.4.2 = 1, vt))) AS nused,
        -- sounds: switches (exit switches have their own), teleports, pickups (weapons / powerups / the rest)
        arrayConcat(arrayMap(t -> (if(t.4.4 IN (2, 3), 'DSSWTCHX', 'DSSWTCHN'), nx, ny), arrayFilter(t -> t.4.1 IN (2, 4), vt)),
                    if(ti > 0, [('DSTELEPT', nx, ny)], []),
                    arrayMap(id -> (multiIf(dictGet('doom.dict_thing', 'type', M * 65536 + id) AS ty IN (2001, 2002, 2003, 2004, 2005, 2006), 'DSWPNUP',
                                            ty IN (2013, 2022, 2023, 2024, 2025, 2026, 2045), 'DSGETPOW', 'DSITEMUP'), nx, ny), arraySlice(npicked, length(picked) + 1))) AS pev,
        -- switches used (S and G lines): (line, tick, single use); repeatable ones are dropped once their 35 tics are over
        arrayConcat(arrayFilter(w -> (w.3 = 1 OR tick - w.2 < 35) AND NOT has(arrayMap(t -> t.1, vt), w.1), joinGet('doom.player_live', 'sw', session)),
                    arrayMap(t -> (toUInt32(t.1), toUInt64(tick), toUInt8(t.4.2)), arrayFilter(t -> t.4.1 IN (2, 4), vt))) AS nsw,
        -- light-change lines: (sector, new light) for the tagged sectors, newest wins
        {bind('nl', "arrayFlatten(arrayMap(t -> dictGet('doom.dict_trig', 'lights', M * 65536 + t.1), vt))",
              "arrayConcat(arrayFilter(o -> NOT has(arrayMap(n -> n.1, nl), o.1), joinGet('doom.player_live', 'lt', session)), nl)")} AS nlt,
        {bind('u', 'tli[1]', 'if(u.2 = 0 AND u.4.1 != 1 AND u.4.3 != 0 AND bitAnd(ninv, u.4.3) = 0, u.4.3, 0)')} AS dk,
        -- the key message (Freedoom's PD_* strings: …K for doors, …O for switches)
        {bind('u', 'tli[1]', "dictGet('doom.dict_dstr', 'text', 'PD_' || multiIf(dk = 1, 'BLUE', dk = 2, 'YELLOW', 'RED') || if(u.4.1 = 3, 'K', 'O'))")} AS dkm
      FROM (
        -- C) exact sector of the new position (which side of the nearest line; cells without lines use the cell sector), item pickup (box of radius 16+20) → keys,
        --    trigger candidates (line, walk?, crossed front→back?, definition): the use target (precomputed 8-unit cells × 64 directions) first, then crossed walk lines
        SELECT {P1}, nx, ny, momx, momy, angle, inv, used, picked, ex0,
          {bind('cell', f"dictGet('doom.dict_fine', ('sector', 'lines'), {key16('nx', 'ny')})",
                f"if(empty(cell.2), cell.1, toUInt64(arraySort(arrayMap(l -> ({d2('nx', 'ny', 'l')}, if(l.3 * (ny - l.2) - l.4 * (nx - l.1) < 0, l.6, l.7)), cell.2))[1].2 - 1))")} AS nsec,
          arrayFilter(it -> abs(it.2 - nx) < 36 AND abs(it.3 - ny) < 36 AND NOT has(picked, it.1)
                            AND bitAnd(it.5, multiIf(joinGet('doom.player_live', 'skill', session) <= 2, 1, joinGet('doom.player_live', 'skill', session) = 3, 2, 4)) != 0,
                      dictGet('doom.dict_map', 'items', M)) AS got,
          arrayConcat(picked, arrayMap(it -> it.1, got)) AS npicked,
          toUInt8(bitOr(inv, arrayFold((acc, it) -> bitOr(acc, it.4), got, toUInt8(0)))) AS ninv,
          arrayMap(t -> (t.1, t.2, t.3, dictGet('doom.dict_trig', ('trig', 'once', 'keyreq', 'special_kind', 'dsec'), M * 65536 + t.1)),
            arrayConcat(
              -- lines monsters used (doors only while stopped/closed — Doom: bad guys never close doors), and the E1M8 boss line once
              arrayMap(l -> (l.1, toUInt8(dictGet('doom.dict_trig', 'trig', M * 65536 + l.1) = 1), true),
                       arrayFilter(l -> l.2 > joinGet('doom.player_live', 'mdseen', session)
                                        AND (dictGet('doom.dict_trig', 'trig', M * 65536 + l.1) = 1 OR mv[dictGet('doom.dict_trig', 'acts', M * 65536 + l.1)[1].1].1 = 0),
                                   joinGet('doom.mon_live', 'mdoor', session))),
              if(joinGet('doom.mon_live', 'boss', session) = 1 AND NOT has(used, 65535), [(toUInt32(65535), toUInt8(1), true)], []),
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
       toUInt8(dictGetUInt8('doom.dict_fine', 'calm', {key16('nx', 'ny')}) = 1
               AND NOT arrayExists(l -> l.2 > joinGet('doom.player_live', 'mdseen', session), joinGet('doom.mon_live', 'mdoor', session))) AS quiet,
       joinGet('doom.player_live', 'lt', session) AS lt, joinGet('doom.player_live', 'mdseen', session) AS mdseen, joinGet('doom.player_live', 'sw', session) AS sw,
       joinGet('doom.player_live', 'skill', session) AS skill, joinGet('doom.player_live', 'psnd', session) AS psnd,
       arrayMap((a, v) -> toUInt8(a OR v), if(length(joinGet('doom.player_live', 'seen', session)) = length(dictGet('doom.dict_vis', 'vis', M * 65536 + nsec)), joinGet('doom.player_live', 'seen', session), arrayMap(v -> toUInt8(0), dictGet('doom.dict_vis', 'vis', M * 65536 + nsec))), dictGet('doom.dict_vis', 'vis', M * 65536 + nsec)) AS seen,
       arrayFilter(e -> dateDiff('millisecond', e.5, now64(3)) < 1710, joinGet('doom.player_live', 'tfog', session)) AS tfog,
       toUInt8(cl[nsec + 1] - fl[nsec + 1] < 56) AS crush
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

MON = "Tuple(Int32, Float64, Float64, UInt32, UInt8, Int16, Int32, UInt8, UInt8, UInt16, UInt16, Int32, UInt32, Float64, Float64, UInt8)"
# State machine of one monster. args: i number, t type, h health (after this tick's shot), x y position, sec sector, s state, tm timer, d distance, L line of sight
FXT = "CAST([], 'Array(Tuple(Float64, Float64, Float64, UInt8, DateTime64(3)))')"
DRT = "CAST([], 'Array(Tuple(Float64, Float64, UInt32, UInt8))')"   # dropped items (x, y, sector, 1 clip / 2 shotgun)
# Missiles in flight: (x, y, z, vx, vy (units/tic), kind, owner (0 = player, else monster number), state (0 flying / 1 exploding / 2 explodes next tick), time of last state change)
#   kind: 1 imp fireball 2 cacodemon ball 3 baron ball 4 rocket (player or cyberdemon) 5 plasma 6 BFG ball 7 barrel explosion
#   per kind (Doom info.c): speed 10 10 15 20 25 25 0, radius 6 6 6 11 13 13 0, damage = (1..8) × 3 5 8 20 5 100 0
MIT = "Array(Tuple(Float64, Float64, Float64, Float64, Float64, UInt8, UInt16, UInt8, DateTime64(3)))"
MIS0 = f"CAST([], '{MIT}')"
MSPEED, MRAD, MDMG = "[10., 10., 15., 20., 25., 25., 0.]", "[6., 6., 6., 11., 13., 13., 0.]", "[3, 5, 8, 20, 5, 100, 0]"

def mis_blk(z):  # does line l block a missile at height z (one-sided, closed, or the opening does not contain z)
    return (f"(l.5 = 1 OR least(cl[l.6], cl[l.7]) <= greatest(fl[l.6], fl[l.7]) OR {z} < greatest(fl[l.6], fl[l.7]) OR {z} + 8 > least(cl[l.6], cl[l.7]))")

# One missile, one combat tick: move by dt tics and find the first hit along the path — wall (grid lines at the missile height),
# the player (monster missiles) or a monster (player missiles; barrels included). Result tuple:
#   (x, y, z, vx, vy, kind, owner, new state, state time, target (-1 player / monster number / 0), direct damage, exploded this tick, drop)
MISSTEP = bind("sv", "(m.4 * dt, m.5 * dt)",
  bind("tw", f"""arrayMin(arrayPushBack(arrayMap(l -> ((l.1 - m.1) * l.4 - (l.2 - m.2) * l.3) / (sv.1 * l.4 - sv.2 * l.3),
                   arrayFilter(l -> {mis_blk('m.3')} AND {seg_cross('m.1', 'm.2', '(m.1 + sv.1)', '(m.2 + sv.2)', 'l')},
                     arrayFlatten(arrayMap(q -> dictGet('doom.dict_fine', 'lines', {key16('q.1', 'q.2')}),
                       arrayMap(f -> (m.1 + sv.1 * f, m.2 + sv.2 * f), arrayMap(i -> i / (toUInt32(ceil(hypot(sv.1, sv.2) / 16)) + 1),
                                range(toUInt32(ceil(hypot(sv.1, sv.2) / 16)) + 2))))))), 2.))""",
    bind("tp", f"""if(m.7 = 0, 2., arrayMap(c -> if(pow(px - m.1 - sv.1 * c, 2) + pow(py - m.2 - sv.2 * c, 2) < pow(16 + {MRAD}[m.6], 2), c, 2.),
                     [greatest(0., least(1., ((px - m.1) * sv.1 + (py - m.2) * sv.2) / greatest(1e-9, sv.1 * sv.1 + sv.2 * sv.2)))])[1])""",
      bind("tm", f"""arrayMin(arrayPushBack(arrayMap((x, y, h, t, j) ->
                       arrayMap(c -> if(h > 0 AND j != m.7 AND (m.7 = 0 OR t != types[m.7]) AND pow(x - m.1 - sv.1 * c, 2) + pow(y - m.2 - sv.2 * c, 2) < pow(rads[j] + {MRAD}[m.6], 2),
                                        (c, toUInt32(j)), (2., toUInt32(0))),
                                [greatest(0., least(1., ((x - m.1) * sv.1 + (y - m.2) * sv.2) / greatest(1e-9, sv.1 * sv.1 + sv.2 * sv.2)))])[1],
                       mx, my, hp, types, arrayEnumerate(mx)), (2., toUInt32(0))))""",
        bind("th", "least(tw, tp, tm.1)",
          f"""if(th <= 1,
                (m.1 + sv.1 * greatest(0., th - 0.05), m.2 + sv.2 * greatest(0., th - 0.05), m.3, 0., 0., m.6, m.7, toUInt8(1), now64(3),
                 toInt32(multiIf(tm.1 = th, toInt32(tm.2), tp = th, -1, 0)), toInt32({MDMG}[m.6] * (1 + floor({rnd('k', 11)} * 8))), toUInt8(1), toUInt8(0)),
                (m.1 + sv.1, m.2 + sv.2, m.3, m.4, m.5, m.6, m.7, toUInt8(0), m.9, toInt32(0), toInt32(0), toUInt8(0),
                 toUInt8(dateDiff('millisecond', m.9, now64(3)) > 8000)))""")))))

MISALL = f"""arrayMap((m, k) -> multiIf(
    m.8 = 1, (m.1, m.2, m.3, m.4, m.5, m.6, m.7, toUInt8(1), m.9, toInt32(0), toInt32(0), toUInt8(0), toUInt8(dateDiff('millisecond', m.9, now64(3)) > 700)),
    m.8 = 2, (m.1, m.2, m.3, 0., 0., m.6, m.7, toUInt8(1), now64(3), toInt32(0), toInt32(0), toUInt8(1), toUInt8(0)),
    {MISSTEP}), mis0, arrayEnumerate(mis0))"""

# Damage from this tick's impacts: direct hits, splash (rocket and barrel: 128 - distance, Doom's P_RadiusAttack; cyberdemon and spider mastermind are immune),
# and the BFG's tracers (approximated: every visible monster within 1024 in the player's 90° view takes 270)
SPLASH = "greatest(0, 128 - greatest(0, greatest(abs(r.1 - {x}), abs(r.2 - {y})) - {rad}))"
MIS_MDMG = f"""arrayMap((x, y, h, t, j) -> toInt32(arraySum(arrayMap(r -> if(r.12 = 1,
                 if(r.10 = j, r.11, 0) + if(r.6 IN (4, 7) AND t NOT IN (7, 16), {SPLASH.format(x='x', y='y', rad="rads[j]")}, 0)
                 + if(r.6 = 6 AND los[j] AND hypot(x - px, y - py) < 1024
                      AND abs((y - py) * cos(pa) - (x - px) * sin(pa)) < (x - px) * cos(pa) + (y - py) * sin(pa), 270, 0), 0), mr))),
               mx, my, hp, types, arrayEnumerate(mx))"""
MIS_PDMG = f"""toInt32(arraySum(arrayMap(r -> if(r.12 = 1, if(r.10 = -1, r.11, 0) + if(r.6 IN (4, 7), {SPLASH.format(x='px', y='py', rad='16')}, 0), 0), mr)))"""
MIS_MATK = """arrayMap(j -> arrayMax(arrayPushBack(arrayMap(r -> if(r.12 = 1 AND r.10 = j AND r.7 > 0, r.7, toUInt16(0)), mr), toUInt16(0))), arrayEnumerate(mx))"""

def wall_hit(rng):  # distance to the first line within rng on the player's aim line (px, py, pa) that 'blocks bullet height (z+36)' (1e9 if none)
    blk = "(l.5 = 1 OR least(cl[l.6], cl[l.7]) <= greatest(fl[l.6], fl[l.7]) OR pz + 36 < greatest(fl[l.6], fl[l.7]) OR pz + 36 > least(cl[l.6], cl[l.7]))"
    return (f"arrayMin(arrayPushBack(arrayMap(l -> ((l.1 - px) * l.4 - (l.2 - py) * l.3) / (cos(pa) * l.4 - sin(pa) * l.3), "
            f"arrayFilter(l -> {blk} AND {seg_cross('px', 'py', f'(px + cos(pa) * {rng})', f'(py + sin(pa) * {rng})', 'l')}, "
            f"arrayFlatten(arrayMap(q -> dictGet('doom.dict_fine', 'lines', {key16('q.1', 'q.2')}), "
            f"arrayMap(f -> (px + cos(pa) * f, py + sin(pa) * f), range(0, toUInt32({rng}) + 16, 16)))))), 1e9))")

# Monster state machine, per monster per combat tick. Arguments: i number, t type, h health (after this tick's hits), x y position, sec sector,
#   s state (0 idle 1 chase 2 attack windup 3 pain 4 dead), tm timer, d distance to the player, L line of sight to the player,
#   hm hit by the player this tick, ang facing at spawn, amb ambush (deaf) flag, tg0 current target (0 = player), atk monster that hit it this tick (infighting)
# The state machine runs once per tic (tk = tic within this combat query): random draws are per monster per tic, timers count single tics,
#   chance-per-tic and speed-per-tic are Doom's. The player's shot (tgt) and hits (hm, atk) land on the first tic.
TI = "(i * 256 + tk)"
MONSTER = bind("md", "dictGet('doom.dict_mtype', ('radius', 'speed', 'pain', 'atk', 'dmin', 'dmax', 'pellets', 'windup', 'cool', 'fly'), t)",
  # target: the attacker that just hurt it (Doom: target = source), else the current target while it lives, else the player
  bind("tg", "toUInt16(multiIf(atk > 0 AND atk != i AND hp2[atk] > 0, atk, tg0 > 0 AND hp2[tg0] > 0, tg0, 0))",
  bind("tp", "if(tg > 0, (mx[tg], my[tg]), (px, py))",
  bind("dT", "if(tg > 0, hypot(tp.1 - x, tp.2 - y), d)",
  bind("LT", "if(tg > 0, dT < 1024, L)",   # line of sight between monsters is approximated by range
  # waking (A_Look): sees the player in front (or within melee range behind), or hears gunfire (ambush monsters must also see), or gets hit
  bind("s1", f"""multiIf(s = 5, 5, s = 4 AND skill = 5 AND t NOT IN (2035) AND tm <= 0 AND {rnd(TI, 15)} < 0.05, 0, s = 4, 4, h <= 0, 4, ((i = tgt AND tk = 0) OR hm OR atk > 0) AND {rnd(TI, 1)} * 256 < md.3, 3,
                        s = 0 AND ((L AND ((px - x) * cos(ang) + (py - y) * sin(ang) >= 0 OR d <= 64)) OR (fired AND d < 1200 AND (amb = 0 OR L))
                                   OR (i = tgt AND tk = 0) OR hm OR atk > 0), 1, s)""",
    bind("tm1", "if(s1 != s, multiIf(s1 = 3, 8, s1 = 1, 15, s1 = 4, 420, 0), tm - 1)",   # dead: 12 s until a Nightmare respawn may happen
      # ranged attack decisions get rarer with distance, like Doom's P_CheckMissileRange: pass chance (256 - min(200, distance - 64 [- 128 without melee])) / 256
      # (spider mastermind and cyberdemon halve the distance). Lost souls charge from range.
      bind("atk_go", f"""s1 = 1 AND tm1 <= 0 AND LT AND md.4 != 0 AND (md.4 != 2 OR dT < md.1 + 50 OR t = 3006)
                       AND {rnd(TI, 2)} < 0.07 * if(md.4 = 2 AND t != 3006, 1, (256 - least(200, greatest(0, dT - 64 - if(md.4 = 1, 128, 0)) / if(t IN (7, 16), 2, 1))) / 256)""",
        bind("shoot", "s1 = 2 AND tm1 <= 0",
          # movement: chase the target, sliding along walls; never into another monster (radius boxes, like Doom's P_CheckPosition) unless already overlapping.
          # A lost soul's attack is a 20 units/tic charge (8 tics) straight at its target.
          bind("mv0", f"""multiIf(shoot AND t = 3006,
                 arrayMap(c -> if(dictGet('doom.dict_fine', 'sector', {key16('c.1', 'c.2')}) = 65535, (x, y), c),
                          [(x + (tp.1 - x) / greatest(dT, 1) * least(160., greatest(0., dT - md.1 - 16)), y + (tp.2 - y) / greatest(dT, 1) * least(160., greatest(0., dT - md.1 - 16)))])[1],
               s1 = 1 AND dT > md.1 + 30,
                 arrayMap(st -> arrayFirst(c -> NOT {mon_blocked('c.1', 'c.2', 'x', 'y', 'md.1', 'md.10', 'sec')}
                     AND NOT arrayExists((ox, oy, oh, ot, oj) -> oj != i AND oh > 0
                           AND abs(ox - c.1) < md.1 + rads[oj] AND abs(oy - c.2) < md.1 + rads[oj]
                           AND NOT (abs(ox - x) < md.1 + rads[oj] AND abs(oy - y) < md.1 + rads[oj]),
                         mx, my, hp2, types, arrayEnumerate(mx)),
                     [(x + (tp.1 - x) / dT * st, y + (tp.2 - y) / dT * st), (x + (tp.1 - x) / dT * st, y), (x, y + (tp.2 - y) / dT * st), (x, y)]),
                   [md.2])[1], (x, y))""",
          # teleporters monsters use (39, 97, 125, 126): crossing one from its front side moves the monster to the destination
          bind("mv", f"""arrayMap(tl -> if(tl.3 = 0 AND tl.4 = 0, mv0, (tl.5, tl.6)), [arrayFirst(l -> {seg_cross('x', 'y', 'mv0.1', 'mv0.2', 'l')}
                       AND l.3 * (y - l.2) - l.4 * (x - l.1) < 0, dictGet('doom.dict_mtele', 'lines', M))])[1]""",
            # lines monsters use: a walk-over lift/door they cross, or a manual door next to them when they are stuck chasing
            bind("use", f"""if(s1 != 1 AND NOT shoot, toUInt32(0), greatest(
                       arrayFirst(l -> {seg_cross('x', 'y', 'mv.1', 'mv.2', 'l')}, dictGet('doom.dict_muse', 'walks', M)).5,
                       if(mv0.1 = x AND mv0.2 = y AND dT > md.1 + 30,
                          arrayFirst(l -> {d2('x', 'y', 'l')} < pow(md.1 + 24, 2), dictGet('doom.dict_muse', 'doors', M)).5, toUInt32(0))))""",
              # hitscan aimed at the player can hit another monster standing in the way first (how infighting usually starts)
              bind("blk", f"""if(shoot AND tg = 0 AND md.4 = 1, arrayMin(arrayPushBack(arrayMap((ox, oy, oh, ot, oj) ->
                         arrayMap(c -> if(oj != i AND oh > 0 AND c > 0 AND c < 1 AND pow(ox - x - (px - x) * c, 2) + pow(oy - y - (py - y) * c, 2) < pow(rads[oj], 2),
                                          (c, toUInt16(oj)), (2., toUInt16(0))),
                                  [((ox - x) * (px - x) + (oy - y) * (py - y)) / greatest(1., d * d)])[1], mx, my, hp2, types, arrayEnumerate(mx)), (2., toUInt16(0)))).2,
                         toUInt16(0))""",
                # damage: hitscan per pellet with Doom's spread odds (invisibility halves the tolerance); melee always hits; projectile monsters claw/bite
                # in melee range and otherwise fire a missile (flag below); a lost soul's charge hits if it reaches its target
                bind("dmg", f"""if(shoot AND LT AND NOT (md.4 = 3 AND dT >= md.1 + 50) AND NOT (t = 3006 AND dT > 160 + md.1 + 16),
                                toInt32(arraySum(arrayMap(k -> if(multiIf(md.4 IN (2, 3) OR tg > 0, true,
                                  {rnd(TI + ' * 8 + k', 5)} < 1 - pow(1 - least(1, atan(16 / greatest(d, 1)) * if(pw1[3] > mtick, 0.5, 1) / (2 * pi()) * 4096 / 256), 2)),
                                  md.5 + {rnd(TI + ' * 8 + k', 4)} * (md.6 - md.5), 0), range(md.7)))), 0)""",
                  f"""CAST((if(s = 4 AND s1 = 0, dictGetInt32('doom.dict_mtype', 'hp', t), h),
                       if(s = 4 AND s1 = 0, dictGet('doom.dict_mon', 'xs', M)[i], mv.1), if(s = 4 AND s1 = 0, dictGet('doom.dict_mon', 'ys', M)[i], mv.2),
                       toUInt32(multiIf(s = 4 AND s1 = 0, dictGet('doom.dict_mon', 'secs', M)[i], mv.1 = x AND mv.2 = y, sec, if(dictGet('doom.dict_fine', 'sector', {key16('mv.1', 'mv.2')}) = 65535, sec,
                                                                  dictGet('doom.dict_fine', 'sector', {key16('mv.1', 'mv.2')})))),
                       toUInt8(multiIf(atk_go, 2, shoot, 1, s1 = 3 AND tm1 <= 0, 1, s1)),
                       toInt16(multiIf(atk_go, intDiv(md.8, if(skill = 5, 2, 1)), shoot, intDiv(md.9, if(skill = 5, 2, 1)), s1 = 3 AND tm1 <= 0, 0, greatest(-100, tm1))),   -- Nightmare: fast monsters
                       if(tg = 0 AND blk = 0, dmg, 0), toUInt8(s != 4 AND s1 = 4), toUInt8(shoot AND LT AND md.4 = 3 AND dT >= md.1 + 50),
                       tg, if(tg > 0, tg, blk), if(tg > 0 OR blk > 0, dmg, 0), use, tp.1, tp.2,
                       toUInt8(multiIf(NOT shoot, 0, t = 3006, 1, md.4 = 2 OR (md.4 = 3 AND dT < md.1 + 50), 2, 1))), '{MON}')"""))))))))))))))

PC = "session, dt, M, X0, Y0, NX, px, py, pz, pa, fl, cl, mtick, fired, nshot, wlast, wcool, tgt, types, hp2, mx, my, msec, ms, mt, dist, los, health1, armor1, ammo2, weapons1, wcur1, wcd2, kills, dead0, fire_ts2, hurt_ts, cmsg1, pseen2, fx2, dkeep, mo, pw1, sec1, fdmg, mtg0, pd, mdoor0, boss0, rads, skill, snd0"

tick_combat = f"""-- Combat tick (doom.programs 'tick_combat'). parameters: sess, keys (bit 256 = fire), wpn (weapon to switch to 1–8, 0 = keep), dt (tics to advance, at most 18)
-- Runs separately from the player tick (tick/tick_move): only this query writes doom.mon_live and it only reads player_live (one writer per table, no contention).
-- Flow: A effects of newly picked items (health, armor, ammo, weapons, caps) + weapon switch + distance and sight per monster (grid line crossing test every 24 units)
--       → B shooting: instant damage to the 'visible' monster nearest the aim line (random per pellet for the shotgun) → C state machine per monster
--         (idle → wakes when in sight within 1500 or gunfire within 1200 → chase (wall sliding) → attack windup → attack (distance-based hit chance) / pain / dead)
--       → D damage to the player (armor absorbs 1/3), kill count, death
-- Random numbers are cityHash64(session, combat tick, monster, purpose), so the same inputs give the same results.
-- One call covers dt tics, simulated tic by tic like Doom's thinkers (arrayFold): the weapon's firing sequence and every monster's state machine step once per tic,
-- missiles sweep their whole path for continuous collision. So the result does not depend on how the tics are split into calls.
INSERT INTO doom.mon_live
SELECT session, toUInt8(M) AS map, mtick, arrayMap(r -> r.1, res) AS hp, arrayMap(r -> r.2, res) AS mx, arrayMap(r -> r.3, res) AS my,
       arrayMap(r -> r.4, res) AS msec, arrayMap(r -> r.5, res) AS ms, arrayMap(r -> r.6, res) AS mt,
       toInt16(if(dead0 = 1, health1, health1 - dmg_in + absorb)) AS health, toInt16(armor1 - absorb) AS armor, ammo2 AS ammo, weapons1 AS weapons,
       wcur1 AS wcur, wcd2 AS wcd, pseen2 AS pseen, toUInt16(kills + arrayCount((r, t) -> r.8 = 1 AND t != 2035, res, types)) AS kills,
       toUInt8(dead0 = 1 OR health1 - dmg_in + absorb <= 0) AS dead, fire_ts2 AS fire_ts, if(dmg_in > 0, now64(3), hurt_ts) AS hurt_ts,
       toUInt8(NOT arrayExists(r -> r.5 IN (1, 2, 3) OR r.8 = 1, res) AND NOT fired AND wcd2 = 0 AND NOT arrayExists(d -> abs(d.1 - px) < 160 AND abs(d.2 - py) < 160, dkeep)
               AND NOT arrayExists(r -> r.8 IN (0, 2) AND r.13 = 0, mo.1)) AS calm,
       cmsg1 AS cmsg,
       -- hit effects, plus teleport fog where a Nightmare monster respawns
       arraySlice(arrayConcat(fx2, arrayMap(r -> (r.2, r.3, fl[r.4 + 1] + 0., toUInt8(3), now64(3)), arrayFilter((r, s0) -> s0 = 4 AND r.5 = 0, res, ms))), -8) AS fx,
       -- like the original, zombiemen (3004) killed this tick drop a clip and shotgun guys (9) a shotgun where they fell (last 64 kept)
       arraySlice(arrayConcat(dkeep, arrayFilter(d -> d.4 > 0, arrayMap((r, t) -> (r.2, r.3, r.4, toUInt8(multiIf(r.8 = 1 AND t = 3004, 1, r.8 = 1 AND t = 9, 2, 0))), res, types))), -64) AS drops,
       -- missiles: survivors of this tick, then new ones — the player's rocket/plasma/BFG, monster fireballs/rockets aimed at the player, barrels that died (explode next tick)
       arraySlice(arrayConcat(
         arrayMap(r -> (r.1, r.2, r.3, r.4, r.5, r.6, r.7, r.8, r.9), arrayFilter(r -> r.13 = 0, mo.1)),
         if(fired AND wcur1 IN (5, 6, 7), arrayMap(j -> (px, py, pz + 32., cos(pa) * {MSPEED}[wcur1 - 1], sin(pa) * {MSPEED}[wcur1 - 1], toUInt8(wcur1 - 1), toUInt16(0), toUInt8(0), now64(3)), range(nshot)), {MIS0}),
         arrayFilter(m -> m.6 > 0, arrayMap((r, t, i) -> {bind('mk', "toUInt8(multiIf(t = 2035, 7, t = 3001, 1, t = 3005, 2, t = 3003, 3, 4))",
             "if(r.9 = 1 OR (r.8 = 1 AND t = 2035), (r.2, r.3, fl[r.4 + 1] + if(mk = 7, 16., 32.), "
             "if(mk = 7, 0., cos(atan2(r.15 - r.3, r.14 - r.2) + if(pw1[3] > mtick AND r.10 = 0, (" + rnd('i', 12) + " - " + rnd('i', 13) + ") * 0.39, 0)) * if(skill = 5 AND mk <= 3, 20., " + MSPEED + "[mk])), "
             "if(mk = 7, 0., sin(atan2(r.15 - r.3, r.14 - r.2) + if(pw1[3] > mtick AND r.10 = 0, (" + rnd('i', 12) + " - " + rnd('i', 13) + ") * 0.39, 0)) * if(skill = 5 AND mk <= 3, 20., " + MSPEED + "[mk])), mk, toUInt16(i), toUInt8(if(mk = 7, 2, 0)), now64(3)), "
             "(0., 0., 0., 0., 0., toUInt8(0), toUInt16(0), toUInt8(0), now64(3)))")}, res, types, arrayEnumerate(res)))), -32) AS mis,
       pw1 AS pw, sec1 AS secrets,
       arrayMap(r -> r.10, res) AS mtg,
       arrayFilter(p -> p.1 > 0 AND p.3 > 0, arrayMap((r, i) -> (r.11, toUInt16(i), r.12), res, arrayEnumerate(res))) AS mpd,
       arraySlice(arrayConcat(mdoor0, arrayMap(r -> (r.13, mtick), arrayFilter(r -> r.13 > 0, res))), -16) AS mdoor,
       -- boss deaths (A_BossDeath): E1M8 all barons → line 65535; E2M8 cyberdemon / E3M8 spider mastermind → end of level
       toUInt8(greatest(boss0, multiIf(M = 8 AND NOT arrayExists((r, t) -> t = 3003 AND r.5 NOT IN (4, 5), res, types) AND has(types, 3003), 1,
                                      M = 17 AND NOT arrayExists((r, t) -> t = 16 AND r.5 NOT IN (4, 5), res, types) AND has(types, 16), 2,
                                      M = 26 AND NOT arrayExists((r, t) -> t = 7 AND r.5 NOT IN (4, 5), res, types) AND has(types, 7), 2, 0))) AS boss,
       -- sound events of this batch, each with the tic it happened on (sequence = that tic × 64 + n), appended to the recent list.
       -- The page plays the new ones spaced out by their tics (35 per second), so their rhythm does not depend on how often this query runs.
       {bind('sn', """arrayFilter(e -> e.1 != '', arrayConcat(
         -- the player's weapon (the fist and the saw only make their hit sound when they connect)
         --   one per shot, at the tic it went off (shots are 'cool' tics apart, the last one at tic wlast)
         if(fired AND NOT (wcur1 = 1 AND tgt = 0), arrayMap(j -> (['DSPUNCH', 'DSPISTOL', 'DSSHOTGN', 'DSPISTOL', 'DSRLAUNC', 'DSPLASMA', 'DSBFG', if(tgt > 0, 'DSSAWHIT', 'DSSAWFUL')][wcur1], px, py,
                                                                   toInt32(greatest(0, wlast - (toInt32(nshot) - 1 - toInt32(j)) * wcool))), range(nshot)), []),
         -- monsters: death > pain > attack > sight (one sound each)
         arrayMap((r, t, s0, i) -> arrayMap(ev -> (if(ev < 0, '', arrayElement(dictGet('doom.dict_msnd', 'names', toUInt64(t) * 8 + ev) AS ns,
                                                           1 + toUInt32(""" + rnd('i', 16) + """ * length(ns)))), r.2, r.3, toInt32(dt - 1)),
                                             [multiIf(r.8 = 1, 4, r.5 = 3 AND s0 != 3, 3, r.16 > 0, r.16, s0 = 0 AND r.5 = 1, 0, -1)])[1], res, types, ms, arrayEnumerate(res)),
         -- missile explosions (barrels sound through their death)
         arrayMap(r -> (multiIf(r.6 = 4, 'DSBAREXP', r.6 = 6, 'DSRXPLOD', r.6 = 7, '', 'DSFIRXPL'), r.1, r.2, toInt32(dt - 1)), arrayFilter(r -> r.12 = 1, mo.1)),
         -- the player: death or pain; dropped items picked up
         multiIf(dead0 = 0 AND health1 - dmg_in + absorb <= 0, [('DSPLDETH', px, py, toInt32(dt - 1))], dmg_in > 0 AND dead0 = 0, [('DSPLPAIN', px, py, toInt32(dt - 1))], []),
         if(cmsg1 != '', [(if(cmsg1 = dictGet('doom.dict_itemfx', 'msg', toUInt64(2001)), 'DSWPNUP', 'DSITEMUP'), px, py, toInt32(0))], [])))""",
        "arraySlice(arrayConcat(snd0, arrayMap((e, k) -> (toUInt64(greatest(0, toInt64(mtick) - dt + 1 + e.4)) * 64 + k, e.1, e.2, e.3), sn, arrayEnumerate(sn))), -24)")} AS snd
FROM (
  SELECT {PC}, res, if(pw1[1] > mtick, 0, intDiv(arraySum(arrayMap(r -> r.7, res)) + mo.3 + fdmg, if(skill = 1, 2, 1))) AS dmg_in, least(armor1, intDiv(dmg_in, 3)) AS absorb   -- skill 1 halves damage
  FROM (
    -- C) state machine per monster (tuple: health, x, y, sector, state, timer, damage dealt this tick, died this tick)
    SELECT {PC},
      -- one step per tic (Doom runs every thinker every tic): the tuple carries position, state and timer from tic to tic; damage dealt, deaths,
      -- missile launches and used lines accumulate over the batch. Other monsters and the player are taken at the start of the batch.
      arrayMap((i, t, hI, xI, yI, secI, sI, tmI, dI, L, hmI, ang, amb, tgI, atkI) ->
        arrayFold((acc, tk) -> {bind('r', "arrayMap((h, x, y, sec, s, tm, d, hm, atk, tg0) -> " + MONSTER + ", [acc.1], [acc.2], [acc.3], [acc.4], [acc.5], [acc.6], [hypot(px - acc.2, py - acc.3)], [hmI AND tk = 0], [if(tk = 0, atkI, toUInt16(0))], [acc.10])[1]",
            "CAST((r.1, r.2, r.3, r.4, r.5, r.6, acc.7 + r.7, greatest(acc.8, r.8), greatest(acc.9, r.9), r.10, if(r.11 > 0, r.11, acc.11), acc.12 + r.12, greatest(acc.13, r.13), "
            "if(r.9 = 1, r.14, acc.14), if(r.9 = 1, r.15, acc.15), greatest(acc.16, r.16)), '" + MON + "')")},
          range(dt), CAST((hI, xI, yI, secI, sI, tmI, 0, 0, 0, tgI, 0, 0, 0, 0., 0., 0), '{MON}')), arrayEnumerate(types), types, hp2, mx, my, msec, ms, mt, dist, los,
               arrayMap((v, a) -> v > 0 AND a = 0, mo.2, mo.4), dictGet('doom.dict_mon', 'angs', M), dictGet('doom.dict_mon', 'ambs', M), mtg0,
               arrayMap((a, b) -> greatest(a, b), mo.4, pd.2)) AS res
    FROM (
      -- B) shooting: fire if the refire wait is over and there is ammo. Damage the nearest visible monster within (radius + spread × distance) of the aim line
      SELECT session, dt, M, X0, Y0, NX, px, py, pz, pa, fl, cl, mtick, types, mx, my, msec, ms, mt, dist, los, health1, armor1, weapons1, wcur1,
        kills, dead0, hurt_ts, cmsg1, pseen2, dkeep, mo, pw1, sec1, fdmg, mtg0, pd, mdoor0, boss0, rads, skill, snd0,
        -- the weapon tic by tic (Doom's psprite timing): when it is ready (wcd = 0) and the trigger is held with enough ammo, a firing sequence of 'cool' tics starts;
        -- the shot goes off 'delay' tics into it (even if the trigger is let go). → (tics left in the sequence, shots this batch, tic of the last shot)
        arrayFold((a, k) -> arrayMap(w1 -> (toInt32(greatest(0, w1 - 1)), toUInt32(a.2 + (w1 > 0 AND w1 = wd.8 - wd.9 AND dead0 = 0)),
                                            if(w1 > 0 AND w1 = wd.8 - wd.9, toInt32(k), a.3)),
                                     [if(a.1 = 0 AND fire AND dead0 = 0 AND (wd.1 = 0 OR ammo1[greatest(1, wd.1)] >= (a.2 + 1) * wd.2), toInt32(wd.8), a.1)])[1],
                  range(dt), (toInt32(greatest(0, wcd)), toUInt32(0), toInt32(-1))) AS wf,
        wf.2 AS nshot, nshot > 0 AS fired, wf.3 AS wlast, wd.8 AS wcool,
        if(fired AND wcur1 NOT IN (5, 6, 7), arrayFirst(i -> los[i] AND al[i] > 0 AND al[i] < wd.7 + rads[i]
                              AND abs(pp[i]) < rads[i] + 6 + al[i] * wd.6,
                           arraySort(i -> al[i], arrayEnumerate(al))), 0) AS tgt,
        toInt32(arraySum(arrayMap(k -> wd.3 + {rnd('k', 9)} * (wd.4 - wd.3), range(wd.5 * nshot))) * if(wcur1 = 1 AND pw1[2] > 0, 10, 1)) AS shot,   -- every pellet of every shot; berserk fist
        arrayMap((h, i, md, pdm, sc) -> if(i = tgt, h - shot, h) - md - pdm
                     - if(h > 0 AND cl[sc + 1] - fl[sc + 1] < 56, 10 * (intDiv(mtick, 4) - intDiv(mtick - dt, 4)), 0),   -- crushed monsters
                 hp, arrayEnumerate(hp), mo.2, pd.1, msec) AS hp2,
        arrayMap((a, k) -> toInt16(if(fired AND k = wd.1, a - nshot * wd.2, a)), ammo1, [1, 2, 3, 4]) AS ammo2,
        toInt16(wf.1) AS wcd2, if(fired, now64(3), fire_ts) AS fire_ts2,
        -- hit effects (last 8, dropped after 1.5 s): blood in front of a hit monster (radius + 4 toward the player); a missed hitscan or melee weapon puffs on the first wall on the aim line.
        -- The wall is found by scanning the same grid lines as sight() (16-unit cells) up to the weapon range: the nearest crossing of a line that blocks bullet height (about eye level, z+36)
        arraySlice(arrayConcat(arrayFilter(e -> dateDiff('millisecond', e.5, now64(3)) < 1500, fx0),
            if(fired AND tgt > 0, [{bind('br', "(rads[tgt] + 4) / greatest(dist[tgt], 1)",
                                          "(mx[tgt] + (px - mx[tgt]) * br, my[tgt] + (py - my[tgt]) * br, fl[msec[tgt] + 1] + 32., toUInt8(2), now64(3))")}], {FXT}),
            if(fired AND tgt = 0 AND wcur1 IN (1, 2, 3, 4, 8),
               arrayMap(t -> (px + cos(pa) * (t - 4), py + sin(pa) * (t - 4), pz + 36., toUInt8(1), now64(3)), arrayFilter(t -> t <= wd.7, [{wall_hit('wd.7')}])),
               {FXT})), -8) AS fx2
      FROM (
        SELECT *, dictGet('doom.dict_weapon', ('ammo_t', 'cost', 'dmin', 'dmax', 'pellets', 'spread', 'range', 'cool', 'delay'), toUInt64(wcur1)) AS wd,
          arrayMap((x, y) -> (x - px) * cos(pa) + (y - py) * sin(pa), mx, my) AS al,
          arrayMap((x, y) -> (y - py) * cos(pa) - (x - px) * sin(pa), mx, my) AS pp,
          -- missiles: move, collide, explode → (per-missile results, damage per monster, damage to the player, monster that hit each monster)
          {bind('mr', MISALL, f"(mr, {MIS_MDMG}, {MIS_PDMG}, {MIS_MATK})")} AS mo,
          -- last tick's monster-on-monster hits → (damage per monster, attacker per monster)
          (arrayMap(j -> toInt32(arraySum(arrayMap(p -> if(p.1 = j, p.3, 0), mpd0))), arrayEnumerate(hp)),
           arrayMap(j -> arrayMax(arrayPushBack(arrayMap(p -> if(p.1 = j, p.2, toUInt16(0)), mpd0), toUInt16(0))), arrayEnumerate(hp))) AS pd
        FROM (
          -- A) new item effects → weapon switch → distance and sight
          SELECT session, dt, fire, M, X0, Y0, NX, px, py, pz, pa, fl, cl, mtick, types, hp, mx, my, msec, ms, mt, wcd, kills, dead0, fire_ts, hurt_ts, fx0, mis0, psec, pw0, sec0, mtg0, mpd0, mdoor0, boss0, skill, snd0,
            length(picked) AS pseen2, dictGet('doom.dict_sspec', 'special', M * 65536 + psec) AS pspec,
            -- dropped item pickup: the original touch test (player radius 16 + item 20 = box of 36). A dropped clip gives half like the original (5 bullets), a shotgun 4 shells.
            --   added straight to ammo and weapons instead of into fx (an alias referenced many times) — analysis cost
            arrayFilter(d -> dead0 = 0 AND abs(d.1 - px) < 36 AND abs(d.2 - py) < 36, drops0) AS dpick,
            arrayFilter(d -> NOT (dead0 = 0 AND abs(d.1 - px) < 36 AND abs(d.2 - py) < 36), drops0) AS dkeep,
            arrayCount(d -> d.4 = 2, dpick) AS dshot,
            arrayMap(t -> dictGet('doom.dict_itemfx', ('hp', 'hpmax', 'armor', 'armormax', 'ammo', 'wbit', 'pw'),
                                  dictGet('doom.dict_thing', 'type', M * 65536 + t)), arraySlice(picked, pseen + 1)) AS fx,
            toInt16(if(dead0 = 1, health, arrayFold((v, f) -> toInt64(if(f.1 > 0, greatest(v, least(v + f.1, f.2)), v)), fx, toInt64(health)))) AS health1,
            toInt16(arrayFold((v, f) -> toInt64(if(f.3 > 0, greatest(v, least(v + f.3, f.4)), v)), fx, toInt64(armor))) AS armor1,
            -- ammo caps double with a backpack (weapon bit 0)
            -- skills 1 and 5 give double ammo (Doom's P_GiveAmmo)
            arrayMap((a, k, cap, dr) -> toInt16(least(cap * if(bitTest(weapons1, 0), 2, 1), a + (arraySum(arrayMap(f -> f.5[k], fx)) + dr) * if(skill IN (1, 5), 2, 1))), ammo, [1, 2, 3, 4], [200, 50, 50, 300],
                     [5 * (length(dpick) - dshot), 4 * dshot, 0, 0]) AS ammo1,
            toUInt16(bitOr(arrayFold((v, f) -> toUInt64(bitOr(v, f.6)), fx, toUInt64(weapons)), if(dshot > 0, 8, 0))) AS weapons1,
            greatest(arrayMax(arrayPushBack(arrayMap(f -> if(f.6 > 0 AND bitAnd(weapons, f.6) = 0, toUInt8(log2(f.6)), toUInt8(0)), fx), toUInt8(0))),
                     toUInt8(if(dshot > 0 AND NOT bitTest(weapons, 3), 3, 0))) AS wnew,
            toUInt8(multiIf(wreq > 0 AND bitTest(weapons1, wreq), wreq, wnew > 0, wnew, arrayExists(f -> f.7 = 2, fx), 1, wcur)) AS wcur1,   -- berserk → fist
            -- powerups (Doom durations: invulnerability 30 s, invisibility 60 s, radiation suit 60 s, light amp 120 s; berserk and map last the level)
            arrayMap(k -> if(arrayExists(f -> f.7 = k, fx), mtick + [1050, 0, 2100, 2100, 0, 4200][k] + if(k IN (2, 5), 1, 0), pw0[k]), range(1, 7)) AS pw1,
            -- damaging floors every 32 tics while standing in the sector (5: 10, 7: 5, 4/16: 20). The radiation suit protects (4/16 still hurt 5 times in 256)
            toInt32((intDiv(mtick, 32) - intDiv(mtick - dt, 32)) * multiIf(dead0 = 1, 0, pspec = 5, 10, pspec = 7, 5, pspec IN (4, 16), 20, 0)
                    * if(pw1[4] > mtick AND NOT (pspec IN (4, 16) AND {rnd('0', 14)} < 5 / 256), 0, 1)
                    -- crushers: 10 every 4 tics while squeezed (P_ChangeSector)
                    + if(dead0 = 0 AND joinGet('doom.player_live', 'crush', session) = 1, 10 * (intDiv(mtick, 4) - intDiv(mtick - dt, 4)), 0)) AS fdmg,
            -- secrets: entering a special-9 sector counts it once
            if(pspec = 9 AND NOT has(sec0, toUInt32(psec)), arrayPushBack(sec0, toUInt32(psec)), sec0) AS sec1,
            -- dropped items: the same pickup messages as the things (Freedoom's strings); things picked by the player tick show theirs there
            multiIf(arrayExists(d -> d.4 = 2, dpick), dictGet('doom.dict_itemfx', 'msg', toUInt64(2001)), notEmpty(dpick), dictGet('doom.dict_itemfx', 'msg', toUInt64(2007)), '') AS cmsg1,
            arrayMap((x, y) -> sqrt(pow(x - px, 2) + pow(y - py, 2)), mx, my) AS dist,
            arrayMap(t -> dictGetFloat64('doom.dict_mtype', 'radius', t), types) AS rads,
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
              -- a session with no combat row (e.g. a page left open across a server restart) starts from the defaults instead of failing
              if(length(joinGet('doom.mon_live', 'ammo', session)) = 4, joinGet('doom.mon_live', 'ammo', session), CAST([50, 0, 0, 0], 'Array(Int16)')) AS ammo,
              joinGet('doom.mon_live', 'weapons', session) AS weapons,
              joinGet('doom.mon_live', 'wcur', session) AS wcur, joinGet('doom.mon_live', 'wcd', session) AS wcd,
              joinGet('doom.mon_live', 'pseen', session) AS pseen, joinGet('doom.mon_live', 'kills', session) AS kills,
              joinGet('doom.mon_live', 'dead', session) AS dead0, joinGet('doom.mon_live', 'fire_ts', session) AS fire_ts,
              joinGet('doom.mon_live', 'hurt_ts', session) AS hurt_ts, joinGet('doom.mon_live', 'fx', session) AS fx0,
              joinGet('doom.mon_live', 'drops', session) AS drops0, joinGet('doom.mon_live', 'mis', session) AS mis0,
              joinGet('doom.player_live', 'sector', session) AS psec,
              if(length(joinGet('doom.mon_live', 'pw', session)) = 6, joinGet('doom.mon_live', 'pw', session), [0, 0, 0, 0, 0, 0]) AS pw0,
              joinGet('doom.mon_live', 'secrets', session) AS sec0,
              if(length(joinGet('doom.mon_live', 'mtg', session)) = length(types), joinGet('doom.mon_live', 'mtg', session), arrayMap(x -> toUInt16(0), types)) AS mtg0,
              joinGet('doom.mon_live', 'mpd', session) AS mpd0, joinGet('doom.mon_live', 'mdoor', session) AS mdoor0, joinGet('doom.mon_live', 'boss', session) AS boss0,
              joinGet('doom.player_live', 'skill', session) AS skill, joinGet('doom.mon_live', 'snd', session) AS snd0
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
SELECT session, toUInt8(M) AS map, toUInt64(0) AS mtick,
       arrayMap((h, f) -> if(bitAnd(f, SKB) != 0, h, 0), dictGet('doom.dict_mon', 'hps', M), dictGet('doom.dict_mon', 'skfs', M)) AS hp, dictGet('doom.dict_mon', 'xs', M) AS mx,
       dictGet('doom.dict_mon', 'ys', M) AS my, dictGet('doom.dict_mon', 'secs', M) AS msec,
       arrayMap(f -> toUInt8(if(bitAnd(f, SKB) != 0, 0, 5)), dictGet('doom.dict_mon', 'skfs', M)) AS ms, arrayMap(i -> toInt16(0), dictGet('doom.dict_mon', 'hps', M)) AS mt,
       toInt16({keep('health', '100')}) AS health, toInt16({keep('armor', '0')}) AS armor,
       CAST({keep('ammo', '[50, 0, 0, 0]')}, 'Array(Int16)') AS ammo, toUInt16({keep('weapons', '6')}) AS weapons, toUInt8({keep('wcur', '2')}) AS wcur,
       toInt16(0) AS wcd, toUInt32(0) AS pseen, toUInt16(0) AS kills, toUInt8(0) AS dead, now64(3) AS fire_ts, toDateTime64(0, 3) AS hurt_ts,
       toUInt8(0) AS calm, '' AS cmsg, {FXT} AS fx, {DRT} AS drops, {MIS0} AS mis, CAST([0, 0, 0, 0, 0, 0], 'Array(UInt64)') AS pw, CAST([], 'Array(UInt32)') AS secrets,
       arrayMap(x -> toUInt16(0), dictGet('doom.dict_mon', 'hps', M)) AS mtg, CAST([], 'Array(Tuple(UInt16, UInt16, Int32))') AS mpd,
       CAST([], 'Array(Tuple(UInt32, UInt64))') AS mdoor, toUInt8(0) AS boss, CAST([], 'Array(Tuple(UInt64, String, Float64, Float64))') AS snd
FROM (SELECT session, toUInt64(joinGet('doom.player_live', 'map', session)) AS M,
             multiIf(joinGet('doom.player_live', 'skill', session) <= 2, 1, joinGet('doom.player_live', 'skill', session) = 3, 2, 4) AS SKB,
             {'joinGet(' + "'doom.mon_live', 'dead', session) = 0 AND joinGet('doom.mon_live', 'health', session) > 0" + ')' if False else ("joinGet('doom.mon_live', 'dead', session) = 0 AND joinGet('doom.mon_live', 'health', session) > 0" if carry else 'false')} AS c
      FROM (SELECT toUInt64({{sess:UInt64}}) AS session))"""

def new_game(mapexpr, where="1", skillexpr="{skill:UInt8}"):
    return f"""INSERT INTO doom.player_live
SELECT session, toUInt8(M) AS map, toUInt64(0) AS tick, dictGetFloat64('doom.dict_mapinfo', 'sx', M) AS x,
       dictGetFloat64('doom.dict_mapinfo', 'sy', M) AS y, fl[sec + 1] AS z, dictGetFloat64('doom.dict_mapinfo', 'sa', M) AS angle,
       0. AS momx, 0. AS momy, toUInt16(0) AS keys, toUInt16(0) AS prev_keys, sec AS sector, toUInt8(0) AS exited, now64(3) AS ts,
       fl, dictGet('doom.dict_map', 'ceils', M) AS cl,
       arrayMap(i -> (toUInt8(0), toUInt16(0)), range(dictGet('doom.dict_map', 'nact', M))) AS mv,
       arrayMap(i -> CAST((0, 0., 0., 0., 0., 0., 0, 0, 0, 0), '{ACT}'), range(dictGet('doom.dict_map', 'nact', M))) AS mp,
       toUInt8(0) AS inv, CAST([], 'Array(UInt32)') AS used, CAST([], 'Array(UInt32)') AS picked,
       dictGet('doom.dict_mapinfo', 'name', M) || ' start' AS msg, toUInt64(0) AS msg_tick, 0. AS ext, toUInt8(0) AS quiet,
       CAST([], 'Array(Tuple(UInt16, Int16))') AS lt, toUInt64(0) AS mdseen, CAST([], 'Array(Tuple(UInt32, UInt64, UInt8))') AS sw,
       toUInt8(greatest(1, least(5, {skillexpr}))) AS skill, CAST([], 'Array(Tuple(UInt64, String, Float64, Float64))') AS psnd,
       arrayMap(v -> toUInt8(v), dictGet('doom.dict_vis', 'vis', M * 65536 + sec)) AS seen,
       CAST([], 'Array(Tuple(Float64, Float64, Float64, UInt8, DateTime64(3)))') AS tfog, toUInt8(0) AS crush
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
           [(multiIf(h = 0, 'STFDEAD0', god, 'STFGOD0', {{ouch:UInt8}} = 1, 'STFOUCH' || toString(pain), 'STFST' || toString(pain) || toString({{look:UInt8}} % 3)), 143, 0)],
           {sb_num('STTNUM', 'ar', 221, 3)}, [('STTPRCNT', 221, 3)],
           arrayMap(i -> ('STKEYS' || toString(i), 239, toInt32(3 + i * 10)), arrayFilter(i -> bitTest(inv, i), range(3))),
           arrayFlatten(arrayMap(i -> arrayConcat({sb_num('STYSNUM', 'toUInt32(greatest(0, ammo[i + 1]))', 288, 'toInt32(5 + i * 6)')},
                                                  {sb_num('STYSNUM', '[200, 50, 50, 300][i + 1] * if(bitTest(weapons, 0), 2, 1)', 314, 'toInt32(5 + i * 6)')}), range(4)))) AS pls
  FROM (SELECT toUInt32(greatest(0, joinGet('doom.mon_live', 'health', s))) AS h, toUInt32(greatest(0, joinGet('doom.mon_live', 'armor', s))) AS ar,
               joinGet('doom.mon_live', 'ammo', s) AS ammo, joinGet('doom.mon_live', 'weapons', s) AS weapons,
               dictGet('doom.dict_weapon', 'ammo_t', toUInt64(greatest(1, joinGet('doom.mon_live', 'wcur', s)))) AS at,
               joinGet('doom.player_live', 'inv', s) AS inv, least(4, intDiv((100 - least(100, h)) * 5, 101)) AS pain,
               joinGet('doom.mon_live', 'pw', s)[1] > joinGet('doom.mon_live', 'mtick', s) AS god
        FROM (SELECT toUInt64({{sess:UInt64}}) AS s))))
ARRAY JOIN dictGet('doom.dict_sbar', 'px', tuple(pl.1)) AS p
WHERE pl.2 + p.1 BETWEEN 0 AND 319 AND pl.3 + p.2 BETWEEN 0 AND 31
ORDER BY ord"""

# ── Full screens (320×200), composed from WAD patches like the status bar: title, intermission (stats, entering), episode ending ──
def screen(pls, ctx):  # pls: array of (patch name, x, y) built in ctx → (pixel, palette) rows in drawing order
    return f"""SELECT toUInt32((pl.3 + p.2) * 320 + pl.2 + p.1) AS pix, p.3 AS c
FROM (SELECT arrayJoin(arrayEnumerate(pls)) AS ord, pls[ord] AS pl FROM (SELECT {pls} AS pls FROM ({ctx})))
ARRAY JOIN dictGet('doom.dict_sbar', 'px', tuple(pl.1)) AS p
WHERE pl.2 + p.1 BETWEEN 0 AND 319 AND pl.3 + p.2 BETWEEN 0 AND 199
ORDER BY ord"""
def wnum(n, x, y, digits='-1'):  # WI_drawNum: right-aligned at x, `digits` wide with leading zeros (-1 = as many as needed)
    return (f"arrayMap(di -> ('WINUM' || toString(intDiv({n}, intExp10(di)) % 10), toInt32({x}) - toInt32(dictGet('doom.dict_sbar', 'w', tuple('WINUM0'))) * (di + 1), toInt32({y})), "
            f"range({'length(toString(' + n + '))' if digits == '-1' else digits}))")
def wcenter(name, y):
    return f"({name}, toInt32((320 - dictGet('doom.dict_sbar', 'w', tuple({name}))) / 2), toInt32({y}))"
# the map an intermission is about: M, episode e (1–4), map m (1–9) of the session's current (just finished) map
WI_CTX = """SELECT s, M, intDiv(M - 1, 9) + 1 AS e, (M - 1) % 9 + 1 AS m, {extra}
FROM (SELECT toUInt64({{sess:UInt64}}) AS s, toUInt64(joinGet('doom.player_live', 'map', s)) AS M)"""
PCT = "if({b} = 0, 100, intDiv(100 * {a}, {b}))"
# Doom's par times (wi_stuff.c pars), episodes 1–3
PARS = "[[30, 75, 120, 90, 165, 180, 180, 30, 165], [90, 90, 90, 120, 90, 360, 240, 30, 170], [90, 45, 90, 150, 90, 90, 165, 30, 135]]"
# 'you are here' / splat positions on the episode maps (wi_stuff.c lnodes)
LNODES = ("[[(185, 164), (148, 143), (69, 122), (209, 102), (116, 89), (166, 55), (71, 56), (135, 29), (71, 24)],"
          " [(254, 25), (97, 50), (188, 64), (128, 78), (214, 92), (133, 130), (208, 136), (148, 140), (235, 158)],"
          " [(156, 168), (48, 154), (174, 95), (265, 75), (130, 48), (279, 23), (198, 48), (140, 25), (281, 136)]]")
BG = "(if(e <= 3, 'WIMAP' || toString(e - 1), 'INTERPIC'), toInt32(0), toInt32(0))"
def wtime(t, x, y):   # WI_drawTime: seconds (2 digits), a colon, then minutes when there are any
    return (f"arrayConcat({wnum(f'({t}) % 60', x, y, '2')}, [('WICOLON', toInt32({x}) - 2 * toInt32(dictGet('doom.dict_sbar', 'w', tuple('WINUM0'))) - toInt32(dictGet('doom.dict_sbar', 'w', tuple('WICOLON'))), toInt32({y}))],"
            f" if(({t}) >= 60, {wnum(f'intDiv({t}, 60)', f'(toInt32({x}) - 2 * toInt32(dictGet(' + chr(39) + 'doom.dict_sbar' + chr(39) + ', ' + chr(39) + 'w' + chr(39) + ', tuple(' + chr(39) + 'WINUM0' + chr(39) + '))) - toInt32(dictGet(' + chr(39) + 'doom.dict_sbar' + chr(39) + ', ' + chr(39) + 'w' + chr(39) + ', tuple(' + chr(39) + 'WICOLON' + chr(39) + '))))', y)}, []))")
WI_STATS = screen(f"""arrayConcat([{BG}, {wcenter("'WILV' || toString(e - 1) || toString(m - 1)", 2)},
                    {wcenter("'WIF'", "2 + 5 * dictGet('doom.dict_sbar', 'h', tuple('WILV' || toString(e - 1) || toString(m - 1))) / 4")},
                    ('WIOSTK', toInt32(50), toInt32(50)), ('WIPCNT', toInt32(270), toInt32(50)),
                    ('WIOSTI', toInt32(50), toInt32(50 + lh)), ('WIPCNT', toInt32(270), toInt32(50 + lh)),
                    ('WISCRT2', toInt32(50), toInt32(50 + 2 * lh)), ('WIPCNT', toInt32(270), toInt32(50 + 2 * lh)),
                    ('WITIME', toInt32(16), toInt32(168))],
                   {wnum('kp', 270, 50)}, {wnum('ip', 270, '50 + lh')}, {wnum('sp', 270, '50 + 2 * lh')}, {wtime('t', 144, 168)},
                   if(e <= 3, arrayConcat([('WIPAR', toInt32(176), toInt32(168))], {wtime(f'{PARS}[e][m]', 304, 168)}), []))""",
    WI_CTX.format(extra=f"""intDiv(toUInt64(joinGet('doom.player_live', 'tick', s)), 35) AS t, toInt32(3 * dictGet('doom.dict_sbar', 'h', tuple('WINUM0')) / 2) AS lh,
       {PCT.format(a="{kills:UInt32}", b="{monsters:UInt32}")} AS kp, {PCT.format(a="{items:UInt32}", b="{items_total:UInt32}")} AS ip,
       {PCT.format(a="{secrets:UInt32}", b="{secrets_total:UInt32}")} AS sp"""))
WI_ENTER = screen(f"""arrayConcat([{BG}],
                   -- splats on the levels already played this episode, 'you are here' on the next one (episodes 1–3)
                   if(e <= 3, arrayMap(k -> ('WISPLAT', toInt32({LNODES}[e][k].1), toInt32({LNODES}[e][k].2)), arrayFilter(k -> k <= m AND (k != 9 OR m = 9), range(1, 10))), []),
                   if(e <= 3 AND nm >= 1 AND ne = e, [('WIURH0', toInt32({LNODES}[e][nm].1), toInt32({LNODES}[e][nm].2))], []),
                   [{wcenter("'WIENTER'", 2)}, {wcenter("'WILV' || toString(ne - 1) || toString(nm - 1)", "2 + 5 * dictGet('doom.dict_sbar', 'h', tuple('WIENTER')) / 4")}])""",
    WI_CTX.format(extra="""toUInt64({next:UInt8}) AS nx, intDiv(nx - 1, 9) + 1 AS ne, (nx - 1) % 9 + 1 AS nm"""))
# ending text over the episode's flat (F_TextWrite: from (10, 10), 11-pixel lines, uppercase HU font STCFN033–095, other characters are 4-pixel spaces);
#   {n} limits the characters drawn, so the page can type it out like Doom (3 tics per character)
FIN_GLYPHS = """arrayFlatten(arrayMap((L, li, off) -> arrayMap(cw -> cw.1,
        arrayFilter(cw -> cw.2,
          arrayMap((c, x, k) -> (('STCFN' || leftPad(toString(c), 3, '0'), toInt32(x), toInt32(10 + 11 * (li - 1))), c >= 33 AND c < 96 AND off + k <= {n:UInt32}),
                   arrayMap(ch -> toUInt32(reinterpretAsUInt8(ch)), splitByString('', L)) AS cs,
                   arrayMap((sum_, w) -> 10 + sum_ - w, arrayCumSum(arrayMap(c -> if(c >= 33 AND c < 96, toInt32(dictGet('doom.dict_sbar', 'w', tuple('STCFN' || leftPad(toString(c), 3, '0')))), 4), cs)) AS sums,
                            arrayMap(c -> if(c >= 33 AND c < 96, toInt32(dictGet('doom.dict_sbar', 'w', tuple('STCFN' || leftPad(toString(c), 3, '0')))), 4), cs)),
                   arrayEnumerate(cs)))),
      lines, arrayEnumerate(lines), arrayMap(i -> arraySum(arrayMap(l -> length(l) + 1, arraySlice(lines, 1, i - 1))), arrayEnumerate(lines))))"""
FIN_TEXT = f"""SELECT pix, c FROM (
  SELECT 0 AS o, toUInt32(y * 320 + x) AS pix, dictGetUInt8('doom.dict_texel', 'c', dictGet('doom.dict_finbg', 'base', toUInt64({{e:UInt8}})) + (x % 64) * 64 + y % 64) AS c
  FROM (SELECT number % 320 AS x, intDiv(number, 320) AS y FROM numbers(64000))
  UNION ALL
  SELECT 1, pix, c FROM ({screen(FIN_GLYPHS, "SELECT splitByChar(char(10), upper(dictGet('doom.dict_dstr', 'text', 'E' || toString({e:UInt8}) || 'TEXT'))) AS lines")}))
ORDER BY o"""
# ending picture per episode (F_Drawer for Doom 1: credits, victory, the bunny, the end picture)
FIN_PIC = screen("[(multiIf({e:UInt8} = 1, 'CREDIT', {e:UInt8} = 2, 'VICTORY2', {e:UInt8} = 3, 'PFUB1', 'ENDPIC'), toInt32(0), toInt32(0))]", "SELECT 1")
TITLE = screen("[('TITLEPIC', toInt32(0), toInt32(0))]", "SELECT 1")
# Automap (AM_Drawer): lines of seen sectors in Doom's colours (with the computer map also the unseen ones, grey), the player arrow in white,
#   centred on the player, north up, {scale} map units per pixel. The background is left to the page (black).
AUTOMAP = """SELECT toUInt32(sy * {W:UInt16} + sx) AS pix, col AS c FROM (
  SELECT toInt32(round({W:UInt16} / 2 + (seg.1 + (seg.3 - seg.1) * k / n - px) / {scale:Float64})) AS sx,
         toInt32(round({H:UInt16} / 2 - (seg.2 + (seg.4 - seg.2) * k / n - py) / {scale:Float64})) AS sy, seg.5 AS col
  FROM (
    SELECT seg, toUInt32(ceil(greatest(abs(seg.3 - seg.1), abs(seg.4 - seg.2)) / {scale:Float64})) + 1 AS n, px, py FROM (
      SELECT arrayJoin(arrayConcat(
          arrayFilter(l -> l.5 != 255, arrayMap(l -> (l.1, l.2, l.3, l.4,
              toUInt8(multiIf(seen[l.5 + 1] = 1 OR seen[l.6 + 1] = 1, multiIf(l.7 IN (1, 4), 176, l.7 = 2, 64, l.7 = 3, 231, allmap, 96, 255), allmap AND l.7 != 5, 99, 255))),
            dictGet('doom.dict_amap', 'lines', M))),
          -- the player arrow (player_arrow in am_map.c, R = 8/7 x player radius), rotated by the view angle
          arrayMap(a -> (px + (a.1 * cos(pa) - a.2 * sin(pa)), py + (a.1 * sin(pa) + a.2 * cos(pa)),
                         px + (a.3 * cos(pa) - a.4 * sin(pa)), py + (a.3 * sin(pa) + a.4 * cos(pa)), toUInt8(209)),
            arrayMap(t -> (t.1 * 18.3, t.2 * 18.3, t.3 * 18.3, t.4 * 18.3),
              [(-0.875, 0, 1, 0), (1, 0, 0.5, 0.25), (1, 0, 0.5, -0.25), (-0.875, 0, -1.125, 0.125), (-0.875, 0, -1.125, -0.125),
               (-0.625, 0, -0.875, 0.125), (-0.625, 0, -0.875, -0.125)])))) AS seg, px, py
      FROM (SELECT toUInt64(joinGet('doom.player_live', 'map', s)) AS M, joinGet('doom.player_live', 'x', s) AS px, joinGet('doom.player_live', 'y', s) AS py,
                   joinGet('doom.player_live', 'angle', s) AS pa, joinGet('doom.player_live', 'seen', s) AS seen,
                   joinGet('doom.mon_live', 'pw', s)[5] > 0 AS allmap
            FROM (SELECT toUInt64({sess:UInt64}) AS s))))
  ARRAY JOIN range(n + 1) AS k)
WHERE sx BETWEEN 0 AND {W:UInt16} - 1 AND sy BETWEEN 0 AND {H:UInt16} - 1"""

# ── Menus (m_menu.c) and HUD messages, composed from the WAD's M_* graphics and the STCFN font onto a transparent 320×200 layer ──
def hu_text(lines, x0, y0, lh=8, center=False):   # glyph placements for text lines (uppercase HU font, 4-pixel gaps for other characters)
    ws = "arrayMap(c -> if(c >= 33 AND c < 96, toInt32(dictGet('doom.dict_sbar', 'w', tuple('STCFN' || leftPad(toString(c), 3, '0')))), 4), arrayMap(ch -> toUInt32(reinterpretAsUInt8(ch)), splitByString('', L)))"
    xs = f"if({1 if center else 0}, 160 - intDiv(arraySum({ws}), 2), {x0})"
    return (f"arrayFlatten(arrayMap((L, li) -> arrayMap(g -> g.1, arrayFilter(g -> g.2, arrayMap((c, x) -> "
            f"(('STCFN' || leftPad(toString(c), 3, '0'), toInt32({xs} + x), toInt32({y0} + {lh} * (li - 1))), c >= 33 AND c < 96), "
            f"arrayMap(ch -> toUInt32(reinterpretAsUInt8(ch)), splitByString('', L)), arrayMap((s_, w) -> s_ - w, arrayCumSum({ws}), {ws})))), "
            f"{lines}, arrayEnumerate({lines})))")
def thermo(x, y, width, dot):   # M_DrawThermo
    return (f"arrayConcat([('M_THERML', toInt32({x}), toInt32({y}))], arrayMap(i -> ('M_THERMM', toInt32({x} + 8 + 8 * i), toInt32({y})), range({width})), "
            f"[('M_THERMR', toInt32({x} + 8 + 8 * {width}), toInt32({y})), ('M_THERMO', toInt32({x} + 8 + 8 * ({dot})), toInt32({y}))])")
def mrow(names, x, y):   # menu items, LINEHEIGHT 16; '' = an empty line
    return "arrayFilter(t -> t.1 != '', [" + ", ".join(f"('{n}', toInt32({x}), toInt32({y + 16 * i}))" for i, n in enumerate(names)) + "])"
def skull(x, y):
    return f"[('M_SKULL' || toString(1 + {{skull:UInt8}} % 2), toInt32({x} - 32), toInt32({y} - 5 + 16 * {{cur:UInt8}}))]"
SLOTS = ("arrayFlatten(arrayMap(i -> arrayConcat([('M_LSLEFT', toInt32(72), toInt32(61 + 16 * i))], arrayMap(j -> ('M_LSCNTR', toInt32(80 + 8 * j), toInt32(61 + 16 * i)), range(24)), "
         "[('M_LSRGHT', toInt32(272), toInt32(61 + 16 * i))]), range(6)))")
MENU_PLS = f"""multiIf(
    {{menu:String}} = 'main', arrayConcat([('M_DOOM', toInt32(94), toInt32(2))], {mrow(['M_NGAME', 'M_OPTION', 'M_LOADG', 'M_SAVEG', 'M_RDTHIS', 'M_QUITG'], 97, 64)}, {skull(97, 64)}),
    {{menu:String}} = 'episode', arrayConcat([('M_EPISOD', toInt32(54), toInt32(38))], {mrow(['M_EPI1', 'M_EPI2', 'M_EPI3', 'M_EPI4'], 48, 63)}, {skull(48, 63)}),
    {{menu:String}} = 'skill', arrayConcat([('M_NEWG', toInt32(96), toInt32(14)), ('M_SKILL', toInt32(54), toInt32(38))],
                                          {mrow(['M_JKILL', 'M_ROUGH', 'M_HURT', 'M_ULTRA', 'M_NMARE'], 48, 63)}, {skull(48, 63)}),
    {{menu:String}} = 'options', arrayConcat([('M_OPTTTL', toInt32(108), toInt32(15))], {mrow(['M_ENDGAM', 'M_MESSG', 'M_DETAIL', 'M_SCRNSZ', '', 'M_MSENS', '', 'M_SVOL'], 60, 37)},
                                            [(if({{msgs:UInt8}} = 1, 'M_MSGON', 'M_MSGOFF'), toInt32(180), toInt32(53)), ('M_GDHIGH', toInt32(235), toInt32(69))],
                                            {thermo(60, 101, 9, 8)}, {thermo(60, 133, 10, 5)}, {skull(60, 37)}),
    {{menu:String}} = 'sound', arrayConcat([('M_SVOL', toInt32(60), toInt32(38))], {mrow(['M_SFXVOL', '', 'M_MUSVOL', ''], 80, 64)},
                                          {thermo(80, 80, 16, '{sfxv:UInt8}')}, {thermo(80, 112, 16, '{musv:UInt8}')}, {skull(80, 64)}),
    {{menu:String}} IN ('load', 'save'), arrayConcat([(if({{menu:String}} = 'load', 'M_LOADG', 'M_SAVEG'), toInt32(72), toInt32(28))], {SLOTS},
                                                    {hu_text("splitByChar(char(10), {slots:String})", 80, 54, 16)}, {skull(80, 54)}),
    {{menu:String}} = 'readthis', [('HELP1', toInt32(0), toInt32(0))],
    {{menu:String}} = 'quit', {hu_text("splitByChar(char(10), upper(dictGet('doom.dict_dstr', 'text', 'QUITMSG' || if({quit:UInt8} = 0, '', toString({quit:UInt8}))) || char(10) || char(10) || '(PRESS Y TO QUIT)'))", 0, "100 - 4 * length(lines_)", 8, True).replace('{lines}', 'lines_')},
    CAST([], 'Array(Tuple(String, Int32, Int32))'))"""
MENU_SQL = screen(MENU_PLS.replace("100 - 4 * length(lines_)", "100 - 4 * (length(splitByChar(char(10), dictGet('doom.dict_dstr', 'text', 'QUITMSG' || if({quit:UInt8} = 0, '', toString({quit:UInt8}))))) + 2)"), "SELECT 1")
HUDTEXT = screen(hu_text("splitByChar(char(10), upper({text:String}))", 0, 0, 8), "SELECT 1")
SAVES = {
 "save_pl": "INSERT INTO doom.saves_player SELECT {slot:String}, now64(3), * FROM doom.player_live WHERE session = {sess:UInt64}",
 "save_mon": "INSERT INTO doom.saves_mon SELECT {slot:String}, now64(3), * FROM doom.mon_live WHERE session = {sess:UInt64}",
 "load_pl": "INSERT INTO doom.player_live SELECT * EXCEPT (slot, saved_at) REPLACE (toUInt64({sess:UInt64}) AS session) FROM doom.saves_player WHERE slot = {slot:String} ORDER BY saved_at DESC LIMIT 1",
 "load_mon": "INSERT INTO doom.mon_live SELECT * EXCEPT (slot, saved_at) REPLACE (toUInt64({sess:UInt64}) AS session) FROM doom.saves_mon WHERE slot = {slot:String} ORDER BY saved_at DESC LIMIT 1",
 "saves": "SELECT slot, argMax(map, saved_at) AS map, max(saved_at) AS at FROM doom.saves_player WHERE startsWith(slot, {prefix:String}) GROUP BY slot ORDER BY slot",
}

OTHERS = {
 "new_game": new_game("{map:UInt8}", "M BETWEEN 1 AND 36"),
 # session past an exit → next map (the secret level after a secret exit). After the last map (E4M8) it is 0 → do nothing
 "next_level": new_game("if(joinGet('doom.player_live', 'exited', toUInt64({sess:UInt64})) = 2, "
                        "dictGet('doom.dict_mapinfo', 'secret_map', toUInt64(joinGet('doom.player_live', 'map', toUInt64({sess:UInt64})))), "
                        "dictGet('doom.dict_mapinfo', 'next_map', toUInt64(joinGet('doom.player_live', 'map', toUInt64({sess:UInt64})))))",
                        "M != 0 AND joinGet('doom.player_live', 'exited', session) != 0", "joinGet('doom.player_live', 'skill', toUInt64({sess:UInt64}))"),
 "maps": "SELECT map, name, next_map, secret_map, nsec, dictGet('doom.dict_dstr', 'text', 'HUSTR_' || name) AS title FROM doom.mapinfo ORDER BY map",
 "state": """SELECT joinGet('doom.player_live', 'tick', s) AS tick, round(joinGet('doom.player_live', 'x', s), 1) AS x,
       round(joinGet('doom.player_live', 'y', s), 1) AS y, joinGet('doom.player_live', 'z', s) AS z,
       positiveModulo(toInt64(round(joinGet('doom.player_live', 'angle', s) * 180 / pi())), 360) AS angle_deg,
       joinGet('doom.player_live', 'keys', s) AS keys, joinGet('doom.player_live', 'sector', s) AS sector,
       joinGet('doom.player_live', 'exited', s) AS exited, joinGet('doom.player_live', 'map', s) AS map,
       dictGet('doom.dict_mapinfo', 'name', toUInt64(map)) AS map_name, joinGet('doom.player_live', 'inv', s) AS inv,
       dictGet('doom.dict_dstr', 'text', 'HUSTR_' || map_name) AS title,
       -- items %: only Doom's MF_COUNTITEM things (bonuses, soulsphere, powerups), on this skill
       arrayCount(id -> dictGet('doom.dict_thing', 'type', toUInt64(map) * 65536 + id) IN (2013, 2014, 2015, 2022, 2023, 2024, 2025, 2026, 2045), joinGet('doom.player_live', 'picked', s)) AS items,
       arrayCount(it -> bitAnd(it.5, multiIf(joinGet('doom.player_live', 'skill', s) <= 2, 1, joinGet('doom.player_live', 'skill', s) = 3, 2, 4)) != 0
                        AND dictGet('doom.dict_thing', 'type', toUInt64(map) * 65536 + it.1) IN (2013, 2014, 2015, 2022, 2023, 2024, 2025, 2026, 2045), dictGet('doom.dict_map', 'items', toUInt64(map))) AS items_total,
       joinGet('doom.player_live', 'msg', s) AS msg, joinGet('doom.player_live', 'msg_tick', s) AS msg_tick,
       arraySum(arrayMap(m -> m.1 != 0, joinGet('doom.player_live', 'mv', s))) AS moving_sectors,
       round(hypot(joinGet('doom.player_live', 'momx', s), joinGet('doom.player_live', 'momy', s)), 2) AS speed,
       joinGet('doom.player_live', 'ts', s) AS ts,
       joinGet('doom.mon_live', 'health', s) AS health, joinGet('doom.mon_live', 'armor', s) AS armor,
       joinGet('doom.mon_live', 'wcur', s) AS wcur, dictGet('doom.dict_weapon', 'name', toUInt64(greatest(1, wcur))) AS weapon,
       if(dictGet('doom.dict_weapon', 'ammo_t', toUInt64(greatest(1, wcur))) = 0, -1,
          joinGet('doom.mon_live', 'ammo', s)[dictGet('doom.dict_weapon', 'ammo_t', toUInt64(greatest(1, wcur)))]) AS ammo,
       joinGet('doom.mon_live', 'ammo', s) AS ammo_all, joinGet('doom.mon_live', 'weapons', s) AS weapons,
       joinGet('doom.mon_live', 'kills', s) AS kills, arrayCount((t, st_) -> t != 2035 AND st_ != 5, dictGet('doom.dict_mon', 'types', toUInt64(map)), joinGet('doom.mon_live', 'ms', s)) AS monsters,
       joinGet('doom.player_live', 'skill', s) AS skill,
       joinGet('doom.mon_live', 'snd', s) AS snd, joinGet('doom.player_live', 'psnd', s) AS psnd,
       arrayCount(x -> x IN (1, 2, 3), joinGet('doom.mon_live', 'ms', s)) AS awake,
       joinGet('doom.mon_live', 'dead', s) AS dead, joinGet('doom.mon_live', 'cmsg', s) AS cmsg, joinGet('doom.mon_live', 'mtick', s) AS mtick,
       dateDiff('millisecond', joinGet('doom.mon_live', 'hurt_ts', s), now64(3)) AS hurt_ms,
       joinGet('doom.mon_live', 'pw', s) AS pw, joinGet('doom.mon_live', 'mtick', s) AS mtick,
       length(joinGet('doom.mon_live', 'secrets', s)) AS secrets,
       arrayExists(l -> l.2 > joinGet('doom.player_live', 'mdseen', s), joinGet('doom.mon_live', 'mdoor', s)) OR joinGet('doom.mon_live', 'boss', s) > 0 AS pending, dictGet('doom.dict_mapstat', 'secrets', toUInt64(map)) AS secrets_total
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
 "palettes": "SELECT r, g, b FROM doom.palettes ORDER BY pal, idx",
 # sound effects: DMX lumps (format 3: rate, sample count, 16 padding bytes on each side, unsigned 8-bit PCM)
 # music: Freedoom's D_* lumps are standard MIDI files; the page is the 'sound card' that plays them (Doom also handed MIDI to the card)
 "music": "SELECT data FROM doom.lumps WHERE name = 'D_' || upper({song:String}) ORDER BY idx DESC LIMIT 1",
 "sfx": "SELECT name, reinterpretAsUInt16(substring(data, 3, 2)) AS rate, substring(data, 25, greatest(0, toInt64(reinterpretAsUInt32(substring(data, 5, 4))) - 32)) AS pcm FROM doom.lumps WHERE name LIKE 'DS%' AND size > 8",
 "automap": AUTOMAP, "menu": MENU_SQL, "hudtext": HUDTEXT, **SAVES,
 "wi_stats": WI_STATS, "wi_enter": WI_ENTER, "finale_text": FIN_TEXT, "finale_pic": FIN_PIC, "title": TITLE,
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
         "render": open('' + ROOT + 'sql/programs/render.sql').read()}
progs.update(OTHERS)

def write():
  out = ["-- 10: programs table (generated by gen/gen_programs.py). The web client fetches these SQL texts and runs them with new parameters.",
         "DROP TABLE IF EXISTS programs;",
         "CREATE TABLE programs (name String, sql String) ENGINE = MergeTree ORDER BY name;"]
  for k, v in progs.items():
      out.append(f"INSERT INTO programs SELECT '{k}', {lit(strip(v))};")
  open('' + ROOT + 'sql/10_programs.sql', 'w').write("\n".join(out) + "\n")
  print("ok", list(progs))

if __name__ == '__main__':
    write()
