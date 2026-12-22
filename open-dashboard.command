#!/bin/bash
# Opens the dashboard in your browser, signed in. Double-click it, or run it in Terminal.
# It needs nothing installed beyond the Python 3 that comes with Apple's Command Line Tools.
cd "$(dirname "$0")" || exit 1
for python in /usr/bin/python3 python3; do
  # on a Mac without the Command Line Tools /usr/bin/python3 only offers to install them
  if [ "$python" = /usr/bin/python3 ] && [ "$(uname)" = Darwin ] && ! xcode-select -p >/dev/null 2>&1; then continue; fi
  if command -v "$python" >/dev/null && "$python" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
    PYTHONPATH="$PWD/src" "$python" -m asaw.gateway "$@"
    exit $?
  fi
done
echo "The dashboard needs Python 3.9 or later, which was not found on this computer."
if [ "$(uname)" = Darwin ]; then
  echo "macOS now offers to install Apple's Command Line Tools, which include it. Accept, wait until it has finished, then open the dashboard again."
  xcode-select --install 2>/dev/null
fi
exit 1
