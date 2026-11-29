-- Render program (doom.programs 'render').  parameters: sess, W, H
-- → rows of (pixel number UInt32, palette index UInt8). The client just writes each row to its pixel in the order received.
--   Within each screen column rows come out far → near (painter's algorithm), because the occlusion window runs in descending distance.
-- Walls, sprites (billboards facing the viewer) and the first-person weapon share one table (render_objs) and one pipeline.
--   kind 0 wall / 1 sprite / 2 weapon / 3 grate (transparent middle texture of a two-sided line: placed like a wall, occludes nothing like a sprite)
--   span kinds: 0 ceiling 1 floor 2 middle wall 3 upper wall 4 lower wall 5 sky 6 sprite 7 sprite (mirrored) 8 grate (repeats horizontally)
-- Design notes (measured): no JOIN, UNION or GROUP BY (each is expensive to plan), only the needed columns per layer, 2 Dictionary lookups per pixel.
-- Viewpoint: extrapolated by the time since the last tick (in tics) using momentum and turn input (so the view stays smooth with long tick intervals).
--   The maximum extrapolation (ext) is stored by the tick after checking the path is free of walls.
WITH toUInt64({sess:UInt64}) AS s,
     toUInt64(joinGet('doom.player_live', 'map', s)) AS M,
     least(5., greatest(0., dateDiff('millisecond', joinGet('doom.player_live', 'ts', s), now64(3)) * 0.035)) AS el0,
     least(el0, joinGet('doom.player_live', 'ext', s)) AS el,
     joinGet('doom.player_live', 'x', s) + joinGet('doom.player_live', 'momx', s) * el AS px,
     joinGet('doom.player_live', 'y', s) + joinGet('doom.player_live', 'momy', s) * el AS py,
     -- view bob (P_CalcHeight): bob = min(16, (momx² + momy²) / 4), the eye moves ± bob/2 over 20 tics; a dead player's eye sinks to 6
     least(16., (pow(joinGet('doom.player_live', 'momx', s), 2) + pow(joinGet('doom.player_live', 'momy', s), 2)) / 4) AS BOB,
     joinGet('doom.player_live', 'z', s) + if(joinGet('doom.mon_live', 'dead', s) = 1, 6, 41 + BOB / 2 * sin(2 * pi() * joinGet('doom.player_live', 'tick', s) / 20)) AS ez,
     joinGet('doom.player_live', 'angle', s) + (toInt8(bitTest(joinGet('doom.player_live', 'keys', s), 2)) - toInt8(bitTest(joinGet('doom.player_live', 'keys', s), 3)))
        * if(bitTest(joinGet('doom.player_live', 'keys', s), 6), 0.1227, 0.0614) * el0 AS pa,
     cos(pa) AS ca, sin(pa) AS sa,
     joinGet('doom.player_live', 'fl', s) AS FL, joinGet('doom.player_live', 'cl', s) AS CL,
     joinGet('doom.player_live', 'picked', s) AS PK, toFloat64(joinGet('doom.player_live', 'tick', s)) AS TK,
     M * 65536 + joinGet('doom.player_live', 'sector', s) AS psec,
     dictGet('doom.dict_vis', 'vis', psec) AS VIS,
     -- monster positions, sectors, states and the current weapon come from the combat state (doom.mon_live)
     joinGet('doom.mon_live', 'mx', s) AS MX, joinGet('doom.mon_live', 'my', s) AS MY,
     joinGet('doom.mon_live', 'ms', s) AS MS, joinGet('doom.mon_live', 'msec', s) AS MSEC,
     -- hit effects (x, y, z, 1 puff / 2 blood, time created): puff PUFF A–D 4 frames × 4 tics, blood BLUD C·B·A 3 frames × 8 tics (original durations)
     -- hit effects and teleport fog: the combat tick's list plus the player tick's teleports
     arrayConcat(joinGet('doom.mon_live', 'fx', s), joinGet('doom.player_live', 'tfog', s)) AS FX,
     -- dropped items (x, y, sector, 1 clip / 2 shotgun): where a zombie died
     joinGet('doom.mon_live', 'drops', s) AS DR,
     -- missiles (x, y, z, vx, vy, kind, owner, state 0 flying / 1-2 exploding, state time): fullbright, flight frames alternate, explosion frames by age
     joinGet('doom.mon_live', 'mis', s) AS MIS,
     -- the weapon being held (1–8) and its animation. Doom's psprite sequences (info.c durations), counted in tics from the shot: (frame 1=A..4=D, tic it ends);
     --   after the last entry it is back to A (the chainsaw idles A/B). The muzzle flash is a second, fullbright psprite drawn over the weapon.
     --   fire_ts is stamped when the combat query starts and becomes visible about one combat query (~150 ms) later, so the clock starts from there.
     greatest(1, joinGet('doom.mon_live', 'wcur', s)) AS WS,
     greatest(0, dateDiff('millisecond', joinGet('doom.mon_live', 'fire_ts', s), now64(3)) - 150) * 0.035 AS FE,
     toUInt8(greatest(arrayFirst(q -> FE < q.2, CAST([[(3,4),(4,9),(3,13),(2,18)], [(2,6),(3,10),(2,15)], [(1,7),(2,12),(3,17),(4,21),(3,26),(2,31)], [(1,4),(2,8)], [(2,12)], [(1,3),(2,23)], [(2,30)], [(3,4),(4,8)]], 'Array(Array(Tuple(UInt8, Float64)))')[WS]).1,
                      if(WS = 8, 1 + intDiv(toInt64(intDiv(toUnixTimestamp64Milli(now64(3)) * 35, 1000)), 4) % 2, 1))) AS WF,
     arrayFirst(q -> FE < q.2, CAST([[], [(1,7)], [(1,4),(2,7)], [(1,5)], [(1,3),(2,7),(3,11),(4,15)], [(1,4)], [(1,11),(2,17)], []], 'Array(Array(Tuple(UInt8, Float64)))')[WS]).1 AS FF,
     -- clocks: animated texture frame (every 8 tics = 229 ms), tics for light effects (35/s)
     toUInt64(intDiv(toUnixTimestamp64Milli(now64(3)), 229)) AS AT, toInt64(intDiv(toUnixTimestamp64Milli(now64(3)) * 35, 1000)) AS LT,
     -- powerups fix the colormap like Doom's fixedcolormap: invulnerability = 32 (inverse grey), light amp visor = 1; both blink in their last 4 seconds
     joinGet('doom.player_live', 'lt', s) AS LTO,   -- sector light levels changed by light-change lines
     arrayMap(w -> w.1, arrayFilter(w -> w.3 = 1 OR TK - toFloat64(w.2) < 35, joinGet('doom.player_live', 'sw', s))) AS SWA,   -- switches showing SW2
     multiIf(joinGet('doom.player_live', 'skill', s) <= 2, 1, joinGet('doom.player_live', 'skill', s) = 3, 2, 4) AS SKB,   -- thing flag bit of this skill
     joinGet('doom.mon_live', 'pw', s) AS PW, toInt64(joinGet('doom.mon_live', 'mtick', s)) AS MTK,
     multiIf(length(PW) = 6 AND (toInt64(PW[1]) - MTK > 128 OR (toInt64(PW[1]) > MTK AND bitAnd(toInt64(PW[1]) - MTK, 8) != 0)), 32,
             length(PW) = 6 AND (toInt64(PW[6]) - MTK > 128 OR (toInt64(PW[6]) > MTK AND bitAnd(toInt64(PW[6]) - MTK, 8) != 0)), 1, -1) AS FIXCM,
     {W:UInt16} AS W, {H:UInt16} AS H, W / 2 AS proj, intDiv(H, 2) AS cy   -- integer like Doom's centery: with odd H the horizon row (cy - r - 0.5 = 0) went infinite and left a black line
SELECT toUInt32(r * W + c) AS i,
       dictGetUInt8('doom.dict_cmap', 'c', toUInt64(
           multiIf(FIXCM >= 0, FIXCM, tp.1 >= 9, 28, tp.1 = 5, 0,
                   tp.1 <= 1, greatest(0, least(31, fsm - intDiv(intDiv(160, least(127, toInt32(least(abs(pt), 1e6) / 16)) + 1), 2))),
                   wl)) * 256
         + if(tp.1 >= 6, toUInt64(stc - 1),
              dictGetUInt8('doom.dict_texel', 'c',
                  tp.4 + toUInt64((toInt64(floor(u)) % tp.2 + tp.2) % tp.2) * tp.3 + toUInt64((toInt64(floor(v)) % tp.3 + tp.3) % tp.3)))) AS col
FROM (
    -- 3) hits → vertical spans. Walls have 5 templates (ceiling/floor/middle/upper/lower), sprites and the weapon have 1
    SELECT c, k, rx, ry, t, udist, xoff, fsm, tpl2 AS tpl,
        greatest(0, least(31, wsm - intDiv(least(47, toInt32(2560 / greatest(t, 1))), 2))) AS wl,
        -- grate: like the original, top = (higher floor + texture height if lower-unpegged, else lower ceiling) + y offset, drawn once (no vertical repeat), clipped to the gap between the two sectors
        multiIf(kind = 3, [arrayMap(m -> (greatest(cy - (m - ez) * proj / t, yc_n, yc_r, clip_top), least(cy - (m - tpl2[1].3 - ez) * proj / t, yf_n, yf_r, clip_bot)),
                                    [if(tpl2[1].5 = 6, greatest(n_floor, r_floor), least(n_ceil, r_ceil)) + tpl2[1].6])[1]],
                kind != 0, [(greatest(yc_n, clip_top), least(yf_n, clip_bot))],
          [ (clip_top, least(if(both_sky, yc_r, yc_n), clip_bot)),
            (greatest(yf_n, clip_top), clip_bot),
            (if(two_sided, 0, greatest(yc_n, clip_top)), if(two_sided, 0, least(yf_n, clip_bot))),
            (if(two_sided AND NOT both_sky, greatest(yc_n, clip_top), 0), if(two_sided AND NOT both_sky, least(yc_r, clip_bot), 0)),
            (if(two_sided, greatest(yf_r, clip_top), 0), if(two_sided, least(yf_n, clip_bot), 0)) ]) AS ys,
        [n_ceil, n_floor, r_ceil, r_floor, least(n_ceil, r_ceil), greatest(n_floor, r_floor)] AS hts
    FROM (
        -- 2) occlusion: per column, the open interval left by hits 'nearer than me' = max over the later rows of a descending-distance window
        --    sprites occlude nothing (open interval unchanged), and the weapon is never occluded (last, full interval).
        SELECT c, k, rx, ry, t, udist, xoff, fsm, wsm, tpl2, kind, two_sided, both_sky, yc_n, yf_n, yc_r, yf_r,
            n_ceil, n_floor, r_ceil, r_floor,
            if(kind = 2, 0, greatest(0, ifNull(max(open_top) OVER w, 0))) AS clip_top,
            if(kind = 2, H, least(H, ifNull(H - max(H - open_bot) OVER w, H))) AS clip_bot
        FROM (
            -- 1b) project to screen y
            SELECT c, k, rx, ry, t, ord, udist, xoff, tpl2, kind, two_sided, both_sky, fsm, wsm, n_ceil, n_floor, r_ceil, r_floor,
                   cy - (n_ceil - ez) * proj / t AS yc_n, cy - (n_floor - ez) * proj / t AS yf_n,
                   cy - (r_ceil - ez) * proj / t AS yc_r, cy - (r_floor - ez) * proj / t AS yf_r,
                   if(kind != 0, 0, if(two_sided, greatest(yc_n, yc_r), H)) AS open_top,
                   if(kind != 0, H, if(two_sided, least(yf_n, yf_r), 0)) AS open_bot
            FROM (
                -- 1a) ray × (wall | billboard) intersection. Heights come from the session state arrays (doors and lifts included)
                SELECT c, k, rx, ry, kind, xoff, two_sided, both_sky, flat_startmap AS fsm,
                       wall_startmap AS wsm,
                       ((ax - px) * ey - (ay - py) * ex) / den AS t,
                       if(kind = 2, if(wsel >= 16, -2, -1), t) AS ord,   -- the flash comes after (on top of) the weapon
                       ((ax - px) * ry - (ay - py) * rx) / den * ln AS udist,
                       if(kind IN (0, 3), tpl, [(toUInt8(6 + fr.2 + if(kind = 1 AND bitAnd(wsel, 8) != 0, 3, 0)), fr.3, fr.4, fr.7, toUInt8(1), 0.)]) AS tpl2,   -- 9/10 = spectre (fuzz)
                       multiIf(kind IN (0, 3), CL[ni], kind = 1, if(fz > -1e8, fz, FL[ni]) + fr.6, ez + 68 + fr.6 - BOB * abs(sin(2 * pi() * TK / 64))) AS n_ceil,
                       multiIf(kind IN (0, 3), FL[ni], n_ceil - fr.4) AS n_floor,
                       CL[ri] AS r_ceil, FL[ri] AS r_floor
                FROM (
                    SELECT c, k, rx, ry, kind, xoff, tpl, two_sided, both_sky, flat_startmap, wall_startmap, ni, ri, fr, ax, ay, ex, ey, ln, fz, wsel,
                           rx * ey - ry * ex AS den
                    FROM (
                        SELECT c, (c + 0.5 - W / 2) / (W / 2) AS k, cos(pa) + k * sin(pa) AS rx, sin(pa) - k * cos(pa) AS ry,
                               kind, sxoff AS xoff, atpl AS tpl, two_sided, both_sky, lsm.1 AS flat_startmap, lsm.2 AS wall_startmap, ni, ri, fz, wsel,
                               -- sprites: viewing angle → one of 8 rotation frames. weapon: 160 units ahead, 159 to the left of the viewpoint (same screen placement as Doom's psprites)
                               if(kind IN (0, 3), (toUInt64(0), toUInt8(0), toUInt32(0), toUInt32(0), toInt16(0), toInt16(0), toUInt64(0)),
                                  rots[toUInt8(floor(((atan2(y1 - py, x1 - px) - ta + 9 * pi() / 8)
                                        - floor((atan2(y1 - py, x1 - px) - ta + 9 * pi() / 8) / (2 * pi())) * 2 * pi()) / (pi() / 4))) % 8 + 1]) AS fr,
                               multiIf(kind IN (0, 1, 3), x1, px + 160 * cos(pa) - (159 - BOB * cos(2 * pi() * TK / 64)) * sin(pa)) - if(kind IN (0, 3), 0, fr.5 * sin(pa)) AS ax,   -- weapon bob
                               multiIf(kind IN (0, 1, 3), y1, py + 160 * sin(pa) + (159 - BOB * cos(2 * pi() * TK / 64)) * cos(pa)) + if(kind IN (0, 3), 0, fr.5 * cos(pa)) AS ay,
                               if(kind IN (0, 3), x2 - x1, fr.3 * sin(pa)) AS ex, if(kind IN (0, 3), y2 - y1, -fr.3 * cos(pa)) AS ey,
                               if(kind IN (0, 3), len, toFloat64(fr.3)) AS ln
                        FROM (
                            -- 2) culling: REJECT (the original sector visibility table: only sectors visible from the player's sector) → front side → 90° view
                                    -- animated textures: point the template base at the current frame. light effects: shift the colormap by the difference between the sector's current and base light (the weapon uses the player's sector)
                                    SELECT kind, x1, y1, x2, y2, len, two_sided, both_sky, sxoff, ni, ri, rots, ta, hw, fz, wsel,
                                           arrayMap(t -> (t.1, t.2, t.3, if(t.1 >= 5, t.4, arrayMap(a -> if(a.1 <= 1, t.4, toUInt64(a.3 + ((a.2 + AT) % a.1) * a.4)), [dictGet('doom.dict_anim', ('n', 'k', 'b0', 'sz'), t.4)])[1]), t.5, t.6), arrayMap(t -> (t.1, t.2, t.3, if(t.1 < 5 AND kind = 0 AND has(SWA, tid), dictGetOrDefault('doom.dict_switch', 'b', t.4, t.4), t.4), t.5, t.6), tpl)) AS atpl,
                                           arrayMap(d -> (greatest(0, least(60, toInt64(flat_startmap) + d)), greatest(0, least(60, toInt64(if(kind = 2, if(wsel >= 16, 0, (15 - least(15, intDiv(dictGetInt16('doom.dict_sector', 'light', psec), 16))) * 4), wall_startmap)) + d))),
                                                    [if(fx > 0 OR mslot > 0 OR (kind = 2 AND wsel >= 16), 0, arrayMap(o -> (intDiv(dictGetInt16('doom.dict_sector', 'light', M * 65536 + o.1), 16) - intDiv(o.2, 16)) * 4, arrayFilter(o -> toUInt64(o.1) = if(kind = 2, toUInt64(psec - M * 65536), toUInt64(ni) - 1), LTO))[1] + arrayMap(q -> if(q.1 = 0, 0, (intDiv(q.2, 16) - intDiv(multiIf(q.1 IN (2, 4, 13), if((LT + q.4) % 20 < 5, toInt64(q.2), toInt64(q.3)), q.1 IN (3, 12), if((LT + q.4) % 40 < 5, toInt64(q.2), toInt64(q.3)), q.1 = 8, q.3 + toInt64(abs((LT * 8 + q.4) % (2 * greatest(1, q.2 - q.3)) - greatest(1, q.2 - q.3))), q.1 = 1, if(cityHash64(q.4, intDiv(LT, 8)) % 5 = 0, toInt64(q.2), toInt64(q.3)), greatest(toInt64(q.3), q.2 - toInt64(cityHash64(q.4, intDiv(LT, 4)) % 4) * 16)), 16)) * 4), [dictGet('doom.dict_slight', ('spec', 'lmax', 'lmin', 'phase'), if(kind = 2, psec, M * 65536 + ni - 1))])[1])])[1] AS lsm,
                                           ((x1 - px) * ca + (y1 - py) * sa) AS f1, ((x1 - px) * sa - (y1 - py) * ca) AS s1, ((x2 - px) * ca + (y2 - py) * sa) AS f2, ((x2 - px) * sa - (y2 - py) * ca) AS s2
                                    FROM (
                                        -- 1) only this map's objects (primary key range read). Monsters use their current position, sector and state (2 alternating walk frames / attack / pain / corpse),
                                        --    and face the player when awake. Only the weapon being held. Hit effects (fx slots) use position, height and age from the session array
                                        SELECT kind, tid, fx, mslot, wsel,
                                               multiIf(mi > 0, MX[mi], fx > 0, FX[fx].1, dr > 0, DR[dr].1, mslot > 0, MIS[mslot].1, x1) AS x1, multiIf(mi > 0, MY[mi], fx > 0, FX[fx].2, dr > 0, DR[dr].2, mslot > 0, MIS[mslot].2, y1) AS y1,
                                               multiIf(mi > 0, MX[mi], fx > 0, FX[fx].1, dr > 0, DR[dr].1, mslot > 0, MIS[mslot].1, x2) AS x2, multiIf(mi > 0, MY[mi], fx > 0, FX[fx].2, dr > 0, DR[dr].2, mslot > 0, MIS[mslot].2, y2) AS y2,
                                               len, two_sided, both_sky, xoff + if(scroll, TK, 0) AS sxoff, flat_startmap,
                                               -- puffs are fullbright like the original, blood uses the light of the player's sector
                                               multiIf(mslot > 0, 0, fx > 0, if(FX[fx].4 IN (1, 3), 0, (15 - least(15, intDiv(dictGetInt16('doom.dict_sector', 'light', psec), 16))) * 4),
                                                       dr > 0, (15 - least(15, intDiv(dictGetInt16('doom.dict_sector', 'light', M * 65536 + DR[dr].3), 16))) * 4, wall_startmap) AS wall_startmap,
                                               multiIf(mi > 0, toUInt16(MSEC[mi] + 1), dr > 0, toUInt16(DR[dr].3 + 1), ni) AS ni,
                                               multiIf(mi > 0, toUInt16(MSEC[mi] + 1), dr > 0, toUInt16(DR[dr].3 + 1), ri) AS ri, tpl,
                                               dateDiff('millisecond', FX[fx].5, now64(3)) AS fage, dateDiff('millisecond', MIS[mslot].9, now64(3)) AS mage,
                                               rotset[multiIf(mi > 0, multiIf(MS[mi] = 4, 5, MS[mi] = 3, 4, MS[mi] = 2, 3, MS[mi] = 1, 1 + toUInt8(intDiv(toUInt64(TK), 6) % 2), 1),
                                                              fx > 0, multiIf(FX[fx].4 = 1, 1 + least(3, intDiv(fage, 115)), FX[fx].4 = 3, 8 + least(9, intDiv(fage, 171)), 5 + least(2, intDiv(fage, 230))),
                                                              dr > 0, DR[dr].4,
                                                              mslot > 0, if(MIS[mslot].8 = 0, 1 + intDiv(mage, 114) % 2, 3 + least(length(rotset) - 3, intDiv(mage, 115))),
                                                              kind = 2, if(wsel >= 16, FF, WF), 1)] AS rots,
                                               multiIf(mi > 0 AND MS[mi] IN (1, 2, 3), atan2(py - MY[mi], px - MX[mi]), mslot > 0, atan2(MIS[mslot].5, MIS[mslot].4), ta) AS ta, hw,
                                               multiIf(fx > 0, FX[fx].3, mslot > 0, MIS[mslot].3 - 8, -1e9) AS fz
                                        FROM doom.render_objs
                                        WHERE map IN (0, M) AND (kind != 2 OR ((wsel = WS OR (wsel = 16 + WS AND FF > 0)) AND joinGet('doom.mon_live', 'dead', s) = 0))
                                          AND (fx = 0 OR (fx <= length(FX) AND fage < multiIf(FX[fx].4 = 1, 460, FX[fx].4 = 3, 1710, 690))) AND (dr = 0 OR dr <= length(DR))
                                          AND (kind != 1 OR bitAnd(wsel, SKB) != 0) AND NOT (mi > 0 AND MS[mi] = 5)   -- this skill's things; monsters absent on it
                                          AND (mslot = 0 OR (mslot <= length(MIS) AND MIS[mslot].6 = mkind AND (MIS[mslot].8 = 0 OR mage < (length(rotset) - 2) * 115)))
                                    )
                                    WHERE kind = 2 OR ((fx > 0 OR mslot > 0 OR VIS[ni] = 1) AND NOT (kind = 1 AND has(PK, tid)) AND (
                                          (kind = 1 AND f1 > 1 AND abs(s1) < f1 + hw)
                                       OR (kind IN (0, 3) AND (x2 - x1) * (py - y1) - (y2 - y1) * (px - x1) < 0 AND NOT (f1 < 1 AND f2 < 1)
                                           AND NOT (s1 > f1 AND s2 > f2) AND NOT (-s1 > f1 AND -s2 > f2))))
                        ) ARRAY JOIN range(toInt32(W)) AS c
                    )
                )
                WHERE den != 0 AND t > 1 AND udist BETWEEN 0 AND ln
            )
        )
        WINDOW w AS (PARTITION BY c ORDER BY ord DESC ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING)
    )
    WHERE clip_top < clip_bot
)
ARRAY JOIN tpl AS tp, ys AS y
-- 4) spans → pixels: (u, v) → one texel Dictionary lookup + one COLORMAP Dictionary lookup (transparent sprite texels are dropped)
ARRAY JOIN range(greatest(0, toInt32(ceil(y.1 - 0.5))), least(H, toInt32(ceil(y.2 - 0.5)))) AS r
WHERE y.2 > y.1 AND tp.2 > 0
  AND isFinite(((if(tp.5 = 0, 0, hts[tp.5]) + tp.6) AS vt) - ez)
  AND isFinite((vt - ez) * proj / (cy - r - 0.5) AS pt)
  AND isFinite(multiIf(tp.1 = 5, floor((pa - atan(k)) / (2 * pi()) * 1024), tp.1 <= 1, px + pt * rx, xoff + udist) AS u)
  AND isFinite(multiIf(tp.1 = 5, r * 200 / H, tp.1 <= 1, -(py + pt * ry), vt - (ez - (r + 0.5 - cy) * t / proj)) AS v)
  -- spectre: Doom's fuzz darkens what is behind; approximated by a shimmering dark dither of the sprite
  AND (tp.1 < 9 OR (r + c + toUInt32(AT)) % 2 = 0)
  AND (tp.1 < 6 OR (dictGetUInt16('doom.dict_sprtex', 'c',
          tp.4 + toUInt64(if(tp.1 = 8, (toInt64(floor(u)) % tp.2 + tp.2) % tp.2, least(tp.2 - 1, greatest(0, if(tp.1 IN (7, 10), tp.2 - 1 - toInt64(floor(u)), toInt64(floor(u))))))) * tp.3
               + toUInt64(least(tp.3 - 1, greatest(0, toInt64(floor(v)))))) AS stc) != 0)
-- Plan optimisation off: this query spends ~18 ms in plan optimisation (QueryPlanOptimize) alone and gains nothing. Off, the output is identical and 5–20 % faster (measured at widths 320–960 on 3 maps).
SETTINGS max_threads = 1, optimize_inverse_dictionary_lookup = 0, query_plan_enable_optimizations = 0
