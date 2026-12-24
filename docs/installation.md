# Installation

[Back to the documentation](README.md)

The short way is in the [README](../README.md#installation). This page has the details.

## What the automatic setup does

When you sign in to a new Spark with the setup box ticked, or press **Set up this Spark**, the app:

1. looks at the Spark, reading only;
2. makes the system changes that are missing: Docker access for your account, Docker started, `python3-venv` and `tmux`.
   Your password goes to `sudo` for these only, and is not kept or logged;
3. copies the app to `~/adaptive-sovereign-ai-workforce`, runs `scripts/bootstrap.sh`, starts it and opens the dashboard.

- The AI model (about 37 GB) is downloaded only if you tick it, and never approved by the setup.
- A Spark that already has the AI Workforce is only connected to.
- If something is in the way, such as a full disk, nothing is changed and the screen says what to do.
- If the connection drops, the setup goes on. If a step fails, the screen shows the output and the commands to run by hand.

The not-installed screen also lets you choose **another folder**, and shows **what the setup will do** before you start it.

## What the app puts on your computer

Nothing has to be installed first.

| | Mac | Windows |
| --- | --- | --- |
| App | `/Applications` | `%LOCALAPPDATA%\Programs\Sovereign AI Workforce` |
| Private folder (known Sparks, sign-in keys, logs) | `~/.config/sovereign-ai-gateway` | `%LOCALAPPDATA%\Sovereign AI Workforce` |
| API keys | Login keychain | Windows Credential Manager |

**To remove it:** on a Mac, move the app to the trash. On Windows, use **Settings → Apps → Installed apps**. Your Sparks stay
as they are.

### Windows, for administrators

To install for everybody on the PC, without a window:

```
Sovereign-AI-Workforce-Setup.exe /ALLUSERS /VERYSILENT /NORESTART
```

Installed this way, the app does not update itself: run the newer installer the same way. It needs no firewall rule. It
connects to Sparks on port 22 and to GitHub for updates, and uses the proxy set in Windows.

### Checking a download

Compare the file's SHA-256 with the one on its [release page](https://github.com/habdelqader001/sovereign-ai-workforce/releases):

```
shasum -a 256 Sovereign-AI-Workforce.dmg                  # Mac, in Terminal
Get-FileHash Sovereign-AI-Workforce-Setup.exe             # Windows, in PowerShell
```

## On a Mac without the app, from Terminal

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
scripts/bootstrap.sh           # venv, .env secrets, sandbox image, video and document tools, registry, "Disconnect VPN" on the Desktop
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
