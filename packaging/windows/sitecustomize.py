"""Goes into the library of the Python inside the Windows app and runs whenever that Python starts.

That Python takes no settings from the computer it runs on (python3*._pth next to it says so): another Python
that is installed there, its packages and its settings never mix with the app. The one thing the app does have to
say is where its own code is, in PYTHONPATH, as on a Mac. Nothing is written into the app's folder.
"""
import os
import sys

sys.dont_write_bytecode = True
sys.path[0:0] = [place for place in os.environ.get("PYTHONPATH", "").split(os.pathsep) if place]
