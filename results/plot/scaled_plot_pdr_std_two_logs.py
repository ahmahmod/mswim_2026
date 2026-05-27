#!/usr/bin/env python3

import argparse
import re
from pathlib import Path
from collections import defaultdict
from dataclasses import dataclass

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
    r"^gomach_reconf\s+\d+\s+\d+\s+\d+\s+\d+\s+\d+\s*$",
]

RE_USE_TDMA = re.compile(r"\buse_tdma\s*=\s*(\d+)\b", re.IGNORECASE)
RE_GOMACH_CMD = re.compile(
    r"^gomach_reconf\s+\d+\s+\d+\s+\d+\s+\d+\s+(?P<use_tdma>\d+)\s*$",
    re.IGNORECASE,
)
def is_tdma_update(payload: str) -> bool:
    """
    Detect TDMA updates in both formats:

    1) Result format:
       gomach_reconf: res=0 (... use_tdma=1)

    2) Command format:
       gomach_reconf CP SF CP_MAX MAX_ALLOC USE_TDMA
    """
    m = RE_USE_TDMA.search(payload)
    if m:
        return int(m.group(1)) == 1

    m = RE_GOMACH_CMD.search(payload.strip())
    if m:
        return int(m.group("use_tdma")) == 1

    return False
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

    node = m.group("node").strip()
    payload = m.group("payload").strip()

    return ts_unix, node, payload


def to_float(x: str):
    try:
        return float(x)
    except Exception:
        return None


def normalize_node_id(token: str) -> str:
    token = token.strip()
    m = RE_SHORT_NODE.match(token)

    if not m:
        raise ValueError(
            f"Invalid node identifier: {token}. "
            f"Use forms like 95 or m3-95."
        )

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
    reconf_re = re.compile(
        "|".join(f"(?:{p})" for p in reconf_patterns),
        re.IGNORECASE,
    )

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

    if all_first_ts is None:
        raise RuntimeError(f"No valid timestamped lines found in log: {resolved_log}")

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


def build_pdr_series(data, nodes: list[str], window_s: float, ma_n: int):
    t0 = data["all_first_ts"]

    node_buckets: dict[str, dict[int, dict[str, float]]] = {}
    all_keys = set()

    for node in nodes:
        buckets: dict[int, dict[str, float]] = defaultdict(
            lambda: {
                "succ": 0.0,
                "fail": 0.0,
                "busy": 0.0,
                "qdrop": 0.0,
            }
        )

        for d in build_delta_samples(data["samples_by_node"].get(node, [])):
            k = bucket_key(d.ts_unix, t0, window_s)

            buckets[k]["succ"] += d.d_succ
            buckets[k]["fail"] += d.d_fail
            buckets[k]["busy"] += d.d_busy
            buckets[k]["qdrop"] += d.d_qdrop

            all_keys.add(k)

        node_buckets[node] = buckets

    if not all_keys:
        raise RuntimeError("No valid interval data found for the selected nodes")

    ordered_keys = sorted(all_keys)
    key_to_idx = {k: i for i, k in enumerate(ordered_keys)}

    x_s = np.array([(k + 1) * window_s for k in ordered_keys], dtype=float)

    node_pdr = np.full((len(nodes), len(ordered_keys)), np.nan, dtype=float)

    for ni, node in enumerate(nodes):
        for k, b in node_buckets[node].items():
            i = key_to_idx[k]

            den_pdr = b["succ"] + b["fail"] + b["busy"] + b["qdrop"]

            if den_pdr > 0:
                node_pdr[ni, i] = 100.0 * (b["succ"] / den_pdr)

    y_pdr_avg, y_pdr_std, y_pdr_min, y_pdr_max = band_stats_ignore_nan_2d(node_pdr)

    return {
        "t0": t0,
        "x_s": x_s,
        "node_pdr": node_pdr,
        "y_pdr": y_pdr_avg,
        "y_pdr_std": y_pdr_std,
        "y_pdr_min": y_pdr_min,
        "y_pdr_max": y_pdr_max,
        "y_pdr_ma": moving_avg_ignore_nan(y_pdr_avg, ma_n),
    }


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


def collect_global_updates(
    data,
    nodes: list[str],
    cluster_s: float,
    count_all_update_nodes: bool = True,
):
    regular_updates = []
    tdma_updates = []

    if count_all_update_nodes:
        update_nodes = sorted(
            data["updates_by_node"].keys(),
            key=lambda n: int(short_node_id(n)),
        )
    else:
        update_nodes = nodes

    for node in update_nodes:
        for ts_u, payload in data["updates_by_node"].get(node, []):
            use_tdma = is_tdma_update(payload)

            if use_tdma:
                # Keep TDMA as a special global update.
                # node=None is important: draw_updates() will count it as total_nodes.
                tdma_updates.append((ts_u, payload, None))
            else:
                regular_updates.append((ts_u, payload, node))

    regular_updates = sorted(regular_updates, key=lambda x: x[0])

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
                    uniq_nodes = sorted(
                        {n for n in cluster_nodes},
                        key=lambda n: int(short_node_id(n)),
                    )
                    merged_regular.append((cluster_start, cluster_payload, uniq_nodes))

                    cluster_start = ts_u
                    cluster_payload = payload
                    cluster_nodes = [node]

            uniq_nodes = sorted(
                {n for n in cluster_nodes},
                key=lambda n: int(short_node_id(n)),
            )
            merged_regular.append((cluster_start, cluster_payload, uniq_nodes))

    if cluster_s > 0:
        tdma_updates = filter_update_clusters(tdma_updates, cluster_s)
    else:
        tdma_updates = sorted(tdma_updates, key=lambda x: x[0])

    return sorted(merged_regular + tdma_updates, key=lambda x: x[0])


# def make_update_label(payload: str, node):
#     m = RE_USE_TDMA.search(payload)
#     use_tdma = bool(m and int(m.group(1)) == 1)

#     if use_tdma:
#         return "update tdma"

#     if isinstance(node, list):
#         ids_list = [short_node_id(n) for n in node]

#         if len(ids_list) > 10:
#             return "update"

#         return "update (" + ", ".join(ids_list) + ")"

#     return f"update ({short_node_id(node)})"

# def draw_updates(ax, updates, t0, annotate_updates: bool):
#     if not updates:
#         return

#     y0, y1 = ax.get_ylim()
#     y_text = y0 + 0.2 * (y1 - y0)

#     for ts_u, payload, node in sorted(updates, key=lambda x: x[0]):
#         x = ts_u - t0
#         m = RE_USE_TDMA.search(payload)
#         use_tdma = bool(m and int(m.group(1)) == 1)
#         line_style = "--" if use_tdma else "-"

#         color = "#62C984" if use_tdma else "#0a93ac"  # Use the same color for both, but different line styles
#         size = 9

#         if use_tdma:
#             label = "Enable TDMA"
#         else:
#             if isinstance(node, list):
#                 ids_list = [short_node_id(n) for n in node]
#                 if len(node) >= 43:
#                     label = f"all nodes"
#                 else:
#                     ids = ", ".join(ids_list)
#                     label = f"{len(ids_list)} nodes"
#             else:
#                 ids = short_node_id(node)
#                 label = f"{ids}"

#         ax.axvline(x, color=color, linestyle=line_style, linewidth=0.5, alpha=0.9)
#         if not annotate_updates:
#             continue

#         ax.text(
#             x,
#             y_text,
#             label,
#             rotation=90,
#             va="center",
#             ha="center",
#             fontsize=size,
#             color=color,
#             clip_on=True,
#             bbox=dict(facecolor="white", edgecolor="none", alpha=1.0, pad=0.35),
#         )

def get_update_node_count(node, total_nodes: int):
    """
    Return the number of updated nodes.

    - node is a list when several regular updates are clustered.
    - node is a single node name for one-node updates.
    - node is None for TDMA updates collapsed across nodes, so we use total_nodes.
    """
    if node is None:
        return total_nodes

    if isinstance(node, list):
        return len(node)

    return 1


def draw_updates(ax, updates, t0, annotate_updates: bool, total_nodes: int):
    """
    Draw update vertical lines and return top-axis tick positions/labels.

    The line labels are NOT written inside the plot anymore.
    Instead, if annotate_updates=True, this function returns:
        - x positions of updates
        - labels containing the number of updated nodes
        - label colors
    """
    tick_positions = []
    tick_labels = []
    tick_colors = []

    if not updates:
        return tick_positions, tick_labels, tick_colors

    for ts_u, payload, node in sorted(updates, key=lambda x: x[0]):
        x = ts_u - t0

        use_tdma = is_tdma_update(payload)

        line_style = "--" if use_tdma else "-"
        color = "#62C984" if use_tdma else "#0a93ac"

        ax.axvline(
            x,
            color=color,
            linestyle=line_style,
            linewidth=0.5,
            alpha=0.9,
        )

        if annotate_updates:
            n_updated = get_update_node_count(node, total_nodes)

            tick_positions.append(x)
            tick_labels.append(str(n_updated))
            tick_colors.append(color)

    return tick_positions, tick_labels, tick_colors


def add_update_top_axis(ax, tick_positions, tick_labels, tick_colors):
    """
    Add a top x-axis showing the number of updated nodes at each update time.
    """
    if not tick_positions:
        return None

    ax_top = ax.twiny()
    ax_top.set_xlim(ax.get_xlim())

    ax_top.set_xticks(tick_positions)
    ax_top.set_xticklabels(
        tick_labels,
        rotation=0,
        ha="center",
        va="bottom",
        fontsize=8,
    )

    ax_top.set_xlabel("# Updated nodes", fontsize=12, labelpad=8)
    ax_top.tick_params(axis="x", length=3, pad=2)
    ax_top.grid(False)

    for tick_label, color in zip(ax_top.get_xticklabels(), tick_colors):
        tick_label.set_color(color)

    return ax_top

def configure_axes(ax, args):
    ax.set_ylabel("PDR (%)", fontsize=15)
    ax.set_xlabel("Time (s)", fontsize=15)
    ax.set_ylim(args.ylim[0], args.ylim[1])
    ax.grid(True, linestyle=":", alpha=0.7)


def plot_two_logs(data1, data2, nodes, args):
    series1 = build_pdr_series(
        data1,
        nodes,
        window_s=float(args.window_s),
        ma_n=args.ma_n,
    )

    series2 = build_pdr_series(
        data2,
        nodes,
        window_s=float(args.window_s),
        ma_n=args.ma_n,
    )

    updates1 = collect_global_updates(
        data1,
        nodes,
        cluster_s=float(args.update_cluster_s),
        count_all_update_nodes=True,
    )

    updates2 = collect_global_updates(
        data2,
        nodes,
        cluster_s=float(args.update_cluster_s),
        count_all_update_nodes=True,
    )

    fig, ax = plt.subplots(
        1,
        1,
        figsize=(12, 3.4),
    )

    configure_axes(ax, args)

    label1 = args.label1
    label2 = args.label2

    p1, = ax.plot(
        series1["x_s"],
        series1["y_pdr"],
        linewidth=2.2,
        marker="o",
        markersize=4.0,
        linestyle="-",
        label=label1,
        color="#4c72b0",  # Use a distinct color for the first log
    )

    p2, = ax.plot(
        series2["x_s"],
        series2["y_pdr"],
        linewidth=1.2,
        marker="s",
        markersize=4.0,
        linestyle="--",
        label=label2,
        color="#e4a46c",  # Use a different color for the second log
    )

    pdr1_low = np.clip(series1["y_pdr"] - series1["y_pdr_std"], 0, 100)
    pdr1_high = np.clip(series1["y_pdr"] + series1["y_pdr_std"], 0, 100)

    pdr2_low = np.clip(series2["y_pdr"] - series2["y_pdr_std"], 0, 100)
    pdr2_high = np.clip(series2["y_pdr"] + series2["y_pdr_std"], 0, 100)

    ax.fill_between(
        series1["x_s"],
        pdr1_low,
        pdr1_high,
        alpha=0.18,
        color=p1.get_color(),
        # label=f"{label1} ± std",
    )

    ax.fill_between(
        series2["x_s"],
        pdr2_low,
        pdr2_high,
        alpha=0.18,
        color=p2.get_color(),
        # label=f"{label2} ± std",
    )

    if args.show_ma:
        ax.plot(
            series1["x_s"],
            series1["y_pdr_ma"],
            linewidth=2.8,
            alpha=0.9,
            linestyle="-",
            color=p1.get_color(),
            label=f"{label1} MA",
        )

        ax.plot(
            series2["x_s"],
            series2["y_pdr_ma"],
            linewidth=2.8,
            alpha=0.9,
            linestyle="--",
            color=p2.get_color(),
            label=f"{label2} MA",
        )

    if args.pdr_target is not None:
        ax.axhline(
            args.pdr_target,
            color="black",
            linestyle=(0, (5, 3)),
            linewidth=1.2,
            label=f"PDR target = {args.pdr_target:g}%",
        )

    if args.draw_updates:
        annotate_updates = args.annot_updates

        tick_positions = []
        tick_labels = []
        tick_colors = []

        pos1, lab1, col1 = draw_updates(
            ax,
            updates1,
            series1["t0"],
            annotate_updates,
            total_nodes=len(nodes),
        )

        pos2, lab2, col2 = draw_updates(
            ax,
            updates2,
            series2["t0"],
            annotate_updates,
            total_nodes=len(nodes),
        )

        tick_positions.extend(pos1)
        tick_positions.extend(pos2)

        tick_labels.extend(lab1)
        tick_labels.extend(lab2)

        tick_colors.extend(col1)
        tick_colors.extend(col2)

        add_update_top_axis(
            ax,
            tick_positions,
            tick_labels,
            tick_colors,
        )

    ax.legend(loc="best", frameon=True, fontsize=10)

    fig.subplots_adjust(
        left=0.10,
        right=0.97,
        top=0.92,
        bottom=0.18,
    )

    return fig


def main():
    ap = argparse.ArgumentParser()

    ap.add_argument("--log1", required=True, type=Path, help="First log file or directory")
    ap.add_argument("--log2", required=True, type=Path, help="Second log file or directory")

    ap.add_argument(
        "--label1",
        default="Log 1",
        type=str,
        help="Legend label for the first log",
    )

    ap.add_argument(
        "--label2",
        default="Log 2",
        type=str,
        help="Legend label for the second log",
    )

    ap.add_argument(
        "--nodes",
        nargs="+",
        default=None,
        help=(
            "Optional node IDs to aggregate. "
            "If omitted, common nodes found in both logs are used. "
            "Use short IDs like 95 96 97 or full IDs like m3-95."
        ),
    )

    ap.add_argument(
        "--save-subdir",
        default="scaled",
        type=str,
        help="Subfolder under plots/ where the figure will be saved",
    )

    ap.add_argument(
        "--out-base",
        default="scaled",
        type=str,
        help="Output file basename without extension",
    )

    ap.add_argument(
        "--window-s",
        type=float,
        default=30.0,
        help="Window size in seconds used to aggregate samples",
    )

    ap.add_argument(
        "--ma-n",
        type=int,
        default=10,
        help="Moving average window used when --show-ma is enabled",
    )

    ap.add_argument(
        "--show-ma",
        action="store_true",
        help="Also draw moving-average PDR curves",
    )

    ap.add_argument(
        "--pdr-target",
        type=float,
        default=70.0,
        help="Horizontal PDR target in percent. Use --pdr-target -1 to disable.",
    )

    ap.add_argument(
        "--ylim",
        nargs=2,
        type=float,
        default=[30.0, 105.0],
        metavar=("YMIN", "YMAX"),
        help="Y-axis limits for PDR plot",
    )

    ap.add_argument(
        "--draw-updates",
        action="store_true",
        help="Draw update vertical lines for both logs",
    )

    ap.add_argument(
        "--annot-updates",
        action="store_true",
        help="Add text labels to update vertical lines",
    )

    ap.add_argument(
        "--update-cluster-s",
        type=float,
        default=30.0,
        help=(
            "Cluster window in seconds used to merge update events. "
            "Use 0 to disable clustering."
        ),
    )

    ap.add_argument(
        "--reconf-regex",
        action="append",
        default=[],
        help=(
            "Regex to detect update lines. "
            "Can be repeated. Default detects successful gomach_reconf lines."
        ),
    )

    args = ap.parse_args()

    if args.pdr_target is not None and args.pdr_target < 0:
        args.pdr_target = None

    data1 = load_log_data(args.log1, args)
    data2 = load_log_data(args.log2, args)

    if args.nodes:
        selected_nodes = parse_selected_nodes(args.nodes)
    else:
        nodes1 = set(data1["samples_by_node"].keys())
        nodes2 = set(data2["samples_by_node"].keys())
        common_nodes = nodes1 & nodes2

        if not common_nodes:
            raise RuntimeError("No common nodes found between the two logs")

        selected_nodes = sorted(
            common_nodes,
            key=lambda n: int(short_node_id(n)),
        )

    print(f"[INFO] Log 1 file: {data1['resolved_log']}")
    print(f"[INFO] Log 2 file: {data2['resolved_log']}")
    print(f"[INFO] Log 1 basename: {data1['basename']}")
    print(f"[INFO] Log 2 basename: {data2['basename']}")
    print(f"[INFO] Selected nodes: {selected_nodes}")

    save_root = Path("plots") / args.save_subdir
    save_root.mkdir(parents=True, exist_ok=True)

    fig = plot_two_logs(data1, data2, selected_nodes, args)

    out_png = save_root / f"{args.out_base}.png"
    out_pdf = save_root / f"{args.out_base}.pdf"

    fig.savefig(out_png, dpi=200, bbox_inches="tight", pad_inches=0.12)
    fig.savefig(out_pdf, bbox_inches="tight", pad_inches=0.08)

    plt.close(fig)

    print(f"[OK] PDR comparison figure PNG: {out_png}")
    print(f"[OK] PDR comparison figure PDF: {out_pdf}")


if __name__ == "__main__":
    main()