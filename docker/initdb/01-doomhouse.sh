#!/bin/bash
# Runs once on the container's first start (empty data directory): WAD → doom database
set -e
echo "[DoomHouse] Loading freedoom1.wad with SQL…"
CH="clickhouse client" /opt/doomhouse/load.sh
echo "[DoomHouse] Done. Open http://localhost:9090 in a browser."
