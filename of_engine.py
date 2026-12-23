# -*- coding: utf-8 -*-
"""单层超框引擎（实验）—— 对照 Floowan 的 OverFrameAutoArtComposer。

参考实现：https://github.com/AmidoriA/master-duel-modding
    src/Floowan.Core/Imaging/OverFrameAutoArtComposer.cs

**这是实验代码，不在主程序路径上。** 主程序（app.py / overframe_ui.py）走的还是
原来的双层结构（底图卡补窗内 + 本卡写窗外叠图）。这里单独实现另一条路：

    不靠两层，一张 704×1024 画布自己解决所有事 ——
    主体先占位，卡框画的时候避开主体，于是主体能「挖穿」卡框。

用法见 of_lab.py（图形试验台）与 of_debug.py（分步落盘）。

与 Floowan 的对应关系：
    Compose()                          -> compose_single_layer()
    CreateFoilMaskArtBase()            -> ① FoilMask 底
    ResolveTypeLineStrip()             -> ② 类型条
    PaintLorePanel()                   -> ③⑥ 效果框
    BlitSubjectFoilMask()              -> ④ 主体溢出 + occupied
    DrawFramePunchedByRectangleAndSilhouette() -> ⑤ 卡框避让
    HasOverframableOverflow()          -> has_overframable_overflow()
    VisibleAlphaThreshold = 12         -> VISIBLE_ALPHA
    MaskKeepThreshold = 140            -> MASK_KEEP
    FoilMaskAlpha = 4                  -> overframe.WINDOW_HOLE_ALPHA
"""
from pathlib import Path

from PIL import Image, ImageDraw

import overframe as of

# 与 Floowan 同名的常量（见模块注释里的对应表）
VISIBLE_ALPHA = 12
MASK_KEEP = 140
FOIL_MASK_ALPHA = of.WINDOW_HOLE_ALPHA   # 4

# 复用主程序的几何常量，保证两边一致
CARD_W = of.CARD_W
CARD_H = of.CARD_H
ART_WINDOW = of.ART_WINDOW
PENDULUM_ART_WINDOW = of.PENDULUM_ART_WINDOW
LORE_RECT = of.LORE_RECT
PENDULUM_LORE_RECT = of.PENDULUM_LORE_RECT
OVERFLOW_SCALE = of.OVERFLOW_SCALE
PENDULUM = of.PENDULUM

# 与 Floowan 的 CustomArtScaleMin/Max 一致（滑块 ×0.5~×4，×1 = 正好 Cover）
CustomArtScaleMin = 0.5
CustomArtScaleMax = 4.0


def ClampSubjectScale(subject_scale):
    """对应 Floowan 的 ClampSubjectScale。"""
    return max(CustomArtScaleMin, min(CustomArtScaleMax, float(subject_scale)))
LAYOUT_NORMAL = of.LAYOUT_NORMAL
class OverframeError(Exception):
    """实验模块自己的异常（主程序的同名类在 core 里，不互相依赖）。"""
    pass

# ====================================================================== 单层超框
# 按 Floowan（AmidoriA/master-duel-modding）OverFrameAutoArtComposer 的原理实现：
# 不靠「底图卡 + 叠图」两层，而是在**一张 704×1024 画布**里自己解决所有事。
#
# 图层顺序（从下往上）：
#   ① FoilMask 底      整画布 (0,0,0,A=4)，源图 cover 铺进插图窗
#   ② 类型条           插图窗下沿→效果框上沿那条缝，同一张源图续上
#   ③ 效果框软底       先清 A=0 再铺源图
#   ④ 主体溢出层       抠图主体(cover×1.38) 盖上，记 occupied 位图
#   ⑤ 卡框             **只在 occupied 为假的地方画** —— 主体在哪，框让开
#   ⑥ 效果框面板       米色面板盖在框上，occupied 处跳过
#
# 关键就是第 ⑤ 步：不是「先铺框再盖主体」，而是「先放主体、记下占位，画框时避让」。
# 这样主体能挖穿卡框（深色边距、效果框侧翼、灵摆绿边），这才是单层超框的本体。

VISIBLE_ALPHA = 12   # 低于此值视为没画东西（Floowan 的 VisibleAlphaThreshold）
MASK_KEEP = 140      # 抠图 mask 高于此值算主体（Floowan 的 MaskKeepThreshold）


def _art_window_rect(layout):
    """插图窗矩形 (l, t, r, b)。"""
    ax, ay, aw, ah = of.art_box(int(layout))
    return (ax, ay, ax + aw, ay + ah)


def _lore_rects(layout):
    """(效果框面板矩形, 溢出硬切高度)。普通卡与灵摆用不同几何。"""
    lay = int(layout)
    if lay in PENDULUM:
        x, y, w, h = PENDULUM_LORE_RECT
        return (x, y, x + w, y + h), 640      # PendulumLoreCutTop
    x, y, w, h = LORE_RECT
    return (x, y, x + w, y + h), 759          # EffectLoreCutTop


def _contains(rect, x, y):
    l, t, r, b = rect
    return l <= x < r and t <= y < b


def _fit_cover_bounds(src_w, src_h, aw, ah, scale=1.0):
    """cover 缩放后的尺寸与左上角（居中于插图窗）。"""
    cover = max(aw / float(src_w), ah / float(src_h))
    r = cover * float(scale)
    return max(1, int(round(src_w * r))), max(1, int(round(src_h * r))), cover


def compose_single_layer(paths, card_id, source, subject=None, layout=None,
                         scale=1.0, dx=0, dy=0, frame=None, fast=False,
                         allow_chrome_punch=True, dump_dir=None):
    """单层超框：一张 704×1024 走完全程，主体可挖穿卡框。

    source  —— 铺插图窗的源图（卡图）；subject —— 跨框主体（透明 PNG，可空）。
    返回 RGBA 贴图，插图窗 alpha 为 FOIL_MASK_ALPHA(4)，主体像素同样写 4。
    若 subject 四边都没超出插图窗，抛 OverframeError —— 那出来只是普通换图。"""
    lay = int(layout) if layout is not None else LAYOUT_NORMAL
    fid = int(frame) if frame is not None else lay
    rs = Image.BILINEAR if fast else Image.LANCZOS
    W, H = CARD_W, CARD_H

    # dump_dir：给调试脚本用，每一步都把中间画布存一张
    _dump = Path(dump_dir) if dump_dir else None
    if _dump is not None:
        _dump.mkdir(parents=True, exist_ok=True)

    def _snap(name, im):
        """存一张原始 PNG（保留真实 alpha）+ 一张「alpha 当不透明」的查看图。

        为什么要两张：镜碎/超框用的是 **A=4 的近透明覆盖层**，看图工具把 4 当透明、
        露出白底，会显示成一大片白雾，看着像抠图失败。实际内容在 RGB 里是好的。
        查看图把 A>0 全画成不透明、垫中性灰底，才是真实观感。"""
        if _dump is None or im is None:
            return
        im.save(_dump / (name + '.png'))
        try:
            a = im.getchannel('A')
            vis = a.point(lambda v: 255 if v > 0 else 0)
            rgb = im.convert('RGB')
            flat = Image.new('RGB', im.size, (40, 44, 52))
            flat.paste(rgb, (0, 0), vis)
            flat.save(_dump / ('_' + name + '_查看.jpg'), quality=92)
        except Exception:
            pass

    art = _art_window_rect(lay)
    ax, ay, ar, ab = art
    aw, ah = ar - ax, ab - ay
    lore, lore_cut = _lore_rects(lay)
    typeline = (ax, ab, ar, min(lore_cut, H)) if lore_cut > ab else None
    shift = of._pendulum_shift(lay)

    src = of._open(source).convert('RGBA') if source else None
    if src is None:
        raise OverframeError('没有可用的源图')

    # ① FoilMask 底：整画布 A=4，再把源图 cover 铺进插图窗
    cv = Image.new('RGBA', (W, H), (0, 0, 0, FOIL_MASK_ALPHA))
    sw, sh, _cover = _fit_cover_bounds(src.width, src.height, aw, ah,
                                       OVERFLOW_SCALE if subject else 1.0)
    bgx = ax + (aw - sw) // 2
    bgy = ay + (ah - sh) // 2 + (shift if subject else 0)
    art_fill = of._fit_cover(src, aw, ah, rs)
    cv.alpha_composite(art_fill, (ax, ay))
    _snap('02_FoilMask底', cv)

    # ② 类型条：同一张源图续上（避免窗下露一条底色）
    if typeline:
        tl, tt, tr, tb = typeline
        if tb > tt and tr > tl:
            # 源图 cover 后的左上角是 (bgx,bgy)、尺寸 (sw,sh)。
            # 画布上 (tl,tt)-(tr,tb) 这块，对应源图里偏移后的同位置区域。
            ox = max(0, tl - bgx)
            oy = max(0, tt - bgy)
            ex = min(sw, tr - bgx)
            ey = min(sh, tb - bgy)
            if ex > ox and ey > oy:
                cut = src.crop((int(ox * src.width / sw), int(oy * src.height / sh),
                                int(ex * src.width / sw), int(ey * src.height / sh)))
                if cut.width > 0 and cut.height > 0:
                    cv.alpha_composite(cut.resize((tr - tl, tb - tt), rs), (tl, tt))
    _snap('03_类型条', cv)

    # ③ 效果框软底：先清 A=0，再铺源图（半透明的画才不会压成脏米色）
    ll, lt, lr, lb = lore
    if lb > lt:
        cv.paste((0, 0, 0, 0), (ll, lt, lr, lb))
        fill = of._fit_cover(src, lr - ll, lb - lt, rs)
        cv.alpha_composite(fill, (ll, lt))
    _snap('04_效果框软底', cv)

    # ④ 主体溢出层：cover×1.38 盖上，记 occupied
    occupied = bytearray(W * H)
    if subject:
        sub = of.subject_image(subject)
        tw, th, _c = _fit_cover_bounds(sub.width, sub.height, aw, ah, OVERFLOW_SCALE)
        _s = ClampSubjectScale(scale or 1.0)
        tw = max(1, int(round(sub.width * _c * OVERFLOW_SCALE * _s)))
        th = max(1, int(round(sub.height * _c * OVERFLOW_SCALE * _s)))
        sx = ax + (aw - tw) // 2 + int(dx or 0)
        sy = ay + (ah - th) // 2 + int(dy or 0) + shift
        placed = sub.resize((tw, th), rs)
        sp = placed.load()
        cp = cv.load()
        for yy in range(th):
            dy_ = sy + yy
            if dy_ < 0 or dy_ >= H:
                continue
            for xx in range(tw):
                dx_ = sx + xx
                if dx_ < 0 or dx_ >= W:
                    continue
                r, g, b, a = sp[xx, yy]
                if a <= VISIBLE_ALPHA:
                    continue
                # 效果框米色区：主体不进去（保持面板干净）
                if dy_ >= lore_cut and _contains(lore, dx_, dy_) and dy_ < lb:
                    continue
                # 效果框下方的深色边距：允许主体穿出（更自然的跨框）
                if not allow_chrome_punch and _contains(lore, dx_, dy_):
                    continue
                cp[dx_, dy_] = (r, g, b, FOIL_MASK_ALPHA)
                occupied[dy_ * W + dx_] = 1
        _snap('05_主体溢出', cv)
        if _dump is not None:
            occ_img = Image.new('L', (W, H), 0)
            occ_img.putdata([255 if v else 0 for v in occupied])
            occ_img.save(_dump / '99_occupied.png')

    # ⑤ 卡框：只在 occupied 为假、且不在三个矩形里的地方画
    try:
        frm = of.game_frame_image(paths, fid).convert('RGBA')
    except (OverframeError, OSError):
        frm = None
    if frm is not None:
        if frm.size != (W, H):
            frm = frm.resize((W, H), rs)
        fp = frm.load()
        cp = cv.load()
        for yy in range(H):
            for xx in range(W):
                if _contains(art, xx, yy):
                    continue
                if typeline and _contains(typeline, xx, yy):
                    continue
                if _contains(lore, xx, yy):
                    continue
                if occupied[yy * W + xx]:
                    continue
                fr, fg, fb, fa = fp[xx, yy]
                if fa <= VISIBLE_ALPHA:
                    continue
                cp[xx, yy] = (fr, fg, fb, fa)
    _snap('06_卡框避让', cv)

    # ⑥ 效果框面板：米色盖在框上，occupied 处跳过
    if lb > lt and frm is not None:
        fp = frm.load()
        cp = cv.load()
        for yy in range(lt, lb):
            for xx in range(ll, lr):
                if occupied[yy * W + xx]:
                    continue
                fr, fg, fb, fa = fp[xx, yy]
                if fa <= VISIBLE_ALPHA:
                    continue
                cp[xx, yy] = (fr, fg, fb, fa)

    return cv


def has_overframable_overflow(subject, layout=None, scale=1.0, dx=0, dy=0):
    """主体四边是否至少有一边探出插图窗（Floowan 的 HasOverframableOverflow）。

    四边都没探出 => 出来只是普通换图，自动模式应当拒绝。"""
    lay = int(layout) if layout is not None else LAYOUT_NORMAL
    ax, ay, ar, ab = _art_window_rect(lay)
    aw, ah = ar - ax, ab - ay
    sub = of.subject_image(subject)
    _tw, _th, c = _fit_cover_bounds(sub.width, sub.height, aw, ah, OVERFLOW_SCALE)
    s = float(scale or 1.0)
    w = max(1, int(round(sub.width * c * OVERFLOW_SCALE * s)))
    h = max(1, int(round(sub.height * c * OVERFLOW_SCALE * s)))
    x = ax + (aw - w) // 2 + int(dx or 0)
    y = ay + (ah - h) // 2 + int(dy or 0) + of._pendulum_shift(lay)
    return (x < ax) or (x + w > ar) or (y < ay) or (y + h > ab), (x, y, w, h)


