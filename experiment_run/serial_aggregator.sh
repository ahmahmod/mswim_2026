#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  ./serial_aggregator.sh -u LOGIN -s SITE -i EXP_ID
                         [-o OUTDIR]
                         [--log-name NAME]
                         [--seed --root-node m3-176 --root-ip 2001:db8::1
                          --start-c-interval-ms 500 --start-x-min 5
                          --start-b-interval-ms 3 --start-y-min 2 --start-z-min 5
                          --start-burst-pkts 20 --start-burst-period-ms 10000
                          --start-nodes '133+134+135-140']
                         [--pdr --pdr-node NODE --pdr-port PORT]
Notes:
  - Creates command FIFO: OUTDIR/serial_cmd_EXP_ID.fifo
  - Creates lock file  : OUTDIR/serial_cmd_EXP_ID.lock
  - Forwards every line written to the command FIFO into serial_aggregator stdin.
EOF
}

LOGIN="mahmod"
SITE="lille"
EXP_ID=""
OUTDIR="."
LOG_NAME=""

DO_SEED="0"
ROOT_NODE="m3-176"
ROOT_IP="2001:db8::1"
START_C_INTERVAL_MS="500"
START_X_MIN="5"
START_B_INTERVAL_MS="3"
START_Y_MIN="2"
START_Z_MIN="5"
START_BURST_PKTS="20"
START_BURST_PERIOD_MS="10000"
START_NODES_SPEC=""

# PDR defaults
DO_PDR="0"
PDR_NODE="m3-176"
PDR_PORT="8888"

# Internal
FIFO=""
CMD_FIFO=""
CMD_LOCK=""
LOGFILE=""
AGG_PID=""
CMD_FWD_PID=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    -u) LOGIN="${2:-}"; shift 2 ;;
    -s) SITE="${2:-}"; shift 2 ;;
    -i) EXP_ID="${2:-}"; shift 2 ;;
    -o|--outdir) OUTDIR="${2:-}"; shift 2 ;;
    -l|--log-name) LOG_NAME="${2:-}"; shift 2 ;;

    --seed) DO_SEED="1"; shift 1 ;;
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
    --start-nodes) START_NODES_SPEC="${2:-}"; shift 2 ;;

    --pdr) DO_PDR="1"; shift 1 ;;
    --pdr-node) PDR_NODE="${2:-}"; shift 2 ;;
    --pdr-port) PDR_PORT="${2:-}"; shift 2 ;;

    -h|--help) usage; exit 0 ;;
    *) echo "Unknown arg: $1" >&2; usage; exit 2 ;;
  esac
done

[[ -n "$LOGIN" ]] || { echo "ERROR: missing -u LOGIN" >&2; exit 2; }
[[ -n "$SITE"  ]] || { echo "ERROR: missing -s SITE" >&2; exit 2; }
[[ -n "$EXP_ID" ]] || { echo "ERROR: missing -i EXP_ID" >&2; exit 2; }
[[ "$EXP_ID" =~ ^[0-9]+$ ]] || { echo "ERROR: EXP_ID must be numeric" >&2; exit 2; }
[[ "$START_C_INTERVAL_MS" =~ ^[0-9]+$ ]] || { echo "ERROR: --start-c-interval-ms must be integer" >&2; exit 2; }
[[ "$START_B_INTERVAL_MS" =~ ^[0-9]+$ ]] || { echo "ERROR: --start-b-interval-ms must be integer" >&2; exit 2; }
[[ "$START_BURST_PKTS" =~ ^[0-9]+$ ]] || { echo "ERROR: --start-burst-pkts must be integer" >&2; exit 2; }
[[ "$START_BURST_PERIOD_MS" =~ ^[0-9]+$ ]] || { echo "ERROR: --start-burst-period-ms must be integer" >&2; exit 2; }

command -v ssh >/dev/null || { echo "ERROR: ssh not found" >&2; exit 2; }
command -v mkfifo >/dev/null || { echo "ERROR: mkfifo not found" >&2; exit 2; }
command -v tee >/dev/null || { echo "ERROR: tee not found" >&2; exit 2; }
command -v awk >/dev/null || { echo "ERROR: awk not found" >&2; exit 2; }

mkdir -p "$OUTDIR"

# logfile
if [[ -n "${LOG_NAME}" ]]; then
  SAFE_LOG_NAME="$(printf '%s' "$LOG_NAME" | tr -cs 'A-Za-z0-9._-' '_' | sed 's/^_//; s/_$//')"
  [[ -n "$SAFE_LOG_NAME" ]] || { echo "ERROR: --log-name empty after sanitization" >&2; exit 2; }
  LOGFILE="${OUTDIR%/}/${SAFE_LOG_NAME}.log"
else
  LOGFILE="${OUTDIR%/}/serial_aggregator_${EXP_ID}.log"
fi

# FIFOs
FIFO="$(mktemp -u "/tmp/iotlab_serial_fifo_${EXP_ID}.XXXXXX")"
mkfifo "$FIFO"

CMD_FIFO="${OUTDIR%/}/serial_cmd_${EXP_ID}.fifo"
CMD_LOCK="${OUTDIR%/}/serial_cmd_${EXP_ID}.lock"
rm -f "$CMD_FIFO"
mkfifo "$CMD_FIFO"
: > "$CMD_LOCK"

cleanup() {
  echo
  echo "[CLEANUP] stopping serial_aggregator..."

  # Close FDs if open
  exec 3>&- 2>/dev/null || true
  exec 4>&- 2>/dev/null || true

  # Stop forwarder
  if [[ -n "${CMD_FWD_PID:-}" ]]; then
    kill "$CMD_FWD_PID" 2>/dev/null || true
    wait "$CMD_FWD_PID" 2>/dev/null || true
    CMD_FWD_PID=""
  fi

  # Stop ssh/serial_aggregator
  if [[ -n "${AGG_PID:-}" ]]; then
    kill "$AGG_PID" 2>/dev/null || true
    wait "$AGG_PID" 2>/dev/null || true
    AGG_PID=""
  fi

  rm -f "$FIFO" "$CMD_FIFO" "$CMD_LOCK" 2>/dev/null || true
  echo "[CLEANUP] done."
}

trap cleanup INT TERM EXIT

send_line() {
  local line="$1"
  printf '%s\n' "$line" >&3
}

expand_spec() {
  local spec="$1"
  awk -v s="$spec" '
    BEGIN {
      n = split(s, parts, "+");
      for (i=1; i<=n; i++) {
        if (parts[i] ~ /^[0-9]+-[0-9]+$/) {
          split(parts[i], r, "-");
          for (x=r[1]; x<=r[2]; x++) print x;
        }
        else if (parts[i] ~ /^[0-9]+$/) {
          print parts[i];
        }
      }
    }
  '
}

compress_spec_from_lines() {
  sort -n | awk '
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

echo "[SERIAL] OUTDIR  : $(cd "$OUTDIR" && pwd)"
echo "[SERIAL] LOGFILE : $LOGFILE"
echo "[SERIAL] FIFO    : $FIFO"
echo "[SERIAL] CMD_FIFO: $(cd "$OUTDIR" && pwd)/$(basename "$CMD_FIFO")"
echo "[SERIAL] CMD_LOCK: $(cd "$OUTDIR" && pwd)/$(basename "$CMD_LOCK")"

# Keep stdin FIFO open (FD3) so writers don't see 'no reader'
exec 3<>"$FIFO"

echo "[SERIAL] Starting serial_aggregator on ${SITE}.iot-lab.info for EXP_ID=${EXP_ID}"
ssh "${LOGIN}@${SITE}.iot-lab.info" "serial_aggregator -i ${EXP_ID}" \
  <"$FIFO" | tee "$LOGFILE" &
AGG_PID=$!
sleep 2

# Keep cmd FIFO open RDWR (FD4) so the reader never sees EOF
exec 4<>"$CMD_FIFO"

# Single forwarder: CMD_FIFO (FD4) -> stdin FIFO (FD3)
(
  while IFS= read -r line <&4; do
    [[ -z "$line" ]] && continue
    # Debug: show we received it
    echo "[CMD_FWD] $line" >&2
    printf '%s\n' "$line" >&3
  done
) &
CMD_FWD_PID=$!

# Optional seeding / traffic start
if [[ "$DO_SEED" == "1" ]]; then
  echo "[SEED] configure ${ROOT_NODE} IPv6 + set RPL root"
  send_line "${ROOT_NODE};ifconfig 6 add ${ROOT_IP}"
  sleep 1
  send_line "${ROOT_NODE};rpl root 1 ${ROOT_IP}"
  echo "[SEED] waiting 180s for RPL to stabilize..."
  sleep 180

  if [[ "$START_C_INTERVAL_MS" != "0" ]]; then
    [[ -n "${START_NODES_SPEC}" ]] || {
      echo "ERROR: --start-nodes is required when --start-c-interval-ms != 0" >&2
      echo "  example: --start-nodes '133+134+135+136+137+166'" >&2
      exit 2
    }

    ROOT_ID="${ROOT_NODE#m3-}"
    START_NODES_NO_ROOT="$(
      expand_spec "$START_NODES_SPEC" \
        | awk -v rid="$ROOT_ID" '$1 != rid' \
        | compress_spec_from_lines
    )" || {
      echo "ERROR: cannot build start-nodes list after excluding root ($ROOT_NODE)" >&2
      exit 2
    }

    echo "[SEED] start-nodes (no root): $START_NODES_NO_ROOT"
    send_line "m3,${START_NODES_NO_ROOT};start ${START_C_INTERVAL_MS} ${START_X_MIN} ${START_B_INTERVAL_MS} ${START_Y_MIN} ${START_Z_MIN} ${START_BURST_PKTS} ${START_BURST_PERIOD_MS}"
    sleep 1
  else
    echo "[SEED] start skipped (start-c-interval-ms=0)"
  fi
fi

echo "[SERIAL] Running. Press Ctrl+C to stop."
wait "$AGG_PID"