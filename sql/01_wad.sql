-- 01: parse the WAD file inside ClickHouse itself (no external tools)
DROP TABLE IF EXISTS wad_raw;
CREATE TABLE wad_raw (raw String) ENGINE = MergeTree ORDER BY tuple();
INSERT INTO wad_raw SELECT raw FROM file('freedoom1.wad', 'RawBLOB', 'raw String');

-- lump directory: 16-byte entries = filepos(i32) size(i32) name(char[8])
DROP TABLE IF EXISTS lumps;
CREATE TABLE lumps (idx UInt32, name String, pos UInt32, size UInt32, data String)
ENGINE = MergeTree ORDER BY idx;
INSERT INTO lumps
WITH assumeNotNull((SELECT raw FROM wad_raw)) AS w,
     reinterpretAsInt32(substring(w, 5, 4)) AS n,
     reinterpretAsInt32(substring(w, 9, 4)) AS dir
SELECT number AS idx,
       replaceAll(substring(w, dir + number*16 + 9, 8), '\0', '') AS name,
       reinterpretAsUInt32(substring(w, dir + number*16 + 1, 4)) AS pos,
       reinterpretAsUInt32(substring(w, dir + number*16 + 5, 4)) AS size,
       substring(w, pos + 1, size) AS data
FROM numbers(100000) WHERE number < n;
