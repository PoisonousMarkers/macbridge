"""Entry point of the packaged Windows app (MacBridge.exe).

    MacBridge.exe                  the launcher: find the Mac, connect
    MacBridge.exe --viewer ...     the viewer window (started by the launcher)

Run from source, use launcher.pyw and client.py directly instead.
"""
import runpy
import sys
from pathlib import Path


def main():
    if "--viewer" in sys.argv[1:]:
        sys.argv.remove("--viewer")
        import client
        client.main()
        return
    # launcher.pyw is not importable by name, so it travels as a file.
    runpy.run_path(str(Path(__file__).resolve().with_name("launcher.pyw")), run_name="__main__")


if __name__ == "__main__":
    main()
