"""Build DuelySetup.exe: the one-click Windows installer (x64 and ARM64 PCs in one file).

    uv run --no-project tools/packaging/windows/build_setup.py RELEASE_DIR UV_DIR [--out FILE]

RELEASE_DIR  a built release (tools/release.py build): duely-<v>.zip and manifest.json
UV_DIR       uv for Windows, verified against its published checksums, unzipped as
             UV_DIR/x86_64/uv.exe and UV_DIR/aarch64/uv.exe
It runs build_exe.sh for the launchers, compiles duely_setup.c with Zig (via uvx, nothing
installed), then appends the payload zip and the 16-byte trailer duely_setup.c looks for.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
MAGIC = b"DUELYPK1"
LIBS = ["-lgdi32", "-lcomctl32", "-lole32", "-luuid", "-lshell32", "-ladvapi32", "-lws2_32"]


def zigcc(*args: str, cwd: Path) -> None:
    subprocess.run(["uvx", "--from", "ziglang==0.14.0", "python", "-m", "ziglang", "cc", *args], cwd=cwd, check=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("release", type=Path)
    ap.add_argument("uv", type=Path)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()

    manifest = json.loads((a.release / "manifest.json").read_text())
    version = manifest["version"]
    zpath = a.release / manifest["file"] if "file" in manifest else next(a.release.glob("duely-*.zip"))
    digest = hashlib.sha256(zpath.read_bytes()).hexdigest()
    if manifest.get("sha256") and manifest["sha256"] != digest:
        sys.exit(f"{zpath.name} doesn't match its manifest: not packaging it")
    uvs = {"x64": a.uv / "x86_64" / "uv.exe", "arm64": a.uv / "aarch64" / "uv.exe"}
    for p in uvs.values():
        if not p.is_file():
            sys.exit(f"missing {p}")

    launchers = REPO / "dist" / "windows"
    subprocess.run(["bash", str(HERE / "build_exe.sh"), version, str(launchers)], check=True)

    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        subprocess.run(["uv", "run", "--quiet", "--no-project", "--with", "pillow==11.0.0", "python",
                        str(HERE / "make_res.py"), str(REPO / "assets" / "app_icon.png"), str(t / "setup.res"),
                        "--manifest"], check=True)
        (t / "duely_setup.c").write_bytes((HERE / "duely_setup.c").read_bytes())
        zigcc("-target", "x86_64-windows-gnu", "-municode", "-O2", "-s", "-Wl,--subsystem,windows",
              "duely_setup.c", "setup.res", *LIBS, "-o", "DuelySetup.exe", cwd=t)
        stub = (t / "DuelySetup.exe").read_bytes()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        with zipfile.ZipFile(zpath) as rel:
            for info in rel.infolist():
                if not info.is_dir():
                    z.writestr(f"common/release/{info.filename}", rel.read(info))
        z.write(HERE / "Duely.cmd", "common/Duely.cmd")
        z.write(uvs["x64"], "x64/uv.exe")
        z.write(uvs["arm64"], "arm64/uv.exe")
        z.write(launchers / "Duely.exe", "x64/Duely.exe")
        z.write(launchers / "Duely-arm64.exe", "arm64/Duely.exe")
    payload = buf.getvalue()

    out = a.out or launchers / f"DuelySetup-{version}.exe"
    out.write_bytes(stub + payload + struct.pack("<q", len(payload)) + MAGIC)
    print(f"Built {out} ({out.stat().st_size / 1048576:.1f} MB, version {version}, "
          f"sha256 {hashlib.sha256(out.read_bytes()).hexdigest()[:16]}…)")


if __name__ == "__main__":
    main()
