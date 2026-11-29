#!/usr/bin/env bash
#
# Set up the streaming side channel (ADR-0012) on a running Redpanda: cluster settings,
# topics, then the value schema through the register gate. Idempotent: safe to rerun at any
# time.
#
#   ops/stream_setup.sh            # wait for the broker, align settings and topics, run the gate
#   ops/stream_setup.sh --check    # preflight only: reads everything, changes nothing
#
# No root needed: rpk runs inside the broker container (`docker exec`, docker group), and
# the gate talks to the registry's loopback host port. Stages:
#   1. container healthy       (waits up to WAIT_SECONDS, default 120)
#   2. cluster config          `rpk cluster config set` where it differs, then read back
#   3. topics                  create if missing, else `rpk topic alter-config` to the values below
#   4. topic configs           read back and compared, key by key
#   5. register gate           ops/schema_gate.py: drift check, BACKWARD, compatibility, register
#   6. registry                subjects listed, the subject's compatibility printed
#
# Container name: $REDPANDA_CONTAINER, else that ONE variable read from the repo's .env
# (nothing else from .env is read or printed). Registry: $SCHEMA_REGISTRY_URL, else the
# loopback host port. Everything goes to the terminal AND one log:
#   ops/logs/stream-setup-<UTC stamp>/setup.log     (LOG_ROOT overrides ops/logs)
# Exit status is the verdict: 0 only when every stage passed.
#
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$REPO/.env}"
REGISTRY="${SCHEMA_REGISTRY_URL:-http://127.0.0.1:18081}"
SUBJECT="bus-positions-value"
WAIT_SECONDS="${WAIT_SECONDS:-120}"
# The repo venv when there is one (dev box), else the system python3 (requests + pyyaml).
PY="$REPO/.venv/bin/python"; [[ -x "$PY" ]] || PY=python3

# Cluster property -> its value as `rpk cluster config set` takes it (arrays as JSON). None
# of these needs a restart; each is set only when the broker's value differs.
#   enable_consumer_group_metrics: adds consumer_lag to the default [group, partition], so
#     the broker itself exports redpanda_kafka_consumer_group_lag_max/_sum on /public_metrics
#     (research #86). Lag measured by the broker still shows when the consumer is down.
#   consumer_group_lag_collection_interval_sec: how often the broker recomputes lag; matches
#     the 60 s scrape interval in ops/prometheus/prometheus.yml (the docs say to keep them
#     equal). 60 is the default, pinned here so the two cannot drift apart silently.
#   auto_create_topics_enabled: --mode=dev-container turns it on. Off, as in production
#     Kafka: topics are declared here, and a typo'd topic name is an error, never a new topic.
declare -A CLUSTER=(
  [enable_consumer_group_metrics]='["group","partition","consumer_lag"]'
  [consumer_group_lag_collection_interval_sec]='60'
  [auto_create_topics_enabled]='false'
)

# Topic -> its configs, `key=value` separated by spaces. One partition each: one producer,
# one consumer, and ordering per bus without thinking about keys. The live topic is capped at
# 1 GiB (retention.bytes is per partition) with 64 MiB segments, so the cap overshoots by at
# most about a segment; dead letters are kept 30 days for a later redrive.
declare -A TOPICS=(
  [bus-positions]="cleanup.policy=delete retention.bytes=1073741824 segment.bytes=67108864"
  [bus-positions-dlq]="cleanup.policy=delete retention.bytes=268435456 segment.bytes=16777216 retention.ms=2592000000"
)

CHECK=0
for arg in "$@"; do
  case "$arg" in
    --check) CHECK=1 ;;
    *) echo "usage: $0 [--check]"; exit 2 ;;
  esac
done

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
LOGDIR="${LOG_ROOT:-$REPO/ops/logs}/stream-setup-$STAMP"
LOG="$LOGDIR/setup.log"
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

# The container name, never any other .env value.
C="${REDPANDA_CONTAINER:-}"
if [[ -z "$C" && -f "$ENV_FILE" ]]; then
  C="$(sed -n 's/^REDPANDA_CONTAINER=//p' "$ENV_FILE" | tail -n 1 | tr -d "\"'")"
fi
[[ -n "$C" ]] || die "REDPANDA_CONTAINER not set and not found in $ENV_FILE"
rpk() { docker exec "$C" rpk "$@"; }
# `rpk topic describe -s` exits 0 for a missing topic; the config read (-c) is the one that fails.
topic_exists() { rpk topic describe "$1" -c >/dev/null 2>&1; }
# One comparable spelling for a cluster value: `rpk cluster config get` prints an array as
# YAML lines (`- group`), `set` takes it as JSON; both become `group,partition,...`.
flat() { sed 's/^- //' | paste -sd, | tr -d '[]" '; }
cluster_value() { rpk cluster config get "$1" 2>/dev/null | flat; }

major "Stream setup ($([[ $CHECK -eq 1 ]] && echo 'preflight, changes nothing' || echo 'apply'))"
minor "container $C, registry $REGISTRY, subject $SUBJECT"

# ---- 1. container healthy ---------------------------------------------------
major "1. Broker container healthy"
[[ "$(docker inspect -f '{{.State.Running}}' "$C" 2>/dev/null)" == "true" ]] \
  || die "container $C is not running (start it: docker compose up -d redpanda)"
deadline=$(( $(date +%s) + WAIT_SECONDS ))
until timeout 10 docker exec "$C" rpk cluster health --exit-when-healthy >/dev/null 2>&1; do
  (( $(date +%s) < deadline )) || die "container $C not healthy after ${WAIT_SECONDS}s"
  minor "waiting for $C to report healthy"; sleep 3
done
good "$C healthy"

# ---- 2. cluster config ------------------------------------------------------
major "2. Cluster config"
for k in "${!CLUSTER[@]}"; do
  want="$(flat <<< "${CLUSTER[$k]}")"
  got="$(cluster_value "$k")"
  if [[ "$got" == "$want" ]]; then good "$k=$got"; continue; fi
  if [[ $CHECK -eq 1 ]]; then warn "$k=$got, a real run sets $want"; continue; fi
  rpk cluster config set "$k" "${CLUSTER[$k]}" >/dev/null || { bad "$k: set to $want failed"; continue; }
  was="$got"; got="$(cluster_value "$k")"     # read back: the broker's word, not rpk's exit code
  [[ "$got" == "$want" ]] && good "$k=$got (was $was)" || bad "$k=$got after set, want $want"
done

# ---- 3. topics --------------------------------------------------------------
major "3. Topics"
for t in "${!TOPICS[@]}"; do
  read -ra kv <<< "${TOPICS[$t]}"
  if topic_exists "$t"; then
    if [[ $CHECK -eq 1 ]]; then good "$t exists"; continue; fi
    sets=(); for p in "${kv[@]}"; do sets+=(--set "$p"); done
    rpk topic alter-config "$t" "${sets[@]}" >/dev/null && good "$t exists, configs aligned" \
      || bad "$t: alter-config failed"
  elif [[ $CHECK -eq 1 ]]; then
    warn "$t missing (a real run creates it)"
  else
    cs=(); for p in "${kv[@]}"; do cs+=(-c "$p"); done
    rpk topic create "$t" -p 1 "${cs[@]}" >/dev/null && good "$t created" || bad "$t: create failed"
  fi
done

# ---- 4. read back -----------------------------------------------------------
major "4. Topic configs read back"
for t in "${!TOPICS[@]}"; do
  configs="$(rpk topic describe "$t" -c 2>/dev/null)" || { [[ $CHECK -eq 1 ]] && warn "$t: nothing to read" || bad "$t: describe failed"; continue; }
  parts="$(rpk topic describe "$t" -s 2>/dev/null | awk '$1 == "PARTITIONS" {print $2}')"
  [[ "$parts" == "1" ]] && good "$t partitions=1" || bad "$t partitions=$parts, want 1"
  read -ra kv <<< "${TOPICS[$t]}"
  for p in "${kv[@]}"; do
    key="${p%%=*}"; want="${p#*=}"
    got="$(awk -v k="$key" '$1 == k {print $2}' <<< "$configs")"
    if [[ "$got" == "$want" ]]; then good "$t $key=$got"
    elif [[ $CHECK -eq 1 ]]; then warn "$t $key=$got, a real run sets $want"
    else bad "$t $key=$got, want $want"; fi
  done
done

# ---- 5. register gate -------------------------------------------------------
major "5. Register gate ($SUBJECT)"
if [[ $CHECK -eq 1 ]]; then
  # The gate sets BACKWARD on the subject even with --check-only, so the preflight stops at
  # the drift check and leaves the registry untouched.
  "$PY" "$REPO/contracts/avsc.py" check && good "schema in sync with its contract" \
    || bad "schema drifted from contract, run python3 contracts/avsc.py run"
else
  "$PY" "$REPO/ops/schema_gate.py" --registry "$REGISTRY" --subject "$SUBJECT"
  rc=$?
  case $rc in
    0) good "gate passed" ;;
    1) bad "gate: schema incompatible with $SUBJECT, nothing registered" ;;
    2) bad "gate: schema drifted from contract, run python3 contracts/avsc.py run" ;;
    *) bad "gate: registry error (exit $rc)" ;;
  esac
fi

# ---- 6. registry ------------------------------------------------------------
major "6. Registry"
if subjects="$(curl -sf --max-time 5 "$REGISTRY/subjects")"; then
  good "subjects: $subjects"
  level="$(curl -s --max-time 5 "$REGISTRY/config/$SUBJECT")"
  case "$level" in
    *'"BACKWARD"'*) good "$SUBJECT compatibility: $level" ;;
    *) if [[ $CHECK -eq 1 ]]; then warn "$SUBJECT compatibility: $level"; else bad "$SUBJECT compatibility: $level, want BACKWARD"; fi ;;
  esac
else
  bad "registry unreachable at $REGISTRY"
fi

verdict
