# Прогноз ключевой ставки Банка России v4 (GitHub Pages + GitHub Actions)

Полностью автономная статическая система прогнозирования ключевой ставки ЦБ РФ (`v4`):
- **Числовой прогноз без ИИ**, **без аналитиков** и **без зарубежных API** (только `cbr.ru` и `iss.moex.com`, включая нефть Brent через фьючерс `BR` на МосБирже).
- **ИИ-слой аналитики и риторики ЦБ** (`scripts/ai_analyst.py` через Google Gemini API по секрету `GEMINI_API_KEY`) работает отдельно поверх готовых цифр v4 и не меняет прогноз.
- **Чистая стандартная библиотека Python** (не требует `pip install`).
- **Обновление по расписанию** в GitHub Actions (пн, ср, пт в 09:47 МСК, резерв 10:17 МСК) + ручной запуск `Run workflow`.
- **Чистый статический сайт** (`index.html`, `interface.css`, `app.js`, `data/forecast_report.json`, `data/ai_commentary.json`, `data/forecast_history.json`, `data/backtest_history.json`).
- **Журнал прогнозов и автосверка с фактом** (`data/forecast_history.json` сохраняет каждый опубликованный прогноз и автоматически сверяет его с решением ЦБ после наступления даты; `data/backtest_history.json` хранит вневыборочную проверку Walk-Forward за 2019–2026 гг.).

---

## Быстрая настройка (3 минуты)

### Шаг 1. Создайте пустой репозиторий на GitHub
1. Откройте [github.com/new](https://github.com/new).
2. Укажите имя, например `cbr-rate-forecast`, выберите **Public** (для бесплатного GitHub Pages).
3. Не добавляйте README/LICENSE/`.gitignore` — создайте пустой репозиторий.

### Шаг 2. Загрузите содержимое этой папки (`cbr_pages/`) в репозиторий
В PowerShell из корня папки `cbr_pages/`:
```powershell
cd C:\Users\Lenovo\workspace\project\512bd45000714c759657c51e9777875e\cbr_pages
git init
git branch -M main
git add .
git commit -m "Initial CBR key rate forecast v4"
git remote add origin https://github.com/<ВАШ_ЛОГИН>/cbr-rate-forecast.git
git push -u origin main
```

### Шаг 3. Включите GitHub Pages и права Actions
1. В репозитории откройте **Settings → Pages**:
   - Source: `Deploy from a branch`
   - Branch: `main` / `/ (root)` → **Save**.
2. Откройте **Settings → Actions → General → Workflow permissions**:
   - Выберите **Read and write permissions** → **Save**.

### Шаг 4. Проверьте доступ раннеров GitHub к `cbr.ru` (30 секунд)
1. Перейдите во вкладку **Actions → Check CBR & MOEX Access → Run workflow**.
2. Откройте лог выполнения и посмотрите строку `VERDICT:`:
   - **`ALL OK`** — отлично! Запустите `Update Key Rate Forecast → Run workflow`, и дальше сайт будет обновляться автоматически каждый пн, ср, пт в 09:47 МСК (резерв 10:17 МСК).
   - **`BLOCKED`** — зарубежные IP Azure/GitHub блокируются на стороне `cbr.ru`. Сайт на GitHub Pages остаётся тем же, просто переключаетесь на **План Б**: запускаете `python scripts/update_forecast.py` локально (Планировщик задач Windows) или на дешёвом российском VPS и делаете `git push` обновлённых `data/forecast_report.json` и `data/live_cache.json.gz`.

---

## Локальный запуск и проверка

```powershell
# Живое обновление данных + пересчёт прогноза
python scripts/update_forecast.py

# Оффлайн-проверка на архиве без сети
python scripts/update_forecast.py --offline --as-of 2026-12-22

# Открыть сайт локально
python -m http.server 8080
# затем перейдите на http://localhost:8080
```
