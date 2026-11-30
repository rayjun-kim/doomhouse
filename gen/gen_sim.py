#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Generator for sql/15_sim.sql — the v0.2 Event-Driven Predictive Execution Engine (tables + programs).

v0.1 ran two INSERT … SELECT tick programs (player tick, combat tick) many times a second, each paying ClickHouse's
query analysis and planning (60–120 ms) for a few tics of game time. v0.2 runs ONE query per input event:

  predict  = arrayFold over N tics of a single, deterministic state transition (player tick + combat tick, 1 tic each),
             producing a snapshot of the whole game state for every tic → N+1 rows in doom.sim_tl (a ring buffer).

The state transition is built from the SAME expression helpers as the v0.1 programs (gen_programs.py: collision, line
specials, sector state machine, monster AI, missiles, weapons), so the game rules are unchanged. What differs:

  * one tic per step (dt = 1), player then monsters, like Doom's P_Ticker (players first, then thinkers)
  * the clock is the simulation tick, not the server's: every timestamp that v0.1 took from now64(3) is
    SIMNOW = toDateTime64(tick / 35, 3), so the same state + the same input always gives the same result
  * the v0.1 'subquery layers' are nested lambda bindings (arrayMap(name -> body, [expr])[1]), because a fold body
    is one expression. Names bound in an outer lambda stay visible inside, so nothing is copied from layer to layer.

Rolling window: the web page asks for a new window when the input changes (an 'event') or before the buffer runs out.
Every window starts from a confirmed tick T (a snapshot already in the ring, or the live tables after new game / load /
next map) and always covers the full N tics: T … T+N. Rows carry their generation; a window whose generation is no longer
the newest (doom.sim_head) writes nothing, so a late, outdated query can never overwrite a newer prediction.
"""
import os, re, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gen_programs as G
from gen_programs import (key16, d2, blocked, stand_z, crossed, side, open_path, bind, SECTOR, MONSTER, MON, MISALL,
                          MIS_MDMG, MIS_PDMG, MIS_MATK, sight, wall_hit, rnd, FXT, DRT, MIS0, MSPEED, NONE, ACT, F, HEIGHT)

ROOT = G.ROOT
RING = 1024           # timeline ring slots per session (tick % RING). Must exceed the largest window plus what the page keeps behind.
MAXN = 400            # largest prediction window accepted (the console allows 1–400; default 35)
SIMNOW_OF = lambda t: f"toDateTime64(({t}) / 35, 3)"

# ── unified state: the v0.1 player row (player_live) followed by the v0.1 combat row (mon_live) ──
FX5 = "Array(Tuple(Float64, Float64, Float64, UInt8, DateTime64(3)))"
SND = "Array(Tuple(UInt64, String, Float64, Float64))"
PLAYER = [  # (column, type, name it is bound to inside the step)
    ("map", "UInt8", "omap"), ("tick", "UInt64", "otick"), ("x", "Float64", "ox"), ("y", "Float64", "oy"), ("z", "Float64", "oz"),
    ("angle", "Float64", "oangle"), ("momx", "Float64", "omx"), ("momy", "Float64", "omy"), ("keys", "UInt16", "okeys"),
    ("prev_keys", "UInt16", "p_prev_keys"), ("sector", "UInt64", "osec"), ("exited", "UInt8", "ex0"), ("ts", "DateTime64(3)", "p_ts"),
    ("fl", "Array(Float64)", "fl"), ("cl", "Array(Float64)", "cl"), ("mv", "Array(Tuple(UInt8, UInt16))", "mv"),
    ("mp", f"Array({ACT})", "mp"), ("inv", "UInt8", "inv"), ("used", "Array(UInt32)", "used"), ("picked", "Array(UInt32)", "picked"),
    ("msg", "String", "omsg"), ("msg_tick", "UInt64", "omsg_tick"), ("ext", "Float64", "p_ext"), ("quiet", "UInt8", "p_quiet"),
    ("lt", "Array(Tuple(UInt16, Int16))", "p_lt"), ("mdseen", "UInt64", "p_mdseen"), ("sw", "Array(Tuple(UInt32, UInt64, UInt8))", "p_sw"),
    ("skill", "UInt8", "p_skill"), ("psnd", SND, "p_psnd"), ("seen", "Array(UInt8)", "p_seen"), ("tfog", FX5, "p_tfog"), ("crush", "UInt8", "p_crush"),
]
MONST = [
    ("mtick", "UInt64", "omtick"), ("hp", "Array(Int32)", "hp"), ("mx", "Array(Float64)", "mx"), ("my", "Array(Float64)", "my"),
    ("msec", "Array(UInt32)", "msec"), ("ms", "Array(UInt8)", "ms"), ("mt", "Array(Int16)", "mt"), ("health", "Int16", "health"),
    ("armor", "Int16", "armor"), ("ammo", "Array(Int16)", "m_ammo"), ("weapons", "UInt16", "weapons"), ("wcur", "UInt8", "wcur"),
    ("wcd", "Int16", "wcd"), ("pseen", "UInt32", "pseen"), ("kills", "UInt16", "kills"), ("dead", "UInt8", "dead0"),
    ("fire_ts", "DateTime64(3)", "fire_ts"), ("hurt_ts", "DateTime64(3)", "hurt_ts"), ("calm", "UInt8", "m_calm"), ("cmsg", "String", "m_cmsg"),
    ("fx", FX5, "fx0"), ("drops", "Array(Tuple(Float64, Float64, UInt32, UInt8))", "drops0"),
    ("mis", "Array(Tuple(Float64, Float64, Float64, Float64, Float64, UInt8, UInt16, UInt8, DateTime64(3)))", "mis0"),
    ("pw", "Array(UInt64)", "m_pw"), ("secrets", "Array(UInt32)", "sec0"), ("mtg", "Array(UInt16)", "m_mtg"),
    ("mpd", "Array(Tuple(UInt16, UInt16, Int32))", "mpd0"), ("mdoor", "Array(Tuple(UInt32, UInt64))", "mdoor0"), ("boss", "UInt8", "boss0"),
    ("snd", SND, "snd0"),
]
FIELDS = PLAYER + MONST
STATE_T = "Tuple(" + ", ".join(t for _, t, _ in FIELDS) + ")"
assert len({c for c, _, _ in FIELDS}) == len(FIELDS)


def let(binds, body):
    """bind several names at once (all evaluated in the enclosing scope): arrayMap((a, b) -> body, [ea], [eb])[1]"""
    names = ", ".join(n for n, _ in binds)
    return f"arrayMap(({names}) ->\n {body},\n " + ", ".join(f"[{e}]" for _, e in binds) + ")[1]"


def chain(groups, body):
    """groups evaluated one after another (a later group may use names of an earlier one)"""
    for g in reversed(groups):
        body = let(g, body)
    return body


NOWFIX = lambda s: s.replace("now64(3)", "SIMNOW")

# ── the tic: two chains side by side ──
# ClickHouse analyses nested lambdas in time that grows with the square of the nesting depth (measured: 60 nested bindings
# 249 ms vs the same expressions flat 14 ms), so the step is kept shallow:
#   * the player chain and the combat chain are siblings (both start from the state of the previous tic), like v0.1 where the
#     player tick and the combat tick run concurrently and each reads the other's last row;
#   * independent bindings share one level; cheap one-use values are inlined.
# Unpack level: every state field plus the per-tic constants (one lambda level for all of them).
EXTRA = [  # (name, expression over the state tuple S)
    ("dt", "toUInt8(1)"), ("dtf", "1."), ("tick", "S.2 + 1"), ("SIMNOW", SIMNOW_OF("S.2 + 1")),
    ("keys", "if(S.{dead} = 1, toUInt16(0), toUInt16(KIN))"),
    # the combat chain's view of the player: the previous tic's player row
    ("px", "S.3"), ("py", "S.4"), ("pz", "S.5"), ("pa", "S.6"), ("psec", "S.11"),
    ("mtick", "S.{mtick} + 1"), ("fire", "bitTest(KIN, 8)"), ("wreq", "WREQ"),
    ("VIS", "dictGet('doom.dict_vis', 'vis', M * 65536 + S.11)"),
    ("pw0", "if(length(S.{pw}) = 6, S.{pw}, [0, 0, 0, 0, 0, 0])"),
    ("mtg0", "if(length(S.{mtg}) = length(types), S.{mtg}, arrayMap(x -> toUInt16(0), types))"),
    ("ammo", "if(length(S.{ammo}) = 4, S.{ammo}, CAST([50, 0, 0, 0], 'Array(Int16)'))"),
]
_IDX = {c: i + 1 for i, (c, _, _) in enumerate(FIELDS)}
EXTRA = [(n, e.format(**_IDX)) for n, e in EXTRA]

PLAYER_GROUPS = [
    [("use_edge", "bitTest(keys, 7) AND NOT bitTest(okeys, 7)"),
     ("fwd", "(toInt8(bitTest(keys, 0)) - toInt8(bitTest(keys, 1))) * if(bitTest(keys, 6), 1.5625, 0.78125)"),
     ("side", "(toInt8(bitTest(keys, 4)) - toInt8(bitTest(keys, 5))) * if(bitTest(keys, 6), 1.25, 0.75)"),
     ("angle", "oangle + (toInt8(bitTest(keys, 2)) - toInt8(bitTest(keys, 3))) * if(bitTest(keys, 6), 0.1227, 0.0614) * dtf")],
    # A) one tic of thrust + friction (v0.1's closed form with dt = 1: gsum = glast = 1)
    [("tx", "fwd * cos(angle) - side * sin(angle)"), ("ty", "fwd * sin(angle) + side * cos(angle)")],
    [("cands", f"""[(ox + greatest(-30, least(30, omx + tx)), oy + greatest(-30, least(30, omy + ty))),
                 (ox + greatest(-30, least(30, omx + tx)), oy), (ox, oy + greatest(-30, least(30, omy + ty))), (ox, oy)]"""),
     ("cmom", f"""[({F} * greatest(-30, least(30, omx + tx)), {F} * greatest(-30, least(30, omy + ty))),
                 ({F} * greatest(-30, least(30, omx + tx)), 0.), (0., {F} * greatest(-30, least(30, omy + ty))), (0., 0.)]""")],
    # B) collision: first unblocked candidate
    [("sel", bind('k', f"if(ex0 > 0, 4, arrayFirstIndex(b -> NOT b, arrayPushBack(arrayMap(c -> {blocked('c')}, arrayResize(cands, 3)), false)))",
                  "(cands[k].1, cands[k].2, cmom[k].1, cmom[k].2)"))],
    [("nx", "sel.1"), ("ny", "sel.2"),
     ("momx", "if(abs(sel.3) + abs(sel.4) < 0.0625 AND bitAnd(keys, 51) = 0, 0, sel.3)"),
     ("momy", "if(abs(sel.3) + abs(sel.4) < 0.0625 AND bitAnd(keys, 51) = 0, 0, sel.4)")],
    # C) sector, item pickup, trigger candidates
    [("nsec", bind('cell', f"dictGet('doom.dict_fine', ('sector', 'lines'), {key16('nx', 'ny')})",
                   f"if(empty(cell.2), cell.1, toUInt64(arraySort(arrayMap(l -> ({d2('nx', 'ny', 'l')}, if(l.3 * (ny - l.2) - l.4 * (nx - l.1) < 0, l.6, l.7)), cell.2))[1].2 - 1))")),
     ("got", """arrayFilter(it -> abs(it.2 - nx) < 36 AND abs(it.3 - ny) < 36 AND NOT has(picked, it.1)
                       AND bitAnd(it.5, multiIf(p_skill <= 2, 1, p_skill = 3, 2, 4)) != 0, dictGet('doom.dict_map', 'items', M))"""),
     ("tli", f"""arrayMap(t -> (t.1, t.2, t.3, dictGet('doom.dict_trig', ('trig', 'once', 'keyreq', 'special_kind', 'dsec'), M * 65536 + t.1)),
            arrayConcat(
              arrayMap(l -> (l.1, toUInt8(dictGet('doom.dict_trig', 'trig', M * 65536 + l.1) = 1), true),
                       arrayFilter(l -> l.2 > p_mdseen
                                        AND (dictGet('doom.dict_trig', 'trig', M * 65536 + l.1) = 1 OR mv[dictGet('doom.dict_trig', 'acts', M * 65536 + l.1)[1].1].1 = 0),
                                   mdoor0)),
              if(boss0 = 1 AND NOT has(used, 65535), [(toUInt32(65535), toUInt8(1), true)], []),
              {bind('ul', f"if(use_edge, dictGetUInt32('doom.dict_use', 'line', (M * 16777216 + toUInt64(greatest(0, floor((nx - X0) / 8))) + toUInt64(greatest(0, floor((ny - Y0) / 8))) * NX8) * 64 + toUInt64(positiveModulo(toInt64(round(angle / (2 * pi()) * 64)), 64))), {NONE})",
                    f"if(ul != {NONE}, [(ul, toUInt8(0), true)], [])")},
              arrayMap(w -> (w.1, toUInt8(1), {side('ox', 'oy', 'w')} < 0), arrayFilter(w -> {crossed('w')},
                arrayDistinct(arrayConcat(dictGet('doom.dict_fine', 'walk', {key16('ox', 'oy')}),
                                          dictGet('doom.dict_fine', 'walk', {key16('(ox + nx) / 2', '(oy + ny) / 2')}),
                                          dictGet('doom.dict_fine', 'walk', {key16('nx', 'ny')})))))))""")],
    [("npicked", "arrayConcat(picked, arrayMap(it -> it.1, got))"),
     ("ninv", "toUInt8(bitOr(inv, arrayFold((acc, it) -> bitOr(acc, it.4), got, toUInt8(0))))")],
    # D) trigger checks → actions, teleport, exit, switches, lights, key messages
    [("vt", """arrayFilter(t -> (t.4.1 = 1) = (t.2 = 1) AND NOT (t.4.2 = 1 AND has(used, t.1))
                         AND (t.4.3 = 0 OR bitAnd(ninv, t.4.3) != 0) AND (t.4.4 != 1 OR (t.3 AND t.4.5 > 0)), tli)"""),
     ("dk", bind('u', 'tli[1]', 'if(u.2 = 0 AND u.4.1 != 1 AND u.4.3 != 0 AND bitAnd(ninv, u.4.3) = 0, u.4.3, 0)'))],
    [("acts", "arrayFlatten(arrayMap(t -> dictGet('doom.dict_trig', 'acts', M * 65536 + t.1), vt))"),
     ("ti", "arrayFirstIndex(t -> t.4.4 = 1, vt)"),
     ("ex", "if(ex0 > 0, ex0, greatest(if(boss0 = 2, 1, 0), arrayMax(arrayPushBack(arrayMap(t -> if(t.4.4 IN (2, 3), t.4.4 - 1, 0), vt), 0))))"),
     ("nused", "arrayConcat(used, arrayMap(t -> t.1, arrayFilter(t -> t.4.2 = 1, vt)))"),
     ("nsw", """arrayConcat(arrayFilter(w -> (w.3 = 1 OR tick - w.2 < 35) AND NOT has(arrayMap(t -> t.1, vt), w.1), p_sw),
                    arrayMap(t -> (toUInt32(t.1), toUInt64(tick), toUInt8(t.4.2)), arrayFilter(t -> t.4.1 IN (2, 4), vt)))"""),
     ("nlt", bind('nl', "arrayFlatten(arrayMap(t -> dictGet('doom.dict_trig', 'lights', M * 65536 + t.1), vt))",
                  "arrayConcat(arrayFilter(o -> NOT has(arrayMap(n -> n.1, nl), o.1), p_lt), nl)")),
     ("nmsg", bind('u', 'tli[1]', """multiIf(dk != 0, dictGet('doom.dict_dstr', 'text', 'PD_' || multiIf(dk = 1, 'BLUE', dk = 2, 'YELLOW', 'RED') || if(u.4.1 = 3, 'K', 'O')),
              length(npicked) > length(picked), dictGet('doom.dict_itemfx', 'msg', dictGet('doom.dict_thing', 'type', M * 65536 + npicked[-1])), '')"""))],
    # D2) teleport result, fired actions per active sector
    [("dst", "dictGet('doom.dict_trig', ('dx', 'dy', 'da'), M * 65536 + vt[ti].1)"),
     ("pev", """arrayConcat(arrayMap(t -> (if(t.4.4 IN (2, 3), 'DSSWTCHX', 'DSSWTCHN'), nx, ny), arrayFilter(t -> t.4.1 IN (2, 4), vt)),
                    if(ti > 0, [('DSTELEPT', nx, ny)], []),
                    arrayMap(id -> (multiIf(dictGet('doom.dict_thing', 'type', M * 65536 + id) AS ty IN (2001, 2002, 2003, 2004, 2005, 2006), 'DSWPNUP',
                                            ty IN (2013, 2022, 2023, 2024, 2025, 2026, 2045), 'DSGETPOW', 'DSITEMUP'), nx, ny), arraySlice(npicked, length(picked) + 1)))"""),
     ("hv", "arrayMap(a -> arrayFirstIndex(x -> x.1 = a, acts), arrayEnumerate(mv))"),
     ("fsec", "if(ti > 0, vt[ti].4.5, nsec)")],
    [("fx", "if(ti > 0, dst.1, nx)"), ("fy", "if(ti > 0, dst.2, ny)"), ("fa", "if(ti > 0, dst.3, angle)"),
     ("fmx", "if(ti > 0, 0., momx)"), ("fmy", "if(ti > 0, 0., momy)"),
     ("ntfog", """if(ti > 0, [(nx, ny, fl[nsec + 1] + 0., toUInt8(3), SIMNOW), (dst.1 + 20 * cos(dst.3), dst.2 + 20 * sin(dst.3), fl[vt[ti].4.5 + 1] + 0., toUInt8(3), SIMNOW)],
         arrayFilter(e -> dateDiff('millisecond', e.5, SIMNOW) < 1710, p_tfog))"""),
     # E) active sectors (doors, lifts, floors, ceilings, crushers, stairs), one tic
     ("res", "arrayMap((m, h, p, sec, f, c) -> " + SECTOR.replace("pfl", "fl[fsec + 1]") +
             ", mv, hv, mp, dictGet('doom.dict_map', 'actsec', M), arrayMap(s -> fl[s + 1], dictGet('doom.dict_map', 'actsec', M)), arrayMap(s -> cl[s + 1], dictGet('doom.dict_map', 'actsec', M)))")],
    # F) new sector heights
    [("fl2", "arrayMap((v, a) -> if(a > 0, res[a].1, v), fl, dictGet('doom.dict_map', 'actmap', M))"),
     ("cl2", "arrayMap((v, a) -> if(a > 0, res[a].2, v), cl, dictGet('doom.dict_map', 'actmap', M))"),
     ("ext", f"if({open_path(4)}, 4., 0.)")],
]
assert SECTOR.count("pfl") == 1
PSND = bind('sn', """arrayConcat(pev, arrayFilter(e -> e.1 != '', arrayMap((r, m0, a) -> arrayMap(ph -> (multiIf(
            r.4.10 IN (1, 2) AND ph IN (1, 3) AND ph != m0.1, if(if(ph = 1, r.4.3, r.4.5) > r.2, if(r.4.6 >= 8, 'DSBDOPN', 'DSDOROPN'), if(r.4.6 >= 8, 'DSBDCLS', 'DSDORCLS')),
            r.4.10 = 3 AND ph IN (1, 3) AND ph != m0.1, 'DSPSTART', r.4.10 = 3 AND ph IN (0, 2) AND m0.1 IN (1, 3), 'DSPSTOP',
            r.4.10 IN (4, 5) AND ph IN (1, 3) AND (ph != m0.1 OR intDiv(tick, 8) != intDiv(tick - dt, 8)), 'DSSTNMOV',
            r.4.10 = 4 AND ph = 0 AND m0.1 IN (1, 3), 'DSPSTOP', ''),
          dictGet('doom.dict_actxy', 'xy', M)[a].1, dictGet('doom.dict_actxy', 'xy', M)[a].2), [r.3.1])[1], res, mv, arrayEnumerate(res))))""",
    "arraySlice(arrayConcat(p_psnd, arrayMap((e, k) -> (tick * 64 + k, e.1, e.2, e.3), sn, arrayEnumerate(sn))), -24)")
# the new player row, in PLAYER order
NEW_PLAYER = ["omap", "tick", "fx", "fy", stand_z('fx', 'fy', 'fsec', 'fl2'), "fa", "fmx", "fmy", "keys", "okeys", "fsec", "ex", "SIMNOW",
              "fl2", "cl2", "arrayMap(r -> r.3, res)", "arrayMap(r -> r.4, res)",
              "ninv", "nused", "npicked", "if(nmsg != '', nmsg, omsg)", "if(nmsg != '', tick, omsg_tick)", "ext",
              f"toUInt8(dictGetUInt8('doom.dict_fine', 'calm', {key16('fx', 'fy')}) = 1 AND arrayAll(r -> r.3.1 = 0, res) AND ex = 0)",
              "nlt", "greatest(p_mdseen, arrayMax(arrayPushBack(arrayMap(l -> l.2, mdoor0), toUInt64(0))))", "nsw", "p_skill", PSND,
              "arrayMap((a, v) -> toUInt8(a OR v), if(length(p_seen) = length(dictGet('doom.dict_vis', 'vis', M * 65536 + fsec)), p_seen, arrayMap(v -> toUInt8(0), dictGet('doom.dict_vis', 'vis', M * 65536 + fsec))), dictGet('doom.dict_vis', 'vis', M * 65536 + fsec))",
              "ntfog", "toUInt8(cl2[fsec + 1] - fl2[fsec + 1] < 56)"]

# Monster state machine (v0.1 MONSTER in gen_programs.py) with independent bindings grouped: 7 levels instead of 14. Same expressions.
TI = "(i * 256 + tk)"
MONSTER7_GROUPS = [
    [("md", "dictGet('doom.dict_mtype', ('radius', 'speed', 'pain', 'atk', 'dmin', 'dmax', 'pellets', 'windup', 'cool', 'fly'), t)"),
     ("tg", "toUInt16(multiIf(atk > 0 AND atk != i AND hp2[atk] > 0, atk, tg0 > 0 AND hp2[tg0] > 0, tg0, 0))")],
    [("tp", "if(tg > 0, (mx[tg], my[tg]), (px, py))"),
     ("s1", f"""multiIf(s = 5, 5, s = 4 AND skill = 5 AND t NOT IN (2035) AND tm <= 0 AND {rnd(TI, 15)} < 0.05, 0, s = 4, 4, h <= 0, 4, ((i = tgt AND tk = 0) OR hm OR atk > 0) AND {rnd(TI, 1)} * 256 < md.3, 3,
                        s = 0 AND ((L AND ((px - x) * cos(ang) + (py - y) * sin(ang) >= 0 OR d <= 64)) OR (fired AND d < 1200 AND (amb = 0 OR L))
                                   OR (i = tgt AND tk = 0) OR hm OR atk > 0), 1, s)""")],
    [("dT", "if(tg > 0, hypot(tp.1 - x, tp.2 - y), d)"),
     ("tm1", "if(s1 != s, multiIf(s1 = 3, 8, s1 = 1, 15, s1 = 4, 420, 0), tm - 1)")],
    [("LT", "if(tg > 0, dT < 1024, L)"), ("shoot", "s1 = 2 AND tm1 <= 0")],
    [("atk_go", f"""s1 = 1 AND tm1 <= 0 AND LT AND md.4 != 0 AND (md.4 != 2 OR dT < md.1 + 50 OR t = 3006)
                       AND {rnd(TI, 2)} < 0.07 * if(md.4 = 2 AND t != 3006, 1, (256 - least(200, greatest(0, dT - 64 - if(md.4 = 1, 128, 0)) / if(t IN (7, 16), 2, 1))) / 256)"""),
     ("mv0", f"""multiIf(shoot AND t = 3006,
                 arrayMap(c -> if(dictGet('doom.dict_fine', 'sector', {key16('c.1', 'c.2')}) = 65535, (x, y), c),
                          [(x + (tp.1 - x) / greatest(dT, 1) * least(160., greatest(0., dT - md.1 - 16)), y + (tp.2 - y) / greatest(dT, 1) * least(160., greatest(0., dT - md.1 - 16)))])[1],
               s1 = 1 AND dT > md.1 + 30,
                 arrayMap(st -> arrayFirst(c -> NOT {G.mon_blocked('c.1', 'c.2', 'x', 'y', 'md.1', 'md.10', 'sec')}
                     AND NOT arrayExists((ox, oy, oh, ot, oj) -> oj != i AND oh > 0
                           AND abs(ox - c.1) < md.1 + rads[oj] AND abs(oy - c.2) < md.1 + rads[oj]
                           AND NOT (abs(ox - x) < md.1 + rads[oj] AND abs(oy - y) < md.1 + rads[oj]),
                         mx, my, hp2, types, arrayEnumerate(mx)),
                     [(x + (tp.1 - x) / dT * st, y + (tp.2 - y) / dT * st), (x + (tp.1 - x) / dT * st, y), (x, y + (tp.2 - y) / dT * st), (x, y)]),
                   [md.2])[1], (x, y))"""),
     ("blk", f"""if(shoot AND tg = 0 AND md.4 = 1, arrayMin(arrayPushBack(arrayMap((ox, oy, oh, ot, oj) ->
                         arrayMap(c -> if(oj != i AND oh > 0 AND c > 0 AND c < 1 AND pow(ox - x - (px - x) * c, 2) + pow(oy - y - (py - y) * c, 2) < pow(rads[oj], 2),
                                          (c, toUInt16(oj)), (2., toUInt16(0))),
                                  [((ox - x) * (px - x) + (oy - y) * (py - y)) / greatest(1., d * d)])[1], mx, my, hp2, types, arrayEnumerate(mx)), (2., toUInt16(0)))).2,
                         toUInt16(0))""")],
    [("mv", f"""arrayMap(tl -> if(tl.3 = 0 AND tl.4 = 0, mv0, (tl.5, tl.6)), [arrayFirst(l -> {G.seg_cross('x', 'y', 'mv0.1', 'mv0.2', 'l')}
                       AND l.3 * (y - l.2) - l.4 * (x - l.1) < 0, dictGet('doom.dict_mtele', 'lines', M))])[1]"""),
     ("dmg", f"""if(shoot AND LT AND NOT (md.4 = 3 AND dT >= md.1 + 50) AND NOT (t = 3006 AND dT > 160 + md.1 + 16),
                                toInt32(arraySum(arrayMap(k -> if(multiIf(md.4 IN (2, 3) OR tg > 0, true,
                                  {rnd(TI + ' * 8 + k', 5)} < 1 - pow(1 - least(1, atan(16 / greatest(d, 1)) * if(pw1[3] > mtick, 0.5, 1) / (2 * pi()) * 4096 / 256), 2)),
                                  md.5 + {rnd(TI + ' * 8 + k', 4)} * (md.6 - md.5), 0), range(md.7)))), 0)""")],
    [("use", f"""if(s1 != 1 AND NOT shoot, toUInt32(0), greatest(
                       arrayFirst(l -> {G.seg_cross('x', 'y', 'mv.1', 'mv.2', 'l')}, dictGet('doom.dict_muse', 'walks', M)).5,
                       if(mv0.1 = x AND mv0.2 = y AND dT > md.1 + 30,
                          arrayFirst(l -> {d2('x', 'y', 'l')} < pow(md.1 + 24, 2), dictGet('doom.dict_muse', 'doors', M)).5, toUInt32(0))))""")],
]
MONSTER7_FINAL = f"""CAST((if(s = 4 AND s1 = 0, dictGetInt32('doom.dict_mtype', 'hp', t), h),
                       if(s = 4 AND s1 = 0, dictGet('doom.dict_mon', 'xs', M)[i], mv.1), if(s = 4 AND s1 = 0, dictGet('doom.dict_mon', 'ys', M)[i], mv.2),
                       toUInt32(multiIf(s = 4 AND s1 = 0, dictGet('doom.dict_mon', 'secs', M)[i], mv.1 = x AND mv.2 = y, sec, if(dictGet('doom.dict_fine', 'sector', {key16('mv.1', 'mv.2')}) = 65535, sec,
                                                                  dictGet('doom.dict_fine', 'sector', {key16('mv.1', 'mv.2')})))),
                       toUInt8(multiIf(atk_go, 2, shoot, 1, s1 = 3 AND tm1 <= 0, 1, s1)),
                       toInt16(multiIf(atk_go, intDiv(md.8, if(skill = 5, 2, 1)), shoot, intDiv(md.9, if(skill = 5, 2, 1)), s1 = 3 AND tm1 <= 0, 0, greatest(-100, tm1))),
                       if(tg = 0 AND blk = 0, dmg, 0), toUInt8(s != 4 AND s1 = 4), toUInt8(shoot AND LT AND md.4 = 3 AND dT >= md.1 + 50),
                       tg, if(tg > 0, tg, blk), if(tg > 0 OR blk > 0, dmg, 0), use, tp.1, tp.2,
                       toUInt8(multiIf(NOT shoot, 0, t = 3006, 1, md.4 = 2 OR (md.4 = 3 AND dT < md.1 + 50), 2, 1))), '{MON}')"""

# cheap one-use values are inlined instead of bound (each binding level costs analysis time that grows with the nesting depth)
_TM1 = "if(s1 != s, multiIf(s1 = 3, 8, s1 = 1, 15, s1 = 4, 420, 0), tm - 1)"
_INL = {"tm1": f"({_TM1})", "shoot": f"(s1 = 2 AND ({_TM1}) <= 0)", "LT": "if(tg > 0, dT < 1024, L)"}
def _inline(e):
    for k_, v_ in _INL.items():
        e = re.sub(rf"\b{k_}\b", v_, e)
    return e
_G = [[(n, _inline(e)) for n, e in g if n not in _INL] for g in MONSTER7_GROUPS]
MONSTER7 = chain([g for g in _G if g], _inline(MONSTER7_FINAL))

# one tic per monster (v0.1 folds dt tics; here dt = 1, so the state tuple of each monster is stepped once)
MONSTER_FOLD = ("arrayMap((i, t, h, x, y, sec, s, tm, d, L, hm, ang, amb, tg0, atk) -> arrayMap(tk -> " + MONSTER7 +
                ", [toUInt8(0)])[1], arrayEnumerate(types), types, hp2, mx, my, msec, ms, mt, arrayMap((x_, y_) -> hypot(px - x_, py - y_), mx, my), los, "
                "arrayMap((v, a) -> v > 0 AND a = 0, mo.2, mo.4), MANGS, MAMBS, mtg0, arrayMap((a, b) -> greatest(a, b), mo.4, pd.2))")

FIRED = "(wf.2 > 0)"
COMBAT_GROUPS = [
    # A) new item effects (from the previous tic's pickups) → weapon switch → distance and sight; aim geometry; last tic's monster-on-monster hits
    [("pseen2", "length(picked)"), ("pspec", "dictGet('doom.dict_sspec', 'special', M * 65536 + psec)"),
     ("dpick", "arrayFilter(d -> dead0 = 0 AND abs(d.1 - px) < 36 AND abs(d.2 - py) < 36, drops0)"),
     ("dkeep", "arrayFilter(d -> NOT (dead0 = 0 AND abs(d.1 - px) < 36 AND abs(d.2 - py) < 36), drops0)"),
     ("fx", """arrayMap(t -> dictGet('doom.dict_itemfx', ('hp', 'hpmax', 'armor', 'armormax', 'ammo', 'wbit', 'pw'),
                                  dictGet('doom.dict_thing', 'type', M * 65536 + t)), arraySlice(picked, pseen + 1))"""),
     ("dist", "arrayMap((x, y) -> sqrt(pow(x - px, 2) + pow(y - py, 2)), mx, my)"),
     ("al", "arrayMap((x, y) -> (x - px) * cos(pa) + (y - py) * sin(pa), mx, my)"),
     ("pp", "arrayMap((x, y) -> (y - py) * cos(pa) - (x - px) * sin(pa), mx, my)"),
     ("pd", """(arrayMap(j -> toInt32(arraySum(arrayMap(p -> if(p.1 = j, p.3, 0), mpd0))), arrayEnumerate(hp)),
           arrayMap(j -> arrayMax(arrayPushBack(arrayMap(p -> if(p.1 = j, p.2, toUInt16(0)), mpd0), toUInt16(0))), arrayEnumerate(hp)))""")],
    [("dshot", "arrayCount(d -> d.4 = 2, dpick)"),
     ("health1", "toInt16(if(dead0 = 1, health, arrayFold((v, f) -> toInt64(if(f.1 > 0, greatest(v, least(v + f.1, f.2)), v)), fx, toInt64(health))))"),
     ("armor1", "toInt16(arrayFold((v, f) -> toInt64(if(f.3 > 0, greatest(v, least(v + f.3, f.4)), v)), fx, toInt64(armor)))"),
     ("pw1", "arrayMap(k -> if(arrayExists(f -> f.7 = k, fx), mtick + [1050, 0, 2100, 2100, 0, 4200][k] + if(k IN (2, 5), 1, 0), pw0[k]), range(1, 7))"),
     ("los", f"arrayMap((x, y, h, d, ms_) -> h > 0 AND d < 2000 AND VIS[ms_ + 1] = 1 AND {sight('x', 'y', 'd')}, mx, my, hp, dist, msec)"),
     ("sec1", "if(pspec = 9 AND NOT has(sec0, toUInt32(psec)), arrayPushBack(sec0, toUInt32(psec)), sec0)"),
     ("cmsg1", "multiIf(arrayExists(d -> d.4 = 2, dpick), dictGet('doom.dict_itemfx', 'msg', toUInt64(2001)), notEmpty(dpick), dictGet('doom.dict_itemfx', 'msg', toUInt64(2007)), '')")],
    [("weapons1", "toUInt16(bitOr(arrayFold((v, f) -> toUInt64(bitOr(v, f.6)), fx, toUInt64(weapons)), if(dshot > 0, 8, 0)))"),
     ("wnew", """greatest(arrayMax(arrayPushBack(arrayMap(f -> if(f.6 > 0 AND bitAnd(weapons, f.6) = 0, toUInt8(log2(f.6)), toUInt8(0)), fx), toUInt8(0))),
                     toUInt8(if(dshot > 0 AND NOT bitTest(weapons, 3), 3, 0)))"""),
     ("fdmg", f"""toInt32((intDiv(mtick, 32) - intDiv(mtick - dt, 32)) * multiIf(dead0 = 1, 0, pspec = 5, 10, pspec = 7, 5, pspec IN (4, 16), 20, 0)
                    * if(pw1[4] > mtick AND NOT (pspec IN (4, 16) AND {rnd('0', 14)} < 5 / 256), 0, 1)
                    + if(dead0 = 0 AND p_crush = 1, 10 * (intDiv(mtick, 4) - intDiv(mtick - dt, 4)), 0))"""),
     # missiles: move, collide, explode → (per-missile results, damage per monster, damage to the player, monster that hit each monster)
     ("mo", bind('mr', NOWFIX(MISALL), f"(mr, {MIS_MDMG}, {MIS_PDMG}, {MIS_MATK})"))],
    [("ammo1", """arrayMap((a, k, cap, dr) -> toInt16(least(cap * if(bitTest(weapons1, 0), 2, 1), a + (arraySum(arrayMap(f -> f.5[k], fx)) + dr) * if(skill IN (1, 5), 2, 1))), ammo, [1, 2, 3, 4], [200, 50, 50, 300],
                     [5 * (length(dpick) - dshot), 4 * dshot, 0, 0])"""),
     ("wcur1", "toUInt8(multiIf(wreq > 0 AND bitTest(weapons1, wreq), wreq, wnew > 0, wnew, arrayExists(f -> f.7 = 2, fx), 1, wcur))")],
    [("wd", "dictGet('doom.dict_weapon', ('ammo_t', 'cost', 'dmin', 'dmax', 'pellets', 'spread', 'range', 'cool', 'delay'), toUInt64(wcur1))")],
    # B) shooting, Doom's psprite timing (one tic): (tics left in the sequence, shots, tic of the last shot)
    [("wf", """arrayFold((a, k) -> arrayMap(w1 -> (toInt32(greatest(0, w1 - 1)), toUInt32(a.2 + (w1 > 0 AND w1 = wd.8 - wd.9 AND dead0 = 0)),
                                            if(w1 > 0 AND w1 = wd.8 - wd.9, toInt32(k), a.3)),
                                     [if(a.1 = 0 AND fire AND dead0 = 0 AND (wd.1 = 0 OR ammo1[greatest(1, wd.1)] >= (a.2 + 1) * wd.2), toInt32(wd.8), a.1)])[1],
                  range(dt), (toInt32(greatest(0, wcd)), toUInt32(0), toInt32(-1)))""")],
    [("tgt", f"""if({FIRED} AND wcur1 NOT IN (5, 6, 7), arrayFirst(i -> los[i] AND al[i] > 0 AND al[i] < wd.7 + rads[i]
                              AND abs(pp[i]) < rads[i] + 6 + al[i] * wd.6,
                           arraySort(i -> al[i], arrayEnumerate(al))), 0)"""),
     ("shot", f"toInt32(arraySum(arrayMap(k -> wd.3 + {rnd('k', 9)} * (wd.4 - wd.3), range(wd.5 * wf.2))) * if(wcur1 = 1 AND pw1[2] > 0, 10, 1))")],
    [("hp2", """arrayMap((h, i, md, pdm, sc) -> if(i = tgt, h - shot, h) - md - pdm
                     - if(h > 0 AND cl[sc + 1] - fl[sc + 1] < 56, 10 * (intDiv(mtick, 4) - intDiv(mtick - dt, 4)), 0),
                 hp, arrayEnumerate(hp), mo.2, pd.1, msec)"""),
     ("fx2", f"""arraySlice(arrayConcat(arrayFilter(e -> dateDiff('millisecond', e.5, SIMNOW) < 1500, fx0),
            if({FIRED} AND tgt > 0, [{bind('br', "(rads[tgt] + 4) / greatest(dist[tgt], 1)",
                                          "(mx[tgt] + (px - mx[tgt]) * br, my[tgt] + (py - my[tgt]) * br, fl[msec[tgt] + 1] + 32., toUInt8(2), SIMNOW)")}], {FXT}),
            if({FIRED} AND tgt = 0 AND wcur1 IN (1, 2, 3, 4, 8),
               arrayMap(t -> (px + cos(pa) * (t - 4), py + sin(pa) * (t - 4), pz + 36., toUInt8(1), SIMNOW), arrayFilter(t -> t <= wd.7, [{wall_hit('wd.7')}])),
               {FXT})), -8)""")],
    # C) every monster's state machine, one tic
    [("res", MONSTER_FOLD.replace("fired", FIRED))],
    # D) damage to the player (skill 1 halves it, invulnerability blocks it)
    [("dmg_in", "if(pw1[1] > mtick, 0, intDiv(arraySum(arrayMap(r -> r.7, res)) + mo.3 + fdmg, if(skill = 1, 2, 1)))")],
]
ABSORB = "least(armor1, intDiv(dmg_in, 3))"

SND_COMBAT = bind('sn', """arrayFilter(e -> e.1 != '', arrayConcat(
         if(FIRED AND NOT (wcur1 = 1 AND tgt = 0), arrayMap(j -> (['DSPUNCH', 'DSPISTOL', 'DSSHOTGN', 'DSPISTOL', 'DSRLAUNC', 'DSPLASMA', 'DSBFG', if(tgt > 0, 'DSSAWHIT', 'DSSAWFUL')][wcur1], px, py,
                                                                   toInt32(greatest(0, wf.3 - (toInt32(wf.2) - 1 - toInt32(j)) * wd.8))), range(wf.2)), []),
         arrayMap((r, t, s0, i) -> arrayMap(ev -> (if(ev < 0, '', arrayElement(dictGet('doom.dict_msnd', 'names', toUInt64(t) * 8 + ev) AS ns,
                                                           1 + toUInt32(""" + rnd('i', 16) + """ * length(ns)))), r.2, r.3, toInt32(dt - 1)),
                                             [multiIf(r.8 = 1, 4, r.5 = 3 AND s0 != 3, 3, r.16 > 0, r.16, s0 = 0 AND r.5 = 1, 0, -1)])[1], res, types, ms, arrayEnumerate(res)),
         arrayMap(r -> (multiIf(r.6 = 4, 'DSBAREXP', r.6 = 6, 'DSRXPLOD', r.6 = 7, '', 'DSFIRXPL'), r.1, r.2, toInt32(dt - 1)), arrayFilter(r -> r.12 = 1, mo.1)),
         multiIf(dead0 = 0 AND health1 - dmg_in + ABSORB <= 0, [('DSPLDETH', px, py, toInt32(dt - 1))], dmg_in > 0 AND dead0 = 0, [('DSPLPAIN', px, py, toInt32(dt - 1))], []),
         if(cmsg1 != '', [(if(cmsg1 = dictGet('doom.dict_itemfx', 'msg', toUInt64(2001)), 'DSWPNUP', 'DSITEMUP'), px, py, toInt32(0))], [])))""".replace("FIRED", FIRED).replace("ABSORB", ABSORB),
    "arraySlice(arrayConcat(snd0, arrayMap((e, k) -> (toUInt64(greatest(0, toInt64(mtick) - dt + 1 + e.4)) * 64 + k, e.1, e.2, e.3), sn, arrayEnumerate(sn))), -24)")

MIS_NEW = ("arraySlice(arrayConcat(\n"
           "  arrayMap(r -> (r.1, r.2, r.3, r.4, r.5, r.6, r.7, r.8, r.9), arrayFilter(r -> r.13 = 0, mo.1)),\n"
           f"  if({FIRED} AND wcur1 IN (5, 6, 7), arrayMap(j -> (px, py, pz + 32., cos(pa) * {MSPEED}[wcur1 - 1], sin(pa) * {MSPEED}[wcur1 - 1], toUInt8(wcur1 - 1), toUInt16(0), toUInt8(0), SIMNOW), range(wf.2)), {MIS0}),\n"
           "  arrayFilter(m -> m.6 > 0, arrayMap((r, t, i) -> " + bind('mk', "toUInt8(multiIf(t = 2035, 7, t = 3001, 1, t = 3005, 2, t = 3003, 3, 4))",
             "if(r.9 = 1 OR (r.8 = 1 AND t = 2035), (r.2, r.3, fl[r.4 + 1] + if(mk = 7, 16., 32.), "
             "if(mk = 7, 0., cos(atan2(r.15 - r.3, r.14 - r.2) + if(pw1[3] > mtick AND r.10 = 0, (" + rnd('i', 12) + " - " + rnd('i', 13) + ") * 0.39, 0)) * if(skill = 5 AND mk <= 3, 20., " + MSPEED + "[mk])), "
             "if(mk = 7, 0., sin(atan2(r.15 - r.3, r.14 - r.2) + if(pw1[3] > mtick AND r.10 = 0, (" + rnd('i', 12) + " - " + rnd('i', 13) + ") * 0.39, 0)) * if(skill = 5 AND mk <= 3, 20., " + MSPEED + "[mk])), mk, toUInt16(i), toUInt8(if(mk = 7, 2, 0)), SIMNOW), "
             "(0., 0., 0., 0., 0., toUInt8(0), toUInt16(0), toUInt8(0), SIMNOW))") + ", res, types, arrayEnumerate(res)))), -32)")

NEW_MON = ["mtick", "arrayMap(r -> r.1, res)", "arrayMap(r -> r.2, res)", "arrayMap(r -> r.3, res)", "arrayMap(r -> r.4, res)",
           "arrayMap(r -> r.5, res)", "arrayMap(r -> r.6, res)",
           f"toInt16(if(dead0 = 1, health1, health1 - dmg_in + {ABSORB}))", f"toInt16(armor1 - {ABSORB})", "arrayMap((a, k) -> toInt16(if(FIRED AND k = wd.1, a - wf.2 * wd.2, a)), ammo1, [1, 2, 3, 4])",
           "weapons1", "wcur1", "toInt16(wf.1)", "pseen2",
           "toUInt16(kills + arrayCount((r, t) -> r.8 = 1 AND t != 2035, res, types))",
           f"toUInt8(dead0 = 1 OR health1 - dmg_in + {ABSORB} <= 0)", "if(FIRED, SIMNOW, fire_ts)", "if(dmg_in > 0, SIMNOW, hurt_ts)",
           """toUInt8(NOT arrayExists(r -> r.5 IN (1, 2, 3) OR r.8 = 1, res) AND NOT FIRED AND wf.1 = 0 AND NOT arrayExists(d -> abs(d.1 - px) < 160 AND abs(d.2 - py) < 160, dkeep)
               AND NOT arrayExists(r -> r.8 IN (0, 2) AND r.13 = 0, mo.1))""",
           "cmsg1",
           "arraySlice(arrayConcat(fx2, arrayMap(r -> (r.2, r.3, fl[r.4 + 1] + 0., toUInt8(3), SIMNOW), arrayFilter((r, s0) -> s0 = 4 AND r.5 = 0, res, ms))), -8)",
           "arraySlice(arrayConcat(dkeep, arrayFilter(d -> d.4 > 0, arrayMap((r, t) -> (r.2, r.3, r.4, toUInt8(multiIf(r.8 = 1 AND t = 3004, 1, r.8 = 1 AND t = 9, 2, 0))), res, types))), -64)",
           MIS_NEW, "pw1", "sec1", "arrayMap(r -> r.10, res)",
           "arrayFilter(p -> p.1 > 0 AND p.3 > 0, arrayMap((r, i) -> (r.11, toUInt16(i), r.12), res, arrayEnumerate(res)))",
           "arraySlice(arrayConcat(mdoor0, arrayMap(r -> (r.13, mtick), arrayFilter(r -> r.13 > 0, res))), -16)",
           """toUInt8(greatest(boss0, multiIf(M = 8 AND NOT arrayExists((r, t) -> t = 3003 AND r.5 NOT IN (4, 5), res, types) AND has(types, 3003), 1,
                                      M = 17 AND NOT arrayExists((r, t) -> t = 16 AND r.5 NOT IN (4, 5), res, types) AND has(types, 16), 2,
                                      M = 26 AND NOT arrayExists((r, t) -> t = 7 AND r.5 NOT IN (4, 5), res, types) AND has(types, 7), 2, 0)))""",
           SND_COMBAT]
NEW_MON = [e.replace("FIRED", FIRED) for e in NEW_MON]
assert len(NEW_PLAYER) == len(PLAYER) and len(NEW_MON) == len(MONST)

# one tic: S (the state tuple) → the next state tuple. PN/MN = the two chains' results (siblings, one level each)
PCHAIN = chain(PLAYER_GROUPS, "tuple(" + ", ".join(NEW_PLAYER) + ")")
MCHAIN = chain(COMBAT_GROUPS, "tuple(" + ", ".join(NEW_MON) + ")")
NEW_STATE = ("CAST((" + ", ".join([f"PN.{i + 1}" for i in range(len(PLAYER))] + [f"MN.{i + 1}" for i in range(len(MONST))]) + f"), '{STATE_T}')")
UNPACK = [(b, f"S.{i + 1}") for i, (_, _, b) in enumerate(FIELDS)] + EXTRA
STEP = "arrayMap(S -> " + let(UNPACK, let([("PN", PCHAIN), ("MN", MCHAIN)], NEW_STATE)) + ", [acc[-1]])[1]"
# N tics: the array of N+1 snapshots (the base state first). WREQ (weapon switch request) applies to the first tic only.
FOLD = f"arrayFold((acc, kk) -> arrayPushBack(acc, arrayMap((KIN, WREQ) -> {STEP}, [KEYS], [toUInt8(if(kk = 0, WPN, 0))])[1]), range(NT), [S0])"

# ── base state readers ──
SLOT = f"toUInt16({{tick:UInt64}} % {RING})"
def base_from_tl():
    cols = ", ".join(f"joinGet('doom.sim_tl', '{c}', session, {SLOT})" for c, _, _ in FIELDS)
    return (f"SELECT session, CAST(({cols}), '{STATE_T}') AS S0,\n"
            f"       throwIf(joinGet('doom.sim_tl', 'tick', session, {SLOT}) != {{tick:UInt64}} OR joinGet('doom.sim_tl', 'map', session, {SLOT}) = 0,\n"
            f"               'DoomHouse: the base tick is not in the timeline (predict from the live tables after a new game, load or map change)') AS chk\n"
            f"FROM (SELECT toUInt64({{sess:UInt64}}) AS session)")

def base_from_live():
    # v0.1 rows carry server timestamps (now64). The simulation clock is the tick, so real-time stamps are moved onto it:
    # effects and missiles become 'just created' at the base tick, weapon/hurt clocks start long ago.
    T = "toDateTime64(toUInt64(joinGet('doom.player_live', 'tick', session)) / 35, 3)"
    real = "toDateTime64('2001-01-01 00:00:00', 3)"
    def get(c):
        tbl = 'player_live' if c in {x for x, _, _ in PLAYER} else 'mon_live'
        g = f"joinGet('doom.{tbl}', '{c}', session)"
        if c in ("ts",):
            return T
        if c in ("fire_ts", "hurt_ts"):
            return f"if({g} > {real}, toDateTime64(0, 3), {g})"
        if c in ("fx", "tfog"):
            return f"arrayMap(e -> (e.1, e.2, e.3, e.4, if(e.5 > {real}, {T}, e.5)), {g})"
        if c == "mis":
            return f"arrayMap(e -> (e.1, e.2, e.3, e.4, e.5, e.6, e.7, e.8, if(e.9 > {real}, {T}, e.9)), {g})"
        return g
    cols = ", ".join(get(c) for c, _, _ in FIELDS)
    return (f"SELECT session, CAST(({cols}), '{STATE_T}') AS S0,\n"
            f"       throwIf(joinGet('doom.player_live', 'map', session) = 0, 'DoomHouse: no game for this session') AS chk\n"
            f"FROM (SELECT toUInt64({{sess:UInt64}}) AS session)")

TL_COLS = ", ".join(f"st.{i + 1} AS {c}" for i, (c, _, _) in enumerate(FIELDS))

def predict(base):
    return f"""-- Predict program (v0.2). parameters: sess, gen (generation of this window), tick (base tick T), n (window, tics), keys (held keys), wpn (weapon request)
-- Simulates tics T+1 … T+n in one arrayFold (player tic then combat tic per step, the v0.1 rules with dt = 1 and the tick as the clock)
-- and writes the n+1 snapshots T … T+n into the timeline ring doom.sim_tl (slot = tick % {RING}).
-- A window that is no longer the newest generation (doom.sim_head) writes nothing.
INSERT INTO doom.sim_tl
SELECT session, toUInt16(st.2 % {RING}) AS slot, G AS gen, {TL_COLS}
FROM (
  SELECT session, G, chk, {FOLD} AS snaps
  FROM (
    SELECT session, S0, toUInt64({{gen:UInt64}}) AS G, toUInt16({{keys:UInt16}}) AS KEYS, toUInt8({{wpn:UInt8}}) AS WPN,
           least(greatest(toUInt32({{n:UInt32}}), 1), {MAXN}) AS NT, chk,
           toUInt64(S0.1) AS M, dictGetFloat64('doom.dict_mapinfo', 'x0', M) AS X0, dictGetFloat64('doom.dict_mapinfo', 'y0', M) AS Y0,
           toUInt64(dictGetUInt32('doom.dict_mapinfo', 'nx16', M)) AS NX, toUInt64(dictGetUInt32('doom.dict_mapinfo', 'nx8', M)) AS NX8,
           dictGet('doom.dict_mon', 'types', M) AS types, arrayMap(t -> dictGetFloat64('doom.dict_mtype', 'radius', t), types) AS rads,
           dictGet('doom.dict_mon', 'angs', M) AS MANGS, dictGet('doom.dict_mon', 'ambs', M) AS MAMBS, S0.{[c for c, _, _ in FIELDS].index('skill') + 1} AS skill
    FROM ({base})
  )
)
ARRAY JOIN snaps AS st
WHERE G >= joinGet('doom.sim_head', 'gen', session) AND chk = 0
SETTINGS max_threads = 1, optimize_inverse_dictionary_lookup = 0"""

def tl_cols_decl():
    return ",\n    ".join(f"{c} {t}" for c, t, _ in FIELDS)

TABLES = f"""-- 15: v0.2 predictive execution engine: timeline ring, generation head, programs (generated by gen/gen_sim.py)
DROP TABLE IF EXISTS sim_tl;
-- the timeline: one row per (session, tick % {RING}) = the whole game state at that tick (player row + combat row), written by 'predict'
CREATE TABLE sim_tl (
    session UInt64, slot UInt16, gen UInt64,
    {tl_cols_decl()}
) ENGINE = Join(ANY, LEFT, session, slot) SETTINGS join_any_take_last_row = 1;
DROP TABLE IF EXISTS eng_clock;
-- the real-time engine's clock per session: tic t0 at server time w0, then 35 tics per second (paused: stays at t0); gen = this run
CREATE TABLE eng_clock (session UInt64, gen UInt64, t0 UInt64, w0 DateTime64(3), paused UInt8) ENGINE = Join(ANY, LEFT, session) SETTINGS join_any_take_last_row = 1;
DROP TABLE IF EXISTS eng_input;
-- the keys held now (and a weapon request) per session: the engine applies them to the next tic it computes
CREATE TABLE eng_input (session UInt64, keys UInt16, wpn UInt8) ENGINE = Join(ANY, LEFT, session) SETTINGS join_any_take_last_row = 1;
DROP TABLE IF EXISTS sim_head;
-- the newest generation per session (the page bumps it before it sends a new window). Older windows write nothing.
CREATE TABLE sim_head (session UInt64, gen UInt64, tick UInt64, keys UInt16) ENGINE = Join(ANY, LEFT, session) SETTINGS join_any_take_last_row = 1;
"""

# ── programs that read a state: the v0.1 versions read the live rows; the v0.2 versions read the timeline at the displayed tick ──
def on_timeline(sql, s='s'):
    """joinGet('doom.player_live'|'doom.mon_live', 'col', <s>) → joinGet('doom.sim_tl', 'col', <s>, slot of {tick})"""
    def rep(m):
        return f"joinGet('doom.sim_tl', '{m.group(2)}', {m.group(3)}, toUInt16({{tick:UInt64}} % {RING}))"
    out = re.sub(r"joinGet\('doom\.(player_live|mon_live)', '(\w+)', ([\w.(){}:]+?)\)", rep, sql)
    assert 'player_live' not in out and 'mon_live' not in out, out[:400]
    return out.replace("now64(3)", f"toDateTime64({{tick:UInt64}} / 35, 3)")

COMMIT_PL = ("INSERT INTO doom.player_live SELECT session, " +
             ", ".join(f"joinGet('doom.sim_tl', '{c}', session, toUInt16({{tick:UInt64}} % {RING})) AS {c}" for c, _, _ in PLAYER) +
             " FROM (SELECT toUInt64({sess:UInt64}) AS session) WHERE joinGet('doom.sim_tl', 'tick', session, toUInt16({tick:UInt64} % " + str(RING) + ")) = {tick:UInt64}")
COMMIT_MON = ("INSERT INTO doom.mon_live SELECT session, joinGet('doom.sim_tl', 'map', session, toUInt16({tick:UInt64} % " + str(RING) + ")) AS map, " +
              ", ".join(f"joinGet('doom.sim_tl', '{c}', session, toUInt16({{tick:UInt64}} % {RING})) AS {c}" for c, _, _ in MONST) +
              " FROM (SELECT toUInt64({sess:UInt64}) AS session) WHERE joinGet('doom.sim_tl', 'tick', session, toUInt16({tick:UInt64} % " + str(RING) + ")) = {tick:UInt64}")

# ── The game loop: ONE persistent query per session (engine_live) ──────────────────────────────────────────────────────────────────
# ClickHouse has no query plan cache: a one-shot query that steps the game pays ~250 ms of parsing, analysis and planning for ~6–8 ms of
# work per tic. The game loop is therefore the step program planned ONCE and kept running:
#   * its source is an endless clock: system.numbers, one row every {poll} s (sleepEachRow), blocks of one row;
#   * on every row it reads the server time with nowInBlock64 (per block — now64 would be fixed at planning time), works out the tic the
#     game is due at (doom.eng_clock: tic t0 at server time w0, 35 per second; paused: stays at t0), and finds the newest tic it has
#     computed (the newest of the last 64 ring slots carrying this run's generation);
#   * if it is behind, it steps the game from there with the keys held right now (doom.eng_input, read with joinGet keyed on a value
#     derived from the row, so it is not folded into a constant at planning time): one tic, or up to 8 to catch up;
#   * the snapshots are inserted block by block into doom.sim_tl, where other queries (render, status) see them at once.
# An input is one tiny INSERT into doom.eng_input and takes effect on the next tic, exactly. Nothing is predicted or thrown away.
# Measured on E1M1 (6 vCPU): 34.9 tics/s, at most 1–2 tics behind its clock, input → a tic computed with it 25 ms (P50), the same state
# as the one-shot step program tic for tic, ~0.4 core with monsters awake, planned once (163 ms) for its whole life ({life} s; the page
# starts it again when it ends).
# (The renderer stays a one-shot query: its occlusion is a window function — a full sort — which never finishes on an endless source.)
LIVE_SRC = """FROM (SELECT session, RQG, RQT, RQN, RQK, RQW FROM (
        SELECT session, RQG, TGT, LI, toUInt64(TGT - LI + 1) AS RQT, toUInt32(least(LI - 1, 8)) AS RQN,
               joinGet('doom.eng_input', 'keys', session) AS RQK, joinGet('doom.eng_input', 'wpn', session) AS RQW
        FROM (
          SELECT session, RQG, TGT,
                 arrayFirstIndex(d -> joinGet('doom.sim_tl', 'tick', session, toUInt16((TGT - d) % """ + str(RING) + """)) = TGT - d
                                     AND joinGet('doom.sim_tl', 'gen', session, toUInt16((TGT - d) % """ + str(RING) + """)) = RQG, range(toUInt64(0), toUInt64(least(TGT, 63) + 1))) AS LI
          FROM (
            SELECT toUInt64({sess:UInt64}) + 0 * number AS session, joinGet('doom.eng_clock', 'gen', session) AS RQG,
                   joinGet('doom.eng_clock', 't0', session) + if(joinGet('doom.eng_clock', 'paused', session) = 1, 0,
                       toUInt64(greatest(0, dateDiff('millisecond', joinGet('doom.eng_clock', 'w0', session), nowInBlock64(3))) * 35 / 1000)) AS TGT
            FROM (SELECT number FROM system.numbers WHERE sleepEachRow({poll:Float64}) = 0))))
      WHERE RQG > 0 AND LI > 1)"""   # LI = 1: the due tic is already there; LI = 0: no base in the last 64 tics (the page re-anchors the clock)

def engine_live():
    """the step program (predict) with its parameters taken from the clock / input tables on every row of an endless source"""
    p = predict(base_from_tl())
    def R_(old, new_, n=1):
        nonlocal p
        assert p.count(old) == n, (old[:70], p.count(old)); p = p.replace(old, new_)
    R_("FROM (SELECT toUInt64({sess:UInt64}) AS session)", LIVE_SRC)
    R_("SELECT session, CAST((", "SELECT session, RQG, RQT, RQN, RQK, RQW, CAST((")
    p = p.replace("{tick:UInt64}", "RQT")
    p = re.sub(r"throwIf\((.*?),\s*'DoomHouse: the base tick is not in the timeline[^']*'\)", r"toUInt8(\1)", p, flags=re.S)   # a missing base skips, it does not stop the loop
    for a, b in (("toUInt64({gen:UInt64}) AS G", "RQG AS G"), ("toUInt16({keys:UInt16}) AS KEYS", "RQK AS KEYS"), ("toUInt8({wpn:UInt8}) AS WPN", "RQW AS WPN"),
                 ("toUInt32({n:UInt32})", "toUInt32(RQN)"), ("WHERE G >= joinGet('doom.sim_head', 'gen', session) AND chk = 0", "WHERE G >= joinGet('doom.eng_clock', 'gen', session) AND chk = 0")):
        R_(a, b)
    R_("SETTINGS max_threads = 1,", "SETTINGS max_threads = 1, max_block_size = 1, min_insert_block_size_rows = 1, max_insert_block_size = 1, "
       "max_execution_time = {life:UInt32}, timeout_overflow_mode = 'break', function_sleep_max_microseconds_per_block = 3000000, "
       "query_profiler_real_time_period_ns = 0, query_profiler_cpu_time_period_ns = 0,")   # a query that runs for minutes would fill system.trace_log
    assert not [t for t in ('{gen', '{keys', '{tick', '{n:', '{wpn', 'throwIf') if t in p]
    return p.replace("-- Predict program (v0.2).", "-- Game loop (v0.2, see gen_sim.py engine_live). parameters: sess, poll (s), life (s); clock: doom.eng_clock, keys: doom.eng_input", 1)

def programs():
    return {
        
        "engine_live": engine_live(),
        "eng_clock_set": "INSERT INTO doom.eng_clock SELECT toUInt64({sess:UInt64}), toUInt64({gen:UInt64}), toUInt64({t0:UInt64}), now64(3), toUInt8({paused:UInt8})",
        "eng_input_set": "INSERT INTO doom.eng_input SELECT toUInt64({sess:UInt64}), toUInt16({keys:UInt16}), toUInt8({wpn:UInt8})",
        # where the engine is: the newest computed tic of this run (within 64 of the clock target), the target and the server time
        "eng_where": f"""SELECT TGT, TGT - toUInt64(greatest(0, arrayFirstIndex(d -> joinGet('doom.sim_tl', 'tick', s, toUInt16((TGT - d) % {RING})) = TGT - d
                                   AND joinGet('doom.sim_tl', 'gen', s, toUInt16((TGT - d) % {RING})) = G, range(toUInt64(0), toUInt64(least(TGT, 63) + 1))) - 1)) AS latest,
       toUnixTimestamp64Milli(now64(3)) AS now_ms, toUnixTimestamp64Milli(joinGet('doom.eng_clock', 'w0', s)) AS w0_ms, joinGet('doom.eng_clock', 't0', s) AS t0
FROM (SELECT s, G, joinGet('doom.eng_clock', 't0', s) + if(joinGet('doom.eng_clock', 'paused', s) = 1, 0,
          toUInt64(greatest(0, dateDiff('millisecond', joinGet('doom.eng_clock', 'w0', s), now64(3))) * 35 / 1000)) AS TGT
      FROM (SELECT toUInt64({{sess:UInt64}}) AS s, joinGet('doom.eng_clock', 'gen', toUInt64({{sess:UInt64}})) AS G))""",
        "eng_stop": "KILL QUERY WHERE query_id LIKE concat('doom_engine_', toString({sess:UInt64}), '_%') ASYNC",
        
        "predict": predict(base_from_tl()),
        "predict_live": predict(base_from_live()),
        "sim_head": f"INSERT INTO doom.sim_head SELECT toUInt64({{sess:UInt64}}), toUInt64({{gen:UInt64}}), toUInt64({{tick:UInt64}}), toUInt16({{keys:UInt16}})",
        "commit_pl": COMMIT_PL, "commit_mon": COMMIT_MON,
        "state_tl": on_timeline(G.OTHERS["state"]) .replace("SELECT joinGet('doom.sim_tl', 'tick'", "SELECT joinGet('doom.sim_tl', 'gen', s, toUInt16({tick:UInt64} % " + str(RING) + ")) AS gen, joinGet('doom.sim_tl', 'tick'", 1),
        "stbar_tl": on_timeline(G.STBAR), "automap_tl": on_timeline(G.AUTOMAP),
        "render_batch": render_batch(), "frames_prep": FRAMES_PREP, "render_arr": render_arr(), "render_live": render_live(),
        # a page that leaves frees its rows (Join tables live in memory); the ring bounds them while it plays
        "sim_drop": "ALTER TABLE doom.sim_tl DELETE WHERE session = {sess:UInt64}",
        "rframe_drop": "ALTER TABLE doom.rframe DELETE WHERE session = {sess:UInt64}",
    }


# ── batched renderer: Frames[Time, Height, Width] from the timeline ──────────────────────────────────────────────────────────
# Generated from the v0.1 single-frame renderer (sql/programs/render.sql) so visibility, textures, lighting, sprites, missiles and
# effects stay the same code. What changes:
#   * a frame dimension f (0 … K-1) joins the object rows right at the source; the occlusion window is partitioned by (f, column)
#   * every per-frame value is a constant array indexed by f. Per-frame arrays (sector heights, monsters, effects …) are FLAT
#     constant arrays (frame-major) — measured: a const flat array indexed per row costs ~9 ns, a nested Array(Array) ~200 ns (it is
#     materialised per row)
#   * frame f shows simulation time t0 + f·tstep (fractional tics): the player, monsters and door/lift heights are interpolated
#     between the snapshots of tic ⌊t⌋ and ⌊t⌋+1 (snapping on teleports / respawns), missiles are advanced along their velocity
#   * the clocks (animated textures, light effects, weapon sequence, effect ages) are the simulation time, not the server's
#   * c0/c1 select a range of columns (Tiled mode: the screen split into vertical strips rendered by parallel queries)
# Output rows: (pixel UInt32 = f·W·H + r·W + c, palette index UInt8), each frame in painter's order like v0.1.
def TG(col, i):
    return f"joinGet('doom.sim_tl', '{col}', s, toUInt16(({i}) % {RING}))"

def _flat(col, extra=None):
    """variable-length per-tic arrays → flat array over the K frames + per-frame length and offset"""
    one = TG(col, 'i') if extra is None else extra
    return (f"arrayFlatten(arrayMap(i -> {one}, I0)) AS {col.upper()}f, arrayMap(i -> length({one}), I0) AS {col.upper()}n, "
            f"arrayMap((c_, n_) -> c_ - n_, arrayCumSum({col.upper()}n), {col.upper()}n) AS {col.upper()}o")

def _lerp_arr(col, snap=None):
    """per-frame interpolated fixed-length array (sector heights, monster positions), flattened frame-major (the next tic's array is
    zipped once per frame; a missing next snapshot gives zeros, harmless because its weight is then 0)"""
    val = "u_ + (v_ - u_) * a_" if snap is None else f"if(abs(v_ - u_) > {snap}, u_, u_ + (v_ - u_) * a_)"
    return f"arrayFlatten(arrayMap((i, a_) -> arrayMap((u_, v_) -> {val}, {TG(col, 'i')}, arrayResize({TG(col, 'i + 1')}, length({TG(col, 'i')}))), I0, AL))"

# Per-frame state, computed ONCE in a scalar subquery (layered, so nothing is re-analysed) and handed to the render as a constant tuple.
# (WITH aliases are macros: referencing an alias that holds joinGet arrays re-analyses and re-folds it at every use.)
def _flatcols(col, one):
    u = col.upper()
    return (f"arrayFlatten(arrayMap(i -> {one}, I0)) AS {u}f, arrayMap(i -> length({one}), I0) AS {u}n")
def _offs(col):
    u = col.upper()
    return f"arrayMap((c_, n_) -> c_ - n_, arrayCumSum({u}n), {u}n) AS {u}o"
FLATS = [("fx", "arrayConcat(" + TG('fx', 'i') + ", " + TG('tfog', 'i') + ")"), ("drops", TG('drops', 'i')), ("mis", TG('mis', 'i')),
         ("picked", TG('picked', 'i')), ("sw", "arrayMap(w -> w.1, arrayFilter(w -> w.3 = 1 OR toUInt64(i) - w.2 < 35, " + TG('sw', 'i') + "))"),
         ("lt", TG('lt', 'i'))]
FR_NAMES = ["TF", "AL", "M", "NS", "NM", "PXa", "PYa", "PAa", "CAa", "SAa", "BOBa", "EZa", "PSECa", "VISf", "FLf", "CLf", "MXf", "MYf", "MSf", "MSECf"] + \
           [f"{c.upper()}{x}" for c, _ in FLATS for x in "fno"] + ["NOWMSa", "DEADa", "WSa", "WFa", "FFa", "ATa", "LTa", "SKB", "FIXa"]
FR_SQL = f"""SELECT tuple({', '.join(FR_NAMES)}) FROM (
  SELECT *, arrayMap(a_ -> cos(a_), PAa) AS CAa, arrayMap(a_ -> sin(a_), PAa) AS SAa,
         arrayMap((i, a_, b_, t_) -> {TG('z', 'i')} + ({TG('z', 'i + 1')} - {TG('z', 'i')}) * a_ + if({TG('dead', 'i')} = 1, 6, 41 + b_ / 2 * sin(2 * pi() * t_ / 20)), I0, AL, BOBa, TF) AS EZa,
         arrayFlatten(arrayMap(p_ -> dictGet('doom.dict_vis', 'vis', p_), PSECa)) AS VISf,
         arrayMap((ws_, fe_, t_) -> toUInt8(greatest(arrayFirst(q -> fe_ < q.2, CAST([[(3,4),(4,9),(3,13),(2,18)], [(2,6),(3,10),(2,15)], [(1,7),(2,12),(3,17),(4,21),(3,26),(2,31)], [(1,4),(2,8)], [(2,12)], [(1,3),(2,23)], [(2,30)], [(3,4),(4,8)]], 'Array(Array(Tuple(UInt8, Float64)))')[ws_]).1,
                      if(ws_ = 8, 1 + intDiv(toInt64(t_), 4) % 2, 1))), WSa, FEa, TF) AS WFa,
         arrayMap((ws_, fe_) -> arrayFirst(q -> fe_ < q.2, CAST([[], [(1,7)], [(1,4),(2,7)], [(1,5)], [(1,3),(2,7),(3,11),(4,15)], [(1,4)], [(1,11),(2,17)], []], 'Array(Array(Tuple(UInt8, Float64)))')[ws_]).1, WSa, FEa) AS FFa,
         {', '.join(_offs(c) for c, _ in FLATS)}
  FROM (
    SELECT *,
           -- the player: position and angle interpolated (no interpolation across a teleport); Doom's view bob from the momentum
           -- (a preview moves at most 4 tics along Doom's thrust + friction: it has no collision; turning is exact)
           arrayMap((i, a_, st_, t_) -> if(st_, arrayMap((dd, am_) -> joinGet('doom.sim_tl', 'x', s, toUInt16((PVT) % 1024)) + dd * ((toInt8(bitTest(PVK, 0)) - toInt8(bitTest(PVK, 1))) * if(bitTest(PVK, 6), 1.5625, 0.78125) * cos(am_) - (toInt8(bitTest(PVK, 4)) - toInt8(bitTest(PVK, 5))) * if(bitTest(PVK, 6), 1.25, 0.75) * sin(am_)) / 0.09375 + (greatest(-30, least(30, joinGet('doom.sim_tl', 'momx', s, toUInt16((PVT) % 1024)) + ((toInt8(bitTest(PVK, 0)) - toInt8(bitTest(PVK, 1))) * if(bitTest(PVK, 6), 1.5625, 0.78125) * cos(am_) - (toInt8(bitTest(PVK, 4)) - toInt8(bitTest(PVK, 5))) * if(bitTest(PVK, 6), 1.25, 0.75) * sin(am_)))) - ((toInt8(bitTest(PVK, 0)) - toInt8(bitTest(PVK, 1))) * if(bitTest(PVK, 6), 1.5625, 0.78125) * cos(am_) - (toInt8(bitTest(PVK, 4)) - toInt8(bitTest(PVK, 5))) * if(bitTest(PVK, 6), 1.25, 0.75) * sin(am_)) / 0.09375) * (1 - pow(0.90625, dd)) / 0.09375, [least(t_ - PVT, 4.)], [joinGet('doom.sim_tl', 'angle', s, toUInt16((PVT) % 1024)) + (toInt8(bitTest(PVK, 2)) - toInt8(bitTest(PVK, 3))) * if(bitTest(PVK, 6), 0.1227, 0.0614) * least(t_ - PVT, 4.) / 2])[1], {TG('x', 'i')} + ({TG('x', 'i + 1')} - {TG('x', 'i')}) * a_), I0, ALP, STALE, TF) AS PXa,
           arrayMap((i, a_, st_, t_) -> if(st_, arrayMap((dd, am_) -> joinGet('doom.sim_tl', 'y', s, toUInt16((PVT) % 1024)) + dd * ((toInt8(bitTest(PVK, 0)) - toInt8(bitTest(PVK, 1))) * if(bitTest(PVK, 6), 1.5625, 0.78125) * sin(am_) + (toInt8(bitTest(PVK, 4)) - toInt8(bitTest(PVK, 5))) * if(bitTest(PVK, 6), 1.25, 0.75) * cos(am_)) / 0.09375 + (greatest(-30, least(30, joinGet('doom.sim_tl', 'momy', s, toUInt16((PVT) % 1024)) + ((toInt8(bitTest(PVK, 0)) - toInt8(bitTest(PVK, 1))) * if(bitTest(PVK, 6), 1.5625, 0.78125) * sin(am_) + (toInt8(bitTest(PVK, 4)) - toInt8(bitTest(PVK, 5))) * if(bitTest(PVK, 6), 1.25, 0.75) * cos(am_)))) - ((toInt8(bitTest(PVK, 0)) - toInt8(bitTest(PVK, 1))) * if(bitTest(PVK, 6), 1.5625, 0.78125) * sin(am_) + (toInt8(bitTest(PVK, 4)) - toInt8(bitTest(PVK, 5))) * if(bitTest(PVK, 6), 1.25, 0.75) * cos(am_)) / 0.09375) * (1 - pow(0.90625, dd)) / 0.09375, [least(t_ - PVT, 4.)], [joinGet('doom.sim_tl', 'angle', s, toUInt16((PVT) % 1024)) + (toInt8(bitTest(PVK, 2)) - toInt8(bitTest(PVK, 3))) * if(bitTest(PVK, 6), 0.1227, 0.0614) * least(t_ - PVT, 4.) / 2])[1], {TG('y', 'i')} + ({TG('y', 'i + 1')} - {TG('y', 'i')}) * a_), I0, ALP, STALE, TF) AS PYa,
           arrayMap((i, a_, st_, t_) -> if(st_, joinGet('doom.sim_tl', 'angle', s, toUInt16((PVT) % 1024)) + (toInt8(bitTest(PVK, 2)) - toInt8(bitTest(PVK, 3))) * if(bitTest(PVK, 6), 0.1227, 0.0614) * (t_ - PVT), {TG('angle', 'i')} + ({TG('angle', 'i + 1')} - {TG('angle', 'i')}) * a_), I0, ALP, STALE, TF) AS PAa,
           arrayMap(i -> least(16., (pow({TG('momx', 'i')}, 2) + pow({TG('momy', 'i')}, 2)) / 4), I0) AS BOBa,
           arrayMap(i -> M * 65536 + {TG('sector', 'i')}, I0) AS PSECa,
           -- the weapon's psprite sequence, counted in tics from the shot (a never-fired weapon: fire_ts = 0)
           arrayMap((i, t_) -> if(toUnixTimestamp64Milli({TG('fire_ts', 'i')}) = 0, 1e9, greatest(0., t_ - toUnixTimestamp64Milli({TG('fire_ts', 'i')}) * 35 / 1000)), I0, TF) AS FEa
    FROM (
      SELECT *,
             length({TG('fl', 'I0[1]')}) AS NS, length({TG('mx', 'I0[1]')}) AS NM,
             arrayMap((i, a_) -> if(abs({TG('x', 'i + 1')} - {TG('x', 'i')}) + abs({TG('y', 'i + 1')} - {TG('y', 'i')}) > 64, 0., a_), I0, AL) AS ALP,
             -- input preview: a frame after PVT whose tic was predicted with other keys than the ones held since PVT (its prediction is
             -- on its way) shows the player's view extrapolated from the state at PVT with the new keys, like the v0.1 renderer did
             arrayMap((t_, i) -> PVT > 0 AND t_ > PVT AND {TG('keys', 'i')} != PVK AND {TG('dead', 'i')} = 0 AND {TG('tick', 'PVT')} = PVT, TF, I0) AS STALE,
             -- sector heights (doors and lifts move smoothly between tics), monsters (positions interpolated, state of the tic)
             {_lerp_arr('fl')} AS FLf, {_lerp_arr('cl')} AS CLf, {_lerp_arr('mx', 64)} AS MXf, {_lerp_arr('my', 64)} AS MYf,
             arrayFlatten(arrayMap(i -> {TG('ms', 'i')}, I0)) AS MSf, arrayFlatten(arrayMap(i -> {TG('msec', 'i')}, I0)) AS MSECf,
             -- effects (hit effects + teleport fog), dropped items, missiles, picked things, switches showing SW2, light-change overrides
             {', '.join(_flatcols(c, e) for c, e in FLATS)},
             arrayMap(t_ -> t_ * 1000 / 35, TF) AS NOWMSa, arrayMap(i -> toUInt8({TG('dead', 'i')}), I0) AS DEADa,
             arrayMap(i -> greatest(1, {TG('wcur', 'i')}), I0) AS WSa,
             -- clocks: animated textures every 8 tics (229 ms), light effects per tic
             arrayMap(t_ -> toUInt64(floor(t_ * 1000 / 35 / 229)), TF) AS ATa, arrayMap(t_ -> toInt64(floor(t_)), TF) AS LTa,
             multiIf({TG('skill', 'I0[1]')} <= 2, 1, {TG('skill', 'I0[1]')} = 3, 2, 4) AS SKB,
             -- powerup colormaps (invulnerability 32, light amp 1), blinking in their last 4 seconds
             arrayMap(i -> arrayMap((PW, MTK) -> multiIf(length(PW) = 6 AND (toInt64(PW[1]) - MTK > 128 OR (toInt64(PW[1]) > MTK AND bitAnd(toInt64(PW[1]) - MTK, 8) != 0)), 32,
                     length(PW) = 6 AND (toInt64(PW[6]) - MTK > 128 OR (toInt64(PW[6]) > MTK AND bitAnd(toInt64(PW[6]) - MTK, 8) != 0)), 1, -1), [{TG('pw', 'i')}], [toInt64({TG('mtick', 'i')})])[1], I0) AS FIXa
      FROM (
        -- the snapshot before each frame and the interpolation weight (0 if the next snapshot is not in the timeline)
        SELECT s, TF, I0, PVT, PVK, arrayMap((t_, i) -> if({TG('tick', 'i + 1')} = i + 1, t_ - i, 0.), TF, I0) AS AL, toUInt64({TG('map', 'I0[1]')}) AS M
        FROM (SELECT s, TF, PVT, PVK, arrayMap(t_ -> toUInt64(floor(t_)), TF) AS I0
              FROM (SELECT toUInt64({{sess:UInt64}}) AS s, arrayMap(f_ -> {{t0:Float64}} + f_ * {{tstep:Float64}}, range(toUInt16({{K:UInt16}}))) AS TF,
                           toUInt64({{pv_tick:UInt64}}) AS PVT, toUInt16({{pv_keys:UInt16}}) AS PVK))))))"""
# The per-frame state is computed by a small query of its own ('frames_prep') into doom.rframe (Join engine, a ring of RSLOTS rows per
# session), and the render reads every value with joinGet: a tiny constant expression, cheap to repeat wherever the body uses it.
# (Measured: with the state as an inline scalar subquery or a parameterised view, every alias reference clones the whole state query —
#  analysis 350 ms and 'Query tree is too big'. Two small queries cost far less than one big one.)
RSLOTS = 32
FR_COLS = FR_SQL.replace("SELECT tuple(" + ", ".join(FR_NAMES) + ") FROM (", "SELECT " + ", ".join(FR_NAMES) + " FROM (", 1)
assert FR_COLS != FR_SQL
FRAMES_PREP = (f"-- Per-frame state for one render batch (v0.2). parameters: sess, rid (batch slot 0–{RSLOTS - 1}), K, t0, tstep,\n"
               "--   pv_tick / pv_keys: the last input change (tic, keys held since) for the input preview (0 = none)\n"
               f"INSERT INTO doom.rframe SELECT toUInt64({{sess:UInt64}}) AS session, toUInt64({{rid:UInt64}} % {RSLOTS}) AS rid, * FROM ({FR_COLS})\n"
               "SETTINGS max_threads = 1, optimize_inverse_dictionary_lookup = 0")
RFRAME_TABLE = ("CREATE TABLE rframe ENGINE = Join(ANY, LEFT, session, rid) SETTINGS join_any_take_last_row = 1 AS SELECT toUInt64(0) AS session, toUInt64(0) AS rid, * FROM ("
                + FR_COLS.replace("{sess:UInt64}", "0").replace("{K:UInt16}", "1").replace("{t0:Float64}", "0.").replace("{tstep:Float64}", "1.")
                   .replace("{pv_tick:UInt64}", "0").replace("{pv_keys:UInt16}", "0") + ") WHERE 0")
RB_WITH = ("WITH toUInt16({K:UInt16}) AS K,\n     -- per-frame state (simulation time of each frame = t0 + f·tstep tics), prepared by 'frames_prep'\n     "
           + ",\n     ".join(f"joinGet('doom.rframe', '{n}', toUInt64({{sess:UInt64}}), toUInt64({{rid:UInt64}} % {RSLOTS})) AS {n}" for n in FR_NAMES) +
           ",\n     {W:UInt16} AS W, {H:UInt16} AS H, W / 2 AS proj, intDiv(H, 2) AS cy\n")


def render_batch():
    src = open(ROOT + 'sql/programs/render.sql').read()
    k = src.index("SELECT toUInt32(r * W + c) AS i")
    head, body = src[:k], src[k:]
    lead = head[:head.index("WITH ")]
    rep = []   # (old, new, expected count) — exact replacements, checked so a change in render.sql fails loudly here
    def R(old, new, n=1):
        nonlocal body
        c = body.count(old)
        assert c == n, (old, c, n)
        body = body.replace(old, new)
    # frame dimension and per-frame layers
    R("SELECT toUInt32(r * W + c) AS i", "SELECT toUInt32(f * W * H + r * W + c) AS i")
    R("FROM doom.render_objs\n", "FROM doom.render_objs ARRAY JOIN range(K) AS f\n")
    for a in ["SELECT kind, tid, fx, mslot, wsel,", "SELECT kind, x1, y1, x2, y2, len,", "SELECT c, (c + 0.5", "SELECT c, k, rx, ry, kind, xoff, tpl,",
              "SELECT c, k, rx, ry, kind, xoff, two_sided,", "SELECT c, k, rx, ry, t, ord,", "SELECT c, k, rx, ry, t, udist, xoff, fsm, wsm,",
              "SELECT c, k, rx, ry, t, udist, xoff, fsm, tpl2"]:
        R(a, a.replace("SELECT ", "SELECT f, ", 1))
    R("PARTITION BY c ORDER", "PARTITION BY f, c ORDER")
    R("ARRAY JOIN range(toInt32(W)) AS c", "ARRAY JOIN range(toInt32(least({c0:UInt16}, W)), toInt32(least({c1:UInt16}, W))) AS c")
    # simulation clock instead of now64()
    R("dateDiff('millisecond', FX[fx].5, now64(3))", "(NOWMSa[f + 1] - toUnixTimestamp64Milli(FXf[FXo[f + 1] + fx].5))")
    R("dateDiff('millisecond', MIS[mslot].9, now64(3))", "(NOWMSa[f + 1] - toUnixTimestamp64Milli(MISf[MISo[f + 1] + mslot].9))")
    R("joinGet('doom.mon_live', 'dead', s) = 0", "DEADa[f + 1] = 0")
    # missiles fly between tics along their velocity
    for x_ in ("x1", "x2"):
        R(f"MIS[mslot].1, {x_})", "MISf[MISo[f + 1] + mslot].1 + if(MISf[MISo[f + 1] + mslot].8 = 0, MISf[MISo[f + 1] + mslot].4 * AL[f + 1], 0), " + x_ + ")")
    R("MIS[mslot].2, y1)", "MISf[MISo[f + 1] + mslot].2 + if(MISf[MISo[f + 1] + mslot].8 = 0, MISf[MISo[f + 1] + mslot].5 * AL[f + 1], 0), y1)", 1)
    R("MIS[mslot].2, y2)", "MISf[MISo[f + 1] + mslot].2 + if(MISf[MISo[f + 1] + mslot].8 = 0, MISf[MISo[f + 1] + mslot].5 * AL[f + 1], 0), y2)", 1)
    # variable-length per-frame lists
    for name, flat in (("FX", "FX"), ("DR", "DROPS"), ("MIS", "MIS")):
        body = body.replace(f"length({name})", f"{flat}n[f + 1]")
        body = re.sub(rf"\b{name}\[", f"{flat}f[{flat}o[f + 1] + ", body)
    R("has(PK, tid)", "has(arraySlice(PICKEDf, PICKEDo[f + 1] + 1, PICKEDn[f + 1]), tid)")
    R("has(SWA, tid)", "has(arraySlice(SWf, SWo[f + 1] + 1, SWn[f + 1]), tid)")
    R("LTO))[1]", "arraySlice(LTf, LTo[f + 1] + 1, LTn[f + 1])))[1]")
    # fixed-length per-frame arrays (frame-major flat constants)
    for name, flat, n in (("FL", "FLf", "NS"), ("CL", "CLf", "NS"), ("VIS", "VISf", "NS"), ("MX", "MXf", "NM"), ("MY", "MYf", "NM"),
                          ("MS", "MSf", "NM"), ("MSEC", "MSECf", "NM")):
        body = re.sub(rf"\b{name}\[", f"{flat}[f * {n} + ", body)
    # per-frame scalars
    for name, arr in (("px", "PXa"), ("py", "PYa"), ("pa", "PAa"), ("ca", "CAa"), ("sa", "SAa"), ("ez", "EZa"), ("BOB", "BOBa"), ("TK", "TF"),
                      ("psec", "PSECa"), ("WS", "WSa"), ("WF", "WFa"), ("FF", "FFa"), ("AT", "ATa"), ("LT", "LTa"), ("FIXCM", "FIXa")):
        body = re.sub(rf"\b{name}\b", f"{arr}[f + 1]", body)
    # the pixel stage (top SELECT and the WHERE after the span ARRAY JOINs) reads per-frame values as columns of the span layer
    i3 = body.index("FROM (\n    -- 3)"); i4 = body.index("ARRAY JOIN tpl AS tp, ys AS y")
    top, mid, tail = body[:i3], body[i3:i4], body[i4:]
    PIX = (("PXa[f + 1]", "fpx"), ("PYa[f + 1]", "fpy"), ("PAa[f + 1]", "fpa"), ("EZa[f + 1]", "fez"), ("ATa[f + 1]", "fat"), ("FIXa[f + 1]", "ffix"))
    for a_, c_ in PIX:
        top, tail = top.replace(a_, c_), tail.replace(a_, c_)
    L3 = "SELECT f, c, k, rx, ry, t, udist, xoff, fsm, tpl2 AS tpl,"
    assert mid.count(L3) == 1
    mid = mid.replace(L3, L3 + " " + ", ".join(f"{a_} AS {c_}" for a_, c_ in PIX) + ",")
    body = top + mid + tail
    for gone in ("now64", "joinGet('doom.player_live", "joinGet('doom.mon_live", "LTO", "SWA", "has(PK"):
        assert gone not in body, gone
    doc = ("-- Batched render program (v0.2, generated by gen/gen_sim.py from sql/programs/render.sql). parameters: sess, W, H, K (frames),\n"
           "--   t0 (simulation time of the first frame, tics), tstep (tics between frames), c0/c1 (column range: the whole width or one tile)\n"
           "-- → rows of (pixel UInt32 = frame·W·H + row·W + column, palette index UInt8); within a frame and column far → near (painter's order).\n")
    return doc + RB_WITH + body


# ── Array renderer (render_arr / render_live) ─────────────────────────────────────────────────────────────────────────────────────
# The same picture as render.sql (same expressions for placement, culling, sprites, lighting, textures), but a frame is computed inside
# ONE row with array functions: objects → per column the hits, sorted by distance, clipped front to back (the occlusion window of
# render.sql becomes an in-row sort and a suffix max), → per pixel the nearest opaque span. No window function, no sort over rows: so it
# can run inside a persistent query, and its output is one packed frame (column-major Array(UInt8), W·H palette indices).
OBJ_COLS = ["kind", "tid", "mi", "wsel", "x1", "y1", "x2", "y2", "len", "two_sided", "both_sky", "xoff", "scroll", "flat_startmap",
            "wall_startmap", "ni", "ri", "tpl", "rotset", "ta", "hw", "fx", "dr", "mslot", "mkind"]
def OBJ_SQL(mapexpr):   # the map's objects as one array of tuples (a constant for the query; one groupArray keeps the fields of a row together)
    return "(SELECT groupArray(tuple(" + ", ".join(OBJ_COLS) + f")) FROM doom.render_objs WHERE map IN (0, {mapexpr}))"

PI = "pi()"
# per visible object: placement and everything that does not depend on the screen column (render.sql layers 1, 2 and the column layer)
_PRE_GROUPS = [
    [("FXe", "FXf[fx]"), ("DRe", "DROPSf[dr]"), ("MISe", "MISf[mslot]")],
    [("X1", "multiIf(mi > 0, MXf[mi], fx > 0, FXe.1, dr > 0, DRe.1, mslot > 0, MISe.1 + if(MISe.8 = 0, MISe.4 * AL1, 0), x1)"),
     ("Y1", "multiIf(mi > 0, MYf[mi], fx > 0, FXe.2, dr > 0, DRe.2, mslot > 0, MISe.2 + if(MISe.8 = 0, MISe.5 * AL1, 0), y1)"),
     ("X2", "multiIf(mi > 0, MXf[mi], fx > 0, FXe.1, dr > 0, DRe.1, mslot > 0, MISe.1 + if(MISe.8 = 0, MISe.4 * AL1, 0), x2)"),
     ("Y2", "multiIf(mi > 0, MYf[mi], fx > 0, FXe.2, dr > 0, DRe.2, mslot > 0, MISe.2 + if(MISe.8 = 0, MISe.5 * AL1, 0), y2)"),
     ("NI", "multiIf(mi > 0, toUInt16(MSECf[mi] + 1), dr > 0, toUInt16(DRe.3 + 1), ni)"),
     ("fage", "NOWMS - toUnixTimestamp64Milli(FXe.5)"), ("mage", "NOWMS - toUnixTimestamp64Milli(MISe.9)")],
    [("KEEP", """(kind != 2 OR ((wsel = WS OR (wsel = 16 + WS AND FF > 0)) AND DEAD = 0))
              AND (fx = 0 OR (fx <= FXn AND fage < multiIf(FXe.4 = 1, 460, FXe.4 = 3, 1710, 690))) AND (dr = 0 OR dr <= DRn)
              AND (kind != 1 OR bitAnd(wsel, SKB) != 0) AND NOT (mi > 0 AND MSf[mi] = 5)
              AND (mslot = 0 OR (mslot <= MISn AND MISe.6 = mkind AND (MISe.8 = 0 OR mage < (length(rotset) - 2) * 115)))"""),
     ("f1", "(X1 - px) * ca + (Y1 - py) * sa"), ("s1", "(X1 - px) * sa - (Y1 - py) * ca"),
     ("f2", "(X2 - px) * ca + (Y2 - py) * sa"), ("s2", "(X2 - px) * sa - (Y2 - py) * ca")],
]
_PRE_KEEP = """KEEP AND (kind = 2 OR ((fx > 0 OR mslot > 0 OR VISf[NI] = 1) AND NOT (kind = 1 AND has(PICKEDf, tid)) AND (
                    (kind = 1 AND f1 > 1 AND abs(s1) < f1 + hw)
                 OR (kind IN (0, 3) AND (X2 - X1) * (py - Y1) - (Y2 - Y1) * (px - X1) < 0 AND NOT (f1 < 1 AND f2 < 1)
                     AND NOT (s1 > f1 AND s2 > f2) AND NOT (-s1 > f1 AND -s2 > f2)))))"""
# what the second stage needs of an object that passed (raw fields + placement)
_PASS = OBJ_COLS + ["X1", "Y1", "X2", "Y2", "NI", "fage", "mage"]
OBJ_PRE = chain(_PRE_GROUPS, "(" + _PRE_KEEP + ", " + ", ".join(_PASS) + ")")
OBJ_STAGE = chain([
    [("FXe", "FXf[fx]"), ("DRe", "DROPSf[dr]"), ("MISe", "MISf[mslot]")],
    [("RI", "multiIf(mi > 0, toUInt16(MSECf[mi] + 1), dr > 0, toUInt16(DRe.3 + 1), ri)"),
     ("WSM0", """multiIf(mslot > 0, 0, fx > 0, if(FXe.4 IN (1, 3), 0, (15 - least(15, intDiv(dictGetInt16('doom.dict_sector', 'light', psec), 16))) * 4),
                       dr > 0, (15 - least(15, intDiv(dictGetInt16('doom.dict_sector', 'light', M * 65536 + DRe.3), 16))) * 4, wall_startmap)"""),
     ("TA", "multiIf(mi > 0 AND MSf[mi] IN (1, 2, 3), atan2(py - MYf[mi], px - MXf[mi]), mslot > 0, atan2(MISe.5, MISe.4), ta)"),
     ("FZ", "multiIf(fx > 0, FXe.3, mslot > 0, MISe.3 - 8, -1e9)"),
     ("rots", """rotset[multiIf(mi > 0, multiIf(MSf[mi] = 4, 5, MSf[mi] = 3, 4, MSf[mi] = 2, 3, MSf[mi] = 1, 1 + toUInt8(intDiv(toUInt64(TK), 6) % 2), 1),
                              fx > 0, multiIf(FXe.4 = 1, 1 + least(3, intDiv(fage, 115)), FXe.4 = 3, 8 + least(9, intDiv(fage, 171)), 5 + least(2, intDiv(fage, 230))),
                              dr > 0, DRe.4,
                              mslot > 0, if(MISe.8 = 0, 1 + intDiv(mage, 114) % 2, 3 + least(length(rotset) - 3, intDiv(mage, 115))),
                              kind = 2, if(wsel >= 16, FF, WF), 1)]""")],
    [("fr", f"""if(kind IN (0, 3), (toUInt64(0), toUInt8(0), toUInt32(0), toUInt32(0), toInt16(0), toInt16(0), toUInt64(0)),
                  rots[toUInt8(floor(((atan2(Y1 - py, X1 - px) - TA + 9 * {PI} / 8)
                        - floor((atan2(Y1 - py, X1 - px) - TA + 9 * {PI} / 8) / (2 * {PI})) * 2 * {PI}) / ({PI} / 4))) % 8 + 1])"""),
     ("atpl", "arrayMap(t -> (t.1, t.2, t.3, if(t.1 >= 5, t.4, arrayMap(a -> if(a.1 <= 1, t.4, toUInt64(a.3 + ((a.2 + AT) % a.1) * a.4)), [dictGet('doom.dict_anim', ('n', 'k', 'b0', 'sz'), t.4)])[1]), t.5, t.6), "
              "arrayMap(t -> (t.1, t.2, t.3, if(t.1 < 5 AND kind = 0 AND has(SWf, tid), dictGetOrDefault('doom.dict_switch', 'b', t.4, t.4), t.4), t.5, t.6), tpl))"),
     ("lsm", """arrayMap(d -> (greatest(0, least(60, toInt64(flat_startmap) + d)), greatest(0, least(60, toInt64(if(kind = 2, if(wsel >= 16, 0, (15 - least(15, intDiv(dictGetInt16('doom.dict_sector', 'light', psec), 16))) * 4), WSM0)) + d))),
                 [if(fx > 0 OR mslot > 0 OR (kind = 2 AND wsel >= 16), 0, arrayMap(o -> (intDiv(dictGetInt16('doom.dict_sector', 'light', M * 65536 + o.1), 16) - intDiv(o.2, 16)) * 4, arrayFilter(o -> toUInt64(o.1) = if(kind = 2, toUInt64(psec - M * 65536), toUInt64(NI) - 1), LTf))[1] + arrayMap(q -> if(q.1 = 0, 0, (intDiv(q.2, 16) - intDiv(multiIf(q.1 IN (2, 4, 13), if((LT + q.4) % 20 < 5, toInt64(q.2), toInt64(q.3)), q.1 IN (3, 12), if((LT + q.4) % 40 < 5, toInt64(q.2), toInt64(q.3)), q.1 = 8, q.3 + toInt64(abs((LT * 8 + q.4) % (2 * greatest(1, q.2 - q.3)) - greatest(1, q.2 - q.3))), q.1 = 1, if(cityHash64(q.4, intDiv(LT, 8)) % 5 = 0, toInt64(q.2), toInt64(q.3)), greatest(toInt64(q.3), q.2 - toInt64(cityHash64(q.4, intDiv(LT, 4)) % 4) * 16)), 16)) * 4), [dictGet('doom.dict_slight', ('spec', 'lmax', 'lmin', 'phase'), if(kind = 2, psec, M * 65536 + NI - 1))])[1])])[1]""")],
    [("AX", f"multiIf(kind IN (0, 1, 3), X1, px + 160 * cos(pa) - (159 - BOB * cos(2 * {PI} * TK / 64)) * sin(pa)) - if(kind IN (0, 3), 0, fr.5 * sin(pa))"),
     ("AY", f"multiIf(kind IN (0, 1, 3), Y1, py + 160 * sin(pa) + (159 - BOB * cos(2 * {PI} * TK / 64)) * cos(pa)) + if(kind IN (0, 3), 0, fr.5 * cos(pa))"),
     ("EX", "if(kind IN (0, 3), X2 - X1, fr.3 * sin(pa))"), ("EY", "if(kind IN (0, 3), Y2 - Y1, -fr.3 * cos(pa))"),
     ("LN", "if(kind IN (0, 3), len, toFloat64(fr.3))"),
     ("TPL2", "if(kind IN (0, 3), atpl, [(toUInt8(6 + fr.2 + if(kind = 1 AND bitAnd(wsel, 8) != 0, 3, 0)), fr.3, fr.4, fr.7, toUInt8(1), 0.)])"),
     ("NC", f"multiIf(kind IN (0, 3), CLf[NI], kind = 1, if(FZ > -1e8, FZ, FLf[NI]) + fr.6, ez + 68 + fr.6 - BOB * abs(sin(2 * {PI} * TK / 64)))")],
], "(true, kind, AX, AY, EX, EY, LN, if(kind = 2, if(wsel >= 16, -2., -1.), nan), TPL2, NC, multiIf(kind IN (0, 3), FLf[NI], NC - fr.4), CLf[RI], FLf[RI], lsm.1, lsm.2, two_sided, both_sky, xoff + if(scroll, TK, 0))")
# visible object tuple: (.1 keep, .2 kind, .3 ax, .4 ay, .5 ex, .6 ey, .7 ln, .8 ord (weapon), .9 tpl, .10 n_ceil, .11 n_floor, .12 r_ceil, .13 r_floor,
#                        .14 fsm, .15 wsm, .16 two_sided, .17 both_sky, .18 xoff)

# per screen column: the hits (ray × object), sorted far → near (render.sql's painter order), clipped by the nearer hits, → spans
COLUMN_SPANS = chain([
    [("kk", "(c + 0.5 - W / 2) / (W / 2)")],
    [("rx", "ca + kk * sa"), ("ry", "sa - kk * ca")],
    # (t, ord, udist, object) for every object the ray meets
    # (t, ord, udist, (den, object)) for every object the ray meets: the ray maths runs on plain per-object arrays, the object tuple is
    # fetched only for the hits (copying every object's tuple for every column cost more than the maths)
    [("hits", """arrayMap(h -> (h.1, h.2, h.3, (h.4, VOBJ[h.5])), arraySort(h -> -h.2, arrayFilter(h -> h.4 != 0 AND h.1 > 1 AND h.3 >= 0 AND h.3 <= VLN[h.5],
                 arrayMap((ax, ay, ex, ey, ln, ko, i) -> arrayMap(den -> ((((ax - px) * ey - (ay - py) * ex) / den) AS tt, if(ko > -1e8, ko, tt), ((ax - px) * ry - (ay - py) * rx) / den * ln, den, i),
                                        [rx * ey - ry * ex])[1], VAX, VAY, VEX, VEY, VLN, VORD, arrayEnumerate(VOBJ)))))""")],
    # projected heights, the opening each hit leaves (walls only), and the clip interval left by every nearer hit
    [("hy", """arrayMap(h -> (cy - (h.4.2.10 - ez) * proj / h.1, cy - (h.4.2.11 - ez) * proj / h.1, cy - (h.4.2.12 - ez) * proj / h.1, cy - (h.4.2.13 - ez) * proj / h.1), hits)""")],
    [("ot", "arrayMap((h, y) -> if(h.4.2.2 != 0, 0, if(h.4.2.16 = 1, greatest(y.1, y.3), H)), hits, hy)"),
     ("ob", "arrayMap((h, y) -> if(h.4.2.2 != 0, H, if(h.4.2.16 = 1, least(y.2, y.4), 0)), hits, hy)")],
    [("clips", """arrayMap((h, i) -> (if(h.4.2.2 = 2, 0, greatest(0, arrayMax(arrayPushBack(arraySlice(ot, i + 1), 0)))),
                                      if(h.4.2.2 = 2, H, least(H, H - arrayMax(arrayPushBack(arrayMap(x -> H - x, arraySlice(ob, i + 1)), 0))))), hits, arrayEnumerate(hits))""")],
], """arrayFlatten(arrayMap((h, y, cl) -> arrayMap(v -> arrayMap(sp -> (sp.1, sp.2.1, sp.2.2,
             -- span: (tp, y0, y1, vt = texture reference height, t, udist, xoff, fsm, wall light)
             if(sp.1.5 = 0, 0, [v.10, v.11, v.12, v.13, least(v.10, v.12), greatest(v.11, v.13)][sp.1.5]) + sp.1.6,
             h.1, h.3, v.18, v.14, greatest(0, least(31, v.15 - intDiv(least(47, toInt32(2560 / greatest(h.1, 1))), 2)))),
        arrayZip(v.9, multiIf(
          v.2 = 3, [arrayMap(m -> (greatest(cy - (m - ez) * proj / h.1, y.1, y.3, cl.1), least(cy - (m - v.9[1].3 - ez) * proj / h.1, y.2, y.4, cl.2)),
                             [if(v.9[1].5 = 6, greatest(v.11, v.13), least(v.10, v.12)) + v.9[1].6])[1]],
          v.2 != 0, [(greatest(y.1, cl.1), least(y.2, cl.2))],
          [(cl.1, least(if(v.17 = 1, y.3, y.1), cl.2)),
           (greatest(y.2, cl.1), cl.2),
           (if(v.16 = 1, 0, greatest(y.1, cl.1)), if(v.16 = 1, 0, least(y.2, cl.2))),
           (if(v.16 = 1 AND v.17 = 0, greatest(y.1, cl.1), 0), if(v.16 = 1 AND v.17 = 0, least(y.3, cl.2), 0)),
           (if(v.16 = 1, greatest(y.4, cl.1), 0), if(v.16 = 1, least(y.2, cl.2), 0))]))), [h.4.2])[1], hits, hy, clips))"""
)
# one pixel of a span (render.sql's final SELECT and WHERE): palette index, or -1 if nothing is drawn here (transparent / off texture)
PIXEL = chain([
    [("pt", "(sp.4 - ez) * proj / (cy - r - 0.5)")],
    [("u", f"multiIf(sp.1.1 = 5, floor((pa - atan(kk)) / (2 * {PI}) * 1024), sp.1.1 <= 1, px + pt * rx, sp.7 + sp.6)"),
     ("v", "multiIf(sp.1.1 = 5, r * 200 / H, sp.1.1 <= 1, -(py + pt * ry), sp.4 - (ez - (r + 0.5 - cy) * sp.5 / proj))")],
    [("ok", "isFinite(sp.4 - ez) AND isFinite(pt) AND isFinite(u) AND isFinite(v) AND (sp.1.1 < 9 OR (r + c + toUInt32(AT)) % 2 = 0)")],
    [("stc", """if(ok AND sp.1.1 >= 6, dictGetUInt16('doom.dict_sprtex', 'c',
          sp.1.4 + toUInt64(if(sp.1.1 = 8, (toInt64(floor(u)) % sp.1.2 + sp.1.2) % sp.1.2, least(sp.1.2 - 1, greatest(0, if(sp.1.1 IN (7, 10), sp.1.2 - 1 - toInt64(floor(u)), toInt64(floor(u))))))) * sp.1.3
               + toUInt64(least(sp.1.3 - 1, greatest(0, toInt64(floor(v)))))), toUInt16(0))""")],
], """if(NOT ok OR (sp.1.1 >= 6 AND stc = 0), toInt16(-1), toInt16(dictGetUInt8('doom.dict_cmap', 'c', toUInt64(
           multiIf(FIXCM >= 0, FIXCM, sp.1.1 >= 9, 28, sp.1.1 = 5, 0,
                   sp.1.1 <= 1, greatest(0, least(31, sp.8 - intDiv(intDiv(160, least(127, toInt32(least(abs(pt), 1e6) / 16)) + 1), 2))),
                   sp.9)) * 256
         + if(sp.1.1 >= 6, toUInt64(stc - 1),
              dictGetUInt8('doom.dict_texel', 'c',
                  sp.1.4 + toUInt64((toInt64(floor(u)) % sp.1.2 + sp.1.2) % sp.1.2) * sp.1.3 + toUInt64((toInt64(floor(v)) % sp.1.3 + sp.1.3) % sp.1.3))))))""")

FRAME_EXPR = let([("VOBJ", "arrayMap((" + ", ".join(_PASS) + ") -> " + OBJ_STAGE + ", " + ", ".join(f"arrayMap(o -> o.{i + 2}, PRE)" for i in range(len(_PASS))) + ")")],
  let([("VAX", "arrayMap(v -> v.3, VOBJ)"), ("VAY", "arrayMap(v -> v.4, VOBJ)"), ("VEX", "arrayMap(v -> v.5, VOBJ)"), ("VEY", "arrayMap(v -> v.6, VOBJ)"),
       ("VLN", "arrayMap(v -> v.7, VOBJ)"), ("VORD", "arrayMap(v -> if(v.2 = 2, v.8, -1e9), VOBJ)")],
  "arrayFlatten(arrayMap(c -> " + let([("SPANS", "arrayFilter(sp -> sp.3 > sp.2 AND sp.1.2 > 0, " + COLUMN_SPANS + ")"), ("kk", "(c + 0.5 - W / 2) / (W / 2)")],
      let([("rx", "ca + kk * sa"), ("ry", "sa - kk * ca"),
           ("RNG", "arrayMap(sp -> (greatest(0, toInt32(ceil(sp.2 - 0.5))), least(toInt32(H), toInt32(ceil(sp.3 - 0.5)))), SPANS)")],
        # 2) per pixel: every span draws only the rows it covers (no span list is copied per row: a lambda's captured arrays are
        #    replicated for every element), plus one black background entry per row; sorted by (row, nearest first), the first opaque
        #    entry of every row is its pixel — exactly H entries, in row order
        "arrayMap(e -> toUInt8(e.3), arrayFilter((e, pr) -> e.1 != pr, arraySort(e -> (e.1, -e.2), arrayFilter(e -> e.3 >= 0, arrayConcat("
        "arrayMap(r -> (r, toInt32(-1), toInt16(0)), range(toInt32(H))), "
        "arrayFlatten(arrayMap((sp, rg, si) -> arrayMap(r -> (r, toInt32(si), " + PIXEL + "), range(rg.1, rg.2)), SPANS, RNG, arrayEnumerate(SPANS)))))) AS EE, "
        "arrayPushFront(arrayPopBack(arrayMap(e -> e.1, EE)), toInt32(-1))))")) +
  ", range(toInt32(W))))"))

FR_SCALARS = [("px", "PXa[1]"), ("py", "PYa[1]"), ("pa", "PAa[1]"), ("ca", "CAa[1]"), ("sa", "SAa[1]"), ("ez", "EZa[1]"), ("BOB", "BOBa[1]"),
              ("TK", "TF[1]"), ("psec", "PSECa[1]"), ("WS", "WSa[1]"), ("WF", "WFa[1]"), ("FF", "FFa[1]"), ("AT", "ATa[1]"), ("LT", "LTa[1]"),
              ("FIXCM", "FIXa[1]"), ("DEAD", "DEADa[1]"), ("NOWMS", "NOWMSa[1]"), ("AL1", "AL[1]"), ("FXn", "FXn[1]"), ("DRn", "DROPSn[1]"), ("MISn", "MISn[1]")]

def _frame_state(source):
    """the per-frame state query (FR_COLS, one frame per row) with a different source; carries n (frame number) and s"""
    f = FR_COLS.replace("SELECT " + ", ".join(FR_NAMES) + " FROM (", "SELECT n, s, " + ", ".join(FR_NAMES) + " FROM (", 1)
    a = "FROM (SELECT toUInt64({sess:UInt64}) AS s, arrayMap(f_ -> {t0:Float64} + f_ * {tstep:Float64}, range(toUInt16({K:UInt16}))) AS TF,\n                           toUInt64({pv_tick:UInt64}) AS PVT, toUInt16({pv_keys:UInt16}) AS PVK)"
    assert f.count(a) == 1
    f = f.replace(a, "FROM (" + source + ")")
    for old in ("SELECT s, TF, I0, PVT, PVK, ", "FROM (SELECT s, TF, PVT, PVK, "):
        assert f.count(old) == 1, old
        f = f.replace(old, old.replace("s, TF", "n, s, TF"))
    return f

PRE_EXPR = "arrayFilter(v -> v.1, arrayMap((" + ", ".join(OBJ_COLS) + ") -> " + OBJ_PRE + ", " + ", ".join(f"arrayMap(o -> o.{i + 1}, OB)" for i in range(len(OBJ_COLS))) + "))"
def render_arr_sql(source, mapexpr, settings):
    return (f"SELECT toUInt64(n) AS n, toFloat64(assumeNotNull(TF[1])) AS t, CAST({let(FR_SCALARS, let([('PRE', PRE_EXPR)], FRAME_EXPR))}, 'Array(UInt8)') AS px\n"
            f"FROM (SELECT *, toUInt16({{W:UInt16}}) AS W, toUInt16({{H:UInt16}}) AS H, W / 2 AS proj, intDiv(H, 2) AS cy, {OBJ_SQL(mapexpr)} AS OB\n"
            f"      FROM ({_frame_state(source)}))\n"
            f"SETTINGS {settings}")

def render_arr():   # one frame at simulation time {t} (tests: compare with render_batch)
    return ("-- Array renderer, one frame (v0.2). parameters: sess, t (simulation time, tics), W, H → (n, t, px = column-major W·H palette indices)\n"
            + render_arr_sql("SELECT toUInt64(0) AS n, toUInt64({sess:UInt64}) AS s, [{t:Float64}] AS TF, toUInt64(0) AS PVT, toUInt16(0) AS PVK",
                             "toUInt64(joinGet('doom.sim_tl', 'map', toUInt64({sess:UInt64}), toUInt16(toUInt64(floor({t:Float64})) % " + str(RING) + ")))",
                             "max_threads = 1, optimize_inverse_dictionary_lookup = 0"))


# The renderer as ONE persistent streaming query per session (render_live). It wakes up every millisecond; at the start of every frame
# period (1/{fps} s on the engine's clock) it renders the frame for the simulation time {lag} tics behind the engine's clock (so tic ⌊t⌋+1 exists for the interpolation)
# and the row (n, t, px) goes straight out of the HTTP response: the page paints frames as they arrive. No query per frame, no
# planning per frame. A frame whose time has passed (the server was busy) or whose tics are not there yet is skipped, never queued.
LIVE_RENDER_SRC = """SELECT n, s, [TT] AS TF, toUInt64(0) AS PVT, toUInt16(0) AS PVK FROM (
      SELECT n, s, CT0 + (due - CW0) * 35 / 1000 - {lag:Float64} AS TT, PZ, PER, ph
      FROM (
        SELECT k, s, CW0, CT0, PZ, PER, NOW1,
               toUInt64(if(PER > 0, intDiv(NOW1 - CW0, greatest(PER, 1)), toInt64(k) * {shards:UInt8} + {shard:UInt8})) AS n, if(PER > 0, CW0 + toInt64(n) * PER, NOW1) AS due, if(PER > 0, (NOW1 - CW0) % greatest(PER, 1), 0) AS ph
        FROM (
          SELECT number AS k, toUInt64({sess:UInt64}) + 0 * number AS s,
                 toUnixTimestamp64Milli(joinGet('doom.eng_clock', 'w0', s)) AS CW0, joinGet('doom.eng_clock', 't0', s) AS CT0,
                 joinGet('doom.eng_clock', 'paused', s) AS PZ, toInt64(if({fps:UInt16} = 0, 0, intDiv(1000, {fps:UInt16}))) AS PER,
                 toUnixTimestamp64Milli(nowInBlock64(3)) AS NOW1
          FROM (SELECT number FROM system.numbers WHERE sleepEachRow(0.001) = 0))))
    -- a frame is drawn on the first wake-up after its time (frame n is due at w0 + n·period); a busy server skips frames, never queues them
    -- several streams share the frames (stream i draws the frames with n % shards = i), each on its own core
    WHERE PZ = 0 AND TT >= 0 AND (PER = 0 OR (ph < 2 AND n % {shards:UInt8} = {shard:UInt8}))
      AND joinGet('doom.sim_tl', 'tick', s, toUInt16((toUInt64(floor(TT)) + 1) % """ + str(RING) + """)) = toUInt64(floor(TT)) + 1"""

def render_live():
    return ("-- Persistent streaming renderer (v0.2, see gen_sim.py render_live). parameters: sess, map, W, H, fps (0 = as fast as it can), lag (tics), life (s),\n"
            "--   shard / shards: this stream draws the frames with n % shards = shard\n"
            "-- → an endless stream of (n UInt64 frame number, t Float64 simulation time, px Array(UInt8) column-major W·H palette indices)\n"
            + render_arr_sql(LIVE_RENDER_SRC, "toUInt64({map:UInt8})",
                             "max_threads = 1, max_block_size = 1, optimize_inverse_dictionary_lookup = 0, max_execution_time = {life:UInt32}, "
                             "timeout_overflow_mode = 'break', function_sleep_max_microseconds_per_block = 3000000, "
                             "query_profiler_real_time_period_ns = 0, query_profiler_cpu_time_period_ns = 0"))


if __name__ == '__main__':
    import json
    progs = programs()
    out = [TABLES, "DROP TABLE IF EXISTS rframe;", RFRAME_TABLE + ";"]
    # (re)loading this file replaces its own programs only
    out.append("DELETE FROM programs WHERE name IN (" + ", ".join(f"'{k}'" for k in progs) + ");")
    for k, v in progs.items():
        out.append(f"INSERT INTO programs SELECT '{k}', {G.lit(G.strip(v))};")
    open(ROOT + 'sql/15_sim.sql', 'w').write("\n".join(out) + "\n")
    print("ok", {k: len(v) for k, v in progs.items()})
