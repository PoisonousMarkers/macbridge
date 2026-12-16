# PyInstaller recipe for the Windows app. From the project folder:
#     python -m PyInstaller --noconfirm packaging/windows.spec
# The app lands in dist/MacBridge/ (MacBridge.exe and its files).
import ast
from pathlib import Path

ROOT = Path(SPECPATH).parent


def imports_of(path):
    """Modules a source file imports. launcher.pyw is shipped as a file and run
    from there, so PyInstaller cannot see what it needs unless told."""
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module)
    return sorted(found)


a = Analysis(
    [str(ROOT / "macbridge_app.py")],
    pathex=[str(ROOT)],
    datas=[(str(ROOT / name), ".") for name in ("launcher.pyw", "macbridge.png", "macbridge.ico")],
    hiddenimports=imports_of(ROOT / "launcher.pyw") + ["client", "protocol", "updates"],
    excludes=["tkinter", "mss", "pynput", "PIL"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="MacBridge", console=False,
          icon=str(ROOT / "macbridge.ico"))
COLLECT(exe, a.binaries, a.datas, name="MacBridge")
