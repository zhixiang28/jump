# -*- coding: utf-8 -*-
"""
从你玩的纪录学习（给 jump_gui.py 用）

1. 小人：你画线的起点 = 小人脚底。从那些截图切出小人当模板，用彩色 NCC 模板匹配找小人。
2. 目标：从小人沿 ±30° 跳跃线往外找第一个「不是背景、不是目前方块」的物体，
         取它的最高点当方块顶点，中心就在跳跃线上、跟顶点同一个 x。
3. 按压：每一跳记 距离 / ms / 结果（跳太远·刚好·跳太近），用最小二乘法拟合 k、b。
4. 影子模式：你自己画线时，AI 也同时预测，记下误差；误差够小才建议让它自己玩。

所有座标都用「手机屏幕宽 = 1」的比例（x/W, y/W），所以跟截图解析度无关。
纪录存在 pc/data/（log.json + 缩小的截图）。
"""
import csv
import json
import math
import os
import platform
import time
import weakref
import zipfile
from collections import deque

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, 'data')
SHOTS = os.path.join(DATA, 'shots')
LOG = os.path.join(DATA, 'log.json')
FAILS = os.path.join(DATA, 'fails')      # AI 看不懂、停下来的那几张画面（导出给 Claude 看）
MAX_FAILS = 20
EVENTS_MAX_BYTES = 4_000_000             # 操作纪录超过这么大就只留后半段
EVENTS = os.path.join(DATA, 'events.csv')
EXPORT = os.path.join(HERE, 'export')

NW = 540            # 学习 / 比对用的截图宽度
MAX_RECS = 300
KEEP_MANUAL = 60    # 你自己画的纪录（小人模板、目标记忆的来源）最多保留几笔，不会被 AI 的纪录挤掉
# 小人模板（屏宽比例）：只切小人的身体（帽子、头、围巾），不要脚下的方块和两边的背景，
# 否则小人站到不同颜色的方块上就认不出来。起点常常点在脚前面一点，所以底部离起点留一段。
TPL_W, TPL_TOP, TPL_BOTTOM = 0.14, 0.30, 0.07
MIN_SHADOW = 8      # 影子模式至少几笔才评估
GOOD_ERR = 0.03     # 中位误差 ≤ 3% 算够准


# ================================================================ 纪录
def _json_default(o):
    """numpy 的数字 / 布林值（例如 np.bool_）json 不认得：换成一般的 Python 值。"""
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, np.ndarray):
        return o.tolist()
    return str(o)


class Store:
    def __init__(self):
        os.makedirs(SHOTS, exist_ok=True)
        self.recs = []
        try:
            with open(LOG, encoding='utf-8') as f:
                self.recs = [r for r in json.load(f) if isinstance(r, dict)]
        except FileNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            print('学习纪录读不了，重新开始：', e)
        self._trim_events()

    def _trim_events(self):
        """操作纪录会一直变大：超过 EVENTS_MAX_BYTES 就只留后半段（导出只需要最近 300 跳那段时间）。"""
        try:
            if os.path.getsize(EVENTS) <= EVENTS_MAX_BYTES:
                return
            with open(EVENTS, encoding='utf-8') as f:
                lines = f.readlines()
            keep = lines[:1] + lines[len(lines) // 2:]
            tmp = EVENTS + '.tmp'
            with open(tmp, 'w', encoding='utf-8', newline='') as f:
                f.writelines(keep)
            os.replace(tmp, EVENTS)
        except OSError:
            pass

    def save_fail(self, im, why):
        """AI 看不懂、停下来的画面存起来（data/fails/，只留最近 MAX_FAILS 张），导出时会带上。"""
        try:
            os.makedirs(FAILS, exist_ok=True)
            W, H = im.size
            name = time.strftime('%Y%m%d-%H%M%S') + '_' + ''.join(c for c in why if c.isascii() and c.isalnum())[:20]
            im.resize((NW, round(H * NW / W)), Image.BILINEAR).save(os.path.join(FAILS, name + '.jpg'), quality=90)
            files = sorted(f for f in os.listdir(FAILS) if f.endswith('.jpg'))
            for f in files[:-MAX_FAILS]:
                os.remove(os.path.join(FAILS, f))
        except Exception as e:  # noqa: BLE001
            print('看不懂的画面存不了：', e)

    def save(self):
        tmp = LOG + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(self.recs, f, ensure_ascii=False, default=_json_default)
        os.replace(tmp, LOG)

    def add(self, im, a, b, units, ms, pred=None, auto=False, extra=None):
        """a, b：截图像素座标。extra：其他要记下来的栏位（当时的 k、b、按下的时间…）。回传这笔纪录。"""
        W, H = im.size
        rid = time.strftime('%Y%m%d-%H%M%S') + f'-{int(time.time() * 1000) % 1000:03d}'
        try:
            im.resize((NW, round(H * NW / W)), Image.BILINEAR).save(os.path.join(SHOTS, rid + '.jpg'), quality=90)
        except Exception as e:  # noqa: BLE001
            print('截图存不了：', e)
        rec = {'id': rid, 'W': W, 'H': H,
               'a': [a[0] / W, a[1] / W], 'b': [b[0] / W, b[1] / W],
               'units': round(units, 1), 'ms': int(ms), 'auto': bool(auto),
               'r': None, 'est': None,
               'pred': ({'units': round(pred['units'], 1), 'score': round(pred['score'], 3),
                         'foot': [round(v, 4) for v in pred['foot']], 'center': [round(v, 4) for v in pred['center']],
                         'width': round(pred.get('width') or 0, 3), 'cur_width': round(pred.get('cur_width') or 0, 3),
                         'method': pred.get('method', 'face')}
                        if pred and 'foot' in pred else None)}
        if extra:
            rec.update({k: v for k, v in extra.items() if k not in rec})   # 不覆盖原本的栏位
        self.recs.append(rec)
        while len(self.recs) > MAX_RECS:
            # 先丢最旧的 AI 纪录；你画的纪录是小人模板的来源，保留最近 KEEP_MANUAL 笔
            # （以前 AI 连玩 300 跳后你画的全被挤掉，下次开程式就认不出小人）
            manual = sum(1 for r in self.recs if not r.get('auto'))
            idx = 0
            if manual <= KEEP_MANUAL:
                idx = next((i for i, r in enumerate(self.recs) if r.get('auto')), 0)
            old = self.recs.pop(idx)
            for suffix in ('.jpg', '_after.jpg'):
                try:
                    os.remove(os.path.join(SHOTS, old['id'] + suffix))
                except OSError:
                    pass
        self.save()
        self.event('press', id=rid, ms=int(ms), units=round(units, 1), auto=bool(auto))
        return rec

    def save_after(self, rec, im):
        """跳完、画面停下来之后的截图（量落点用的那张），导出给你检查用。"""
        if rec is None or im is None:
            return
        try:
            W, H = im.size
            im.resize((NW, round(H * NW / W)), Image.BILINEAR).save(os.path.join(SHOTS, rec['id'] + '_after.jpg'),
                                                                    quality=90)
        except Exception as e:  # noqa: BLE001
            print('跳完的截图存不了：', e)

    def event(self, kind, **kv):
        """操作纪录（data/events.csv）：时间精确到毫秒，方便跟录影对时间。"""
        try:
            new = not os.path.exists(EVENTS)
            with open(EVENTS, 'a', encoding='utf-8', newline='') as f:
                w = csv.writer(f)
                if new:
                    w.writerow(['time', 'clock', 'event', 'detail'])
                t = time.time()
                w.writerow([f'{t:.3f}', time.strftime('%H:%M:%S', time.localtime(t)) + f'.{int(t * 1000) % 1000:03d}',
                            kind, json.dumps(kv, ensure_ascii=False, default=_json_default)])
        except Exception as e:  # noqa: BLE001
            print('操作纪录写不了：', kind, e)

    def set_result(self, rec, r, est):
        if rec is None:
            return
        rec['r'] = r
        rec['est'] = int(round(est))
        self.save()

    def clear(self):
        for r in self.recs:
            for suffix in ('.jpg', '_after.jpg'):
                try:
                    os.remove(os.path.join(SHOTS, r['id'] + suffix))
                except OSError:
                    pass
        self.recs = []
        self.save()
        self.event('clear')

    def shot(self, rec):
        return Image.open(os.path.join(SHOTS, rec['id'] + '.jpg')).convert('RGB')


# ================================================================ 影像工具
_ARR_CACHE = {}


def as_arr(im, width):
    """缩成宽 width 的浮点阵列。同一张图同一个宽度常被要好几次（找小人、目标、分数…），算过就记住（唯读）。"""
    key = (id(im), width)
    hit = _ARR_CACHE.get(key)
    if hit is not None and hit[0]() is im:
        return hit[1]
    h = round(im.height * width / im.width)
    a = np.asarray(im.resize((width, h), Image.BILINEAR), dtype=np.float64)
    a.setflags(write=False)
    try:
        ref = weakref.ref(im)
    except TypeError:
        return a
    if len(_ARR_CACHE) > 16:
        for k in [k for k, v in _ARR_CACHE.items() if v[0]() is None] or list(_ARR_CACHE)[:8]:
            _ARR_CACHE.pop(k, None)
    _ARR_CACHE[key] = (ref, a)
    return a


def box_sum(a, h, w):
    c = np.pad(a.cumsum(0).cumsum(1), ((1, 0), (1, 0)))
    return c[h:, w:] - c[:-h, w:] - c[h:, :-w] + c[:-h, :-w]


def ncc_map(img, t):
    """彩色零均值正规化互相关（同 OpenCV TM_CCOEFF_NORMED），用 FFT 算。回传 (H-h+1, W-w+1)。"""
    H, W = img.shape[:2]
    h, w = t.shape[:2]
    if h > H or w > W:
        return None
    n = h * w * 3
    tz = t - t.mean()
    tn = math.sqrt(float((tz ** 2).sum()))
    if tn < 1e-6:
        return None
    num = 0
    for c in range(3):
        F = np.fft.rfft2(img[..., c], (H, W))
        G = np.fft.rfft2(tz[..., c], (H, W))
        num = num + np.fft.irfft2(F * np.conj(G), (H, W))[:H - h + 1, :W - w + 1]
    s = box_sum(img.sum(2), h, w)
    ss = box_sum((img ** 2).sum(2), h, w)
    var = np.maximum(ss - s * s / n, 1e-6)
    return num / (np.sqrt(var) * tn)


def ncc_at(img, t, x, y, m=None):
    """m：样板的遮罩（1 = 小人、0 = 背景）。有遮罩就只比小人那些像素，背景换颜色也不影响。"""
    h, w = t.shape[:2]
    win = img[y:y + h, x:x + w]
    if win.shape[:2] != (h, w):
        return -1.0
    if m is None:
        a = win - win.mean()
        b = t - t.mean()
    else:
        mm = m[..., None]
        n = 3 * float(m.sum())
        if n < 1:
            return -1.0
        a = (win - (win * mm).sum() / n) * mm
        b = (t - (t * mm).sum() / n) * mm
    d = math.sqrt(float((a * a).sum() * (b * b).sum()))
    return float((a * b).sum() / d) if d > 1e-6 else -1.0


def char_mask(crop):
    """样板里哪些像素是小人（1）、哪些是背景（0）。背景 = 跟样板外框中位颜色很接近的像素。
    游戏换了背景颜色（11/18 绿色 → 12/8 蓝紫色夜晚）时，只比小人本身就还认得出来。"""
    border = np.concatenate([crop[0], crop[-1], crop[:, 0], crop[:, -1]])
    bg = np.median(border, axis=0)
    m = np.abs(crop - bg).sum(2) > 60
    frac = float(m.mean())
    if not 0.08 <= frac <= 0.92:                   # 分不出来（例如背景很花）：整块都比
        return np.ones(crop.shape[:2])
    return _dilate(m).astype(np.float64)


# ================================================================ 小人
def build_templates(store, max_n=12, scan=60):
    """从最近的「你自己画的线」切小人模板（含左右镜像）。
    小人会转向（背面、侧面…），所以尽量收集不同姿势：跟已经有的样板几乎一样的就跳过。"""
    tpls = []
    tw, th = round(TPL_W * NW), round((TPL_TOP - TPL_BOTTOM) * NW)
    # 只信你自己画的起点，避免越学越歪。一笔都没有（例如旧版把它们挤掉了）才退而用 AI 很有把握的那几跳
    use_auto = not any(not r.get('auto') for r in store.recs)
    # 从「最早」的开始：最早那批起点点得最准（11/18：±4），同一个姿势已经有模板就不会被后来点得比较随便的取代；
    # 后来的纪录只补充还没有的姿势
    for rec in store.recs:
        if rec.get('auto') and not (use_auto and ((rec.get('pred') or {}).get('score') or 0) >= 0.95):
            continue
        try:
            img = as_arr(store.shot(rec), NW)
        except Exception:  # noqa: BLE001
            continue
        fx, fy = template_foot(rec)
        fx, fy = fx * NW, fy * NW
        x0 = round(fx - tw / 2)
        y1 = round(fy - TPL_BOTTOM * NW)
        y0 = y1 - th
        if x0 < 0 or y0 < 0 or x0 + tw > img.shape[1] or y1 > img.shape[0]:
            continue
        crop = img[y0:y1, x0:x0 + tw]
        if any(ncc_at(crop, T['t'], 0, 0) > 0.93 for T in tpls):
            continue                       # 这个姿势已经有了
        m = char_mask(crop)
        tpls.append({'t': crop, 'm': m, 'fx': fx - x0, 'fy': fy - y0})
        tpls.append({'t': crop[:, ::-1].copy(), 'm': m[:, ::-1].copy(), 'fx': tw - (fx - x0), 'fy': fy - y0})
        if len(tpls) >= max_n * 2:
            break
        scan -= 1
        if scan <= 0:
            break
    return tpls + taught_templates(store, tpls) + theme_templates(store, tpls)


def taught_templates(store, have, max_n=6):
    """AI 当时认不出小人（没有预测，或比对分数很低）、你手动画的那几跳：一定学进去。
    （模板是「最早的先学」，名额满了以后新姿势会进不来；12/8 小人站在椰子树小岛上背对镜头，AI 就认不出）"""
    out = []
    tw, th = round(TPL_W * NW), round((TPL_TOP - TPL_BOTTOM) * NW)
    for rec in reversed(store.recs[-150:]):
        p = rec.get('pred') or {}
        if rec.get('auto') or (p.get('foot') and (p.get('score') or 0) >= 0.6):
            continue
        try:
            img = as_arr(store.shot(rec), NW)
        except Exception:  # noqa: BLE001
            continue
        fx, fy = rec['a'][0] * NW, rec['a'][1] * NW
        x0, y1 = round(fx - tw / 2), round(fy - TPL_BOTTOM * NW)
        y0 = y1 - th
        if x0 < 0 or y0 < 0 or x0 + tw > img.shape[1] or y1 > img.shape[0]:
            continue
        crop = img[y0:y1, x0:x0 + tw]
        if any(ncc_at(crop, T['t'], 0, 0, T.get('m')) > 0.93 for T in have + out):
            continue
        m = char_mask(crop)
        out.append({'t': crop, 'm': m, 'fx': fx - x0, 'fy': fy - y0, 'taught': True})
        out.append({'t': crop[:, ::-1].copy(), 'm': m[:, ::-1].copy(), 'fx': tw - (fx - x0), 'fy': fy - y0, 'taught': True})
        if len(out) >= max_n * 2:
            break
    return out


def theme_templates(store, have, max_n=6):
    """游戏换了画面（例如 12/8 换成夜晚：打光不同，小人的颜色也变了）、现有模板比对分数偏低时，
    从「拿到 Perfect 的 AI 跳」切新画面的小人模板。拿到 Perfect = 那一跳找到的脚一定是对的，不会越学越歪。
    （夜晚影片测试：只用旧模板分数中位数 0.71，加了夜晚模板 0.88）"""
    ai = [r for r in store.recs if r.get('auto') and r.get('pred')][-20:]
    if len(ai) < 10 or float(np.median([r['pred'].get('score') or 0 for r in ai])) >= 0.8:
        return []                                  # 现有模板认得很好，不用
    out = []
    tw, th = round(TPL_W * NW), round((TPL_TOP - TPL_BOTTOM) * NW)
    for rec in reversed(store.recs[-150:]):
        p = rec.get('pred') or {}
        if not rec.get('auto') or (rec.get('score_gain') or 0) < 5 or (p.get('score') or 0) < 0.6 or rec.get('aim'):
            continue
        try:
            img = as_arr(store.shot(rec), NW)
        except Exception:  # noqa: BLE001
            continue
        fx, fy = p['foot'][0] * NW, p['foot'][1] * NW
        x0, y1 = round(fx - tw / 2), round(fy - TPL_BOTTOM * NW)
        y0 = y1 - th
        if x0 < 0 or y0 < 0 or x0 + tw > img.shape[1] or y1 > img.shape[0]:
            continue
        crop = img[y0:y1, x0:x0 + tw]
        if any(ncc_at(crop, T['t'], 0, 0, T.get('m')) > 0.93 for T in have + out):
            continue
        m = char_mask(crop)
        out.append({'t': crop, 'm': m, 'fx': fx - x0, 'fy': fy - y0, 'theme': True})
        out.append({'t': crop[:, ::-1].copy(), 'm': m[:, ::-1].copy(), 'fx': tw - (fx - x0), 'fy': fy - y0, 'theme': True})
        if len(out) >= max_n * 2:
            break
    return out


def template_foot(rec):
    """切小人模板用的「脚的位置」（屏宽比例）。
    你画线的起点有时没点准（最近几次 x ±15、y 偏下 15）：AI 当时很有把握（比对分数 ≥ 0.85）就用 AI 找到的脚，
    这样所有模板的「脚」都是同一个定义（以 11/18 那批很准的为准），量落点、算距离才不会忽左忽右。
    AI 没把握（新的姿势）才用你点的位置。"""
    p = rec.get('pred') or {}
    if not rec.get('auto') and p.get('foot') and (p.get('score') or 0) >= 0.85:
        return p['foot'][0], p['foot'][1]
    return rec['a'][0], rec['a'][1]


def half(arr):
    im = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8))
    return np.asarray(im.resize((max(1, arr.shape[1] // 2), max(1, arr.shape[0] // 2)), Image.BILINEAR),
                      dtype=np.float64)


_TPL_FFT = {}       # 样板的 FFT 快取：(样板, 搜寻区大小) → (共轭频谱, 高, 宽, 范数)


def _tpl_fft(T, shape):
    key = (id(T), shape)
    hit = _TPL_FFT.get(key)
    if hit is None:
        if len(_TPL_FFT) > 64:
            _TPL_FFT.clear()
        t = T['half']
        mh = T.get('mh')
        if mh is None:
            mh = T['mh'] = (half(np.repeat((T['m'] if 'm' in T else np.ones(T['t'].shape[:2]))[..., None] * 255, 3, 2))[..., 0]
                            > 127).astype(np.float64)
        n = 3 * float(mh.sum())
        mu = float((t * mh[..., None]).sum()) / max(n, 1.0)
        tz = (t - mu) * mh[..., None]                # 只留小人的像素（背景 = 0）
        tn = math.sqrt(float((tz ** 2).sum()))
        Gs = [np.conj(np.fft.rfft2(tz[..., c], shape)) for c in range(3)]
        GM = np.conj(np.fft.rfft2(mh, shape))
        hit = (Gs, GM, t.shape[0], t.shape[1], tn, n)
        _TPL_FFT[key] = hit
    return hit


def find_char(im, tpls, y_range=(0.38, 0.85)):
    """回传 {'foot': (x, y) 屏宽比例, 'score'} 或 None。先在宽 270 找，再到 540 细调。
    加速：小人只会在画面中间偏下，只搜那一段；整张图的 FFT 只算一次，所有样板共用；样板的 FFT 也快取。"""
    if not tpls:
        return None
    small = as_arr(im, NW // 2)
    H = small.shape[0]
    ya, yb = int(H * y_range[0]), int(H * y_range[1])
    reg = small[ya:yb]
    Hr, Wr = reg.shape[:2]
    F = [np.fft.rfft2(reg[..., c]) for c in range(3)]
    FS = np.fft.rfft2(reg.sum(2))                    # 遮罩版 NCC：样板每个位置盖到的像素和、平方和
    FS2 = np.fft.rfft2((reg ** 2).sum(2))
    best = None
    for i, T in enumerate(tpls):
        if 'half' not in T:
            T['half'] = half(T['t'])
        Gs, GM, h, w, tn, n = _tpl_fft(T, (Hr, Wr))
        if h > Hr or w > Wr or tn < 1e-6 or n < 1:
            continue
        cut = (slice(0, Hr - h + 1), slice(0, Wr - w + 1))
        num = np.fft.irfft2(F[0] * Gs[0] + F[1] * Gs[1] + F[2] * Gs[2], (Hr, Wr))[cut]
        s1 = np.fft.irfft2(FS * GM, (Hr, Wr))[cut]
        s2 = np.fft.irfft2(FS2 * GM, (Hr, Wr))[cut]
        m = num / (np.sqrt(np.maximum(s2 - s1 * s1 / n, 1e-6)) * tn)
        y, x = np.unravel_index(int(np.argmax(m)), m.shape)
        sc = float(m[y, x])
        if best is None or sc > best[0]:
            best = (sc, x, y + ya, i)
    if best is None:
        return None
    _, x, y, i = best
    T = tpls[i]
    big = as_arr(im, NW)
    bs, bx, by = -2.0, 2 * x, 2 * y
    for dy in range(-4, 5, 2):                       # 先隔一格找（25 个位置），再在最好的附近细找（8 个）
        for dx in range(-4, 5, 2):
            sc = ncc_at(big, T['t'], 2 * x + dx, 2 * y + dy, T.get('m'))
            if sc > bs:
                bs, bx, by = sc, 2 * x + dx, 2 * y + dy
    cx, cy = bx, by
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dx or dy:
                sc = ncc_at(big, T['t'], cx + dx, cy + dy, T.get('m'))
                if sc > bs:
                    bs, bx, by = sc, cx + dx, cy + dy
    foot = ((bx + T['fx']) / NW, (by + T['fy']) / NW)
    # 第二道检查：小人一定戴红色毛线帽。比对分数会因为姿势（背面 / 侧面）掉到 0.4 左右，
    # 但位置其实是对的；这时看找到的位置上方有没有帽子的红色。
    hat = hat_red(small, foot)
    ok = bs >= 0.55 or (bs >= 0.30 and 0.06 <= hat <= 0.22)
    lost = not ok and (bs < 0.30 or hat < 0.03)     # 真的不见了（游戏结束、跳出奖励画面…）
    return {'foot': foot, 'score': bs, 'hat': hat, 'ok': ok, 'lost': lost}


def hat_red(small, foot):
    """小人脚底上方（帽子那一带）红色毛线帽像素的比例。small：宽 270 的影像。"""
    Wn = small.shape[1]
    fx, fy = foot[0] * Wn, foot[1] * Wn
    box = small[max(0, int(fy - 0.30 * Wn)):max(0, int(fy - 0.10 * Wn)), max(0, int(fx - 0.08 * Wn)):int(fx + 0.08 * Wn)]
    if not box.size:
        return 0.0
    r, g, b = box[..., 0], box[..., 1], box[..., 2]
    return float(((r > 140) & (g < 90) & (b < 90) & (r - g > 80)).mean())


# ================================================================ 目标
def _open(m):
    """3×3 开运算：去掉雪花、小点之类的细东西。"""
    p = np.pad(m, 1)
    e = np.ones_like(m)
    for dy in (0, 1, 2):
        for dx in (0, 1, 2):
            e &= p[dy:dy + m.shape[0], dx:dx + m.shape[1]]
    p = np.pad(e, 1)
    d = np.zeros_like(m)
    for dy in (0, 1, 2):
        for dx in (0, 1, 2):
            d |= p[dy:dy + m.shape[0], dx:dx + m.shape[1]]
    return d


def _label(m):
    H, W = m.shape
    lab = np.zeros((H, W), np.int32)
    sizes = [0]
    n = 0
    ys, xs = np.nonzero(m)
    for y0, x0 in zip(ys.tolist(), xs.tolist()):
        if lab[y0, x0]:
            continue
        n += 1
        cnt = 0
        dq = deque([(y0, x0)])
        lab[y0, x0] = n
        while dq:
            y, x = dq.popleft()
            cnt += 1
            for yy, xx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                if 0 <= yy < H and 0 <= xx < W and m[yy, xx] and not lab[yy, xx]:
                    lab[yy, xx] = n
                    dq.append((yy, xx))
        sizes.append(cnt)
    return lab, sizes


def _dilate(m):
    p = np.pad(m, 1)
    d = np.zeros_like(m)
    for dy in (0, 1, 2):
        for dx in (0, 1, 2):
            d |= p[dy:dy + m.shape[0], dx:dx + m.shape[1]]
    return d


def find_face(img, fx, fy, angle_deg, Wn, kind='cream', origin=None, offset=0.0):
    """用顶面的颜色找目标：几乎每个方块的顶面都是同一种奶油色 (≈250,237,205)；金币的顶面是金色。
    沿跳跃线往外走，第一块「不是脚下那块」的顶面，它的中心就是目标中心。"""
    Hn = img.shape[0]
    cream = face_mask(img, kind)
    cream[:int(0.25 * Hn)] = False                               # 上面是分数、雪山
    cream[int(fy + 0.08 * Wn):] = False                          # 脚下以下是之前的方块
    lab, sizes = _label(_dilate(cream))                          # 稍微膨胀，把顶面上细线分开的部分接起来
    cur = set()                                                  # 脚下那块顶面（可能被小人挡成两半）
    ya, yb = max(0, int(fy - 0.07 * Wn)), int(fy + 0.06 * Wn)
    xa, xb = max(0, int(fx - 0.12 * Wn)), int(fx + 0.12 * Wn)
    cur.update(int(v) for v in np.unique(lab[ya:yb, xa:xb]) if v)
    t = math.radians(angle_deg)
    min_area = 0.003 * Wn * Wn
    shape_ok = {}

    def is_face(L):                                              # 顶面（菱形/椭圆）高÷宽约 0.47~0.6；底座那圈是弯的扁带子
        if L not in shape_ok:
            ys, xs = np.nonzero(lab == L)
            w, h = xs.max() - xs.min() + 1, ys.max() - ys.min() + 1
            if kind == 'gold':                                   # 金币顶面：大的椭圆（窗户、灯笼、装饰都比较小）
                shape_ok[L] = _coin_shape(lab == L, Wn)
            else:
                shape_ok[L] = h / w >= 0.38 and w >= 0.12 * Wn
        return shape_ok[L]

    found = []
    for side in (1, -1):
        ux, uy = side * math.cos(t), -math.sin(t)
        first, best = None, None
        ox, oy = origin if origin else (fx, fy)                  # 沿跳跃线走的起点（预设 = 脚；也可以是脚下平台的中心）
        if offset:                                               # 跳跃线往旁边平移 offset（垂直方向）
            ox, oy = ox + offset * math.sin(t), oy + offset * side * math.cos(t)
        for s in range(2, int(1.3 * Wn)):
            if first is not None and s > first + 0.25 * Wn:
                break
            x, y = int(round(ox + ux * s)), int(round(oy + uy * s))
            if not (0 <= x < Wn and 0 <= y < Hn):
                break
            L = int(lab[y, x])
            if L and L not in cur and sizes[L] >= min_area and is_face(L):
                # 第一块碰到的可能是方块前面的装饰（例如炸鸡盘前面的荷包蛋，颜色跟顶面一样）；
                # 再往前看一小段，选最大的那一块才是真正的顶面
                if first is None:
                    first = s
                if best is None or sizes[L] > sizes[best[1]]:
                    best = (first, L)
        if best:
            found.append((best[0], side, best[1]))
    if not found:
        return None
    s, side, L = min(found)
    ys, xs = np.nonzero((lab == L) & cream)
    w = float(xs.max() - xs.min() + 1)
    if kind == 'gold' or (ys.max() - ys.min() + 1) / w > 0.7:
        # 金币的侧面上半部也是亮金色，重心会偏下；
        # 比正常顶面（高÷宽 ≈ 0.5）高很多：连到了同颜色的墙壁 → 用左右端点算中心
        cx, cy = map(float, face_center_extremes(ys, xs))
    else:
        cx, cy = float(xs.mean()), float(ys.mean())          # 完整的顶面：直接取重心
    if w < 0.12 * Wn or (cx - fx) * side <= 0 or cy >= fy:
        return None
    return {'center': (cx / Wn, cy / Wn), 'top': (cx / Wn, ys.min() / Wn), 'side': side, 'width': w / Wn,
            'method': 'face' if kind == 'cream' else 'gold'}


def face_center_extremes(ys, xs):
    """顶面中心 = 最左、最右两点的中点。菱形 / 椭圆的左右端点都在中心高度；
    每一列取「最高」的那一点，这样下面同颜色的墙壁、被小人挡住的部分都不影响。"""
    xl, xr = xs.min(), xs.max()
    yl = ys[xs <= xl + 1].min()
    yr = ys[xs >= xr - 1].min()
    return (xl + xr) / 2, (yl + yr) / 2


def cream_mask(img):
    r, g, b = img[..., 0], img[..., 1], img[..., 2]
    return (r > 225) & (g > 205) & (b > 165) & (r - b > 18) & (r - b < 80) & (r - g > 3) & (r - g < 30)


def gold_mask(img):
    """金币的顶面（亮金色 ≈ 250,200~240,70~140）；金币侧面比较暗（绿色值 < 175），不算。"""
    r, g, b = img[..., 0].astype(np.int16), img[..., 1].astype(np.int16), img[..., 2].astype(np.int16)
    return (r > 232) & (g > 178) & (g < 246) & (b < 165) & (r - b > 90) & (r - g > 6)


def _coin_shape(m, Wn):
    ys, xs = np.nonzero(m)
    if not len(xs):
        return False
    w, h = xs.max() - xs.min() + 1, ys.max() - ys.min() + 1
    return 0.4 <= h / w <= 0.75 and w >= 0.2 * Wn and len(xs) >= 0.3 * w * h


def face_mask(img, kind='cream'):
    return gold_mask(img) if kind == 'gold' else cream_mask(img)


def standing_face(im, foot, expect_width=None):
    """小人现在站的那块顶面的中心（屏宽比例）。
    - 只取「脚底下」那块顶面：在脚的周围一圈找奶油色，旁边别的方块（例如后面的炸鸡盘）不会混进来。
      找不到奶油色就找金色（金币）；都找不到就回传 None（不量，比量错好）。
    - 小人会挡住顶面中间，所以用顶面最左、最右两点（菱形 / 椭圆的左右端点都在中心高度）。
    - 顶面被萤幕边缘切掉一半时：用看得到的那一边 + 跳之前量到的顶面宽度（expect_width）推算中心。"""
    Wn = NW // 2
    img = as_arr(im, Wn)
    fx, fy = foot[0] * Wn, foot[1] * Wn
    H = img.shape[0]
    for kind in ('cream', 'gold'):                     # 先找奶油色顶面，没有再找金币的金色顶面
        cream = face_mask(img, kind)
        lab, sizes = _label(_dilate(cream))
        hits = {}
        for ang in np.linspace(-0.15 * np.pi, 1.15 * np.pi, 24):   # 脚的左、右、前方一圈（后面被身体挡住）
            for rad in (0.035, 0.05, 0.065):
                x = int(round(fx + np.cos(ang) * rad * Wn))
                y = int(round(fy + np.sin(ang) * rad * Wn * 0.55))
                if 0 <= x < Wn and 0 <= y < H and lab[y, x]:
                    L = int(lab[y, x])
                    hits[L] = hits.get(L, 0) + 1
        labs = [L for L, n in hits.items() if n >= 3 and sizes[L] >= 0.001 * Wn * Wn]
        if kind == 'gold':
            labs = [L for L in labs if _coin_shape(lab == L, Wn)]   # 盘子边、装饰也有金色：要像金币的大椭圆才算
        if labs:
            break
    if not labs:
        return None                                    # 脚下找不到顶面
    m = np.isin(lab, labs) & cream
    ys, xs = np.nonzero(m)
    keep = np.abs(xs - fx) <= 0.30 * Wn                # 保险：离脚太远的不算
    ys, xs = ys[keep], xs[keep]
    if len(xs) < 20:
        return None
    xl, xr = int(xs.min()), int(xs.max())
    cut_l, cut_r = xl <= 1, xr >= Wn - 2
    if (cut_l or cut_r) and expect_width:
        half = expect_width * Wn / 2
        if cut_l and not cut_r:
            cx, cy = xr - half, float(ys[xs >= xr - 1].min())
        elif cut_r and not cut_l:
            cx, cy = xl + half, float(ys[xs <= xl + 1].min())
        else:
            return None
        return {'center': (cx / Wn, cy / Wn), 'width': expect_width, 'cut': True}
    if xr - xl < 0.12 * Wn or (ys.max() - ys.min()) / (xr - xl) > 0.9:
        return None
    cx, cy = face_center_extremes(ys, xs)
    return {'center': (cx / Wn, cy / Wn), 'width': (xr - xl) / Wn}


def landing(im, tpls, jump, ch=None):
    """跳完之后量落点。jump = {'dir': (ux, uy) 跳跃方向单位向量, 'units': 原本要跳的距离}。
    回传 {'err': 沿跳跃方向偏了多少（+ 跳过头 / − 不够远，屏宽=1000）, 'traveled': 实际跳的距离}，量不到回传 None。"""
    ch = ch or find_char(im, tpls)
    if not ch or ch.get('lost'):
        return {'lost': True}                           # 找不到小人：可能掉下去了 / 游戏结束
    if not ch.get('ok'):
        return None                                     # 不太确定是不是小人：这跳不量
    face = standing_face(im, ch['foot'], jump.get('width'))
    if not face:
        # 脚下没有顶面：可能只是量不到，也可能是跳跌倒了（小人侧躺在地上，比对分数会变低）→ 交给程式配合分数判断
        return {'noface': True, 'score': round(ch['score'], 3)}
    ux, uy = jump['dir']
    dx = (ch['foot'][0] - face['center'][0]) * 1000
    dy = (ch['foot'][1] - face['center'][1]) * 1000
    err = dx * ux + dy * uy
    if abs(err) > face['width'] * 1000 * 0.7:           # 偏太多：可能不是站在这块上，不采用
        return None
    # 偏超过顶面一半：多半是掉下去了（小人倒在边上）。方向是对的，但量到的距离不可靠 → 只算到上限
    cap = face['width'] * 1000 * 0.45
    fell = abs(err) > cap
    used = max(-cap, min(cap, err))
    return {'err': used, 'raw_err': err, 'fell': fell, 'traveled': jump['units'] + used,
            'foot': [round(v, 4) for v in ch['foot']], 'face': [round(v, 4) for v in face['center']],
            'score': round(ch['score'], 3)}


def find_target(im, foot, angle_deg=30, diff_thr=45):
    """foot：屏宽比例。回传 {'center': (x, y) 屏宽比例, 'top', 'side', 'width'} 或 None。
    先用奶油色顶面找；找不到（例如金币）再用「物体外形」的方法。"""
    Wn = NW // 2
    img = as_arr(im, Wn)
    Hn = img.shape[0]
    fx, fy = foot[0] * Wn, foot[1] * Wn
    face = find_face(img, fx, fy, angle_deg, Wn) or find_face(img, fx, fy, angle_deg, Wn, 'gold')   # 没有奶油色顶面 → 金币
    if not face:
        # 小人站在平台边边时，从脚出发的 30° 线会从小方块旁边擦过去（上次就这样漏掉一个小鼓）。
        # 游戏是从「平台中心」沿 30° 摆下一个方块的 → 改从脚下平台的中心再找一次
        cur = standing_face(im, foot)
        if cur:
            cx0, cy0 = cur['center'][0] * Wn, cur['center'][1] * Wn
            if math.hypot(cx0 - fx, cy0 - fy) > 0.02 * Wn:
                face = (find_face(img, fx, fy, angle_deg, Wn, origin=(cx0, cy0))
                        or find_face(img, fx, fy, angle_deg, Wn, 'gold', origin=(cx0, cy0)))
    if not face:
        # 还是没有：把跳跃线往两旁平移一点点再找（离原本的线越近越优先），最多偏屏宽的 9%
        for off in (0.03, -0.03, 0.06, -0.06, 0.09, -0.09):
            face = (find_face(img, fx, fy, angle_deg, Wn, offset=off * Wn)
                    or find_face(img, fx, fy, angle_deg, Wn, 'gold', offset=off * Wn))
            if face:
                face['method'] = face['method'] + '_band'
                break
    if face:
        return face
    y0 = int(0.18 * Hn)
    y1 = min(Hn, int(fy + 0.08 * Wn))
    if y1 - y0 < 20:
        return None
    reg = img[y0:y1]
    bg = np.median(reg, axis=1, keepdims=True)                  # 每一列的背景色（渐层背景）
    m = np.abs(reg - bg).sum(2) > diff_thr
    cx0, cx1 = int(fx - 0.11 * Wn), int(fx + 0.11 * Wn)         # 挖掉小人
    cy0, cy1 = int(fy - 0.32 * Wn) - y0, int(fy + 0.015 * Wn) - y0
    excl = np.zeros_like(m)
    excl[max(0, cy0):max(0, cy1), max(0, cx0):max(0, cx1)] = True
    m &= ~excl
    m = _open(m)
    lab, sizes = _label(m)

    # 小人脚下那个方块（包括它上面的装饰，例如椰子树）
    cur = set()
    for dy in (0.01, 0.03, 0.05):
        yy = int(fy + dy * Wn) - y0
        if 0 <= yy < lab.shape[0]:
            for dx in (-0.04, 0, 0.04):
                xx = int(fx + dx * Wn)
                if 0 <= xx < Wn and lab[yy, xx]:
                    cur.add(int(lab[yy, xx]))

    t = math.radians(angle_deg)
    min_size = 0.002 * Wn * Wn

    def face_center(L, side):
        """量这个物体的顶面：回传 (cx, cy, 顶点y, 顶面宽) 或 None。"""
        ys, xs = np.nonzero(lab == L)
        keep = (xs - fx) * side > 0.1 * Wn                      # 只看目标那一侧（可能跟脚下方块连在一起）
        ys, xs = ys[keep], xs[keep]
        if not len(ys):
            return None
        top = int(ys.min())
        tx = float(xs[ys <= top + 1].mean())
        # 从顶点往下，每一列取包含中心那一段的宽度。菱形 / 椭圆顶面越往下越宽，
        # 到顶面中心那一列之后就是侧面，宽度不再增加 → 第一个「宽度停止增加」的列就是中心高度。
        comp = lab == L
        xc = int(round(tx))
        widths = []
        for k in range(0, int(0.3 * Wn)):
            y = top + k
            if y >= comp.shape[0]:
                break
            row = comp[y]
            if not (0 <= xc < Wn) or not row[xc]:
                hits = np.nonzero(row[max(0, xc - 3):xc + 4])[0]
                if not len(hits):
                    break
                xc = max(0, xc - 3) + int(hits[len(hits) // 2])
            l = xc
            while l > 0 and row[l - 1]:
                l -= 1
            r = xc
            while r < Wn - 1 and row[r + 1]:
                r += 1
            widths.append(r - l + 1)
        kc = None
        for k in range(2, len(widths) - 4):
            if widths[k + 4] - widths[k] <= 2:
                kc = k
                break
        if kc is None:
            return None
        w = widths[kc]
        if w < 0.15 * Wn:                                      # 太窄：雪花、小装饰
            return None
        # 方块的顶面都是奶油色 / 白色 / 金色；椰子树、草是绿的，水是蓝的 → 不是方块
        yy, xx = top + kc - max(2, kc // 2), int(round(tx))   # 顶点和中心之间，一定在顶面上
        patch = img[y0 + yy - 1:y0 + yy + 2, max(0, xx - 2):xx + 3].reshape(-1, 3)
        if not len(patch):
            return None
        r, g, b = patch.mean(0)
        if not (r > 160 and g <= r + 10 and b <= r + 10):
            return None
        return tx, top + kc, top, w

    # 沿跳跃线往外走：先经过小人（挖掉的区域）和脚下的方块，看到一段真正的背景之后，
    # 碰到的第一个「像方块」的物体就是目标。太窄的（装饰）跳过继续找。
    # （两个方块在画面上常常连在一起，所以不能只靠「连通区块」来区分。）
    found = []
    for side in (1, -1):
        ux, uy = side * math.cos(t), -math.sin(t)
        gap = 0
        skip = set()
        for s in range(2, int(1.2 * Wn)):
            x, y = int(round(fx + ux * s)), int(round(fy + uy * s)) - y0
            if not (0 <= x < Wn and 0 <= y < lab.shape[0]):
                break
            if excl[y, x]:
                continue
            L = int(lab[y, x])
            if not L or L in skip:
                gap += 1
                continue
            if gap >= 2 and sizes[L] >= min_size and (L not in cur or s >= 0.25 * Wn):
                fc = face_center(L, side)
                if fc:
                    found.append((L in cur, s, side, fc))
                    break
                skip.add(L)
                gap = 0
    if not found:
        return None
    # 优先选「没有跟脚下方块连在一起」的那一个，再选比较近的
    _, s, side, (cx, cyl, top, w) = min(found, key=lambda f: (f[0], f[1]))
    ty, cy = top + y0, cyl + y0
    if not (ty < cy < ty + 0.4 * Wn) or (cx - fx) * side <= 0 or cy > fy:
        return None
    return {'center': (cx / Wn, cy / Wn), 'top': (cx / Wn, ty / Wn), 'side': side, 'width': w / Wn, 'method': 'shape'}


# ================================================================ 目标记忆
# 规则（奶油色顶面）偶尔会认错或认不出某种方块。你手动画线时，如果 AI 当时找不到目标、
# 或 AI 的终点跟你画的差很多，就把你画的终点附近那块方块记下来（含中心在哪里）。
# 之后遇到同一种方块，就用记忆比对。
MEM_W, MEM_H = 0.34, 0.26          # 记忆样板大小（屏宽比例），中心放在样板中间偏下一点
MEM_DISAGREE = 0.05                # AI 跟你画的终点差超过屏宽的 5% 才算「AI 不会」


def build_target_memory(store, max_n=20, scan=150):
    mem = []
    tw, th = round(MEM_W * NW), round(MEM_H * NW)
    for rec in reversed(store.recs):
        scan -= 1
        if scan <= 0 or len(mem) >= max_n:
            break
        if rec.get('auto'):
            continue
        p = rec.get('pred') or {}
        b = rec['b']
        if p.get('center') and math.hypot(p['center'][0] - b[0], p['center'][1] - b[1]) <= MEM_DISAGREE:
            continue                                   # AI 当时就对了，不用记
        try:
            img = as_arr(store.shot(rec), NW)
        except Exception:  # noqa: BLE001
            continue
        cx, cy = b[0] * NW, b[1] * NW
        x0, y0 = round(cx - tw / 2), round(cy - th * 0.55)
        if x0 < 0 or y0 < 0 or x0 + tw > img.shape[1] or y0 + th > img.shape[0]:
            continue
        crop = img[y0:y0 + th, x0:x0 + tw]
        if any(ncc_at(crop, M['t'], 0, 0) > 0.9 for M in mem):
            continue                                   # 这种方块已经记过了
        mem.append({'t': crop, 'half': half(crop), 'cx': cx - x0, 'cy': cy - y0, 'id': rec['id']})
    return mem


def find_target_memory(im, foot, mem, angle_deg=30):
    """在小人斜上方、靠近跳跃线的地方找记忆里的方块。回传 {'center', 'score', 'side'} 或 None。"""
    if not mem:
        return None
    small = as_arr(im, NW // 2)
    Wn = small.shape[1]
    fx, fy = foot[0] * Wn, foot[1] * Wn
    ya, yb = max(0, int(fy - 0.85 * Wn)), int(fy + 0.05 * Wn)
    reg = small[ya:yb]
    t = math.tan(math.radians(angle_deg))
    best = None
    for M in mem:
        m = ncc_map(reg, M['half'])
        if m is None:
            continue
        # 只接受中心落在跳跃线附近、在小人斜上方的位置
        hh, ww = m.shape
        ys, xs = np.mgrid[0:hh, 0:ww]
        ccx = xs + M['cx'] / 2
        ccy = ys + ya + M['cy'] / 2
        dx, dy = ccx - fx, fy - ccy
        ok = (np.abs(dx) >= 0.12 * Wn) & (dy > 0) & (np.abs(dy - np.abs(dx) * t) <= 0.06 * Wn + 0.12 * np.abs(dx) * t)
        if not ok.any():
            continue
        mm = np.where(ok, m, -2)
        y, x = np.unravel_index(int(np.argmax(mm)), mm.shape)
        sc = float(mm[y, x])
        if best is None or sc > best[0]:
            best = (sc, (ccx[y, x]) / Wn, (ccy[y, x]) / Wn, M['id'])
    if not best:
        return None
    sc, cx, cy, mid = best
    return {'center': (cx, cy), 'score': sc, 'side': 1 if cx > foot[0] else -1, 'mem_id': mid}


# ================================================================ 预测 / 统计
def shadow_stats(store, n=10):
    """最近 n 笔「你画线、AI 也有预测」的纪录：AI 距离 / 你的距离 的误差。"""
    rs = [r for r in store.recs if not r.get('auto') and r.get('pred') and r['units'] > 0][-n:]
    if not rs:
        return {'n': 0}
    errs = [(r['pred']['units'] - r['units']) / r['units'] for r in rs]
    ratio = float(np.median([r['units'] / r['pred']['units'] for r in rs if r['pred']['units'] > 0]))
    med = float(np.median(np.abs(errs)))
    return {'n': len(rs), 'med': med, 'ratio': ratio, 'ok': len(rs) >= MIN_SHADOW and med <= GOOD_ERR}


def learned_angle(store, n=20):
    """从你最近画的线学跳跃角度（中位数）；不够 5 条就回传 None。"""
    angs = []
    for r in store.recs[-60:]:
        if r.get('auto'):
            continue
        dx, dy = r['b'][0] - r['a'][0], r['b'][1] - r['a'][1]
        if dy > 0:
            dx, dy = -dx, -dy
        a = math.degrees(math.atan2(-dy, abs(dx)))
        if 15 <= a <= 45 and math.hypot(dx, dy) > 0.1:
            angs.append(a)
    angs = angs[-n:]
    return float(np.median(angs)) if len(angs) >= 5 else None


def predict(im, tpls, cfg, store, char_thr=0.55, ch=None, mem=None):
    """回传预测 dict（失败时 'err' 说明原因）。ch：已经找过的小人（省一次）。"""
    ch = ch or find_char(im, tpls)
    if not ch:
        return {'err': '还没有小人模板（先自己画线玩几跳）'}
    if not ch.get('ok'):
        return {'err': f'找不到小人（信心 {ch["score"]:.2f}）', 'score': ch['score']}
    ang = learned_angle(store) or cfg.get('jump_angle_deg', 30)
    tg = find_target(im, ch['foot'], ang)
    if mem:
        mm = find_target_memory(im, ch['foot'], mem, ang)
        if mm:
            far = (not tg) or math.hypot(mm['center'][0] - tg['center'][0], mm['center'][1] - tg['center'][1]) > 0.06
            # 规则找不到 → 记忆够像就用；规则找到但跟「你纠正过的那种方块」很像却不同位置 → 相信记忆
            if (not tg and mm['score'] >= 0.75) or (tg and far and mm['score'] >= 0.93):
                tg = {'center': mm['center'], 'top': mm['center'], 'side': mm['side'],
                      'width': (tg or {}).get('width', 0.3), 'method': 'memory', 'mem_score': mm['score']}
    if not tg:
        return {'err': '找不到目标方块', 'foot': ch['foot'], 'score': ch['score']}
    fx, fy = ch['foot']
    cx, cy = tg['center']
    dx, dy = cx - fx, cy - fy
    raw_units = math.hypot(dx, dy) * 1000
    if cfg.get('gui_proj', True):                 # 跟画线时的算法一样：投影到比较接近的跳跃方向
        t = math.radians(cfg.get('jump_angle_deg', 30))
        raw_units = max(abs(dx * math.cos(t) - dy * math.sin(t)), abs(-dx * math.cos(t) - dy * math.sin(t))) * 1000
    st = shadow_stats(store)
    # 依你的画线习惯修正比例；一旦有足够的落点资料（真正的物理结果），就不需要了
    corr = st['ratio'] if st['n'] >= 5 and land_count(store) < MIN_LAND else 1.0
    units = raw_units * corr
    cur = standing_face(im, ch['foot'])                   # 小人现在站的方块（小平台通常比较矮，跳法不太一样）
    cur_w = cur['width'] if cur else 0.0
    ms = ms_for(units, tg['side'], fy, cfg, cur_w)
    return {'foot': ch['foot'], 'center': tg['center'], 'top': tg['top'], 'side': tg['side'],
            'score': ch['score'], 'raw_units': raw_units, 'units': units, 'corr': corr, 'ms': ms, 'angle': ang,
            'width': tg.get('width', 0), 'method': tg.get('method', 'face'), 'mem_score': tg.get('mem_score'),
            'cur_width': cur_w}


MIN_LAND = 6


def land_count(store):
    return sum(1 for r in store.recs if r.get('land'))


def _jump_side(r):
    return 1.0 if (r['b'][0] - r['a'][0]) > 0 else -1.0


SMALL_FACE = 0.22    # 顶面宽度小于屏宽的 22% = 小平台（通常也比较矮）


def ms_for(units, side, foot_y, cfg, cur_width=None):
    """按压时间 = k × 距离 + b（+ 左右方向修正 + 小人高度修正 + 从小平台起跳的修正，自动校准学到才有）。
    x_shift：瞄准点往右挪多少（屏宽 = 1000），由游戏的 Perfect 判定学来（见 x_shift_update）。"""
    small = 1.0 if (cur_width and cur_width < SMALL_FACE) else 0.0
    units = units + cfg.get('x_shift', 0) * side * math.cos(math.radians(cfg.get('jump_angle_deg', 30)))
    ms = (units * cfg['k'] + cfg['b'] + cfg.get('k_side', 0) * side
          + cfg.get('k_foot', 0) * (foot_y - cfg.get('foot0', foot_y)) + cfg.get('k_small', 0) * small)
    return int(round(max(cfg.get('min_ms', 150), min(cfg.get('max_ms', 2500), ms))))


def _robust_lstsq(X, y, min_keep):
    keep = np.ones(len(y), bool)
    w = None
    for _ in range(2):                                   # 去掉离群的（例如量错的那几跳）再算一次
        w, *_ = np.linalg.lstsq(X[keep], y[keep], rcond=None)
        res = np.abs(X @ w - y)
        mad = np.median(res[keep]) + 1e-6
        keep = res <= max(3 * mad, 15)
        if keep.sum() < min_keep:
            return None, None
    return w, keep


K_RANGE, B_RANGE = (0.6, 2.0), (0.0, 450.0)       # k、b 的合理范围（b = servo 下压的时间，不会是负的）
K_DEFAULT, B_DEFAULT = 1.0, 200                     # 设定不合理时重设的值（之前几次资料大约 k≈1.0、b≈50~270）


def sane_calibration(cfg):
    """k、b 在合理范围内吗？（学坏的例子：k = 0.30、b = 524，等于不管多远都按差不多久）"""
    return K_RANGE[0] <= cfg.get('k', 0) <= K_RANGE[1] and B_RANGE[0] <= cfg.get('b', 0) <= B_RANGE[1]
MS_SPREAD_FOR_B = 150                                # 按压时间至少要有这么大的差别，才重新估 b


def touch_offset(recs):
    """平常手机认到的按压比要求的多几 ms（最近 100 跳的中位数）。旧触控笔约 -14、v6 触控笔约 +14。"""
    d = [r['touch']['touch_ms'] - r['ms'] for r in recs[-100:] if 'touch_ms' in (r.get('touch') or {})]
    return float(np.median(d)) if len(d) >= 10 else 0.0


def touch_glitch(rec, offset=0.0):
    """手机认到的按压时间跟平常差太多（> 40 ms）：触控笔这一下没按好，不拿来校准。"""
    t = rec.get('touch') or {}
    return 'touch_ms' in t and abs(t['touch_ms'] - rec['ms'] - offset) > 40


def _land_recs(store, cfg, n):
    since = (cfg or {}).get('calib_since', 0) or 0   # 「调整了装置」之后的资料才算
    off = touch_offset(store.recs)
    return [r for r in store.recs if r.get('land') and (r.get('t_press') or 0) >= since and not touch_glitch(r, off)][-n:]


def fit_land(store, n=80, cfg=None):
    """用量到的落点拟合按压时间。
    注意方向：按压时间是程序精确控制的（没有误差），误差都在「实际跳了多远」，
    所以要拟合「跳多远 = a × ms + c」再换算回 ms = k × 距离 + b（k = 1/a）。
    反过来拟合会让 k 系统性偏小、越学越歪。
    按压时间的范围不够大时，b 估不准：这时只估 k、b 沿用目前的值。
    资料够多时，再试「左右方向修正」和「小人高度修正」，用一半资料学、另一半测，真的比较准才采用。"""
    cfg = cfg or {}
    rs = _land_recs(store, cfg, n)
    if len(rs) < MIN_LAND:
        return None
    t = np.array([r['land']['traveled'] for r in rs], float)
    ms = np.array([r['ms'] for r in rs], float)
    side = np.array([_jump_side(r) for r in rs])
    fy = np.array([r['a'][1] for r in rs], float)
    cw = np.array([((r.get('pred') or {}).get('cur_width') or 0) for r in rs], float)
    small = ((cw > 0) & (cw < SMALL_FACE)).astype(float)
    f0 = float(np.median(fy))
    if ms.max() - ms.min() < MS_SPREAD_FOR_B:
        b = float(cfg.get('b', 150))
        u = (ms - b - cfg.get('k_side', 0) * side - cfg.get('k_foot', 0) * (fy - cfg.get('foot0', f0))
             - cfg.get('k_small', 0) * small)
        keep = np.ones(len(t), bool)
        for _ in range(2):
            a = float((u[keep] * t[keep]).sum() / max(1e-6, (u[keep] ** 2).sum()))
            res = np.abs(a * u - t)
            keep = res <= max(3 * np.median(res[keep]), 15)
        if a <= 0:
            return None
        k = 1.0 / a
        rms_t = float(np.sqrt(((a * u[keep] - t[keep]) ** 2).mean()))
        return {'k': k, 'b': b, 'k_side': cfg.get('k_side', 0.0), 'k_foot': cfg.get('k_foot', 0.0),
                'k_small': cfg.get('k_small', 0.0), 'foot0': cfg.get('foot0', f0), 'terms': 'k-only',
                'rms': rms_t * k, 'cv': rms_t * k, 'n': int(keep.sum())}

    cols = {'base': [ms, np.ones_like(ms)]}
    if len(rs) >= 30 and (side > 0).sum() >= 8 and (side < 0).sum() >= 8:
        cols['side'] = cols['base'] + [side]
    # （以前还有「小人高度修正」：最后一次资料里系数在 -1100 ~ +780 之间乱跳，跟距离太相关，已拿掉）
    if len(rs) >= 30 and small.sum() >= 6:               # 有够多「从小平台起跳」的资料
        cols['small'] = cols['base'] + [small]
        if 'side' in cols:
            cols['side+small'] = cols['side'] + [small]

    def cv_rms(c):
        X = np.vstack(c).T
        idx = np.arange(len(t))
        errs = []
        for part in (idx % 2 == 0, idx % 2 == 1):
            w, _ = _robust_lstsq(X[~part], t[~part], len(c) + 2)
            if w is None:
                return 1e9
            errs.append(np.abs(X[part] @ w - t[part]))
        e = np.concatenate(errs)
        e = e[e <= max(3 * np.median(e), 15)]
        return float(np.sqrt((e ** 2).mean()))

    best, best_cv = 'base', cv_rms(cols['base'])
    for name in ('side', 'small', 'side+small'):
        if name in cols:
            cv = cv_rms(cols[name])
            if cv < best_cv * 0.95:                      # 至少准 5% 才值得多学一项
                best, best_cv = name, cv
    X = np.vstack(cols[best]).T
    w, keep = _robust_lstsq(X, t, MIN_LAND)
    if w is None or w[0] <= 0:
        return None
    a, c = float(w[0]), float(w[1])
    k, b = 1.0 / a, -c / a
    names = {'base': [], 'side': ['side'], 'small': ['small'], 'side+small': ['side', 'small']}[best]
    coef = {n: -float(w[2 + j]) / a for j, n in enumerate(names)}
    if not (B_RANGE[0] <= b <= B_RANGE[1]):
        # b 超出合理范围：不能只把 b 夹住、k 却用拟合的（两个数字会对不上，按压时间整个偏掉）。
        # 改成 b 固定在边界，重新只估 k（左右 / 小平台修正照样扣掉）。
        b = float(min(B_RANGE[1], max(B_RANGE[0], b)))
        u = ms - b - coef.get('side', 0.0) * side - coef.get('small', 0.0) * small
        kk = np.ones(len(t), bool)
        for _ in range(2):
            a2 = float((u[kk] * t[kk]).sum() / max(1e-6, (u[kk] ** 2).sum()))
            res = np.abs(a2 * u - t)
            kk = res <= max(3 * np.median(res[kk]), 15)
        if a2 <= 0:
            return None
        k = 1.0 / a2
        rms_t = float(np.sqrt(((a2 * u[kk] - t[kk]) ** 2).mean()))
        return {'k': k, 'b': b, 'k_side': coef.get('side', 0.0), 'k_foot': 0.0, 'k_small': coef.get('small', 0.0),
                'foot0': f0, 'terms': best + '(b 到边界)', 'rms': rms_t * k, 'cv': best_cv * k, 'n': int(kk.sum())}
    rms_t = float(np.sqrt(((X[keep] @ w - t[keep]) ** 2).mean()))
    return {'k': k, 'b': b, 'k_side': coef.get('side', 0.0), 'k_foot': 0.0,
            'k_small': coef.get('small', 0.0), 'foot0': f0, 'terms': best,
            'rms': rms_t * k, 'cv': best_cv * k, 'n': int(keep.sum())}


def calibration_update(store, cfg, rec):
    """跳完量到落点后，算新的 k、b（含合理范围和每次最多变多少）。回传 (新参数 dict, 说明) 或 (None, '')。"""
    f = fit_land(store, cfg=cfg)
    fresh = len(_land_recs(store, cfg, 999)) < 15           # 刚重新校准：允许变化大一点
    if f and f['rms'] < (60 if fresh else 30):           # 刚重新校准时资料比较乱，也先用（下面有每次变动上限）
        new = {'k': f['k'], 'b': f['b'], 'k_side': f['k_side'], 'k_foot': f['k_foot'], 'foot0': f['foot0'],
               'k_small': f.get('k_small', 0.0)}
        base_terms = f['terms'].replace('(b 到边界)', '')
        terms = {'base': '', 'side': ' + 左右修正', 'small': ' + 小平台修正',
                 'side+small': ' + 左右修正 + 小平台修正', 'k-only': '（只调 k）'}[base_terms]
        if '(b 到边界)' in f['terms']:
            terms += '（b 到边界，只调 k）'
        how = f'（{f["n"]} 跳拟合{terms}，误差 ±{f["rms"]:.0f} ms）'
    else:
        traveled = rec['land']['traveled']
        if traveled < 50:
            return None, ''
        if not fresh and abs(rec['land']['err'] - (rec.get('aim') or 0)) / max(1.0, rec['units']) > TOUCH_GLITCH:
            return None, ''                               # 偏太多：多半是按压没被完整认到，不拿这一跳来修
        cw = (rec.get('pred') or {}).get('cur_width') or 0
        corr = (cfg.get('k_side', 0) * _jump_side(rec) + cfg.get('k_foot', 0) * (rec['a'][1] - cfg.get('foot0', rec['a'][1]))
                + cfg.get('k_small', 0) * (1.0 if 0 < cw < SMALL_FACE else 0.0))
        miss = rec['ms'] - (cfg['k'] * traveled + cfg['b'] + corr)       # 这跳多按（+）或少按（−）了几 ms
        b_try = cfg['b'] + 0.7 * miss
        if fresh and B_RANGE[0] <= b_try <= B_RANGE[1]:
            # 刚调整过装置：主要变的是触控笔的行程时间（b），先修 b，资料够了再一起拟合 k
            new = {'k': cfg['k'], 'b': b_try}
            how = '（单跳修正 b）'
        else:                                            # b 已经到上下限（或资料够多了）：改修 k
            k_true = (rec['ms'] - cfg['b'] - corr) / traveled
            new = {'k': cfg['k'] + 0.6 * (k_true - cfg['k'])}
            how = '（单跳修正）'
    # 合理范围 + 每次最多变多少（避免一次量错或资料太少就大幅偏掉）
    step = 0.35 if fresh else 0.05                      # 平常每次 k 最多变 5%（以前 15%，连续几次就失控）
    k_old = cfg['k']
    new['k'] = float(min(K_RANGE[1], max(K_RANGE[0], min(k_old * (1 + step), max(k_old * (1 - step), new['k'])))))
    if 'b' in new:
        b_old = cfg['b']
        db = 120 if fresh else 20
        new['b'] = float(min(B_RANGE[1], max(B_RANGE[0], min(b_old + db, max(b_old - db, new['b'])))))
    new = {key: (round(v, 4) if key in ('k', 'foot0') else round(v, 1) if key in ('k_side', 'k_foot', 'k_small') else round(v))
           for key, v in new.items()}
    return new, how


# ================================================================ 手机没反应的按压
# 触控笔偶尔没被手机认到（小人根本没跳），或晚一点才认到（跳得特别近）。以前程序把「没跳」的画面
# 当成落点去量、拿去校准，k、b 会被带歪，还会误触发「装置变了」重新校准。
NOJUMP_DIFF = 2.5       # 按前、按后两张小灰阶图平均差小于这个 = 画面没变（真的跳过最少也有 5 以上；只有雪花飘约 0.5）
TOUCH_GLITCH = 0.15     # 偏超过 15%：多半是按压没被完整认到（触控笔接触不良），不拿来做单跳校准、不算「装置变了」


def is_result_screen(im):
    """游戏结束后跳出来的结果视窗（「Keep Jumping」、折扣券…）：整个画面被盖暗。
    结果视窗平均亮度约 30～79；正常游戏画面：绿色背景 161 以上、蓝紫色夜晚背景 117～133。"""
    if im is None:
        return False
    # 12/8 换成蓝紫色夜晚背景：正常画面亮度 117～133（以前绿色 161 以上），结果视窗 30～79 → 门槛 95
    return float(np.asarray(im.convert('L').resize((54, 120)), dtype=np.float32).mean()) < 95


def scene_small(im):
    return np.asarray(im.convert('L').resize((60, 132)), dtype=np.float32)


def scene_diff(before_small, im):
    """按之前的小图 vs 现在的画面，平均差多少（越小越像同一个画面）。"""
    if before_small is None or im is None:
        return None
    return float(np.abs(before_small - scene_small(im)).mean())


def touch_stats(store, n=30):
    """最近 n 次 AI 按压里，手机没反应几次。"""
    rs = [r for r in store.recs if r.get('auto')][-n:]
    return sum(1 for r in rs if r.get('no_jump')), len(rs)


# ================================================================ 用游戏的 Perfect 判定修正瞄准
# 量落点（小人脚的位置、顶面中心）有几个像素的左右偏差，自动校准看不出来（它只看量到的结果）。
# 但游戏自己的判定看得出来：没拿到 Perfect 的那几跳，偏的方向应该左右各半；
# 如果「往左跳都跳过头、往右跳都不够远」（= 落点都偏左），就是瞄准点整个偏了 → 往右挪一点，反之亦然。
# 大平台容许误差大看不出来，小平台（容许误差小）就会常常没拿到 Perfect。
X_SHIFT_STEP = 3.0      # 每次没拿到 Perfect 挪多少（屏宽 = 1000）
X_SHIFT_MAX = 40.0


def _miss_x(rec):
    """这跳没拿到 Perfect 时，落点偏左（-1）还是偏右（+1）；不算的回传 0。"""
    land, gain = rec.get('land') or {}, rec.get('score_gain')
    if gain is None or not (1 <= gain <= 4) or rec.get('aim') or rec.get('end_game'):
        return 0                                   # 拿到 Perfect / 没分数 / 故意偏离的不算
    err = land.get('err')
    if err is None or land.get('perfect_fix') or abs(err) < 10:
        return 0
    side = _jump_side(rec)
    return 1 if err * side > 0 else -1             # 往右跳跳过头 / 往左跳不够远 = 偏右


def press_residual(rec, cfg):
    """这一跳实际跳的距离，比「这个按压时间照校准应该跳多远」多（+）或少（-）几个单位。
    很负（< -20）= 按压没问题但游戏少算了蓄力（12/8：没拿到 Perfect 的都是这种，约 -36，手机越热越多）。"""
    land = rec.get('land') or {}
    if 'traveled' not in land or not cfg.get('k'):
        return None
    side = _jump_side(rec)
    cw = (rec.get('pred') or {}).get('cur_width') or 0
    small = 1.0 if 0 < cw < SMALL_FACE else 0.0
    expect = (rec['ms'] - cfg['b'] - cfg.get('k_side', 0) * side - cfg.get('k_small', 0) * small) / cfg['k']
    return land['traveled'] - expect


def x_shift_update(cfg, rec):
    """跳完、知道有没有 Perfect 之后呼叫。回传新的 x_shift，或 None（不用改）。
    「游戏少算蓄力」的短跳不算：它不是瞄偏，拿来修左右只会越修越歪（12/8 一局从 0 涨到 17）。"""
    mx = _miss_x(rec)
    if not mx:
        return None
    res = press_residual(rec, cfg)
    if res is not None and res < -20:
        return None
    new = float(cfg.get('x_shift', 0)) - mx * X_SHIFT_STEP
    return round(max(-X_SHIFT_MAX, min(X_SHIFT_MAX, new)), 1)


def x_shift_initial(store):
    """第一次用：从以前 Perfect 的那几跳估一个起始值（量到的脚 - 顶面中心，左右方向的中位数）。"""
    xs = []
    for r in store.recs[-150:]:
        land = r.get('land') or {}
        if (r.get('score_gain') or 0) >= 5 and not r.get('aim') and land.get('foot') and land.get('face') \
                and not land.get('perfect_fix'):
            xs.append((land['foot'][0] - land['face'][0]) * 1000)
    if len(xs) < 10:
        return 0.0
    return round(max(-X_SHIFT_MAX, min(X_SHIFT_MAX, float(np.median(xs)))), 1)


def bias_alarm(store, cfg, n=5, thr=0.05):
    """最近 n 跳的落点都往同一边偏超过 thr：装置可能变了（例如换了按压角度）。
    触发后要再累积 10 跳以上才会再触发（不然会一直清掉资料、永远学不起来）。"""
    if len(_land_recs(store, cfg, 999)) < 10:
        return False
    def pct(r):
        return (r['land']['err'] - (r.get('aim') or 0)) / max(1.0, r['land']['traveled'] - r['land']['err'])
    # 偏超过 15% 的多半是触控笔没按好（不是装置变了），不算进来
    rs = [r for r in _land_recs(store, cfg, 999) if abs(pct(r)) <= TOUCH_GLITCH][-n:]
    if len(rs) < n:
        return False
    ps = [pct(r) for r in rs]
    return all(p > thr for p in ps) or all(p < -thr for p in ps)


def land_stats(store, n=10):
    rs = [r for r in store.recs if r.get('land')][-n:]
    if not rs:
        return None
    # 故意不跳正中的那几跳：扣掉故意偏的量，只算「没跳到想跳的地方」的误差
    errs = [abs(r['land']['err'] - r.get('aim', 0)) / max(1.0, r['land']['traveled'] - r['land']['err']) for r in rs]
    return {'n': len(rs), 'mean': float(np.mean(errs)), 'last': rs[-1]['land']['err'] - rs[-1].get('aim', 0)}


def fit_kb(store, proj=True):
    rs = [r for r in store.recs if r.get('r') is not None and r.get('est') and r['units'] > 0]
    n = len(rs)
    cnt = {-1: 0, 0: 0, 1: 0}
    for r in rs:
        cnt[r['r']] = cnt.get(r['r'], 0) + 1
    if n < 8:
        return {'n': n, 'cnt': cnt}
    x = np.array([r['units'] for r in rs], float)
    y = np.array([r['est'] for r in rs], float)
    if x.max() - x.min() < 100:                 # 距离都差不多，算不出斜率
        return {'n': n, 'cnt': cnt, 'bad': True}
    den = n * (x * x).sum() - x.sum() ** 2
    k = (n * (x * y).sum() - x.sum() * y.sum()) / den
    b = (y.sum() - k * x.sum()) / n
    rms = float(np.sqrt(((x * k + b - y) ** 2).mean()))
    if k <= 0:
        return {'n': n, 'cnt': cnt, 'bad': True}
    return {'n': n, 'cnt': cnt, 'k': float(k), 'b': float(b), 'rms': rms}


# ================================================================ 导出
def select_shots(recs, max_n=60, n_last=5, n_sample=8):
    """精简导出：挑出「有用」的那几跳（只带它们的截图）。回传 {id: [原因, ...]}，依重要程度挑，最多 max_n 跳。
    数字资料（log.json）还是每一跳都有，只是截图挑过。"""
    pick = {}

    def add(r, why):
        if r['id'] in pick:
            pick[r['id']].append(why)
        elif len(pick) < max_n:
            pick[r['id']] = [why]
    rule_lists = [[] for _ in range(8)]
    for i, r in enumerate(recs):
        land, gain, aim = r.get('land') or {}, r.get('score_gain'), r.get('aim') or 0
        p = r.get('pred') or {}
        if r.get('no_jump'):
            rule_lists[0].append((r, '手机没反应'))
        if r.get('fell') or gain == 0 or (r.get('auto') and not land and not r.get('no_jump')):
            rule_lists[0].append((r, '跳跌倒/游戏结束' if (r.get('fell') or gain == 0) else '量不到落点'))
            for j in (i - 2, i - 1):                    # 出事之前那两跳（看是怎么走到边缘的）
                if j >= 0:
                    rule_lists[3].append((recs[j], '出事前'))
        if gain is not None and 1 <= gain <= 4 and not aim:
            rule_lists[1].append((r, '没拿到 Perfect'))
        if land and not land.get('perfect_fix') and abs(land.get('err', 0) - aim) > 0.05 * max(1.0, r['units']):
            rule_lists[2].append((r, '偏超过 5%'))
        if not r.get('auto'):
            far = not p.get('center') or math.hypot(p['center'][0] - r['b'][0], p['center'][1] - r['b'][1]) > 0.05
            if far:
                rule_lists[1].append((r, 'AI 认不出目标（你画的）'))
        if p.get('method') in ('memory', 'gold', 'shape'):
            rule_lists[4].append((r, f'特别的目标（{p["method"]}）'))
        if r.get('end_game'):
            rule_lists[5].append((r, '故意结束'))
    rule_lists[6] = [(r, '最后几跳') for r in recs[-n_last:]]
    normal = [r for r in recs if r['id'] not in {x[0]['id'] for lst in rule_lists for x in lst}
              and (r.get('score_gain') or 0) >= 5 and r.get('land')]
    step = max(1, len(normal) // max(1, n_sample))
    rule_lists[7] = [(r, '正常的抽样（对照用）') for r in normal[::step][:n_sample]]
    for lst in rule_lists:
        for r, why in lst[:20] if lst is rule_lists[4] else lst:
            add(r, why)
    return pick


def export(store, cfg, extra_info=None, all_shots=False):
    """把学习纪录、设定、操作纪录、截图打包成一个 zip（pc/export/）。回传 zip 路径。
    预设只带「有用」那几跳的截图（select_shots）；all_shots=True 带全部。"""
    os.makedirs(EXPORT, exist_ok=True)
    cfg = {k: v for k, v in cfg.items() if 'token' not in k}   # 上传用的 token 绝对不能放进 zip
    name = 'servo_export_' + time.strftime('%Y%m%d-%H%M%S') + '.zip'
    path = os.path.join(EXPORT, name)
    recs = store.recs

    # 每一跳一行，Excel 可以直接打开（utf-8-sig 让 Excel 认得中文）
    rows = [['#', 'id', '时间', '谁', '距离', '按压ms', '当时k', '当时b', 'AI预测距离', 'AI小人信心',
             '落点偏差', '落点偏差%', '实际跳的距离', '结果(-1跳太远 0刚好 1跳太近)', '按下时间', 'ESP回报按完时间',
             '故意偏离', '按之前的分数', '故意结束', '手机没反应', '手机认到按了几ms', '下指令到碰到屏幕ms', '跳跌倒',
             '距离上次按完几秒', '先叫醒servo']]
    for i, r in enumerate(recs, 1):
        land = r.get('land') or {}
        units = (land.get('traveled', 0) - land.get('err', 0)) if land else 0
        pct = f'{land["err"] / units * 100:+.2f}' if land and units > 0 else ''
        pred = r.get('pred') or {}
        rows.append([i, r['id'], r['id'][:15], 'AI' if r.get('auto') else '你', r['units'], r['ms'],
                     r.get('k_used', ''), r.get('b_used', ''), pred.get('units', ''), pred.get('score', ''),
                     land.get('err', ''), pct, land.get('traveled', ''), '' if r.get('r') is None else r['r'],
                     r.get('t_press', ''), r.get('t_done', ''), r.get('aim', ''), r.get('score', ''),
                     'Y' if r.get('end_game') else '', 'Y' if r.get('no_jump') else '',
                     (r.get('touch') or {}).get('touch_ms', '没认到' if (r.get('touch') or {}).get('no_touch') else ''),
                     (r.get('touch') or {}).get('touch_delay_ms', ''), 'Y' if r.get('fell') else '',
                     r.get('idle', ''), {True: 'Y', False: 'N'}.get(r.get('wake'), '')])
    lc = land_count(store)
    sh = shadow_stats(store)
    ls = land_stats(store)
    fl = fit_land(store)
    summary = [
        f'导出时间：{time.strftime("%Y-%m-%d %H:%M:%S")}',
        f'纪录：{len(recs)} 跳（你画的 {sum(1 for r in recs if not r.get("auto"))}，AI {sum(1 for r in recs if r.get("auto"))}）',
        f'量到落点：{lc} 跳' + (f'，最近 {ls["n"]} 跳平均偏 {ls["mean"] * 100:.2f}%' if ls else ''),
        f'AI vs 你：' + (f'最近 {sh["n"]} 跳中位误差 {sh["med"] * 100:.2f}%' if sh.get('n') else '没有资料'),
        f'瞄准左右修正（x_shift）：{cfg.get("x_shift", 0)}',
        f'手机没反应的按压：{sum(1 for r in recs if r.get("no_jump"))} 次（共 {len(recs)} 跳）',
        f'跳跌倒（游戏结束）：{sum(1 for r in recs if r.get("fell"))} 次',
        touch_summary(recs),
        phone_summary(recs),
        f'目前 k = {cfg.get("k")}, b = {cfg.get("b")}, 跳跃角度 {cfg.get("jump_angle_deg")}°, 投影 {cfg.get("gui_proj")}',
        '落点拟合：' + (f'k = {fl["k"]:.4f}, b = {fl["b"]:.1f}, 左右修正 {fl["k_side"]:+.1f} ms, 高度修正 {fl["k_foot"]:+.1f}'
                       f'（{fl["terms"]}，{fl["n"]} 跳，±{fl["rms"]:.1f} ms，另一半资料测 ±{fl["cv"]:.1f} ms）' if fl else '资料不够'),
        f'学到的跳跃角度：{learned_angle(store)}',
        f'电脑：{platform.platform()}，Python {platform.python_version()}',
        f'影像串流设定：{cfg.get("use_stream", True)}',
    ] + [f'{k}：{v}' for k, v in (extra_info or {}).items()]

    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('summary.txt', '\n'.join(summary))
        z.writestr('jump_config.json', json.dumps(cfg, ensure_ascii=False, indent=2, default=_json_default))
        z.writestr('log.json', json.dumps(recs, ensure_ascii=False, indent=1, default=_json_default))
        buf = __import__('io').StringIO()
        csv.writer(buf).writerows(rows)
        z.writestr('jumps.csv', '\ufeff' + buf.getvalue())
        if os.path.exists(EVENTS):                    # 只带最近这 300 跳那段时间的操作纪录
            t0 = min([r.get('t_press') or 0 for r in recs if r.get('t_press')] or [0]) - 600
            try:
                with open(EVENTS, encoding='utf-8') as f:
                    lines = f.readlines()
                keep = lines[:1] + [ln for ln in lines[1:] if _event_time(ln) >= t0]
                z.writestr('events.csv', ''.join(keep))
            except OSError:
                z.write(EVENTS, 'events.csv')
        chosen = {r['id']: ['全部导出'] for r in recs} if all_shots else select_shots(recs)
        for r in recs:
            if r['id'] not in chosen:
                continue
            for suffix in ('.jpg', '_after.jpg'):
                f = os.path.join(SHOTS, r['id'] + suffix)
                if os.path.exists(f):
                    z.write(f, 'shots/' + r['id'] + suffix, compress_type=zipfile.ZIP_STORED)
        num = {r['id']: i for i, r in enumerate(recs, 1)}
        z.writestr('selected.txt', '\n'.join(
            [f'截图：{len(chosen)} 跳（共 {len(recs)} 跳）' + ('，全部导出' if all_shots else '，只挑有用的') ]
            + [f'#{num[i]}  {i}  {"、".join(w)}' for i, w in sorted(chosen.items(), key=lambda x: num[x[0]])]))
        if os.path.isdir(FAILS):
            for f in sorted(os.listdir(FAILS)):
                z.write(os.path.join(FAILS, f), 'fails/' + f, compress_type=zipfile.ZIP_STORED)
    return path


def touch_summary(recs):
    """手机真的认到的按压 vs 程式要求的：一行统计（导出 summary 用）。"""
    t = [r for r in recs if r.get('touch')]
    if not t:
        return '手机触控纪录：没有（这个功能没开或手机不给读）'
    ok = [r for r in t if 'touch_ms' in r['touch']]
    miss = sum(1 for r in t if r['touch'].get('no_touch'))
    if not ok:
        return f'手机触控纪录：{len(t)} 跳，全部没认到触控'
    d = np.array([r['touch']['touch_ms'] - r['ms'] for r in ok])
    dl = np.array([r['touch']['touch_delay_ms'] for r in ok])
    return (f'手机触控纪录：{len(t)} 跳，没认到 {miss} 次；手机认到的按压比要求的多 {np.median(d):+.0f} ms'
            f'（±{np.std(d):.0f}，最少 {d.min():+.0f}、最多 {d.max():+.0f}）；下指令到碰到屏幕 {np.median(dl):.0f} ms（±{np.std(dl):.0f}）')


def phone_summary(recs):
    """手机温度、按压期间的帧率、「游戏少算蓄力」的短跳（导出 summary 用）。"""
    ai = [r for r in recs if r.get('auto')]
    temps = [r['temp'] for r in ai if r.get('temp') is not None]
    fps = [r['press_fps'] for r in ai if r.get('press_fps') is not None]
    res = [r['press_res'] for r in ai if r.get('press_res') is not None]
    parts = []
    if temps:
        parts.append(f'手机温度 {min(temps):.1f}～{max(temps):.1f}°C（过热等级最高 {max((r.get("thermal") or 0) for r in ai)}）')
    if fps:
        parts.append(f'按压期间画面 {np.median(fps):.0f} 帧/秒（最低 {min(fps):.0f}）')
    if res:
        parts.append(f'游戏少算蓄力的短跳 {sum(1 for v in res if v < -20)} 次（共 {len(res)} 跳）')
    return '手机状况：' + ('，'.join(parts) if parts else '没有资料')


def _event_time(line):
    try:
        return float(line.split(',', 1)[0])
    except ValueError:
        return 0.0


# ================================================================ 读分数（画面上方的白色大数字）
_DIGITS = None


def _digit_templates():
    global _DIGITS
    if _DIGITS is None:
        try:
            with open(os.path.join(HERE, 'digits.json'), encoding='utf-8') as f:
                raw = json.load(f)
            _DIGITS = [(ch, np.array([[c == '#' for c in row] for row in t], float))
                       for ch, ts in raw.items() for t in ts]
        except Exception:  # noqa: BLE001
            _DIGITS = []
    return _DIGITS


def read_score(im):
    """读画面上方的分数（白色大数字）。读不到回传 None。数字样板来自你的截图（pc/digits.json）。"""
    T = _digit_templates()
    if not T:
        return None
    W0 = 540
    a = as_arr(im, W0)
    H = a.shape[0]
    y0, y1 = int(0.105 * H), int(0.215 * H)
    x0, x1 = int(0.18 * W0), int(0.90 * W0)
    reg = a[y0:y1, x0:x1].min(2)
    # 「白色」的门槛跟着这块区域最亮的地方走：影像串流的白色常常只有 235 左右（以前固定 >235，暗一点就读不到）
    top = float(np.percentile(reg, 99.5)) if reg.size else 255.0
    m = reg > min(235.0, max(170.0, top - 30))
    lab, sizes = _label(m)
    glyphs = []
    for L in range(1, len(sizes)):
        ys, xs = np.nonzero(lab == L)
        h, w = ys.max() - ys.min() + 1, xs.max() - xs.min() + 1
        if 0.10 * W0 <= h <= 0.145 * W0 and w <= 0.11 * W0:   # 大数字的高度；排除标签上的小白字
            glyphs.append((xs.min(), ys.min(), h, w, (lab == L)[ys.min():ys.max() + 1, xs.min():xs.max() + 1]))
    if not glyphs or len(glyphs) > 6:
        return None
    glyphs.sort(key=lambda g: g[0])
    hmax = max(g[2] for g in glyphs)
    if any(g[2] < 0.85 * hmax for g in glyphs):
        return None
    out = ''
    for _, _, _, _, g in glyphs:
        gi = np.asarray(Image.fromarray((g * 255).astype(np.uint8)).resize((16, 24), Image.BILINEAR)) > 127
        d = [(((gi - t) ** 2).mean(), ch) for ch, t in T]
        d.sort()
        if d[0][0] > 0.12:                                   # 不像任何数字
            return None
        out += d[0][1]
    return int(out)
