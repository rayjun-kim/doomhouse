-- 05: denormalised line/side tables for rendering (all maps). One line = one row to intersect with rays
DROP TABLE IF EXISTS sides_hot;
DROP TABLE IF EXISTS lines;
CREATE TABLE lines ENGINE = MergeTree ORDER BY (map, id) AS
WITH dictGet('doom.dict_texname', 'id', ('flat', 'F_SKY1')) AS sky
SELECT l.map AS map, l.id AS id,
       a.x AS x1, a.y AS y1, b.x AS x2, b.y AS y2,
       hypot(b.x - a.x, b.y - a.y) AS len,
       l.flags AS flags, l.back != 65535 AS two_sided, l.special AS special,
       multiIf(a.y = b.y, -1, a.x = b.x, 1, 0) AS contrast,
       -- front (right) sidedef + sector
       fs.xoff AS f_xoff, fs.yoff AS f_yoff,
       dictGet('doom.dict_texname', 'id', ('wall', fs.upper)) AS f_upper,
       dictGet('doom.dict_texname', 'id', ('wall', fs.lower)) AS f_lower,
       dictGet('doom.dict_texname', 'id', ('wall', fs.mid))   AS f_mid,
       fsec.floorh AS f_floor, fsec.ceilh AS f_ceil, fsec.light AS f_light,
       dictGet('doom.dict_texname', 'id', ('flat', fsec.floorpic)) AS f_floorpic,
       dictGet('doom.dict_texname', 'id', ('flat', fsec.ceilpic))  AS f_ceilpic,
       -- back side (defaults when there is none)
       bs.xoff AS b_xoff, bs.yoff AS b_yoff,
       dictGet('doom.dict_texname', 'id', ('wall', bs.upper)) AS b_upper,
       dictGet('doom.dict_texname', 'id', ('wall', bs.lower)) AS b_lower,
       dictGet('doom.dict_texname', 'id', ('wall', bs.mid))   AS b_mid,
       bsec.floorh AS b_floor, bsec.ceilh AS b_ceil, bsec.light AS b_light,
       dictGet('doom.dict_texname', 'id', ('flat', bsec.floorpic)) AS b_floorpic,
       dictGet('doom.dict_texname', 'id', ('flat', bsec.ceilpic))  AS b_ceilpic,
       sky AS sky_id,
       toUInt64(fs.sector) AS f_sec, toUInt64(if(l.back = 65535, 0, bs.sector)) AS b_sec
FROM linedefs l
JOIN vertexes a ON a.map = l.map AND a.id = l.v1
JOIN vertexes b ON b.map = l.map AND b.id = l.v2
JOIN sidedefs fs ON fs.map = l.map AND fs.id = l.front
JOIN sectors fsec ON fsec.map = l.map AND fsec.id = fs.sector
LEFT JOIN sidedefs bs ON bs.map = l.map AND bs.id = l.back
LEFT JOIN sectors bsec ON bsec.map = l.map AND bsec.id = bs.sector
SETTINGS join_use_nulls = 0;

-- For the renderer: one row per line "side". Back sides are stored with the direction reversed,
-- so the renderer only ever needs one rule: "a side is visible when the viewpoint is on its right".
-- Sky texture per episode (SKY1–4). special 48 = wall scrolling to the left (texture scroll).
DROP TABLE IF EXISTS sides;
CREATE TABLE sides ENGINE = MergeTree ORDER BY (map, id) AS
SELECT lmap AS map, lid AS id, s.1 AS x1, s.2 AS y1, s.3 AS x2, s.4 AS y2, llen AS len, lflags AS flags, ltwo AS two_sided, lcon AS contrast,
       lspecial = 48 AND s.21 AS scroll,
       s.5 AS xoff, s.6 AS yoff,
       s.7 AS n_floor, s.8 AS n_ceil, s.9 AS n_light, s.10 AS n_floorpic, s.11 AS n_ceilpic,
       s.12 AS r_floor, s.13 AS r_ceil, s.19 AS n_sec, s.20 AS r_sec, bitAnd(flags, 8) != 0 AS upeg, bitAnd(flags, 16) != 0 AS lpeg,
       two_sided AND s.11 = lsky AND s.14 = lsky AS both_sky,
       s.11 = lsky AS n_sky,
       dictGet('doom.dict_texname', 'id', ('wall', 'SKY' || toString(intDiv(lmap - 1, 9) + 1))) AS skytex,
       -- the 3 wall textures: (id, w, h, base)
       s.15 AS t_upper, s.16 AS t_lower, s.17 AS t_mid,
       dictGetUInt32('doom.dict_tex', 'w', t_upper) AS up_w, dictGetUInt32('doom.dict_tex', 'h', t_upper) AS up_h, dictGetUInt64('doom.dict_tex', 'base', t_upper) AS up_b,
       dictGetUInt32('doom.dict_tex', 'w', t_lower) AS lo_w, dictGetUInt32('doom.dict_tex', 'h', t_lower) AS lo_h, dictGetUInt64('doom.dict_tex', 'base', t_lower) AS lo_b,
       dictGetUInt32('doom.dict_tex', 'w', t_mid)   AS mi_w, dictGetUInt32('doom.dict_tex', 'h', t_mid)   AS mi_h, dictGetUInt64('doom.dict_tex', 'base', t_mid)   AS mi_b,
       dictGetUInt64('doom.dict_tex', 'base', s.10) AS fl_b, dictGetUInt64('doom.dict_tex', 'base', s.11) AS ce_b,
       dictGetUInt32('doom.dict_tex', 'w', skytex) AS sky_w, dictGetUInt32('doom.dict_tex', 'h', skytex) AS sky_h, dictGetUInt64('doom.dict_tex', 'base', skytex) AS sky_b,
       -- Doom's starting colormap for lighting (walls include the direction contrast, floors/ceilings don't)
       (15 - least(15, greatest(0, intDiv(s.9, 16) + contrast))) * 4 AS wall_startmap,
       (15 - least(15, greatest(0, intDiv(s.9, 16)))) * 4 AS flat_startmap
FROM (SELECT map AS lmap, id AS lid, len AS llen, flags AS lflags, two_sided AS ltwo, contrast AS lcon, sky_id AS lsky, special AS lspecial, s FROM lines
ARRAY JOIN arrayFilter(x -> x.18, [
    (x1, y1, x2, y2, f_xoff, f_yoff, f_floor, f_ceil, f_light, f_floorpic, f_ceilpic, b_floor, b_ceil, b_ceilpic, f_upper, f_lower, f_mid, true, f_sec, b_sec, true),
    (x2, y2, x1, y1, b_xoff, b_yoff, b_floor, b_ceil, b_light, b_floorpic, b_ceilpic, f_floor, f_ceil, f_ceilpic, b_upper, b_lower, b_mid, two_sided, b_sec, f_sec, false)
]) AS s);
