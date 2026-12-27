# -*- coding: utf-8 -*-
"""
Одноразовый экспортёр базового исторического архива (2013-09 .. 2026-12)
для полностью автономного репозитория cbr_pages/.

Читает проверенные данные из родительского проекта и сохраняет их в
cbr_pages/data/history_base_2013_2026.json.gz (сжатый JSON, < 500 КБ),
после чего update_forecast.py больше не зависит от локальных архивов.
"""

import csv
import datetime
import gzip
import io
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
import zipfile

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PAGES_DIR = os.path.dirname(SCRIPT_DIR)
ROOT_DIR = os.path.dirname(PAGES_DIR)
OUT_GZ = os.path.join(PAGES_DIR, "data", "history_base_2013_2026.json.gz")

sys.path.insert(0, ROOT_DIR)
import cbr_common as cc  # noqa: E402

NS_XLSX = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}

MONTHLY_COLS = [
    "ym", "kr", "cpi_yoy", "infl_obs", "infl_exp", "ie_very_high",
    "m2_yoy", "m0_yoy", "m2x_yoy", "credit_econ_yoy", "credit_corp_yoy",
    "credit_ret_yoy", "dep_hh_yoy", "z025", "z05", "z1", "z2", "z3", "z5",
    "z10", "ruonia_10d", "top10_depo", "bliq_def", "imoex", "rts", "rvi",
    "usd", "usd_vol", "brent",
]

MEETINGS_2027_FALLBACK = [
    "2027-02-12", "2027-03-19", "2027-04-30", "2027-06-11",
    "2027-07-30", "2027-09-10", "2027-10-22", "2027-12-17",
]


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


def _read_ie_raw(xlsx_path):
    with open(xlsx_path, "rb") as f:
        zf = zipfile.ZipFile(io.BytesIO(f.read()))
    wb = ET.fromstring(zf.read("xl/workbook.xml"))
    rmap = {
        r.attrib["Id"]: r.attrib["Target"]
        for r in ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    }
    ie_obs, ie_exp, ie_vh = {}, {}, {}
    for sh in wb.findall(".//s:sheet", NS_XLSX):
        if "все годы" in sh.attrib["name"].lower():
            rid = sh.attrib["{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"]
            tgt = rmap[rid].lstrip("/")
            if not tgt.startswith("xl/"):
                tgt = "xl/" + tgt
            grid = {}
            for r in ET.fromstring(zf.read(tgt)).findall(".//s:sheetData/s:row", NS_XLSX):
                ri = int(r.attrib["r"])
                if ri in (2, 11, 102, 103):
                    row = {}
                    for c in r.findall("s:c", NS_XLSX):
                        v = c.find("s:v", NS_XLSX)
                        if v is not None:
                            row[_col_idx(c.attrib["r"])] = v.text
                    grid[ri] = row
            for ci, v in grid[2].items():
                dt = _excel_date(v)
                if not dt:
                    continue
                ym = dt[:7]
                for ri, dst in ((102, ie_obs), (103, ie_exp), (11, ie_vh)):
                    if ci in grid.get(ri, {}):
                        try:
                            dst[ym] = float(grid[ri][ci])
                        except (ValueError, TypeError):
                            pass
            break
    return ie_obs, ie_exp, ie_vh


def _read_mb_raw(mb_html_path):
    mb_raw = {}
    with open(mb_html_path, encoding="utf-8", errors="ignore") as f:
        txt = f.read()
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", txt, re.S):
        cells = [
            re.sub(r"<[^>]+>", "", c).strip()
            for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        ]
        if len(cells) >= 2 and re.match(r"^\d{2}\.\d{2}\.\d{4}$", cells[0]):
            _, m, y = cells[0].split(".")
            try:
                mb_raw[cc.shift_ym(f"{y}-{m}", -1)] = cc._parse_float(cells[1])
            except ValueError:
                continue
    return mb_raw


def main():
    cc.configure_utf8_stdout()
    daily = cc.load_expanded_daily_bundle()
    ie_obs, ie_exp, ie_vh = _read_ie_raw(os.path.join(cc.CBR_DATA_DIR, "infl_exp.xlsx"))
    mb_raw = _read_mb_raw(os.path.join(cc.EXPANDED_DATA_DIR, "mb_2012_2026.html"))

    zcyc_compact = [
        [
            d,
            [
                z["z025"], z["z05"], z["z075"], z["z1"], z["z2"],
                z["z3"], z["z5"], z["z7"], z["z10"],
            ],
        ]
        for d, z in zip(daily["zcyc"].dates, daily["zcyc"].vals)
    ]

    monthly_base = []
    csv_path = os.path.join(cc.EXPANDED_DATA_DIR, "cbr_expanded_monthly.csv")
    with open(csv_path, "r", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            row = {"ym": r["ym"]}
            for col in MONTHLY_COLS[1:]:
                val = r.get(col)
                row[col] = float(val) if val not in ("", "None", None) else None
            monthly_base.append(row)

    payload = {
        "version": "v2-base-2013-2026",
        "meetings_base": list(cc.ALL_MEETINGS),
        "meetings_2027_fallback": MEETINGS_2027_FALLBACK,
        "daily": {
            "kr": [[d, v] for d, v in zip(daily["kr"].dates, daily["kr"].vals)],
            "zcyc": zcyc_compact,
            "ruonia": [[d, v] for d, v in zip(daily["ruonia"].dates, daily["ruonia"].vals)],
            "depo": [[d, v] for d, v in zip(daily["depo"].dates, daily["depo"].vals)],
            "usd": [[d, v] for d, v in zip(daily["usd"].dates, daily["usd"].vals)],
            "imoex": [[d, v] for d, v in zip(daily["imoex"].dates, daily["imoex"].vals)],
            "rgbi": [[d, v] for d, v in zip(daily["rgbi"].dates, daily["rgbi"].vals)],
            "cpi_by_ym": dict(sorted(daily["cpi_by_ym"].items())),
            "ie_raw_exp": dict(sorted(ie_exp.items())),
            "ie_raw_obs": dict(sorted(ie_obs.items())),
            "ie_raw_vh": dict(sorted(ie_vh.items())),
        },
        "monthly_base": monthly_base,
        "mb_raw": dict(sorted(mb_raw.items())),
    }

    cc.check_finite(payload, "history_base")
    os.makedirs(os.path.dirname(OUT_GZ), exist_ok=True)
    with gzip.open(OUT_GZ, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))

    sz_kb = os.path.getsize(OUT_GZ) / 1024.0
    print(f"Saved: {OUT_GZ} ({sz_kb:.1f} KB)")
    print(f"  meetings_base: {len(payload['meetings_base'])} ({payload['meetings_base'][0]}..{payload['meetings_base'][-1]})")
    print(f"  daily kr: {len(payload['daily']['kr'])} last={payload['daily']['kr'][-1]}")
    print(f"  daily zcyc: {len(payload['daily']['zcyc'])} last={payload['daily']['zcyc'][-1][0]}")
    print(f"  daily rgbi: {len(payload['daily']['rgbi'])} last={payload['daily']['rgbi'][-1][0]}")
    print(f"  cpi_by_ym: {len(payload['daily']['cpi_by_ym'])} last={max(payload['daily']['cpi_by_ym'])}")
    print(f"  ie_raw_exp: {len(payload['daily']['ie_raw_exp'])} last={max(payload['daily']['ie_raw_exp'])}")
    print(f"  monthly_base: {len(monthly_base)} ({monthly_base[0]['ym']}..{monthly_base[-1]['ym']})")
    print(f"  mb_raw: {len(mb_raw)} last={max(mb_raw)}")


if __name__ == "__main__":
    main()
