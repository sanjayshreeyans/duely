"""Write a Windows .res file holding the app icon, without a resource compiler.

    uv run --with pillow python make_res.py app_icon.png out.res

Zig's own resource compiler doesn't link on recent macOS, but its linker (lld) takes a
compiled .res directly, so this writes one: the icon's images as RT_ICON entries and an
RT_GROUP_ICON table pointing at them (the format rc.exe produces).
"""
import io
import struct
import sys

from PIL import Image

RT_ICON, RT_GROUP_ICON, RT_MANIFEST, LANG_EN_US = 3, 14, 24, 0x0409

# For DuelySetup.exe: run as the current user (Windows would otherwise ask for admin rights
# for anything named "setup"), modern controls (the progress bar), sharp text on high-DPI.
SETUP_MANIFEST = b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v3"><security><requestedPrivileges>
    <requestedExecutionLevel level="asInvoker" uiAccess="false"/>
  </requestedPrivileges></security></trustInfo>
  <dependency><dependentAssembly><assemblyIdentity type="win32" name="Microsoft.Windows.Common-Controls"
    version="6.0.0.0" processorArchitecture="*" publicKeyToken="6595b64144ccf1df" language="*"/></dependentAssembly></dependency>
  <application xmlns="urn:schemas-microsoft-com:asm.v3"><windowsSettings>
    <dpiAware xmlns="http://schemas.microsoft.com/SMI/2005/WindowsSettings">true</dpiAware>
  </windowsSettings></application>
  <compatibility xmlns="urn:schemas-microsoft-com:compatibility.v1"><application>
    <supportedOS Id="{8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a}"/>
  </application></compatibility>
</assembly>
"""


def entry(type_id: int, name_id: int, data: bytes, flags: int) -> bytes:
    header = struct.pack("<II", len(data), 32) + struct.pack("<HHHH", 0xFFFF, type_id, 0xFFFF, name_id)
    header += struct.pack("<IHHII", 0, flags, LANG_EN_US, 0, 0)
    return header + data + b"\0" * (-len(data) % 4)


def main(png: str, out: str, manifest: bool = False) -> None:
    buf = io.BytesIO()
    Image.open(png).convert("RGBA").save(buf, format="ICO", sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])
    ico = buf.getvalue()
    _, _, count = struct.unpack_from("<HHH", ico, 0)
    res = entry(0, 0, b"", 0)                       # the empty first entry every .res starts with
    group = struct.pack("<HHH", 0, 1, count)
    for i in range(count):
        w, h, colors, _r, planes, bpp, size, offset = struct.unpack_from("<BBBBHHII", ico, 6 + 16 * i)
        res += entry(RT_ICON, i + 1, ico[offset:offset + size], 0x1010)
        group += struct.pack("<BBBBHHIH", w, h, colors, 0, planes, bpp, size, i + 1)
    res += entry(RT_GROUP_ICON, 1, group, 0x1030)
    if manifest:
        res += entry(RT_MANIFEST, 1, SETUP_MANIFEST, 0x1030)
    with open(out, "wb") as f:
        f.write(res)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], manifest="--manifest" in sys.argv[3:])
