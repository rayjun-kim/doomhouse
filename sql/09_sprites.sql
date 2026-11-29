-- 09: sprites (monsters, items, decorations, weapons). The WAD's S_START..S_END patches are decoded with SQL into an atlas with transparency.
--     Like the original, one of 8 rotation frames is picked by viewing angle (name rule NAME F R [F R]), and mirrored frames are handled.
--     (monster movement and combat are handled by the combat tick, not here)

-- Doom thing number → sprite name + frame
DROP TABLE IF EXISTS thing_sprite_map;
CREATE TABLE thing_sprite_map (type Int16, prefix String, frame String) ENGINE = MergeTree ORDER BY type;
INSERT INTO thing_sprite_map VALUES
 (3004,'POSS','A'),(9,'SPOS','A'),(3001,'TROO','A'),(3002,'SARG','A'),(58,'SARG','A'),(3003,'BOSS','A'),
 (2035,'BAR1','A'),(2014,'BON1','A'),(2015,'BON2','A'),(2008,'SHEL','A'),(2049,'SBOX','A'),(2048,'AMMO','A'),
 (2007,'CLIP','A'),(2010,'ROCK','A'),(2046,'BROK','A'),(2011,'STIM','A'),(2012,'MEDI','A'),(2013,'SOUL','A'),
 (2001,'SHOT','A'),(2002,'MGUN','A'),(2003,'LAUN','A'),(2004,'PLAS','A'),(2005,'CSAW','A'),(2006,'BFUG','A'),
 (2018,'ARM1','A'),(2019,'ARM2','A'),(2023,'PSTR','A'),(2047,'CELL','A'),(17,'CELP','A'),(2022,'PINV','A'),
 (2024,'PINS','A'),(2025,'SUIT','A'),(2026,'PMAP','A'),(2045,'PVIS','A'),(5,'BKEY','A'),(6,'YKEY','A'),(13,'RKEY','A'),
 (48,'ELEC','A'),(2028,'COLU','A'),(43,'TRE1','A'),(54,'TRE2','A'),(47,'SMIT','A'),(34,'CAND','A'),(35,'CBRA','A'),
 (30,'COL1','A'),(31,'COL2','A'),(32,'COL3','A'),(33,'COL4','A'),(37,'COL6','A'),(41,'CEYE','A'),(42,'FSKU','A'),
 (44,'TBLU','A'),(45,'TGRN','A'),(46,'TRED','A'),(55,'SMBT','A'),(56,'SMGT','A'),(57,'SMRT','A'),
 (18,'POSS','L'),(19,'SPOS','L'),(20,'TROO','M'),(21,'SARG','N'),(15,'PLAY','N'),(10,'PLAY','W'),(12,'PLAY','W'),
 (24,'POL5','A'),(25,'POL1','A'),(26,'POL6','A'),(27,'POL4','A'),(28,'POL2','A'),(29,'POL3','A'),
 (7,'SPID','A'),(8,'BPAK','A'),(16,'CYBR','A'),(22,'HEAD','L'),(36,'COL5','A'),(38,'RSKU','A'),(39,'YSKU','A'),(40,'BSKU','A'),
 (49,'GOR1','A'),(50,'GOR2','A'),(51,'GOR3','A'),(52,'GOR4','A'),(53,'GOR5','A'),(59,'GOR2','A'),(60,'GOR4','A'),(61,'GOR3','A'),
 (62,'GOR5','A'),(63,'GOR1','A'),(3005,'HEAD','A'),(3006,'SKUL','A'),(70,'FCAN','A');

-- Expand sprite lumps into (name, frame, rotation, mirrored). e.g. TROOA2A8 → (TROO,A,2,0), (TROO,A,8,1)
DROP TABLE IF EXISTS spr_frames;
CREATE TABLE spr_frames ENGINE = MergeTree ORDER BY (prefix, frame, rot) AS
SELECT idx AS lump, substring(name, 1, 4) AS prefix, f.1 AS frame, toUInt8(toUInt8OrZero(f.2)) AS rot, f.3 AS flip
FROM lumps
ARRAY JOIN arrayFilter(x -> x.1 != '', [(substring(name, 5, 1), substring(name, 6, 1), toUInt8(0)),
                                        (substring(name, 7, 1), substring(name, 8, 1), toUInt8(1))]) AS f
WHERE idx > (SELECT idx FROM lumps WHERE name = 'S_START') AND idx < (SELECT idx FROM lumps WHERE name = 'S_END')
  AND length(name) >= 6;

-- Only the lumps we need: (name, frame) used by map things + monster walk ×2, attack, pain, corpse + the 8 weapons (all frames A–D)
--   and their muzzle flashes (flash = 1: PISF, SHTF, CHGF, MISF, PLSF, BFGF; the fist and the chainsaw have none)
DROP TABLE IF EXISTS weapon_spr;
CREATE TABLE weapon_spr (w UInt8, prefix String, flash UInt8) ENGINE = MergeTree ORDER BY w;
INSERT INTO weapon_spr VALUES (1, 'PUNG', 0), (2, 'PISG', 0), (3, 'SHTG', 0), (4, 'CHGG', 0), (5, 'MISG', 0), (6, 'PLSG', 0), (7, 'BFGG', 0), (8, 'SAWG', 0),
                              (2, 'PISF', 1), (3, 'SHTF', 1), (4, 'CHGF', 1), (5, 'MISF', 1), (6, 'PLSF', 1), (7, 'BFGF', 1);
DROP TABLE IF EXISTS spr_needed;
CREATE TABLE spr_needed ENGINE = MergeTree ORDER BY lump AS
SELECT DISTINCT f.lump AS lump
FROM spr_frames f
WHERE (f.prefix, f.frame) IN (SELECT prefix, frame FROM thing_sprite_map WHERE type IN (SELECT type FROM things))
   OR (f.prefix, f.frame) IN (SELECT prefix, arrayJoin(['A', 'B', f_att, f_pain, f_dead]) FROM mtype)
   OR (f.prefix, f.frame) IN (SELECT prefix, arrayJoin(['A', 'B', 'C', 'D']) FROM weapon_spr)
   OR (f.prefix, f.frame) IN (('PUFF', 'A'), ('PUFF', 'B'), ('PUFF', 'C'), ('PUFF', 'D'), ('BLUD', 'A'), ('BLUD', 'B'), ('BLUD', 'C'), ('CLIP', 'A'), ('SHOT', 'A'))
   OR f.prefix IN ('BAL1', 'BAL2', 'BAL7', 'MISL', 'PLSS', 'PLSE', 'BFS1', 'BFE1', 'BEXP', 'TFOG');

-- Patch bytes → Dictionary (key = index * 65536 + offset), patch header, post chain decoding (same approach as 03)
DROP DICTIONARY IF EXISTS dict_sprbytes;
DROP TABLE IF EXISTS spr_bytes;
CREATE TABLE spr_bytes (key UInt64, b UInt8) ENGINE = MergeTree ORDER BY key;
INSERT INTO spr_bytes
SELECT toUInt64(n.lump) * 65536 + (i - 1) AS key, reinterpretAsUInt8(ch) AS b
FROM spr_needed n JOIN lumps l ON l.idx = n.lump
ARRAY JOIN splitByString('', l.data) AS ch, arrayEnumerate(splitByString('', l.data)) AS i;
CREATE DICTIONARY dict_sprbytes (key UInt64, b UInt8) PRIMARY KEY key
SOURCE(CLICKHOUSE(TABLE 'spr_bytes' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

DROP DICTIONARY IF EXISTS dict_sprm;
DROP TABLE IF EXISTS spr_meta;
CREATE TABLE spr_meta ENGINE = MergeTree ORDER BY lump AS
SELECT lump, b0, toUInt32(w0) AS w, toUInt32(h0) AS h, lo, tof,
       toUInt64(sum(toUInt64(w0) * h0) OVER (ORDER BY lump ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) - toUInt64(w0) * h0) AS base
FROM (SELECT toUInt64(lump) AS lump, toUInt64(lump) * 65536 AS b0,
             reinterpretAsInt16(char(dictGetUInt8('doom.dict_sprbytes', 'b', b0 + 0), dictGetUInt8('doom.dict_sprbytes', 'b', b0 + 1))) AS w0, reinterpretAsInt16(char(dictGetUInt8('doom.dict_sprbytes', 'b', b0 + 2), dictGetUInt8('doom.dict_sprbytes', 'b', b0 + 3))) AS h0, reinterpretAsInt16(char(dictGetUInt8('doom.dict_sprbytes', 'b', b0 + 4), dictGetUInt8('doom.dict_sprbytes', 'b', b0 + 5))) AS lo, reinterpretAsInt16(char(dictGetUInt8('doom.dict_sprbytes', 'b', b0 + 6), dictGetUInt8('doom.dict_sprbytes', 'b', b0 + 7))) AS tof
      FROM spr_needed);
DROP DICTIONARY IF EXISTS dict_sprm;
CREATE DICTIONARY dict_sprm (lump UInt64, w UInt32, h UInt32, lo Int16, tof Int16, base UInt64) PRIMARY KEY lump
SOURCE(CLICKHOUSE(TABLE 'spr_meta' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);

DROP TABLE IF EXISTS spr_texels;
CREATE TABLE spr_texels (key UInt64, c UInt16) ENGINE = MergeTree ORDER BY key;
INSERT INTO spr_texels
WITH RECURSIVE walk AS (
    SELECT lump, b0, base, h, sz, toUInt64(px) AS px,
           toUInt64(dictGetUInt8('doom.dict_sprbytes', 'b', b0 + 8 + px * 4))
         + toUInt64(dictGetUInt8('doom.dict_sprbytes', 'b', b0 + 9 + px * 4)) * 256
         + toUInt64(dictGetUInt8('doom.dict_sprbytes', 'b', b0 + 10 + px * 4)) * 65536 AS pos
    FROM (SELECT m.lump AS lump, m.b0 AS b0, m.base AS base, m.h AS h, toUInt64(l.size) AS sz, arrayJoin(range(m.w)) AS px
          FROM spr_meta m JOIN lumps l ON l.idx = m.lump)
    UNION ALL
    SELECT lump, b0, base, h, sz, px, toUInt64(pos + dictGetUInt8('doom.dict_sprbytes', 'b', b0 + pos + 1) + 4) AS pos
    FROM walk WHERE pos < sz AND dictGetUInt8('doom.dict_sprbytes', 'b', b0 + pos) != 255
)
SELECT base + px * h + (toUInt64(dictGetUInt8('doom.dict_sprbytes', 'b', b0 + pos)) + k) AS key,
       toUInt16(dictGetUInt8('doom.dict_sprbytes', 'b', b0 + pos + 3 + k)) + 1 AS c     -- 0 = transparent
FROM walk ARRAY JOIN range(toUInt64(dictGetUInt8('doom.dict_sprbytes', 'b', b0 + pos + 1))) AS k
WHERE pos < sz AND dictGetUInt8('doom.dict_sprbytes', 'b', b0 + pos) != 255
  AND toUInt64(dictGetUInt8('doom.dict_sprbytes', 'b', b0 + pos)) + k < h;

-- Grates and fences (Doom's masked midtextures): the middle texture of a two-sided line has holes (transparent), so it goes into this sprite
-- texel Dictionary with transparency (0 = transparent) instead of the wall atlas. The wall atlas only has texels covered by a patch, so dictHas means 'opaque'.
DROP TABLE IF EXISTS masked_tex;
CREATE TABLE masked_tex ENGINE = MergeTree ORDER BY tid AS
SELECT tid, w, h, b,
       (SELECT max(base + toUInt64(w) * h) FROM spr_meta) + sum(toUInt64(w) * h) OVER (ORDER BY tid ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) - toUInt64(w) * h AS mbase
FROM (SELECT DISTINCT t_mid AS tid, mi_w AS w, mi_h AS h, mi_b AS b FROM sides WHERE two_sided AND mi_w > 0);
INSERT INTO spr_texels
SELECT mbase + i AS key, toUInt16(dictGetUInt8('doom.dict_texel', 'c', b + i)) + 1 AS c
FROM masked_tex ARRAY JOIN range(toUInt64(w) * h) AS i
WHERE dictHas('doom.dict_texel', b + i);

DROP DICTIONARY IF EXISTS dict_sprtex;
CREATE DICTIONARY dict_sprtex (key UInt64, c UInt16 DEFAULT 0) PRIMARY KEY key
SOURCE(CLICKHOUSE(TABLE 'spr_texels' DB 'doom')) LAYOUT(FLAT(INITIAL_ARRAY_SIZE 65536 MAX_ARRAY_SIZE 4194304)) LIFETIME(0);

-- (name, frame) → 8 rotation frames (lump, mirrored, w, h, lo, to, base). A frame with only rotation 0 uses the same picture for all 8
DROP TABLE IF EXISTS spr_rots;
CREATE TABLE spr_rots ENGINE = MergeTree ORDER BY (prefix, frame) AS
SELECT prefix, frame,
       arrayMap(q -> (toUInt64(q.3), q.2,
                      dictGetUInt32('doom.dict_sprm', 'w', toUInt64(q.3)), dictGetUInt32('doom.dict_sprm', 'h', toUInt64(q.3)),
                      dictGetInt16('doom.dict_sprm', 'lo', toUInt64(q.3)), dictGetInt16('doom.dict_sprm', 'tof', toUInt64(q.3)),
                      dictGetUInt64('doom.dict_sprm', 'base', toUInt64(q.3))),
                arrayMap(r -> arrayFirst(q -> q.1 = 0 OR q.1 = r, fr), range(1, 9))) AS rots
FROM (SELECT prefix, frame, groupArray((rot, flip, lump)) AS fr FROM spr_frames WHERE lump IN (SELECT lump FROM spr_needed) GROUP BY prefix, frame);

-- Things placed on the maps (normal skill, single player). rotset: monsters get [walk A, walk B, attack, pain, corpse], others [base frame]
--   (falls back to the base frame when a letter is missing). mi: monster number (index into the combat state arrays), else 0
DROP TABLE IF EXISTS things_vis;
CREATE TABLE things_vis ENGINE = MergeTree ORDER BY (map, tid) AS
WITH byp AS (SELECT prefix, groupArray((frame, rots)) AS fs FROM spr_rots GROUP BY prefix)
SELECT t.map AS map, toUInt32(t.id) AS tid, t.x AS x, t.y AS y, t.angle * pi() / 180 AS ta, t.type AS type, toUInt8(bitAnd(t.flags, 7)) AS skf,
       toUInt16(ts.sector + 1) AS si,
       dictGetInt16('doom.dict_sector', 'light', toUInt64(t.map) * 65536 + ts.sector) AS light,
       ifNull(md.mi, 0) AS mi,
       arrayMap(L -> if(L = '-', CAST([], 'Array(Tuple(UInt64, UInt8, UInt32, UInt32, Int16, Int16, UInt64))'),   -- '-' = nothing (exploded barrel)
                        if(empty(arrayFirst(q -> q.1 = L, b.fs).2), arrayFirst(q -> q.1 = m.frame, b.fs).2, arrayFirst(q -> q.1 = L, b.fs).2)),
                if(md.mi > 0, [m.frame, 'B', mt.f_att, mt.f_pain, mt.f_dead], [m.frame])) AS rotset
FROM things t
JOIN thing_sec ts ON ts.map = t.map AND ts.id = t.id
JOIN thing_sprite_map m ON m.type = t.type
JOIN byp b ON b.prefix = m.prefix
LEFT JOIN mon_def md ON md.map = t.map AND md.tid = t.id
LEFT JOIN mtype mt ON mt.type = toUInt64(t.type)
WHERE bitAnd(t.flags, 7) != 0 AND bitAnd(t.flags, 16) = 0 AND notEmpty(arrayFirst(q -> q.1 = m.frame, b.fs).2)
SETTINGS join_use_nulls = 0;

-- ── Render object table: walls (kind 0) + sprites (kind 1) + first-person weapon (kind 2) in one table ──
-- Sprites are treated as 'billboard segments that always face the viewer', so they go through the same ray-intersection and occlusion pipeline as walls.
-- (a UNION/GROUP BY z-buffer added +40 ms of query analysis per frame, so all sources are one table)
-- map: map number (weapons use 0 = all maps), tid: thing number (hide picked items), mi: monster number (position and state come from the combat state),
-- wsel: weapon row selector = weapon number (1–8), or 16 + weapon number for its muzzle flash; rotset = frames A–D (a missing letter falls back to A), scroll: sideways scrolling wall (special 48), hw: sprite half width
-- mslot/mkind: missile slot (1–32, index into mon_live.mis) and the missile kind this row draws; rotset = [flight A, flight B, explosion frames…]
-- dr: dropped item slot (1–64, index into the session's mon_live.drops array). rotset = [clip CLIP A, shotgun SHOT A]
-- kind 3 = grate: placed on a line like a wall (front side only), one template (8, w, h, dictionary base, reference 5 lower ceiling / 6 higher floor, offset)
-- fx: hit effect slot (1–8, index into the session's mon_live.fx array). rotset of effect rows = [puff PUFF A–D, blood BLUD C·B·A] (original animation order)
DROP TABLE IF EXISTS render_objs;
CREATE TABLE render_objs ENGINE = MergeTree ORDER BY (map, kind) AS
SELECT map, toUInt8(0) AS kind, lid AS tid, toUInt32(0) AS mi,   -- walls carry their line id in tid (switch textures)
       toUInt8(0) AS wsel, x1, y1, x2, y2, len, two_sided, both_sky, xoff, scroll,
       flat_startmap, wall_startmap, ni, ri, tpl,
       CAST([], 'Array(Array(Tuple(UInt64, UInt8, UInt32, UInt32, Int16, Int16, UInt64)))') AS rotset, 0. AS ta, 0. AS hw, toUInt8(0) AS fx, toUInt8(0) AS dr, toUInt8(0) AS mslot, toUInt8(0) AS mkind
FROM sides_hot
UNION ALL
SELECT map, 1, tid, mi, toUInt8(skf + if(type = 58, 8, 0)), x, y, x, y, 0., true, false, 0., false, 0, (15 - least(15, greatest(0, intDiv(light, 16)))) * 4, si, si,   -- wsel: skill bits (1 2 4) + 8 spectre (fuzz)
       CAST([], 'Array(Tuple(UInt8, UInt32, UInt32, UInt64, UInt8, Float64))'),
       CAST(rotset, 'Array(Array(Tuple(UInt64, UInt8, UInt32, UInt32, Int16, Int16, UInt64)))'), ta,
       -- for the screen column range: the edge farthest from the centre over all frames (mirrored frames included)
       arrayMax(arrayMap(f -> arrayMax(arrayMap(q -> greatest(toFloat64(q.5), toFloat64(q.3) - q.5), f)), rotset)) + 2, toUInt8(0), toUInt8(0), toUInt8(0), toUInt8(0)
FROM things_vis
UNION ALL
SELECT 0, 2, 0, 0, toUInt8(w + flash * 16), 0., 0., 0., 0., 0., true, false, 0., false, 0, 0, 1, 1,
       CAST([], 'Array(Tuple(UInt8, UInt32, UInt32, UInt64, UInt8, Float64))'),
       CAST(arrayMap(L -> arrayMap(i -> if(empty(arrayFirst(q -> q.1 = L, fs).2), arrayFirst(q -> q.1 = 'A', fs).2, arrayFirst(q -> q.1 = L, fs).2)[1], range(8)),
                     ['A', 'B', 'C', 'D']), 'Array(Array(Tuple(UInt64, UInt8, UInt32, UInt32, Int16, Int16, UInt64)))'), 0., 0., toUInt8(0), toUInt8(0), toUInt8(0), toUInt8(0)
FROM (SELECT w.w AS w, w.flash AS flash, groupArray((r.frame, r.rots)) AS fs FROM weapon_spr w JOIN spr_rots r ON r.prefix = w.prefix GROUP BY w.w, w.flash)
UNION ALL
SELECT 0, 1, 4294967295, 0, 7, 0., 0., 0., 0., 0., true, false, 0., false, 0, 0, 1, 1,
       CAST([], 'Array(Tuple(UInt8, UInt32, UInt32, UInt64, UInt8, Float64))'),
       CAST(fr, 'Array(Array(Tuple(UInt64, UInt8, UInt32, UInt32, Int16, Int16, UInt64)))'), 0.,
       arrayMax(arrayMap(f -> arrayMax(arrayMap(q -> greatest(toFloat64(q.5), toFloat64(q.3) - q.5), f)), fr)) + 2, toUInt8(slot), toUInt8(0), toUInt8(0), toUInt8(0)
FROM (SELECT arrayMap(k -> arrayFirst(q -> q.1 = k, rs).2, [('PUFF', 'A'), ('PUFF', 'B'), ('PUFF', 'C'), ('PUFF', 'D'), ('BLUD', 'C'), ('BLUD', 'B'), ('BLUD', 'A'),
                                                                  ('TFOG', 'A'), ('TFOG', 'B'), ('TFOG', 'C'), ('TFOG', 'D'), ('TFOG', 'E'), ('TFOG', 'F'), ('TFOG', 'G'), ('TFOG', 'H'), ('TFOG', 'I'), ('TFOG', 'J')]) AS fr
      FROM (SELECT groupArray(((prefix, frame), rots)) AS rs FROM spr_rots WHERE prefix IN ('PUFF', 'BLUD', 'TFOG')))
ARRAY JOIN range(1, 13) AS slot
UNION ALL
SELECT s.map, 3, 0, 0, 0, s.x1, s.y1, s.x2, s.y2, s.len, true, false, s.xoff, s.scroll, s.flat_startmap, s.wall_startmap,
       toUInt16(s.n_sec + 1), toUInt16(s.r_sec + 1),
       CAST([(8, s.mi_w, s.mi_h, m.mbase, if(s.lpeg, 6, 5), if(s.lpeg, s.mi_h, 0) + s.yoff)], 'Array(Tuple(UInt8, UInt32, UInt32, UInt64, UInt8, Float64))'),
       CAST([], 'Array(Array(Tuple(UInt64, UInt8, UInt32, UInt32, Int16, Int16, UInt64)))'), 0., 0., toUInt8(0), toUInt8(0), toUInt8(0), toUInt8(0)
FROM sides s JOIN masked_tex m ON m.tid = s.t_mid
WHERE s.two_sided AND s.mi_w > 0
UNION ALL
SELECT 0, 1, 4294967295, 0, 7, 0., 0., 0., 0., 0., true, false, 0., false, 0, 0, 1, 1,
       CAST([], 'Array(Tuple(UInt8, UInt32, UInt32, UInt64, UInt8, Float64))'),
       CAST(fr, 'Array(Array(Tuple(UInt64, UInt8, UInt32, UInt32, Int16, Int16, UInt64)))'), 0.,
       arrayMax(arrayMap(f -> arrayMax(arrayMap(q -> greatest(toFloat64(q.5), toFloat64(q.3) - q.5), f)), fr)) + 2, toUInt8(0), toUInt8(slot), toUInt8(0), toUInt8(0)
FROM (SELECT arrayMap(k -> arrayFirst(q -> q.1 = k, rs).2, [('CLIP', 'A'), ('SHOT', 'A')]) AS fr
      FROM (SELECT groupArray(((prefix, frame), rots)) AS rs FROM spr_rots WHERE prefix IN ('CLIP', 'SHOT')))
ARRAY JOIN range(1, 65) AS slot
UNION ALL
-- missiles: 32 slots × 7 kinds; each row only draws when the slot holds a missile of its kind
SELECT 0, 1, 4294967295, 0, 7, 0., 0., 0., 0., 0., true, false, 0., false, 0, 0, 1, 1,
       CAST([], 'Array(Tuple(UInt8, UInt32, UInt32, UInt64, UInt8, Float64))'),
       CAST(fr, 'Array(Array(Tuple(UInt64, UInt8, UInt32, UInt32, Int16, Int16, UInt64)))'), 0.,
       arrayMax(arrayMap(f -> arrayMax(arrayMap(q -> greatest(toFloat64(q.5), toFloat64(q.3) - q.5), f)), fr)) + 2, toUInt8(0), toUInt8(0), toUInt8(slot), toUInt8(k)
FROM (SELECT k, arrayFilter(f -> notEmpty(f), arrayMap(n -> arrayFirst(q -> q.1 = n, rs).2, names)) AS fr
      FROM (SELECT groupArray(((prefix, frame), rots)) AS rs FROM spr_rots WHERE prefix IN ('BAL1', 'BAL2', 'BAL7', 'MISL', 'PLSS', 'PLSE', 'BFS1', 'BFE1', 'BEXP'))
      ARRAY JOIN [1, 2, 3, 4, 5, 6, 7] AS k,
                 [[('BAL1', 'A'), ('BAL1', 'B'), ('BAL1', 'C'), ('BAL1', 'D'), ('BAL1', 'E')],
                  [('BAL2', 'A'), ('BAL2', 'B'), ('BAL2', 'C'), ('BAL2', 'D'), ('BAL2', 'E')],
                  [('BAL7', 'A'), ('BAL7', 'B'), ('BAL7', 'C'), ('BAL7', 'D'), ('BAL7', 'E')],
                  [('MISL', 'A'), ('MISL', 'A'), ('MISL', 'B'), ('MISL', 'C'), ('MISL', 'D')],
                  [('PLSS', 'A'), ('PLSS', 'B'), ('PLSE', 'A'), ('PLSE', 'B'), ('PLSE', 'C'), ('PLSE', 'D'), ('PLSE', 'E')],
                  [('BFS1', 'A'), ('BFS1', 'B'), ('BFE1', 'A'), ('BFE1', 'B'), ('BFE1', 'C'), ('BFE1', 'D'), ('BFE1', 'E'), ('BFE1', 'F')],
                  [('BEXP', 'A'), ('BEXP', 'A'), ('BEXP', 'A'), ('BEXP', 'B'), ('BEXP', 'C'), ('BEXP', 'D'), ('BEXP', 'E')]] AS names)
ARRAY JOIN range(1, 33) AS slot;
