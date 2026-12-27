/* Статический клиент отчёта «Прогноз ключевой ставки ЦБ РФ · v2» (без CDN и сборщиков) */
(function () {
  "use strict";

  const state = {
    report: null,
    ai: null,
    view: "overview",
    bands: { narrow: true, main: true, wide: true },
  };

  const esc = (s) =>
    String(s ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));

  const fmtPct = (v) => (v == null ? "—" : Number(v).toFixed(2) + "%");
  const fmtSigned = (v) => {
    const n = Number(v);
    return (n > 0 ? "+" : "") + n.toFixed(2);
  };
  const fmtRuDate = (iso) => {
    if (!iso || typeof iso !== "string") return "—";
    const p = iso.split("-");
    return p.length === 3 ? `${p[2]}.${p[1]}.${p[0]}` : iso;
  };
  const fmtUtcToMsk = (iso) => {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    try {
      return d.toLocaleString("ru-RU", {
        timeZone: "Europe/Moscow", day: "2-digit", month: "2-digit",
        year: "numeric", hour: "2-digit", minute: "2-digit",
      }) + " МСК";
    } catch (_) {
      return iso;
    }
  };

  function shiftBadgeClass(shift) {
    if (shift > 0.01) return "badge-hike";
    if (shift < -0.01) return "badge-cut";
    return "badge-hold";
  }

  function shiftLabel(shift) {
    if (shift > 0.01) return `↑ ${fmtSigned(shift)} п.п.`;
    if (shift < -0.01) return `↓ ${fmtSigned(shift)} п.п.`;
    return "= 0.00 п.п.";
  }

  function stanceBadgeClass(stance) {
    if (stance === "hawkish") return "badge-hike";
    if (stance === "dovish") return "badge-cut";
    return "badge-hold";
  }

  function stanceGaugePct(score) {
    const n = Number(score);
    if (!Number.isFinite(n)) return 50;
    const clamped = Math.max(-2, Math.min(2, n));
    return ((clamped + 2) / 4) * 100;
  }

  function fmtSignedScore(score) {
    const n = Number(score);
    if (!Number.isFinite(n)) return "0.0";
    return (n > 0 ? "+" : "") + n.toFixed(1);
  }

  function switchView(viewName) {
    state.view = viewName;
    document.querySelectorAll("#nav .tab").forEach((b) => {
      b.classList.toggle("active", b.getAttribute("data-view") === viewName);
    });
    render();
    try {
      window.scrollTo({ top: 0, behavior: "smooth" });
    } catch (_) {
      window.scrollTo(0, 0);
    }
  }

  function findEntry(code) {
    return (state.report?.entries || []).find((e) => e.horizon_code === code) || null;
  }

  function setupActionsLink() {
    const link = document.getElementById("link-actions");
    if (!link) return;
    const host = window.location.hostname;
    if (host.endsWith(".github.io")) {
      const owner = host.replace(/\.github\.io$/, "");
      const repo = window.location.pathname.split("/").filter(Boolean)[0];
      if (owner && repo) {
        link.href = `https://github.com/${owner}/${repo}/actions/workflows/update-forecast.yml`;
        link.hidden = false;
      }
    }
  }

  function showBanner(text, kind) {
    const el = document.getElementById("status-banner");
    if (!el) return;
    if (!text) {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    el.className = "status-banner " + (kind || "");
    el.textContent = text;
    el.hidden = false;
  }

  function renderSidebarMeta() {
    const r = state.report;
    const el = document.getElementById("sidebar-meta");
    if (!r || !el) return;
    const okCount = (r.sources || []).filter((s) => s.status === "ok").length;
    const offCount = (r.sources || []).filter((s) => s.status === "offline").length;
    const fbCount = (r.sources || []).filter((s) => s.status === "fallback").length;
    const srcText = r.mode === "offline"
      ? `оффлайн (${offCount})`
      : (fbCount > 0 ? `${okCount}/${r.sources.length} ok (${fbCount} fallback)` : `${okCount}/${r.sources.length} ok`);
    const aiRhet = state.ai?.status === "ok" ? state.ai.analysis?.rhetoric : null;
    const rhetRow = aiRhet
      ? `<div class="meta-row"><span>Риторика ЦБ</span><strong><span class="badge ${stanceBadgeClass(aiRhet.stance)}">${esc(aiRhet.stance_label || aiRhet.stance)} (${fmtSignedScore(aiRhet.score)})</span></strong></div>`
      : "";
    el.innerHTML = `
      <div class="meta-row"><span>Текущая КС</span><strong>${fmtPct(r.current_kr)}</strong></div>
      <div class="meta-row"><span>Данные на</span><strong>${esc(fmtRuDate(r.data_as_of))}</strong></div>
      <div class="meta-row"><span>Ближ. заседание</span><strong>${esc(fmtRuDate(r.next_meeting))}</strong></div>
      <div class="meta-row"><span>Расчёт</span><strong>${esc(fmtUtcToMsk(r.generated_at_utc))}</strong></div>
      <div class="meta-row"><span>Источники</span><strong>${esc(srcText)}</strong></div>
      ${rhetRow}
    `;
  }

  function renderAiSummaryCard() {
    const ai = state.ai;
    if (!ai) return "";
    const lp = ai.sources?.latest_pr;
    const prLink = lp?.url
      ? `<a class="source-link" href="${esc(lp.url)}" target="_blank" rel="noopener noreferrer">Пресс-релиз ЦБ от ${esc(fmtRuDate(lp.date))} ↗</a>`
      : "";

    if (ai.status === "ok" && ai.analysis) {
      const a = ai.analysis;
      const rh = a.rhetoric || {};
      const accentCls = rh.stance === "hawkish" ? "ai-hawkish" : (rh.stance === "dovish" ? "ai-dovish" : "ai-neutral");
      return `
        <section class="card ai-card ${accentCls}">
          <div class="card-head ai-card-head">
            <div>
              <h2>ИИ-разбор и риторика ЦБ РФ</h2>
              <p class="card-sub">Модель: ${esc(ai.model || "GitHub Models")} · цифры v2 без изменений</p>
            </div>
            <div class="ai-head-right">
              <span class="badge ${stanceBadgeClass(rh.stance)}">${esc(rh.stance_label || rh.stance)} · ${fmtSignedScore(rh.score)} / 2</span>
              <button type="button" class="btn btn-ghost btn-sm" data-goto-view="ai">Полный разбор →</button>
            </div>
          </div>
          <p class="ai-headline">${esc(a.headline)}</p>
          <p class="ai-summary">${esc(a.executive_summary)}</p>
          <div class="ai-meta-bar">
            ${prLink}
            <span>Обновлено: ${esc(fmtUtcToMsk(ai.generated_at_utc))}</span>
          </div>
        </section>`;
    }

    if (ai.status === "pending_ai") {
      return `
        <section class="card ai-card ai-neutral">
          <div class="card-head ai-card-head">
            <div>
              <h2>ИИ-разбор и риторика ЦБ РФ</h2>
              <p class="card-sub">Ссылки на официальные публикации ЦБ РФ уже подключены. Первый ИИ-комментарий появится автоматически после следующего запуска <code>Update Key Rate Forecast</code> в GitHub Actions.</p>
            </div>
            <button type="button" class="btn btn-ghost btn-sm" data-goto-view="ai">Открыть раздел →</button>
          </div>
          ${prLink ? `<div class="ai-meta-bar">${prLink}</div>` : ""}
        </section>`;
    }

    return "";
  }

  function renderAiTab() {
    const ai = state.ai;
    const renderSourceLinks = (src) => {
      if (!src) return "";
      const items = [];
      if (src.latest_pr?.url) {
        items.push(`<a class="source-link" href="${esc(src.latest_pr.url)}" target="_blank" rel="noopener noreferrer">Последний пресс-релиз ЦБ (${esc(fmtRuDate(src.latest_pr.date))}) ↗</a>`);
      }
      if (src.prev_pr?.url) {
        items.push(`<a class="source-link" href="${esc(src.prev_pr.url)}" target="_blank" rel="noopener noreferrer">Предыдущий пресс-релиз (${esc(fmtRuDate(src.prev_pr.date))}) ↗</a>`);
      }
      if (src.latest_summary?.url) {
        const lagNote = src.latest_summary.for_current_pr === false ? " · к пред. заседанию" : "";
        items.push(`<a class="source-link" href="${esc(src.latest_summary.url)}" target="_blank" rel="noopener noreferrer">Резюме обсуждения КС (${esc(fmtRuDate(src.latest_summary.date))}${lagNote}) ↗</a>`);
      }
      return items.length ? `<div class="source-links">${items.join("")}</div>` : "";
    };

    if (!ai || ai.status !== "ok" || !ai.analysis) {
      return `
        <section class="card ai-card ai-neutral">
          <div class="card-head">
            <div>
              <h2>ИИ-аналитика и индекс риторики ЦБ РФ</h2>
              <p class="card-sub">Ожидание первой генерации комментария через GitHub Models</p>
            </div>
          </div>
          <p class="ai-summary">Запустите вручную рабочий процесс <code>Update Key Rate Forecast</code> в GitHub Actions (или дождитесь расписания пн/ср/пт), чтобы сформировать первый ИИ-отчёт по риторике ЦБ РФ и текущим сигналам модели v2.</p>
          ${renderSourceLinks(ai?.sources)}
        </section>`;
    }

    const a = ai.analysis;
    const rh = a.rhetoric || {};
    const pct = stanceGaugePct(rh.score);
    const deltaChips = (ai.deltas || []).length
      ? `<div class="delta-chips">${ai.deltas.slice(0, 12).map((d) => `<span class="delta-chip"><b>${esc(d.label)}:</b> ${esc(d.diff)}</span>`).join("")}</div>`
      : "";
    const quotesHtml = (rh.key_quotes || []).length
      ? `<ul class="quote-list">${rh.key_quotes.map((q) => `<li>${esc(q)}</li>`).join("")}</ul>`
      : `<p class="card-sub">Ключевые тезисы не выделены.</p>`;
    const scenariosHtml = (a.scenarios || []).map((sc) => `
      <article class="scenario-card scenario-${esc(sc.kind || "base")}">
        <div class="scenario-top">
          <strong>${esc(sc.name)}</strong>
          <span class="badge ${sc.kind === "hawkish" ? "badge-hike" : (sc.kind === "dovish" ? "badge-cut" : "badge-model")}">${esc(sc.rate_label || "—")}</span>
        </div>
        <div class="scenario-prob">Ориентир вероятности: <b>${esc(sc.probability_hint || "—")}</b></div>
        <p>${esc(sc.summary || "")}</p>
        ${(sc.triggers || []).length ? `<ul>${sc.triggers.map((t) => `<li>${esc(t)}</li>`).join("")}</ul>` : ""}
      </article>`).join("");
    const triggersHtml = (a.watch_triggers || []).map((tr) => `
      <div class="trigger-item">
        <strong>${esc(tr.factor)}</strong>
        <p>${esc(tr.why)}</p>
      </div>`).join("");

    return `
      <section class="card ai-card ${rh.stance === "hawkish" ? "ai-hawkish" : (rh.stance === "dovish" ? "ai-dovish" : "ai-neutral")}">
        <div class="card-head">
          <div>
            <h2>Синтез и вердикт ИИ</h2>
            <p class="card-sub">Подготовлено поверх зафиксированных цифр v2 (данные на ${esc(fmtRuDate(ai.data_as_of))})</p>
          </div>
          <span class="badge ${stanceBadgeClass(rh.stance)}">${esc(rh.stance_label || rh.stance)} · ${fmtSignedScore(rh.score)} / 2</span>
        </div>
        <p class="ai-headline ai-headline-lg">${esc(a.headline)}</p>
        <p class="ai-summary">${esc(a.executive_summary)}</p>
        <div class="note-grid" style="margin-top:14px">
          <div class="note-box">
            <h3>Модель v2 vs риторика ЦБ</h3>
            <p style="margin:0">${esc(a.model_vs_rhetoric || "—")}</p>
          </div>
          <div class="note-box">
            <h3>Что изменилось с прошлого расчёта</h3>
            <p style="margin:0">${esc(a.whats_changed || "—")}</p>
            ${deltaChips}
          </div>
        </div>
      </section>

      <section class="card">
        <div class="card-head">
          <div>
            <h2>Индекс риторики ЦБ РФ</h2>
            <p class="card-sub">Шкала от −2.0 (сильно голубиная) до +2.0 (сильно ястребиная)</p>
          </div>
          <span class="badge ${stanceBadgeClass(rh.stance)}">${fmtSignedScore(rh.score)}</span>
        </div>
        <div class="rhetoric-gauge">
          <div class="rhetoric-track">
            <span class="rhetoric-marker" style="left:${pct.toFixed(1)}%" title="${fmtSignedScore(rh.score)}"></span>
          </div>
          <div class="rhetoric-scale">
            <span>−2.0 Голубиная</span>
            <span>0.0 Нейтральная</span>
            <span>+2.0 Ястребиная</span>
          </div>
        </div>
        <div class="note-grid" style="margin-top:14px">
          <div class="note-box">
            <h3>Сдвиг сигнала ЦБ</h3>
            <p style="margin:0">${esc(rh.signal_shift || "—")}</p>
          </div>
          <div class="note-box">
            <h3>Ключевые сигналы и тезисы</h3>
            ${quotesHtml}
          </div>
        </div>
        ${renderSourceLinks(ai.sources)}
      </section>

      ${scenariosHtml ? `
      <section class="card">
        <div class="card-head">
          <div>
            <h2>Три сценария к ближайшему заседанию</h2>
            <p class="card-sub">Сформированы по сочетанию вероятностей M1 и официальных сигналов ЦБ РФ</p>
          </div>
        </div>
        <div class="scenario-grid">${scenariosHtml}</div>
      </section>` : ""}

      ${triggersHtml ? `
      <section class="card">
        <div class="card-head">
          <div>
            <h2>За чем следить до заседания</h2>
            <p class="card-sub">Ключевые макро- и рыночные триггеры, способные сдвинуть решение ЦБ</p>
          </div>
        </div>
        <div class="trigger-grid">${triggersHtml}</div>
      </section>` : ""}

      <section class="card ai-footnote">
        <p style="margin:0 0 6px">${esc(a.disclaimer || "")}</p>
        <div class="ai-meta-bar">
          <span>Провайдер: <b>${esc(ai.provider || "—")}</b> · модель: <code>${esc(ai.model || "—")}</code></span>
          <span>Сформировано: ${esc(fmtUtcToMsk(ai.generated_at_utc))}</span>
          <span>Источник цифр: <code>data/forecast_report.json</code> (v2)</span>
        </div>
      </section>`;
  }

  function renderOverview() {
    const r = state.report;
    const m1 = findEntry("M1_3d") || findEntry("M1_7d");
    const m2 = findEntry("M2_6m");
    const m3 = findEntry("M3_12m");
    const cards = [
      { title: `Ближ. заседание (${fmtRuDate(r.next_meeting)})`, e: m1, sub: "Срез 3 дн. до заседания" },
      { title: `+6 мес. (${m2 ? m2.target : ""})`, e: m2, sub: "Среднесрочная модель M2" },
      { title: `+12 мес. (${m3 ? m3.target : ""})`, e: m3, sub: "Долгосрочная модель M3" },
    ].map(({ title, e, sub }) => {
      if (!e) return "";
      const mainRg = e.ranges[1];
      return `
        <article class="kpi-card">
          <div class="kpi-top">
            <span class="kpi-label">${esc(title)}</span>
            <span class="badge badge-model">${esc(e.model)}</span>
          </div>
          <div class="kpi-value">
            <span class="kpi-num">${fmtPct(e.pred_kr)}</span>
            <span class="badge ${shiftBadgeClass(e.shift_pp)}">${shiftLabel(e.shift_pp)}</span>
          </div>
          <div class="kpi-foot">
            <span>Осн. коридор: <strong>${fmtPct(mainRg.low_kr)}–${fmtPct(mainRg.high_kr)}</strong> (${mainRg["accuracy_ex22_%"].toFixed(1)}% ex22)</span>
            <span>Напр. 19–26 / 24–26: <strong>${e["dir3_19_26_%"].toFixed(1)}% / ${e["dir3_24_26_%"].toFixed(1)}%</strong> · ${esc(sub)}</span>
          </div>
        </article>`;
    }).join("");

    const d = r.drivers || {};
    const drvItems = [
      { label: "ОФЗ 3 мес. (z0.25)", val: fmtPct(d.z025), sub: "рыночные ожидания" },
      { label: "ОФЗ 1 год (z1)", val: fmtPct(d.z1), sub: "спред к 5Y ниже" },
      { label: "ОФЗ 5 лет (z5)", val: fmtPct(d.z5), sub: `наклон 5Y–1Y: ${fmtSigned(d.slope_5_1)} п.п.` },
      { label: "RUONIA", val: fmtPct(d.ruonia), sub: "однодневные деньги" },
      { label: "Топ-10 вклады", val: fmtPct(d.depo_top10), sub: "макс. ставка ЦБ РФ" },
      { label: "RGBI", val: d.rgbi != null ? Number(d.rgbi).toFixed(2) : "—", sub: "индекс ОФЗ MOEX" },
      { label: "USD/RUB", val: d.usd != null ? Number(d.usd).toFixed(2) : "—", sub: "официальный курс ЦБ" },
      { label: `ИПЦ г/г (${d.cpi_ym || "—"})`, val: fmtPct(d.cpi_yoy), sub: "факт Росстата" },
      { label: `Инфл. ожид. (${d.infl_exp_ym || "—"})`, val: fmtPct(d.infl_exp), sub: "опрос инФОМ" },
    ].map((it) => `
      <div class="driver-box">
        <span>${esc(it.label)}</span>
        <strong>${esc(it.val)}</strong>
        <small>${esc(it.sub)}</small>
      </div>`).join("");

    const m1Raw = d.m1_raw_range ? `${fmtSigned(d.m1_raw_range[0])}..${fmtSigned(d.m1_raw_range[1])} п.п.` : "—";
    const m3Note = d.m3_12m_components
      ? `M3 +12м складывается из ECM ${fmtSigned(d.m3_12m_components.ecm)} и 4 макро-блоков ${fmtSigned(d.m3_12m_components.blk4)}.`
      : "";

    return `
      <section class="kpi-grid">${cards}</section>

      ${renderAiSummaryCard()}

      <section class="card">
        <div class="card-head">
          <div>
            <h2>Траектория ставки: история и прогноз с коридорами точности</h2>
            <p class="card-sub">Факт за 24 мес. (сплошная) → прогноз M2/M3 (пунктир). Наведите курсор на точку для подробностей.</p>
          </div>
          <div class="chart-controls">
            <label class="toggle"><input type="checkbox" data-band="wide" ${state.bands.wide ? "checked" : ""}><span class="swatch" style="background:rgba(30,77,64,0.14);border:1px solid #9ab5a8"></span>Широкий (~90%)</label>
            <label class="toggle"><input type="checkbox" data-band="main" ${state.bands.main ? "checked" : ""}><span class="swatch" style="background:rgba(30,77,64,0.28)"></span>Основной (~75%)</label>
            <label class="toggle"><input type="checkbox" data-band="narrow" ${state.bands.narrow ? "checked" : ""}><span class="swatch" style="background:rgba(30,77,64,0.46)"></span>Узкий (~50%)</label>
          </div>
        </div>
        <div class="chart-wrap" id="chart-wrap">${buildSvgChart(r)}</div>
      </section>

      <section class="card">
        <div class="card-head">
          <div>
            <h2>Текущие рыночные и макро-драйверы</h2>
            <p class="card-sub">Сырой сдвиг срезов M1 (3–30 д.): ${esc(m1Raw)}. ${esc(m3Note)}${d.live_macro_note ? " (" + esc(d.live_macro_note) + ")" : ""}</p>
          </div>
        </div>
        <div class="drivers-grid">${drvItems}</div>
      </section>`;
  }

  function ymToIndex(ym, baseYm) {
    const [y, m] = ym.split("-").map(Number);
    const [by, bm] = baseYm.split("-").map(Number);
    return (y - by) * 12 + (m - bm);
  }

  function buildSvgChart(r) {
    const hist = (r.history_kr || []).slice(-18);
    const fcCodes = ["M2_1m", "M2_2m", "M2_3m", "M2_4m", "M2_5m", "M2_6m", "M3_9m", "M3_12m"];
    const fcs = fcCodes.map((c) => findEntry(c)).filter(Boolean);
    if (!hist.length || !fcs.length) {
      return '<p class="card-sub">Недостаточно данных для графика.</p>';
    }

    const baseYm = hist[0].ym;
    const lastHist = hist[hist.length - 1];
    const fcPts = fcs.map((e) => ({
      xIdx: ymToIndex(e.target, baseYm),
      label: e.target,
      entry: e,
      val: e.pred_kr,
      r0: e.ranges[0], r1: e.ranges[1], r2: e.ranges[2],
    }));

    const anchor = {
      xIdx: ymToIndex(lastHist.ym, baseYm),
      label: lastHist.ym,
      val: lastHist.kr,
      r0: { low_kr: lastHist.kr, high_kr: lastHist.kr },
      r1: { low_kr: lastHist.kr, high_kr: lastHist.kr },
      r2: { low_kr: lastHist.kr, high_kr: lastHist.kr },
    };
    const bandPts = [anchor, ...fcPts];

    let yMin = Math.min(...hist.map((p) => p.kr), ...fcPts.map((p) => (state.bands.wide ? p.r2.low_kr : p.r1.low_kr)));
    let yMax = Math.max(...hist.map((p) => p.kr), ...fcPts.map((p) => (state.bands.wide ? p.r2.high_kr : p.r1.high_kr)));
    yMin = Math.max(2, Math.floor((yMin - 0.8) / 2) * 2);
    yMax = Math.ceil((yMax + 0.8) / 2) * 2;

    const W = 900, H = 320;
    const pad = { l: 48, r: 24, t: 18, b: 36 };
    const xMax = fcPts[fcPts.length - 1].xIdx;
    const xOf = (idx) => pad.l + (idx / Math.max(xMax, 1)) * (W - pad.l - pad.r);
    const yOf = (v) => pad.t + ((yMax - v) / Math.max(yMax - yMin, 1)) * (H - pad.t - pad.b);

    // Gridlines Y
    const step = (yMax - yMin) > 12 ? 3 : 2;
    let gridSvg = "";
    for (let yv = yMin; yv <= yMax; yv += step) {
      const yy = yOf(yv).toFixed(1);
      gridSvg += `<line x1="${pad.l}" y1="${yy}" x2="${W - pad.r}" y2="${yy}" stroke="#e4e8e3" stroke-width="1"/>`;
      gridSvg += `<text x="${pad.l - 8}" y="${(Number(yy) + 4).toFixed(1)}" text-anchor="end" font-size="11" fill="#637068">${yv}%</text>`;
    }

    // X ticks (every 3 months + start/end)
    let xTicks = "";
    const seen = new Set();
    const allX = [...hist.map((p) => ({ idx: ymToIndex(p.ym, baseYm), ym: p.ym })), ...fcPts.map((p) => ({ idx: p.xIdx, ym: p.label }))];
    allX.forEach((p, k) => {
      if (k === 0 || k === allX.length - 1 || p.idx % 3 === 0) {
        if (seen.has(p.idx)) return;
        seen.add(p.idx);
        const xx = xOf(p.idx).toFixed(1);
        xTicks += `<text x="${xx}" y="${H - 12}" text-anchor="middle" font-size="11" fill="#637068">${esc(p.ym)}</text>`;
      }
    });

    const todayX = xOf(anchor.xIdx).toFixed(1);
    const bandPoly = (key, fill) => {
      const upper = bandPts.map((p) => `${xOf(p.xIdx).toFixed(1)},${yOf(p[key].high_kr).toFixed(1)}`).join(" ");
      const lower = [...bandPts].reverse().map((p) => `${xOf(p.xIdx).toFixed(1)},${yOf(p[key].low_kr).toFixed(1)}`).join(" ");
      return `<polygon points="${upper} ${lower}" fill="${fill}" stroke="none"/>`;
    };

    const histPath = hist.map((p, i) => `${i === 0 ? "M" : "L"}${xOf(ymToIndex(p.ym, baseYm)).toFixed(1)},${yOf(p.kr).toFixed(1)}`).join(" ");
    const fcPath = bandPts.map((p, i) => `${i === 0 ? "M" : "L"}${xOf(p.xIdx).toFixed(1)},${yOf(p.val).toFixed(1)}`).join(" ");

    const histDots = hist.map((p) => {
      const cx = xOf(ymToIndex(p.ym, baseYm)).toFixed(1);
      const cy = yOf(p.kr).toFixed(1);
      return `<circle class="pt" cx="${cx}" cy="${cy}" r="3.2" fill="#1e4d40" data-tip-kind="hist" data-ym="${esc(p.ym)}" data-val="${p.kr.toFixed(2)}"/>`;
    }).join("");

    const fcDots = fcPts.map((p) => {
      const cx = xOf(p.xIdx).toFixed(1);
      const cy = yOf(p.val).toFixed(1);
      return `<circle class="pt" cx="${cx}" cy="${cy}" r="4.6" fill="#fff" stroke="#b85d3b" stroke-width="2.2" data-tip-kind="fc" data-code="${esc(p.entry.horizon_code)}" style="cursor:pointer"/>`;
    }).join("");

    return `
      <svg class="chart-svg" viewBox="0 0 ${W} ${H}" aria-label="График прогноза ключевой ставки">
        ${gridSvg}
        ${state.bands.wide ? bandPoly("r2", "rgba(30,77,64,0.12)") : ""}
        ${state.bands.main ? bandPoly("r1", "rgba(30,77,64,0.20)") : ""}
        ${state.bands.narrow ? bandPoly("r0", "rgba(30,77,64,0.32)") : ""}
        <line x1="${todayX}" y1="${pad.t}" x2="${todayX}" y2="${H - pad.b}" stroke="#7b8780" stroke-width="1.2" stroke-dasharray="4 4"/>
        <text x="${todayX}" y="${pad.t + 11}" text-anchor="middle" font-size="10.5" fill="#526058">сегодня (${esc(lastHist.ym)})</text>
        <path d="${histPath}" fill="none" stroke="#1e4d40" stroke-width="2.5" stroke-linejoin="round"/>
        <path d="${fcPath}" fill="none" stroke="#b85d3b" stroke-width="2.4" stroke-dasharray="6 4" stroke-linejoin="round"/>
        ${histDots}
        ${fcDots}
        ${xTicks}
      </svg>`;
  }

  function renderTable() {
    const rows = state.report.entries.map((e, idx) => {
      const prev = idx > 0 ? state.report.entries[idx - 1] : null;
      const sep = prev && prev.model !== e.model ? ' class="group-sep"' : "";
      const p = e.probs;
      const dirText = e.calendar_no_meeting ? "план. пауза" : `${e["dir3_19_26_%"].toFixed(1)}% / ${e["dir3_24_26_%"].toFixed(1)}%`;
      const msText = e.calendar_no_meeting ? "—" : `${e["move_sign_19_26_%"].toFixed(1)}%`;
      const exText = e.calendar_no_meeting ? "96.0%*" : `${e["exact_19_26_%"].toFixed(1)}%`;
      const maeText = e.calendar_no_meeting ? "внеплан. риск" : `${e.mae_ex22_pp.toFixed(2)} / ${e.mae_24_26_pp.toFixed(2)}`;
      return `
        <tr${sep}>
          <td><strong>${esc(e.period)}</strong></td>
          <td><span class="badge badge-model">${esc(e.model)}</span></td>
          <td class="num"><strong>${fmtPct(e.pred_kr)}</strong></td>
          <td class="num"><span class="badge ${shiftBadgeClass(e.shift_pp)}">${fmtSigned(e.shift_pp)}</span></td>
          <td>
            <div class="prob-bar" title="Снижение / Пауза / Повышение">
              <span class="prob-cut" style="width:${p.cut}%"></span>
              <span class="prob-hold" style="width:${p.hold}%"></span>
              <span class="prob-hike" style="width:${p.hike}%"></span>
            </div>
            <div class="prob-text">↓${p.cut.toFixed(1)} / =${p.hold.toFixed(1)} / ↑${p.hike.toFixed(1)}%</div>
          </td>
          <td class="num">${esc(dirText)}</td>
          <td class="num">${esc(msText)}</td>
          <td class="num">${esc(exText)}</td>
          <td class="num">${esc(maeText)}</td>
        </tr>`;
    }).join("");

    return `
      <section class="card">
        <div class="card-head">
          <div>
            <h2>Сводная таблица прогнозов и точности v2</h2>
            <p class="card-sub">Все 13 горизонтов: точечный прогноз с шагом ЦБ 0.25 п.п., вероятности направления и вневыборочные метрики Walk-Forward.</p>
          </div>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Период / цель</th>
                <th>Мод.</th>
                <th class="num">Прогноз</th>
                <th class="num">Сдвиг</th>
                <th>Вероятности (↓ / = / ↑)</th>
                <th class="num">Напр. 19–26 / 24–26</th>
                <th class="num">Знак дв.</th>
                <th class="num">Точно 0</th>
                <th class="num">MAE ex22 / 24–26</th>
              </tr>
            </thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
        <p class="card-sub" style="margin-top:10px">* В январе без планового заседания указана вероятность сохранения ставки; риск только внеплановый.</p>
      </section>`;
  }

  function renderRanges() {
    const rows = state.report.entries.map((e, idx) => {
      const prev = idx > 0 ? state.report.entries[idx - 1] : null;
      const sep = prev && prev.model !== e.model ? ' class="group-sep"' : "";
      const cells = e.ranges.map((rg) => `
        <td class="range-cell">
          <strong>${fmtPct(rg.low_kr)}–${fmtPct(rg.high_kr)} <span style="font-weight:400;color:var(--muted)">(±${rg.radius_pp.toFixed(2)})</span></strong>
          <small>ex22: <b>${rg["accuracy_ex22_%"].toFixed(1)}%</b> · 24–26: ${rg["accuracy_24_26_%"].toFixed(1)}% · с 22: ${rg["accuracy_all_%"].toFixed(1)}%</small>
        </td>`).join("");
      return `
        <tr${sep}>
          <td><strong>${esc(e.period)}</strong><br><small style="color:var(--muted)">Точка: ${fmtPct(e.pred_kr)}</small></td>
          <td><span class="badge badge-model">${esc(e.model)}</span></td>
          ${cells}
        </tr>`;
    }).join("");

    return `
      <section class="card">
        <div class="card-head">
          <div>
            <h2>Калиброванные диапазоны значений и фактическая точность попадания</h2>
            <p class="card-sub">Три строго вложенных конформных коридора вокруг прогноза, откалиброванные по вневыборочным ошибкам 2019–2026 без шока весны 2022 г.</p>
          </div>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Период / цель</th>
                <th>Мод.</th>
                <th>Узкий (~50%)</th>
                <th>Основной (~75%)</th>
                <th>Широкий (~90%)</th>
              </tr>
            </thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </section>`;
  }

  function renderSources() {
    const r = state.report;
    const rows = (r.sources || []).map((s) => {
      const cls = s.status === "ok" ? "badge-ok" : (s.status === "offline" ? "badge-hold" : "badge-warn");
      const lbl = s.status === "ok" ? "OK" : (s.status === "offline" ? "КЭШ" : "FALLBACK");
      return `
        <tr>
          <td><strong>${esc(s.name)}</strong></td>
          <td><code>${esc(s.provider)}</code></td>
          <td><span class="badge ${cls}">${lbl}</span></td>
          <td class="num">${esc(s.last_date)}</td>
          <td>${esc(s.detail)}</td>
        </tr>`;
    }).join("");

    return `
      <section class="card">
        <div class="card-head">
          <div>
            <h2>Статус официальных источников данных</h2>
            <p class="card-sub">Никаких аналитиков, закрытых API и зарубежных площадок: только cbr.ru и iss.moex.com (включая нефть Brent через фьючерс BR).</p>
          </div>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Источник</th>
                <th>Площадка</th>
                <th>Статус</th>
                <th class="num">Последняя дата</th>
                <th>Детали</th>
              </tr>
            </thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </section>

      <section class="card">
        <div class="card-head">
          <h2>Методика и честные ограничения</h2>
        </div>
        <div class="note-grid">
          <div class="note-box">
            <h3>Архитектура v2 (3 профильные модели)</h3>
            <ul>
              <li><strong>M1 (≤ 1 мес.):</strong> ${esc(r.sample_coverage.model1)} — CrisisHuber(30, RGBI) + SignLAD(14) + WPLS-RGBI + некризисный Softmax.</li>
              <li><strong>M2 (1–6 мес.):</strong> ${esc(r.sample_coverage.model2)} — 70% знако-ограниченный CurvTay + 30% BlockPLS (decay 0.98).</li>
              <li><strong>M3 (9–12 мес.):</strong> 50% режим-инвариантный ECM (kr_dev36) + 50% Blk4 PLS (decay 0.97).</li>
            </ul>
          </div>
          <div class="note-box">
            <h3>Разделение ответственности: v2 + ИИ-слой</h3>
            <ul>
              <li><strong>Цифры v2 (без ИИ):</strong> <code>data/forecast_report.json</code> рассчитывается чистой эконометрикой и не модифицируется языковой моделью.</li>
              <li><strong>ИИ-слой:</strong> <code>data/ai_commentary.json</code> читает официальные пресс-релизы и резюме ЦБ РФ, оценивает риторику и интерпретирует драйверы v2.</li>
              <li><strong>Ограничения:</strong> внеплановые шоки (экстренные заседания) непредсказуемы; макростатистика (ИПЦ, M2, кредиты) выходит с лагом 10–20 дней.</li>
            </ul>
          </div>
        </div>
      </section>`;
  }

  function bindChartTooltip() {
    const tip = document.getElementById("chart-tooltip");
    const wrap = document.getElementById("chart-wrap");
    if (!tip || !wrap) return;
    wrap.querySelectorAll(".pt").forEach((el) => {
      el.addEventListener("mouseenter", (ev) => {
        const kind = el.getAttribute("data-tip-kind");
        if (kind === "hist") {
          tip.innerHTML = `<strong>Факт ${esc(el.getAttribute("data-ym"))}</strong><br>Ключевая ставка: <b>${esc(el.getAttribute("data-val"))}%</b>`;
        } else {
          const e = findEntry(el.getAttribute("data-code"));
          if (!e) return;
          const p = e.probs;
          tip.innerHTML = `
            <strong>${esc(e.target)} (${esc(e.model)})</strong><br>
            Прогноз: <b>${fmtPct(e.pred_kr)}</b> (${fmtSigned(e.shift_pp)} п.п.)<br>
            ↓${p.cut.toFixed(1)}% / =${p.hold.toFixed(1)}% / ↑${p.hike.toFixed(1)}%<br>
            Узкий: ${fmtPct(e.ranges[0].low_kr)}–${fmtPct(e.ranges[0].high_kr)}<br>
            Основной: ${fmtPct(e.ranges[1].low_kr)}–${fmtPct(e.ranges[1].high_kr)}<br>
            Широкий: ${fmtPct(e.ranges[2].low_kr)}–${fmtPct(e.ranges[2].high_kr)}`;
        }
        tip.hidden = false;
        moveTip(ev);
      });
      el.addEventListener("mousemove", moveTip);
      el.addEventListener("mouseleave", () => { tip.hidden = true; });
    });

    function moveTip(ev) {
      const pad = 14;
      let left = ev.clientX + pad;
      let top = ev.clientY + pad;
      if (left + 260 > window.innerWidth) left = ev.clientX - 270;
      if (top + 150 > window.innerHeight) top = ev.clientY - 140;
      tip.style.left = left + "px";
      tip.style.top = top + "px";
    }
  }

  function render() {
    if (!state.report) return;
    renderSidebarMeta();
    const content = document.getElementById("content");
    if (state.view === "overview") content.innerHTML = renderOverview();
    else if (state.view === "ai") content.innerHTML = renderAiTab();
    else if (state.view === "table") content.innerHTML = renderTable();
    else if (state.view === "ranges") content.innerHTML = renderRanges();
    else content.innerHTML = renderSources();

    if (state.view === "overview") {
      content.querySelectorAll("input[data-band]").forEach((cb) => {
        cb.addEventListener("change", () => {
          state.bands[cb.getAttribute("data-band")] = cb.checked;
          const wrap = document.getElementById("chart-wrap");
          if (wrap) {
            wrap.innerHTML = buildSvgChart(state.report);
            bindChartTooltip();
          }
        });
      });
      content.querySelectorAll("[data-goto-view]").forEach((btn) => {
        btn.addEventListener("click", () => switchView(btn.getAttribute("data-goto-view")));
      });
      bindChartTooltip();
    }
  }

  async function loadReport(isManual) {
    const btn = document.getElementById("btn-refresh");
    if (btn) btn.disabled = true;
    try {
      const ts = Date.now();
      const [repRes, aiRes] = await Promise.allSettled([
        fetch(`./data/forecast_report.json?t=${ts}`, { cache: "no-store" }),
        fetch(`./data/ai_commentary.json?t=${ts}`, { cache: "no-store" }),
      ]);
      if (repRes.status !== "fulfilled" || !repRes.value.ok) {
        const status = repRes.status === "fulfilled" ? `HTTP ${repRes.value.status}` : repRes.reason?.message;
        throw new Error(status || "network error");
      }
      state.report = await repRes.value.json();
      if (aiRes.status === "fulfilled" && aiRes.value.ok) {
        try {
          state.ai = await aiRes.value.json();
        } catch (_) {
          state.ai = null;
        }
      } else {
        state.ai = null;
      }
      render();
      if (isManual) {
        showBanner(`Данные перечитаны с сервера: актуальность ${fmtRuDate(state.report.data_as_of)}, расчёт ${fmtUtcToMsk(state.report.generated_at_utc)}.`, "ok");
      } else if (state.report.mode === "offline") {
        showBanner("Отчёт сформирован в оффлайн-режиме (локальный кэш). После включения GitHub Actions данные будут обновляться по расписанию.", "warn");
      } else {
        showBanner("", "");
      }
    } catch (err) {
      const content = document.getElementById("content");
      const fileHint = window.location.protocol === "file:"
        ? "Вы открыли файл напрямую через file:// — браузер блокирует fetch(). Опубликуйте папку на GitHub Pages или запустите локально: <code>python -m http.server 8080</code>."
        : `Не удалось загрузить <code>data/forecast_report.json</code> (${esc(err.message)}).`;
      content.innerHTML = `<div class="card empty-state">${fileHint}</div>`;
      showBanner("Ошибка загрузки отчёта.", "warn");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  document.querySelectorAll("#nav .tab").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.getAttribute("data-view")));
  });

  document.getElementById("btn-refresh")?.addEventListener("click", () => loadReport(true));
  setupActionsLink();
  loadReport(false);
})();
