-- 03: palette, COLORMAP, patch decoding, composite textures, flats → one texel atlas
DROP DICTIONARY IF EXISTS dict_shade;
DROP DICTIONARY IF EXISTS dict_texel; DROP DICTIONARY IF EXISTS dict_tex; DROP DICTIONARY IF EXISTS dict_cmap; DROP DICTIONARY IF EXISTS dict_pal; DROP DICTIONARY IF EXISTS dict_texname; DROP DICTIONARY IF EXISTS dict_pbytes;
DROP FUNCTION IF EXISTS u8; CREATE FUNCTION u8 AS (s, o) -> reinterpretAsUInt8(substring(s, o + 1, 1));

DROP TABLE IF EXISTS palette;
CREATE TABLE palette ENGINE = MergeTree ORDER BY tuple() AS
WITH assumeNotNull((SELECT data FROM lumps WHERE name = 'PLAYPAL')) AS d
SELECT toUInt64(number) AS idx, u8(d, number*3) AS r, u8(d, number*3+1) AS g, u8(d, number*3+2) AS b
FROM numbers(256);

DROP TABLE IF EXISTS colormap;
CREATE TABLE colormap ENGINE = MergeTree ORDER BY tuple() AS
WITH assumeNotNull((SELECT data FROM lumps WHERE name = 'COLORMAP')) AS d
SELECT toUInt64(number) AS key, u8(d, number) AS c   -- key = map*256 + original colour
FROM numbers(34*256);

DROP TABLE IF EXISTS pnames;
CREATE TABLE pnames ENGINE = MergeTree ORDER BY tuple() AS
WITH assumeNotNull((SELECT data FROM lumps WHERE name = 'PNAMES')) AS d
SELECT toUInt32(number) AS pnum, name8(d, 4 + number*8) AS name
FROM numbers(100000) WHERE number < i32(d, 0);

-- TEXTURE1/2: texture definitions and patch placement
DROP TABLE IF EXISTS texdefs;
CREATE TABLE texdefs ENGINE = MergeTree ORDER BY tuple() AS
WITH t AS (
    SELECT name AS lump, data AS d, arrayJoin(range(toUInt32(i32(data, 0)))) AS i, toUInt32(i32(data, 4 + i*4)) AS off
    FROM lumps WHERE name IN ('TEXTURE1', 'TEXTURE2'))
SELECT name8(d, off) AS name, i16(d, off + 12) AS w, i16(d, off + 14) AS h,
       arrayMap(j -> (i16(d, off + 22 + j*10), i16(d, off + 24 + j*10), u16(d, off + 26 + j*10)),
                range(toUInt32(i16(d, off + 20)))) AS patches,
       lump, i
FROM t;

-- The patch lumps we need (for duplicate names the later lump wins = Doom's behaviour)
DROP TABLE IF EXISTS patch_lumps;
CREATE TABLE patch_lumps ENGINE = MergeTree ORDER BY tuple() AS
SELECT p.pnum, p.name, l.data
FROM pnames p
INNER JOIN (SELECT name, argMax(data, idx) AS data FROM lumps WHERE size > 8 GROUP BY name) l ON l.name = p.name;

-- Patch bytes as "memory": split the string into bytes, expand to (pnum<<16 | offset) → byte, and load into a FLAT Dictionary
-- (lesson: carrying lump strings on every row gets them copied by ARRAY JOIN/lambdas and blows up memory → random access through a byte-level Dictionary)
DROP DICTIONARY IF EXISTS dict_pbytes;
DROP TABLE IF EXISTS patch_bytes;
CREATE TABLE patch_bytes (key UInt64, b UInt8) ENGINE = MergeTree ORDER BY tuple();
INSERT INTO patch_bytes
SELECT toUInt64(pnum) * 65536 + (i - 1) AS key, reinterpretAsUInt8(ch) AS b
FROM patch_lumps
ARRAY JOIN splitByString('', data) AS ch, arrayEnumerate(splitByString('', data)) AS i;

CREATE DICTIONARY dict_pbytes (key UInt64, b UInt8)
PRIMARY KEY key SOURCE(CLICKHOUSE(TABLE 'patch_bytes' DB 'doom'))
LAYOUT(FLAT(INITIAL_ARRAY_SIZE 1048576 MAX_ARRAY_SIZE 134217728)) LIFETIME(0);

DROP FUNCTION IF EXISTS pb;  CREATE FUNCTION pb AS (p, o) -> dictGetUInt8('doom.dict_pbytes', 'b', toUInt64(p) * 65536 + o);
DROP FUNCTION IF EXISTS pb16; CREATE FUNCTION pb16 AS (p, o) -> toUInt64(pb(p, o)) + toUInt64(pb(p, o + 1)) * 256;
DROP FUNCTION IF EXISTS pb32; CREATE FUNCTION pb32 AS (p, o) -> pb16(p, o) + pb16(p, o + 2) * 65536;

-- Patch decoding: follow each column's post chain with a recursive CTE (only integers are carried, no strings)
DROP TABLE IF EXISTS patch_pixels;
CREATE TABLE patch_pixels ENGINE = MergeTree ORDER BY tuple() AS
WITH RECURSIVE walk AS (
    SELECT pnum, sz, toUInt64(px) AS px, pb32(pnum, 8 + px*4) AS pos
    FROM (SELECT pnum, toUInt64(length(data)) AS sz, arrayJoin(range(toUInt32(pb16(pnum, 0)))) AS px FROM patch_lumps)
    UNION ALL
    SELECT pnum, sz, px, toUInt64(pos + pb(pnum, pos + 1) + 4) AS pos
    FROM walk WHERE pos < sz AND pb(pnum, pos) != 255
)
SELECT pnum, px, toUInt64(pb(pnum, pos)) + k AS py, pb(pnum, pos + 3 + k) AS c
FROM walk ARRAY JOIN range(toUInt64(pb(pnum, pos + 1))) AS k
WHERE pos < sz AND pb(pnum, pos) != 255;

-- Texture metadata: wall textures get ids 1..N, flats 10000+
DROP TABLE IF EXISTS tex_meta;
CREATE TABLE tex_meta (id UInt64, kind String, name String, w UInt32, h UInt32, base UInt64) ENGINE = MergeTree ORDER BY tuple();
INSERT INTO tex_meta
WITH all AS (
    SELECT id, kind, name, w, h FROM (
        SELECT toUInt64(row_number() OVER (ORDER BY lump, i)) AS id, 'wall' AS kind, name, toUInt32(w) AS w, toUInt32(h) AS h
        FROM texdefs
        UNION ALL
        SELECT toUInt64(10000 + row_number() OVER (ORDER BY idx)), 'flat', name, 64, 64
        FROM lumps
        WHERE idx > (SELECT idx FROM lumps WHERE name = 'F_START') AND idx < (SELECT idx FROM lumps WHERE name = 'F_END') AND size = 4096))
SELECT id, kind, name, w, h, toUInt64(sum(w*h) OVER (ORDER BY id ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) - w*h) AS base
FROM all;

-- Texel atlas: key = base + x*h + y (column-major, like Doom)
DROP TABLE IF EXISTS atlas;
CREATE TABLE atlas (key UInt64, c UInt8) ENGINE = MergeTree ORDER BY tuple();
INSERT INTO atlas
SELECT m.base + toUInt64(tx) * m.h + ty AS key, argMax(pp.c, j) AS c
FROM (SELECT name, w, h, arrayJoin(arrayEnumerate(patches)) AS j, patches[j] AS p FROM texdefs) td
INNER JOIN tex_meta m ON m.name = td.name AND m.kind = 'wall'
INNER JOIN patch_pixels pp ON pp.pnum = td.p.3
WHERE toInt32(td.p.1) + pp.px >= 0 AND toInt32(td.p.1) + pp.px < td.w
  AND toInt32(td.p.2) + pp.py >= 0 AND toInt32(td.p.2) + pp.py < td.h
GROUP BY key, (toInt32(td.p.1) + pp.px) AS tx, (toInt32(td.p.2) + pp.py) AS ty;

INSERT INTO atlas
SELECT m.base + ((i - 1) % 64) * 64 + intDiv(i - 1, 64) AS key, reinterpretAsUInt8(ch) AS c
FROM tex_meta m INNER JOIN lumps l ON l.name = m.name AND l.size = 4096
ARRAY JOIN splitByString('', l.data) AS ch, arrayEnumerate(splitByString('', l.data)) AS i
WHERE m.kind = 'flat';
