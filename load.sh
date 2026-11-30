#!/bin/bash
# DoomHouse loader: freedoom1.wad (in the server's user_files) → the whole doom database (data, Dictionaries, programs, web page)
# usage: ./load.sh                 (default: clickhouse client, localhost)
#       CH="clickhouse client --host h --password p" ./load.sh
set -e
CH=${CH:-clickhouse client}
DIR=$(cd "$(dirname "$0")" && pwd)/sql
$CH --query "DROP DATABASE IF EXISTS doom SYNC"
$CH --query "CREATE DATABASE doom"
for f in 01_wad 02_map 03_graphics 04_dicts 05_level 06_hot 07_game 08_grid 09_sprites 10_programs 11_web 12_licenses 13_statusbar 14_anim_light 15_sim 99_cleanup; do
  s=$(date +%s%N)
  $CH --database doom --multiquery < "$DIR/$f.sql"
  printf "  %-12s %5d ms\n" "$f" $(( ($(date +%s%N) - s) / 1000000 ))
done
$CH --query "SELECT 'doom database ready: ' || toString(count()) || ' tables/Dictionaries' FROM system.tables WHERE database = 'doom'"
