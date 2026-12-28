/* Статический клиент отчёта «Прогноз ключевой ставки ЦБ РФ · v4» (без CDN и сборщиков) */
(function () {
  "use strict";

  const state = {
    report: null,
    ai: null,
    history: null,
    backtest: null,
    view: "overview",
    bands: { narrow: true, main: true, wide: true },
    histFilter: "all",
    btHorizon: "M1_7d",
    btPeriod: "24_26",
  };
  let chartTooltipCleanup = null;
  let loadSeq = 0;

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
  const MONTHS_RU = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];
  const fmtYmRu = (ym) => {
    if (!ym || typeof ym !== "string") return "—";
    const p = ym.split("-");
    if (p.length !== 2) return ym;
    const mIdx = Number(p[1]) - 1;
    return MONTHS_RU[mIdx] ? `${MONTHS_RU[mIdx]} ${p[0]}` : ym;
  };
  const fmtDateOrYm = (s) => {
    if (!s || typeof s !== "string") return "—";
    if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return fmtRuDate(s);
    if (/^\d{4}-\d{2}$/.test(s)) return fmtYmRu(s);
    return s;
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
    if (shift > 0.01) return `▲ ${fmtSigned(shift)} п.п.`;
    if (shift < -0.01) return `▼ ${fmtSigned(shift)} п.п.`;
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

  function dominantProbLabel(p) {
    if (!p) return "—";
    const opts = [
      { key: "hold", label: "Шанс паузы", val: Number(p.hold || 0) },
      { key: "hike", label: "Шанс повышения", val: Number(p.hike || 0) },
      { key: "cut", label: "Шанс снижения", val: Number(p.cut || 0) },
    ];
    opts.sort((a, b) => b.val - a.val);
    return `${opts[0].label}: <strong>${Math.round(opts[0].val)}%</strong>`;
  }

  function getActiveM1Code(r) {
    const rep = r || state.report;
    const entries = rep?.entries || [];
    if (rep?.active_m1_code && entries.some((e) => e.horizon_code === rep.active_m1_code)) {
      return rep.active_m1_code;
    }
    const fallback = entries.find((e) => e.horizon_code === "M1_30d")
      || entries.find((e) => e.horizon_code === "M1_3d")
      || entries.find((e) => e.horizon_code === "M1_7d");
    return fallback ? fallback.horizon_code : null;
  }

  function getActiveM1(r) {
    const code = getActiveM1Code(r);
    return code ? findEntry(code) : null;
  }

  function isAiStale(ai, r) {
    if (!ai || ai.status !== "ok" || !r) return null;
    if (ai.data_as_of && r.data_as_of && ai.data_as_of < r.data_as_of) {
      return `Комментарий по срезу от ${fmtRuDate(ai.data_as_of)} — обновится при следующем запуске ИИ.`;
    }
    const snap = ai.model_snapshot;
    if (snap) {
      const m1 = getActiveM1(r);
      const m2_6 = findEntry("M2_6m");
      const m3_12 = findEntry("M3_12m");
      const diffCode = snap.active_m1_code && m1 && snap.active_m1_code !== m1.horizon_code;
      const diffM1 = m1 && snap.m1_pred_kr != null && Math.abs(Number(snap.m1_pred_kr) - Number(m1.pred_kr)) > 1e-6;
      const diffM2 = m2_6 && snap.m2_6m_pred_kr != null && Math.abs(Number(snap.m2_6m_pred_kr) - Number(m2_6.pred_kr)) > 1e-6;
      const diffM3 = m3_12 && snap.m3_12m_pred_kr != null && Math.abs(Number(snap.m3_12m_pred_kr) - Number(m3_12.pred_kr)) > 1e-6;
      if (diffCode || diffM1 || diffM2 || diffM3) {
        return `Комментарий по предыдущему расчёту (${fmtRuDate(ai.data_as_of)}) — обновится при следующем запуске ИИ.`;
      }
    }
    return null;
  }

  function formatHorizonLabel(e, activeCode) {
    const code = e.horizon_code || "";
    const curActive = activeCode || getActiveM1Code(state.report);
    if (e.model === "M1") {
      if (code === curActive) {
        return `<strong>Ближ. заседание</strong> · ${esc(fmtRuDate(e.target))}`;
      }
      const varMap = {
        M1_3d: "Вариант «3 дн.»",
        M1_7d: "Вариант «7 дн.»",
        M1_14d: "Вариант «14 дн.»",
        M1_21d: "Вариант «21 дн.»",
        M1_30d: "Вариант «30 дн.»",
      };
      return `${esc(varMap[code] || e.period)} → ${esc(fmtRuDate(e.target))}`;
    }
    const m = code.match(/^M[23]_(\d+)m$/);
    const monthsTxt = m ? `+${m[1]} мес.` : (e.period || "").replace(/\s*\(.*$/, "");
    let tag = "";
    if (e.calendar_carry_forward) {
      tag = `<span class="muted-tag" title="Базовый уровень перенесён с предыдущего месяца, т.к. планового заседания нет">нет заседания · перенос</span>`;
    } else if (e.calendar_no_meeting || e.has_meeting === false) {
      tag = `<span class="muted-tag">нет заседания</span>`;
    } else if (e.anchored_to_m1) {
      tag = `<span class="muted-tag" title="Согласовано с активным прогнозом на ближайшее заседание">= ближ. засед.</span>`;
    }
    return `<strong>${esc(monthsTxt)}</strong> · ${esc(fmtYmRu(e.target))}${tag}`;
  }

  function splitEntries(entries) {
    const list = entries || [];
    const activeCode = getActiveM1Code(state.report);
    const primary = [];
    const extraLeads = [];
    list.forEach((e) => {
      if (e.model === "M1") {
        if (activeCode && e.horizon_code === activeCode) primary.push(e);
        else extraLeads.push(e);
      } else {
        primary.push(e);
      }
    });
    return { primary, extraLeads, activeCode };
  }

  function renderSidebarMeta() {
    const r = state.report;
    const el = document.getElementById("sidebar-meta");
    if (!r || !el) return;
    const okCount = (r.sources || []).filter((s) => s.status === "ok").length;
    const offCount = (r.sources || []).filter((s) => s.status === "offline").length;
    const fbCount = (r.sources || []).filter((s) => s.status === "fallback").length;
    const totalCount = (r.sources || []).length;
    const srcText = r.mode === "offline"
      ? `кэш (${offCount})`
      : (fbCount > 0 ? `${okCount} из ${totalCount} (${fbCount} резерв)` : `${okCount} из ${totalCount}`);
    const aiRhet = state.ai?.status === "ok" ? state.ai.analysis?.rhetoric : null;
    const rhetRow = aiRhet
      ? `<div class="meta-row"><span>Риторика ЦБ</span><strong><span class="badge ${stanceBadgeClass(aiRhet.stance)}">${esc(aiRhet.stance_label || aiRhet.stance)} (${fmtSignedScore(aiRhet.score)})</span></strong></div>`
      : "";
    el.innerHTML = `
      <div class="meta-row"><span>Текущая КС</span><strong>${fmtPct(r.current_kr)}</strong></div>
      <div class="meta-row"><span>Данные на</span><strong>${esc(fmtRuDate(r.data_as_of))}</strong></div>
      <div class="meta-row"><span>Заседание ЦБ</span><strong>${esc(fmtRuDate(r.next_meeting))}</strong></div>
      <div class="meta-row"><span>Обновлено</span><strong>${esc(fmtUtcToMsk(r.generated_at_utc))}</strong></div>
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
      const staleMsg = isAiStale(ai, state.report);
      return `
        <section class="card ai-card ${accentCls}">
          <div class="card-head ai-card-head">
            <h2>Риторика ЦБ РФ</h2>
            <div class="ai-head-right">
              <span class="badge ${stanceBadgeClass(rh.stance)}">${esc(rh.stance_label || rh.stance)} · ${fmtSignedScore(rh.score)} / 2</span>
              <button type="button" class="btn btn-ghost btn-sm" data-goto-view="ai">Подробнее →</button>
            </div>
          </div>
          ${staleMsg ? `<div class="stale-notice">${esc(staleMsg)}</div>` : ""}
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
              <h2>Риторика ЦБ РФ</h2>
              <p class="card-sub">Первый ИИ-комментарий появится автоматически после следующего обновления по расписанию (пн, ср, пт в 09:47 МСК).</p>
            </div>
            <button type="button" class="btn btn-ghost btn-sm" data-goto-view="ai">Подробнее →</button>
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
              <h2>Анализ риторики ЦБ и сценарии</h2>
              <p class="card-sub">Ожидание первой генерации комментария</p>
            </div>
          </div>
          <p class="ai-summary">Запустите вручную пересчёт в GitHub Actions или дождитесь автоматического обновления (пн, ср, пт в 09:47 МСК), чтобы сформировать разбор риторики ЦБ РФ и сценарии по модели v4.</p>
          ${renderSourceLinks(ai?.sources)}
        </section>`;
    }

    const a = ai.analysis;
    const rh = a.rhetoric || {};
    const pct = stanceGaugePct(rh.score);
    const staleMsg = isAiStale(ai, state.report);
    const hasDeltas = Array.isArray(ai.deltas) && ai.deltas.length > 0;
    const whatsChangedText = String(a.whats_changed || "").trim();
    const showChangedBox = hasDeltas || (whatsChangedText && !whatsChangedText.includes("Нет предыдущего снимка"));
    const deltaChips = hasDeltas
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
            <h2>Выводы и сопоставление с риторикой ЦБ</h2>
            <p class="card-sub">Анализ официальных публикаций ЦБ поверх прогноза модели v4 (данные на ${esc(fmtRuDate(ai.data_as_of))})</p>
          </div>
          <span class="badge ${stanceBadgeClass(rh.stance)}">${esc(rh.stance_label || rh.stance)} · ${fmtSignedScore(rh.score)} / 2</span>
        </div>
        ${staleMsg ? `<div class="stale-notice">${esc(staleMsg)}</div>` : ""}
        <p class="ai-headline ai-headline-lg">${esc(a.headline)}</p>
        <p class="ai-summary">${esc(a.executive_summary)}</p>
        <div class="note-grid" style="margin-top:14px">
          <div class="note-box">
            <h3>Модель v4 и риторика ЦБ</h3>
            <p style="margin:0">${esc(a.model_vs_rhetoric || "—")}</p>
          </div>
          ${showChangedBox ? `
          <div class="note-box">
            <h3>Что изменилось с прошлого расчёта</h3>
            <p style="margin:0">${esc(whatsChangedText || "—")}</p>
            ${deltaChips}
          </div>` : ""}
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
            <p class="card-sub">Построены по вероятностям модели v4 и официальным сигналам ЦБ РФ</p>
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
        <p style="margin:0">Числовой прогноз рассчитывается эконометрической моделью v4 независимо от ИИ. Обновлено: ${esc(fmtUtcToMsk(ai.generated_at_utc))}.</p>
      </section>`;
  }

  function renderOverview() {
    const r = state.report;
    const m1 = getActiveM1(r);
    const m2 = findEntry("M2_6m");
    const m3 = findEntry("M3_12m");
    const cards = [
      { title: `Ближ. заседание · ${fmtRuDate(r.next_meeting)}`, e: m1, isNextMeeting: true },
      { title: `Через 6 мес. · ${m2 ? fmtYmRu(m2.target) : ""}`, e: m2, isNextMeeting: false },
      { title: `Через 12 мес. · ${m3 ? fmtYmRu(m3.target) : ""}`, e: m3, isNextMeeting: false },
    ].map(({ title, e, isNextMeeting }) => {
      if (!e) return "";
      const mainRg = e.ranges[1];
      const p = e.probs || {};
      const dirEx = e["dir3_ex22_19_26_%"] ?? e["dir3_19_26_%"];
      const oodNote = isNextMeeting && r.m1_out_of_domain && r.days_to_meeting != null
        ? `<span style="font-size:11.5px;color:var(--warn)">До заседания ${r.days_to_meeting} дн. · применён 30-дн. вариант модели</span>`
        : "";
      const probTitle = isNextMeeting
        ? `Решение ЦБ: ▼ ${Number(p.cut || 0).toFixed(1)}% · = ${Number(p.hold || 0).toFixed(1)}% · ▲ ${Number(p.hike || 0).toFixed(1)}% · точность направления (без 2022): ${dirEx.toFixed(1)}%`
        : `К текущим ${fmtPct(r.current_kr)}: ▼ ${Number(p.cut || 0).toFixed(1)}% · = ${Number(p.hold || 0).toFixed(1)}% · ▲ ${Number(p.hike || 0).toFixed(1)}% · точность направления (без 2022): ${dirEx.toFixed(1)}%`;
      return `
        <article class="kpi-card">
          <div class="kpi-top">
            <span class="kpi-label">${esc(title)}</span>
          </div>
          <div class="kpi-value">
            <span class="kpi-num">${fmtPct(e.pred_kr)}</span>
            <span class="badge ${shiftBadgeClass(e.shift_pp)}">${shiftLabel(e.shift_pp)}</span>
          </div>
          <div class="kpi-foot">
            <span title="Вне выборки без весны 2022 (LOO): ${mainRg["accuracy_ex22_%"].toFixed(1)}% · 2024–2026 (каузально): ${mainRg["accuracy_24_26_%"].toFixed(1)}%">Рабочий коридор: <strong>${fmtPct(mainRg.low_kr)}–${fmtPct(mainRg.high_kr)}</strong></span>
            <span title="${esc(probTitle)}">${dominantProbLabel(p)}</span>
            ${oodNote}
          </div>
        </article>`;
    }).join("");

    const d = r.drivers || {};
    const drvItems = [
      { label: "ОФЗ 3 мес.", val: fmtPct(d.z025), sub: "краткосрочные ожидания" },
      { label: "ОФЗ 1 год", val: fmtPct(d.z1), sub: "годовая доходность" },
      { label: "ОФЗ 5 лет", val: fmtPct(d.z5), sub: `наклон 5Y–1Y: ${fmtSigned(d.slope_5_1)} п.п.` },
      { label: "RUONIA", val: fmtPct(d.ruonia), sub: "межбанковская ставка" },
      { label: "Вклады топ-10", val: fmtPct(d.depo_top10), sub: "макс. ставка по ЦБ" },
      { label: "Индекс ОФЗ (RGBI)", val: d.rgbi != null ? Number(d.rgbi).toFixed(2) : "—", sub: "рынок госдолга MOEX" },
      { label: "USD / RUB", val: d.usd != null ? Number(d.usd).toFixed(2) : "—", sub: "официальный курс ЦБ" },
      { label: "Инфляция (ИПЦ г/г)", val: fmtPct(d.cpi_yoy), sub: `Росстат, ${fmtYmRu(d.cpi_ym)}` },
      { label: "Инфл. ожидания", val: fmtPct(d.infl_exp), sub: `опрос инФОМ, ${fmtYmRu(d.infl_exp_ym)}` },
    ].map((it) => `
      <div class="driver-box">
        <span>${esc(it.label)}</span>
        <strong>${esc(it.val)}</strong>
        <small>${esc(it.sub)}</small>
      </div>`).join("");

    return `
      <section class="kpi-grid">${cards}</section>

      ${renderAiSummaryCard()}

      <section class="card">
        <div class="card-head">
          <div>
            <h2>Траектория ключевой ставки</h2>
            <p class="card-sub">Факт за 18 мес. (сплошная) и прогноз модели v4 на 12 мес. (пунктир). Наведите или нажмите на точку для подробностей.</p>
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
            <h2>Ключевые индикаторы рынка и макроэкономики</h2>
            <p class="card-sub">Основные факторы, на которых рассчитан текущий прогноз (данные на ${esc(fmtRuDate(r.data_as_of))}).${d.live_macro_note ? " " + esc(d.live_macro_note) : ""}</p>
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

    // X ticks (skip crowding ticks and never collide with first/last)
    let xTicks = "";
    const seen = new Set();
    const allX = [...hist.map((p) => ({ idx: ymToIndex(p.ym, baseYm), ym: p.ym })), ...fcPts.map((p) => ({ idx: p.xIdx, ym: p.label }))];
    const lastX = xOf(xMax);
    let prevTickX = -1e9;
    allX.forEach((p, k) => {
      const isFirst = (k === 0);
      const isLast = (k === allX.length - 1);
      const xx = xOf(p.idx);
      if (isFirst || isLast || (p.idx % 3 === 0 && (xx - prevTickX) >= 58 && (lastX - xx) >= 64)) {
        if (seen.has(p.idx)) return;
        seen.add(p.idx);
        xTicks += `<text x="${xx.toFixed(1)}" y="${H - 12}" text-anchor="middle" font-size="11" fill="#637068">${esc(p.ym)}</text>`;
        prevTickX = xx;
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
      const aLabel = `Факт ${fmtYmRu(p.ym)}: ${p.kr.toFixed(2)}%`;
      return `<circle class="pt" tabindex="0" role="button" aria-label="${esc(aLabel)}" cx="${cx}" cy="${cy}" r="3.2" fill="#1e4d40" data-tip-kind="hist" data-ym="${esc(p.ym)}" data-val="${p.kr.toFixed(2)}"/>`;
    }).join("");

    const fcDots = fcPts.map((p) => {
      const cx = xOf(p.xIdx).toFixed(1);
      const cy = yOf(p.val).toFixed(1);
      const aLabel = `Прогноз ${fmtYmRu(p.label)}: ${p.val.toFixed(2)}%`;
      return `<circle class="pt" tabindex="0" role="button" aria-label="${esc(aLabel)}" cx="${cx}" cy="${cy}" r="4.6" fill="#fff" stroke="#b85d3b" stroke-width="2.2" data-tip-kind="fc" data-code="${esc(p.entry.horizon_code)}"/>`;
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

  function buildForecastRow(e, sepClass, activeCode) {
    const p = e.probs;
    const curKrTxt = fmtPct(state.report.current_kr);
    const sep = sepClass ? ` class="${sepClass}"` : "";
    const dirEx = e["dir3_ex22_19_26_%"] ?? e["dir3_19_26_%"];
    let dirText, dirTitle, maeText, maeTitle;
    if (e.is_calendar_assumption) {
      dirText = "мес. без засед.";
      dirTitle = `Календарное допущение: оценка по ${e.no_meeting_sample_n || "?"} историческим месяцам без заседания`;
      maeText = "—";
      maeTitle = "В этом месяце нет планового заседания ЦБ";
    } else if (e.calendar_carry_forward || e.calendar_no_meeting) {
      dirText = "нет засед.";
      dirTitle = e.calendar_carry_forward
        ? "Уровень перенесён с предыдущего месяца, т.к. планового заседания нет"
        : "В этом месяце нет планового заседания ЦБ";
      maeText = "—";
      maeTitle = "Риск изменения ставки в этом месяце только внеплановый";
    } else {
      dirText = `${dirEx.toFixed(1)}%`;
      dirTitle = `2019–2026 без весны 2022: ${dirEx.toFixed(1)}% · с учётом 2022: ${e["dir3_19_26_%"].toFixed(1)}% · 2024–2026: ${e["dir3_24_26_%"].toFixed(1)}%`;
      maeText = `${e.mae_ex22_pp.toFixed(2)} п.п.`;
      maeTitle = `Средняя ошибка (MAE): 2019–2026 без весны 2022 — ${e.mae_ex22_pp.toFixed(2)} п.п. · 2024–2026 — ${e.mae_24_26_pp.toFixed(2)} п.п.`;
    }
    const barTitle = e.model === "M1"
      ? "Вероятность решения ЦБ: снижение / пауза / повышение"
      : `Вероятность ставки ниже / равной / выше текущих ${curKrTxt}`;
    return `
      <tr${sep}>
        <td>${formatHorizonLabel(e, activeCode)}</td>
        <td class="num"><strong>${fmtPct(e.pred_kr)}</strong></td>
        <td class="num"><span class="badge ${shiftBadgeClass(e.shift_pp)}">${fmtSigned(e.shift_pp)}</span></td>
        <td>
          <div class="prob-bar" title="${esc(barTitle)}">
            <span class="prob-cut" style="width:${p.cut}%"></span>
            <span class="prob-hold" style="width:${p.hold}%"></span>
            <span class="prob-hike" style="width:${p.hike}%"></span>
          </div>
          <div class="prob-text">
            <span class="prob-item prob-item-cut"><span class="prob-ico" aria-hidden="true">▼</span>${p.cut.toFixed(1)}%</span>
            <span class="prob-item prob-item-hold"><span class="prob-ico-eq" aria-hidden="true">=</span>${p.hold.toFixed(1)}%</span>
            <span class="prob-item prob-item-hike"><span class="prob-ico" aria-hidden="true">▲</span>${p.hike.toFixed(1)}%</span>
          </div>
        </td>
        <td class="num" title="${esc(dirTitle)}">${esc(dirText)}</td>
        <td class="num" title="${esc(maeTitle)}">${esc(maeText)}</td>
      </tr>`;
  }

  function renderTable() {
    const r = state.report;
    const curKrTxt = fmtPct(r.current_kr);
    const { primary, extraLeads, activeCode } = splitEntries(r.entries);
    const theadHtml = `
      <thead>
        <tr>
          <th>Горизонт</th>
          <th class="num">Прогноз</th>
          <th class="num">Сдвиг</th>
          <th><span class="th-probs">Вероятность к ${esc(curKrTxt)} (<span class="prob-item-cut">▼</span> / <span class="prob-item-hold">=</span> / <span class="prob-item-hike">▲</span>)</span></th>
          <th class="num">Точность напр.</th>
          <th class="num">Ср. ошибка</th>
        </tr>
      </thead>`;
    const rows = primary.map((e, idx) => {
      const prev = idx > 0 ? primary[idx - 1] : null;
      const sep = prev && prev.model === "M1" && e.model !== "M1" ? "group-sep" : "";
      return buildForecastRow(e, sep, activeCode);
    }).join("");
    const extraHtml = extraLeads.length ? `
      <details class="extra-leads">
        <summary>Показать альтернативные варианты краткосрочной модели (3–30 дн.)</summary>
        <div class="table-wrap">
          <table>
            ${theadHtml}
            <tbody>${extraLeads.map((e) => buildForecastRow(e, "", activeCode)).join("")}</tbody>
          </table>
        </div>
      </details>` : "";
    const oodLine = r.m1_out_of_domain && r.days_to_meeting != null
      ? ` До ближайшего заседания ${r.days_to_meeting} дн. — применён 30-дн. вариант модели.`
      : "";

    return `
      <section class="card">
        <div class="card-head">
          <div>
            <h2>Таблица прогнозов</h2>
            <p class="card-sub">Точечный прогноз — сглаженная эконометрическая оценка с шагом 0.25 п.п. Для ближайшего заседания показаны вероятности решения ЦБ, для горизонтов 1–12 мес. — вероятность уровня ниже / равного / выше текущих ${esc(curKrTxt)}.</p>
          </div>
        </div>
        <div class="table-wrap">
          <table>
            ${theadHtml}
            <tbody>${rows}</tbody>
          </table>
        </div>
        ${extraHtml}
        <p class="card-sub" style="margin-top:10px">Точность направления и средняя ошибка рассчитаны на единой выборке 2019–2026 без шока весны 2022 г.; наведите на число для среза за 2024–2026 гг. В месяцах без планового заседания ставка переносится без изменения.${esc(oodLine)}</p>
      </section>`;
  }

  function buildRangeRow(e, sepClass, activeCode) {
    const sep = sepClass ? ` class="${sepClass}"` : "";
    const cells = e.ranges.map((rg) => {
      if (e.is_calendar_assumption) {
        return `
          <td class="range-cell">
            <strong>${fmtPct(rg.low_kr)}–${fmtPct(rg.high_kr)} <span class="range-rad">±${rg.radius_pp.toFixed(2)}</span></strong>
            <small title="Эмпирическое попадание на n=${e.no_meeting_sample_n || "?"} месяцах без заседания (без весны 2022: ${rg["accuracy_ex22_%"].toFixed(1)}% · 2024–2026: ${rg["accuracy_24_26_%"].toFixed(1)}%)">Попадание (мес. без засед.): <b>${rg["accuracy_ex22_%"].toFixed(1)}%</b></small>
          </td>`;
      }
      return `
        <td class="range-cell">
          <strong>${fmtPct(rg.low_kr)}–${fmtPct(rg.high_kr)} <span class="range-rad">±${rg.radius_pp.toFixed(2)}</span></strong>
          <small title="Вне выборки без весны 2022 (LOO): ${rg["accuracy_ex22_%"].toFixed(1)}% · 2024–2026 (каузально): ${rg["accuracy_24_26_%"].toFixed(1)}% · С учётом 2022: ${rg["accuracy_all_%"].toFixed(1)}%">Попадание: <b>${rg["accuracy_ex22_%"].toFixed(1)}%</b></small>
        </td>`;
    }).join("");
    return `
      <tr${sep}>
        <td>${formatHorizonLabel(e, activeCode)}<br><small style="color:var(--muted)">Точка: ${fmtPct(e.pred_kr)}</small></td>
        ${cells}
      </tr>`;
  }

  function renderRanges() {
    const { primary, extraLeads, activeCode } = splitEntries(state.report.entries);
    const theadHtml = `
      <thead>
        <tr>
          <th>Горизонт</th>
          <th>Узкий (~50%)</th>
          <th>Основной (~75%)</th>
          <th>Широкий (~90%)</th>
        </tr>
      </thead>`;
    const rows = primary.map((e, idx) => {
      const prev = idx > 0 ? primary[idx - 1] : null;
      const sep = prev && prev.model === "M1" && e.model !== "M1" ? "group-sep" : "";
      return buildRangeRow(e, sep, activeCode);
    }).join("");
    const extraHtml = extraLeads.length ? `
      <details class="extra-leads">
        <summary>Показать альтернативные варианты краткосрочной модели (3–30 дн.)</summary>
        <div class="table-wrap">
          <table>
            ${theadHtml}
            <tbody>${extraLeads.map((e) => buildRangeRow(e, "", activeCode)).join("")}</tbody>
          </table>
        </div>
      </details>` : "";

    return `
      <section class="card">
        <div class="card-head">
          <div>
            <h2>Диапазоны точности</h2>
            <p class="card-sub">Три вложенных коридора вокруг прогноза. Попадание оценено вне выборки (leave-one-out) по 2019–2026 без шока весны 2022 г.; наведите на процент для каузального среза за 2024–2026 гг.</p>
          </div>
        </div>
        <div class="table-wrap">
          <table>
            ${theadHtml}
            <tbody>${rows}</tbody>
          </table>
        </div>
        ${extraHtml}
      </section>`;
  }

  function buildBacktestSvgChart(rowsAsc) {
    if (!rowsAsc.length) {
      return '<p class="card-sub">Нет данных для построения графика.</p>';
    }
    let yMin = Math.min(...rowsAsc.map((r) => Math.min(r.pred_kr, r.actual_kr, r.main_low_kr)));
    let yMax = Math.max(...rowsAsc.map((r) => Math.max(r.pred_kr, r.actual_kr, r.main_high_kr)));
    yMin = Math.max(2, Math.floor((yMin - 0.8) / 2) * 2);
    yMax = Math.ceil((yMax + 0.8) / 2) * 2;

    const W = 900, H = 290;
    const pad = { l: 48, r: 22, t: 18, b: 36 };
    const n = rowsAsc.length;
    const xOf = (i) => pad.l + (n === 1 ? 0.5 : i / (n - 1)) * (W - pad.l - pad.r);
    const yOf = (v) => pad.t + ((yMax - v) / Math.max(yMax - yMin, 1)) * (H - pad.t - pad.b);

    const step = (yMax - yMin) > 12 ? 3 : 2;
    let gridSvg = "";
    for (let yv = yMin; yv <= yMax; yv += step) {
      const yy = yOf(yv).toFixed(1);
      gridSvg += `<line x1="${pad.l}" y1="${yy}" x2="${W - pad.r}" y2="${yy}" stroke="#e4e8e3" stroke-width="1"/>`;
      gridSvg += `<text x="${pad.l - 8}" y="${(Number(yy) + 4).toFixed(1)}" text-anchor="end" font-size="11" fill="#637068">${yv}%</text>`;
    }

    const tickEvery = Math.max(1, Math.ceil(n / 8));
    let xTicks = "";
    const lastX = xOf(n - 1);
    let prevTickX = -1e9;
    rowsAsc.forEach((r, i) => {
      const isFirst = (i === 0);
      const isLast = (i === n - 1);
      const xx = xOf(i);
      if (isFirst || isLast || (i % tickEvery === 0 && (xx - prevTickX) >= 58 && (lastX - xx) >= 64)) {
        const lbl = r.target.length === 10 ? r.target.slice(0, 7) : r.target;
        xTicks += `<text x="${xx.toFixed(1)}" y="${H - 12}" text-anchor="middle" font-size="11" fill="#637068">${esc(lbl)}</text>`;
        prevTickX = xx;
      }
    });

    const upper = rowsAsc.map((r, i) => `${xOf(i).toFixed(1)},${yOf(r.main_high_kr).toFixed(1)}`).join(" ");
    const lower = [...rowsAsc].reverse().map((r, ri) => `${xOf(n - 1 - ri).toFixed(1)},${yOf(r.main_low_kr).toFixed(1)}`).join(" ");
    const bandSvg = `<polygon points="${upper} ${lower}" fill="rgba(30,77,64,0.13)" stroke="none"/>`;
    const actPath = rowsAsc.map((r, i) => `${i === 0 ? "M" : "L"}${xOf(i).toFixed(1)},${yOf(r.actual_kr).toFixed(1)}`).join(" ");
    const predPath = rowsAsc.map((r, i) => `${i === 0 ? "M" : "L"}${xOf(i).toFixed(1)},${yOf(r.pred_kr).toFixed(1)}`).join(" ");

    const dots = rowsAsc.map((r, i) => {
      const cx = xOf(i).toFixed(1);
      const cyAct = yOf(r.actual_kr).toFixed(1);
      const cyPred = yOf(r.pred_kr).toFixed(1);
      const lbl = `${fmtDateOrYm(r.target)}: прогноз ${fmtPct(r.pred_kr)}, факт ${fmtPct(r.actual_kr)}`;
      return `
        <circle class="pt" tabindex="0" role="button" aria-label="${esc(lbl)}" cx="${cx}" cy="${cyAct}" r="3.4" fill="#1e4d40"
          data-tip-kind="bt" data-bt-target="${esc(fmtDateOrYm(r.target))}" data-bt-asof="${esc(fmtDateOrYm(r.as_of))}"
          data-bt-pred="${r.pred_kr.toFixed(2)}" data-bt-act="${r.actual_kr.toFixed(2)}"
          data-bt-err="${fmtSigned(r.error_pp)}" data-bt-band="${r.in_main_band ? "1" : "0"}"
          data-bt-dir="${r.dir_hit ? "1" : "0"}" data-bt-shock="${r.is_shock22 ? "1" : "0"}"/>
        <circle class="pt" tabindex="-1" cx="${cx}" cy="${cyPred}" r="3.6" fill="#fff" stroke="#b85d3b" stroke-width="1.8"
          data-tip-kind="bt" data-bt-target="${esc(fmtDateOrYm(r.target))}" data-bt-asof="${esc(fmtDateOrYm(r.as_of))}"
          data-bt-pred="${r.pred_kr.toFixed(2)}" data-bt-act="${r.actual_kr.toFixed(2)}"
          data-bt-err="${fmtSigned(r.error_pp)}" data-bt-band="${r.in_main_band ? "1" : "0"}"
          data-bt-dir="${r.dir_hit ? "1" : "0"}" data-bt-shock="${r.is_shock22 ? "1" : "0"}"/>`;
    }).join("");

    return `
      <svg class="chart-svg" viewBox="0 0 ${W} ${H}" aria-label="Сравнение прогнозов модели и факта ЦБ">
        ${gridSvg}
        ${bandSvg}
        <path d="${actPath}" fill="none" stroke="#1e4d40" stroke-width="2.4" stroke-linejoin="round"/>
        <path d="${predPath}" fill="none" stroke="#b85d3b" stroke-width="2.1" stroke-dasharray="5 4" stroke-linejoin="round"/>
        ${dots}
        ${xTicks}
      </svg>`;
  }

  function formatJournalHorizon(p) {
    if (p.kind === "meeting") {
      return `<strong>Ближ. заседание</strong> · ${esc(fmtRuDate(p.target))}`;
    }
    const m = (p.horizon_code || "").match(/^M[23]_(\d+)m$/);
    const monthsTxt = m ? `+${m[1]} мес.` : p.horizon_code;
    let tag = "";
    if (p.calendar_carry_forward) tag = `<span class="muted-tag">перенос</span>`;
    else if (p.has_meeting === false) tag = `<span class="muted-tag">нет заседания</span>`;
    else if (p.anchored_to_m1) tag = `<span class="muted-tag">= ближ. засед.</span>`;
    return `<strong>${esc(monthsTxt)}</strong> · ${esc(fmtYmRu(p.target))}${tag}`;
  }

  function renderHistoryTab() {
    const h = state.history;
    const bt = state.backtest;

    // --- Section 1: Live published forecast journal ---
    let journalHtml = "";
    if (!h || !h.summary) {
      journalHtml = `
        <section class="card">
          <div class="card-head">
            <div>
              <h2>Журнал опубликованных прогнозов</h2>
              <p class="card-sub">Каждый запуск сохраняет прогноз и автоматически сверяет его с фактом ЦБ после наступления даты.</p>
            </div>
          </div>
          <div class="hist-empty">Журнал ещё не сформирован — он появится автоматически после ближайшего обновления (пн, ср, пт в 09:47 МСК).</div>
        </section>`;
    } else {
      const s = h.summary;
      const st = s.unique_targets_resolved?.count > 0 ? s.unique_targets_resolved : s.overall_resolved;
      const kpiResolvedSub = st && st.count > 0
        ? `<span>Ср. ошибка: <strong>${st.mae_pp.toFixed(2)} п.п.</strong></span><span>В коридоре: <strong>${st["in_main_band_%"].toFixed(1)}%</strong> · Напр.: <strong>${st["dir_hit_%"].toFixed(1)}%</strong></span>`
        : `<span>Первая проверка после <strong>${esc(fmtRuDate(s.next_due_date))}</strong></span><span>Сверка происходит автоматически</span>`;

      const flatRows = [];
      (h.snapshots || []).forEach((snap) => {
        (snap.predictions || []).forEach((p) => {
          flatRows.push({ snap, p });
        });
      });
      const filtered = flatRows.filter(({ p }) => {
        if (state.histFilter === "meeting") return p.kind === "meeting";
        if (state.histFilter === "key_months") return ["M2_3m", "M2_6m", "M3_12m"].includes(p.horizon_code);
        if (state.histFilter === "resolved") return p.status === "resolved";
        return true;
      });

      const tbodyHtml = filtered.length
        ? filtered.map(({ snap, p }) => {
          const isRes = p.status === "resolved";
          const factCell = isRes
            ? `<strong>${fmtPct(p.actual_kr)}</strong><br><small style="color:var(--muted)">ошибка ${fmtSigned(p.error_pp)} п.п.</small>`
            : `<span style="color:var(--muted)">—</span>`;
          let statusCell = "";
          if (!isRes) {
            statusCell = `<span class="badge badge-hold">Ожидает ${esc(fmtDateOrYm(p.target))}</span>`;
          } else if (p.in_main_band && p.dir_hit) {
            statusCell = `<span class="badge badge-ok">В коридоре · Напр. ✓</span>`;
          } else if (p.in_main_band) {
            statusCell = `<span class="badge badge-ok">В коридоре</span>`;
          } else if (p.dir_hit) {
            statusCell = `<span class="badge badge-warn">Напр. ✓ · вне коридора</span>`;
          } else {
            statusCell = `<span class="badge badge-miss">Отклонение</span>`;
          }
          return `
            <tr>
              <td class="num">${esc(fmtRuDate(snap.data_as_of))}</td>
              <td>${formatJournalHorizon(p)}</td>
              <td class="num">${fmtPct(snap.current_kr)}</td>
              <td class="num"><strong>${fmtPct(p.pred_kr)}</strong><br><small style="color:var(--muted)">${fmtPct(p.main_low_kr)}–${fmtPct(p.main_high_kr)}</small></td>
              <td class="num">${factCell}</td>
              <td>${statusCell}</td>
            </tr>`;
        }).join("")
        : `<tr><td colspan="6" style="text-align:center;color:var(--muted);padding:20px">${state.histFilter === "resolved" ? "Исполненных прогнозов пока нет — первая проверка после наступления ближайшего горизонта." : "Нет записей для выбранного фильтра."}</td></tr>`;

      const fBtn = (id, label) => `<button type="button" class="seg-btn ${state.histFilter === id ? "active" : ""}" data-hist-filter="${id}">${label}</button>`;
      journalHtml = `
        <section class="kpi-grid">
          <article class="kpi-card">
            <div class="kpi-top"><span class="kpi-label">Сохранено снимков</span></div>
            <div class="kpi-value"><span class="kpi-num">${s.snapshots_count}</span></div>
            <div class="kpi-foot">
              <span>Первый снимок: <strong>${esc(fmtRuDate(s.first_snapshot_date))}</strong></span>
              <span>Пополнение: пн, ср, пт в 09:47 МСК</span>
            </div>
          </article>
          <article class="kpi-card">
            <div class="kpi-top"><span class="kpi-label">Исполнилось прогнозов</span></div>
            <div class="kpi-value"><span class="kpi-num">${s.resolved_predictions}</span></div>
            <div class="kpi-foot">${kpiResolvedSub}</div>
          </article>
          <article class="kpi-card">
            <div class="kpi-top"><span class="kpi-label">Ожидают проверки</span></div>
            <div class="kpi-value"><span class="kpi-num">${s.pending_predictions}</span></div>
            <div class="kpi-foot">
              <span>Ближайшая дата: <strong>${esc(fmtRuDate(s.next_due_date))}</strong></span>
              <span>Сверка по официальной КС cbr.ru</span>
            </div>
          </article>
        </section>

        <section class="card">
          <div class="card-head">
            <div>
              <h2>Журнал опубликованных прогнозов (в реальном времени)</h2>
              <p class="card-sub">Зафиксированные прогнозы не переписываются задним числом: после даты заседания или конца месяца автоматически подставляется факт ЦБ.</p>
            </div>
            <div class="seg-controls">
              ${fBtn("all", "Все")}
              ${fBtn("meeting", "Ближ. заседание")}
              ${fBtn("key_months", "+3 / +6 / +12 мес.")}
              ${fBtn("resolved", "Исполненные")}
            </div>
          </div>
          <div class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th class="num">Дата снимка</th>
                  <th>Горизонт и цель</th>
                  <th class="num">Ставка до</th>
                  <th class="num">Прогноз (коридор)</th>
                  <th class="num">Факт ЦБ</th>
                  <th>Итог</th>
                </tr>
              </thead>
              <tbody>${tbodyHtml}</tbody>
            </table>
          </div>
        </section>`;
    }

    // --- Section 2: Walk-Forward historical verification (2019–2026) ---
    let btHtml = "";
    if (!bt || !bt.horizons) {
      btHtml = `
        <section class="card">
          <div class="card-head">
            <div>
              <h2>Проверка на реальных заседаниях 2019–2026</h2>
              <p class="card-sub">Загрузка исторической проверки…</p>
            </div>
          </div>
        </section>`;
    } else {
      const hObj = bt.horizons[state.btHorizon] || bt.horizons.M1_7d || Object.values(bt.horizons)[0];
      const allRows = hObj?.rows || [];
      const rowsDesc = state.btPeriod === "24_26"
        ? allRows.filter((r) => r.target >= "2024-01")
        : allRows;
      const rowsAsc = [...rowsDesc].reverse();
      const nonShock = rowsDesc.filter((r) => !r.is_shock22);
      const ns = nonShock.length ? nonShock : rowsDesc;
      const maeEx = ns.length ? ns.reduce((acc, r) => acc + r.abs_error_pp, 0) / ns.length : 0;
      const dirPct = ns.length ? 100 * ns.filter((r) => r.dir_hit).length / ns.length : 0;
      const bandPct = ns.length ? 100 * ns.filter((r) => r.in_main_band).length / ns.length : 0;

      const hBtn = (code, lbl) => `<button type="button" class="seg-btn ${state.btHorizon === code ? "active" : ""}" data-bt-horizon="${code}">${lbl}</button>`;
      const pBtn = (code, lbl) => `<button type="button" class="seg-btn ${state.btPeriod === code ? "active" : ""}" data-bt-period="${code}">${lbl}</button>`;

      const btTbody = rowsDesc.map((r) => {
        const shockTag = r.is_shock22 ? `<span class="muted-tag">шок 2022</span>` : "";
        let badge = "";
        if (r.in_main_band && r.dir_hit) badge = `<span class="badge badge-ok">В коридоре · Напр. ✓</span>`;
        else if (r.in_main_band) badge = `<span class="badge badge-ok">В коридоре</span>`;
        else if (r.dir_hit) badge = `<span class="badge badge-warn">Напр. ✓</span>`;
        else badge = `<span class="badge badge-miss">Мимо</span>`;
        return `
          <tr>
            <td><strong>${esc(fmtDateOrYm(r.target))}</strong>${shockTag}</td>
            <td class="num">${esc(fmtDateOrYm(r.as_of))}</td>
            <td class="num">${fmtPct(r.kr_before)}</td>
            <td class="num"><strong>${fmtPct(r.pred_kr)}</strong></td>
            <td class="num"><strong>${fmtPct(r.actual_kr)}</strong></td>
            <td class="num">${fmtSigned(r.error_pp)} п.п.</td>
            <td>${badge}</td>
          </tr>`;
      }).join("");

      btHtml = `
        <section class="card">
          <div class="card-head">
            <div>
              <h2>Проверка на реальных заседаниях 2019–2026 (Walk-Forward)</h2>
              <p class="card-sub">Отдельно от живого журнала выше: на каждую историческую дату модель обучалась строго на данных до неё. Сплошная — факт ЦБ, пунктир — прогноз, полоса — рабочий коридор (~75%).</p>
            </div>
            <div class="seg-controls">
              ${hBtn("M1_7d", "За 7 дн.")}
              ${hBtn("M2_3m", "+3 мес.")}
              ${hBtn("M2_6m", "+6 мес.")}
              ${hBtn("M3_12m", "+12 мес.")}
            </div>
          </div>
          <div class="seg-controls" style="margin-bottom:12px">
            ${pBtn("24_26", "2024–2026")}
            ${pBtn("all", "Весь 2019–2026")}
          </div>
          <div class="bt-summary">
            <div class="bt-stat"><span>Наблюдений</span><strong>${rowsDesc.length}</strong></div>
            <div class="bt-stat"><span>Ср. ошибка (без 2022)</span><strong>${maeEx.toFixed(2)} п.п.</strong></div>
            <div class="bt-stat"><span>Точность напр. (без 2022)</span><strong>${dirPct.toFixed(1)}%</strong></div>
            <div class="bt-stat"><span>В осн. коридоре (без 2022)</span><strong>${bandPct.toFixed(1)}%</strong></div>
          </div>
          <div class="chart-wrap" id="chart-wrap">${buildBacktestSvgChart(rowsAsc)}</div>
          <div class="table-wrap" style="margin-top:14px">
            <table>
              <thead>
                <tr>
                  <th>Дата цели</th>
                  <th class="num">Дата прогноза</th>
                  <th class="num">Ставка до</th>
                  <th class="num">Прогноз</th>
                  <th class="num">Факт ЦБ</th>
                  <th class="num">Ошибка</th>
                  <th>Итог</th>
                </tr>
              </thead>
              <tbody>${btTbody}</tbody>
            </table>
          </div>
        </section>`;
    }

    return journalHtml + btHtml;
  }

  function renderSources() {
    const r = state.report;
    const rows = (r.sources || []).map((s) => {
      const cls = s.status === "ok" ? "badge-ok" : (s.status === "offline" ? "badge-hold" : "badge-warn");
      const lbl = s.status === "ok" ? "OK" : (s.status === "offline" ? "КЭШ" : "РЕЗЕРВ");
      return `
        <tr title="${esc(s.detail || "")}">
          <td><strong>${esc(s.name)}</strong></td>
          <td><code>${esc(s.provider)}</code></td>
          <td><span class="badge ${cls}">${lbl}</span></td>
          <td class="num">${esc(fmtDateOrYm(s.last_date))}</td>
        </tr>`;
    }).join("");

    return `
      <section class="card">
        <div class="card-head">
          <div>
            <h2>Официальные источники данных</h2>
            <p class="card-sub">Используются только официальные данные cbr.ru и iss.moex.com (включая нефть Brent через фьючерс BR).</p>
          </div>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Источник</th>
                <th>Площадка</th>
                <th>Статус</th>
                <th class="num">Актуальность</th>
              </tr>
            </thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </section>

      <section class="card">
        <div class="card-head">
          <h2>Методика и ограничения</h2>
        </div>
        <div class="note-grid">
          <div class="note-box">
            <h3>Как работает модель v4</h3>
            <ul>
              <li><strong>Ближайшее заседание (модели на 3–30 дн. до решения):</strong> оценивает решение по рыночной кривой ОФЗ, ставкам денежного рынка и индексу гособлигаций (${esc(r.sample_coverage.model1)}).</li>
              <li><strong>Среднесрочный горизонт (1–6 мес.):</strong> сочетает правило денежно-кредитной политики с макроиндикаторами, ограничивает шоковую инерцию после резких скачков ставки и плавно стыкуется с долгосрочным прогнозом (${esc(r.sample_coverage.model2)}).</li>
              <li><strong>Долгосрочный горизонт (9–12 мес.):</strong> опирается на долгосрочное равновесие, опережающие сигналы разворота (наклон кривой ОФЗ, 3-месячные импульсы инфляции и кредита, высокая реальная ставка) и каузальную калибровку амплитуды со сглаживанием всей кривой.</li>
            </ul>
          </div>
          <div class="note-box">
            <h3>Роль ИИ и ограничения</h3>
            <ul>
              <li><strong>Числовой прогноз без ИИ:</strong> все цифры и коридоры точности рассчитываются детерминированной эконометрикой и не меняются языковой моделью.</li>
              <li><strong>Анализ риторики ЦБ:</strong> ИИ работает отдельным слоем поверх готового расчёта — читает пресс-релизы и резюме ЦБ, выделяет тональность и сценарии.</li>
              <li><strong>Ограничения:</strong> модель не оценивает надёжно риск внеплановых экстренных решений, а официальная макростатистика (инфляция, кредиты, денежная масса) публикуется с лагом 10–20 дней.</li>
            </ul>
          </div>
        </div>
      </section>`;
  }

  function bindChartTooltip() {
    if (chartTooltipCleanup) {
      chartTooltipCleanup();
      chartTooltipCleanup = null;
    }
    const tip = document.getElementById("chart-tooltip");
    const wrap = document.getElementById("chart-wrap");
    if (!tip || !wrap) return;
    let pinnedEl = null;

    function buildTipHtml(el) {
      const kind = el.getAttribute("data-tip-kind");
      if (kind === "hist") {
        return `<strong>Факт ${esc(el.getAttribute("data-ym"))}</strong><br>Ключевая ставка: <b>${esc(el.getAttribute("data-val"))}%</b>`;
      }
      if (kind === "bt") {
        const bOk = el.getAttribute("data-bt-band") === "1" ? "в коридоре ✓" : "вне коридора";
        const dOk = el.getAttribute("data-bt-dir") === "1" ? "направление ✓" : "направление ✗";
        const sh = el.getAttribute("data-bt-shock") === "1" ? "<br><i>Шок весны 2022 г.</i>" : "";
        return `
          <strong>${esc(el.getAttribute("data-bt-target"))}</strong> (прогноз ${esc(el.getAttribute("data-bt-asof"))})<br>
          Прогноз: <b>${esc(el.getAttribute("data-bt-pred"))}%</b> · Факт: <b>${esc(el.getAttribute("data-bt-act"))}%</b><br>
          Ошибка: <b>${esc(el.getAttribute("data-bt-err"))} п.п.</b> · ${bOk}, ${dOk}${sh}`;
      }
      const e = findEntry(el.getAttribute("data-code"));
      if (!e) return "";
      const p = e.probs;
      return `
        <strong>Прогноз · ${esc(fmtYmRu(e.target))}</strong><br>
        Ставка: <b>${fmtPct(e.pred_kr)}</b> (${fmtSigned(e.shift_pp)} п.п.)<br>
        <span style="color:#7cb7f0">▼ ${p.cut.toFixed(1)}%</span> · <span style="color:#c8d0cb">= ${p.hold.toFixed(1)}%</span> · <span style="color:#f09a7a">▲ ${p.hike.toFixed(1)}%</span><br>
        Узкий: ${fmtPct(e.ranges[0].low_kr)}–${fmtPct(e.ranges[0].high_kr)}<br>
        Основной: ${fmtPct(e.ranges[1].low_kr)}–${fmtPct(e.ranges[1].high_kr)}<br>
        Широкий: ${fmtPct(e.ranges[2].low_kr)}–${fmtPct(e.ranges[2].high_kr)}`;
    }

    function placeTip(x, y) {
      const pad = 14;
      let left = x + pad;
      let top = y + pad;
      if (left + 260 > window.innerWidth) left = Math.max(8, x - 270);
      if (top + 150 > window.innerHeight) top = Math.max(8, y - 140);
      tip.style.left = left + "px";
      tip.style.top = top + "px";
    }

    function showForEl(el, ev) {
      const html = buildTipHtml(el);
      if (!html) return;
      tip.innerHTML = html;
      tip.hidden = false;
      if (ev && typeof ev.clientX === "number" && (ev.clientX !== 0 || ev.clientY !== 0)) {
        placeTip(ev.clientX, ev.clientY);
      } else {
        const rect = el.getBoundingClientRect();
        placeTip(rect.left + rect.width / 2, rect.top);
      }
    }

    function hideTip() {
      tip.hidden = true;
      pinnedEl = null;
    }

    wrap.querySelectorAll(".pt").forEach((el) => {
      el.addEventListener("mouseenter", (ev) => showForEl(el, ev));
      el.addEventListener("mousemove", (ev) => placeTip(ev.clientX, ev.clientY));
      el.addEventListener("mouseleave", () => { if (pinnedEl !== el) hideTip(); });
      el.addEventListener("focus", () => showForEl(el, null));
      el.addEventListener("blur", () => { if (pinnedEl !== el) hideTip(); });
      el.addEventListener("click", (ev) => {
        ev.stopPropagation();
        if (pinnedEl === el && !tip.hidden) {
          hideTip();
        } else {
          pinnedEl = el;
          showForEl(el, ev);
        }
      });
    });

    const onKey = (ev) => { if (ev.key === "Escape") hideTip(); };
    const onDocClick = (ev) => { if (!wrap.contains(ev.target)) hideTip(); };
    document.addEventListener("keydown", onKey);
    document.addEventListener("click", onDocClick);
    chartTooltipCleanup = () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("click", onDocClick);
      tip.hidden = true;
    };
  }

  function render() {
    if (!state.report) return;
    if (chartTooltipCleanup) {
      chartTooltipCleanup();
      chartTooltipCleanup = null;
    }
    renderSidebarMeta();
    const content = document.getElementById("content");
    if (state.view === "overview") content.innerHTML = renderOverview();
    else if (state.view === "ai") content.innerHTML = renderAiTab();
    else if (state.view === "table") content.innerHTML = renderTable();
    else if (state.view === "ranges") content.innerHTML = renderRanges();
    else if (state.view === "history") content.innerHTML = renderHistoryTab();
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
    } else if (state.view === "history") {
      content.querySelectorAll("[data-hist-filter]").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.histFilter = btn.getAttribute("data-hist-filter");
          render();
        });
      });
      content.querySelectorAll("[data-bt-horizon]").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.btHorizon = btn.getAttribute("data-bt-horizon");
          render();
        });
      });
      content.querySelectorAll("[data-bt-period]").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.btPeriod = btn.getAttribute("data-bt-period");
          render();
        });
      });
      bindChartTooltip();
    }
  }

  async function fetchJsonWithTimeout(url, timeoutMs = 15000) {
    const hasAbort = typeof AbortController !== "undefined";
    const ctrl = hasAbort ? new AbortController() : null;
    const timer = hasAbort ? setTimeout(() => ctrl.abort(), timeoutMs) : null;
    try {
      const resp = await fetch(url, { cache: "no-store", signal: ctrl ? ctrl.signal : undefined });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      return await resp.json();
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  async function loadReport(isManual) {
    const seq = ++loadSeq;
    const btn = document.getElementById("btn-refresh");
    if (btn) btn.disabled = true;
    const ts = Date.now();
    const aiPromise = fetchJsonWithTimeout(`./data/ai_commentary.json?t=${ts}`, 15000)
      .then((data) => ({ ok: true, data }))
      .catch(() => ({ ok: false, data: null }));
    const histPromise = fetchJsonWithTimeout(`./data/forecast_history.json?t=${ts}`, 15000)
      .then((data) => ({ ok: true, data }))
      .catch(() => ({ ok: false, data: null }));
    const btPromise = fetchJsonWithTimeout(`./data/backtest_history.json?t=${ts}`, 15000)
      .then((data) => ({ ok: true, data }))
      .catch(() => ({ ok: false, data: null }));

    try {
      const repData = await fetchJsonWithTimeout(`./data/forecast_report.json?t=${ts}`, 15000);
      if (seq !== loadSeq) return;
      state.report = repData;
      render();
      if (isManual) {
        showBanner(`Данные перечитаны с сервера: актуальность ${fmtRuDate(state.report.data_as_of)}, расчёт ${fmtUtcToMsk(state.report.generated_at_utc)}.`, "ok");
      } else if (state.report.mode === "offline") {
        showBanner("Отчёт сформирован в оффлайн-режиме (локальный кэш). После включения GitHub Actions данные будут обновляться по расписанию.", "warn");
      } else {
        showBanner("", "");
      }

      histPromise.then((out) => {
        if (seq !== loadSeq) return;
        if (out.ok) {
          state.history = out.data;
          if (state.view === "history") render();
        }
      });
      btPromise.then((out) => {
        if (seq !== loadSeq) return;
        if (out.ok) {
          state.backtest = out.data;
          if (state.view === "history") render();
        }
      });

      const aiOutcome = await aiPromise;
      if (seq !== loadSeq) return;
      if (aiOutcome.ok) {
        state.ai = aiOutcome.data;
        render();
      } else if (!state.ai) {
        state.ai = null;
      }
    } catch (err) {
      if (seq !== loadSeq) return;
      if (state.report) {
        showBanner(`Не удалось обновить данные (${err.name === "AbortError" ? "таймаут" : err.message}) — показан предыдущий успешно загруженный отчёт.`, "warn");
      } else {
        const content = document.getElementById("content");
        const fileHint = window.location.protocol === "file:"
          ? "Вы открыли файл напрямую через file:// — браузер блокирует fetch(). Опубликуйте папку на GitHub Pages или запустите локально: <code>python -m http.server 8080</code>."
          : `Не удалось загрузить отчёт (${esc(err.name === "AbortError" ? "таймаут" : err.message)}).`;
        content.innerHTML = `<div class="card empty-state">${fileHint}</div>`;
        showBanner("Ошибка загрузки отчёта.", "warn");
      }
    } finally {
      if (seq === loadSeq && btn) btn.disabled = false;
    }
  }

  document.querySelectorAll("#nav .tab").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.getAttribute("data-view")));
  });

  document.getElementById("btn-refresh")?.addEventListener("click", () => loadReport(true));
  setupActionsLink();
  loadReport(false);
})();
