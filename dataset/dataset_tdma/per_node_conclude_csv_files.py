#!/usr/bin/env python3
"""
Per-node conclusions from per-case outputs (csv/<case>/node_summary.csv),
with the ability to EXCLUDE specific nodes (e.g., m3-100) from:
  - per-node aggregates across cases
  - totals / summaries
  - per-node-per-case output (optional; default: excluded)

UPDATED (auto-metrics):
- Automatically includes *all* metric columns present in node_summary.csv
  (everything except 'node' and 'samples'), e.g. radio metrics:
  avg_chan, avg_txp_dbm, avg_cca_th_dbm, avg_ed_dbm, avg_rssi_dbm,
  avg_cca_clear, avg_state, ...
- Automatically pulls matching case-level metrics from overall_summary.csv
  using: weighted_avg_<metric> (where <metric> matches avg_<metric>).
- Automatically computes delta_<metric>_vs_case when weighted_avg exists.
- per_node_across_cases.csv now includes mean/std/p10/p50/p90 for *every* metric.

NEW (per-case, all nodes per case):
- Adds: analysis_nodes/per_case_all_nodes.csv
  One row per case, with distribution stats across nodes (mean/std/p10/p50/p90/min/max)
  for every metric (excluding excluded nodes).
  Also includes case_weighted_avg_<metric> (from overall_summary when available) and
  delta_nodes_<metric>_mean_vs_weighted.

Inputs
------
  csv/<case_folder>/node_summary.csv
  csv/<case_folder>/overall_summary.csv (optional)

Outputs
-------
  analysis_nodes/per_node_per_case.csv
  analysis_nodes/per_node_across_cases.csv
  analysis_nodes/node_case_pareto.csv
  analysis_nodes/per_case_all_nodes.csv   <-- NEW
"""

import argparse
import csv
import os
import re
from typing import Dict, List, Optional, Tuple, Set


def to_float(x: str) -> Optional[float]:
    try:
        s = str(x).strip()
        if s == "":
            return None
        return float(s)
    except Exception:
        return None


def quantile(sorted_vals: List[float], q: float) -> Optional[float]:
    n = len(sorted_vals)
    if n == 0:
        return None
    if n == 1:
        return sorted_vals[0]
    pos = (n - 1) * q
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def stats(vals: List[Optional[float]]) -> Dict[str, Optional[float]]:
    vv = [v for v in vals if v is not None]
    if not vv:
        return {"mean": None, "std": None, "p10": None, "p50": None, "p90": None, "min": None, "max": None}
    vv.sort()
    n = len(vv)
    mean = sum(vv) / n
    var = sum((x - mean) ** 2 for x in vv) / n
    std = var ** 0.5
    return {
        "mean": mean, "std": std,
        "p10": quantile(vv, 0.10),
        "p50": quantile(vv, 0.50),
        "p90": quantile(vv, 0.90),
        "min": vv[0], "max": vv[-1],
    }


def parse_case_name(case: str) -> Tuple[str, Optional[int], Optional[float], Optional[float], Optional[str]]:
    """
    Folder example:
      TIMING_3D_CP10000_MAX30000_SF300000_431277

    Extract:
      - cp_duration_us (int)
      - cp_max_mult = CP_MAX / CP_DURATION (float; typically integer)
      - sf_mult     = SF / CP_DURATION (float; typically integer)
      - exp_id (str)

    Returns:
      (case_prefix, cp_duration_us, cp_max_mult, sf_mult, exp_id)
    """
    m = re.fullmatch(r"(.*)_CP(\d+)_MAX(\d+)_SF(\d+)_([0-9]+)", case)
    if not m:
        return (case, None, None, None, None)

    case_prefix = m.group(1)
    cp = int(m.group(2))
    cp_max = int(m.group(3))
    sf = int(m.group(4))
    exp_id = m.group(5)

    cp_max_mult = (cp_max / cp) if cp != 0 else None
    sf_mult = (sf / cp) if cp != 0 else None

    return (case_prefix, cp, cp_max_mult, sf_mult, exp_id)


def read_overall_summary(path: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        r = csv.reader(f)
        _hdr = next(r, None)
        for row in r:
            if len(row) < 2:
                continue
            k = row[0].strip()
            v = row[1].strip()
            if k:
                out[k] = v
    return out


def read_node_summary(path: str) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        r = csv.DictReader(f)
        for row in r:
            rows.append(row)
    return rows


def read_node_summary_header(path: str) -> List[str]:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        r = csv.reader(f)
        hdr = next(r, None)
    return [h.strip() for h in (hdr or []) if h is not None and str(h).strip() != ""]


def find_case_dirs(in_base: str, recursive: bool) -> List[str]:
    in_base = os.path.abspath(in_base)
    case_dirs: List[str] = []
    if recursive:
        for dirpath, _dirnames, filenames in os.walk(in_base):
            if "node_summary.csv" in filenames:
                case_dirs.append(dirpath)
    else:
        for name in os.listdir(in_base):
            d = os.path.join(in_base, name)
            if os.path.isdir(d) and os.path.isfile(os.path.join(d, "node_summary.csv")):
                case_dirs.append(d)
    case_dirs.sort()
    return case_dirs


def fmt(v: Optional[float], ff: str) -> str:
    return "" if v is None else ff.format(v)


def metric_base_name(col: str) -> str:
    if col.startswith("avg_") and len(col) > 4:
        return col[4:]
    return col


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in-base", default="csv", help="Base directory containing per-case outputs (default: csv)")
    ap.add_argument("--recursive", action="store_true", help="Recursively search for case dirs under --in-base")
    ap.add_argument("--outdir", default="analysis_nodes", help="Output directory (default: analysis_nodes)")
    ap.add_argument("--float-fmt", default="{:.6f}", help="Float format (default: {:.6f})")
    ap.add_argument("--topk", type=int, default=5, help="Top-K cases per node for node_case_pareto.csv (default: 5)")
    ap.add_argument(
        "--exclude-node", action="append", default=[],
        help="Node name to exclude from ALL stats (can be repeated), e.g. --exclude-node m3-100"
    )
    ap.add_argument(
        "--keep-excluded-in-percase", action="store_true",
        help="If set, excluded nodes still appear in per_node_per_case.csv but are excluded from aggregates."
    )
    args = ap.parse_args()

    exclude: Set[str] = set(n.strip() for n in args.exclude_node if n.strip())
    os.makedirs(args.outdir, exist_ok=True)

    case_dirs = find_case_dirs(args.in_base, args.recursive)
    if not case_dirs:
        raise SystemExit(f"No case folders found under {args.in_base} containing node_summary.csv")

    # --- Discover ALL metric columns across all cases (union) ---
    metric_cols_set: Set[str] = set()
    for case_dir in case_dirs:
        node_summary_path = os.path.join(case_dir, "node_summary.csv")
        hdr = read_node_summary_header(node_summary_path)
        for c in hdr:
            if c in ("node", "samples"):
                continue
            if c.strip():
                metric_cols_set.add(c.strip())

    preferred = [
        "avg_pdr",
        "avg_duty_cycle",
        "avg_loss_queue",
        "avg_tx_attempts",
        "avg_attempt_rate",
        "avg_busy_ratio",
        "avg_fail_ratio",
        "avg_qdrop_ratio",
    ]
    metric_cols = [c for c in preferred if c in metric_cols_set]
    for c in sorted(metric_cols_set):
        if c not in metric_cols:
            metric_cols.append(c)

    metric_bases = [metric_base_name(c) for c in metric_cols]

    per_node_per_case_rows: List[Dict[str, str]] = []
    node_cases: Dict[str, List[Dict[str, Optional[float]]]] = {}

    # NEW: per-case (all nodes per case) aggregated rows
    per_case_rows: List[Dict[str, str]] = []

    excluded_seen = 0

    for case_dir in case_dirs:
        case_folder = os.path.basename(case_dir)
        case_prefix, cp_duration_us, cp_max_mult, sf_mult, exp_id = parse_case_name(case_folder)

        node_summary_path = os.path.join(case_dir, "node_summary.csv")
        overall_path = os.path.join(case_dir, "overall_summary.csv")
        overall = read_overall_summary(overall_path) if os.path.isfile(overall_path) else {}

        # case weighted avg (from overall_summary.csv) keyed by base name
        case_weighted: Dict[str, Optional[float]] = {}
        for base in metric_bases:
            case_weighted[base] = to_float(overall.get(f"weighted_avg_{base}", ""))

        node_rows = read_node_summary(node_summary_path)

        # NEW: accumulate values across INCLUDED nodes for this case
        per_case_metric_vals: Dict[str, List[Optional[float]]] = {b: [] for b in metric_bases}
        nodes_included = 0
        nodes_excluded = 0
        total_samples_included = 0

        for nr in node_rows:
            node = (nr.get("node") or "").strip()
            if not node:
                continue

            is_excluded = node in exclude
            if is_excluded:
                excluded_seen += 1
                nodes_excluded += 1
            else:
                nodes_included += 1

            samples_f = to_float(nr.get("samples", ""))
            samples_i = int(samples_f) if samples_f is not None else 0
            if not is_excluded:
                total_samples_included += samples_i

            node_metrics: Dict[str, Optional[float]] = {}
            for col, base in zip(metric_cols, metric_bases):
                node_metrics[base] = to_float(nr.get(col, ""))

            # NEW: feed per-case distribution (only included nodes)
            if not is_excluded:
                for base in metric_bases:
                    per_case_metric_vals[base].append(node_metrics.get(base))

            # Score (unchanged): needs pdr, duty_cycle, loss_queue
            pdr = node_metrics.get("pdr")
            duty = node_metrics.get("duty_cycle")
            loss = node_metrics.get("loss_queue")
            score = None
            if pdr is not None and duty is not None and loss is not None:
                score = (pdr) + (1.0 - duty) + (1.0 - loss)

            # per_node_per_case row
            if (not is_excluded) or args.keep_excluded_in_percase:
                row: Dict[str, str] = {
                    "case_folder": case_folder,
                    "case_prefix": case_prefix,
                    "cp_duration_us": "" if cp_duration_us is None else str(cp_duration_us),
                    "cp_max_mult": "" if cp_max_mult is None else fmt(cp_max_mult, args.float_fmt),
                    "sf_mult": "" if sf_mult is None else fmt(sf_mult, args.float_fmt),
                    "exp_id": "" if exp_id is None else str(exp_id),
                    "node": node,
                    "excluded": "1" if is_excluded else "0",
                    "samples": "" if samples_f is None else str(int(samples_f)),
                }

                for base in metric_bases:
                    row[f"node_avg_{base}"] = fmt(node_metrics.get(base), args.float_fmt)

                for base in metric_bases:
                    row[f"case_weighted_avg_{base}"] = fmt(case_weighted.get(base), args.float_fmt)

                for base in metric_bases:
                    nv = node_metrics.get(base)
                    cv = case_weighted.get(base)
                    dv = (nv - cv) if (nv is not None and cv is not None) else None
                    row[f"delta_{base}_vs_case"] = fmt(dv, args.float_fmt)

                row["score"] = fmt(score, args.float_fmt)
                per_node_per_case_rows.append(row)

            # per_node_across_cases (exclude excluded nodes)
            if is_excluded:
                continue

            rec: Dict[str, Optional[float]] = {"case_folder": case_folder, "score": score}
            for base in metric_bases:
                rec[base] = node_metrics.get(base)
            node_cases.setdefault(node, []).append(rec)

        # NEW: build per-case aggregated row (across nodes)
        case_row: Dict[str, str] = {
            "case_folder": case_folder,
            "case_prefix": case_prefix,
            "cp_duration_us": "" if cp_duration_us is None else str(cp_duration_us),
            "cp_max_mult": "" if cp_max_mult is None else fmt(cp_max_mult, args.float_fmt),
            "sf_mult": "" if sf_mult is None else fmt(sf_mult, args.float_fmt),
            "exp_id": "" if exp_id is None else str(exp_id),
            "nodes_included": str(nodes_included),
            "nodes_excluded": str(nodes_excluded),
            "total_samples_included": str(total_samples_included),
        }

        # carry case weighted avgs
        for base in metric_bases:
            case_row[f"case_weighted_avg_{base}"] = fmt(case_weighted.get(base), args.float_fmt)

        # node-distribution stats across nodes
        for base in metric_bases:
            st = stats(per_case_metric_vals.get(base, []))
            case_row[f"nodes_{base}_mean"] = fmt(st["mean"], args.float_fmt)
            case_row[f"nodes_{base}_std"] = fmt(st["std"], args.float_fmt)
            case_row[f"nodes_{base}_p10"] = fmt(st["p10"], args.float_fmt)
            case_row[f"nodes_{base}_p50"] = fmt(st["p50"], args.float_fmt)
            case_row[f"nodes_{base}_p90"] = fmt(st["p90"], args.float_fmt)
            case_row[f"nodes_{base}_min"] = fmt(st["min"], args.float_fmt)
            case_row[f"nodes_{base}_max"] = fmt(st["max"], args.float_fmt)

            cv = case_weighted.get(base)
            dv = (st["mean"] - cv) if (st["mean"] is not None and cv is not None) else None
            case_row[f"delta_nodes_{base}_mean_vs_weighted"] = fmt(dv, args.float_fmt)

        per_case_rows.append(case_row)

    # --- per_node_per_case.csv ---
    per_case_out = os.path.join(args.outdir, "per_node_per_case.csv")
    per_case_header = (
        [
            "case_folder",
            "case_prefix",
            "cp_duration_us",
            "cp_max_mult",
            "sf_mult",
            "exp_id",
            "node",
            "excluded",
            "samples",
        ]
        + [f"node_avg_{b}" for b in metric_bases]
        + [f"case_weighted_avg_{b}" for b in metric_bases]
        + [f"delta_{b}_vs_case" for b in metric_bases]
        + ["score"]
    )
    with open(per_case_out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=per_case_header)
        w.writeheader()
        for r in per_node_per_case_rows:
            w.writerow(r)

    # --- per_node_across_cases.csv ---
    per_node_rows: List[Dict[str, str]] = []
    for node, recs in sorted(node_cases.items()):
        row: Dict[str, str] = {"node": node, "cases_seen": str(len(recs))}

        for base in metric_bases:
            vals = [r.get(base) for r in recs]
            st = stats(vals)
            row[f"{base}_mean"] = fmt(st["mean"], args.float_fmt)
            row[f"{base}_std"] = fmt(st["std"], args.float_fmt)
            row[f"{base}_p10"] = fmt(st["p10"], args.float_fmt)
            row[f"{base}_p50"] = fmt(st["p50"], args.float_fmt)
            row[f"{base}_p90"] = fmt(st["p90"], args.float_fmt)

        scored = [(r.get("score"), r.get("case_folder")) for r in recs if r.get("score") is not None]
        scored.sort(key=lambda x: x[0])
        row["best_case_by_score"] = (scored[-1][1] if scored else "") or ""
        row["worst_case_by_score"] = (scored[0][1] if scored else "") or ""
        per_node_rows.append(row)

    per_node_out = os.path.join(args.outdir, "per_node_across_cases.csv")
    per_node_header = list(per_node_rows[0].keys()) if per_node_rows else ["node", "cases_seen"]
    with open(per_node_out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=per_node_header)
        w.writeheader()
        for r in per_node_rows:
            w.writerow(r)

    # --- node_case_pareto.csv ---
    pareto_out = os.path.join(args.outdir, "node_case_pareto.csv")
    with open(pareto_out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["node", "rank", "case_folder", "score"])
        for node, recs in sorted(node_cases.items()):
            scored = [(r.get("score"), r.get("case_folder")) for r in recs if r.get("score") is not None]
            scored.sort(key=lambda x: x[0], reverse=True)
            for i, (sc, cf) in enumerate(scored[: max(0, args.topk)]):
                w.writerow([node, i + 1, cf or "", fmt(sc, args.float_fmt)])

    # --- NEW: per_case_all_nodes.csv ---
    per_case_all_nodes_out = os.path.join(args.outdir, "per_case_all_nodes.csv")

    per_case_all_nodes_header = (
        [
            "case_folder",
            "case_prefix",
            "cp_duration_us",
            "cp_max_mult",
            "sf_mult",
            "exp_id",
            "nodes_included",
            "nodes_excluded",
            "total_samples_included",
        ]
        + [f"case_weighted_avg_{b}" for b in metric_bases]
        + [f"nodes_{b}_mean" for b in metric_bases]
        + [f"nodes_{b}_std" for b in metric_bases]
        + [f"nodes_{b}_p10" for b in metric_bases]
        + [f"nodes_{b}_p50" for b in metric_bases]
        + [f"nodes_{b}_p90" for b in metric_bases]
        + [f"nodes_{b}_min" for b in metric_bases]
        + [f"nodes_{b}_max" for b in metric_bases]
        + [f"delta_nodes_{b}_mean_vs_weighted" for b in metric_bases]
    )

    with open(per_case_all_nodes_out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=per_case_all_nodes_header)
        w.writeheader()
        for r in per_case_rows:
            w.writerow(r)

    print("Done.")
    print("Case naming parser: <prefix>_CP<cp>_MAX<max>_SF<sf>_<exp_id>")
    print(f"- {per_case_out}")
    print(f"- {per_node_out}")
    print(f"- {pareto_out}")
    print(f"- {per_case_all_nodes_out}  (NEW)")
    print(f"Discovered metric columns in node_summary.csv: {len(metric_cols)}")
    print("  " + ", ".join(metric_cols))
    print(f"Excluded nodes: {sorted(exclude) if exclude else 'none'}")
    print(f"Excluded rows seen in node_summary.csv: {excluded_seen}")
    print(f"Input base: {os.path.abspath(args.in_base)}")


if __name__ == "__main__":
    main()
