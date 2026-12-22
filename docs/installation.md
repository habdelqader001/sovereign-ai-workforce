# Installation

[Back to the documentation](README.md)

The [README](../README.md#installation) has the short way: download the Mac app, choose your Spark, sign in. This page
says what happens then, and how to install by hand.

## What the automatic setup does

The app is looked for in `~/adaptive-sovereign-ai-workforce`,
that is, in the home folder of the account you signed in with on that Spark (`/home/<account>/...`). The folder keeps
the project's first name, so that Sparks set up earlier find their data.

*Automatic setup.* When you sign in to a new Spark with the setup box ticked, or press **Set up
this Spark** on the not-installed screen (with the password of your account on the Spark), the
gateway does everything in one go:

1. looks at the Spark (reading only);
2. makes the few system changes the app needs and an account cannot make itself, only those that
   are missing: Docker access for the account (`sudo usermod -aG docker <account>`), Docker
   started (`sudo systemctl start docker`), `python3-venv` and `tmux` (`sudo apt-get install`).
   The password goes to `sudo` on its standard input for these commands only; it is in no command
   line, file or log, and it is not kept. The account must be an administrator on the Spark (in
   its `sudo` group); then the gateway checks that the changes took effect;
3. copies the app, runs `scripts/bootstrap.sh`, starts the app and opens the dashboard.

The AI model (about 37 GB) is downloaded only when **"Also download the AI model"** is ticked
(`scripts/bootstrap.sh --approve-baseline-download`); it is off by default, because it can take
hours and burns through a phone hotspot. A downloaded model is recorded but never approved or
activated by the setup. A Spark that already has the app is only connected to, never set up
again. What the gateway cannot fix from there (no administrator rights, no Docker at all, an old
Python, a folder that holds other files, a full disk, the app already running from another folder)
stops the setup before anything is changed, and the screen lists it with what to do.

The not-installed screen also offers:

- **Another folder.** The field "Folder of the app on this Spark" takes `~/some/folder` or a full
  path such as `/opt/ai-workforce`; "Try again" looks there, and the gateway remembers the folder
  for that Spark. An empty field means the default again.
- **What it will do.** The gateway first looks at the Spark, reading only, and shows what
  it would do: copy the app's files from this computer (the project's code, settings, scripts and
  tests; never `.env`, `var/`, `.venv/`, reports or uploaded documents), then run
  `scripts/bootstrap.sh` there, step by step, and connect, with the administrator step first when
  one is needed. It also shows what it found that would stop the setup (an old Python, a folder
  that holds other files, a full disk, ...), each with the command that puts it right. Nothing
  starts until you choose Install there or Set up this Spark. The setup runs in a session of its own on the Spark, so a dropped
  connection does not stop it; the screen shows the current step and the Spark's output, and the
  dashboard opens by itself when it has finished. If a step fails, the screen names the step,
  shows what the Spark printed and gives the commands to run by hand. Apart from the administrator
  step, the setup uses no sudo.

Each installation leaves lines in `~/.config/sovereign-ai-gateway/gateway.log` (planned, confirmed
from which browser, started, the administrator actions taken, finished or failed at which step).
The password never appears there.

## Without the Mac app, from Terminal

```bash
curl -fsSL https://github.com/habdelqader001/sovereign-ai-workforce/releases/latest/download/dashboard.tar.gz | tar xz
./sovereign-ai-dashboard/open-dashboard.command
```

Run `open-dashboard.command` again to open it later; add `stop` to stop it, or `status` to see what it is connected to.
It needs the Python of Apple's Command Line Tools: if macOS offers to install them, accept and open the dashboard again.

## By hand, on the Spark

```bash
cd ~/adaptive-sovereign-ai-workforce
scripts/doctor.sh              # read-only host and deployment check
scripts/bootstrap.sh           # venv, .env secrets, sandbox image, registry, "Disconnect VPN" on the Desktop (no large downloads)
scripts/start.sh --model       # API + dashboard on 127.0.0.1:8700, then load the active model
```

Nothing starts by itself when the Spark boots: after a restart, run `scripts/start.sh --model` again
(about three minutes until the model answers).

Command-line tour:

```bash
source .venv/bin/activate
ai-workforce models list
ai-workforce models discover --dry-run
ai-workforce cookbooks inspect nvidia/Qwen3.8-27B-NVFP4
ai-workforce prompts show nvidia/Qwen3.8-27B-NVFP4 --role executor
ai-workforce models benchmark nvidia/Qwen3.8-27B-NVFP4 --suite smoke
ai-workforce tasks run --example synthetic-document-analysis
ai-workforce system status
```

`tasks run` needs an approved, active model. Before approval, the same synthetic example can be run as
evidence for the approver with `--evaluate <model>` (staged models with a validated profile only; it
never accepts your own documents and promotes nothing).

## Stop, roll back, uninstall

```bash
scripts/stop.sh                 # stop the API
scripts/stop.sh --model         # unload the model (frees its memory)
scripts/stop.sh --all           # both, plus leftover sandbox and parser containers
scripts/rollback.sh --model     # take the active model out of production; return to the previous one if still approved
scripts/rollback.sh --uninstall # lists exactly what a full removal would delete; add --yes to do it
```

By hand, nothing outside the app's folder is added to the Spark except the two Docker images, two Docker volumes, the
model cache folders and the "Disconnect VPN" shortcut. The automatic setup also makes the administrator changes listed
above, where they were missing.
