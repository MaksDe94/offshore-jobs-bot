# Бот вакансий → Telegram

Каждые 30 минут проверяет сайты и присылает в Telegram новые вакансии **офшорного флота**
(Chief Engineer, Technical Superintendent и др.) с зарплатой, датой посадки и контрактом, если они указаны.

**Источники:** LinkedIn, jobatsea.online, seajobs.ru, crew.sea-man.org,
ukrcrewing.com.ua, martide.com, seacareer.com, iPS Powerful People, BSM, North Star Shipping (ERRV),
Columbia Shipmanagement, Bourbon, DOF, POSH, OSM Thome, crewell.net,
OJ Crew, Orca Crew,
Telegram-каналы Only Offshore, Job at Sea (Offshore), Alpha Crew, CV Crew, SVS Marine, Job for Seamen,
Help Seafarers, eCrewing.

**Не подключаются** (закрыты от ботов): maritime-zone.com, WRS (их вакансии
обычно дублируются на jobatsea).

**Отключён:** maritime-union.com — контору видно только после регистрации.

Диагностика сайта: вкладка Actions → «Диагностика сайтов» → Run workflow → указать адрес.

## Быстрый режим на своём сервере (VPS) — рекомендуется

Проверка каждые 5 минут и мгновенные команды в Telegram.

1. Купи VPS с **Ubuntu 22.04/24.04** (достаточно 1 CPU / 1 ГБ RAM: Hetzner CX22, DigitalOcean и т.п.).
2. Открой консоль сервера (в панели хостинга кнопка «Console» или по SSH) и вставь:
   ```bash
   curl -fsSL https://raw.githubusercontent.com/MaksDe94/offshore-jobs-bot/main/install.sh | bash
   ```
3. Вставь токен бота, когда скрипт спросит. Через минуту в Telegram придёт «🟢 Бот запущен на сервере».

Команды в Telegram: `/search`, `/last 5`, `/list`, `/add Chief Officer`, `/remove Chief Officer`,
`/pause`, `/resume`, `/status`. Сервер раз в час сам подтягивает обновления из этого репозитория.

Полезное на сервере: `journalctl -u jobbot -f` — логи, `systemctl restart jobbot` — перезапуск,
повторный запуск `install.sh` — обновление. Токен хранится в `/etc/jobbot.env`.

После запуска сервера расписание в GitHub Actions нужно выключить, иначе вакансии будут приходить дважды.

## Бесплатный режим (GitHub Actions)

### Настройка (≈10 минут)

### 1. Создать бота в Telegram
1. Напиши [@BotFather](https://t.me/BotFather) → `/newbot` → придумай имя.
2. Он пришлёт **токен** вида `123456:ABC-...`. Сохрани его.
3. Напиши своему новому боту любое сообщение (например, `/start`). Без этого бот не сможет тебе писать.
4. Узнай свой **chat_id**: напиши [@userinfobot](https://t.me/userinfobot), он ответит числом `Id`.

### 2. Залить код на GitHub
1. Зарегистрируйся на github.com (если нет аккаунта).
2. Создай новый репозиторий (**New repository**), можно **Private**.
3. Загрузи туда все файлы из этой папки (**Add file → Upload files**), включая папку `.github/workflows`.
   Папку `.github` проще загрузить через GitHub Desktop или командой `git push`. Через браузер можно создать файл вручную: **Add file → Create new file**, имя `.github/workflows/check-jobs.yml`, и вставить содержимое.

### 3. Добавить секреты
Репозиторий → **Settings → Secrets and variables → Actions → New repository secret**:
- `TELEGRAM_TOKEN` — токен от BotFather
- `TELEGRAM_CHAT_ID` — необязательно: бот сам запомнит чат, если перед первым запуском нажать Start у бота

### 4. Запустить
Вкладка **Actions** → «Поиск вакансий» → **Run workflow**. Через минуту в Telegram придут вакансии. Дальше бот будет проверять сам каждые 30 минут и присылать только новые.

## Как менять поиск
Отредактируй `config.yaml` прямо на GitHub (иконка карандаша):
- `keywords` — какие должности ловить;
- `exclude` — что отбрасывать;
- `linkedin.queries` / `locations` — запросы для LinkedIn;
- `sites` — список сайтов. Можно добавить любой сайт: укажи страницу со списком вакансий.

## Проверка на своём компьютере (по желанию)
```bash
pip install -r requirements.txt
python bot.py --dry-run          # покажет, что нашёл, ничего не отправит
TELEGRAM_TOKEN=... TELEGRAM_CHAT_ID=... python bot.py --test   # тестовое сообщение
```

## Ограничения
- **LinkedIn** не любит автоматические запросы. Иногда он будет отвечать ошибкой 429/999, и в этот раз вакансий с LinkedIn не будет. Плюс правила LinkedIn формально запрещают автоматический сбор. Запасной вариант без риска: включи на LinkedIn «Job alerts» на email.
- Для jobatsea и maritime-zone бот не знает точную разметку страниц. Он берёт ссылки, в тексте которых есть ключевые слова. Если в логах Actions видно «подходящих ссылок не найдено», значит сайт подгружает вакансии через JavaScript или вакансии лежат на другой странице. Тогда пришли мне ссылку на страницу со списком вакансий, и я доработаю парсер.
- GitHub может отложить запуск по расписанию на 5–15 минут, это нормально.
