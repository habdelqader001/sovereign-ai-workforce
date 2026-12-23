<div align="center">

# Sovereign AI Workforce

**A team of AI agents that works entirely on your own NVIDIA DGX Spark.**

[![Release](https://img.shields.io/github/v/release/habdelqader001/sovereign-ai-workforce?label=release)](https://github.com/habdelqader001/sovereign-ai-workforce/releases/latest)
[![Tests](https://github.com/habdelqader001/sovereign-ai-workforce/actions/workflows/tests.yml/badge.svg)](https://github.com/habdelqader001/sovereign-ai-workforce/actions/workflows/tests.yml)

**[Download for Mac](https://github.com/habdelqader001/sovereign-ai-workforce/releases/latest/download/Sovereign-AI-Workforce.dmg)** ·
**[Download for Windows](https://github.com/habdelqader001/sovereign-ai-workforce/releases/latest/download/Sovereign-AI-Workforce-Setup.exe)** ·
[Documentation](docs/README.md) ·
[What changed](CHANGELOG.md)

</div>

![The agent workspace with a finished run as a graph, and in front of it the AI System Assistant asking before it moves a file to the trash](docs/images/hero.png)

Ask a question or hand over a task, with your documents. Agents plan the work, check the result and answer with their
sources. Your files and the AI model never leave the Spark.

## What it does

- **Reads your documents:** PDFs, Office files, scans, pictures, e-mails, archives and code.
- **Picks the right effort:** seconds for a simple question, planning and checks for a hard one.
- **Shows its work:** every step, source and file of a run, and what was not checked.
- **Keeps you in charge:** models go into production only with your approval.
- **Looks after the Spark:** the AI System Assistant finds and fixes problems, and asks before each change.

## What you need

- An **NVIDIA DGX Spark** with SSH enabled (`sudo systemctl enable --now ssh`) and an administrator account
- A **Mac** (macOS 13 or later) or a **PC** (Windows 11, or Windows 10 from version 1809) on the same network
- For the first setup: internet and about **45 GB** of free disk space on the Spark

## Installation

1. **Install the app.**
   - **Mac:** [download](https://github.com/habdelqader001/sovereign-ai-workforce/releases/latest/download/Sovereign-AI-Workforce.dmg), drag it onto Applications, open it, and **Allow** it to find devices on your network.
   - **Windows:** [download](https://github.com/habdelqader001/sovereign-ai-workforce/releases/latest/download/Sovereign-AI-Workforce-Setup.exe) and open it.
2. **Choose your Spark** in the browser and sign in with your user name and password there. Tick **Also download the AI
   model** (about 37 GB). The app sets up the rest.
3. **Approve the model** in **Model registry**: test, approve, activate.

Then open **Agent workspace**, type your question, attach files and send. See the [user guide](docs/user-guide.md).

<details><summary>See the AI System Assistant</summary>

![The AI System Assistant works in the Files program on the Spark's screen and asks before it moves a file to the trash](docs/images/assistant.jpg)

</details>

## If something does not work

| What you see | What to do |
| --- | --- |
| The Spark is not in the list | Check that it is on and on the same network, then **Search again** or add its address. On a Mac, also allow the app under **Privacy & Security → Local Network**. |
| "Windows protected your PC" | Choose **More info**, then **Run anyway**. You can [check the file](docs/installation.md#checking-a-download) first. |
| No icon next to the clock on Windows | It is behind the arrow **^**. |
| Sign-in fails | Use your user name and password **on the Spark**. |
| "No approved model" | Test, approve and activate one in **Model registry**. |
| The first answer takes minutes | The model is loading. |

More in [Troubleshooting](docs/troubleshooting.md).

## Updates

The app updates itself. You update the Spark from **Software updates…** in the gear menu. Only signed versions are
accepted. See [Updates](docs/updates.md).

## More

[Documentation](docs/README.md) · [Security](docs/security.md) · [Architecture](docs/architecture.md) ·
[Development](docs/development.md) · [Contributing](CONTRIBUTING.md)

## License

[Apache 2.0](LICENSE)
