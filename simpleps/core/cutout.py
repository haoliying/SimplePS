"""交互式抠图：矩形框选 + 前景/背景笔刷（基于 GrabCut，v4 增强版）。

v4 改进：
- GrabCut 结果只保留最大前景连通域，去除孤立噪点
- 引导滤波生成柔和半透明边缘（发丝、毛边更自然）
- 笔刷标记时若只有确定前景无确定背景，自动补充连通域背景种子，避免崩溃
"""

from __future__ import annotations

import numpy as np
from PIL import Image

from ..utils import require_cv2, to_bgr, bgr_to_rgba
from .background import (
    _morph_cleanup, _guided_filter, _alpha_matting, _lab, _corner_seeds, _connected_background,
)


def clean_alpha(alpha: np.ndarray, kernel_size: int = 3, close: int = 1, open_: int = 1) -> np.ndarray:
    """形态学清理 alpha：去小噪点、填补细小空洞。"""
    import cv2
    k = max(1, int(kernel_size) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    out = alpha.copy()
    if close > 0:
        out = cv2.morphologyEx(out, cv2.MORPH_CLOSE, kernel, iterations=close)
    if open_ > 0:
        out = cv2.morphologyEx(out, cv2.MORPH_OPEN, kernel, iterations=open_)
    return out


def _feather(alpha: np.ndarray, radius: float) -> np.ndarray:
    import cv2
    if radius <= 0:
        return alpha
    k = max(3, int(round(radius * 2 + 1)) | 1)
    return cv2.GaussianBlur(alpha, (k, k), radius)


def _finalize(alpha: np.ndarray, bgr: np.ndarray, feather: float,
              cleanup: bool, soft_edge: bool) -> np.ndarray:
    # 精细边缘：matting 恢复半透明细节；软边关闭时仅做形态学清理。
    if soft_edge:
        alpha = _alpha_matting(bgr, alpha)
    elif cleanup:
        alpha = _morph_cleanup(alpha)
    return _feather(alpha, feather)


def rect_cutout(
    image: Image.Image,
    rect: tuple[int, int, int, int],
    iterations: int = 6,
    feather: float = 1.0,
    cleanup: bool = True,
    soft_edge: bool = True,
) -> Image.Image:
    """用矩形框做抠图（GrabCut + 连通域清理 + 软边）。

    Args:
        rect: ``(x, y, width, height)``，框住需要保留的主体。
    """
    require_cv2()
    import cv2

    bgr = to_bgr(image)
    h, w = bgr.shape[:2]
    x, y, rw, rh = [int(v) for v in rect]
    rw, rh = max(1, rw), max(1, rh)
    x = int(np.clip(x, 0, w - 1))
    y = int(np.clip(y, 0, h - 1))
    rw = int(np.clip(rw, 1, w - x))
    rh = int(np.clip(rh, 1, h - y))

    mask = np.zeros((h, w), dtype=np.uint8)
    bgd = np.zeros((1, 65), dtype=np.float64)
    fgd = np.zeros((1, 65), dtype=np.float64)
    cv2.grabCut(
        bgr, mask, (x, y, rw, rh), bgd, fgd,
        max(1, int(iterations)), cv2.GC_INIT_WITH_RECT,
    )
    alpha = np.where((mask == cv2.GC_BGD) | (mask == cv2.GC_PR_BGD), 0, 255).astype(np.uint8)
    alpha = _finalize(alpha, bgr, feather, cleanup, soft_edge)
    return bgr_to_rgba(bgr, alpha)


def grabcut_with_marks(
    image: Image.Image,
    fg_mask: np.ndarray | None = None,
    bg_mask: np.ndarray | None = None,
    rect: tuple[int, int, int, int] | None = None,
    iterations: int = 6,
    feather: float = 1.0,
    cleanup: bool = True,
    soft_edge: bool = True,
) -> Image.Image:
    """结合笔刷标记做精细抠图（v4：自动补背景种子 + 软边）。

    Args:
        fg_mask: 与图片同尺寸的 uint8 掩码，>0 处标记为"确定前景"。
        bg_mask: 与图片同尺寸的 uint8 掩码，>0 处标记为"确定背景"。
        rect: 可选初始矩形 ``(x, y, w, h)``。
    """
    require_cv2()
    import cv2
    from scipy import ndimage

    bgr = to_bgr(image)
    h, w = bgr.shape[:2]

    if fg_mask is None and bg_mask is None and rect is None:
        raise ValueError("请至少提供矩形框或前景/背景笔刷标记")

    bgd = np.zeros((1, 65), dtype=np.float64)
    fgd = np.zeros((1, 65), dtype=np.float64)

    if rect is not None:
        mask = np.zeros((h, w), dtype=np.uint8)
        x, y, rw, rh = [int(v) for v in rect]
        x = int(np.clip(x, 0, w - 1))
        y = int(np.clip(y, 0, h - 1))
        rw = int(np.clip(rw, 1, w - x))
        rh = int(np.clip(rh, 1, h - y))
        cv2.grabCut(
            bgr, mask, (x, y, rw, rh), bgd, fgd,
            max(1, int(iterations // 2)), cv2.GC_INIT_WITH_RECT,
        )
    else:
        mask = np.full((h, w), cv2.GC_PR_FGD, dtype=np.uint8)

    if bg_mask is not None:
        bm = np.asarray(bg_mask)
        if bm.shape != (h, w):
            raise ValueError("背景笔刷掩码尺寸与图片不一致")
        mask[bm > 0] = cv2.GC_BGD

    if fg_mask is not None:
        fm = np.asarray(fg_mask)
        if fm.shape != (h, w):
            raise ValueError("前景笔刷掩码尺寸与图片不一致")
        mask[fm > 0] = cv2.GC_FGD

    # v4：若缺少确定背景种子，用四角连通域自动补充，避免 GrabCut 崩溃并提升效果
    if not (mask == cv2.GC_BGD).any():
        lab = _lab(bgr)
        seeds = _corner_seeds(lab)
        auto_bg = np.zeros((h, w), bool)
        for t in (26, 40, 56):
            auto_bg |= _connected_background(lab, seeds, t)
        # 不覆盖用户明确标记的前景
        auto_bg &= (mask != cv2.GC_FGD)
        mask[auto_bg] = cv2.GC_BGD

    if (mask == cv2.GC_BGD).any() and ((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD)).any():
        cv2.grabCut(
            bgr, mask, None, bgd, fgd,
            max(1, int(iterations)), cv2.GC_INIT_WITH_MASK,
        )
    else:
        # 极端情况兜底：按当前标记直接生成 alpha
        mask = np.where(mask == cv2.GC_BGD, 0, 255).astype(np.uint8)
        alpha = np.where(mask == 0, 0, 255).astype(np.uint8)
        return bgr_to_rgba(bgr, _finalize(alpha, bgr, feather, cleanup, soft_edge))

    alpha = np.where((mask == cv2.GC_BGD) | (mask == cv2.GC_PR_BGD), 0, 255).astype(np.uint8)
    alpha = _finalize(alpha, bgr, feather, cleanup, soft_edge)
    return bgr_to_rgba(bgr, alpha)
