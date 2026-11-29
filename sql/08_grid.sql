-- 08: map info + precomputed grids for the ticks (all maps). Geometry moves from runtime into data, which keeps the tick query text (= analysis cost) small.
--   grid key = map * 2^24 + cell number.  Each map's origin (x0, y0) and number of cells per row are in dict_mapinfo.
--   fine (16-unit cells): collision lines within 28 of the cell centre (exact distances computed at runtime) + walk trigger lines + the sector at the cell centre
--   use (8-unit cells × 64 directions): the first 'usable' line hit within 72 in that direction

DROP DICTIONARY IF EXISTS dict_trig;
DROP DICTIONARY IF EXISTS dict_vis;
DROP DICTIONARY IF EXISTS dict_mon;
DROP DICTIONARY IF EXISTS dict_thing;
DROP DICTIONARY IF EXISTS dict_start;
DROP DICTIONARY IF EXISTS dict_map;
DROP DICTIONARY IF EXISTS dict_use;
DROP DICTIONARY IF EXISTS dict_fine;
DROP DICTIONARY IF EXISTS dict_cellsec;
DROP DICTIONARY IF EXISTS dict_mapinfo;

-- ── Map info ────────────────────────────────────────────────────────────────
DROP DICTIONARY IF EXISTS dict_mapinfo;
DROP TABLE IF EXISTS mapinfo;
CREATE TABLE mapinfo ENGINE = MergeTree ORDER BY map AS
WITH b AS (SELECT map, min(x) - 64 AS x0, min(y) - 64 AS y0, max(x) + 64 AS x1, max(y) + 64 AS y1 FROM vertexes GROUP BY map),
     st AS (SELECT map, argMin((x, y, angle * pi() / 180), id) AS s FROM things WHERE type = 1 GROUP BY map),
     sc AS (SELECT map, count() AS nsec FROM sectors GROUP BY map)
SELECT toUInt64(b.map) AS map, m.name AS name, b.x0 AS x0, b.y0 AS y0, b.x1 AS x1, b.y1 AS y1,
       toUInt32(ceil((b.x1 - b.x0) / 32)) AS nx32, toUInt32(ceil((b.y1 - b.y0) / 32)) AS ny32,
       toUInt32(ceil((b.x1 - b.x0) / 16)) AS nx16, toUInt32(ceil((b.y1 - b.y0) / 16)) AS ny16,
       toUInt32(ceil((b.x1 - b.x0) / 8)) AS nx8, toUInt32(ceil((b.y1 - b.y0) / 8)) AS ny8,
       st.s.1 AS sx, st.s.2 AS sy, st.s.3 AS sa, toUInt32(sc.nsec) AS nsec,
       -- next map: after M8 comes the next episode's M1 (after E4M8 the game ends = 0), after M9 (secret level) return as in the original
       toUInt8(multiIf(b.map = 35, 0, b.map % 9 = 8, b.map + 2, b.map % 9 = 0,
                       multiIf(b.map = 9, 4, b.map = 18, 15, b.map = 27, 25, 30), b.map + 1)) AS next_map,
       toUInt8(multiIf(b.map = 3, 9, b.map = 14, 18, b.map = 24, 27, b.map = 29, 36,
                       multiIf(b.map = 35, 0, b.map % 9 = 8, b.map + 2, b.map % 9 = 0,
                               multiIf(b.map = 9, 4, b.map = 18, 15, b.map = 27, 25, 30), b.map + 1))) AS secret_map
FROM b JOIN maps m ON m.map = b.map JOIN st ON st.map = b.map JOIN sc ON sc.map = b.map;
CREATE DICTIONARY dict_mapinfo (map UInt64, name String, x0 Float64, y0 Float64, nx32 UInt32, nx16 UInt32, nx8 UInt32,
    sx Float64, sy Float64, sa Float64, nsec UInt32, next_map UInt8, secret_map UInt8)
PRIMARY KEY map SOURCE(CLICKHOUSE(TABLE 'mapinfo' DB 'doom')) LAYOUT(FLAT()) LIFETIME(0);

-- ── Sector at each cell centre (16 units, every cell): the facing side of the nearest line crossed by a +x ray ─────────────
-- Lines are assigned only to the rows they pass through and joined row by row (to avoid every cell × every line)
DROP TABLE IF EXISTS line_rows16;
CREATE TABLE line_rows16 ENGINE = MergeTree ORDER BY (map, fy) AS
SELECT l.map AS map, fy, l.x1 AS x1, l.y1 AS y1, l.x2 - l.x1 AS ex, l.y2 - l.y1 AS ey, l.f_sector AS fs, l.b_sector AS bs
FROM coll_lines l
ARRAY JOIN range(toUInt32(greatest(0, floor((least(l.y1, l.y2) - dictGetFloat64('doom.dict_mapinfo', 'y0', toUInt64(l.map)) - 8) / 16))),
                 toUInt32(ceil((greatest(l.y1, l.y2) - dictGetFloat64('doom.dict_mapinfo', 'y0', toUInt64(l.map)) - 8) / 16)) + 1) AS fy
WHERE l.y1 != l.y2;

DROP TABLE IF EXISTS cell_sector16;
CREATE TABLE cell_sector16 ENGINE = MergeTree ORDER BY key AS
SELECT toUInt64(c.map) * 16777216 + c.fx + toUInt64(r.fy) * dictGetUInt32('doom.dict_mapinfo', 'nx16', toUInt64(c.map)) AS key,
       argMin(if(r.ex * (cy - r.y1) - r.ey * (cx - r.x1) < 0, r.fs, r.bs), r.x1 + (cy - r.y1) / r.ey * r.ex) AS sector
FROM (SELECT toUInt8(map) AS map, number AS fx, x0, y0 FROM mapinfo ARRAY JOIN range(nx16) AS number) AS c
JOIN line_rows16 r ON r.map = c.map
WHERE ((r.y1 <= (c.y0 + r.fy * 16 + 8 AS cy)) != (r.y1 + r.ey <= cy))
  AND r.x1 + (cy - r.y1) / r.ey * r.ex > (c.x0 + c.fx * 16 + 8 AS cx)
GROUP BY c.map, c.fx, r.fy
HAVING sector != 65535
SETTINGS max_bytes_before_external_group_by = 1000000000;

DROP DICTIONARY IF EXISTS dict_cellsec;
CREATE DICTIONARY dict_cellsec (key UInt64, sector UInt64 DEFAULT 65535) PRIMARY KEY key
SOURCE(CLICKHOUSE(TABLE 'cell_sector16' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

-- ── Collision lines of each 16-unit cell (within 28 of the cell centre) ─────────────────────────────
-- line tuple: (x1, y1, dx, dy, blocking (1 = always), front sector + 1, back sector + 1)
DROP TABLE IF EXISTS cell_lines16;
CREATE TABLE cell_lines16 ENGINE = MergeTree ORDER BY key AS
SELECT key, groupArray((x1, y1, ex, ey, blk, fi, bi)) AS lines, groupArrayIf((id, x1, y1, ex, ey), is_walk) AS walk
FROM (
    SELECT toUInt64(l.map) * 16777216 + fx + toUInt64(fy) * nx AS key, l.id AS id,
           l.x1 AS x1, l.y1 AS y1, l.x2 - l.x1 AS ex, l.y2 - l.y1 AS ey,
           toUInt8(NOT l.two_sided OR bitAnd(l.flags, 1) != 0) AS blk,
           toUInt16(l.f_sector + 1) AS fi, toUInt16(if(l.two_sided, l.b_sector + 1, l.f_sector + 1)) AS bi,
           l.special IN (SELECT special FROM special_def WHERE trig = 'W') AS is_walk,
           dictGetFloat64('doom.dict_mapinfo', 'x0', toUInt64(l.map)) AS x0, dictGetFloat64('doom.dict_mapinfo', 'y0', toUInt64(l.map)) AS y0,
           dictGetUInt32('doom.dict_mapinfo', 'nx16', toUInt64(l.map)) AS nx,
           x0 + fx * 16 + 8 AS cx, y0 + fy * 16 + 8 AS cy
    FROM coll_lines l
    ARRAY JOIN range(toUInt32(greatest(0, floor((least(l.x1, l.x2) - 28 - dictGetFloat64('doom.dict_mapinfo', 'x0', toUInt64(l.map))) / 16))),
                     toUInt32(floor((greatest(l.x1, l.x2) + 28 - dictGetFloat64('doom.dict_mapinfo', 'x0', toUInt64(l.map))) / 16)) + 1) AS fx
    ARRAY JOIN range(toUInt32(greatest(0, floor((least(l.y1, l.y2) - 28 - dictGetFloat64('doom.dict_mapinfo', 'y0', toUInt64(l.map))) / 16))),
                     toUInt32(floor((greatest(l.y1, l.y2) + 28 - dictGetFloat64('doom.dict_mapinfo', 'y0', toUInt64(l.map))) / 16)) + 1) AS fy
    WHERE pow(cx - (x1 + greatest(0, least(1, ((cx - x1) * ex + (cy - y1) * ey) / (ex * ex + ey * ey))) * ex), 2)
        + pow(cy - (y1 + greatest(0, least(1, ((cx - x1) * ex + (cy - y1) * ey) / (ex * ex + ey * ey))) * ey), 2) < 28 * 28
)
GROUP BY key;

DROP DICTIONARY IF EXISTS dict_fine;

-- ── Per-map array bundle: static sector heights, sector → active number, active sector count, pickable items ─────────
-- items: (thing id, x, y, key bit) — keys: 5/40 blue 1, 6/39 yellow 2, 13/38 red 4, all other items 0
DROP DICTIONARY IF EXISTS dict_map;
DROP TABLE IF EXISTS map_packed;
CREATE TABLE map_packed ENGINE = MergeTree ORDER BY k AS
SELECT toUInt64(s.map) AS k, s.floors AS floors, s.ceils AS ceils, s.actmap AS actmap, toUInt16(ifNull(a.n, 0)) AS nact,
       ifNull(a.secs, CAST([], 'Array(UInt32)')) AS actsec,
       ifNull(it.items, CAST([], 'Array(Tuple(UInt32, Float64, Float64, UInt8, UInt8))')) AS items
FROM (SELECT map, groupArray(floorh) AS floors, groupArray(ceilh) AS ceils,
             groupArray(toUInt16(ifNull(idx, 0))) AS actmap
      FROM (SELECT s.map AS map, s.id AS id, s.floorh AS floorh, s.ceilh AS ceilh, a.idx AS idx
            FROM sector_static s LEFT JOIN active_sectors a ON a.map = s.map AND a.sector = s.id ORDER BY s.map, s.id
            SETTINGS join_use_nulls = 1)
      GROUP BY map) s
LEFT JOIN (SELECT map, max(idx) AS n, arrayMap(x -> toUInt32(x.2), arraySort(groupArray((idx, sector)))) AS secs FROM active_sectors GROUP BY map) a ON a.map = s.map
LEFT JOIN (SELECT map, groupArray((toUInt32(id), x, y, toUInt8(multiIf(type IN (5, 40), 1, type IN (6, 39), 2, type IN (13, 38), 4, 0)), toUInt8(bitAnd(flags, 7)))) AS items
           FROM things
           WHERE type IN (5, 6, 13, 38, 39, 40, 2011, 2012, 2013, 2014, 2015, 2018, 2019, 2022, 2023, 2024, 2025, 2026, 2045,
                          2007, 2008, 2010, 2046, 2047, 2048, 2049, 17, 2001, 2002, 2003, 2004, 2005, 2006, 8)
             AND bitAnd(flags, 7) != 0 AND bitAnd(flags, 16) = 0
           GROUP BY map) it ON it.map = s.map
SETTINGS join_use_nulls = 1;
CREATE DICTIONARY dict_map (k UInt64, floors Array(Float64), ceils Array(Float64), actmap Array(UInt16), nact UInt16, actsec Array(UInt32),
    items Array(Tuple(UInt32, Float64, Float64, UInt8, UInt8)))   -- items: (thing id, x, y, key bit, skill bits)
PRIMARY KEY k SOURCE(CLICKHOUSE(TABLE 'map_packed' DB 'doom')) LAYOUT(FLAT()) LIFETIME(0);

-- 'Quiet' cells: no walk trigger line and no pickable item within 100. A tick starting here (at most 5 tics × 17 units)
--   cannot reach a trigger or an item, so the web page uses the lightweight movement-only tick (tick_move).
DROP TABLE IF EXISTS hot_cells;
CREATE TABLE hot_cells ENGINE = MergeTree ORDER BY key AS
SELECT DISTINCT toUInt64(map) * 16777216 + fx + toUInt64(fy) * dictGetUInt32('doom.dict_mapinfo', 'nx16', toUInt64(map)) AS key
FROM (
    SELECT l.map AS map, least(l.x1, l.x2) - 100 AS ax, greatest(l.x1, l.x2) + 100 AS bx, least(l.y1, l.y2) - 100 AS ay, greatest(l.y1, l.y2) + 100 AS by
    FROM coll_lines l WHERE l.special IN (SELECT special FROM special_def WHERE trig = 'W')
    UNION ALL
    SELECT toUInt8(k), it.2 - 100, it.2 + 100, it.3 - 100, it.3 + 100 FROM map_packed ARRAY JOIN items AS it
)
ARRAY JOIN range(toUInt32(greatest(0, floor((ax - dictGetFloat64('doom.dict_mapinfo', 'x0', toUInt64(map))) / 16))),
                 toUInt32(greatest(0, floor((bx - dictGetFloat64('doom.dict_mapinfo', 'x0', toUInt64(map))) / 16))) + 1) AS fx
ARRAY JOIN range(toUInt32(greatest(0, floor((ay - dictGetFloat64('doom.dict_mapinfo', 'y0', toUInt64(map))) / 16))),
                 toUInt32(greatest(0, floor((by - dictGetFloat64('doom.dict_mapinfo', 'y0', toUInt64(map))) / 16))) + 1) AS fy;

DROP TABLE IF EXISTS fine_grid;
CREATE TABLE fine_grid ENGINE = MergeTree ORDER BY key AS
SELECT assumeNotNull(coalesce(c.key, l.key)) AS key, toUInt64(ifNull(c.sector, 65535)) AS sector,
       ifNull(l.lines, CAST([], 'Array(Tuple(Float64, Float64, Float64, Float64, UInt8, UInt16, UInt16))')) AS lines,
       ifNull(l.walk, CAST([], 'Array(Tuple(UInt32, Float64, Float64, Float64, Float64))')) AS walk,
       toUInt8(c.sector IS NOT NULL AND empty(lines)) AS open,  -- a cell inside the map with no line nearby
       toUInt8(c.sector IS NOT NULL AND (c.key NOT IN (SELECT key FROM hot_cells))) AS calm
FROM cell_sector16 c FULL OUTER JOIN cell_lines16 l ON l.key = c.key
SETTINGS join_use_nulls = 1;
CREATE DICTIONARY dict_fine (key UInt64, sector UInt64 DEFAULT 65535,
    lines Array(Tuple(Float64, Float64, Float64, Float64, UInt8, UInt16, UInt16)),
    walk Array(Tuple(UInt32, Float64, Float64, Float64, Float64)), open UInt8 DEFAULT 0, calm UInt8 DEFAULT 0)
PRIMARY KEY key SOURCE(CLICKHOUSE(TABLE 'fine_grid' DB 'doom')) LAYOUT(HASHED_ARRAY()) LIFETIME(0);

-- ── Use (Space) targets: 8-unit cells × 64 directions. Only cells within 80 of a usable line ────────────────────
-- If the first line the view ray hits within 72 is 'a special line or a one-sided wall', stop there; store it only if it is a special line
DROP TABLE IF EXISTS use_lines8;
CREATE TABLE use_lines8 ENGINE = MergeTree ORDER BY (map, c8) AS
SELECT l.map AS map, toUInt64(fx) + toUInt64(fy) * dictGetUInt32('doom.dict_mapinfo', 'nx8', toUInt64(l.map)) AS c8,
       l.id AS id, l.x1 AS x1, l.y1 AS y1, l.x2 - l.x1 AS ex, l.y2 - l.y1 AS ey, l.special AS special, NOT l.two_sided AS solid
FROM coll_lines l
ARRAY JOIN range(toUInt32(greatest(0, floor((least(l.x1, l.x2) - 80 - dictGetFloat64('doom.dict_mapinfo', 'x0', toUInt64(l.map))) / 8))),
                 toUInt32(floor((greatest(l.x1, l.x2) + 80 - dictGetFloat64('doom.dict_mapinfo', 'x0', toUInt64(l.map))) / 8)) + 1) AS fx
ARRAY JOIN range(toUInt32(greatest(0, floor((least(l.y1, l.y2) - 80 - dictGetFloat64('doom.dict_mapinfo', 'y0', toUInt64(l.map))) / 8))),
                 toUInt32(floor((greatest(l.y1, l.y2) + 80 - dictGetFloat64('doom.dict_mapinfo', 'y0', toUInt64(l.map))) / 8)) + 1) AS fy
WHERE l.special IN (SELECT special FROM special_def WHERE trig IN ('S', 'D', 'G')) OR NOT l.two_sided;

DROP TABLE IF EXISTS use_grid;
CREATE TABLE use_grid ENGINE = MergeTree ORDER BY key AS
SELECT (toUInt64(map) * 16777216 + c8) * 64 + d AS key, toUInt32(h.2) AS line FROM (
    SELECT map, c8, d,
           arraySort(x -> x.1, arrayFilter(x -> x.1 BETWEEN 0 AND 72 AND x.3 BETWEEN 0 AND 1 AND (x.4 OR x.5),
               arrayMap(l -> (((l.2 - px) * l.5 - (l.3 - py) * l.4) / (ca * l.5 - sa * l.4), l.1,
                              ((l.2 - px) * sa - (l.3 - py) * ca) / (ca * l.5 - sa * l.4), l.6 != 0, l.7), ls)))[1] AS h
    FROM (
        SELECT map, c8, groupArray((id, x1, y1, ex, ey, special IN (SELECT special FROM special_def WHERE trig IN ('S', 'D', 'G')), solid)) AS ls,
               arrayExists(l -> l.6, ls) AS any_use
        FROM use_lines8 GROUP BY map, c8 HAVING any_use)
    ARRAY JOIN range(64) AS d
    ARRAY JOIN [cos(d * 2 * pi() / 64)] AS ca, [sin(d * 2 * pi() / 64)] AS sa,
               [dictGetFloat64('doom.dict_mapinfo', 'x0', toUInt64(map)) + (c8 % dictGetUInt32('doom.dict_mapinfo', 'nx8', toUInt64(map))) * 8 + 4] AS px,
               [dictGetFloat64('doom.dict_mapinfo', 'y0', toUInt64(map)) + intDiv(c8, dictGetUInt32('doom.dict_mapinfo', 'nx8', toUInt64(map))) * 8 + 4] AS py
)
WHERE h.1 BETWEEN 0 AND 72 AND h.4;
DROP DICTIONARY IF EXISTS dict_use;
CREATE DICTIONARY dict_use (key UInt64, line UInt32 DEFAULT 4294967295) PRIMARY KEY key
SOURCE(CLICKHOUSE(TABLE 'use_grid' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);



-- Sector each thing stands in (exact): the facing side of the nearest line crossed by a +x ray
DROP TABLE IF EXISTS thing_sec;
CREATE TABLE thing_sec ENGINE = MergeTree ORDER BY (map, id) AS
SELECT t.map AS map, t.id AS id,
       argMin(if((l.x2 - l.x1) * (t.y - l.y1) - (l.y2 - l.y1) * (t.x - l.x1) < 0, l.f_sector, l.b_sector),
              l.x1 + (t.y - l.y1) / (l.y2 - l.y1) * (l.x2 - l.x1)) AS sector
FROM things t JOIN coll_lines l ON l.map = t.map
WHERE (l.y1 <= t.y) != (l.y2 <= t.y) AND l.x1 + (t.y - l.y1) / (l.y2 - l.y1) * (l.x2 - l.x1) > t.x
GROUP BY t.map, t.id;

-- Sector of the start position
DROP DICTIONARY IF EXISTS dict_start;
DROP TABLE IF EXISTS start_sec;
CREATE TABLE start_sec ENGINE = MergeTree ORDER BY map AS
SELECT toUInt64(t.map) AS map, argMin(ts.sector, t.id) AS sector
FROM things t JOIN thing_sec ts ON ts.map = t.map AND ts.id = t.id WHERE t.type = 1 GROUP BY t.map;
CREATE DICTIONARY dict_start (map UInt64, sector UInt64) PRIMARY KEY map
SOURCE(CLICKHOUSE(TABLE 'start_sec' DB 'doom')) LAYOUT(FLAT()) LIFETIME(0);

-- Teleport destinations: thing 14 inside a sector whose tag matches the line's tag
DROP TABLE IF EXISTS tele_dest;
CREATE TABLE tele_dest ENGINE = MergeTree ORDER BY (map, line) AS
SELECT t.map AS map, t.id AS line, argMin((th.x, th.y, th.angle * pi() / 180), th.id) AS dest, argMin(th.sector, th.id) AS dsec
FROM trig_lines t
JOIN sector_info s ON s.map = t.map AND s.tag = t.tag
JOIN (SELECT th.map AS map, th.id AS id, th.x AS x, th.y AS y, th.angle AS angle, ts.sector AS sector
      FROM things th JOIN thing_sec ts ON ts.map = th.map AND ts.id = th.id WHERE th.type = 14) th
  ON th.map = t.map AND th.sector = s.sector
WHERE t.action = 'teleport'
GROUP BY t.map, t.id;

-- Line trigger Dictionary: key = map * 65536 + line number
DROP DICTIONARY IF EXISTS dict_trig;
DROP TABLE IF EXISTS trig_dict_src;
CREATE TABLE trig_dict_src ENGINE = MergeTree ORDER BY key AS
SELECT toUInt64(t.map) * 65536 + t.id AS key, t.special AS special,
       toUInt8(multiIf(t.trig = 'W', 1, t.trig = 'S', 2, t.trig = 'D', 3, 4)) AS trig, t.once AS once, t.keyreq AS keyreq,
       toUInt8(multiIf(t.action = 'teleport', 1, t.action = 'exit', 2, t.action = 'exit_secret', 3, 0)) AS special_kind,
       ifNull(a.acts, CAST([], 'Array(Tuple(UInt16, Float64, Float64, Float64, Float64, Float64, UInt16, UInt8, UInt8, UInt8))')) AS acts,
       ifNull(d.dest.1, 0.) AS dx, ifNull(d.dest.2, 0.) AS dy, ifNull(d.dest.3, 0.) AS da, toUInt64(ifNull(d.dsec, 0)) AS dsec,
       ifNull(la.lights, CAST([], 'Array(Tuple(UInt16, Int16))')) AS lights
FROM trig_lines t
LEFT JOIN trig_acts a ON a.map = t.map AND a.line = t.id
LEFT JOIN light_acts la ON la.map = t.map AND la.line = t.id
LEFT JOIN tele_dest d ON d.map = t.map AND d.line = t.id
SETTINGS join_use_nulls = 1;
CREATE DICTIONARY dict_trig (key UInt64, special UInt16, trig UInt8, once UInt8, keyreq UInt8, special_kind UInt8,
    acts Array(Tuple(UInt16, Float64, Float64, Float64, Float64, Float64, UInt16, UInt8, UInt8, UInt8)),
    dx Float64, dy Float64, da Float64, dsec UInt64, lights Array(Tuple(UInt16, Int16)))
PRIMARY KEY key SOURCE(CLICKHOUSE(TABLE 'trig_dict_src' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

-- ── Sector visibility (the WAD's REJECT table, unpacked in 02): key = map * 65536 + sector → 1 for each sector that may be visible ──
DROP DICTIONARY IF EXISTS dict_vis;
CREATE DICTIONARY dict_vis (key UInt64, vis Array(UInt8)) PRIMARY KEY key
SOURCE(CLICKHOUSE(QUERY 'SELECT toUInt64(map) * 65536 + sector AS key, vis FROM doom.sector_vis')) LAYOUT(HASHED_ARRAY()) LIFETIME(0);

-- ── Static combat data ───────────────────────────────────────────────────────────
-- Monster types (Doom info.c values. speed in units/tic, attack: 1 hitscan (gun) 2 melee 3 projectile (approximated as delayed hitscan))
--   frames: attack / pain / corpse sprite letters
DROP DICTIONARY IF EXISTS dict_mtype;
DROP TABLE IF EXISTS mtype;
CREATE TABLE mtype (type UInt64, prefix String, hp Int32, radius Float64, speed Float64, pain UInt16, atk UInt8, dmin UInt16, dmax UInt16,
                    pellets UInt8, windup Int16, cool Int16, fly UInt8, f_att String, f_pain String, f_dead String)
ENGINE = MergeTree ORDER BY type;
INSERT INTO mtype VALUES
 (3004, 'POSS', 20, 20, 2.0, 200, 1, 3, 15, 1, 10, 35, 0, 'F', 'G', 'L'),
 (9,    'SPOS', 30, 20, 2.0, 170, 1, 3, 15, 3, 10, 40, 0, 'F', 'G', 'L'),
 (3001, 'TROO', 60, 20, 2.7, 200, 3, 3, 24, 1, 16, 40, 0, 'G', 'H', 'M'),
 (3002, 'SARG', 150, 30, 5.0, 180, 2, 4, 40, 1, 12, 20, 0, 'G', 'H', 'N'),
 (58,   'SARG', 150, 30, 5.0, 180, 2, 4, 40, 1, 12, 20, 0, 'G', 'H', 'N'),
 (3005, 'HEAD', 400, 31, 2.7, 128, 3, 5, 40, 1, 16, 50, 1, 'C', 'E', 'L'),
 (3006, 'SKUL', 100, 16, 4.0, 256, 2, 3, 24, 1, 10, 30, 1, 'C', 'E', 'K'),
 (3003, 'BOSS', 1000, 24, 2.7, 50, 3, 8, 64, 1, 16, 45, 0, 'G', 'H', 'O'),
 (16,   'CYBR', 4000, 40, 4.0, 20, 3, 20, 160, 1, 20, 50, 0, 'F', 'G', 'P'),
 (7,    'SPID', 3000, 128, 4.0, 40, 1, 3, 15, 3, 10, 12, 0, 'H', 'I', 'S'),
 -- exploding barrel: a 'monster' with 20 health that never moves or attacks; when it dies it disappears ('-' = no corpse) and explodes (missile kind 7)
 (2035, 'BAR1', 20, 10, 0.0, 0, 0, 0, 0, 0, 0, 0, 0, 'A', 'A', '-');
CREATE DICTIONARY dict_mtype (type UInt64, hp Int32, radius Float64, speed Float64, pain UInt16, atk UInt8, dmin UInt16, dmax UInt16,
    pellets UInt8, windup Int16, cool Int16, fly UInt8)
PRIMARY KEY type SOURCE(CLICKHOUSE(TABLE 'mtype' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

-- Weapons (1 fist 2 pistol 3 shotgun 4 chaingun 5 rocket 6 plasma 7 BFG 8 chainsaw): ammo type (0 none 1 bullets 2 shells 3 rockets 4 cells), cost per shot,
--   cool = tics of one firing sequence until it can fire again (Doom's info.c: e.g. pistol 4+6+4+5 = 19, shotgun 44; the chaingun and chainsaw shoot every 4),
--   min/max damage, pellets, spread (aim slack per distance), range, delay = tics from pulling the trigger to the shot (pistol 4, shotgun 3, rocket 8, BFG 30)
DROP DICTIONARY IF EXISTS dict_weapon;
DROP TABLE IF EXISTS weapon;
CREATE TABLE weapon (w UInt64, name String, ammo_t UInt8, cost UInt8, cool Int16, dmin UInt16, dmax UInt16, pellets UInt8, spread Float64, range Float64, delay Int16)
ENGINE = MergeTree ORDER BY w;
INSERT INTO weapon VALUES
 (1, 'Fist', 0, 0, 22, 2, 20, 1, 0, 64, 4), (2, 'Pistol', 1, 1, 19, 5, 15, 1, 0.03, 2048, 4), (3, 'Shotgun', 2, 1, 44, 5, 15, 7, 0.09, 2048, 3),
 (4, 'Chaingun', 1, 1, 4, 5, 15, 1, 0.04, 2048, 0), (5, 'Rocket launcher', 3, 1, 20, 20, 160, 1, 0.02, 4096, 8), (6, 'Plasma rifle', 4, 1, 3, 5, 40, 1, 0.03, 4096, 0),
 (7, 'BFG 9000', 4, 40, 60, 100, 800, 1, 0.15, 4096, 30), (8, 'Chainsaw', 0, 0, 4, 2, 20, 1, 0, 72, 0);
CREATE DICTIONARY dict_weapon (w UInt64, name String, ammo_t UInt8, cost UInt8, cool Int16, dmin UInt16, dmax UInt16, pellets UInt8, spread Float64, range Float64, delay Int16)
PRIMARY KEY w SOURCE(CLICKHOUSE(TABLE 'weapon' DB 'doom')) LAYOUT(FLAT()) LIFETIME(0);

-- Item effects: health (+, cap), armor (+, cap), ammo [bullets, shells, rockets, cells], weapon bit
DROP DICTIONARY IF EXISTS dict_itemfx;
DROP TABLE IF EXISTS itemfx;
CREATE TABLE itemfx (type UInt64, hp Int16, hpmax Int16, armor Int16, armormax Int16, ammo Array(Int16), wbit UInt16, pw UInt8, msg String) ENGINE = MergeTree ORDER BY type;
-- wbit: weapon bit (bit 0 = backpack: doubles the ammo caps), pw: powerup (1 invulnerability 2 berserk 3 invisibility 4 radiation suit 5 computer map 6 light amp visor),
-- msg: Doom's pickup message
INSERT INTO itemfx VALUES
 (2011, 10, 100, 0, 0, [0,0,0,0], 0, 0, 'Picked up a stimpack.'), (2012, 25, 100, 0, 0, [0,0,0,0], 0, 0, 'Picked up a medikit.'),
 (2014, 1, 200, 0, 0, [0,0,0,0], 0, 0, 'Picked up a health bonus.'), (2013, 100, 200, 0, 0, [0,0,0,0], 0, 0, 'Supercharge!'),
 (2015, 0, 0, 1, 200, [0,0,0,0], 0, 0, 'Picked up an armor bonus.'), (2018, 0, 0, 100, 100, [0,0,0,0], 0, 0, 'Picked up the armor.'),
 (2019, 0, 0, 200, 200, [0,0,0,0], 0, 0, 'Picked up the MegaArmor!'),
 (2007, 0, 0, 0, 0, [10,0,0,0], 0, 0, 'Picked up a clip.'), (2048, 0, 0, 0, 0, [50,0,0,0], 0, 0, 'Picked up a box of bullets.'),
 (2008, 0, 0, 0, 0, [0,4,0,0], 0, 0, 'Picked up 4 shotgun shells.'), (2049, 0, 0, 0, 0, [0,20,0,0], 0, 0, 'Picked up a box of shotgun shells.'),
 (2010, 0, 0, 0, 0, [0,0,1,0], 0, 0, 'Picked up a rocket.'), (2046, 0, 0, 0, 0, [0,0,5,0], 0, 0, 'Picked up a box of rockets.'),
 (2047, 0, 0, 0, 0, [0,0,0,20], 0, 0, 'Picked up an energy cell.'), (17, 0, 0, 0, 0, [0,0,0,100], 0, 0, 'Picked up an energy cell pack.'),
 (8, 0, 0, 0, 0, [10,4,1,20], 1, 0, 'Picked up a backpack full of ammo!'),
 (2001, 0, 0, 0, 0, [0,8,0,0], 8, 0, 'You got the shotgun!'), (2002, 0, 0, 0, 0, [20,0,0,0], 16, 0, 'You got the chaingun!'),
 (2003, 0, 0, 0, 0, [0,0,2,0], 32, 0, 'You got the rocket launcher!'), (2004, 0, 0, 0, 0, [0,0,0,40], 64, 0, 'You got the plasma gun!'),
 (2006, 0, 0, 0, 0, [0,0,0,40], 128, 0, 'You got the BFG9000!  Oh, yes.'), (2005, 0, 0, 0, 0, [0,0,0,0], 256, 0, 'A chainsaw!  Find some meat!'),
 (2022, 0, 0, 0, 0, [0,0,0,0], 0, 1, 'Invulnerability!'), (2023, 100, 100, 0, 0, [0,0,0,0], 0, 2, 'Berserk!'),
 (2024, 0, 0, 0, 0, [0,0,0,0], 0, 3, 'Partial Invisibility'), (2025, 0, 0, 0, 0, [0,0,0,0], 0, 4, 'Radiation Shielding Suit'),
 (2026, 0, 0, 0, 0, [0,0,0,0], 0, 5, 'Computer Area Map'), (2045, 0, 0, 0, 0, [0,0,0,0], 0, 6, 'Light Amplification Visor'),
 (5, 0, 0, 0, 0, [0,0,0,0], 0, 0, 'Picked up a blue keycard.'), (6, 0, 0, 0, 0, [0,0,0,0], 0, 0, 'Picked up a yellow keycard.'),
 (13, 0, 0, 0, 0, [0,0,0,0], 0, 0, 'Picked up a red keycard.'), (40, 0, 0, 0, 0, [0,0,0,0], 0, 0, 'Picked up a blue skull key.'),
 (39, 0, 0, 0, 0, [0,0,0,0], 0, 0, 'Picked up a yellow skull key.'), (38, 0, 0, 0, 0, [0,0,0,0], 0, 0, 'Picked up a red skull key.');
-- pickup messages: Freedoom's own strings (DEHACKED GOT*) where it has them, else Doom's text above
DROP TABLE IF EXISTS itemfx_msg;
CREATE TABLE itemfx_msg ENGINE = MergeTree ORDER BY type AS
SELECT i.type, i.hp, i.hpmax, i.armor, i.armormax, i.ammo, i.wbit, i.pw, if(d.text != '', d.text, i.msg) AS msg
FROM itemfx i LEFT JOIN (SELECT arrayJoin([(2011, 'GOTSTIM'), (2012, 'GOTMEDIKIT'), (2014, 'GOTHTHBONUS'), (2013, 'GOTSUPER'), (2015, 'GOTARMBONUS'),
    (2018, 'GOTARMOR'), (2019, 'GOTMEGA'), (2007, 'GOTCLIP'), (2048, 'GOTCLIPBOX'), (2008, 'GOTSHELLS'), (2049, 'GOTSHELLBOX'), (2010, 'GOTROCKET'),
    (2046, 'GOTROCKBOX'), (2047, 'GOTCELL'), (17, 'GOTCELLBOX'), (8, 'GOTBACKPACK'), (2001, 'GOTSHOTGUN'), (2002, 'GOTCHAINGUN'), (2003, 'GOTLAUNCHER'),
    (2004, 'GOTPLASMA'), (2006, 'GOTBFG9000'), (2005, 'GOTCHAINSAW'), (2022, 'GOTINVUL'), (2023, 'GOTBERSERK'), (2024, 'GOTINVIS'), (2025, 'GOTSUIT'),
    (2026, 'GOTMAP'), (2045, 'GOTVISOR'), (5, 'GOTBLUECARD'), (6, 'GOTYELWCARD'), (13, 'GOTREDCARD'), (40, 'GOTBLUESKUL'), (39, 'GOTYELWSKUL'),
    (38, 'GOTREDSKULL')]) AS kv) k ON k.kv.1 = i.type
LEFT JOIN dstrings d ON d.key = k.kv.2
SETTINGS join_use_nulls = 0;
CREATE DICTIONARY dict_itemfx (type UInt64, hp Int16, hpmax Int16, armor Int16, armormax Int16, ammo Array(Int16), wbit UInt16, pw UInt8, msg String)
PRIMARY KEY type SOURCE(CLICKHOUSE(TABLE 'itemfx_msg' DB 'doom')) LAYOUT(HASHED_ARRAY()) LIFETIME(0);

-- thing type lookup (key = map * 65536 + thing number)
DROP DICTIONARY IF EXISTS dict_thing;
DROP TABLE IF EXISTS thing_types;
CREATE TABLE thing_types ENGINE = MergeTree ORDER BY key AS SELECT toUInt64(map) * 65536 + id AS key, toUInt64(type) AS type FROM things;
CREATE DICTIONARY dict_thing (key UInt64, type UInt64) PRIMARY KEY key
SOURCE(CLICKHOUSE(TABLE 'thing_types' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

-- Monsters per map (normal skill, single player): monster number mi = 1..N (index into the session state arrays)
DROP DICTIONARY IF EXISTS dict_mon;
DROP TABLE IF EXISTS mon_def;
CREATE TABLE mon_def ENGINE = MergeTree ORDER BY (map, mi) AS
SELECT t.map AS map, toUInt32(row_number() OVER (PARTITION BY t.map ORDER BY t.id)) AS mi, toUInt32(t.id) AS tid, toUInt64(t.type) AS type,
       t.x AS x, t.y AS y, toUInt32(ts.sector) AS sector, t.angle * pi() / 180 AS ang, toUInt8(bitAnd(t.flags, 8) != 0) AS ambush, toUInt8(bitAnd(t.flags, 7)) AS skf
FROM things t JOIN thing_sec ts ON ts.map = t.map AND ts.id = t.id
WHERE t.type IN (SELECT type FROM mtype) AND bitAnd(t.flags, 7) != 0 AND bitAnd(t.flags, 16) = 0;   -- every skill; mon_init marks the ones not on this skill absent
DROP TABLE IF EXISTS mon_packed;
CREATE TABLE mon_packed ENGINE = MergeTree ORDER BY k AS
SELECT toUInt64(m.map) AS k, ifNull(d.types, CAST([], 'Array(UInt64)')) AS types, ifNull(d.xs, CAST([], 'Array(Float64)')) AS xs,
       ifNull(d.ys, CAST([], 'Array(Float64)')) AS ys, ifNull(d.secs, CAST([], 'Array(UInt32)')) AS secs, ifNull(d.hps, CAST([], 'Array(Int32)')) AS hps,
       ifNull(d.angs, CAST([], 'Array(Float64)')) AS angs, ifNull(d.ambs, CAST([], 'Array(UInt8)')) AS ambs, ifNull(d.skfs, CAST([], 'Array(UInt8)')) AS skfs
FROM mapinfo m LEFT JOIN (
    SELECT map, arrayMap(x -> x.2, arraySort(groupArray((mi, type)))) AS types, arrayMap(x -> x.2, arraySort(groupArray((mi, x)))) AS xs,
           arrayMap(x -> x.2, arraySort(groupArray((mi, y)))) AS ys, arrayMap(x -> x.2, arraySort(groupArray((mi, sector)))) AS secs,
           arrayMap(x -> dictGetInt32('doom.dict_mtype', 'hp', x.2), arraySort(groupArray((mi, type)))) AS hps,
           arrayMap(x -> x.2, arraySort(groupArray((mi, ang)))) AS angs, arrayMap(x -> x.2, arraySort(groupArray((mi, ambush)))) AS ambs,
           arrayMap(x -> x.2, arraySort(groupArray((mi, skf)))) AS skfs
    FROM mon_def GROUP BY map) d ON d.map = m.map
SETTINGS join_use_nulls = 1;
CREATE DICTIONARY dict_mon (k UInt64, types Array(UInt64), xs Array(Float64), ys Array(Float64), secs Array(UInt32), hps Array(Int32),
    angs Array(Float64), ambs Array(UInt8), skfs Array(UInt8))   -- angs: facing at spawn (sight cone while idle), ambs: ambush/deaf flag, skfs: skill bits
PRIMARY KEY k SOURCE(CLICKHOUSE(TABLE 'mon_packed' DB 'doom')) LAYOUT(FLAT()) LIFETIME(0);

-- Combat state (one row per session, written only by the combat tick). The player tick only reads dead (no movement when dead)
--   monster arrays: hp, position, sector, state (0 idle 1 chase 2 attack windup 3 pain 4 dead), timer
--   player: health, armor, ammo [bullets, shells, rockets, cells], owned weapon bits, current weapon, refire wait, items processed (length of player_live.picked)
DROP TABLE IF EXISTS mon_live;
CREATE TABLE mon_live (
    session UInt64, map UInt8, mtick UInt64,
    hp Array(Int32), mx Array(Float64), my Array(Float64), msec Array(UInt32), ms Array(UInt8), mt Array(Int16),
    health Int16, armor Int16, ammo Array(Int16), weapons UInt16, wcur UInt8, wcd Int16, pseen UInt32, kills UInt16, dead UInt8,
    fire_ts DateTime64(3), hurt_ts DateTime64(3), calm UInt8, cmsg String,
    fx Array(Tuple(Float64, Float64, Float64, UInt8, DateTime64(3))),  -- hit effects (x, y, z, 1 puff / 2 blood, time created), last 8
    drops Array(Tuple(Float64, Float64, UInt32, UInt8)),               -- dropped items (x, y, sector, 1 clip / 2 shotgun), last 64
    mis Array(Tuple(Float64, Float64, Float64, Float64, Float64, UInt8, UInt16, UInt8, DateTime64(3))), -- missiles in flight / exploding, last 32 (see gen_programs.py MIT)
    pw Array(UInt64),    -- powerups: end tick (mtick) of 1 invulnerability 3 invisibility 4 radiation suit 6 light amp; pickup tick of 2 berserk, 5 computer map (0 = none)
    secrets Array(UInt32), -- secret sectors found on this map
    mtg Array(UInt16),     -- each monster's target: 0 = player, else the monster it fights (infighting)
    mpd Array(Tuple(UInt16, UInt16, Int32)),  -- monster-on-monster hits to apply next tick (victim, attacker, damage)
    mdoor Array(Tuple(UInt32, UInt64)),      -- lines monsters used this map (door/lift line, combat tick) — the player tick fires them
    boss UInt8,            -- boss death event: 1 = fire the E1M8 tag-666 line, 2 = end the level (E2M8, E3M8)
    snd Array(Tuple(UInt64, String, Float64, Float64))  -- sound events of recent combat ticks (sequence, DS lump, x, y), last 24
) ENGINE = Join(ANY, LEFT, session) SETTINGS join_any_take_last_row = 1;

-- ── Session state (Join engine = in-memory key-value store, read with joinGet, overwritten with INSERT) ─────────
--   mv: per active sector (phase, wait tics left)  phase 0 stopped / 1 moving to A / 2 waiting / 3 moving to B / 4 repeat wait
--   mp: per active sector, the running action (active number, A floor target, A ceiling target, B floor target, B ceiling target, speed, wait, has B, repeat, kind)
--   inv: key bits (1 blue 2 yellow 4 red), used: single-use lines already used, picked: things picked up
DROP TABLE IF EXISTS player_live;
CREATE TABLE player_live (
    session UInt64, map UInt8, tick UInt64, x Float64, y Float64, z Float64, angle Float64, momx Float64, momy Float64,
    keys UInt16, prev_keys UInt16, sector UInt64, exited UInt8, ts DateTime64(3),
    fl Array(Float64), cl Array(Float64),
    mv Array(Tuple(UInt8, UInt16)),
    mp Array(Tuple(UInt16, Float64, Float64, Float64, Float64, Float64, UInt16, UInt8, UInt8, UInt8)),
    inv UInt8, used Array(UInt32), picked Array(UInt32), msg String, msg_tick UInt64,
    ext Float64,  -- how many tics the renderer may extrapolate along the momentum (computed by the tick)
    quiet UInt8,  -- whether the next tick may be the movement-only tick (tick_move)
    lt Array(Tuple(UInt16, Int16)),  -- sector light levels changed by light-change lines (sector, light)
    mdseen UInt64,                   -- newest monster line request (mon_live.mdoor) already fired
    sw Array(Tuple(UInt32, UInt64, UInt8)),  -- switches used: (line, tick, single use) — render shows SW2 (repeatable ones for 35 tics)
    skill UInt8,                      -- 1 I'm too young to die … 5 Nightmare!
    psnd Array(Tuple(UInt64, String, Float64, Float64)),  -- sound events of recent player ticks (sequence, DS lump, x, y), last 24
    seen Array(UInt8),               -- per sector: seen (visible from a sector the player stood in) — the automap draws their lines
    tfog Array(Tuple(Float64, Float64, Float64, UInt8, DateTime64(3))),  -- teleport fog at the last teleport's source and destination (fx kind 3)
    crush UInt8                      -- the player's sector is squeezed below the player's height (the combat tick applies crusher damage)
) ENGINE = Join(ANY, LEFT, session) SETTINGS join_any_take_last_row = 1;
