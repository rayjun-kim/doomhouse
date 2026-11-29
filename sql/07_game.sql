-- 07: static data for the game logic (all maps). Line specials (doors, floors, ceilings, lifts, crushers, stairs, teleports, exits) are unpacked into data.
--     The runtime tick only looks up "when this line fires → move these sectors to this target height at this speed".

-- ── Sector base heights / light (key = map * 65536 + sector) ──────────────────────────
DROP DICTIONARY IF EXISTS dict_sector;
DROP TABLE IF EXISTS sector_static;
CREATE TABLE sector_static (key UInt64, map UInt8, id UInt32, floorh Float64, ceilh Float64, light Int16, special Int16, tag Int16, floorpic String)
ENGINE = MergeTree ORDER BY key;
INSERT INTO sector_static SELECT toUInt64(map) * 65536 + id, map, id, floorh, ceilh, light, special, tag, floorpic FROM sectors;
CREATE DICTIONARY dict_sector (key UInt64, floorh Float64, ceilh Float64, light Int16)
PRIMARY KEY key SOURCE(CLICKHOUSE(TABLE 'sector_static' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

-- ── Lines for collision and trigger checks ──────────────────────────────────────────────────
DROP TABLE IF EXISTS coll_lines;
CREATE TABLE coll_lines ENGINE = MergeTree ORDER BY (map, id) AS
SELECT l.map AS map, l.id AS id, a.x AS x1, a.y AS y1, b.x AS x2, b.y AS y2,
       toUInt64(fs.sector) AS f_sector, toUInt64(if(l.back = 65535, 65535, bs.sector)) AS b_sector,
       l.back != 65535 AS two_sided, l.flags AS flags, l.special AS special, l.tag AS tag,
       dictGetUInt32('doom.dict_tex', 'h', dictGet('doom.dict_texname', 'id', ('wall', fs.lower))) AS f_lower_h,
       dictGetUInt32('doom.dict_tex', 'h', dictGet('doom.dict_texname', 'id', ('wall', bs.lower))) AS b_lower_h
FROM linedefs l
JOIN vertexes a ON a.map = l.map AND a.id = l.v1 JOIN vertexes b ON b.map = l.map AND b.id = l.v2
JOIN sidedefs fs ON fs.map = l.map AND fs.id = l.front
LEFT JOIN sidedefs bs ON bs.map = l.map AND bs.id = l.back
SETTINGS join_use_nulls = 0;

-- ── Neighbouring sector statistics (Doom's P_Find…Surrounding functions, precomputed on static heights) ───────────
DROP TABLE IF EXISTS sector_nb;
CREATE TABLE sector_nb ENGINE = MergeTree ORDER BY (map, sector) AS
WITH pairs AS (
    SELECT map, f_sector AS s, b_sector AS n FROM coll_lines WHERE two_sided
    UNION ALL SELECT map, b_sector, f_sector FROM coll_lines WHERE two_sided)
SELECT p.map AS map, p.s AS sector,
       min(n.floorh) AS lnf0, max(n.floorh) AS hnf0, min(n.ceilh) AS lnc0, max(n.ceilh) AS hnc0,
       groupArray(n.floorh) AS nfloors
FROM pairs p JOIN sector_static n ON n.key = toUInt64(p.map) * 65536 + p.n
GROUP BY p.map, p.s;

-- Per sector: lowest neighbour floor (incl. itself), highest neighbour floor, next higher neighbour floor, lowest neighbour ceiling, highest neighbour ceiling, shortest lower texture
DROP TABLE IF EXISTS sector_info;
CREATE TABLE sector_info ENGINE = MergeTree ORDER BY (map, sector) AS
SELECT s.map AS map, toUInt64(s.id) AS sector, s.floorh AS floorh, s.ceilh AS ceilh, s.tag AS tag, s.floorpic AS floorpic,
       least(s.floorh, if(nb.sector = s.id, nb.lnf0, s.floorh)) AS lnf,
       if(nb.sector = s.id, nb.hnf0, s.floorh) AS hnf,
       ifNull(arrayMin(arrayFilter(f -> f > s.floorh, nb.nfloors)), s.floorh) AS nnf,
       if(nb.sector = s.id, nb.lnc0, s.ceilh) AS lnc,
       if(nb.sector = s.id, nb.hnc0, s.ceilh) AS hnc
FROM sector_static s LEFT JOIN sector_nb nb ON nb.map = s.map AND nb.sector = s.id
SETTINGS join_use_nulls = 0;

DROP TABLE IF EXISTS sector_shortlow;
CREATE TABLE sector_shortlow ENGINE = MergeTree ORDER BY (map, sector) AS
SELECT map, sector, min(h) AS short_lower FROM (
    SELECT map, f_sector AS sector, if(b_lower_h > 0, b_lower_h, 65535) AS h FROM coll_lines WHERE two_sided
    UNION ALL SELECT map, b_sector, if(f_lower_h > 0, f_lower_h, 65535) FROM coll_lines WHERE two_sided)
GROUP BY map, sector;

-- ── Line special definitions (the Doom 1.9 linedef types these WADs use + the same families) ─────────
--   trig: W walk over / S switch (use) / D door (use, back sector) / G gunfire (until combat existed, also fired by 'use')
--   once: single use or not, keyreq: 1 blue 2 yellow 4 red
--   action: door_owc (open-wait-close) door_open door_close door_cwo (close-30 s-open)
--           lift lift_perp floor ceil crush stop_crush stop_perp stairs teleport exit exit_secret light (target: max min 255 35)
--   target (floor/ceiling target): lnf hnf hnf8 nnf lnc lnc8 p24 p32 p512 short floor floor8 hnc
--   speed: Doom constants (doors 2/8, floors 1/4, lifts 4/8, crushers 1/2, stairs 0.25/4)
DROP TABLE IF EXISTS special_def;
CREATE TABLE special_def (special UInt16, trig String, once UInt8, keyreq UInt8, action String, target String, speed Float64, wait UInt16, step Float64)
ENGINE = MergeTree ORDER BY special;
INSERT INTO special_def VALUES
 (1,'D',0,0,'door_owc','',2,150,0), (26,'D',0,1,'door_owc','',2,150,0), (27,'D',0,2,'door_owc','',2,150,0), (28,'D',0,4,'door_owc','',2,150,0),
 (117,'D',0,0,'door_owc','',8,150,0), (31,'D',1,0,'door_open','',2,0,0), (32,'D',1,1,'door_open','',2,0,0), (33,'D',1,4,'door_open','',2,0,0),
 (34,'D',1,2,'door_open','',2,0,0), (118,'D',1,0,'door_open','',8,0,0),
 (2,'W',1,0,'door_open','',2,0,0), (3,'W',1,0,'door_close','',2,0,0), (4,'W',1,0,'door_owc','',2,150,0), (16,'W',1,0,'door_cwo','',2,1050,0),
 (75,'W',0,0,'door_close','',2,0,0), (76,'W',0,0,'door_cwo','',2,1050,0), (86,'W',0,0,'door_open','',2,0,0), (90,'W',0,0,'door_owc','',2,150,0),
 (105,'W',0,0,'door_owc','',8,150,0), (106,'W',0,0,'door_open','',8,0,0), (107,'W',0,0,'door_close','',8,0,0),
 (108,'W',1,0,'door_owc','',8,150,0), (109,'W',1,0,'door_open','',8,0,0), (110,'W',1,0,'door_close','',8,0,0),
 (29,'S',1,0,'door_owc','',2,150,0), (50,'S',1,0,'door_close','',2,0,0), (103,'S',1,0,'door_open','',2,0,0),
 (111,'S',1,0,'door_owc','',8,150,0), (112,'S',1,0,'door_open','',8,0,0), (113,'S',1,0,'door_close','',8,0,0),
 (42,'S',0,0,'door_close','',2,0,0), (61,'S',0,0,'door_open','',2,0,0), (63,'S',0,0,'door_owc','',2,150,0),
 (114,'S',0,0,'door_owc','',8,150,0), (115,'S',0,0,'door_open','',8,0,0), (116,'S',0,0,'door_close','',8,0,0),
 (133,'S',1,1,'door_open','',8,0,0), (99,'S',0,1,'door_open','',8,0,0), (135,'S',1,4,'door_open','',8,0,0), (134,'S',0,4,'door_open','',8,0,0),
 (137,'S',1,2,'door_open','',8,0,0), (136,'S',0,2,'door_open','',8,0,0), (46,'G',1,0,'door_open','',2,0,0),
 (10,'W',1,0,'lift','',4,105,0), (88,'W',0,0,'lift','',4,105,0), (121,'W',1,0,'lift','',8,105,0), (120,'W',0,0,'lift','',8,105,0),
 (21,'S',1,0,'lift','',4,105,0), (62,'S',0,0,'lift','',4,105,0), (122,'S',1,0,'lift','',8,105,0), (123,'S',0,0,'lift','',8,105,0),
 (53,'W',1,0,'lift_perp','',1,105,0), (87,'W',0,0,'lift_perp','',1,105,0), (54,'W',1,0,'stop_perp','',0,0,0), (89,'W',0,0,'stop_perp','',0,0,0),
 (5,'W',1,0,'floor','lnc',1,0,0), (91,'W',0,0,'floor','lnc',1,0,0), (101,'S',1,0,'floor','lnc',1,0,0), (64,'S',0,0,'floor','lnc',1,0,0), (24,'G',1,0,'floor','lnc',1,0,0),
 (56,'W',1,0,'floor','lnc8',1,0,0), (94,'W',0,0,'floor','lnc8',1,0,0), (55,'S',1,0,'floor','lnc8',1,0,0), (65,'S',0,0,'floor','lnc8',1,0,0),
 (19,'W',1,0,'floor','hnf',1,0,0), (83,'W',0,0,'floor','hnf',1,0,0), (102,'S',1,0,'floor','hnf',1,0,0), (45,'S',0,0,'floor','hnf',1,0,0),
 (36,'W',1,0,'floor','hnf8',4,0,0), (98,'W',0,0,'floor','hnf8',4,0,0), (71,'S',1,0,'floor','hnf8',4,0,0), (70,'S',0,0,'floor','hnf8',4,0,0),
 (38,'W',1,0,'floor','lnf',1,0,0), (82,'W',0,0,'floor','lnf',1,0,0), (23,'S',1,0,'floor','lnf',1,0,0), (60,'S',0,0,'floor','lnf',1,0,0),
 (37,'W',1,0,'floor','lnf',1,0,0), (84,'W',0,0,'floor','lnf',1,0,0),
 (119,'W',1,0,'floor','nnf',1,0,0), (128,'W',0,0,'floor','nnf',1,0,0), (18,'S',1,0,'floor','nnf',1,0,0), (69,'S',0,0,'floor','nnf',1,0,0),
 (130,'W',1,0,'floor','nnf',4,0,0), (129,'W',0,0,'floor','nnf',4,0,0), (131,'S',1,0,'floor','nnf',4,0,0), (132,'S',0,0,'floor','nnf',4,0,0),
 (22,'W',1,0,'floor','nnf',0.5,0,0), (95,'W',0,0,'floor','nnf',0.5,0,0), (20,'S',1,0,'floor','nnf',0.5,0,0), (68,'S',0,0,'floor','nnf',0.5,0,0), (47,'G',1,0,'floor','nnf',0.5,0,0),
 (58,'W',1,0,'floor','p24',1,0,0), (92,'W',0,0,'floor','p24',1,0,0), (59,'W',1,0,'floor','p24',1,0,0), (93,'W',0,0,'floor','p24',1,0,0),
 (15,'S',1,0,'floor','p24',0.5,0,0), (66,'S',0,0,'floor','p24',0.5,0,0), (14,'S',1,0,'floor','p32',0.5,0,0), (67,'S',0,0,'floor','p32',0.5,0,0),
 (140,'S',1,0,'floor','p512',4,0,0), (30,'W',1,0,'floor','short',1,0,0), (96,'W',0,0,'floor','short',1,0,0),
 (41,'S',1,0,'ceil','floor',1,0,0), (43,'S',0,0,'ceil','floor',1,0,0), (44,'W',1,0,'ceil','floor8',1,0,0), (72,'W',0,0,'ceil','floor8',1,0,0),
 (40,'W',1,0,'ceil','hnc',1,0,0),
 (6,'W',1,0,'crush','',2,0,0), (77,'W',0,0,'crush','',2,0,0), (25,'W',1,0,'crush','',1,0,0), (73,'W',0,0,'crush','',1,0,0),
 (141,'W',1,0,'crush','',1,0,0), (49,'S',1,0,'crush','',1,0,0), (57,'W',1,0,'stop_crush','',0,0,0), (74,'W',0,0,'stop_crush','',0,0,0),
 (8,'W',1,0,'stairs','',0.25,0,8), (7,'S',1,0,'stairs','',0.25,0,8), (100,'W',1,0,'stairs','',4,0,16), (127,'S',1,0,'stairs','',4,0,16),
 (39,'W',1,0,'teleport','',0,0,0), (97,'W',0,0,'teleport','',0,0,0),
 (11,'S',1,0,'exit','',0,0,0), (52,'W',1,0,'exit','',0,0,0), (51,'S',1,0,'exit_secret','',0,0,0), (124,'W',1,0,'exit_secret','',0,0,0),
 -- light changes of the tagged sectors (EV_LightTurnOn / EV_TurnTagLightsOff): brightest neighbour, 255, 35, darkest neighbour
 (12,'W',1,0,'light','max',0,0,0), (80,'W',0,0,'light','max',0,0,0), (13,'W',1,0,'light','255',0,0,0), (81,'W',0,0,'light','255',0,0,0),
 (138,'S',0,0,'light','255',0,0,0), (35,'W',1,0,'light','35',0,0,0), (79,'W',0,0,'light','35',0,0,0), (139,'S',0,0,'light','35',0,0,0),
 (104,'W',1,0,'light','min',0,0,0);

-- ── Movable sectors (= sectors targeted by some line special) → active number 1..N per map ──────
-- Targets: the back sector for D types, otherwise sectors with the same tag. Stairs include the chained sectors.
DROP TABLE IF EXISTS trig_lines;
CREATE TABLE trig_lines ENGINE = MergeTree ORDER BY (map, id) AS
SELECT c.map AS map, c.id AS id, c.special AS special, c.tag AS tag, c.b_sector AS b_sector, c.f_sector AS f_sector,
       d.trig AS trig, d.once AS once, d.keyreq AS keyreq, d.action AS action, d.target AS target, d.speed AS speed, d.wait AS wait, d.step AS step
FROM coll_lines c JOIN special_def d ON d.special = c.special;
-- Boss deaths (Doom's A_BossDeath) as a synthetic walk-over line 65535 that the player tick fires when the combat tick reports it:
--   E1M8 (map 8): all barons dead → tag 666 floors lower to the lowest neighbour. (E2M8/E3M8 end the level instead; that needs no line.)
INSERT INTO trig_lines
SELECT 8, 65535, 38, 666, 0, 0, d.trig, d.once, d.keyreq, d.action, d.target, d.speed, d.wait, d.step FROM special_def d WHERE d.special = 38;

-- Stair chain: start sector (tag) → keep going to the back sector of a two-sided line whose front sector is the current one and whose floor flat matches (up to 64 steps)
DROP TABLE IF EXISTS stair_next;
CREATE TABLE stair_next ENGINE = MergeTree ORDER BY (map, sector) AS
SELECT l.map AS map, l.f_sector AS sector, argMin(l.b_sector, l.id) AS nxt
FROM coll_lines l
JOIN sector_info a ON a.map = l.map AND a.sector = l.f_sector
JOIN sector_info b ON b.map = l.map AND b.sector = l.b_sector
WHERE l.two_sided AND a.floorpic = b.floorpic
GROUP BY l.map, l.f_sector;

DROP TABLE IF EXISTS stair_chain;
CREATE TABLE stair_chain ENGINE = MergeTree ORDER BY (map, start) AS
WITH RECURSIVE ch AS (
    SELECT s.map AS map, s.sector AS start, s.sector AS sector, toUInt32(1) AS n
    FROM sector_info s WHERE (s.map, s.tag) IN (SELECT map, tag FROM trig_lines WHERE action = 'stairs' AND tag != 0)
    UNION ALL
    SELECT ch.map, ch.start, x.nxt, ch.n + 1
    FROM ch JOIN stair_next x ON x.map = ch.map AND x.sector = ch.sector
    WHERE ch.n < 64
)
SELECT map, start, sector, min(n) AS n FROM ch GROUP BY map, start, sector;

-- line → (target sector, stair step index)
DROP TABLE IF EXISTS trig_targets;
CREATE TABLE trig_targets ENGINE = MergeTree ORDER BY (map, line) AS
SELECT t.map AS map, t.id AS line, t.special AS special, t.action AS action, t.target AS target, t.speed AS speed, t.wait AS wait,
       t.step AS step, s.sector AS sector, toUInt32(1) AS n
FROM trig_lines t JOIN sector_info s ON s.map = t.map AND s.sector = t.b_sector
WHERE t.trig = 'D'
UNION ALL
SELECT t.map, t.id, t.special, t.action, t.target, t.speed, t.wait, t.step, s.sector, 1
FROM trig_lines t JOIN sector_info s ON s.map = t.map AND s.tag = t.tag
WHERE t.trig != 'D' AND t.tag != 0 AND t.action NOT IN ('stairs', 'teleport', 'exit', 'exit_secret', 'light')
UNION ALL
SELECT t.map, t.id, t.special, t.action, t.target, t.speed, t.wait, t.step, c.sector, c.n
FROM trig_lines t JOIN sector_info s ON s.map = t.map AND s.tag = t.tag
JOIN stair_chain c ON c.map = t.map AND c.start = s.sector
WHERE t.action = 'stairs' AND t.tag != 0;

-- Light-change lines → [(sector, new light)] for every sector with the line's tag
DROP TABLE IF EXISTS light_acts;
CREATE TABLE light_acts ENGINE = MergeTree ORDER BY (map, line) AS
WITH nb AS (
    SELECT map, s, max(nl) AS nmax, min(nl) AS nmin FROM (
        SELECT l.map AS map, l.f_sector AS s, n.light AS nl FROM coll_lines l JOIN sectors n ON n.map = l.map AND n.id = l.b_sector WHERE l.two_sided
        UNION ALL
        SELECT l.map, l.b_sector, n.light FROM coll_lines l JOIN sectors n ON n.map = l.map AND n.id = l.f_sector WHERE l.two_sided)
    GROUP BY map, s)
SELECT t.map AS map, t.id AS line,
       groupArray(CAST((x.id, toInt16(multiIf(t.target = '255', 255, t.target = '35', 35, t.target = 'max', greatest(ifNull(nb.nmax, x.light), 0),
                                              least(ifNull(nb.nmin, x.light), x.light)))), 'Tuple(UInt16, Int16)')) AS lights
FROM trig_lines t JOIN sectors x ON x.map = t.map AND x.tag = t.tag LEFT JOIN nb ON nb.map = x.map AND nb.s = x.id
WHERE t.action = 'light' AND t.tag != 0
GROUP BY t.map, t.id
SETTINGS join_use_nulls = 1;

-- Active sector numbers per map
DROP TABLE IF EXISTS active_sectors;
CREATE TABLE active_sectors ENGINE = MergeTree ORDER BY (map, idx) AS
SELECT map, sector, toUInt16(row_number() OVER (PARTITION BY map ORDER BY sector)) AS idx
FROM (SELECT DISTINCT map, sector FROM trig_targets);

-- Actions per line: (active number, phase A floor target, A ceiling target, B floor target, B ceiling target, speed, wait, has B, repeat, kind)
--   kind: 1 manual door (pressing again reverses) 2 door 3 lift 4 floor/ceiling 5 crusher 6 stop command
--   Targets are precomputed from static heights (Doom also uses the neighbour heights at the moment it fires, so it matches for the first activation)
DROP TABLE IF EXISTS trig_acts;
CREATE TABLE trig_acts ENGINE = MergeTree ORDER BY (map, line) AS
SELECT t.map AS map, t.line AS line,
       groupArray(CAST((a.idx,
           multiIf(t.action IN ('lift', 'lift_perp'), si.lnf,
                   t.action = 'floor', multiIf(t.target = 'lnf', si.lnf, t.target = 'hnf', si.hnf, t.target = 'hnf8', if(si.hnf + 8 < si.floorh, si.hnf + 8, si.hnf),
                                               t.target = 'nnf', si.nnf, t.target = 'lnc', least(si.lnc, si.ceilh), t.target = 'lnc8', least(si.lnc, si.ceilh) - 8,
                                               t.target = 'p24', si.floorh + 24, t.target = 'p32', si.floorh + 32, t.target = 'p512', si.floorh + 512,
                                               t.target = 'short', si.floorh + if(ss.short_lower < 65535, ss.short_lower, 0), si.floorh),
                   t.action = 'stairs', si.floorh + t.step * t.n, si.floorh),
           multiIf(t.action IN ('door_owc', 'door_open'), si.lnc - 4, t.action IN ('door_close', 'door_cwo'), si.floorh,
                   t.action = 'ceil', multiIf(t.target = 'floor', si.floorh, t.target = 'floor8', si.floorh + 8, t.target = 'hnc', si.hnc, si.ceilh),
                   t.action = 'crush', si.floorh + 8, si.ceilh),
           if(t.action IN ('lift', 'lift_perp'), si.floorh, si.floorh),
           multiIf(t.action = 'door_owc', si.floorh, t.action = 'door_cwo', si.ceilh, t.action = 'crush', si.ceilh, si.ceilh),
           t.speed, t.wait,
           toUInt8(t.action IN ('door_owc', 'door_cwo', 'lift', 'lift_perp', 'crush')),
           toUInt8(t.action IN ('lift_perp', 'crush')),
           toUInt8(multiIf(t.action IN ('stop_crush', 'stop_perp'), 6, t.action = 'crush', 5, t.special IN (1, 26, 27, 28, 117), 1,
                           t.action LIKE 'door%', 2, t.action LIKE 'lift%', 3, 4))),
           'Tuple(UInt16, Float64, Float64, Float64, Float64, Float64, UInt16, UInt8, UInt8, UInt8)')) AS acts
FROM trig_targets t
JOIN active_sectors a ON a.map = t.map AND a.sector = t.sector
JOIN sector_info si ON si.map = t.map AND si.sector = t.sector
LEFT JOIN sector_shortlow ss ON ss.map = t.map AND ss.sector = t.sector
GROUP BY t.map, t.line
SETTINGS join_use_nulls = 0;

