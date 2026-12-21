"""Render wall and exhaust results with the FGM comparison layout."""

import textwrap

import matplotlib as mpl
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
import numpy as np
from matplotlib.ticker import MaxNLocator


BLUE, TEAL, DARK = "#17608f", "#007f73", "#303945"
STYLE = {
    "font.family": "sans-serif",
    "font.sans-serif": ["Arial", "DejaVu Sans"],
    "font.size": 8,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "pdf.fonttype": 42,
}


def _break_at_wall_openings(z, temperature, gaps):
    # Preserve narrow openings that fall between the regular CSV sampling points.
    markers = sorted({(low + high) / 2 for low, high in gaps if z[0] < (low + high) / 2 < z[-1]})
    if not markers:
        return z, temperature
    insert_at = np.searchsorted(z, markers)
    return np.insert(z, insert_at, markers), np.insert(temperature, insert_at, np.nan)


def _draw_wall(axis, profile, reference, title, historical, gaps=None):
    z, positive, negative, mean = profile.T
    gaps = gaps or {}
    positive_gaps, negative_gaps = gaps.get("y+", ()), gaps.get("y-", ())
    axis.plot(*_break_at_wall_openings(z, positive, positive_gaps), c="#6e9bbb", lw=.75, ls="--", label="Fluent y+")
    axis.plot(*_break_at_wall_openings(z, negative, negative_gaps), c="#6e9bbb", lw=.8, ls=":", label="Fluent y−")
    axis.plot(*_break_at_wall_openings(z, mean, positive_gaps + negative_gaps), c=BLUE, lw=1.7, label="Fluent two-side mean")
    if reference is not None:
        label = "IR experiment A/B mean" if historical else "Experimental reference"
        axis.plot(*reference, c=DARK, lw=1.45, label=label)
    axis.set(xlabel="Axial position z (mm)", ylabel="Outer-wall temperature (°C)",
             xlim=(45.5, 130.5))
    axis.set_title(title, loc="left", pad=6)
    axis.legend(loc="lower center", bbox_to_anchor=(.5, 1.085), frameon=False,
                ncol=4, fontsize=7.5, handlelength=2)
    axis.grid(axis="y", color="#e7ebef")


def _outlet_panel(axis, key, value, reference, letter=""):
    candidates = (
        [("Fluent", value["value"], BLUE)] if key == "Temperature" else
        [("Wet", value["wet"], BLUE), ("Dry", value["dry"], TEAL)]
    )
    actual_values = [number for _, number, _ in candidates if number is not None]
    edge = [*actual_values, *(reference or ())]
    if edge:
        lo, hi = min(edge), max(edge)
        margin = max((hi - lo) * .18, abs(hi) * .014, .03)
        axis.set_ylim(max(0, lo - margin) if key != "Temperature" and lo >= 0 else lo - margin,
                      hi + margin)
    else:
        axis.set_yticks([])
    if reference is not None:
        axis.axhspan(*reference, color="#dfe4e9", zorder=0)
    for index, (_, number, color) in enumerate(candidates):
        if number is not None:
            axis.plot(index, number, marker="D", color=color, ms=4.5, zorder=3)
    if len(actual_values) < len(candidates):
        missing = {
            "NO2": r"NO$_2$ field unavailable", "NOx": r"Requires both NO and NO$_2$",
        }.get(key, "Fluent field unavailable")
        axis.text(.5, .9, missing if not actual_values else "Dry basis unavailable",
                  transform=axis.transAxes, ha="center", va="top", fontsize=6.7, color="#5c6875",
                  bbox={"facecolor": "white", "edgecolor": "none", "pad": 1.5})
    title = {"O2": r"O$_2$", "CO2": r"CO$_2$", "NO2": r"NO$_2$", "NOx": r"NO$_x$"}.get(key, key)
    axis.set_title(f"{letter}{title} ({value['unit']})", loc="left", fontsize=8, pad=6)
    axis.set_xlim(-.45, len(candidates) - .42)
    axis.set_xticks(range(len(candidates)), [label for label, _, _ in candidates])
    axis.tick_params(axis="both", length=2.5, pad=2.5, labelsize=7)
    if edge:
        axis.yaxis.set_major_locator(MaxNLocator(4))
        axis.grid(axis="y", color="#e7ebef", zorder=-1)


def _outlet_legend(axis, has_reference, historical):
    axis.axis("off")
    handles = [Line2D([], [], color=BLUE, marker="D", lw=0, label="Fluent wet / T"),
               Line2D([], [], color=TEAL, marker="D", lw=0, label="Fluent dry")]
    if has_reference:
        label = "Testo 350 range" if historical else "Experimental range"
        handles.insert(0, Line2D([], [], color="#dfe4e9", lw=8, label=label))
    axis.legend(handles=handles, loc="center", frameon=False, fontsize=8)


def _new_figure(size, title, source):
    figure = Figure(figsize=size)
    FigureCanvasAgg(figure)
    figure.text(.085, .971, title, fontsize=15, weight="bold", color=DARK, va="top")
    figure.text(.085, .923, textwrap.fill(source, width=112), fontsize=7.5, color=DARK, va="top")
    return figure


def _notes(figure, wall_reference, outlet_reference):
    notes = []
    if outlet_reference:
        notes.append("Testo bands are short-video display ranges. Gas basis and reference O2 are unverified.")
    if wall_reference:
        notes.append("IR A/B profiles were measured at different times. Model and IR z use the recorded origins.")
    if notes:
        figure.text(.085, .048, "\n".join(notes), fontsize=7.1, color=DARK, linespacing=1.45)


def wall_plot(profile, reference, source, target, *, historical=False, gaps=None):
    with mpl.rc_context(STYLE):
        figure = _new_figure((8.25, 4.4), "Glass outer-wall temperature", source)
        axis = figure.add_axes((.085, .19, .89, .55))
        _draw_wall(axis, profile, reference, "Glass outer wall at x = 0", historical, gaps)
        _notes(figure, historical, False)
        figure.savefig(target, dpi=300)


def outlet_plot(values, references, source, target, *, historical=False):
    with mpl.rc_context(STYLE):
        figure = _new_figure((8.25, 4.9), "Outlet temperature and gas composition", source)
        grid = figure.add_gridspec(2, 4, left=.085, right=.985, bottom=.15, top=.84,
                                   hspace=.63, wspace=.57)
        for index, (key, value) in enumerate(values.items()):
            _outlet_panel(figure.add_subplot(grid[index // 4, index % 4]), key, value, references.get(key))
        _outlet_legend(figure.add_subplot(grid[1, 3]), bool(references), historical)
        _notes(figure, False, historical)
        figure.savefig(target, dpi=300)


def comparison_plot(profile, wall_reference, values, outlet_reference, source, targets,
                    *, historical_wall=False, historical_outlet=False, wall_gaps=None):
    title = "Simulation and experimental comparison" if wall_reference is not None or outlet_reference else "Simulation summary"
    if historical_wall and historical_outlet:
        title = "FGM simulation and experimental comparison"
    with mpl.rc_context(STYLE):
        figure = _new_figure((8.25, 7.65), title, source)
        grid = figure.add_gridspec(3, 4, left=.085, right=.982, bottom=.135, top=.825,
                                   height_ratios=[1.6, 1, 1], hspace=.69, wspace=.57)
        _draw_wall(figure.add_subplot(grid[0, :]), profile, wall_reference,
                   "a  Glass outer wall at x = 0", historical_wall, wall_gaps)
        for index, (key, value) in enumerate(values.items()):
            axis = figure.add_subplot(grid[1 + index // 4, index % 4])
            _outlet_panel(axis, key, value, outlet_reference.get(key), f"{chr(98 + index)}  ")
        _outlet_legend(figure.add_subplot(grid[2, 3]), bool(outlet_reference), historical_outlet)
        _notes(figure, historical_wall, historical_outlet)
        for target in targets:
            figure.savefig(target, dpi=300 if target.suffix == ".png" else None)
