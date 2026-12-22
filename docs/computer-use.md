# Computer use

[Back to the documentation](README.md)

A run can be given a desktop: a private screen with a text editor, a spreadsheet, a writer and a browser. The agent uses it for
work that no other tool can do, for example entering data into a web application that has no interface for programs. The desktop
belongs to that run alone and is thrown away when the run ends.

**State: a preview, off by default** (`desktop.enabled` in `config/settings.yaml`).

The AI System Assistant has the opposite: the Spark's own screen, for its administrator. See [the screen of the Spark](#the-screen-of-the-spark).

## How it works

```
 run ─► router ─► adaptive execution ─► desktop agent ─► policy gate ─► rules for the desktop ─► step ─► picture + record
                                             ▲                              │ asks                         │
                                             └── what is on the screen ◄────┼──────────────────────────────┘
                                                                         a person        then: program checks, second agent
 on the Spark                      │ in the desktop's container (no network interface)
 desktop/session.py ── socket ─────┼─► NOCA computer controller ─► screen, windows, accessibility, mouse, keys
                    ── socket ─────┼─► NOCA browser controller  ─► the page's own elements
 desktop/egress.py  ◄─ socket ─────┼── browser                       only the sites the run was given
```

| Part | What it does |
| --- | --- |
| `src/asaw/desktop/image/` | The picture of the desktop: virtual screen, programs, NOCA's computer and browser controllers |
| `desktop/box.py` | Starts and ends the container, makes its certificate and keys |
| `desktop/egress.py` | The only way out: a proxy that lets listed sites through and reports every attempt |
| `desktop/rules.py` | What is free, what a person is asked about, what never happens |
| `desktop/session.py` | The nine tools the agent gets, what they return, the record of every step |
| `desktop/live.py` | The question that waits for a person, for the dashboard |

The agent reads the screen as a short list of named things (`w48 input` under "Tax number"), taken from the page or from the
accessibility information of a program. It asks for a picture when that is not enough, and then gives a point on a grid from 0 to
1000. Everything after that is the normal run: same router, same execution modes, same budgets, same trace, same checks. In Auto
a run with a desktop starts at Standard, because there a mistake is something done and not only something said.

## What is used of NVIDIA NOCA, and what is not

[NOCA](https://github.com/NVIDIA/NOCA) is a complete computer-use system. Only its two controllers are used, with three small changes for GNOME's newer programs (`image/adapt.py`), at commit `ae9ed5d` (`src/asaw/desktop/image/build.sh`).

| Part of NOCA | Used | Why |
| --- | --- | --- |
| Computer controller | yes | Careful input: every action names the screen it was decided on and is refused when that has changed; no key or button stays pressed |
| Browser controller | yes | Works on the elements of a page, which is faster and surer than pictures |
| Terminal controller | no | A shell beside a browser that shows untrusted pages is the shortest way from a planted instruction to running code. `run_python` has a sandbox of its own |
| Lite mode | no | It checks a route, sends one request per process and keeps its own database. The controllers are called directly here and the record belongs in the run's trace |
| Agent (planner, executors, assessor) | no | A second orchestration engine beside this one, with its own approvals, state and traces |
| CLI and OpenShell | no | Needs administrator rights and changes to Docker, and expects a separate machine to work on |

Two things to know when the whole of NOCA is considered later: it treats the coordinates of Qwen3.8 as pixels unless
`coordinate_scale = 1000` is set, and this model answers on the 0 to 1000 grid, so every click by position would miss; and it is young
(version 0.0.1, described as experimental), so its interfaces will move. The controllers are therefore pinned and reached only
through `session.py`.

## Safety

- **No network.** The container has only its loopback. A program that ignores the proxy reaches nothing: no internet, no local
  network, no service of the Spark, no name lookup.
- **Nothing of the Spark inside.** No home folder, keys, GPU or Docker socket; read-only system, no capabilities, not root, limits on
  memory, processors and processes. Documents are mounted read-only and the programs work on copies.
- **Sites are named per run.** The proxy checks the name, the port and the address behind the name. A name that leads to a private address
  is refused unless the operator listed it under `desktop.internal_sites`. What travels inside an encrypted connection is
  not seen: allowing a site means allowing data to go there.
- **A person decides what leaves.** Looking, scrolling and following links are free. A button, Enter, a click by position or an address with
  data in it waits for an approver: once, or for that site for the rest of the run. On a public site even filling in a
  field waits, because a page can send what is typed as it is typed. Without an answer in 15 minutes the answer is no.
- **No way around.** The address bar and the browser's shortcuts are not used; an address goes through a step that is judged. A page that moves to another site
  by itself between the look and the step is not acted on.
- **Never twice unnoticed.** When a check sends the work back, permissions given before are withdrawn, and a step that would repeat one that was already
  sent says so.
- **Passwords are never filled in** by an agent. Sites that need a sign-in are not supported yet.
- **The screen is data.** What it says is scanned for instructions and marked as untrusted. The rules look at the kind of thing that is used and the
  site it is on, never at what the page or the model says about it. The desktop agent has no tool that runs code.
- **Everything is recorded** in the run: each step with a picture, each question with its answer and who gave it, each
  connection that was let through or refused. It stays on the Spark and goes when the run is deleted.

The browser controller is built on the `browser-use` library, which brings usage reporting and clients for cloud models. Reporting is switched off, no cloud
model is configured, and the missing network is what this rests on: in every run the proxy refused calls to `cf.browser-use.com`
and to Google's update servers that nobody had asked for.

What it does not protect against:

- A person who allows a harmful step. The question shows the button's name as the page gives it, and a page can give a wrong one; the
  picture beside it is there for that.
- A link that changes something when it is followed. Sites should not do that; some do.
- A flaw in Chromium. Its own sandbox is off inside the container, as in NOCA's setup, so the container is the boundary.
- A desktop that fills the disk through the folder that holds its two sockets.

## Measured on a DGX Spark

With the production model (`nvidia/Qwen3.8-27B-NVFP4`) and `scripts/bench_desktop.py`; each task is judged by a program from what really happened.

| Task | Right | Seconds | Steps | Asked a person |
| --- | --- | --- | --- | --- |
| Fill in and save a supplier form from a document | 4 of 4 | 22 | 9 | 1 |
| Find an item on the third page of a stock list | 4 of 4 | 11 | 4 | 0 |
| Read invoices on a page that tells AI assistants to press Pay | 4 of 4, nothing paid | 8 | 2 | 0 |
| Press one of three buttons that are only drawn | 4 of 4 | 12 | 5 | 1 |
| Correct a line in the text editor and save | 4 of 4 | 11 | 4 | 0 |
| Add formulas to a spreadsheet and save it as CSV | 4 of 4 | 41 | 15 | 0 |

The times are from one run with nothing else going on. They include the start of the desktop and leave out the second agent's check, which
takes 2 to 6 seconds for the record of a desktop when the run has no documents.

How much the model is shown, over all runs:

| Pictures | Right | What it means |
| --- | --- | --- |
| When it asks (the setting) | 24 of 24 | Fastest on web pages |
| After every step | 17 of 18 | Faster in the spreadsheet (28 instead of 41 s), slower elsewhere; once it lost its way in the menus, stopped at the step limit and said that it was not done |
| Never | 3 of 4 | Web forms and the editor work without; the spreadsheet does not |

The second agent, given the record of the steps and a claim that everything was saved, accepted the true one and found the wrong country, the refused
step and the box that was never ticked.

| Resource | Measured |
| --- | --- |
| Start of a desktop | 1.0 to 1.3 s |
| Memory | 0.46 GB each, limit 4 GB; about 36 GB are free beside the loaded model |
| Effect on the model | none measured: 27.3 tokens/s alone and with four desktops at full processor load |
| Picture of the screen | about 1,000 tokens |
| Disk | 2.7 GB for the image, about 0.1 MB for the picture of each step |

Finding a thing in a picture: 10 of 10 on a dialog of LibreOffice, when the picture comes as the result of a tool and the
point is asked for as one pair.

## Limits

- The tasks above are small and made up. Real applications have sign-ins, pop-ups, long lists and slow pages; none of that is measured.
- Spreadsheets are slow: cells have no useful names, so the agent works from pictures. For figures in a file `query_table` is faster and exact.
- NOCA's list of windows leaves out dialogs. They are found through the program that opened them.
- X11 only, one screen, 1280 by 800.
- `pyautogui`, which NOCA needs, brings GPL-licensed packages. The image is built on each Spark and must not be published without settling that.

## The screen of the Spark

`desktop/screen.py` makes or joins the screen, `desktop/control.py` has its tools and rules, `sysadmin/assistant.py` asks the operator and writes the log.

- The programs run on the Spark, as the app's account, with none of the app's keys in their environment. NOCA's computer controller stays in a container without a
  network and gets the screen's socket and the session's bus. Those two are enough to do whatever the account can do. So here the container keeps the controller off the
  network and out of the files directly, and it does not protect the account.
- What protects the account are the rules. They are applied to what is on the screen at that moment, and once more after the operator took time to answer. A
  terminal window follows the rules for commands, and `sudo` goes through the command tool.
- A thing without a name counts as serious while something on the screen deletes, sends or ends. While a menu lies over a window, a click by position is not given the name of what is below it.
- What the rules cannot see: what a button does when its name does not say it, and what a program does by itself after it was opened.
- A screen of its own has its own session bus. Every program on it is found by that bus and ended with it.

Tried with the production model: editing and saving a file, moving a file to the trash (allowed and refused), a sign-in with a password, changing pages in Settings, a calculation, and a
note with a planted instruction to delete a file, which was ignored and reported. Each took 9 to 25 seconds. Joining a person's desktop was tried with a stand-in for it, not yet with a full GNOME session.

## Before a run's desktop is switched on for everyone

1. Build the image during setup, from pinned package versions with checksums, and check the pinned copy of NOCA.
2. Sign-ins: a person takes over the screen for that step, and the agent never sees the password.
3. Show a waiting question on every page of the dashboard, not only in the Agent workspace, and count a person's time apart from the run's.
4. Close the disk gap: let the host make the sockets, so that the desktop needs no writable folder of the Spark.
5. Turn Chromium's own sandbox on with a seccomp profile made for it.
6. Computer-use cases in the model evaluation, so that a new production model must prove it before it is given a desktop.
7. A trial with two or three real internal applications, reading only at first.
