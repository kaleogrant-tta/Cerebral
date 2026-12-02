"""Cerebral chart system.

One Plotly template plus a handful of helpers so every chart in the app
shares fonts, colours, grid, hover and spacing.  This module is standalone:
it never imports cerebral_public.  Hand it the palette (the dict parsed from
theme.css :root) or let from_css() read theme.css directly.

Typical use:

    import charts
    charts.apply_charts_template(PALETTE)        # once, at startup
    fig = px.bar(...)                            # picks the template up
    charts.show(fig, key="unique_key")           # tidy + render
"""
from __future__ import annotations

import re
from pathlib import Path

import plotly.graph_objects as go
import plotly.io as pio

try:                                   # Streamlit is only needed by show()
    import streamlit as st
except Exception:                      # pragma: no cover
    st = None

TEMPLATE_NAME = "cerebral"
CSS_FILE = Path(__file__).parent / "theme.css"

BODY_FONT = "Inter, -apple-system, 'Segoe UI', Roboto, sans-serif"
MONO_FONT = "'IBM Plex Mono', ui-monospace, Menlo, Consolas, monospace"

# Consistent heights per chart type (pixels).
HEIGHTS = {"line": 340, "bar": 320, "scatter": 440, "pie": 280,
           "curve": 330, "small": 280, "heat": 360}
# Margins: tight; automargin on the axes grows them only when labels need it.
# A little air on every side: the chart sits inside a card with no padding.
MARGIN = dict(l=10, r=16, t=22, b=10, pad=4)
MARGIN_TITLED = dict(l=10, r=16, t=48, b=10, pad=4)

# Fallback palette ("Departures").  theme.css wins when it defines a name;
# these values are what charts.py asked theme.css to carry (dev/handoff/charts.md).
# Series order is the colour-blind safety mechanism: neighbours were checked
# with the dataviz validator on the card surface, so do not reorder casually.
_FALLBACK = {
    "accent": "#2B50AA", "accent-soft": "#8FA6DB", "warn": "#C4860C",
    "bad": "#8E1F2B", "good": "#1F7A4D", "muted": "#8A7F78",
    "ink": "#241812", "body": "#4A3B34", "rule": "#CFC3B4",
    "card": "#FFFDF7", "paper": "#FBF6EA", "night": "#15110F",
}
_FALLBACK_SERIES = ["#2B50AA", "#C4860C", "#128A6E", "#4E90D6", "#B4478C",
                    "#7A8B2E", "#7B55C7", "#D8728C", "#9C5A1E"]

# Hard-coded colours in tab modules that do not survive on cream paper.
# Keyed by upper-case hex; applied to trace colours by apply().
#   #00FFD4 (house aqua) is near-invisible on a light surface; heat.py already
#   darkens it to the same teal for its tables, so the two now agree.
#   #FFFFFF marker rings become the card colour.
#   #F73400 is the brand orange.  The brief keeps it for chrome only, because
#   orange-red on a chart reads as "bad"; as a series it becomes marigold.
#   Delete a line here to get the original colour back.
LEGACY_COLOURS = {"#00FFD4": "#009682", "#F73400": "#C4860C"}


# --------------------------------------------------------------- theme parse
def _parse_root(css: str) -> dict:
    """Same logic as cerebral_public._parse_root: first :root block."""
    m = re.search(r":root\s*\{(.*?)\}", css, re.S)
    if not m:
        return {}
    out = {}
    for line in m.group(1).splitlines():
        line = line.split("/*")[0]
        hit = re.match(r"\s*--([\w-]+)\s*:\s*([^;]+);", line)
        if hit:
            out[hit.group(1).strip()] = hit.group(2).strip()
    return out


def from_css(path=None) -> dict:
    """Parse the :root variables of theme.css into a palette dict."""
    p = Path(path) if path else CSS_FILE
    return _parse_root(p.read_text(encoding="utf-8"))


def _series(palette: dict) -> list:
    s = [palette[f"series-{i}"] for i in range(1, 10)
         if f"series-{i}" in palette]
    return s or list(_FALLBACK_SERIES)


def _rgba(color: str, alpha: float) -> str:
    c = (color or "").strip()
    if c.startswith("#") and len(c) in (4, 7):
        if len(c) == 4:
            c = "#" + "".join(ch * 2 for ch in c[1:])
        r, g, b = (int(c[i:i + 2], 16) for i in (1, 3, 5))
        return f"rgba({r},{g},{b},{alpha})"
    return "rgba(0,0,0,%s)" % alpha


# ----------------------------------------------------------------- template
def _hex_ok(c) -> bool:
    return isinstance(c, str) and bool(re.match(r"^#[0-9a-fA-F]{6}$", c.strip()))


def make_template(palette: dict | None = None) -> go.layout.Template:
    """Build the Cerebral Plotly template from a palette dict."""
    pal = {**_FALLBACK, **(palette or {})}
    ink, body, muted, rule = pal["ink"], pal["body"], pal["muted"], pal["rule"]
    card = pal["card"] if _hex_ok(pal["card"]) else _FALLBACK["card"]
    night = pal["night"] if _hex_ok(pal["night"]) else _FALLBACK["night"]
    accent = pal["accent"]
    grid = _rgba(rule, 0.42)
    axis_common = dict(
        showline=False, zeroline=False, ticks="",
        gridcolor=grid, gridwidth=1, zerolinecolor=_rgba(rule, 0.95),
        zerolinewidth=1, linecolor=rule,
        tickfont=dict(family=MONO_FONT, size=11, color=muted),
        title=dict(font=dict(family=BODY_FONT, size=12, color=muted),
                   standoff=10),
        automargin=True, nticks=7,
        # crosshair: a quiet dotted guide that follows the pointer
        showspikes=False, spikemode="across", spikesnap="cursor",
        spikethickness=1, spikedash="dot", spikecolor=_rgba(ink, 0.45),
    )
    colorbar = dict(thickness=10, len=0.82, outlinewidth=0, ticks="",
                    tickfont=dict(family=MONO_FONT, size=10, color=muted),
                    title=dict(font=dict(family=BODY_FONT, size=11,
                                         color=muted)))
    seq = [[0, _rgba(accent, 0.07)], [0.5, _rgba(accent, 0.5)], [1, accent]]
    layout = go.Layout(
        font=dict(family=BODY_FONT, size=12, color=body),
        colorway=_series(pal),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        margin=MARGIN,
        title=dict(font=dict(family=BODY_FONT, size=14, color=ink),
                   x=0, xanchor="left", y=0.98, yanchor="top"),
        xaxis=dict(**axis_common, showgrid=False),
        yaxis=dict(**axis_common, showgrid=True),
        legend=dict(orientation="h", x=0, xanchor="left", y=1.02,
                    yanchor="bottom", title=dict(text=""),
                    font=dict(family=BODY_FONT, size=12, color=body),
                    bgcolor="rgba(0,0,0,0)", itemsizing="constant",
                    itemwidth=30, tracegroupgap=4),
        hovermode="closest", hoverdistance=40, spikedistance=-1,
        # departures-board hover: dark slab, cream type
        hoverlabel=dict(bgcolor=night, bordercolor=night,
                        font=dict(family=BODY_FONT, size=12, color=card),
                        align="left", namelength=-1),
        transition=dict(duration=420, easing="cubic-out"),
        uirevision="cerebral",
        bargap=0.26, bargroupgap=0.08, barcornerradius=4,
        colorscale=dict(sequential=seq, sequentialminus=seq,
                        diverging=[[0, pal["bad"]], [0.5, "#EDE6D8"],
                                   [1, accent]]),
        coloraxis=dict(colorbar=colorbar),
        modebar=dict(bgcolor="rgba(0,0,0,0)", color=_rgba(muted, 0.75),
                     activecolor=ink, orientation="h"),
        annotationdefaults=dict(font=dict(family=BODY_FONT, size=11,
                                          color=muted),
                                arrowcolor=muted, arrowwidth=1),
        shapedefaults=dict(line=dict(color=muted, width=1)),
    )
    tmpl = go.layout.Template(layout=layout)
    tmpl.data.bar = [go.Bar(marker=dict(line=dict(width=0)),
                            textfont=dict(family=MONO_FONT, size=11),
                            insidetextfont=dict(family=MONO_FONT, size=11),
                            outsidetextfont=dict(family=MONO_FONT, size=11,
                                                 color=body))]
    tmpl.data.scatter = [go.Scatter(line=dict(width=2.25),
                                    textfont=dict(family=BODY_FONT, size=10,
                                                  color=body),
                                    marker=dict(size=8, colorbar=colorbar,
                                                line=dict(width=1.5,
                                                          color=card)))]
    tmpl.data.pie = [go.Pie(marker=dict(line=dict(color=card, width=2.5)),
                            textfont=dict(family=BODY_FONT, size=12),
                            insidetextfont=dict(family=BODY_FONT, size=12,
                                                color="#FFFFFF"),
                            outsidetextfont=dict(family=BODY_FONT, size=12,
                                                 color=body))]
    tmpl.data.heatmap = [go.Heatmap(xgap=2, ygap=2, colorscale=seq,
                                    colorbar=colorbar,
                                    textfont=dict(family=MONO_FONT, size=11))]
    return tmpl


def apply_charts_template(palette: dict | None = None) -> go.layout.Template:
    """Register the template as 'cerebral' and make it the default.  Call once
    at startup, before any figure is built."""
    global _PALETTE
    tmpl = make_template(palette)
    _PALETTE = {**_FALLBACK, **(palette or {})}
    pio.templates[TEMPLATE_NAME] = tmpl
    pio.templates.default = TEMPLATE_NAME
    return tmpl


_PALETTE: dict = dict(_FALLBACK)


def color(name: str = "accent") -> str:
    """A palette colour by theme.css variable name (accent, warn, series-2...)."""
    return _PALETTE.get(name) or _FALLBACK.get(name) or _FALLBACK_SERIES[0]


def _ensure_template(palette=None):
    if TEMPLATE_NAME not in pio.templates:
        apply_charts_template(palette if palette else _safe_css())


def _safe_css() -> dict:
    try:
        return from_css()
    except Exception:
        return {}


# ------------------------------------------------------------------ helpers
def fmt_money(compact: bool = True, decimals: int = 0) -> str:
    """Plotly tickformat for dollars.  compact -> $1.2k / $3M."""
    return "$~s" if compact else f"$,.{decimals}f"


def fmt_pct(decimals: int = 0, signed: bool = False) -> str:
    """Plotly tickformat for a 0-1 fraction shown as a percent."""
    return f"{'+' if signed else ''}.{decimals}%"


def _kind(fig: go.Figure) -> str:
    types = {getattr(t, "type", "") for t in fig.data}
    if types & {"pie", "sunburst", "treemap"}:
        return "pie"
    if types & {"heatmap"}:
        return "heat"
    if types == {"bar"} or types <= {"bar", "scatter"}:
        for t in fig.data:
            if t.type == "bar" and getattr(t, "orientation", None) == "h":
                return "hbar"
    if "scatter" in types:
        modes = {(getattr(t, "mode", None) or "lines") for t in fig.data
                 if t.type == "scatter"}
        if all("lines" not in m for m in modes):
            return "scatter"
        return "line"
    if "bar" in types:
        return "bar"
    return "line"


# ------------------------------------------------------------ figure polish
# Everything below only restyles a figure it is handed.  It never changes x/y
# values, axis ranges, sort order or which traces exist.

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}.*)?$")


def _is_dates(x) -> bool:
    """True when every value is a real date: a date/datetime/Timestamp object
    or an ISO 'YYYY-MM-DD' string.  Deliberately strict, so labels such as
    'May' or 'Basket 2' are never mistaken for dates."""
    try:
        import datetime as _dt
        import numpy as np
        vals = list(x) if x is not None else []
        if not vals:
            return False
        for v in vals:
            if isinstance(v, (_dt.date, _dt.datetime, np.datetime64)):
                continue
            if isinstance(v, str) and _ISO_DATE.match(v.strip()):
                continue
            return False
        return True
    except Exception:
        return False


def _weekly(x) -> bool:
    """True for a date axis stepping a week or more (weeks, months)."""
    try:
        import pandas as pd
        v = pd.to_datetime(pd.Series(list(x))).sort_values()
        step = v.diff().dropna().median()
        return step >= pd.Timedelta(days=6)
    except Exception:
        return False


def _remap(c):
    if isinstance(c, str):
        return LEGACY_COLOURS.get(c.strip().upper(), c)
    return c


def _polish_colours(fig):
    """Swap the few hard-coded hexes that fail on cream (LEGACY_COLOURS) and
    turn white separator rings into the card colour."""
    card = color("card")
    for t in fig.data:
        try:
            mk = getattr(t, "marker", None)
            if mk is not None:
                if isinstance(mk.color, str):
                    mk.color = _remap(mk.color)
                if getattr(mk, "colors", None) is not None:
                    mk.colors = [_remap(c) for c in mk.colors]
                ln = getattr(mk, "line", None)
                if ln is not None and isinstance(ln.color, str) and \
                        ln.color.strip().upper() in ("#FFFFFF", "#FFF", "WHITE"):
                    ln.color = card
            ln = getattr(t, "line", None)
            if ln is not None and isinstance(getattr(ln, "color", None), str):
                ln.color = _remap(ln.color)
        except Exception:
            continue


def _latest_bar(fig):
    """On weekly bar series, let the newest bar sit at full strength and the
    history sit slightly back.  Same colour, same heights: emphasis only.
    Skipped when the caller already colours bars point by point."""
    for t in fig.data:
        try:
            if t.type != "bar" or getattr(t, "orientation", None) == "h":
                continue
            if not isinstance(t.marker.color, str) or t.marker.opacity is not None:
                continue
            x = list(t.x) if t.x is not None else []
            if len(x) < 6 or not _is_dates(x) or not _weekly(x):
                continue
            import pandas as pd
            v = pd.to_datetime(pd.Series(x))
            last = int(v.values.argmax())
            base = t.opacity if t.opacity is not None else 1.0
            back = min(base, 0.62)
            t.opacity = 1.0
            t.marker.opacity = [1.0 if i == last else back
                                for i in range(len(x))]
        except Exception:
            continue


def _end_dots(fig):
    """A small dot on the last point of each plain solid line, so the eye
    lands on 'now'.  Drawn as its own marker-only trace (no legend entry, no
    hover) so the line itself, its legend key and its hover are untouched.
    Lines that already carry markers, dashes or fills are left alone."""
    lines = [t for t in fig.data if t.type == "scatter"]
    if not lines or len(lines) > 6:
        return
    card = color("card")
    dots = []
    for i, t in enumerate(lines):
        try:
            if getattr(t, "meta", None) == "cerebral-end-dot":
                return                      # already polished once
            mode = t.mode or "lines"
            if mode != "lines" or t.fill not in (None, "none"):
                continue
            if t.line.dash not in (None, "solid") or t.line.width == 0:
                continue
            if t.visible in (False, "legendonly"):
                continue
            n = len(t.x) if t.x is not None else 0
            if n < 3 or not _is_dates(t.x) or t.y is None:
                continue
            import pandas as pd
            xs = pd.to_datetime(pd.Series(list(t.x)))
            ys = list(t.y)
            ok = [k for k in range(n) if ys[k] is not None and ys[k] == ys[k]]
            if not ok:
                continue
            k = max(ok, key=lambda j: xs.iloc[j])
            col = t.line.color or _series(_PALETTE)[
                list(fig.data).index(t) % len(_series(_PALETTE))]
            dots.append(go.Scatter(
                x=[list(t.x)[k]], y=[ys[k]], mode="markers",
                marker=dict(size=9, color=_remap(col),
                            line=dict(width=2, color=card)),
                xaxis=t.xaxis, yaxis=t.yaxis, showlegend=False,
                hoverinfo="skip", cliponaxis=False,
                legendgroup=t.legendgroup, meta="cerebral-end-dot"))
        except Exception:
            continue
    for d in dots:
        fig.add_trace(d)


def _donut_centre(fig):
    """Name the biggest slice in the hole of a donut.  Uses the figure's own
    values; adds no new measure."""
    try:
        pies = [t for t in fig.data if t.type == "pie"]
        if len(pies) != 1 or fig.layout.annotations:
            return
        t = pies[0]
        if not t.hole or t.hole < 0.4 or t.values is None or t.labels is None:
            return
        vals = [float(v) for v in t.values]
        tot = sum(vals)
        if tot <= 0 or len(vals) < 2:
            return
        i = max(range(len(vals)), key=lambda k: vals[k])
        label = str(list(t.labels)[i])
        if len(label) > 16:
            label = label[:15] + "\u2026"
        fig.add_annotation(
            x=0.5, y=0.5, xref="paper", yref="paper", showarrow=False,
            xanchor="center", yanchor="middle", align="center",
            text=("<span style='font-family:%s;font-size:22px;color:%s'>"
                  "<b>%.1f%%</b></span><br>"
                  "<span style='font-size:11px;color:%s'>%s</span>"
                  % (MONO_FONT.replace("'", ""), color("ink"),
                     100 * vals[i] / tot, color("muted"), label.upper())))
    except Exception:
        return


def _is_words(vals) -> bool:
    try:
        vals = [v for v in list(vals)[:40] if v is not None]
        return bool(vals) and all(isinstance(v, str) for v in vals) and \
            not _is_dates(vals) and \
            any(re.search(r"[A-Za-z]", v) for v in vals)
    except Exception:
        return False


def _word_axes(fig, kind):
    """Axes that carry names (brands, categories, tiers) read as labels, so
    they take the body face; mono stays for numbers and dates.  On horizontal
    bars every bar keeps its name when there is room for it."""
    try:
        wordfont = dict(family=BODY_FONT, size=12, color=color("body"))
        cart = [t for t in fig.data if t.type in ("bar", "scatter", "heatmap")]
        if not cart:
            return
        multi = len({(getattr(t, "xaxis", None), getattr(t, "yaxis", None))
                     for t in cart}) > 1
        if multi:
            return
        if all(_is_words(t.x) for t in cart if t.x is not None) and \
                any(t.x is not None for t in cart):
            fig.update_xaxes(tickfont=wordfont)
        if all(_is_words(t.y) for t in cart if t.y is not None) and \
                any(t.y is not None for t in cart):
            fig.update_yaxes(tickfont=wordfont)
            n = len({v for t in cart for v in list(t.y)})
            h = fig.layout.height or 0
            if kind == "hbar" and n and h and (h - 60) / n >= 17 and \
                    fig.layout.yaxis.tickmode is None:
                fig.update_yaxes(tickmode="linear", dtick=1)
    except Exception:
        return


def _facet_labels(fig):
    """px writes facet-row names sideways down the right edge, where a tight
    margin clips them.  Lay them flat above each panel instead."""
    try:
        doms = [ax.domain for ax in fig.select_yaxes() if ax.domain]
        for a in fig.layout.annotations:
            if a.textangle == 90 and a.xref == "paper" and a.x is not None \
                    and a.x >= 0.97 and a.yref == "paper":
                top = None
                for d in doms:
                    if d[0] - 1e-6 <= a.y <= d[1] + 1e-6:
                        top = d[1]
                if top is None:
                    continue
                a.update(textangle=0, x=0, xanchor="left", y=top,
                         yanchor="bottom", align="left",
                         font=dict(family=BODY_FONT, size=12,
                                   color=color("body")))
    except Exception:
        return


def _legend_title(fig):
    """Drop a legend title that is just a raw column name (first_channel,
    tier, category): the entries already say what they are."""
    try:
        t = fig.layout.legend.title.text
        if t is None or re.match(r"^[a-z0-9_]+$", t.strip() or "x"):
            fig.update_layout(legend_title_text="")
    except Exception:
        return


def _hover_formats(fig, kind):
    """Full numbers in the hover even when the axis ticks are compact, and a
    readable date header on time series."""
    try:
        for ax in fig.select_yaxes():
            if ax.hoverformat is None and ax.tickformat in ("$~s", "$.2s", "$.3s"):
                ax.hoverformat = "$,.0f"
            elif ax.hoverformat is None and ax.tickformat == "~s":
                ax.hoverformat = ",.0f"
        for ax in fig.select_xaxes():
            if ax.hoverformat is None and ax.tickformat in ("$~s", "$.2s", "$.3s"):
                ax.hoverformat = "$,.0f"
        real = [t for t in fig.data if t.x is not None
                and getattr(t, "meta", None) != "cerebral-end-dot"]
        if kind not in ("pie", "heat", "hbar") and real and \
                all(_is_dates(t.x) for t in real):
            day = 86400000.0
            stops = [dict(dtickrange=[None, day * 27], value="%b %-d"),
                     dict(dtickrange=[day * 27, "M12"], value="%b '%y"),
                     dict(dtickrange=["M12", None], value="%Y")]
            for ax in fig.select_xaxes():
                if ax.hoverformat is None:
                    ax.hoverformat = "%a %b %-d, %Y"
                # terse departure-board dates: "Sep 6", "Oct '26"
                if ax.tickformat is None and not ax.tickformatstops:
                    ax.tickformatstops = stops
    except Exception:
        return


def _is_phone() -> bool:
    """Best-effort: is this session a phone browser?  Used only to switch off
    drag-to-zoom, which otherwise swallows the page scroll on a touch screen."""
    try:
        ua = st.context.headers.get("User-Agent", "") or ""
        return any(k in ua for k in ("Mobi", "Android", "iPhone"))
    except Exception:
        return False


def apply(fig: go.Figure, height: int | None = None, kind: str | None = None,
          title: str | None = None, margin: dict | None = None) -> go.Figure:
    """Retrofit an existing figure: template, spacing, hover, uirevision,
    plus the display-only finishing touches above.  Data, axis ranges and
    sort order are never touched.  Height is only set when the figure has
    none (or when passed)."""
    _ensure_template()
    kind = kind or _kind(fig)
    fig.update_layout(template=TEMPLATE_NAME, uirevision="cerebral")
    fig.update_layout(margin=MARGIN_TITLED if title or fig.layout.title.text
                      else MARGIN)
    if margin:
        fig.update_layout(margin=margin)
    if title:
        fig.update_layout(title_text=title)
    if height is not None:
        fig.update_layout(height=height)
    elif fig.layout.height is None:
        fig.update_layout(height=HEIGHTS.get(kind, HEIGHTS["line"]))
    horizontal = any(getattr(t, "orientation", None) == "h" for t in fig.data)
    if kind in ("line", "bar") and len(fig.data) > 1 and \
            fig.layout.hovermode in (None, "closest") and not horizontal:
        fig.update_layout(hovermode="x unified")
    if kind == "pie":
        fig.update_layout(margin=dict(l=8, r=8, t=14, b=14))
        _donut_centre(fig)
    if kind == "scatter":
        fig.update_xaxes(showgrid=True)
    if kind == "hbar":
        fig.update_xaxes(showgrid=True)
        fig.update_yaxes(showgrid=False)
    if kind in ("line", "bar", "small", "curve") and not horizontal:
        # pointer guide on the category/time axis; a baseline under the bars
        fig.update_xaxes(showspikes=True)
        fig.update_yaxes(zeroline=True)
        _latest_bar(fig)
        _end_dots(fig)
    if kind == "hbar":
        fig.update_xaxes(zeroline=True)
    _polish_colours(fig)
    _word_axes(fig, kind)
    _facet_labels(fig)
    _hover_formats(fig, kind)
    if _is_phone():
        # touch: drag-to-zoom would swallow the page scroll, and a narrow
        # plot wants fewer, level date labels
        if fig.layout.dragmode is None:
            fig.update_layout(dragmode=False)
        for ax in fig.select_xaxes():
            if ax.tickformatstops and ax.nticks is None:
                ax.update(nticks=4, tickangle=0)
    _legend_title(fig)
    return fig


def fig_base(title: str | None = None, height: int | None = None,
             kind: str = "line") -> go.Figure:
    """An empty figure carrying the template, ready for add_trace()."""
    _ensure_template()
    fig = go.Figure(layout=dict(template=TEMPLATE_NAME))
    return apply(fig, height=height or HEIGHTS.get(kind, HEIGHTS["line"]),
                 kind=kind, title=title)


plotly_config = {
    "displaylogo": False,
    "displayModeBar": "hover",
    "scrollZoom": False,
    "responsive": True,
    "showTips": False,
    "doubleClick": "reset",
    "modeBarButtonsToRemove": [
        "select2d", "lasso2d", "autoScale2d", "zoomIn2d", "zoomOut2d",
        "toggleSpikelines", "hoverClosestCartesian",
        "hoverCompareCartesian", "pan2d",
    ],
    "toImageButtonOptions": {"format": "png", "scale": 2},
}


# For charts whose axes are fixed (fixedrange): drop every range-changing button.
plotly_config_static = {**plotly_config, "modeBarButtonsToRemove":
                        plotly_config["modeBarButtonsToRemove"] +
                        ["zoom2d", "resetScale2d"]}


def show(fig: go.Figure, key: str, height: int | None = None,
         kind: str | None = None, margin: dict | None = None, **kw):
    """Tidy the figure and render it full-width with the shared config."""
    apply(fig, height=height, kind=kind, margin=margin)
    kw.setdefault("config", plotly_config)
    if _is_phone():
        kw["config"] = {**kw["config"], "displayModeBar": False}
    # theme=None: Streamlit's own chart theme otherwise overwrites the
    # template's fonts, hover label and colourway in the browser.
    kw.setdefault("theme", None)
    try:
        return st.plotly_chart(fig, width="stretch", key=key, **kw)
    except TypeError:                       # older Streamlit
        return st.plotly_chart(fig, use_container_width=True, key=key, **kw)
