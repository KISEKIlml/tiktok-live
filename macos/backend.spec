# Run from the repository root. Only explicitly selected source/dependencies enter the bundle.
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, copy_metadata, collect_submodules

root = Path(SPECPATH).parent
datas, binaries, hiddenimports = [], [], []
for package in ("streamlink", "Crypto", "pycountry", "certifi"):
    data, binary, hidden = collect_all(package, filter_submodules=lambda name: not name.startswith("Crypto.SelfTest"),
                                      exclude_datas=["**/SelfTest/**", "**/tests/**"])
    datas += data
    binaries += binary
    hiddenimports += hidden
hiddenimports += collect_submodules("ttlive")
for name in ("requests", "streamlink", "pycryptodome"):
    datas += copy_metadata(name)
binaries += [("/opt/homebrew/bin/ffmpeg", "media/bin"), ("/opt/homebrew/bin/ffprobe", "media/bin")]
a = Analysis([str(root / "macos/desktop_backend.py")], pathex=[str(root)],
             binaries=binaries, datas=datas, hiddenimports=hiddenimports,
             excludes=["tkinter", "pytest", "unittest", "pip"], noarchive=False)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="ttlive-engine",
          debug=False, strip=False, upx=False, console=True, target_arch="arm64")
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="ttlive-engine")
