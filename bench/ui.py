"""
Shared UI primitives for the report and the dashboard (the design system's Python
side; the visual source of truth is design/tokens.css + DESIGN.md).

Everything here is markup only: no colors, sizes or durations (those live in the
tokens). The shop (app/templates) never uses this module.
"""

from __future__ import annotations

from functools import lru_cache
from html import escape
from pathlib import Path

DESIGN_DIR = Path(__file__).resolve().parent.parent / "design"


@lru_cache(maxsize=None)
def design_css() -> str:
    return (DESIGN_DIR / "tokens.css").read_text()


@lru_cache(maxsize=None)
def design_js() -> str:
    return (DESIGN_DIR / "motion.js").read_text()


def esc(value: object) -> str:
    return escape(str(value), quote=True)


def document(title: str, body: str, *, assets: str = "inline", extra_head: str = "") -> str:
    """
    A full HTML page. assets="inline" embeds tokens.css + motion.js (a self-contained
    file that works offline, e.g. the report); assets="linked" references
    /design/tokens.css and /design/motion.js (the dashboard serves them). motion.js
    goes in <head> so it can mark <html class="js"> before first paint.
    """
    if assets == "inline":
        head = f"<style>{design_css()}</style><script>{design_js()}</script>"
    else:
        head = ('<link rel="stylesheet" href="/design/tokens.css">'
                '<script src="/design/motion.js"></script>')
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{esc(title)}</title>{head}{extra_head}</head><body>{body}</body></html>"
    )


# Inline stroke icons (24x24 grid, drawn with currentColor; sized by .icon).
_ICONS = {
    "check": '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    "x": '<path d="M6 6l12 12M18 6L6 18"/>',
    "chevron": '<path d="M9 6l6 6-6 6"/>',
    "runs": '<path d="M4 6h16M4 12h16M4 18h10"/>',
    "grid": '<rect x="4" y="4" width="6.5" height="6.5" rx="1.5"/><rect x="13.5" y="4" width="6.5" height="6.5" rx="1.5"/><rect x="4" y="13.5" width="6.5" height="6.5" rx="1.5"/><rect x="13.5" y="13.5" width="6.5" height="6.5" rx="1.5"/>',
    "inbox": '<path d="M4 13l2.5-7h11L20 13v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1z"/><path d="M4 13h4.5l1.5 2.5h4L15.5 13H20"/>',
    "agent": '<rect x="5" y="8" width="14" height="11" rx="3"/><path d="M12 4v4M9.5 13h.01M14.5 13h.01"/>',
    "key": '<circle cx="8" cy="15" r="3.5"/><path d="M10.5 12.5L19 4M16 7l2.5 2.5"/>',
    "gear": '<circle cx="12" cy="12" r="3"/><path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.1 2.1M16.3 16.3l2.1 2.1M5.6 18.4l2.1-2.1M16.3 7.7l2.1-2.1"/>',
    "alert": '<path d="M12 4l9 16H3z"/><path d="M12 10v4M12 17h.01"/>',
    "play": '<path d="M8 5.5v13l11-6.5z"/>',
    "bolt": '<path d="M13 3L4.5 13.5H11L10 21l8.5-10.5H12z"/>',
    "spinner": '<path d="M12 3a9 9 0 1 0 9 9"/>',
    "logo": '<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9z"/><path d="M8 12.5l3 3 5-6"/>',
}


def icon(name: str, label: str = "", cls: str = "") -> str:
    """An inline stroke SVG. Decorative unless a label is given; `cls` adds classes."""
    a11y = f'role="img" aria-label="{esc(label)}"' if label else 'aria-hidden="true"'
    return f'<svg class="icon{" " + cls if cls else ""}" viewBox="0 0 24 24" {a11y}>{_ICONS[name]}</svg>'


def chip(kind: str, text: str) -> str:
    """kind: pass | fail | warn | neutral | accent."""
    cls = "chip" if kind == "neutral" else f"chip chip-{kind}"
    return f'<span class="{cls}">{esc(text)}</span>'


def heat_level(passed: int, planned: int) -> int:
    """0..3, the heat-cell color band. 3 = every trial passed; scales to any k."""
    if planned <= 0:
        return 0
    if passed == planned:
        return 3
    return min(2, int(3 * passed / planned + 0.5))
