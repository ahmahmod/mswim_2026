#!/usr/bin/env python3
"""
Summarize MAC_METRICS from one log into a CSV.

What it computes
----------------
1) For each node:
   - Average PDR over all valid windows
   - Average duty cycle over all valid windows
   - Average queue loss over all valid windows
   - Average busy-attempt ratio over all valid windows
   - Average fail-attempt ratio over all valid windows

2) For the whole log:
   - Average of the per-node average PDR values
   - Average of the per-node average duty cycle values
   - Average of the per-node average queue loss values
   - Average of the per-node average busy-attempt ratio values
   - Average of the per-node average fail-attempt ratio values

Output CSV
----------
Rows:
- one row per node
- one final row: ALL_NODES_AVG

Notes
-----
- A "window" is the interval between two consecutive MAC_METRICS samples of the same node.
- PDR per window = d_tx_success / (d_tx_success + d_tx_fail + d_tx_busy + d_tx_queue_drop)
- Duty per window = d_wake_ms / d_total_ms
- Queue loss per window = d_tx_queue_drop / (d_tx_success + d_tx_fail + d_tx_busy + d_tx_queue_drop)
- Busy-attempt ratio per window = d_tx_busy / (d_tx_success + d_tx_fail + d_tx_busy)
- Fail-attempt ratio per window = d_tx_fail / (d_tx_success + d_tx_fail + d_tx_busy)
- Invalid windows (negative deltas, zero denominator, etc.) are skipped for the corresponding metric.
"""

import argparse
import csv
import re
from pathlib import Path
from collections import defaultdict
from dataclasses import dataclass


RAW_FIELDS = [
    "iface", "t_ms",
    "wake_ms", "total_ms",
    "chan", "txp_dbm", "cca_th_dbm", "ed_dbm", "rssi_dbm",
    "cca_clear", "state",
    "tx_success", "tx_fail", "tx_busy", "tx_queue_drop",
]
EXPECTED_LEN = len(RAW_FIELDS)

MAC_PREFIX = "MAC_METRICS,"
RE_SEMI = re.compile(r"^\s*(?P<ts>[^;]+);(?P<node>[^;]+);(?P<payload>.*)\s*$")


@dataclass
class MacSample:
    idx: int
    ts_unix: float
    t_ms: float
    wake_ms: float
    total_ms: float
    tx_succ: float
    tx_fail: float
    tx_busy: float
    tx_qdrop: float


def resolve_log_path(p: Path) -> Path:
    p = p.expanduser().resolve()
    if p.is_file():
        return p
    if not p.exists():
        raise FileNotFoundError(f"log path does not exist: {p}")
    if not p.is_dir():
        raise ValueError(f"log must be a log file or a directory: {p}")

    for pattern in ("exp_run_*.log", "serial_*.log", "*.log"):
        found = sorted(x for x in p.glob(pattern) if x.is_file())
        if found:
            return found[0]

    raise FileNotFoundError(f"No .log file found in directory: {p}")


def parse_semicolon_line(line: str):
    m = RE_SEMI.match(line)
    if not m:
        return None
    try:
        ts_unix = float(m.group("ts").strip())
    except Exception:
        return None
    return ts_unix, m.group("node").strip(), m.group("payload").strip()


def to_float(x: str):
    try:
        return float(x)
    except Exception:
        return None


def mean_or_empty(values):
    return (sum(values) / len(values)) if values else None


def load_mac_samples(log_path: Path):
    samples_by_node = defaultdict(list)

    with log_path.open("r", encoding="utf-8", errors="replace") as f:
        for idx, line in enumerate(f):
            parsed = parse_semicolon_line(line)
            if not parsed:
                continue

            ts_unix, node, payload = parsed
            if not payload.startswith(MAC_PREFIX):
                continue

            items = [x.strip() for x in payload.split(",")]
            if not items or items[0] != "MAC_METRICS":
                continue

            metrics = items[1:]

            # Accept extended rows too (for example with extra mac_burstiness at the end).
            if len(metrics) < EXPECTED_LEN:
                metrics = metrics + [""] * (EXPECTED_LEN - len(metrics))
            elif len(metrics) > EXPECTED_LEN:
                metrics = metrics[:EXPECTED_LEN]

            raw = dict(zip(RAW_FIELDS, metrics))

            vals = [
                to_float(raw["t_ms"] or ""),
                to_float(raw["wake_ms"] or ""),
                to_float(raw["total_ms"] or ""),
                to_float(raw["tx_success"] or ""),
                to_float(raw["tx_fail"] or ""),
                to_float(raw["tx_busy"] or ""),
                to_float(raw["tx_queue_drop"] or ""),
            ]

            if any(v is None for v in vals):
                continue

            t_ms, wake_ms, total_ms, tx_succ, tx_fail, tx_busy, tx_qdrop = vals

            samples_by_node[node].append(
                MacSample(
                    idx=idx,
                    ts_unix=float(ts_unix),
                    t_ms=float(t_ms),
                    wake_ms=float(wake_ms),
                    total_ms=float(total_ms),
                    tx_succ=float(tx_succ),
                    tx_fail=float(tx_fail),
                    tx_busy=float(tx_busy),
                    tx_qdrop=float(tx_qdrop),
                )
            )

    for node in samples_by_node:
        samples_by_node[node].sort(key=lambda s: s.idx)

    return samples_by_node


def compute_node_summary(samples):
    if len(samples) < 2:
        return {
            "n_samples": len(samples),
            "n_windows_total": 0,
            "n_windows_valid_pdr": 0,
            "n_windows_valid_duty": 0,
            "n_windows_valid_queue_loss": 0,
            "n_windows_valid_busy": 0,
            "n_windows_valid_fail": 0,
            "avg_pdr_percent": None,
            "avg_duty_percent": None,
            "avg_queue_loss_percent": None,
            "avg_busy_percent": None,
            "avg_fail_percent": None,
        }

    pdr_values = []
    duty_values = []
    queue_loss_values = []
    busy_attempt_values = []
    fail_attempt_values = []

    for i in range(1, len(samples)):
        a = samples[i - 1]
        b = samples[i]

        d_succ = b.tx_succ - a.tx_succ
        d_fail = b.tx_fail - a.tx_fail
        d_busy = b.tx_busy - a.tx_busy
        d_qdrop = b.tx_qdrop - a.tx_qdrop
        d_wake = b.wake_ms - a.wake_ms
        d_total = b.total_ms - a.total_ms

        # Ratios based on packet counters
        if d_succ >= 0 and d_fail >= 0 and d_busy >= 0 and d_qdrop >= 0:
            den = d_succ + d_fail + d_busy + d_qdrop

            if den > 0:
                pdr_values.append(100.0 * d_succ / den)
                queue_loss_values.append(100.0 * d_qdrop / den)
                busy_attempt_values.append(100.0 * d_busy / den)
                fail_attempt_values.append(100.0 * d_fail / den)

        # Duty window
        if d_wake >= 0 and d_total > 0:
            duty_values.append(100.0 * d_wake / d_total)

    return {
        "n_samples": len(samples),
        "n_windows_total": len(samples) - 1,
        "n_windows_valid_pdr": len(pdr_values),
        "n_windows_valid_duty": len(duty_values),
        "n_windows_valid_queue_loss": len(queue_loss_values),
        "n_windows_valid_busy": len(busy_attempt_values),
        "n_windows_valid_fail": len(fail_attempt_values),
        "avg_pdr_percent": mean_or_empty(pdr_values),
        "avg_duty_percent": mean_or_empty(duty_values),
        "avg_queue_loss_percent": mean_or_empty(queue_loss_values),
        "avg_busy_percent": mean_or_empty(busy_attempt_values),
        "avg_fail_percent": mean_or_empty(fail_attempt_values),
    }


def write_summary_csv(out_csv: Path, per_node_rows):
    def fmt(x):
        return "" if x is None else f"{x:.6f}"

    out_csv.parent.mkdir(parents=True, exist_ok=True)

    node_avg_pdr = [r["avg_pdr_percent"] for r in per_node_rows if r["avg_pdr_percent"] is not None]
    node_avg_duty = [r["avg_duty_percent"] for r in per_node_rows if r["avg_duty_percent"] is not None]
    node_avg_queue_loss = [r["avg_queue_loss_percent"] for r in per_node_rows if r["avg_queue_loss_percent"] is not None]
    node_avg_busy_attempts = [r["avg_busy_percent"] for r in per_node_rows if r["avg_busy_percent"] is not None]
    node_avg_fail_attempts = [r["avg_fail_percent"] for r in per_node_rows if r["avg_fail_percent"] is not None]

    overall_row = {
        "node": "ALL_NODES_AVG",
        "n_samples": "",
        "n_windows_total": "",
        "n_windows_valid_pdr": sum(r["n_windows_valid_pdr"] for r in per_node_rows),
        "n_windows_valid_duty": sum(r["n_windows_valid_duty"] for r in per_node_rows),
        "n_windows_valid_queue_loss": sum(r["n_windows_valid_queue_loss"] for r in per_node_rows),
        "n_windows_valid_busy": sum(r["n_windows_valid_busy"] for r in per_node_rows),
        "n_windows_valid_fail": sum(r["n_windows_valid_fail"] for r in per_node_rows),
        "avg_pdr_percent": mean_or_empty(node_avg_pdr),
        "avg_duty_percent": mean_or_empty(node_avg_duty),
        "avg_queue_loss_percent": mean_or_empty(node_avg_queue_loss),
        "avg_busy_percent": mean_or_empty(node_avg_busy_attempts),
        "avg_fail_percent": mean_or_empty(node_avg_fail_attempts),
    }

    with out_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "node",
                "n_samples",
                "n_windows_total",
                "n_windows_valid_pdr",
                "n_windows_valid_duty",
                "n_windows_valid_queue_loss",
                "n_windows_valid_busy",
                "n_windows_valid_fail",
                "avg_pdr_percent",
                "avg_duty_percent",
                "avg_queue_loss_percent",
                "avg_busy_percent",
                "avg_fail_percent",
            ],
        )
        writer.writeheader()

        for row in sorted(per_node_rows, key=lambda r: r["node"]):
            writer.writerow({
                "node": row["node"],
                "n_samples": row["n_samples"],
                "n_windows_total": row["n_windows_total"],
                "n_windows_valid_pdr": row["n_windows_valid_pdr"],
                "n_windows_valid_duty": row["n_windows_valid_duty"],
                "n_windows_valid_queue_loss": row["n_windows_valid_queue_loss"],
                "n_windows_valid_busy": row["n_windows_valid_busy"],
                "n_windows_valid_fail": row["n_windows_valid_fail"],
                "avg_pdr_percent": fmt(row["avg_pdr_percent"]),
                "avg_duty_percent": fmt(row["avg_duty_percent"]),
                "avg_queue_loss_percent": fmt(row["avg_queue_loss_percent"]),
                "avg_busy_percent": fmt(row["avg_busy_percent"]),
                "avg_fail_percent": fmt(row["avg_fail_percent"]),
            })

        writer.writerow({
            "node": overall_row["node"],
            "n_samples": overall_row["n_samples"],
            "n_windows_total": overall_row["n_windows_total"],
            "n_windows_valid_pdr": overall_row["n_windows_valid_pdr"],
            "n_windows_valid_duty": overall_row["n_windows_valid_duty"],
            "n_windows_valid_queue_loss": overall_row["n_windows_valid_queue_loss"],
            "n_windows_valid_busy": overall_row["n_windows_valid_busy"],
            "n_windows_valid_fail": overall_row["n_windows_valid_fail"],
            "avg_pdr_percent": fmt(overall_row["avg_pdr_percent"]),
            "avg_duty_percent": fmt(overall_row["avg_duty_percent"]),
            "avg_queue_loss_percent": fmt(overall_row["avg_queue_loss_percent"]),
            "avg_busy_percent": fmt(overall_row["avg_busy_percent"]),
            "avg_fail_percent": fmt(overall_row["avg_fail_percent"]),
        })


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("log", type=Path, help="Log file or directory containing one log")
    ap.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output CSV path. Default: summary_csv/<log_stem>_avg_pdr_duty.csv",
    )
    ap.add_argument(
        "--exclude-nodes",
        nargs="*",
        default=[],
        help="Optional list of node names to exclude, e.g. m3-176 m3-166",
    )
    args = ap.parse_args()

    log_path = resolve_log_path(args.log)

    if args.out is None:
        out_csv = Path("summary_csv") / f"{log_path.stem}_avg_mac_metrics.csv"
    else:
        out_csv = args.out.expanduser().resolve()

    samples_by_node = load_mac_samples(log_path)

    per_node_rows = []
    for node, samples in samples_by_node.items():
        if node in set(args.exclude_nodes):
            continue
        summary = compute_node_summary(samples)
        summary["node"] = node
        per_node_rows.append(summary)

    if not per_node_rows:
        raise RuntimeError("No valid MAC_METRICS data found after filtering.")

    write_summary_csv(out_csv, per_node_rows)

    print(f"[OK] Input log : {log_path}")
    print(f"[OK] Output CSV: {out_csv}")


if __name__ == "__main__":
    main()