# DoomHouse — Doom that runs on nothing but ClickHouse (all of Freedoom: Phase 1)
ARG CH_VERSION=26.11

# 1) Fetch the Freedoom 0.13.0 WAD (BSD license)
FROM alpine:3.20 AS wad
RUN wget -q -O /tmp/f.zip https://github.com/freedoom/freedoom/releases/download/v0.13.0/freedoom-0.13.0.zip \
 && echo "3f9b264f3e3ce503b4fb7f6bdcb1f419d93c7b546f4df3e874dd878db9688f59  /tmp/f.zip" | sha256sum -c - \
 && unzip -q /tmp/f.zip -d /tmp/x && mkdir -p /wad \
 && cp /tmp/x/freedoom-0.13.0/freedoom1.wad /wad/ && cp /tmp/x/freedoom-0.13.0/COPYING.txt /wad/FREEDOOM-COPYING.txt

# 2) ClickHouse + loader SQL + config
FROM clickhouse/clickhouse-server:${CH_VERSION}
COPY --from=wad /wad/ /opt/doomhouse/user_files/
COPY sql/ /opt/doomhouse/sql/
COPY load.sh /opt/doomhouse/load.sh
COPY docker/config.d/ /etc/clickhouse-server/config.d/
COPY docker/users.d/ /etc/clickhouse-server/users.d/
COPY docker/initdb/ /docker-entrypoint-initdb.d/
RUN mkdir -p /backups && chown -R clickhouse:clickhouse /opt/doomhouse /backups && chmod +x /opt/doomhouse/load.sh /docker-entrypoint-initdb.d/*.sh
EXPOSE 8123
