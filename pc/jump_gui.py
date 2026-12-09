# -*- coding: utf-8 -*-
"""
手机画面 + 手动画线（电脑版）

电脑用 adb 抓手机截图显示在视窗里，用滑鼠从小人拉到目标，放开就用蓝牙叫 ESP32 按。
不用相机、不用画边框，任何「跳一跳」类的游戏都能用（不管方块长什么样）。

快捷键：
  空白键 = 按       R = 重新截图       右键 = 清除线
  1 = 跳太远        2 = 刚好           3 = 跳太近         Esc = 停止 AI 自动玩

学习：你每画一条线按一次，都会记下来（pc/data/）。AI 会学小人的样子、跳跃角度和 k/b，
     并在你玩的时候偷偷预测（紫色虚线），跟你画的比较；够准了再打开「AI 自动玩」。
"""
import asyncio
import json
import math
import os
import subprocess
import sys
import queue
import random
import re
import shutil
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import numpy as np
from PIL import Image, ImageTk

import jump_bot as jb
import learn
import stream
import touch
import uploader

FONT = ('Microsoft YaHei UI', 11)
FONT_B = ('Microsoft YaHei UI', 11, 'bold')
BG, PANEL, TEXT, SUB = '#0e0f12', '#1a1c21', '#f3f4f6', '#c0c5cd'
CARD = '#1d2026'


ANGLE_MAX = 2      # 自动加深压下角度最多几度（v6 硬件有弹片和限位，不需要多压）


class App:
    def __init__(self, root):
        self.root = root
        self.cfg = jb.load_config()
        for k, v in {'gui_auto': False, 'gui_proj': True, 'gui_live': False}.items():
            self.cfg.setdefault(k, v)
        self.q = queue.Queue()                      # 背景执行绪 → 介面
        self.loop = asyncio.new_event_loop()        # 蓝牙用的 asyncio 迴圈（在背景执行绪跑）
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.esp = None
        self.connecting = False
        self.ble_retry = 0         # 蓝牙断掉后自动重连试了几次
        self.ble_resume = False    # 重连成功后要不要继续 AI 自动玩
        self.adb = None
        self.stream_lock = threading.Lock()
        self.stream_starts = 0
        self.stream_tried = 0.0
        self.stream_watch = False
        self.touch = None          # touch.TouchMonitor：手机真的认到的触控（每跳记下来）
        self.closing = False
        self.img = None            # 原始截图 (PIL)
        self.photo = None
        self.scale = 1.0           # 画面像素 / 截图像素
        self.line = None           # {'a':(x,y), 'b':(x,y)} 截图像素座标
        self.drag = False
        self.units = 0.0
        self.raw = 0.0
        self.ms = 0
        self.proj_end = None
        self.last = None           # 上一次画线按的 {'ms', 'units'}
        self.last_dir = 0
        self.busy = False          # 正在按 / 等动画
        self.grabbing = False
        self.store = learn.Store()
        self.tpls = learn.build_templates(self.store)
        self.mem = learn.build_target_memory(self.store)   # 目标记忆：AI 不会、你画给它看的方块
        self.pred = None           # AI 对目前画面的预测
        self.cur_rec = None        # 上一次按压的学习纪录（等你按 1/2/3）
        self.auto_fail = 0
        self.pending = None        # 刚按完、等着量落点的那一跳 (jump, rec)
        self.ignored = 0           # 连续几次按压手机没反应（小人没跳）
        self.touch_hist = []       # 最近 AI 按压，手机认到的情况：'ok' / 'none'（没认到）/ 'short'（认到的少 40 ms 以上）
        self.since_angle = 15      # 距离上次自动调角度几跳
        self.touch_lost = []       # 最近 30 跳手机认到的按压比要求的少几 ms（看抖动）
        self.score = None          # 画面上读到的分数
        self.shot_fail = 0         # 连续截图失败次数
        self.awake_old = None      # 手机原本的「接着电源不休眠」设定（结束时还原）
        self.cfg.setdefault('auto_calib', True)
        self.cfg.setdefault('use_stream', True)    # 用 scrcpy 影像串流取得画面（不会像截图那样卡住）
        self.cfg.setdefault('miss_pct', 0)         # AI 自动玩时，故意不跳正中的机率（%）（预设 0：每跳都瞄正中心拿 +5）
        self.cfg.setdefault('miss_amount', 0.6)    # 故意偏离最多到「中心→边缘」距离的几成
        self.cfg.setdefault('target_score', 0)     # 目标分数：AI 自动玩到这个分数就故意失误结束（0 = 不限）
        self.reset_msg = '\n'.join(x for x in (getattr(root, 'update_note', ''), getattr(root, 'restore_note', '')) if x)
        self.cfg['k_foot'] = 0                     # 「小人高度修正」已经拿掉（不稳定）
        if 'x_shift' not in self.cfg:              # 瞄准左右修正：第一次用从以前 Perfect 的那几跳估起始值
            self.cfg['x_shift'] = learn.x_shift_initial(self.store)
        if not learn.sane_calibration(self.cfg):   # 例如之前学坏的 k = 0.30、b = 524，或 k = 1.70、b = −50
            old = (self.cfg.get('k'), self.cfg.get('b'))
            f = learn.fit_land(self.store, cfg=dict(self.cfg, calib_since=0))   # 先试着用以前量到的落点重算
            if f and learn.sane_calibration(f):
                self.cfg.update(k=round(f['k'], 4), b=round(f['b']), k_side=round(f['k_side'], 1),
                                k_small=round(f.get('k_small', 0), 1), foot0=f['foot0'])
                how = f'用之前 {f["n"]} 跳的落点重算'
            else:
                self.cfg.update(k=learn.K_DEFAULT, b=learn.B_DEFAULT, k_side=0, k_small=0, calib_since=time.time())
                how = '重设为预设值，会重新校准'
            self.reset_msg = (f'⚠ 之前的 k = {old[0]}、b = {old[1]} 不合理（学坏了），{how}：'
                              f'k = {self.cfg["k"]}、b = {self.cfg["b"]}')
        jb.save_config(self.cfg)
        self.build()
        self.root.after(50, self.poll)
        self.root.after(100, self.start)

    # ------------------------------------------------------------ 介面
    def build(self):
        r = self.root
        r.title('Servo Press · 手机画面画线')
        r.configure(bg=BG)
        sw, sh = r.winfo_screenwidth(), r.winfo_screenheight()
        self.wide = sw >= 1150                     # 够宽就三栏；太窄就两栏（右边捲动）
        self.max_h = max(400, sh - 140)
        try:
            r.state('zoomed')                      # Windows：一打开就最大化
        except tk.TclError:
            r.geometry(f'{sw}x{max(500, sh - 60)}+0+0')
        r.minsize(900, 560)
        r.grid_rowconfigure(0, weight=1)

        style = ttk.Style(r)
        try:
            style.theme_use('clam')
        except tk.TclError:
            pass
        style.configure('Treeview', background=CARD, fieldbackground=CARD, foreground=TEXT, rowheight=24,
                        font=('Microsoft YaHei UI', 10), borderwidth=0)
        style.configure('Treeview.Heading', background='#30343c', foreground=TEXT, font=('Microsoft YaHei UI', 10, 'bold'),
                        relief='flat')
        style.map('Treeview', background=[('selected', '#3b4250')])

        # ---- 第 1 栏：手机画面（跟着视窗高度放大缩小）
        left = tk.Frame(r, bg=BG)
        left.grid(row=0, column=0, sticky='ns', padx=(8, 4), pady=8)
        self.cv = tk.Canvas(left, bg='#000', highlightthickness=0, width=int(self.max_h / 2.2), height=self.max_h,
                            cursor='crosshair')
        self.cv.pack()
        self.cv.bind('<ButtonPress-1>', self.on_down)
        self.cv.bind('<B1-Motion>', self.on_move)
        self.cv.bind('<ButtonRelease-1>', self.on_up)
        self.cv.bind('<Button-3>', lambda e: self.clear_line())
        self._resize_job = None
        r.bind('<Configure>', self.on_resize)

        # ---- 第 2 栏：操作；第 3 栏：学习 + 设定
        colA = self.scroll_col(r, 1, 380)
        colB = self.scroll_col(r, 2, 440, expand=True) if self.wide else colA
        if not self.wide:
            r.grid_columnconfigure(1, weight=1)

        def btn(parent, text, cmd, bg='#262a31', fg=TEXT, **kw):
            return tk.Button(parent, text=text, command=cmd, bg=bg, fg=fg, activebackground=bg, activeforeground=fg,
                             relief='flat', font=kw.pop('font', FONT_B), padx=10, pady=6, cursor='hand2', **kw)

        def card(parent, title=None):
            f = tk.Frame(parent, bg=CARD, padx=12, pady=10)
            f.pack(fill='x', pady=(0, 10))
            if title:
                tk.Label(f, text=title, font=('Microsoft YaHei UI', 12, 'bold'), bg=CARD, fg=TEXT).pack(anchor='w', pady=(0, 6))
            return f

        # 操作卡
        c = card(colA)
        row = tk.Frame(c, bg=CARD); row.pack(fill='x')
        self.bt = btn(row, '连接蓝牙', self.connect, bg='#3b7cff', fg='#fff')
        self.bt.pack(side='left', fill='x', expand=True)
        btn(row, '⟳ 截图 (R)', self.refresh).pack(side='left', fill='x', expand=True, padx=(6, 0))
        self.ms_lbl = tk.Label(c, text='--', font=('Microsoft YaHei UI', 44, 'bold'), bg=CARD, fg=TEXT)
        self.ms_lbl.pack(anchor='w', pady=(10, 0))
        self.dist_lbl = tk.Label(c, text='用滑鼠从小人拉到目标', font=FONT, bg=CARD, fg=SUB, justify='left')
        self.dist_lbl.pack(anchor='w')
        self.press_btn = btn(c, '按！(空白键)', self.press_line, bg='#3b7cff', fg='#fff',
                             font=('Microsoft YaHei UI', 18, 'bold'))
        self.press_btn.pack(fill='x', pady=(12, 8))
        self.v_play = tk.BooleanVar(value=False)
        self.play_btn = btn(c, '🤖 AI 自动玩 (A)', self.toggle_play_btn, bg='#7b3fe4', fg='#fff',
                            font=('Microsoft YaHei UI', 15, 'bold'))
        self.play_btn.pack(fill='x', pady=(10, 0))
        self.v_play.trace_add('write', lambda *a: self.sync_play_btn())

        # 状态卡
        c = card(colA, '状态')
        self.st = tk.Label(c, text='', font=FONT, bg=CARD, fg=SUB, wraplength=340, justify='left', height=3,
                           anchor='nw')
        self.st.pack(fill='x')
        # 前两则讯息（灰色小字、有时间）：状态跳得很快时还看得到刚才发生什么
        self.st_hist = tk.Label(c, text='', font=('Microsoft YaHei UI', 9), bg=CARD, fg='#8b919b', wraplength=340,
                                justify='left', height=4, anchor='nw')
        self.st_hist.pack(fill='x', pady=(4, 0))
        self.st_log = []           # 最近 3 则：(时间, 讯息, 种类)

        # 选项卡
        c = card(colA, '选项')

        def check(parent, text, key, cmd=None):
            var = tk.BooleanVar(value=bool(self.cfg.get(key)))

            def on():
                self.cfg[key] = var.get(); jb.save_config(self.cfg)
                if cmd: cmd()
            tk.Checkbutton(parent, text=text, variable=var, command=on, font=FONT, bg=CARD, fg=TEXT,
                           selectcolor='#262a31', activebackground=CARD, activeforeground=TEXT,
                           anchor='w').pack(fill='x')
            return var
        self.v_auto = check(c, '画完自动按', 'gui_auto')
        # 这几项一律开着（以前可以关，关掉会影响机器判断）：只算跳跃方向的距离、跳完自动量落点并校准
        self.cfg.update(gui_proj=True, auto_calib=True, gui_live=False)
        self.v_proj = tk.BooleanVar(value=True)
        self.v_live = tk.BooleanVar(value=False)
        self.v_calib = tk.BooleanVar(value=True)
        self.v_stream = check(c, '用影像串流取得画面（下次开启生效）', 'use_stream')
        # v6 硬件（12/8）：笔的压力由弹片 + 笔夹高度决定，压下角度只要让手臂到水平；多压只会顶到限位、让 servo 更吃电
        if self.cfg.get('hw_version') != 6:
            self.cfg.update(hw_version=6, auto_angle=False)
            self.cfg.pop('servo_push_base', None)
        if not self.cfg.get('x_shift_reset_1208b'):
            # 12/8：旧硬件 / 旧画面学到的左右修正（14.2）在 v6 + 夜晚画面会让往左跳偏近、往右跳偏远（重算：+5 94.2% → 96.0%）；
            # 第二局又被「游戏少算蓄力」的短跳推回 17.2 → 再归零（现在这种短跳不会再拿来修左右）
            self.cfg.update(x_shift=0.0, x_shift_reset_1208=True, x_shift_reset_1208b=True)
        self.cfg.setdefault('auto_angle', False)
        self.v_auto_angle = check(c, '自动微调压下角度（v6 硬件不需要，预设关；打开的话最多 +2°）', 'auto_angle')
        self.cfg.setdefault('auto_update', True)
        self.v_update = check(c, '开启时自动更新（从 GitHub 下载新版本）', 'auto_update')
        self.cfg.setdefault('export_all_shots', False)
        self.v_export_all = check(c, '导出全部截图（档案很大；平常不用勾，只带有用的那几跳）', 'export_all_shots')

        # 学习卡
        c = card(colB, '🧠 学习')
        self.learn_lbl = tk.Label(c, text='', font=('Microsoft YaHei UI', 10), bg=CARD, fg=SUB, justify='left',
                                  wraplength=400)
        self.learn_lbl.pack(anchor='w')
        lr = tk.Frame(c, bg=CARD); lr.pack(fill='x', pady=(8, 0))
        btn(lr, '清除学习', self.clear_learn, font=FONT).pack(side='left', padx=6)
        self.export_btn = btn(lr, '📦 导出数据', self.export_data, bg='#2f6f9f', fg='#fff', font=FONT)
        self.export_btn.pack(side='left')
        self.upload_btn = btn(lr, '☁ 自动上传', self.upload_settings, font=FONT)
        self.upload_btn.pack(side='left', padx=6)
        btn(c, '🔧 我调整了装置（换了角度等）', self.device_changed, font=FONT).pack(fill='x', pady=(6, 0))

        # 落点误差图
        c = card(colB, '🎯 落点误差（最近 30 跳，绿 = ±3% 内，黄框 = 故意偏离）')
        self.chart = tk.Canvas(c, bg='#15171b', highlightthickness=0, height=130, width=400)
        self.chart.pack(fill='x')
        self.chart.bind('<Configure>', lambda e: self.draw_chart())

        # 最近跳跃纪录
        c = card(colB, '📋 最近跳跃')
        cols = ('n', 'who', 'dist', 'ms', 'land')
        self.hist = ttk.Treeview(c, columns=cols, show='headings', height=8)
        for col, title, w in zip(cols, ('#', '谁', '距离', 'ms', '分数 · 落点'), (44, 50, 70, 60, 150)):
            self.hist.heading(col, text=title)
            self.hist.column(col, width=w, anchor='center', stretch=True)
        self.hist.tag_configure('good', foreground='#5fe08f')
        self.hist.tag_configure('bad', foreground='#ff7b66')
        self.hist.pack(fill='x')

        # Servo 角度卡
        c = card(colB, '🦾 Servo 角度（拖动时 servo 会跟着转，调好按「保存到板子」）')
        self.ang = {}
        for key, label, default in (('servo_rest', '静止', 0), ('servo_push', '压下', 90)):
            self.cfg.setdefault(key, default)
            f = tk.Frame(c, bg=CARD); f.pack(fill='x', pady=2)
            tk.Label(f, text=label, font=FONT_B, bg=CARD, fg=TEXT, width=4, anchor='w').pack(side='left')
            var = tk.IntVar(value=int(self.cfg[key]))
            btn(f, '−', lambda k=key: self.nudge_angle(k, -1), font=FONT_B, width=2).pack(side='left')
            sc = tk.Scale(f, from_=0, to=180, orient='horizontal', variable=var, showvalue=True, length=200,
                          bg=CARD, fg=TEXT, troughcolor='#30343c', highlightthickness=0, font=FONT,
                          command=lambda v, k=key: self.on_angle(k, int(float(v))))
            sc.pack(side='left', fill='x', expand=True, padx=4)
            btn(f, '＋', lambda k=key: self.nudge_angle(k, 1), font=FONT_B, width=2).pack(side='left')
            self.ang[key] = var
        ar = tk.Frame(c, bg=CARD); ar.pack(fill='x', pady=(6, 0))
        for text, cmd in (('去静止位', lambda: self.live_angle(self.ang['servo_rest'].get())),
                          ('去压下位', lambda: self.live_angle(self.ang['servo_push'].get())),
                          ('试按 300ms', self.try_press)):
            btn(ar, text, cmd, font=FONT).pack(side='left', padx=(0, 6))
        btn(ar, '保存到板子', self.save_angles, bg='#3b7cff', fg='#fff', font=FONT_B).pack(side='left')
        self.ang_lbl = tk.Label(c, text='未连接时显示的是上次保存的值', font=('Microsoft YaHei UI', 9), bg=CARD, fg=SUB)
        self.ang_lbl.pack(anchor='w', pady=(4, 0))
        self._live_busy = False
        self._live_pending = None

        # 设定卡
        c = card(colB, '⚙ 设定')

        def entry(label, key, width=8):
            f = tk.Frame(c, bg=CARD); f.pack(fill='x', pady=2)
            tk.Label(f, text=label, font=FONT, bg=CARD, fg=TEXT, width=12, anchor='w').pack(side='left')
            e = tk.Entry(f, width=width, font=FONT, bg='#0b0c0f', fg=TEXT, insertbackground=TEXT, relief='flat')
            e.insert(0, str(self.cfg[key])); e.pack(side='left')

            def save(_=None):
                try:
                    self.cfg[key] = float(e.get()); jb.save_config(self.cfg); self.recalc()
                    self.status(f'{label} = {self.cfg[key]}')
                except ValueError:
                    e.delete(0, 'end'); e.insert(0, str(self.cfg[key]))
                self.cv.focus_set()
            e.bind('<Return>', save); e.bind('<FocusOut>', save)
            return e
        self.e_wait = entry('按完等几秒', 'wait_after')
        self.e_miss = entry('故意偏离机率 %', 'miss_pct')
        self.e_miss_amt = entry('偏离幅度 0~0.7', 'miss_amount')
        self.e_target = entry('目标分数（0=不限）', 'target_score')
        tk.Label(c, text='AI 自动玩时，大约这个比例的跳会故意不跳正中（只往跳跃方向偏远或偏近，\n'
                         '最多偏到中心→边缘距离的这几成，一定还在平台上）。小平台（宽 < 屏宽 25%）一律瞄正中。',
                 font=('Microsoft YaHei UI', 9), bg=CARD, fg=SUB, justify='left').pack(anchor='w')
        self.info_lbl = tk.Label(c, text='', font=('Microsoft YaHei UI', 10), bg=CARD, fg=SUB, justify='left')
        self.info_lbl.pack(anchor='w', pady=(6, 0))
        tk.Label(c, text='按压时间 = 距离 × k + b（距离：手机屏幕宽 = 1000），k、b 由自动校准管理\n\n'
                         '快捷键：空白键 按 · R 截图 · 右键 清除线 · A AI 自动玩 · Esc 停止',
                 font=('Microsoft YaHei UI', 10), bg=CARD, fg=SUB, justify='left').pack(anchor='w', pady=(8, 0))

        self.show_info()
        self.update_learn()
        r.bind('<KeyPress>', self.on_key)

    def scroll_col(self, r, column, width, expand=False):
        """一栏可以捲动的区域（滑鼠移到上面时，滚轮捲这一栏）。回传里面放东西的 Frame。"""
        outer = tk.Frame(r, bg=BG)
        outer.grid(row=0, column=column, sticky='nsew', padx=4, pady=8)
        if expand:
            r.grid_columnconfigure(column, weight=1)
        cv = tk.Canvas(outer, bg=BG, highlightthickness=0, width=width)
        sb = tk.Scrollbar(outer, orient='vertical', command=cv.yview)
        cv.configure(yscrollcommand=sb.set)
        sb.pack(side='right', fill='y')
        cv.pack(side='left', fill='both', expand=True)
        inner = tk.Frame(cv, bg=BG)
        win = cv.create_window((0, 0), window=inner, anchor='nw')
        inner.bind('<Configure>', lambda e: cv.configure(scrollregion=cv.bbox('all')))
        cv.bind('<Configure>', lambda e: cv.itemconfigure(win, width=e.width))

        def wheel(e):
            d = -1 if (getattr(e, 'num', 0) == 4 or getattr(e, 'delta', 0) > 0) else 1
            if cv.bbox('all') and cv.bbox('all')[3] > cv.winfo_height():
                cv.yview_scroll(d * 2, 'units')
        outer.bind('<Enter>', lambda e: (cv.bind_all('<MouseWheel>', wheel), cv.bind_all('<Button-4>', wheel),
                                         cv.bind_all('<Button-5>', wheel)))
        outer.bind('<Leave>', lambda e: (cv.unbind_all('<MouseWheel>'), cv.unbind_all('<Button-4>'),
                                         cv.unbind_all('<Button-5>')))
        return inner

    def on_resize(self, e):
        if e.widget is not self.root:
            return
        if self._resize_job:
            self.root.after_cancel(self._resize_job)
        self._resize_job = self.root.after(150, self.after_resize)

    def after_resize(self):
        self._resize_job = None
        h = max(300, self.root.winfo_height() - 16)
        if abs(h - self.max_h) > 4:
            self.max_h = h
            if self.img:
                self.render(); self.draw()
            else:
                self.cv.config(height=h, width=int(h / 2.2))

    def draw_chart(self):
        c = self.chart
        c.delete('all')
        W, H = max(50, c.winfo_width()), int(c.cget('height'))
        mid = H / 2
        lim = 12.0                                              # ±12% 画满
        band = 3 / lim * (H / 2 - 8)
        c.create_rectangle(0, mid - band, W, mid + band, fill='#1d3326', outline='')
        c.create_line(0, mid, W, mid, fill='#4a4f58')
        c.create_text(4, 8, text='跳过头 +', anchor='w', fill=SUB, font=('Microsoft YaHei UI', 8))
        c.create_text(4, H - 8, text='不够远 −', anchor='w', fill=SUB, font=('Microsoft YaHei UI', 8))
        rs = [r for r in self.store.recs if r.get('land')][-30:]
        if not rs:
            c.create_text(W / 2, mid, text='还没有落点资料（跳完会自动量）', fill=SUB, font=FONT)
            return
        bw = (W - 70) / 30
        for i, r in enumerate(rs):
            units = max(1.0, r['land']['traveled'] - r['land']['err'])
            pct = (r['land']['err'] - (r.get('aim') or 0)) / units * 100   # 跟「想跳的地方」比
            h = max(-1.0, min(1.0, pct / lim)) * (H / 2 - 8)
            col = '#2fd07a' if abs(pct) < 3 else '#e5a12a' if abs(pct) < 6 else '#ff6b55'
            x = 64 + i * bw
            c.create_rectangle(x, mid, x + bw * 0.7, mid - h, fill=col,
                               outline='#ffd83a' if r.get('aim') else ('#e9a0ff' if r.get('auto') else ''))

    def update_history(self):
        t = self.hist
        t.delete(*t.get_children())
        n = len(self.store.recs)
        for i, r in enumerate(reversed(self.store.recs[-40:])):
            land, tag = '—', ''
            if r.get('land'):
                units = max(1.0, r['land']['traveled'] - r['land']['err'])
                pct = (r['land']['err'] - (r.get('aim') or 0)) / units * 100
                land = f'{pct:+.1f}%' + (' 🎯' if abs(pct) < 2 else '')
                if r.get('aim'):
                    land = f'故意{r["aim"]:+.0f} · ' + land
                tag = 'good' if abs(pct) < 3 else 'bad'
            gain = r.get('score_gain')
            if gain is not None:                         # 游戏自己给的分数最准：+5 = 跳到中心（Perfect）
                land = (f'+{gain} 🎯' if gain >= 5 else f'+{gain}') + ('' if land == '—' else f' · {land}')
                tag = 'good' if gain >= 5 else 'bad'
            if r.get('no_jump'):
                land, tag = '手机没反应', 'bad'
            elif r.get('fell'):
                land, tag = '💥 跌倒', 'bad'
            t.insert('', 'end', values=(n - i, 'AI' if r.get('auto') else '你', f'{r["units"]:.0f}', r['ms'], land),
                     tags=(tag,))

    def status(self, t, kind=''):
        """状态栏：最新一则用颜色显示，下面灰色小字留着前两则（附时间）。连续重复的讯息只更新、不占位置。"""
        now = time.strftime('%H:%M:%S')
        log = self.st_log
        if log and log[-1][1] == t:
            log[-1] = (now, t, kind)
        else:
            log.append((now, t, kind))
            del log[:-3]
        self.st.config(text=t, fg={'ok': '#5fe08f', 'warn': '#ffc14d', 'err': '#ff7b66'}.get(kind, SUB))
        older = [f'{ts}  {msg.splitlines()[0][:90]}' for ts, msg, _ in reversed(log[:-1])]
        self.st_hist.config(text='\n'.join(older))

    def show_info(self):
        """目前的按压公式（只显示，不能手动改：由自动校准管理）。"""
        extra = []
        if self.cfg.get('k_side'):
            extra.append(f'右上 {self.cfg["k_side"]:+.0f} ms')
        if self.cfg.get('k_small'):
            extra.append(f'从小平台起跳 {self.cfg["k_small"]:+.0f} ms')
        if self.cfg.get('x_shift'):
            extra.append(f'瞄准往{"右" if self.cfg["x_shift"] > 0 else "左"}挪 {abs(self.cfg["x_shift"]):.0f}')
        if self.cfg.get('k_foot'):
            extra.append(f'高度修正 {self.cfg["k_foot"]:+.0f}')
        self.info_lbl.config(text=f'目前：k = {self.cfg["k"]}，b = {self.cfg["b"]} ms'
                                  + (f'（{"，".join(extra)}）' if extra else ''), fg=TEXT)

    def on_key(self, e):
        if isinstance(self.root.focus_get(), tk.Entry):
            return
        k = e.keysym.lower()
        if k == 'space': self.press_line()
        elif k == 'r': self.refresh()
        elif k == 'a':
            self.toggle_play_btn()
        elif k == 'escape' and self.v_play.get():
            self.v_play.set(False); self.status('⏸ AI 自动玩已停止', 'warn')

    # ------------------------------------------------------------ 背景工作
    def bg(self, fn, done):
        def run():
            try:
                res, err = fn(), None
            except Exception as ex:  # noqa: BLE001
                res, err = None, ex
            self.q.put(lambda: done(res, err))
        threading.Thread(target=run, daemon=True).start()

    def bg_async(self, coro, done):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)

        def cb(f):
            err = f.exception()
            self.q.put(lambda: done(None if err else f.result(), err))
        fut.add_done_callback(cb)

    def poll(self):
        while not self.q.empty():
            try:
                self.q.get_nowait()()
            except Exception as ex:  # noqa: BLE001
                self.status(f'错误：{ex}', 'err')
        self.root.after(40, self.poll)

    # ------------------------------------------------------------ adb / 截图
    def start(self):
        self.adb = jb.find_adb(self.cfg)
        if not self.adb:
            messagebox.showerror('找不到 adb', '找不到 adb.exe。\n请下载 SDK Platform-Tools 解压到 C:\\platform-tools，'
                                 '或在 jump_config.json 的 "adb" 写完整路径。')
            return
        self.checked = False
        if not self.stream_watch:
            # 背景重连一开程式就启动，不管第一次有没有找到手机（12/9 23:16：开程式时手机刚好没连上，
            # 串流、触控纪录、温度整局都没开，一直用截图，每跳 6 秒）
            self.stream_watch = True
            threading.Thread(target=self.stream_watchdog, daemon=True).start()

        def check():
            try:
                err = jb.check_device(self.adb)
                if not err:
                    self.awake_old = jb.keep_awake(self.adb)   # 接着 USB 时手机不休眠（暗掉时截图常卡住）
                    self.start_stream()
                    self.start_touch()
                    if not (jb.STREAM and jb.STREAM.alive):
                        jb.pick_screencap_mode(self.adb)   # 没有串流：测一下哪种截图方式比较快
                return err
            finally:
                self.checked = True                    # 背景重连这时才开始接手
        self.bg(check, self.after_check)
        self.live_tick()

    def after_check(self, err_msg, err):
        if err or err_msg:
            self.status(str(err or err_msg), 'err'); return
        self.refresh()
        src = getattr(self, 'source_info', '') or f'截图（{jb.SCREENCAP_INFO}）'
        self.status(self.reset_msg or f'画面来源：{src}', 'warn' if self.reset_msg else 'ok')

    def start_stream(self):
        """开影像串流（背景执行绪里呼叫）。失败就用原本的截图方式。"""
        if not self.stream_watch:
            # 背景重连一开始就启动（12/8：开程式时手机还没接好、第一次失败，以前就再也不重试，
            # 整晚都用慢的截图、触控纪录和温度也没读，两次按压隔 5.4 秒、跳太近变多）
            self.stream_watch = True
            threading.Thread(target=self.stream_watchdog, daemon=True).start()
        if not self.cfg.get('use_stream', True):
            self.source_info = '截图（影像串流已关闭）'
            return
        with self.stream_lock:
            old = jb.STREAM
            if old is not None:
                old.stop()                           # 旧的手机端小程序、port 转发都关掉再重开
            t0 = time.time()
            st = stream.ScrcpyStream(self.adb)
            ok, msg = st.start()
            if ok:
                jb.STREAM = st
                self.source_info = msg
            else:
                jb.STREAM = None
                self.source_info = f'截图（影像串流没开成：{msg}）'
            self.stream_starts += 1
            self.store.event('stream', ok=ok, msg=msg[:300], sec=round(time.time() - t0, 1), n=self.stream_starts)
            self.stream_tried = time.time()

    def start_touch(self):
        """开始读手机的触控事件（背景执行绪里呼叫）。读不到也没关系。"""
        if self.touch is not None:
            self.touch.stop()
        self.touch = touch.TouchMonitor(self.adb)
        ok = self.touch.start()
        self.touch_tried = time.time()
        self.store.event('touch_monitor', ok=ok, err=self.touch.error[:200])

    def stream_watchdog(self):
        """串流一断就马上在背景重开（不用等下一次截图才发现）。连续失败才慢慢拉长间隔。
        出错也不能停（以前一个例外就整个停掉，之后再也不重连）：记下来，等一下继续。"""
        self._wd_fails = 0
        while not self.closing:
            time.sleep(0.5)
            if not getattr(self, 'checked', True) or not self.adb:
                continue                                 # 开程式的检查还没做完：先不要跟它抢
            try:
                self._watch_once()
            except Exception as e:  # noqa: BLE001
                self.store.event('watchdog_err', err=repr(e)[:300])
                time.sleep(5)

    def _watch_once(self):
        if time.time() - getattr(self, 'temp_t', 0) > 60:   # 每分钟读一次手机温度
            self.temp_t = time.time()
            self.phone_t, self.phone_thermal = jb.phone_temp(self.adb)
        if (self.touch is None or not self.touch.alive) and time.time() - getattr(self, 'touch_tried', 0) > 20:
            self.start_touch()                       # 读触控的 adb 断了 / 开程式时没开成：重开
        if not self.cfg.get('use_stream', True):
            return                                   # 串流关掉了：只顾触控纪录和温度
        st = jb.STREAM
        if st is not None and st.alive:
            self._wd_fails = 0
            self.stream_alive_t = time.time()
            return
        if self.closing:
            return
        if st is not None and not getattr(st, 'reported', False):
            st.reported = True
            self.store.event('stream_lost', err=st.describe_error()[:300], frames=st.frames)
            self.q.put(lambda: self.status('影像串流断了，背景重新连接中…（这一跳先用截图）', 'warn'))
        wait = min(30, 2 * self._wd_fails)           # 0, 2, 4 … 最多 30 秒试一次
        if time.time() - self.stream_tried < wait:
            return
        self.start_stream()
        if jb.STREAM is not None and jb.STREAM.alive:
            self._wd_fails = 0
            if self.awake_old is None:               # 开程式时没找到手机：现在补设「接着 USB 不休眠」
                self.awake_old = jb.keep_awake(self.adb)
            self.q.put(lambda: self.status(f'影像串流连上了（{self.source_info}）', 'ok'))
            self.q.put(self.update_learn)
        else:
            self._wd_fails += 1
            if self._wd_fails in (1, 5) or self._wd_fails % 20 == 0:
                self.q.put(lambda: self.status('⚠ 没有影像串流：现在用截图（比较慢、比较不准）。检查手机 USB 线，程式会自动重连', 'warn'))

    def grab_stable(self, tries=8):
        """等画面停下来（镜头还在移动时，跳跃方向会是歪的）：连拍两张差不多才算。"""
        t0 = time.time()
        st = jb.STREAM
        if st is not None and st.alive:
            im = st.wait_stable()                    # 连续看画面，停下来就马上拿
            if im is not None:
                self.log_grab(t0, 'stream')
                return im
        if time.time() - getattr(self, 'stream_alive_t', 0) < 30:   # 串流刚断：背景正在重开，等它一下（通常几秒）比截图快
            t1 = time.time()
            while time.time() - t1 < 6 and not (jb.STREAM is not None and jb.STREAM.alive):
                time.sleep(0.1)
            st = jb.STREAM
            if st is not None and st.alive:
                im = st.wait_stable()
                if im is not None:
                    self.log_grab(t0, 'stream_restarted')
                    return im
        def small(im):
            return np.asarray(im.convert('L').resize((60, 132)), dtype=np.float32)
        a = jb.screenshot(self.adb)
        for _ in range(tries):
            if time.time() - t0 > 12:                # 截图很慢时不要一直等，拿最后一张
                break
            time.sleep(0.25)
            b = jb.screenshot(self.adb)
            if float(np.abs(small(a) - small(b)).mean()) < 3.0:   # 雪花在飘只会差一点点
                self.log_grab(t0, 'screencap')
                return b
            a = b
        self.log_grab(t0, 'screencap_unstable')
        return a

    def log_grab(self, t0, how):
        sec = time.time() - t0
        if sec > 3 or how != 'stream':
            self.store.event('grab', how=how, sec=round(sec, 1))

    def refresh(self, stable=False):
        if stable and self.adb and not self.grabbing:
            self.grabbing = True
            self.bg(self.grab_stable, self.after_shot)
            return
        if not self.adb or self.grabbing:
            return
        self.grabbing = True
        self.bg(lambda: jb.screenshot(self.adb), self.after_shot)

    def after_shot(self, im, err):
        self.grabbing = False
        if err:
            self.shot_fail += 1
            self.status(f'截图失败：{err}', 'err')
            self.store.event('screenshot_fail', err=str(err)[:200], n=self.shot_fail)
            if self.v_play.get():                    # AI 自动玩：等一下再试，连续失败才停
                if self.shot_fail <= 3:
                    self.status(f'截图失败，{2 * self.shot_fail} 秒后再试（第 {self.shot_fail} 次）：{err}', 'warn')
                    self.root.after(2000 * self.shot_fail, lambda: self.refresh(stable=True))
                else:
                    self.v_play.set(False)
                    self.status(f'⏸ 截图一直失败，AI 停下来了：{err}', 'err')
            return
        self.shot_fail = 0
        self.img = im
        self.img_t = time.time()
        self.pred = None
        self.predict_async()                         # 先开始算（背景执行绪），再更新画面显示：省一点时间
        self.render()
        self.draw()

    def render(self):
        im = self.img
        w, h = im.size
        self.scale = min(self.max_h / h, 1.0)
        disp = im.resize((max(1, int(w * self.scale)), max(1, int(h * self.scale))), Image.LANCZOS)
        self.photo = ImageTk.PhotoImage(disp)
        self.cv.config(width=disp.width, height=disp.height)
        self.cv.delete('img')
        self.cv.create_image(0, 0, anchor='nw', image=self.photo, tags='img')
        self.cv.tag_lower('img')

    def live_tick(self):
        if self.v_live.get() and not self.drag and not self.busy:
            self.refresh()
        self.root.after(1500, self.live_tick)

    # ------------------------------------------------------------ 画线
    def to_img(self, e):
        return (e.x / self.scale, e.y / self.scale)

    def on_down(self, e):
        if not self.img:
            return
        self.drag = True
        self.prev = self.line
        p = self.to_img(e)
        self.line = {'a': p, 'b': p}
        self.recalc()

    def on_move(self, e):
        if self.drag:
            self.line['b'] = self.to_img(e)
            self.recalc()

    def on_up(self, e):
        if not self.drag:
            return
        self.drag = False
        self.line['b'] = self.to_img(e)
        self.recalc()
        if self.units < 5:                     # 只是点一下：保留原来的线
            self.line = self.prev
            self.recalc()
            return
        if self.v_auto.get():
            self.press_line()

    def clear_line(self):
        self.line = None
        self.recalc()

    def recalc(self):
        self.proj_end = None
        if not self.line or not self.img:
            self.units = self.raw = 0; self.ms = 0
        else:
            W = self.img.size[0]
            (ax, ay), (bx, by) = self.line['a'], self.line['b']
            dx, dy = bx - ax, by - ay
            self.raw = math.hypot(dx, dy) * 1000 / W
            self.units = self.raw
            if self.v_proj.get() and self.raw > 0:
                t = math.radians(self.cfg['jump_angle_deg'])
                best = None
                for ux, uy, name in ((math.cos(t), -math.sin(t), '右上'), (-math.cos(t), -math.sin(t), '左上')):
                    dot = dx * ux + dy * uy
                    if best is None or abs(dot) > abs(best[0]):
                        best = (dot, ux, uy, name)
                dot, ux, uy, name = best
                self.units = abs(dot) * 1000 / W
                self.proj_end = (ax + ux * dot, ay + uy * dot, name)
            side = 1.0 if bx > ax else -1.0
            cw = (self.pred or {}).get('cur_width')
            self.ms = learn.ms_for(self.units, side, ay / W, self.cfg, cw)
        if self.units:
            self.ms_lbl.config(text=f'{self.ms} ms')
            if self.proj_end:
                self.dist_lbl.config(text=f'沿{self.proj_end[2]} {self.units:.0f}（原 {self.raw:.0f}，屏宽 = 1000）')
            else:
                self.dist_lbl.config(text=f'距离 {self.units:.0f}（屏宽 = 1000）')
        else:
            self.ms_lbl.config(text='--')
            self.dist_lbl.config(text='用滑鼠从小人拉到目标')
        self.draw()

    def draw(self):
        c, s = self.cv, self.scale
        c.delete('ov')
        p = self.pred
        if p and 'center' in p and self.img:
            W = self.img.size[0]
            F = (p['foot'][0] * W * s, p['foot'][1] * W * s)
            C = (p['center'][0] * W * s, p['center'][1] * W * s)
            c.create_line(*F, *C, fill='#e9a0ff', width=3, dash=(6, 4), tags='ov')
            for (x, y) in (F, C):
                c.create_oval(x - 6, y - 6, x + 6, y + 6, outline='#e9a0ff', width=3, tags='ov')
            c.create_text(C[0], C[1] - 18, text=f'AI{"（记忆）" if p.get("method") == "memory" else ""} {p["ms"]} ms',
                          fill='#e9a0ff',
                          font=('Microsoft YaHei UI', 11, 'bold'), tags='ov')
        if not self.line:
            return
        (ax, ay), (bx, by) = self.line['a'], self.line['b']
        A, B = (ax * s, ay * s), (bx * s, by * s)
        c.create_line(*A, *B, fill='#000', width=7, capstyle='round', tags='ov')
        c.create_line(*A, *B, fill='#ffd83a', width=4, capstyle='round', tags='ov')
        if self.proj_end:
            P = (self.proj_end[0] * s, self.proj_end[1] * s)
            c.create_line(*A, *P, fill='#33d6ff', width=3, dash=(8, 6), tags='ov')
            c.create_oval(P[0] - 5, P[1] - 5, P[0] + 5, P[1] + 5, fill='#33d6ff', outline='#000', tags='ov')
        for (x, y), col in ((A, '#2fd07a'), (B, '#ff5a4a')):
            c.create_oval(x - 7, y - 7, x + 7, y + 7, fill=col, outline='#fff', width=2, tags='ov')
        if self.units:
            mx, my = (A[0] + B[0]) / 2, (A[1] + B[1]) / 2 - 18
            t = c.create_text(mx, my, text=f'{self.ms} ms', fill='#ffd83a', font=('Microsoft YaHei UI', 13, 'bold'),
                              tags='ov')
            x0, y0, x1, y1 = c.bbox(t)
            r = c.create_rectangle(x0 - 6, y0 - 2, x1 + 6, y1 + 2, fill='#000', outline='', tags='ov')
            c.tag_lower(r, t)

    # ------------------------------------------------------------ 蓝牙 / 按
    def connect(self):
        if self.esp or self.connecting:
            return
        self.connecting = True
        self.bt.config(text='搜索中…', state='disabled')
        self.status('搜索 ESP32 中…（ESP32 同时只能连一个装置，其他手机或电脑连着要先断开）'
                    + (f'（自动重连第 {self.ble_retry} 次）' if self.ble_retry else ''))
        esp = jb.Esp(self.cfg)
        self.bg_async(esp.connect(), lambda _, err: self.after_connect(esp, err))

    def after_connect(self, esp, err):
        self.connecting = False
        if err:
            self.bt.config(text='连接蓝牙', bg='#3b7cff', state='normal')
            self.bg_async(esp.close(), lambda *_: None)          # 连到一半失败：确定放掉，ESP32 才能再被连
            if self.ble_retry and self.ble_retry < 8 and not self.closing:
                wait = min(10, 2 + self.ble_retry)       # 3、4、5…最多 10 秒（ESP32 重开机要几秒）
                self.ble_retry += 1
                self.status(f'重新连接失败：{err}，{wait} 秒后再试（第 {self.ble_retry} 次）', 'warn')
                self.root.after(wait * 1000, self.connect)
                return
            if self.ble_retry:
                self.store.event('ble_reconnect', ok=False, err=str(err)[:200])
            self.ble_retry, self.ble_resume = 0, False
            self.status(f'连接失败：{err}', 'err'); return
        self.esp = esp
        self.bt.config(text='🔗 已连接', bg='#1fa955', state='normal')
        esp.on_angles = lambda r, p: self.q.put(lambda: self.got_angles(r, p))   # 蓝牙执行绪 → 介面
        esp.on_lost = lambda info=None: self.q.put(lambda: self.ble_lost(esp, '蓝牙断开', info))
        esp.on_msg = lambda m: self.q.put(lambda: self.store.event('esp_msg', msg=m[:200]))   # 韧体之后加的讯息（开机原因…）
        self.bg_async(esp.send('G'), lambda _, err: None)                      # 读板子上的角度
        if self.ble_retry:
            down = round(time.time() - getattr(self, 'ble_lost_t', time.time()), 1)
            self.store.event('ble_reconnect', ok=True, tries=self.ble_retry, down_s=down)
        resume, self.ble_retry, self.ble_resume = self.ble_resume, 0, False
        if resume and not self.v_play.get():
            self.status('蓝牙重新连上了 ✓ 继续 AI 自动玩', 'ok')
            self.v_play.set(True)
            self.auto_fail = 0
            self.refresh(stable=True)                   # 重新看一次画面 → 预测完会接着跳
        else:
            self.status('已连接 ESP32 ✓', 'ok')

    def ble_lost(self, esp, why, info=None):
        """蓝牙断了（ESP32 没电、太远、被干扰…）：自动重连；AI 正在玩的话，连上后继续。
        info：断线时是不是正在按压、离按下几 ms —— 总是在按压的那一刻断、又很快连回来，
        多半是 servo 电流太大让 ESP32 电压不够重开机（不是程式的问题）。"""
        if esp is not self.esp:
            return                                       # 已经处理过（或是旧的连线）
        self.esp = None
        self.ble_lost_t = time.time()
        self.bg_async(esp.close(), lambda *_: None)      # 放掉旧连线，不然 ESP32 可能一直以为还连着
        playing = self.v_play.get()
        self.store.event('ble_lost', why=str(why)[:200], playing=playing, **(info or {}))
        if playing:
            self.v_play.set(False)
        self.bt.config(text='连接蓝牙', bg='#3b7cff', state='normal')
        if self.closing:
            return
        self.ble_resume = playing
        self.ble_retry = 1
        self.status(f'⚠ {why}，自动重新连接中…' + ('（连上后继续 AI 自动玩）' if playing else ''), 'warn')
        self.root.after(1000, self.connect)

    # ------------------------------------------------------------ Servo 角度
    def got_angles(self, r, p):
        self._setting_angles = True                  # 程式更新滑杆：不要让 servo 跟着转（不然会停在压下位）
        try:
            for key, v in (('servo_rest', r), ('servo_push', p)):
                self.ang[key].set(v); self.cfg[key] = v
            self.root.update_idletasks()
        finally:
            self.root.after(50, lambda: setattr(self, '_setting_angles', False))
        jb.save_config(self.cfg)
        self.ang_lbl.config(text=f'板子上的设定：静止 {r}°，压下 {p}°')

    def on_angle(self, key, v):
        if getattr(self, '_setting_angles', False):
            return
        self.cfg[key] = v
        jb.save_config(self.cfg)
        self.live_angle(v)

    def nudge_angle(self, key, d):
        v = max(0, min(180, self.ang[key].get() + d))
        self.ang[key].set(v)
        self.on_angle(key, v)

    def live_angle(self, v):
        """拖动时让 servo 跟着转（M<角度>）。蓝牙一次只能送一个，忙的时候只留最新的值。"""
        if not self.esp:
            return
        if self._live_busy:
            self._live_pending = v; return
        self._live_busy = True

        def done(_, err):
            self._live_busy = False
            if self._live_pending is not None:
                n, self._live_pending = self._live_pending, None
                self.live_angle(n)
        self.bg_async(self.esp.send(f'M{int(v)}'), done)

    def maybe_adjust_angle(self, rec):
        """触控笔常常没被手机认到（或认到的时间短很多）：压下角度自动加深 1°（最多比你设的多 4°）。
        只会加深、每次至少隔 15 跳；你自己按「保存到板子」后，以你的角度重新算起。"""
        if not rec.get('auto') or not self.esp:
            return
        t = rec['touch']
        lost = t.get('touch_ms', rec['ms']) - rec['ms']          # 手机认到的比要求的少多少（负的 = 少）
        self.touch_hist.append('none' if t.get('no_touch') else 'severe' if lost < -100 else 'short' if lost < -40 else 'ok')
        del self.touch_hist[:-15]
        self.since_angle += 1
        none, severe = self.touch_hist.count('none'), self.touch_hist.count('severe')
        short = self.touch_hist.count('short') + severe
        # 按到一半断掉（少 100 ms 以上）会直接跌倒：没认到 + 认到很短的合计 3 次，或严重的 2 次，就加深
        bad = none + short >= 3 or none + severe >= 2
        # 按压时间抖动：压得深一点，手机认到的时间比较稳（11/20：96° 偏短那侧抖 17 ms、98° 只有 10 ms）。
        # 最近 30 跳「中位数 - 第 10 百分位」超过 12 ms，也加深 1°（这个条件每次至少隔 30 跳）
        self.touch_lost.append(lost if 'touch_ms' in t else None)
        del self.touch_lost[:-30]
        vals = sorted(v for v in self.touch_lost if v is not None)
        jitter = (vals[len(vals) // 2] - vals[len(vals) // 10]) if len(vals) >= 25 else 0
        shaky = jitter > 12 and self.since_angle >= 30
        if not self.cfg.get('auto_angle', True) or self.since_angle < 15 or not (bad or shaky):
            return
        rest, push = int(self.cfg.get('servo_rest', 0)), int(self.cfg.get('servo_push', 90))
        base = int(self.cfg.setdefault('servo_push_base', push))
        new = push + (1 if push >= rest else -1)        # 往「压下」的方向多 1°
        why = (f'最近 15 跳手机没认到 {none} 次、认到的少 40 ms 以上 {short} 次' if bad
               else f'按压时间抖动 {jitter:.0f} ms（压深一点会比较稳）')
        if abs(new - base) > ANGLE_MAX:
            self.status(f'⚠ {why}，压下角度已经自动加深 {ANGLE_MAX}°，还是不稳：请检查触控笔金属有没有接 ESP32 GND、笔夹高度和 servo 电源', 'warn')
            self.since_angle = 0
            return
        self.cfg['servo_push'] = new
        jb.save_config(self.cfg)
        self._setting_angles = True                     # 改滑杆时不要让 servo 跟着动
        try:
            self.ang['servo_push'].set(new)
        finally:
            self.root.after(50, lambda: setattr(self, '_setting_angles', False))
        self.bg_async(self.esp.send(f'A{rest},{new}'), lambda *_: None)
        self.store.event('auto_angle', old=push, new=new, base=base, none=none, short=short, jitter=round(jitter, 1))
        self.ang_lbl.config(text=f'自动调整：压下 {push}° → {new}°（你设的是 {base}°）')
        self.status(f'🦾 {why}：压下角度自动加深 1°（{push}° → {new}°）', 'warn')
        self.touch_hist, self.touch_lost, self.since_angle = [], [], 0

    def save_angles(self, then=None):
        if not self.esp:
            self.status('还没连接蓝牙', 'warn'); return
        r, p = self.ang['servo_rest'].get(), self.ang['servo_push'].get()
        old = (self.cfg.get('saved_rest'), self.cfg.get('saved_push'))
        self.cfg['servo_push_base'] = p                 # 你自己设的角度：自动调整以这个为基准
        self.cfg.update(saved_rest=r, saved_push=p)
        # 角度一次改 5° 以上：多半是换了硬件 / 重新装过（例如 v6 手臂倒过来装）→ 自动当作「我调整了装置」，用新的资料重新校准
        big = None in old or abs(r - old[0]) >= 5 or abs(p - old[1]) >= 5     # 第一次保存（例如刚换 v6 硬件）也算

        def done(_, err):
            if err:
                self.status(f'保存角度失败：{err}', 'err'); return
            self.ang_lbl.config(text=f'已保存到板子：静止 {r}°，压下 {p}°')
            self.store.event('servo_angles', rest=r, push=p)
            if big:
                self.device_changed()
                self.status(f'角度已保存到板子 ✓（静止 {r}°，压下 {p}°）。角度改了很多，已自动重新校准', 'ok')
            else:
                self.status(f'角度已保存到板子 ✓（静止 {r}°，压下 {p}°）。换了角度记得按「🔧 我调整了装置」', 'ok')
            if then:
                then()
        self.bg_async(self.esp.send(f'A{r},{p}'), done)

    def try_press(self):
        """先存角度再试按 300ms，确保用的是现在的角度。"""
        if not self.esp:
            self.status('还没连接蓝牙', 'warn'); return
        self.save_angles(then=lambda: self.bg_async(self.esp.press(300), lambda _, err: self.status(
            '试按 300ms ✓' if not err else f'试按失败：{err}', 'ok' if not err else 'err')))

    def press_line(self):
        if not self.units:
            self.status('先用滑鼠从小人拉到目标', 'warn'); return
        if self.press(self.ms):
            self.last = {'ms': self.ms, 'units': self.units}
            p = self.pred if self.pred and 'units' in self.pred else None
            self.cur_rec = self.store.add(self.img, self.line['a'], self.line['b'], self.units, self.ms, pred=p,
                                          extra=self.press_extra())
            self.pending = (self.make_jump(self.line['a'], self.line['b'], self.units), self.cur_rec)
            self.tpls = learn.build_templates(self.store)     # 学新的小人样子
            n_mem = len(self.mem)
            self.mem = learn.build_target_memory(self.store)  # AI 不会的方块记下来
            if len(self.mem) > n_mem:
                self.store.event('memory_add', n=len(self.mem))
            self.update_learn()

    def press_extra(self):
        """每一跳额外记下来的东西（导出后用来重新校准）。"""
        st = jb.STREAM
        self.press_frames0 = (st.frames, time.time()) if st is not None and st.alive else None
        return {'k_used': self.cfg['k'], 'b_used': self.cfg['b'], 'x_shift_used': self.cfg.get('x_shift', 0),
                'push': self.cfg.get('servo_push'), 'temp': getattr(self, 'phone_t', None),
                'thermal': getattr(self, 'phone_thermal', None),
                't_press': round(time.time(), 3),
                'proj': bool(self.cfg.get('gui_proj')), 'angle': self.cfg.get('jump_angle_deg'), 'score': self.score}

    def make_jump(self, a, b, units):
        """这一跳原本要跳的方向和距离。AI 有量到目标、而且跟你画的终点差不多时，用 AI 量的（比较精确）。"""
        W = self.img.size[0]
        p = self.pred
        if p and 'center' in p:
            pc = (p['center'][0] * W, p['center'][1] * W)
            if math.hypot(pc[0] - b[0], pc[1] - b[1]) < 0.06 * W:
                a, b, units = (p['foot'][0] * W, p['foot'][1] * W), pc, p['raw_units']
        dx, dy = b[0] - a[0], b[1] - a[1]
        n = math.hypot(dx, dy) or 1.0
        width = (p or {}).get('width') if p and 'center' in p else None
        return {'dir': (dx / n, dy / n), 'units': units, 'width': width,
                'before': learn.scene_small(self.img)}             # 按之前的画面：用来判断「手机有没有反应」

    def press(self, ms, wake=False):
        """wake=True：按之前先叫 servo 停在静止角度（M 指令，不会碰到屏幕），看能不能避免「隔太久第一下按得慢」。"""
        if self.busy:
            self.status('上一次还在按 / 等动画，稍等', 'warn'); return False
        if not self.esp:
            self.status('还没连接蓝牙（按「连接蓝牙」）', 'warn'); return False
        self.busy = True
        self.press_btn.config(state='disabled')
        self.status(f'按 {ms} ms…')
        esp = self.esp
        rest = int(self.cfg.get('servo_rest', 0))

        async def go():
            if wake:
                await esp.send(f'M{rest}')
                await asyncio.sleep(0.12)
            return await esp.press(ms)
        self.bg_async(go(), lambda acked, err: self.after_press(ms, err, acked, esp))
        return True

    def after_press(self, ms, err, acked=True, esp=None):
        if err:
            self.busy = False; self.press_btn.config(state='normal')
            self.pending = None                               # 没按成：不要拿下一张画面量这一跳的落点
            self.ble_lost(esp or self.esp, f'按压失败（{err}）', {'during_press': True})
            return
        self.last_done = time.time()
        st, f0 = jb.STREAM, getattr(self, 'press_frames0', None)
        if f0 and st is not None and self.cur_rec is not None and self.cur_rec.get('ms') == ms:
            # 按压期间串流收到几帧（游戏卡顿时画面帧数会掉）：看「这一跳按的时候手机有没有卡」
            self.cur_rec['press_fps'] = round((st.frames - f0[0]) / max(0.2, time.time() - f0[1]), 1)
        if self.cur_rec is not None and self.cur_rec.get('ms') == ms:
            if acked:
                self.cur_rec['t_done'] = round(time.time(), 3)  # ESP 回报按完的时间
            else:
                self.cur_rec['no_ack'] = True
        if not acked:                                     # ESP 没回「按完」：可能没收到指令，记下来方便查
            self.store.event('press_no_ack', ms=ms)
        self.status(f'已按 {ms} ms ✓ 等画面停下来量落点…', 'ok')

        def done():
            self.busy = False; self.press_btn.config(state='normal')
            self.line = None; self.recalc(); self.refresh(stable=True)   # 等镜头停下来再截图（才能量落点）

        st = jb.STREAM
        if self.cfg.get('fast_wait', True) and st is not None and st.alive and not self.grabbing:
            # 有串流：看着画面，这一跳的动画（约 0.5 秒）一结束就量，不用固定等 wait_after 秒
            t_rel = time.time()
            self.grabbing = True

            def got(im, err):
                self.busy = False; self.press_btn.config(state='normal')
                self.line = None; self.recalc()
                if im is None or err:                   # 串流刚好断了：照旧的方式（截图）
                    self.grabbing = False
                    self.refresh(stable=True)
                    return
                if self.cur_rec is not None and self.cur_rec.get('ms') == ms:
                    self.cur_rec['wait_s'] = round(time.time() - t_rel, 2)   # 按完到量落点等了几秒
                    self.cur_rec['wait_how'] = getattr(st, 'wait_how', '')
                self.after_shot(im, None)
            self.bg(lambda: st.wait_jump(t_rel), got)
            return
        self.root.after(int(self.cfg['wait_after'] * 1000), done)

    # ------------------------------------------------------------ 学习 / AI
    def predict_async(self):
        if not self.img or not self.tpls:
            self.update_learn(); return
        img, tpls, mem = self.img, self.tpls, self.mem
        pend, self.pending = self.pending, None

        def work():
            ch = learn.find_char(img, tpls)            # 小人只找一次，量落点和预测共用
            land = learn.landing(img, tpls, pend[0], ch=ch) if pend else None
            moved = learn.scene_diff(pend[0].get('before'), img) if pend else None
            p = learn.predict(img, tpls, self.cfg, self.store, ch=ch, mem=mem)
            score = learn.read_score(img)
            before = pend[1].get('score') if pend else None
            st = jb.STREAM
            if pend and before is not None and score == before and st is not None and st.alive:
                # 12/10：画面停了，分数有时还没跳（约 15% 的跳）→ 这一跳没有判定、下一跳变成 +10。
                # 落点照样用这张量，分数再从串流最新的画面读，最多等 0.7 秒（跌倒时分数不会变，就照旧）
                t0 = time.time()
                while time.time() - t0 < 0.7:
                    time.sleep(0.05)
                    im2 = st.latest()
                    s2 = learn.read_score(im2) if im2 is not None else None
                    if s2 is not None and s2 != before:
                        score = s2
                        pend[1]['score_late'] = round(time.time() - t0, 2)
                        break
            return p, land, score, moved
        self.bg(work, lambda res, err: self.after_pred(img, res, err, pend))

    def after_pred(self, img, res, err, pend=None):
        p, land, score, moved = res if res else ({'err': str(err)}, None, None, None)
        if score is not None and img is self.img:
            self.score = score                       # 读不到（例如通知挡住）就沿用上一次的
        if pend:
            self.handle_landing(land, pend, img, score, moved)
        if img is not self.img:
            return                                   # 画面已经换了
        if 'units' in p:                             # k/b 可能刚被校准过：用最新的重算 ms
            p['ms'] = learn.ms_for(p['units'], p['side'], p['foot'][1], self.cfg, p.get('cur_width'))
        self.pred = p
        if self.v_play.get():
            self.auto_step()                         # 马上接着按（先按，画面 / 统计之后再更新）
        self.draw(); self.update_learn()

    def handle_landing(self, land, pend, img=None, score_after=None, moved=None):
        jump, rec = pend
        threading.Thread(target=self.store.save_after, args=(rec, img), daemon=True).start()   # 跳完的画面也存起来（导出用；背景存，不耽误下一跳）
        if self.touch is not None and rec.get('t_press'):
            info = self.touch.claim(rec['t_press'], rec['ms'])   # 手机真的认到的按压时间
            if info:
                rec['touch'] = info
                self.maybe_adjust_angle(rec)
        if moved is not None and moved < learn.NOJUMP_DIFF and not rec.get('end_game') \
                and (score_after is None or score_after == rec.get('score')):
            self.press_ignored(rec, moved); return
        self.ignored = 0
        if rec.get('auto'):                             # 每 30 跳 AI：画面换了（模板认不太出来）就学新画面的小人样子
            self.ai_since_tpl = getattr(self, 'ai_since_tpl', 0) + 1
            if self.ai_since_tpl >= 30:
                self.ai_since_tpl = 0
                n_theme = sum(1 for T in self.tpls if T.get('theme'))
                self.tpls = learn.build_templates(self.store)
                n_new = sum(1 for T in self.tpls if T.get('theme'))
                if n_new != n_theme:
                    self.store.event('theme_templates', poses=n_new // 2)
        if learn.is_result_screen(img):                  # 跳完直接是结果视窗（暗掉的画面 + 折扣券）= 游戏结束
            self.game_over(rec, img, score_after); return
        # 游戏自己的判定：分数一次加 5 分以上 = Perfect（落在中心附近）。比任何影像量测都可靠。
        before = rec.get('score')
        gain = (score_after - before) if (score_after is not None and before is not None) else None
        perfect = gain is not None and 5 <= gain <= 40
        if gain is not None and 0 <= gain <= 40:
            rec['score_gain'] = gain
        if land is not None and land.get('noface'):
            # 脚下找不到顶面。分数没加（或读不到、而且小人比对分数低 = 侧躺）→ 跳跌倒了，游戏结束
            if not perfect and (gain == 0 or (gain is None and land.get('score', 1) < 0.85)):
                self.game_over(rec, img, score_after); return
            land = None
        units = jump['units']
        if perfect and land is not None and not land.get('lost'):
            if 'err' not in land or abs(land['err']) / max(1.0, units) > 0.06:
                # 量到的跟游戏说的不一样（量错了）→ 以游戏为准：落在中心
                land = {'err': 0.0, 'traveled': units, 'perfect_fix': True}
        elif perfect and land is None:
            land = {'err': 0.0, 'traveled': units, 'perfect_fix': True}   # 没量到，但游戏说是 Perfect
        self.store.event('landing', id=rec['id'], result=land, gain=gain)
        if land is None:
            self.status('量不到这一跳的落点（看不到小人脚下的顶面），这跳不拿来校准', 'warn'); return
        if land.get('lost'):
            if rec.get('end_game'):
                self.status(f'🏁 目标分数达成，这一局已结束（最后分数 {rec.get("score")}）', 'ok')
                if self.v_play.get():
                    self.v_play.set(False)
            else:
                # 不要马上停：有时只是动画 / 奖励画面挡住（上次就这样停了，游戏其实还在继续）。
                # AI 接着会再看几次画面，真的找不到小人（游戏结束）才会停。
                self.status('⚠ 跳完找不到小人：再看一次…（可能掉下去了）', 'warn')
            return
        e, units = land['err'], jump['units']
        aim = rec.get('aim', 0) or 0
        e_rel = e - aim                                # 扣掉故意偏离的量
        rec['land'] = {'err': round(e, 1), 'traveled': round(land['traveled'], 1),
                       'foot': land.get('foot'), 'face': land.get('face'), 'score': land.get('score'),
                       'perfect': perfect, 'perfect_fix': bool(land.get('perfect_fix'))}
        if rec.get('r') is None:                     # 自动填结果（你按 1/2/3 会覆盖）
            pct = e_rel / max(1.0, units)
            rec['r'] = 0 if abs(pct) < 0.03 else (-1 if pct > 0 else 1)
            rec['est'] = int(round(rec['ms'] * units / max(1.0, land['traveled'])))
        self.store.save()
        pct = e_rel / max(1.0, units) * 100
        if perfect:
            msg = f'🎯 Perfect（+{gain}）' + ('' if land.get('perfect_fix') else f'，量到 {pct:+.1f}%')
        elif aim:
            msg = (f'故意{"偏远" if aim > 0 else "偏近"} {abs(aim):.0f}，实际 {e:+.0f}（跟瞄的点差 {pct:+.1f}%）')
        else:
            msg = ('跳过头' if e > 0 else '不够远') + f' {abs(e):.0f}（{pct:+.1f}%）'
        msg += self.calibrate(rec, jump)
        res = learn.press_residual(rec, self.cfg)
        if res is not None:
            rec['press_res'] = round(res, 1)             # 游戏有没有少算蓄力（很负 = 少算）
        xs, x_old = learn.x_shift_update(self.cfg, rec), self.cfg.get('x_shift', 0)
        if xs is not None and xs != x_old:
            self.store.event('x_shift', old=x_old, new=xs, id=rec['id'])
            self.cfg['x_shift'] = xs
            jb.save_config(self.cfg); self.show_info(); self.recalc()
            msg += f'（没拿到 Perfect、落点偏{"左" if xs > x_old else "右"} → 瞄准修正 {xs:+.0f}）'

        self.status('落点：' + msg, 'ok' if abs(pct) < 3 else 'warn')

    def game_over(self, rec, img, score):
        """跳跌倒了（游戏结束）：马上停 AI（不要在结束画面上继续按），画面存起来导出。"""
        rec['fell'] = True
        self.store.save()
        final = score if score is not None else rec.get('score')
        self.store.event('game_over', id=rec['id'], score=final, end_game=bool(rec.get('end_game')))
        if img is not None:
            self.store.save_fail(img, 'gameover')
        if self.v_play.get():
            self.v_play.set(False)
        if rec.get('end_game'):
            self.status(f'🏁 目标分数达成，这一局已结束（最后分数 {final}）', 'ok')
        else:
            self.status(f'💥 小人跳跌倒了，游戏结束（分数 {final}），AI 停下来了。重新开始一局后再按「AI 自动玩」', 'err')
        # 设定了自动上传：一局结束就导出并上传（最多 10 分钟一次，免得连续跌倒传一堆）
        if uploader.configured(self.cfg) and self.cfg.get('upload_on_gameover', True) \
                and time.time() - getattr(self, 'last_auto_upload', 0) > 600:
            self.last_auto_upload = time.time()
            self.root.after(1500, lambda: self.export_data(auto=True))

    def press_ignored(self, rec, moved):
        """按了但画面完全没变（小人没跳）：触控笔没被手机认到。这跳不量、不校准；AI 会再按一次。"""
        rec['no_jump'] = True
        self.store.save()
        self.ignored += 1
        bad, n = learn.touch_stats(self.store)
        self.store.event('press_ignored', id=rec['id'], ms=rec['ms'], diff=round(moved, 2), streak=self.ignored, recent=bad,
                         touch=rec.get('touch'))           # 手机有没有认到触控：没认到 = 触控笔问题；认到了 = 游戏没接受
        hint = '检查：触控笔金属有没有接 ESP32 的 GND、笔夹高度（压下时笔要压进屏幕 1～2 mm）、servo 电源'
        if self.ignored >= 3 and self.v_play.get():
            self.v_play.set(False)
            self.status(f'⏸ 连续 {self.ignored} 次按压手机都没反应（小人没跳），AI 停下来了。{hint}', 'err')
        else:
            self.status(f'⚠ 这次按压手机没反应（小人没跳），再按一次'
                        + (f'（最近 {n} 跳里已经 {bad} 次：{hint}）' if bad >= 3 else ''), 'warn')

    def calibrate(self, rec, jump):
        if learn.bias_alarm(self.store, self.cfg):
            # 连续几跳都偏同一边：装置可能变了（例如换了按压角度）→ 只用最近的资料重新校准
            self.cfg['calib_since'] = self.store.recs[-5].get('t_press') or time.time()
            self.store.event('bias_alarm', since=self.cfg['calib_since'])
            jb.save_config(self.cfg)
            alarm = '⚠ 连续 5 跳都偏同一边，装置可能变了，重新校准；'
        else:
            alarm = ''
        new, how = learn.calibration_update(self.store, self.cfg, rec)
        if not new or all(self.cfg.get(x) == v for x, v in new.items()):
            return (' ' + alarm) if alarm else ''
        self.store.event('calibrate', k_old=self.cfg['k'], b_old=self.cfg['b'], how=how, **new)
        self.cfg.update(new)
        jb.save_config(self.cfg)
        self.show_info()
        self.recalc()
        side_txt = f'，右上 {self.cfg["k_side"]:+.0f} ms' if self.cfg.get('k_side') else ''
        return f' {alarm}→ k = {self.cfg["k"]}, b = {self.cfg["b"]}{side_txt}{how}'

    def device_changed(self):
        """你调整了装置（例如换了按压角度）：之前的落点资料不再拿来校准，用新的资料快速重学。"""
        self.cfg['calib_since'] = time.time()
        self.cfg['x_shift'] = 0.0                       # 左右修正也重新学（旧装置学到的不一定适用）
        if not learn.sane_calibration(self.cfg):
            self.cfg.update(k=learn.K_DEFAULT, b=learn.B_DEFAULT, k_side=0, k_foot=0)
        jb.save_config(self.cfg)
        self.store.event('device_changed', k=self.cfg['k'], b=self.cfg['b'])
        self.show_info()
        self.recalc(); self.update_learn()
        self.status('🔧 已标记：装置调整过。接下来几跳会快速重新校准（先修 b，资料够了再一起修 k）', 'ok')

    def update_learn(self):
        recs = self.store.recs
        mine = sum(1 for r in recs if not r.get('auto'))
        lines = [f'已记录 {len(recs)} 跳（你画的 {mine}）· 小人模板 {len(self.tpls) // 2} 个 · 目标记忆 {len(self.mem)} 种']
        if self.cfg.get('use_stream', True) and self.adb and not (jb.STREAM is not None and jb.STREAM.alive):
            lines.insert(0, '⚠ 没有影像串流：用截图（慢、跳太近会变多）。检查手机 USB 线，程式会自动重连')
        tgt = int(self.cfg.get('target_score') or 0)
        if self.score is not None or tgt:
            lines.append(f'目前分数：{self.score if self.score is not None else "?"}'
                         + (f' / 目标 {tgt}' if tgt else ''))
        ang = learn.learned_angle(self.store)
        if ang:
            lines.append(f'学到的跳跃角度：{ang:.1f}°')
        sh = learn.shadow_stats(self.store)
        if sh['n']:
            lines.append(f'AI vs 你（最近 {sh["n"]} 跳）：中位误差 {sh["med"] * 100:.1f}%'
                         + ('  ✓ 够准了，可以试 AI 自动玩' if sh['ok'] else
                            f'（要 {learn.MIN_SHADOW} 跳、≤{learn.GOOD_ERR * 100:.0f}% 才算够准）'))
        p = self.pred
        if p:
            lines.append(f'这张：AI 预测 {p["ms"]} ms（小人信心 {p["score"]:.2f}）' if 'ms' in p else f'这张：{p["err"]}')
        elif not self.tpls:
            lines.append('先自己画线玩几跳，AI 就会开始学小人的样子')
        ls = learn.land_stats(self.store)
        if ls:
            lines.append(f'落点（最近 {ls["n"]} 跳）：平均偏 {ls["mean"] * 100:.1f}%，上一跳 {ls["last"]:+.0f}'
                         f'（共量到 {learn.land_count(self.store)} 跳）')
        pf = [r for r in self.store.recs[-30:] if r.get('score_gain') is not None]
        if pf:
            n_p = sum(1 for r in pf if r['score_gain'] >= 5)
            lines.append(f'最近 {len(pf)} 跳里 Perfect {n_p} 跳（{n_p / len(pf) * 100:.0f}%）')
        self.learn_lbl.config(text='\n'.join(lines))
        self.draw_chart()
        self.update_history()

    def export_data(self, auto=False):
        if not self.store.recs:
            self.status('还没有资料可以导出（先玩几跳）', 'warn'); return
        self.export_auto = auto                          # True = 一局结束自动导出（不要打开资料夹）
        self.export_btn.config(state='disabled', text='导出中…')
        info = {'截图方式': jb.SCREENCAP_INFO, '画面来源': getattr(self, 'source_info', ''), '串流开启次数': self.stream_starts}
        if self.img:
            info['手机截图大小'] = f'{self.img.size[0]}x{self.img.size[1]}'
        all_shots = bool(self.cfg.get('export_all_shots'))
        self.bg(lambda: learn.export(self.store, dict(self.cfg), info, all_shots=all_shots), self.after_export)

    def after_export(self, path, err):
        self.export_btn.config(state='normal', text='📦 导出数据')
        if err:
            self.status(f'导出失败：{err}', 'err'); return
        size = os.path.getsize(path) / 1e6
        if uploader.configured(self.cfg):              # 设定了自动上传：直接传到你的 GitHub 私人仓库
            self.status(f'已导出（{size:.1f} MB），上传到 GitHub 中…', 'ok')
            cfg = dict(self.cfg)
            self.bg(lambda: uploader.upload(path, cfg), self.after_upload)
            if getattr(self, 'export_auto', False):
                return
        else:
            self.status(f'已导出（{size:.1f} MB）：{path}\n直接把这个 zip 传给我（不用解压）', 'ok')
        if getattr(self, 'export_auto', False):
            return
        try:                                           # 打开资料夹、选中这个档案
            if sys.platform.startswith('win'):
                subprocess.Popen(['explorer', '/select,', os.path.normpath(path)])
            elif sys.platform == 'darwin':
                subprocess.Popen(['open', '-R', path])
        except Exception:  # noqa: BLE001
            pass

    def after_upload(self, res, err):
        ok, msg = res if res else (False, str(err))
        self.store.event('upload', ok=ok, msg=msg[:200])
        self.status(('☁ ' + msg + '。跟 Claude 说「看新数据」就可以了') if ok else ('上传失败：' + msg), 'ok' if ok else 'err')

    def upload_settings(self):
        """设定自动上传到 GitHub 私人仓库。"""
        win = tk.Toplevel(self.root)
        win.title('☁ 自动上传数据给 Claude')
        win.configure(bg=CARD, padx=18, pady=14)
        steps = ('只要设定一次。之后每局结束（或按「📦 导出数据」）会自动把 zip 传到你的 GitHub 私人仓库，\n'
                 '跟 Claude 说「看新数据」，它就能直接拿到，不用再手动传档案。\n\n'
                 '1. 到 github.com 建一个新仓库，名称例如 jump-data，一定要选 Private（私人）\n'
                 '2. 到 GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens\n'
                 '   → Generate new token：Repository access 只选 jump-data；Permissions → Contents 选 Read and write\n'
                 '3. 把仓库名称和 token 填在下面，按「测试」，OK 就按「保存」\n\n'
                 'token 只存在这台电脑的 jump_config.json，不会放进导出的 zip，也不要贴到聊天里。')
        tk.Label(win, text=steps, font=('Microsoft YaHei UI', 10), bg=CARD, fg=SUB, justify='left').pack(anchor='w')
        f = tk.Frame(win, bg=CARD); f.pack(fill='x', pady=(10, 0))
        tk.Label(f, text='仓库（帐号/名称）', font=FONT, bg=CARD, fg=TEXT, width=14, anchor='w').grid(row=0, column=0, sticky='w')
        e_repo = tk.Entry(f, width=36, font=FONT); e_repo.grid(row=0, column=1, pady=3)
        e_repo.insert(0, self.cfg.get('upload_repo', 'zhixiang28/jump-data'))
        tk.Label(f, text='token', font=FONT, bg=CARD, fg=TEXT, width=14, anchor='w').grid(row=1, column=0, sticky='w')
        e_tok = tk.Entry(f, width=36, font=FONT, show='•'); e_tok.grid(row=1, column=1, pady=3)
        e_tok.insert(0, self.cfg.get('upload_token', ''))
        v_go = tk.BooleanVar(value=bool(self.cfg.get('upload_on_gameover', True)))
        tk.Checkbutton(win, text='每局结束自动导出并上传', variable=v_go, font=FONT, bg=CARD, fg=TEXT, selectcolor='#262a31',
                       activebackground=CARD).pack(anchor='w', pady=(6, 0))
        res = tk.Label(win, text='', font=FONT, bg=CARD, fg=SUB, wraplength=520, justify='left'); res.pack(anchor='w', pady=6)

        def values():
            return {'upload_repo': e_repo.get().strip(), 'upload_token': e_tok.get().strip()}

        def test():
            res.config(text='测试中…', fg=SUB)
            cfg = values()
            self.bg(lambda: uploader.check(cfg), lambda r, err: res.config(
                text=(r or (False, str(err)))[1], fg='#5fe08f' if r and r[0] else '#ff7b66'))

        def save():
            self.cfg.update(values(), upload_on_gameover=v_go.get())
            jb.save_config(self.cfg)
            self.status('☁ 自动上传设定已保存' if uploader.configured(self.cfg) else '已清除自动上传设定', 'ok')
            win.destroy()
        row = tk.Frame(win, bg=CARD); row.pack(fill='x')
        for text, cmd in (('测试', test), ('保存', save), ('取消', win.destroy)):
            tk.Button(row, text=text, command=cmd, font=FONT_B, relief='flat', padx=12, pady=4).pack(side='left', padx=(0, 8))

    def clear_learn(self):
        if not messagebox.askyesno('清除学习', '清除所有学习纪录和截图？（k、b 不会变）'):
            return
        self.store.clear(); self.tpls = []; self.mem = []; self.pred = None
        self.draw(); self.update_learn(); self.status('学习纪录已清除', 'ok')

    def toggle_play_btn(self):
        self.v_play.set(not self.v_play.get())
        self.toggle_play()

    def sync_play_btn(self):
        on = self.v_play.get()
        self.store.event('ai_auto', on=on)
        self.play_btn.config(text='⏸ 停止 AI（A / Esc）' if on else '🤖 AI 自动玩 (A)',
                             bg='#d9472f' if on else '#7b3fe4', activebackground='#d9472f' if on else '#7b3fe4')

    def toggle_play(self):
        if not self.v_play.get():
            self.status('⏸ AI 自动玩已停止', 'warn'); return
        if not self.esp:
            self.v_play.set(False); self.status('先连接蓝牙', 'warn'); return
        if not self.tpls:
            self.v_play.set(False); self.status('AI 还没学过：先自己画线玩几跳', 'warn'); return
        sh = learn.shadow_stats(self.store)
        ready = sh.get('ok') or (learn.fit_land(self.store) is not None)
        if not ready and not messagebox.askyesno(
                'AI 还不够准',
                f'AI 跟你的比较：{sh["n"]} 跳，中位误差 {sh.get("med", 0) * 100:.1f}%。\n'
                f'（建议 ≥{learn.MIN_SHADOW} 跳、≤{learn.GOOD_ERR * 100:.0f}%）\n\n还是要让它自己玩吗？'):
            self.v_play.set(False); return
        self.status('🤖 AI 自动玩中（Esc 停止）', 'ok')
        self.auto_fail = 0
        self.auto_step()

    def auto_step(self):
        if not self.v_play.get() or self.busy or self.drag:
            return
        p = self.pred
        if p is None:
            return                                   # 还在预测，等 after_pred 再叫
        if 'ms' in p and not p.get('cur_width') and p.get('score', 1) < 0.9:
            # 脚下没有平台、小人也不太像站着：多半是跌倒的画面（上次 AI 就在这种画面上按，重开一局第一跳又掉下去）
            p = {k: v for k, v in p.items() if k != 'ms'}
            p['err'] = '小人好像没站在平台上（跌倒了、或被挡住）'
            p['notstanding'] = True
        if 'ms' not in p:
            if self.auto_fail < 2:                   # 可能刚好在动画中：等一下再看一次
                self.auto_fail += 1
                self.status(f'AI 看不懂这张（{p.get("err")}），再看一次…', 'warn')
                self.root.after(700, lambda: self.refresh(stable=True))
                return
            self.v_play.set(False)
            if learn.is_result_screen(self.img):     # 结果视窗（游戏结束了）：不是认不出
                self.store.save_fail(self.img, 'result')
                self.store.event('ai_fail', err='结果视窗', why='result')
                self.status('🏁 游戏结束了（结果视窗）。按「Keep Jumping」开新的一局后，再按「AI 自动玩」', 'warn')
                return
            if self.img is not None:                 # 看不懂的画面存起来，导出时会带上
                why = ('notstanding' if p.get('notstanding') else 'nochar' if 'score' in p and 'foot' not in p
                       else 'notarget' if 'foot' in p else 'other')
                self.store.save_fail(self.img, why)
                self.store.event('ai_fail', err=str(p.get('err', ''))[:200], why=why)
            self.status(f'⏸ AI 停下来了：{p.get("err", "看不懂这个画面")}。请手动画这一跳', 'warn')
            return
        self.auto_fail = 0
        W = self.img.size[0]
        a = (p['foot'][0] * W, p['foot'][1] * W)
        b = (p['center'][0] * W, p['center'][1] * W)
        target = int(self.cfg.get('target_score') or 0)
        ending = target > 0 and self.score is not None and self.score >= target
        if ending:
            # 到目标分数了：故意跳过头（跳过目标方块的远边再往外），结束这一局
            w = p.get('width') or 0.35
            aim = 0.29 * w * 1000 + 160
        elif target > 0 and self.score is not None and 0 < target - self.score <= 12:
            aim = self.pick_aim(p, force=True)       # 快到了：大平台故意不跳正中，只拿 +1，不要一下子超过太多
        else:
            aim = self.pick_aim(p)
        ms = learn.ms_for(p['units'] + aim, p['side'], p['foot'][1], self.cfg, p.get('cur_width'))
        # 上次按完到现在隔多久：隔超过约 2.7 秒，跳太近（按压被晚认到约 60 ms）的机会多很多（所以按得快一点）。
        # 「先叫醒 servo」的实验（11/20）：有叫没叫一样，已关掉。
        idle = time.time() - getattr(self, 'last_done', 0)
        wake = False
        if self.press(ms, wake=wake):
            if ending:
                self.status(f'🏁 已到目标分数 {target}（现在 {self.score}）：故意失误，结束这一局', 'ok')
                self.store.event('end_game', score=self.score, target=target)
            elif aim:
                self.status(f'🤖 这跳故意不跳正中：{"偏远" if aim > 0 else "偏近"} {abs(aim):.0f}（{ms} ms）', 'ok')
            self.last = {'ms': ms, 'units': p['units'] + aim}
            extra = self.press_extra()
            extra['aim'] = round(aim, 1)
            extra['idle'] = round(min(idle, 99.0), 2)
            extra['think_s'] = round(time.time() - getattr(self, 'img_t', time.time()), 2)   # 拿到画面到按下去花几秒
            extra['wake'] = wake
            if ending:
                extra['end_game'] = True
            self.cur_rec = self.store.add(self.img, a, b, p['units'], ms, pred=p, auto=True, extra=extra)
            self.pending = (self.make_jump(a, b, p['units']), self.cur_rec)
            self.update_learn()

    def pick_aim(self, p, force=False):
        """要不要故意不跳正中：回传沿跳跃方向偏多少（+ 偏远 / − 偏近，屏宽 = 1000），0 = 瞄正中。
        顶面中心到边缘（沿跳跃方向）大约是顶面宽度的 0.29 倍；最多偏到这段的 miss_amount 成，
        再留一点按压误差的余地，保证还在平台上。小平台一律瞄正中。"""
        try:
            pct = float(self.cfg.get('miss_pct', 0))
            amt = min(0.7, max(0.0, float(self.cfg.get('miss_amount', 0.6))))   # 上限 0.7：再加按压误差也不会碰到边缘
        except (TypeError, ValueError):
            return 0.0
        w = p.get('width') or 0
        if force:
            pct, amt = 100.0, max(amt, 0.5)
        if pct <= 0 or amt <= 0 or w < 0.25 or random.random() * 100 >= pct:
            return 0.0
        edge = 0.29 * w * 1000                         # 中心 → 边缘
        margin = 0.03 * p['units']                     # 按压的随机误差约 ±3%
        hi = max(0.0, amt * edge - margin)
        lo = min(hi, 0.35 * edge)
        if hi < 15:
            return 0.0
        return random.uniform(lo, hi) * random.choice((-1, 1))


def restore_from_profiles():
    """有一版把设定分手机放在 pc/profiles/<手机>/。改回只有一支手机：把最近用的那支的设定和纪录搬回 pc/。
    原本 pc/ 底下的先改名留着（.before_restore），只做一次（index.json 改名成 index.json.restored）。"""
    here = jb.HERE
    idx_path = os.path.join(here, 'profiles', 'index.json')
    if not os.path.exists(idx_path):
        return ''
    try:
        with open(idx_path, encoding='utf-8') as f:
            idx = json.load(f)
        def folder(k):
            return os.path.join(here, 'profiles', re.sub(r'[^A-Za-z0-9._-]', '_', k)[:60] or 'phone')

        def jumps(k):
            try:
                with open(os.path.join(folder(k), 'data', 'log.json'), encoding='utf-8') as f:
                    return len(json.load(f))
            except Exception:  # noqa: BLE001
                return 0
        # 用现在插着的那支手机；没插（或插的是没纪录的）就用纪录最多的那支
        last = None
        try:
            adb = jb.find_adb(jb.load_config())
            out = jb.run([adb, 'devices'], timeout=10, text=True).stdout if adb else ''
            now = [l.split()[0] for l in out.splitlines()[1:] if l.strip().endswith('device')]
            last = next((k for k in now if k in idx), None)
        except Exception:  # noqa: BLE001
            pass
        last = last or max(idx, key=jumps)
        src = folder(last)
        if not os.path.exists(os.path.join(src, 'jump_config.json')):
            return ''
        stamp = time.strftime('%Y%m%d-%H%M%S')
        cfg = os.path.join(here, 'jump_config.json')
        if os.path.exists(cfg):
            os.replace(cfg, f'{cfg}.before_restore-{stamp}')
        shutil.copy2(os.path.join(src, 'jump_config.json'), cfg)
        if os.path.isdir(os.path.join(src, 'data')):
            data = os.path.join(here, 'data')
            if os.path.isdir(data):
                os.replace(data, f'{data}.before_restore-{stamp}')
            shutil.copytree(os.path.join(src, 'data'), data)
        os.replace(idx_path, idx_path + '.restored')
        return f'已改回只有一支手机：沿用 {idx[last].get("model") or last} 的设定和学习纪录'
    except Exception as e:  # noqa: BLE001
        return f'搬回手机设定时出错（{e}），用 pc 资料夹里原本的设定'


def main(update_note=''):
    try:   # Windows 高解析度萤幕：避免视窗模糊、座标偏移
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        pass
    root = tk.Tk()
    root.restore_note = restore_from_profiles()
    root.update_note = update_note
    app = App(root)

    def on_close():                                  # 关视窗时把手机的休眠设定还原、关掉串流、断开蓝牙
        app.closing = True
        if app.esp is not None:                      # 好好断开：不然 ESP32 可能以为还连着，下次开程式连不上
            try:
                asyncio.run_coroutine_threadsafe(app.esp.close(), app.loop).result(timeout=3)
            except Exception:  # noqa: BLE001
                pass
        try:
            if jb.STREAM is not None:
                jb.STREAM.stop()
            if app.touch is not None:
                app.touch.stop()
        except Exception:  # noqa: BLE001
            pass
        if app.adb and app.awake_old is not None:
            jb.restore_awake(app.adb, app.awake_old)
        root.destroy()
    root.protocol('WM_DELETE_WINDOW', on_close)
    root.mainloop()


if __name__ == '__main__':
    main()
