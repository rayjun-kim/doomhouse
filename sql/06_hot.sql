-- 06: tables for the rendering hot path (all maps). Each side has 5 "span templates" packed into one array,
--     to keep the number of columns the render query handles (= analysis and sort cost) as small as possible.
--     template: (kind, tw, th, tbase, ref, off)  order: [ceiling (or sky), floor, middle wall, upper wall, lower wall]
--       kind: 0 ceiling 1 floor 2 middle 3 upper 4 lower 5 sky
--       ref/off: texture reference height = (current height of the ref sector plane) + off.  ref 1 front ceiling 2 front floor 3 back ceiling 4 back floor 0 none
--       (heights are read from the state arrays at render time, so textures move with doors and lifts like in Doom)
DROP TABLE IF EXISTS sides_hot;
CREATE TABLE sides_hot ENGINE = MergeTree ORDER BY map AS
SELECT map, toUInt32(id) AS lid, x1, y1, x2, y2, len, two_sided, both_sky, xoff, scroll, flat_startmap, wall_startmap,   -- lid: line id (switch textures)
       toUInt16(n_sec + 1) AS ni, toUInt16(if(two_sided, r_sec + 1, n_sec + 1)) AS ri,
       CAST([
         (if(n_sky, 5, 0), if(n_sky, sky_w, 64), if(n_sky, sky_h, 64), if(n_sky, sky_b, ce_b), 1, 0.),
         (1, 64, 64, fl_b, 2, 0.),
         (2, mi_w, mi_h, mi_b, if(lpeg, 2, 1), if(lpeg, mi_h, 0) + yoff),
         (3, up_w, up_h, up_b, if(upeg, 1, 3), if(upeg, 0, up_h) + yoff),
         (4, lo_w, lo_h, lo_b, if(lpeg, 1, 4), yoff)
       ], 'Array(Tuple(UInt8, UInt32, UInt32, UInt64, UInt8, Float64))') AS tpl
FROM sides;
