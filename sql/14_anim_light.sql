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
