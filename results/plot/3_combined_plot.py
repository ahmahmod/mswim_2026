#!/usr/bin/env python3


import argparse
import re
from pathlib import Path
from collections import defaultdict
from dataclasses import dataclass

import numpy as np
import matplotlib.pyplot as plt
from matplotlib.gridspec import GridSpec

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
RE_CFG_US = re.compile(r"\b(cp|sf|cp_max)\s*=\s*(\d+)\b", re.IGNORECASE)

NODE_LABELS = {
    "m3-176": "Root",
    "m3-166": "Parent",
    "m3-153": "A",
    "m3-156": "B",
    "m3-157": "C",
    "m3-159": "D",
    "m3-160": "E",
}
LABEL_TO_NODE = {v: k for k, v in NODE_LABELS.items()}
FIXED_NODES = ["m3-176", "m3-166"]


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
class IntervalMetrics:
    t_unix: float
    pdr: float | None
    duty: float | None
    wake_ms: float | None
    total_ms: float | None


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


def build_interval_metrics(samples: list[MacSample]) -> list[IntervalMetrics]:
    if len(samples) < 2:
        return []

    out: list[IntervalMetrics] = []

    for i in range(1, len(samples)):
        a = samples[i - 1]
        b = samples[i]

        d_succ = b.tx_succ - a.tx_succ
        d_fail = b.tx_fail - a.tx_fail
        d_busy = b.tx_busy - a.tx_busy
        d_qdrop = b.tx_qdrop - a.tx_qdrop

        d_wake = b.wake_ms - a.wake_ms
        d_total = b.total_ms - a.total_ms

        if (d_succ < 0) or (d_fail < 0) or (d_busy < 0) or (d_qdrop < 0):
            pdr = None
        else:
            den = d_succ + d_fail + d_busy + d_qdrop
            pdr = safe_div(d_succ, den) if den > 0 else None

        if (d_wake < 0) or (d_total <= 0):
            duty = None
            wake_ms = None
            total_ms = None
        else:
            duty = safe_div(d_wake, d_total)
            wake_ms = d_wake
            total_ms = d_total

        out.append(
            IntervalMetrics(
                t_unix=b.ts_unix,
                pdr=pdr,
                duty=duty,
                wake_ms=wake_ms,
                total_ms=total_ms,
            )
        )
    return out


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


def extract_update_label(payload: str) -> str:
    m_tdma = RE_USE_TDMA.search(payload)
    use_tdma = bool(m_tdma and int(m_tdma.group(1)) == 1)
    return "Update (TDMA)" if use_tdma else "Update"


def filter_update_clusters(updates: list[tuple[float, str]], cluster_window_s: float) -> list[tuple[float, str]]:
    if not updates or cluster_window_s <= 0:
        return sorted(updates, key=lambda x: x[0])
    ordered = sorted(updates, key=lambda x: x[0])
    kept = [ordered[0]]
    cluster_start = ordered[0][0]
    for ts_u, payload in ordered[1:]:
        if (ts_u - cluster_start) >= cluster_window_s:
            kept.append((ts_u, payload))
            cluster_start = ts_u
    return kept


def parse_selected_leaf_nodes(selected_labels):
    allowed = {"A", "B", "C", "D", "E"}
    if selected_labels is None:
        selected_labels = ["A", "B"]
    labels = [x.strip().upper() for x in selected_labels if x.strip()]
    if len(labels) == 0:
        return []
    bad = [x for x in labels if x not in allowed]
    if bad:
        raise ValueError(f"Invalid leaf label(s): {bad}. Allowed: A,B,C,D,E")
    if len(set(labels)) != len(labels):
        raise ValueError("Duplicate leaf labels are not allowed")
    return [LABEL_TO_NODE[x] for x in labels]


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


def compute_plot_series(samples, all_first_ts, args):
    if len(samples) < 2:
        return None
    samples = sorted(samples, key=lambda s: s.idx)
    intervals = build_interval_metrics(samples)
    if len(intervals) < args.min_points:
        return None

    t0 = all_first_ts if (args.global_t0 and all_first_ts is not None) else intervals[0].t_unix
    x_s = np.array([(it.t_unix - t0) for it in intervals], dtype=float)

    y_pdr = np.array([(it.pdr * 100.0) if it.pdr is not None else np.nan for it in intervals], dtype=float)
    y_pdr_ma = moving_avg_ignore_nan(y_pdr, args.ma_n)

    y_duty = np.array([(it.duty * 100.0) if it.duty is not None else np.nan for it in intervals], dtype=float)
    y_duty_ma = moving_avg_ignore_nan(y_duty, args.ma_n)

    y_wake = np.array([it.wake_ms if it.wake_ms is not None else np.nan for it in intervals], dtype=float)
    y_wake_ma = moving_avg_ignore_nan(y_wake, args.ma_n)

    y_total = np.array([it.total_ms if it.total_ms is not None else np.nan for it in intervals], dtype=float)
    y_total_ma = moving_avg_ignore_nan(y_total, args.ma_n)

    return {
        "t0": t0,
        "x_s": x_s,
        "y_pdr": y_pdr,
        "y_pdr_ma": y_pdr_ma,
        "y_duty": y_duty,
        "y_duty_ma": y_duty_ma,
        "y_wake": y_wake,
        "y_wake_ma": y_wake_ma,
        "y_total": y_total,
        "y_total_ma": y_total_ma,
    }


def draw_updates(ax, updates, t0, args):
    if not updates:
        return
    for ts_u, payload in sorted(updates, key=lambda x: x[0]):
        x = ts_u - t0

        m_tdma = RE_USE_TDMA.search(payload)
        use_tdma = bool(m_tdma and int(m_tdma.group(1)) == 1)

        line_color = "green" if use_tdma else "#740606"
        line_style = "--" if use_tdma else "-"
        label = "update (tdma)" if use_tdma else "update"

        ax.axvline(x, linewidth=1.5, color=line_color, linestyle=line_style)

        if args.no_annot:
            continue

        y0, y1 = ax.get_ylim()
        y_mid = 0.02 * (y0 + y1) if use_tdma else 0.35 * (y0 + y1)

        ax.text(
            x, y_mid, label,
            rotation=90,
            va="bottom" if use_tdma else "center",
            ha="center",
            fontsize=14.5,
            color=line_color,
            clip_on=True,
            bbox=dict(facecolor="white", edgecolor="none", alpha=1.0, pad=0.8),

        )

def draw_metric_plot(ax, x_s, y, y_ma, updates, t0, args, title,
                     ylabel, series_label, ma_label,
                     ylim=None, target=None, target_label=None, 
                     target_color="#000000",
                     show_legend=True):
    ax.plot(x_s, y, marker=".", markersize=7, 
            linewidth=1.0, label=series_label, color="#0A087E")
    ax.plot(x_s, y_ma, linewidth=4, label=ma_label, color ="#e4a46c")

    if target is not None:
        ax.axhline(target, linestyle="--", linewidth=1.5, 
                   color=target_color, label=target_label)

    if ylim is not None:
        ax.set_ylim(*ylim)

    draw_updates(ax, updates, t0, args)

    ax.set_title(title, fontsize=15.3)
    # ax.set_xlabel("Time (s)", fontsize=14)
    # ax.set_ylabel(ylabel, fontsize=14)
    # ax.grid(True, which="both", axis="both")
    if show_legend:
        ax.legend(loc="best", fontsize=14, frameon=True)

def compute_time_below_target(x_s: np.ndarray, y_ma: np.ndarray, target: float) -> float:
    """
    Return the total time in seconds during which the moving-average series
    stays below the given target.
    """
    if x_s is None or y_ma is None or len(x_s) == 0 or len(y_ma) == 0:
        return 0.0

    # Duration represented by each point:
    # first point covers [0, x_s[0]], then each next point covers [x_s[i-1], x_s[i]]
    dt = np.diff(np.r_[0.0, x_s])

    mask = (~np.isnan(y_ma)) & (y_ma < target)
    return float(np.sum(dt[mask]))

def compute_time_below_target_continuous(x_s: np.ndarray, y_ma: np.ndarray, target: float) -> float:
    """
    Return the total time in seconds during which the moving-average curve
    stays below the given target, assuming linear interpolation between points.
    """
    if x_s is None or y_ma is None or len(x_s) < 2 or len(y_ma) < 2:
        return 0.0

    total_below = 0.0

    for i in range(1, len(x_s)):
        x0, x1 = float(x_s[i - 1]), float(x_s[i])
        y0, y1 = float(y_ma[i - 1]), float(y_ma[i])

        if np.isnan(y0) or np.isnan(y1):
            continue
        if x1 <= x0:
            continue

        # Entire segment below target
        if y0 < target and y1 < target:
            total_below += (x1 - x0)

        # Entire segment above or on target
        elif y0 >= target and y1 >= target:
            continue

        # Segment crosses the target once: find crossing by linear interpolation
        else:
            x_cross = x0 + (target - y0) * (x1 - x0) / (y1 - y0)

            if y0 < target and y1 >= target:
                total_below += (x_cross - x0)
            elif y0 >= target and y1 < target:
                total_below += (x1 - x_cross)

    return total_below

def load_log_data(log_input: Path, args):
    resolved_log = resolve_log_path(log_input)
    exp_basename = infer_exp_basename(log_input, resolved_log)
    reconf_patterns = args.reconf_regex[:] if args.reconf_regex else DEFAULT_RECONF_PATTERNS
    reconf_re = re.compile("|".join(f"(?:{p})" for p in reconf_patterns), re.IGNORECASE)
    cluster_window_s = float(args.update_cluster_s)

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
                    idx, float(ts_unix), float(t_ms), float(wake_ms), float(total_ms),
                    float(tx_succ), float(tx_fail), float(tx_busy), float(tx_qdrop)
                )
            )

    for node, updates in list(updates_by_node.items()):
        updates_by_node[node] = filter_update_clusters(updates, cluster_window_s)

    plot_cache = {}
    for node, samples in samples_by_node.items():
        series = compute_plot_series(samples, all_first_ts, args)
        if series is not None:
            plot_cache[node] = series

    return {
        "input": log_input,
        "resolved_log": resolved_log,
        "basename": exp_basename,
        "samples_by_node": samples_by_node,
        "updates_by_node": updates_by_node,
        "plot_cache": plot_cache,
    }


def figure_size(nrows: int, ncols: int, row_height: float = 3.6, col_width: float = 6.0):
    return (max(14, col_width * ncols), max(8, row_height * nrows))


def add_column_labels(fig, ncols, y=0.02, fontsize=16):
    labels = ["(a)", "(b)", "(c)"]
    xs = [(i + 0.5) / ncols for i in range(min(ncols, len(labels)))]
    for i, x in enumerate(xs):
        fig.text(x, y, labels[i], ha="center", va="bottom", fontsize=fontsize)
        
def make_metric_figure(log_data_list, plotted_nodes, args, metric_key):
    ncols = len(log_data_list)
    nrows = len(plotted_nodes)
    fig = plt.figure(figsize=figure_size(nrows, ncols, row_height=4.7, col_width=5.6))
    gs = GridSpec(nrows, ncols, figure=fig)

    legend_handles = None
    legend_labels = None
    has_content = False

    for col, data in enumerate(log_data_list):
        col_title = args.col_titles[col] if args.col_titles else data["basename"]

        for row, node in enumerate(plotted_nodes):
            ax = fig.add_subplot(gs[row, col])
            pretty = NODE_LABELS.get(node, node)
            # title = f"{pretty} ({node}) — {col_title}"
            title = f"{pretty}  — {col_title}"
            series = data["plot_cache"].get(node)

            if series is None:
                if node not in data["samples_by_node"]:
                    ax.set_title(f"{title} — no data", fontsize=16)
                else:
                    ax.set_title(f"{title} — insufficient data", fontsize=14.5)
                ax.axis("off")
                continue

            has_content = True
            updates = data["updates_by_node"].get(node, [])

            if metric_key == "pdr":
                draw_metric_plot(
                    ax=ax,
                    x_s=series["x_s"],
                    y=series["y_pdr"],
                    y_ma=series["y_pdr_ma"],
                    updates=updates,
                    t0=series["t0"],
                    args=args,
                    title=title,
                    ylabel="PDR (%)",
                    series_label="Window PDR",
                    ma_label="Moving PDR avg",
                    ylim=(30, 105),
                    target=args.pdr_target,
                    target_label=(f"PDR target = {args.pdr_target:g}%"
                                  if args.pdr_target is not None else None),
                    show_legend=False,
                )
            elif metric_key == "duty":
                draw_metric_plot(
                    ax=ax,
                    x_s=series["x_s"],
                    y=series["y_duty"],
                    y_ma=series["y_duty_ma"],
                    updates=updates,
                    t0=series["t0"],
                    args=args,
                    title=title,
                    ylabel="Duty cycle (%)",
                    series_label="Window duty cycle",
                    ma_label="Moving duty avg",
                    ylim=(-5, 105),
                    target=args.duty_target,
                    target_label=(f"Duty target = {args.duty_target:g}%"
                                  if args.duty_target is not None else None),
                    target_color="red",
                    show_legend=False,
                )
            else:
                raise ValueError(f"Unsupported metric_key: {metric_key}")

            if legend_handles is None:
                legend_handles, legend_labels = ax.get_legend_handles_labels()

    if has_content and legend_handles:
        fig.legend(
            legend_handles,
            legend_labels,
            loc="upper center",
            ncol=min(len(legend_labels), 4),
            frameon=True,
            fontsize=18,
        )
    fig.tight_layout(rect=[0.04, 0.05, 1, 0.95])
    fig.supxlabel("Time (s)", 
                  fontsize=20, y=0.03)
    fig.supylabel("PDR (%)" if metric_key == "pdr" else "Duty cycle (%)", 
                  fontsize=20, x=0.02)
    add_column_labels(fig, ncols, y=0.005)
    return fig


def make_wake_total_figure(log_data_list, plotted_nodes, args):
    ncols = len(log_data_list)
    nrows = len(plotted_nodes) * 2
    fig = plt.figure(figsize=figure_size(nrows, ncols, row_height=2.8, col_width=5.6))
    gs = GridSpec(nrows, ncols, figure=fig)

    legend_handles = None
    legend_labels = None
    has_content = False

    for col, data in enumerate(log_data_list):
        col_title = args.col_titles[col] if args.col_titles else data["basename"]

        for i, node in enumerate(plotted_nodes):
            series = data["plot_cache"].get(node)
            pretty = NODE_LABELS.get(node, node)
            base_title = f"{pretty} ({node}) — {col_title}"

            ax_wake = fig.add_subplot(gs[2 * i, col])
            ax_total = fig.add_subplot(gs[2 * i + 1, col])

            if series is None:
                ax_wake.set_title(f"{base_title} — no/insufficient data", fontsize=14.5)
                ax_wake.axis("off")
                ax_total.axis("off")
                continue

            has_content = True
            updates = data["updates_by_node"].get(node, [])

            draw_metric_plot(
                ax=ax_wake,
                x_s=series["x_s"],
                y=series["y_wake"],
                y_ma=series["y_wake_ma"],
                updates=updates,
                t0=series["t0"],
                args=args,
                title=base_title + " — wake",
                ylabel="Wake (ms)",
                series_label="Window wake",
                ma_label="Moving wake avg",
                show_legend=False,
            )

            draw_metric_plot(
                ax=ax_total,
                x_s=series["x_s"],
                y=series["y_total"],
                y_ma=series["y_total_ma"],
                updates=updates,
                t0=series["t0"],
                args=args,
                title=base_title + " — total",
                ylabel="Total (ms)",
                series_label="Window total",
                ma_label="Moving total avg",
                show_legend=False,
            )

            if legend_handles is None:
                legend_handles, legend_labels = ax_wake.get_legend_handles_labels()

    if has_content and legend_handles:
        fig.legend(
            legend_handles,
            legend_labels,
            loc="upper center",
            ncol=min(len(legend_labels), 4),
            frameon=True,
            fontsize=11,
        )
    fig.tight_layout(rect=[0, 0.04, 1, 0.96])
    add_column_labels(fig, ncols, y=0.01)
    return fig


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--logs",
        nargs=3,
        required=True,
        type=Path,
        help="Exactly three inputs, each a log file or a directory containing one log",
    )
    ap.add_argument(
        "--save-subdir",
        default="three_logs_three_columns",
        type=str,
        help="Subfolder under plots/ where the combined figures will be saved",
    )
    ap.add_argument("--min-points", type=int, default=10, help="Skip nodes with fewer interval points")
    ap.add_argument("--ma-n", type=int, default=5, help="Moving average window (intervals)")
    ap.add_argument("--reconf-regex", action="append", default=[], help="Regex to detect update lines")
    ap.add_argument("--no-annot", action="store_true", help="Do not annotate update text")
    ap.add_argument("--global-t0", action="store_true", help="Use a single global t0 per log")
    ap.add_argument("--pdr-target", type=float, default=70.0, help="Horizontal PDR target in percent")
    ap.add_argument("--duty-target", type=float, default=None, help="Horizontal duty target in percent")
    ap.add_argument(
        "--leaf-subset",
        nargs="+",
        default=None,
        help=(
            "Choose any number of leaf labels from A B C D E. "
            "Root and Parent are always plotted. "
            "Example: --leaf-subset A C E"
        ),
    )
    ap.add_argument(
        "--update-cluster-s",
        type=float,
        default=50.0,
        help="If multiple update labels for the same node happen within this many seconds, only keep the first",
    )
    ap.add_argument(
        "--col-titles",
        nargs=3,
        default=None,
        help="Optional custom titles for the three columns, in the same order as --logs",
    )
    args = ap.parse_args()

    selected_leaf_nodes = parse_selected_leaf_nodes(args.leaf_subset)
    plotted_nodes = FIXED_NODES + selected_leaf_nodes
    log_data_list = [load_log_data(log_input, args) for log_input in args.logs]

    for data in log_data_list:
        print(f"[INFO] Using log file: {data['resolved_log']}")
        print(f"[INFO] Experiment basename: {data['basename']}")
    print(f"[INFO] Fixed nodes: {FIXED_NODES}")
    print(f"[INFO] Selected leaf nodes: {selected_leaf_nodes}")
    print(f"[INFO] Final plotted nodes: {plotted_nodes}")

    if args.pdr_target is not None:
        print("\n[INFO] Time where moving-average PDR stays below target")
        print(f"[INFO] PDR target = {args.pdr_target:.2f}%")
        for data in log_data_list:
            col_title = data["basename"]
            print(f"\n=== {col_title} ===")
            for node in plotted_nodes:
                series = data["plot_cache"].get(node)
                pretty = NODE_LABELS.get(node, node)

                if series is None:
                    print(f"{pretty:>8} ({node}): no data")
                    continue

                time_below_s = compute_time_below_target_continuous(
    series["x_s"],
    series["y_pdr_ma"],
    args.pdr_target,
)

                print(
                    f"{pretty:>8} ({node}): "
                    f"{time_below_s:.1f} s below target "
                    f"({time_below_s/60.0:.2f} min)"
                )

    save_root = Path("plots") / args.save_subdir
    save_root.mkdir(parents=True, exist_ok=True)
    out_name = "reco_pred_comparison"

    fig_pdr = make_metric_figure(log_data_list, plotted_nodes, args, metric_key="pdr")
    out_png = save_root / f"{out_name}_pdr.png"
    out_pdf = save_root / f"{out_name}_pdr.pdf"
    fig_pdr.savefig(out_png, dpi=200)
    fig_pdr.savefig(out_pdf)
    plt.close(fig_pdr)

    fig_duty = make_metric_figure(log_data_list, plotted_nodes, args, metric_key="duty")
    out_png_duty = save_root / f"{out_name}_duty.png"
    out_pdf_duty = save_root / f"{out_name}_duty.pdf"
    fig_duty.savefig(out_png_duty, dpi=200)
    fig_duty.savefig(out_pdf_duty)
    plt.close(fig_duty)

    fig_wake_total = make_wake_total_figure(log_data_list, plotted_nodes, args)
    out_png_wake_total = save_root / f"{out_name}_wake_total.png"
    out_pdf_wake_total = save_root / f"{out_name}_wake_total.pdf"
    fig_wake_total.savefig(out_png_wake_total, dpi=200)
    fig_wake_total.savefig(out_pdf_wake_total)
    plt.close(fig_wake_total)

    print(f"[OK] Combined PDR figure (PNG): {out_png}")
    print(f"[OK] Combined PDR figure (PDF): {out_pdf}")
    print(f"[OK] Combined Duty figure (PNG): {out_png_duty}")
    print(f"[OK] Combined Duty figure (PDF): {out_pdf_duty}")
    print(f"[OK] Combined Wake/Total figure (PNG): {out_png_wake_total}")
    print(f"[OK] Combined Wake/Total figure (PDF): {out_pdf_wake_total}")


if __name__ == "__main__":
    main()
