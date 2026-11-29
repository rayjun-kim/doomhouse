-- 14: animated textures (water, nukage, lava, falls, …) and sector light effects (blink, flash, glow, flicker). Doom's p_spec.c / p_lights.c tables as data.
--     The render query picks the current frame from the clock (now64) → water flows and lights blink even when the player stands still and ticks stop.

-- ── Animated textures: the original animdefs (first, last). Like Doom, every texture/flat between the two names forms the cycle (one frame per 8 tics) ──
--   tex_meta ids follow the WAD's flat order / TEXTURE1 order, so the frames in between are consecutive and, being the same size, evenly spaced (sz) in the atlas.
--   key = atlas base. The renderer reads base → b0 + ((k + time) % n) × sz instead.
DROP DICTIONARY IF EXISTS dict_anim;
DROP TABLE IF EXISTS anim_tex;
CREATE TABLE anim_tex (key UInt64, n UInt8, k UInt8, b0 UInt64, sz UInt64) ENGINE = MergeTree ORDER BY key;
INSERT INTO anim_tex
WITH defs AS (
    SELECT d.1 AS kind, d.2 AS first, d.3 AS last FROM (SELECT arrayJoin([
        ('flat', 'NUKAGE1', 'NUKAGE3'), ('flat', 'FWATER1', 'FWATER4'), ('flat', 'SWATER1', 'SWATER4'), ('flat', 'LAVA1', 'LAVA4'),
        ('flat', 'BLOOD1', 'BLOOD3'), ('flat', 'RROCK05', 'RROCK08'), ('flat', 'SLIME01', 'SLIME04'), ('flat', 'SLIME05', 'SLIME08'),
        ('flat', 'SLIME09', 'SLIME12'),
        ('wall', 'BLODGR1', 'BLODGR4'), ('wall', 'SLADRIP1', 'SLADRIP3'), ('wall', 'BLODRIP1', 'BLODRIP4'), ('wall', 'FIREWALA', 'FIREWALL'),
        ('wall', 'GSTFONT1', 'GSTFONT3'), ('wall', 'FIRELAV3', 'FIRELAVA'), ('wall', 'FIREMAG1', 'FIREMAG3'), ('wall', 'FIREBLU1', 'FIREBLU2'),
        ('wall', 'ROCKRED1', 'ROCKRED3'), ('wall', 'BFALL1', 'BFALL4'), ('wall', 'SFALL1', 'SFALL4'), ('wall', 'WFALL1', 'WFALL4'),
        ('wall', 'DBRAIN1', 'DBRAIN4')]) AS d)),
ranges AS (
    SELECT d.kind AS kind, a.id AS id0, b.id AS id1, a.base AS b0, toUInt64(a.w) * a.h AS sz
    FROM defs d
    JOIN tex_meta a ON a.kind = d.kind AND a.name = d.first
    JOIN tex_meta b ON b.kind = d.kind AND b.name = d.last
    WHERE b.id > a.id)
SELECT m.base AS key, toUInt8(r.id1 - r.id0 + 1) AS n, toUInt8(m.id - r.id0) AS k, r.b0, r.sz
FROM ranges r JOIN tex_meta m ON m.kind = r.kind AND m.id BETWEEN r.id0 AND r.id1
WHERE toUInt64(m.w) * m.h = r.sz AND m.base = r.b0 + (m.id - r.id0) * r.sz;   -- only frames whose size and spacing match (otherwise it stays static)
CREATE DICTIONARY dict_anim (key UInt64, n UInt8 DEFAULT 1, k UInt8 DEFAULT 0, b0 UInt64 DEFAULT 0, sz UInt64 DEFAULT 0) PRIMARY KEY key
SOURCE(CLICKHOUSE(TABLE 'anim_tex' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

-- ── Sector light effects: key = map × 65536 + sector ──
--   spec 1 random flash, 2·4 fast strobe (dark 15 tics / bright 5 tics), 3 slow strobe (dark 35 tics), 12 slow synced, 13 fast synced,
--   8 glow (8 per tic between min and max), 17 fire flicker (every 4 tics darker by 0–3 × 16)
--   lmax = sector light, lmin = darkest neighbour light (Doom's P_FindMinSurroundingLight). Strobes use 0 if both are equal, flicker adds 16.
--   phase: 0 for synced (12·13) and glow, otherwise a per-sector value (the original starts the counters at random)
DROP DICTIONARY IF EXISTS dict_slight;
DROP TABLE IF EXISTS sector_light_fx;
CREATE TABLE sector_light_fx (key UInt64, spec UInt8, lmax Int16, lmin Int16, phase UInt32) ENGINE = MergeTree ORDER BY key;
INSERT INTO sector_light_fx
WITH nb AS (
    SELECT map, s, min(nl) AS nmin FROM (
        SELECT l.map AS map, l.f_sector AS s, n.light AS nl FROM coll_lines l JOIN sectors n ON n.map = l.map AND n.id = l.b_sector WHERE l.two_sided
        UNION ALL
        SELECT l.map, l.b_sector, n.light FROM coll_lines l JOIN sectors n ON n.map = l.map AND n.id = l.f_sector WHERE l.two_sided)
    GROUP BY map, s)
SELECT toUInt64(s.map) * 65536 + s.id AS key, toUInt8(s.special) AS spec, s.light AS lmax,
       toInt16(multiIf(s.special IN (2, 3, 4, 12, 13) AND least(s.light, ifNull(nb.nmin, s.light)) = s.light, 0,
                       s.special = 17, least(s.light, ifNull(nb.nmin, s.light)) + 16,
                       least(s.light, ifNull(nb.nmin, s.light)))) AS lmin,
       toUInt32(if(s.special IN (8, 12, 13), 0, cityHash64(s.map, s.id) % 64)) AS phase
FROM sectors s LEFT JOIN nb ON nb.map = s.map AND nb.s = s.id
WHERE s.special IN (1, 2, 3, 4, 8, 12, 13, 17)
SETTINGS join_use_nulls = 1;
CREATE DICTIONARY dict_slight (key UInt64, spec UInt8 DEFAULT 0, lmax Int16 DEFAULT 0, lmin Int16 DEFAULT 0, phase UInt32 DEFAULT 0) PRIMARY KEY key
SOURCE(CLICKHOUSE(TABLE 'sector_light_fx' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

-- ── Sector specials the combat tick needs (damaging floors 4 5 7 16, secret 9): key = map × 65536 + sector ──
DROP DICTIONARY IF EXISTS dict_sspec;
DROP TABLE IF EXISTS sector_special;
CREATE TABLE sector_special ENGINE = MergeTree ORDER BY key AS
SELECT toUInt64(map) * 65536 + id AS key, toUInt8(special) AS special FROM sectors WHERE special IN (4, 5, 7, 9, 16);
CREATE DICTIONARY dict_sspec (key UInt64, special UInt8 DEFAULT 0) PRIMARY KEY key
SOURCE(CLICKHOUSE(TABLE 'sector_special' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

-- ── Per-map totals for the intermission: secret sectors ──
DROP DICTIONARY IF EXISTS dict_mapstat;
DROP TABLE IF EXISTS map_stats;
CREATE TABLE map_stats ENGINE = MergeTree ORDER BY map AS
SELECT toUInt64(m.map) AS map, toUInt32(countIf(s.special = 9)) AS secrets FROM mapinfo m LEFT JOIN sectors s ON s.map = m.map GROUP BY m.map;
CREATE DICTIONARY dict_mapstat (map UInt64, secrets UInt32 DEFAULT 0) PRIMARY KEY map
SOURCE(CLICKHOUSE(TABLE 'map_stats' DB 'doom')) LAYOUT(FLAT()) LIFETIME(0);

-- ── All 14 PLAYPAL palettes (0 normal, 1–8 damage red, 9–12 pickup yellow, 13 radiation suit green), like Doom's ST_doPaletteStuff ──
DROP TABLE IF EXISTS palettes;
CREATE TABLE palettes ENGINE = MergeTree ORDER BY (pal, idx) AS
WITH assumeNotNull((SELECT data FROM lumps WHERE name = 'PLAYPAL')) AS d
SELECT toUInt8(intDiv(number, 256)) AS pal, toUInt16(number % 256) AS idx,
       reinterpretAsUInt8(substring(d, number * 3 + 1, 1)) AS r, reinterpretAsUInt8(substring(d, number * 3 + 2, 1)) AS g,
       reinterpretAsUInt8(substring(d, number * 3 + 3, 1)) AS b
FROM numbers(14 * 256);

-- ── Teleporters monsters use (39 W1, 97 WR, 125 W1 and 126 WR monster-only): per map, [(x1, y1, dx, dy, destination x, destination y)]; destination = thing 14 in the tagged sector ──
DROP DICTIONARY IF EXISTS dict_mtele;
DROP TABLE IF EXISTS mon_tele;
CREATE TABLE mon_tele ENGINE = MergeTree ORDER BY map AS
SELECT toUInt64(l.map) AS map, groupArray(CAST((l.x1, l.y1, l.x2 - l.x1, l.y2 - l.y1, d.x, d.y), 'Tuple(Float64, Float64, Float64, Float64, Float64, Float64)')) AS lines
FROM coll_lines l
JOIN sector_info s ON s.map = l.map AND s.tag = l.tag
JOIN (SELECT th.map AS map, ts.sector AS sector, argMin(th.x, th.id) AS x, argMin(th.y, th.id) AS y
      FROM things th JOIN thing_sec ts ON ts.map = th.map AND ts.id = th.id WHERE th.type = 14 GROUP BY th.map, ts.sector) d
  ON d.map = l.map AND d.sector = s.sector
WHERE l.special IN (39, 97, 125, 126) AND l.tag != 0
GROUP BY l.map;
CREATE DICTIONARY dict_mtele (map UInt64, lines Array(Tuple(Float64, Float64, Float64, Float64, Float64, Float64))) PRIMARY KEY map
SOURCE(CLICKHOUSE(TABLE 'mon_tele' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

-- ── Lines monsters use (P_UseSpecialLine / P_CrossSpecialLine for non-players): manual doors (1, not secret) when blocked by them,
--    and walk-over lifts (88 WR, 10 W1) / door (4 W1) when they cross them. Per map: [(x1, y1, dx, dy, line id)]
DROP DICTIONARY IF EXISTS dict_muse;
DROP TABLE IF EXISTS mon_use;
CREATE TABLE mon_use ENGINE = MergeTree ORDER BY map AS
SELECT toUInt64(map) AS map,
       groupArrayIf(CAST((x1, y1, x2 - x1, y2 - y1, toUInt32(id)), 'Tuple(Float64, Float64, Float64, Float64, UInt32)'), special = 1) AS doors,
       groupArrayIf(CAST((x1, y1, x2 - x1, y2 - y1, toUInt32(id)), 'Tuple(Float64, Float64, Float64, Float64, UInt32)'), special IN (4, 10, 88)) AS walks
FROM coll_lines WHERE (special = 1 AND bitAnd(flags, 32) = 0) OR special IN (4, 10, 88)
GROUP BY map;
CREATE DICTIONARY dict_muse (map UInt64, doors Array(Tuple(Float64, Float64, Float64, Float64, UInt32)), walks Array(Tuple(Float64, Float64, Float64, Float64, UInt32)))
PRIMARY KEY map SOURCE(CLICKHOUSE(TABLE 'mon_use' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

-- ── Switch textures (Doom's alphSwitchList): SW1xxx ↔ SW2xxx by atlas base. A used switch shows the other one (repeatable switches for 1 s) ──
DROP DICTIONARY IF EXISTS dict_switch;
DROP TABLE IF EXISTS switch_tex;
CREATE TABLE switch_tex ENGINE = MergeTree ORDER BY key AS
SELECT a.base AS key, b.base AS b FROM tex_meta a JOIN tex_meta b ON b.kind = 'wall' AND b.name = 'SW2' || substring(a.name, 4)
WHERE a.kind = 'wall' AND a.name LIKE 'SW1%' AND a.w = b.w AND a.h = b.h
UNION ALL
SELECT b.base, a.base FROM tex_meta a JOIN tex_meta b ON b.kind = 'wall' AND b.name = 'SW2' || substring(a.name, 4)
WHERE a.kind = 'wall' AND a.name LIKE 'SW1%' AND a.w = b.w AND a.h = b.h;
CREATE DICTIONARY dict_switch (key UInt64, b UInt64) PRIMARY KEY key SOURCE(CLICKHOUSE(TABLE 'switch_tex' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

-- ── Ending text backgrounds: the flat Doom tiles behind each episode's text (F_StartFinale) → atlas base ──
DROP DICTIONARY IF EXISTS dict_finbg;
DROP TABLE IF EXISTS finale_bg;
CREATE TABLE finale_bg ENGINE = MergeTree ORDER BY e AS
SELECT toUInt64(e) AS e, ifNull((SELECT any(base) FROM tex_meta WHERE kind = 'flat' AND name = n), 0) AS base
FROM (SELECT arrayJoin([(1, 'FLOOR4_8'), (2, 'SFLR6_1'), (3, 'MFLR8_4'), (4, 'MFLR8_3')]) AS t, t.1 AS e, t.2 AS n);
CREATE DICTIONARY dict_finbg (e UInt64, base UInt64) PRIMARY KEY e SOURCE(CLICKHOUSE(TABLE 'finale_bg' DB 'doom')) LAYOUT(FLAT()) LIFETIME(0);

-- ── Sound effects (Doom info.c / p_*.c): monster sounds by (type × 8 + event), event 0 sight 1 attack 2 melee 3 pain 4 death; several = pick one at random ──
DROP DICTIONARY IF EXISTS dict_msnd;
DROP TABLE IF EXISTS mon_sounds;
CREATE TABLE mon_sounds (key UInt64, names Array(String)) ENGINE = MergeTree ORDER BY key;
INSERT INTO mon_sounds SELECT t.1 * 8 + t.2, t.3 FROM (SELECT arrayJoin([
  (3004, 0, ['DSPOSIT1', 'DSPOSIT2', 'DSPOSIT3']), (3004, 1, ['DSPISTOL']), (3004, 3, ['DSPOPAIN']), (3004, 4, ['DSPODTH1', 'DSPODTH2', 'DSPODTH3']),
  (9, 0, ['DSPOSIT1', 'DSPOSIT2', 'DSPOSIT3']), (9, 1, ['DSSHOTGN']), (9, 3, ['DSPOPAIN']), (9, 4, ['DSPODTH1', 'DSPODTH2', 'DSPODTH3']),
  (3001, 0, ['DSBGSIT1', 'DSBGSIT2']), (3001, 1, ['DSFIRSHT']), (3001, 2, ['DSCLAW']), (3001, 3, ['DSPOPAIN']), (3001, 4, ['DSBGDTH1', 'DSBGDTH2']),
  (3002, 0, ['DSSGTSIT']), (3002, 2, ['DSSGTATK']), (3002, 3, ['DSDMPAIN']), (3002, 4, ['DSSGTDTH']),
  (58, 0, ['DSSGTSIT']), (58, 2, ['DSSGTATK']), (58, 3, ['DSDMPAIN']), (58, 4, ['DSSGTDTH']),
  (3005, 0, ['DSCACSIT']), (3005, 1, ['DSFIRSHT']), (3005, 2, ['DSCLAW']), (3005, 3, ['DSDMPAIN']), (3005, 4, ['DSCACDTH']),
  (3006, 1, ['DSSKLATK']), (3006, 2, ['DSSKLATK']), (3006, 3, ['DSDMPAIN']), (3006, 4, ['DSFIRXPL']),
  (3003, 0, ['DSBRSSIT']), (3003, 1, ['DSFIRSHT']), (3003, 2, ['DSCLAW']), (3003, 3, ['DSDMPAIN']), (3003, 4, ['DSBRSDTH']),
  (16, 0, ['DSCYBSIT']), (16, 1, ['DSRLAUNC']), (16, 3, ['DSDMPAIN']), (16, 4, ['DSCYBDTH']),
  (7, 0, ['DSSPISIT']), (7, 1, ['DSSHOTGN']), (7, 3, ['DSDMPAIN']), (7, 4, ['DSSPIDTH']),
  (2035, 4, ['DSBAREXP'])]) AS t);
CREATE DICTIONARY dict_msnd (key UInt64, names Array(String)) PRIMARY KEY key SOURCE(CLICKHOUSE(TABLE 'mon_sounds' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

-- ── Centre of every active (moving) sector per map, for door/lift/floor sounds: active number → (x, y) ──
DROP DICTIONARY IF EXISTS dict_actxy;
DROP TABLE IF EXISTS act_xy;
CREATE TABLE act_xy ENGINE = MergeTree ORDER BY map AS
SELECT toUInt64(a.map) AS map, arrayMap(x -> (x.2, x.3), arraySort(groupArray((a.idx, c.cx, c.cy)))) AS xy
FROM active_sectors a
JOIN (SELECT map, s, avg(x) AS cx, avg(y) AS cy FROM (
        SELECT map, f_sector AS s, x1 AS x, y1 AS y FROM coll_lines UNION ALL SELECT map, b_sector, x1, y1 FROM coll_lines WHERE two_sided)
      GROUP BY map, s) c ON c.map = a.map AND c.s = a.sector
GROUP BY a.map;
CREATE DICTIONARY dict_actxy (map UInt64, xy Array(Tuple(Float64, Float64))) PRIMARY KEY map SOURCE(CLICKHOUSE(TABLE 'act_xy' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

-- ── Automap lines per map (AM_drawWalls): (x1, y1, x2, y2, front sector, back sector, colour class) — never-drawn lines (flag 128) left out.
--    colour class: 1 one-sided or secret (red 176), 2 floor step (brown 64), 3 ceiling step (yellow 231), 4 teleporter (red), 5 same heights (grey 96, computer map only)
DROP DICTIONARY IF EXISTS dict_amap;
DROP TABLE IF EXISTS amap_lines;
CREATE TABLE amap_lines ENGINE = MergeTree ORDER BY map AS
SELECT toUInt64(l.map) AS map,
       groupArray(CAST((l.x1, l.y1, l.x2, l.y2, toUInt16(l.f_sector), toUInt16(if(l.two_sided, l.b_sector, l.f_sector)),
         toUInt8(multiIf(NOT l.two_sided OR bitAnd(l.flags, 32) != 0, 1, l.special IN (39, 97), 4,
                         f.floorh != b.floorh, 2, f.ceilh != b.ceilh, 3, 5))), 'Tuple(Float64, Float64, Float64, Float64, UInt16, UInt16, UInt8)')) AS lines
FROM coll_lines l JOIN sectors f ON f.map = l.map AND f.id = l.f_sector LEFT JOIN sectors b ON b.map = l.map AND b.id = l.b_sector
WHERE bitAnd(l.flags, 128) = 0
GROUP BY l.map
SETTINGS join_use_nulls = 0;
CREATE DICTIONARY dict_amap (map UInt64, lines Array(Tuple(Float64, Float64, Float64, Float64, UInt16, UInt16, UInt8))) PRIMARY KEY map
SOURCE(CLICKHOUSE(TABLE 'amap_lines' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

-- ── Save games: copies of a session's two state rows under a slot name (Doom's 6 slots; the page prefixes a per-browser id) ──
DROP TABLE IF EXISTS saves_player;
CREATE TABLE saves_player ENGINE = MergeTree ORDER BY (slot, saved_at) AS SELECT '' AS slot, now64(3) AS saved_at, * FROM player_live WHERE 0;
DROP TABLE IF EXISTS saves_mon;
CREATE TABLE saves_mon ENGINE = MergeTree ORDER BY (slot, saved_at) AS SELECT '' AS slot, now64(3) AS saved_at, * FROM mon_live WHERE 0;
