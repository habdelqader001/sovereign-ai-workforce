#!/usr/bin/env python3
"""Assemble the single-file dashboard from its parts.

The API serves exactly one file, src/asaw/ui/static/index.html, with a Content-Security-Policy
that allows nothing but inline style and script and requests to the page's own origin. The
sources live in src/asaw/ui/app/ so that they stay readable:

    index.template.html   page skeleton with three slots (styles, icon sprite, script)
    icons.svg             the icon sprite (symbols only; nothing is loaded from elsewhere)
    css/*.css             styles, concatenated in file-name order
    js/*.js               script parts, concatenated in file-name order inside one closure

    scripts/build_ui.py           write static/index.html
    scripts/build_ui.py --check   exit 1 if static/index.html is not what the sources produce

Standard library only, so it runs with any Python 3.8+ (the Mac that holds the sources has no
project environment). No network, no minification: the output stays reviewable.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "src" / "asaw" / "ui" / "app"
OUT = ROOT / "src" / "asaw" / "ui" / "static" / "index.html"

BANNER = ("<!-- GENERATED FILE. Edit the parts in src/asaw/ui/app/ and run scripts/build_ui.py. "
          "Changes made here are overwritten by the next build. -->")

# The page's safety rule: text from the server is only ever inserted as text nodes or plain
# attribute values. These constructs would parse a string as markup or code, so they are refused.
FORBIDDEN_JS = [
    (r"\.innerHTML\b", "innerHTML"),
    (r"\.outerHTML\b", "outerHTML"),
    (r"\binsertAdjacentHTML\b", "insertAdjacentHTML"),
    (r"\bdocument\.write(ln)?\b", "document.write"),
    (r"\beval\s*\(", "eval()"),
    (r"\bnew\s+Function\b", "new Function"),
    (r"\bcreateContextualFragment\b", "createContextualFragment"),
    (r"\bDOMParser\b", "DOMParser"),
    (r"\bsetAttribute\(\s*[\"']on", "inline event-handler attribute"),
    (r"\bsrcdoc\b", "srcdoc"),
]
# Nothing may be fetched from another origin: no absolute URLs in attributes that load things.
FORBIDDEN_HTML = [
    (r"""<(script|link|img|iframe|audio|video|source|embed|object)\b[^>]*\b(src|href|data)\s*=\s*["']?\s*(https?:)?//""",
     "a resource loaded from another origin"),
    (r"@import\b", "CSS @import"),
    (r"url\(\s*[\"']?\s*(https?:)?//", "CSS url() to another origin"),
]


def _parts(folder: str, suffix: str) -> list[Path]:
    return sorted((APP / folder).glob(f"*{suffix}"), key=lambda p: p.name)


def _no_bom(text: str) -> str:
    return text.lstrip("﻿")


def problems() -> list[str]:
    """Rule violations in the sources (empty when the page keeps its promises)."""
    found: list[str] = []
    for path in _parts("js", ".js"):
        text = path.read_text(encoding="utf-8")
        for pattern, name in FORBIDDEN_JS:
            for m in re.finditer(pattern, text):
                line = text.count("\n", 0, m.start()) + 1
                found.append(f"{path.relative_to(ROOT)}:{line}: {name} is not allowed (server text must stay text)")
        if "</script" in text.lower():
            found.append(f"{path.relative_to(ROOT)}: contains '</script', which would end the inline script")
    for path in _parts("css", ".css"):
        if "</style" in path.read_text(encoding="utf-8").lower():
            found.append(f"{path.relative_to(ROOT)}: contains '</style', which would end the inline style")
    return found


def build() -> str:
    template = _no_bom((APP / "index.template.html").read_text(encoding="utf-8"))
    css = "\n".join(f"/* ---- {p.name} ---- */\n" + _no_bom(p.read_text(encoding="utf-8")).rstrip() + "\n"
                    for p in _parts("css", ".css"))
    js_parts = "\n".join(f"  // ==== {p.name} " + "=" * max(4, 60 - len(p.name)) + "\n"
                         + _no_bom(p.read_text(encoding="utf-8")).rstrip() + "\n"
                         for p in _parts("js", ".js"))
    js = "(function () {\n  \"use strict\";\n\n" + js_parts + "})();"
    icons = _no_bom((APP / "icons.svg").read_text(encoding="utf-8")).strip()
    slots = {"/*{{CSS}}*/": css.rstrip(), "<!--{{ICONS}}-->": icons, "/*{{JS}}*/": js}
    html = template
    for marker, value in slots.items():
        if html.count(marker) != 1:
            raise SystemExit(f"index.template.html must contain {marker} exactly once")
        html = html.replace(marker, value)
    if html.count("<!--{{BANNER}}-->") != 1:
        raise SystemExit("index.template.html must contain <!--{{BANNER}}--> exactly once")
    html = html.replace("<!--{{BANNER}}-->", BANNER)
    for pattern, name in FORBIDDEN_HTML:
        m = re.search(pattern, html, flags=re.IGNORECASE)
        if m:
            raise SystemExit(f"the page would contain {name}: {m.group(0)[:80]!r}")
    return html if html.endswith("\n") else html + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="verify that static/index.html matches the sources; write nothing")
    args = ap.parse_args()
    issues = problems()
    if issues:
        print("\n".join(issues), file=sys.stderr)
        return 1
    html = build()
    if args.check:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current != html:
            print(f"{OUT.relative_to(ROOT)} is out of date: run scripts/build_ui.py", file=sys.stderr)
            return 1
        print(f"{OUT.relative_to(ROOT)} is up to date ({len(html.encode('utf-8')):,} bytes)")
        return 0
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(html, encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)} ({len(html.encode('utf-8')):,} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
