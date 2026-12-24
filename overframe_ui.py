# -*- coding: utf-8 -*-
"""超框卡图制作对话框：插图 / 卡框型号 / 边框效果 / 主体 / 效果框透明度。"""
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

import overframe

IMG_TYPES = [("图片", "*.png *.webp *.jpg *.jpeg *.bmp"), ("所有文件", "*.*")]


class OverframeDialog(tk.Toplevel):
    def __init__(self, parent, app, card_id, card_name=""):
        super().__init__(parent)
        self.app = app
        self.paths = app.paths
        self.manifest = app.get_manifest()
        self.card_id = str(int(card_id))
        self.card_name = card_name or self.card_id
        self.title(f"超框卡图制作 - {self.card_id} {self.card_name}")
        # 跟着（逻辑）屏幕走，但不能超出屏幕，否则右侧预览会被裁掉一截
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(1280, max(940, sw - 40))
        h = min(980, max(640, sh - 70))
        self.geometry(f"{w}x{h}")
        self.minsize(min(940, w), min(640, h))
        self.transient(parent.winfo_toplevel())

        self._alive = True
        self._photo = None
        self._last_img = None
        self._base_path = None
        self._preview_job = None
        self._pv_job = None
        self._last_sig = None
        self._status = {}

        edit = overframe.load_edit(self.card_id) or {}
        if edit and not overframe.is_registered(self.paths, self.card_id):
            # 卡图已被还原（或校验覆盖）但编辑记录还留着：按未编辑状态显示
            edit = {}
        self._from_edit = bool(edit)
        # 版式固定按原卡图：优先用编辑记录里保存的版式（超框写入后贴图尺寸会变，
        # 只靠尺寸会把普通卡误判成灵摆），没有记录时才按尺寸判断
        self._saved_layout = int(edit.get("layout") or 0) if edit.get("layout") else 0
        self._pendulum = False
        # 预览用卡框下拉（实际游戏里卡框由底图卡的卡型决定）
        self._game_labels = []
        self._frame_no = int(edit.get("frame", 1))
        self.frame_var = tk.StringVar()
        self._frame_labels = []
        self._frame_by_label = {}
        self._set_frame_labels([], self._frame_no)

        # 插图窗背景图：没给就默认用这张卡的游戏原画铺窗（纯白打底会显得
        # 中间一片白，只有在明确点「纯色」时才用纯色）。想换背景就点「本地图片...」。
        # 无论如何窗内必须是一张不透明的图，否则底图卡的插图会出现透明洞。
        _saved_art = edit.get("art") or ""
        if Path(_saved_art).is_file():
            _art_default = _saved_art
        else:
            _art_default = overframe.ART_AUTO
        self.art_var = tk.StringVar(value=_art_default)
        self.blank_color_var = tk.StringVar(value=edit.get("blank_color") or "#FFFFFF")
        # 出框图（抠好的立绘）：只负责「探出插图框线」的那部分
        self.subject_var = tk.StringVar(value=edit.get("subject", "") if Path(edit.get("subject", "")).is_file() else "")
        # 单图模式：没单独选出框图时，把窗内的画自己当主体去底出框。
        # 默认关闭——插画背景复杂时去底会失败、整张图被放大糊满卡面，
        # 所以超框一律以「出框图」为准，没给就是普通整卡预览。
        self.auto_subject_var = tk.BooleanVar(
            value=bool(edit.get("auto_subject", False)))
        # 底图卡：自动挑一张同卡框的普通卡，只借它的插图窗
        self.base_card_var = tk.StringVar(value=str(edit.get("base_card") or ""))
        # 单层写入：不碰底图卡，本卡贴图自带窗内画面，登记成 (卡号, 0)
        self.single_layer_var = tk.BooleanVar(
            value=bool(edit.get("single_layer", True)))
        self.base_card_text = tk.StringVar(value="自动选择中...")
        # 官方结构 = 叠图自带完整卡面（名称栏 + 卡框 + 效果框），插图窗挖洞。
        # 这是解包官方超框贴图实测出来的结构，必须开；变量保留仅为兼容旧工程。
        self.keep_frame_var = tk.BooleanVar(value=True)
        # 边框：每次打开窗口重新扫描（运行中新放进 tools/border 的图也能出现）
        legacy_border = edit.get("border_file")
        if legacy_border:
            overframe.adopt_border(legacy_border)
        self._refresh_border_options()
        saved_border = overframe.normalize_border(edit.get("border")) or Path(
            str(legacy_border or "")).name
        # 旧记录里可能是已经下线的效果名（比如 prismatic），匹配不到就落到默认效果
        default_lab = next(
            (lab for lab, name in self._border_options
             if name == overframe.DEFAULT_EFFECT), self._border_options[0][0])
        self.border_var = tk.StringVar(value=next(
            (lab for lab, name in self._border_options if name == saved_border),
            default_lab))
        self.scale_var = tk.DoubleVar(value=float(edit.get("scale", 1.0)) * 100)
        self.dx_var = tk.DoubleVar(value=int(edit.get("dx", 0)))
        self.dy_var = tk.DoubleVar(value=int(edit.get("dy", 0)))
        self.status_var = tk.StringVar(value="正在读取游戏卡图...")
        self.art_text = tk.StringVar()
        self.subject_text = tk.StringVar()
        self.direct_text = tk.StringVar()
        self.preview_info = tk.StringVar()
        self._update_file_texts()

        self._build()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.grab_set()
        self._load_initial()
        # 游戏更新后旧版本的卡框缓存没人清，打开时顺手清一次
        self.after(1500, lambda: overframe.clean_stale_gameframes(self.paths))

    # ------------------------------------------------------------------ 界面
    def _build(self):
        outer = ttk.Frame(self, padding=8)
        outer.pack(fill=tk.BOTH, expand=True)

        left = ttk.Frame(outer, width=400)
        left.pack(side=tk.LEFT, fill=tk.Y)
        left.pack_propagate(False)
        right = ttk.Frame(outer)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(12, 0))

        # 按钮固定在左栏底部，参数区放滚动容器，避免窗口变矮时按钮被挤出可视范围
        btns = ttk.Frame(left)
        btns.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 0))
        self.apply_btn = ttk.Button(btns, text="制作并写入游戏", command=self._apply)
        self.apply_btn.pack(fill=tk.X)
        self.export_btn = ttk.Button(btns, text="仅导出 PNG...", command=self._export)
        self.export_btn.pack(fill=tk.X, pady=4)
        self.restore_btn = ttk.Button(btns, text="还原这张卡的原版卡图", command=self._restore)
        self.restore_btn.pack(fill=tk.X)
        row = ttk.Frame(btns)
        row.pack(fill=tk.X, pady=(4, 0))
        ttk.Button(row, text="导出工程...", command=self._export_project).pack(
            side=tk.LEFT, expand=True, fill=tk.X)
        ttk.Button(row, text="导入工程...", command=self._import_project).pack(
            side=tk.LEFT, expand=True, fill=tk.X, padx=(4, 0))
        ttk.Button(btns, text="清理素材缓存...", command=self._clean_cache).pack(
            fill=tk.X, pady=(4, 0))
        ttk.Button(btns, text="关闭", command=self._close).pack(fill=tk.X, pady=(4, 0))

        body = ttk.Frame(left)
        body.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self._canvas = tk.Canvas(body, borderwidth=0, highlightthickness=0)
        vsb = ttk.Scrollbar(body, orient=tk.VERTICAL, command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self._canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        left = ttk.Frame(self._canvas)
        holder = self._canvas.create_window((0, 0), window=left, anchor="nw")

        def _sync_scroll(_e=None):
            self._canvas.configure(scrollregion=self._canvas.bbox("all"))

        def _sync_width(e):
            self._canvas.itemconfigure(holder, width=e.width)

        left.bind("<Configure>", _sync_scroll)
        self._canvas.bind("<Configure>", _sync_width)
        for widget in (self._canvas, left):
            widget.bind("<MouseWheel>", self._on_wheel)

        ttk.Label(left, text=f"{self.card_id}  {self.card_name}",
                  font=("TkDefaultFont", 11, "bold"), wraplength=360).pack(anchor=tk.W)
        ttk.Label(left, textvariable=self.status_var, foreground="#555",
                  wraplength=360).pack(anchor=tk.W, pady=(2, 8))

        # ① 插图窗背景图 + 出框图（两层结构，跟官方的超框卡一样）
        g = ttk.LabelFrame(left, text="① 插图窗背景图（只在这一层，不出框）", padding=6)
        g.pack(fill=tk.X, pady=3)
        ttk.Checkbutton(g, text="单层写入（不用底图卡）",
                        variable=self.single_layer_var,
                        command=self._toggle_single_layer).pack(anchor=tk.W)
        row = ttk.Frame(g)
        row.pack(fill=tk.X)
        ttk.Label(row, text="底图卡:").pack(side=tk.LEFT)
        ttk.Label(row, textvariable=self.base_card_text, foreground="#333",
                  wraplength=300).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Label(g, text="窗内背景图:", foreground="#333").pack(anchor=tk.W, pady=(6, 0))
        ttk.Label(g, textvariable=self.art_text, wraplength=360,
                  foreground="#333").pack(anchor=tk.W)
        row = ttk.Frame(g)
        row.pack(fill=tk.X, pady=(4, 0))
        ttk.Button(row, text="本地图片...", command=self._pick_art).pack(side=tk.LEFT)
        ttk.Button(row, text="用游戏原图", command=self._use_game_art).pack(side=tk.LEFT, padx=4)
        ttk.Button(row, text="纯色", command=self._blank_art).pack(side=tk.LEFT)
        row = ttk.Frame(g)
        row.pack(fill=tk.X, pady=(4, 0))
        ttk.Label(row, text="纯色底:").pack(side=tk.LEFT)
        self.swatch = tk.Label(row, text="  ", bg=self.blank_color_var.get(),
                               relief=tk.SUNKEN, width=3)
        self.swatch.pack(side=tk.LEFT, padx=(6, 4))
        ttk.Label(row, textvariable=self.blank_color_var,
                  foreground="#555").pack(side=tk.LEFT)
        ttk.Button(row, text="换颜色...", command=self._pick_blank_color).pack(side=tk.LEFT, padx=6)
        ttk.Label(g, text="这一层只进插图窗，不会探出框线。整张卡面的卡框、名称栏、"
                          "效果框都由叠图提供。",
                  foreground="#777", wraplength=340).pack(anchor=tk.W, pady=(4, 0))
        ttk.Label(g, textvariable=self.direct_text, foreground="#0a6a3a",
                  wraplength=340).pack(anchor=tk.W, pady=(2, 0))
        self._frame_cb = None

        # ② 出框图（主体抠图）
        g = ttk.LabelFrame(left, text="② 出框图（抠好的立绘，负责探出框线）", padding=6)
        g.pack(fill=tk.X, pady=3)
        ttk.Label(g, textvariable=self.subject_text, wraplength=360,
                  foreground="#333").pack(anchor=tk.W)
        ttk.Checkbutton(g, text="没选出框图时，自动拿卡图抠主体出框（单图模式）",
                        variable=self.auto_subject_var,
                        command=self._toggle_auto_subject).pack(anchor=tk.W, pady=(4, 0))
        row = ttk.Frame(g)
        row.pack(fill=tk.X, pady=(4, 0))
        ttk.Button(row, text="本地图片...", command=self._pick_subject).pack(side=tk.LEFT)
        ttk.Button(row, text="清除", command=self._clear_subject).pack(side=tk.LEFT, padx=4)
        sl = ttk.Frame(g)
        sl.pack(fill=tk.X, pady=(4, 0))
        self._slider(sl, 1, "缩放", self.scale_var, 30, 400, "%")
        self._slider(sl, 2, "水平偏移", self.dx_var, -400, 400, " px")
        self._slider(sl, 3, "垂直偏移", self.dy_var, -400, 400, " px")
        sl.columnconfigure(1, weight=1)
        ttk.Label(g, text="背景可以不给（默认纯色空白），出框图必须单独选一张",
                  foreground="#777", wraplength=340).pack(anchor=tk.W, pady=(4, 0))

        # ③ 边框叠加
        g = ttk.LabelFrame(left, text="③ 边框叠加", padding=6)
        g.pack(fill=tk.X, pady=3)
        ttk.Label(g, text="边框:").grid(row=0, column=0, sticky=tk.W)
        cb2 = ttk.Combobox(g, textvariable=self.border_var, state="readonly",
                           values=[lab for lab, _ in self._border_options], width=24)
        cb2.grid(row=0, column=1, sticky=tk.EW, padx=(6, 0))
        cb2.bind("<<ComboboxSelected>>", lambda _e: self._schedule_preview())
        self._border_cb = cb2
        g.columnconfigure(1, weight=1)

        # ④ 卡框（默认自动跟原卡卡型走，卡表查不到时可手动指定）
        g = ttk.LabelFrame(left, text="④ 卡框", padding=6)
        g.pack(fill=tk.X, pady=3)
        self.frame_hint = tk.StringVar()
        ttk.Label(g, textvariable=self.frame_hint, foreground="#777",
                  wraplength=360).pack(anchor=tk.W)
        self._frame_cb = ttk.Combobox(g, textvariable=self.frame_var,
                                      state="readonly",
                                      values=self._frame_labels, width=24)
        self._frame_cb.pack(anchor=tk.W, pady=(4, 0))
        self._frame_cb.bind("<<ComboboxSelected>>", self._on_frame_change)

        # 预览
        ttk.Label(right, text="预览（最终写入的就是这张）").pack(anchor=tk.W)
        self.preview = ttk.Label(right, text="正在准备...", anchor=tk.CENTER,
                                 relief=tk.SUNKEN, background="#2b2b2b")
        self.preview.pack(fill=tk.BOTH, expand=True, pady=6)
        self.preview.bind("<Configure>", self._on_preview_resize)
        ttk.Label(right, textvariable=self.preview_info, foreground="#555").pack(anchor=tk.W)
        self._bind_wheel(left)

    def _on_wheel(self, event):
        first, last = self._canvas.yview()
        if first > 0.0 or last < 1.0:
            self._canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def _wheel_combo(self, event):
        """下拉框上滚轮只滚左栏，不切换选项。"""
        self._on_wheel(event)
        return "break"

    def _bind_wheel(self, widget):
        if isinstance(widget, ttk.Combobox):
            widget.bind("<MouseWheel>", self._wheel_combo, add="+")
        else:
            widget.bind("<MouseWheel>", self._on_wheel, add="+")
        for child in widget.winfo_children():
            self._bind_wheel(child)

    def _slider(self, parent, row, label, var, lo, hi, suffix):
        ttk.Label(parent, text=label + ":").grid(row=row, column=0, sticky=tk.W)
        val = ttk.Label(parent, width=7, anchor=tk.E)
        val.grid(row=row, column=2, sticky=tk.E)

        def show(v):
            if suffix == "%":
                val.config(text=f"{float(v):.0f}%")
            else:
                val.config(text=f"{int(float(v))}{suffix}")

        sc = ttk.Scale(parent, from_=lo, to=hi, variable=var, command=show)
        sc.grid(row=row, column=1, sticky=tk.EW, padx=6, pady=2)
        show(var.get())
        var.trace_add("write", lambda *_a: self._schedule_preview())
        return sc

    # ------------------------------------------------------------------ 数据
    def _set_frame_labels(self, labels, n=None):
        """换一份预览卡框列表（只有游戏 data.unity3d 里的原生卡框）。"""
        self._frame_labels = [lab for lab, _ in labels]
        self._frame_by_label = {lab: num for lab, num in labels}
        want = self._frame_no if n is None else int(n)
        label = next((lab for lab, num in labels if num == want), None)
        if label is None and labels:
            label = labels[0][0]
            want = labels[0][1]
        self.frame_var.set(label or "")
        self._frame_no = want
        cb = getattr(self, "_frame_cb", None)
        if cb is not None:
            cb.config(values=self._frame_labels)

    def _frame(self) -> int:
        return int(self._frame_by_label.get(self.frame_var.get(), self._frame_no or 1))

    def _on_frame_change(self, _e=None):
        """手动改卡框：底图卡要跟着换成同卡框的普通卡，否则中间会是别的框。"""
        self._frame_no = self._frame()
        self._pendulum = self._frame_no in overframe.PENDULUM
        if not self.single_layer_var.get():
            try:
                donor = overframe.pick_base_card(self.paths, self.card_id,
                                                 self._frame_no)
            except Exception:
                donor = 0
            if donor:
                self.base_card_var.set(str(donor))
                self.base_card_text.set(f"底图卡 {donor}（同卡框）")
        self._schedule_preview()

    def _layout(self) -> int:
        return (overframe.LAYOUT_PENDULUM if self._pendulum
                else overframe.LAYOUT_NORMAL)

    def _refresh_border_options(self):
        """重新扫描可用边框（不变边框 + tools/border + 历史导入）。"""
        self._border_options = overframe.border_options()
        self._border_by_label = {lab: name for lab, name in self._border_options}

    def _border(self) -> str:
        """当前选的边框文件名（空字符串=不变边框）。"""
        return self._border_by_label.get(self.border_var.get(), "")

    def _update_file_texts(self):
        art = self.art_var.get()
        if art == overframe.BLANK_ART:
            self.art_text.set(f"（默认空白：纯色 {self.blank_color_var.get()} 打底）")
        elif not art or art == overframe.ART_AUTO:
            self.art_text.set("（自动：用这张卡在游戏里的原画铺满插图窗）")
        else:
            p = Path(art)
            name = ("游戏原图" if self._base_path
                    and p.resolve() == Path(self._base_path).resolve() else p.name)
            self.art_text.set(name)
        sub = self.subject_var.get()
        if sub:
            self.subject_text.set(Path(sub).name)
        elif self.auto_subject_var.get() and art not in ("", overframe.BLANK_ART):
            self.subject_text.set("（自动：用窗内的画抠主体出框）")
        else:
            self.subject_text.set("（没选出框图，当前预览=普通整卡）")
        self.direct_text.set(
            "自动识别：超框整卡 → 按 704×1024 铺满，不放进卡框"
            if self._art_is_overframe(self.art_var.get())
            else "自动识别：普通卡图 → 铺进插图窗，外套游戏卡框")

    def _toggle_single_layer(self):
        if self.single_layer_var.get():
            self.base_card_text.set("不使用（单层写入）")
        else:
            donor = int(self.base_card_var.get() or 0)
            self.base_card_text.set(
                f"{donor} {getattr(self, '_donor_name', '')}".strip()
                if donor else "没找到可用底图卡（需先建立卡图索引）")
        self._schedule_preview()

    def _base_card(self) -> int:
        """自动挑好的底图卡号，0=没有可用底图卡。"""
        raw = (self.base_card_var.get() or "").strip()
        if not raw.isdigit():
            return 0
        cid = int(raw)
        return 0 if cid == int(self.card_id) else cid

    def _art_is_overframe(self, art) -> bool:
        """按素材比例区分超框整卡和普通插图。

        游戏里普通卡插图是 1:1（512×512），超框贴图是 1:2（512×1024），
        整卡形式的超框图是 704:1024。所以纵向明显拉长的一律按超框处理。

        「用游戏原图」也要判：如果这张卡在游戏里已经是超框（贴图本身就是
        一张完整超框卡），再把它铺进插图窗就会变成「卡框里又塞一张卡」。
        """
        try:
            if art in (overframe.BLANK_ART, "", None):
                return False
            if art == overframe.ART_AUTO:
                # 选了出框图就说明要走「铺窗 + 主体探出框线」的叠加流程，
                # 这时不能把整卡当素材直出，否则出框图会被整卡盖掉。
                if self.subject_var.get():
                    return False
                # 游戏里的卡不用猜尺寸：登记表和索引 over 标记才是权威
                return overframe.card_is_over(self.paths, self.card_id)
            p = Path(art)
            if '_base' in p.parts:
                # 工具自己落盘的「游戏原图」：灵摆原画也是 1:2，按尺寸会误判成
                # 整卡超框素材，结果整张卡不套卡框。只有游戏里本来就是超框才直出。
                return overframe.card_is_over(self.paths, self.card_id)
            with Image.open(art) as im:
                w, h = im.size
            return h >= w * 1.4
        except Exception:
            return False

    def _params(self) -> dict:
        art = self.art_var.get() or overframe.ART_AUTO
        subject = self.subject_var.get() or None
        # 单图模式：没单独选出框图时，就把窗内的那张画自己当主体去底出框。
        # 本地图直接用；用游戏原画时借已缓存的 base_art 临时文件。
        # 去底后不透明占比过高 = 背景没抠掉，此时不出框（否则整张图糊满卡面）。
        if subject is None and self.auto_subject_var.get():
            cand = None
            if art not in (overframe.ART_AUTO, overframe.BLANK_ART) and Path(art).is_file():
                cand = art
            elif (art == overframe.ART_AUTO and self._base_path
                  and Path(self._base_path).is_file()):
                cand = self._base_path
            if cand:
                try:
                    if overframe.subject_coverage(cand) <= 0.7:
                        subject = cand
                except Exception:
                    pass
        border = self._border()
        return {
            "art": art,
            "subject": subject,
            "direct": self._art_is_overframe(art),
            "scale": float(self.scale_var.get()) / 100.0,
            "dx": int(self.dx_var.get()),
            "dy": int(self.dy_var.get()),
            # border 是编辑记录/工程文件里的存档键，effect 才是合成用的参数名，
            # preview() 和 split_layers() 只认 effect，少了它就永远是默认边框
            "border": border,
            "effect": border,
            "frame": self._frame(),
            "blank_color": self.blank_color_var.get(),
            # 官方结构：叠图自带完整卡面（名称栏+卡框+效果框），插图窗挖洞。
            # 不做成可选项——关掉会在游戏里露出黑块。
            "keep_frame": True,
        }

    def _load_initial(self):
        paths = self.paths
        card_id = self.card_id
        frame = self._frame()
        need_base = not self.art_var.get()

        def work_art():
            # 卡框按这张卡的卡型自动定（灵摆组用 13~19，连接 18，超量 12…）
            auto_frame = None
            try:
                import cardmeta
                t_self = (cardmeta.load().get(int(card_id)) or {}).get("t")
                if t_self:
                    auto_frame = overframe.frame_for_type(t_self)
            except Exception:
                auto_frame = None
            frame_now = frame if auto_frame is None else auto_frame
            base = None
            if need_base:
                try:
                    base = str(overframe.base_art(paths, card_id, frame_now))
                except Exception:
                    base = None
            # 底图卡：编辑记录里已有就沿用，否则自动挑一张同卡框的普通卡
            donor = int(self.base_card_var.get() or 0)
            if not donor:
                try:
                    donor = overframe.pick_base_card(paths, card_id, frame_now)
                except Exception:
                    donor = 0
            donor_name = ""
            if donor:
                try:
                    import cards as _cards
                    names, _ = _cards.load_game_names()
                    donor_name = (names.get(str(donor)) or {}).get("cn", "")
                except Exception:
                    donor_name = ""
            try:
                game_labels = overframe.game_frame_options(paths)
            except Exception:
                game_labels = []
            pendulum = False
            if self._saved_layout:
                pendulum = self._saved_layout == overframe.LAYOUT_PENDULUM
            else:
                conn = None
                try:
                    import cards as _cards
                    conn = _cards.init_db()
                    rows = _cards.get_card_rows(conn, card_id)
                    # 超框贴图也是竖图（512×1024 / 704×1024），不能当灵摆；
                    # 官方超框（over=1）全部排除后没有普通行，就按普通版式
                    pendulum = any(int(r.get("h") or 0) > int(r.get("w") or 0)
                                   and not r.get("over") for r in rows)
                except Exception:
                    pendulum = False
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
            return base, game_labels, pendulum, auto_frame, donor, donor_name

        def done_art(result, err):
            if not self._alive:
                return
            (base, game_labels, pendulum, auto_frame, donor,
             donor_name) = result if result else (None, [], False, None, 0, "")
            self._pendulum = pendulum
            # 卡框固定跟原卡图：只要查到了卡型就用自动值，忽略旧编辑记录里的型号
            if auto_frame is not None:
                self._frame_no = auto_frame
                self.frame_hint.set("默认按这张卡的原卡卡型自动选，可手动改。")
            elif not self._from_edit and pendulum:
                self._frame_no = overframe.LAYOUT_PENDULUM
                self.frame_hint.set("默认按灵摆版式自动选，可手动改。")
            else:
                # 卡表里没有这张卡：原来静默退回效果怪兽框，陷阱/魔法会被做成错的框
                self.frame_hint.set("卡表里查不到这张卡的类型，卡框可能不对，请手动选择。")
            if game_labels:
                self._game_labels = game_labels
                self._set_frame_labels(game_labels, self._frame_no)
            if base:
                self._base_path = base
            if self.single_layer_var.get():
                self.base_card_text.set("不使用（单层写入）")
            elif donor:
                self._donor_name = donor_name
                self.base_card_var.set(str(donor))
                self.base_card_text.set(f"{donor} {donor_name}".strip())
            else:
                self.base_card_text.set("没找到可用底图卡（需先建立卡图索引）")
            self._update_file_texts()
            if err:
                self.preview.config(image="", text=f"读取卡图失败：{err}")
            self._schedule_preview()

        def work_status():
            return overframe.status(paths, card_id)

        def done_status(result, err):
            if not self._alive:
                return
            self._status = result or {}
            if err:
                self.status_var.set(f"读取卡图状态失败：{err}")
                return
            self._update_status_text()

        self.app.run_bg(work_art, done_art)
        self.app.run_bg(work_status, done_status)

    def _update_status_text(self):
        s = self._status or {}
        if not s.get("exists"):
            self.status_var.set(s.get("error") or "游戏里没有这张卡的卡图")
            return
        size = f"{s.get('width')}×{s.get('height')}"
        kind = "超框图" if s.get("overframe") else "普通卡图"
        reg = " · 已登记超框" if s.get("registered") else ""
        ours = " · 本工具制作过" if s.get("ours") else ""
        self.status_var.set(f"当前卡图：{size}（{kind}）{reg}{ours}")

    # ------------------------------------------------------------------ 选择素材
    def _pick_art(self):
        p = filedialog.askopenfilename(
            parent=self, title="选择卡图背景",
            filetypes=[("图片文件", "*.png *.jpg *.jpeg *.webp *.bmp")])
        if p:
            self.art_var.set(p)
            self._update_file_texts()
            self._schedule_preview()

    def _use_game_art(self):
        frame = self._frame()

        def work():
            return str(overframe.base_art(self.paths, self.card_id, frame))

        def done(result, err):
            if not self._alive:
                return
            if err:
                messagebox.showerror("失败", str(err), parent=self)
                return
            self._base_path = result
            self.art_var.set(result)
            self._update_file_texts()
            self._schedule_preview()

        self.app.run_bg(work, done)

    def _blank_art(self):
        self.art_var.set(overframe.BLANK_ART)
        self._update_file_texts()
        self._schedule_preview()

    def _pick_blank_color(self):
        from tkinter import colorchooser
        rgb, hexcode = colorchooser.askcolor(
            color=self.blank_color_var.get(), parent=self, title="选纯色底色")
        if not hexcode:
            return
        self.blank_color_var.set(hexcode.upper())
        self.swatch.configure(bg=hexcode)
        self._update_file_texts()
        self._schedule_preview()

    def _export_project(self):
        default = f"超框工程_{self.card_id}.zip"
        dest = filedialog.asksaveasfilename(
            parent=self, title="导出卡图工程", defaultextension=".zip",
            initialfile=default, filetypes=[("卡图工程", "*.zip")])
        if not dest:
            return
        try:
            overframe.export_project(self.card_id, self._params(), dest)
        except Exception as e:
            messagebox.showerror("导出失败", str(e), parent=self)
            return
        messagebox.showinfo("导出完成", f"已保存：\n{dest}", parent=self)

    def _import_project(self):
        src = filedialog.askopenfilename(
            parent=self, title="导入卡图工程", filetypes=[("卡图工程", "*.zip")])
        if not src:
            return
        try:
            cid, params = overframe.import_project(src)
        except Exception as e:
            messagebox.showerror("导入失败", f"不是有效的卡图工程：{e}", parent=self)
            return
        if cid and cid != self.card_id:
            if not messagebox.askyesno(
                    "卡号不一致",
                    f"这个工程是卡 {cid} 的，仍要套用到当前卡 {self.card_id}？",
                    parent=self):
                return
        self._apply_params(params)
        messagebox.showinfo("导入完成", "参数已套用，预览已刷新。", parent=self)

    def _clean_cache(self):
        usage = overframe.cache_usage()
        mb = usage["total"] / 1024 / 1024
        detail = (f"游戏卡框 {usage['gameframes']/1024/1024:.1f} MB\n"
                  f"素材副本 {usage['edits']/1024/1024:.1f} MB\n"
                  f"导入素材 {usage['imported']/1024/1024:.1f} MB\n"
                  f"边框素材 {usage.get('borders', 0)/1024/1024:.1f} MB（不清理）\n"
                  f"游戏原图底图 {usage['base']/1024/1024:.1f} MB\n\n"
                  f"合计 {mb:.1f} MB")
        if not messagebox.askyesno(
                "清理素材缓存",
                f"当前缓存占用：\n{detail}\n\n"
                "将删除：过期游戏版本的卡框、没有任何编辑记录引用的素材副本。\n"
                "已保存的工程参数和仍在使用的素材不会被删除。\n\n继续清理？",
                parent=self):
            return
        freed = overframe.clean_cache(self.paths, keep_card=self.card_id)
        messagebox.showinfo(
            "清理完成",
            f"共释放 {freed['freed']/1024/1024:.1f} MB。\n"
            f"（卡框 {freed['gameframes']/1024/1024:.1f} MB，"
            f"素材 {freed['edits']/1024/1024:.1f} MB，"
            f"导入 {freed['imported']/1024/1024:.1f} MB，"
            f"底图 {freed['base']/1024/1024:.1f} MB）",
            parent=self)

    def _apply_params(self, params: dict):
        art = params.get("art")
        self.art_var.set(art if art else overframe.ART_AUTO)
        self.subject_var.set(params.get("subject") or "")
        self.base_card_var.set(str(params.get("base_card") or ""))
        self.single_layer_var.set(bool(params.get("single_layer", True)))
        self.blank_color_var.set(params.get("blank_color") or "#FFFFFF")
        self.swatch.configure(bg=self.blank_color_var.get())
        self.scale_var.set(float(params.get("scale") or 1.0) * 100)
        self.dx_var.set(int(params.get("dx") or 0))
        self.dy_var.set(int(params.get("dy") or 0))
        legacy_border = params.get("border_file")
        if legacy_border:
            overframe.adopt_border(legacy_border)
            self._refresh_border_options()
            self._border_cb.configure(
                values=[lab for lab, _ in self._border_options])
        saved_border = overframe.normalize_border(params.get("border")) or Path(
            str(legacy_border or "")).name
        self.border_var.set(next(
            (lab for lab, name in self._border_options if name == saved_border),
            self._border_options[0][0]))
        self._set_frame_labels(self._game_labels, int(params.get("frame") or 1))

        self._update_file_texts()
        self._schedule_preview()

    def _toggle_auto_subject(self):
        self._update_file_texts()
        self._schedule_preview()

    def _pick_subject(self):
        p = filedialog.askopenfilename(
            parent=self, title="选择主体大图（透明 PNG，或纯色背景的 JPG）",
            filetypes=[("图片（PNG 透明 / JPG 纯色底）", "*.png *.webp *.jpg *.jpeg *.bmp"),
                       ("所有文件", "*.*")])
        if p:
            self.subject_var.set(p)
            self._update_file_texts()
            self._schedule_preview()

    def _clear_subject(self):
        self.subject_var.set("")
        self._update_file_texts()
        self._schedule_preview()

    # ------------------------------------------------------------------ 预览
    def _schedule_preview(self):
        if not self._alive:
            return
        if self._preview_job:
            try:
                self.after_cancel(self._preview_job)
            except Exception:
                pass
        self._preview_job = self.after(50, self._render_preview)

    def _fit_preview(self, img):
        """按预览区实际大小缩放，避免高 DPI 缩放下整卡被窗口裁掉一截。"""
        aw = self.preview.winfo_width()
        ah = self.preview.winfo_height()
        if aw < 60 or ah < 60:
            aw, ah = 380, 540
        # 系统缩放（125%/150%）会把图片按物理像素放大，这里给个保守上限，
        # 宁可留白也不要让整卡被预览区裁掉。
        aw = min(aw, 380)
        ah = min(ah, 560)
        disp = img.copy()
        disp.thumbnail((max(80, aw - 20), max(120, ah - 20)), Image.BILINEAR)
        self._photo = ImageTk.PhotoImage(disp)
        self.preview.config(image=self._photo, text="")
        return disp

    def _on_preview_resize(self, event=None):
        if getattr(self, '_last_img', None) is None:
            return
        if self._pv_job:
            try:
                self.after_cancel(self._pv_job)
            except Exception:
                pass
        self._pv_job = self.after(120, self._refit_preview)

    def _refit_preview(self):
        self._pv_job = None
        if self._alive and getattr(self, '_last_img', None) is not None:
            self._fit_preview(self._last_img)

    def _render_preview(self):
        self._preview_job = None
        if not self._alive:
            return
        params = self._params()
        if not params["art"]:
            self.preview.config(image="", text="正在读取游戏卡图...")
            return
        # 参数没变就不重复合成（滑块 trace 会连续触发多次）
        sig = tuple(sorted((k, str(v)) for k, v in params.items()))
        if sig == self._last_sig:
            return
        try:
            img = overframe.preview(self.paths, self.card_id, fast=True,
                                    layout=self._layout(), **params)
        except Exception as e:
            self.preview.config(image="", text=f"预览失败：{e}")
            self.preview_info.set("")
            return
        self._last_sig = sig
        self._last_img = img
        disp = self._fit_preview(img)
        base = self._base_card()
        # 溢出量是判断「算不算超框」的硬指标：<=0 说明主体还没探出插图窗，
        # 写进去只是一张普通换图（游戏里看不到跨框效果）。
        # 放大不设上限——想盖住卡名栏也允许，只在超出卡面时提示会被裁掉。
        over_px = None
        bleed_txt = ""
        if params["subject"]:
            try:
                sub = overframe.subject_image(params["subject"])
                ax, ay, aw, ah = overframe.art_box(self._layout())
                over_px = overframe.subject_overflow(
                    sub.width, sub.height, aw, ah, params["scale"])
                geo = overframe.subject_bleed(
                    sub.width, sub.height, aw, ah, ax, ay,
                    params["scale"], params["dx"], params["dy"])
                worst = max(geo["bleed"])
                if worst > overframe.OVERFLOW_WARN:
                    bleed_txt = f" · 超出卡面 {worst}px（会被裁掉）"
            except Exception:
                over_px = None
        if params.get("direct"):
            over_txt = " · 整卡直出（素材自带超框排版）"
        elif over_px is None:
            over_txt = " · 无主体（不跨框）"
        elif over_px > 0:
            over_txt = f" · 探出框线 {over_px}px"
        else:
            over_txt = f" · 未探出框线（差 {abs(over_px)}px，调大缩放）"
        self.preview_info.set(
            f"输出 {overframe.CARD_W}×{overframe.CARD_H} · 预览 {disp.width}×{disp.height}"
            f" · 卡框 {self._frame():02d} {overframe.frame_name(self._frame())}"
            + over_txt + bleed_txt
            + (" · 单层写入（不用底图卡）" if self.single_layer_var.get()
               else (f" · 底图卡 {base}" if base else " · 没有可用底图卡（不能写入）")))

    # ------------------------------------------------------------------ 动作
    def _disable(self, busy_text):
        self.apply_btn.config(state=tk.DISABLED)
        self.export_btn.config(state=tk.DISABLED)
        self.restore_btn.config(state=tk.DISABLED)
        self.status_var.set(busy_text)

    def _enable(self):
        self.apply_btn.config(state=tk.NORMAL)
        self.export_btn.config(state=tk.NORMAL)
        self.restore_btn.config(state=tk.NORMAL)

    def _apply(self):
        if not self.app.check_game_closed():
            return
        params = self._params()
        if not params["art"]:
            messagebox.showwarning("提示", "还没有卡图背景。请选择图片或使用游戏原图。", parent=self)
            return
        single = bool(self.single_layer_var.get()) or bool(params.get("direct"))
        base = 0 if single else self._base_card()
        if not single and not base:
            messagebox.showwarning(
                "没有底图卡",
                "没找到可用的底图卡。游戏是用「一张普通卡 + 一层超框叠图」拼出超框卡的，\n"
                "底图卡负责提供插图窗里的画。请先在卡图浏览里建立卡图索引再试。",
                parent=self)
            return
        how = ("单层：本卡贴图自带窗内画面，不写底图卡" if single
               else f"双层：底图卡 {self.base_card_text.get()} 补窗内的画")
        if not messagebox.askyesno(
                "确认制作",
                f"将为 {self.card_id}（{self.card_name}）合成超框卡图并写入游戏，\n"
                f"卡框 {self._frame():02d} {overframe.frame_name(self._frame())}，"
                f"{how}。\n"
                "同时把这张卡登记为超框。原版文件会自动备份。\n\n"
                "游戏正在运行的话请先关闭。确定继续？", parent=self):
            return
        self._disable("正在合成并写入游戏...")
        paths, manifest, card_id = self.paths, self.manifest, self.card_id
        if params["art"] == overframe.BLANK_ART:
            art_name = "空白"
        else:
            art_name = ("游戏原图"
                        if self._base_path
                        and Path(params["art"]).resolve() == Path(self._base_path).resolve()
                        else Path(params["art"]).name)
        sub_name = Path(params["subject"]).name if params["subject"] else ""
        auto_subject = (self.subject_var.get() == "" and params["subject"] is not None)
        if auto_subject:
            sub_name = "（跟随卡图）"

        def work():
            lay = self._layout()
            # 双层：底图卡写插图，本卡只写探出插图窗的叠图
            layers = overframe.split_layers(paths, card_id, layout=lay, **params)
            res = overframe.apply(paths, manifest, card_id, layers["over"],
                                  base_card=base or None,
                                  base_image=None if single else layers["base"])
            res["edit_saved"] = overframe.save_edit(
                card_id, art=params["art"], art_name=art_name,
                subject=self.subject_var.get(), subject_name=sub_name,
                auto_subject=bool(self.auto_subject_var.get()),
                direct=bool(params.get("direct")),
                scale=params["scale"], dx=params["dx"], dy=params["dy"],
                border=params["border"], frame=params["frame"],
                art_rel=res.get("rel", ""), art_rels=res.get("rels"),
                blank_color=params["blank_color"], ids=res.get("ids"),
                layout=lay, base_card=res.get("base_card"),
                base_rels=res.get("base_rels"),
                single_layer=single,
                keep_frame=params["keep_frame"])
            return res

        def done(result, err):
            if not self._alive:
                return
            self._enable()
            if err:
                self.status_var.set(f"写入失败：{err}")
                messagebox.showerror("写入失败", str(err), parent=self)
                return
            self.status_var.set("超框卡图已写入（完全退出游戏再重开才会加载）")
            messagebox.showinfo(
                "完成",
                "超框卡图已写入游戏。\n完全退出游戏后重新启动即可看到效果。",
                parent=self)
            if not result.get("edit_saved"):
                messagebox.showwarning(
                    "编辑记录未保存",
                    "卡图已经写入游戏，但编辑参数没能写进 edits.json。\n"
                    "下次打开这张卡时不会自动带出这次的参数，\n"
                    "仍可在「还原管理」里还原原版卡图。",
                    parent=self)
            # 记住这次制作使用的版式，后续刷新/重开都按它走
            self._saved_layout = self._layout()
            self.app.refresh_status()
            self.app.restore_tab.refresh()
            if self.app.card_tab.conn is not None:
                self.app.card_tab.on_select(None)
                self.app.card_tab.search()
            self._load_initial()

        self.app.run_bg(work, done)

    def _export(self):
        params = self._params()
        if not params["art"]:
            messagebox.showwarning("提示", "还没有卡图背景。请选择图片或使用游戏原图。", parent=self)
            return
        p = filedialog.asksaveasfilename(
            parent=self, defaultextension=".png",
            initialfile=f"{self.card_id}_overframe.png",
            filetypes=[("PNG 图片", "*.png")])
        if not p:
            return
        try:
            img = overframe.preview(self.paths, self.card_id,
                                    layout=self._layout(), **params)
            img.save(p)
        except Exception as e:
            messagebox.showerror("导出失败", str(e), parent=self)
            return
        messagebox.showinfo("完成", f"已导出到：\n{p}", parent=self)

    def _restore(self):
        if not self.app.check_game_closed():
            return
        if not messagebox.askyesno(
                "确认还原",
                f"将把 {self.card_id}（{self.card_name}）的卡图还原为原版，\n"
                "并取消这张卡的超框登记。确定继续？", parent=self):
            return
        self._disable("正在还原...")
        paths, manifest, card_id = self.paths, self.manifest, self.card_id

        def work():
            return overframe.remove(paths, manifest, card_id)

        def done(result, err):
            if not self._alive:
                return
            self._enable()
            if err:
                messagebox.showerror("还原失败", str(err), parent=self)
                return
            if result and not result.get("restored"):
                messagebox.showinfo(
                    "完成",
                    "没有找到这张卡对应的备份（可能已经是原版卡图），\n"
                    "已清理超框登记与编辑记录。", parent=self)
            else:
                messagebox.showinfo("完成", "已还原这张卡的卡图与超框登记。", parent=self)
            self.status_var.set("已还原为原版卡图")
            self.app.refresh_status()
            self.app.restore_tab.refresh()
            if self.app.card_tab.conn is not None:
                self.app.card_tab.on_select(None)
                self.app.card_tab.search()
            self._base_path = None
            self._saved_layout = 0
            self.art_var.set(overframe.BLANK_ART)
            self.subject_var.set("")
            self.base_card_var.set("")
            self._load_initial()

        self.app.run_bg(work, done)

    def _close(self):
        self._alive = False
        try:
            overframe.drop_base(self.card_id)
        except Exception:
            pass
        try:
            self.grab_release()
        except Exception:
            pass
        self.destroy()
