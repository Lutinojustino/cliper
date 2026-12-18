import os, subprocess
from pathlib import Path
home = Path(os.environ["USERPROFILE"]) / "Cliper"
py = home / "venv" / "Scripts" / "pythonw.exe"
args = [str(py), str(home / "app" / "app.py")] + os.sys.argv[1:]
subprocess.Popen(args, cwd=str(home / "app"), creationflags=0x08000000)
