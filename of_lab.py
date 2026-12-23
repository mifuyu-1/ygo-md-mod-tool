# -*- coding: utf-8 -*-
"""单层超框 · 临时测试界面（独立窗口，不动主程序）。

把 Floowan 的自动超框原理单独拎出来做个可视化试验台：
    ① FoilMask 底   整画布 (0,0,0,A=4)，源图 cover 铺进插图窗
    ② 类型条        插图窗下沿→效果框上沿的缝
    ③ 效果框软底    先清 A=0 再铺源图
    ④ 主体溢出层    cover×1.38，记 occupied
    ⑤ 卡框          只在 occupied 为假处画 —— 主体挖穿卡框
    ⑥ 效果框面板    白色面板盖在框上

用法：python of_lab.py
主程序（app.py）完全不受影响，这里只调 eng.compose_single_layer()。
"""
import sys
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

import cards
import overframe
import of_engine as eng


class LabWindow(tk.Tk):
    """单层超框试验台。"""

    def __init__(self):
        super().__init__()
        self.title('单层超框 · 试验台（临时）')
        self.geometry('1220x880')
        self.minsize(1080, 760)

        self.paths = overframe.core.Paths(overframe.core.detect_game_root())
        self.conn = None
        self.card_id = None
        self._photo = None
        self._preview = None
        self._job = None

        self.src_var = tk.StringVar()
        self.subject_var = tk.StringVar()
        self.scale_var = tk.DoubleVar(value=100)
        self.dx_var = tk.DoubleVar(value=0)
        self.dy_var = tk.DoubleVar(value=0)
        self.layout_var = tk.StringVar(value='普通（1）')
        self.alpha_var = tk.StringVar(value='')

        self._build()
        self._open_db()

    # ------------------------------------------------------------------ 界面
    def _build(self):
        top = ttk.Frame(self, padding=8)
        top.pack(fill=tk.X)
        ttk.Label(top, text='卡号:').pack(side=tk.LEFT)
        self.card_var = tk.StringVar()
        e = ttk.Entry(top, textvariable=self.card_var, width=12)
        e.pack(side=tk.LEFT, padx=4)
        e.bind('<Return>', lambda _e: self.load_card())
        ttk.Button(top, text='载入卡图', command=self.load_card).pack(side=tk.LEFT)
        ttk.Button(top, text='浏览卡图...', command=self.pick_src).pack(side=tk.LEFT, padx=(10, 0))
        ttk.Button(top, text='选主体...', command=self.pick_subject).pack(side=tk.LEFT, padx=4)
        ttk.Button(top, text='清除主体', command=self.clear_subject).pack(side=tk.LEFT)

        body = ttk.Frame(self, padding=(8, 0, 8, 8))
        body.pack(fill=tk.BOTH, expand=True)

        left = ttk.Frame(body, width=340)
        left.pack(side=tk.LEFT, fill=tk.Y)
        left.pack_propagate(False)
        right = ttk.Frame(body)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(12, 0))

        g = ttk.LabelFrame(left, text='参数', padding=8)
        g.pack(fill=tk.X)
        ttk.Label(g, text='版式:').grid(row=0, column=0, sticky=tk.W)
        cb = ttk.Combobox(g, textvariable=self.layout_var, state='readonly', width=14,
                          values=['普通（1）', '灵摆（13）', '连接（18）'])
        cb.grid(row=0, column=1, sticky=tk.EW, padx=(6, 0))
        cb.bind('<<ComboboxSelected>>', lambda _e: self.schedule())
        g.columnconfigure(1, weight=1)

        r = 1
        for label, var, lo, hi in (('缩放 %', self.scale_var, 30, 400),
                                   ('水平偏移', self.dx_var, -400, 400),
                                   ('垂直偏移', self.dy_var, -400, 400)):
            ttk.Label(g, text=label + ':').grid(row=r, column=0, sticky=tk.W, pady=(6, 0))
            ttk.Scale(g, from_=lo, to=hi, variable=var,
                      command=lambda _v: self.schedule()).grid(
                row=r, column=1, sticky=tk.EW, padx=(6, 0), pady=(6, 0))
            ttk.Label(g, textvariable=var, width=6).grid(row=r, column=2, sticky=tk.E, pady=(6, 0))
            r += 1

        g2 = ttk.LabelFrame(left, text='源图 / 主体', padding=8)
        g2.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(g2, text='源图（铺插图窗）:', foreground='#555').pack(anchor=tk.W)
        ttk.Label(g2, textvariable=self.src_var, wraplength=300,
                  foreground='#333').pack(anchor=tk.W)
        ttk.Label(g2, text='主体（跨框用）:', foreground='#555').pack(anchor=tk.W, pady=(6, 0))
        ttk.Label(g2, textvariable=self.subject_var, wraplength=300,
                  foreground='#333').pack(anchor=tk.W)

        g3 = ttk.LabelFrame(left, text='检查', padding=8)
        g3.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
        ttk.Label(g3, textvariable=self.alpha_var, wraplength=300,
                  justify=tk.LEFT).pack(anchor=tk.W)

        btns = ttk.Frame(left)
        btns.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(btns, text='导出 PNG（预览所见）', command=self.export).pack(fill=tk.X)

        self.preview = ttk.Label(right, text='（载入一张卡或选一张源图）',
                                 anchor=tk.CENTER, relief=tk.SUNKEN)
        self.preview.pack(fill=tk.BOTH, expand=True)
        self.info_var = tk.StringVar()
        ttk.Label(right, textvariable=self.info_var, wraplength=760).pack(
            anchor=tk.W, pady=(6, 0))

    # ------------------------------------------------------------------ 数据
    def _open_db(self):
        try:
            self.conn = cards.init_db()
        except Exception:
            self.conn = None

    def load_card(self):
        cid = self.card_var.get().strip()
        if not cid.isdigit():
            messagebox.showinfo('提示', '请输入卡号，例如 19153', parent=self)
            return
        if self.conn is None:
            messagebox.showwarning('提示', '卡图索引未建立，请先在主程序里建索引', parent=self)
            return
        rows = cards.get_card_rows(self.conn, cid)
        if not rows:
            messagebox.showinfo('提示', f'索引里没有 {cid} 的卡图', parent=self)
            return
        r = rows[0]
        try:
            img = cards.read_card_art(self.paths, r['root'], r['rel'],
                                      r['path_id'], overframe=bool(r.get('over')))
        except Exception as e:
            messagebox.showerror('读取失败', str(e), parent=self)
            return
        if img is None:
            messagebox.showerror('读取失败', '读不到贴图', parent=self)
            return
        out = overframe._state_dir() / f'_lab_src_{cid}.png'
        out.parent.mkdir(parents=True, exist_ok=True)
        img.save(out)
        self.src_var.set(str(out))
        self.card_id = cid
        self.schedule()

    def pick_src(self):
        p = filedialog.askopenfilename(
            parent=self, title='选择源图（铺进插图窗的那张）',
            filetypes=[('图片', '*.png *.webp *.jpg *.jpeg *.bmp'), ('所有文件', '*.*')])
        if p:
            self.src_var.set(p)
            self.schedule()

    def pick_subject(self):
        p = filedialog.askopenfilename(
            parent=self, title='选择主体（透明 PNG 或纯色底 JPG）',
            filetypes=[('图片', '*.png *.webp *.jpg *.jpeg *.bmp'), ('所有文件', '*.*')])
        if p:
            self.subject_var.set(p)
            self.schedule()

    def clear_subject(self):
        self.subject_var.set('')
        self.schedule()

    # ------------------------------------------------------------------ 渲染
    def _layout(self) -> int:
        return {'普通（1）': 1, '灵摆（13）': 13, '连接（18）': 18}.get(
            self.layout_var.get(), 1)

    def schedule(self):
        if self._job:
            try:
                self.after_cancel(self._job)
            except Exception:
                pass
        self._job = self.after(120, self.render)

    def render(self):
        self._job = None
        src = self.src_var.get()
        if not src or not Path(src).is_file():
            self.preview.config(image='', text='（载入一张卡或选一张源图）')
            return
        lay = self._layout()
        sub = self.subject_var.get() or None
        try:
            img = eng.compose_single_layer(
                self.paths, self.card_id or 0, Path(src), subject=sub,
                layout=lay, scale=float(self.scale_var.get()) / 100.0,
                dx=int(self.dx_var.get()), dy=int(self.dy_var.get()),
                frame=lay, fast=True)
        except Exception as e:
            self.preview.config(image='', text=f'合成失败：{e}')
            self.info_var.set('')
            self.alpha_var.set(f'失败：{e}')
            return
        self._preview = img
        # alpha 统计（验证洞是不是 4）
        a = img.getchannel('A')
        h = a.histogram()
        tot = sum(h) or 1
        ax, ay, aw, ah = overframe.art_box(lay)
        hole = img.getpixel((ax + aw // 2, ay + ah // 2))[3]
        self.alpha_var.set(
            f'输出 {img.width}×{img.height}\n'
            f'洞内 alpha = {hole}   （官方 3~4）\n'
            f'A=4 像素 {100.0 * h[4] / tot:.1f}%\n'
            f'A=255 像素 {100.0 * h[255] / tot:.1f}%\n'
            f'A=0 像素 {100.0 * h[0] / tot:.1f}%   （应为 0）')
        over = ''
        if sub:
            try:
                ok, box = eng.has_overframable_overflow(
                    sub, layout=lay, scale=float(self.scale_var.get()) / 100.0,
                    dx=int(self.dx_var.get()), dy=int(self.dy_var.get()))
                over = ('主体已跨出框线' if ok else
                        '⚠ 主体四边都在窗内 —— 只是普通换图')
            except Exception as e:
                over = f'检查失败：{e}'
        self.info_var.set(over)
        disp = img.convert('RGB').copy()
        self.update_idletasks()
        mw = max(self.preview.winfo_width() - 8, 200)
        mh = max(self.preview.winfo_height() - 8, 200)
        disp.thumbnail((mw, mh), Image.LANCZOS)
        self._photo = ImageTk.PhotoImage(disp)
        self.preview.config(image=self._photo, text='')

    def export(self):
        if self._preview is None:
            messagebox.showinfo('提示', '还没有可导出的预览', parent=self)
            return
        p = filedialog.asksaveasfilename(
            parent=self, defaultextension='.png',
            initialfile=f'{self.card_id or "of"}_single.png',
            filetypes=[('PNG 图片', '*.png')])
        if p:
            self._preview.save(p)
            messagebox.showinfo('完成', f'已导出到：\n{p}', parent=self)


def main():
    LabWindow().mainloop()


if __name__ == '__main__':
    main()