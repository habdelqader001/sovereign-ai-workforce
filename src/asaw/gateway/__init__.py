"""Local gateway: the part of the Sovereign AI Workforce that runs on the operator's own computer.

It finds DGX Sparks on the local network, signs in to the one that is chosen (over SSH, with the
Spark's pinned host key), keeps that Spark's API keys in the operating system's keychain and
serves the dashboard on 127.0.0.1. The browser gets a session cookie and nothing else: every API
key stays on this side of the gateway.

The package uses the Python standard library only and runs on Python 3.9 or later, so it starts
on a Mac without installing anything. Nothing in it is needed on the Spark.
"""
__version__ = "2"
