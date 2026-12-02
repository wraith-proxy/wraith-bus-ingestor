#!/usr/bin/env bash
#
# Set bus_positions' dedup key to (timestamp, bus_id, operator) (#106). Bus ids repeat
# across operators, so the old key (bus_id, timestamp) lets one operator's row overwrite
# another's that shares a server timestamp. Idempotent: safe to rerun at any time.
#
#   ops/dedup_key.sh                     # align the key on bus_positions, read it back
#   ops/dedup_key.sh --check             # preflight only: reads everything, changes nothing
#   ops/dedup_key.sh --table NAME        # another table (the test uses a throwaway one)
#
# The new key is a superset of the old, so a replay of identical rows (ops/incident.py) still
# lands on existing keys and is a no-op. Rows already in the table are not rewritten. Stages:
#   1. table                  reachable, exists, WAL, has the key columns
#   2. dedup key              ALTER TABLE ... DEDUP ENABLE UPSERT KEYS(...) when it differs
#   3. read back              polls table_columns() until the WAL applies it (WAIT_SECONDS, 60)
#
# QuestDB: $QUESTDB_HTTP_URL, else the loopback host port from QUESTDB_HTTP_PORT, that ONE
# variable read from the repo's .env (nothing else from .env is read or printed).
# Everything goes to the terminal AND one log:
#   ops/logs/dedup-key-<UTC stamp>/dedup.log     (LOG_ROOT overrides ops/logs)
# Exit status is the verdict: 0 only when every stage passed.
#
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$REPO/.env}"
WAIT_SECONDS="${WAIT_SECONDS:-60}"
KEYS=(timestamp bus_id operator)
TABLE=bus_positions

CHECK=0
while (($#)); do
  case "$1" in
    --check) CHECK=1 ;;
    --table) TABLE="${2:-}"; shift ;;
    *) echo "usage: $0 [--check] [--table NAME]"; exit 2 ;;
  esac
  shift
done
[[ "$TABLE" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || { echo "bad table name: '$TABLE'"; exit 2; }

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
LOGDIR="${LOG_ROOT:-$REPO/ops/logs}/dedup-key-$STAMP"
LOG="$LOGDIR/dedup.log"
mkdir -p "$LOGDIR"
exec > >(tee -a "$LOG") 2>&1          # from here on, stdout AND stderr go to both
PROBLEMS=()

ts()    { date -u +%H:%M:%S; }
major() { echo; echo "================================================================="; echo "[$(ts)] ### $*"; echo "================================================================="; }
minor() { echo "[$(ts)]   -> $*"; }
good()  { echo "[$(ts)]   OK   $*"; }
warn()  { echo "[$(ts)]   WARN $*"; }
bad()   { echo "[$(ts)]   FAIL $*"; PROBLEMS+=("$*"); }
verdict() {
  major "Verdict"
  if ((${#PROBLEMS[@]})); then
    for p in "${PROBLEMS[@]}"; do echo "  - $p"; done
    echo "FAILED ($((${#PROBLEMS[@]})) problem(s)). Log: $LOG"; exit 1
  fi
  echo "PASSED. Log: $LOG"; exit 0
}
die() { bad "$*"; verdict; }

URL="${QUESTDB_HTTP_URL:-}"
if [[ -z "$URL" ]]; then
  port="${QUESTDB_HTTP_PORT:-}"
  [[ -z "$port" && -f "$ENV_FILE" ]] && port="$(sed -n 's/^QUESTDB_HTTP_PORT=//p' "$ENV_FILE" | tail -n 1 | tr -d "\"'")"
  [[ -n "$port" ]] || die "QUESTDB_HTTP_URL and QUESTDB_HTTP_PORT not set, and no port in $ENV_FILE"
  URL="http://127.0.0.1:$port"
fi
URL="${URL%/}"

# One query as CSV rows (/exp ends lines CRLF), header dropped, quotes stripped; non-zero on
# an HTTP or SQL error.
csv() { curl -sf --max-time 30 -G "$URL/exp" --data-urlencode "query=$1" | tail -n +2 | tr -d '"\r'; }
# DDL through /exec, which reports SQL errors in its body (/exp would not run it).
ddl() {
  local out; out="$(curl -s --max-time 30 -G "$URL/exec" --data-urlencode "query=$1")" || return 1
  [[ "$out" != *'"error"'* ]] || { echo "$out"; return 1; }
}
# The current upsert key columns, sorted, comma-joined: one comparable spelling.
current_keys() { csv "SELECT \"column\" FROM table_columns('$TABLE') WHERE upsertKey" | sort | paste -sd,; }
WANT="$(printf '%s\n' "${KEYS[@]}" | sort | paste -sd,)"

major "Dedup key ($([[ $CHECK -eq 1 ]] && echo 'preflight, changes nothing' || echo 'apply'))"
minor "QuestDB $URL, table $TABLE, want ($WANT)"

# ---- 1. table ---------------------------------------------------------------
major "1. Table"
wal="$(csv "SELECT walEnabled FROM tables() WHERE table_name = '$TABLE'")" \
  || die "QuestDB unreachable at $URL"
[[ -n "$wal" ]] || die "table $TABLE does not exist"
[[ "$wal" == "true" ]] || die "table $TABLE is not WAL; dedup needs WAL"
good "$TABLE exists, WAL"
cols="$(csv "SELECT \"column\" FROM table_columns('$TABLE')")" || die "cannot read $TABLE's columns"
for k in "${KEYS[@]}"; do
  grep -qx "$k" <<< "$cols" && good "column $k present" || bad "column $k missing"
done
((${#PROBLEMS[@]})) && verdict

# ---- 2. dedup key -----------------------------------------------------------
major "2. Dedup key"
was="$(current_keys)" || die "cannot read $TABLE's upsert keys"
if [[ "$was" == "$WANT" ]]; then
  good "already ($was), nothing to do"; verdict
fi
if [[ $CHECK -eq 1 ]]; then
  warn "key is ($was), a real run sets ($WANT)"; verdict
fi
sql="ALTER TABLE $TABLE DEDUP ENABLE UPSERT KEYS($(IFS=,; echo "${KEYS[*]}"))"
minor "$sql"
err="$(ddl "$sql")" || die "ALTER failed: $err"
good "ALTER accepted (was ($was))"

# ---- 3. read back -----------------------------------------------------------
major "3. Read back"
# The ALTER goes through the WAL: QuestDB answers before the apply job has run it.
deadline=$(( $(date +%s) + WAIT_SECONDS ))
until [[ "$(current_keys)" == "$WANT" ]]; do
  (( $(date +%s) < deadline )) || die "key still ($(current_keys)) after ${WAIT_SECONDS}s, want ($WANT)"
  minor "waiting for the WAL to apply the ALTER"; sleep 2
done
good "key is ($WANT)"

verdict
