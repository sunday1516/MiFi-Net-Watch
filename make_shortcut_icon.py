"""生成开始菜单快捷方式用的多尺寸图标 shortcut.ico（纯标准库，无第三方依赖）。

画面：蓝色渐变圆角方块 + 白色信号扇形（类似 Wi-Fi / 基站）+ 右上角在线状态绿点。
用法： python make_shortcut_icon.py
"""
import math
import struct
import zlib
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ICON_PATH = BASE_DIR / "shortcut.ico"
PREVIEW_PATH = BASE_DIR / "shortcut.png"
SIZES = (16, 24, 32, 48, 64, 128, 256)


def _lerp(a, b, t):
    t = max(0.0, min(1.0, t))
    return a + (b - a) * t


def _mix(c1, c2, t):
    return tuple(_lerp(c1[i], c2[i], t) for i in range(3))


def _smin(a, b, k=14.0):
    """平滑并集（圆角过渡）。"""
    h = max(k - abs(a - b), 0.0) / k
    return min(a, b) - h * h * k * 0.25


def _rounded_rect_sdf(x, y, cx, cy, half, r):
    qx = abs(x - cx) - (half - r)
    qy = abs(y - cy) - (half - r)
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - r


def _arc_sdf(x, y, cx, cy, radius, half_width, a0, a1):
    dx, dy = x - cx, y - cy
    theta = math.atan2(dy, dx)
    # 角度规整到 [a0, a0+2pi) 方便与 [a0, a1] 比较
    t = theta
    while t < a0:
        t += 2 * math.pi
    while t > a0 + 2 * math.pi:
        t -= 2 * math.pi
    if t <= a1:
        px = cx + radius * math.cos(t)
        py = cy + radius * math.sin(t)
    else:
        e0 = (cx + radius * math.cos(a0), cy + radius * math.sin(a0))
        e1 = (cx + radius * math.cos(a1), cy + radius * math.sin(a1))
        d0 = math.hypot(x - e0[0], y - e0[1])
        d1 = math.hypot(x - e1[0], y - e1[1])
        px, py = (e0 if d0 <= d1 else e1)
    return math.hypot(x - px, y - py) - half_width


def _render(size):
    """返回 size*size 的 RGBA bytes（每像素 4 字节）。"""
    ss = 4  # 4x 超采样抗锯齿
    n = size * ss
    buf = bytearray(n * n * 4)

    # 以 256 画布为设计坐标
    scale = 256.0 / n
    cx = cy = 128.0
    half = 120.0
    radius = 54.0

    # 信号扇形参数（圆心偏下）
    sig_cx, sig_cy = 128.0, 186.0
    arcs = (
        (42.0, 9.0),
        (76.0, 9.0),
        (110.0, 9.0),
    )
    a0 = math.radians(-142.0)
    a1 = math.radians(-38.0)
    dot_r = 17.0

    # 右上角状态点
    bad_cx, bad_cy, bad_r = 198.0, 58.0, 21.0

    top = (46, 168, 255)
    bottom = (10, 72, 190)
    hi = (120, 206, 255)

    for py in range(n):
        y = (py + 0.5) * scale
        for px in range(n):
            x = (px + 0.5) * scale

            def cov(d):
                # 距离 d（设计坐标 256 画布单位）转成覆盖率；scale 为一个子像素的尺寸
                t = 0.5 - d / scale
                return 0.0 if t <= 0.0 else (1.0 if t >= 1.0 else t)

            d_rect = _rounded_rect_sdf(x, y, cx, cy, half, radius)
            alpha = cov(d_rect)
            if alpha <= 0.0:
                continue

            # 背景渐变
            ty = max(0.0, min(1.0, (y - (cy - half)) / (2 * half)))
            col = _mix(top, bottom, ty ** 0.85)
            # 左上柔和高光
            gx = 1.0 - ((x - 80.0) ** 2 + (y - 58.0) ** 2) ** 0.5 / 180.0
            if gx > 0:
                col = _mix(col, hi, 0.22 * gx)
            # 底部轻微压暗，增加立体感
            if ty > 0.72:
                col = _mix(col, (5, 40, 120), (ty - 0.72) * 0.9)

            # 白色信号图形（平滑并集）
            d_sig = _arc_sdf(x, y, sig_cx, sig_cy, arcs[2][0], arcs[2][1], a0, a1)
            for r, hw in reversed(arcs[:2]):
                d_sig = _smin(d_sig, _arc_sdf(x, y, sig_cx, sig_cy, r, hw, a0, a1), 10.0)
            d_sig = _smin(d_sig, math.hypot(x - sig_cx, y - sig_cy) - dot_r, 10.0)
            w = cov(d_sig)
            if w > 0.0:
                col = _mix(col, (255, 255, 255), w)

            # 右上角绿色状态点 + 白边
            d_bad = math.hypot(x - bad_cx, y - bad_cy) - bad_r
            d_ring = d_bad - 5.5
            w = cov(d_ring)
            if w > 0.0:
                col = _mix(col, (255, 255, 255), w)
            w = cov(d_bad)
            if w > 0.0:
                col = _mix(col, (30, 205, 120), w)

            a = int(round(alpha * 255))
            i = (py * n + px) * 4
            buf[i] = int(round(col[0]))
            buf[i + 1] = int(round(col[1]))
            buf[i + 2] = int(round(col[2]))
            buf[i + 3] = a

    # 盒式滤波下采样到目标尺寸（预乘 alpha 避免边缘黑边）
    out = bytearray(size * size * 4)
    inv = 1.0 / (ss * ss)
    for oy in range(size):
        for ox in range(size):
            r = g = b = a = 0.0
            for dy in range(ss):
                base = ((oy * ss + dy) * n + ox * ss) * 4
                for dx in range(ss):
                    i = base + dx * 4
                    pa = buf[i + 3] / 255.0
                    r += buf[i] * pa
                    g += buf[i + 1] * pa
                    b += buf[i + 2] * pa
                    a += buf[i + 3]
            a *= inv
            if a > 0:
                k = 255.0 / (a * ss * ss)
                r *= k
                g *= k
                b *= k
            o = (oy * size + ox) * 4
            out[o] = max(0, min(255, int(round(r))))
            out[o + 1] = max(0, min(255, int(round(g))))
            out[o + 2] = max(0, min(255, int(round(b))))
            out[o + 3] = max(0, min(255, int(round(a))))
    return bytes(out)


def _png(size, rgba):
    raw = bytearray()
    stride = size * 4
    for y in range(size):
        raw.append(0)
        raw += rgba[y * stride:(y + 1) * stride]

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )


def main():
    images = []
    for s in SIZES:
        rgba = _render(s)
        images.append((s, _png(s, rgba)))
        print(f"rendered {s}x{s}")
    # ICO：PNG 压缩条目（Vista+ 支持；Windows 10/11 资源管理器与开始菜单均支持）
    count = len(images)
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    entries = []
    blobs = []
    for s, png in images:
        entries.append(struct.pack("<BBBBHHII", s if s < 256 else 0, s if s < 256 else 0, 0, 0, 1, 32, len(png), offset))
        blobs.append(png)
        offset += len(png)
    ICON_PATH.write_bytes(header + b"".join(entries) + b"".join(blobs))
    # 256 预览图
    big = dict(images)[256]
    PREVIEW_PATH.write_bytes(big)
    print("written:", ICON_PATH, ICON_PATH.stat().st_size, "bytes;", PREVIEW_PATH)


if __name__ == "__main__":
    main()
