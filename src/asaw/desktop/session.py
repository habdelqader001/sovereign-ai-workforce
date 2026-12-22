"""One run's use of a desktop: the tools an agent gets, what they return, and the record of every step.

The agent sees a screen as a short list of the things on it, each with an id, taken from the page itself or from the
accessibility information programs give. That is quicker and surer than looking at a picture, so a picture is given only when
it is asked for, or when a program names nothing that can be used. A point in a picture is given on a grid from 0 to 1000.

What is on a screen is untrusted data like any document: it is scanned for instructions and wrapped, and it never decides
what is allowed (rules.py does).
"""
from __future__ import annotations

import base64
import json
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from ..cookbooks.sanitizer import scan_untrusted
from ..schemas import ToolSpec
from .box import APPS, Desktop, DesktopError, option
from .egress import listed
from .rules import Verdict, judge

GRID = 1000
LAYOUT = ("label", "form", "table", "tbody", "tr", "td", "th", "li", "ul", "div", "span", "section", "p")      # what holds things, as a rule
PAGE_TOP = 88                          # pixels: the browser's tabs and address bar, above the page
_ID = {"type": "string", "pattern": r"^[ew][0-9]{1,6}$", "description": "The id of a thing on the screen, as listed (for example e12 or w7)."}
_POINT = {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": GRID}, "minItems": 2, "maxItems": 2,
          "description": "[x, y] in the picture of the screen, each from 0 to 1000 (left to right, top to bottom). Only when the thing has no id."}


def _spec(name: str, description: str, properties: dict[str, Any], required: list[str] | None = None) -> ToolSpec:
    return ToolSpec(name=name, description=description, parameters={"type": "object", "additionalProperties": False, "properties": properties, "required": required or []})


TOOL_SPECS: dict[str, ToolSpec] = {s.name: s for s in (
    _spec("open_app", "Start a program on the desktop, optionally with one of the documents (its id). Documents are copies in the folder Documents.",
          {"app": {"type": "string", "enum": sorted(APPS)}, "document": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$"}}, ["app"]),
    _spec("open_page", "Open a web page in the desktop's browser. Only the sites this run was allowed can be reached.",
          {"url": {"type": "string", "pattern": r"^https?://[^\s]+$", "maxLength": 1000}}, ["url"]),
    _spec("see_screen", "Look at the screen again: what is in front and the things on it with their ids. With picture=true also a picture of it, for what the list does not say (charts, layout, things without a name).",
          {"picture": {"type": "boolean"}}),
    _spec("click", "Click a thing on the screen by its id, or a point in the picture.",
          {"id": _ID, "point": _POINT, "button": {"type": "string", "enum": ["left", "right"]}, "count": {"type": "integer", "minimum": 1, "maximum": 3}}),
    _spec("type_text", "Type text, into the field with this id (its old content is replaced) or, without an id, where the cursor is. enter=true presses Enter afterwards.",
          {"text": {"type": "string", "maxLength": 8000}, "id": _ID, "enter": {"type": "boolean"}}, ["text"]),
    _spec("choose", "Choose an entry of a drop-down list on a web page, by its text.", {"id": _ID, "entry": {"type": "string", "minLength": 1, "maxLength": 200}}, ["id", "entry"]),
    _spec("press_keys", "Press a key, or keys together, for example [\"ctrl\", \"s\"] or [\"tab\"].",
          {"keys": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 20}, "minItems": 1, "maxItems": 4}}, ["keys"]),
    _spec("scroll", "Scroll the front window.", {"direction": {"type": "string", "enum": ["up", "down"]}, "pages": {"type": "integer", "minimum": 1, "maximum": 10}}, ["direction"]),
    _spec("save_file", "Keep a file from the desktop's Documents folder as a result of this run (the desktop itself is thrown away).",
          {"name": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$"}}, ["name"]),
)}
NAMES = tuple(TOOL_SPECS)


class Refused(Exception):
    """The step did not happen, and why; said to the agent."""


class Session:
    """The desktop starts with the first step that needs it, not with the run."""

    def __init__(self, folder: Path, documents: Path | None = None, sites: list[str] | None = None, artifacts: Path | None = None,
                 ask: Callable[[dict[str, Any]], str] | None = None, event: Callable[[str, dict[str, Any]], None] | None = None,
                 pictures: str = "asked", desktop: Desktop | None = None, request: str = ""):
        self.folder, self.documents, self.sites, self.artifacts = folder, documents, list(sites or []), artifacts
        self.ask = ask or (lambda _: "deny")                          # nobody there to ask: the answer is no
        self.event = event or (lambda kind, payload: None)
        self.pictures = pictures                                      # "asked": when asked for; "always": after every step
        self.desktop = desktop
        self.request = request                                        # what the person asked for, in their words
        self.steps: list[dict[str, Any]] = []
        self.last = ""                                                # what the last look at the screen said
        self.egress_seen: list[dict[str, Any]] = []
        self.allowed_sites: set[str] = set()
        self.correcting = False                                       # the work was sent back: what was sent before must not be sent twice unnoticed
        self.internal = {str(k).lower() for k in (option("internal_sites", {}) or {})}
        self.web: str | None = None                                   # the browser controller's session
        self.front: dict[str, Any] = {}
        self.things: dict[str, dict[str, Any]] = {}
        self.visual_state: str | None = None
        self.lock = threading.RLock()

    # -- life -------------------------------------------------------------------------------------------
    def open(self) -> Desktop:
        if self.desktop is None or not self.desktop._clients:
            self.folder.mkdir(parents=True, exist_ok=True)
            self.desktop = self.desktop or Desktop(self.documents, self.sites, on_request=lambda seen: self.event("desktop_connection", seen))
            self.desktop.start()
            self.event("desktop", {"action": "started", "seconds": self.desktop.started_in, "sites": self.sites})
        return self.desktop

    def correct(self) -> None:
        """From here on the run mends its work. A site allowed for the run is asked about again: the first permission was for doing it once."""
        self.correcting = True
        self.allowed_sites.clear()

    def record(self) -> str:
        """What was done, in words, from what the controllers reported: for the agent that checks the work, and for nobody to dress up."""
        out = []
        for s in self.steps:
            what = {k: v for k, v in s["arguments"].items() if k != "id"}
            out.append(f"{s['n']}. {s['action']}" + (f" on \"{s['on']}\"" if s.get("on") else "") + (f" (beside: {s['near']})" if s.get("near") and s.get("sent") else "") + (f" {json.dumps(what, ensure_ascii=False)[:400]}" if what else "") + (f" at {s['site']}" if s.get("site") else "")
                       + ("" if s.get("ok") else f" -> NOT DONE: {str(s.get('why'))[:200]}"))
        return "\n".join(out) + (f"\n\nThe screen at the end:\n{self.last[:3000]}" if self.last else "")

    def summary(self) -> dict[str, Any]:
        seen = self.egress_seen
        return {"used": bool(self.steps), "steps": len(self.steps), "not_done": sum(not s.get("ok") for s in self.steps), "asked": sum("asked" in s for s in self.steps),
                "refused": sum(s.get("decision") == "deny" for s in self.steps), "sites": self.sites, "allowed_sites": sorted(self.allowed_sites),
                "reached": sorted({e["site"] for e in seen if e["allowed"]}), "blocked": sorted({e["site"] for e in seen if not e["allowed"]})[:50]}

    def close(self) -> None:
        if self.desktop is not None:
            self.desktop.stop()
            self.egress_seen = list(self.desktop.egress.seen) if self.desktop.egress else []
            self.event("desktop", {"action": "ended", "steps": len(self.steps)})
            self.desktop = None

    # -- a step -----------------------------------------------------------------------------------------
    def run(self, name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any], bytes | None]:
        """One tool call: judged, asked about when the rules say so, done, looked at and recorded."""
        with self.lock:
            started = time.monotonic()
            self.open()
            if args.get("id") and "point" in args:                    # given both, the thing is meant: it is judged and used by its id
                args = {k: v for k, v in args.items() if k != "point"}
            thing = self._thing(args)
            site = self.front.get("site") if name != "open_app" else None
            goes_to = (urlsplit(str(args.get("url"))).hostname or "").lower() if name == "open_page" else (site or "")
            facts = {"site": site, "role": (thing or {}).get("role", "") if not args.get("point") else "", "protected": bool((thing or {}).get("protected")), "public": goes_to not in self.internal,
                     "request": self.request, "browser": bool(self.front.get("browser")), "in_toolbar": bool(args.get("point")) and args["point"][1] * (self.desktop.height if self.desktop else 800) / GRID < self.front.get("page_top", 0)}
            verdict = judge(name, args, allowed_sites=self.allowed_sites, **facts)
            step: dict[str, Any] = {"n": len(self.steps) + 1, "action": name, "arguments": args, "on": (thing or {}).get("name") or None, "near": (thing or {}).get("near") or None, "site": site, "rule": verdict.kind}
            self.steps.append(step)
            waited = 0.0
            try:
                if args.get("id"):
                    self._need(args["id"])                            # before anybody is asked about it
                if verdict.kind != "free":
                    waited = self._consent(step, verdict)
                if site and name in ("click", "type_text", "choose", "press_keys"):
                    self._still_on(site)                              # a page can move on by itself while it is thought about or asked about
                t = time.monotonic()
                said, picture = getattr(self, "_do_" + name)(**args) or "", None
                step["act_s"] = round(time.monotonic() - t, 2)
                t = time.monotonic()
                want = self.pictures != "never" and (self.pictures == "always" or (name == "see_screen" and bool(args.get("picture"))))
                text, picture = self.look(want)
                self.last = text
                step["look_s"] = round(time.monotonic() - t, 2)
                step["ok"] = True
                if site and judge(name, args, **facts | {"public": False}).kind == "ask":
                    step["sent"] = True                               # it could send or change something there, allowed or not asked about
                if args.get("picture") and self.pictures == "never":
                    said = "This run works without pictures; this is what the programs themselves say is on the screen."
                text = (said + "\n" if said else "") + text
            except Refused as exc:
                step.update(ok=False, why=str(exc))
                text, picture = f"NOT DONE: {exc}", None
            except (DesktopError, httpx.HTTPError, KeyError, ValueError, subprocess.SubprocessError) as exc:
                step.update(ok=False, why=f"{type(exc).__name__}: {str(exc)[:300]}")
                text, picture = f"NOT DONE: {step['why']}\nLook at the screen before you try again: part of it may have happened.", None
            flags = [f["pattern"] for f in scan_untrusted(text, "screen")]
            step |= {"seconds": round(time.monotonic() - started - waited, 2), "picture": self._keep(step["n"])}
            self.event("desktop_step", {k: v for k, v in step.items() if v is not None})
            meta = {"step": step["n"], "picture": bool(picture), "seconds": step["seconds"]}
            if flags:
                meta |= {"injection_flags": flags, "flag_source": site or "the desktop"}
            return text, meta, picture

    def _still_on(self, site: str) -> None:
        now = urlsplit(self._web("/state/get_current_state")["result"]["url"]).hostname
        if now != site:
            raise Refused(f"the page has moved from {site} to {now} meanwhile. Look at the screen first")

    def _consent(self, step: dict[str, Any], verdict: Verdict) -> float:
        if verdict.kind == "never":
            raise Refused(verdict.why + ". Leave it to the person who started this run and say so in the answer.")
        before = [s for s in self.steps[:-1] if s.get("sent") and s.get("site") == step["site"]] if self.correcting else []
        why = verdict.why + (f". This run has already done “{before[-1]['on'] or before[-1]['action']}” there: allowing it may do it a second time" if before else "")
        step["asked"] = why
        t = time.monotonic()
        site = step["site"] or (urlsplit(step["arguments"].get("url", "")).hostname or "")
        answer = self.ask({"step": step["n"], "action": step["action"], "arguments": step["arguments"], "on": step["on"], "near": step["near"], "site": site, "why": why, "again": bool(before)})
        step["decision"] = answer
        if answer == "site" and site:
            self.allowed_sites.add(site)
        elif answer != "once":
            raise Refused("a person was asked and did not allow it. Do not look for another way to do the same thing")
        return time.monotonic() - t

    def _keep(self, n: int) -> str | None:
        """A picture of the screen after the step, for the record. The run goes on when it cannot be made."""
        try:
            data, _ = self._shot()
            path = self.folder / f"{n:03d}.png"
            path.write_bytes(data)
            return path.name
        except (httpx.HTTPError, DesktopError, KeyError, OSError, ValueError):
            return None

    def _thing(self, args: dict[str, Any]) -> dict[str, Any] | None:
        return self.things.get(args.get("id") or "")

    # -- looking ----------------------------------------------------------------------------------------
    def _data(self, method: str, path: str, **kw: Any) -> dict[str, Any]:
        got = self.desktop.http("computer").request(method, path, **kw).json()
        if not got.get("ok"):
            raise DesktopError((got.get("error") or {}).get("message") or "the desktop refused the request")
        return got["data"]

    def _web(self, path: str, **body: Any) -> dict[str, Any]:
        client = self.desktop.http("browser")
        if self.web is None:
            self.web = client.post("/session/initiate", json={}).json()["session_id"]
        got = client.post(path, json={"session_id": self.web, **body})
        if got.status_code != 200:
            raise DesktopError(str(got.json().get("detail"))[:300])
        return got.json()

    def _shot(self) -> tuple[bytes, str]:
        state = self._data("GET", "/screenshot/", params={"display_id": "screen"})["state"]
        image = state["image"]
        if image.get("base64"):
            return base64.b64decode(image["base64"]), state["header"]["state_id"]
        return self.desktop.http("computer").get("/artifacts/" + image["artifact_id"]).content, state["header"]["state_id"]

    def look(self, picture: bool = False) -> tuple[str, bytes | None]:
        """What is on the screen now, in words, and a picture when it is wanted or nothing on the screen has a name."""
        windows = [r for r in self._data("GET", "/accessibility/windows")["roots"] if r["provider"] == "linux-x11"]
        front = next((w for w in windows if w["focused"]), None)
        self.things = {}
        if front is not None and front["app_name"].lower().startswith("chrom"):
            lines = self._look_web()
            self.front |= {"browser": True, "page_top": front["bounds"]["y"] + PAGE_TOP}
        else:
            self.front = {"title": (front or {}).get("title") or "a dialog", "site": None}
            lines = self._look_apps(front)
        others = [w.get("title") or w["app_name"] for w in windows if w is not front and not (w.get("title") or "").startswith("about:blank")]
        head = f"In front: {self.front['title']}" + (f" ({self.front['url']})" if self.front.get("url") else "") + ("\nAlso open: " + "; ".join(others[:6]) if others else "")
        if not self.things and not lines:
            lines = ["Nothing on the screen names itself."]
            picture = picture or self.pictures != "never"
        data = None
        if picture:
            data, self.visual_state = self._shot()
        room = int(option("screen_chars", 6000))
        body = "\n".join(lines)
        if len(body) > room:
            body = body[:room].rsplit("\n", 1)[0] + "\n… (more on the screen than is listed here; scroll, or look at the picture)"
        return head + "\n" + body, data

    def _look_web(self) -> list[str]:
        got = self._web("/state/get_current_state")["result"]
        site = urlsplit(got["url"]).hostname or "an empty page"
        self.front = {"title": got.get("title") or "browser", "url": got["url"], "site": site}
        lines: list[str] = []
        said = ""                                                     # the text just before a field is what a person calls it
        near: list[str] = []                                          # the words since the last thing that can be used: they tell one "Pay" from the next
        naming: tuple[str, int] | None = None                         # a link or button that waits for its text, which comes just below it
        for line in str(got["interactive_elements"]).replace("|SHADOW(open)|", "").split("\n"):
            depth, text = len(line) - len(line.lstrip()), line.strip()
            if not text:
                continue
            m = re.match(r"^\*?\[(\d+)\]<(\w+)\s*(.*?)\s*/?>$", text)
            if m is None:
                if naming and depth >= naming[1] and not self.things[naming[0]]["name"]:
                    self.things[naming[0]]["name"] = text[:80]
                    lines[-1] += f' "{text[:200]}"'
                    if self.things[naming[0]]["role"] in LAYOUT:
                        near.append(text[:60])
                else:
                    lines.append("  " * min(depth, 6) + text)
                    near.append(text[:60])
                said, naming = text[:80], None
                continue
            tag, facts = m.group(2).lower(), m.group(3)
            listing = re.search(r"count=(\d+),options=([^),]*)", facts)
            facts = re.sub(r"\s*compound_components=.*$", "", facts)
            if listing:                                               # only the first few are told here; choose knows them all
                facts += f" {listing.group(1)} entries, the first are: {listing.group(2)}"
            typed = re.search(r"\btype=(\w+)", facts)
            role = {"a": "link"}.get(tag, tag)
            if tag == "input" and typed and typed.group(1) in ("submit", "button", "checkbox", "radio", "password", "image", "file"):
                role = typed.group(1)
            called = re.search(r"\b(?:aria-label|placeholder|title|value)=([^=]+?)(?=\s\w[\w-]*=|$)", facts)
            field = role in ("input", "textarea", "select", "password", "file")          # a box to tick has its text behind it, a field before it
            name = said if field else (called.group(1).strip() if called else "")
            key = "w" + m.group(1)
            self.things[key] = {"web": int(m.group(1)), "role": role, "name": name, "protected": role == "password", "near": " · ".join(near[-5:]) if role not in LAYOUT else ""}
            if role in ("tr", "li") or role not in LAYOUT:
                near = []                                             # a new row, or something that was used up by its own words
            naming = None if name or field else (key, depth + (role not in ("checkbox", "radio")))
            if role != "label":                                       # its text says what it is; the field after it is what is used
                lines.append("  " * min(depth, 6) + " ".join(x for x in (key, role, facts) if x))
            else:
                naming = None
        below = got.get("scroll_info", {}).get("pixels_below") or 0
        if below > 50:
            lines.append(f"({below} pixels more below: scroll down)")
        return lines

    def _look_apps(self, front: dict[str, Any] | None) -> list[str]:
        """The programs' own description of what they show. A dialog is part of its program here, though no list of windows names it."""
        roots = [r for r in self._data("GET", "/accessibility/roots")["roots"] if r["kind"] == "application" and not r["app_name"].lower().startswith("chrom")]
        if front is not None:
            roots = [r for r in roots if r.get("pid") == front.get("pid")] or roots
        lines: list[str] = []
        for root in roots:
            state = self._data("POST", "/accessibility/snapshot", json={"scope": {"type": "root", "root_id": root["root_id"]}, "view": "actionable", "retain": True, "max_nodes": int(option("screen_things", 600)), "max_depth": 30})["state"]
            nodes = list(_nodes(state))
            dialogs = [n for n in nodes if n["role"] == "dialog" and n.get("bounds")]
            keep = _below(nodes, dialogs[-1]["ref"]) if dialogs else nodes          # an open dialog takes all input
            if dialogs:
                self.front["title"] = "dialog: " + ((dialogs[-1]["name"].get("value") or "").strip() or "untitled")
            seen_text = set()
            for n in keep:
                name = (n["name"].get("value") or "").strip()
                value = str(n["value"].get("value") if n["value"]["status"] == "present" else n["text"].get("value") or "").replace("\ufffc", "").strip()
                if not n.get("bounds") or not n.get("visible"):
                    continue
                acts = [a for a in n["actions"] if a != "focus"]
                if n["actions"] and (acts or n["role"] in ("text", "cell", "table_cell", "table")):
                    key = "e" + n["ref"][2:]
                    self.things[key] = {"ref": n["ref"], "state": state["header"]["state_id"], "role": n["role"], "name": name or value[:60], "bounds": n["bounds"], "actions": n["actions"], "protected": n["protected"]}
                    marks = [s for s in n["states"] if s in ("checked", "selected", "focused", "expanded", "pressed")]
                    lines.append(f"{key} {n['role']} \"{name}\"" + (f" = {value[:200]!r}" if value and value != name else "") + (f" ({', '.join(marks)})" if marks else ""))
                elif (value or name) and n["role"] in ("label", "text", "heading", "paragraph", "status_bar", "alert", "static_text", "table_cell", "cell") and (value or name) not in seen_text:
                    seen_text.add(value or name)
                    lines.append(f"- {(value or name)[:400]}")
        return lines

    # -- doing ------------------------------------------------------------------------------------------
    def _act(self, state: str, *actions: dict[str, Any]) -> None:
        got = self._data("POST", "/actions", json={"state_id": state, "actions": list(actions)})
        for r in got["results"]:
            if r["execution"]["status"] != "dispatched":
                raise DesktopError((r.get("error") or {}).get("message") or f"the step was {r['execution']['status']}")

    def _need(self, id: str) -> dict[str, Any]:
        thing = self.things.get(id)
        if thing is None:
            raise Refused(f"nothing on the screen has the id {id} now. Ids change with the screen; use one from the latest list")
        return thing

    def _do_open_app(self, app: str, document: str | None = None) -> str:
        if document and not (self.documents and (self.documents / document).is_file()):
            raise Refused(f"there is no document {document}")
        before = self._front_id()
        self.desktop.launch(app, document)
        end = time.monotonic() + float(option("app_start_s", 20))
        while self._front_id() == before and time.monotonic() < end:
            time.sleep(0.15)
        time.sleep(0.5)                                               # the window is there; let it draw
        return ""

    def _front_id(self) -> str:
        res = subprocess.run(["docker", "exec", "-e", "DISPLAY=:1", "-e", "XAUTHORITY=/tmp/.Xauthority", self.desktop.name, "xprop", "-root", "_NET_ACTIVE_WINDOW"], capture_output=True, text=True, timeout=15)
        return res.stdout.strip()

    def _do_open_page(self, url: str) -> str:
        host = urlsplit(url).hostname or ""
        if not self.sites or not listed(host, self.desktop.egress.sites if self.desktop.egress else []):
            raise Refused(f"{host} is not one of the sites this run may reach" + (f" ({', '.join(self.sites)})" if self.sites else ": it was given none"))
        self._web("/navigation/go_to_url", url=url)
        subprocess.run(["docker", "exec", "-e", "DISPLAY=:1", "-e", "XAUTHORITY=/tmp/.Xauthority", self.desktop.name, "wmctrl", "-xa", "chromium"], capture_output=True, timeout=15)
        return ""

    def _do_see_screen(self, picture: bool = False) -> str:
        return ""

    def _do_click(self, id: str | None = None, point: list[int] | None = None, button: str = "left", count: int = 1) -> str:
        if (id is None) == (point is None):
            raise Refused("give either the id of a thing or a point")
        if point is not None:
            self._pixel_click(point[0] * self.desktop.width / GRID, point[1] * self.desktop.height / GRID, button, count)
            return ""
        thing = self._need(id)
        if "web" in thing:
            self._web("/interaction/click_element", index=thing["web"])
        elif button == "left" and count == 1 and {"press", "invoke", "select"} & set(thing["actions"]):
            self._act(thing["state"], {"action": next(a for a in ("press", "invoke", "select") if a in thing["actions"]), "target": {"ref": thing["ref"]}})
        else:
            b = thing["bounds"]
            self._pixel_click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2, button, count)
        time.sleep(0.25)
        return ""

    def _pixel_click(self, x: float, y: float, button: str = "left", count: int = 1) -> None:
        _, state = self._shot()
        self._act(state, {"action": "click", "target": {"point": {"space": "capture_px", "x": min(round(x), self.desktop.width - 1), "y": min(round(y), self.desktop.height - 1)}}, "button": button, "count": count})
        time.sleep(0.15)

    def _keys(self, *actions: dict[str, Any]) -> None:
        _, state = self._shot()
        self._act(state, *[{"target": {"focused": True}, **a} for a in actions])

    def _do_type_text(self, text: str, id: str | None = None, enter: bool = False) -> str:
        thing = self._need(id) if id else None
        if thing and "web" in thing:
            self._web("/interaction/input_text", index=thing["web"], text=text)
        elif thing and "set_text" in thing["actions"]:
            self._act(thing["state"], {"action": "set_text", "target": {"ref": thing["ref"]}, "text": text})
        else:
            if thing:
                self._do_click(id=id)
            self._keys({"action": "type_text", "text": text})
        if enter:
            if thing and "web" not in thing and "set_text" in thing["actions"]:
                self._do_click(id=id)
            self._keys({"action": "key_press", "key": "enter"})
        time.sleep(0.25)
        return ""

    def _do_choose(self, id: str, entry: str) -> str:
        thing = self._need(id)
        if "web" not in thing:
            raise Refused("this works on web pages; in a program, click the list and then the entry")
        got = self._web("/interaction/get_dropdown_options", index=thing["web"])["result"]
        entries = got.get("options") if isinstance(got, dict) else got
        entries = json.loads(entries) if isinstance(entries, str) else entries or []
        for e in entries:
            if entry.strip().lower() in (str(e.get("text")).strip().lower(), str(e.get("value")).strip().lower()):
                self._web("/interaction/select_dropdown_option", index=thing["web"], option_index=str(e["index"]))
                return ""
        raise Refused(f"the list has no entry {entry!r}. It has: " + "; ".join(str(e.get("text")) for e in entries[:60]))

    def _do_press_keys(self, keys: list[str]) -> str:
        names = [{"control": "ctrl", "return": "enter", "escape": "esc", "del": "delete"}.get(k.lower(), k.lower()) for k in keys]
        self._keys({"action": "hotkey", "keys": names} if len(names) > 1 else {"action": "key_press", "key": names[0]})
        time.sleep(0.3)
        return ""

    def _do_scroll(self, direction: str, pages: int = 1) -> str:
        if self.front.get("site") and self.web:
            self._web("/interaction/scroll", x=0, y=(1 if direction == "down" else -1) * 600 * pages)
        else:
            _, state = self._shot()
            self._act(state, {"action": "scroll", "target": {"point": {"space": "capture_px", "x": self.desktop.width // 2, "y": self.desktop.height // 2}}, "direction": direction, "amount": 5 * pages})
        time.sleep(0.2)
        return ""

    def _do_save_file(self, name: str) -> str:
        from ..sandbox import safefiles
        if self.artifacts is None:
            raise Refused("this run keeps no files")
        size = int(option("max_file_mb", 20)) * 1024 * 1024
        res = subprocess.run(["docker", "exec", self.desktop.name, "head", "-c", str(size + 1), f"/home/agent/Documents/{name}"], capture_output=True, timeout=30)
        if res.returncode != 0:
            have = subprocess.run(["docker", "exec", self.desktop.name, "ls", "/home/agent/Documents"], capture_output=True, text=True, timeout=15).stdout.split()
            raise Refused(f"there is no {name} in Documents. It holds: {', '.join(have[:30])}")
        if len(res.stdout) > size:
            raise Refused("the file is too large to keep")
        self.artifacts.mkdir(parents=True, exist_ok=True)
        folder = safefiles.open_folder(self.artifacts)
        try:
            safefiles.write_in(folder, name, res.stdout)
        finally:
            import os
            os.close(folder)
        return f"kept artifacts/{name} ({len(res.stdout)} bytes)"


def _nodes(x: Any):
    if isinstance(x, dict):
        if "ref" in x and "role" in x:
            yield x
        for v in x.values():
            yield from _nodes(v)
    elif isinstance(x, list):
        for v in x:
            yield from _nodes(v)


def _below(nodes: list[dict[str, Any]], ref: str) -> list[dict[str, Any]]:
    inside = {ref}
    out = []
    for n in nodes:                                                   # parents come before their children
        if n.get("parent_ref") in inside:
            inside.add(n["ref"])
            out.append(n)
    return out
