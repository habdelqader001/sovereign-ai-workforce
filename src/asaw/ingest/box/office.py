"""Office formats that are not read directly: LibreOffice converts them, here, with no window.

Old Word, Excel and PowerPoint files, RTF, OpenDocument and the binary Excel format are converted to
the current formats and then read by ooxml.py; any office document can be converted to PDF to look at
a page as a picture.

LibreOffice starts with a fresh profile made for this one conversion. The profile switches macros off
entirely, never updates links to other files or addresses, and names a proxy that does not exist; in
the container there is no network to begin with.
"""
from __future__ import annotations

import os
import shutil
import tempfile

import proc

FILTERS = {"docx": 'docx:MS Word 2007 XML', "xlsx": 'xlsx:Calc MS Excel 2007 XML', "pptx": 'pptx:Impress MS PowerPoint 2007 XML', "pdf": "pdf"}

_LOCKDOWN = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry" xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Calc/Content/Update"><prop oor:name="Link" oor:op="fuse"><value>1</value></prop></item>
<item oor:path="/org.openoffice.Office.Writer/Content/Update"><prop oor:name="Link" oor:op="fuse"><value>0</value></prop></item>
<item oor:path="/org.openoffice.Inet/Settings"><prop oor:name="ooInetProxyType" oor:op="fuse"><value>1</value></prop></item>
<item oor:path="/org.openoffice.Inet/Settings"><prop oor:name="ooInetHTTPProxyName" oor:op="fuse"><value>127.0.0.1</value></prop></item>
<item oor:path="/org.openoffice.Inet/Settings"><prop oor:name="ooInetHTTPProxyPort" oor:op="fuse"><value>9</value></prop></item>
<item oor:path="/org.openoffice.Inet/Settings"><prop oor:name="ooInetHTTPSProxyName" oor:op="fuse"><value>127.0.0.1</value></prop></item>
<item oor:path="/org.openoffice.Inet/Settings"><prop oor:name="ooInetHTTPSProxyPort" oor:op="fuse"><value>9</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Misc"><prop oor:name="FirstRun" oor:op="fuse"><value>false</value></prop></item>
</oor:items>
"""


class ConvertError(Exception):
    pass


def available() -> str | None:
    return proc.which("soffice") or proc.which("libreoffice")


def convert(src: str, target: str, out_dir: str, timeout: float, ext: str = "") -> str:
    """Convert `src` to `target` ("docx", "xlsx", "pptx" or "pdf") inside `out_dir`; returns the new file's path.

    `ext` is the extension LibreOffice should take the file for when its stored name has none that fits.
    """
    program = available()
    if not program:
        raise ConvertError("LibreOffice is not installed, so this format cannot be converted")
    work = tempfile.mkdtemp(prefix="asaw-lo-")
    try:
        profile = os.path.join(work, "profile")
        os.makedirs(os.path.join(profile, "user"))
        with open(os.path.join(profile, "user", "registrymodifications.xcu"), "w", encoding="utf-8") as fh:
            fh.write(_LOCKDOWN)
        # LibreOffice names its output after its input: give it a plain name of our own, as a link beside the profile.
        suffix = ext or os.path.splitext(src)[1].lstrip(".") or "bin"
        link = os.path.join(work, "input." + suffix)
        os.symlink(os.path.abspath(src), link)
        os.makedirs(out_dir, exist_ok=True)
        produced = tempfile.mkdtemp(prefix=".converting-", dir=out_dir)      # on disk beside the result, not in the small /tmp
        argv = [program, f"-env:UserInstallation=file://{profile}", "--headless", "--norestore", "--nolockcheck", "--nodefault",
                "--nofirststartwizard", "--nologo", "--convert-to", FILTERS[target], "--outdir", produced, link]
        code, out, err = proc.run(argv, timeout, cwd=work, home=work)
        made = os.path.join(produced, "input." + target)
        if not os.path.isfile(made) or os.path.getsize(made) == 0:
            said = (out.decode("utf-8", "replace") + "\n" + err).strip().splitlines()
            reason = next((line for line in reversed(said) if "rror" in line), said[-1] if said else f"exit code {code}")
            raise ConvertError("LibreOffice could not convert the file (" + " ".join(reason.split())[:200] + ")")
        final = os.path.join(out_dir, "converted." + target)
        os.replace(made, final)
        return final
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if "produced" in locals():
            shutil.rmtree(produced, ignore_errors=True)
