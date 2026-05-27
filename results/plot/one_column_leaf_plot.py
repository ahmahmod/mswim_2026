#!/usr/bin/env python3

import argparse
import re
from pathlib import Path
from collections import defaultdict
from dataclasses import dataclass

import numpy as np
import matplotlib.pyplot as plt
from matplotlib import transforms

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

# Requested rename map for combined figure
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

def resolve_log_path(p: Path) -> Path:
    """
    Accept either:
      - a direct .log file path
      - a directory containing the log file

    Preference order inside a directory:
      1) exp_run_*.log
      2) serial_*.log
      3) any *.log
    """
    p = p.expanduser().resolve()

    if p.is_file():
        return p

    if not p.exists():
        raise FileNotFoundError(f"--log path does not exist: {p}")

    if not p.is_dir():
        raise ValueError(f"--log must be a log file or a directory: {p}")

    candidates = []

    for pattern in ("exp_run_*.log", "serial_*.log", "*.log"):
        found = sorted(x for x in p.glob(pattern) if x.is_file())
        if found:
            candidates = found
            break

    if not candidates:
        raise FileNotFoundError(f"No .log file found in directory: {p}")

    if len(candidates) > 1:
        print(f"[INFO] Multiple log files found in {p}; using: {candidates[0].name}")

    return candidates[0]


def parse_semicolon_line(line: str):
    m = RE_SEMI.match(line)
    if not m:
        return None
    ts_s = m.group("ts").strip()
    node = m.group("node").strip()
    payload = m.group("payload").strip()
    try:
        ts_unix = float(ts_s)
    except Exception:
        return None
    return ts_unix, node, payload


def to_float(x: str):
    try:
        return float(x)
    except Exception:
        return None


def safe_div(a: float, b: float):
    if b == 0:
        return None
    return a / b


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
class IntervalPDR:
    t_unix: float
    pdr: float | None


def build_interval_pdr(samples: list[MacSample]) -> list[IntervalPDR]:
    if len(samples) < 2:
        return []

    out: list[IntervalPDR] = []
    for i in range(1, len(samples)):
        a = samples[i - 1]
        b = samples[i]

        d_succ = b.tx_succ - a.tx_succ
        d_fail = b.tx_fail - a.tx_fail
        d_busy = b.tx_busy - a.tx_busy
        d_qdrop = b.tx_qdrop - a.tx_qdrop

        if (d_succ < 0) or (d_fail < 0) or (d_busy < 0) or (d_qdrop < 0):
            out.append(IntervalPDR(t_unix=b.ts_unix, pdr=None))
            continue

        den = d_succ + d_fail + d_busy + d_qdrop
        pdr = safe_div(d_succ, den) if den > 0 else None
        out.append(IntervalPDR(t_unix=b.ts_unix, pdr=pdr))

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
    kv = {k.lower(): int(v) for k, v in RE_CFG_US.findall(payload)}

    def us_to_ms_str(us: int | None) -> str:
        if us is None:
            return "?"
        ms = us / 1000.0
        if abs(ms - round(ms)) < 1e-9:
            return str(int(round(ms)))
        return f"{ms:.3f}".rstrip("0").rstrip(".")

    wp = us_to_ms_str(kv.get("cp"))
    wpmax = us_to_ms_str(kv.get("cp_max"))
    sf = us_to_ms_str(kv.get("sf"))

    m = RE_USE_TDMA.search(payload)
    tdma_tag = " TDMA" if (m and int(m.group(1)) == 1) else ""

    return f"WP={wp}  WPmax={wpmax}  SF={sf}{tdma_tag}"


def compute_plot_series(samples, all_first_ts, args):
    if len(samples) < 2:
        return None

    samples = sorted(samples, key=lambda s: s.idx)
    intervals = build_interval_pdr(samples)
    if len(intervals) < args.min_points:
        return None

    t0 = all_first_ts if (args.global_t0 and all_first_ts is not None) else intervals[0].t_unix

    x_s = np.array([(it.t_unix - t0) for it in intervals], dtype=float)
    y = np.array([(it.pdr * 100.0) if it.pdr is not None else np.nan for it in intervals], dtype=float)
    y_ma = moving_avg_ignore_nan(y, args.ma_n)

    return {
        "intervals": intervals,
        "t0": t0,
        "x_s": x_s,
        "y": y,
        "y_ma": y_ma,
    }


def draw_node_plot(ax, node, x_s, y, y_ma, updates, t0, args, title=None, show_legend=True):
    ax.plot(x_s, y, marker=".", markersize=12, linewidth=3, label="Window PDR")
    ax.plot(x_s, y_ma, linewidth=5, label=f"Moving PDR avg")
    if args.pdr_target is not None:
        ax.axhline(args.pdr_target, linestyle="--", linewidth=1.5, color="red", label=f"PDR target = {args.pdr_target:g}%")

    if updates:
        for ts_u, payload in sorted(updates, key=lambda x: x[0]):
            x = ts_u - t0
            ax.axvline(x, linewidth=1)
            if args.no_annot:
                continue
            label = extract_update_label(payload)
            y_mid = 0.35 * (ax.get_ylim()[0] + ax.get_ylim()[1])
            ax.text(x, y_mid, label, rotation=90, va="center", ha="center", fontsize=11, clip_on=True)

    ax.set_title(title if title is not None else node, fontsize=15)
    ax.set_xlabel("Time (s)", fontsize=15)
    ax.set_ylabel("PDR (%)", fontsize=16)
    ax.set_ylim(-5, 105)
    ax.grid(True, which="both", axis="both")
    if show_legend:
        ax.legend(loc="best", fontsize=16, frameon=True)

def create_combined_axes(fig, selected_leaf_nodes):
    """
    Create a true single-column vertical stack of subplots.
    Order is always:
      1) R (m3-176)
      2) P (m3-166)
      3) selected leaf nodes in the order requested
    """
    combined_nodes = ["m3-176", "m3-166"] + selected_leaf_nodes
    nrows = len(combined_nodes)

    axes = {}
    for i, node in enumerate(combined_nodes, start=1):
        axes[node] = fig.add_subplot(nrows, 1, i)

    return axes


def parse_selected_leaf_nodes(selected_labels):
    """
    Accept labels from {A,B,C,D,E} and return the corresponding node IDs.
    Example:
        ["A", "C", "E"] -> ["m3-153", "m3-157", "m3-160"]
    """
    allowed = {"A", "B", "C", "D", "E"}

    if selected_labels is None:
        # default: all leaf nodes
        selected_labels = ["A", "B", "C", "D", "E"]

    labels = [x.strip().upper() for x in selected_labels if x.strip()]
    if len(labels) == 0:
        raise ValueError("You must provide at least one leaf label from A,B,C,D,E")

    bad = [x for x in labels if x not in allowed]
    if bad:
        raise ValueError(f"Invalid leaf label(s): {bad}. Allowed: A,B,C,D,E")

    if len(set(labels)) != len(labels):
        raise ValueError("Duplicate leaf labels are not allowed")

    return [LABEL_TO_NODE[x] for x in labels]

def infer_exp_basename(log_arg: Path, resolved_log: Path) -> str:
    """
    Examples:
      --log ../logs/normal_433653/      -> normal
      --log ../logs/test_run_12/        -> test_run
      --log ../logs/serial_test.log     -> serial_test
    """
    p = log_arg.expanduser().resolve()

    if p.is_dir():
        base = p.name
    else:
        parent = p.parent
        if parent and parent.name and parent.name != "logs":
            base = parent.name
        else:
            base = resolved_log.stem

    # remove trailing "_<digits>"
    base = re.sub(r"_\d+$", "", base)
    return base

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", required=True, type=Path,
                    help="Input exp_run_*.log OR a directory containing the log")
    ap.add_argument("--outdir", default=Path("plots"), type=Path, help="Output directory")
    ap.add_argument("--min-points", type=int, default=10, help="Skip nodes with fewer interval points")
    ap.add_argument("--ma-n", type=int, default=10, help="Moving average window (intervals). Default=10")
    ap.add_argument("--reconf-regex", action="append", default=[],
                    help="Regex to detect update lines (repeatable).")
    ap.add_argument("--no-annot", action="store_true",
                    help="Do not annotate update text (still draws vertical lines).")
    ap.add_argument("--global-t0", action="store_true",
                    help="Use a single global t0 across all nodes (default: per-node t0).")
    ap.add_argument("--pdr-target", type=float, default=70.0,
                    help="Draw a horizontal line at this PDR target (in %)")
    ap.add_argument("--combined-name", type=str, default="combined_pdr_subplot_leaf.png",
                    help="Filename for the combined subplot figure")
    ap.add_argument("--leaf-subset",
                    nargs="+",
                    default=None,
                    help="Choose any leaf labels from A B C D E for the combined figure. Example: --leaf-subset A C E"
                )

    args = ap.parse_args()

    orig_log_arg = args.log
    args.log = resolve_log_path(args.log)
    # exp_basename = infer_exp_basename(orig_log_arg, args.log)
    exp_basename = "static_config"  # --- IGNORE ---

    print(f"[INFO] Using log file: {args.log}")
    print(f"[INFO] Experiment basename: {exp_basename}")

    selected_leaf_nodes = parse_selected_leaf_nodes(args.leaf_subset)
    print(f"[INFO] Selected leaf nodes for combined plot: {selected_leaf_nodes}")

    reconf_patterns = args.reconf_regex[:] if args.reconf_regex else DEFAULT_RECONF_PATTERNS
    reconf_re = re.compile("|".join(f"(?:{p})" for p in reconf_patterns), re.IGNORECASE)

    log_stem = args.log.stem
    args.outdir = args.outdir / log_stem
    args.outdir.mkdir(parents=True, exist_ok=True)

    samples_by_node: dict[str, list[MacSample]] = defaultdict(list)
    updates_by_node: dict[str, list[tuple[float, str]]] = defaultdict(list)

    all_first_ts = None

    with args.log.open("r", encoding="utf-8", errors="replace") as f:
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

            t_ms = to_float(raw["t_ms"] or "")
            wake_ms = to_float(raw["wake_ms"] or "")
            total_ms = to_float(raw["total_ms"] or "")
            tx_succ = to_float(raw["tx_success"] or "")
            tx_fail = to_float(raw["tx_fail"] or "")
            tx_busy = to_float(raw["tx_busy"] or "")
            tx_qdrop = to_float(raw["tx_queue_drop"] or "")

            if None in (t_ms, wake_ms, total_ms, tx_succ, tx_fail, tx_busy, tx_qdrop):
                continue

            samples_by_node[node].append(MacSample(
                idx=idx,
                ts_unix=float(ts_unix),
                t_ms=float(t_ms),
                wake_ms=float(wake_ms),
                total_ms=float(total_ms),
                tx_succ=float(tx_succ),
                tx_fail=float(tx_fail),
                tx_busy=float(tx_busy),
                tx_qdrop=float(tx_qdrop),
            ))

    # Keep old behavior: one figure per node
    plot_cache = {}

    for node, samples in sorted(samples_by_node.items()):
        series = compute_plot_series(samples, all_first_ts, args)
        if series is None:
            continue

        plot_cache[node] = series

        fig = plt.figure(figsize=(11, 4.5))
        ax = plt.gca()

        draw_node_plot(
            ax=ax,
            node=node,
            x_s=series["x_s"],
            y=series["y"],
            y_ma=series["y_ma"],
            updates=updates_by_node.get(node, []),
            t0=series["t0"],
            args=args,
            # title=f"{node} — interval MAC PDR (%) + moving average",
            show_legend=True,
        )

        out = args.outdir / f"{node}_pdr.png"
        fig.tight_layout()
        fig.savefig(out, dpi=200)
        plt.close(fig)

    # Keep old behavior: index.txt
    index = args.outdir / "index.txt"
    with index.open("w", encoding="utf-8") as w:
        for node in sorted(samples_by_node.keys()):
            png = args.outdir / f"{node}_pdr.png"
            if png.exists():
                w.write(
                    f"{node}\t{png}\tupdates={len(updates_by_node.get(node, []))}"
                    f"\tmac_samples={len(samples_by_node[node])}\n"
                )

    # New behavior: one combined figure as subplots
    combined_nodes = ["m3-176", "m3-166"] + selected_leaf_nodes

    fig = plt.figure(figsize=(12, max(10, 3.4 * len(combined_nodes))))
    axes = create_combined_axes(fig, selected_leaf_nodes)
    combined_has_content = False
    legend_handles = None
    legend_labels = None

    for node in combined_nodes:
        ax = axes[node]
        pretty = NODE_LABELS.get(node, node)
        if pretty != "Root" and pretty != "Parent":
            pretty = "Leaf"

        series = plot_cache.get(node)
        if series is None:
            if node not in samples_by_node:
                ax.set_title(f"{pretty} ({node}) — no data")
            else:
                ax.set_title(f"{pretty} ({node}) — insufficient data")
            ax.axis("off")
            continue

        combined_has_content = True

        draw_node_plot(
            ax=ax,
            node=node,
            x_s=series["x_s"],
            y=series["y"],
            y_ma=series["y_ma"],
            updates=updates_by_node.get(node, []),
            t0=series["t0"],
            args=args,
            title=f"{pretty}",
            show_legend=False,
        )

        if legend_handles is None:
            legend_handles, legend_labels = ax.get_legend_handles_labels()

    if combined_has_content and legend_handles:
        fig.legend(legend_handles, legend_labels, loc="upper center", ncol=3, frameon=True, fontsize=16)

    # fig.suptitle("Per-node interval MAC PDR (%) + moving average", fontsize=16)
    fig.tight_layout(rect=[0, 0, 1, 0.95])

    combined_root = Path("plots/static_config")
    combined_root.mkdir(parents=True, exist_ok=True)

    # Keep original output naming behavior
    combined_png = combined_root / f"{exp_basename}.png"
    combined_pdf = combined_root / f"{exp_basename}.pdf"

    fig.savefig(combined_png, dpi=200)
    fig.savefig(combined_pdf)

    plt.close(fig)

    print(f"[OK] Saved plots in: {args.outdir}")
    print(f"[OK] Index: {index}")
    print(f"[OK] Combined subplot figure (PNG): {combined_png}")
    print(f"[OK] Combined subplot figure (PDF): {combined_pdf}")


if __name__ == "__main__":
    main()