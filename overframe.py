# -*- coding: utf-8 -*-
"""超框（over-frame）—— 按 Master-Duel-Studio / Floowan 的做法重写。

参考实现：
    https://github.com/Silvicola/Master-Duel-Studio
        core/mdstudio/ops/overframe.py  <- 合成顺序与 alpha 语义照这个
        tests/test_overframe_alpha.py   <- 验收标准照这个
    https://github.com/AmidoriA/master-duel-modding
        OverFrameAutoArtComposer.cs     <- occupied / 卡框避让那套

**核心认知（前三版都错在这）**：
    超框贴图不是「卡框 + 洞」，而是「整帧 + 把主体区压成 alpha=4」。
    闪卡与镜碎着色器读 alpha 判断「这里不画框、不铺箔」，
    所以主体跨出框线那一片必须写成 4 —— 写 0 游戏认为没图，
    写 255 游戏认为有实心框，两种都会让主体被裁掉。

合成顺序（照 MDS 的 compose()）：
    ① 卡图背景 Cover 填进插图窗
    ② 整帧压顶（插图窗是透明的，画透出来）
    ③ 外沿特效（虹彩/幻彩/官方）
    ④ 连接怪兽未点亮箭头（压在主体之下）
    ⑤ 主体放大 ×1.38 跨出框线
    ⑥ 点亮的箭头压在主体之上
    ⑦ 效果框面板单独压顶（不透明度可调）
    ⑧ 写入版：整画布压成官方遮罩 —— 画面/主体 alpha=4，卡框与文字面板保留不透明

几何常量沿用本项目实测值（与参考实现互相印证过）。
"""
import struct
import time
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

import core

CARD_W = 704
CARD_H = 1024
RASTER_W = 512

# 插图窗（Floowan / MDS 两边都是这组数，本项目实测一致）
ART_WINDOW = (89, 191, 527, 528)
PENDULUM_ART_WINDOW = (50, 186, 604, 451)
# 效果框外接矩形
LORE_RECT = (41, 755, 623, 217)
PENDULUM_LORE_RECT = (41, 637, 623, 334)
# 效果栏上沿：主体最多冲到这里
LORE_TOP = 759
PENDULUM_LORE_TOP = 640

# 主体放大倍数（>1 才跨出框线）。GRS 实测：512 方图 cover 进 527x528 时溢出 0，
# 乘 1.38 才有 101px —— 这是「方图做不出超框」的根因。
OVERFLOW_SCALE = 1.38

# 写入版把主体区压成这个 alpha。
# 闪卡/镜碎靠它认「这里不画框、不铺箔」（Nexus articles/103 实测结论）。
SUBJECT_MASK_ALPHA = 4
# 主体像素的判定阈值（alpha 大于它才算主体）
SUBJECT_ALPHA = 12

# 边框效果：互斥单选，名字会进 edits.json，别随便改
EFFECT_PRISMATIC = 'prismatic'
EFFECT_IRIDESCENT = 'iridescent'
EFFECT_GLORY = 'glory'
EFFECT_OFFICIAL = 'official'
EFFECT_KEEP = 'keep'
EFFECTS = (EFFECT_PRISMATIC, EFFECT_IRIDESCENT, EFFECT_GLORY,
           EFFECT_OFFICIAL, EFFECT_KEEP)
EFFECT_LABELS = {
    EFFECT_PRISMATIC: '棱彩（按卡型配色）',
    EFFECT_IRIDESCENT: '虹彩（整圈艳彩虹）',
    EFFECT_GLORY: '幻彩（柔和淡彩环带）',
    EFFECT_OFFICIAL: '官方（软珍珠膜）',
    EFFECT_KEEP: '不改边框',
}

# 连接怪兽卡框号
LINK_FRAME = 18
# 灵摆组
PENDULUM = {13, 14, 15, 16, 17, 19}



class OverframeError(Exception):
    pass


# ------------------------------------------------------------------ 几何
def art_box(n: int) -> tuple:
    """插图窗 (x, y, w, h)。"""
    return PENDULUM_ART_WINDOW if int(n) in PENDULUM else ART_WINDOW


def lore_rect(n: int) -> tuple:
    """效果框外接矩形 (x, y, w, h)。"""
    return PENDULUM_LORE_RECT if int(n) in PENDULUM else LORE_RECT


def lore_top(n: int) -> int:
    return PENDULUM_LORE_TOP if int(n) in PENDULUM else LORE_TOP


def lore_bottom(n: int) -> int:
    _x, y, _w, h = lore_rect(n)
    return y + h


# ------------------------------------------------------------------ 卡框
_frame_cache: dict = {}


def _paths(paths=None):
    """拿到一个能读游戏的 Paths。没传就现建。"""
    if paths is not None:
        return paths
    return core.Paths(core.detect_game_root())


def game_frame_image(paths, n: int) -> Image.Image:
    """从游戏 data.unity3d 读原生卡框 card_frameNN（704×1024）。"""
    key = ('frame', int(n))
    if key in _frame_cache:
        return _frame_cache[key].copy()
    import UnityPy
    data = Path(paths.game_root) / 'masterduel_Data' / 'data.unity3d'
    if not data.is_file():
        raise OverframeError('找不到 data.unity3d')
    env = UnityPy.load(str(data))
    want = 'card_frame%02d' % int(n)
    got = None
    for o in env.objects:
        if o.type.name != 'Texture2D':
            continue
        try:
            d = o.read()
        except Exception:
            continue
        if str(getattr(d, 'm_Name', '') or '') != want:
            continue
        try:
            got = d.image.convert('RGBA')
        except Exception:
            continue
        break
    if got is None:
        raise OverframeError(f'游戏数据里没有 {want}')
    if got.size != (CARD_W, CARD_H):
        got = got.resize((CARD_W, CARD_H), Image.LANCZOS)
    # 卡框素材的抗锯齿边缘会留下零星的 alpha 1~11 像素（实测原图里有 3 个 A=4）。
    # 按 SUBJECT_ALPHA 的可见阈值，这些本该算「不可见」，但留着会让
    # 「预览版不能出现 alpha=4」这条规则误报（参考实现的 test_overframe_alpha 就卡这个）。
    # 所以在载入时统一归零，卡框的洞就是干净的 0。
    a = got.getchannel('A').point(lambda v: 0 if v < SUBJECT_ALPHA else v)
    got.putalpha(a)
    _frame_cache[key] = got
    return got.copy()


def frame_name(n: int) -> str:
    return FRAME_NAMES.get(int(n), f'卡框 {int(n):02d}')


FRAME_NAMES = {
    0: '通常怪兽', 1: '效果怪兽', 2: '仪式怪兽', 3: '融合怪兽',
    7: '魔法卡', 8: '陷阱卡', 9: '衍生物', 10: '同调怪兽', 12: '超量怪兽',
    13: '灵摆通常', 14: '灵摆效果', 15: '灵摆超量', 16: '灵摆同调',
    17: '灵摆融合', 18: '连接怪兽', 19: '灵摆仪式',
}


def frame_for_type(t: int) -> int:
    """按 ygopro 卡种位选卡框号。"""
    t = int(t or 0)
    if t & 0x2:
        return 7
    if t & 0x4:
        return 8
    if t & 0x1000000:            # 灵摆组
        if t & 0x800000:
            return 15
        if t & 0x1000:
            return 16
        if t & 0x40:
            return 17
        if t & 0x80:
            return 19
        if t & 0x20:
            return 14
        return 13
    if t & 0x4000000:
        return 18
    if t & 0x800000:
        return 12
    if t & 0x1000:
        return 10
    if t & 0x40:
        return 3
    if t & 0x80:
        return 2
    if t & 0x20:
        return 1
    if t & 0x10:
        return 0
    return 1



# ------------------------------------------------------------------ 图像工具
def _fit_cover(img: Image.Image, w: int, h: int,
               resample=Image.LANCZOS) -> Image.Image:
    """等比放大到盖满 w×h 后居中裁切。"""
    r = max(w / img.width, h / img.height)
    img = img.resize((max(1, round(img.width * r)),
                      max(1, round(img.height * r))), resample)
    x = (img.width - w) // 2
    y = (img.height - h) // 2
    return img.crop((x, y, x + w, y + h))


def fit_art_window(img: Image.Image, w: int, h: int) -> Image.Image:
    """把卡图铺进插图窗。

    灵摆卡的原画是 512×1024 的**全身立绘**（比例正常，不是压扁存的）。卡面插图窗
    只有 604×451，官方卡图的实际取景是这幅立绘的**上半部分约 57%**
    （512×580 那一段：头顶到腰胯），再压进 604×451 的窗口。

    所以竖长的 1:2 原画要按这个取景裁一段再缩放；方形/横向原画（普通卡、
    用户自选背景图）仍然按盖满裁切。
    """
    if img.height >= img.width * 1.9:
        band = max(1, min(img.height, round(img.width * 1.133)))
        return img.crop((0, 0, img.width, band)).resize((max(1, w), max(1, h)),
                                                        Image.LANCZOS)
    return _fit_cover(img, w, h)


def _open(path) -> Image.Image:
    p = Path(path)
    if not p.is_file():
        raise OverframeError(f'找不到图片：{path}')
    im = Image.open(p)
    im.load()
    return im.convert('RGBA')


def _dim(layer: Image.Image, alpha: float) -> Image.Image:
    """整层乘一个不透明度（效果框用）。"""
    a = max(0.0, min(1.0, float(alpha)))
    if a >= 0.999:
        return layer
    out = layer.copy()
    out.putalpha(layer.getchannel('A').point(lambda v: int(v * a)))
    return out


def _has_alpha(img: Image.Image) -> bool:
    return img.getchannel('A').getextrema()[0] < 250


# ------------------------------------------------------------------ 素材预处理
def subject_coverage(path) -> float:
    """去底后不透明像素占比。占比过高说明背景没抠掉（自动抠图失败）。"""
    im = subject_image(path)
    a = im.getchannel('A')
    total = max(1, im.width * im.height)
    solid = sum(a.histogram()[SUBJECT_ALPHA:])
    return solid / total


def subject_image(path) -> Image.Image:
    """主体图：去底 → 剥实心边 → 清贴边暗线 → 按 alpha 裁到内容区。

    同一文件按 路径+大小+时间 缓存，拖滑块时不重复抠图。"""
    p = Path(path)
    try:
        st = p.stat()
        key = (str(p.resolve()), st.st_size, int(st.st_mtime))
    except OSError:
        key = (str(p), 0, 0)
    if key not in _subject_cache:
        img = _strip_bg(_open(p))
        img = _trim_opaque_edges(img)
        img = _clear_edge_lines(img)
        box = _content_bbox(img)
        if box:
            img = img.crop(box)
        _subject_cache[key] = img
    return _subject_cache[key]


_subject_cache: dict = {}


def _strip_bg(img: Image.Image) -> Image.Image:
    """把与四边同色的连通区域变透明。"""
    if _has_alpha(img):
        return img
    ref = _edge_color(img)
    if ref is None:
        return img
    w, h = img.size
    px = img.load()
    tol = 36

    def near(c):
        return sum(abs(c[i] - ref[i]) for i in range(3)) <= tol * 3

    seen = bytearray(w * h)
    stack = []
    for x in range(w):
        for y in (0, h - 1):
            if not seen[y * w + x] and near(px[x, y]):
                seen[y * w + x] = 1
                stack.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            if not seen[y * w + x] and near(px[x, y]):
                seen[y * w + x] = 1
                stack.append((x, y))
    mask = Image.new('L', (w, h), 0)
    mp = mask.load()
    while stack:
        x, y = stack.pop()
        mp[x, y] = 255
        for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if 0 <= nx < w and 0 <= ny < h:
                i = ny * w + nx
                if not seen[i] and near(px[nx, ny]):
                    seen[i] = 1
                    stack.append((nx, ny))
    mask = mask.filter(ImageFilter.GaussianBlur(1.0))
    a = img.getchannel('A')
    a = Image.composite(Image.new('L', (w, h), 0), a, mask)
    out = img.copy()
    out.putalpha(a)
    return out


def _edge_color(img: Image.Image):
    """取四边中位色；四边差别太大就认为不是纯色底。"""
    w, h = img.size
    px = img.load()
    pts = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1),
           (w // 2, 0), (w // 2, h - 1), (0, h // 2), (w - 1, h // 2)]
    cols = [px[x, y][:3] for x, y in pts]
    med = tuple(sorted(c[i] for c in cols)[len(cols) // 2] for i in range(3))
    if max(sum(abs(c[i] - med[i]) for i in range(3)) for c in cols) > 36:
        return None
    return med



def _trim_opaque_edges(img: Image.Image, max_px: int = 8) -> Image.Image:
    """剥掉四周「整列/整行全不透明」的边框线（>=250 才算实心）。"""
    a = img.getchannel('A')
    w, h = img.size
    px = a.load()

    def col_solid(x):
        return all(px[x, y] >= 250 for y in range(h))

    def row_solid(y):
        return all(px[x, y] >= 250 for x in range(w))

    left = 0
    while left < min(max_px, w) and col_solid(left):
        left += 1
    right = 0
    while right < min(max_px, w - left) and col_solid(w - 1 - right):
        right += 1
    top = 0
    while top < min(max_px, h) and row_solid(top):
        top += 1
    bottom = 0
    while bottom < min(max_px, h - top) and row_solid(h - 1 - bottom):
        bottom += 1
    if not (left or right or top or bottom):
        return img
    return img.crop((left, top, w - right, h - bottom))


def _clear_edge_lines(img: Image.Image, band: int = 12,
                      dark: int = 110, ratio: float = 0.45) -> Image.Image:
    """清掉贴边窄带里「暗且不透明占比过高」的整列/整行。

    素材常见 1~2px 半透明深色描边线，不清会变成一条贯穿卡面的竖线。
    判据用「连续列扫描」：命中就清，允许中间缺 1 列，连续 2 列不命中才停，
    避免在过渡列上提前收手留下残边。"""
    w, h = img.size
    if w < band * 3 or h < band * 3:
        return img
    a = img.getchannel('A')
    rgb = img.convert('RGB')
    ap, lp = a.load(), rgb.load()

    def is_line_px(x, y):
        r, g, b = lp[x, y]
        lum = (r * 299 + g * 587 + b * 114) // 1000
        return ap[x, y] > 0 and lum < dark

    def clear_col(x):
        n = sum(1 for y in range(h) if is_line_px(x, y))
        if n / h > ratio:
            for y in range(h):
                ap[x, y] = 0
            return True
        return False

    def clear_row(y):
        n = sum(1 for x in range(w) if is_line_px(x, y))
        if n / w > ratio:
            for x in range(w):
                ap[x, y] = 0
            return True
        return False

    def sweep(rng, fn):
        miss = 0
        for i in rng:
            if fn(i):
                miss = 0
            else:
                miss += 1
                if miss >= 2:
                    break

    sweep(range(band), clear_col)
    sweep((w - 1 - i for i in range(band)), clear_col)
    sweep(range(band), clear_row)
    sweep((h - 1 - i for i in range(band)), clear_row)
    out = img.copy()
    out.putalpha(a)
    return out


def _content_bbox(img: Image.Image, thr: int = 32):
    """按 alpha 阈值取内容区（getbbox 会被 1 个杂点拉成整张画布）。"""
    a = img.getchannel('A')
    mask = a.point(lambda v: 255 if v >= thr else 0)
    return mask.getbbox()



def _cut_art_window(frm, nn):
    """把卡框的插图窗挖成透明。

    实测游戏卡框：0/1/7/10/12 的窗本来就是透明，但 2/3/8/18（仪式、融合、
    陷阱、连接）的窗被填成了不透明深色，直接压顶会把卡图整块盖黑。
    """
    ax, ay, aw, ah = art_box(nn)
    box = (max(0, ax), max(0, ay),
           min(frm.width, ax + aw), min(frm.height, ay + ah))
    if box[2] <= box[0] or box[3] <= box[1]:
        return frm
    alpha = frm.getchannel('A').copy()
    ImageDraw.Draw(alpha).rectangle(box, fill=0)
    out = frm.copy()
    out.putalpha(alpha)
    return out


# ------------------------------------------------------------------ 合成
def _blank_rgb(color) -> tuple:
    """纯色打底的 RGB。空值/非法值都按白色。"""
    from PIL import ImageColor
    try:
        return ImageColor.getrgb(str(color or '#FFFFFF'))[:3]
    except (ValueError, TypeError):
        return (255, 255, 255)


def compose(paths, card_id: int, art=None, subject=None,
            scale: float = 1.0, dx: int = 0, dy: int = 0,
            lore_alpha: float = 1.0, effect: str = EFFECT_OFFICIAL,
            frame: int = None, mask_alpha: int = 0, blank_color=None,
            direct: bool = False, out=None) -> Image.Image:
    """合成一张超框卡图，返回 RGBA。

    照 MDS 的 compose()：
      ① 卡图背景 Cover 填进插图窗（没给背景图时铺纯色，默认白）
      ② 整帧压顶（插图窗透明，画透出来）
      ③ 外沿特效
      ④ 连接箭头（未点亮，压在主体之下）
      ⑤ 主体 ×1.38 跨出框线
      ⑥ 点亮的箭头压在主体之上
      ⑦ 效果框面板单独压顶（透明度可调）
      ⑧ 写入版把画面与主体压成 alpha=4，只留卡框一圈为不透明（官方遮罩结构）

    mask_alpha  0 = 预览（画面原样，主体不透明）；
                传 SUBJECT_MASK_ALPHA(4) = 写入版。
                **闪卡/镜碎靠这个 4 判断哪里不铺箔、不生成倒角高光**，
                写 0 游戏认为没图、写 255 认为有实心框，两种都会让主体被裁掉，
                而画面与卡框之间的 alpha 跃变就是镜碎白边的来源。
    """
    paths = _paths(paths)
    nn = int(frame) if frame is not None else 1
    ax, ay, aw, ah = art_box(nn)
    lx, ly, lw, lh = lore_rect(nn)
    effect = effect if effect in EFFECTS else EFFECT_OFFICIAL

    cv = Image.new('RGBA', (CARD_W, CARD_H), (0, 0, 0, 0))
    try:
        frm = game_frame_image(paths, nn)
    except (OverframeError, OSError):
        frm = None

    # ① fill art window.
    #    ART_AUTO = 用游戏原图；BLANK_ART = 纯色打底（没给背景图时默认走这条）；
    #    没传 art 但有主体时仍回退到游戏原图。
    blank = None
    if art == BLANK_ART:
        art = None
        blank = _blank_rgb(blank_color)
    elif art == ART_AUTO or (art is None and subject is not None):
        # 默认就用这张卡的游戏原画铺窗，不留白板
        art = None
        try:
            art = _base_art_image(paths, card_id, nn)
        except (OverframeError, OSError):
            art = None
    if art is not None:
        _art = art if isinstance(art, Image.Image) else _open(art)
        # 整卡直出：给的图本身就是排好版的超框图，按整卡 704×1024 铺满，
        # 不再塞进插图窗、也不叠加卡框（它自己就带着）。
        if direct:
            return _fit_cover(_art.convert('RGBA'), CARD_W, CARD_H)
        cv.alpha_composite(fit_art_window(_art.convert('RGBA'), aw, ah), (ax, ay))
    elif blank is not None:
        cv.paste(blank + (255,), (ax, ay, ax + aw, ay + ah))

    # ② 整帧压顶（先把窗挖透，仪式/融合/陷阱/连接卡框的窗是实心深色）
    if frm is not None:
        frm = _cut_art_window(frm, nn)
        cv.alpha_composite(frm)

    # ③ 外沿特效
    ov = border_overlay(effect)
    if ov is not None:
        cv.alpha_composite(ov)

    # ④ 连接怪兽未点亮箭头（压在主体之下）
    lit = None
    if nn == LINK_FRAME and frm is not None:
        try:
            markers = markers_of_card(paths, card_id)
        except Exception:
            markers = 0
        if markers:
            try:
                lit, dim = link_arrow_split(frm, markers)
                if dim is not None:
                    cv.alpha_composite(dim)
            except (OverframeError, OSError):
                pass

    # ⑤ 主体压上，放大跨出框线
    layer = None
    if subject is not None:
        sub = subject if isinstance(subject, Image.Image) else subject_image(subject)
        cover = max(aw / sub.width, ah / sub.height)
        r = cover * OVERFLOW_SCALE * float(scale or 1.0)
        size = (max(1, round(sub.width * r)), max(1, round(sub.height * r)))
        sub_scaled = sub.resize(size, Image.LANCZOS)
        x = ax + (aw - size[0]) // 2 + int(dx or 0)
        y = ay + (ah - size[1]) // 2 + int(dy or 0)
        # 主体缩放后，抗锯齿边缘会留下零星的 alpha 1~11 像素。
        # 按 SUBJECT_ALPHA 的可见阈值归零，否则「预览版不能出现 alpha=4」会误报。
        sa = sub_scaled.getchannel('A').point(
            lambda v: 0 if v < SUBJECT_ALPHA else v)
        sub_scaled.putalpha(sa)
        layer = Image.new('RGBA', (CARD_W, CARD_H), (0, 0, 0, 0))
        layer.alpha_composite(sub_scaled, (x, y))
        cv.alpha_composite(layer)

    # ⑥ 点亮箭头压在主体之上
    if lit is not None:
        cv.alpha_composite(lit)

    # ⑦ 效果框面板单独压顶（透明度可调）
    if frm is not None:
        panel = frm.crop((lx, ly, lx + lw, ly + lh))
        cv.alpha_composite(_dim(panel, lore_alpha), (lx, ly))

    # ⑧ 写入版：整画布压成官方遮罩
    #    实测官方超框贴图：插图窗、画面、主体一律 A=3~4（近透明 → 不铺箔、不生成倒角高光），
    #    只有卡框、名称栏、效果框面板保留卡框自带 alpha（镜碎箔光只在这一圈出现）。
    #    「画面→卡框」之间没有不透明跃变，镜碎才不会沿轮廓长出白边。
    if mask_alpha:
        base_alpha = int(mask_alpha)
        if frm is not None:
            alpha = ImageChops.lighter(
                Image.new('L', (CARD_W, CARD_H), base_alpha),
                frm.getchannel('A'))
        else:
            # 读不到卡框就只能退回整卡不透明，否则整张图会消失
            alpha = Image.new('L', (CARD_W, CARD_H), 255)
        if layer is not None:
            # 主体压在卡框上时也要让出来（否则那圈会被当成实心框）
            body = layer.getchannel('A').point(
                lambda v: 255 if v > SUBJECT_ALPHA else 0)
            alpha = Image.composite(
                Image.new('L', (CARD_W, CARD_H), base_alpha), alpha, body)
        cv.putalpha(alpha)

    if out:
        dst = Path(out)
        dst.parent.mkdir(parents=True, exist_ok=True)
        cv.save(dst)
    return cv



def _window_mask(n: int) -> Image.Image:
    """插图窗内 255、窗外 0（用来补洞的 alpha）。"""
    ax, ay, aw, ah = art_box(n)
    m = Image.new('L', (CARD_W, CARD_H), 0)
    ImageDraw.Draw(m).rectangle((ax, ay, ax + aw - 1, ay + ah - 1), fill=255)
    return m


# ------------------------------------------------------------------ 边框特效
def border_overlay(effect: str):
    """外沿特效层（虹彩/幻彩/官方）。没有素材就返回 None。"""
    p = _border_file(effect)
    if p is None or not Path(p).is_file():
        return None
    try:
        im = Image.open(p).convert('RGBA')
    except (OSError, ValueError):
        return None
    if im.size != (CARD_W, CARD_H):
        im = im.resize((CARD_W, CARD_H), Image.LANCZOS)
    return im


def _border_file(effect: str):
    """找边框素材。tools/border 下按效果名匹配。"""
    d = core.RESOURCE_DIR / 'tools' / 'border'
    names = {
        EFFECT_IRIDESCENT: 'border_rainbow.png',
        EFFECT_GLORY: 'border_glory.png',
        EFFECT_OFFICIAL: 'border_official.png',
    }
    n = names.get(effect)
    if not n:
        return None
    p = d / n
    return p if p.is_file() else None


def border_options() -> list:
    """界面下拉用：[(显示名, key)]"""
    out = []
    for k in EFFECTS:
        out.append((EFFECT_LABELS.get(k, k), k))
    return out


# ------------------------------------------------------------------ 连接箭头
def _card_prop_dec(paths) -> bytes:
    """读 CARD_Prop 明文（连接方向掩码在这里）。"""
    try:
        import UnityPy
        data = Path(paths.game_root) / 'masterduel_Data' / 'data.unity3d'
        env = UnityPy.load(str(data))
        for o in env.objects:
            if o.type.name != 'TextAsset':
                continue
            d = o.read()
            if str(getattr(d, 'm_Name', '')) != 'CARD_Prop':
                continue
            raw = d.m_Script
            if isinstance(raw, str):
                raw = raw.encode('utf-8', 'surrogateescape')
            return bytes(raw)
    except Exception:
        pass
    return b''


def markers_of_card(paths, card_id: int) -> int:
    """连接怪兽的箭头方向掩码（bit0..7）。读不到返回 0。"""
    raw = _card_prop_dec(paths)
    if not raw:
        return 0
    try:
        cid = int(card_id)
    except (TypeError, ValueError):
        return 0
    for i in range(0, len(raw) - 15, 16):
        try:
            c = struct.unpack_from('<I', raw, i)[0]
        except struct.error:
            continue
        if c != cid:
            continue
        return raw[i + 12]
    return 0


LINK_ARROWS = (
    (42, 142, 120, 125), (282, 132, 140, 72), (537, 141, 125, 125),
    (30, 382, 72, 145), (598, 382, 74, 145),
    (26, 642, 135, 132), (282, 700, 140, 74), (536, 642, 135, 132),
)


def link_arrow_split(frm: Image.Image, markers: int):
    """把连接箭头拆成 (点亮层, 压暗层)。markers 为 1 的方向点亮。"""
    lit = Image.new('RGBA', (CARD_W, CARD_H), (0, 0, 0, 0))
    dim = Image.new('RGBA', (CARD_W, CARD_H), (0, 0, 0, 0))
    for i, (x, y, w, h) in enumerate(LINK_ARROWS):
        if i >= 8:
            break
        part = frm.crop((x, y, x + w, y + h))
        if markers & (1 << i):
            lit.alpha_composite(part, (x, y))
        else:
            dark = part.copy()
            dark.putalpha(part.getchannel('A').point(lambda v: int(v * 0.35)))
            dim.alpha_composite(dark, (x, y))
    return (lit if lit.getchannel('A').getextrema()[1] else None), \
           (dim if dim.getchannel('A').getextrema()[1] else None)



# ------------------------------------------------------------------ 卡图读取
def read_card_art(paths, root: str, rel: str, path_id=None,
                  overframe: bool = False, keep_alpha: bool = False):
    """从 bundle 读卡图。overframe=True 时把 512×1024 摊回 704×1024 并置不透明。"""
    import UnityPy
    base = paths.data_dir if root == core.ROOT_LOCAL else paths.stream_dir
    bundle = base / rel
    if not bundle.exists():
        return None
    env = UnityPy.load(str(bundle))
    img = None
    for o in env.objects:
        if o.type.name != 'Texture2D':
            continue
        if path_id is not None and int(o.path_id) != int(path_id):
            continue
        try:
            d = o.read()
            img = d.image.convert('RGBA')
        except Exception:
            continue
        break
    if img is None:
        return None
    if overframe:
        img = img.convert('RGBA')
        if not keep_alpha:
            img.putalpha(255)
        if img.size != (CARD_W, CARD_H):
            img = img.resize((CARD_W, CARD_H), Image.LANCZOS)
    return img


def base_art(paths, card_id: int, frame: int = 1):
    """这张卡在游戏里的原画，**返回落盘后的 PNG 路径**。

    界面（overframe_ui._use_game_art）需要的是一个路径字符串：它把结果塞进
    art_var、再当文件传给合成。直接返回 Image 会被 str() 成 '<PIL.Image...>'，
    变成非法路径 —— 「用游戏原图」失效就是这个原因。
    """
    img = _base_art_image(paths, card_id, frame)
    d = core.TOOL_DIR / 'overframe' / '_base'
    d.mkdir(parents=True, exist_ok=True)
    # 超框卡和普通卡分开缓存：卡从普通变成超框后，旧缓存不能继续用
    tag = 'over' if is_registered(paths, int(card_id)) else 'plain'
    out = d / f'{int(card_id)}_{int(frame)}_{tag}.png'
    try:
        if (not out.is_file()) or out.stat().st_mtime < time.time() - 3600:
            img.save(out)
    except OSError:
        img.save(out)
    return out


def _read_bundle_image(path) -> Image.Image | None:
    """从指定 bundle 文件读第一张贴图（用于读原版备份）。"""
    import UnityPy
    try:
        env = UnityPy.load(str(path))
    except Exception:
        return None
    for o in env.objects:
        if o.type.name != 'Texture2D':
            continue
        try:
            return o.read().image.convert('RGBA')
        except Exception:
            continue
    return None


def _base_art_image(paths, card_id: int, frame: int = 1) -> Image.Image:
    """原画本体（内部用，返回 Image）。"""
    import cards as _cards
    conn = _cards.init_db()
    rows = _cards.get_card_rows(conn, str(int(card_id)))
    if not rows:
        raise OverframeError(f'索引里没有卡 {card_id}')
    r = rows[0]
    img = None
    # 这张卡已经是超框：游戏里那张贴图就是超框图，不能拿它当"原画"再铺窗，
    # 否则重做时会把上一版的画面（比如纯白底）套娃铺回去。优先读原版备份。
    # 索引的 over 规则认不出我们写入的 512×1024 .bmp，用登记表兜底。
    if r.get('over') or is_registered(paths, int(card_id)):
        try:
            bak = core._effective_backup(paths, f"{r['root']}/{r['rel']}")
        except Exception:
            bak = None
        if bak is not None and Path(bak).exists():
            img = _read_bundle_image(bak)
    if img is None:
        img = read_card_art(paths, r['root'], r['rel'], r['path_id'],
                            overframe=bool(r.get('over')))
    if img is None:
        raise OverframeError(f'读不到卡 {card_id} 的贴图')
    return img


# ------------------------------------------------------------------ 写入
def _replace_illust(data: bytes, img: Image.Image) -> bytes:
    """把 bundle 里全部卡图贴图换成 img（704×1024）。"""
    import UnityPy
    from UnityPy.enums import TextureFormat
    env = UnityPy.load(data)
    hit = 0
    for o in env.objects:
        if o.type.name != 'Texture2D':
            continue
        d = o.read()
        try:
            d.set_image(img, target_format=TextureFormat.BC7, mipmap_count=1)
        except Exception:
            d.set_image(img, target_format=TextureFormat.RGBA32, mipmap_count=1)
        try:
            ts = d.m_TextureSettings
            for attr, val in (('m_FilterMode', 1), ('m_Aniso', 2),
                              ('m_MipBias', 0.0), ('m_WrapMode', 1),
                              ('m_WrapU', 1), ('m_WrapV', 1), ('m_WrapW', 1)):
                if hasattr(ts, attr):
                    setattr(ts, attr, val)
        except AttributeError:
            pass
        d.save()
        hit += 1
    if not hit:
        raise OverframeError('bundle 里没有贴图')
    out = env.file.save(packer='lz4')
    return out.encode('latin-1') if isinstance(out, str) else out


def _illust_rels(paths, card_id: int):
    """这张卡全部卡图 bundle 的 (root, rel)。"""
    import cards as _cards
    conn = _cards.init_db()
    out = []
    for r in _cards.get_card_rows(conn, str(int(card_id))):
        out.append((r['root'], r['rel']))
    return out



def _base_dir(paths, root: str) -> Path:
    return paths.data_dir if root == core.ROOT_LOCAL else paths.stream_dir


# ------------------------------------------------------------------ 网关（of_card_asset）
GATE_NAME = 'of_card_asset'
GATE_KNOWN_IDS = ('99f84cce',)
GATE_SCAN_LIMIT = 400


def gate_bundle_path(paths) -> Path:
    """定位 of_card_asset 所在 bundle。id 会随游戏更新变，所以要动态扫。"""
    for gid in GATE_KNOWN_IDS:
        cand = paths.data_dir / gid[:2] / gid
        if cand.is_file():
            return cand
    import UnityPy
    cands = []
    for f in paths.data_dir.rglob('*'):
        if not f.is_file():
            continue
        try:
            if f.stat().st_size <= 40960:
                cands.append(f)
        except OSError:
            continue
        if len(cands) >= GATE_SCAN_LIMIT:
            break
    for f in cands:
        try:
            if _bundle_has_gate(f):
                return f
        except Exception:
            continue
    raise OverframeError('找不到 of_card_asset 所在 bundle')


def _bundle_has_gate(path: Path) -> bool:
    import UnityPy
    env = UnityPy.load(str(path))
    for o in env.objects:
        if o.type.name != 'TextAsset':
            continue
        try:
            if str(getattr(o.read(), 'm_Name', '')) == GATE_NAME:
                return True
        except Exception:
            continue
    return False


def _gate_object(env):
    for o in env.objects:
        if o.type.name != 'TextAsset':
            continue
        try:
            d = o.read()
        except Exception:
            continue
        if str(getattr(d, 'm_Name', '')) == GATE_NAME:
            return d
    return None


def _script_bytes(d) -> bytes:
    raw = d.m_Script
    if isinstance(raw, str):
        raw = raw.encode('utf-8', 'surrogateescape')
    return bytes(raw)


def _parse_script(raw: bytes) -> list:
    out = []
    for i in range(0, len(raw) - 3, 4):
        t = struct.unpack_from('<H', raw, i)[0]
        b = struct.unpack_from('<H', raw, i + 2)[0]
        out.append((t, b))
    return out


def gate_records(paths) -> list:
    """读 of_card_asset：[(触发卡号, 底图卡号)]"""
    import UnityPy
    gp = gate_bundle_path(paths)
    env = UnityPy.load(str(gp))
    obj = _gate_object(env)
    if obj is None:
        raise OverframeError('bundle 里没有 of_card_asset')
    return _parse_script(_script_bytes(obj))


def _gate_bytes_with(path: Path, records) -> bytes:
    """把新记录写回 bundle。"""
    import UnityPy
    env = UnityPy.load(str(path))
    obj = _gate_object(env)
    if obj is None:
        raise OverframeError('没有 of_card_asset')
    buf = bytearray()
    for t, b in records:
        buf += struct.pack('<HH', int(t) & 0xFFFF, int(b) & 0xFFFF)
    # UnityPy 1.2x 的 TextAsset.m_Script 是 str，直接塞 bytes 会在 save()
    # 里抛 'bytes' object has no attribute 'encode' —— 这里按读入时的
    # surrogateescape 规则解码，保证字节可原样写回。
    obj.m_Script = bytes(buf).decode('utf-8', 'surrogateescape')
    obj.save()
    out = env.file.save(packer='lz4')
    return out.encode('latin-1') if isinstance(out, str) else out


def _add_entry(records, card_id, base_id=None):
    cid = int(card_id)
    # 官方登记表里单层超框写成 (卡号, 0)，双层写 (卡号, 底图卡号)；
    # 实测 30 条官方记录里 12 条是底图卡 = 0，没有一条写成自身。
    base = int(base_id) if base_id else 0
    out = [(t, b) for t, b in records if t != cid]
    out.append((cid, base))
    out.sort()
    return out


def _drop_entry(records, card_id):
    cid = int(card_id)
    return [(t, b) for t, b in records if t != cid]


def is_registered(paths, card_id: int) -> bool:
    try:
        cid = int(card_id)
        return any(t == cid for t, _b in gate_records(paths))
    except (OverframeError, OSError):
        return False



def card_is_over(paths, card_id: int) -> bool:
    """这张卡**原版**是不是超框美术。

    只看索引 over 标记（官方超框是 .png container 或宽 704 的整卡图）。
    刻意不看 of_card_asset 登记表：普通卡被本工具做成超框之后仍然是普通卡，
    不能因此被当成超框卡——否则重开界面会拿改后的贴图去整卡直出。
    """
    cid = int(card_id)
    try:
        import cards as _cards
        conn = _cards.init_db()
        rows = _cards.get_card_rows(conn, str(cid))
    except Exception:
        return False
    return any(bool(r.get('over')) for r in rows)


def is_made_over(paths, card_id: int) -> bool:
    """这张卡当前是不是被本工具做成了超框（登记表里有记录）。"""
    try:
        return is_registered(paths, int(card_id))
    except (OverframeError, OSError):
        return False


def _register(paths, manifest, card_id, base_card=None):
    """把这张卡登记成超框。base_card 为空 = 单层，写 (卡号, 0)。"""
    gp = gate_bundle_path(paths)
    recs = gate_records(paths)
    cid = int(card_id)
    base = int(base_card) if base_card else 0
    if (cid, base) in [(int(t), int(b)) for t, b in recs]:
        return False
    data = _gate_bytes_with(gp, _add_entry(recs, cid, base))
    rel = f'{core.ROOT_LOCAL}/{gp.parent.name}/{gp.name}'
    core.write_bundle_bytes(paths, manifest, rel, data)
    return True


def unregister(paths, manifest, card_id):
    """把这张卡从登记表去掉。表里本来就没有这张卡时不写文件。"""
    gp = gate_bundle_path(paths)
    old = gate_records(paths)
    recs = _drop_entry(old, card_id)
    if len(recs) == len(old):
        return False
    data = _gate_bytes_with(gp, recs)
    rel = f'{core.ROOT_LOCAL}/{gp.parent.name}/{gp.name}'
    core.write_bundle_bytes(paths, manifest, rel, data)
    return True


def forget(paths, manifest, card_id) -> bool:
    """只清这张卡的超框登记与编辑记录，不动卡图文件（整表还原后调用）。

    返回是否真的从登记表里删掉了条目，界面据此统计「同步取消」的数量。"""
    cid = int(card_id)
    dropped = False
    try:
        if is_registered(paths, cid):
            dropped = bool(unregister(paths, manifest, cid))
    except (OverframeError, OSError):
        pass
    clear_edit(cid)
    return dropped


# ------------------------------------------------------------------ 写入 / 还原
def apply(paths, manifest, card_id: int, image, register: bool = True,
          base_card=None, base_image=None) -> dict:
    """把合成好的超框卡图写进游戏并登记。

    base_card 不为空时按双层写：这张卡只写框外叠图，底图卡写插图。
    base_card 为空时单层写：一张 704×1024 自己搞定。
    """
    cid = int(card_id)
    rels = _illust_rels(paths, cid)
    if not rels:
        raise OverframeError(f'本地没有卡 {cid} 的卡图 bundle，请先在游戏里加载这张卡')
    base = int(base_card) if base_card else 0
    if base == cid:
        base = 0

    # 换了底图卡：先把上一张底图卡的插图还原，避免旧插图留在它身上
    _old = load_edit(cid) or {}
    old_base = int(_old.get('base_card') or 0)
    if old_base and old_base != base:
        for full in (_old.get('base_rels') or []):
            try:
                core.restore_one(paths, manifest, full)
            except (OSError, Exception):
                pass

    img = image.convert('RGBA')
    if img.size != (CARD_W, CARD_H):
        img = img.resize((CARD_W, CARD_H), Image.LANCZOS)
    # 官方超框贴图是 512×1024 横向压缩存放的（解包实测），写入也按这个尺寸，
    # 遮罩才和游戏采样对得上。
    write_img = img.resize((RASTER_W, CARD_H), Image.LANCZOS)

    if register:
        try:
            gate_records(paths)
        except (OverframeError, OSError) as e:
            raise OverframeError(f'超框登记表不可用，已取消写入：{e}')

    written = []
    for root, rel in rels:
        p = _base_dir(paths, root) / rel
        if not p.is_file():
            continue
        full = f'{root}/{rel}'
        data = _replace_illust(p.read_bytes(), write_img)
        core.write_bundle_bytes(paths, manifest, full, data)
        written.append(full)
    if not written:
        raise OverframeError(f'卡 {cid} 的 bundle 文件不存在')

    base_rels = []
    if base and base_image is not None:
        bi = base_image.convert('RGBA')
        if bi.size != (512, 512):
            bi = bi.resize((512, 512), Image.LANCZOS)
        for root, rel in _illust_rels(paths, base):
            p = _base_dir(paths, root) / rel
            full = f'{root}/{rel}'
            if full in written or not p.is_file():
                continue
            data = _replace_illust(p.read_bytes(), bi)
            core.write_bundle_bytes(paths, manifest, full, data)
            base_rels.append(full)

    if register:
        _register(paths, manifest, cid, base or None)

    # 写完立刻刷新这几张 Bundle 的索引：不然浏览页/状态里还是旧的 512×512，
    # 看起来像“没改”
    try:
        import cards as _cards
        # 不强制 over=1：索引 over 只表示「原版就是超框」，
        # 普通卡做成的超框不能被标记成超框卡
        _cards.refresh_bundles(paths, list(written) + list(base_rels))
    except Exception:
        pass
    return {'rel': written[0] if written else '', 'rels': written,
            'base_card': base, 'base_rels': base_rels,
            'ids': [cid]}


def remove(paths, manifest, card_id: int, drop_register: bool = True) -> dict:
    """还原这张卡的原版卡图（含底图卡）、撤销登记、删掉编辑记录。"""
    cid = int(card_id)
    edit = load_edit(cid) or {}
    restored = []

    def _restore(full):
        try:
            core.restore_one(paths, manifest, full)
            restored.append(full)
        except (OSError, Exception):
            pass

    for root, rel in _illust_rels(paths, cid):
        _restore(f'{root}/{rel}')

    # 双层结构下底图卡的插图也是我们写进去的，必须一起还原，
    # 否则这张超框撤掉后底图卡会一直挂着它的插图。
    base = int(edit.get('base_card') or 0)
    if not base:
        try:
            for t, b in gate_records(paths):
                if int(t) == cid:
                    base = int(b) if int(b) != cid else 0
                    break
        except (OverframeError, OSError):
            base = 0
    base_rels = list(edit.get('base_rels') or [])
    # 旧记录没存 base_rels 时才按底图卡号全量兜底
    if base and base != cid and not base_rels:
        base_rels = [f'{root}/{rel}' for root, rel in _illust_rels(paths, base)]
    for full in base_rels:
        _restore(full)

    remaining = [k for k in _load_edits() if int(k) != cid]
    if drop_register:
        try:
            unregister(paths, manifest, cid)
        except (OverframeError, OSError):
            pass
        # 撤销的是最后一张超框：登记表整表拿备份还原，避免逐条删后留下字节差异
        if not remaining:
            gp = gate_bundle_path(paths)
            _restore(f'{core.ROOT_LOCAL}/{gp.parent.name}/{gp.name}')
    clear_edit(cid)
    # 还原后索引要跟着退回 512×512 / over=0，否则浏览页还按超框显示
    try:
        import cards as _cards
        _cards.refresh_bundles(paths, restored)
    except Exception:
        pass
    return {'restored': restored}



# ------------------------------------------------------------------ 预览 / 整卡
def preview(paths, card_id: int, art=None, subject=None, scale: float = 1.0,
            dx: int = 0, dy: int = 0, lore_alpha: float = 1.0,
            effect: str = EFFECT_OFFICIAL, frame: int = None,
            layout: int = None, fast: bool = False, border=None,
            blank_color=None, keep_frame=True, **kw) -> Image.Image:
    # 界面会多传 border / blank_color / keep_frame / fast —— 新实现用不到，
    # 但必须接住，否则会 TypeError。
    """预览（主体保持不透明，不压 alpha）。"""
    nn = int(frame) if frame is not None else (int(layout) if layout else 1)
    if art is None:
        try:
            art = _base_art_image(paths, card_id, nn)
        except (OverframeError, OSError):
            art = None
    return compose(paths, card_id, art=art, subject=subject, scale=scale,
                   dx=dx, dy=dy, lore_alpha=lore_alpha, effect=effect,
                   frame=nn, mask_alpha=0, blank_color=blank_color,
                   direct=bool(kw.get('direct')))


def full_card(paths, card_id: int, art, frame: int = None,
              layout: int = None, fast: bool = False) -> Image.Image:
    """把卡图装进卡框，得到整张卡面 704×1024（不做超框，只做整卡）。"""
    nn = int(frame) if frame is not None else 1
    ax, ay, aw, ah = art_box(int(layout) if layout else nn)
    cv = Image.new('RGBA', (CARD_W, CARD_H), (0, 0, 0, 0))
    if art in (ART_AUTO, BLANK_ART):
        art = None
    if art is None:
        try:
            art = _base_art_image(paths, card_id, nn)
        except (OverframeError, OSError):
            art = None
    if art is not None:
        a = art.convert('RGBA') if isinstance(art, Image.Image) else _open(art)
        cv.alpha_composite(fit_art_window(a, aw, ah), (ax, ay))
    try:
        # 陷阱/仪式/融合/连接的卡框窗内是不透明深色，压顶前必须挖洞，
        # 否则整卡预览里插图窗会变成一块黑
        cv.alpha_composite(_cut_art_window(game_frame_image(paths, nn), nn))
    except (OverframeError, OSError):
        pass
    return cv


def _layout_of_card(paths, card_id: int) -> int:
    """这张卡该用哪种版式：竖向普通卡图 = 普通（1），否则灵摆。"""
    import cards as _cards
    try:
        conn = _cards.init_db()
        try:
            rows = _cards.get_card_rows(conn, str(int(card_id)))
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception:
        return 1
    if any(int(r.get('h') or 0) > int(r.get('w') or 0) and not r.get('over')
           for r in rows):
        return LAYOUT_PENDULUM
    return 1


def saved_preview(paths, card_id: int, over_img=None) -> Image.Image:
    """把已经写进游戏的超框卡还原成游戏里的整卡预览（704×1024）。

    双层 (卡号, 底图卡)：底层画底图卡的普通卡面，再叠超框贴图 —— 超框贴图
    中间是透明遮罩，单独看只有一圈卡框，所以必须补上底层才是完整的卡。
    单层 (卡号, 0)：贴图本身就是整张卡面，直接置不透明。
    """
    cid = int(card_id)
    if over_img is None:
        import cards as _cards
        conn = _cards.init_db()
        try:
            rows = _cards.get_card_rows(conn, str(cid))
        finally:
            try:
                conn.close()
            except Exception:
                pass
        rows = [r for r in rows if r.get('over')] or rows
        if not rows:
            raise OverframeError(f'索引里没有卡 {cid}')
        r = rows[0]
        over_img = read_card_art(paths, r['root'], r['rel'], r['path_id'],
                                 overframe=True, keep_alpha=True)
    if over_img is None:
        raise OverframeError(f'读不到卡 {cid} 的超框贴图')
    over_img = over_img.convert('RGBA')
    if over_img.size != (CARD_W, CARD_H):
        over_img = over_img.resize((CARD_W, CARD_H), Image.LANCZOS)

    base = 0
    try:
        for t, b in gate_records(paths):
            if int(t) == cid:
                base = int(b)
                break
    except (OverframeError, OSError):
        base = 0

    if not base:
        out = over_img.copy()
        out.putalpha(255)
        return out

    nn = _layout_of_card(paths, base)
    try:
        art = _base_art_image(paths, base, nn)
    except (OverframeError, OSError):
        art = None
    card = full_card(paths, base, art, frame=nn)
    card.alpha_composite(over_img)
    return card


def _pendulum_shift(layout) -> int:
    try:
        lay = int(layout)
    except (TypeError, ValueError):
        return 0
    return 200 if lay in PENDULUM else 0


def subject_geometry(sub_w: int, sub_h: int, aw: int, ah: int,
                     scale: float = 1.0):
    """主体在插图窗里的目标尺寸（cover × OVERFLOW_SCALE × scale）。"""
    if sub_w <= 0 or sub_h <= 0 or aw <= 0 or ah <= 0:
        return (max(1, aw), max(1, ah))
    base = max(aw / sub_w, ah / sub_h)
    r = base * OVERFLOW_SCALE * max(0.01, float(scale or 1.0))
    return (max(1, int(round(sub_w * r))), max(1, int(round(sub_h * r))))


def subject_overflow(sub_w: int, sub_h: int, aw: int, ah: int,
                     scale: float = 1.0) -> int:
    """主体探出插图窗的像素数（取四边最大；<=0 = 还没探出框线）。"""
    w, h = subject_geometry(sub_w, sub_h, aw, ah, scale)
    return int((max(w - aw, h - ah) + 1) // 2)


def has_overframable_overflow(subject, layout=None, frame=None,
                              scale=1.0, dx=0, dy=0):
    """主体四边是否至少有一边探出插图窗（Floowan 的 HasOverframableOverflow）。

    四边都没探出 => 出来只是普通换图，应当拒绝。
    返回 (是否溢出, (x, y, w, h))。"""
    nn = int(frame) if frame is not None else (int(layout) if layout else 1)
    ax, ay, aw, ah = art_box(nn)
    sub = subject if isinstance(subject, Image.Image) else subject_image(subject)
    w, h = subject_geometry(sub.width, sub.height, aw, ah, scale)
    x = ax + (aw - w) // 2 + int(dx or 0)
    y = ay + (ah - h) // 2 + int(dy or 0) + _pendulum_shift(nn)
    ok = (x < ax) or (x + w > ax + aw) or (y < ay) or (y + h > ay + ah)
    return ok, (x, y, w, h)



def over_image(paths, card_id: int, **kw):
    """兼容旧接口：返回叠图（= compose 的写入版）。"""
    return compose(paths, card_id, mask_alpha=SUBJECT_MASK_ALPHA, **kw)


def compose_canvas(paths, card_id: int, art=None, subject=None, scale=1.0,
                   dx=0, dy=0, border='', layout=None, blank_color='',
                   fast=False, frame=None, keep_frame=True, win_fill=True):
    """兼容旧接口：返回 (整卡面 RGBA, 版式号)。"""
    nn = int(frame) if frame is not None else (int(layout) if layout else 1)
    cv = full_card(paths, card_id, art, frame=nn,
                   layout=int(layout) if layout else None, fast=fast)
    if subject:
        s = subject if isinstance(subject, Image.Image) else subject_image(subject)
        ax, ay, aw, ah = art_box(nn)
        w, h = subject_geometry(s.width, s.height, aw, ah, scale)
        x = ax + (aw - w) // 2 + int(dx or 0)
        y = ay + (ah - h) // 2 + int(dy or 0)
        cv.alpha_composite(s.resize((w, h), Image.LANCZOS), (x, y))
    return cv, nn


def split_layers(paths, card_id: int, **kwargs):
    """兼容旧接口：{"base": 底图卡插图 512x512, "over": 超框叠图 704x1024}。"""
    # 卡框号优先：layout（普通/灵摆版式）不是卡框号，拿它当 frame 会把
    # 陷阱、魔法、融合等卡全都画成效果怪兽框
    if kwargs.get('frame') is not None:
        lay = int(kwargs['frame'])
    else:
        lay = int(kwargs.get('layout') or 1)
    art = kwargs.get('art')
    if art in (None, ART_AUTO):
        try:
            art = _base_art_image(paths, card_id, lay)
        except (OverframeError, OSError):
            art = None
    over = compose(paths, card_id, art=art, subject=kwargs.get('subject'),
                   scale=kwargs.get('scale', 1.0), dx=kwargs.get('dx', 0),
                   dy=kwargs.get('dy', 0),
                   lore_alpha=kwargs.get('lore_alpha', 1.0),
                   effect=kwargs.get('effect', EFFECT_OFFICIAL),
                   frame=lay, mask_alpha=SUBJECT_MASK_ALPHA,
                   blank_color=kwargs.get('blank_color'),
                   direct=bool(kwargs.get('direct')))
    ax, ay, aw, ah = art_box(lay)
    cut = over.crop((ax, ay, ax + aw, ay + ah)).convert('RGB')
    base = cut.resize((512, 512), Image.LANCZOS).convert('RGBA')
    return {'base': base, 'over': over}


def subject_bleed(sub_w, sub_h, aw, ah, ax, ay, scale=1.0, dx=0, dy=0):
    """主体超出整张卡面的四边像素数（UI 提示用）。"""
    w, h = subject_geometry(sub_w, sub_h, aw, ah, scale)
    x = ax + (aw - w) // 2 + int(dx or 0)
    y = ay + (ah - h) // 2 + int(dy or 0)
    b = [max(0, -x), max(0, -y),
         max(0, x + w - CARD_W), max(0, y + h - CARD_H)]

    class _Bleed(dict):
        # supports both d['bleed'] and d[0]
        def __getitem__(self, k):
            if isinstance(k, slice):
                return self['bleed'][k]
            if isinstance(k, int):
                return self['bleed'][k]
            return dict.__getitem__(self, k)

    return _Bleed(bleed=b, left=b[0], top=b[1], right=b[2], bottom=b[3])


# ---- 编辑记录（简化的 JSON 存储）----
def _edits_file():
    p = core.TOOL_DIR / 'overframe' / 'edits.json'
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _load_edits() -> dict:
    try:
        import json
        return json.loads(_edits_file().read_text(encoding='utf-8'))
    except Exception:
        return {}


def load_edit(card_id):
    return _load_edits().get(str(int(card_id)))


def save_edit(card_id, **kw) -> bool:
    import json
    try:
        d = _load_edits()
        d[str(int(card_id))] = kw
        _edits_file().write_text(json.dumps(d, ensure_ascii=False, indent=2),
                                 encoding='utf-8')
        return True
    except Exception:
        return False


def clear_edit(card_id):
    import json
    try:
        d = _load_edits()
        d.pop(str(int(card_id)), None)
        _edits_file().write_text(json.dumps(d, ensure_ascii=False, indent=2),
                                 encoding='utf-8')
    except Exception:
        pass


def saved_cards() -> dict:
    return _load_edits()


# ---- 素材/缓存 ----
def game_frame_options(paths) -> list:
    """卡框下拉用：[(显示名, 卡框号)]。"""
    return [(f'{n:02d} {frame_name(n)}', n) for n in sorted(FRAME_NAMES)]


def pick_base_card(paths, card_id: int, frame: int = 1) -> int:
    """挑一张同卡框的普通卡当底图卡；找不到返回 0。

    底图卡只提供插图窗里的画，卡框由本卡叠图自己带。但双层结构下中间
    那一圈框仍然来自底图卡，所以必须同卡框，否则陷阱卡中间会露出效果
    怪兽框。尺寸也要是 512×512 的普通插图，避免挑到本工具改过的竖图。
    """
    want_frame = int(frame or 1)
    want = int(card_id)
    try:
        import cards as _cards
        import cardmeta
        conn = _cards.init_db()
        try:
            ids = [int(r[0]) for r in conn.execute(
                'SELECT DISTINCT card_id FROM cards '
                'WHERE over=0 AND width=512 AND height=512')]
        finally:
            conn.close()
    except Exception:
        return 0
    try:
        meta = cardmeta.load() or {}
    except Exception:
        meta = {}
    try:
        done = {int(t) for t, _b in gate_records(paths)}
    except (OverframeError, OSError):
        done = set()

    def _frame_of(cid):
        t = (meta.get(cid) or {}).get('t')
        return frame_for_type(int(t)) if t else None

    # 先按同卡框找；卡表缺这张卡（查不到类型）时再退回普通卡
    for cid in ids:
        if cid != want and cid not in done and _frame_of(cid) == want_frame:
            return cid
    for cid in ids:
        if cid != want and cid not in done and _frame_of(cid) is None:
            return cid
    return 0


def normalize_border(name) -> str:
    return str(name or '')


def adopt_border(src) -> str:
    return Path(src).name if src else ''


def _state_dir() -> Path:
    d = core.TOOL_DIR / 'overframe'
    d.mkdir(parents=True, exist_ok=True)
    return d


def _dir_size(d: Path) -> int:
    total = 0
    if d.is_dir():
        for f in d.rglob('*'):
            try:
                if f.is_file():
                    total += f.stat().st_size
            except OSError:
                pass
    return total


def cache_usage() -> dict:
    """各类缓存占用（字节）：卡框、素材副本、导入素材、边框、游戏原图底图。"""
    base = _state_dir()
    out = {
        'gameframes': _dir_size(base / 'gameframes'),
        'edits': _dir_size(base / 'edits'),
        'imported': _dir_size(base / 'imported'),
        'borders': _dir_size(base / 'borders'),
        'base': _dir_size(base / '_base'),
    }
    out['total'] = sum(out.values())
    return out


def _referenced_paths() -> set:
    """edits.json 里引用到的素材文件（绝对路径小写）。"""
    refs = set()
    for edit in _load_edits().values():
        if not isinstance(edit, dict):
            continue
        for key in ('art', 'subject', 'frame_file', 'over_layer'):
            val = edit.get(key)
            if not isinstance(val, str) or not val:
                continue
            try:
                refs.add(str(Path(val).resolve()).lower())
            except OSError:
                pass
    return refs


def clean_stale_gameframes(paths) -> int:
    """卡框现在只在内存里缓存，磁盘上没有旧版本残留，无需清理。"""
    return 0


def clean_cache(paths, keep_card=None) -> dict:
    """清理缓存：没被任何编辑记录引用的素材副本、导入素材、自动底图。

    keep_card 是当前正在编辑的卡号，它刚生成的底图/导入素材要保留，
    否则点一次清理就会把正在用的素材删掉。返回 {类别: 字节, 'freed': 合计}。
    """
    freed = {'gameframes': clean_stale_gameframes(paths),
             'edits': 0, 'imported': 0, 'base': 0}
    refs = _referenced_paths()
    base = _state_dir()
    keep_dir = None
    if keep_card:
        try:
            keep_dir = base / 'imported' / str(int(keep_card))
        except (TypeError, ValueError):
            keep_dir = None
    for name, folder in (('edits', base / 'edits'), ('imported', base / 'imported')):
        if not folder.is_dir():
            continue
        for f in list(folder.rglob('*')):
            if not f.is_file():
                continue
            if keep_dir is not None and keep_dir in f.parents:
                continue
            try:
                key = str(f.resolve()).lower()
            except OSError:
                continue
            if key in refs:
                continue
            try:
                freed[name] += f.stat().st_size
                f.unlink()
            except OSError:
                pass
        for d in sorted(folder.rglob('*'), key=lambda p: len(p.parts), reverse=True):
            if d.is_dir() and not any(d.iterdir()):
                try:
                    d.rmdir()
                except OSError:
                    pass
    # 游戏原图底图：_base/<卡号>_<卡框>_<over|plain>.png
    bdir = base / '_base'
    if bdir.is_dir():
        for f in list(bdir.glob('*.png')):
            if keep_card:
                try:
                    if f.name.startswith(f'{int(keep_card)}_'):
                        continue
                except (TypeError, ValueError):
                    pass
            try:
                key = str(f.resolve()).lower()
            except OSError:
                continue
            if key in refs:
                continue
            try:
                freed['base'] += f.stat().st_size
                f.unlink()
            except OSError:
                pass
    freed['freed'] = sum(v for k, v in freed.items() if k != 'freed')
    return freed


def drop_base(card_id) -> int:
    """删掉本卡自动生成的底图（关闭对话框时调用），返回字节数。"""
    refs = _referenced_paths()
    freed = 0
    bdir = _state_dir() / '_base'
    if not bdir.is_dir():
        return 0
    for f in bdir.glob(f'{int(card_id)}_*.png'):
        try:
            if str(f.resolve()).lower() in refs:
                continue
            freed += f.stat().st_size
            f.unlink()
        except OSError:
            pass
    return freed


def export_project(card_id, params: dict, dest):
    """把当前卡的制作参数与素材打包成一个 .zip 工程文件。"""
    import json
    import zipfile
    dest = Path(dest)
    meta = {'version': 1, 'card_id': str(int(card_id)), 'params': {}}
    media = {}
    for key in ('art', 'subject'):
        src = params.get(key)
        if src in (ART_AUTO, BLANK_ART):
            # 这两个是标记不是文件，原样记下来，导入后仍按「游戏原图/空白」走
            meta['params'][key] = src
            continue
        if src and Path(src).is_file():
            p = Path(src)
            name = f'{key}{p.suffix.lower() or ".png"}'
            media[name] = p
            meta['params'][key] = name
        else:
            meta['params'][key] = None
    border = str(params.get('border') or '')
    meta['params']['border'] = border
    bfile = _state_dir() / 'borders' / border if border else None
    if bfile is not None and bfile.is_file():
        media['border' + (bfile.suffix.lower() or '.png')] = bfile
    for k in ('scale', 'dx', 'dy', 'frame', 'blank_color', 'base_card',
              'single_layer', 'direct', 'auto_subject'):
        meta['params'][k] = params.get(k)
    with zipfile.ZipFile(dest, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('params.json', json.dumps(meta, ensure_ascii=False, indent=1))
        for name, path in media.items():
            z.write(path, name)
    return dest


def import_project(zip_path):
    """读取 .zip 工程：素材解到工具目录，返回 (卡号, 可直接用于界面的参数)。"""
    import json
    import zipfile
    with zipfile.ZipFile(zip_path) as z:
        meta = json.loads(z.read('params.json').decode('utf-8'))
        card_id = str(meta.get('card_id') or '')
        params = dict(meta.get('params') or {})
        out_dir = _state_dir() / 'imported' / (card_id or 'unknown')
        out_dir.mkdir(parents=True, exist_ok=True)
        for key in ('art', 'subject'):
            name = params.get(key)
            if not name or name in (ART_AUTO, BLANK_ART):
                continue
            try:
                data = z.read(name)
            except KeyError:
                continue
            target = out_dir / Path(name).name
            target.write_bytes(data)
            params[key] = str(target)
        # 自定义边框图（不是内置效果 key 时才会在包里）
        border = str(params.get('border') or '')
        if border and Path(border).suffix:
            dst = _state_dir() / 'borders' / Path(border).name
            if not dst.is_file():
                try:
                    data = z.read('border' + Path(border).suffix)
                except KeyError:
                    data = None
                if data:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(data)
            params['border'] = Path(border).name
    return card_id, params


def status(paths, card_id: int, code=None) -> dict:
    """卡图状态（界面显示用）。字段名沿用旧实现，UI 不用改。"""
    cid = int(card_id)
    out = {'card_id': cid, 'exists': False, 'registered': False,
           'overframe': False, 'ours': bool(load_edit(cid)),
           'width': 0, 'height': 0, 'frame': 1, 'border': '',
           'error': ''}
    try:
        out['registered'] = is_registered(paths, cid)
    except (OverframeError, OSError):
        pass
    try:
        import cards as _cards
        conn = _cards.init_db()
        rows = _cards.get_card_rows(conn, str(cid))
        if not rows:
            out['error'] = '游戏里没有这张卡的卡图'
            return out
        r = rows[0]
        out['exists'] = True
        out['width'] = int(r.get('w') or 0)
        out['height'] = int(r.get('h') or 0)
        out['overframe'] = bool(r.get('over'))
        out['frame'] = frame_for_type(_type_of_card(cid))
    except Exception as e:
        out['error'] = str(e)
    return out


def _type_of_card(card_id: int) -> int:
    """从 cardmeta 查卡种位；查不到返回 0。"""
    try:
        import cardmeta
        return int((cardmeta.load().get(int(card_id)) or {}).get('t') or 0)
    except Exception:
        return 0



# ---- 供 of_engine.py（实验模块）使用的别名 ----
# of_engine 是从旧版拆出去的，里面引用了旧实现的一些私有名。
# 这里补上同名别名，避免它 import 失败；不影响主程序任何行为。
WINDOW_HOLE_ALPHA = SUBJECT_MASK_ALPHA   # 旧名：插图窗洞的 alpha


def _pendulum_shift(layout):
    """灵摆版式的主体纵向补偿（旧名，of_engine 在用）。"""
    try:
        lay = int(layout)
    except (TypeError, ValueError):
        return 0
    return 200 if lay in PENDULUM else 0



# ====================================================================== 常量 / 兼容层
# 主程序（app.py / overframe_ui.py）用到的界面标记与版式号。
LAYOUT_NORMAL = 1
LAYOUT_PENDULUM = 13
OVERFLOW_WARN = 8
BLANK_ART = '__blank__'
ART_AUTO = '__auto__'
KIND_LABEL = {'tcg': 'TCG（和谐版）', 'ocg': 'OCG（原版）'}
WINDOW_HOLE_ALPHA = SUBJECT_MASK_ALPHA


def _ArtAutoSentinels():
    return (ART_AUTO, BLANK_ART)
