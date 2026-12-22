"""What the AI System Assistant does on the Spark's own screen: its tools, and the rules every step goes through.

The screen belongs to the operator, who may allow all of it. The rules are there for what the model could do without them:

  free      looking, moving around, opening programs and menus
  ask       a step that changes something. With full control for the session it is done without asking
  serious   deleting, sending or paying, signing out or switching off, giving a program access: asked about every time
  person    a password: the operator types it, it goes to the field in front and the model never sees it
  never     the dashboard's own page (its approvals are the operator's), keyrings and password managers, files with keys, and in a terminal
            every command that is never run (sysadmin/commands.py)

What a click does can only be told from the name of the thing and the window it is in. That is a good guess and not a proof, which is why commands
stay the first choice wherever a command can do the work.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..config import settings
from ..cookbooks.sanitizer import scan_untrusted
from ..sysadmin import commands, runner
from .box import DesktopError, option
from .screen import PROGRAM, Screen
from .session import GRID, Refused, Session, _below, _nodes, _spec, _ID, _POINT

FREE, ASK, SERIOUS, PERSON, NEVER = "free", "ask", "serious", "person", "never"

SCREEN_TOOLS = {s.name: s for s in (
    _spec("open_program", "Start a program of the Spark's menu by its name (for example Settings, Files, Text Editor, Google Chrome), optionally with the full path of a file to open in it.",
          {"program": {"type": "string", "pattern": PROGRAM}, "file": {"type": "string", "pattern": r"^/[^\x00\n]{1,600}$"}}, ["program"]),
    _spec("see_screen", "Look at the screen: the window in front and the things on it with their ids. With picture=true also a picture, for what the list does not say.", {"picture": {"type": "boolean"}}),
    _spec("click", "Click a thing on the screen by its id, or a point in the picture when it has none.",
          {"id": _ID, "point": _POINT, "button": {"type": "string", "enum": ["left", "right"]}, "count": {"type": "integer", "minimum": 1, "maximum": 3}}),
    _spec("type_text", "Type text into the field with this id (its content is replaced) or, without an id, where the cursor is. enter=true presses Enter afterwards. Never for a password.",
          {"text": {"type": "string", "minLength": 1, "maxLength": 4000}, "id": _ID, "enter": {"type": "boolean"}}, ["text"]),
    _spec("enter_password", "For a password field: the operator is asked and types the password; you never see it. enter=true presses Enter afterwards.", {"id": _ID, "enter": {"type": "boolean"}}, ["id"]),
    _spec("press_keys", "Press a key, or keys together, for example [\"ctrl\", \"s\"] or [\"tab\"].", {"keys": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 20}, "minItems": 1, "maxItems": 4}}, ["keys"]),
    _spec("scroll", "Scroll the window in front.", {"direction": {"type": "string", "enum": ["up", "down"]}, "pages": {"type": "integer", "minimum": 1, "maximum": 10}}, ["direction"]),
    _spec("switch_window", "Bring another open window to the front, by its title or a part of it.", {"title": {"type": "string", "minLength": 1, "maxLength": 200}}, ["title"]),
)}

# What a thing is called when using it removes something, sends something, ends something or gives something access.
_SERIOUS = re.compile(
    r"\b(delete|remove|erase|trash|empty|format|wipe|reset|discard|(?:don.?t|without) sav\w+|overwrite|replace|uninstall|unpair|forget|clear (?:all|data|history|browsing)|"
    r"send|submit|post|publish|share|upload|pay|buy|order|purchase|checkout|transfer|donate|sign|reply|comment|invite|"
    r"power off|shut ?down|restart|reboot|log ?out|sign ?out|suspend|hibernate|kill|end process|stop|terminate|disable|turn off|"
    r"allow|authori[sz]e|grant|accept|agree|trust|unlock|connect)\b", re.I)
_BENIGN = re.compile(
    r"^(cancel|close|back|forward|next|previous|search|find|menu|main menu|open menu|minimi[sz]e|maximi[sz]e|restore|refresh|reload|help|about|details|show|view|home|up|down|expand|collapse|"
    r"more|new tab|new window|options|preferences|settings|properties|zoom in|zoom out)\b[^/]*$|\bmenu$", re.I)
_VAULTS = re.compile(r"seahorse|keepass|bitwarden|1password|kwallet|passwords and keys", re.I)
_BROWSERS = re.compile(r"chrom|firefox|brave|edge|epiphany", re.I)
_KEY_NAMES = re.compile(r"^(id_(rsa|dsa|ecdsa|ed25519)(_\w+)?|actions\.jsonl|policy\.yaml|shadow|sudoers|tokens?|\.netrc)$", re.I)      # a title often leaves the folder out
_FILES = re.compile(r"nautilus|nemo|thunar|dolphin|caja", re.I)
_MOVING = {"tab", "left", "right", "up", "down", "home", "end", "page_up", "page_down", "pageup", "pagedown", "esc", "escape", "f5", "shift"}
_CONTROLS = ("button", "push_button", "toggle_button", "checkbox", "radio_button", "switch", "combobox", "menu", "menu_item", "link", "spin_button", "slider", "text", "text_field", "entry", "table", "terminal", "password", "password_text", "password_field")
_ITEMS = ("list_item", "cell", "table_cell", "tree_item", "icon", "option", "tab")
_LOOKING = ("tab", "menu", "combobox", "link", "list", "list_item", "cell", "table_cell", "tree_item", "icon", "entry", "text", "text_field", "password_field", "label", "heading", "scrollbar", "option", "expander", "image", "scroll_pane", "table", "terminal")


@dataclass
class Place:
    """Where a step would happen, from what the screen says of itself."""
    title: str = ""
    program: str = ""
    terminal: bool = False
    typed: str = ""                       # what was typed into the terminal since the last Enter
    words: tuple[str, ...] = ()           # the names of the buttons that are shown
    selected: tuple[str, ...] = ()        # the files or rows that are selected

    @property
    def dashboard(self) -> bool:
        return "sovereign ai workforce" in self.title.lower()

    @property
    def secret(self) -> bool:
        return any(commands.SECRET_PATHS.search(w) or commands.OWN_FILES.search(w) or _KEY_NAMES.match(w) for w in re.split(r"[\s()\[\]\"'“”*]+", self.title) if w)


@dataclass
class Rule:
    kind: str
    why: str = ""


def own_address(url: str) -> bool:
    """The dashboard, or the gateway in front of it, by the address it has on this machine."""
    parts = urlsplit(url if "://" in url else "http://" + url)
    try:
        port = parts.port
    except ValueError:
        return False
    return port in (int(settings().get("api.port", 8700)), 8780)


def _names_secret(text: str) -> bool:
    return any(commands.SECRET_PATHS.search(w) or commands.OWN_FILES.search(w) for w in re.split(r"[\s\"'=;|<>]+", text.replace("file://", "")) if w)


def terminal_rule(line: str, home: str) -> Rule:
    """A command typed into a terminal window is held to the same rules as one that is run without a window."""
    v = commands.classify(line, home)
    if v.kind == commands.BLOCKED:
        return Rule(NEVER, v.reason)
    if v.root:
        return Rule(NEVER, "commands with sudo go through run_command, where the operator types the password")
    if v.kind == commands.READ:
        return Rule(FREE)
    if commands.serious(line, v):
        return Rule(SERIOUS, v.warnings[0] if v.warnings else "what this command does could not be checked")
    return Rule(ASK, "this command changes something")


def judge(tool: str, args: dict[str, Any], place: Place, *, role: str = "", name: str = "", protected: bool = False, single_line: bool = False, home: str = "~") -> Rule:
    if tool in ("see_screen", "scroll", "switch_window"):
        return Rule(FREE)
    if tool == "open_program":
        if args.get("file") and _names_secret(args["file"]):
            return Rule(NEVER, "that file holds keys or belongs to the assistant's own rules")
        if _VAULTS.search(args.get("program", "")):
            return Rule(NEVER, "keyrings and password managers are the operator's")
        return Rule(FREE)
    if place.dashboard:
        return Rule(NEVER, "this is the dashboard: its approvals are the operator's, not the assistant's")
    if _VAULTS.search(place.program) or _VAULTS.search(place.title):
        return Rule(NEVER, "keyrings and password managers are the operator's")
    if place.secret:
        return Rule(NEVER, "the file in front holds keys or belongs to the assistant's own rules")
    if not place.title and not place.program and tool in ("press_keys", "type_text"):
        return Rule(NEVER, "no window is in front, so this would go nowhere")
    if tool == "enter_password":
        return Rule(PERSON, "the password goes to the field in front") if protected else Rule(NEVER, "that is not a password field, so a password typed there could be read")
    if tool == "type_text":
        text = args.get("text", "")
        if protected:
            return Rule(NEVER, "it is a password field; use enter_password, so that the operator types it")
        if place.terminal:
            if "\n" in text or "\r" in text:
                return Rule(NEVER, "it is several lines; type one command at a time")
            rule = terminal_rule((place.typed + text).strip() or "true", home)
            return rule if rule.kind == NEVER or args.get("enter") else Rule(FREE)
        if _names_secret(text) or (_BROWSERS.search(place.program) and any(own_address(w) for w in text.split() if ":" in w)):
            return Rule(NEVER, "it leads to a file with keys or to the dashboard")
        if args.get("enter") and any(_SERIOUS.search(w) for w in place.words):
            return Rule(SERIOUS, "Enter may press a button of this window that sends, deletes or confirms something")
        if single_line and not args.get("enter"):
            return Rule(FREE)
        return Rule(ASK, "this writes into the window" + (" and confirms it" if args.get("enter") else ""))
    if tool == "press_keys":
        keys = {str(k).lower() for k in args.get("keys", [])}
        if place.terminal and keys & {"enter", "return", "kp_enter"}:
            return terminal_rule(place.typed.strip(), home) if place.typed.strip() else Rule(SERIOUS, "it runs a line that the assistant did not type")
        if place.terminal and (keys & {"v", "insert", "up", "down", "r"} and keys & {"ctrl", "shift"} or keys & {"up", "down"}):
            return Rule(NEVER, "a line that comes from elsewhere cannot be checked; type the command")
        if keys & {"delete", "del"} and (_FILES.search(place.program) or "shift" in keys):
            return Rule(SERIOUS, "it deletes what is selected" + (": " + ", ".join(place.selected[:5]) + (" and more" if len(place.selected) > 5 else "") if place.selected else ""))
        if keys <= _MOVING or keys in ({"ctrl", "f"}, {"ctrl", "c"}, {"alt", "tab"}, {"ctrl", "tab"}, {"ctrl", "l"}):
            return Rule(FREE)
        if keys & {"enter", "return", "kp_enter", "space"} and any(_SERIOUS.search(w) for w in (*place.words, name)):
            return Rule(SERIOUS, "it may press a button of this window that sends, deletes or confirms something")
        return Rule(ASK, "these keys can change something")
    if tool == "click":
        if place.terminal and args.get("button") == "right":
            return Rule(NEVER, "pasting into a terminal cannot be checked; type the command")
        if place.terminal and name and re.search(r"\bpaste\b", name, re.I):
            return Rule(NEVER, "pasting into a terminal cannot be checked; type the command")
        if name and role not in ("list_item", "cell", "table_cell", "tree_item", "icon", "text", "text_field", "entry", "label", "heading", "terminal", "table", "list") and _SERIOUS.search(name):
            return Rule(SERIOUS, "its name says that it deletes, sends, ends or allows something")
        if args.get("button") == "right" or (role in _LOOKING and int(args.get("count") or 1) == 1) or (name and _BENIGN.match(name)):
            return Rule(FREE)
        if int(args.get("count") or 1) > 1 and role in _ITEMS:
            return Rule(ASK, "a double click opens this, and starts it when it is a program")
        if not name and any(_SERIOUS.search(w) for w in place.words):
            return Rule(SERIOUS, "it does not say what it is, and something here deletes, sends, ends or allows: " + ", ".join([w for w in place.words if _SERIOUS.search(w)][:3]))
        return Rule(ASK, f"this {role.replace('_', ' ')} can change something" if role else "nothing here says what is at this point")
    return Rule(NEVER, "there is no such tool")


@dataclass
class Step:
    """A step that was judged and not yet done."""
    n: int
    tool: str
    args: dict[str, Any]
    rule: Rule
    say: str
    near: str
    where: str
    before: dict[str, Any] | None = None


class Control(Session):
    """The assistant's hands on the screen. The caller asks the operator (sysadmin/assistant.py); here a step is judged, done and looked at."""

    def __init__(self, folder: Path, sees: bool = True, home: str | None = None, screen: Screen | None = None):
        super().__init__(folder, pictures="asked" if sees else "never")
        self.home = home or str(Path.home())
        self.desktop = screen
        self.place = Place()
        self.count = 0

    def open(self) -> Screen:
        if self.desktop is not None and self.desktop._clients and not self.desktop.alive():
            self.desktop.stop()                                       # the person logged out, or the container is gone
            self.desktop = None
        if self.desktop is None or not self.desktop._clients:
            self.folder.mkdir(parents=True, exist_ok=True)
            self.folder.chmod(0o700)
            self.desktop = self.desktop or Screen(home=self.home)
            self.desktop.start()
            self.things, self.place = {}, Place()
        return self.desktop

    def close(self) -> None:
        with self.lock:
            if self.desktop is not None:
                self.desktop.stop()
                self.desktop = None

    # -- a step: judged first, done later ---------------------------------------------------------------
    def judge(self, tool: str, args: dict[str, Any]) -> Step:
        with self.lock:
            self.open()
            if args.get("id") and "point" in args:
                args = {k: v for k, v in args.items() if k != "point"}
            if tool != "open_program" and tool != "see_screen":
                self.look()                                           # judged on what is there now, not on what was there when the model thought
            thing = self._thing(args) or {}
            if args.get("id") and not thing:
                raise Refused(f"nothing on the screen has the id {args['id']} now. Ids change with the screen; use one from the latest list")
            if args.get("point"):
                thing = self._under(args["point"])
            elif not args.get("id") and tool in ("type_text", "press_keys"):
                thing = next((t for t in self.things.values() if t.get("focused")), {})
            rule = judge(tool, args, self.place, role=thing.get("role", ""), name=thing.get("name", ""), protected=bool(thing.get("protected")), single_line=bool(thing.get("single_line")), home=self.home)
            self.count += 1
            return Step(self.count, tool, args, rule, _say(tool, args, thing), thing.get("near", ""), self.place.title, {"title": self.place.title, "role": thing.get("role", ""), "name": thing.get("name", "")})

    def do(self, step: Step, secret: str | None = None, waited: bool = False) -> tuple[str, dict[str, Any], bytes | None]:
        """Do a step that may be done. After a wait it is done only where it was asked about."""
        started = time.monotonic()
        with self.lock:
            meta: dict[str, Any] = {"step": step.n}
            picture = None
            try:
                self.open()
                if waited:
                    self._same(step)
                said = getattr(self, "_do_" + step.tool)(**step.args, **({"secret": secret} if step.tool == "enter_password" else {})) or ""
                text, picture = self.look(self.pictures != "never" and step.tool == "see_screen" and bool(step.args.get("picture")))
                meta["ok"] = True
                text = (said + "\n" if said else "") + text
            except Refused as exc:
                meta |= {"ok": False, "why": str(exc)}
                text = f"NOT DONE: {exc}"
            except (DesktopError, httpx.HTTPError, KeyError, ValueError, OSError) as exc:
                meta |= {"ok": False, "why": f"{type(exc).__name__}: {str(exc)[:300]}"}
                text = f"NOT DONE: {meta['why']}\nLook at the screen before you try again: part of it may have happened."
            finally:
                secret = None
            text = runner.redact(text)
            meta |= {"seconds": round(time.monotonic() - started, 2), "picture": None if self._private() else self._keep(step.n), "flags": [f["pattern"] for f in scan_untrusted(text, "screen")]}
            return text, meta, picture

    def now(self) -> bytes | None:
        """The screen at this moment, for the operator. None while a step is being done or when it is not open."""
        if not self.lock.acquire(timeout=2):
            return None
        try:
            return self._shot()[0] if self.desktop is not None and self.desktop._clients and not self._private() else None
        except (httpx.HTTPError, DesktopError, KeyError, ValueError):
            return None
        finally:
            self.lock.release()

    def _private(self) -> bool:
        return self.place.secret or bool(_VAULTS.search(self.place.program) or _VAULTS.search(self.place.title))

    def _same(self, step: Step) -> None:
        """While somebody thought about it the screen may have changed. The same thing in the same window, or nothing."""
        self.look()
        was = step.before or {}
        if step.tool == "open_program":
            return
        thing = self._thing(step.args) or (self._under(step.args["point"]) if step.args.get("point") else {})
        if self.place.title != was["title"] or ((step.args.get("id") or step.args.get("point")) and (thing.get("role", ""), thing.get("name", "")) != (was["role"], was["name"])):
            raise Refused("the screen has changed since the operator was asked. Look at it and, if it is still needed, ask again")

    def _under(self, point: list[int]) -> dict[str, Any]:
        """The smallest thing with a name at a point of the picture."""
        x, y = self.desktop.left + point[0] * self.desktop.width / GRID, self.desktop.top + point[1] * self.desktop.height / GRID
        hit = [t for t in self.things.values() if t["bounds"]["x"] <= x <= t["bounds"]["x"] + t["bounds"]["width"] and t["bounds"]["y"] <= y <= t["bounds"]["y"] + t["bounds"]["height"] and (t["name"] or t["role"] == "terminal")]
        if any(t.get("floating") for t in self.things.values()):
            return {}                                                 # a menu lies over the window, and where its entries are is not known: nothing can be said about a point
        return min(hit, key=lambda t: t["bounds"]["width"] * t["bounds"]["height"], default={})

    # -- looking ----------------------------------------------------------------------------------------
    def _shot(self) -> tuple[bytes, str]:
        import base64
        state = self._data("GET", "/screenshot/", params={"display_id": self.desktop.display_id})["state"]
        image = state["image"]
        data = base64.b64decode(image["base64"]) if image.get("base64") else self.desktop.http("computer").get("/artifacts/" + image["artifact_id"]).content
        return data, state["header"]["state_id"]

    def _windows(self) -> list[dict[str, Any]]:
        return [r for r in self._data("GET", "/accessibility/windows", params={"include_transient": "true"})["roots"] if r["provider"] == "linux-x11"]

    def look(self, picture: bool = False) -> tuple[str, bytes | None]:
        windows = self._windows()
        front = next((w for w in windows if w["focused"]), None)
        typed = self.place.typed if front and front.get("title") == self.place.title else ""
        self.things = {}
        self.place = Place(title=(front or {}).get("title") or "", program=(front or {}).get("app_name") or "")
        if self._private():
            return f"In front: {self.place.title or self.place.program}\nThis window is the operator's: it holds keys or passwords and is not read.", None
        lines = self._read(front)
        self.place.typed = typed if self.place.terminal else ""
        others = [w.get("title") or w["app_name"] for w in windows if w is not front]
        head = f"In front: {self.place.title or 'nothing'}" + (f" ({self.place.program})" if self.place.program else "") + ("\nOther windows: " + "; ".join(others[:8]) if others else "")
        if not windows:
            lines = ["No program is open. open_program starts one."]
        elif not self.things:
            lines.append("Nothing in this window names itself; see_screen with picture=true shows it.")
        data = self._shot()[0] if picture else None
        room, body = int(option("screen_chars", 6000)), "\n".join(lines)
        if len(body) > room:
            body = body[:room].rsplit("\n", 1)[0] + "\n… (more is on the screen than is listed here; scroll, or look at the picture)"
        return head + "\n" + body, data

    def _read(self, front: dict[str, Any] | None) -> list[str]:
        roots = [r for r in self._data("GET", "/accessibility/roots")["roots"] if r["kind"] == "application"]
        if front is not None:
            roots = [r for r in roots if r.get("pid") == front.get("pid")] or [r for r in roots if r["app_name"].lower() == front["app_name"].lower()]
        lines: list[str] = []
        words: list[str] = []
        selected: list[str] = []
        for root in roots:
            state = self._data("POST", "/accessibility/snapshot", json={"scope": {"type": "root", "root_id": root["root_id"]}, "view": "actionable", "retain": True, "max_nodes": int(option("screen_things", 600)), "max_depth": 40})["state"]
            nodes = list(_nodes(state))
            tops = [n for n in nodes if n["role"] in ("dialog", "alert", "window") and n.get("bounds")]
            top = next((n for n in reversed(tops) if n["role"] in ("dialog", "alert")), None) or next((n for n in tops if front and (n["name"].get("value") or "") == front.get("title")), None)
            dx, dy = _offset(tops, front)
            inside = _texts(nodes)
            floating = _floating(nodes, tops) if dx or dy else set()
            said: set[str] = set()
            pages = {n["ref"] for n in nodes if n["role"] == "list" and re.search(r"categor|sidebar|navigation", n["name"].get("value") or "", re.I)}
            for n in nodes:                                           # what only turns the pages of a settings window is a place to go, not a button
                if n.get("parent_ref") in pages:
                    pages.add(n["ref"])
            for n in _below(nodes, top["ref"]) if top else nodes:
                name, b = (n["name"].get("value") or "").strip(), n.get("bounds")
                if b and (dx or dy):
                    b = b | {"x": b["x"] + dx, "y": b["y"] + dy}
                value = str(n["value"].get("value") if n["value"]["status"] == "present" else n["text"].get("value") or "").replace("\ufffc", "").strip()
                if not b or not n.get("visible") or b["width"] < 2 or b["height"] < 2:
                    continue
                if n["role"] == "terminal":
                    self.place.terminal = True
                    value = value[-1800:]
                role = "list_item" if n["ref"] in pages and n["role"] == "button" else n["role"]
                if not name and role in ("button", "push_button", "toggle_button", "menu_item", "checkbox", "radio_button", "switch", "link", "tab", "list_item"):
                    name = inside.get(n["ref"], "")                  # newer programs keep the words in a label inside the button
                usable = [a for a in n["actions"] if a != "focus"] or n["role"] in _CONTROLS or (n["role"] in _ITEMS and (name or value))
                if usable and role not in ("scroll_pane", "scrollbar", "filler", "panel", "progress_bar") and (name or value or role not in ("section", "image_map", "image")):
                    key, states = "e" + n["ref"][2:], n["states"]
                    self.things[key] = {"ref": n["ref"], "state": state["header"]["state_id"], "role": role, "name": name or ("" if role in ("text", "text_field", "entry", "terminal") else value[:60]), "bounds": b, "actions": n["actions"],
                                        "protected": n["protected"], "focused": n["focused"], "single_line": "single_line" in states or role == "text_field", "near": "", "floating": n["ref"] in floating}
                    if role in ("button", "menu_item", "toggle_button", "push_button"):
                        words.append(name)
                    if role in ("cell", "table_cell", "icon", "tree_item") and "selected" in states and (name or value):
                        selected.append((name or value)[:80])
                    marks = [s for s in states if s in ("checked", "selected", "focused", "expanded", "pressed")] + (["password"] if n["protected"] else [])
                    lines.append(f"{key} {role} \"{name}\"" + (f" = {value[-1800:]!r}" if value and value != name else "") + (f" ({', '.join(marks)})" if marks else ""))
                elif (value or name) and n["role"] in ("label", "heading", "paragraph", "status_bar", "static_text") and (value or name) not in said:
                    said.add(value or name)
                    lines.append(f"- {(value or name)[:400]}")
        self.place.words = tuple(w for w in words if w)
        self.place.selected = tuple(dict.fromkeys(selected))
        return lines

    # -- doing ------------------------------------------------------------------------------------------
    def _wait_for(self, before: Any, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            time.sleep(0.2)
            now = [(w["root_id"], w["focused"]) for w in self._windows()]
            if now != before and any(f for _, f in now):
                time.sleep(0.6)                                       # it is there; let it draw
                return

    def _do_open_program(self, program: str, file: str | None = None) -> str:
        if file and not Path(file).exists():
            raise Refused(f"there is no {file}")
        before = [(w["root_id"], w["focused"]) for w in self._windows()]
        self.desktop.launch(program, file)
        self._wait_for(before, float(option("app_start_s", 20)))
        return ""

    def _do_switch_window(self, title: str) -> str:
        windows = self._windows()
        found = next((w for w in windows if (w.get("title") or "").lower() == title.lower()), None) or next((w for w in windows if title.lower() in (w.get("title") or w["app_name"]).lower()), None)
        if found is None:
            raise Refused(f"no window is called {title!r}")
        self.desktop.raise_window(found)
        time.sleep(0.4)
        return ""

    def _pixel_click(self, x: float, y: float, button: str = "left", count: int = 1) -> None:
        d = self.desktop
        _, state = self._shot()
        self._act(state, {"action": "click", "target": {"point": {"space": "capture_px", "x": max(0, min(round(x), d.width - 1)), "y": max(0, min(round(y), d.height - 1))}}, "button": button, "count": count})
        time.sleep(0.25)

    def _do_click(self, id: str | None = None, point: list[int] | None = None, button: str = "left", count: int = 1) -> str:
        if point is not None:
            self._pixel_click(point[0] * self.desktop.width / GRID, point[1] * self.desktop.height / GRID, button, count)
            return ""
        if id is None:
            raise Refused("give the id of a thing or a point")
        thing = self._need(id)
        # a file in a list is chosen by a click and opened by two; its own "invoke" would open it at once
        way = next((a for a in ("press", "invoke", "select") if a in thing["actions"]), None) if thing["role"] not in _ITEMS or thing["role"] == "tab" else None
        if button == "left" and count == 1 and way:
            try:
                self._act(thing["state"], {"action": way, "target": {"ref": thing["ref"]}})
            except DesktopError as exc:
                if "grounded" not in str(exc):
                    raise
                # the window was drawn anew since it was looked at, and nothing was done: the same thing is looked for once more
                self.look()
                again = [t for t in self.things.values() if (t["role"], t["name"], t["bounds"]) == (thing["role"], thing["name"], thing["bounds"])]
                if len(again) != 1:
                    raise Refused("the window has changed. Use an id from the latest list") from exc
                self._act(again[0]["state"], {"action": way, "target": {"ref": again[0]["ref"]}})
            time.sleep(0.4)
        else:
            if thing.get("floating"):
                raise Refused("this program does not say where that is. Look at the picture and give the point")
            b = thing["bounds"]
            self._pixel_click(b["x"] - self.desktop.left + b["width"] / 2, b["y"] - self.desktop.top + b["height"] / 2, button, count)
        return ""

    def _do_type_text(self, text: str, id: str | None = None, enter: bool = False) -> str:
        super()._do_type_text(text, id=None if self.place.terminal else id, enter=enter)
        if self.place.terminal:
            self.place.typed = "" if enter else self.place.typed + text
            time.sleep(0.8 if enter else 0.1)
        return ""

    def _do_press_keys(self, keys: list[str]) -> str:
        super()._do_press_keys(keys)
        if self.place.terminal and {k.lower() for k in keys} & {"enter", "return", "c"}:
            self.place.typed = ""
        return ""

    def _do_enter_password(self, id: str, enter: bool = False, secret: str | None = None) -> str:
        thing = self._need(id)
        if not secret or not thing["protected"]:
            raise Refused("there is no password to enter there")
        b = thing["bounds"]
        self._pixel_click(b["x"] - self.desktop.left + b["width"] / 2, b["y"] - self.desktop.top + b["height"] / 2)
        self.look()
        if not any(t["protected"] and t["focused"] for t in self.things.values()):
            raise Refused("the password field did not take the cursor, so nothing was typed")
        self._keys({"action": "hotkey", "keys": ["ctrl", "a"]}, {"action": "type_text", "text": secret})
        if enter:
            self._keys({"action": "key_press", "key": "enter"})
        time.sleep(0.5)
        return "The operator entered the password."


def _texts(nodes: list[dict[str, Any]]) -> dict[str, str]:
    """For each thing, the words of the labels inside it."""
    parent = {n["ref"]: n.get("parent_ref") for n in nodes}
    out: dict[str, list[str]] = {}
    for n in nodes:
        words = (n["name"].get("value") or n["text"].get("value") or "").replace("\ufffc", "").strip() if n["role"] in ("label", "static_text", "text") else ""
        up, steps = parent.get(n["ref"]), 0
        while words and up and steps < 5:
            out.setdefault(up, []).append(words)
            up, steps = parent.get(up), steps + 1
    return {ref: " ".join(dict.fromkeys(w))[:80] for ref, w in out.items()}


def _floating(nodes: list[dict[str, Any]], tops: list[dict[str, Any]]) -> set[str]:
    """What is in a menu or bubble that a GTK 4 program shows over its window. It is a surface of its own and says where things are in
    itself, so their place on the screen is not known. It begins at 0,0 and is smaller than the window both ways."""
    window = next((n["bounds"] for n in tops if n["role"] == "window"), None)
    if window is None:
        return set()
    held = {n.get("parent_ref") for n in nodes}
    out = {n["ref"] for n in nodes if n["ref"] in held and n["role"] not in ("window", "application") and n.get("bounds") and n["bounds"]["x"] == 0 and n["bounds"]["y"] == 0
           and n["bounds"]["width"] < 0.95 * window["width"] and n["bounds"]["height"] < 0.95 * window["height"]}
    out |= {n["ref"] for n in nodes if n["role"] == "menu_item"}
    for n in nodes:
        if n.get("parent_ref") in out:
            out.add(n["ref"])
    return out


def _offset(tops: list[dict[str, Any]], front: dict[str, Any] | None) -> tuple[float, float]:
    """GTK 4 programs say where things are in their window and not on the screen (image/adapt.py): then the window's place is added. Such a
    window says that it is at 0,0 while the screen has it elsewhere. What it has around it for a shadow is taken to be even."""
    window = next((n["bounds"] for n in tops if n["role"] == "window" and front and (n["name"].get("value") or "") == front.get("title")), None) or next((n["bounds"] for n in tops if n["role"] == "window"), None)
    if front is None or window is None or window["x"] or window["y"]:
        return 0.0, 0.0
    place = front["bounds"]
    return place["x"] + max(0.0, place["width"] - window["width"]) / 2, place["y"] + max(0.0, place["height"] - window["height"]) / 2


def _say(tool: str, args: dict[str, Any], thing: dict[str, Any]) -> str:
    """A step in the words of the person who decides about it."""
    on = f"“{thing['name'][:80]}”" if thing.get("name") else thing.get("role", "").replace("_", " ") or ("a point in the picture" if args.get("point") else "")
    if tool == "open_program":
        return f"Open {args['program']}" + (f" with {args['file']}" if args.get("file") else "")
    if tool == "see_screen":
        return "Look at the picture of the screen" if args.get("picture") else "Look at the screen"
    if tool == "click":
        return ("Double-click " if int(args.get("count") or 1) > 1 else "Right-click " if args.get("button") == "right" else "Click ") + (on or "the screen")
    if tool == "type_text":
        return f"Type “{args['text'][:300]}”" + (f" into {on}" if on else "") + (" and press Enter" if args.get("enter") else "")
    if tool == "enter_password":
        return f"Enter a password into {on or 'the password field'}"
    if tool == "press_keys":
        return "Press " + " + ".join(args["keys"])
    if tool == "scroll":
        return "Scroll " + args["direction"]
    return f"Switch to {args.get('title', '')}"
