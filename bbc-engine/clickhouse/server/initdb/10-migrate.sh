#!/bin/bash
# The schema migrations. The image runs this at every start (CLICKHOUSE_ALWAYS_RUN_INITDB_SCRIPTS), while the
# server listens only on localhost.
#
# Each file in /bbc/schema/*.sql is applied once, in name order, into the database bbc, and recorded in
# bbc._migrations with its SHA-256. An applied file is never applied again; if its content changed since, the log
# warns (a change is a new numbered file, never an edit). If a file fails, the files after it are not applied and
# the start fails, so a half-migrated database never serves.
#
# The last line is one JSON object (bbc-clickhouse: {...}) that a deploy log can be checked against.
# Lines go to stdout (Railway: info), and to stderr (Railway: error) only when something is wrong.
set -uo pipefail

ch=(clickhouse-client --host 127.0.0.1 --port 9000 --user default)

"${ch[@]}" --query "CREATE DATABASE IF NOT EXISTS bbc" || exit 1
"${ch[@]}" --query "CREATE TABLE IF NOT EXISTS bbc._migrations
    (name String, sha256 FixedString(64), applied_at DateTime DEFAULT now())
    ENGINE = MergeTree ORDER BY name" || exit 1

applied=0
skipped=0
changed=""
failed=""
for file in /bbc/schema/*.sql; do
  name=$(basename "$file")
  sum=$(sha256sum "$file" | cut -d' ' -f1)
  previous=$("${ch[@]}" --query "SELECT sha256 FROM bbc._migrations WHERE name = '$name' LIMIT 1") || exit 1
  if [ -n "$previous" ]; then
    skipped=$((skipped + 1))
    if [ "$previous" != "$sum" ]; then
      changed="$changed $name"
      echo "bbc-migrate: WARNING $name changed after it was applied; write a new numbered file instead" >&2
    fi
    continue
  fi
  if "${ch[@]}" --database bbc --multiquery < "$file"; then
    "${ch[@]}" --query "INSERT INTO bbc._migrations (name, sha256) VALUES ('$name', '$sum')" || exit 1
    applied=$((applied + 1))
    echo "bbc-migrate: applied $name"
  else
    failed="$name"
    echo "bbc-migrate: ERROR $name failed; the files after it were not applied" >&2
    break
  fi
done

# The summary only reports: if it fails, the server still starts, and the line says so.
summary_failed=0
state=$("${ch[@]}" --format JSONEachRow --query "
  SELECT
    version() AS version,
    (SELECT groupArray(name) FROM (SELECT name FROM system.tables WHERE database = 'bbc' ORDER BY name)) AS tables,
    (SELECT groupArray(name) FROM (SELECT name FROM bbc._migrations ORDER BY name)) AS migrations,
    (SELECT any(engine_full) FROM system.tables WHERE database = 'bbc' AND name = 'events') AS events_engine,
    (SELECT position(any(create_table_query), 'PROJECTION by_visitor') > 0
       FROM system.tables WHERE database = 'bbc' AND name = 'events') AS events_projection") \
  || { state='{"error": "the summary query failed; see the lines above"}'; summary_failed=1; }

summary="bbc-clickhouse: {\"applied\": $applied, \"skipped\": $skipped, \"changed\": \"${changed# }\", \"failed\": \"$failed\", \"state\": $state}"
if [ -z "$failed" ] && [ "$summary_failed" = 0 ]; then
  echo "$summary"
else
  echo "$summary" >&2
fi

[ -z "$failed" ] || exit 1
