-- 04: Dictionaries the renderer hits for every pixel (FLAT layout = direct array indexing by integer key)
DROP DICTIONARY IF EXISTS dict_texel;
CREATE DICTIONARY dict_texel (key UInt64, c UInt8 DEFAULT 0)
PRIMARY KEY key SOURCE(CLICKHOUSE(TABLE 'atlas' DB 'doom'))
LAYOUT(FLAT(INITIAL_ARRAY_SIZE 16777216 MAX_ARRAY_SIZE 67108864)) LIFETIME(0);

DROP DICTIONARY IF EXISTS dict_tex;
CREATE DICTIONARY dict_tex (id UInt64, w UInt32, h UInt32, base UInt64)
PRIMARY KEY id SOURCE(CLICKHOUSE(TABLE 'tex_meta' DB 'doom'))
LAYOUT(FLAT()) LIFETIME(0);

DROP DICTIONARY IF EXISTS dict_cmap;
CREATE DICTIONARY dict_cmap (key UInt64, c UInt8)
PRIMARY KEY key SOURCE(CLICKHOUSE(TABLE 'colormap' DB 'doom'))
LAYOUT(FLAT()) LIFETIME(0);

DROP DICTIONARY IF EXISTS dict_pal;
CREATE DICTIONARY dict_pal (idx UInt64, r UInt8, g UInt8, b UInt8)
PRIMARY KEY idx SOURCE(CLICKHOUSE(TABLE 'palette' DB 'doom'))
LAYOUT(FLAT()) LIFETIME(0);

-- name → texture id (only used at load time)
DROP DICTIONARY IF EXISTS dict_texname;
CREATE DICTIONARY dict_texname (kind String, name String, id UInt64 DEFAULT 0)
PRIMARY KEY kind, name SOURCE(CLICKHOUSE(TABLE 'tex_meta' DB 'doom'))
LAYOUT(COMPLEX_KEY_HASHED()) LIFETIME(0);

-- Texel lookup: texture id, u (horizontal), v (vertical) → palette index. Wraps in both directions, like Doom
DROP FUNCTION IF EXISTS texel;
CREATE FUNCTION texel AS (id, u, v) -> dictGetUInt8('doom.dict_texel', 'c',
    dictGetUInt64('doom.dict_tex', 'base', id)
    + toUInt64(moduloOrZero(toInt64(floor(u)) % dictGetUInt32('doom.dict_tex', 'w', id) + dictGetUInt32('doom.dict_tex', 'w', id), dictGetUInt32('doom.dict_tex', 'w', id))) * dictGetUInt32('doom.dict_tex', 'h', id)
    + toUInt64(moduloOrZero(toInt64(floor(v)) % dictGetUInt32('doom.dict_tex', 'h', id) + dictGetUInt32('doom.dict_tex', 'h', id), dictGetUInt32('doom.dict_tex', 'h', id))));

-- "Shading table" combining COLORMAP and PLAYPAL: (light level*256 + palette index) → 4-byte RGBA string
DROP DICTIONARY IF EXISTS dict_shade;
DROP TABLE IF EXISTS shade;
CREATE TABLE shade (key UInt64, rgba String) ENGINE = MergeTree ORDER BY key;
INSERT INTO shade
SELECT key, char(dictGet('doom.dict_pal', 'r', c), dictGet('doom.dict_pal', 'g', c), dictGet('doom.dict_pal', 'b', c), 255)
FROM colormap;
CREATE DICTIONARY dict_shade (key UInt64, rgba String)
PRIMARY KEY key SOURCE(CLICKHOUSE(TABLE 'shade' DB 'doom'))
LAYOUT(FLAT()) LIFETIME(0);

-- Freedoom's own strings (pickup and door messages, level names, episode endings) from the DEHACKED lump's [STRINGS] section (BEX format):
--   KEY = value, a trailing backslash continues the value on the next line, and \n is a newline
DROP DICTIONARY IF EXISTS dict_dstr;
DROP TABLE IF EXISTS dstrings;
CREATE TABLE dstrings ENGINE = MergeTree ORDER BY key AS
WITH replaceRegexpAll(assumeNotNull((SELECT data FROM lumps WHERE name = 'DEHACKED')), '\\\\\r?\n[ \t]*', '') AS d,
     substring(d, position(d, '\n[STRINGS]') + 10) AS rest,   -- the header line (the word also appears in a comment above it)
     substring(rest, 1, if(position(rest, '\n[') > 0, position(rest, '\n['), length(rest))) AS sec
SELECT m[1] AS key, replaceAll(trimRight(m[2]), '\\n', '\n') AS text
FROM (SELECT extractAllGroups(line, '^([A-Z0-9_]+)\\s*=\\s*(.*)$')[1] AS m FROM (SELECT arrayJoin(splitByChar('\n', replaceAll(sec, '\r', ''))) AS line))
WHERE length(m) = 2;
CREATE DICTIONARY dict_dstr (key String, text String DEFAULT '') PRIMARY KEY key
SOURCE(CLICKHOUSE(TABLE 'dstrings' DB 'doom')) LAYOUT(COMPLEX_KEY_HASHED()) LIFETIME(0);
