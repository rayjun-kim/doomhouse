-- 13: the status bar (STBAR) graphics. The WAD's status bar patches (background, numbers, arms, face, keys) are decoded with SQL
--     and loaded into a name → pixel array [(dx, dy, palette)] Dictionary. dx/dy already have the patch offsets (left/top) subtracted,
--     so the runtime only adds the placement position (same rule as Doom's V_DrawPatch).
--     There are few patches (about 130, the largest is STBAR at 13 KB) and this runs once at load, so the lump strings are carried as-is.
DROP DICTIONARY IF EXISTS dict_sbar;
DROP TABLE IF EXISTS sbar_patch;
CREATE TABLE sbar_patch (name String, w Int16, px Array(Tuple(Int16, Int16, UInt8))) ENGINE = MergeTree ORDER BY name;
INSERT INTO sbar_patch
WITH RECURSIVE walk AS (
    SELECT name, d, toUInt64(px) AS px, toUInt64(reinterpretAsUInt32(substring(d, 9 + px * 4, 4))) AS pos
    FROM (SELECT name, d, arrayJoin(range(toUInt32(reinterpretAsUInt16(substring(d, 1, 2))))) AS px
          FROM (SELECT name, argMax(data, idx) AS d FROM lumps
                WHERE match(name, '^(STBAR|STARMS|STTNUM[0-9]|STTPRCNT|STYSNUM[0-9]|STGNUM[0-9]|STKEYS[0-5]|STF(ST|OUCH|DEAD)[0-9]+)$')
                GROUP BY name))
    UNION ALL
    SELECT name, d, px, pos + reinterpretAsUInt8(substring(d, pos + 2, 1)) + 4 AS pos
    FROM walk WHERE pos < length(d) AND reinterpretAsUInt8(substring(d, pos + 1, 1)) != 255
)
SELECT name, any(reinterpretAsInt16(substring(d, 1, 2))) AS w,
       groupArray((toInt16(px) - reinterpretAsInt16(substring(d, 5, 2)),
                   toInt16(reinterpretAsUInt8(substring(d, pos + 1, 1)) + k) - reinterpretAsInt16(substring(d, 7, 2)),
                   reinterpretAsUInt8(substring(d, pos + 4 + k, 1)))) AS pix
FROM walk ARRAY JOIN range(toUInt64(reinterpretAsUInt8(substring(d, pos + 2, 1)))) AS k
WHERE pos < length(d) AND reinterpretAsUInt8(substring(d, pos + 1, 1)) != 255
GROUP BY name;

CREATE DICTIONARY dict_sbar (name String, w Int16, px Array(Tuple(Int16, Int16, UInt8))) PRIMARY KEY name
SOURCE(CLICKHOUSE(TABLE 'sbar_patch' DB 'doom')) LAYOUT(COMPLEX_KEY_HASHED()) LIFETIME(0);
