# -*- coding: utf-8 -*-
"""
Автономный ИИ-слой (аналитик + индекс риторики ЦБ РФ) поверх эконометрической модели v4.

Принципы работы:
- НЕ изменяет числовой прогноз v4 (data/forecast_report.json остаётся 100% детерминированным).
- Загружает официальные пресс-релизы и резюме обсуждения ключевой ставки с cbr.ru.
- Формирует структурированный разбор в data/ai_commentary.json через Google Gemini API
  (GEMINI_API_KEY, нативный generateContent с автоподбором актуальной Flash-модели) либо
  через опциональный fallback-ключ (GROQ_API_KEY / LLM_API_KEY).
- Работает 100% на стандартной библиотеке Python.

Запуск:
  python scripts/ai_analyst.py                  # автообновление (с умным пропуском)
  python scripts/ai_analyst.py --force          # принудительный пересчёт
  python scripts/ai_analyst.py --cbr-only       # проверка парсинга cbr.ru и размера промпта
  python scripts/ai_analyst.py --seed-pending   # создать pending_ai с реальными ссылками ЦБ
"""

import argparse
import datetime
import html as html_mod
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PAGES_DIR = os.path.dirname(SCRIPT_DIR)
DATA_DIR = os.path.join(PAGES_DIR, "data")
REPORT_PATH = os.path.join(DATA_DIR, "forecast_report.json")
OUT_PATH = os.path.join(DATA_DIR, "ai_commentary.json")
RU_CA_PEM = os.path.join(PAGES_DIR, "certs", "russian_trusted_ca.pem")

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
}

MAX_PROMPT_CHARS = 11500
MAX_LATEST_PR_CHARS = 5200
MAX_PREV_PR_CHARS = 900
MAX_SUMMARY_CHARS = 2500

DEFAULT_DISCLAIMER = (
    "Числовые прогнозы рассчитываются исключительно эконометрической моделью v4 "
    "без участия ИИ и не изменяются этим модулем. ИИ-блок предназначен только для анализа "
    "риторики Банка России и интерпретации текущих рыночных и макроэкономических факторов."
)

BOILERPLATE_MARKERS = (
    "при использовании материала",
    "cookie",
    "заявление председателя банка россии",
    "©",
    "все права защищены",
)

STANCE_LABELS = {
    "hawkish": "Ястребиная",
    "neutral": "Нейтральная",
    "dovish": "Голубиная",
}


def configure_utf8_stdout():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _build_ssl_context():
    ctx = ssl.create_default_context()
    if os.path.exists(RU_CA_PEM):
        ctx.load_verify_locations(cafile=RU_CA_PEM)
    return ctx


_SSL_CTX = _build_ssl_context()


def _fetch_text(url, timeout=25, retries=3):
    req = urllib.request.Request(url, headers=HTTP_HEADERS)
    last_exc = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
                raw = resp.read()
            break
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
    else:
        raise last_exc
    for enc in ("utf-8", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _ddmmyyyy_to_iso(ddmmyyyy):
    if len(ddmmyyyy) != 8 or not ddmmyyyy.isdigit():
        return None
    return f"{ddmmyyyy[4:]}-{ddmmyyyy[2:4]}-{ddmmyyyy[:2]}"


def _strip_scripts_styles(raw_html):
    text = re.sub(r"<!--.*?-->", " ", raw_html, flags=re.S)
    text = re.sub(r"<script\b[^>]*>.*?</script>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<style\b[^>]*>.*?</style>", " ", text, flags=re.S | re.I)
    return text


def _clean_text(fragment):
    txt = re.sub(r"<[^>]+>", " ", fragment)
    txt = html_mod.unescape(txt)
    txt = txt.replace("\xa0", " ").replace("\u200b", "")
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt


def _is_boilerplate(paragraph):
    low = paragraph.lower()
    return any(marker in low for marker in BOILERPLATE_MARKERS)


def _join_capped(paragraphs, max_chars):
    out = []
    total = 0
    for p in paragraphs:
        if not p:
            continue
        extra = len(p) + (1 if out else 0)
        if out and total + extra > max_chars:
            break
        if not out and len(p) > max_chars:
            return p[: max_chars - 1].rstrip() + "…"
        out.append(p)
        total += extra
    return "\n".join(out)


def _truncate_clean(text, max_chars):
    if len(text) <= max_chars:
        return text
    if max_chars <= 20:
        return text[:max_chars]
    cut = text[: max_chars - 1]
    nl = cut.rfind("\n")
    if nl > int(max_chars * 0.6):
        return cut[:nl].rstrip() + "…"
    sp = cut.rfind(" ")
    if sp > int(max_chars * 0.7):
        return cut[:sp].rstrip() + "…"
    return cut.rstrip() + "…"


def _extract_h1(clean_html):
    m = re.search(r"<h1\b[^>]*>(.*?)</h1>", clean_html, flags=re.S | re.I)
    return _clean_text(m.group(1)) if m else ""


def _parse_press_release(url, date_iso, max_chars=MAX_LATEST_PR_CHARS, max_paragraphs=None):
    raw = _fetch_text(url)
    clean_html = _strip_scripts_styles(raw)
    title = _extract_h1(clean_html)
    paras = []
    for p_raw in re.findall(r"<p\b[^>]*>(.*?)</p>", clean_html, flags=re.S | re.I):
        p = _clean_text(p_raw)
        if len(p) <= 35 or _is_boilerplate(p):
            continue
        paras.append(p)
        if max_paragraphs and len(paras) >= max_paragraphs:
            break
    text = _join_capped(paras, max_chars)
    return {
        "date": date_iso,
        "url": url,
        "title": title,
        "text": text,
    }


def _parse_summary_page(url, date_iso, max_chars=MAX_SUMMARY_CHARS):
    raw = _fetch_text(url)
    clean_html = _strip_scripts_styles(raw)
    title = _extract_h1(clean_html)

    headings = list(re.finditer(r"<h([234])\b[^>]*>(.*?)</h\1>", clean_html, flags=re.S | re.I))
    start_pos = None
    end_pos = len(clean_html)
    for m in headings:
        h_text = _clean_text(m.group(2)).lower()
        if start_pos is None:
            if (
                "выводы для денежно-кредитной политики" in h_text
                or "решение по ключевой ставке" in h_text
            ):
                start_pos = m.end()
        elif "дополнительные материалы" in h_text:
            end_pos = m.start()
            break

    items = []
    if start_pos is not None:
        section = clean_html[start_pos:end_pos]
        for frag in re.findall(r"<(?:p|li)\b[^>]*>(.*?)</(?:p|li)>", section, flags=re.S | re.I):
            txt = _clean_text(frag)
            if len(txt) <= 25 or _is_boilerplate(txt):
                continue
            items.append(txt)

    if not items:
        fallback_ps = []
        for p_raw in re.findall(r"<p\b[^>]*>(.*?)</p>", clean_html, flags=re.S | re.I):
            p = _clean_text(p_raw)
            if len(p) <= 35 or _is_boilerplate(p):
                continue
            fallback_ps.append(p)
        items = fallback_ps[-8:]

    text = _join_capped(items, max_chars)
    return {
        "date": date_iso,
        "url": url,
        "title": title,
        "text": text,
    }


def fetch_cbr_rhetoric():
    """Загружает последний/предыдущий пресс-релиз ЦБ и резюме обсуждения КС."""
    pr_by_date = {}
    sum_by_date = {}
    warnings = []

    for index_url in ("https://www.cbr.ru/dkp/cal_mp/", "https://www.cbr.ru/dkp/mp_dec/"):
        try:
            idx_html = _fetch_text(index_url)
        except Exception as exc:
            warnings.append(f"{index_url}: {exc}")
            continue

        for fname, ddmmyyyy in re.findall(
            r"/press/pr/\?file=((\d{8})_\d+key\.htm)", idx_html, flags=re.I
        ):
            iso = _ddmmyyyy_to_iso(ddmmyyyy)
            if iso and iso not in pr_by_date:
                pr_by_date[iso] = f"https://www.cbr.ru/press/pr/?file={fname}"

        for ddmmyyyy in re.findall(
            r"/dkp/mp_dec/decision_key_rate/summary_key_rate_(\d{8})/", idx_html, flags=re.I
        ):
            iso = _ddmmyyyy_to_iso(ddmmyyyy)
            if iso and iso not in sum_by_date:
                sum_by_date[iso] = (
                    f"https://www.cbr.ru/dkp/mp_dec/decision_key_rate/summary_key_rate_{ddmmyyyy}/"
                )

        if pr_by_date and sum_by_date:
            break

    pr_dates = sorted(pr_by_date.keys(), reverse=True)
    sum_dates = sorted(sum_by_date.keys(), reverse=True)

    latest_pr = None
    prev_pr = None
    latest_summary = None

    if pr_dates:
        dt = pr_dates[0]
        try:
            latest_pr = _parse_press_release(pr_by_date[dt], dt, max_chars=MAX_LATEST_PR_CHARS)
        except Exception as exc:
            warnings.append(f"latest_pr ({dt}): {exc}")

    if len(pr_dates) > 1:
        dt = pr_dates[1]
        try:
            prev_pr = _parse_press_release(
                pr_by_date[dt], dt, max_chars=MAX_PREV_PR_CHARS, max_paragraphs=2
            )
        except Exception as exc:
            warnings.append(f"prev_pr ({dt}): {exc}")

    if sum_dates:
        dt = sum_dates[0]
        try:
            latest_summary = _parse_summary_page(
                sum_by_date[dt], dt, max_chars=MAX_SUMMARY_CHARS
            )
        except Exception as exc:
            warnings.append(f"latest_summary ({dt}): {exc}")

    for_current_pr = bool(
        latest_pr
        and latest_summary
        and latest_pr.get("date")
        and latest_summary.get("date")
        and latest_summary["date"] >= latest_pr["date"]
    )
    if latest_summary is not None:
        latest_summary["for_current_pr"] = for_current_pr

    return {
        "latest_pr": latest_pr,
        "prev_pr": prev_pr,
        "latest_summary": latest_summary,
        "for_current_pr": for_current_pr,
        "warnings": warnings,
    }


def _find_entry(report, code):
    for e in report.get("entries", []):
        if e.get("horizon_code") == code:
            return e
    return None


def _round_num(val, digits=2):
    if val is None:
        return None
    try:
        return round(float(val), digits)
    except (TypeError, ValueError):
        return None


def _get_active_m1(report):
    code = report.get("active_m1_code") if isinstance(report, dict) else None
    if code:
        e = _find_entry(report, code)
        if e:
            return e
    return (
        _find_entry(report, "M1_30d")
        or _find_entry(report, "M1_3d")
        or _find_entry(report, "M1_7d")
    )


def _fmt_ru_date_short(iso):
    if not iso or not isinstance(iso, str):
        return "—"
    parts = iso.split("-")
    return f"{parts[2]}.{parts[1]}.{parts[0]}" if len(parts) == 3 else iso


def build_model_snapshot(report):
    m1 = _get_active_m1(report)
    m2_3 = _find_entry(report, "M2_3m")
    m2_6 = _find_entry(report, "M2_6m")
    m3_9 = _find_entry(report, "M3_9m")
    m3_12 = _find_entry(report, "M3_12m")
    d = report.get("drivers") or {}

    return {
        "current_kr": _round_num(report.get("current_kr"), 2),
        "data_as_of": report.get("data_as_of"),
        "next_meeting": report.get("next_meeting"),
        "active_m1_code": m1.get("horizon_code") if m1 else None,
        "days_to_meeting": report.get("days_to_meeting"),
        "m1_pred_kr": _round_num(m1.get("pred_kr"), 2) if m1 else None,
        "m1_raw_shift_pp": _round_num(m1.get("raw_shift_pp"), 2) if m1 else None,
        "m1_probs": dict(m1.get("probs") or {}) if m1 else {},
        "m2_3m_pred_kr": _round_num(m2_3.get("pred_kr"), 2) if m2_3 else None,
        "m2_6m_pred_kr": _round_num(m2_6.get("pred_kr"), 2) if m2_6 else None,
        "m3_9m_pred_kr": _round_num(m3_9.get("pred_kr"), 2) if m3_9 else None,
        "m3_12m_pred_kr": _round_num(m3_12.get("pred_kr"), 2) if m3_12 else None,
        "drivers": {
            "z025": _round_num(d.get("z025"), 2),
            "z1": _round_num(d.get("z1"), 2),
            "z5": _round_num(d.get("z5"), 2),
            "z10": _round_num(d.get("z10"), 2),
            "slope_5_1": _round_num(d.get("slope_5_1"), 2),
            "ruonia": _round_num(d.get("ruonia"), 2),
            "depo_top10": _round_num(d.get("depo_top10"), 2),
            "rgbi": _round_num(d.get("rgbi"), 2),
            "usd": _round_num(d.get("usd"), 2),
            "cpi_yoy": _round_num(d.get("cpi_yoy"), 2),
            "cpi_ym": d.get("cpi_ym"),
            "infl_exp": _round_num(d.get("infl_exp"), 2),
            "infl_exp_ym": d.get("infl_exp_ym"),
        },
    }


def _fmt_diff(diff, unit):
    sign = "+" if diff > 0 else ""
    if unit == "п.п.":
        return f"{sign}{diff:.2f} п.п."
    return f"{sign}{diff:.2f}"


def compute_deltas(prev_snap, curr_snap):
    """Сравнивает два снимка модели и возвращает список значимых изменений."""
    if not isinstance(prev_snap, dict) or not isinstance(curr_snap, dict):
        return []

    deltas = []

    def check(label, old_val, new_val, thr, unit):
        if old_val is None or new_val is None:
            return
        try:
            old_f = float(old_val)
            new_f = float(new_val)
        except (TypeError, ValueError):
            return
        diff = new_f - old_f
        if abs(diff) >= thr - 1e-9:
            deltas.append({
                "label": label,
                "prev": round(old_f, 2),
                "curr": round(new_f, 2),
                "diff": _fmt_diff(diff, unit),
            })

    check("Текущая КС", prev_snap.get("current_kr"), curr_snap.get("current_kr"), 0.02, "п.п.")
    check("Прогноз M1 (ближ.)", prev_snap.get("m1_pred_kr"), curr_snap.get("m1_pred_kr"), 0.02, "п.п.")
    check("Сырой сдвиг M1", prev_snap.get("m1_raw_shift_pp"), curr_snap.get("m1_raw_shift_pp"), 0.02, "п.п.")
    check("Прогноз M2 (+3 мес.)", prev_snap.get("m2_3m_pred_kr"), curr_snap.get("m2_3m_pred_kr"), 0.02, "п.п.")
    check("Прогноз M2 (+6 мес.)", prev_snap.get("m2_6m_pred_kr"), curr_snap.get("m2_6m_pred_kr"), 0.02, "п.п.")
    check("Прогноз M3 (+9 мес.)", prev_snap.get("m3_9m_pred_kr"), curr_snap.get("m3_9m_pred_kr"), 0.02, "п.п.")
    check("Прогноз M3 (+12 мес.)", prev_snap.get("m3_12m_pred_kr"), curr_snap.get("m3_12m_pred_kr"), 0.02, "п.п.")

    op = prev_snap.get("m1_probs") or {}
    np = curr_snap.get("m1_probs") or {}
    check("Вер. снижения M1", op.get("cut"), np.get("cut"), 1.0, "п.п.")
    check("Вер. паузы M1", op.get("hold"), np.get("hold"), 1.0, "п.п.")
    check("Вер. повышения M1", op.get("hike"), np.get("hike"), 1.0, "п.п.")

    od = prev_snap.get("drivers") or {}
    nd = curr_snap.get("drivers") or {}
    check("ОФЗ 3 мес. (z0.25)", od.get("z025"), nd.get("z025"), 0.02, "п.п.")
    check("ОФЗ 1 год (z1)", od.get("z1"), nd.get("z1"), 0.02, "п.п.")
    check("ОФЗ 5 лет (z5)", od.get("z5"), nd.get("z5"), 0.02, "п.п.")
    check("ОФЗ 10 лет (z10)", od.get("z10"), nd.get("z10"), 0.02, "п.п.")
    check("Наклон 5Y–1Y", od.get("slope_5_1"), nd.get("slope_5_1"), 0.02, "п.п.")
    check("RUONIA", od.get("ruonia"), nd.get("ruonia"), 0.02, "п.п.")
    check("Топ-10 вклады", od.get("depo_top10"), nd.get("depo_top10"), 0.02, "п.п.")
    check("RGBI", od.get("rgbi"), nd.get("rgbi"), 0.10, "пт.")
    check("USD/RUB", od.get("usd"), nd.get("usd"), 0.10, "руб.")
    check("ИПЦ г/г", od.get("cpi_yoy"), nd.get("cpi_yoy"), 0.02, "п.п.")
    check("Инфл. ожидания", od.get("infl_exp"), nd.get("infl_exp"), 0.02, "п.п.")

    return deltas


def _compact_entries_text(report):
    lines = []
    m1 = _get_active_m1(report)
    m1_code = m1.get("horizon_code") if m1 else "M1_30d"
    wanted = _dedupe([m1_code, "M2_1m", "M2_2m", "M2_3m", "M2_6m", "M3_9m", "M3_12m"])
    for code in wanted:
        e = _find_entry(report, code)
        if not e:
            continue
        main_rg = e["ranges"][1] if len(e.get("ranges", [])) > 1 else None
        rg_txt = f"{main_rg['low_kr']:.2f}-{main_rg['high_kr']:.2f}%" if main_rg else "-"
        p = e.get("probs") or {}
        lines.append(
            f"- {e.get('period')}: прогноз {e.get('pred_kr'):.2f}% "
            f"(сдвиг {e.get('shift_pp'):+.2f} п.п., сырой {e.get('raw_shift_pp', 0.0):+.2f}), "
            f"вер. ↓{p.get('cut', 0):.1f}/={p.get('hold', 0):.1f}/↑{p.get('hike', 0):.1f}%, "
            f"осн. коридор {rg_txt}"
        )
    return "\n".join(lines)


def build_prompts(report, rhetoric, curr_snap, deltas):
    ver = report.get("version", "v4")
    system_prompt = (
        "Ты — объективный макроэкономический аналитик по денежно-кредитной политике Банка России.\n"
        "Твоя задача — подготовить сжатый, деловой и проверяемый аналитический комментарий ПОВЕРХ "
        f"готового эконометрического прогноза модели {ver}, опираясь ТОЛЬКО на переданные цифры и "
        "официальные тексты ЦБ РФ.\n"
        "Строгие правила:\n"
        "1. НЕ придумывай цифры, факты, даты, опросы или цитаты, которых нет во входных данных.\n"
        f"2. НЕ изменяй и НЕ переопределяй числовые прогнозы модели {ver} — трактуй их как зафиксированный "
        "ориентир эконометрики и отдельно сопоставляй с тональностью пресс-релиза ЦБ.\n"
        "3. Если указано, что резюме обсуждения КС относится к ПРЕДЫДУЩЕМУ заседанию "
        "(for_current_pr=false), прямо учитывай это и не приписывай его к последнему заседанию.\n"
        "4. Пиши на грамотном русском языке, кратко и без воды.\n"
        f"5. НЕ упоминай устаревшие версии модели (например v2, v3) — называй модель «модель {ver}» или просто «модель».\n"
        "6. Верни СТРОГО валидный JSON без пояснений вне JSON со следующей структурой:\n"
        "{\n"
        '  "headline": "короткий заголовок-вывод (до 12 слов)",\n'
        f'  "executive_summary": "2-3 предложения: что говорит {ver} и как это соотносится с риторикой ЦБ",\n'
        '  "rhetoric": {\n'
        '    "score": число от -2.0 (сильно голубиная) до +2.0 (сильно ястребиная),\n'
        '    "stance": "hawkish" | "neutral" | "dovish",\n'
        '    "stance_label": "Ястребиная" | "Нейтральная" | "Голубиная" (можно уточнить, напр. "Умеренно ястребиная"),\n'
        '    "signal_shift": "1-2 предложения: как изменился сигнал ЦБ относительно прошлого пресс-релиза",\n'
        '    "key_quotes": ["3-4 точных коротких тезиса/формулировки из пресс-релиза ЦБ"]\n'
        "  },\n"
        f'  "model_vs_rhetoric": "2-3 предложения: где сигналы {ver} (кривая ОФЗ, RGBI, вклады, макро) совпадают или расходятся с тональностью ЦБ",\n'
        '  "whats_changed": "1-2 предложения: что изменилось по данным/прогнозу с прошлого расчёта (или честно укажи, что это базовый срез без истории изменений)",\n'
        '  "scenarios": [\n'
        '    {"kind": "base", "name": "Базовый (пауза)", "rate_label": "заполняется автоматически из активной M1", "probability_hint": "заполняется автоматически из активной M1", "summary": "1-2 предложения строго про ближайшее заседание", "triggers": ["триггер 1", "триггер 2"]},\n'
        '    {"kind": "hawkish", "name": "Ястребиный (повышение)", "rate_label": "...", "probability_hint": "...", "summary": "...", "triggers": ["...", "..."]},\n'
        '    {"kind": "dovish", "name": "Голубиный (снижение)", "rate_label": "...", "probability_hint": "...", "summary": "...", "triggers": ["...", "..."]}\n'
        "  ],\n"
        "  (ВАЖНО: все 3 сценария относятся ТОЛЬКО к ближайшему заседанию, не смешивай их с мартом/другими месяцами.)\n"
        '  "watch_triggers": [\n'
        '    {"factor": "короткое название фактора", "why": "почему важно до следующего заседания"}\n'
        "  ],\n"
        f'  "disclaimer": "1 короткое предложение о том, что цифры {ver} рассчитаны отдельно без ИИ"\n'
        "}"
    )

    d = curr_snap.get("drivers") or {}
    deltas_txt = (
        "\n".join(f"- {x['label']}: {x['prev']} → {x['curr']} ({x['diff']})" for x in deltas[:15])
        if deltas else "Нет предыдущего снимка для сравнения или значимых сдвигов не зафиксировано."
    )

    header_block = (
        f"## Снимок эконометрической модели {ver} (НЕ менять)\n"
        f"Дата данных: {curr_snap.get('data_as_of')} | Текущая КС: {curr_snap.get('current_kr')}% | "
        f"Ближ. заседание: {curr_snap.get('next_meeting')} (через {curr_snap.get('days_to_meeting')} дн., активный вариант M1: {curr_snap.get('active_m1_code')})\n"
        f"{_compact_entries_text(report)}\n\n"
        f"## Текущие драйверы\n"
        f"ОФЗ 3м={d.get('z025')}%, 1г={d.get('z1')}%, 5л={d.get('z5')}%, 10л={d.get('z10')}%, "
        f"наклон 5Y-1Y={d.get('slope_5_1')} п.п., RUONIA={d.get('ruonia')}%, "
        f"топ-10 вклады={d.get('depo_top10')}%, RGBI={d.get('rgbi')}, USD/RUB={d.get('usd')}, "
        f"ИПЦ г/г ({d.get('cpi_ym')})={d.get('cpi_yoy')}%, "
        f"инфл. ожид. ({d.get('infl_exp_ym')})={d.get('infl_exp')}%.\n\n"
        f"## Изменения с прошлого расчёта\n{deltas_txt}\n\n"
    )

    latest_pr = rhetoric.get("latest_pr")
    prev_pr = rhetoric.get("prev_pr")
    latest_sum = rhetoric.get("latest_summary")

    pr_text = latest_pr.get("text", "") if latest_pr else ""
    prev_text = prev_pr.get("text", "") if prev_pr else ""
    sum_text = latest_sum.get("text", "") if latest_sum else ""

    def assemble(p_txt, pv_txt, s_txt):
        parts = [header_block]
        if latest_pr:
            parts.append(
                f"## Последний пресс-релиз ЦБ РФ ({latest_pr.get('date')})\n"
                f"Заголовок: {latest_pr.get('title')}\n{p_txt}\n\n"
            )
        else:
            parts.append("## Последний пресс-релиз ЦБ РФ\nНедоступен в текущем запуске.\n\n")
        if prev_pr:
            parts.append(
                f"## Предыдущий пресс-релиз ЦБ РФ (сигнал, {prev_pr.get('date')})\n"
                f"Заголовок: {prev_pr.get('title')}\n{pv_txt}\n\n"
            )
        if latest_sum:
            ctx_note = (
                "относится к ПОСЛЕДНЕМУ заседанию (for_current_pr=true)"
                if rhetoric.get("for_current_pr")
                else "относится к ПРЕДЫДУЩЕМУ заседанию, резюме по последнему ещё не опубликовано (for_current_pr=false)"
            )
            parts.append(
                f"## Резюме обсуждения ключевой ставки ЦБ ({latest_sum.get('date')}, {ctx_note})\n"
                f"{s_txt}\n"
            )
        return "".join(parts).strip()

    user_prompt = assemble(pr_text, prev_text, sum_text)
    # Жёсткий лимит символов под бесплатный лимит 8 000 входных токенов GitHub Models для русского текста
    overflow = len(system_prompt) + len(user_prompt) - MAX_PROMPT_CHARS
    if overflow > 0 and sum_text:
        keep = max(0, len(sum_text) - overflow)
        sum_text = _truncate_clean(sum_text, keep) if keep > 150 else ""
        user_prompt = assemble(pr_text, prev_text, sum_text)
        overflow = len(system_prompt) + len(user_prompt) - MAX_PROMPT_CHARS
    if overflow > 0 and prev_text:
        keep = max(0, len(prev_text) - overflow)
        prev_text = _truncate_clean(prev_text, keep) if keep > 120 else ""
        user_prompt = assemble(pr_text, prev_text, sum_text)
        overflow = len(system_prompt) + len(user_prompt) - MAX_PROMPT_CHARS
    if overflow > 0 and pr_text:
        keep = max(400, len(pr_text) - overflow)
        pr_text = _truncate_clean(pr_text, keep)
        user_prompt = assemble(pr_text, prev_text, sum_text)

    return system_prompt, user_prompt


def _extract_json_object(content):
    text = (content or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.S | re.I)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        first = text.find("{")
        last = text.rfind("}")
        if first != -1 and last > first:
            return json.loads(text[first : last + 1])
        raise


def _to_str(val, default=""):
    if val is None:
        return default
    return str(val).strip() or default


def _deterministic_m1_scenarios(scenarios, report):
    m1 = _get_active_m1(report) if isinstance(report, dict) else None
    if not m1:
        return scenarios
    cur_kr = float(report.get("current_kr", m1.get("pred_kr", 0.0)))
    pred_kr = float(m1.get("pred_kr", cur_kr))
    p = m1.get("probs") or {}
    meet_ru = _fmt_ru_date_short(report.get("next_meeting") or m1.get("target"))
    p_cut = float(p.get("cut", 0.0))
    p_hold = float(p.get("hold", 0.0))
    p_hike = float(p.get("hike", 0.0))

    meta = {
        "base": {
            "name": "Базовый (пауза)",
            "rate_label": f"{cur_kr:.2f}% (пауза)",
            "probability_hint": f"{p_hold:.1f}% · заседание {meet_ru}",
            "summary": f"Сохранение ключевой ставки на заседании {meet_ru} на текущем уровне {cur_kr:.2f}%.",
            "triggers": [],
        },
        "hawkish": {
            "name": "Ястребиный (повышение)",
            "rate_label": f"{pred_kr:.2f}% и выше" if pred_kr > cur_kr else f"Выше {cur_kr:.2f}%",
            "probability_hint": f"{p_hike:.1f}% · заседание {meet_ru}",
            "summary": f"Повышение ключевой ставки на заседании {meet_ru} выше {cur_kr:.2f}%.",
            "triggers": [],
        },
        "dovish": {
            "name": "Голубиный (снижение)",
            "rate_label": f"{pred_kr:.2f}% и ниже" if pred_kr < cur_kr else f"Ниже {cur_kr:.2f}%",
            "probability_hint": f"{p_cut:.1f}% · заседание {meet_ru}",
            "summary": f"Снижение ключевой ставки на заседании {meet_ru} ниже {cur_kr:.2f}%.",
            "triggers": [],
        },
    }

    by_kind = {}
    for item in scenarios:
        if isinstance(item, dict) and item.get("kind") in meta and item["kind"] not in by_kind:
            by_kind[item["kind"]] = item

    out = []
    for kind in ("base", "hawkish", "dovish"):
        src = by_kind.get(kind) or {}
        d = meta[kind]
        out.append({
            "kind": kind,
            "name": _to_str(src.get("name"), d["name"]),
            "rate_label": d["rate_label"],
            "probability_hint": d["probability_hint"],
            "summary": _to_str(src.get("summary"), d["summary"]),
            "triggers": list(src.get("triggers") or d["triggers"])[:4],
        })
    return out


def normalize_analysis(raw_obj, report=None):
    if not isinstance(raw_obj, dict):
        raise ValueError("LLM response JSON must be an object")

    rhet = raw_obj.get("rhetoric") if isinstance(raw_obj.get("rhetoric"), dict) else {}
    try:
        score = float(rhet.get("score", 0.0))
    except (TypeError, ValueError):
        score = 0.0
    score = round(max(-2.0, min(2.0, score)), 1)

    stance = _to_str(rhet.get("stance")).lower()
    if stance not in ("hawkish", "neutral", "dovish"):
        stance = "hawkish" if score >= 0.35 else ("dovish" if score <= -0.35 else "neutral")

    stance_label = _to_str(rhet.get("stance_label"), STANCE_LABELS[stance])
    quotes_raw = rhet.get("key_quotes") if isinstance(rhet.get("key_quotes"), list) else []
    key_quotes = [_to_str(q) for q in quotes_raw if _to_str(q)][:5]

    scenarios_raw = raw_obj.get("scenarios") if isinstance(raw_obj.get("scenarios"), list) else []
    allowed_kinds = ("base", "hawkish", "dovish")
    scenarios = []
    for idx, item in enumerate(scenarios_raw[:3]):
        if not isinstance(item, dict):
            continue
        kind = _to_str(item.get("kind")).lower()
        if kind not in allowed_kinds:
            kind = allowed_kinds[min(idx, 2)]
        trigs_raw = item.get("triggers") if isinstance(item.get("triggers"), list) else []
        scenarios.append({
            "kind": kind,
            "name": _to_str(item.get("name"), {"base": "Базовый", "hawkish": "Ястребиный", "dovish": "Голубиный"}[kind]),
            "rate_label": _to_str(item.get("rate_label"), "—"),
            "probability_hint": _to_str(item.get("probability_hint"), "—"),
            "summary": _to_str(item.get("summary")),
            "triggers": [_to_str(t) for t in trigs_raw if _to_str(t)][:4],
        })

    scenarios = _deterministic_m1_scenarios(scenarios, report)

    wt_raw = raw_obj.get("watch_triggers") if isinstance(raw_obj.get("watch_triggers"), list) else []
    watch_triggers = []
    for item in wt_raw[:6]:
        if isinstance(item, dict):
            factor = _to_str(item.get("factor"))
            why = _to_str(item.get("why"))
            if factor:
                watch_triggers.append({"factor": factor, "why": why})

    headline = _to_str(raw_obj.get("headline"))
    exec_sum = _to_str(raw_obj.get("executive_summary"))
    if not headline or not exec_sum:
        raise ValueError("LLM JSON missing required headline/executive_summary")

    return {
        "headline": headline,
        "executive_summary": exec_sum,
        "rhetoric": {
            "score": score,
            "stance": stance,
            "stance_label": stance_label,
            "signal_shift": _to_str(rhet.get("signal_shift")),
            "key_quotes": key_quotes,
        },
        "model_vs_rhetoric": _to_str(raw_obj.get("model_vs_rhetoric")),
        "whats_changed": _to_str(raw_obj.get("whats_changed")),
        "scenarios": scenarios,
        "watch_triggers": watch_triggers,
        "disclaimer": _to_str(raw_obj.get("disclaimer"), DEFAULT_DISCLAIMER),
    }


def _dedupe(items):
    seen = set()
    out = []
    for it in items:
        if it and it not in seen:
            seen.add(it)
            out.append(it)
    return out


_GEMINI_EXCLUDED = (
    "tts", "image", "audio", "live", "native", "embedding",
    "robotics", "computer-use", "customtools", "vision", "exp", "-001",
)


def _gemini_model_rank(model_id):
    low = model_id.lower()
    m = re.match(r"^gemini-(\d+)(?:\.(\d+))?-flash", low)
    major = int(m.group(1)) if m else 0
    minor = int(m.group(2)) if (m and m.group(2) is not None) else 0
    is_lite = 1 if "lite" in low else 0
    is_preview = 1 if "preview" in low else 0
    is_dated = 1 if re.search(r"-\d{2}-\d{4}$|-\d{4}-\d{2}-\d{2}$|-\d{3}$", low) else 0
    return (-major, -minor, is_lite, is_preview, is_dated, model_id)


def _discover_gemini_models(api_key):
    url = "https://generativelanguage.googleapis.com/v1beta/models"
    req = urllib.request.Request(url, headers={"x-goog-api-key": api_key})
    try:
        with urllib.request.urlopen(req, timeout=15, context=_SSL_CTX) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        print(f"[gemini] model discovery failed: {exc}")
        return []

    candidates = []
    for item in data.get("models") or []:
        if not isinstance(item, dict):
            continue
        methods = item.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        name = _to_str(item.get("name"))
        short_id = name.split("/", 1)[1] if name.startswith("models/") else name
        low = short_id.lower()
        if not (low.startswith("gemini-") and "flash" in low):
            continue
        if any(tok in low for tok in _GEMINI_EXCLUDED):
            continue
        candidates.append(short_id)

    candidates = _dedupe(candidates)
    candidates.sort(key=_gemini_model_rank)
    return candidates[:6]


def _extract_gemini_text(body):
    cand = (body.get("candidates") or [{}])[0]
    content = cand.get("content") or {}
    parts = content.get("parts") or []
    texts = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("thought") is True:
            continue
        if part.get("text"):
            texts.append(str(part["text"]))
    return "".join(texts), cand.get("finishReason")


def _call_gemini_native(api_key, system_prompt, user_prompt, report=None):
    custom_model = (os.environ.get("GEMINI_MODEL") or "").strip()
    models = _dedupe(
        [custom_model]
        + _discover_gemini_models(api_key)
        + ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"]
    )
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    total_models = len(models)

    for idx, model in enumerate(models):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.25,
                "maxOutputTokens": 4096,
                "responseMimeType": "application/json",
            },
        }
        try:
            try:
                body = _post_chat_completion(url, headers, payload, timeout=75)
            except urllib.error.HTTPError as exc:
                err_txt = exc.read().decode("utf-8", errors="replace")[:400]
                if exc.code == 400 and (
                    "responsemimetype" in err_txt.lower() or "json" in err_txt.lower()
                ):
                    payload["generationConfig"].pop("responseMimeType", None)
                    body = _post_chat_completion(url, headers, payload, timeout=75)
                else:
                    print(f"[gemini] {model} HTTP {exc.code}: {err_txt}")
                    if idx + 1 < total_models:
                        time.sleep(2)
                    continue

            content, finish_reason = _extract_gemini_text(body)
            if not content.strip():
                print(
                    f"[gemini] {model} empty content "
                    f"(finishReason={finish_reason!r}, promptFeedback={body.get('promptFeedback')!r})"
                )
                if idx + 1 < total_models:
                    time.sleep(2)
                continue

            raw_obj = _extract_json_object(content)
            analysis = normalize_analysis(raw_obj, report=report)
            return {
                "provider": "gemini",
                "model": model,
                "analysis": analysis,
            }
        except urllib.error.HTTPError as exc:
            err_txt = exc.read().decode("utf-8", errors="replace")[:300]
            print(f"[gemini] {model} retry HTTP {exc.code}: {err_txt}")
            if idx + 1 < total_models:
                time.sleep(2)
        except Exception as exc:
            print(f"[gemini] {model} failed: {exc}")
            if idx + 1 < total_models:
                time.sleep(2)

    return None


def _select_provider():
    if os.environ.get("LLM_API_KEY"):
        return {
            "provider": "custom-llm",
            "api_key": os.environ["LLM_API_KEY"],
            "url": os.environ.get("LLM_BASE_URL") or "https://api.openai.com/v1/chat/completions",
            "models": [os.environ.get("LLM_MODEL") or "gpt-4o-mini"],
            "headers": {},
        }
    if os.environ.get("GROQ_API_KEY"):
        return {
            "provider": "groq",
            "api_key": os.environ["GROQ_API_KEY"],
            "url": "https://api.groq.com/openai/v1/chat/completions",
            "models": _dedupe([
                os.environ.get("GROQ_MODEL"),
                "openai/gpt-oss-120b",
                "qwen/qwen3.8-27b",
            ]),
            "headers": {},
        }
    if os.environ.get("OPENROUTER_API_KEY"):
        custom_model = (os.environ.get("OPENROUTER_MODEL") or "").strip()
        models = (
            [custom_model, "openrouter/free"]
            if custom_model
            else ["openrouter/free", "google/gemma-4-31b-it:free", "openrouter/free"]
        )
        return {
            "provider": "openrouter",
            "api_key": os.environ["OPENROUTER_API_KEY"],
            "url": "https://openrouter.ai/api/v1/chat/completions",
            "models": models,
            "headers": {
                "HTTP-Referer": "https://nikita634241.github.io/cbr-rate-forecast/",
                "X-Title": "CBR Key Rate Forecast v4",
            },
        }
    return None


def _post_chat_completion(url, headers, payload, timeout=75):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
        raw_text = resp.read().decode("utf-8", errors="replace")
        if not raw_text.strip():
            raise ValueError(
                f"HTTP {resp.status} non-JSON ({resp.headers.get('Content-Type')}): {raw_text[:200]!r}"
            )
        try:
            return json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"HTTP {resp.status} non-JSON ({resp.headers.get('Content-Type')}): {raw_text[:200]!r}"
            ) from exc


def _extract_message_content(message):
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
        return "".join(parts)
    if content is None:
        return ""
    return str(content)


def call_llm(system_prompt, user_prompt, report=None):
    gemini_key = os.environ.get("GEMINI_API_KEY")
    if gemini_key:
        return _call_gemini_native(gemini_key, system_prompt, user_prompt, report=report)

    cfg = _select_provider()
    if not cfg:
        print(
            "AI provider token not configured "
            "(set GEMINI_API_KEY, GROQ_API_KEY, or LLM_API_KEY)."
        )
        return None

    base_headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "Content-Type": "application/json",
        **cfg["headers"],
    }

    rf_keywords = ("response_format", "json_object", "structured", "parameter")
    total_models = len(cfg["models"])

    for idx, model in enumerate(cfg["models"]):
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.25,
            "max_tokens": 4000,
            "response_format": {"type": "json_object"},
        }
        try:
            try:
                body = _post_chat_completion(cfg["url"], base_headers, payload, timeout=75)
            except urllib.error.HTTPError as exc:
                err_txt = exc.read().decode("utf-8", errors="replace")[:400]
                if exc.code == 400 and any(k in err_txt.lower() for k in rf_keywords):
                    payload.pop("response_format", None)
                    body = _post_chat_completion(cfg["url"], base_headers, payload, timeout=75)
                else:
                    print(f"[{cfg['provider']}] {model} HTTP {exc.code}: {err_txt}")
                    if idx + 1 < total_models:
                        time.sleep(2)
                    continue

            choice = (body.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            content = _extract_message_content(message)
            if not content.strip():
                print(
                    f"[{cfg['provider']}] {model} empty content "
                    f"(finish_reason={choice.get('finish_reason')!r}, refusal={message.get('refusal')!r})"
                )
                if "response_format" in payload:
                    payload.pop("response_format", None)
                    body = _post_chat_completion(cfg["url"], base_headers, payload, timeout=75)
                    choice = (body.get("choices") or [{}])[0]
                    message = choice.get("message") or {}
                    content = _extract_message_content(message)
                    if not content.strip():
                        print(
                            f"[{cfg['provider']}] {model} retry empty content "
                            f"(finish_reason={choice.get('finish_reason')!r}, refusal={message.get('refusal')!r})"
                        )
                        if idx + 1 < total_models:
                            time.sleep(2)
                        continue
                else:
                    if idx + 1 < total_models:
                        time.sleep(2)
                    continue

            raw_obj = _extract_json_object(content)
            analysis = normalize_analysis(raw_obj, report=report)
            actual_model = _to_str(body.get("model"), model)
            return {
                "provider": cfg["provider"],
                "model": actual_model,
                "analysis": analysis,
            }
        except urllib.error.HTTPError as exc:
            err_txt = exc.read().decode("utf-8", errors="replace")[:300]
            print(f"[{cfg['provider']}] {model} retry HTTP {exc.code}: {err_txt}")
            if idx + 1 < total_models:
                time.sleep(2)
        except Exception as exc:
            print(f"[{cfg['provider']}] {model} failed: {exc}")
            if idx + 1 < total_models:
                time.sleep(2)

    return None


def _build_sources_meta(rhetoric):
    def meta(item, extra=None):
        if not item:
            return None
        res = {
            "date": item.get("date"),
            "title": item.get("title"),
            "url": item.get("url"),
        }
        if extra:
            res.update(extra)
        return res

    return {
        "latest_pr": meta(rhetoric.get("latest_pr")),
        "prev_pr": meta(rhetoric.get("prev_pr")),
        "latest_summary": meta(
            rhetoric.get("latest_summary"),
            {"for_current_pr": bool(rhetoric.get("for_current_pr"))},
        ),
        "warnings": list(rhetoric.get("warnings") or []),
    }


def _load_json_if_exists(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")


def _skip_key(data_as_of, latest_pr_url, latest_sum_url, snap):
    p = snap.get("m1_probs") or {}
    return (
        data_as_of,
        latest_pr_url,
        latest_sum_url,
        snap.get("active_m1_code"),
        snap.get("m1_pred_kr"),
        p.get("cut"),
        p.get("hold"),
        p.get("hike"),
        snap.get("m2_6m_pred_kr"),
        snap.get("m3_12m_pred_kr"),
    )


def main(argv=None):
    configure_utf8_stdout()
    parser = argparse.ArgumentParser(description="AI analyst & CBR rhetoric layer for v4 forecast.")
    parser.add_argument("--force", action="store_true", help="Force LLM regeneration even if inputs unchanged.")
    parser.add_argument("--cbr-only", action="store_true", help="Only scrape CBR rhetoric and print diagnostics.")
    parser.add_argument("--seed-pending", action="store_true", help="Write pending_ai JSON with real CBR links.")
    args = parser.parse_args(argv)

    if not os.path.exists(REPORT_PATH):
        print(f"Report not found: {REPORT_PATH}", file=sys.stderr)
        return 1

    with open(REPORT_PATH, "r", encoding="utf-8") as f:
        report = json.load(f)

    prev_ai = _load_json_if_exists(OUT_PATH)
    prev_snap = prev_ai.get("model_snapshot") if isinstance(prev_ai, dict) else None
    curr_snap = build_model_snapshot(report)
    deltas = compute_deltas(prev_snap, curr_snap)

    rhetoric = fetch_cbr_rhetoric()
    system_prompt, user_prompt = build_prompts(report, rhetoric, curr_snap, deltas)
    total_prompt_chars = len(system_prompt) + len(user_prompt)

    if args.cbr_only:
        lp = rhetoric.get("latest_pr")
        pp = rhetoric.get("prev_pr")
        ls = rhetoric.get("latest_summary")
        print(f"PR_DATE={lp['date'] if lp else 'NONE'}")
        print(f"PREV_PR_DATE={pp['date'] if pp else 'NONE'}")
        print(f"SUMMARY_DATE={ls['date'] if ls else 'NONE'}")
        print(f"FOR_CURRENT_PR={rhetoric.get('for_current_pr')}")
        print(f"PROMPT_CHARS={total_prompt_chars}")
        if rhetoric.get("warnings"):
            print(f"WARNINGS={rhetoric['warnings']}")
        print(f"PR_HEAD={(lp['text'][:200] if lp else '')!r}")
        print(f"PREV_PR_HEAD={(pp['text'][:200] if pp else '')!r}")
        print(f"SUMMARY_HEAD={(ls['text'][:200] if ls else '')!r}")
        return 0

    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sources_meta = _build_sources_meta(rhetoric)

    if args.seed_pending:
        payload = {
            "version": "ai-v1",
            "status": "pending_ai",
            "generated_at_utc": now_utc,
            "data_as_of": curr_snap.get("data_as_of"),
            "provider": None,
            "model": None,
            "sources": sources_meta,
            "model_snapshot": curr_snap,
            "deltas": deltas,
            "analysis": None,
        }
        _write_json(OUT_PATH, payload)
        print(f"Seeded {OUT_PATH} with status=pending_ai")
        return 0

    # Умный пропуск, если входные данные и релизы ЦБ не изменились
    if not args.force and isinstance(prev_ai, dict) and prev_ai.get("status") == "ok":
        prev_src = prev_ai.get("sources") or {}
        prev_key = _skip_key(
            prev_ai.get("data_as_of"),
            (prev_src.get("latest_pr") or {}).get("url"),
            (prev_src.get("latest_summary") or {}).get("url"),
            prev_ai.get("model_snapshot") or {},
        )
        curr_key = _skip_key(
            curr_snap.get("data_as_of"),
            (sources_meta.get("latest_pr") or {}).get("url"),
            (sources_meta.get("latest_summary") or {}).get("url"),
            curr_snap,
        )
        if prev_key == curr_key:
            print("AI commentary is already up to date; skipping LLM call.")
            return 0

    result = call_llm(system_prompt, user_prompt, report=report)
    if not result:
        if isinstance(prev_ai, dict) and prev_ai.get("status") == "ok":
            print("LLM call failed; preserving existing valid ai_commentary.json.", file=sys.stderr)
        else:
            print("LLM call failed; no valid ai_commentary.json exists to preserve.", file=sys.stderr)
        return 1

    payload = {
        "version": "ai-v1",
        "status": "ok",
        "generated_at_utc": now_utc,
        "data_as_of": curr_snap.get("data_as_of"),
        "provider": result["provider"],
        "model": result["model"],
        "sources": sources_meta,
        "model_snapshot": curr_snap,
        "deltas": deltas,
        "analysis": result["analysis"],
    }
    _write_json(OUT_PATH, payload)
    print(
        f"AI commentary updated: provider={result['provider']} model={result['model']} "
        f"score={result['analysis']['rhetoric']['score']} prompt_chars={total_prompt_chars}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
