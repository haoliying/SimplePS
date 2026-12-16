"""背景去除算法（v5 智能识别版）。

两种无需深度学习、可离线运行的方案：

1. ``auto_remove_background`` —— **自动识别主体**：用颜色显著性定位主体
   包围盒，再用 OpenCV GrabCut 的**矩形模式**分割。GrabCut 会从矩形内外
   各自学习颜色模型（高斯混合），因此不依赖"背景是某个固定颜色"的假设，
   对白衬衫/灰背景、草帽/橙背景这类主体与背景近色的照片同样有效。
2. ``remove_by_color`` —— 按采样颜色 + 连通域去背景，适合纯色 / 渐变背景
   的证件照、产品图。

版本演进与关键修复
------------------
- v3：取四边中点做背景种子 → 主体贴边时中点落在主体上，误删主体。
- v4：改四角种子 + 大容差连通域泛洪 → 真实照片上"去除太多"，浅色主体
  （白 T 恤、草帽）和背景颜色接近时被整块删除。
- v5：自动去背景**弃用颜色泛洪**，改用显著性 bbox + GrabCut 矩形模式。
  在真实人像照片上，主体从"只剩头发"恢复到完整保留人脸与衣服。

性能：在最长边受限的缩略图（默认 1024px）上计算 alpha，再放大还原，
600 万像素照片约 0.7s。
"""

from __future__ import annotations

import numpy as np
from PIL import Image

from ..utils import require_cv2, to_bgr, bgr_to_rgba

DEFAULT_MAX_SIDE = 1024


def _lab(bgr: np.ndarray) -> np.ndarray:
    import cv2
    return cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB).astype(np.float32)


def _prepare(bgr: np.ndarray, max_side: int):
    import cv2
    h, w = bgr.shape[:2]
    longest = max(h, w)
    if longest <= max_side or max_side <= 0:
        return bgr, 1.0, (w, h)
    scale = max_side / float(longest)
    sw, sh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    small = cv2.resize(bgr, (sw, sh), interpolation=cv2.INTER_AREA)
    return small, scale, (w, h)


def _restore(alpha_small: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    import cv2
    w, h = size
    if alpha_small.shape[1] == w and alpha_small.shape[0] == h:
        return alpha_small
    return cv2.resize(alpha_small, (w, h), interpolation=cv2.INTER_LINEAR)


def _feather_alpha(alpha: np.ndarray, radius: float) -> np.ndarray:
    if radius <= 0:
        return alpha
    import cv2
    k = int(max(1, round(radius * 2 + 1)))
    k += (k + 1) % 2
    return cv2.GaussianBlur(alpha, (k, k), radius)


def _guided_filter(alpha: np.ndarray, bgr: np.ndarray, radius: int = 6,
                   eps: float = 0.03) -> np.ndarray:
    """引导滤波：平滑 alpha 边缘同时贴合原图结构，产生柔和半透明边。"""
    import cv2
    gray = alpha.astype(np.float32) / 255.0
    guide = bgr.astype(np.float32) / 255.0
    mean_g = cv2.boxFilter(guide, -1, (radius, radius))
    mean_a = cv2.boxFilter(gray, -1, (radius, radius))
    cov = cv2.boxFilter(gray[..., None] * guide, -1, (radius, radius)) - mean_a[..., None] * mean_g
    var = cv2.boxFilter(guide * guide, -1, (radius, radius)) - mean_g * mean_g
    coeff = cov / (var + eps)
    b = mean_a[..., None] - coeff * mean_g
    out = (cv2.boxFilter(coeff, -1, (radius, radius)) * guide
           + cv2.boxFilter(b, -1, (radius, radius))).mean(axis=2)
    return (np.clip(out, 0, 1) * 255).astype(np.uint8)


def _alpha_matting(bgr: np.ndarray, alpha_binary: np.ndarray, radius: int = 11,
                   fg_iter: int = 2, bg_iter: int = 2) -> np.ndarray:
    """局部颜色 matting：把硬二值 alpha 细化为半透明边缘。

    在 GrabCut 的确定前景（腐蚀核心）与确定背景之间建立 trimap，仅对边界
    未知带用局部前景/背景颜色最小二乘求 alpha，让发丝、羽毛等半透明细节
    自然过渡，同时不改变主体内部与确定背景区。

    Args:
        bgr: 原图（BGR）。
        alpha_binary: GrabCut 得到的硬二值 alpha（0 或 255）。
        radius: 局部颜色采样窗口半径。
        fg_iter/bg_iter: 前景/背景核心腐蚀迭代数（决定未知带宽度）。
    """
    import cv2
    h, w = alpha_binary.shape[:2]
    if h < 8 or w < 8:
        return alpha_binary
    k3 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    base = cv2.morphologyEx(alpha_binary, cv2.MORPH_CLOSE, k3, iterations=1)
    # 去除孤立小噪点：面积 < 全图 0.1% 的连通域。阈值远小于真实主体，
    # 不会误删分离的主体部分（如草帽羽毛、肢体），只清理 GrabCut 遗留碎屑。
    n, labels, stats, _ = cv2.connectedComponentsWithStats((base > 128).astype(np.uint8))
    if n > 1:
        min_area = max(4, int(h * w * 0.001))
        keep = [i for i in range(1, n) if stats[i, cv2.CC_STAT_AREA] >= min_area]
        mask_keep = np.isin(labels, keep)
        base = np.where(mask_keep, base, 0).astype(np.uint8)
    sure_fg = cv2.erode(base, k3, iterations=fg_iter)
    sure_bg = cv2.erode(255 - base, k3, iterations=bg_iter)

    img = bgr.astype(np.float32) / 255.0
    wf = sure_fg.astype(np.float32) / 255.0
    wb = sure_bg.astype(np.float32) / 255.0
    # 局部前景色 F、背景色 B（盒式滤波做加权均值，O(1) 快速）
    cnt_f = np.maximum(cv2.boxFilter(wf, -1, (radius, radius)), 1e-4)[..., None]
    F = cv2.boxFilter(img * wf[..., None], -1, (radius, radius)) / cnt_f
    cnt_b = np.maximum(cv2.boxFilter(wb, -1, (radius, radius)), 1e-4)[..., None]
    B = cv2.boxFilter(img * wb[..., None], -1, (radius, radius)) / cnt_b
    diff = F - B
    denom = np.maximum((diff * diff).sum(axis=2), 1e-5)
    a = ((img - B) * diff).sum(axis=2) / denom
    a = np.clip(a, 0.0, 1.0)

    unknown = (sure_fg == 0) & (sure_bg == 0)
    a = np.where(unknown, a, base.astype(np.float32) / 255.0)
    a[sure_fg > 0] = 1.0
    a[sure_bg > 0] = 0.0
    return (a * 255.0).astype(np.uint8)


def _corner_seeds(lab: np.ndarray, corner: float = 0.05) -> np.ndarray:
    """从四角小块取背景色中位数（角落几乎总是背景）。"""
    h, w = lab.shape[:2]
    ch, cw = max(3, int(h * corner)), max(3, int(w * corner))
    patches = np.concatenate([
        lab[:ch, :cw].reshape(-1, 3), lab[:ch, -cw:].reshape(-1, 3),
        lab[-ch:, :cw].reshape(-1, 3), lab[-ch:, -cw:].reshape(-1, 3),
    ], axis=0)
    return np.median(patches, axis=0).reshape(1, 3).astype(np.float32)


def _estimate_subject_bbox(bgr: np.ndarray, bg_seed: np.ndarray,
                           margin: float = 0.04) -> tuple[int, int, int, int]:
    """用颜色显著性估计主体包围盒 (x, y, w, h)，四周留出背景带。

    显著前景 = 与四角背景色差异较大的像素。闭运算连接零散区域后，选面积
    较大且靠近画面中心的连通域作为主体。
    """
    import cv2
    h, w = bgr.shape[:2]
    lab = _lab(bgr)
    dist = np.linalg.norm(lab - bg_seed.reshape(1, 1, 3), axis=2)
    fg = (dist > 38).astype(np.uint8)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15))
    fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, kernel)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(fg)
    if n <= 1:
        x, y, ww, hh = 0, 0, w, h
    else:
        cx, cy = w / 2.0, h / 2.0
        best, best_score = 1, -1.0
        for i in range(1, n):
            x0, y0, rw, rh, area = stats[i]
            if area < h * w * 0.02:
                continue
            score = area / (h * w) - 0.3 * (abs((x0 + rw / 2) - cx) / w
                                             + abs((y0 + rh / 2) - cy) / h)
            if score > best_score:
                best_score, best = score, i
        x, y, ww, hh = [int(v) for v in stats[best, :4]]
    # 四周内缩留背景带，保证 GrabCut 有背景样本学习
    mx, my = int(w * margin), int(h * margin)
    x0, y0 = max(0, x - mx), max(0, y - my)
    x1, y1 = min(w, x + ww + mx), min(h, y + hh + my)
    if x0 == 0 and x1 == w:
        x0, x1 = int(w * 0.06), int(w * 0.94)
    if y0 == 0 and y1 == h:
        y0, y1 = int(h * 0.06), int(h * 0.94)
    return (x0, y0, max(1, x1 - x0), max(1, y1 - y0))


def _morph_cleanup(alpha: np.ndarray) -> np.ndarray:
    """轻微形态学清理，不做连通域删减（避免误删分离的主体部分）。"""
    import cv2
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    out = cv2.morphologyEx(alpha, cv2.MORPH_CLOSE, k, iterations=1)
    out = cv2.morphologyEx(out, cv2.MORPH_OPEN, k, iterations=1)
    return out


def _connected_background(lab: np.ndarray, seeds: np.ndarray, tol: float) -> np.ndarray:
    """与画面四边连通、且颜色接近背景种子的像素 mask。

    用 cv2.connectedComponents（4-连通）实现，避免依赖 scipy，保持 EXE 轻量。
    """
    import cv2
    h, w = lab.shape[:2]
    cand = np.zeros((h, w), bool)
    for s in seeds:
        cand |= np.linalg.norm(lab - s, axis=2) < tol
    if not cand.any():
        return np.zeros((h, w), bool)
    n, labels = cv2.connectedComponents(cand.astype(np.uint8), connectivity=4)
    if n <= 1:
        return np.zeros((h, w), bool)
    border = set(labels[0, :].tolist()) | set(labels[-1, :].tolist()) | \
             set(labels[:, 0].tolist()) | set(labels[:, -1].tolist())
    border.discard(0)
    if not border:
        return np.zeros((h, w), bool)
    return np.isin(labels, list(border))


def _alpha_from_distance(dist: np.ndarray, tolerance: float, softness: float) -> np.ndarray:
    softness = max(1e-3, float(softness))
    lo = max(0.0, tolerance - softness)
    hi = tolerance + softness
    t = np.clip((dist - lo) / (hi - lo), 0.0, 1.0)
    t = t * t * (3.0 - 2.0 * t)
    return (t * 255.0).astype(np.uint8)


def remove_by_color(
    image: Image.Image,
    samples: list[tuple[int, int]] | None = None,
    tolerance: float = 45.0,
    softness: float = 12.0,
    feather: float = 0.8,
    max_side: int = DEFAULT_MAX_SIDE,
    connectivity: bool = True,
) -> Image.Image:
    """按采样颜色去除背景（缩略图加速 + 连通域保护）。

    Args:
        image: 输入图片。
        samples: 背景采样点（原图坐标）。None 时自动取四角中位数色。
        tolerance: 颜色距离阈值（Lab 空间）。
        softness: 过渡带宽度。
        feather: 边缘羽化半径（原图像素）。
        max_side: 计算蒙版时缩略图最长边上限。
        connectivity: 是否只删除与画面边缘连通的背景。
    """
    require_cv2()
    bgr_full = to_bgr(image)
    bgr, scale, orig_size = _prepare(bgr_full, max_side)
    h, w = bgr.shape[:2]
    lab = _lab(bgr)

    if samples:
        pts = [(int(np.clip(x * scale, 0, w - 1)), int(np.clip(y * scale, 0, h - 1)))
               for x, y in samples]
        seeds = np.stack([lab[y, x] for x, y in pts]).astype(np.float32)
        seed = np.median(seeds, axis=0)
        dist = np.linalg.norm(lab - seed, axis=2)
        alpha_small = _alpha_from_distance(dist, tolerance, softness)
        if connectivity:
            bg = _connected_background(lab, seeds, tolerance)
            alpha_small = np.where(bg, 0, alpha_small).astype(np.uint8)
    else:
        seeds = _corner_seeds(lab)
        dist = np.linalg.norm(lab - seeds[0], axis=2)
        alpha_small = _alpha_from_distance(dist, tolerance, softness)
        if connectivity:
            bg = _connected_background(lab, seeds, tolerance)
            alpha_small = np.where(bg, 0, alpha_small).astype(np.uint8)

    alpha_small = _morph_cleanup(alpha_small)
    alpha = _restore(alpha_small, orig_size)
    alpha = _feather_alpha(alpha, feather)
    return bgr_to_rgba(bgr_full, alpha)


def auto_remove_background(
    image: Image.Image,
    iterations: int = 6,
    tolerance: float = 40.0,
    feather: float = 1.0,
    cleanup: bool = True,
    max_side: int = DEFAULT_MAX_SIDE,
    soft_edge: bool = True,
) -> Image.Image:
    """自动去背景（v5）：显著性 bbox + GrabCut 矩形模式智能识别主体。

    相比 v3/v4 的颜色泛洪，矩形模式从矩形内外分别学习前景/背景颜色模型，
    能正确处理主体与背景近色（白衬衫、草帽）的照片，不会"去除太多"。

    Args:
        image: 输入图片。
        iterations: GrabCut 迭代次数。
        tolerance: 保留参数（兼容性），显著性阈值内部使用固定值。
        feather: 边缘羽化半径（原图像素）。
        cleanup: 是否做形态学清理。
        max_side: GrabCut 在缩略图上运行，此为最长边上限。
        soft_edge: 是否用引导滤波生成柔和边缘。
    """
    require_cv2()
    import cv2

    bgr_full = to_bgr(image)
    bgr, scale, orig_size = _prepare(bgr_full, max_side)
    h, w = bgr.shape[:2]
    if h < 8 or w < 8:
        raise ValueError("图片尺寸过小，无法自动去背景")

    lab = _lab(bgr)
    bg_seed = _corner_seeds(lab)
    bbox = _estimate_subject_bbox(bgr, bg_seed)
    x, y, rw, rh = bbox

    mask = np.zeros((h, w), dtype=np.uint8)
    bgd = np.zeros((1, 65), dtype=np.float64)
    fgd = np.zeros((1, 65), dtype=np.float64)
    try:
        cv2.grabCut(bgr, mask, (x, y, rw, rh), bgd, fgd,
                    max(1, int(iterations)), cv2.GC_INIT_WITH_RECT)
        alpha_small = np.where(
            (mask == cv2.GC_BGD) | (mask == cv2.GC_PR_BGD), 0, 255
        ).astype(np.uint8)
    except cv2.error:
        # 极端情况（矩形无背景样本）：退回到颜色距离连通域方案
        seeds = _corner_seeds(lab, corner=0.08)
        dist = np.min(np.stack([np.linalg.norm(lab - s, axis=2) for s in seeds]), axis=0)
        alpha_small = np.where(dist < tolerance, 0, 255).astype(np.uint8)

    # 精细边缘：用局部颜色 matting 把硬二值 mask 细化为半透明 alpha。
    # 相比单纯引导滤波，matting 能恢复发丝/羽毛等半透明细节、消除锯齿白边。
    if soft_edge:
        alpha_small = _alpha_matting(bgr, alpha_small)
    elif cleanup:
        alpha_small = _morph_cleanup(alpha_small)

    alpha = _restore(alpha_small, orig_size)
    alpha = _feather_alpha(alpha, feather)
    return bgr_to_rgba(bgr_full, alpha)
