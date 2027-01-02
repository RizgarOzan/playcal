import json
import random
import struct
import subprocess
import sys
import zlib

import pytest

from playcal.visual import SIG, PngError, diff, read_png, write_png


ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
         (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))


def encode(path, w, h, rows, ctype, bpp, depth=8, interlace=0, trailing=b""):
    """Test-side PNG writer that uses every filter type, to exercise the reader's unfiltering."""
    chunk = lambda k, b: struct.pack(">I", len(b)) + k + b + struct.pack(">I", zlib.crc32(k + b))

    def filtered(row, prev, f):
        out = bytearray()
        for i, v in enumerate(row):
            a = row[i - bpp] if i >= bpp else 0
            b, c = prev[i], (prev[i - bpp] if i >= bpp else 0)
            if f == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else b if pb <= pc else c
            else:
                pred = [0, a, b, (a + b) // 2][f]
            out.append((v - pred) & 255)
        return bytes(out)

    raw = bytearray()
    passes = ADAM7 if interlace else ((0, 0, 1, 1),)
    for pass_index, (x0, y0, dx, dy) in enumerate(passes):
        pw = 0 if w <= x0 else (w - x0 + dx - 1) // dx
        ph = 0 if h <= y0 else (h - y0 + dy - 1) // dy
        if not pw or not ph:
            continue
        prev = bytes(pw * bpp)
        for py in range(ph):
            y = y0 + py * dy
            row = (b"".join(rows[y][x * bpp:(x + 1) * bpp] for x in range(x0, w, dx))
                   if interlace else rows[y])
            raw += bytes([(py + pass_index) % 5]) + filtered(row, prev, (py + pass_index) % 5)
            prev = row
    path.write_bytes(SIG + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, depth, ctype, 0, 0, interlace))
                     + chunk(b"IDAT", zlib.compress(bytes(raw) + trailing)) + chunk(b"IEND", b""))


def expected_rgba(rows, ctype, depth, w):
    out = []
    for row in rows:
        if depth == 16:
            row = row[0::2]
        if ctype == 6:
            out.append(bytes(row))
            continue
        rgba = bytearray()
        for x in range(w):
            if ctype == 2:
                r, g, b = row[x * 3:x * 3 + 3]
                a = 255
            elif ctype == 0:
                r = g = b = row[x]
                a = 255
            else:
                g0, a = row[x * 2:x * 2 + 2]
                r = g = b = g0
            rgba += bytes((r, g, b, a))
        out.append(bytes(rgba))
    return out


def test_reader_undoes_every_filter(tmp_path):
    rnd = random.Random(1)
    w, h = 7, 10
    rgb = [bytes(rnd.randrange(256) for _ in range(w * 3)) for _ in range(h)]
    encode(tmp_path / "a.png", w, h, rgb, 2, 3)
    _, _, rows = read_png(tmp_path / "a.png")
    assert [r[0::4] + r[1::4] for r in rows] == [r[0::3] + r[1::3] for r in rgb]
    assert all(r[3::4] == b"\xff" * w for r in rows)
    write_png(tmp_path / "b.png", w, h, rows)
    assert read_png(tmp_path / "b.png")[2] == rows


@pytest.mark.parametrize("ctype,channels", [(0, 1), (2, 3), (4, 2), (6, 4)])
@pytest.mark.parametrize("depth", [8, 16])
def test_interlaced_reader_every_colour_type_depth_and_small_size(tmp_path, ctype, channels, depth):
    bpp = channels * (depth // 8)
    for w in range(1, 10):
        for h in range(1, 10):
            rnd = random.Random((ctype << 20) + (depth << 12) + (w << 6) + h)
            rows = [rnd.randbytes(w * bpp) for _ in range(h)]
            encode(tmp_path / "interlaced.png", w, h, rows, ctype, bpp, depth, interlace=1)
            assert read_png(tmp_path / "interlaced.png") == (w, h, expected_rgba(rows, ctype, depth, w))


def test_interlaced_reader_handles_every_filter_in_each_pass(tmp_path):
    rnd = random.Random(3)
    w, h, bpp = 9, 37, 8
    rows = [rnd.randbytes(w * bpp) for _ in range(h)]
    encode(tmp_path / "filters.png", w, h, rows, 6, bpp, depth=16, interlace=1)
    assert read_png(tmp_path / "filters.png")[2] == expected_rgba(rows, 6, 16, w)


def test_interlaced_png_diffs_like_plain_png(tmp_path):
    rnd = random.Random(4)
    w, h = 9, 9
    rows = [rnd.randbytes(w * 4) for _ in range(h)]
    encode(tmp_path / "plain.png", w, h, rows, 6, 4)
    encode(tmp_path / "interlaced.png", w, h, rows, 6, 4, interlace=1)
    plain, interlaced = read_png(tmp_path / "plain.png"), read_png(tmp_path / "interlaced.png")
    assert interlaced == plain
    assert diff(plain, interlaced, tolerance=0)[0]["changed_pixels"] == 0


def test_short_interlaced_data_is_refused(tmp_path):
    encode(tmp_path / "short.png", 8, 8, [bytes(32)] * 7 + [b""], 6, 4, interlace=1)
    with pytest.raises(PngError, match="image data too short"):
        read_png(tmp_path / "short.png")


def test_trailing_interlaced_data_is_refused(tmp_path):
    encode(tmp_path / "long.png", 8, 8, [bytes(32)] * 8, 6, 4, interlace=1, trailing=b"\0")
    with pytest.raises(PngError, match="image data too long"):
        read_png(tmp_path / "long.png")


def test_diff_counts_only_pixels_over_tolerance():
    base = (4, 2, [b"\x10\x10\x10\xff" * 4, b"\x10\x10\x10\xff" * 4])
    new = (4, 2, [b"\x14\x10\x10\xff" * 4, b"\x10\x10\x10\xff" * 3 + b"\xff\x10\x10\xff"])
    out, rows = diff(base, new, tolerance=8)
    assert (out["changed_pixels"], out["box"]) == (1, [3, 1, 3, 1])
    assert rows[1][12:16] == b"\xff\x00\x00\xff"
    assert diff(base, (2, 2, base[2]))[0]["same_size"] is False
    assert diff(base, new, tolerance=8, ignore=[(3, 0, 3, 1)])[0]["changed_pixels"] == 0


def test_cli_save_then_check(tmp_path):
    w, h = 10, 10
    rows = [b"\x20\x40\x60\xff" * w for _ in range(h)]
    write_png(tmp_path / "shot.png", w, h, rows)
    run = lambda *a: subprocess.run([sys.executable, "-m", "playcal", "visual", *a, "--dir", str(tmp_path / "b"), "--json"],
                                    capture_output=True, text=True)
    assert run("save", "lvl", str(tmp_path / "shot.png")).returncode == 0
    r = run("check", "lvl", str(tmp_path / "shot.png"))
    assert r.returncode == 0 and json.loads(r.stdout)["verdict"] == "ok"
    rows[5] = b"\x20\x40\x60\xff" * 5 + b"\xff\xff\xff\xff" * 5
    write_png(tmp_path / "shot2.png", w, h, rows)
    r = run("check", "lvl", str(tmp_path / "shot2.png"))
    out = json.loads(r.stdout)
    assert r.returncode == 1 and out["changed_pixels"] == 5 and (tmp_path / "b" / "lvl.diff.png").exists()
    assert run("check", "lvl", str(tmp_path / "shot2.png"), "--ignore", "5,5,9,5").returncode == 0
    assert run("check", "lvl", str(tmp_path / "shot2.png"), "--ignore", "5,5").returncode == 2


def test_16_bit_png_is_read_at_8_bits(tmp_path):
    rnd = random.Random(2)
    w, h = 5, 6
    # RGBA, 16 bits per sample, big-endian: the high byte must survive, the low byte is dropped.
    rgba16 = [bytes(rnd.randrange(256) for _ in range(w * 8)) for _ in range(h)]
    encode(tmp_path / "deep.png", w, h, rgba16, 6, 8, depth=16)
    got_w, got_h, rows = read_png(tmp_path / "deep.png")
    assert (got_w, got_h) == (w, h)
    assert rows == [r[0::2] for r in rgba16]
    # 16-bit grey, no alpha, every filter type again
    grey16 = [bytes(rnd.randrange(256) for _ in range(w * 2)) for _ in range(h)]
    encode(tmp_path / "grey.png", w, h, grey16, 0, 2, depth=16)
    rows = read_png(tmp_path / "grey.png")[2]
    assert [r[0::4] for r in rows] == [r[0::2] for r in grey16] and all(r[3::4] == b"\xff" * w for r in rows)
