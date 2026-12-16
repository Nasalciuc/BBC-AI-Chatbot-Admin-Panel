# ClickHouse for bbc-engine: the official image with our settings, users and schema baked in.
# Railway builds it with root directory bbc-engine/clickhouse (this folder), so server/ and schema/ are both in the context.
# The version is pinned to the one the prototypes measured (chDB 4.5.1 = ClickHouse 26.11): the events table
# uses settings an older server does not know, and it would refuse the CREATE.
FROM clickhouse/clickhouse-server:26.11

COPY server/config.d/bbc.xml /etc/clickhouse-server/config.d/bbc.xml
COPY server/users.d/bbc.xml /etc/clickhouse-server/users.d/bbc.xml
COPY server/initdb/ /docker-entrypoint-initdb.d/
COPY schema/ /bbc/schema/
COPY server/bbc-entrypoint.sh /bbc-entrypoint.sh
RUN chmod +x /bbc-entrypoint.sh /docker-entrypoint-initdb.d/*.sh

# Users come only from our files and bbc-entrypoint.sh; the image must not create or open one of its own.
# The init scripts (the migrations) run on every start, not only on an empty volume.
ENV CLICKHOUSE_SKIP_USER_SETUP=1 \
    CLICKHOUSE_ALWAYS_RUN_INITDB_SCRIPTS=1

ENTRYPOINT ["/bbc-entrypoint.sh"]
