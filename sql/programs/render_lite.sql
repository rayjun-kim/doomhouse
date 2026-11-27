-- Lightweight render program (doom.programs 'render_lite'): the scene only, no sprites or weapon. parameters: sess, W, H
-- The level the auto-tuner uses when CPU is short. The query text is shorter, so analysis costs about half.
-- Viewpoint: extrapolated by the time since the last tick (in tics) using momentum and turn input (so the view stays smooth with long tick intervals).
--   The maximum extrapolation (ext) is stored by the tick after checking the path is free of walls.
WITH toUInt64({sess:UInt64}) AS s,
     toUInt64(joinGet('doom.player_live', 'map', s)) AS M,
     least(5., greatest(0., dateDiff('millisecond', joinGet('doom.player_live', 'ts', s), now64(3)) * 0.035)) AS el0,
     least(el0, joinGet('doom.player_live', 'ext', s)) AS el,
     joinGet('doom.player_live', 'x', s) + joinGet('doom.player_live', 'momx', s) * el AS px,
     joinGet('doom.player_live', 'y', s) + joinGet('doom.player_live', 'momy', s) * el AS py,
     joinGet('doom.player_live', 'z', s) + 41 AS ez,
     joinGet('doom.player_live', 'angle', s) + (toInt8(bitTest(joinGet('doom.player_live', 'keys', s), 2)) - toInt8(bitTest(joinGet('doom.player_live', 'keys', s), 3)))
        * if(bitTest(joinGet('doom.player_live', 'keys', s), 6), 0.1227, 0.0614) * el0 AS pa,
     cos(pa) AS ca, sin(pa) AS sa,
     joinGet('doom.player_live', 'fl', s) AS FL, joinGet('doom.player_live', 'cl', s) AS CL,
     joinGet('doom.player_live', 'picked', s) AS PK, toFloat64(joinGet('doom.player_live', 'tick', s)) AS TK,
     M * 65536 + joinGet('doom.player_live', 'sector', s) AS psec,
     dictGet('doom.dict_vis', 'vis', psec) AS VIS,
     -- clocks: animated texture frame (every 8 tics = 229 ms), tics for light effects (35/s)
     toUInt64(intDiv(toUnixTimestamp64Milli(now64(3)), 229)) AS AT, toInt64(intDiv(toUnixTimestamp64Milli(now64(3)) * 35, 1000)) AS LT,
     {W:UInt16} AS W, {H:UInt16} AS H, W / 2 AS proj, intDiv(H, 2) AS cy   -- integer like Doom's centery: with odd H the horizon row (cy - r - 0.5 = 0) went infinite and left a black line
SELECT toUInt32(r * W + c) AS i,
       dictGetUInt8('doom.dict_cmap', 'c', toUInt64(
           multiIf(tp.1 = 5, 0,
                   tp.1 <= 1, greatest(0, least(31, fsm - intDiv(intDiv(160, least(127, toInt32(least(abs(pt), 1e6) / 16)) + 1), 2))),
                   wl)) * 256
         + dictGetUInt8('doom.dict_texel', 'c',
             tp.4 + toUInt64((toInt64(floor(u)) % tp.2 + tp.2) % tp.2) * tp.3 + toUInt64((toInt64(floor(v)) % tp.3 + tp.3) % tp.3))) AS col
FROM (
    -- 3) per hit, the screen y range [y0, y1) of the 5 spans + each span's reference height (moves with doors and lifts)
    SELECT c, k, rx, ry, t, udist, xoff, fsm, tpl,
        greatest(0, least(31, wsm - intDiv(least(47, toInt32(2560 / greatest(t, 1))), 2))) AS wl,
        [ (clip_top, least(if(both_sky, yc_r, yc_n), clip_bot)),
          (greatest(yf_n, clip_top), clip_bot),
          (if(two_sided, 0, greatest(yc_n, clip_top)), if(two_sided, 0, least(yf_n, clip_bot))),
          (if(two_sided AND NOT both_sky, greatest(yc_n, clip_top), 0), if(two_sided AND NOT both_sky, least(yc_r, clip_bot), 0)),
          (if(two_sided, greatest(yf_r, clip_top), 0), if(two_sided, least(yf_n, clip_bot), 0)) ] AS ys,
        [n_ceil, n_floor, r_ceil, r_floor] AS hts
    FROM (
        -- 2) occlusion: per column, accumulate in distance order (window prefix max)
        SELECT c, k, rx, ry, t, udist, xoff, fsm, wsm, tpl, two_sided, both_sky, yc_n, yf_n, yc_r, yf_r,
            n_ceil, n_floor, r_ceil, r_floor,
            greatest(0, ifNull(max(open_top) OVER w, 0)) AS clip_top,
            least(H, ifNull(H - max(H - open_bot) OVER w, H)) AS clip_bot
        FROM (
            -- 1b) project to screen y (with current sector heights)
            SELECT c, k, rx, ry, t, udist, xoff, tpl, two_sided, both_sky, fsm, wsm, n_ceil, n_floor, r_ceil, r_floor,
                   cy - (n_ceil - ez) * proj / t AS yc_n, cy - (n_floor - ez) * proj / t AS yf_n,
                   cy - (r_ceil - ez) * proj / t AS yc_r, cy - (r_floor - ez) * proj / t AS yf_r,
                   if(two_sided, greatest(yc_n, yc_r), H) AS open_top,
                   if(two_sided, least(yf_n, yf_r), 0) AS open_bot
            FROM (
                -- 1a) side × ray intersection (only when the viewpoint is on the side's right)
                SELECT c, k, rx, ry, xoff, tpl, two_sided, both_sky,
                       flat_startmap AS fsm, wall_startmap AS wsm,
                       ((x1 - px) * (y2 - y1) - (y1 - py) * (x2 - x1)) / den AS t,
                       ((x1 - px) * ry - (y1 - py) * rx) / den * len AS udist,
                       CL[ni] AS n_ceil, FL[ni] AS n_floor, CL[ri] AS r_ceil, FL[ri] AS r_floor
                FROM (
                    SELECT c, (c + 0.5 - W / 2) / (W / 2) AS k, cos(pa) + k * sin(pa) AS rx, sin(pa) - k * cos(pa) AS ry,
                           rx * (y2 - y1) - ry * (x2 - x1) AS den,
                           x1, y1, x2, y2, len, sxoff AS xoff, atpl AS tpl, two_sided, both_sky, lsm.1 AS flat_startmap, lsm.2 AS wall_startmap, ni, ri
                    FROM (
                                -- REJECT (only sectors visible from the player's sector) → front side → 90° view
                                -- animated textures (current frame) and sector light effects (colormap shift) work as in render
                                SELECT x1, y1, x2, y2, len, xoff + if(scroll, TK, 0) AS sxoff, two_sided, both_sky, ni, ri,
                                       arrayMap(t -> (t.1, t.2, t.3, if(t.1 >= 5, t.4, arrayMap(a -> if(a.1 <= 1, t.4, toUInt64(a.3 + ((a.2 + AT) % a.1) * a.4)), [dictGet('doom.dict_anim', ('n', 'k', 'b0', 'sz'), t.4)])[1]), t.5, t.6), tpl) AS atpl,
                                       arrayMap(d -> (greatest(0, least(60, toInt64(flat_startmap) + d)), greatest(0, least(60, toInt64(wall_startmap) + d))),
                                                [arrayMap(q -> if(q.1 = 0, 0, (intDiv(q.2, 16) - intDiv(multiIf(q.1 IN (2, 4, 13), if((LT + q.4) % 20 < 5, toInt64(q.2), toInt64(q.3)), q.1 IN (3, 12), if((LT + q.4) % 40 < 5, toInt64(q.2), toInt64(q.3)), q.1 = 8, q.3 + toInt64(abs((LT * 8 + q.4) % (2 * greatest(1, q.2 - q.3)) - greatest(1, q.2 - q.3))), q.1 = 1, if(cityHash64(q.4, intDiv(LT, 8)) % 5 = 0, toInt64(q.2), toInt64(q.3)), greatest(toInt64(q.3), q.2 - toInt64(cityHash64(q.4, intDiv(LT, 4)) % 4) * 16)), 16)) * 4), [dictGet('doom.dict_slight', ('spec', 'lmax', 'lmin', 'phase'), M * 65536 + ni - 1)])[1]])[1] AS lsm,
                                       ((x1 - px) * ca + (y1 - py) * sa) AS f1, ((x1 - px) * sa - (y1 - py) * ca) AS s1, ((x2 - px) * ca + (y2 - py) * sa) AS f2, ((x2 - px) * sa - (y2 - py) * ca) AS s2
                                FROM doom.sides_hot
                                WHERE map = M AND VIS[ni] = 1 AND (x2 - x1) * (py - y1) - (y2 - y1) * (px - x1) < 0
                                  AND NOT (f1 < 1 AND f2 < 1) AND NOT (s1 > f1 AND s2 > f2) AND NOT (-s1 > f1 AND -s2 > f2)
                    ) ARRAY JOIN range(toInt32(W)) AS c
                )
                WHERE den != 0 AND t > 1 AND udist BETWEEN 0 AND len
            )
        )
        WINDOW w AS (PARTITION BY c ORDER BY t ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)
    )
    WHERE clip_top < clip_bot
)
ARRAY JOIN tpl AS tp, ys AS y
-- 4) spans → pixels: (u, v) → one texel Dictionary lookup + one COLORMAP Dictionary lookup
ARRAY JOIN range(greatest(0, toInt32(ceil(y.1 - 0.5))), least(H, toInt32(ceil(y.2 - 0.5)))) AS r
WHERE y.2 > y.1 AND tp.2 > 0
  AND isFinite(((if(tp.5 = 0, 0, hts[tp.5]) + tp.6) AS vt) - ez)
  AND isFinite((vt - ez) * proj / (cy - r - 0.5) AS pt)
  AND isFinite(multiIf(tp.1 = 5, floor((pa - atan(k)) / (2 * pi()) * 1024), tp.1 <= 1, px + pt * rx, xoff + udist) AS u)
  AND isFinite(multiIf(tp.1 = 5, r * 200 / H, tp.1 <= 1, -(py + pt * ry), vt - (ez - (r + 0.5 - cy) * t / proj)) AS v)
SETTINGS max_threads = 1, optimize_inverse_dictionary_lookup = 0
