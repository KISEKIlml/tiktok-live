#!/usr/bin/env python3
"""Build local arm64 App/DMG/ZIP without reading any user secrets or recordings."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / ".build/macos"
VERSION = "1.1.1"
DIST = ROOT / "dist" / VERSION
NAME = "TikTok LIVE Recorder"


def run(argv, **kwargs):
    print("+", " ".join(str(v) for v in argv), flush=True)
    return subprocess.run([str(v) for v in argv], check=True, **kwargs)


def is_macho(path):
    try:
        with path.open("rb") as file:
            return file.read(4) in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca")
    except OSError:
        return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-backend", action="store_true", help="reuse the previously frozen engine")
    args = parser.parse_args()
    BUILD.mkdir(parents=True, exist_ok=True)
    DIST.mkdir(parents=True, exist_ok=True)
    python = BUILD / "build-venv/bin/python"
    if not python.is_file():
        run([ROOT / ".venv/bin/python", "-m", "venv", BUILD / "build-venv"])
        run([python, "-m", "pip", "install", "-r", ROOT / "macos/build-requirements.txt"])
    if not args.skip_backend:
        with (BUILD / "pyinstaller.log").open("w") as log:
            run([python, "-m", "PyInstaller", "--noconfirm", "--workpath", BUILD / "pyinstaller",
                 "--distpath", BUILD / "backend", ROOT / "macos/backend.spec"], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    staging = BUILD / "staging"
    staging.mkdir(exist_ok=True)
    app = staging / f"{NAME}.app"
    if app.exists():
        shutil.rmtree(app)
    contents = app / "Contents"
    resources = contents / "Resources"
    (contents / "MacOS").mkdir(parents=True)
    resources.mkdir()
    run(["xcrun", "swiftc", "-O", "-swift-version", "5", "-parse-as-library", "-target", "arm64-apple-macosx26.0",
         "-framework", "SwiftUI", "-framework", "AppKit", "-framework", "WebKit",
         ROOT / "macos/RecorderApp.swift", ROOT / "macos/RecorderViews.swift", ROOT / "macos/TikTokLogin.swift",
         "-o", contents / "MacOS/TikTokLIVERecorder"])
    shutil.copytree(BUILD / "backend/ttlive-engine", resources / "Backend", symlinks=True)
    run(["xcrun", "swiftc", ROOT / "macos/Icon.swift", "-o", BUILD / "make-icon"])
    run([BUILD / "make-icon", BUILD / "icon-1024.png"])
    iconset = BUILD / "Recorder.iconset"
    iconset.mkdir(exist_ok=True)
    for size in (16, 32, 128, 256, 512):
        for scale in (1, 2):
            dest = iconset / f"icon_{size}x{size}{'@2x' if scale == 2 else ''}.png"
            run(["sips", "-z", str(size * scale), str(size * scale), BUILD / "icon-1024.png", "--out", dest], stdout=subprocess.DEVNULL)
    run(["iconutil", "-c", "icns", iconset, "-o", resources / "Recorder.icns"])
    plist = {"CFBundleDevelopmentRegion": "zh_CN", "CFBundleDisplayName": "TikTok LIVE 录制器",
             "CFBundleExecutable": "TikTokLIVERecorder", "CFBundleIconFile": "Recorder",
             "CFBundleIdentifier": "org.example.ttlive.recorder", "CFBundleInfoDictionaryVersion": "6.0",
             "CFBundleName": NAME, "CFBundlePackageType": "APPL", "CFBundleShortVersionString": VERSION,
             "CFBundleVersion": "9", "LSMinimumSystemVersion": "26.0", "NSHighResolutionCapable": True,
             "LSApplicationCategoryType": "public.app-category.video", "LSMultipleInstancesProhibited": True,
             "NSHumanReadableCopyright": "Local TikTok LIVE recorder. Third-party notices are included."}
    (contents / "Info.plist").write_bytes(plistlib.dumps(plist))
    (contents / "PkgInfo").write_bytes(b"APPL????")
    # Selected project source makes the wrapper reviewable; never copy the project tree.
    source = resources / "Source"
    shutil.copytree(ROOT / "ttlive", source / "ttlive", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (source / "macos").mkdir()
    for path in (ROOT / "macos").iterdir():
        if path.is_file() and path.suffix in (".py", ".swift", ".spec", ".txt"):
            shutil.copy2(path, source / "macos" / path.name)
    licenses = resources / "ThirdParty"
    licenses.mkdir()
    for path in Path("/opt/homebrew/opt/ffmpeg").glob("COPYING*"):
        shutil.copy2(path, licenses / path.name)
    for name in ("LICENSE.md", "INSTALL_RECEIPT.json"):
        shutil.copy2(Path("/opt/homebrew/opt/ffmpeg") / name, licenses / ("ffmpeg-" + name))
    formula = Path("/opt/homebrew/opt/ffmpeg/.brew/ffmpeg.rb")
    if formula.is_file():
        shutil.copy2(formula, licenses / "ffmpeg.rb")
    third_party = """Bundled software

Python 3.13.14 (PSF): https://www.python.org/downloads/release/python-31314/
Streamlink 8.6.2 (BSD-2-Clause): https://github.com/streamlink/streamlink/tree/8.6.2
PyCryptodome 3.24.1 (BSD/public domain): https://github.com/Legrandin/pycryptodome
FFmpeg 8.1.2 and its shared libraries (GPL build): https://ffmpeg.org/releases/ffmpeg-8.1.2.tar.xz
FFmpeg configuration, licensing notices and the Homebrew recipe are included here.
Additional component versions/licenses are in SBOM.json and Python distribution metadata.
This is a local personal-use build; no source media or credentials are included.
"""
    (licenses / "NOTICE.txt").write_text(third_party)
    versions = json.loads(subprocess.check_output([python, "-m", "pip", "list", "--format=json"], text=True))
    (licenses / "SBOM.json").write_text(json.dumps(versions, indent=2) + "\n")
    # Include each installed Python distribution's license files without site-packages itself.
    site = BUILD / "build-venv/lib/python3.13/site-packages"
    for folder in site.glob("*.dist-info"):
        for path in folder.rglob("*"):
            if path.is_file() and ("license" in path.name.lower() or "copying" in path.name.lower()):
                target = licenses / "Python" / folder.name / path.relative_to(folder)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
    # Use ad-hoc signatures for local builds.
    binaries = [p for p in app.rglob("*") if p.is_file() and not p.is_symlink() and is_macho(p)]
    for path in binaries:
        run(["codesign", "--force", "--sign", "-", "--timestamp=none", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    run(["codesign", "--force", "--sign", "-", "--timestamp=none", app])
    run(["codesign", "--verify", "--deep", "--strict", "--verbose=2", app])
    # Check relocatable library references rather than relying on the developer's Homebrew.
    for path in binaries:
        links = subprocess.check_output(["otool", "-L", path], text=True)
        for line in links.splitlines()[1:]:
            library = line.strip().split(" (")[0]
            if library.startswith(("/opt/", "/Users/", "/usr/local/")):
                raise RuntimeError(f"Non-relocatable dependency: {path.name}: {library}")
    forbidden = [p for p in app.rglob("*") if p.name in ("cookies.txt", "status.json", "job.json", "worker.log") or p.suffix.lower() in (".mp4", ".ts", ".flv")]
    if forbidden:
        raise RuntimeError("Unexpected user-data file in App")
    final_app = DIST / app.name
    if final_app.exists():
        old = BUILD / ("previous-app-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S") + ".app")
        shutil.move(final_app, old)
    shutil.move(app, final_app)
    instructions = f"""TikTok LIVE 录制器 {VERSION}

安装：把 TikTok LIVE Recorder.app 拖到“应用程序”或其他固定可写位置，再双击打开。
适用 Apple Silicon（arm64），最低 macOS 26（内置 FFmpeg 的要求）。
Python、Streamlink 和 FFmpeg/ffprobe 已内置，无须安装 Homebrew/Python。

1. 主窗口仅显示任务列表；顶部“设置”和“新增录制”分别打开对应弹窗，没有分页。
2. 点击“新增录制”，粘贴 https://www.tiktok.com/@用户名/live 或 https://twitcasting.tv/频道名，也可选择最近频道，选“立即录制”，点“开始录制”。
3. 选“监控开播”可设置开始时间、最长等候时间和检查间隔，默认只录一场，可勾选在窗口内继续等下一场。手动停止录制结束监控。
4. 在进行中的任务点“停止…”并确认“停止并收尾”。展开历史任务可查看通过几段、待修复文件名及产物。默认保留 TS。
5. 在“设置”点“获取 Cookie”，登录 TikTok 官方页面后点“使用此次登录”。也可引用已有的 Netscape Cookie 文件。
6. “打开产物”打开该次录像；默认根目录为 ~/Movies/TikTok-LIVE。
7. 默认优先按画质标签直接开录，再验证画面、声音和持续写入。TikTok 可勾选逐档实测。TwitCasting 仅支持公开 HLS 视频直播，/movie/数字 链接只录指定场次。
8. 断线后复核下播状态并在预算内重连。连续监控在本场结束或重连耗尽后只等新场次，遇 401、403、429 或磁盘不足会停止。
9. 发现音视频时间轴异常时保留原始 TS。完整解码和时间轴检查不能补回源流已经缺失的内容。

退出 App 后已启动的录制/开播监控继续运行，重新打开可管理。
外部任务仅只读显示，退出 App 和本 App 的停止操作均不会操作它们。
任务运行期间不要移动/删除 App，不要从尚未安装的 DMG 长时间运行。
没有常驻服务、自启动项或自动监控名单；登录与 Cookie 均只保存在本机。
状态：~/Library/Application Support/TikTok LIVE Recorder/var
App 登录 Cookie：~/Library/Application Support/TikTok LIVE Recorder/secrets/cookies.txt（600）
设置只对新任务生效。合盖、断网、关机可能中断录制。

签名：本地 ad-hoc 代码签名，未做 Developer ID 签名或 Apple 公证。
若复制到另一台 Mac 后被系统阻止，请在确认来源后用“系统设置 > 隐私与安全性 > 仍要打开”。

"""
    (DIST / "安装与使用.txt").write_text(instructions, encoding="utf-8")
    dmg_stage = BUILD / "dmg-root"
    if dmg_stage.exists():
        shutil.rmtree(dmg_stage)
    dmg_stage.mkdir()
    run(["ditto", final_app, dmg_stage / final_app.name])
    (dmg_stage / "Applications").symlink_to("/Applications")
    shutil.copy2(DIST / "安装与使用.txt", dmg_stage / "安装与使用.txt")
    dmg = DIST / f"TikTok-LIVE-Recorder-{VERSION}-arm64.dmg"
    run(["hdiutil", "create", "-volname", NAME, "-srcfolder", dmg_stage, "-format", "UDZO", "-ov", dmg])
    archive = DIST / f"TikTok-LIVE-Recorder-{VERSION}-arm64.zip"
    if archive.exists():
        archive.unlink()
    run(["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", final_app, archive])
    (DIST / "SHA256SUMS.txt").write_text("".join(hashlib.sha256(p.read_bytes()).hexdigest() + "  " + p.name + "\n" for p in (dmg, archive)))
    print(json.dumps({"app": str(final_app), "dmg": str(dmg), "zip": str(archive), "machOFilesChecked": len(binaries)}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
