"""What an agent may do on a desktop by itself, what a person is asked about, and what never happens.

The rules look at facts a program can see (is this desktop connected, which site is in front, what kind of thing is being
used), never at what the model or the page says about it.

  A desktop with no sites is sealed: whatever is done on it ends with it, except files the run saves. Nothing is asked.
  On a site, looking, scrolling and following links are free. Anything that can send or change something there (a button, Enter,
  a click by position, an address with data in it) is asked about, unless a person allowed that site for the rest of the run.
  Filling in a form is free on a site of the own network and asked about on a public one: a page can send what is typed as it
  is typed, and there it would leave the building.
  An address is opened freely when it is the front page of a site or stands in the request; on a public site any other one is
  asked about, because its path can carry data as well as its query.
  The browser's own controls (address bar, new tab) are not used: an address goes through open_page, where it is judged.
  A password field is never filled in by an agent.
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

FREE_ROLES = ("link", "tab", "summary")
FIELD_ROLES = ("text", "input", "textarea", "searchbox", "combobox", "select", "label", "checkbox", "radio")
SENDING_KEYS = ("enter", "return", "kp_enter")
BROWSER_KEYS = ({"ctrl", "l"}, {"alt", "d"}, {"f6"}, {"ctrl", "t"}, {"ctrl", "n"}, {"ctrl", "o"}, {"ctrl", "k"}, {"ctrl", "e"}, {"f12"}, {"ctrl", "shift", "i"}, {"ctrl", "shift", "j"}, {"ctrl", "u"})


@dataclass
class Verdict:
    kind: str                    # free, ask or never
    why: str = ""


def judge(action: str, args: dict, *, site: str | None, role: str = "", protected: bool = False, allowed_sites: set[str] = frozenset(), public: bool = True, request: str = "",
          browser: bool = False, in_toolbar: bool = False) -> Verdict:
    """`site` is the web site in front (None: a program of the sealed desktop is), `public` whether it is outside the own
    network; `role` is the kind of thing used."""
    if protected and action in ("type_text", "click"):
        return Verdict("never", "an agent does not fill in passwords")
    if browser and (in_toolbar or (action == "press_keys" and {str(k).lower() for k in args.get("keys", [])} in BROWSER_KEYS)):
        return Verdict("never", "the browser's own controls are not used; open an address with open_page")
    if action == "open_page":
        parts = urlsplit(args.get("url", ""))
        if (parts.hostname or "") in allowed_sites or args.get("url", "").rstrip("/") in request:
            return Verdict("free")
        if parts.query or parts.fragment or (public and parts.path not in ("", "/")):
            return Verdict("ask", f"the address can carry data to {parts.hostname}")
        return Verdict("free")
    if site is None or site in allowed_sites or action in ("see_screen", "scroll", "open_app", "wait"):
        return Verdict("free")
    if action == "click":
        if role in FREE_ROLES or (role in FIELD_ROLES and not public):
            return Verdict("free")
        return Verdict("ask", f"a {role or 'click by position'} on {site} can send or change something there")
    if action == "type_text":
        if args.get("enter"):
            return Verdict("ask", f"this sends what was typed to {site}")
        if not args.get("id"):
            return Verdict("ask", f"it types into whatever has the cursor on {site}")
        return Verdict("ask", f"{site} is a public site and receives what is typed there") if public else Verdict("free")
    if action == "choose":
        return Verdict("ask", f"{site} is a public site and receives what is chosen there") if public else Verdict("free")
    if action == "press_keys":
        keys = [str(k).lower() for k in args.get("keys", [])]
        if any(k in SENDING_KEYS or k == "space" for k in keys):
            return Verdict("ask", f"this key can send something to {site}")
        return Verdict("free")
    return Verdict("ask", f"it acts on {site}")
