# -*- coding: utf-8 -*-
"""单层超框 · 分步调试脚本（不弹界面，直接出中间层）。

六层里任意一层出问题，都能在这里单独拎出来看。用法：

    python of_debug.py                      # 用默认卡 19153 + 默认主体
    python of_debug.py 3106                 # 换卡
    python of_debug.py 19153 主体.png        # 换主体
    python of_debug.py 19153 主体.png 13     # 指定版式

产物在 overframe/_debug/ 下，命名就对应六个步骤：
    00_源图.png        铺进插图窗的那张
    01_主体.png        抠好的主体（去底+裁边后）
    02_FoilMask底.png  整画布 A=4 + 源图 cover
    03_类型条.png      ② 之后
    04_效果框软底.png  ③ 之后
    05_主体溢出.png    ④ 之后（occupied 位图同期输出）
    06_卡框避让.png    ⑤ 之后
    07_最终.png        ⑥ 之后 = 最终贴图
    99_occupied.png    主体占位图（白=主体，黑=让给卡框）
    _report.txt        alpha 统计 + 溢出量
"""
import sys
from pathlib import Path

from PIL import Image, ImageDraw

import overframe as of
import of_engine as eng
import cards, core


def _p(*a):
    print(*a)
    sys.stdout.flush()


def main():
    args = sys.argv[1:]
    card_id = args[0] if args else '19153'
    subject = args[1] if len(args) > 1 else str(
        Path(__file__).resolve().parent.parent / '1' / '源代码' / '超框红爹.jpeg')
    layout = int(args[2]) if len(args) > 2 else 1

    paths = core.Paths(core.detect_game_root())
    if not paths or not paths.data_dir:
        _p('✗ 检测不到游戏目录，请先在主程序里设置');
        return 1
    out = of._state_dir() / '_debug'
    out.mkdir(parents=True, exist_ok=True)

    # ---- 准备源图
    conn = cards.init_db()
    rows = cards.get_card_rows(conn, card_id)
    if not rows:
        _p(f'✗ 索引里没有 {card_id}');
        return 1
    r = rows[0]
    art = cards.read_card_art(paths, r['root'], r['rel'], r['path_id'],
                              overframe=bool(r.get('over')))
    if art is None:
        _p('✗ 读不到卡图');
        return 1
    src_path = out / '00_源图.png'
    art.save(src_path)
    _p(f'源图: {art.size}  {r["root"]}/{r["rel"]}')

    # ---- 主体
    sub_path = Path(subject)
    if sub_path.is_file():
        s = of.subject_image(sub_path)
        s.save(out / '01_主体.png')
        ax, ay, aw, ah = of.art_box(layout)
        over = of.subject_overflow(s.width, s.height, aw, ah, 1.0)
        ok, box = eng.has_overframable_overflow(str(sub_path), layout=layout)
        _p(f'主体: {s.size} -> 缩放后 {of.subject_geometry(s.width, s.height, aw, ah, 1.0)}')
        _p(f'  溢出 {over}px  {"✓ 有跨框" if ok else "✗ 四边都在窗内"}  box={box}')
    else:
        _p(f'⚠ 主体不存在: {sub_path}（只测底图）')
        sub_path = None

    # ---- 完整合成
    final = eng.compose_single_layer(paths, int(card_id), src_path,
                                    subject=sub_path, layout=layout,
                                    frame=layout, dump_dir=out)
    final.save(out / '07_最终.png')
    final.convert('RGB').save(out / '_查看用_最终.jpg', quality=92)

    ax, ay, aw, ah = of.art_box(layout)
    a = final.getchannel('A')
    h = a.histogram()
    tot = sum(h) or 1
    hole = final.getpixel((ax + aw // 2, ay + ah // 2))[3]

    lines = [
        f'卡号 {card_id}  版式 {layout}',
        f'输出 {final.width}x{final.height}',
        f'插图窗 ({ax},{ay})-({ax+aw},{ay+ah})',
        f'洞内 alpha = {hole}      （官方 3~4，写 0 会让镜碎整片失效）',
        f'A=4   占比 {100.0*h[4]/tot:.2f}%   （官方 34~64%）',
        f'A=255 占比 {100.0*h[255]/tot:.2f}%',
        f'A=0   占比 {100.0*h[0]/tot:.2f}%   （应为 0）',
    ]
    for ln in lines:
        _p(ln)
    (out / '_report.txt').write_text('\n'.join(lines), encoding='utf-8')
    _p(f'\n产物目录: {out}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())