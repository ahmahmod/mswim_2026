#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  ./serial_aggregator.sh -u LOGIN -s SITE -i EXP_ID
                            [-o OUTDIR]
                            [--log-name NAME]
                            [--seed --root-node m3-130 --root-ip 2001:db8::1 --start-period-ms 1000 (0 to skip)]
                            [--pdr --pdr-node m3-100 --pdr-port 8888]

What it does:
  - Starts: serial_aggregator -i EXP_ID  (on SITE frontend via SSH)
  - Logs stdout to OUTDIR/<log-name>.log (or OUTDIR/serial_aggregator_EXP_ID.log by default)
  ...
EOF
}

ARCHI="m3"
NODES_SPEC=""         # e.g., "56-58+67-72+100-111+206"
START_INCLUDE_ROOT="0"

LOGIN="mahmod"
SITE="lille"
EXP_ID=""
OUTDIR="."
LOG_NAME=""   # NEW: optional user-provided log name

DO_SEED="1"
ROOT_NODE="m3-100"
ROOT_IP="2001:db8::1"
START_PERIOD_MS="1000"

DO_PDR="1"
PDR_NODE="m3-100"
PDR_PORT="8888"

while [[ $# -gt 0 ]]; do
  case "$1" in
    -u) LOGIN="${2:-}"; shift 2 ;;
    -s) SITE="${2:-}"; shift 2 ;;
    -i) EXP_ID="${2:-}"; shift 2 ;;
    -o|--outdir) OUTDIR="${2:-}"; shift 2 ;;
    --archi) ARCHI="${2:-}"; shift 2 ;;
    --nodes) NODES_SPEC="${2:-}"; shift 2 ;;
    --start-include-root) START_INCLUDE_ROOT="1"; shift 1 ;;

    # NEW
    -l|--log-name) LOG_NAME="${2:-}"; shift 2 ;;

    --seed) DO_SEED="1"; shift 1 ;;
    --root-node) ROOT_NODE="${2:-}"; shift 2 ;;
    --root-ip) ROOT_IP="${2:-}"; shift 2 ;;
    --start-period-ms) START_PERIOD_MS="${2:-}"; shift 2 ;;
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
[[ "$START_PERIOD_MS" =~ ^[0-9]+$ ]] || { echo "ERROR: --start-period-ms must be integer" >&2; exit 2; }
[[ "$PDR_PORT" =~ ^[0-9]+$ ]] || { echo "ERROR: --pdr-port must be integer" >&2; exit 2; }

command -v ssh >/dev/null || { echo "ERROR: ssh not found" >&2; exit 2; }
command -v mkfifo >/dev/null || { echo "ERROR: mkfifo not found" >&2; exit 2; }
command -v tee >/dev/null || { echo "ERROR: tee not found" >&2; exit 2; }

mkdir -p "$OUTDIR"

# NEW: choose logfile name from input; fallback to default
if [[ -n "${LOG_NAME}" ]]; then
  # keep it filesystem-friendly (remove weird chars/spaces -> underscores)
  SAFE_LOG_NAME="$(printf '%s' "$LOG_NAME" | tr -cs 'A-Za-z0-9._-' '_' | sed 's/^_//; s/_$//')"
  [[ -n "$SAFE_LOG_NAME" ]] || { echo "ERROR: --log-name is empty after sanitization" >&2; exit 2; }
  LOGFILE="${OUTDIR%/}/${SAFE_LOG_NAME}.log"
else
  LOGFILE="${OUTDIR%/}/serial_aggregator_${EXP_ID}.log"
fi

FIFO="$(mktemp -u "/tmp/iotlab_serial_fifo_${EXP_ID}.XXXXXX")"
mkfifo "$FIFO"

AGG_PID=""
cleanup() {
  echo
  echo "[CLEANUP] stopping serial_aggregator..."
  exec 3>&- 2>/dev/null || true

  if [[ -n "${AGG_PID:-}" ]]; then
    kill "$AGG_PID" 2>/dev/null || true
    wait "$AGG_PID" 2>/dev/null || true
    AGG_PID=""
  fi

  rm -f "$FIFO" 2>/dev/null || true
  echo "[CLEANUP] done."
}
trap cleanup INT TERM EXIT

exec 3<>"$FIFO"

echo "[SERIAL] Starting serial_aggregator on ${SITE}.iot-lab.info for EXP_ID=${EXP_ID}"
echo "[SERIAL] Logging to: $LOGFILE"

ssh "${LOGIN}@${SITE}.iot-lab.info" "serial_aggregator -i ${EXP_ID}" \
  <"$FIFO" | tee "$LOGFILE" &
AGG_PID=$!

sleep 5

send_line() {
  local line="$1"
  printf '%s\n' "$line" >&3
}

# ---- remove root node from nodes spec if needed ----
expand_ids() {
  # Input: "56-58+67+100-102"
  # Output: one id per line: 56\n57\n58\n67\n100\n101\n102
  echo "$1" | tr '+' ' ' | awk '
    {
      for (i=1; i<=NF; i++) {
        if ($i ~ /^[0-9]+-[0-9]+$/) {
          split($i, a, "-");
          for (x=a[1]; x<=a[2]; x++) print x;
        } else if ($i ~ /^[0-9]+$/) {
          print $i;
        }
      }
    }
  '
}

compress_ids() {
  # Same compression logic style as in exp.sh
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

remove_one_id_from_spec() {
  # $1 = spec, $2 = id_to_remove
  local spec="$1"
  local rm_id="$2"
  local out
  out="$(expand_ids "$spec" | awk -v rm="$rm_id" '$1 != rm' | compress_ids 2>/dev/null || true)"
  echo "$out"
}


if [[ "$DO_SEED" == "1" ]]; then

  # --- NEW: configure IPv6 + set RPL root on the root node BEFORE starting traffic ---
  echo "  1) configure ${ROOT_NODE} IPv6 + set RPL root (sleep 3 minutes in between)"
  send_line "${ROOT_NODE};ifconfig 6 add ${ROOT_IP}"
  sleep 1   # 5 minutes
  send_line "${ROOT_NODE};rpl root 1 ${ROOT_IP}"
  
  # --- END NEW ---
  sleep 180
  
  if [[ "$START_PERIOD_MS" != "0" ]]; then
    echo "  2) start ${START_PERIOD_MS} (broadcast)"
    if [[ -z "${NODES_SPEC:-}" ]]; then
      echo "     [WARN] --nodes not provided; cannot auto-build start target. Skipping start."
    else
      # Build target list, usually excluding the root from traffic generation
      local_spec="$NODES_SPEC"
      if [[ "$START_INCLUDE_ROOT" != "1" ]]; then
        # ROOT_NODE looks like "m3-100" -> root_id=100
        root_id="$(echo "$ROOT_NODE" | sed -n 's/.*-\([0-9]\+\)$/\1/p')"
        if [[ -n "${root_id:-}" ]]; then
          filtered="$(remove_one_id_from_spec "$local_spec" "$root_id")"
          if [[ -n "${filtered:-}" ]]; then
            local_spec="$filtered"
          fi
        fi
      fi
      # # serial_aggregator addressing format: "<archi>,<nodes_spec>;<cmd>"
      # send_line "${ARCHI},${local_spec};reboot"

      

      # serial_aggregator addressing format: "<archi>,<nodes_spec>;<cmd>"
      send_line "${ARCHI},${local_spec};start ${START_PERIOD_MS}"
      sleep 1
    fi
  else
    echo "  3) start skipped (start-period-ms=0)"
  fi
fi

echo "[SERIAL] Running. Press Ctrl+C to stop."
wait "$AGG_PID"
