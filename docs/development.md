# Development

[Back to the documentation](README.md)

The project is a Python package (`src/asaw`) that runs on a DGX Spark, a dashboard, and a gateway that runs on the user's
computer and connects the two. The gateway uses the standard library only (Python 3.9 or later).

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.lock && .venv/bin/pip install --no-deps -e .
```

## Before changing the dashboard

Read [design.md](design.md). Its rules are not optional and no test enforces most of them:

- **Minimal by default, detailed on demand.** A screen shows state, values and one action. An
  explanation goes into a tooltip; history, logs, paths and hashes go into a closed section; controls
  for engineers go under "Advanced details". See "Four layers" in [design.md](design.md).
- **One entry point per intent.** If a person thinks of it as one thing (updating, for example), it
  is one menu item and one dialog, whatever mechanisms are behind it.
- **One filled button per page or dialog state.** Decisions with a cost are never the filled one.
- **Plain words.** No state-machine terms, file counts or implementation names in the default view.
  A failure says what happened, what to do next, and keeps the diagnostics behind "Details".
- **Nothing safety-relevant is hidden.** Warnings, what an action stops or replaces, approvals and
  permissions stay visible at the moment of the decision. Existing confirmations stay.
- **A new page gets a step in the tour** (`TOUR_STEPS` in `src/asaw/ui/app/js/60-tour.js`), and a
  new journey gets a row in the table in [design.md](design.md).
- Never claim a state that was not verified ("Up to date", "Healthy", "Passed").

## How the dashboard is built

The page is one generated file. Edit the parts in `src/asaw/ui/app/` (`css/`, `js/`, `icons.svg`,
`index.template.html`), then run:

    python3 scripts/build_ui.py            # writes src/asaw/ui/static/index.html
    python3 scripts/build_ui.py --check    # fails when the built file is not current

Commit the built file with its sources. The build refuses `innerHTML`-style code; elements are made
with `h()`. Shared pieces are in `js/00-core.js` and `js/10-ui.js`: `btn`, `iconBtn`, `linkBtn`,
`menuBtn`, `openDialog`, `confirmDialog`, `details`, `tipped`, `stTip`, `hint`, `st`, `badge`,
`stat`, `kv`, `table`, `emptyState`, `callout`, `notify`. Use them before writing a new one, and check
that a new class name is not already in use.

The page keeps nothing in the browser except preferences (`PREF_KEY`, `THEME_KEY`) and, without the
gateway, the API token for the session. Tests check that. No key or token is shown anywhere.

### Previewing

`scripts/ui_preview.py --api http://127.0.0.1:8700` shows this checkout against a running API on `localhost:8790`. The page
is read from disk on every load, so a rebuilt file is live without restarting the API.

## Tests

```bash
.venv/bin/python -m pytest tests/unit                 # no model or network needed
.venv/bin/python -m pytest tests/integration -rs      # real sandbox + live endpoint; skips are reported with a reason
ASAW_RUN_E2E=1 .venv/bin/python -m pytest tests/integration -k end_to_end   # two multi-minute jobs on the model
PYTHONPATH=src python3 -m unittest tests.unit.test_gateway tests.unit.test_gateway_update tests.unit.test_gateway_releases \
    tests.unit.test_gateway_appupdate tests.unit.test_gateway_tailscale   # the local gateway and its updater, on the laptop itself (no packages needed)
```

The two end-to-end jobs are the built-in example and a job over a Word file, a workbook, an archive
and a picture of text: the files are parsed in the parser container, the picture is read by the
model, and the report must hold the four facts. They run on the deployment itself and show up in
its run list.

`tests/unit/test_ui_build.py` asserts some of the page's wording and structure; `test_ui_logic.py` and
`test_ui_execution.py` run the page's own functions with node. Add a case when the behaviour changes, and look at a changed
screen in a browser, in both themes and at a phone's width.

Never try consequential actions (installing, updating, restarting, approving, deleting, running agents) against somebody's
Spark without asking them first. `scripts/bench_execution.py` compares two versions on generated tasks in a scratch
`ASAW_HOME`. `scripts/bench_desktop.py` measures a run's desktop on small made-up tasks, each judged by a program.

`tests/integration/test_desktop_live.py` tries to break out of a real desktop; it needs Docker and the desktop's image
(`src/asaw/desktop/image/build.sh`), and no model. The image takes NVIDIA NOCA at one reviewed commit and changes three places in it
(`adapt.py`). To move to a newer NOCA, change the commit in `build.sh`; the build stops when those places have changed.

## Releases

Versions follow [semantic versioning](https://semver.org). The number is written in one place, `src/asaw/version.py`.

```bash
scripts/make_release.py keygen     # once: the signing key, in ~/.config/asaw-release (keep a copy somewhere safe)
# raise VERSION in src/asaw/version.py, add its points to CHANGELOG.md, commit, push, wait for the tests on GitHub
scripts/make_release.py publish    # builds from the commit, signs, checks, asks, then creates the release
```

Dashboards accept only versions signed with that key. If it is lost, existing users have to download the
dashboard again. To replace it, publish a version signed with the old key whose `release_signers` also
lists the new one.

### The signed Mac app

```bash
scripts/build_mac_app.py --no-dmg                                              # build it and try it on this Mac
packaging/mac/check_app.py "dist/v1.0.0/Sovereign AI Workforce.app"            # start it, look, quit it
```

For other people it must be signed with a *Developer ID Application* certificate (Apple Developer Program)
and checked by Apple, or macOS refuses to open it. GitHub does that and makes the disk image. What it
needs for that is put there once, and again when the certificate or the key is replaced, with
`packaging/mac/store_signing_secrets.sh`. Then, for each version:

```bash
gh workflow run mac-app.yml -f signed=true                                     # after the commit was pushed
scripts/make_release.py publish                                                # adds that image, and the zip apps update themselves from
```

Before it is published, the image is compared with the signed list of the version. Do not make it on a
company's Mac: data protection software there may encrypt what is copied onto a disk image
(`build_mac_app.py` notices that and stops).

## Python packages

What the app needs is in `pyproject.toml`; the exact versions it is tested with, and that every Spark gets, are in
`requirements.lock`. To raise them: install `.[dev]` in a fresh Python 3.12 environment on a Spark, run the tests, and write
the list with `pip freeze --exclude-editable > requirements.lock`.

## Conventions

- `CHANGELOG.md` is written for the person who runs a Spark. Publishing is a deliberate step, never part of a merge.
- The repository is public: no real addresses, host names, user names, keys or documents in files or commits.
