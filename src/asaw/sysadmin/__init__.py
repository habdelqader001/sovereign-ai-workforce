"""The AI System Assistant: the production model looks after the Spark it runs on.

The model talks with the operator on the dashboard and works through one tool, run_command. Every
command it proposes is sorted first (commands.py): read-only checks run at once, anything that
changes the system waits for the operator's confirmation, and a few things are never run. The
commands run on the Spark itself (runner.py), and every one of them, with who allowed it and what
came out, is written to a log the dashboard shows (assistant.py).
"""
