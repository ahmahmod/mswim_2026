#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  ./exp.sh -u LOGIN -s SITE -d DURATION_MIN --fir-path FIRM_PATH -n NODES_LIST
           [--archi ARCHI] [--name EXP_NAME]
           [--board BOARD] [--make-target TARGET] [--make-args "ARGS..."]
           [--root-node ROOT_NODE] [--root-ip ROOT_IP]
           [--start-c-interval-ms MS (0 to skip)] [--start-x-min MIN]
           [--start-b-interval-ms MS] [--start-y-min MIN] [--start-z-min MIN]
           [--start-burst-pkts N] [--start-burst-period-ms MS]
           [--start-period-ms MS]   # deprecated alias for --start-c-interval-ms
           [--no-serial-seed]
           [--pdr] [--pdr-node NODE] [--pdr-port PORT]

  GoMacH build-time parameters (optional; integers):
  --cp-duration-us N
  --cp-duration-max-us N
  --superframe-duration-us N
  --cp-extend-threshold N
  --tx-busy-threshold N
  --max-alloc-sender-num N

Notes:
- FIRM_PATH should be a RIOT application directory (contains a Makefile).
- This script will build the firmware, then pick the resulting .elf/.bin/.hex and flash it.

EOF
}

ARCHI="m3"
EXP_NAME=""

LOGIN="mahmod"
SITE="lille"
DURATION_MIN="60"

# NEW: firmware project path (RIOT app dir)
FIRM_PATH="./"          # <-- your /fir_path goes here
BOARD="iotlab-m3"       # typical for M3; can override
MAKE_TARGET="all"
MAKE_ARGS=""            # extra make args if needed, e.g. "DEVELHELP=0"

NODES_IN="56-58+67-72+100-111+206"
OUTDIR="."

# --- serial seed / traffic-profile defaults ---
ROOT_NODE="m3-176"
ROOT_IP="2001:db8::1"
START_C_INTERVAL_MS="500"
START_X_MIN="5"
START_B_INTERVAL_MS="3"
START_Y_MIN="2"
START_Z_MIN="5"
START_BURST_PKTS="20"
START_BURST_PERIOD_MS="10000"
ENABLE_SERIAL_SEED="1"

# --- PDR defaults ---
PDR=0
PDR_NODE="m3-176"
PDR_PORT="8888"

# --- GoMacH build-time config (defaults; can be overridden via CLI) ---
CONFIG_GNRC_GOMACH_CP_DURATION_US=""
GNRC_GOMACH_CP_DURATION_MAX_US=""
CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US=""
CONFIG_GNRC_GOMACH_CP_EXTEND_THRESHOLD=""
CONFIG_GNRC_GOMACH_TX_BUSY_THRESHOLD=""
CONFIG_GNRC_GOMACH_MAX_ALLOC_SENDER_NUM=""

# -------- arg parsing --------
while [[ $# -gt 0 ]]; do
  case "$1" in
    -u) LOGIN="${2:-}"; shift 2 ;;
    -s) SITE="${2:-}"; shift 2 ;;
    -d) DURATION_MIN="${2:-}"; shift 2 ;;
    --fir-path) FIRM_PATH="${2:-}"; shift 2 ;;
    -n) NODES_IN="${2:-}"; shift 2 ;;
    --archi) ARCHI="${2:-}"; shift 2 ;;
    --name) EXP_NAME="${2:-}"; shift 2 ;;
    --board) BOARD="${2:-}"; shift 2 ;;
    # GOMACH build-time params
    --cp-duration-us) CONFIG_GNRC_GOMACH_CP_DURATION_US="${2:-}"; shift 2 ;;
    --cp-duration-max-us) GNRC_GOMACH_CP_DURATION_MAX_US="${2:-}"; shift 2 ;;
    --superframe-duration-us) CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US="${2:-}"; shift 2 ;;
    --cp-extend-threshold) CONFIG_GNRC_GOMACH_CP_EXTEND_THRESHOLD="${2:-}"; shift 2 ;;
    --tx-busy-threshold) CONFIG_GNRC_GOMACH_TX_BUSY_THRESHOLD="${2:-}"; shift 2 ;;
    --max-alloc-sender-num) CONFIG_GNRC_GOMACH_MAX_ALLOC_SENDER_NUM="${2:-}"; shift 2 ;;

    # --make-target) MAKE_TARGET="${2:-}"; shift 2 ;;
    --make-args) MAKE_ARGS="${2:-}"; shift 2 ;;
    --root-node) ROOT_NODE="${2:-}"; shift 2 ;;
    --root-ip) ROOT_IP="${2:-}"; shift 2 ;;
    --start-c-interval-ms) START_C_INTERVAL_MS="${2:-}"; shift 2 ;;
    --start-x-min) START_X_MIN="${2:-}"; shift 2 ;;
    --start-b-interval-ms) START_B_INTERVAL_MS="${2:-}"; shift 2 ;;
    --start-y-min) START_Y_MIN="${2:-}"; shift 2 ;;
    --start-z-min) START_Z_MIN="${2:-}"; shift 2 ;;
    --start-burst-pkts) START_BURST_PKTS="${2:-}"; shift 2 ;;
    --start-burst-period-ms) START_BURST_PERIOD_MS="${2:-}"; shift 2 ;;
    --start-period-ms) START_C_INTERVAL_MS="${2:-}"; shift 2 ;;
    --no-serial-seed) ENABLE_SERIAL_SEED="0"; shift 1 ;;
    --pdr|PDR) PDR=1; shift 1 ;;
    --pdr-node) PDR_NODE="${2:-}"; shift 2 ;;
    --pdr-port) PDR_PORT="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown arg: $1" >&2; usage; exit 2 ;;
  esac
done

# -------- validation --------
[[ -n "$LOGIN" ]] || { echo "ERROR: missing -u LOGIN" >&2; exit 2; }
[[ -n "$SITE"  ]] || { echo "ERROR: missing -s SITE" >&2; exit 2; }
[[ -n "$DURATION_MIN" ]] || { echo "ERROR: missing -d DURATION_MIN" >&2; exit 2; }
[[ "$DURATION_MIN" =~ ^[0-9]+$ ]] || { echo "ERROR: duration must be integer minutes" >&2; exit 2; }

[[ -n "$FIRM_PATH" ]] || { echo "ERROR: missing --fir-path FIRM_PATH" >&2; exit 2; }
[[ -d "$FIRM_PATH" ]] || { echo "ERROR: firmware path not found: $FIRM_PATH" >&2; exit 2; }
[[ -f "$FIRM_PATH/Makefile" ]] || { echo "ERROR: no Makefile in firmware path: $FIRM_PATH" >&2; exit 2; }

[[ -n "$NODES_IN" ]] || { echo "ERROR: missing -n NODES_LIST" >&2; exit 2; }
[[ "$START_C_INTERVAL_MS" =~ ^[0-9]+$ ]] || { echo "ERROR: --start-c-interval-ms must be integer" >&2; exit 2; }
[[ "$START_B_INTERVAL_MS" =~ ^[0-9]+$ ]] || { echo "ERROR: --start-b-interval-ms must be integer" >&2; exit 2; }
[[ "$START_BURST_PKTS" =~ ^[0-9]+$ ]] || { echo "ERROR: --start-burst-pkts must be integer" >&2; exit 2; }
[[ "$START_BURST_PERIOD_MS" =~ ^[0-9]+$ ]] || { echo "ERROR: --start-burst-period-ms must be integer" >&2; exit 2; }

command -v iotlab-experiment >/dev/null || { echo "ERROR: iotlab-experiment not found (install iotlabcli)" >&2; exit 2; }
command -v iotlab-node >/dev/null || { echo "ERROR: iotlab-node not found (install iotlabcli)" >&2; exit 2; }
command -v iotlab-auth >/dev/null || { echo "ERROR: iotlab-auth not found (install iotlabcli)" >&2; exit 2; }
command -v ssh >/dev/null || { echo "ERROR: ssh not found" >&2; exit 2; }
command -v make >/dev/null || { echo "ERROR: make not found" >&2; exit 2; }

# -------- auth setup check --------
if [[ ! -f "$HOME/.iotlabrc" ]]; then
  if [[ -z "${IOTLAB_PASSWORD:-}" ]]; then
    echo "ERROR: ~/.iotlabrc not found."
    echo "Run once: iotlab-auth -u \"$LOGIN\" -p <PASSWORD>  (recommended) or export IOTLAB_PASSWORD to let this script do it."
    exit 2
  fi
  iotlab-auth -u "$LOGIN" -p "$IOTLAB_PASSWORD" >/dev/null
fi

retrieve_iotlab_logs() {
  local remote_dir="~/.iot-lab/${EXP_ID}"
  local remote_tar="/tmp/iotlab_logs_${EXP_ID}.tar.gz"
  local local_tar="${OUTDIR%/}/logs/${EXP_NAME}_${EXP_ID}/iotlab_logs_${EXP_ID}.tar.gz"
  echo "[LOGS] Retrieving ~/.iot-lab/${EXP_ID}/ from ${SITE}.iot-lab.info ..."

  ssh "${LOGIN}@${SITE}.iot-lab.info" bash -lc "set -euo pipefail;
    if [[ -d ${remote_dir} ]]; then
      tar -C \$(dirname ${remote_dir}) -czf ${remote_tar} \$(basename ${remote_dir});
      echo '[LOGS] Remote tar created: ${remote_tar}';
    else
      echo '[LOGS] WARNING: remote dir not found: ${remote_dir}';
      exit 3;
    fi
  " || { echo "[LOGS] WARNING: could not create remote tar"; return 0; }

  scp "${LOGIN}@${SITE}.iot-lab.info:${remote_tar}" "${local_tar}" || {
    echo "[LOGS] WARNING: scp failed"
    return 0
  }

  echo "[LOGS] Saved: ${local_tar}"
  ssh "${LOGIN}@${SITE}.iot-lab.info" "rm -f ${remote_tar}" >/dev/null 2>&1 || true
}

EXP_ID=""
SERIAL_PID=""

cleanup_all() {
  echo
  echo "[CLEANUP] stopping serial_aggregator + experiment (best effort)..."

  if [[ -n "${SERIAL_PID:-}" ]]; then
    kill "$SERIAL_PID" 2>/dev/null || true
    wait "$SERIAL_PID" 2>/dev/null || true
    SERIAL_PID=""
  fi

  if [[ -n "${EXP_ID:-}" ]]; then
    iotlab-experiment stop -i "$EXP_ID" >/dev/null 2>&1 || true
    sleep 2
    # retrieve_iotlab_logs || true
  fi
}
trap cleanup_all INT TERM EXIT


append_gomach_makevars() {
  [[ -n "${CONFIG_GNRC_GOMACH_CP_DURATION_US:-}" ]] && MAKE_ARGS+=" CONFIG_GNRC_GOMACH_CP_DURATION_US=${CONFIG_GNRC_GOMACH_CP_DURATION_US}"
  [[ -n "${GNRC_GOMACH_CP_DURATION_MAX_US:-}" ]] && MAKE_ARGS+=" GNRC_GOMACH_CP_DURATION_MAX_US=${GNRC_GOMACH_CP_DURATION_MAX_US}"
  [[ -n "${CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US:-}" ]] && MAKE_ARGS+=" CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US=${CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US}"
  [[ -n "${CONFIG_GNRC_GOMACH_CP_EXTEND_THRESHOLD:-}" ]] && MAKE_ARGS+=" CONFIG_GNRC_GOMACH_CP_EXTEND_THRESHOLD=${CONFIG_GNRC_GOMACH_CP_EXTEND_THRESHOLD}"
  [[ -n "${CONFIG_GNRC_GOMACH_TX_BUSY_THRESHOLD:-}" ]] && MAKE_ARGS+=" CONFIG_GNRC_GOMACH_TX_BUSY_THRESHOLD=${CONFIG_GNRC_GOMACH_TX_BUSY_THRESHOLD}"
  [[ -n "${CONFIG_GNRC_GOMACH_MAX_ALLOC_SENDER_NUM:-}" ]] && MAKE_ARGS+=" CONFIG_GNRC_GOMACH_MAX_ALLOC_SENDER_NUM=${CONFIG_GNRC_GOMACH_MAX_ALLOC_SENDER_NUM}"
}


# -------- build firmware in FIRM_PATH --------
build_firmware() {
  local dir="$1"
  echo "[BUILD] Building firmware in: $dir"
  echo "[BUILD] BOARD=$BOARD TARGET=$MAKE_TARGET MAKE_ARGS=${MAKE_ARGS:-<none>}"
  # shellcheck disable=SC2086
  make -C "$dir" BOARD="$BOARD" "$MAKE_TARGET" $MAKE_ARGS
}

# -------- pick firmware (prefer RIOT bin/BOARD/*.elf, then newest elf/bin/hex under FIRM_PATH) --------
pick_firmware() {
  local dir="$1"

  # 1) RIOT standard: bin/<board>/*.elf
  local riot_elf=""
  riot_elf="$(find "$dir/bin/$BOARD" -maxdepth 1 -type f -name '*.elf' -printf '%T@ %p\n' 2>/dev/null \
            | sort -nr | head -n1 | cut -d' ' -f2- || true)"
  if [[ -n "$riot_elf" ]]; then
    echo "$riot_elf"
    return 0
  fi

  # 2) fallback: newest .elf anywhere under the project
  local fw=""
  fw="$(find "$dir" -type f -name '*.elf' -printf '%T@ %p\n' 2>/dev/null \
        | sort -nr | head -n1 | cut -d' ' -f2- || true)"
  if [[ -z "$fw" ]]; then
    fw="$(find "$dir" -type f \( -name '*.bin' -o -name '*.hex' \) -printf '%T@ %p\n' 2>/dev/null \
          | sort -nr | head -n1 | cut -d' ' -f2- || true)"
  fi
  [[ -n "$fw" ]] || return 1
  echo "$fw"
}

# --- nodes parsing + compression (unchanged) ---
compress_ids() {
  awk '
    {
      for (i=1; i<=NF; i++) {
        gsub(/[^0-9]/, "", $i);
        if ($i != "") print $i;
      }
    }
  ' | sort -n | awk '
    NR==1 {start=$1; prev=$1; next}
    $1==prev {next}
    $1==prev+1 {prev=$1; next}
    {
      if (start==prev) out = out (out?"+":"") start;
      else out = out (out?"+":"") start "-" prev;
      start=$1; prev=$1;
    }
    END{
      if (NR==0) { exit 1 }
      if (start==prev) out = out (out?"+":"") start;
      else out = out (out?"+":"") start "-" prev;
      print out;
    }
  '
}

NODES_SPEC=""
if [[ -f "$NODES_IN" ]]; then
  NODES_SPEC="$(tr ',;' '  ' < "$NODES_IN" | tr '\n' ' ' | compress_ids)"
else
  if [[ "$NODES_IN" =~ ^[0-9]+([+-][0-9]+|-[0-9]+)*([+][0-9]+([+-][0-9]+|-[0-9]+)*)*$ ]]; then
    NODES_SPEC="$NODES_IN"
  else
    NODES_SPEC="$(echo "$NODES_IN" | tr ',;' '  ' | compress_ids)"
  fi
fi
[[ -n "$NODES_SPEC" ]] || { echo "ERROR: could not parse nodes list: $NODES_IN" >&2; exit 2; }

# -------- experiment name --------
if [[ -z "$EXP_NAME" ]]; then
  TS="$(date +%Y%m%d_%H%M%S)"
  EXP_NAME="${LOGIN}_${SITE}_${ARCHI}_${TS}"
fi

PROFILE=""

# -------- build then pick firmware --------
append_gomach_makevars
build_firmware "$FIRM_PATH"

FIRMWARE_PATH="$(pick_firmware "$FIRM_PATH")" || {
  echo "ERROR: no firmware found after build in $FIRM_PATH (expected *.elf, or *.bin/*.hex fallback)" >&2
  exit 2
}

echo "== FIT IoT-LAB experiment launcher =="
echo "LOGIN        : $LOGIN"
echo "SITE         : $SITE"
echo "ARCHI        : $ARCHI"
echo "BOARD        : $BOARD"
echo "DURATION(min): $DURATION_MIN"
echo "NODES        : $NODES_SPEC"
echo "PROFILE      : $PROFILE"
echo "FIRM_PATH    : $FIRM_PATH"
echo "FIRMWARE     : $FIRMWARE_PATH"
echo "EXP_NAME     : $EXP_NAME"
echo "SEED_SERIAL  : $ENABLE_SERIAL_SEED"
echo "ROOT_NODE    : $ROOT_NODE"
echo "ROOT_IP      : $ROOT_IP"
echo "START_MIX    : c=${START_C_INTERVAL_MS} ms, x=${START_X_MIN} min, b=${START_B_INTERVAL_MS} ms, y=${START_Y_MIN} min, z=${START_Z_MIN} min, pkts=${START_BURST_PKTS}, burst_period=${START_BURST_PERIOD_MS} ms"
echo

# -------- submit experiment --------
EXP_ID=$(iotlab-experiment submit -n "$EXP_NAME" -d "$DURATION_MIN" -l "${SITE},${ARCHI},${NODES_SPEC},,${PROFILE}" | grep id | cut -d' ' -f6)
iotlab-experiment wait -i "$EXP_ID"
echo "Experiment is Running (id=$EXP_ID)."

# -------- flash firmware --------
iotlab-node -i "$EXP_ID" --flash "$FIRMWARE_PATH" -l "${SITE},${ARCHI},${NODES_SPEC}"
echo "Flashed firmware on ${SITE},${ARCHI},${NODES_SPEC} (exp $EXP_ID)."

sleep 3

# -------- start serial_aggregator --------
SERIAL_ARGS=()
SERIAL_ARGS+=(-u "$LOGIN" -s "$SITE" -i "$EXP_ID" -o "./logs/${EXP_NAME}_${EXP_ID}" --log-name "serial_${EXP_NAME}_${EXP_ID}")
SERIAL_ARGS+=(--start-nodes "$NODES_SPEC")

if [[ "$ENABLE_SERIAL_SEED" == "1" ]]; then
  SERIAL_ARGS+=(
    --seed
    --root-node "$ROOT_NODE"
    --root-ip "$ROOT_IP"
    --start-c-interval-ms "$START_C_INTERVAL_MS"
    --start-x-min "$START_X_MIN"
    --start-b-interval-ms "$START_B_INTERVAL_MS"
    --start-y-min "$START_Y_MIN"
    --start-z-min "$START_Z_MIN"
    --start-burst-pkts "$START_BURST_PKTS"
    --start-burst-period-ms "$START_BURST_PERIOD_MS"
  )
fi

if [[ "${PDR:-0}" == "1" ]]; then
  SERIAL_ARGS+=(--pdr --pdr-node "${PDR_NODE:-m3-100}" --pdr-port "${PDR_PORT:-8888}")
fi

./serial_aggregator.sh "${SERIAL_ARGS[@]}" &
SERIAL_PID=$!
echo "serial_aggregator.sh started (pid=$SERIAL_PID)"

echo
echo "Experiment running; waiting for termination..."
iotlab-experiment wait -i "$EXP_ID" --state Terminated
echo "Experiment terminated."

if [[ -n "${SERIAL_PID:-}" ]]; then
  echo "[INFO] stopping serial_aggregator..."
  kill "$SERIAL_PID" 2>/dev/null || true
  wait "$SERIAL_PID" 2>/dev/null || true
fi

exit 0
