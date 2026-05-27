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
RE_SLOTS = re.compile(r"\b(?:max_alloc|max_allocated_slots|max_alloc_sender_num|alloc(?:_slots)?)\s*=\s*(\d+)\b", re.IGNORECASE)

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
        else:
            duty = safe_div(d_wake, d_total)

        out.append(
            IntervalMetrics(
                t_unix=b.ts_unix,
                pdr=pdr,
                duty=duty,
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
        raise ValueError("You must provide at least one leaf label from A,B,C,D,E")
    bad = [x for x in labels if x not in allowed]
    if bad:
        raise ValueError(f"Invalid leaf label(s): {bad}. Allowed: A,B,C,D,E")
    if len(set(labels)) != len(labels):
        raise ValueError("Duplicate leaf labels are not allowed")
    if len(labels) > 2:
        raise ValueError("You can choose at most 2 leaf nodes")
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

def fill_nan_forward(y: np.ndarray) -> np.ndarray:
    out = y.astype(float).copy()
    mask = np.isnan(out)
    if np.all(mask):
        return out
    first_valid = np.argmax(~mask)
    out[:first_valid] = out[first_valid]
    for i in range(first_valid + 1, len(out)):
        if np.isnan(out[i]):
            out[i] = out[i - 1]
    return out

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

    y_pdr_plot = fill_nan_forward(y_pdr)
    y_duty_plot = fill_nan_forward(y_duty)
    y_pdr_ma_plot = fill_nan_forward(y_pdr_ma)
    y_duty_ma_plot = fill_nan_forward(y_duty_ma)
    

    return {
        "t0": t0,
        "x_s": x_s,
        "y_pdr": y_pdr_plot,
        "y_pdr_ma": y_pdr_ma_plot,
        "y_duty": y_duty_plot,
        "y_duty_ma": y_duty_ma_plot,
    }

def draw_updates(ax, updates, t0, args):
    if not updates:
        return
    for ts_u, payload in sorted(updates, key=lambda x: x[0]):
        x = ts_u - t0

        m_tdma = RE_USE_TDMA.search(payload)
        use_tdma = bool(m_tdma and int(m_tdma.group(1)) == 1)

        line_color = "green" if use_tdma else "blue"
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
            fontsize=13,
            color=line_color,
            clip_on=True,
            bbox=dict(facecolor="white", edgecolor="none", alpha=1.0, pad=0.8),

        )

def draw_metric_plot(ax, x_s, y, y_ma, updates, t0, args, title,
                     ylabel, series_label, ma_label,
                     ylim=None, target=None, target_label=None, target_color="red",
                     show_legend=True):
    ax.plot(x_s, y, marker=".", markersize=10, linewidth=2, label=series_label)
    ax.plot(x_s, y_ma, linewidth=4, label=ma_label)

    if target is not None:
        ax.axhline(target, linestyle="--", linewidth=1.5, color=target_color, label=target_label)

    if ylim is not None:
        ax.set_ylim(*ylim)

    draw_updates(ax, updates, t0, args)

    ax.set_title(title, fontsize=15)
    if show_legend:
        ax.legend(loc="best", fontsize=16, frameon=True)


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


def make_metric_figure(log_data_list, selected_leaf_nodes, args, metric_key):
    combined_nodes = ["m3-176", "m3-166"] + selected_leaf_nodes
    fig = plt.figure(figsize=(18, 16))
    gs = GridSpec(len(combined_nodes), 2, figure=fig)

    legend_handles = None
    legend_labels = None
    has_content = False

    for col, data in enumerate(log_data_list):
        col_title = args.col_titles[col] if args.col_titles else data["basename"]

        for row, node in enumerate(combined_nodes):
            ax = fig.add_subplot(gs[row, col])
            pretty = NODE_LABELS.get(node, node)
            title = f"{pretty} — {col_title}"
            series = data["plot_cache"].get(node)

            if series is None:
                if node not in data["samples_by_node"]:
                    ax.set_title(f"{title} — no data", fontsize=14.5)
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
                    ylim=(20, 105),
                    target=args.pdr_target,
                    target_label=f"PDR target = {args.pdr_target:g}%" if args.pdr_target is not None else None,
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
                    ylim=(-5, 70),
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
        fig.legend(legend_handles, legend_labels, loc="upper center", ncol=3, frameon=True, fontsize=16)
    fig.tight_layout(rect=[0.03, 0.05, 1, 0.97])
    fig.supxlabel("Time (s)", fontsize=16, y=0.02)
    fig.supylabel("PDR (%)" if metric_key == "pdr" else "Duty cycle (%)", fontsize=16, x=0.02)
    fig.text(0.25, 0.015, "(a)", ha="center", va="center", fontsize=18)
    fig.text(0.75, 0.015, "(b)", ha="center", va="center", fontsize=14)
    return fig


def make_wake_total_figure(log_data_list, selected_leaf_nodes, args):
    combined_nodes = ["m3-176", "m3-166"] + selected_leaf_nodes
    nrows = len(combined_nodes) * 2
    fig = plt.figure(figsize=(18, 28))
    gs = GridSpec(nrows, 2, figure=fig)

    legend_handles = None
    legend_labels = None
    has_content = False

    for col, data in enumerate(log_data_list):
        col_title = args.col_titles[col] if args.col_titles else data["basename"]

        for i, node in enumerate(combined_nodes):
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
        fig.legend(legend_handles, legend_labels, loc="upper center", ncol=2, frameon=True, fontsize=14)
    fig.tight_layout(rect=[0, 0.02, 1, 0.98])
    fig.text(0.25, 0.01, "(a)", ha="center", va="center", fontsize=18)
    fig.text(0.75, 0.01, "(b)", ha="center", va="center", fontsize=14)
    return fig


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--logs", nargs=2, required=True, type=Path,
                    help="Exactly two inputs, each a log file or a directory containing one log")
    ap.add_argument("--save-subdir", default="compare_tdma_notdma", type=str,
                    help="Subfolder under pdr_plots/ where the combined figures will be saved")
    ap.add_argument("--min-points", type=int, default=10, help="Skip nodes with fewer interval points")
    ap.add_argument("--ma-n", type=int, default=10, help="Moving average window (intervals)")
    ap.add_argument("--reconf-regex", action="append", default=[], help="Regex to detect update lines")
    ap.add_argument("--no-annot", action="store_true", help="Do not annotate update text")
    ap.add_argument("--global-t0", action="store_true", help="Use a single global t0 per log")
    ap.add_argument("--pdr-target", type=float, default=70.0, help="Horizontal PDR target in %")
    ap.add_argument("--duty-target", type=float, default=None, help="Horizontal duty target in %")
    ap.add_argument("--leaf-subset", nargs="+", default=None,
                    help="Choose up to 2 leaf labels from A B C D E. Example: --leaf-subset A C")
    ap.add_argument("--update-cluster-s", type=float, default=50.0,
                    help="If multiple update labels for the same node happen within this many seconds, only keep the first")
    ap.add_argument("--col-titles", nargs=2, default=None,
                    help="Optional custom titles for the two columns, in the same order as --logs")
    args = ap.parse_args()

    selected_leaf_nodes = parse_selected_leaf_nodes(args.leaf_subset)
    log_data_list = [load_log_data(log_input, args) for log_input in args.logs]

    for data in log_data_list:
        print(f"[INFO] Using log file: {data['resolved_log']}")
        print(f"[INFO] Experiment basename: {data['basename']}")
    print(f"[INFO] Selected leaf nodes: {selected_leaf_nodes}")

    save_root = Path("plots") / args.save_subdir
    save_root.mkdir(parents=True, exist_ok=True)
    out_name = "tdma_notdma_comparison"

    # Figure 1: PDR
    fig_pdr = make_metric_figure(log_data_list, selected_leaf_nodes, args, metric_key="pdr")
    out_png = save_root / f"{out_name}_pdr.png"
    out_pdf = save_root / f"{out_name}_pdr.pdf"
    fig_pdr.savefig(out_png, dpi=200)
    fig_pdr.savefig(out_pdf)
    plt.close(fig_pdr)

    # Figure 2: Duty
    fig_duty = make_metric_figure(log_data_list, selected_leaf_nodes, args, metric_key="duty")
    out_png_duty = save_root / f"{out_name}_duty.png"
    out_pdf_duty = save_root / f"{out_name}_duty.pdf"
    fig_duty.savefig(out_png_duty, dpi=200)
    fig_duty.savefig(out_pdf_duty)
    plt.close(fig_duty)

    print(f"[OK] Combined PDR figure (PNG): {out_png}")
    print(f"[OK] Combined PDR figure (PDF): {out_pdf}")
    print(f"[OK] Combined Duty figure (PNG): {out_png_duty}")
    print(f"[OK] Combined Duty figure (PDF): {out_pdf_duty}")


if __name__ == "__main__":
    main()