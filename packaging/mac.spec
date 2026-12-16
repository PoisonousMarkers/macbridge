# PyInstaller recipe for the Mac app. Use packaging/build-mac.sh, which builds
# the two native helpers and the icon first, then runs this and makes the .dmg.
import sys
from pathlib import Path

ROOT = Path(SPECPATH).parent
sys.path.insert(0, str(ROOT))
from protocol import APP_VERSION

a = Analysis(
    [str(ROOT / "macbridge_mac.py")],
    pathex=[str(ROOT)],
    binaries=[(str(ROOT / "build" / name), ".") for name in ("mbcapture", "mbdisplay")],
    datas=[(str(ROOT / "macbridge.png"), ".")],
    hiddenimports=["agent", "protocol", "updates", "certifi", "AppKit", "Quartz", "ApplicationServices", "mss.darwin",
                   "pynput.keyboard._darwin", "pynput.mouse._darwin"],
    excludes=["tkinter", "pygame", "av", "numpy"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="MacBridge", console=False)
coll = COLLECT(exe, a.binaries, a.datas, name="MacBridge")
BUNDLE(
    coll,
    name="MacBridge.app",
    icon=str(ROOT / "build" / "MacBridge.icns"),
    bundle_identifier="com.macbridge.app",
    version=APP_VERSION,
    info_plist={
        "LSUIElement": True,              # lives in the menu bar, no Dock icon
        "LSMinimumSystemVersion": "14.0",
        "NSHighResolutionCapable": True,
        "CFBundleDisplayName": "MacBridge",
    },
)
