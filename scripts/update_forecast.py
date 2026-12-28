# -*- coding: utf-8 -*-
"""
Автономный движок прогнозирования ключевой ставки Банка России v2 (M1 / M2 / M3).

Работает 100% на стандартной библиотеке Python (без numpy/pandas, без ИИ,
без аналитиков и без зарубежных источников данных):
- Базовая история 2013-09..2026-12 загружается из data/history_base_2013_2026.json.gz.
- Свежие данные подгружаются напрямую с официальных страниц cbr.ru и iss.moex.com
  (включая нефть Brent через фьючерс BR на МосБирже и календарь заседаний ЦБ РФ).
- Кэш новых данных сохраняется в data/live_cache.json.gz.
- Итоговый отчёт записывается в data/forecast_report.json для сайта GitHub Pages.

Запуск:
  python scripts/update_forecast.py                          # живое обновление + расчёт
  python scripts/update_forecast.py --offline                # расчёт по локальному кэшу
  python scripts/update_forecast.py --offline --as-of 2026-12-22
"""

import argparse
import bisect
import datetime
import gzip
import io
import json
import math
import os
import re
import ssl
import sys
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PAGES_DIR = os.path.dirname(SCRIPT_DIR)
DATA_DIR = os.path.join(PAGES_DIR, "data")
RU_CA_PEM = os.path.join(PAGES_DIR, "certs", "russian_trusted_ca.pem")
BASE_GZ = os.path.join(DATA_DIR, "history_base_2013_2026.json.gz")
LIVE_GZ = os.path.join(DATA_DIR, "live_cache.json.gz")
OUT_REPORT = os.path.join(DATA_DIR, "forecast_report.json")
OUT_HISTORY = os.path.join(DATA_DIR, "forecast_history.json")
OUT_BACKTEST = os.path.join(DATA_DIR, "backtest_history.json")

MEET_MONTHS = {2, 3, 4, 6, 7, 9, 10, 12}
NS_XLSX = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
}

MONTHS_RU = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}

ZCYC_KEYS = ["z025", "z05", "z075", "z1", "z2", "z3", "z5", "z7", "z10"]
MONTHLY_COLS = [
    "ym", "kr", "cpi_yoy", "infl_obs", "infl_exp", "ie_very_high",
    "m2_yoy", "m0_yoy", "m2x_yoy", "credit_econ_yoy", "credit_corp_yoy",
    "credit_ret_yoy", "dep_hh_yoy", "z025", "z05", "z1", "z2", "z3", "z5",
    "z10", "ruonia_10d", "top10_depo", "bliq_def", "imoex", "rts", "rvi",
    "usd", "usd_vol", "brent",
]

# ------------------ Параметры моделей M1 / M2 / M3 v3 ------------------

LEADS = [
    (3, "3d", "3 дня (вторник)"),
    (7, "7d", "1 неделя (7 д.)"),
    (14, "14d", "2 недели (14 д.)"),
    (21, "21d", "3 недели (21 д.)"),
    (30, "30d", "1 месяц (30 д.)"),
]

M1_BLOCKS = {
    "B1_FrontOFZ": ["sp_025", "sp_05", "sp_075", "sp_1y", "fwd_3m3m", "fslope"],
    "B2_Repricing": [
        "z025_5d", "z025_14d", "z05_14d", "z1_14d", "z1_30d", "z2_90d",
        "rgbi_5d", "rgbi_14d", "rgbi_30d",
    ],
    "B3_Inertia_MM": ["p1", "p2", "streak", "ruo5_sp", "ruo_mom", "depo_sp", "depo_1m"],
    "B4_FreshMacroFX": ["cpi_1m", "cpi_3m", "ie_3m", "rr_exp", "usd_14d", "usd_30d", "im_30d", "im_90d"],
}
M1_ALL = [c for cols in M1_BLOCKS.values() for c in cols]
M1_SIGN_COLS = [
    "sp_025", "sp_05", "fwd_3m3m", "z025_14d", "z1_14d", "rgbi_14d",
    "p1", "streak", "ruo5_sp", "depo_sp", "cpi_1m", "ie_3m", "rr_exp", "usd_30d",
]
M1_SIGNS = [+1, +1, +1, +1, +1, -1, +1, +1, +1, +1, +1, +1, -1, +1]

M2_CT_COLS = [
    "fwd_6m6m", "sp_med", "z2_3m", "depo_sp", "depo_3m",
    "im_6m", "rr_exp", "ce_3m", "cc", "m2_r", "kr_1m",
]
M2_CT_SIGNS = [+1, +1, +1, +1, +1, +1, -1, +1, +1, +1, +1]
M2_CT_CLIP = [c if c != "kr_1m" else "kr_1m_clip" for c in M2_CT_COLS]
M2_CT_LONG = [c for c in M2_CT_COLS if c != "kr_1m"]
M2_CT_SIGNS_LONG = [s for c, s in zip(M2_CT_COLS, M2_CT_SIGNS) if c != "kr_1m"]
M2_BLOCKS = {
    "B1_Curve": [
        "sp_025", "sp_05", "sp_1y", "sp_2y", "sp_3y", "sp_5y",
        "fwd_3m3m", "fwd_6m6m", "fwd_1y1y", "slope_5_1", "bfly_2y", "z1_1m", "z2_3m",
    ],
    "B2_Banks": ["depo_sp", "depo_1m", "depo_3m", "ruo_sp", "bliq_3m"],
    "B3_FinCnd": ["im_1m", "im_3m", "im_6m", "rts_3m", "rvi", "usd_3m", "usd_6m", "usd_vol", "brent_r3"],
    "B4_Infl": ["igap", "cpi_1m", "cpi_3m", "cpi_6m", "rr", "rr_exp", "iobs", "ie_gap", "ie_3m", "ie_vh"],
    "B5_Credit": ["ce", "cc", "cr", "ce_3m", "cc_3m", "m2", "m2_3m", "m2_r", "m2x", "mb", "mb_3m", "dep_mr"],
    "B6_Mom": ["kr_lvl", "kr_1m_clip", "kr_3m_clip"],
}
M2_CLIP_MAP = {1: 2.5, 2: 3.5, 3: 4.5, 4: 5.0, 5: 6.0, 6: 6.5}
M2_DELTA_MAP = {1: 0.5, 2: 0.75, 3: 1.0, 4: 1.25, 5: 1.5, 6: 1.75}
DECAY_M2 = 0.98

M3_ECM_COLS = [
    "sp_long", "depo_sp", "rr_exp", "kr_dev36", "cc", "m2_r", "im_6m",
    "slope_5_1", "cpi_3m", "cc_3m", "rr_tight",
]
M3_ECM_SIGNS = [+1, +1, -1, -1, +1, +1, +1, +1, +1, +1, -1]
M3_BLOCKS = {
    "L1_LongCurve_Depo": ["sp_5y", "sp_10y", "fwd_1y1y", "fwd_2y3y", "slope_5_1", "depo_sp"],
    "L2_RealEquilib": ["rr_exp", "rr", "kr_dev36", "rr_tight"],
    "L3_Credit_Money": ["m2", "m2_r", "m0", "m2x", "mb", "cc", "ce", "ce_3m", "dep_mr", "m2_3m", "cc_3m"],
    "L4_FinCond_Infl": ["im_6m", "im_3m", "igap", "ie_gap", "usd_6m", "ie_3m"],
}
M3_CLIP_MAP = {6: 6.5, 9: 7.5, 12: 8.5}
M3_DELTA_MAP = {6: 1.75, 9: 2.25, 12: 2.5}
DECAY_M3 = 0.97

CURVE_H_LIST = [1, 2, 3, 4, 5, 6, 9, 12]
FULL_CURVE_GRID = [0] + CURVE_H_LIST
CLIP_ALL = {1: 2.5, 2: 3.5, 3: 4.5, 4: 5.0, 5: 6.0, 6: 6.5, 9: 7.5, 12: 8.5}
DELTA_ALL = {1: 0.5, 2: 0.75, 3: 1.0, 4: 1.25, 5: 1.5, 6: 1.75, 9: 2.25, 12: 2.5}
OVERLAP_W_M3 = {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.15, 5: 0.30, 6: 0.45, 9: 0.75, 12: 1.0}
CURVE_CONF_W = {0: 1e6, 1: 4.0, 2: 2.5, 3: 1.8, 4: 1.4, 5: 1.1, 6: 1.0, 9: 0.65, 12: 0.50}
CURVE_LAM = 8.0
V4_SCALE_MIN_H = 4
V4_SCALE_CAP = 1.55


def smooth_curve_v3(raw_preds_by_h, lam=CURVE_LAM):
    """Tikhonov-сглаживание кривой прогноза с точными разделёнными разностями на неравномерной сетке."""
    if lam <= 0.0:
        return dict(raw_preds_by_h)
    hs = FULL_CURVE_GRID
    m = len(hs)
    y_raw = [0.0] + [raw_preds_by_h[h] for h in CURVE_H_LIST]
    w_diag = [CURVE_CONF_W[h] for h in hs]

    A = [[0.0] * m for _ in range(m)]
    b = [w_diag[k] * y_raw[k] for k in range(m)]
    for k in range(m):
        A[k][k] += w_diag[k]

    for k in range(1, m - 1):
        dt_l = float(hs[k] - hs[k - 1])
        dt_r = float(hs[k + 1] - hs[k])
        row = [0.0] * m
        row[k - 1] = 1.0 / dt_l
        row[k] = -(1.0 / dt_l + 1.0 / dt_r)
        row[k + 1] = 1.0 / dt_r
        for p in range(m):
            if row[p] == 0.0:
                continue
            for q in range(m):
                if row[q] != 0.0:
                    A[p][q] += lam * row[p] * row[q]

    sol = solve_linear(A, b)
    return {hs[k]: sol[k] for k in range(1, m)}


# ------------------ Утилиты дат, рядов и статистики ------------------

def configure_utf8_stdout():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def add_days(dt_str, days):
    return (datetime.date.fromisoformat(dt_str) + datetime.timedelta(days=days)).isoformat()


def shift_ym(ym, delta_m):
    y, m = map(int, ym.split("-"))
    tot = y * 12 + (m - 1) + delta_m
    return f"{tot // 12:04d}-{(tot % 12) + 1:02d}"


def month_end(ym):
    y, m = map(int, ym.split("-"))
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return (datetime.date(ny, nm, 1) - datetime.timedelta(days=1)).isoformat()


def parse_float(txt):
    return float(str(txt).replace(",", ".").replace(" ", "").replace("\xa0", ""))


def fmt_ru_date(iso_dt):
    parts = iso_dt.split("-")
    if len(parts) == 3:
        return f"{parts[2]}.{parts[1]}.{parts[0]}"
    return iso_dt


class DailySeries:
    def __init__(self, pairs):
        pairs = sorted(pairs, key=lambda x: x[0])
        self.dates = [p[0] for p in pairs]
        self.vals = [p[1] for p in pairs]

    def at_or_before(self, dt):
        idx = bisect.bisect_right(self.dates, dt) - 1
        return self.vals[idx] if idx >= 0 else None

    def window(self, dt, k):
        idx = bisect.bisect_right(self.dates, dt) - 1
        if idx < k - 1:
            return None
        return self.vals[idx - k + 1 : idx + 1]


def kr_after_meeting(kr_series, md):
    if md == "2014-12-11":
        return kr_series.at_or_before("2014-12-15")
    return kr_series.at_or_before(add_days(md, 7))


def mat_transpose(A):
    return [list(row) for row in zip(*A)]


def solve_linear(A, b):
    n = len(A)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        M[col], M[piv] = M[piv], M[col]
        diag = M[col][col]
        if abs(diag) < 1e-12:
            diag = 1e-12
        for j in range(col, n + 1):
            M[col][j] /= diag
        for r in range(n):
            if r != col:
                f = M[r][col]
                if f != 0.0:
                    for j in range(col, n + 1):
                        M[r][j] -= f * M[col][j]
    return [M[i][n] for i in range(n)]


def standardize_fit(X):
    n, d = len(X), len(X[0])
    mu = [sum(row[j] for row in X) / n for j in range(d)]
    sd = []
    for j in range(d):
        s = math.sqrt(sum((row[j] - mu[j]) ** 2 for row in X) / max(n - 1, 1))
        sd.append(s if s > 1e-9 else 1.0)
    Xs = [[(row[j] - mu[j]) / sd[j] for j in range(d)] for row in X]
    return Xs, mu, sd


def robust_scale_fit(X):
    n, d = len(X), len(X[0])
    mu, sd = [], []
    for j in range(d):
        col = [row[j] for row in X]
        col_s = sorted(col)
        med = col_s[n // 2]
        mad = sorted(abs(v - med) for v in col_s)[n // 2] * 1.4826
        mean_j = sum(col) / n
        s = math.sqrt(sum((v - mean_j) ** 2 for v in col) / max(n - 1, 1))
        mu.append(med)
        sd.append(mad if (mad > 0.25 * s and mad > 1e-6) else (s if s > 1e-9 else 1.0))
    Xs = [[(row[j] - mu[j]) / sd[j] for j in range(d)] for row in X]
    return Xs, mu, sd


def pearson_r(xs, ys):
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx < 1e-12 or dy < 1e-12:
        return 0.0
    return num / (dx * dy)


def ranks(xs):
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    r = [0.0] * len(xs)
    i = 0
    while i < len(xs):
        j = i
        while j + 1 < len(xs) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        avg_r = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            r[order[k]] = avg_r
        i = j + 1
    return r


def spearman_rho(xs, ys):
    return pearson_r(ranks(xs), ranks(ys))


def to_class(dy, thr=0.25):
    return 2 if dy >= thr else (0 if dy <= -thr else 1)


def round_cbr(dy, dz=0.20):
    return 0.0 if abs(dy) < dz else round(dy * 4.0) / 4.0


# ------------------ Модели (100% чистый Python) ------------------

class WeightedHuberElasticNet:
    def __init__(
        self, alpha=20.0, l1=0.0, delta=0.5, clip_y=2.5, signs=None,
        decay=1.0, crisis_w=1.0, robust_sc=False, iters=14,
    ):
        self.alpha = alpha
        self.l1 = l1
        self.delta = delta
        self.clip_y = clip_y
        self.signs = signs
        self.decay = decay
        self.crisis_w = crisis_w
        self.robust_sc = robust_sc
        self.iters = iters
        self.mu = None
        self.sd = None
        self.w = None
        self.b = 0.0

    def fit(self, X, y, crisis_flags=None):
        yt = [max(-self.clip_y, min(self.clip_y, v)) for v in y] if self.clip_y is not None else list(y)
        Xs, self.mu, self.sd = robust_scale_fit(X) if self.robust_sc else standardize_fit(X)
        n, d = len(Xs), len(Xs[0])

        bw = []
        for i in range(n):
            wi = self.decay ** (n - 1 - i)
            if crisis_flags and crisis_flags[i]:
                wi *= self.crisis_w
            bw.append(wi)
        ms = sum(bw) / max(n, 1)
        bw = [w / ms for w in bw]

        w = [0.0] * d
        b = sum(bw[i] * yt[i] for i in range(n)) / max(sum(bw), 1e-9)
        X_cols = [[Xs[i][j] for i in range(n)] for j in range(d)]
        res = [yt[i] - b for i in range(n)]
        sw = list(bw)
        for _ in range(self.iters):
            if self.signs is None and self.l1 == 0.0:
                sw_sum = sum(sw)
                b = sum(
                    sw[i] * (yt[i] - sum(w[j] * Xs[i][j] for j in range(d)))
                    for i in range(n)
                ) / max(sw_sum, 1e-9)
                A = [[0.0] * d for _ in range(d)]
                rhs = [0.0] * d
                for i in range(n):
                    wi = sw[i]
                    yc = yt[i] - b
                    xi = Xs[i]
                    for j in range(d):
                        rhs[j] += wi * xi[j] * yc
                        for k in range(j, d):
                            A[j][k] += wi * xi[j] * xi[k]
                for j in range(d):
                    A[j][j] += self.alpha
                    for k in range(j):
                        A[j][k] = A[k][j]
                w = solve_linear(A, rhs)
                res = [yt[i] - (b + sum(w[k] * Xs[i][k] for k in range(d))) for i in range(n)]
            else:
                sw_sum = max(sum(sw), 1e-9)
                sw_x = [[sw[i] * X_cols[j][i] for i in range(n)] for j in range(d)]
                den_x = [sum(a * x for a, x in zip(sw_x[j], X_cols[j])) for j in range(d)]
                for _cd in range(8):
                    db = sum(s * r for s, r in zip(sw, res)) / sw_sum
                    if db != 0.0:
                        b += db
                        res = [r - db for r in res]
                    for j in range(d):
                        old_w = w[j]
                        num = sum(sx * r for sx, r in zip(sw_x[j], res)) + old_w * den_x[j]
                        den = max(self.alpha + den_x[j], 1e-9)
                        if self.l1 > 0.0:
                            if num > self.l1:
                                num -= self.l1
                            elif num < -self.l1:
                                num += self.l1
                            else:
                                num = 0.0
                        wj = num / den
                        if self.signs is not None:
                            if self.signs[j] > 0:
                                wj = max(0.0, wj)
                            elif self.signs[j] < 0:
                                wj = min(0.0, wj)
                        dw = wj - old_w
                        if dw != 0.0:
                            res = [r - dw * x for r, x in zip(res, X_cols[j])]
                            w[j] = wj
            sw = [
                bw[i] * (1.0 if abs(r) <= self.delta else self.delta / max(abs(r), 1e-9))
                for i, r in enumerate(res)
            ]
        self.b = b
        self.w = w
        return self

    def predict_one(self, x):
        return self.b + sum(
            self.w[j] * (x[j] - self.mu[j]) / self.sd[j] for j in range(len(self.w))
        )


class WeightedBlockPLS:
    def __init__(
        self, blocks, alpha=10.0, delta=0.5, clip_y=2.5, signs=None,
        decay=1.0, crisis_w=1.0, robust_sc=False,
    ):
        self.blocks = blocks
        self.alpha = alpha
        self.delta = delta
        self.clip_y = clip_y
        self.signs = signs
        self.decay = decay
        self.crisis_w = crisis_w
        self.robust_sc = robust_sc
        self.bp = {}
        self.Z_train = None
        self.reg = None

    def fit(self, rows, y, crisis_flags=None):
        yt = [max(-self.clip_y, min(self.clip_y, v)) for v in y] if self.clip_y is not None else list(y)
        ok_idx = [i for i in range(len(rows)) if not (crisis_flags and crisis_flags[i])]
        if len(ok_idx) < 16:
            ok_idx = list(range(len(rows)))
        self.bp = {}
        z_cols = []
        yv = [yt[i] for i in ok_idx]
        yr = ranks(yv)
        for bname, cols in self.blocks.items():
            Xb = [[r[c] for c in cols] for r in rows]
            Xs, mu, sd = robust_scale_fit(Xb) if self.robust_sc else standardize_fit(Xb)
            raw_w = []
            raw_all = []
            for j in range(len(cols)):
                cv = [Xs[i][j] for i in ok_idx]
                pr = pearson_r(cv, yv)
                sr = pearson_r(ranks(cv), yr)
                cw = 0.5 * pr + 0.5 * sr
                raw_all.append(cw)
                raw_w.append(cw if (abs(cw) >= 0.08 and pr * sr >= 0.0) else 0.0)
            norm = math.sqrt(sum(v * v for v in raw_w))
            if norm < 1e-9:
                raw_w = raw_all
                norm = math.sqrt(sum(v * v for v in raw_w)) or 1.0
            wu = [v / norm for v in raw_w]
            self.bp[bname] = (cols, mu, sd, wu)
            z_cols.append([sum(wu[j] * row[j] for j in range(len(cols))) for row in Xs])
        self.Z_train = mat_transpose(z_cols)
        self.reg = WeightedHuberElasticNet(
            alpha=self.alpha, delta=self.delta, clip_y=self.clip_y,
            signs=self.signs, decay=self.decay, crisis_w=self.crisis_w, robust_sc=False,
        ).fit(self.Z_train, y, crisis_flags=crisis_flags)
        return self

    def transform_one(self, r):
        return [
            sum(wu[j] * (r[cols[j]] - mu[j]) / sd[j] for j in range(len(cols)))
            for cols, mu, sd, wu in self.bp.values()
        ]

    def predict_one(self, r):
        return self.reg.predict_one(self.transform_one(r))


class SoftmaxClassifier:
    def __init__(self, l2=4.0, lr=0.15, epochs=180):
        self.l2 = l2
        self.lr = lr
        self.epochs = epochs
        self.mu = None
        self.sd = None
        self.W = None
        self.b = None

    def fit(self, X, y_cls):
        Xs, self.mu, self.sd = standardize_fit(X)
        n, d = len(Xs), len(Xs[0])
        K = 3
        self.W = [[0.0] * d for _ in range(K)]
        self.b = [0.0] * K
        for _ in range(self.epochs):
            gW = [[0.0] * d for _ in range(K)]
            gb = [0.0] * K
            for i in range(n):
                logits = [
                    self.b[k] + sum(self.W[k][j] * Xs[i][j] for j in range(d))
                    for k in range(K)
                ]
                m = max(logits)
                exps = [math.exp(z - m) for z in logits]
                s = sum(exps)
                probs = [e / s for e in exps]
                for k in range(K):
                    diff = probs[k] - (1.0 if y_cls[i] == k else 0.0)
                    gb[k] += diff
                    for j in range(d):
                        gW[k][j] += diff * Xs[i][j]
            for k in range(K):
                self.b[k] -= self.lr * (gb[k] / n)
                for j in range(d):
                    self.W[k][j] -= self.lr * (gW[k][j] / n + self.l2 * self.W[k][j] / n)
        return self

    def predict_proba_one(self, x):
        xs = [(x[j] - self.mu[j]) / self.sd[j] for j in range(len(self.mu))]
        logits = [
            self.b[k] + sum(self.W[k][j] * xs[j] for j in range(len(xs)))
            for k in range(3)
        ]
        m = max(logits)
        exps = [math.exp(z - m) for z in logits]
        s = sum(exps)
        return [e / s for e in exps]


def eval_metrics(y_true, y_pred, mask=None, shock_mask=None):
    if mask is not None:
        yt = [a for a, ok in zip(y_true, mask) if ok]
        yp = [b for b, ok in zip(y_pred, mask) if ok]
        sm = [s for s, ok in zip(shock_mask, mask) if ok] if shock_mask is not None else None
    else:
        yt = list(y_true)
        yp = list(y_pred)
        sm = list(shock_mask) if shock_mask is not None else None

    ys = [round(b * 4.0) / 4.0 for b in yp]
    n = len(yt)
    if n == 0:
        return {
            "n": 0, "mae": 0.0, "rmse": 0.0, "mae_ex22": 0.0,
            "exact": 0.0, "hit_025": 0.0, "hit_05": 0.0,
            "hit_10": 0.0, "hit_20": 0.0,
            "dir3": 0.0, "dir3_ex22": 0.0,
            "move_sign": 0.0, "move_sign_ex22": 0.0,
            "n_moves": 0, "blunders": 0, "q80_band": 0.0,
        }
    ae = [abs(a - b) for a, b in zip(yt, yp)]
    ae_s = [abs(a - b) for a, b in zip(yt, ys)]
    mae = sum(ae) / n
    rmse = math.sqrt(sum((a - b) ** 2 for a, b in zip(yt, yp)) / n)
    exact = 100.0 * sum(1 for e in ae_s if e < 1e-6) / n
    hit_025 = 100.0 * sum(1 for e in ae_s if e <= 0.2501) / n
    hit_05 = 100.0 * sum(1 for e in ae if e <= 0.5001) / n
    hit_10 = 100.0 * sum(1 for e in ae if e <= 1.0001) / n
    hit_20 = 100.0 * sum(1 for e in ae if e <= 2.0001) / n
    dir3 = 100.0 * sum(1 for a, b in zip(yt, yp) if to_class(a) == to_class(b)) / n
    moves = [(a, b) for a, b in zip(yt, yp) if abs(a) >= 0.25]
    move_sign = (
        100.0 * sum(1 for a, b in moves if (a > 0 and b > 0) or (a < 0 and b < 0)) / len(moves)
        if moves else 0.0
    )
    blunders = sum(
        1 for a, b in zip(yt, yp)
        if (to_class(a) == 0 and to_class(b) == 2) or (to_class(a) == 2 and to_class(b) == 0)
    )
    if sm is not None:
        ns_idx = [i for i, is_sh in enumerate(sm) if not is_sh]
    else:
        ns_idx = list(range(n))
    if not ns_idx:
        ns_idx = list(range(n))
    non_shock_ae = [ae[i] for i in ns_idx]
    mae_ex22 = sum(non_shock_ae) / len(non_shock_ae)
    dir3_ex22 = 100.0 * sum(1 for i in ns_idx if to_class(yt[i]) == to_class(yp[i])) / len(ns_idx)
    moves_ex22 = [(yt[i], yp[i]) for i in ns_idx if abs(yt[i]) >= 0.25]
    move_sign_ex22 = (
        100.0 * sum(1 for a, b in moves_ex22 if (a > 0 and b > 0) or (a < 0 and b < 0)) / len(moves_ex22)
        if moves_ex22 else 0.0
    )
    sorted_ae = sorted(non_shock_ae)
    q80 = sorted_ae[int(0.80 * (len(sorted_ae) - 1))]
    return {
        "n": n, "mae": round(mae, 2), "rmse": round(rmse, 2), "mae_ex22": round(mae_ex22, 2),
        "exact": round(exact, 1), "hit_025": round(hit_025, 1), "hit_05": round(hit_05, 1),
        "hit_10": round(hit_10, 1), "hit_20": round(hit_20, 1),
        "dir3": round(dir3, 1), "dir3_ex22": round(dir3_ex22, 1),
        "move_sign": round(move_sign, 1), "move_sign_ex22": round(move_sign_ex22, 1),
        "n_moves": len(moves), "blunders": blunders, "q80_band": round(q80, 2),
    }


def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _probs_from_residuals(center_shift, errs_ex22, band=0.125, sigma=0.25):
    if not errs_ex22:
        if center_shift > band:
            return [0.0, 0.0, 1.0]
        if center_shift < -band:
            return [1.0, 0.0, 0.0]
        return [0.0, 1.0, 0.0]
    p_cut = 0.0
    p_hike = 0.0
    for e in errs_ex22:
        mu = center_shift + e
        p_cut += _norm_cdf((-band - mu) / sigma)
        p_hike += 1.0 - _norm_cdf((band - mu) / sigma)
    n = float(len(errs_ex22))
    p_cut /= n
    p_hike /= n
    p_hold = max(0.0, 1.0 - p_cut - p_hike)
    return [p_cut, p_hold, p_hike]


def _round_probs_100(probs_01):
    vals = [max(0.0, float(v)) for v in probs_01]
    s = sum(vals)
    if s <= 0.0:
        vals = [0.0, 1.0, 0.0]
    else:
        vals = [v / s for v in vals]
    scaled = [v * 1000.0 for v in vals]
    floors = [int(math.floor(x)) for x in scaled]
    rem = 1000 - sum(floors)
    order = sorted(range(3), key=lambda i: (scaled[i] - floors[i], vals[i]), reverse=True)
    for i in range(rem):
        floors[order[i % 3]] += 1
    return {
        "cut": round(floors[0] / 10.0, 1),
        "hold": round(floors[1] / 10.0, 1),
        "hike": round(floors[2] / 10.0, 1),
    }


def _nested_radii(abs_errs, levels=(0.50, 0.75, 0.90)):
    sorted_e = sorted(abs_errs)
    n = len(sorted_e)
    radii = []
    prev_r = None
    for p in levels:
        idx = min(n - 1, max(0, math.ceil((n + 1) * p) - 1))
        r = max(0.25, math.ceil(sorted_e[idx] * 4.0 - 1e-9) / 4.0)
        if prev_r is not None and r <= prev_r:
            r = round(prev_r + 0.25, 2)
        prev_r = r
        radii.append(round(r, 2))
    return radii


def build_confidence_ranges(
    pred_kr, y_true, y_pred, mask_24, shock_mask,
    levels=(0.50, 0.75, 0.90), floor_kr=4.0, return_loo=False,
):
    abs_err_all = [abs(a - b) for a, b in zip(y_true, y_pred)]
    n_all = len(abs_err_all)
    is_sh_list = list(shock_mask) if shock_mask is not None else [False] * n_all
    ex_indices = [i for i in range(n_all) if not is_sh_list[i]]
    if not ex_indices:
        ex_indices = list(range(n_all))
    abs_err_ex22 = [abs_err_all[i] for i in ex_indices]
    n_ex = len(abs_err_ex22)

    live_radii = _nested_radii(abs_err_ex22, levels=levels)

    # Честное leave-one-out покрытие по ex22 (радиус не видит проверяемую точку)
    loo_radii_by_orig = {}
    if n_ex > 1:
        for pos, orig_i in enumerate(ex_indices):
            sample = abs_err_ex22[:pos] + abs_err_ex22[pos + 1:]
            loo_radii_by_orig[orig_i] = _nested_radii(sample, levels=levels)
    else:
        for orig_i in ex_indices:
            loo_radii_by_orig[orig_i] = live_radii

    # Каузальное expanding-window покрытие по 2024–2026
    causal_radii_by_orig = {}
    for i in range(n_all):
        if not mask_24[i]:
            continue
        prior_ex = [abs_err_all[j] for j in range(i) if not is_sh_list[j]]
        if len(prior_ex) >= 10:
            causal_radii_by_orig[i] = _nested_radii(prior_ex, levels=levels)
        else:
            causal_radii_by_orig[i] = loo_radii_by_orig.get(i, live_radii)

    ranges = []
    idx_24 = [i for i in range(n_all) if mask_24[i]]
    for ti, (tier, p) in enumerate(zip(["Узкий", "Основной", "Широкий"], levels)):
        r = live_radii[ti]
        hit_ex = sum(1 for orig_i in ex_indices if abs_err_all[orig_i] <= loo_radii_by_orig[orig_i][ti] + 1e-6)
        hit_all = sum(
            1 for i in range(n_all)
            if abs_err_all[i] <= loo_radii_by_orig.get(i, live_radii)[ti] + 1e-6
        )
        hit_24 = sum(
            1 for i in idx_24
            if abs_err_all[i] <= causal_radii_by_orig[i][ti] + 1e-6
        )
        ranges.append({
            "tier": tier,
            "target_level_%": int(round(p * 100)),
            "radius_pp": round(r, 2),
            "low_kr": round(max(floor_kr, pred_kr - r), 2),
            "high_kr": round(pred_kr + r, 2),
            "accuracy_ex22_%": round(100.0 * hit_ex / n_ex, 1),
            "accuracy_all_%": round(100.0 * hit_all / n_all, 1),
            "accuracy_24_26_%": round(100.0 * hit_24 / len(idx_24), 1) if idx_24 else 0.0,
        })
    if return_loo:
        return ranges, loo_radii_by_orig
    return ranges


def _build_backtest_rows(eval_meta, y_true, yp, is_sh, ranges, loo_radii):
    rows = []
    live_main_rad = ranges[1]["radius_pp"]
    for i, meta in enumerate(eval_meta):
        kr_b = meta["kr_before"]
        pred_shift = yp[i]
        act_shift = y_true[i]
        pred_kr = round(kr_b + pred_shift, 2)
        act_kr = round(kr_b + act_shift, 2)
        err = round(pred_shift - act_shift, 2)
        abs_err = round(abs(pred_shift - act_shift), 2)
        main_rad = loo_radii[i][1] if i in loo_radii else live_main_rad
        rows.append({
            "target": meta["target"],
            "as_of": meta["as_of"],
            "kr_before": kr_b,
            "pred_kr": pred_kr,
            "actual_kr": act_kr,
            "pred_shift": round(pred_shift, 2),
            "actual_shift": round(act_shift, 2),
            "error_pp": err,
            "abs_error_pp": abs_err,
            "dir_hit": bool(to_class(pred_shift) == to_class(act_shift)),
            "main_low_kr": round(max(4.0, pred_kr - main_rad), 2),
            "main_high_kr": round(pred_kr + main_rad, 2),
            "in_main_band": bool(abs(pred_shift - act_shift) <= main_rad + 1e-6),
            "is_shock22": bool(is_sh[i]),
        })
    rows.reverse()
    return rows


def build_live_snapshot(report):
    by_code = {e["horizon_code"]: e for e in report.get("entries", [])}
    active_m1 = report.get("active_m1_code") or "M1_30d"
    wanted = [active_m1, "M2_1m", "M2_2m", "M2_3m", "M2_4m", "M2_5m", "M2_6m", "M3_9m", "M3_12m"]
    preds = []
    for code in wanted:
        e = by_code.get(code)
        if not e:
            continue
        rgs = e.get("ranges") or []
        main_rg = rgs[1] if len(rgs) > 1 else {"low_kr": e["pred_kr"], "high_kr": e["pred_kr"]}
        wide_rg = rgs[2] if len(rgs) > 2 else main_rg
        preds.append({
            "horizon_code": e["horizon_code"],
            "kind": "meeting" if e.get("model") == "M1" else "month",
            "target": e["target"],
            "pred_kr": e["pred_kr"],
            "shift_pp": e["shift_pp"],
            "probs": dict(e.get("probs") or {}),
            "main_low_kr": main_rg["low_kr"],
            "main_high_kr": main_rg["high_kr"],
            "wide_low_kr": wide_rg["low_kr"],
            "wide_high_kr": wide_rg["high_kr"],
            "has_meeting": bool(e.get("has_meeting", True)),
            "anchored_to_m1": bool(e.get("anchored_to_m1", False)),
            "calendar_carry_forward": bool(e.get("calendar_carry_forward", False)),
            "is_calendar_assumption": bool(e.get("is_calendar_assumption", False)),
            "status": "pending",
            "actual_kr": None,
            "actual_shift_pp": None,
            "error_pp": None,
            "abs_error_pp": None,
            "dir_hit": None,
            "in_main_band": None,
            "in_wide_band": None,
            "resolved_on": None,
        })
    return {
        "data_as_of": report["data_as_of"],
        "recorded_at_utc": report["generated_at_utc"],
        "version": report.get("version", "v4"),
        "current_kr": report["current_kr"],
        "next_meeting": report["next_meeting"],
        "days_to_meeting": report.get("days_to_meeting"),
        "active_m1_code": active_m1,
        "predictions": preds,
    }


def _agg_journal_stats(items):
    n = len(items)
    if n == 0:
        return {
            "count": 0,
            "mae_pp": None,
            "dir_hit_%": None,
            "in_main_band_%": None,
            "in_wide_band_%": None,
        }
    return {
        "count": n,
        "mae_pp": round(sum(x["abs_error_pp"] for x in items) / n, 2),
        "dir_hit_%": round(100.0 * sum(1 for x in items if x["dir_hit"]) / n, 1),
        "in_main_band_%": round(100.0 * sum(1 for x in items if x["in_main_band"]) / n, 1),
        "in_wide_band_%": round(100.0 * sum(1 for x in items if x["in_wide_band"]) / n, 1),
    }


def resolve_forecast_history(history_obj, daily, live_date):
    snapshots = []
    all_resolved = []
    all_pending = []
    latest_by_target = {}
    due_dates = []
    kr_s = daily["kr"]
    kr_last_date = kr_s.dates[-1]

    for raw_snap in (history_obj.get("snapshots") or []):
        snap = dict(raw_snap)
        snap_kr = float(snap["current_kr"])
        snap_date = snap.get("data_as_of", "")
        new_preds = []
        for raw_p in (snap.get("predictions") or []):
            p = dict(raw_p)
            kind = p.get("kind")
            tgt = p.get("target")
            actual = None
            is_due = False
            if kind == "meeting" and tgt:
                if tgt < live_date and kr_last_date >= add_days(tgt, 3):
                    is_due = True
                    actual = round(kr_after_meeting(kr_s, tgt), 2)
                else:
                    due_dates.append(tgt)
            elif kind == "month" and tgt:
                me = month_end(tgt)
                if me <= live_date:
                    is_due = True
                    actual = round(kr_s.at_or_before(me), 2)
                else:
                    due_dates.append(me)

            if is_due and actual is not None:
                act_shift = round(actual - snap_kr, 2)
                err = round(float(p["pred_kr"]) - actual, 2)
                p["status"] = "resolved"
                p["actual_kr"] = actual
                p["actual_shift_pp"] = act_shift
                p["error_pp"] = err
                p["abs_error_pp"] = round(abs(err), 2)
                p["dir_hit"] = bool(to_class(float(p["shift_pp"])) == to_class(act_shift))
                p["in_main_band"] = bool(float(p["main_low_kr"]) <= actual + 1e-6 and actual <= float(p["main_high_kr"]) + 1e-6)
                p["in_wide_band"] = bool(float(p["wide_low_kr"]) <= actual + 1e-6 and actual <= float(p["wide_high_kr"]) + 1e-6)
                if not p.get("resolved_on"):
                    p["resolved_on"] = live_date
                all_resolved.append(p)
                key = (p.get("horizon_code"), tgt)
                prev_pair = latest_by_target.get(key)
                if prev_pair is None or snap_date >= prev_pair[0]:
                    latest_by_target[key] = (snap_date, p)
            else:
                p["status"] = "pending"
                p["actual_kr"] = None
                p["actual_shift_pp"] = None
                p["error_pp"] = None
                p["abs_error_pp"] = None
                p["dir_hit"] = None
                p["in_main_band"] = None
                p["in_wide_band"] = None
                p["resolved_on"] = None
                all_pending.append(p)
            new_preds.append(p)
        snap["predictions"] = new_preds
        snapshots.append(snap)

    snapshots.sort(key=lambda s: s.get("data_as_of", ""), reverse=True)
    snap_dates = [s.get("data_as_of") for s in snapshots if s.get("data_as_of")]
    unique_resolved = [pair[1] for pair in latest_by_target.values()]

    return {
        "version": "hist-v1",
        "updated_at_utc": history_obj.get("updated_at_utc"),
        "resolved_as_of": live_date,
        "summary": {
            "snapshots_count": len(snapshots),
            "first_snapshot_date": min(snap_dates) if snap_dates else None,
            "last_snapshot_date": max(snap_dates) if snap_dates else None,
            "total_predictions": len(all_resolved) + len(all_pending),
            "resolved_predictions": len(all_resolved),
            "pending_predictions": len(all_pending),
            "next_due_date": min(due_dates) if due_dates else None,
            "overall_resolved": _agg_journal_stats(all_resolved),
            "unique_targets_resolved": _agg_journal_stats(unique_resolved),
        },
        "snapshots": snapshots,
    }


def update_forecast_history(existing_history, report, daily, live_date, max_snapshots=500):
    existing_snaps = list((existing_history or {}).get("snapshots") or [])
    new_snap = build_live_snapshot(report)
    kept = [s for s in existing_snaps if s.get("data_as_of") != new_snap["data_as_of"]]
    kept.append(new_snap)
    kept.sort(key=lambda s: s.get("data_as_of", ""), reverse=True)
    kept = kept[:max_snapshots]
    obj = {
        "version": "hist-v1",
        "updated_at_utc": report["generated_at_utc"],
        "snapshots": kept,
    }
    resolved = resolve_forecast_history(obj, daily, live_date)
    check_finite(resolved, "forecast_history")
    return resolved


def check_finite(obj, path="root"):
    if isinstance(obj, dict):
        for k, v in obj.items():
            check_finite(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, v in enumerate(obj):
            check_finite(v, f"{path}[{idx}]")
    elif isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float at {path}: {obj}")


# ------------------ Сетевые парсеры cbr.ru и iss.moex.com ------------------

def _build_ssl_context():
    ctx = ssl.create_default_context()
    if os.path.exists(RU_CA_PEM):
        ctx.load_verify_locations(cafile=RU_CA_PEM)
    return ctx


_SSL_CTX = _build_ssl_context()


def _fetch_bytes(url, timeout=25, retries=3):
    req = urllib.request.Request(url, headers=HTTP_HEADERS)
    last_exc = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    raise last_exc


def _col_idx(ref):
    idx = 0
    for ch in ref:
        if ch.isalpha():
            idx = idx * 26 + (ord(ch) - 64)
    return idx - 1


def _excel_date(val):
    try:
        n = int(float(val))
        if 38000 <= n <= 55000:
            return (datetime.date(1899, 12, 30) + datetime.timedelta(days=n)).isoformat()
    except (ValueError, TypeError):
        pass
    return None


def _read_xlsx_grid(raw_bytes, sheet_match, exact=False):
    zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    ss = []
    if "xl/sharedStrings.xml" in zf.namelist():
        ss = [
            "".join(t.text or "" for t in si.findall(".//s:t", NS_XLSX))
            for si in ET.fromstring(zf.read("xl/sharedStrings.xml")).findall("s:si", NS_XLSX)
        ]
    wb = ET.fromstring(zf.read("xl/workbook.xml"))
    rmap = {
        r.attrib["Id"]: r.attrib["Target"]
        for r in ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    }
    for sh in wb.findall(".//s:sheet", NS_XLSX):
        name = sh.attrib["name"]
        ok = (name == sheet_match) if exact else (sheet_match.lower() in name.lower())
        if ok:
            rid = sh.attrib["{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"]
            tgt = rmap[rid].lstrip("/")
            if not tgt.startswith("xl/"):
                tgt = "xl/" + tgt
            grid = {}
            for r in ET.fromstring(zf.read(tgt)).findall(".//s:sheetData/s:row", NS_XLSX):
                ri = int(r.attrib["r"])
                row = {}
                for c in r.findall("s:c", NS_XLSX):
                    v = c.find("s:v", NS_XLSX)
                    if v is not None:
                        row[_col_idx(c.attrib["r"])] = (
                            ss[int(v.text)] if c.attrib.get("t") == "s" else v.text
                        )
                if row:
                    grid[ri] = row
            return grid
    raise KeyError(f"Sheet matching {sheet_match!r} not found")


def _parse_kr_html(html):
    out = {}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S | re.I):
        cells = [
            re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S | re.I)
        ]
        if len(cells) >= 2 and re.match(r"^\d{2}\.\d{2}\.\d{4}$", cells[0]):
            d, m, y = cells[0].split(".")
            try:
                out[f"{y}-{m}-{d}"] = parse_float(cells[1])
            except ValueError:
                continue
    return out


def _parse_zcyc_html(html):
    out = {}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        cells = [
            re.sub(r"<[^>]+>", "", c).strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        ]
        if len(cells) >= 10 and re.match(r"^\d{2}\.\d{2}\.\d{4}$", cells[0]):
            d, m, y = cells[0].split(".")
            try:
                out[f"{y}-{m}-{d}"] = [parse_float(x) for x in cells[1:10]]
            except ValueError:
                continue
    return out


def _parse_two_col_html(html):
    out = {}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        cells = [
            re.sub(r"<[^>]+>", "", c).strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        ]
        if len(cells) >= 2 and re.match(r"^\d{2}\.\d{2}\.\d{4}$", cells[0]):
            d, m, y = cells[0].split(".")
            try:
                out[f"{y}-{m}-{d}"] = parse_float(cells[1])
            except ValueError:
                continue
    return out


def _parse_depo_html(html):
    out = {}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        cells = [
            re.sub(r"<[^>]+>", "", c).strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        ]
        if len(cells) >= 2 and re.match(r"^(I|II|III)\.\d{2}\.\d{4}$", cells[0]):
            dec, ms, ys = cells[0].split(".")
            mi, yi = int(ms), int(ys)
            if dec == "III":
                pub = f"{yi + 1:04d}-01-05" if mi == 12 else f"{yi:04d}-{mi + 1:02d}-05"
            else:
                pub = f"{yi:04d}-{mi:02d}-{'15' if dec == 'I' else '25'}"
            try:
                out[pub] = parse_float(cells[1])
            except ValueError:
                continue
    return out


def _parse_usd_xml(xml_bytes):
    out = {}
    for rec in ET.fromstring(xml_bytes).findall("Record"):
        d, m, y = rec.attrib["Date"].split(".")
        val = parse_float(rec.find("Value").text)
        nom = parse_float(rec.find("Nominal").text)
        out[f"{y}-{m}-{d}"] = val / nom
    return out


def _parse_infl_html(html):
    out = {}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        cells = [
            re.sub(r"<[^>]+>", "", c).strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        ]
        if len(cells) >= 3 and re.match(r"^\d{2}\.\d{4}$", cells[0]):
            m, y = cells[0].split(".")
            try:
                out[f"{y}-{m}"] = parse_float(cells[2])
            except ValueError:
                continue
    return out


def _parse_mb_html(html):
    out = {}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        cells = [
            re.sub(r"<[^>]+>", "", c).strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        ]
        if len(cells) >= 2 and re.match(r"^\d{2}\.\d{2}\.\d{4}$", cells[0]):
            _, m, y = cells[0].split(".")
            try:
                out[shift_ym(f"{y}-{m}", -1)] = parse_float(cells[1])
            except ValueError:
                continue
    return out


def _parse_meetings_html(html):
    clean = re.sub(r"&nbsp;", " ", html)
    clean = re.sub(r"<[^>]+>", " ", clean)
    clean = re.sub(r"\s+", " ", clean)
    pat = r"(\d{1,2})\s+(" + "|".join(MONTHS_RU) + r")\s+(202[6-9]|203\d)\s+года\s+Заседание Совета директоров"
    return sorted({f"{int(y):04d}-{MONTHS_RU[m]:02d}-{int(d):02d}" for d, m, y in re.findall(pat, clean)})


def _fetch_moex_index(sec, d_from, d_till):
    out = {}
    start = 0
    while True:
        url = (
            f"https://iss.moex.com/iss/history/engines/stock/markets/index/"
            f"securities/{sec}.json?from={d_from}&till={d_till}&start={start}&iss.meta=off"
        )
        js = json.loads(_fetch_bytes(url).decode("utf-8"))
        cols = js["history"]["columns"]
        rows = js["history"]["data"]
        if not rows:
            break
        i_dt, i_cl = cols.index("TRADEDATE"), cols.index("CLOSE")
        for r in rows:
            if r[i_cl] is not None:
                out[r[i_dt]] = float(r[i_cl])
        if len(rows) < 100:
            break
        start += len(rows)
    return out


def _fetch_moex_brent(d_from, d_till):
    sec_url = (
        "https://iss.moex.com/iss/engines/futures/markets/forts/securities.json"
        "?iss.meta=off&securities.columns=SECID,ASSETCODE,LASTTRADEDATE"
    )
    js = json.loads(_fetch_bytes(sec_url).decode("utf-8"))
    br_secs = sorted(
        [r for r in js["securities"]["data"] if r[1] == "BR" and r[2] and r[2] >= d_from],
        key=lambda x: x[2],
    )
    if not br_secs:
        raise RuntimeError("No active MOEX BR futures contracts found")
    # Берём до 2 ближайших контрактов и склеиваем, избегая последних 2 дней до экспирации
    merged = {}
    used = []
    for secid, _, ltd in br_secs[:2]:
        used.append(secid)
        roll_cut = add_days(ltd, -2)
        h_url = (
            f"https://iss.moex.com/iss/history/engines/futures/markets/forts/"
            f"securities/{secid}.json?from={d_from}&till={d_till}&iss.meta=off"
        )
        hj = json.loads(_fetch_bytes(h_url).decode("utf-8"))
        cols = hj["history"]["columns"]
        i_dt, i_cl = cols.index("TRADEDATE"), cols.index("CLOSE")
        for r in hj["history"]["data"]:
            dt_s, cl = r[i_dt], r[i_cl]
            if cl is None:
                continue
            if dt_s not in merged and dt_s <= roll_cut:
                merged[dt_s] = float(cl)
    if not merged:
        # fallback без roll_cut
        secid = br_secs[0][0]
        h_url = (
            f"https://iss.moex.com/iss/history/engines/futures/markets/forts/"
            f"securities/{secid}.json?from={d_from}&till={d_till}&iss.meta=off"
        )
        hj = json.loads(_fetch_bytes(h_url).decode("utf-8"))
        cols = hj["history"]["columns"]
        i_dt, i_cl = cols.index("TRADEDATE"), cols.index("CLOSE")
        for r in hj["history"]["data"]:
            if r[i_cl] is not None:
                merged[r[i_dt]] = float(r[i_cl])
    return merged, "+".join(used)


def _find_row_by_text(grid, needles, fallback, min_row=1, max_row=200):
    for ri in sorted(grid):
        if ri < min_row or ri > max_row:
            continue
        label = str(grid[ri].get(0, "")).lower()
        if all(nd in label for nd in needles):
            return ri
    return fallback


def _parse_ie_xlsx(raw_bytes):
    g = _read_xlsx_grid(raw_bytes, "все годы")
    r_vh = _find_row_by_text(g, ["вырастут очень сильно"], 11, 5, 40)
    r_obs = _find_row_by_text(g, ["наблюдаемая инфляция"], 102, 80, 140)
    r_exp = _find_row_by_text(g, ["ожидаемая инфляция"], 103, 80, 140)
    date_row = 2 if 2 in g else min(ri for ri in g if any(_excel_date(v) for v in g[ri].values()))
    obs_out, exp_out, vh_out = {}, {}, {}
    for ci, v in g[date_row].items():
        dt = _excel_date(v)
        if not dt:
            continue
        ym = dt[:7]
        for ri, dst in ((r_obs, obs_out), (r_exp, exp_out), (r_vh, vh_out)):
            if ci in g.get(ri, {}):
                try:
                    dst[ym] = float(g[ri][ci])
                except (ValueError, TypeError):
                    pass
    return obs_out, exp_out, vh_out


def _parse_monetary_agg_xlsx(raw_bytes):
    g = _read_xlsx_grid(raw_bytes, "денежные")
    date_row = 1
    m0_row = _find_row_by_text(g, ["м0"], 2, 2, 10)
    m2_candidates = [
        ri for ri in sorted(g)
        if "денежная масса (м2)" in str(g[ri].get(0, "")).lower()
        or ("м2" in str(g[ri].get(0, "")).lower() and "м0" not in str(g[ri].get(0, "")).lower())
    ]
    m2_row = m2_candidates[-1] if m2_candidates else 10
    m2_lvl, m0_lvl = {}, {}
    for ci, v in g[date_row].items():
        dt = _excel_date(v)
        if not dt or dt < "2024-01-01":
            continue
        ym = shift_ym(dt[:7], -1)
        try:
            m0_lvl[ym] = float(g[m0_row][ci])
            m2_lvl[ym] = float(g[m2_row][ci])
        except (KeyError, ValueError, TypeError):
            continue
    return m2_lvl, m0_lvl


def _find_rub_fx_pair(grid, anchor_needles, fallback_pair, max_offset=12):
    for ri in sorted(grid):
        lbl = str(grid[ri].get(0, "")).lower()
        if all(nd in lbl for nd in anchor_needles):
            r_rub, r_fx = None, None
            for off in range(1, max_offset + 1):
                sub = str(grid.get(ri + off, {}).get(0, "")).lower()
                if r_rub is None and "в рублях" in sub:
                    r_rub = ri + off
                elif r_rub is not None and r_fx is None and "в иностранной валюте" in sub:
                    r_fx = ri + off
                    return r_rub, r_fx
    return fallback_pair


def _parse_credit_m2x_xlsx(raw_bytes, usd_series):
    g = _read_xlsx_grid(raw_bytes, "млн рублей", exact=True)
    r_m2x_tot = _find_row_by_text(g, ["широкая денежная масса"], 2, 1, 10)
    r_m2_rub = _find_row_by_text(g, ["денежная масса м2"], 4, 2, 12)
    pair_dep = _find_rub_fx_pair(g, ["депозиты населения"], (13, 14), max_offset=8)
    pair_ce = _find_rub_fx_pair(g, ["требования", "экономик"], (25, 26), max_offset=8)
    pair_cc = _find_rub_fx_pair(g, ["нефинансовым организациям"], (28, 29), max_offset=8)
    pair_cr = _find_rub_fx_pair(g, ["населению"], (40, 41), max_offset=8)

    st = {}
    for ci, v in sorted(g[1].items()):
        dt = _excel_date(v)
        if not dt or dt < "2025-01-01":
            continue
        ym = shift_ym(dt[:7], -1)
        try:
            st[ym] = {
                "dt": dt,
                "ce": (float(g[pair_ce[0]][ci]), float(g[pair_ce[1]][ci])),
                "cc": (float(g[pair_cc[0]][ci]), float(g[pair_cc[1]][ci])),
                "cr": (float(g[pair_cr[0]][ci]), float(g[pair_cr[1]][ci])),
                "dep_hh": (float(g[pair_dep[0]][ci]), float(g[pair_dep[1]][ci])),
                "m2x": (float(g[r_m2_rub][ci]), float(g[r_m2x_tot][ci]) - float(g[r_m2_rub][ci])),
            }
        except (KeyError, ValueError, TypeError):
            continue

    yms = sorted(st)
    out = {}
    for k, col in [
        ("ce", "credit_econ_yoy"), ("cc", "credit_corp_yoy"),
        ("cr", "credit_ret_yoy"), ("dep_hh", "dep_hh_yoy"), ("m2x", "m2x_yoy"),
    ]:
        mg = {}
        for i in range(1, len(yms)):
            ym, ymp = yms[i], yms[i - 1]
            r1, f1 = st[ym][k]
            r0, f0 = st[ymp][k]
            u1 = usd_series.at_or_before(st[ym]["dt"])
            u0 = usd_series.at_or_before(st[ymp]["dt"])
            if u1 is None or u0 is None:
                continue
            mg[ym] = 1.0 + ((r1 - r0) + (f1 / u1 - f0 / u0) * 0.5 * (u1 + u0)) / max(r0 + f0, 1.0)
        mys = sorted(mg)
        for i in range(11, len(mys)):
            prod = 1.0
            for j in range(i - 11, i + 1):
                prod *= mg[mys[j]]
            out.setdefault(mys[i], {})[col] = round(100.0 * (prod - 1.0), 2)
    return out


# ------------------ Кэширование и слияние данных ------------------

def _empty_live_cache():
    return {
        "meetings_extra": [],
        "daily": {
            "kr": {}, "zcyc": {}, "ruonia": {}, "depo": {}, "usd": {},
            "imoex": {}, "rts": {}, "rvi": {}, "rgbi": {}, "bliq": {}, "brent": {},
        },
        "cpi_extra": {},
        "ie_raw_exp_extra": {},
        "ie_raw_obs_extra": {},
        "ie_raw_vh_extra": {},
        "mb_raw_extra": {},
        "m2_lvl_extra": {},
        "m0_lvl_extra": {},
        "credit_fx_yoy_extra": {},
    }


def _load_gz_json(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def _save_gz_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


def fetch_live_updates(base, live_cache, as_of_iso, offline=False):
    sources = []
    if offline:
        def _last_pair(key):
            b_last = base["daily"][key][-1][0] if base["daily"].get(key) else None
            c_keys = list(live_cache["daily"].get(key, {}).keys())
            return max([x for x in [b_last] + c_keys if x], default="—")

        for sid, name, prov, last_d in [
            ("cbr_cal_mp", "Календарь заседаний ЦБ РФ", "cbr.ru", max(base["meetings_2027_fallback"])),
            ("cbr_keyrate", "Ключевая ставка ЦБ РФ", "cbr.ru", _last_pair("kr")),
            ("cbr_zcyc", "КБД ОФЗ (кривая доходностей)", "cbr.ru", _last_pair("zcyc")),
            ("cbr_ruonia", "Ставка RUONIA", "cbr.ru", _last_pair("ruonia")),
            ("cbr_depo", "Ставки топ-10 вкладов", "cbr.ru", _last_pair("depo")),
            ("cbr_bliq", "Ликвидность банковского сектора", "cbr.ru", base["monthly_base"][-1]["ym"]),
            ("cbr_usd", "Курс USD/RUB", "cbr.ru", _last_pair("usd")),
            ("moex_indices", "Индексы IMOEX / RTSI / RVI / RGBI", "iss.moex.com", _last_pair("rgbi")),
            ("moex_br", "Нефть Brent (фьючерс BR)", "iss.moex.com", max(live_cache["daily"]["brent"], default=base["monthly_base"][-1]["ym"])),
            ("cbr_infl", "Инфляция ИПЦ (г/г)", "cbr.ru", max(base["daily"]["cpi_by_ym"])),
            ("cbr_mb_nd", "Узкая денежная база", "cbr.ru", max(base["mb_raw"])),
            ("cbr_infl_exp", "Инфляционные ожидания (инФОМ)", "cbr.ru", max(base["daily"]["ie_raw_exp"])),
            ("cbr_dkfs", "Денежная масса M2/M0 и кредиты", "cbr.ru", max(r["ym"] for r in base["monthly_base"] if r.get("m2_yoy") is not None)),
        ]:
            sources.append({
                "id": sid, "name": name, "provider": prov,
                "status": "offline", "last_date": last_d, "detail": "локальный кэш",
            })
        return live_cache, sources

    d_to = datetime.date.fromisoformat(as_of_iso)
    d_from = max(datetime.date(2026, 11, 1), d_to - datetime.timedelta(days=55))
    f_ru, t_ru = d_from.strftime("%d.%m.%Y"), d_to.strftime("%d.%m.%Y")
    f_sl, t_sl = d_from.strftime("%d/%m/%Y"), d_to.strftime("%d/%m/%Y")
    f_iso, t_iso = d_from.isoformat(), d_to.isoformat()
    m_to = d_to.strftime("%m.%Y")
    m_from_mb = f"01.{d_to.year - 2}"

    def _run_src(sid, name, prov, fn):
        try:
            last_d, detail = fn()
            sources.append({
                "id": sid, "name": name, "provider": prov,
                "status": "ok", "last_date": last_d, "detail": detail,
            })
        except Exception as exc:
            sources.append({
                "id": sid, "name": name, "provider": prov,
                "status": "fallback", "last_date": "—", "detail": f"fallback: {str(exc)[:90]}",
            })

    def _upd_cal():
        html = _fetch_bytes("https://www.cbr.ru/dkp/cal_mp/").decode("utf-8", errors="replace")
        ms = _parse_meetings_html(html)
        if not ms:
            raise RuntimeError("No meetings parsed")
        merged = sorted(set(live_cache["meetings_extra"]) | set(ms))
        live_cache["meetings_extra"] = merged
        return merged[-1], f"{len(ms)} дат 2026–2027+"

    def _upd_kr():
        url = f"https://www.cbr.ru/hd_base/KeyRate/?UniDbQuery.Posted=True&UniDbQuery.From={f_ru}&UniDbQuery.To={t_ru}"
        pts = _parse_kr_html(_fetch_bytes(url).decode("utf-8", errors="replace"))
        if not pts:
            raise RuntimeError("Empty KeyRate")
        live_cache["daily"]["kr"].update(pts)
        return max(live_cache["daily"]["kr"]), f"+{len(pts)} дн."

    def _upd_zcyc():
        url = f"https://www.cbr.ru/hd_base/zcyc_params/?UniDbQuery.Posted=True&UniDbQuery.From={f_ru}&UniDbQuery.To={t_ru}"
        pts = _parse_zcyc_html(_fetch_bytes(url).decode("utf-8", errors="replace"))
        if not pts:
            raise RuntimeError("Empty ZCYC")
        live_cache["daily"]["zcyc"].update(pts)
        return max(live_cache["daily"]["zcyc"]), f"+{len(pts)} дн."

    def _upd_ruo():
        url = f"https://www.cbr.ru/hd_base/ruonia/dynamics/?UniDbQuery.Posted=True&UniDbQuery.From={f_ru}&UniDbQuery.To={t_ru}"
        pts = _parse_two_col_html(_fetch_bytes(url).decode("utf-8", errors="replace"))
        if not pts:
            raise RuntimeError("Empty RUONIA")
        live_cache["daily"]["ruonia"].update(pts)
        return max(live_cache["daily"]["ruonia"]), f"+{len(pts)} дн."

    def _upd_depo():
        d_depo = (d_to - datetime.timedelta(days=120)).strftime("%d.%m.%Y")
        url = f"https://www.cbr.ru/statistics/avgprocstav/?UniDbQuery.Posted=True&UniDbQuery.From={d_depo}&UniDbQuery.To={t_ru}"
        pts = _parse_depo_html(_fetch_bytes(url).decode("utf-8", errors="replace"))
        if not pts:
            raise RuntimeError("Empty depo")
        live_cache["daily"]["depo"].update(pts)
        return max(live_cache["daily"]["depo"]), f"+{len(pts)} дек."

    def _upd_bliq():
        d_bl = (d_to - datetime.timedelta(days=90)).strftime("%d.%m.%Y")
        url = f"https://www.cbr.ru/hd_base/bliquidity/?UniDbQuery.Posted=True&UniDbQuery.From={d_bl}&UniDbQuery.To={t_ru}"
        pts = _parse_two_col_html(_fetch_bytes(url).decode("utf-8", errors="replace"))
        if not pts:
            raise RuntimeError("Empty bliquidity")
        live_cache["daily"]["bliq"].update(pts)
        return max(live_cache["daily"]["bliq"]), f"+{len(pts)} дн."

    def _upd_usd():
        url = f"https://www.cbr.ru/scripts/XML_dynamic.asp?date_req1={f_sl}&date_req2={t_sl}&VAL_NM_RQ=R01235"
        pts = _parse_usd_xml(_fetch_bytes(url))
        if not pts:
            raise RuntimeError("Empty USD XML")
        live_cache["daily"]["usd"].update(pts)
        return max(live_cache["daily"]["usd"]), f"+{len(pts)} дн."

    def _upd_moex_idx():
        last_all = []
        for sec, key in [("IMOEX", "imoex"), ("RTSI", "rts"), ("RVI", "rvi"), ("RGBI", "rgbi")]:
            pts = _fetch_moex_index(sec, f_iso, t_iso)
            if not pts:
                raise RuntimeError(f"Empty MOEX {sec}")
            live_cache["daily"][key].update(pts)
            last_all.append(max(live_cache["daily"][key]))
        return min(last_all), "IMOEX/RTSI/RVI/RGBI"

    def _upd_moex_br():
        pts, used = _fetch_moex_brent(f_iso, t_iso)
        live_cache["daily"]["brent"].update(pts)
        return max(live_cache["daily"]["brent"]), f"контракт {used}"

    def _upd_infl():
        url = f"https://www.cbr.ru/hd_base/infl/?UniDbQuery.Posted=True&UniDbQuery.From=01.2026&UniDbQuery.To={m_to}"
        pts = _parse_infl_html(_fetch_bytes(url).decode("utf-8", errors="replace"))
        if not pts:
            raise RuntimeError("Empty CPI")
        live_cache["cpi_extra"].update(pts)
        return max(live_cache["cpi_extra"]), f"{len(pts)} мес."

    def _upd_mb():
        url = f"https://www.cbr.ru/hd_base/mb_nd/mb_nd_month/?UniDbQuery.Posted=True&UniDbQuery.From={m_from_mb}&UniDbQuery.To={m_to}"
        pts = _parse_mb_html(_fetch_bytes(url).decode("utf-8", errors="replace"))
        if not pts:
            raise RuntimeError("Empty mb_nd")
        live_cache["mb_raw_extra"].update(pts)
        return max(live_cache["mb_raw_extra"]), f"{len(pts)} мес."

    def _upd_ie():
        page = _fetch_bytes("https://www.cbr.ru/statistics/ddkp/inflationary_expectations/").decode("utf-8", errors="replace")
        hrefs = re.findall(r'href="([^"]+Infl_exp[^"]+\.xlsx)"', page, re.I)
        if not hrefs:
            raise RuntimeError("Infl_exp link not found")
        href = hrefs[0] if hrefs[0].startswith("http") else "https://www.cbr.ru" + hrefs[0]
        obs_m, exp_m, vh_m = _parse_ie_xlsx(_fetch_bytes(href, timeout=35))
        if not exp_m:
            raise RuntimeError("Empty Infl_exp table")
        live_cache["ie_raw_obs_extra"].update(obs_m)
        live_cache["ie_raw_exp_extra"].update(exp_m)
        live_cache["ie_raw_vh_extra"].update(vh_m)
        return max(exp_m), os.path.basename(href)

    def _upd_dkfs():
        page = _fetch_bytes("https://www.cbr.ru/statistics/macro_itm/dkfs/").decode("utf-8", errors="replace")
        ma_hrefs = re.findall(r'href="([^"]+monetary_agg\.xlsx)"', page, re.I)
        cm_hrefs = re.findall(r'href="([^"]+credit_m2x\.xlsx)"', page, re.I)
        if not ma_hrefs or not cm_hrefs:
            raise RuntimeError("DKFS xlsx links not found")
        ma_url = ma_hrefs[0] if ma_hrefs[0].startswith("http") else "https://www.cbr.ru" + ma_hrefs[0]
        cm_url = cm_hrefs[0] if cm_hrefs[0].startswith("http") else "https://www.cbr.ru" + cm_hrefs[0]
        m2_lvl, m0_lvl = _parse_monetary_agg_xlsx(_fetch_bytes(ma_url, timeout=40))
        live_cache["m2_lvl_extra"].update(m2_lvl)
        live_cache["m0_lvl_extra"].update(m0_lvl)
        # USD series (base + fresh) для FX-очистки кредитных агрегатов
        usd_map = dict(base["daily"]["usd"])
        usd_map.update(live_cache["daily"]["usd"])
        usd_s = DailySeries(list(usd_map.items()))
        fx_yoy = _parse_credit_m2x_xlsx(_fetch_bytes(cm_url, timeout=45), usd_s)
        if not fx_yoy:
            raise RuntimeError("Empty credit_m2x FX YoY")
        live_cache["credit_fx_yoy_extra"].update(fx_yoy)
        last_m = max(max(m2_lvl), max(fx_yoy))
        return last_m, f"M2 {max(m2_lvl)}, кредиты {max(fx_yoy)}"

    _run_src("cbr_cal_mp", "Календарь заседаний ЦБ РФ", "cbr.ru", _upd_cal)
    _run_src("cbr_keyrate", "Ключевая ставка ЦБ РФ", "cbr.ru", _upd_kr)
    _run_src("cbr_zcyc", "КБД ОФЗ (кривая доходностей)", "cbr.ru", _upd_zcyc)
    _run_src("cbr_ruonia", "Ставка RUONIA", "cbr.ru", _upd_ruo)
    _run_src("cbr_depo", "Ставки топ-10 вкладов", "cbr.ru", _upd_depo)
    _run_src("cbr_bliq", "Ликвидность банковского сектора", "cbr.ru", _upd_bliq)
    _run_src("cbr_usd", "Курс USD/RUB", "cbr.ru", _upd_usd)
    _run_src("moex_indices", "Индексы IMOEX / RTSI / RVI / RGBI", "iss.moex.com", _upd_moex_idx)
    _run_src("moex_br", "Нефть Brent (фьючерс BR)", "iss.moex.com", _upd_moex_br)
    _run_src("cbr_infl", "Инфляция ИПЦ (г/г)", "cbr.ru", _upd_infl)
    _run_src("cbr_mb_nd", "Узкая денежная база", "cbr.ru", _upd_mb)
    _run_src("cbr_infl_exp", "Инфляционные ожидания (инФОМ)", "cbr.ru", _upd_ie)
    _run_src("cbr_dkfs", "Денежная масса M2/M0 и кредиты", "cbr.ru", _upd_dkfs)
    return live_cache, sources


# ------------------ Сборка объединённых данных без утечек ------------------

def build_merged_bundles(base, live_cache, as_of_limit=None, offline=False):
    def _filt(mapping):
        if as_of_limit is None:
            return mapping
        return {d: v for d, v in mapping.items() if d <= as_of_limit}

    def _merge_daily(key, is_zcyc=False):
        mp = {}
        for d, v in base["daily"][key]:
            mp[d] = dict(zip(ZCYC_KEYS, v)) if is_zcyc else float(v)
        for d, v in live_cache["daily"].get(key, {}).items():
            mp[d] = dict(zip(ZCYC_KEYS, v)) if is_zcyc else float(v)
        mp = _filt(mp)
        return DailySeries(list(mp.items()))

    kr_s = _merge_daily("kr")
    zcyc_s = _merge_daily("zcyc", is_zcyc=True)
    ruo_s = _merge_daily("ruonia")
    depo_s = _merge_daily("depo")
    usd_s = _merge_daily("usd")
    imoex_s = _merge_daily("imoex")
    rgbi_s = _merge_daily("rgbi")

    # Дополнительные дневные ряды (для новых месяцев >= 2026-12)
    rts_s = DailySeries(list(_filt(live_cache["daily"].get("rts", {})).items())) if live_cache["daily"].get("rts") else None
    rvi_s = DailySeries(list(_filt(live_cache["daily"].get("rvi", {})).items())) if live_cache["daily"].get("rvi") else None
    bliq_s = DailySeries(list(_filt(live_cache["daily"].get("bliq", {})).items())) if live_cache["daily"].get("bliq") else None
    brent_s = DailySeries(list(_filt(live_cache["daily"].get("brent", {})).items())) if live_cache["daily"].get("brent") else None

    live_date = min(zcyc_s.dates[-1], rgbi_s.dates[-1], imoex_s.dates[-1])
    live_ym = live_date[:7]

    cpi_map = dict(base["daily"]["cpi_by_ym"])
    cpi_map.update(live_cache.get("cpi_extra", {}))
    if as_of_limit is not None:
        cpi_map = {ym: v for ym, v in cpi_map.items() if ym <= live_ym}

    ie_raw_exp = dict(base["daily"]["ie_raw_exp"])
    ie_raw_exp.update(live_cache.get("ie_raw_exp_extra", {}))
    ie_raw_obs = dict(base["daily"]["ie_raw_obs"])
    ie_raw_obs.update(live_cache.get("ie_raw_obs_extra", {}))
    ie_raw_vh = dict(base["daily"]["ie_raw_vh"])
    ie_raw_vh.update(live_cache.get("ie_raw_vh_extra", {}))
    if as_of_limit is not None:
        ie_raw_exp = {ym: v for ym, v in ie_raw_exp.items() if ym <= live_ym}
        ie_raw_obs = {ym: v for ym, v in ie_raw_obs.items() if ym <= live_ym}
        ie_raw_vh = {ym: v for ym, v in ie_raw_vh.items() if ym <= live_ym}

    ie_by_ym = {}
    cur = "2013-03"
    last_ie = None
    end_ie_ym = live_ym
    while cur <= end_ie_ym:
        if cur in ie_raw_exp:
            last_ie = ie_raw_exp[cur]
        if last_ie is not None:
            ie_by_ym[cur] = last_ie
        cur = shift_ym(cur, 1)

    all_meetings = sorted(
        set(base["meetings_base"])
        | set(base["meetings_2027_fallback"])
        | set(live_cache.get("meetings_extra", []))
    )

    daily = {
        "kr": kr_s, "zcyc": zcyc_s, "ruonia": ruo_s, "depo": depo_s,
        "usd": usd_s, "imoex": imoex_s, "rgbi": rgbi_s,
        "cpi_by_ym": cpi_map, "ie_by_ym": ie_by_ym,
    }

    # Помесячная база: 2013-09..2026-11 неизменны (при --as-of строго <= live_ym)
    mb_raw = dict(base["mb_raw"])
    mb_raw.update(live_cache.get("mb_raw_extra", {}))
    if as_of_limit is not None:
        mb_raw = {ym: v for ym, v in mb_raw.items() if ym <= live_ym}
    mb_yoy = {
        ym: 100.0 * (val / mb_raw[shift_ym(ym, -12)] - 1.0)
        for ym, val in mb_raw.items()
        if shift_ym(ym, -12) in mb_raw
    }

    m2_lvl = dict(live_cache.get("m2_lvl_extra", {}))
    m0_lvl = dict(live_cache.get("m0_lvl_extra", {}))
    fx_yoy = dict(live_cache.get("credit_fx_yoy_extra", {}))
    if as_of_limit is not None:
        m2_lvl = {ym: v for ym, v in m2_lvl.items() if ym <= live_ym}
        m0_lvl = {ym: v for ym, v in m0_lvl.items() if ym <= live_ym}
        fx_yoy = {ym: v for ym, v in fx_yoy.items() if ym <= live_ym}

    base_by_ym = {r["ym"]: dict(r) for r in base["monthly_base"]}
    base_cut_ym = min(live_ym, "2026-12")
    wrows = [dict(r) for r in base["monthly_base"] if r["ym"] < base_cut_ym]

    def _build_or_refresh_month(ym):
        row = dict(base_by_ym[ym]) if ym in base_by_ym else {c: None for c in MONTHLY_COLS}
        row["ym"] = ym
        use_live_refresh = (
            (not offline)
            or (live_date > "2026-12-22")
            or (ym > "2026-12")
            or (live_date < "2026-12-22" and ym == live_ym)
        )
        if not use_live_refresh and ym in base_by_ym:
            return row

        cutoff = min(month_end(ym), live_date)
        kv = kr_s.at_or_before(cutoff)
        if kv is not None:
            row["kr"] = kv
        zc = zcyc_s.at_or_before(cutoff)
        if zc:
            for k in ["z025", "z05", "z1", "z2", "z3", "z5", "z10"]:
                row[k] = zc[k]
        r10 = ruo_s.window(cutoff, 10)
        if r10:
            row["ruonia_10d"] = sum(r10) / len(r10)
        dp = depo_s.at_or_before(cutoff)
        if dp is not None:
            row["top10_depo"] = dp
        uv = usd_s.at_or_before(cutoff)
        if uv is not None:
            row["usd"] = uv
        uw = usd_s.window(cutoff, 22)
        if uw:
            row["usd_vol"] = (
                math.sqrt(sum((math.log(uw[k] / uw[k - 1])) ** 2 for k in range(1, len(uw))) / (len(uw) - 1))
                * math.sqrt(252.0) * 100.0
            )
        imv = imoex_s.at_or_before(cutoff)
        if imv is not None:
            row["imoex"] = imv
        if rts_s is not None and rts_s.at_or_before(cutoff) is not None:
            row["rts"] = rts_s.at_or_before(cutoff)
        if rvi_s is not None and rvi_s.at_or_before(cutoff) is not None:
            row["rvi"] = rvi_s.at_or_before(cutoff)
        if bliq_s is not None and bliq_s.at_or_before(cutoff) is not None:
            row["bliq_def"] = bliq_s.at_or_before(cutoff)
        if brent_s is not None and brent_s.at_or_before(cutoff) is not None:
            row["brent"] = brent_s.at_or_before(cutoff)

        if ym in cpi_map:
            row["cpi_yoy"] = cpi_map[ym]
        if ym in ie_raw_obs:
            row["infl_obs"] = ie_raw_obs[ym]
        if ym in ie_raw_exp:
            row["infl_exp"] = ie_raw_exp[ym]
        if ym in ie_raw_vh:
            row["ie_very_high"] = ie_raw_vh[ym]
        if ym in m2_lvl and shift_ym(ym, -12) in m2_lvl:
            row["m2_yoy"] = round(100.0 * (m2_lvl[ym] / m2_lvl[shift_ym(ym, -12)] - 1.0), 2)
        if ym in m0_lvl and shift_ym(ym, -12) in m0_lvl:
            row["m0_yoy"] = round(100.0 * (m0_lvl[ym] / m0_lvl[shift_ym(ym, -12)] - 1.0), 2)
        if ym in fx_yoy:
            for col, val in fx_yoy[ym].items():
                row[col] = val
        return row

    cur_ym = base_cut_ym
    while cur_ym <= live_ym:
        wrows.append(_build_or_refresh_month(cur_ym))
        cur_ym = shift_ym(cur_ym, 1)

    for col in ["infl_obs", "infl_exp", "ie_very_high"]:
        last = None
        for r in wrows:
            if r.get(col) is not None:
                last = r[col]
            else:
                r[col] = last

    return daily, wrows, mb_yoy, all_meetings, live_date


def build_monthly_features(wrows, mb_yoy, allow_live_macro_ffill=False):
    # Для самой свежей живой строки допускаем подтягивание последнего опубликованного макро (только для t-1)
    work_rows = wrows
    live_ffill_note = None
    if allow_live_macro_ffill and len(wrows) >= 2:
        work_rows = [dict(r) for r in wrows]
        prev_r = work_rows[-2]
        filled = []
        for col in [
            "cpi_yoy", "infl_obs", "infl_exp", "ie_very_high",
            "m2_yoy", "m0_yoy", "m2x_yoy", "credit_econ_yoy",
            "credit_corp_yoy", "credit_ret_yoy", "dep_hh_yoy",
        ]:
            if prev_r.get(col) is None:
                for k in range(len(work_rows) - 3, -1, -1):
                    if work_rows[k].get(col) is not None:
                        prev_r[col] = work_rows[k][col]
                        filled.append(col)
                        break
        if filled:
            live_ffill_note = f"лаг публикации на {prev_r['ym']}: {', '.join(filled)}"

    feats = []
    for i in range(6, len(work_rows)):
        r = work_rows[i]
        r1, r2, r3, r4, r6 = work_rows[i - 1], work_rows[i - 2], work_rows[i - 3], work_rows[i - 4], work_rows[i - 6]
        mb1 = mb_yoy.get(r1["ym"])
        mb4 = mb_yoy.get(r4["ym"])
        if allow_live_macro_ffill and i == len(work_rows) - 1 and mb1 is None:
            cand_mbs = sorted(ym for ym in mb_yoy if ym <= r1["ym"])
            if cand_mbs:
                mb1 = mb_yoy[cand_mbs[-1]]
        req = [
            r["kr"], r1["kr"], r3["kr"], r6["kr"],
            r["z025"], r["z05"], r["z1"], r["z2"], r["z3"], r["z5"], r["z10"],
            r1["z1"], r3["z2"],
            r["ruonia_10d"], r["top10_depo"], r1["top10_depo"], r3["top10_depo"],
            r["bliq_def"], r3["bliq_def"],
            r["imoex"], r1["imoex"], r3["imoex"], r6["imoex"],
            r["rts"], r3["rts"], r["rvi"],
            r["usd"], r1["usd"], r3["usd"], r6["usd"], r["usd_vol"],
            r["brent"], r3["brent"],
            r1["cpi_yoy"], r2["cpi_yoy"], r4["cpi_yoy"], r6["cpi_yoy"],
            r1["infl_obs"], r1["infl_exp"], r4["infl_exp"], r1["ie_very_high"],
            r1["m2_yoy"], r4["m2_yoy"], r1["m0_yoy"], r1["m2x_yoy"],
            r1["credit_econ_yoy"], r4["credit_econ_yoy"],
            r1["credit_corp_yoy"], r4["credit_corp_yoy"],
            r1["credit_ret_yoy"], r1["dep_hh_yoy"],
            mb1, mb4,
        ]
        if any(v is None for v in req):
            continue

        kr = r["kr"]
        cpi = r1["cpi_yoy"]
        ie = r1["infl_exp"]
        tr_krs = [work_rows[j]["kr"] for j in range(max(0, i - 36), i + 1) if work_rows[j]["kr"] is not None]
        kr_dev36 = kr - sum(tr_krs) / len(tr_krs)

        feats.append({
            "idx": i, "ym": r["ym"], "kr": kr, "kr_dev36": kr_dev36,
            "sp_025": r["z025"] - kr, "sp_05": r["z05"] - kr, "sp_1y": r["z1"] - kr,
            "sp_2y": r["z2"] - kr, "sp_3y": r["z3"] - kr, "sp_5y": r["z5"] - kr, "sp_10y": r["z10"] - kr,
            "fwd_3m3m": 2.0 * r["z05"] - r["z025"] - kr,
            "fwd_6m6m": 2.0 * r["z1"] - r["z05"] - kr,
            "fwd_1y1y": 2.0 * r["z2"] - r["z1"] - kr,
            "fwd_2y3y": (5.0 * r["z5"] - 2.0 * r["z2"]) / 3.0 - kr,
            "slope_5_1": r["z5"] - r["z1"],
            "bfly_2y": 2.0 * r["z2"] - r["z05"] - r["z5"],
            "z1_1m": r["z1"] - r1["z1"], "z2_3m": r["z2"] - r3["z2"],
            "depo_sp": r["top10_depo"] - kr,
            "depo_1m": r["top10_depo"] - r1["top10_depo"],
            "depo_3m": r["top10_depo"] - r3["top10_depo"],
            "ruo_sp": r["ruonia_10d"] - kr,
            "bliq_3m": r["bliq_def"] - r3["bliq_def"],
            "im_1m": 100.0 * (r["imoex"] / r1["imoex"] - 1.0),
            "im_3m": 100.0 * (r["imoex"] / r3["imoex"] - 1.0),
            "im_6m": 100.0 * (r["imoex"] / r6["imoex"] - 1.0),
            "rts_3m": 100.0 * (r["rts"] / r3["rts"] - 1.0),
            "rvi": r["rvi"],
            "usd_3m": 100.0 * (r["usd"] / r3["usd"] - 1.0),
            "usd_6m": 100.0 * (r["usd"] / r6["usd"] - 1.0),
            "usd_vol": r["usd_vol"],
            "brent_r3": 100.0 * ((r["brent"] * r["usd"]) / (r3["brent"] * r3["usd"]) - 1.0),
            "igap": cpi - 4.0,
            "cpi_1m": cpi - r2["cpi_yoy"], "cpi_3m": cpi - r4["cpi_yoy"], "cpi_6m": cpi - r6["cpi_yoy"],
            "rr": kr - cpi, "rr_exp": kr - ie,
            "iobs": r1["infl_obs"], "ie_gap": ie - 10.0, "ie_3m": ie - r4["infl_exp"], "ie_vh": r1["ie_very_high"],
            "m2": r1["m2_yoy"], "m2_3m": r1["m2_yoy"] - r4["m2_yoy"], "m2_r": r1["m2_yoy"] - cpi,
            "m0": r1["m0_yoy"], "m2x": r1["m2x_yoy"], "mb": mb1, "mb_3m": mb1 - mb4,
            "ce": r1["credit_econ_yoy"], "cc": r1["credit_corp_yoy"],
            "cc_3m": r1["credit_corp_yoy"] - r4["credit_corp_yoy"],
            "cr": r1["credit_ret_yoy"], "ce_3m": r1["credit_econ_yoy"] - r4["credit_econ_yoy"],
            "dep_mr": r1["dep_hh_yoy"] - r1["credit_ret_yoy"],
            "kr_lvl": kr, "kr_1m": kr - r1["kr"], "kr_3m": kr - r3["kr"],
            "kr_1m_clip": max(-1.5, min(1.5, kr - r1["kr"])),
            "kr_3m_clip": max(-2.5, min(2.5, kr - r3["kr"])),
            "rr_tight": max(0.0, (kr - ie) - 4.0),
            "sp_med": 0.5 * (r["z1"] - kr) + 0.5 * (r["z2"] - kr),
            "sp_long": 0.5 * (r["z5"] - kr) + 0.5 * (r["z10"] - kr),
        })
    return feats, live_ffill_note


# ------------------ Запуск моделей M1 / M2 / M3 v2 ------------------

def _m1_features_at(t, daily, meet_dy, pool_meetings, allow_macro_lag_fallback=False):
    tm1 = add_days(t, -1)
    kr = daily["kr"].at_or_before(t)
    zc = daily["zcyc"].at_or_before(t)
    z5 = daily["zcyc"].at_or_before(add_days(t, -7))
    z14 = daily["zcyc"].at_or_before(add_days(t, -14))
    z30 = daily["zcyc"].at_or_before(add_days(t, -30))
    z90 = daily["zcyc"].at_or_before(add_days(t, -90))
    r5 = daily["ruonia"].window(tm1, 5)
    r20 = daily["ruonia"].window(tm1, 20)
    dp = daily["depo"].at_or_before(t)
    dp30 = daily["depo"].at_or_before(add_days(t, -30))
    u = daily["usd"].at_or_before(t)
    u14 = daily["usd"].at_or_before(add_days(t, -14))
    u30 = daily["usd"].at_or_before(add_days(t, -30))
    im = daily["imoex"].at_or_before(t)
    im30 = daily["imoex"].at_or_before(add_days(t, -30))
    im90 = daily["imoex"].at_or_before(add_days(t, -90))
    rg = daily["rgbi"].at_or_before(t)
    rg5 = daily["rgbi"].at_or_before(add_days(t, -7))
    rg14 = daily["rgbi"].at_or_before(add_days(t, -14))
    rg30 = daily["rgbi"].at_or_before(add_days(t, -30))
    if not all([
        kr is not None, zc, z5, z14, z30, z90, r5, r20,
        dp is not None, dp30 is not None,
        u is not None, u14 is not None, u30 is not None,
        im is not None, im30 is not None, im90 is not None,
        rg is not None, rg5 is not None, rg14 is not None, rg30 is not None,
    ]):
        return None

    dt = datetime.date.fromisoformat(t)
    cym = f"{dt.year:04d}-{dt.month:02d}"
    ym_cpi = shift_ym(cym, -1 if dt.day >= 15 else -2)
    ym_inf = shift_ym(cym, -1)
    cpi_map, ie_map = daily["cpi_by_ym"], daily["ie_by_ym"]
    if allow_macro_lag_fallback:
        while ym_cpi not in cpi_map and ym_cpi > "2013-06":
            ym_cpi = shift_ym(ym_cpi, -1)
        while ym_inf not in ie_map and ym_inf > "2013-06":
            ym_inf = shift_ym(ym_inf, -1)
    cpi = cpi_map.get(ym_cpi)
    cpi1 = cpi_map.get(shift_ym(ym_cpi, -1))
    cpi3 = cpi_map.get(shift_ym(ym_cpi, -3))
    ie = ie_map.get(ym_inf)
    ie3 = ie_map.get(shift_ym(ym_inf, -3))
    if any(v is None for v in [cpi, cpi1, cpi3, ie, ie3]):
        return None

    past_ms = [m for m in pool_meetings if m < t and m in meet_dy]
    if len(past_ms) < 2:
        p1, p2, streak = 0.0, 0.0, 0.0
    else:
        p1 = meet_dy[past_ms[-1]]
        p2 = meet_dy[past_ms[-2]]
        s1 = 1.0 if p1 >= 0.25 else (-1.0 if p1 <= -0.25 else 0.0)
        streak = 0.0
        for pm in reversed(past_ms[-4:]):
            sm = 1.0 if meet_dy[pm] >= 0.25 else (-1.0 if meet_dy[pm] <= -0.25 else 0.0)
            if sm == s1 and s1 != 0.0:
                streak += sm
            else:
                break

    ruo5 = sum(r5) / 5.0
    ruo20 = sum(r20) / 20.0
    kr_pre90 = daily["kr"].at_or_before(add_days(t, -90))
    kr_chg90 = abs(kr - (kr_pre90 if kr_pre90 is not None else kr))

    return {
        "t_date": t, "kr": kr, "kr_chg90": kr_chg90,
        "sp_025": zc["z025"] - kr, "sp_05": zc["z05"] - kr,
        "sp_075": zc["z075"] - kr, "sp_1y": zc["z1"] - kr,
        "fwd_3m3m": 2.0 * zc["z05"] - zc["z025"] - kr,
        "fslope": zc["z05"] - zc["z025"],
        "z025_5d": zc["z025"] - z5["z025"], "z025_14d": zc["z025"] - z14["z025"],
        "z05_14d": zc["z05"] - z14["z05"], "z1_14d": zc["z1"] - z14["z1"],
        "z1_30d": zc["z1"] - z30["z1"], "z2_90d": zc["z2"] - z90["z2"],
        "rgbi_5d": 100.0 * (rg / rg5 - 1.0), "rgbi_14d": 100.0 * (rg / rg14 - 1.0),
        "rgbi_30d": 100.0 * (rg / rg30 - 1.0),
        "p1": max(-2.0, min(2.0, p1)), "p2": max(-3.0, min(3.0, p1 + p2)), "streak": streak,
        "ruo5_sp": ruo5 - kr, "ruo_mom": ruo5 - ruo20,
        "depo_sp": dp - kr, "depo_1m": dp - dp30,
        "cpi_1m": cpi - cpi1, "cpi_3m": cpi - cpi3,
        "ie_3m": ie - ie3, "rr_exp": kr - ie,
        "usd_14d": 100.0 * (u / u14 - 1.0), "usd_30d": 100.0 * (u / u30 - 1.0),
        "im_30d": 100.0 * (im / im30 - 1.0), "im_90d": 100.0 * (im / im90 - 1.0),
    }


def _gate_decision(pe_raw, probs):
    pc = max(range(3), key=lambda k: probs[k])
    if pc == 1 and probs[1] >= 0.48 and abs(pe_raw) < 0.38:
        return 0.0
    if pc == 2 and pe_raw >= 0.0:
        return max(0.25, round(pe_raw * 4.0) / 4.0)
    if pc == 0 and pe_raw <= 0.0:
        return min(-0.25, round(pe_raw * 4.0) / 4.0)
    if (pc == 2 and pe_raw < 0.0) or (pc == 0 and pe_raw > 0.0):
        return 0.0
    return round_cbr(pe_raw, dz=0.22)


def _m1_fit_and_predict(train_rows, target_row):
    y_tr = [x["dy"] for x in train_rows]
    cf = [abs(x["dy"]) >= 2.0 or x["kr_chg90"] >= 4.0 for x in train_rows]
    m_huber = WeightedHuberElasticNet(
        alpha=24.0, l1=0.0, delta=0.4, clip_y=2.0, decay=0.975, crisis_w=0.20, robust_sc=True
    ).fit([[x[c] for c in M1_ALL] for x in train_rows], y_tr, crisis_flags=cf)
    m_lad = WeightedHuberElasticNet(
        alpha=14.0, l1=2.0, delta=0.15, clip_y=2.0, signs=M1_SIGNS,
        decay=0.975, crisis_w=0.20, robust_sc=True,
    ).fit([[x[c] for c in M1_SIGN_COLS] for x in train_rows], y_tr, crisis_flags=cf)
    m_pls = WeightedBlockPLS(
        M1_BLOCKS, alpha=8.0, delta=0.4, clip_y=2.0, signs=[1, 1, 1, 1],
        decay=0.975, crisis_w=0.20, robust_sc=True,
    ).fit(train_rows, y_tr, crisis_flags=cf)
    ok_i = [i for i in range(len(train_rows)) if not cf[i]]
    if len(ok_i) < 12:
        ok_i = list(range(len(train_rows)))
    clf = SoftmaxClassifier(l2=3.0, lr=0.15, epochs=180).fit(
        [m_pls.Z_train[i] for i in ok_i], [to_class(y_tr[i]) for i in ok_i]
    )
    pe_raw = (
        0.35 * m_huber.predict_one([target_row[c] for c in M1_ALL])
        + 0.35 * m_lad.predict_one([target_row[c] for c in M1_SIGN_COLS])
        + 0.30 * m_pls.predict_one(target_row)
    )
    probs = clf.predict_proba_one(m_pls.transform_one(target_row))
    return {"ens_raw": pe_raw, "champ": _gate_decision(pe_raw, probs), "probs": probs}


def _m2_fit_and_predict(train_rows, train_y, target_row, h, with_probs=True):
    cy, dh = CLIP_ALL[h], DELTA_ALL[h]
    ct_cols = M2_CT_LONG if h >= 4 else M2_CT_CLIP
    ct_signs = M2_CT_SIGNS_LONG if h >= 4 else M2_CT_SIGNS
    m_ct = WeightedHuberElasticNet(
        alpha=16.0, l1=0.0, delta=dh, clip_y=cy, signs=ct_signs,
        decay=DECAY_M2, crisis_w=1.0, robust_sc=False,
    ).fit([[tf[c] for c in ct_cols] for tf in train_rows], train_y)
    m_pls = WeightedBlockPLS(
        M2_BLOCKS, alpha=14.0, delta=dh, clip_y=cy, signs=[1] * len(M2_BLOCKS),
        decay=DECAY_M2, crisis_w=1.0, robust_sc=False,
    ).fit(train_rows, train_y)
    p_raw = 0.70 * m_ct.predict_one([target_row[c] for c in ct_cols]) + 0.30 * m_pls.predict_one(target_row)
    probs = None
    if with_probs:
        clf = SoftmaxClassifier(l2=4.0, lr=0.15, epochs=180).fit(
            m_pls.Z_train, [to_class(v) for v in train_y]
        )
        probs = clf.predict_proba_one(m_pls.transform_one(target_row))
    return {
        "champ_raw": p_raw,
        "champ_step": round_cbr(p_raw, dz=0.20 if h == 1 else 0.15),
        "probs": probs,
    }


def _apply_causal_scale_v4(raw_by_ym, feats, kr_by_idx, feb22_idx, min_h=V4_SCALE_MIN_H, beta_cap=V4_SCALE_CAP):
    """Строго каузальная калибровка амплитуды beta_h(t) по прошлым нешоковым точкам с target <= t."""
    feat_by_ym = {f["ym"]: f for f in feats}
    eval_yms = sorted(raw_by_ym.keys())
    scaled = {ym: dict(raw_by_ym[ym]) for ym in eval_yms}

    for h in CURVE_H_LIST:
        if h < min_h:
            continue
        hist_pairs = []
        for ym in eval_yms:
            f = feat_by_ym[ym]
            if h not in raw_by_ym[ym]:
                continue
            if (f["idx"] + h) in kr_by_idx and kr_by_idx[f["idx"] + h] is not None:
                dy = kr_by_idx[f["idx"] + h] - f["kr"]
                is_sh = (f["idx"] < feb22_idx <= f["idx"] + h)
                hist_pairs.append((f["idx"] + h, raw_by_ym[ym][h], dy, is_sh))
        for ym in eval_yms:
            if h not in raw_by_ym[ym]:
                continue
            cur_idx = feat_by_ym[ym]["idx"]
            past = [
                (pr, ac) for tgt_idx, pr, ac, is_sh in hist_pairs
                if tgt_idx <= cur_idx and not is_sh
            ]
            if len(past) >= 12:
                num = sum(pr * ac for pr, ac in past)
                den = sum(pr * pr for pr, _ in past)
                beta = max(1.0, min(beta_cap, num / den)) if den > 1e-6 else 1.0
            else:
                beta = 1.0
            scaled[ym][h] = raw_by_ym[ym][h] * beta
    return scaled


def _m3_fit_and_predict(train_rows, train_y, target_row, h, with_probs=True):
    cy, dh = CLIP_ALL[h], DELTA_ALL[h]
    m_ecm = WeightedHuberElasticNet(
        alpha=20.0, l1=0.0, delta=dh, clip_y=cy, signs=M3_ECM_SIGNS,
        decay=DECAY_M3, crisis_w=1.0, robust_sc=False,
    ).fit([[tf[c] for c in M3_ECM_COLS] for tf in train_rows], train_y)
    m_blk = WeightedBlockPLS(
        M3_BLOCKS, alpha=18.0, delta=dh, clip_y=cy, signs=[1, 1, 1, 1],
        decay=DECAY_M3, crisis_w=1.0, robust_sc=False,
    ).fit(train_rows, train_y)
    p_ecm = m_ecm.predict_one([target_row[c] for c in M3_ECM_COLS])
    p_blk = m_blk.predict_one(target_row)
    p_raw = 0.50 * p_ecm + 0.50 * p_blk
    probs = None
    if with_probs:
        clf = SoftmaxClassifier(l2=4.0, lr=0.15, epochs=180).fit(
            m_blk.Z_train, [to_class(v) for v in train_y]
        )
        probs = clf.predict_proba_one(m_blk.transform_one(target_row))
    return {
        "ecm": p_ecm, "blk4": p_blk,
        "champ_raw": p_raw,
        "champ_step": round_cbr(p_raw, dz=0.15),
        "probs": probs,
    }


def compute_report(
    daily, wrows, mb_yoy, all_meetings, live_date, mode, sources,
    live_ffill_note=None, return_backtest=False,
):
    completed_meetings = [
        m for m in all_meetings
        if m < live_date and daily["kr"].dates[-1] >= add_days(m, 3)
    ]
    next_meeting = next((m for m in all_meetings if m > live_date), "2027-02-12")
    days_to_meeting = (datetime.date.fromisoformat(next_meeting) - datetime.date.fromisoformat(live_date)).days
    if days_to_meeting <= 5:
        active_m1_code = "M1_3d"
    elif days_to_meeting <= 10:
        active_m1_code = "M1_7d"
    elif days_to_meeting <= 17:
        active_m1_code = "M1_14d"
    elif days_to_meeting <= 25:
        active_m1_code = "M1_21d"
    else:
        active_m1_code = "M1_30d"
    m1_out_of_domain = days_to_meeting > 35
    meet_dy = {
        md: round(kr_after_meeting(daily["kr"], md) - daily["kr"].at_or_before(md), 4)
        for md in completed_meetings
    }
    meeting_years = {m[:4] for m in all_meetings}
    meeting_yms = {m[:7] for m in all_meetings}

    def _has_meeting_ym(ym):
        return (ym in meeting_yms) if ym[:4] in meeting_years else (int(ym.split("-")[1]) in MEET_MONTHS)

    entries = []

    # ---- M1 v2 ----
    live_feat = _m1_features_at(
        live_date, daily, meet_dy, completed_meetings, allow_macro_lag_fallback=True
    )
    if live_feat is None:
        raise RuntimeError(f"Failed to build M1 live features on {live_date}")

    m1_raw_shifts = []
    bt_horizons = {}
    for lead_days, key, label in LEADS:
        rows = []
        for mi, md in enumerate(completed_meetings):
            feat = _m1_features_at(add_days(md, -lead_days), daily, meet_dy, completed_meetings[:mi])
            if feat is None:
                continue
            feat["m_date"] = md
            feat["dy"] = round(kr_after_meeting(daily["kr"], md) - feat["kr"], 4)
            feat["is_shock22"] = ("2022-02-20" <= md <= "2022-06-15")
            rows.append(feat)

        eval_rows = [r for r in rows if r["m_date"] >= "2019-06-01"]
        y_true, is24, is_sh, yp, eval_meta = [], [], [], [], []
        for r in eval_rows:
            tr = [x for x in rows if x["m_date"] < r["t_date"]]
            out = _m1_fit_and_predict(tr, r)
            y_true.append(r["dy"])
            is24.append(r["m_date"] >= "2024-01-01")
            is_sh.append(r["is_shock22"])
            yp.append(out["champ"])
            if key == "7d":
                eval_meta.append({
                    "target": r["m_date"],
                    "as_of": r["t_date"],
                    "kr_before": round(r["kr"], 2),
                })

        m19 = eval_metrics(y_true, yp, shock_mask=is_sh)
        m24 = eval_metrics(y_true, yp, mask=is24)
        live_out = _m1_fit_and_predict(rows, live_feat)
        pred_kr = round(live_feat["kr"] + live_out["champ"], 2)
        if key == "7d":
            ranges, loo_r = build_confidence_ranges(pred_kr, y_true, yp, is24, is_sh, return_loo=True)
            bt_horizons["M1_7d"] = {
                "horizon_code": "M1_7d",
                "label": "За 7 дн. до заседания",
                "rows": _build_backtest_rows(eval_meta, y_true, yp, is_sh, ranges, loo_r),
            }
        else:
            ranges = build_confidence_ranges(pred_kr, y_true, yp, is24, is_sh)
        m1_raw_shifts.append(round(live_out["ens_raw"], 2))
        entries.append({
            "period": f"{label} → {fmt_ru_date(next_meeting)}",
            "horizon_code": f"M1_{key}",
            "model": "M1",
            "target": next_meeting,
            "has_meeting": True,
            "calendar_no_meeting": False,
            "pred_kr": pred_kr,
            "shift_pp": round(live_out["champ"], 2),
            "raw_shift_pp": round(live_out["ens_raw"], 2),
            "probs": _round_probs_100(live_out["probs"]),
            "probs_source": "m1_softmax",
            "dir3_19_26_%": m19["dir3"],
            "dir3_ex22_19_26_%": m19["dir3_ex22"],
            "dir3_24_26_%": m24["dir3"],
            "move_sign_19_26_%": m19["move_sign"],
            "move_sign_24_26_%": m24["move_sign"],
            "exact_19_26_%": m19["exact"],
            "exact_24_26_%": m24["exact"],
            "mae_ex22_pp": m19["mae_ex22"],
            "mae_24_26_pp": m24["mae"],
            "blunders_19_26": m19["blunders"],
            "blunders_24_26": m24["blunders"],
            "ranges": ranges,
        })

    active_m1_entry = next((e for e in entries if e["horizon_code"] == active_m1_code), entries[-1])

    # ---- M2 & M3 v3 (плавная стыковка 4..9м + Tikhonov-сглаживание кривой) ----
    mfeats, ffill_note = build_monthly_features(wrows, mb_yoy, allow_live_macro_ffill=True)
    if ffill_note:
        live_ffill_note = ffill_note
    kr_by_idx = {i: wrows[i]["kr"] for i in range(len(wrows))}
    ym_by_idx = {i: wrows[i]["ym"] for i in range(len(wrows))}
    feb22_idx = next(i for i, r in enumerate(wrows) if r["ym"] == "2022-02")
    f_now = mfeats[-1]
    if f_now["ym"] > live_date[:7]:
        raise ValueError(f"Future monthly feature {f_now['ym']} > {live_date[:7]}")
    eval_mfeats = [f for f in mfeats if f["ym"] >= "2019-06"]
    live_ym = f_now["ym"]
    if live_ym not in {f["ym"] for f in eval_mfeats}:
        eval_mfeats.append(f_now)

    samples_by_h = {
        h: [
            (f, kr_by_idx[f["idx"] + h] - f["kr"])
            for f in mfeats
            if (f["idx"] + h) in kr_by_idx and kr_by_idx[f["idx"] + h] is not None
        ]
        for h in CURVE_H_LIST
    }

    m2_raw_by_ym = {f["ym"]: {} for f in eval_mfeats}
    m3_raw_by_ym = {f["ym"]: {} for f in eval_mfeats}
    m2_live_probs = {}
    m3_live_probs = {}
    m3_comps = {}

    m2_hs = {1, 2, 3, 4, 5, 6, 9}
    m3_hs = {4, 5, 6, 9, 12}

    for h in CURVE_H_LIST:
        samples = samples_by_h[h]
        for f in eval_mfeats:
            is_live = (f["ym"] == live_ym and f["idx"] == f_now["idx"])
            if h in m2_hs:
                if is_live:
                    tr2 = [
                        (tf, tdy) for tf, tdy in samples
                        if (h > 1 or int(ym_by_idx[tf["idx"] + 1].split("-")[1]) in MEET_MONTHS)
                    ]
                else:
                    tr2 = [
                        (tf, tdy) for tf, tdy in samples
                        if tf["idx"] + h <= f["idx"]
                        and (h > 1 or int(ym_by_idx[tf["idx"] + 1].split("-")[1]) in MEET_MONTHS)
                    ]
                if len(tr2) >= 24:
                    out2 = _m2_fit_and_predict(
                        [tf for tf, _ in tr2], [tdy for _, tdy in tr2], f, h, with_probs=is_live
                    )
                    m2_raw_by_ym[f["ym"]][h] = out2["champ_raw"]
                    if is_live:
                        m2_live_probs[h] = out2["probs"]
            if h in m3_hs:
                tr3 = samples if is_live else [(tf, tdy) for tf, tdy in samples if tf["idx"] + h <= f["idx"]]
                if len(tr3) >= 24:
                    out3 = _m3_fit_and_predict(
                        [tf for tf, _ in tr3], [tdy for _, tdy in tr3], f, h, with_probs=is_live
                    )
                    m3_raw_by_ym[f["ym"]][h] = out3["champ_raw"]
                    if is_live:
                        m3_live_probs[h] = out3["probs"]
                        if h in (9, 12):
                            m3_comps[f"{h}m"] = {"ecm": round(out3["ecm"], 2), "blk4": round(out3["blk4"], 2)}

    blended_by_ym = {}
    for f in eval_mfeats:
        ym = f["ym"]
        blended = {}
        ok_curve = True
        for h in CURVE_H_LIST:
            p2 = m2_raw_by_ym[ym].get(h)
            p3 = m3_raw_by_ym[ym].get(h)
            if p2 is not None and p3 is not None:
                wm3 = OVERLAP_W_M3[h]
                blended[h] = (1.0 - wm3) * p2 + wm3 * p3
            elif h <= 6 and p2 is not None:
                blended[h] = p2
            elif h > 6 and p3 is not None:
                blended[h] = p3
            else:
                ok_curve = False
                break
        if ok_curve:
            blended_by_ym[ym] = blended

    blended_by_ym = _apply_causal_scale_v4(blended_by_ym, mfeats, kr_by_idx, feb22_idx)
    reconciled_by_ym = {ym: smooth_curve_v3(vals, lam=CURVE_LAM) for ym, vals in blended_by_ym.items()}

    def _blend_live_probs(h):
        p2 = m2_live_probs.get(h)
        p3 = m3_live_probs.get(h)
        if p2 is not None and p3 is not None:
            wm3 = OVERLAP_W_M3[h]
            return [(1.0 - wm3) * p2[k] + wm3 * p3[k] for k in range(3)]
        return p2 if p2 is not None else p3

    prev_entry = None
    next_meeting_ym = next_meeting[:7]
    for h in [1, 2, 3, 4, 5, 6]:
        shock_yms = {f["ym"] for f, _ in samples_by_h[h] if f["idx"] < feb22_idx <= f["idx"] + h}
        y_true, is24, is_sh, yp, bt_meta = [], [], [], [], []
        for f, dy in samples_by_h[h]:
            if f["ym"] < "2019-06" or f["ym"] not in reconciled_by_ym:
                continue
            target_mo = int(ym_by_idx[f["idx"] + h].split("-")[1])
            if target_mo not in MEET_MONTHS:
                continue
            y_true.append(dy)
            is24.append(f["ym"] >= "2024-01")
            is_sh.append(f["ym"] in shock_yms)
            yp.append(round_cbr(reconciled_by_ym[f["ym"]][h], dz=0.20 if h == 1 else 0.15))
            if h in (3, 6):
                bt_meta.append({
                    "target": ym_by_idx[f["idx"] + h],
                    "as_of": f["ym"],
                    "kr_before": round(f["kr"], 2),
                })

        m19 = eval_metrics(y_true, yp, shock_mask=is_sh)
        m24 = eval_metrics(y_true, yp, mask=is24)
        errs_ex22 = [a - b for a, b, sh in zip(y_true, yp, is_sh) if not sh]
        live_raw = reconciled_by_ym[live_ym][h]
        live_step = round_cbr(live_raw, dz=0.20 if h == 1 else 0.15)
        unanchored_pred_kr = round(f_now["kr"] + live_step, 2)
        bt_ranges = None
        if h in (3, 6):
            bt_ranges, bt_loo_r = build_confidence_ranges(unanchored_pred_kr, y_true, yp, is24, is_sh, return_loo=True)
            bt_horizons[f"M2_{h}m"] = {
                "horizon_code": f"M2_{h}m",
                "label": f"+{h} мес.",
                "rows": _build_backtest_rows(bt_meta, y_true, yp, is_sh, bt_ranges, bt_loo_r),
            }
        target_ym = shift_ym(f_now["ym"], h)
        has_meeting = _has_meeting_ym(target_ym)
        anchored_to_m1 = False
        calendar_carry_forward = False
        is_calendar_assumption = False
        no_meeting_sample_n = None
        probs_source = "curve_residuals"

        if h == 1 and not has_meeting:
            d_eff = 0.0
            no_meet = True
            is_calendar_assumption = True
            probs_source = "empirical_no_meeting"
            pred_kr = round(f_now["kr"], 2)
            nm_y, nm_sh, nm_24 = [], [], []
            for f, dy in samples_by_h[1]:
                if f["ym"] < "2019-06":
                    continue
                t_mo = int(ym_by_idx[f["idx"] + 1].split("-")[1])
                if t_mo in MEET_MONTHS:
                    continue
                nm_y.append(dy)
                nm_sh.append(f["ym"] in shock_yms)
                nm_24.append(f["ym"] >= "2024-01")
            no_meeting_sample_n = len(nm_y)
            if nm_y:
                cnts = [0, 0, 0]
                for v in nm_y:
                    cnts[to_class(v)] += 1
                probs_eff = _round_probs_100([(c + 0.5) / (len(nm_y) + 1.5) for c in cnts])
                nm_ex_abs = [abs(v) for v, sh in zip(nm_y, nm_sh) if not sh]
                nm_all_abs = [abs(v) for v in nm_y]
                nm_24_abs = [abs(v) for v, ok in zip(nm_y, nm_24) if ok]
                ranges = []
                for tier, lvl, rad in [("Узкий", 50, 0.0), ("Основной", 75, 0.25), ("Широкий", 90, 0.5)]:
                    ranges.append({
                        "tier": tier,
                        "target_level_%": lvl,
                        "radius_pp": rad,
                        "low_kr": round(max(4.0, pred_kr - rad), 2),
                        "high_kr": round(pred_kr + rad, 2),
                        "accuracy_ex22_%": round(100.0 * sum(1 for e in nm_ex_abs if e <= rad + 1e-6) / len(nm_ex_abs), 1) if nm_ex_abs else 0.0,
                        "accuracy_all_%": round(100.0 * sum(1 for e in nm_all_abs if e <= rad + 1e-6) / len(nm_all_abs), 1),
                        "accuracy_24_26_%": round(100.0 * sum(1 for e in nm_24_abs if e <= rad + 1e-6) / len(nm_24_abs), 1) if nm_24_abs else 0.0,
                    })
            else:
                probs_eff = {"cut": 0.0, "hold": 100.0, "hike": 0.0}
                ranges = [
                    {"tier": "Узкий", "target_level_%": 50, "radius_pp": 0.0, "low_kr": pred_kr, "high_kr": pred_kr, "accuracy_ex22_%": 0.0, "accuracy_all_%": 0.0, "accuracy_24_26_%": 0.0},
                    {"tier": "Основной", "target_level_%": 75, "radius_pp": 0.25, "low_kr": round(max(4.0, pred_kr - 0.25), 2), "high_kr": round(pred_kr + 0.25, 2), "accuracy_ex22_%": 0.0, "accuracy_all_%": 0.0, "accuracy_24_26_%": 0.0},
                    {"tier": "Широкий", "target_level_%": 90, "radius_pp": 0.5, "low_kr": round(max(4.0, pred_kr - 0.5), 2), "high_kr": round(pred_kr + 0.5, 2), "accuracy_ex22_%": 0.0, "accuracy_all_%": 0.0, "accuracy_24_26_%": 0.0},
                ]
        elif has_meeting and target_ym == next_meeting_ym:
            d_eff = active_m1_entry["shift_pp"]
            pred_kr = active_m1_entry["pred_kr"]
            probs_eff = dict(active_m1_entry["probs"])
            ranges = [dict(rg) for rg in active_m1_entry["ranges"]]
            no_meet = False
            anchored_to_m1 = True
            probs_source = f"anchored_{active_m1_code}"
        elif not has_meeting and prev_entry is not None:
            d_eff = prev_entry["shift_pp"]
            pred_kr = prev_entry["pred_kr"]
            probs_eff = dict(prev_entry["probs"])
            ranges = [dict(rg) for rg in prev_entry["ranges"]]
            no_meet = True
            calendar_carry_forward = True
            probs_source = "carry_forward_no_meeting"
        else:
            d_eff = live_step
            pred_kr = round(f_now["kr"] + d_eff, 2)
            probs_eff = _round_probs_100(_probs_from_residuals(live_raw, errs_ex22, band=0.125, sigma=0.25))
            ranges = bt_ranges if bt_ranges is not None else build_confidence_ranges(pred_kr, y_true, yp, is24, is_sh)
            no_meet = False

        meet_tag = " (заседание)" if has_meeting else " (нет заседания)"
        entry = {
            "period": f"+{h} мес. ({target_ym}){meet_tag}",
            "horizon_code": f"M2_{h}m",
            "model": "M2",
            "target": target_ym,
            "has_meeting": has_meeting,
            "calendar_no_meeting": no_meet,
            "is_calendar_assumption": is_calendar_assumption,
            "calendar_carry_forward": calendar_carry_forward,
            "anchored_to_m1": anchored_to_m1,
            "unanchored_m2_pred_kr": unanchored_pred_kr,
            "no_meeting_sample_n": no_meeting_sample_n,
            "pred_kr": pred_kr,
            "shift_pp": round(d_eff, 2),
            "raw_shift_pp": round(live_raw, 2),
            "probs": probs_eff,
            "probs_source": probs_source,
            "dir3_19_26_%": m19["dir3"],
            "dir3_ex22_19_26_%": m19["dir3_ex22"],
            "dir3_24_26_%": m24["dir3"],
            "move_sign_19_26_%": m19["move_sign"],
            "move_sign_24_26_%": m24["move_sign"],
            "exact_19_26_%": m19["exact"],
            "exact_24_26_%": m24["exact"],
            "mae_ex22_pp": m19["mae_ex22"],
            "mae_24_26_pp": m24["mae"],
            "blunders_19_26": m19["blunders"],
            "blunders_24_26": m24["blunders"],
            "ranges": ranges,
        }
        entries.append(entry)
        prev_entry = entry

    for h in [9, 12]:
        shock_yms = {f["ym"] for f, _ in samples_by_h[h] if f["idx"] < feb22_idx <= f["idx"] + h}
        y_true, is24, is_sh, yp, bt_meta = [], [], [], [], []
        for f, dy in samples_by_h[h]:
            if f["ym"] < "2019-06" or f["ym"] not in reconciled_by_ym:
                continue
            target_mo = int(ym_by_idx[f["idx"] + h].split("-")[1])
            if target_mo not in MEET_MONTHS:
                continue
            y_true.append(dy)
            is24.append(f["ym"] >= "2024-01")
            is_sh.append(f["ym"] in shock_yms)
            yp.append(round_cbr(reconciled_by_ym[f["ym"]][h], dz=0.15))
            if h == 12:
                bt_meta.append({
                    "target": ym_by_idx[f["idx"] + h],
                    "as_of": f["ym"],
                    "kr_before": round(f["kr"], 2),
                })

        m19 = eval_metrics(y_true, yp, shock_mask=is_sh)
        m24 = eval_metrics(y_true, yp, mask=is24)
        errs_ex22 = [a - b for a, b, sh in zip(y_true, yp, is_sh) if not sh]
        live_raw = reconciled_by_ym[live_ym][h]
        live_step = round_cbr(live_raw, dz=0.15)
        target_ym = shift_ym(f_now["ym"], h)
        has_m = _has_meeting_ym(target_ym)
        meet_tag = " (заседание)" if has_m else " (нет заседания)"
        pred_kr = round(f_now["kr"] + live_step, 2)
        if h == 12:
            ranges, bt_loo_r = build_confidence_ranges(pred_kr, y_true, yp, is24, is_sh, return_loo=True)
            bt_horizons["M3_12m"] = {
                "horizon_code": "M3_12m",
                "label": "+12 мес.",
                "rows": _build_backtest_rows(bt_meta, y_true, yp, is_sh, ranges, bt_loo_r),
            }
        else:
            ranges = build_confidence_ranges(pred_kr, y_true, yp, is24, is_sh)
        entries.append({
            "period": f"+{h} мес. ({target_ym}){meet_tag}",
            "horizon_code": f"M3_{h}m",
            "model": "M3",
            "target": target_ym,
            "has_meeting": has_m,
            "calendar_no_meeting": not has_m,
            "pred_kr": pred_kr,
            "shift_pp": round(live_step, 2),
            "raw_shift_pp": round(live_raw, 2),
            "d_ecm": m3_comps[f"{h}m"]["ecm"],
            "d_blk4": m3_comps[f"{h}m"]["blk4"],
            "probs": _round_probs_100(_probs_from_residuals(live_raw, errs_ex22, band=0.125, sigma=0.25)),
            "probs_source": "curve_residuals",
            "dir3_19_26_%": m19["dir3"],
            "dir3_ex22_19_26_%": m19["dir3_ex22"],
            "dir3_24_26_%": m24["dir3"],
            "move_sign_19_26_%": m19["move_sign"],
            "move_sign_24_26_%": m24["move_sign"],
            "exact_19_26_%": m19["exact"],
            "exact_24_26_%": m24["exact"],
            "mae_ex22_pp": m19["mae_ex22"],
            "mae_24_26_pp": m24["mae"],
            "blunders_19_26": m19["blunders"],
            "blunders_24_26": m24["blunders"],
            "ranges": ranges,
        })

    zc_now = daily["zcyc"].at_or_before(live_date)
    ruo_now = daily["ruonia"].at_or_before(add_days(live_date, -1))
    depo_now = daily["depo"].at_or_before(live_date)
    rgbi_now = daily["rgbi"].at_or_before(live_date)
    usd_now = daily["usd"].at_or_before(live_date)
    cpi_last_ym = max(daily["cpi_by_ym"])
    ie_last_ym = max(daily["ie_by_ym"])

    history_kr = [{"ym": r["ym"], "kr": round(r["kr"], 2)} for r in wrows[-24:] if r["kr"] is not None]
    report = {
        "version": "v4",
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "data_as_of": live_date,
        "current_kr": round(live_feat["kr"], 2),
        "next_meeting": next_meeting,
        "days_to_meeting": days_to_meeting,
        "active_m1_code": active_m1_code,
        "m1_out_of_domain": m1_out_of_domain,
        "coverage_method": "loo_ex22_causal_24_26",
        "mode": mode,
        "sample_coverage": {
            "model1": f"{completed_meetings[0]}..{completed_meetings[-1]} ({len(completed_meetings)} заседаний)",
            "model2": f"{mfeats[0]['ym']}..{mfeats[-1]['ym']} ({len(mfeats)} мес.)",
            "model3": f"{mfeats[0]['ym']}..{mfeats[-1]['ym']} ({len(mfeats)} мес.)",
        },
        "routing": {
            "M1": "Модели 3d/7d/14d/21d/30d до заседания (автовыбор ближайшей)",
            "M2": "1–6 мес. (плавная стыковка с M3 на 4–9 мес.)",
            "M3": "9 и 12 мес. (опережающие сигналы + калибровка амплитуды v4)",
        },
        "drivers": {
            "z025": round(zc_now["z025"], 2),
            "z1": round(zc_now["z1"], 2),
            "z5": round(zc_now["z5"], 2),
            "z10": round(zc_now["z10"], 2),
            "slope_5_1": round(zc_now["z5"] - zc_now["z1"], 2),
            "ruonia": round(ruo_now, 2),
            "depo_top10": round(depo_now, 2),
            "rgbi": round(rgbi_now, 2),
            "usd": round(usd_now, 2),
            "cpi_yoy": round(daily["cpi_by_ym"][cpi_last_ym], 2),
            "cpi_ym": cpi_last_ym,
            "infl_exp": round(daily["ie_by_ym"][ie_last_ym], 2),
            "infl_exp_ym": ie_last_ym,
            "m1_raw_range": [min(m1_raw_shifts), max(m1_raw_shifts)],
            "m3_9m_components": m3_comps["9m"],
            "m3_12m_components": m3_comps["12m"],
            "live_macro_note": live_ffill_note or "",
        },
        "history_kr": history_kr,
        "entries": entries,
        "sources": sources,
    }
    check_finite(report, "forecast_report")
    if return_backtest:
        bt_obj = {
            "version": "bt-v1",
            "kind": "walk_forward_backtest",
            "generated_at_utc": report["generated_at_utc"],
            "data_as_of": live_date,
            "horizons": bt_horizons,
        }
        check_finite(bt_obj, "backtest_history")
        return report, bt_obj
    return report


def main():
    configure_utf8_stdout()
    parser = argparse.ArgumentParser(description="Автономный расчёт прогноза КС ЦБ РФ v4.")
    parser.add_argument("--offline", action="store_true", help="Не выполнять HTTP-запросы, использовать локальный кэш.")
    parser.add_argument("--as-of", type=str, default=None, help="Ограничить данные датой YYYY-MM-DD.")
    parser.add_argument("--quiet", action="store_true", help="Краткий вывод.")
    parser.add_argument("--update-journal", action="store_true", help="Принудительно обновить журнал forecast_history.json.")
    args = parser.parse_args()

    if not os.path.exists(BASE_GZ):
        raise FileNotFoundError(f"Base archive missing: {BASE_GZ}")
    base = _load_gz_json(BASE_GZ)
    live_cache = _load_gz_json(LIVE_GZ) if os.path.exists(LIVE_GZ) else _empty_live_cache()

    target_date = args.as_of or datetime.date.today().isoformat()
    if not args.offline:
        live_cache, sources = fetch_live_updates(base, live_cache, target_date, offline=False)
        _save_gz_json(LIVE_GZ, live_cache)
        mode = "live"
    else:
        _, sources = fetch_live_updates(base, live_cache, target_date, offline=True)
        mode = "offline"

    daily, wrows, mb_yoy, all_meetings, live_date = build_merged_bundles(
        base, live_cache, as_of_limit=args.as_of, offline=args.offline
    )
    report, backtest_obj = compute_report(
        daily, wrows, mb_yoy, all_meetings, live_date, mode, sources, return_backtest=True
    )

    os.makedirs(DATA_DIR, exist_ok=True)
    with open(OUT_REPORT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    with open(OUT_BACKTEST, "w", encoding="utf-8") as f:
        json.dump(backtest_obj, f, ensure_ascii=False, indent=2)

    journal_updated = False
    if (mode == "live" and args.as_of is None) or args.update_journal:
        existing_hist = None
        if os.path.exists(OUT_HISTORY):
            try:
                with open(OUT_HISTORY, "r", encoding="utf-8") as f:
                    existing_hist = json.load(f)
            except Exception:
                existing_hist = None
        hist_obj = update_forecast_history(existing_hist, report, daily, live_date)
        with open(OUT_HISTORY, "w", encoding="utf-8") as f:
            json.dump(hist_obj, f, ensure_ascii=False, indent=2)
        journal_updated = True

    if not args.quiet:
        ok_n = sum(1 for s in sources if s["status"] == "ok")
        print(
            f"[update_forecast] mode={mode} | as_of={report['data_as_of']} | "
            f"kr={report['current_kr']:.2f}% | next={report['next_meeting']} | "
            f"sources_ok={ok_n}/{len(sources)} | journal={'updated' if journal_updated else 'skipped'}"
        )
        for e in report["entries"]:
            rgs = " | ".join(f"{r['tier'][0]}:{r['low_kr']:.2f}-{r['high_kr']:.2f}" for r in e["ranges"])
            print(f"  {e['horizon_code']:7s}: {e['pred_kr']:5.2f}% ({e['shift_pp']:+5.2f}) | {rgs}")
        print(f"Saved: {OUT_REPORT}")
        print(f"Saved: {OUT_BACKTEST}")
        if journal_updated:
            print(f"Saved: {OUT_HISTORY}")


if __name__ == "__main__":
    main()
