"""Постоянно работающий бот для VPS.

- каждые CHECK_MINUTES минут (по умолчанию 5) проверяет сайты и шлёт новые вакансии;
- LinkedIn — реже (раз в LINKEDIN_MINUTES, по умолчанию 30), чтобы его не блокировали;
- сразу отвечает на команды в Telegram: /search, /last, /add, /remove, /list, /pause, /resume, /status,
  /saved, /applied, /minsalary; под каждой вакансией кнопки ⭐ / ✉️ / 🚫;
- раз в час подтягивает обновления кода из GitHub и перезапускается, если они есть.

Запуск: TELEGRAM_TOKEN=... DATA_DIR=/opt/jobbot/data python server.py
"""
import contextlib
import html
import io
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import requests

import re

import apply
import bot
import tracker

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
if not TOKEN:
    sys.exit("Не задан TELEGRAM_TOKEN")
API = f"https://api.telegram.org/bot{TOKEN}"
CHECK_MINUTES = int(os.environ.get("CHECK_MINUTES", "5"))
LINKEDIN_MINUTES = int(os.environ.get("LINKEDIN_MINUTES", "30"))
UPDATE_MINUTES = int(os.environ.get("UPDATE_MINUTES", "10"))

lock = threading.Lock()
state = {
    "last_check": None, "last_found": [], "last_sent": 0, "last_errors": [],
    "last_linkedin": 0.0, "checks": 0,
}

HELP = (
    "🤖 <b>Бот офшорных вакансий</b>\n\n"
    f"Проверяю сайты каждые {CHECK_MINUTES} мин и сразу присылаю новые вакансии.\n\n"
    "/search — искать прямо сейчас\n"
    "/last 5 — прислать 5 последних найденных (даже уже отправленные)\n"
    "/list — что и где ищу\n"
    "/add Chief Officer — добавить должность\n"
    "/remove Chief Officer — убрать должность\n"
    "/pause — приостановить рассылку\n"
    "/resume — возобновить\n"
    "/status — когда была проверка, есть ли ошибки\n"
    "/security — кто заходил на сервер и когда он перезагружался\n"
    "/saved — сохранённые вакансии ⭐\n"
    "/applied — куда отправил CV ✉️\n"
    "/minsalary 300 — не присылать дешевле $300/сутки (0 — выключить)\n"
    "/update — сразу подтянуть обновления бота\n"
    "/letter — текст письма для отклика (1-я строка — тема)\n"
    "/cv — какое CV прикладываю (новое — просто пришли PDF)\n"
    "/gmail — (по желанию) отправлять отклик с CV прямо из бота\n\n"
    "Под каждой вакансией кнопки: ⭐ Сохранить, ✉️ Отправил CV, 🚫 Не интересно "
    "(повторное нажатие отменяет), а если в вакансии есть почта — 📧 Откликнуться."
)


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


# ---------- Telegram ----------

def tg(method, **params):
    try:
        r = requests.post(f"{API}/{method}", data=params, timeout=60)
        return r.json()
    except Exception as e:  # noqa: BLE001
        log("Telegram", method, e)
        return {}


def reply(chat_id, text):
    tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
       disable_web_page_preview="true")


def owner_id():
    try:
        with open(bot.CHAT_FILE, encoding="utf-8") as f:
            return str(json.load(f).get("chat_id", ""))
    except (FileNotFoundError, json.JSONDecodeError):
        return os.environ.get("TELEGRAM_CHAT_ID", "")


def set_owner(chat_id):
    with open(bot.CHAT_FILE, "w", encoding="utf-8") as f:
        json.dump({"chat_id": str(chat_id)}, f)
    bot._chat_id = str(chat_id)


# ---------- проверка сайтов ----------

def check(force_linkedin=False):
    """Одна проверка всех источников. Возвращает (найдено, отправлено)."""
    with lock:
        cfg = bot.load_config()
        match = bot.make_matcher(cfg)
        use_li = force_linkedin or time.time() - state["last_linkedin"] >= LINKEDIN_MINUTES * 60
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            found = bot.collect(cfg, match, linkedin=use_li)
        if use_li:
            state["last_linkedin"] = time.time()
        errors = [ln for ln in out.getvalue().splitlines()
                  if any(w in ln for w in ("ошибка", "не удалось", "HTTP 4", "HTTP 5"))]

        seen = bot.load_seen()
        new = [j for j in found if j["url"] not in seen]
        now = datetime.now(timezone.utc).isoformat()
        limit = int(cfg.get("max_messages_per_run", 30))
        min_day = int(bot.load_settings().get("min_salary_day") or 0)
        sent = cheap = hidden = 0
        for j in new:
            if sent >= limit:
                break
            bot.enrich(j, match)
            if bot.no_employer(j):
                hidden += 1
                seen[j["url"]] = now  # контора скрыта за регистрацией — не присылаем
                continue
            if tracker.too_cheap(j, min_day):
                cheap += 1
                seen[j["url"]] = now  # дешевле порога — молча пропускаем
                continue
            if send_job(j):
                sent += 1
                seen[j["url"]] = now
            time.sleep(1.1)
        bot.save_seen(seen)
        if hidden:
            log(f"пропущено без конторы и контактов: {hidden}")
        if cheap:
            log(f"пропущено по зарплате (< ${min_day}/сутки): {cheap}")

        by_source = {}
        for j in found:
            by_source[j["source"]] = by_source.get(j["source"], 0) + 1
        blocked = [ln.split("]")[0].strip("[") for ln in out.getvalue().splitlines() if "закрыт для запросов" in ln]
        state.update(last_check=datetime.now(timezone.utc), last_found=found,
                     last_sent=sent, last_errors=errors, last_new=len(new), by_source=by_source,
                     blocked=blocked)
        state["checks"] += 1
        log(f"проверка: найдено {len(found)}, новых {len(new)}, отправлено {sent}, ошибок {len(errors)}")
        return len(found), sent


def send_job(job):
    """Вакансия с кнопками ⭐ / ✉️ / 🚫."""
    jid = tracker.remember(job)
    rec = tracker.load().get(jid, {})
    text = tracker.hidden_text(rec) if rec.get("hidden") else bot.format_job(job)
    return bot.send_telegram(text, tracker.keyboard(jid, rec))


def handle_button(cb):
    """Нажатие кнопки под вакансией."""
    cb_id = cb.get("id")
    msg = cb.get("message") or {}
    chat = msg.get("chat", {}).get("id")
    if str(chat) != owner_id():
        tg("answerCallbackQuery", callback_query_id=cb_id)
        return
    action, _, jid = (cb.get("data") or "").partition(":")
    if action in ("r", "rs", "rd", "rc"):
        return handle_apply(cb_id, chat, msg, action, jid)
    flag = {"s": "saved", "a": "applied", "h": "hidden"}.get(action)
    rec, on = tracker.toggle(jid, flag) if flag else (None, False)
    if rec is None:
        tg("answerCallbackQuery", callback_query_id=cb_id, text="Эта вакансия уже не хранится (старше 4 месяцев).")
        return
    toast = {("saved", True): "⭐ Сохранил. Список: /saved",
             ("applied", True): "✉️ Отметил, что CV отправлено. Список: /applied",
             ("hidden", True): "🚫 Скрыл", ("hidden", False): "↩️ Вернул"}.get((flag, on), "Отметка снята")
    tg("answerCallbackQuery", callback_query_id=cb_id, text=toast)
    kb = tracker.keyboard(jid, rec)
    mid = msg.get("message_id")
    if flag == "hidden" and on:
        tg("editMessageText", chat_id=chat, message_id=mid, text=tracker.hidden_text(rec),
           parse_mode="HTML", reply_markup=kb)
    elif flag == "hidden":
        job = dict(rec)
        job.setdefault("title", rec.get("rank") or "Вакансия")
        tg("editMessageText", chat_id=chat, message_id=mid, text=bot.format_job(job),
           parse_mode="HTML", disable_web_page_preview="true", reply_markup=kb)
    else:
        tg("editMessageReplyMarkup", chat_id=chat, message_id=mid, reply_markup=kb)


def handle_apply(cb_id, chat, msg, action, data):
    """📧 Откликнуться → предпросмотр → отправить / в черновики / отмена."""
    jid, _, idx = data.partition(":")
    rec = tracker.get(jid)
    if rec is None:
        tg("answerCallbackQuery", callback_query_id=cb_id, text="Эта вакансия уже не хранится.")
        return
    to_list = apply.emails(rec)
    mid = msg.get("message_id")
    if action == "r":
        if apply.setup_problems():
            tg("answerCallbackQuery", callback_query_id=cb_id, text="Сначала задай текст письма")
            reply(chat, "📧 Чтобы откликаться в одно касание, один раз пришли текст письма командой /letter "
                  "(первая строка — тема). Напиши /letter — покажу, как.")
            return
        tg("answerCallbackQuery", callback_query_id=cb_id)
        tg("sendMessage", chat_id=chat, text=apply.preview(rec, to_list), parse_mode="HTML",
           disable_web_page_preview="true", reply_markup=apply.keyboard(jid, to_list, rec),
           reply_to_message_id=mid)
        return
    if action == "rc":
        tg("answerCallbackQuery", callback_query_id=cb_id, text="Отменено")
        tg("deleteMessage", chat_id=chat, message_id=mid)
        return
    i = int(idx) if idx.isdigit() else 0
    if i >= len(to_list):
        tg("answerCallbackQuery", callback_query_id=cb_id, text="Адрес не найден")
        return
    to = to_list[i]
    tg("answerCallbackQuery", callback_query_id=cb_id, text="Отправляю…" if action == "rs" else "Создаю черновик…")
    try:
        if action == "rs":
            apply.send(rec, to)
            tracker.mark(jid, "applied", applied_to=to)
            done = f"✅ Отправлено на {to} с твоей почты. Отметил «CV отправлено» — список: /applied"
        else:
            apply.draft(rec, to)
            done = f"📝 Черновик для {to} лежит в Gmail → «Черновики». Проверь и отправь оттуда."
    except Exception as e:  # noqa: BLE001
        log("отклик:", e)
        hint = (" Проверь пароль приложения: /gmail" if "auth" in str(e).lower()
                or "credentials" in str(e).lower() or "535" in str(e) else "")
        tg("editMessageText", chat_id=chat, message_id=mid, text=f"⚠️ Не получилось: {str(e)[:200]}.{hint}")
        return
    tg("editMessageText", chat_id=chat, message_id=mid, text=done)
    # обновляем кнопки под самой вакансией (✅ CV отправлено)
    orig = (msg.get("reply_to_message") or {}).get("message_id")
    if orig and action == "rs":
        tg("editMessageReplyMarkup", chat_id=chat, message_id=orig, reply_markup=tracker.keyboard(jid, tracker.get(jid)))


def save_document(chat, doc):
    """PDF, присланный боту, — это новое CV для откликов."""
    name = doc.get("file_name") or "CV.pdf"
    if doc.get("mime_type") != "application/pdf" and not name.lower().endswith(".pdf"):
        reply(chat, "Пришли CV в формате PDF.")
        return
    info = tg("getFile", file_id=doc["file_id"]).get("result") or {}
    if not info.get("file_path"):
        reply(chat, "Не смог скачать файл из Telegram, попробуй ещё раз.")
        return
    r = requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{info['file_path']}", timeout=60)
    r.raise_for_status()
    apply.save_cv(r.content, name)
    left = [p for p in apply.setup_problems(full=True) if "CV" not in p]
    reply(chat, f"📎 Сохранил CV: {name} ({len(r.content) // 1024} КБ). Буду прикладывать его к откликам."
          + ("\nЕщё не хватает: " + "; ".join(left) if left else "\n✅ Отклик готов: жми 📧 под вакансией."))


def scheduler():
    while True:
        if not bot.load_settings().get("paused"):
            try:
                check()
            except Exception as e:  # noqa: BLE001
                log("ошибка проверки:", e)
        time.sleep(CHECK_MINUTES * 60)


def update_now():
    """git pull; если код изменился — перезапуск (systemd поднимет бота снова). Иначе False."""
    before = subprocess.run(["git", "-C", bot.HERE, "rev-parse", "HEAD"],
                            capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "-C", bot.HERE, "pull", "--ff-only", "-q"],
                   capture_output=True, timeout=120)
    after = subprocess.run(["git", "-C", bot.HERE, "rev-parse", "HEAD"],
                           capture_output=True, text=True).stdout.strip()
    if not (before and after and before != after):
        return False
    changed = subprocess.run(["git", "-C", bot.HERE, "diff", "--name-only", before, after],
                             capture_output=True, text=True).stdout.split()
    code = [f for f in changed if f.endswith((".py", ".yaml", ".txt"))]
    if not code:
        return False  # изменились только данные (seen.json и т.п.) — перезапуск не нужен
    if "requirements.txt" in code:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r",
                        os.path.join(bot.HERE, "requirements.txt")], timeout=600)
    log("обновился код:", ", ".join(code), "— перезапускаюсь")
    open(os.path.join(bot.DATA_DIR, ".updated"), "w").close()
    with lock:
        os._exit(0)


def updater():
    while True:
        time.sleep(UPDATE_MINUTES * 60)
        try:
            update_now()
        except Exception as e:  # noqa: BLE001
            log("обновление:", e)


# ---------- команды ----------

def ago(dt):
    if not dt:
        return "ещё не было"
    m = int((datetime.now(timezone.utc) - dt).total_seconds() // 60)
    if m < 1:
        return "только что"
    if m < 60:
        return f"{m} мин назад"
    if m < 48 * 60:
        return f"{m // 60} ч {m % 60} мин назад"
    return f"{m // 1440} дн назад"


def handle(msg):
    chat = msg.get("chat", {}).get("id")
    text = (msg.get("text") or "").strip()
    if not chat or not (text or msg.get("document")):
        return
    owner = owner_id()
    if not owner:
        set_owner(chat)
        owner = str(chat)
        reply(chat, "✅ Запомнил тебя. Вакансии буду присылать сюда.")
    if str(chat) != owner:
        reply(chat, "Это личный бот, команды принимаются только от владельца.")
        return

    if msg.get("document"):
        save_document(chat, msg["document"])
        return

    m = re.match(r"(\S+)\s*(.*)", text, re.S)
    cmd, arg = m.group(1), m.group(2)
    cmd = cmd.split("@")[0].lower()
    arg = arg.strip()
    st = bot.load_settings()
    cfg = bot.load_config()

    if cmd in ("/start", "/help"):
        reply(chat, HELP)

    elif cmd == "/search":
        reply(chat, "🔎 Ищу на всех сайтах…")

        def run():
            try:
                found, sent = check(force_linkedin=True)
                reply(chat, f"Готово: подходящих {found}, новых прислал {sent}."
                      if sent else f"Новых вакансий нет (подходящих сейчас {found}, все уже присылал).")
            except Exception as e:  # noqa: BLE001
                reply(chat, f"Ошибка поиска: {e}")
        threading.Thread(target=run, daemon=True).start()

    elif cmd == "/last":
        n = int(arg) if arg.isdigit() else 5
        jobs = state["last_found"][:n]
        if not jobs:
            reply(chat, "Пока нечего показать — запусти /search.")
        match = bot.make_matcher(cfg)
        for j in jobs:
            if not bot.no_employer(bot.enrich(j, match)):
                send_job(j)
            time.sleep(1.1)

    elif cmd == "/list":
        names = [s["name"] for s in cfg.get("sites", [])]
        if cfg.get("linkedin", {}).get("enabled"):
            names.insert(0, "LinkedIn")
        reply(chat,
              "👷 <b>Должности:</b> " + ", ".join(cfg.get("keywords", [])) + "\n"
              f"🚢 <b>Флот:</b> только офшор ({len(cfg.get('fleet') or [])} признаков)\n"
              f"🌐 <b>Сайты ({len(names)}):</b> " + ", ".join(names) + "\n"
              f"⏱ Проверка каждые {CHECK_MINUTES} мин, LinkedIn — раз в {LINKEDIN_MINUTES} мин\n"
              + ("⏸ Рассылка на паузе" if st.get("paused") else "▶️ Рассылка включена"))

    elif cmd == "/add":
        if not arg:
            reply(chat, "Напиши так: /add Chief Officer")
            return
        kw = cfg.get("keywords", [])
        if arg.lower() not in [k.lower() for k in kw]:
            kw.append(arg)
        st["keywords"] = kw
        bot.save_settings(st)
        reply(chat, f"➕ Добавил «{arg}». Ищу: " + ", ".join(kw))

    elif cmd == "/remove":
        kw = [k for k in cfg.get("keywords", []) if k.lower() != arg.lower()]
        if len(kw) == len(cfg.get("keywords", [])):
            reply(chat, f"«{arg}» нет в списке. Сейчас ищу: " + ", ".join(kw))
            return
        if not kw:
            reply(chat, "Нельзя убрать последнюю должность.")
            return
        st["keywords"] = kw
        bot.save_settings(st)
        reply(chat, f"➖ Убрал «{arg}». Ищу: " + ", ".join(kw))

    elif cmd == "/pause":
        st["paused"] = True
        bot.save_settings(st)
        reply(chat, "⏸ Рассылка на паузе. /resume — включить.")

    elif cmd == "/resume":
        st["paused"] = False
        bot.save_settings(st)
        reply(chat, "▶️ Рассылка включена.")

    elif cmd == "/security":
        reply(chat, security_report())
    elif cmd == "/update":
        reply(chat, "🔄 Проверяю обновления…")
        try:
            update_now()
            reply(chat, "Обновлений нет, бот уже свежий.")
        except Exception as e:  # noqa: BLE001
            reply(chat, f"Не получилось обновиться: {e}")
    elif cmd in ("/saved", "/applied"):
        text = tracker.listing(cmd[1:])
        reply(chat, text or ("Пока ничего не сохранено. Нажми ⭐ под вакансией." if cmd == "/saved"
                             else "Пока нет отметок. Нажми ✉️ «Отправил CV» под вакансией."))

    elif cmd == "/minsalary":
        num = "".join(ch for ch in arg if ch.isdigit())
        if not num:
            cur = int(st.get("min_salary_day") or 0)
            reply(chat, (f"💰 Сейчас не присылаю дешевле ${cur}/сутки." if cur else "💰 Фильтр по зарплате выключен.")
                  + "\nНапиши так: /minsalary 300 (в $/сутки; месячные пересчитываю ÷30). "
                  "/minsalary 0 — выключить. Вакансии без зарплаты присылаю всегда.")
            return
        v = int(num)
        if v >= 2000:
            v = round(v / 30)  # написали месячную — переводим в сутки
        st["min_salary_day"] = v
        bot.save_settings(st)
        reply(chat, f"💰 Буду пропускать вакансии дешевле ${v}/сутки (≈ ${v * 30}/мес). "
                    "Вакансии без указанной зарплаты присылаю всегда." if v else "💰 Фильтр по зарплате выключен.")

    elif cmd == "/letter":
        if not arg:
            letter = apply.load_letter()
            cur = (f"Сейчас:\n<b>Тема:</b> {html.escape(letter['subject'])}\n\n{html.escape(letter['body'])}"
                   if letter.get("body") else "Текст письма ещё не задан.")
            reply(chat, "✉️ <b>Письмо для отклика</b>\n\n" + cur + "\n\n"
                  "Чтобы поменять — одним сообщением:\n<code>/letter Тема письма\nТекст письма…</code>\n"
                  "Первая строка — тема, остальное — текст. Фразу «I am applying for a Chief Engineer position.» "
                  "бот сам дополнит судном и ссылкой на вакансию.")
            return
        subject, _, body = arg.partition("\n")
        if not body.strip():
            reply(chat, "Нужно минимум две строки: первая — тема, дальше — текст письма.")
            return
        apply.save_letter(subject, body)
        reply(chat, "✅ Сохранил письмо. Тема: " + html.escape(subject.strip())
              + "\n✅ Отклик готов: жми 📧 под вакансией — Gmail откроется с готовым письмом.")

    elif cmd == "/gmail":
        # сообщение с паролем сразу удаляем из чата
        tg("deleteMessage", chat_id=chat, message_id=msg.get("message_id"))
        parts = arg.split()
        if len(parts) < 2 or "@" not in parts[0]:
            reply(chat, "📧 <b>Подключить почту для откликов</b>\n\n"
                  "1. Открой myaccount.google.com/apppasswords (нужна включённая двухэтапная аутентификация).\n"
                  "2. Создай пароль приложения, название любое — например jobbot.\n"
                  "3. Пришли сюда одним сообщением:\n<code>/gmail твой@gmail.com abcd efgh ijkl mnop</code>\n\n"
                  "Я проверю пароль, сохраню его только на сервере и сразу удалю твоё сообщение из чата.")
            return
        user, password = parts[0], "".join(parts[1:])
        err = apply.check_login(user, password)
        if err:
            reply(chat, f"⚠️ {err}\nСообщение с паролем я удалил. Попробуй ещё раз: /gmail адрес пароль")
            return
        apply.save_gmail(user, password)
        left = [p for p in apply.setup_problems(full=True) if "почта" not in p]
        reply(chat, f"✅ Почта {html.escape(user)} подключена, пароль сохранён на сервере, сообщение с ним удалено."
              + ("\nЕщё не хватает: " + "; ".join(left) if left else "\n✅ Отклик готов: жми 📧 под вакансией."))

    elif cmd == "/cv":
        reply(chat, (f"📎 CV: {html.escape(apply.cv_name())}. Чтобы заменить — пришли новый PDF в этот чат."
                     if apply.has_cv() else "CV ещё нет — пришли PDF файлом в этот чат."))

    elif cmd == "/status":
        errs = state["last_errors"]
        jobs = tracker.load()
        last_sent = max((r.get("sent", "") for r in jobs.values()), default="")
        last_sent = ago(datetime.fromisoformat(last_sent)) if last_sent else "ещё не было"
        src = ", ".join(f"{k} {v}" for k, v in sorted(state.get("by_source", {}).items(), key=lambda x: -x[1]))
        found_n = len(state["last_found"])
        reply(chat,
              f"🕐 Последняя проверка: {ago(state['last_check'])}\n"
              f"🔎 Подходящих сейчас на сайтах: {found_n}" + (f" ({src})" if src else "") + "\n"
              + (f"✅ Все {found_n} уже присылал раньше — новых пока нет\n"
                 if found_n and not state.get("last_new") else
                 f"🆕 Новых в последней проверке: {state.get('last_new', 0)}, прислал {state['last_sent']}\n")
              + f"📨 Последнюю вакансию прислал: {last_sent}\n"
              f"🔁 Проверок с запуска: {state['checks']}\n"
              + restarts_line()
              + (f"🚧 Не пускают сервер: {', '.join(state['blocked'])}\n" if state.get("blocked") else "")
              + ("⏸ На паузе\n" if st.get("paused") else "")
              + (f"💰 Фильтр: от ${st['min_salary_day']}/сутки\n" if st.get("min_salary_day") else "")
              + ("📧 Отклик через Gmail: готов" if not apply.setup_problems() else
                 "📧 Отклик: не хватает — " + "; ".join(apply.setup_problems()))
              + (" · отправка прямо из бота тоже включена\n" if not apply.setup_problems(full=True) else "\n")
              + ("⚠️ Проблемы:\n" + "\n".join(e[:120] for e in errs[:8]) if errs else "✅ Все сайты ответили"))

    else:
        reply(chat, "Не понял команду. /help — список команд.")


def skip_old_updates():
    """Пропускаем сообщения, которые пришли, пока бот был выключен (чтобы не отвечать на старое)."""
    try:
        r = requests.get(f"{API}/getUpdates", params={"offset": -1, "timeout": 0}, timeout=30).json()
        res = r.get("result", [])
        return res[-1]["update_id"] + 1 if res else None
    except Exception as e:  # noqa: BLE001
        log("skip_old_updates:", e)
        return None


ALIVE = os.path.join(bot.DATA_DIR, ".alive")
RESTARTS = os.path.join(bot.DATA_DIR, "restarts.json")


def heartbeat():
    """Раз в минуту отмечаемся — при следующем запуске видно, сколько бот лежал."""
    while True:
        try:
            with open(ALIVE, "w") as f:
                f.write(str(time.time()))
        except OSError:
            pass
        time.sleep(60)


def restart_reason(updated):
    """Почему бот (пере)запустился; записываем в историю для /status. Возвращаем (текст, сколько секунд лежал)."""
    now = time.time()
    try:
        with open("/proc/uptime") as f:
            sys_up = float(f.read().split()[0])
    except (OSError, ValueError):
        sys_up = 1e9
    try:
        with open(ALIVE) as f:
            down = now - float(f.read())
    except (OSError, ValueError):
        down = None
    if updated:
        why = "обновление"
    elif down is None:
        why = "первый запуск"
    elif sys_up < 900:
        why = "сервер перезагружался"
    else:
        why = "процесс бота перезапустился, systemd поднял его сам"
    if down and down > 120:
        why += f", не работал ~{int(down // 60)} мин"
    try:
        with open(RESTARTS) as f:
            hist = json.load(f)
    except (OSError, ValueError):
        hist = []
    hist = [h for h in hist if now - h["t"] < 7 * 86400] + [{"t": now, "why": why}]
    with open(RESTARTS, "w") as f:
        json.dump(hist, f, ensure_ascii=False)
    return why, down


def quiet_restart(down):
    """Не спамим «бот запущен», если он лежал меньше 15 мин и уже писал об этом за последние 6 ч."""
    try:
        with open(RESTARTS) as f:
            hist = json.load(f)
    except (OSError, ValueError):
        return False
    recent = [h for h in hist[:-1] if time.time() - h["t"] < 6 * 3600]
    return down is not None and down < 900 and bool(recent)


def restarts_line():
    try:
        with open(RESTARTS) as f:
            hist = json.load(f)
    except (OSError, ValueError):
        return ""
    hist = [h for h in hist if h["why"] != "обновление"]
    if len(hist) < 2:
        return ""
    last = hist[-1]
    return (f"♻️ Перезапусков за 7 дней: {len(hist)} (последний {ago(datetime.fromtimestamp(last['t'], timezone.utc))} — {last['why']})\n")


def security_report():
    """Кто заходил на сервер и когда он перезагружался (журнал wtmp читается без прав root)."""
    e = html.escape
    out = ["🔐 <b>Безопасность сервера</b>"]
    try:
        with open("/proc/uptime") as f:
            up = float(f.read().split()[0])
        out.append(f"🖥 Сервер работает без перезагрузки: {int(up // 86400)} дн {int(up % 86400 // 3600)} ч")
    except (OSError, ValueError):
        pass
    try:
        r = subprocess.run(["last", "-x", "-F", "-w", "-n", "30"], capture_output=True, text=True, timeout=10)
        lines = [ln for ln in r.stdout.splitlines() if ln.strip() and not ln.startswith(("wtmp", "runlevel"))]
        logins = [ln for ln in lines if not ln.startswith(("reboot", "shutdown"))]
        boots = [ln for ln in lines if ln.startswith(("reboot", "shutdown"))]
        out.append("\n👤 <b>Входы на сервер</b> (последние):")
        out.append("<pre>" + e("\n".join(logins[:10]) or "никто не входил") + "</pre>")
        out.append("🔁 <b>Перезагрузки/выключения:</b>")
        out.append("<pre>" + e("\n".join(boots[:8]) or "нет записей") + "</pre>")
        out.append("Если среди входов есть незнакомые IP или время, когда ты не заходил, — скажи, разберёмся.")
    except (OSError, subprocess.SubprocessError) as ex:
        out.append(f"Не удалось прочитать журнал входов: {e(str(ex))}")
    return "\n".join(out)


def poll():
    offset = skip_old_updates()
    while True:
        try:
            r = requests.get(f"{API}/getUpdates",
                             params={"timeout": 50, "offset": offset,
                                     "allowed_updates": '["message","callback_query"]'},
                             timeout=65).json()
            for u in r.get("result", []):
                offset = u["update_id"] + 1
                try:
                    if "message" in u:
                        handle(u["message"])
                    elif "callback_query" in u:
                        handle_button(u["callback_query"])
                except Exception as e:  # noqa: BLE001
                    log("команда:", e)
        except Exception as e:  # noqa: BLE001
            log("getUpdates:", e)
            time.sleep(5)


def main():
    tg("deleteWebhook")
    tg("setMyCommands", commands=json.dumps([
        {"command": "search", "description": "Искать прямо сейчас"},
        {"command": "last", "description": "Прислать последние найденные"},
        {"command": "list", "description": "Что и где ищу"},
        {"command": "add", "description": "Добавить должность"},
        {"command": "remove", "description": "Убрать должность"},
        {"command": "pause", "description": "Пауза рассылки"},
        {"command": "resume", "description": "Включить рассылку"},
        {"command": "saved", "description": "Сохранённые вакансии"},
        {"command": "applied", "description": "Куда отправил CV"},
        {"command": "minsalary", "description": "Минимальная зарплата"},
        {"command": "letter", "description": "Текст письма для отклика"},
        {"command": "cv", "description": "CV для откликов"},
        {"command": "gmail", "description": "Почта для откликов"},
        {"command": "status", "description": "Состояние бота"},
        {"command": "update", "description": "Обновить бота"},
        {"command": "security", "description": "Кто заходил на сервер"},
        {"command": "help", "description": "Помощь"},
    ]))
    log(f"бот запущен: проверка каждые {CHECK_MINUTES} мин")
    flag = os.path.join(bot.DATA_DIR, ".updated")
    updated = os.path.exists(flag)
    if updated:
        os.remove(flag)  # перезапуск после автообновления
    why, down = restart_reason(updated)
    log("причина запуска:", why)
    if owner_id():
        if updated:
            reply(owner_id(), "🔄 Бот обновился, новая версия уже работает.")
        elif not quiet_restart(down):
            reply(owner_id(), f"🟢 Бот снова работает ({why}). Проверяю сайты каждые "
                  f"{CHECK_MINUTES} мин. /help — команды.")
    threading.Thread(target=heartbeat, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=updater, daemon=True).start()
    poll()


if __name__ == "__main__":
    main()
