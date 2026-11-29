-- 13: WAD pictures drawn by the screen programs: the status bar (STBAR, numbers, arms, face, keys), the intermission parts (WI*),
--     the title and ending pictures, the menu graphics (M_*) and the STCFN font. Decoded with SQL into a name → pixel array [(dx, dy, palette)] Dictionary.
--     dx/dy already have the patch offsets (left/top) subtracted, so the runtime only adds the placement position (same rule as Doom's V_DrawPatch).
--     The bytes go through a byte Dictionary like the sprites in 09: carrying 64 KB picture strings on every row blows up memory (lesson #8).
DROP DICTIONARY IF EXISTS dict_sbar;
DROP DICTIONARY IF EXISTS dict_uibytes;
DROP TABLE IF EXISTS ui_lumps;
CREATE TABLE ui_lumps ENGINE = MergeTree ORDER BY pid AS
SELECT toUInt64(row_number() OVER (ORDER BY name)) AS pid, name, d
FROM (SELECT name, argMax(data, idx) AS d FROM lumps
      WHERE match(name, '^(STBAR|STARMS|STTNUM[0-9]|STTPRCNT|STYSNUM[0-9]|STGNUM[0-9]|STKEYS[0-5]|STF(ST|OUCH|DEAD|GOD)[0-9]+|WI(MAP[0-2]|OSTK|OSTI|SCRT2|TIME|PAR|PCNT|NUM[0-9]|COLON|MINUS|F|ENTER|LV[0-3][0-8]|URH[01]|SPLAT)|INTERPIC|CREDIT|VICTORY2|PFUB[12]|ENDPIC|TITLEPIC|HELP1|STCFN[0-9]+|M_[A-Z0-9]+)$')
      GROUP BY name);
DROP TABLE IF EXISTS ui_bytes;
CREATE TABLE ui_bytes (key UInt64, b UInt8) ENGINE = MergeTree ORDER BY key;
INSERT INTO ui_bytes
SELECT pid * 1048576 + (i - 1) AS key, reinterpretAsUInt8(ch) AS b
FROM ui_lumps ARRAY JOIN splitByString('', d) AS ch, arrayEnumerate(splitByString('', d)) AS i;
CREATE DICTIONARY dict_uibytes (key UInt64, b UInt8) PRIMARY KEY key SOURCE(CLICKHOUSE(TABLE 'ui_bytes' DB 'doom')) LAYOUT(HASHED()) LIFETIME(0);
DROP FUNCTION IF EXISTS ub; CREATE FUNCTION ub AS (p, o) -> dictGetUInt8('doom.dict_uibytes', 'b', p * 1048576 + o);
DROP FUNCTION IF EXISTS ub16; CREATE FUNCTION ub16 AS (p, o) -> toUInt64(ub(p, o)) + toUInt64(ub(p, o + 1)) * 256;

DROP TABLE IF EXISTS sbar_patch;
CREATE TABLE sbar_patch (name String, w Int16, px Array(Tuple(Int16, Int16, UInt8)), h Int16) ENGINE = MergeTree ORDER BY name;
INSERT INTO sbar_patch
WITH RECURSIVE walk AS (
    SELECT pid, sz, toUInt64(px) AS px, ub16(pid, 8 + px * 4) + ub16(pid, 10 + px * 4) * 65536 AS pos
    FROM (SELECT pid, toUInt64(length(d)) AS sz, arrayJoin(range(toUInt32(ub16(pid, 0)))) AS px FROM ui_lumps)
    UNION ALL
    SELECT pid, sz, px, pos + ub(pid, pos + 1) + 4 AS pos
    FROM walk WHERE pos < sz AND ub(pid, pos) != 255
)
SELECT n.name, a.w, a.pix, a.h
FROM (SELECT pid, toInt16(any(ub16(pid, 0))) AS w, toInt16(any(ub16(pid, 2))) AS h,
             groupArray((toInt16(px) - toInt16(ub16(pid, 4)), toInt16(ub(pid, pos) + k) - toInt16(ub16(pid, 6)), ub(pid, pos + 3 + k))) AS pix
      FROM walk ARRAY JOIN range(toUInt64(ub(pid, pos + 1))) AS k
      WHERE pos < sz AND ub(pid, pos) != 255
      GROUP BY pid) a
JOIN (SELECT pid, name FROM ui_lumps) n ON n.pid = a.pid;
DROP FUNCTION IF EXISTS ub16; DROP FUNCTION IF EXISTS ub;
DROP DICTIONARY IF EXISTS dict_uibytes;
DROP TABLE IF EXISTS ui_bytes;
DROP TABLE IF EXISTS ui_lumps;

CREATE DICTIONARY dict_sbar (name String, w Int16, px Array(Tuple(Int16, Int16, UInt8)), h Int16) PRIMARY KEY name
SOURCE(CLICKHOUSE(TABLE 'sbar_patch' DB 'doom')) LAYOUT(COMPLEX_KEY_HASHED()) LIFETIME(0);
