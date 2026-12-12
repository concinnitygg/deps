"""Build a pinned third-party component from source and package it for `concinnity vendor`.

    python build.py dxc                 # build, package, and print the archive's sha256
    python build.py --hosts dxc         # the runner hosts a component builds on, as JSON

Writes `dist/<name>-<release>-<slug>.tar.xz`. The `concinnity` CLI pins that
archive's sha256 and downloads it from the `<name>-<release>` release of this
repository; it never builds anything itself.
"""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"

# The oldest macOS the binaries run on: the floor Rust sets for Apple silicon,
# so a vendored tool never needs a newer macOS than the CLI that loads it.
MACOS_FLOOR = "11.0"

_OS = {"darwin": "macos", "linux": "linux", "windows": "windows"}
_ARCH = {"arm64": "aarch64", "aarch64": "aarch64", "x86_64": "x86_64", "amd64": "x86_64"}

# The GitHub runner image that builds each host's archive. Linux builds on the
# oldest supported Ubuntu, so the binary needs no newer glibc than that.
RUNNERS = {"linux-x86_64": "ubuntu-22.04", "macos-aarch64": "macos-latest"}


class BuildError(Exception):
    """A build that cannot go on, with the reason to print."""


@dataclass(frozen=True)
class Component:
    """One pinned source release and how to build it."""

    name: str
    # The release the CLI pins: it names the tag, the archive and the install directory.
    release: str
    repo: str
    commit: str
    # The hosts this repository publishes a build for.
    hosts: tuple
    submodules: tuple
    options: tuple
    targets: tuple
    # Built file -> its path in the archive.
    files: dict
    # Source file -> its path in the archive.
    licenses: dict
    # A CMake initial cache in the source tree, read after the options.
    cache: str | None = None


# Microsoft publishes no macOS build of dxc. Only `dxc` and the `dxcompiler`
# library it loads: the compiler validates and signs DXIL with its internal
# validator, and `dxc` loads the separate `dxil` library only when
# DXC_DXIL_DLL_PATH names one (lib/DxcSupport/dxcapi.extval.cpp at this commit).
DXC = Component(
    name="dxc",
    release="1.9.2607",
    repo="https://github.com/microsoft/DirectXShaderCompiler",
    commit="0d3ee6b551b8fa768fbf825300ebab81047ef6a8",
    hosts=("macos-aarch64",),
    # The tests' googletest is the fourth submodule, and nothing here builds a test.
    submodules=("external/SPIRV-Headers", "external/SPIRV-Tools", "external/DirectX-Headers"),
    options=(
        "-DHLSL_INCLUDE_TESTS=OFF",
        "-DSPIRV_BUILD_TESTS=OFF",
        "-DLLVM_INCLUDE_TESTS=OFF",
        "-DCLANG_INCLUDE_TESTS=OFF",
    ),
    targets=("dxc",),
    files={"bin/dxc": "bin/dxc", "lib/libdxcompiler.dylib": "lib/libdxcompiler.dylib"},
    licenses={"LICENSE.TXT": "LICENSE.TXT", "ThirdPartyNotices.txt": "ThirdPartyNotices.txt"},
    cache="cmake/caches/PredefinedParams.cmake",
)

# Dawn publishes no build of its `tint` command, so it is built for every host
# the CLI translates SPIR-V to WGSL on, from one Dawn commit named by its date.
# Only the SPIR-V reader and the WGSL writer: the engine hands Tint SPIR-V and
# takes WGSL back, and no GPU backend of Dawn's is built. Nor are GLFW, X11 or
# Wayland, which Dawn turns on by default on Linux and whose headers and
# wayland-scanner a bare runner lacks; tint uses none of them. Dawn's configure
# fetches the third-party sources it needs. Its C++ module interface is off,
# since GCC passes Dawn's probe for it but CMake cannot scan GCC's module
# imports. The binary links Abseil, SPIRV-Tools and SPIRV-Headers statically,
# so their licenses go in beside Dawn's.
TINT = Component(
    name="tint",
    release="2026.11.30",
    repo="https://github.com/google/dawn",
    commit="edffdfe2e0882c95187a0db7f5c3b26e3fa8ddda",
    hosts=("linux-x86_64", "macos-aarch64"),
    submodules=(),
    options=(
        "-DDAWN_SUPPORTS_CXX_MODULES=OFF",
        "-DDAWN_FETCH_DEPENDENCIES=ON",
        "-DDAWN_BUILD_SAMPLES=OFF",
        "-DDAWN_BUILD_TESTS=OFF",
        "-DDAWN_BUILD_NODE_BINDINGS=OFF",
        "-DDAWN_ENABLE_METAL=OFF",
        "-DDAWN_ENABLE_VULKAN=OFF",
        "-DDAWN_ENABLE_NULL=ON",
        "-DDAWN_USE_GLFW=OFF",
        "-DDAWN_USE_X11=OFF",
        "-DDAWN_USE_WAYLAND=OFF",
        "-DTINT_BUILD_TESTS=OFF",
        "-DTINT_BUILD_CMD_TOOLS=ON",
        "-DTINT_BUILD_SPV_READER=ON",
        "-DTINT_BUILD_WGSL_READER=ON",
        "-DTINT_BUILD_WGSL_WRITER=ON",
        "-DTINT_BUILD_MSL_WRITER=OFF",
        "-DTINT_BUILD_HLSL_WRITER=OFF",
        "-DTINT_BUILD_GLSL_WRITER=OFF",
        "-DTINT_BUILD_SPV_WRITER=OFF",
    ),
    targets=("tint_cmd_tint_cmd",),
    files={"tint": "bin/tint"},
    licenses={
        "LICENSE": "LICENSE",
        "third_party/abseil-cpp/LICENSE": "third_party/abseil-cpp/LICENSE",
        "third_party/spirv-tools/src/LICENSE": "third_party/spirv-tools/LICENSE",
        "third_party/spirv-headers/src/LICENSE": "third_party/spirv-headers/LICENSE",
    },
)

COMPONENTS = {c.name: c for c in (DXC, TINT)}


def host_slug():
    """The `<os>-<arch>` an archive built on this machine is named for."""
    system, machine = platform.system().lower(), platform.machine().lower()
    return f"{_OS.get(system, system)}-{_ARCH.get(machine, machine)}"


def archive_name(component, slug):
    """The archive's file name, without its directory."""
    return f"{component.name}-{component.release}-{slug}.tar.xz"


def tag(component):
    """The release tag the archives of `component` are published under."""
    return f"{component.name}-{component.release}"


def find(name):
    """The component called `name`."""
    try:
        return COMPONENTS[name]
    except KeyError:
        raise BuildError(f"no component {name}; one of {', '.join(COMPONENTS)}") from None


def host_matrix(component):
    """The GitHub Actions matrix that builds `component` on each of its hosts."""
    return {"include": [{"slug": s, "runner": RUNNERS[s]} for s in component.hosts]}


def _run(cmd, cwd=None, env=None):
    print("+", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], cwd=cwd, env=env, check=True)


def _require(*tools):
    missing = [t for t in tools if shutil.which(t) is None]
    if missing:
        raise BuildError(f"not on PATH: {', '.join(missing)}")


def check_out(component, src):
    """A shallow checkout of the pinned commit and its submodules at `src`."""
    src.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "--quiet"], cwd=src)
    _run(["git", "fetch", "--quiet", "--depth", "1", component.repo, component.commit], cwd=src)
    _run(["git", "checkout", "--quiet", "--detach", "FETCH_HEAD"], cwd=src)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=src, check=True, capture_output=True, text=True
    ).stdout.strip()
    if head != component.commit:
        raise BuildError(f"{component.repo} checked out {head}, not the pinned {component.commit}")
    if component.submodules:
        _run(["git", "submodule", "update", "--init", "--depth", "1", "--", *component.submodules], cwd=src)


def build_tree(component, src, tree):
    """A Release Ninja build of `component`'s targets, reading its initial cache last."""
    env = dict(os.environ, MACOSX_DEPLOYMENT_TARGET=MACOS_FLOOR)
    options = list(component.options)
    if sys.platform == "darwin":
        options.append(f"-DCMAKE_OSX_DEPLOYMENT_TARGET={MACOS_FLOOR}")
    if component.cache:
        options += ["-C", src / component.cache]
    _run(
        ["cmake", "-G", "Ninja", "-DCMAKE_BUILD_TYPE=Release", "-S", src, "-B", tree, *options],
        env=env,
    )
    _run(["cmake", "--build", tree, "--target", *component.targets], env=env)


def stage(component, src, tree, root):
    """Copy the built files and licenses into `root`, as the archive lays them out."""
    for built, dest in component.files.items():
        # The real file under the name the executable loads, not a symlink to it.
        _copy((tree / built).resolve(strict=True), root / dest)
    for name, dest in component.licenses.items():
        _copy(src / name, root / dest)


def _copy(src, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)


def finish(root, component, slug):
    """Strip symbols: every one on Linux, where only executables are built, and
    the local ones on macOS, where a library keeps its exports. On macOS, then
    sign ad hoc: Apple silicon refuses an unsigned binary, and stripping breaks
    the signature the linker made."""
    macos = slug.startswith("macos")
    for dest in component.files.values():
        path = root / dest
        _run(["strip", "-x", path] if macos else ["strip", path])
        if macos:
            _run(["codesign", "--force", "--sign", "-", path])
            _run(["codesign", "--verify", path])


def write_archive(root, path):
    """A reproducible `.tar.xz` of `root` under its own name."""
    def normalize(info):
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        info.mtime = 0
        return info

    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:xz", preset=9) as archive:
        archive.add(root, arcname=root.name, recursive=False, filter=normalize)
        for file in sorted(root.rglob("*")):
            archive.add(file, arcname=f"{root.name}/{file.relative_to(root).as_posix()}",
                        recursive=False, filter=normalize)


def sha256(path):
    """The file's sha256, as lowercase hex."""
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build(component, out=DIST):
    """Build, stage and archive `component` for this machine. Returns the archive."""
    slug = host_slug()
    if slug not in component.hosts:
        raise BuildError(f"{component.name} is not published for {slug}")
    _require("git", "cmake", "ninja")
    with tempfile.TemporaryDirectory(prefix=f"{component.name}-") as scratch:
        scratch = Path(scratch)
        src, tree = scratch / "src", scratch / "build"
        root = scratch / "stage" / f"{component.name}-{component.release}-{slug}"
        check_out(component, src)
        build_tree(component, src, tree)
        stage(component, src, tree, root)
        finish(root, component, slug)
        archive = out / archive_name(component, slug)
        write_archive(root, archive)
    return archive


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("component", help=f"one of {', '.join(COMPONENTS)}")
    parser.add_argument("--out", type=Path, default=DIST, help="where the archive goes (default: dist/)")
    parser.add_argument("--hosts", action="store_true", help="print the host matrix as JSON and exit")
    parser.add_argument("--tag", action="store_true", help="print the release tag and exit")
    args = parser.parse_args(argv)
    try:
        component = find(args.component)
        if args.hosts:
            print(json.dumps(host_matrix(component)))
            return 0
        if args.tag:
            print(tag(component))
            return 0
        archive = build(component, args.out)
    except (BuildError, subprocess.CalledProcessError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"{archive.name}  sha256 {sha256(archive)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
