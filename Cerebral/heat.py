"""
heat.py -- heat-shaded tables for Cerebral, in the style of the Tableau
decks (blue/teal/slate gradients with contrast-flipped text), in the
"Departures" palette: every ramp runs from the card colour to a theme colour.

Deliberately does NOT use Styler.background_gradient, which needs matplotlib.
Colours are interpolated here in pure Python, so this works on the Streamlit
Cloud image without adding a dependency.

    from heat import heat_table, PALETTES

    st.dataframe(heat_table(df, {"Repeat rate": "blue",
                                 "LTV": "green"},
                            fmt={"LTV": "${:,.0f}",
                                 "Repeat rate": "{:.1%}"}))

Scaling is per column by default (each column normalised over its own
range), matching how the decks shade. Pass axis="table" to scale a block of
columns against a shared range -- right when the columns are comparable
(e.g. basket 1/2/3 values) and wrong when they are not.
"""

from __future__ import annotations

import pandas as pd

# Dark endpoints, "Departures" palette. The names are the ones callers already
# pass (blue, green, ...); each now points at the matching theme colour so the
# tables sit with the charts on the cream page. The light end of every ramp is
# the card colour with a little of the dark end mixed in, so low values stay
# legible and never look like a white hole in the paper.
_CARD = (255, 253, 247)
_INK = (29, 21, 18)
_DARK = {
    "blue":   (43, 80, 170),      # --accent, airmail blue
    "green":  (18, 138, 110),     # --series-3, teal
    "slate":  (74, 59, 52),       # warm ink
    "aqua":   (0, 150, 130),      # house aqua, darkened (same as charts.py)
    "red":    (142, 31, 43),      # --bad, oxblood
    "brown":  (156, 90, 30),      # --series-9, copper
    "grey":   (116, 101, 90),     # --muted
}
_THEME_NAME = {"blue": "accent", "green": "series-3", "red": "bad", "brown": "series-9"}


def _hex_rgb(h):
    h = str(h).strip().lstrip("#")
    if len(h) != 6:
        raise ValueError(h)
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _theme_darks():
    """Dark endpoints, read from theme.css through charts.py when it is there."""
    out = dict(_DARK)
    try:
        import charts
        for name, var in _THEME_NAME.items():
            try:
                out[name] = _hex_rgb(charts._PALETTE.get(var) or "")
            except Exception:
                pass
    except Exception:
        pass
    return out


def _ramp(dark, light_mix=0.10):
    light = tuple(round(_CARD[i] + (dark[i] - _CARD[i]) * light_mix) for i in range(3))
    return (light, dark)


# (light, dark) endpoints.
PALETTES = {name: _ramp(dark) for name, dark in _theme_darks().items()}

# Below this relative luminance the cell gets white text.
_DARK_CUTOFF = 0.55


def _lerp(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _luminance(rgb):
    r, g, b = (c / 255 for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _css(rgb):
    fg = "#FFFDF7" if _luminance(rgb) < _DARK_CUTOFF else "#1D1512"
    return "background-color: rgb(%d,%d,%d); color: %s;" % (*rgb, fg)


def _norm(series, lo=None, hi=None, reverse=False):
    s = pd.to_numeric(series, errors="coerce")
    lo = s.min() if lo is None else lo
    hi = s.max() if hi is None else hi
    if pd.isna(lo) or pd.isna(hi) or hi == lo:
        return pd.Series([0.5] * len(s), index=s.index).where(s.notna())
    t = (s - lo) / (hi - lo)
    return (1 - t) if reverse else t


def heat_table(df: pd.DataFrame,
               shading: dict,
               fmt: dict | None = None,
               reverse: tuple = (),
               axis: str = "column",
               na_rep: str = "-"):
    """Return a Styler with per-cell background shading.

    df       -- values must be numeric in the shaded columns; format via fmt
    shading  -- {column: palette_name}; columns absent from df are ignored
    fmt      -- {column: format string}, e.g. "${:,.0f}" or "{:.1%}"
    reverse  -- columns where LOW values should read as "good" (dark)
    axis     -- "column" scales each column separately;
                "table" scales every shaded column against one shared range
    """
    shading = {k: v for k, v in (shading or {}).items() if k in df.columns}
    # Streamlit prints a missing number as the word "None", which reads like
    # a value. A formatted number column that has a blank is written out as
    # text here (blank -> na_rep); its shading is still worked out from the
    # numbers. blank_config() gives the column_config that keeps such a
    # column right-aligned.
    disp, text_cols = _blank_safe(df, fmt, na_rep)
    styler = disp.style

    shared_lo = shared_hi = None
    if axis == "table" and shading:
        block = pd.concat([pd.to_numeric(df[c], errors="coerce")
                           for c in shading], axis=0)
        shared_lo, shared_hi = block.min(), block.max()

    for col, pal_name in shading.items():
        lo, hi = PALETTES.get(pal_name, PALETTES["slate"])
        t = _norm(df[col],
                  shared_lo if axis == "table" else None,
                  shared_hi if axis == "table" else None,
                  reverse=col in reverse)

        def _style(_s, _t=t, _lo=lo, _hi=hi):
            return [_css(_lerp(_lo, _hi, v)) if pd.notna(v) else ""
                    for v in _t]

        styler = styler.apply(_style, subset=[col])

    if fmt:
        styler = styler.format({k: v for k, v in fmt.items()
                                if k in df.columns and k not in text_cols},
                               na_rep=na_rep)

    styler = styler.set_properties(**{"text-align": "right"})
    try:
        styler.cb_text_cols = list(text_cols)
    except Exception:
        pass
    return styler


BLANK_AS_TEXT = False   # True prints blanks as a dash but makes the column sort as text


def _blank_safe(df, fmt, na_rep):
    """(display frame, [columns turned to text])."""
    disp, text_cols = df, []
    if not BLANK_AS_TEXT:
        return disp, text_cols
    for col, f in (fmt or {}).items():
        if col not in df.columns or isinstance(df[col], pd.DataFrame):
            continue
        s = df[col]
        if not pd.api.types.is_numeric_dtype(s) or not s.isna().any():
            continue
        if disp is df:
            disp = df.copy()
        try:
            disp[col] = [na_rep if pd.isna(v) else (f(v) if callable(f) else f.format(v))
                         for v in s]
        except Exception:
            disp[col] = s
            continue
        text_cols.append(col)
    return disp, text_cols


def blank_config(styler, base=None):
    """column_config for a heat_table() result: the columns that were written
    out as text (because they hold blanks) stay right-aligned like numbers.
    `base` is an existing column_config dict to add to."""
    cfg = dict(base or {})
    cols = getattr(styler, "cb_text_cols", None) or []
    if not cols:
        return cfg or None
    try:
        import streamlit as _st
        for c in cols:
            old = cfg.get(c)
            new = _st.column_config.TextColumn(alignment="right")
            if isinstance(old, dict) and old.get("help"):
                new["help"] = old["help"]
            cfg[c] = new
    except Exception:
        pass
    return cfg or None


def show_heat(st, df, shading, fmt=None, reverse=(), axis="column",
              hide_index=True, height=None):
    """st.dataframe wrapper that tolerates both width APIs."""
    sty = heat_table(df, shading, fmt, reverse, axis)
    kw = {"hide_index": hide_index}
    if height:
        kw["height"] = height
    cfg = blank_config(sty)
    if cfg:
        kw["column_config"] = cfg
    try:
        return st.dataframe(sty, width="stretch", **kw)
    except TypeError:
        return st.dataframe(sty, use_container_width=True, **kw)


def matrix_heat(st, df, fmt="{:.1%}", palette="blue", reverse=False,
                axis="table"):
    """Shade a whole pivot table (index labels kept, all columns numeric)."""
    shading = {c: palette for c in df.columns}
    rev = tuple(df.columns) if reverse else ()
    sty = heat_table(df.reset_index(), shading,
                     {c: fmt for c in df.columns}, rev, axis)
    kw = {"hide_index": True}
    cfg = blank_config(sty)
    if cfg:
        kw["column_config"] = cfg
    try:
        return st.dataframe(sty, width="stretch", **kw)
    except TypeError:
        return st.dataframe(sty, use_container_width=True, **kw)
