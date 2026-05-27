#!/usr/bin/env python3

import argparse
import math
from platform import node
import re
from pathlib import Path
from typing import List

import numpy as np
import pandas as pd
import matplotlib.pyplot as plt

REAL_LINEWIDTH = 3
PRED_LINEWIDTH = 3

NODE_LABELS = {
    "m3-176": "Root",
    "m3-166": "Parent",
    "m3-153": "B",
    "m3-156": "A",
    "m3-157": "C",
    "m3-159": "D",
    "m3-160": "E",
}
LABEL_TO_NODE = {v: k for k, v in NODE_LABELS.items()}

NODE_ORDER = {
    "m3-176": 0,  # Root
    "m3-166": 1,  # Parent
    "m3-153": 2,  # A
    "m3-156": 3,  # B
    "m3-157": 4,  # C
    "m3-159": 5,  # D
    "m3-160": 6,  # E
}

def _sort_files_by_role(files: List[Path]) -> List[Path]:
    def key_fn(p: Path):
        node = p.stem.replace("_pred", "")
        return (NODE_ORDER.get(node, 999), node)
    return sorted(files, key=key_fn)

def _read_pred_csv(f: Path, time_col: str) -> pd.DataFrame:
    df = pd.read_csv(f).replace([np.inf, -np.inf], np.nan)
    if df.empty:
        return df
    if time_col not in df.columns:
        df[time_col] = np.arange(len(df), dtype=int)
    df[time_col] = pd.to_numeric(df[time_col], errors="coerce")
    df = df.sort_values(time_col).reset_index(drop=True)
    return df


def _rolling_weighted_ratio(val: np.ndarray, weight: np.ndarray, n: int) -> np.ndarray:
    val = np.asarray(val, dtype=float)
    weight = np.asarray(weight, dtype=float)

    ok = np.isfinite(val) & np.isfinite(weight)
    w_use = np.where(ok, weight, 0.0)
    num_use = np.where(ok, val * weight, 0.0)

    s_w = pd.Series(w_use).rolling(window=n, min_periods=1).sum().to_numpy()
    s_num = pd.Series(num_use).rolling(window=n, min_periods=1).sum().to_numpy()

    return np.divide(s_num, s_w, out=np.full_like(s_w, np.nan, dtype=float), where=s_w > 0)


def _rolling_mean(val: np.ndarray, n: int) -> np.ndarray:
    v = pd.to_numeric(pd.Series(val), errors="coerce")
    return v.rolling(window=n, min_periods=1).mean().to_numpy(dtype=float)


def _discover_pred_files(pred_dir: Path) -> List[Path]:
    direct = sorted(pred_dir.glob("m3-*_pred.csv"))
    if direct:
        return direct
    return sorted(pred_dir.rglob("m3-*_pred.csv"))


def _select_subset(files: List[Path], subset_nodes: str, subset_regex: str, subset_first: int) -> List[Path]:
    if subset_nodes:
        wanted = {x.strip() for x in subset_nodes.split(",") if x.strip()}
        return [p for p in files if p.stem.replace("_pred", "") in wanted]

    if subset_regex:
        rr = re.compile(subset_regex)
        return [p for p in files if rr.search(p.stem.replace("_pred", ""))]

    if int(subset_first) > 0:
        return files[:int(subset_first)]

    return files


def _apply_manual_layout(fig, rows: int, cols: int):
    """
    Manual spacing control without using tight_layout().
    """
    fig.subplots_adjust(
        left=0.08,
        right=0.97,
        bottom=0.06,
        top=0.93,
        hspace=0.55 if rows > 1 else 0.30,
        wspace=0.25 if cols > 1 else 0.15,
    )


def _save(fig, outpath: Path, save_pdf: bool):
    outpath.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(outpath, dpi=160, bbox_inches="tight")
    if save_pdf:
        fig.savefig(outpath.with_suffix(".pdf"), bbox_inches="tight")
    plt.close(fig)


def _subplot_grid(n: int, subplot_cols: int):
    cols = int(subplot_cols) if int(subplot_cols) > 0 else int(math.ceil(math.sqrt(n)))
    rows = int(math.ceil(n / cols))
    return rows, cols


def plot_subplots_metric_percent(
    pred_csv_files: List[Path],
    out_path: Path,
    pred_col: str,
    true_col: str,
    ylabel: str,
    title: str,
    time_col: str = "t_ms",
    x_as_window: bool = True,
    subplot_cols: int = 0,
    save_pdf: bool = False,
):
    """Single stacked subplot figure for ONE metric (PDR or Duty), shown in %."""
    if not pred_csv_files:
        return

    n = len(pred_csv_files)
    rows, cols = _subplot_grid(n, subplot_cols)

    fig_w = max(10.0, cols * 3.4)
    fig_h = max(6.5, rows * 3.1)

    fig, axes = plt.subplots(rows, cols, figsize=(fig_w, fig_h), sharex=False, sharey=True)
    axes = np.atleast_1d(axes).ravel()
    _apply_manual_layout(fig, rows, cols)

    for ax, f in zip(axes, pred_csv_files):
        df = _read_pred_csv(f, time_col=time_col)
        if df.empty or (pred_col not in df.columns) or (true_col not in df.columns):
            ax.set_axis_off()
            continue

        node = str(df["node"].iloc[0]) if "node" in df.columns else f.stem.replace("_pred", "")
        node_title = NODE_LABELS.get(node, node)
        x = np.arange(len(df), dtype=int) if x_as_window else df[time_col].to_numpy()
        x_label = "Window #" if x_as_window else time_col

        yp = 100.0 * pd.to_numeric(df[pred_col], errors="coerce").to_numpy(dtype=float)
        yt = 100.0 * pd.to_numeric(df[true_col], errors="coerce").to_numpy(dtype=float)

        
        ax.plot(x, yt, linewidth=REAL_LINEWIDTH, linestyle="dotted", 
                label="true", color="#0A087E")
        ax.plot(x, yp, linewidth=PRED_LINEWIDTH, #linestyle="dotted", 
                label="pred", color="#FA5E3E")
        ax.set_title(node_title, fontsize=18)
        ax.set_xlabel(x_label, fontsize=20)
        if ylabel.lower().startswith("duty"):
             ax.set_ylim(-5, 40)
        else:
            ax.set_ylim(-5, 105)
        ax.grid(True, alpha=0.25)

    for ax in axes[len(pred_csv_files):]:
        ax.set_axis_off()

    fig.supylabel(ylabel, fontsize=20)
    if title:
        fig.suptitle(title, y=0.985)

    handles, labels = axes[0].get_legend_handles_labels()
    if handles:
        fig.legend(
            handles,
            labels,
            loc="upper right",
            frameon=False,
            fontsize=17,
            ncol=len(labels)
        )

    _save(fig, out_path, save_pdf)


def plot_subplots_pdr_lastN_percent(
    pred_csv_files: List[Path],
    out_path: Path,
    last_n: int,
    time_col: str = "t_ms",
    x_as_window: bool = True,
    subplot_cols: int = 0,
    save_pdf: bool = False,
):
    if not pred_csv_files or int(last_n) <= 0:
        return

    nwin = int(last_n)
    n = len(pred_csv_files)
    rows, cols = _subplot_grid(n, subplot_cols)

    fig_w = max(8.0, cols * 3.4)
    fig_h = max(5.0, rows * 2.9)

    fig, axes = plt.subplots(rows, cols, figsize=(fig_w, fig_h), sharex=False, sharey=True)
    axes = np.atleast_1d(axes).ravel()
    _apply_manual_layout(fig, rows, cols)

    for ax, f in zip(axes, pred_csv_files):
        df = _read_pred_csv(f, time_col=time_col)
        need = {"pred_pdr_next", "true_pdr_next", "denom_pdr_next"}
        if df.empty or not need.issubset(df.columns):
            ax.set_axis_off()
            continue

        node = str(df["node"].iloc[0]) if "node" in df.columns else f.stem.replace("_pred", "")
        node_title = NODE_LABELS.get(node, node)
        x = np.arange(len(df), dtype=int) if x_as_window else df[time_col].to_numpy()
        x_label = "Window #" if x_as_window else time_col

        denom = pd.to_numeric(df["denom_pdr_next"], errors="coerce").to_numpy(dtype=float)
        pred_p = pd.to_numeric(df["pred_pdr_next"], errors="coerce").to_numpy(dtype=float)
        true_p = pd.to_numeric(df["true_pdr_next"], errors="coerce").to_numpy(dtype=float)

        roll_pred = 100.0 * _rolling_weighted_ratio(pred_p, denom, n=nwin)
        roll_true = 100.0 * _rolling_weighted_ratio(true_p, denom, n=nwin)

        ax.plot(x, roll_true, linewidth=REAL_LINEWIDTH, label="true")
        ax.plot(x, roll_pred, linewidth=PRED_LINEWIDTH, 
                linestyle="dotted", label="pred", color="green")
        ax.set_title(node_title, fontsize=13)
        ax.set_xlabel(x_label, fontsize=13)
        ax.set_ylim(-5, 105)
        ax.grid(True, alpha=0.25)

    for ax in axes[len(pred_csv_files):]:
        ax.set_axis_off()

    fig.supylabel(f"PDR over last {nwin} windows (%)")

    handles, labels = axes[0].get_legend_handles_labels()
    if handles:
        fig.legend(handles, labels, loc="upper right", frameon=False, fontsize=12)

    _save(fig, out_path, save_pdf)


def plot_subplots_duty_lastN_percent(
    pred_csv_files: List[Path],
    out_path: Path,
    last_n: int,
    time_col: str = "t_ms",
    x_as_window: bool = True,
    subplot_cols: int = 0,
    save_pdf: bool = False,
):
    if not pred_csv_files or int(last_n) <= 0:
        return

    nwin = int(last_n)
    n = len(pred_csv_files)
    rows, cols = _subplot_grid(n, subplot_cols)

    fig_w = max(8.0, cols * 3.4)
    fig_h = max(5.0, rows * 2.9)

    fig, axes = plt.subplots(rows, cols, figsize=(fig_w, fig_h), sharex=False, sharey=True)
    axes = np.atleast_1d(axes).ravel()
    _apply_manual_layout(fig, rows, cols)

    title_suffix = "mean"

    for ax, f in zip(axes, pred_csv_files):
        df = _read_pred_csv(f, time_col=time_col)
        need = {"pred_duty_next", "true_duty_next"}
        if df.empty or not need.issubset(df.columns):
            ax.set_axis_off()
            continue

        node = str(df["node"].iloc[0]) if "node" in df.columns else f.stem.replace("_pred", "")
        node_title = NODE_LABELS.get(node, node)
        x = np.arange(len(df), dtype=int) if x_as_window else df[time_col].to_numpy()
        x_label = "Window #" if x_as_window else time_col

        pred_d = pd.to_numeric(df["pred_duty_next"], errors="coerce").to_numpy(dtype=float)
        true_d = pd.to_numeric(df["true_duty_next"], errors="coerce").to_numpy(dtype=float)

        if "d_total_ms_next" in df.columns:
            w = pd.to_numeric(df["d_total_ms_next"], errors="coerce").to_numpy(dtype=float)
            roll_pred = 100.0 * _rolling_weighted_ratio(pred_d, w, n=nwin)
            roll_true = 100.0 * _rolling_weighted_ratio(true_d, w, n=nwin)
            title_suffix = "weighted"
        else:
            roll_pred = 100.0 * _rolling_mean(pred_d, n=nwin)
            roll_true = 100.0 * _rolling_mean(true_d, n=nwin)

        ax.plot(x, roll_pred, linewidth=PRED_LINEWIDTH, linestyle="--", 
                label="pred", color="green")
        ax.plot(x, roll_true, linewidth=REAL_LINEWIDTH, label="true")
        ax.set_title(node_title, fontsize=13)
        ax.set_xlabel(x_label, fontsize=13)
        ax.set_ylim(-5, 105)
        ax.grid(True, alpha=0.25)

    for ax in axes[len(pred_csv_files):]:
        ax.set_axis_off()

    fig.supylabel(f"Duty over last {nwin} windows (%)")

    handles, labels = axes[0].get_legend_handles_labels()
    if handles:
        fig.legend(handles, labels, loc="upper right", frameon=False, fontsize=12)

    _save(fig, out_path, save_pdf)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pred-dir", required=True,
                    help="Directory containing m3-*_pred.csv (or a parent directory; searched recursively).")
    ap.add_argument("--outdir", default="plots_subset", help="Where to write subplot figures.")
    ap.add_argument("--time-col", default="t_ms", help="Time column in *_pred.csv (default: t_ms)")
    ap.add_argument("--x-as-window", action="store_true",
                    help="Use window index (0..W-1) on x-axis instead of time_col values.")
    ap.add_argument("--subplot-cols", type=int, default=0,
                    help="Number of columns in subplot grid. 0 = auto.")
    ap.add_argument("--save-pdf", action="store_true", help="Also save .pdf copies.")

    ap.add_argument("--subset-nodes", default="",
                    help="Comma-separated node list (e.g., m3-100,m3-101,m3-120).")
    ap.add_argument("--subset-regex", default="",
                    help="Regex to select nodes (ignored if --subset-nodes is set).")
    ap.add_argument("--subset-first", type=int, default=0,
                    help="If no subset specified, take first K nodes. 0 means keep all.")

    ap.add_argument("--last-n", type=int, default=0,
                    help="If >0: also plot rolling last-N for BOTH PDR and duty cycle (in %).")

    args = ap.parse_args()

    pred_dir = Path(args.pred_dir).expanduser().resolve()
    if not pred_dir.exists():
        raise SystemExit(f"Not found: {pred_dir}")

    files = _discover_pred_files(pred_dir)
    if not files:
        raise SystemExit(f"No m3-*_pred.csv found under: {pred_dir}")
    
    sel = _select_subset(files, args.subset_nodes, args.subset_regex, int(args.subset_first))
    sel = _sort_files_by_role(sel)
    if not sel:
        raise SystemExit("Selection is empty. Check --subset-nodes / --subset-regex / --subset-first.")

    outdir = Path(args.outdir).expanduser().resolve()
    outdir.mkdir(parents=True, exist_ok=True)

    plot_subplots_metric_percent(
        pred_csv_files=sel,
        out_path=outdir / "pdr_stacked.png",
        pred_col="pred_pdr_next",
        true_col="true_pdr_next",
        ylabel="PDR (%)",
        title="",
        time_col=str(args.time_col),
        x_as_window=bool(args.x_as_window),
        subplot_cols=int(args.subplot_cols),
        save_pdf=bool(args.save_pdf),
    )

    plot_subplots_metric_percent(
        pred_csv_files=sel,
        out_path=outdir / "duty_stacked.png",
        pred_col="pred_duty_next",
        true_col="true_duty_next",
        ylabel="Duty cycle (%)",
        title="",
        time_col=str(args.time_col),
        x_as_window=bool(args.x_as_window),
        subplot_cols=int(args.subplot_cols),
        save_pdf=bool(args.save_pdf),
    )

    if int(args.last_n) > 0:
        plot_subplots_pdr_lastN_percent(
            pred_csv_files=sel,
            out_path=outdir / f"pdr_last{int(args.last_n)}.png",
            last_n=int(args.last_n),
            time_col=str(args.time_col),
            x_as_window=bool(args.x_as_window),
            subplot_cols=int(args.subplot_cols),
            save_pdf=bool(args.save_pdf),
        )

        plot_subplots_duty_lastN_percent(
            pred_csv_files=sel,
            out_path=outdir / f"duty_last{int(args.last_n)}.png",
            last_n=int(args.last_n),
            time_col=str(args.time_col),
            x_as_window=bool(args.x_as_window),
            subplot_cols=int(args.subplot_cols),
            save_pdf=bool(args.save_pdf),
        )

    print(f"[ok] wrote subset subplot figures to: {outdir}")
    print("[nodes]")
    for f in sel:
        print(" -", f.stem.replace("_pred", ""), "=>", f)

    if int(args.last_n) > 0:
        print("\n[last-N note]")
        print(" - PDR last-N is weighted by denom_pdr_next")
        print(" - Duty last-N uses d_total_ms_next weighting only if that column exists in *_pred.csv;")
        print("   otherwise it falls back to simple rolling mean over last N windows.")


if __name__ == "__main__":
    main()