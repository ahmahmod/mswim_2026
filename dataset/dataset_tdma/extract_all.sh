#!/usr/bin/env bash
set -euo pipefail

LOG_DIR="./logs"
CSV_DIR="./csv"
OUT_DIR="./analysis_nodes"
EWMA_SPAN=5
# EXCLUDE_NODE="m3-27,m3-28,m3-29,m3-56,m3-57"
EXCLUDE_NODE=""

echo "[1/3] Cleaning outputs..."
rm -rf "$CSV_DIR" "$OUT_DIR"

echo "[2/3] Extracting from logs: $LOG_DIR"
python3 all_extract.py "$LOG_DIR" --ewma-span "$EWMA_SPAN" --exclude-nodes "$EXCLUDE_NODE"

echo "[3/3] Building per-node conclusions (exclude: $EXCLUDE_NODE)"
python3 per_node_conclude_csv_files.py --in-base "$CSV_DIR/" --exclude-node "$EXCLUDE_NODE"

echo "Done."
