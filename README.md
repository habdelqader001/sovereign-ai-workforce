<div align="center">

# Sovereign AI Workforce

**A team of AI agents that works entirely on your own NVIDIA DGX Spark.**

[![Release](https://img.shields.io/github/v/release/habdelqader001/sovereign-ai-workforce?label=release)](https://github.com/habdelqader001/sovereign-ai-workforce/releases/latest)
[![Tests](https://github.com/habdelqader001/sovereign-ai-workforce/actions/workflows/tests.yml/badge.svg)](https://github.com/habdelqader001/sovereign-ai-workforce/actions/workflows/tests.yml)

[Download for Mac](https://github.com/habdelqader001/sovereign-ai-workforce/releases/latest/download/Sovereign-AI-Workforce.dmg) ·
[Documentation](docs/README.md) ·
[What changed](CHANGELOG.md)

</div>

![The agent workspace with a finished run as a graph, and in front of it the AI System Assistant asking before it moves a file to the trash](docs/images/hero.png)

Ask a question or hand over a task, with your documents. Agents plan the work, compute with real tools, check the
result and answer with their sources. Your files, your questions and the AI model never leave the Spark.

## What it does

| | |
| --- | --- |
| **Works on your documents** | PDFs, Word, Excel, slides, scans, pictures, e-mails, archives and code. |
| **Picks the right effort** | Auto answers simple questions in seconds and gives hard ones planning, analysis and an independent check. |
| **Checks its answers** | A program verifies sources, figures and calculations; a second agent checks when the risk calls for it. What was not checked is said. |
| **Shows its work** | Every run is a graph you can open: each step, tool, check, source and file. |
| **Keeps you in charge** | Models go into production only with a person's approval. Every decision and tool call is recorded. |
| **Looks after the Spark** | Ask the AI System Assistant to find a problem or install something. Each change asks you first. |
| **Uses the Spark's programs** | Turn on the assistant's screen and it works in real windows, even on a Spark without a monitor. You watch, allow and stop it. |

## What you need

- An **NVIDIA DGX Spark**, switched on, with SSH enabled (on the Spark: `sudo systemctl enable --now ssh`)
- Your **user name and password** on the Spark, for an administrator account
- A **Mac** with macOS 13 or later, on the same network
- Internet on the Spark for the first setup, and about **45 GB** of free disk space for the AI model

## Installation

1. **[Download the Mac app](https://github.com/habdelqader001/sovereign-ai-workforce/releases/latest/download/Sovereign-AI-Workforce.dmg)**,
   open the file and drag the app onto Applications.
2. Open **Sovereign AI Workforce**. When macOS asks whether it may find devices on your local network, click **Allow**.
3. Your browser opens. Choose your Spark and sign in with your user name and password there. Leave **Set up the AI
   Workforce on it** ticked, and tick **Also download the AI model** (about 37 GB) unless you want to do that later.

The app does the rest: it installs what is needed on the Spark, creates and keeps the keys, and connects. You never handle
a key or a token.

4. Once the model is there, open **Model registry**. Its **Actions** take the model through its test to production;
   approving and activating it is always your decision.

Another way to install, and what exactly is set up: [Installation](docs/installation.md).

## Using it

1. **Open the app** from Applications. Its icon in the menu bar shows which Spark is connected, and opens or quits the
   dashboard.
2. In **Agent workspace**, type what you would like to know or have done, attach files, and send.
3. Watch the agents work. When they finish, the **Outcome** opens with the answer, its checks, sources and files.

Good first questions: *"Which purchase was the biggest?"* with a spreadsheet, or *"What notice period applies?"* with a
contract. For the Spark itself, open **AI System Assistant** and ask *"Check system health"*.

<details><summary>See the AI System Assistant</summary>

![The AI System Assistant works in the Files program on the Spark's screen and asks before it moves a file to the trash](docs/images/assistant.jpg)

</details>

Both pictures show invented data. More in the [user guide](docs/user-guide.md).

## If something does not work

| What you see | What to do |
| --- | --- |
| The Spark is not in the list | Check that it is on and on the same network, then choose **Search again** or add it by its address. In macOS System Settings, **Privacy & Security → Local Network** must allow the app. |
| Sign-in fails | Use your user name and password **on the Spark**, and check that SSH is enabled there. |
| "No approved model" | Take a model into production in **Model registry**: test, approve, activate. |
| The first answer takes minutes | The model is loading. After that, simple questions take seconds. |
| Anything else | [Troubleshooting](docs/troubleshooting.md), or ask the AI System Assistant. |

## Versions

The current version is **1.1.0**. Versions follow [semantic versioning](https://semver.org), and each one is listed under
[Releases](https://github.com/habdelqader001/sovereign-ai-workforce/releases) and in [What changed](CHANGELOG.md).

The Mac app keeps itself up to date. The Spark is updated from **Software updates…** in the gear menu, when you choose to,
with a backup and a way back. Every version is signed, and an unsigned one is refused. See [Updates](docs/updates.md).

## More

[Documentation](docs/README.md) · [Security](docs/security.md) · [Architecture](docs/architecture.md) ·
[Development](docs/development.md)
