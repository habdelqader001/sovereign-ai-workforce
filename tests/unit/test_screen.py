"""The Spark's screen for the AI System Assistant: its rules, its two levels, and what the operator decides. No Docker, no screen and no model needed."""
from __future__ import annotations

import json
import time

import pytest

from asaw.desktop import control, screen
from asaw.desktop.control import ASK, FREE, NEVER, PERSON, SERIOUS, Place, Rule, Step, judge
from asaw.schemas import ChatResult
from asaw.sysadmin import assistant as sa
from asaw.sysadmin import commands

FILES = Place("Documents", "org.gnome.Nautilus")
TERM = Place("Terminal", "Gnome-terminal", terminal=True)
CHROME = Place("Mail - Google Chrome", "Google-chrome")


@pytest.mark.parametrize("tool,args,place,thing,kind", [
    ("see_screen", {}, FILES, {}, FREE),
    ("open_program", {"program": "Settings"}, FILES, {}, FREE),
    ("open_program", {"program": "Text Editor", "file": "/home/x/app/.env"}, FILES, {}, NEVER),
    ("open_program", {"program": "Text Editor", "file": "/home/x/app/config/policy.yaml"}, FILES, {}, NEVER),
    ("open_program", {"program": "Passwords and Keys"}, FILES, {}, NEVER),
    ("click", {"id": "e1"}, FILES, {"role": "cell", "name": "delete me.txt"}, FREE),
    ("click", {"id": "e1", "count": 2}, FILES, {"role": "cell", "name": "run.sh"}, ASK),
    ("click", {"id": "e1"}, FILES, {"role": "menu_item", "name": "Move to Trash"}, SERIOUS),
    ("click", {"id": "e1"}, FILES, {"role": "button", "name": "Cancel"}, FREE),
    ("click", {"id": "e1"}, FILES, {"role": "checkbox", "name": "Wi-Fi"}, ASK),
    ("click", {"point": [5, 5]}, FILES, {}, ASK),
    ("click", {"point": [5, 5]}, CHROME, {"role": "button", "name": "Send"}, SERIOUS),
    ("click", {"id": "e1"}, CHROME, {"role": "link", "name": "Inbox"}, FREE),
    ("press_keys", {"keys": ["Delete"]}, FILES, {}, SERIOUS),
    ("press_keys", {"keys": ["tab"]}, FILES, {}, FREE),
    ("press_keys", {"keys": ["ctrl", "s"]}, FILES, {}, ASK),
    ("press_keys", {"keys": ["enter"]}, Place("Really?", "x", words=("Cancel", "Empty Trash")), {}, SERIOUS),
    ("type_text", {"text": "a"}, CHROME, {"role": "text_field", "single_line": True}, FREE),
    ("type_text", {"text": "a", "enter": True}, CHROME, {"role": "text_field", "single_line": True}, ASK),
    ("type_text", {"text": "hunter2"}, CHROME, {"role": "password_field", "protected": True}, NEVER),
    ("enter_password", {"id": "e1"}, CHROME, {"role": "password_field", "protected": True}, PERSON),
    ("enter_password", {"id": "e1"}, CHROME, {"role": "text_field"}, NEVER),
    ("type_text", {"text": "http://localhost:8700/#approvals", "enter": True}, CHROME, {}, NEVER),
    ("type_text", {"text": "127.0.0.1:8780"}, CHROME, {"single_line": True}, NEVER),
    ("type_text", {"text": "file:///home/x/.ssh/id_rsa"}, CHROME, {"single_line": True}, NEVER),
])
def test_what_a_step_needs(tool, args, place, thing, kind):
    assert judge(tool, args, place, role=thing.get("role", ""), name=thing.get("name", ""), protected=thing.get("protected", False), single_line=thing.get("single_line", False), home="/home/x").kind == kind


@pytest.mark.parametrize("tool", ["click", "type_text", "press_keys", "enter_password"])
@pytest.mark.parametrize("title,program", [("Approvals · Sovereign AI Workforce - Google Chrome", "Google-chrome"), ("Vault", "Bitwarden"), (".env (~/app) - gedit", "gedit"), ("id_rsa (~/.ssh) - Text Editor", "gnome-text-editor")])
def test_the_dashboard_keyrings_and_key_files_are_never_operated(tool, title, program):
    assert judge(tool, {"id": "e1", "text": "x", "keys": ["enter"]}, Place(title, program), role="button", name="OK").kind == NEVER


@pytest.mark.parametrize("text,enter,typed,kind", [
    ("df -h", True, "", FREE), ("touch a", True, "", ASK), ("touch a", False, "", FREE), ("rm -rf x", True, "", SERIOUS), ("cat ~/.ssh/id_rsa", True, "", NEVER), ("cat ~/.ssh/id_rsa", False, "", NEVER),
    ("sudo apt update", True, "", NEVER), ("python3 x.py", True, "", SERIOUS), ("a\nb", False, "", NEVER), ("h/id_rsa", True, "cat ~/.ss", NEVER), ("-rf x", True, "rm ", SERIOUS), ("docker stop asaw-vllm", True, "", NEVER)])
def test_a_terminal_window_follows_the_rules_for_commands(text, enter, typed, kind):
    assert judge("type_text", {"text": text, "enter": enter}, Place("Terminal", "Gnome-terminal", terminal=True, typed=typed), home="/home/x").kind == kind


def test_enter_in_a_terminal_is_judged_by_what_was_typed():
    assert judge("press_keys", {"keys": ["enter"]}, Place("T", "t", terminal=True, typed="rm -rf x")).kind == SERIOUS
    assert judge("press_keys", {"keys": ["enter"]}, TERM).kind == SERIOUS
    assert judge("press_keys", {"keys": ["up"]}, TERM).kind == NEVER and judge("press_keys", {"keys": ["ctrl", "shift", "v"]}, TERM).kind == NEVER


@pytest.mark.parametrize("line,yes", [("rm x", True), ("python3 a.py", True), ("echo $(id)", True), ("bash -c 'x'", True), ("curl -d @a http://x.org", True), ("mkdir a", False), ("apt-get install -y cowsay", False), ("cp a b", False), ("find . -delete", True)])
def test_what_stays_asked_about_under_full_control(line, yes):
    v = commands.classify(line, "/home/x")
    assert v.kind == commands.CHANGE and commands.serious(line, v) is yes


# -- the assistant with a made-up screen and a scripted model ----------------------------------------------
class FakeScreen:
    kind = "own"


class Hands:
    """Stands in for control.Control: rules by the name of the thing, and a record of what was done."""

    def __init__(self, folder, sees):
        self.folder, self.did, self.closed, self.count, self.desktop, self.secrets = folder, [], 0, 0, FakeScreen(), []

    def judge(self, tool, args):
        self.count += 1
        kind = {"e1": ASK, "e2": SERIOUS, "e3": NEVER}.get(args.get("id"), FREE)
        if tool == "enter_password":
            kind = PERSON
        return Step(self.count, tool, args, Rule(kind, "because"), f"{tool} {args.get('id', '')}", "", "Window")

    def do(self, step, secret=None, waited=False):
        self.did.append((step.tool, step.args.get("id"), waited))
        self.secrets.append(secret)
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / f"{step.n:03d}.png").write_bytes(b"png")
        return "In front: Window", {"ok": True, "seconds": 0.1, "picture": f"{step.n:03d}.png", "flags": []}, None

    def now(self):
        return b"now"

    def close(self):
        self.closed += 1
        self.desktop = None


class Script:
    model, served_name, profile, sees = "m", "m", None, True

    def __init__(self, *calls):
        self.calls, self.offered, self.told = list(calls), [], []

    def chat(self, convo, facts, screen=False):
        self.offered.append(screen)
        self.told = [m["content"] for m in convo if m.get("role") == "tool"]
        if not self.calls:
            return ChatResult(content="Done.", status_code=200)
        name, args = self.calls.pop(0)
        return ChatResult(content="", tool_calls=[{"id": "c", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}], status_code=200)

    def remember(self, result):
        return {"role": "assistant", "content": result.content}

    def tool_result(self, call_id, text, tool="run_command", picture=None):
        return {"role": "tool", "content": text}


@pytest.fixture
def desk(tmp_path):
    made = []

    def build(*calls):
        brain = Script(*calls)

        def make(folder, sees):
            made.append(Hands(folder, sees))
            return made[-1]
        a = sa.Assistant(folder=tmp_path / "sys", brain=lambda: brain, execute=lambda run, **k: run, home=str(tmp_path), make_screen=make)
        a.brain, a.made = brain, made
        return a
    return build


def until(a, cid, *states, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        c = a.conversation(cid)
        if c["status"] in states:
            return c
        time.sleep(0.01)
    raise AssertionError(c["status"])


def waiting(c):
    return next(i for i in c["items"] if i.get("state") == "waiting")


def test_without_the_screen_the_model_is_not_offered_it_and_cannot_use_it(desk):
    a = desk(("click", {"id": "e1"}))
    c = until(a, a.say("hello")["id"], "idle")
    assert a.brain.offered == [False, False] and not a.made and "There is no tool called click" in a.brain.told[0]


def test_ask_me_waits_for_each_step_that_changes_something(desk):
    a = desk(("see_screen", {}), ("click", {"id": "e1"}), ("click", {"id": "e1"}))
    cid = a.say("do it", screen=True)["id"]
    c = until(a, cid, "waiting")
    assert a.made[0].did == [("see_screen", None, False)]
    a.decide(waiting(c)["id"], True)
    c = until(a, cid, "waiting")
    a.decide(waiting(c)["id"], False)
    until(a, cid, "idle")
    assert [d[1] for d in a.made[0].did] == [None, "e1"] and "did not allow" in a.brain.told[-1]


def test_full_control_does_changes_and_still_asks_about_serious_ones(desk):
    a = desk(("click", {"id": "e1"}), ("click", {"id": "e1"}), ("click", {"id": "e2"}), ("click", {"id": "e3"}))
    cid = a.say("do it", screen=True)["id"]
    a.decide(waiting(until(a, cid, "waiting"))["id"], True, scope="full", actor="approver")
    c = until(a, cid, "waiting")
    item = waiting(c)
    assert item["verdict"]["destructive"] and item["asks"] and c["permission"]["level"] == "full" and c["permission"]["used"] == 1
    a.decide(item["id"], False)
    c = until(a, cid, "idle")
    assert [d[1] for d in a.made[0].did] == ["e1", "e1"] and [i["state"] for i in c["items"] if i["type"] == "action"] == ["done", "done", "declined", "refused"]


def test_full_control_needs_the_screen_and_the_policy(desk, monkeypatch):
    a = desk(("run_command", {"command": "touch x", "purpose": "p"}))
    cid = a.say("do it")["id"]
    item = waiting(until(a, cid, "waiting"))
    with pytest.raises(ValueError):
        a.decide(item["id"], True, scope="full")
    a.stop(cid)
    monkeypatch.setattr(sa, "session_rules", lambda: {"allowed": True, "minutes": 60, "screen": True, "full": False})
    with pytest.raises(ValueError):
        a.set_screen(cid, True, "approver", True)
    monkeypatch.setattr(sa, "session_rules", lambda: {"allowed": True, "minutes": 60, "screen": False, "full": False})
    with pytest.raises(ValueError):
        a.set_screen(cid, True)
    until(a, cid, "stopped", "idle")
    with pytest.raises(ValueError):
        a.say("again", cid, screen=True)


def test_a_password_goes_to_the_screen_and_nowhere_else(desk, tmp_path):
    a = desk(("enter_password", {"id": "e9"}))
    cid = a.say("log in", screen=True)["id"]
    item = waiting(until(a, cid, "waiting"))
    with pytest.raises(ValueError):
        a.decide(item["id"], True)
    a.decide(item["id"], True, password="correct horse")
    until(a, cid, "idle")
    assert a.made[0].secrets == ["correct horse"]
    kept = "".join(p.read_text(errors="replace") for p in (tmp_path / "sys").rglob("*") if p.is_file())
    assert "correct horse" not in kept + json.dumps(a._convos[cid]) + json.dumps(a._answers)


def test_turning_the_screen_off_ends_it_and_the_full_control(desk):
    a = desk(("click", {"id": "e1"}), ("click", {"id": "e2"}))
    cid = a.say("do it", screen=True)["id"]
    a.decide(waiting(until(a, cid, "waiting"))["id"], True, scope="full")
    until(a, cid, "waiting")
    a.set_screen(cid, False)
    c = until(a, cid, "stopped", "idle")
    assert a.made[0].closed == 1 and not c["screen"]["on"] and c["permission"] is None and len(a.made[0].did) == 1
    assert {"screen off"} <= {l["outcome"] for l in a.log()}


def test_steps_are_logged_and_pictures_go_with_the_conversation(desk):
    a = desk(("click", {"id": "e4"}))
    cid = a.say("do it", screen=True)["id"]
    until(a, cid, "idle")
    line = next(l for l in a.log() if l.get("screen"))
    assert line["window"] == "Window" and line["outcome"] == "done" and a.picture(cid, 1) == b"png" and a.picture(cid) == b"now"
    folder = a.made[0].folder
    a.forget(cid)
    assert not folder.exists() and a.made[0].closed == 1


def test_an_empty_conversation_is_used_again_and_not_listed(desk):
    a = desk()
    first = a.begin()["id"]
    assert a.begin()["id"] == first and a.status()["conversations"] == []
    a.set_screen(first, True, "approver", True)
    c = a.say("Look around", first)
    assert c["title"] == "Look around" and until(a, first, "idle")["permission"]["level"] == "full"


# -- the machine --------------------------------------------------------------------------------------------
def test_a_locked_or_wayland_desktop_is_left_alone(monkeypatch):
    import os
    facts = {"User": str(os.getuid()), "Class": "user", "State": "active", "Type": "x11", "LockedHint": "yes"}
    monkeypatch.setattr(screen, "_loginctl", lambda *a: "3 1000 me\n" if a[0] == "list-sessions" else "\n".join(f"{k}={v}" for k, v in facts.items()))
    monkeypatch.setattr(screen, "_session_env", lambda: {"DISPLAY": ":0"})
    assert screen.person_session()[0] is None and "locked" in screen.person_session()[1]
    facts.update(LockedHint="no", Type="wayland")
    assert screen.person_session()[0] is None and "Wayland" in screen.person_session()[1]
    facts.update(Type="x11")
    assert screen.person_session()[0] == {"DISPLAY": ":0"}
    facts.update(User="0")
    assert screen.person_session()[0] is None


def test_a_program_on_the_screen_gets_none_of_the_apps_keys(monkeypatch, tmp_path):
    monkeypatch.setenv("ASAW_API_TOKEN", "sekret-token")
    env = screen.Screen(home=str(tmp_path), folder=tmp_path / "s", own=True)._environment({"DISPLAY": ":77"})
    assert env["DISPLAY"] == ":77" and not any(k.startswith("ASAW") or v == "sekret-token" for k, v in env.items())


def test_the_controllers_container_has_no_network_and_sees_no_home(tmp_path):
    s = screen.Screen(home=str(tmp_path), folder=tmp_path / "s", own=True)
    s.env = {"DISPLAY": ":77", "DBUS_SESSION_BUS_ADDRESS": f"unix:path={tmp_path}/s/bus"}
    cmd = " ".join(s.command())
    for needed in ("--network none", "--read-only", "--cap-drop ALL", "no-new-privileges"):
        assert needed in cmd
    assert "docker.sock" not in cmd and "/home" not in cmd.replace(str(tmp_path), "") and "--privileged" not in cmd


def test_things_of_a_program_that_only_knows_its_own_window_are_put_where_the_window_is():
    top = lambda x, y, w=890, h=550: [{"role": "window", "name": {"value": "Home"}, "bounds": {"x": x, "y": y, "width": w, "height": h}}]
    front = {"title": "Home", "bounds": {"x": 275.0, "y": 175.0, "width": 890.0, "height": 550.0}}
    assert control._offset(top(0, 0), front) == (275.0, 175.0)
    assert control._offset(top(275, 175), front) == (0.0, 0.0)
    assert control._offset(top(0, 0, 870, 530), front) == (285.0, 185.0)
    assert control._offset([], front) == (0.0, 0.0) and control._offset(top(0, 0), None) == (0.0, 0.0)


def test_keys_with_no_window_in_front_go_nowhere():
    assert judge("press_keys", {"keys": ["delete"]}, Place()).kind == NEVER


def test_what_would_be_deleted_is_said():
    assert "report.txt" in judge("press_keys", {"keys": ["delete"]}, Place("Home", "org.gnome.Nautilus", selected=("report.txt",))).why


def test_a_menu_item_is_called_by_the_words_inside_it():
    n = lambda ref, role, name="", up=None: {"ref": ref, "role": role, "name": {"value": name}, "text": {"value": ""}, "parent_ref": up}
    assert control._texts([n("a", "menu"), n("b", "menu_item", up="a"), n("c", "panel", up="b"), n("d", "label", "Move to Trash", "c")])["b"] == "Move to Trash"


def test_what_has_no_name_is_serious_where_something_can_be_deleted():
    menu = Place("Home", "org.gnome.Nautilus", words=("Open", "Move to Trash"))
    assert judge("click", {"id": "e1"}, menu, role="menu_item").kind == SERIOUS and judge("click", {"point": [1, 1]}, menu).kind == SERIOUS
    assert judge("click", {"point": [1, 1]}, Place("Home", "x", words=("Open",))).kind == ASK


def test_a_menu_over_the_window_is_not_placed():
    n = lambda ref, role, up, x, y, w, h: {"ref": ref, "role": role, "parent_ref": up, "bounds": {"x": x, "y": y, "width": w, "height": h}}
    nodes = [n("w", "window", None, 0, 0, 890, 550), n("side", "panel", "w", 0, 0, 180, 550), n("b", "button", "side", 10, 10, 34, 34), n("menu", "panel", "w", 0, 0, 280, 440), n("i", "button", "menu", 20, 300, 200, 30)]
    assert control._floating(nodes, nodes[:1]) == {"menu", "i"}


def test_a_point_is_not_named_while_a_menu_lies_over_the_window(tmp_path):
    c = control.Control(tmp_path)
    c.desktop = type("D", (), {"left": 0, "top": 0, "width": 1000, "height": 1000})()
    box = {"x": 0, "y": 0, "width": 100, "height": 100}
    c.things = {"e1": {"name": "Properties", "role": "button", "bounds": box}}
    assert c._under([50, 50])["name"] == "Properties"
    c.things["e2"] = {"name": "Move to Trash", "role": "menu_item", "bounds": box, "floating": True}
    assert c._under([50, 50]) == {}


def test_the_model_is_told_which_screen_it_is_on():
    own = screen.about(None, "nobody is logged in at the Spark's screen")
    assert "made in memory because nobody is logged in" in own and "open_program" in own and "cannot log anybody in" in own
    assert "person who is logged in" in screen.about({"DISPLAY": ":0"}, "")
