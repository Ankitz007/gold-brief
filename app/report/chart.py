"""30-day 24K chart rendered to PNG with matplotlib (no browser needed)."""

from __future__ import annotations

import io
from datetime import timedelta
from decimal import Decimal

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.ticker import FuncFormatter  # noqa: E402

from app.report.formatting import inr  # noqa: E402

GOLD = "#B8860B"
INK = "#2B2B2B"
GRID = "#E6E1D3"
BG = "#FFFDF7"


def render_chart(series: list, days: int = 30) -> bytes:
    if not series:
        raise ValueError("no data to chart")
    end = series[-1][0]
    window = [(d, p) for d, p in series if d >= end - timedelta(days=days - 1)]
    if len(window) < 2:
        raise ValueError("fewer than two points in chart window")
    xs = [d for d, _ in window]
    ys = [float(p) for _, p in window]

    fig, ax = plt.subplots(figsize=(7.2, 3.2), dpi=200)
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)
    ax.plot(xs, ys, color=GOLD, linewidth=2.2, solid_capstyle="round")
    ax.fill_between(xs, ys, min(ys) - (max(ys) - min(ys)) * 0.15, color=GOLD, alpha=0.10)
    ax.scatter([xs[-1]], [ys[-1]], color=GOLD, zorder=3, s=28)
    ax.annotate(inr(Decimal(str(ys[-1])), places=0), (xs[-1], ys[-1]), textcoords="offset points",
                xytext=(-4, -16), ha="right", fontsize=8, color=INK, fontweight="bold")

    pad = (max(ys) - min(ys)) * 0.15 or 1
    ax.set_ylim(min(ys) - pad, max(ys) + pad)
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: inr(Decimal(str(v)), places=0)))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
    ax.xaxis.set_major_locator(mdates.DayLocator(interval=5))
    ax.grid(True, color=GRID, linewidth=0.8)
    ax.tick_params(colors=INK, labelsize=8, length=0)
    for side in ("top", "right", "left", "bottom"):
        ax.spines[side].set_visible(False)
    ax.set_ylabel("INR per gram (24K)", color=INK, fontsize=8)
    fig.tight_layout()

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    return buf.getvalue()
