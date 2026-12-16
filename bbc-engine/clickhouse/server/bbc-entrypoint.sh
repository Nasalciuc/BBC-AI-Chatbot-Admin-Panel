#!/bin/bash
# Starts ClickHouse for bbc-engine. Before handing over to the image's entrypoint it writes the network users
# from their password variables, which Railway generates (${{secret(48)}}) and keeps.
#
# A user whose variable is missing or shorter than 24 characters is not created, and the log says so: no user
# reachable over the network ever has an empty or guessable password. Passwords are never printed; the file
# holds only their SHA-256.
#
# The user `default` exists only on localhost (users.d/bbc.xml): the migrations and the healthcheck use it.
#
# Railway reads stdout as info and stderr as error, so a line goes to stderr only when something is wrong.
set -euo pipefail

users_file=/etc/clickhouse-server/users.d/zz-bbc-network-users.xml

# user : password variable : settings profile : grants separated by |
specs=(
  "bbc_admin:CH_ADMIN_PASSWORD:default:GRANT ALL ON bbc.*|GRANT SELECT ON system.*"
  "bbc_engine:CH_ENGINE_PASSWORD:bbc_engine:GRANT INSERT, SELECT ON bbc.*"
  "bbc_reader:CH_READER_PASSWORD:bbc_reader:GRANT SELECT ON bbc.*"
)

# Inside the block stdout is the users file, so the "ready" lines go to the real stdout through fd 3.
exec 3>&1
{
  echo "<clickhouse>"
  echo "  <users>"
  for spec in "${specs[@]}"; do
    IFS=: read -r user var profile grants <<< "$spec"
    password="${!var:-}"
    if [ "${#password}" -lt 24 ]; then
      echo "bbc-clickhouse: user $user not created: $var is missing or shorter than 24 characters" >&2
      continue
    fi
    hash=$(printf '%s' "$password" | sha256sum | cut -d' ' -f1)
    echo "    <$user>"
    echo "      <password_sha256_hex>$hash</password_sha256_hex>"
    echo "      <networks><ip>::/0</ip></networks>"
    echo "      <profile>$profile</profile>"
    echo "      <quota>default</quota>"
    echo "      <grants>"
    IFS='|' read -ra list <<< "$grants"
    for grant in "${list[@]}"; do
      echo "        <query>$grant</query>"
    done
    echo "      </grants>"
    echo "    </$user>"
    echo "bbc-clickhouse: user $user ready (profile $profile)" >&3
  done
  echo "  </users>"
  echo "</clickhouse>"
} > "$users_file"

exec 3>&-
unset password hash
exec /entrypoint.sh "$@"
