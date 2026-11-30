#!/bin/sh
# Rebuild the standalone dzpbo program (only needed if you change dzpbo.py).
# Needs: python3 with venv and tkinter (sudo apt install python3-venv python3-tk)
set -e
cd "$(dirname "$0")"
python3 -m venv .buildenv
.buildenv/bin/pip install -q pyinstaller
.buildenv/bin/pyinstaller --onefile --name dzpbo --clean --noconfirm --log-level WARN dzpbo.py
echo "Built: dist/dzpbo"
