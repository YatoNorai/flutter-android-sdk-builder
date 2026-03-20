#!/usr/bin/env python3
"""
flutter-android-sdk-builder — Build Flutter + Dart tool binaries for Android APK

Compiles the Flutter engine for Linux ARM64, extracts the flutter_tool and dart
binaries, renames them to .so (so Android's nativeLibraryDir grants exec
permission), patches their RPATH, and creates a flutter_sdk.tar.zst of the
remaining SDK files ready to embed in an APK asset.

Usage:
  python3 build.py resolve_version          # print resolved version and exit
  python3 build.py clone                    # clone Flutter only
  python3 build.py sync                     # gclient sync only
  python3 build.py install_sysroot          # install ARM64 cross sysroot
  python3 build.py configure                # GN configure
  python3 build.py build                    # ninja build
  python3 build.py assemble                 # copy artifacts into SDK cache
  python3 build.py package_for_android      # create .so files + sdk tar.zst
  python3 build.py run                      # full pipeline
"""

import os
import sys
import shutil
import subprocess
import tomllib
import requests
import fire
import git
from pathlib import Path
from loguru import logger

ROOT = Path(__file__).parent.resolve()

# ── Config ─────────────────────────────────────────────────────────────────────

def load_config(conf: str = "config.toml") -> dict:
    with open(ROOT / conf, "rb") as f:
        return tomllib.load(f)

# ── Arch maps ──────────────────────────────────────────────────────────────────

ARCH_GN     = {"arm64": "arm64", "arm": "arm", "x64": "x64"}
ARCH_TRIPLET = {"arm64": "aarch64-linux-gnu", "arm": "arm-linux-gnueabihf"}

# ── Version resolution ─────────────────────────────────────────────────────────

FLUTTER_RELEASES_URL = (
    "https://storage.googleapis.com/flutter_infra_release/releases/releases_linux.json"
)

def _resolve_channel(channel: str) -> str:
    logger.info(f"Fetching latest version for channel '{channel}' ...")
    resp = requests.get(FLUTTER_RELEASES_URL, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    current_hash = data["current_release"].get(channel)
    if not current_hash:
        raise ValueError(f"Unknown channel: '{channel}'. Valid: stable, beta.")
    for release in data["releases"]:
        if release["hash"] == current_hash:
            version = release["version"].lstrip("v")
            logger.info(f"Resolved channel '{channel}' → {version}")
            return version
    raise RuntimeError(f"Cannot resolve version for channel: {channel}")

def resolve_version(version: str = "") -> str:
    """Resolve a Flutter version string to a concrete tag."""
    cfg = load_config()
    flutter_cfg = cfg.get("flutter", {})
    v = version or flutter_cfg.get("version") or flutter_cfg.get("channel") or "stable"
    v = v.strip()
    if v in ("stable", "beta"):
        return _resolve_channel(v)
    if v in ("main", "master"):
        return v
    return v.lstrip("v")

# ── Path helpers ───────────────────────────────────────────────────────────────

def _flutter_root(cfg: dict) -> Path:
    return ROOT / cfg["flutter"]["path"].lstrip("./")

def _engine_src(cfg: dict) -> Path:
    return _flutter_root(cfg) / "engine" / "src"

def _out_dir(cfg: dict, arch: str, mode: str) -> Path:
    return _engine_src(cfg) / "out" / f"linux_{mode}_{arch}"

# ── Git helpers ────────────────────────────────────────────────────────────────

class _Progress(git.RemoteProgress):
    def update(self, op_code, cur_count, max_count=None, message=""):
        if message:
            logger.trace(f"  {cur_count}/{max_count} {message}")

def _current_tag(path: Path) -> str | None:
    if not path.is_dir():
        return None
    try:
        return git.Repo(path).git.describe("--tag", "--abbrev=0")
    except (git.exc.GitCommandError, git.exc.InvalidGitRepositoryError):
        return None

# ── Pipeline: clone ────────────────────────────────────────────────────────────

def clone(version: str = "", cfg_path: str = "config.toml") -> None:
    """Clone the Flutter framework repository at the given version."""
    cfg = load_config(cfg_path)
    out = _flutter_root(cfg)
    repo_url = cfg["flutter"].get("repo", "https://github.com/flutter/flutter")
    ver = version or resolve_version()

    current = _current_tag(out)
    if current == ver:
        logger.info(f"Flutter {ver} already cloned at {out}, skipping.")
        return
    if out.is_dir():
        backup = Path(str(out) + ".old")
        logger.warning(f"Moving existing checkout → {backup}")
        shutil.move(str(out), str(backup))

    logger.info(f"Cloning flutter/flutter @ {ver} → {out} ...")
    try:
        git.Repo.clone_from(
            url=repo_url,
            to_path=str(out),
            branch=ver,
            progress=_Progress(),
        )
    except git.exc.GitCommandError as exc:
        raise RuntimeError(f"Failed to clone Flutter: {exc}") from exc
    logger.info("✓ Flutter cloned.")

# ── Pipeline: sync ─────────────────────────────────────────────────────────────

def sync(cfg_path: str = "config.toml") -> None:
    """Run gclient sync to fetch engine source, Dart, and all dependencies."""
    cfg = load_config(cfg_path)
    flutter_root = _flutter_root(cfg)
    gclient_src = ROOT / cfg["build"].get("gclient", ".gclient")

    dst = flutter_root / ".gclient"
    shutil.copy(str(gclient_src), str(dst))
    logger.info(f"Copied .gclient to {dst}")

    cmd = ["gclient", "sync", "-DR", "--no-history"]
    logger.info(f"Running: {' '.join(cmd)}")
    subprocess.run(cmd, cwd=str(flutter_root), check=True)
    logger.info("✓ gclient sync complete.")

# ── Pipeline: install_sysroot ──────────────────────────────────────────────────

def install_sysroot(arch: str = "arm64", cfg_path: str = "config.toml") -> Path:
    """Install the ARM64 Debian sysroot for cross-compilation."""
    cfg = load_config(cfg_path)
    flutter_root = _flutter_root(cfg)
    engine_src = _engine_src(cfg)

    sysroot_script = (
        engine_src / "build" / "linux" / "sysroot_scripts" / "install-sysroot.py"
    )

    for name in [f"debian_bullseye_{arch}-sysroot", f"debian_bookworm_{arch}-sysroot"]:
        candidate = engine_src / "build" / "linux" / name
        if candidate.is_dir() and any(candidate.iterdir()):
            logger.info(f"Sysroot already present: {candidate}")
            return candidate

    if sysroot_script.exists():
        gn_arch = ARCH_GN.get(arch, arch)
        logger.info(f"Installing sysroot via engine script (arch={arch}) ...")
        subprocess.run(
            ["python3", str(sysroot_script), "--arch", gn_arch],
            cwd=str(flutter_root),
            check=True,
        )
        for name in [f"debian_bullseye_{arch}-sysroot", f"debian_bookworm_{arch}-sysroot"]:
            candidate = engine_src / "build" / "linux" / name
            if candidate.is_dir():
                logger.info(f"✓ Sysroot installed at {candidate}")
                return candidate

    logger.warning("Engine sysroot script not found; using fallback sysroot builder.")
    from sysroot import DebianSysroot

    sysroot_cfg = cfg.get("sysroot", {})
    sysroot_path = ROOT / sysroot_cfg.get("path", "./sysroot") / arch
    sources = {k: v for k, v in sysroot_cfg.items() if isinstance(v, dict)}
    builder = DebianSysroot(sysroot_path, **sources)
    builder(arch=arch)
    return sysroot_path

def _find_sysroot(arch: str, cfg: dict) -> Path | None:
    engine_src = _engine_src(cfg)
    for name in [f"debian_bullseye_{arch}-sysroot", f"debian_bookworm_{arch}-sysroot"]:
        p = engine_src / "build" / "linux" / name
        if p.is_dir() and any(p.iterdir()):
            return p
    sysroot_cfg = cfg.get("sysroot", {})
    fallback = ROOT / sysroot_cfg.get("path", "./sysroot") / arch
    if fallback.is_dir() and any(fallback.iterdir()):
        return fallback
    return None

# ── Pipeline: configure ────────────────────────────────────────────────────────

def configure(
    arch: str = "arm64",
    runtimes: str = "release",
    lto: bool = False,
    cfg_path: str = "config.toml",
) -> None:
    """Run GN to generate ninja build files."""
    cfg = load_config(cfg_path)
    flutter_root = _flutter_root(cfg)
    arch = arch or cfg["build"].get("arch", ["arm64"])[0]
    modes = [m.strip() for m in runtimes.split(",")]
    gn_arch = ARCH_GN.get(arch, arch)

    sysroot = _find_sysroot(arch, cfg)
    if not sysroot:
        raise RuntimeError(
            f"Sysroot for {arch} not found. Run 'python3 build.py install_sysroot' first."
        )
    logger.info(f"Using sysroot: {sysroot}")

    for mode in modes:
        logger.info(f"Configuring {arch}/{mode} ...")
        cmd = [
            "vpython3",
            "engine/src/flutter/tools/gn",
            "--linux",
            "--linux-cpu", gn_arch,
            "--no-goma",
            "--clang",
            "--no-prebuilt-dart-sdk",
            "--runtime-mode", mode,
            "--enable-fontconfig",
            "--no-backtrace",
            "--no-enable-unittests",
            "--no-build-embedder-examples",
            "--no-build-glfw-shell",
            "--gn-args", "symbol_level=0",
            "--gn-args", "dart_platform_sdk=true",
            "--gn-args", "dart_include_wasm_opt=false",
            "--gn-args", "dart_support_perfetto=false",
            "--gn-args", "skia_use_perfetto=false",
            "--gn-args", f'custom_sysroot="{sysroot}"',
            "--gn-args", "use_default_linux_sysroot=false",
        ]
        if lto:
            cmd.append("--lto")
        subprocess.run(cmd, cwd=str(flutter_root), check=True)
        logger.info(f"✓ Configured {arch}/{mode}")

# ── Pipeline: build ────────────────────────────────────────────────────────────

def build(
    arch: str = "arm64",
    runtimes: str = "release",
    jobs: int = 0,
    cfg_path: str = "config.toml",
) -> None:
    """Run ninja to build the Flutter engine and Dart SDK."""
    cfg = load_config(cfg_path)
    build_cfg = cfg.get("build", {})
    arch = arch or build_cfg.get("arch", ["arm64"])[0]
    modes = [m.strip() for m in runtimes.split(",")]
    _jobs = jobs or build_cfg.get("jobs", 0) or os.cpu_count() or 4

    for mode in modes:
        out = _out_dir(cfg, arch, mode)
        logger.info(f"Building {arch}/{mode} → {out} (jobs={_jobs}) ...")
        subprocess.run(["ninja", "-C", str(out), "flutter", f"-j{_jobs}"], check=True)
        logger.info(f"✓ Built {arch}/{mode}")

# ── Pipeline: assemble ─────────────────────────────────────────────────────────

def assemble(
    arch: str = "arm64",
    runtimes: str = "release",
    cfg_path: str = "config.toml",
) -> None:
    """Copy artifacts into Flutter SDK cache and create stamps."""
    # Re-use the assemble logic from the proot project
    # (stamps prevent flutter tool from re-downloading anything)
    cfg = load_config(cfg_path)
    flutter_root = _flutter_root(cfg)
    modes = [m.strip() for m in runtimes.split(",")]

    cache_dir   = flutter_root / "bin" / "cache"
    engine_dir  = cache_dir / "artifacts" / "engine"
    common_dir  = engine_dir / "common"

    version_file = flutter_root / "bin" / "internal" / "engine.version"
    engine_ver = version_file.read_text().strip() if version_file.exists() else "unknown"
    logger.info(f"Engine version: {engine_ver[:12]}...")

    for mode in modes:
        out = _out_dir(cfg, arch, mode)
        if not out.exists():
            logger.warning(f"Build output not found for {arch}/{mode}: {out}")
            continue
        logger.info(f"Assembling {arch}/{mode} ...")

        art_dir = engine_dir / (f"linux-{arch}" if mode == "debug" else f"linux-{arch}-{mode}")
        art_dir.mkdir(parents=True, exist_ok=True)

        for name in ["libflutter_linux_gtk.so", "icudtl.dat", "flutter_linux"]:
            src = out / name
            if src.exists():
                shutil.copy2(str(src), str(art_dir / name))
                logger.info(f"  ✓ {name}")

        # gen_snapshot (host binary used by build system)
        gs = out / "clang_x64" / "gen_snapshot"
        if gs.exists():
            shutil.copy2(str(gs), str(art_dir / "gen_snapshot"))
            logger.info("  ✓ gen_snapshot")

    # dart-sdk
    debug_out = _out_dir(cfg, arch, "debug") if "debug" in modes else _out_dir(cfg, arch, "release")
    dart_src = debug_out / "dart-sdk"
    dart_dst = cache_dir / "dart-sdk"
    if dart_src.exists():
        if dart_dst.exists():
            shutil.rmtree(str(dart_dst))
        shutil.copytree(str(dart_src), str(dart_dst))
        logger.info("  ✓ dart-sdk")

    # patched SDK
    for mode, dst_name in [("release", "flutter_patched_sdk_product"), ("debug", "flutter_patched_sdk")]:
        out = _out_dir(cfg, arch, mode)
        src = out / "flutter_patched_sdk"
        dst = common_dir / dst_name
        if src.exists():
            dst.mkdir(parents=True, exist_ok=True)
            for f in ["platform_strong.dill", "vm_outline_strong.dill"]:
                if (src / f).exists():
                    shutil.copy2(str(src / f), str(dst / f))
            logger.info(f"  ✓ {dst_name}")

    # Stamps
    cache_dir.mkdir(parents=True, exist_ok=True)
    for stamp in ["engine-dart-sdk.stamp", "flutter_sdk.stamp", "font-subset.stamp",
                  "linux-sdk.stamp", "dart-sdk.stamp"]:
        (cache_dir / stamp).write_text(engine_ver)

    for mode in modes:
        d = engine_dir / (f"linux-{arch}" if mode == "debug" else f"linux-{arch}-{mode}")
        d.mkdir(parents=True, exist_ok=True)
        suffix = "" if mode == "debug" else f"-{mode}"
        (d / f"linux-{arch}{suffix}.stamp").write_text(engine_ver)

    common_dir.mkdir(parents=True, exist_ok=True)
    for s in ["flutter_patched_sdk.stamp", "flutter_patched_sdk_product.stamp"]:
        (common_dir / s).write_text(engine_ver)

    logger.info("✓ Assembly complete.")

# ── Pipeline: package_for_android ─────────────────────────────────────────────

def package_for_android(
    version: str = "",
    arch: str = "arm64",
    cfg_path: str = "config.toml",
) -> None:
    """
    Create the three Android APK deliverables:

      dist/
        libflutter_tool.so     ← Flutter tool binary (execve-able from nativeLibraryDir)
        libdart.so             ← Dart VM binary
        flutter_sdk.tar.zst    ← rest of the SDK (assets/)
        sdk_version.txt        ← version stamp for SdkInstaller.kt

    libflutter_tool.so and libdart.so are ELF binaries renamed to .so so that
    Android installs them under nativeLibraryDir which has the exec bit set.
    Their RPATH is patched to $ORIGIN so sibling .so dependencies resolve.
    """
    cfg = load_config(cfg_path)
    flutter_root = _flutter_root(cfg)
    android_cfg  = cfg.get("android", {})
    ver = version or resolve_version()

    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)

    # ── 1. Locate flutter_tool binary ─────────────────────────────────────────
    # After `flutter --version` or after building, the compiled tool lives at:
    #   flutter/bin/cache/flutter_tool   (compiled Dart AOT ELF binary)
    # We may also find it in the engine build output.
    flutter_tool_src: Path | None = None
    candidates = [
        flutter_root / "bin" / "cache" / "flutter_tool",
        flutter_root / "bin" / "flutter_tool",
    ]
    for c in candidates:
        if c.exists() and _is_elf(c):
            flutter_tool_src = c
            break

    # If not compiled yet, trigger compilation by running `flutter --version`
    if flutter_tool_src is None:
        logger.info("flutter_tool not found — compiling via 'flutter --version' ...")
        flutter_bin = flutter_root / "bin" / "flutter"
        dart_bin    = flutter_root / "bin" / "cache" / "dart-sdk" / "bin" / "dart"
        env = os.environ.copy()
        env["FLUTTER_ROOT"] = str(flutter_root)
        env["CI"] = "true"
        subprocess.run(
            [str(flutter_bin), "--version"],
            env=env, check=True
        )
        for c in candidates:
            if c.exists() and _is_elf(c):
                flutter_tool_src = c
                break

    if flutter_tool_src is None:
        raise RuntimeError(
            "Could not locate compiled flutter_tool binary.\n"
            "Expected: flutter/bin/cache/flutter_tool\n"
            "Make sure the build completed successfully."
        )
    logger.info(f"flutter_tool source: {flutter_tool_src}")

    # ── 2. Locate dart binary ──────────────────────────────────────────────────
    dart_src: Path | None = None
    dart_candidates = [
        flutter_root / "bin" / "cache" / "dart-sdk" / "bin" / "dart",
        flutter_root / "bin" / "dart",
    ]
    for c in dart_candidates:
        if c.exists() and _is_elf(c):
            dart_src = c
            break

    if dart_src is None:
        logger.warning("dart binary not found — libdart.so will not be produced.")
    else:
        logger.info(f"dart source: {dart_src}")

    # ── 3. Copy + patch RPATH ──────────────────────────────────────────────────
    tool_so = dist / android_cfg.get("flutter_tool_so", "libflutter_tool.so")
    shutil.copy2(str(flutter_tool_src), str(tool_so))
    _patch_rpath(tool_so)
    logger.info(f"✓ {tool_so.name}  ({tool_so.stat().st_size / 1024 / 1024:.1f} MB)")

    if dart_src:
        dart_so = dist / android_cfg.get("dart_so", "libdart.so")
        shutil.copy2(str(dart_src), str(dart_so))
        _patch_rpath(dart_so)
        logger.info(f"✓ {dart_so.name}  ({dart_so.stat().st_size / 1024 / 1024:.1f} MB)")

    # ── 4. Bundle .so dependencies ─────────────────────────────────────────────
    # Copy shared libs that are NOT part of the Android NDK (libc, libm, etc.)
    _bundle_so_deps(tool_so, dist, cfg, arch)
    if dart_src:
        _bundle_so_deps(dist / android_cfg.get("dart_so", "libdart.so"), dist, cfg, arch)

    # ── 5. Create flutter_sdk.tar.zst ─────────────────────────────────────────
    # Exclude the large binaries we already packaged as .so (no double-shipping)
    sdk_archive = dist / android_cfg.get("sdk_archive", "flutter_sdk.tar.zst")
    zstd_level  = android_cfg.get("zstd_level", 19)

    logger.info(f"Creating {sdk_archive.name} (zstd level {zstd_level}) ...")

    # Remove engine source (massive, not needed at runtime)
    engine_src = _engine_src(cfg)
    if engine_src.is_dir():
        logger.info(f"Removing engine src ({engine_src}) ...")
        shutil.rmtree(str(engine_src))

    tar_cmd = [
        "tar",
        "--exclude=.git",
        "--exclude=bin/cache/flutter_tool",
        "--exclude=bin/cache/dart-sdk/bin/dart",
        "--exclude=bin/cache/artifacts/engine/linux-x64*",
        "--exclude=bin/cache/artifacts/engine/android-x86*",
        "--exclude=bin/cache/artifacts/engine/android-x64*",
        "--exclude=*.dill.track.dill",
        "--exclude=*_test.dart",
        "-cf", "-",
        "-C", str(flutter_root.parent),
        flutter_root.name,
    ]
    zstd_cmd = ["zstd", f"-{zstd_level}", "-T0", "--long", "-o", str(sdk_archive)]

    logger.info("Running: tar | zstd ...")
    tar_proc  = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE)
    zstd_proc = subprocess.Popen(zstd_cmd, stdin=tar_proc.stdout)
    tar_proc.stdout.close()
    zstd_proc.communicate()
    if tar_proc.wait() != 0 or zstd_proc.returncode != 0:
        raise RuntimeError("tar | zstd pipeline failed")

    logger.info(f"✓ {sdk_archive.name}  ({sdk_archive.stat().st_size / 1024 / 1024:.1f} MB)")

    # ── 6. Write version file ──────────────────────────────────────────────────
    version_file = dist / "sdk_version.txt"
    version_file.write_text(ver)
    logger.info(f"✓ sdk_version.txt  ({ver})")

    # ── Summary ────────────────────────────────────────────────────────────────
    logger.success("🎉 Android SDK package ready in dist/:")
    for f in sorted(dist.iterdir()):
        logger.info(f"   {f.name:40s}  {f.stat().st_size / 1024 / 1024:6.1f} MB")

# ── Helpers ────────────────────────────────────────────────────────────────────

def _is_elf(path: Path) -> bool:
    """Return True if file starts with ELF magic bytes."""
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"\x7fELF"
    except OSError:
        return False

def _patch_rpath(binary: Path) -> None:
    """
    Patch the ELF RPATH to $ORIGIN so sibling .so files in the same
    nativeLibraryDir are found by the dynamic linker at runtime.
    """
    if shutil.which("patchelf") is None:
        logger.warning("patchelf not found — RPATH not patched. Install: apt install patchelf")
        return
    try:
        subprocess.run(
            ["patchelf", "--set-rpath", "$ORIGIN", str(binary)],
            check=True, capture_output=True
        )
        logger.debug(f"  RPATH patched: {binary.name}")
    except subprocess.CalledProcessError as e:
        logger.warning(f"  patchelf failed for {binary.name}: {e.stderr.decode()}")

# NDK-provided libs that are always available on Android — don't bundle these
_NDK_LIBS = {
    "libc.so", "libm.so", "libdl.so", "libz.so", "liblog.so",
    "libandroid.so", "libc++.so", "libc++_shared.so", "libstdc++.so",
    "libgcc.so", "libgcc_s.so.1", "libpthread.so", "librt.so",
}

def _bundle_so_deps(binary: Path, dist: Path, cfg: dict, arch: str) -> None:
    """
    Copy non-NDK .so dependencies of [binary] into [dist].
    Searches the sysroot for the libs.
    """
    if shutil.which("patchelf") is None:
        return

    sysroot = _find_sysroot(arch, cfg)
    if not sysroot:
        logger.warning("Sysroot not found — skipping dependency bundling.")
        return

    try:
        result = subprocess.run(
            ["patchelf", "--print-needed", str(binary)],
            capture_output=True, text=True, check=True
        )
    except subprocess.CalledProcessError:
        return

    for lib in result.stdout.splitlines():
        lib = lib.strip()
        if not lib or lib in _NDK_LIBS:
            continue
        dst = dist / lib
        if dst.exists():
            continue
        # Search sysroot
        found = next(sysroot.rglob(lib), None)
        if found and _is_elf(found):
            shutil.copy2(str(found), str(dst))
            _patch_rpath(dst)
            logger.info(f"  bundled dep: {lib}")
        else:
            logger.warning(f"  dep not found in sysroot: {lib}")

# ── Full pipeline ──────────────────────────────────────────────────────────────

def run(
    flutter_version: str = "",
    arch: str = "",
    lto: bool = False,
    cfg_path: str = "config.toml",
) -> None:
    """
    Full pipeline:
      resolve → clone → sync → install_sysroot →
      configure → build → assemble → package_for_android
    """
    cfg = load_config(cfg_path)
    build_cfg = cfg.get("build", {})

    _arch     = arch or build_cfg.get("arch", ["arm64"])[0]
    _runtimes = "release"   # only release needed for the tool binary
    _version  = resolve_version(flutter_version)

    logger.info("=" * 60)
    logger.info(f"  Flutter version : {_version}")
    logger.info(f"  Target arch     : {_arch}")
    logger.info(f"  LTO             : {lto}")
    logger.info("=" * 60)

    clone(version=_version, cfg_path=cfg_path)
    sync(cfg_path=cfg_path)
    install_sysroot(arch=_arch, cfg_path=cfg_path)
    configure(arch=_arch, runtimes=_runtimes, lto=lto, cfg_path=cfg_path)
    build(arch=_arch, runtimes=_runtimes, cfg_path=cfg_path)
    assemble(arch=_arch, runtimes=_runtimes, cfg_path=cfg_path)
    package_for_android(version=_version, arch=_arch, cfg_path=cfg_path)

    logger.success("🎉 Flutter Android SDK built successfully!")

# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    logger.remove()
    logger.add(
        sys.stdout,
        diagnose=False,
        colorize=True,
        format=(
            "<green>{time:HH:mm:ss}</green> | "
            "<level>{level:<9}</level> | "
            "<level>{message}</level>"
        ),
    )
    fire.Fire({
        "run":                 run,
        "resolve_version":     resolve_version,
        "clone":               clone,
        "sync":                sync,
        "install_sysroot":     install_sysroot,
        "configure":           configure,
        "build":               build,
        "assemble":            assemble,
        "package_for_android": package_for_android,
    })
