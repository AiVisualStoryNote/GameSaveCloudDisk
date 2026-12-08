#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DLSS5 滤镜客观质量度量（无第三方依赖）。

用法:
    python quality_probe.py orig.bmp filtered.bmp [--stride 2] [--label 新方案]

对比「原图」与「滤镜输出」，输出 6 个可量化指标：

    grad     全图亮度梯度能量均值（越大越锐，原图即基线）
    edge     强边缘处梯度能量（细节是否真的回来了）
    flat     平坦区残余标准差（噪点/压缩块是否被放大）
    halo     过冲像素占比（白边、黑边光晕）
    color    平坦区色度扰动（色噪、彩边）
    local    局部对比增益（画面通透感 / 立体感）

判断标准不是越大越好，而是「edge 明显上升 + flat 基本不变 + halo 极低」。
"""

import struct
import sys

LW_R, LW_G, LW_B = 0.299, 0.587, 0.114


def load_bmp(path):
    """读取 32bpp BI_RGB 的 BMP，返回 (w, h, 像素 bytes 列表)。"""
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < 54 or data[0:2] != b"BM":
        raise SystemExit("不是 BMP 文件: " + path)
    off = struct.unpack_from("<I", data, 10)[0]
    w, h = struct.unpack_from("<ii", data, 18)
    bpp = struct.unpack_from("<H", data, 28)[0]
    if bpp != 32:
        raise SystemExit("只支持 32bpp BMP，实际 %d: %s" % (bpp, path))
    flip = h > 0
    h = abs(h)
    stride = w * 4
    rows = []
    for y in range(h):
        fy = (h - 1 - y) if flip else y
        s = off + fy * stride
        rows.append(data[s:s + stride])
    return w, h, rows


def luma_rows(w, h, rows):
    """转灰度（0..255 浮点，用 memoryview 批量取整提速）。"""
    out = []
    for row in rows:
        mv = memoryview(row)
        r = mv[2::4]
        g = mv[1::4]
        b = mv[0::4]
        out.append([LW_B * b[i] + LW_G * g[i] + LW_R * r[i] for i in range(w)])
    return out


def probe(orig_path, filt_path, stride):
    w0, h0, rows0 = load_bmp(orig_path)
    w1, h1, rows1 = load_bmp(filt_path)
    if (w0, h0) != (w1, h1):
        raise SystemExit("尺寸不一致: %dx%d vs %dx%d" % (w0, h0, w1, h1))
    w, h = w0, h0
    lo = luma_rows(w, h, rows0)
    lf = luma_rows(w, h, rows1)

    s = stride
    n = 0
    gsum_o = gsum_f = 0.0
    edge_o = edge_f = 0.0
    edge_n = 0
    flat_o = flat_f = 0.0
    flat_n = 0
    dev2 = 0.0
    halo = 0
    csum = 0.0
    c_n = 0
    lsum_o = lsum_f = 0.0

    grads = []

    for y in range(s, h - s, s):
        ro = lo[y]
        rf = lf[y]
        rup_o, rdn_o = lo[y - s], lo[y + s]
        for x in range(s, w - s, s):
            gx_o = (ro[x + s] - ro[x - s]) * 0.5
            gy_o = (rdn_o[x] - rup_o[x]) * 0.5
            go = abs(gx_o) + abs(gy_o)
            gx_f = (rf[x + s] - rf[x - s]) * 0.5
            gy_f = (lf[y + s][x] - lf[y - s][x]) * 0.5
            gf = abs(gx_f) + abs(gy_f)
            gsum_o += go
            gsum_f += gf
            grads.append(go)
            n += 1

            # 局部对比增益：用 3x3 均值近似大尺度亮度
            m = (ro[x - s] + ro[x + s] + rup_o[x] + rdn_o[x] + ro[x]) / 5.0
            lsum_o += abs(ro[x] - m)
            mf = (rf[x - s] + rf[x + s] + lf[y - s][x] + lf[y + s][x] + rf[x]) / 5.0
            lsum_f += abs(rf[x] - mf)

            # 平坦区：原图局部梯度极低
            if go < 1.2:
                flat_n += 1
                d = rf[x] - ro[x]
                dev2 += d * d
                mv = memoryview(rows0[(h - 1 - y) if False else y])
                # 色度扰动（B-Y, R-Y 简化版）
                px0 = rows0[y]
                px1 = rows1[y]
                o = x * 4
                yy0 = 0.114 * px0[o] + 0.587 * px0[o + 1] + 0.299 * px0[o + 2]
                yy1 = 0.114 * px1[o] + 0.587 * px1[o + 1] + 0.299 * px1[o + 2]
                cb0 = (px0[o] - yy0) * 0.564
                cr0 = (px0[o + 2] - yy0) * 0.713
                cb1 = (px1[o] - yy1) * 0.564
                cr1 = (px1[o + 2] - yy1) * 0.713
                csum += abs(cb1 - cb0) + abs(cr1 - cr0)
                c_n += 1

            # 过冲：输出超过原图 3x3 邻域 min/max 超过 6 个灰阶才算真光晕。
            # 着色器 anti-ringing 允许的 slack 最大约 5/255，阈值必须高于它，
            # 否则会把「被允许的合法锐化」误判成光晕。
            if abs(rf[x] - ro[x]) > 6.0:
                nb = (ro[x - s], ro[x + s], rup_o[x], rdn_o[x],
                      rup_o[x - s], rup_o[x + s], rdn_o[x - s], rdn_o[x + s])
                if rf[x] > max(nb) + 6.0 or rf[x] < min(nb) - 6.0:
                    halo += 1

    if not n:
        raise SystemExit("采样点为空，检查 --stride")

    # 强边缘子集：原图梯度前 20%
    grads.sort()
    thr = grads[int(len(grads) * 0.80)]
    for y in range(s, h - s, s):
        ro = lo[y]
        rf = lf[y]
        rup_o, rdn_o = lo[y - s], lo[y + s]
        for x in range(s, w - s, s):
            go = abs(ro[x + s] - ro[x - s]) * 0.5 + abs(rdn_o[x] - rup_o[x]) * 0.5
            if go >= thr:
                edge_n += 1
                edge_o += go
                edge_f += abs(rf[x + s] - rf[x - s]) * 0.5 + abs(lf[y + s][x] - lf[y - s][x]) * 0.5

    def rel(a, b):
        return (b / a) if a > 1e-9 else 0.0

    return {
        "n": n,
        "grad_o": gsum_o / n,
        "grad_f": gsum_f / n,
        "edge_o": edge_o / max(edge_n, 1),
        "edge_f": edge_f / max(edge_n, 1),
        "flat_sigma": (dev2 / max(flat_n, 1)) ** 0.5,
        "flat_n": flat_n,
        "halo": 100.0 * halo / n,
        "color": csum / max(c_n, 1),
        "local_o": lsum_o / n,
        "local_f": lsum_f / n,
    }


def main():
    args = [a for a in sys.argv[1:]]
    stride = 2
    label = ""
    files = []
    i = 0
    while i < len(args):
        if args[i] == "--stride":
            stride = int(args[i + 1]); i += 2
        elif args[i] == "--label":
            label = args[i + 1]; i += 2
        else:
            files.append(args[i]); i += 1
    if len(files) != 2:
        raise SystemExit(__doc__)

    r = probe(files[0], files[1], stride)
    tag = label or "结果"
    print("== %s ==" % tag)
    print("  采样点            %d" % r["n"])
    print("  grad   全图梯度   %.3f → %.3f   ×%.2f" % (r["grad_o"], r["grad_f"], r["grad_f"] / max(r["grad_o"], 1e-9)))
    print("  edge   强边缘梯度 %.3f → %.3f   ×%.2f" % (r["edge_o"], r["edge_f"], r["edge_f"] / max(r["edge_o"], 1e-9)))
    print("  local  局部对比   %.3f → %.3f   ×%.2f" % (r["local_o"], r["local_f"], r["local_f"] / max(r["local_o"], 1e-9)))
    print("  flat   平坦区σ    %.3f 灰阶（噪点放大）" % r["flat_sigma"])
    print("  halo   过冲占比   %.2f%%" % r["halo"])
    print("  color  平坦区色度扰动 %.3f 灰阶" % r["color"])


if __name__ == "__main__":
    main()
