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

RT_ICON, RT_GROUP_ICON, LANG_EN_US = 3, 14, 0x0409


def entry(type_id: int, name_id: int, data: bytes, flags: int) -> bytes:
    header = struct.pack("<II", len(data), 32) + struct.pack("<HHHH", 0xFFFF, type_id, 0xFFFF, name_id)
    header += struct.pack("<IHHII", 0, flags, LANG_EN_US, 0, 0)
    return header + data + b"\0" * (-len(data) % 4)


def main(png: str, out: str) -> None:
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
    with open(out, "wb") as f:
        f.write(res)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
