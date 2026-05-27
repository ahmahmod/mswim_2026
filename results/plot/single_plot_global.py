#!/usr/bin/env python3

import argparse
import re
from pathlib import Path
from collections import defaultdict
from dataclasses import dataclass
from typing import Optional

import numpy as np
import matplotlib.pyplot as plt

RAW_FIELDS = [
    "iface", "t_ms",
    "wake_ms", "total_ms",
    "chan", "txp_dbm", "cca_th_dbm", "ed_dbm", "rssi_dbm",
    "cca_clear", "state",
    "tx_success", "tx_fail", "tx_busy", "tx_queue_drop",
]
EXPECTED_LEN = len(RAW_FIELDS)

MAC_PREFIX = "MAC_METRICS,"
DEFAULT_RECONF_PATTERNS = [
    r"\bgomach_reconf:\s*res\s*=\s*0\b",
]
RE_USE_TDMA = re.compile(r"\buse_tdma\s*=\s*(\d+)\b", re.IGNORECASE)
RE_SEMI = re.compile(r"^\s*(?P<ts>[^;]+);(?P<node>[^;]+);(?P<payload>.*)\s*$")
RE_SHORT_NODE = re.compile(r"^(?:m3-)?(\d+)$", re.IGNORECASE)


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


@dataclass
class DeltaSample:
    ts_unix: float
    d_succ: float
    d_fail: float
    d_busy: float
    d_qdrop: float
    d_wake: float
    d_total: float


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
            if len(found) > 1:
                print(f"[INFO] Multiple log files found in {p}; using: {found[0].name}")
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


def safe_div(a: float, b: float):
    if b == 0:
        return None
    return a / b


def normalize_node_id(token: str) -> str:
    token = token.strip()
    m = RE_SHORT_NODE.match(token)
    if not m:
        raise ValueError(f"Invalid node identifier: {token}. Use forms like 176 or m3-176")
    return f"m3-{int(m.group(1))}"


def parse_selected_nodes(tokens: list[str]) -> list[str]:
    if not tokens:
        raise ValueError("You must provide at least one node via --nodes")

    out = []
    seen = set()
    for token in tokens:
        node = normalize_node_id(token)
        if node in seen:
            raise ValueError(f"Duplicate node provided: {token}")
        seen.add(node)
        out.append(node)
    return out


def short_node_id(node: str) -> str:
    m = RE_SHORT_NODE.match(node)
    return m.group(1) if m else node


def filter_update_clusters(updates, cluster_window_s: float):
    if not updates or cluster_window_s <= 0:
        return sorted(updates, key=lambda x: x[0])
    ordered = sorted(updates, key=lambda x: x[0])
    kept = [ordered[0]]
    cluster_start = ordered[0][0]
    for item in ordered[1:]:
        ts_u = item[0]
        if (ts_u - cluster_start) >= cluster_window_s:
            kept.append(item)
            cluster_start = ts_u
    return kept


def moving_avg_ignore_nan(y: np.ndarray, n: int) -> np.ndarray:
    if n <= 1:
        return y.copy()
    ma = np.full_like(y, np.nan, dtype=float)
    valid = ~np.isnan(y)
    vals = np.where(valid, y, 0.0)
    csum = np.cumsum(vals)
    ccnt = np.cumsum(valid.astype(int))
    for i in range(len(y)):
        j0 = max(0, i - n + 1)
        s = csum[i] - (csum[j0 - 1] if j0 > 0 else 0.0)
        c = ccnt[i] - (ccnt[j0 - 1] if j0 > 0 else 0)
        if c > 0:
            ma[i] = s / c
    return ma


def infer_exp_basename(log_arg: Path, resolved_log: Path) -> str:
    p = log_arg.expanduser().resolve()
    if p.is_dir():
        base = p.name
    else:
        parent = p.parent
        if parent and parent.name and parent.name != "logs":
            base = parent.name
        else:
            base = resolved_log.stem
    return re.sub(r"_\d+$", "", base)


def load_log_data(log_input: Path, args):
    resolved_log = resolve_log_path(log_input)
    exp_basename = infer_exp_basename(log_input, resolved_log)
    reconf_patterns = args.reconf_regex[:] if args.reconf_regex else DEFAULT_RECONF_PATTERNS
    reconf_re = re.compile("|".join(f"(?:{p})" for p in reconf_patterns), re.IGNORECASE)

    samples_by_node: dict[str, list[MacSample]] = defaultdict(list)
    updates_by_node: dict[str, list[tuple[float, str]]] = defaultdict(list)
    all_first_ts = None

    with resolved_log.open("r", encoding="utf-8", errors="replace") as f:
        for idx, line in enumerate(f):
            parsed = parse_semicolon_line(line)
            if not parsed:
                continue
            ts_unix, node, payload = parsed
            if all_first_ts is None or ts_unix < all_first_ts:
                all_first_ts = ts_unix

            if reconf_re.search(payload):
                updates_by_node[node].append((ts_unix, payload.strip()))

            if not payload.startswith(MAC_PREFIX):
                continue
            items = [x.strip() for x in payload.split(",")]
            if not items or items[0] != "MAC_METRICS":
                continue

            metrics = items[1:]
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

    return {
        "input": log_input,
        "resolved_log": resolved_log,
        "basename": exp_basename,
        "samples_by_node": samples_by_node,
        "updates_by_node": updates_by_node,
        "all_first_ts": all_first_ts,
    }


def build_delta_samples(samples: list[MacSample]) -> list[DeltaSample]:
    if len(samples) < 2:
        return []

    samples = sorted(samples, key=lambda s: s.idx)
    out: list[DeltaSample] = []
    for i in range(1, len(samples)):
        a = samples[i - 1]
        b = samples[i]

        d_succ = b.tx_succ - a.tx_succ
        d_fail = b.tx_fail - a.tx_fail
        d_busy = b.tx_busy - a.tx_busy
        d_qdrop = b.tx_qdrop - a.tx_qdrop
        d_wake = b.wake_ms - a.wake_ms
        d_total = b.total_ms - a.total_ms

        if min(d_succ, d_fail, d_busy, d_qdrop) < 0:
            continue
        if d_total <= 0 or d_wake < 0:
            continue

        out.append(
            DeltaSample(
                ts_unix=b.ts_unix,
                d_succ=d_succ,
                d_fail=d_fail,
                d_busy=d_busy,
                d_qdrop=d_qdrop,
                d_wake=d_wake,
                d_total=d_total,
            )
        )
    return out


def bucket_key(ts_unix: float, t0: float, window_s: float) -> int:
    return int(np.floor((ts_unix - t0) / window_s + 1e-12))

def band_stats_ignore_nan_2d(arr: np.ndarray):
    mean = np.full(arr.shape[1], np.nan, dtype=float)
    std = np.full(arr.shape[1], np.nan, dtype=float)
    vmin = np.full(arr.shape[1], np.nan, dtype=float)
    vmax = np.full(arr.shape[1], np.nan, dtype=float)

    for j in range(arr.shape[1]):
        vals = arr[:, j]
        vals = vals[~np.isnan(vals)]
        if vals.size > 0:
            mean[j] = vals.mean()
            std[j] = vals.std()
            vmin[j] = vals.min()
            vmax[j] = vals.max()

    return mean, std, vmin, vmax


def build_global_series(data, nodes: list[str], window_s: float, ma_n: int):
    t0 = data["all_first_ts"]

    node_buckets: dict[str, dict[int, dict[str, float]]] = {}
    all_keys = set()

    for node in nodes:
        buckets: dict[int, dict[str, float]] = defaultdict(lambda: {
            "succ": 0.0,
            "fail": 0.0,
            "busy": 0.0,
            "qdrop": 0.0,
            "wake": 0.0,
            "total": 0.0,
        })

        for d in build_delta_samples(data["samples_by_node"].get(node, [])):
            k = bucket_key(d.ts_unix, t0, window_s)
            buckets[k]["succ"] += d.d_succ
            buckets[k]["fail"] += d.d_fail
            buckets[k]["busy"] += d.d_busy
            buckets[k]["qdrop"] += d.d_qdrop
            buckets[k]["wake"] += d.d_wake
            buckets[k]["total"] += d.d_total
            all_keys.add(k)

        node_buckets[node] = buckets

    if not all_keys:
        raise RuntimeError("No valid interval data found for the selected nodes")

    ordered_keys = sorted(all_keys)
    key_to_idx = {k: i for i, k in enumerate(ordered_keys)}
    x_s = np.array([(k + 1) * window_s for k in ordered_keys], dtype=float)

    node_pdr = np.full((len(nodes), len(ordered_keys)), np.nan, dtype=float)
    node_duty = np.full((len(nodes), len(ordered_keys)), np.nan, dtype=float)

    for ni, node in enumerate(nodes):
        for k, b in node_buckets[node].items():
            i = key_to_idx[k]

            den_pdr = b["succ"] + b["fail"] + b["busy"] + b["qdrop"]
            if den_pdr > 0:
                node_pdr[ni, i] = 100.0 * (b["succ"] / den_pdr)

            if b["total"] > 0:
                node_duty[ni, i] = 100.0 * (b["wake"] / b["total"])

    y_pdr_avg, y_pdr_std, y_pdr_min, y_pdr_max = band_stats_ignore_nan_2d(node_pdr)
    y_duty_avg, y_duty_std, y_duty_min, y_duty_max = band_stats_ignore_nan_2d(node_duty)

    return {
        "t0": t0,
        "x_s": x_s,
        "y_pdr": y_pdr_avg,
        "y_pdr_std": y_pdr_std,
        "y_pdr_min": y_pdr_min,
        "y_pdr_max": y_pdr_max,
        "y_pdr_ma": moving_avg_ignore_nan(y_pdr_avg, ma_n),
        "y_duty": y_duty_avg,
        "y_duty_std": y_duty_std,
        "y_duty_min": y_duty_min,
        "y_duty_max": y_duty_max,
        "y_duty_ma": moving_avg_ignore_nan(y_duty_avg, ma_n),
    }

def collect_global_updates(data, nodes: list[str], cluster_s: float):
    regular_updates = []
    tdma_updates = []

    for node in nodes:
        for ts_u, payload in data["updates_by_node"].get(node, []):
            m = RE_USE_TDMA.search(payload)
            use_tdma = bool(m and int(m.group(1)) == 1)
            if use_tdma:
                tdma_updates.append((ts_u, payload, None))
            else:
                regular_updates.append((ts_u, payload, node))

    regular_updates = sorted(regular_updates, key=lambda x: x[0])

    # Group regular updates that happen within the same cluster window and merge node IDs.
    merged_regular = []
    if regular_updates:
        if cluster_s <= 0:
            merged_regular = regular_updates
        else:
            cluster_start = regular_updates[0][0]
            cluster_payload = regular_updates[0][1]
            cluster_nodes = [regular_updates[0][2]]

            for ts_u, payload, node in regular_updates[1:]:
                if (ts_u - cluster_start) < cluster_s:
                    cluster_nodes.append(node)
                else:
                    uniq_nodes = sorted({n for n in cluster_nodes}, key=lambda n: int(short_node_id(n)))
                    merged_regular.append((cluster_start, cluster_payload, uniq_nodes))
                    cluster_start = ts_u
                    cluster_payload = payload
                    cluster_nodes = [node]

            uniq_nodes = sorted({n for n in cluster_nodes}, key=lambda n: int(short_node_id(n)))
            merged_regular.append((cluster_start, cluster_payload, uniq_nodes))

    # Collapse TDMA updates across nodes into one shared event per cluster.
    tdma_updates = filter_update_clusters(tdma_updates, cluster_s) if cluster_s > 0 else sorted(tdma_updates, key=lambda x: x[0])

    return sorted(merged_regular + tdma_updates, key=lambda x: x[0])


def draw_updates(ax, updates, t0, annotate_updates: bool):
    if not updates:
        return

    y0, y1 = ax.get_ylim()
    y_text = y0 + 0.5 * (y1 - y0)

    for ts_u, payload, node in sorted(updates, key=lambda x: x[0]):
        x = ts_u - t0
        m = RE_USE_TDMA.search(payload)
        use_tdma = bool(m and int(m.group(1)) == 1)
        line_style = "--" if use_tdma else "-"
        color = "green" if use_tdma else "black"
        linewidth = 2.0 if use_tdma else 0.5
        
        if use_tdma:
            label = "update tdma (all)"
        else:
            if isinstance(node, list):
                ids_list = [short_node_id(n) for n in node]
                if len(node) > 40:
                    ids = "update (all)"
                elif len(node) > 10:
                    mid = (len(ids_list) + 1) // 2
                    line1 = ", ".join(ids_list[:mid])
                    line2 = ", ".join(ids_list[mid:])
                    label = f"update ({line1})\n({line2})"
                else:
                    ids = ", ".join(ids_list)
                    label = f"update ({ids})"
            else:
                ids = short_node_id(node)
                label = f"update ({ids})"
        
        ax.axvline(x, color=color, linestyle=line_style, linewidth=linewidth, alpha=0.9)
        
        if not annotate_updates:
            continue
        ax.text(
            x,
            y_text,
            label,
            rotation=90,
            va="center",
            ha="center",
            fontsize=4.5,
            color="black",
            clip_on=True,
            bbox=dict(facecolor="white", edgecolor="none", alpha=1.0, pad=0.35),
        )


def configure_axes(ax, ylabel: str, ylim=None):
    ax.set_ylabel(ylabel, fontsize=15)
    if ylim is not None:
        ax.set_ylim(*ylim)


def plot_global_figure(data, nodes, args):
    series = build_global_series(data, nodes, window_s=float(args.window_s), ma_n=args.ma_n)
    updates = collect_global_updates(data, nodes, cluster_s=float(args.update_cluster_s))

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(12, 5), sharex=True,
        gridspec_kw={"hspace": 0.08}
    )

    configure_axes(ax1, "PDR (%)", ylim=(30, 105))
    configure_axes(ax2, "Duty cycle (%)", ylim=(0, 70))
    ax2.set_xlabel("Time (s)", fontsize=15)

    p1, = ax1.plot(
        series["x_s"], series["y_pdr"],
        linewidth=2.0, marker="o", markersize=4.5,
        # label="Average PDR"
    )

    if args.shade_mode == "std":
        pdr_low = np.clip(series["y_pdr"] - series["y_pdr_std"], 0, 100)
        pdr_high = np.clip(series["y_pdr"] + series["y_pdr_std"], 0, 100)
        pdr_band_label = "PDR ±1 std"
    else:
        pdr_low = np.clip(series["y_pdr_min"], 0, 100)
        pdr_high = np.clip(series["y_pdr_max"], 0, 100)
        pdr_band_label = "PDR min-max"

    ax1.fill_between(
        series["x_s"], pdr_low, pdr_high,
        alpha=0.20, color=p1.get_color()
    )

    p2, = ax2.plot(
        series["x_s"], series["y_duty"],
        linewidth=2.0, marker="o", markersize=4.5,
        # label="Average duty cycle"
    )

    if args.shade_mode == "std":
        duty_low = np.clip(series["y_duty"] - series["y_duty_std"], 0, 100)
        duty_high = np.clip(series["y_duty"] + series["y_duty_std"], 0, 100)
        duty_band_label = "Duty ±1 std"
    else:
        duty_low = np.clip(series["y_duty_min"], 0, 100)
        duty_high = np.clip(series["y_duty_max"], 0, 100)
        duty_band_label = "Duty min-max"

    ax2.fill_between(
        series["x_s"], duty_low, duty_high,
        alpha=0.20, color=p2.get_color()
    )

    ax1.grid(True, linestyle=":", alpha=0.7)
    ax2.grid(True, linestyle=":", alpha=0.7)

    if args.show_ma:
        ax1.plot(series["x_s"], series["y_pdr_ma"], linewidth=2.8, alpha=0.9, label="Global PDR MA")
        ax2.plot(series["x_s"], series["y_duty_ma"], linewidth=2.8, alpha=0.9, label="Global duty MA")

    if args.pdr_target is not None:
        ax1.axhline(args.pdr_target, color="red", linestyle=(0, (5, 3)), linewidth=1.2, label=f"PDR target = {args.pdr_target:g}%")
    if args.duty_target is not None:
        ax2.axhline(args.duty_target, color="red", linestyle=(0, (5, 3)), linewidth=1.2, label=f"Duty target = {args.duty_target:g}%")

    annotate_updates = args.annot_updates and (not args.no_annot)
    draw_updates(ax1, updates, series["t0"], annotate_updates)
    draw_updates(ax2, updates, series["t0"], annotate_updates)

    ax1.legend(loc="best", frameon=True, fontsize=12)
    ax2.legend(loc="best", frameon=True, fontsize=12)
    fig.subplots_adjust(left=0.12, right=0.95, top=0.94, bottom=0.12, hspace=0.12)
    return fig


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--shade-mode",
        choices=["std", "minmax"],
        default="std",
        help="Shaded band type around the average curve: std for mean±std, minmax for min-to-max",
    )
    ap.add_argument("--log", required=True, type=Path, help="Log file or directory containing one log")
    ap.add_argument(
        "--nodes",
        nargs="+",
        default=None,
        help="Optional node IDs to aggregate. If omitted, all nodes found in the log are used. Use short IDs like 176 166 153 or full IDs like m3-176",
    )
    ap.add_argument(
        "--save-subdir",
        default="single_log_global",
        type=str,
        help="Subfolder under plots/ where the figure will be saved",
    )
    ap.add_argument("--ma-n", type=int, default=10, help="Moving average window used when --show-ma is enabled")
    ap.add_argument("--show-ma", action="store_true", help="Also draw moving-average curves")
    ap.add_argument("--reconf-regex", action="append", default=[], help="Regex to detect update lines")
    ap.add_argument("--annot-updates", action="store_true", help="Show update annotations. If omitted, only update vertical lines are drawn. Regular updates use update (NODE_ID); TDMA uses update tdma (all)")
    ap.add_argument("--no-annot", action="store_true", help="Legacy override to disable update text annotations")
    ap.add_argument("--pdr-target", type=float, default=70.0, help="Horizontal PDR target in percent")
    ap.add_argument("--duty-target", type=float, default=None, help="Horizontal duty target in percent")
    ap.add_argument("--window-s", type=float, default=30.0, help="Window size in seconds used to aggregate all nodes")
    ap.add_argument(
        "--update-cluster-s",
        type=float,
        default=30.0,
        help="Cluster window in seconds used to merge regular updates from multiple nodes into one label and to collapse simultaneous TDMA updates across nodes",
    )
    args = ap.parse_args()

    data = load_log_data(args.log, args)

    if args.nodes:
        selected_nodes = parse_selected_nodes(args.nodes)
    else:
        selected_nodes = sorted(data["samples_by_node"].keys(), key=lambda n: int(short_node_id(n)))

    print(f"[INFO] Using log file: {data['resolved_log']}")
    print(f"[INFO] Experiment basename: {data['basename']}")
    print(f"[INFO] Selected nodes: {selected_nodes}")

    save_root = Path("plots") / args.save_subdir
    save_root.mkdir(parents=True, exist_ok=True)
    out_base = "scaled_random_global"

    fig = plot_global_figure(data, selected_nodes, args)
    out_png = save_root / f"{out_base}.png"
    out_pdf = save_root / f"{out_base}.pdf"
    fig.savefig(out_png, dpi=200, bbox_inches="tight", pad_inches=0.14)
    fig.savefig(out_pdf, bbox_inches="tight", pad_inches=0.08)
    plt.close(fig)

    print(f"[OK] Global figure (PNG): {out_png}")
    print(f"[OK] Global figure (PDF): {out_pdf}")


if __name__ == "__main__":
    main()
