"""Быстрый отклик: письмо с CV на почту из вакансии — со своего Gmail.

Личные данные (текст письма, CV) в репозиторий не попадают: письмо задаётся командой /letter,
CV — отправкой PDF боту; всё хранится в DATA_DIR на сервере.
Почта: команда /gmail <адрес> <пароль приложения Google> (хранится в DATA_DIR/gmail.json)
или GMAIL_USER и GMAIL_APP_PASSWORD в /etc/jobbot.env.
"""
import imaplib
import html
import json
import os
import re
import smtplib
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

import bot

LETTER_FILE = os.path.join(bot.DATA_DIR, "letter.json")
CV_FILE = os.path.join(bot.DATA_DIR, "cv.pdf")
CV_META = os.path.join(bot.DATA_DIR, "cv.json")

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}", re.I)
# адреса, на которые откликаться бессмысленно (сами площадки, no-reply)
SKIP_EMAIL = re.compile(r"no-?reply|noreply|donotreply|support@|privacy@|compliance@|abuse@|webmaster@", re.I)


GMAIL_FILE = os.path.join(bot.DATA_DIR, "gmail.json")


def _gmail_saved():
    try:
        with open(GMAIL_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def gmail_user():
    return (os.environ.get("GMAIL_USER") or _gmail_saved().get("user") or "").strip()


def gmail_password():
    return (os.environ.get("GMAIL_APP_PASSWORD") or _gmail_saved().get("password") or "").replace(" ", "").strip()


def smtp():
    """Gmail через порт 587 (STARTTLS): Hetzner и многие хостинги закрывают 25 и 465."""
    s = smtplib.SMTP("smtp.gmail.com", 587, timeout=60)
    s.ehlo()
    s.starttls()
    s.ehlo()
    return s


def check_login(user, password):
    """Пробуем войти в Gmail (SMTP). Ошибку возвращаем текстом, None — всё хорошо."""
    try:
        with smtp() as s:
            s.login(user, password.replace(" ", ""))
        return None
    except smtplib.SMTPAuthenticationError:
        return "Gmail не принял пароль. Нужен именно пароль приложения (16 букв), не обычный пароль от почты."
    except Exception as e:  # noqa: BLE001
        return f"не удалось подключиться к Gmail: {e}"


def save_gmail(user, password):
    """Пароль приложения хранится только на сервере (DATA_DIR), файл доступен лишь боту."""
    fd = os.open(GMAIL_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"user": user.strip(), "password": password.replace(" ", "").strip()}, f)


def mail_ready():
    return bool(gmail_user() and gmail_password())


def emails(rec):
    """Почта крюинга из контактов вакансии (не больше трёх)."""
    out = []
    for e in EMAIL_RE.findall(rec.get("contacts") or ""):
        e = e.strip(".").lower()
        if e not in out and not SKIP_EMAIL.search(e) and e != gmail_user().lower():
            out.append(e)
    return out[:3]


# ---------- письмо ----------

def load_letter():
    try:
        with open(LETTER_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_letter(subject, body):
    with open(LETTER_FILE, "w", encoding="utf-8") as f:
        json.dump({"subject": subject.strip(), "body": body.strip()}, f, ensure_ascii=False, indent=1)


def cv_name():
    try:
        with open(CV_META, encoding="utf-8") as f:
            return json.load(f).get("name") or "CV.pdf"
    except (FileNotFoundError, json.JSONDecodeError):
        return "CV.pdf"


def save_cv(data, name):
    with open(CV_FILE, "wb") as f:
        f.write(data)
    with open(CV_META, "w", encoding="utf-8") as f:
        json.dump({"name": name, "saved": time.strftime("%Y-%m-%d %H:%M")}, f, ensure_ascii=False)


def has_cv():
    return os.path.exists(CV_FILE)


APPLY_SENTENCE = re.compile(r"I am applying for (?:a|an|the) [^.\n]*?position[^.\n]*\.", re.I)


def personalize(rec):
    """Тема и текст под конкретную вакансию.
    В тексте можно писать {rank}, {vessel}, {company}, {ref}; если их нет —
    фраза «I am applying for a Chief Engineer position.» сама дополняется судном и ссылкой."""
    letter = load_letter()
    rank = rec.get("rank") or "Chief Engineer"
    vessel = (rec.get("vessel") or "").split(",")[0].strip()
    company = rec.get("company") or ""
    ref = rec.get("url") or ""
    vals = {"rank": rank, "vessel": vessel, "company": company, "ref": ref}
    body = letter.get("body", "")
    subject = letter.get("subject", "") or f"{rank} application"
    if "{" in body:
        body = body.format_map(_Default(vals))
    else:
        sentence = f"I am applying for the {rank} position" + (f" on {vessel}" if vessel else "") + \
                   (f" with {company}" if company else "") + "."
        if ref:
            sentence += f"\nVacancy: {ref}"
        body, n = APPLY_SENTENCE.subn(sentence, body, count=1)
        if not n:
            body = sentence + "\n\n" + body
    if "{" in subject:
        subject = subject.format_map(_Default(vals))
    return subject, body


class _Default(dict):
    def __missing__(self, key):
        return ""


def build(rec, to):
    subject, body = personalize(rec)
    msg = EmailMessage()
    msg["From"] = gmail_user()
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=gmail_user().split("@")[-1] or None)
    msg.set_content(body)
    if has_cv():
        with open(CV_FILE, "rb") as f:
            msg.add_attachment(f.read(), maintype="application", subtype="pdf", filename=cv_name())
    return msg


def send(rec, to):
    msg = build(rec, to)
    with smtp() as s:
        s.login(gmail_user(), gmail_password())
        s.send_message(msg)


def draft(rec, to):
    """Кладём письмо в «Черновики» Gmail (имя папки зависит от языка — ищем по флагу \\Drafts)."""
    msg = build(rec, to)
    imap = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=60)
    try:
        imap.login(gmail_user(), gmail_password())
        folder = '"[Gmail]/Drafts"'
        typ, boxes = imap.list()
        for b in boxes or []:
            line = b.decode(errors="ignore")
            if "\\Drafts" in line:
                folder = line.split(' "/" ')[-1].strip()
                break
        typ, data = imap.append(folder, "\\Draft", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
        if typ != "OK":
            raise RuntimeError(f"IMAP: {data}")
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass


def preview(rec, to_list):
    import html
    e = html.escape
    subject, body = personalize(rec)
    first = "\n".join(body.splitlines()[:6])
    return ("📧 <b>Отклик на вакансию</b>\n"
            f"👷 {e(rec.get('rank') or rec.get('title', ''))}"
            + (f" · {e(rec['vessel'])}" if rec.get("vessel") else "") + "\n"
            + (f"📮 Кому: {e(', '.join(to_list))}\n" if to_list else
               "📮 Кому: в вакансии нет e-mail — впиши адрес сам или откликнись на сайте (🔗)\n")
            + f"✉️ Тема: {e(subject)}\n"
            + (f"📎 Вложение: {e(cv_name())}\n\n" if mail_ready() and has_cv() else "\n")
            + f"<i>{e(first)}…</i>\n\n"
            "Жми «Открыть в Gmail» — письмо откроется готовым, останется прикрепить CV (📎 → Файлы) и отправить."
            + ("\n\n" + long_links(rec, to_list) if long_links(rec, to_list) else ""))


MAIL_PAGE = os.environ.get("MAIL_PAGE", "https://maksde94.github.io/offshore-jobs-bot/mail.html")


URL_MAX = 2000


def long_links(rec, to_list):
    """Ссылки, слишком длинные для кнопки, — строками для текста сообщения."""
    out = []
    for to in to_list or [""]:
        url = compose_url(rec, to)
        if len(url) > URL_MAX:
            out.append(f'👉 <a href="{html.escape(url)}">📱 Открыть в Gmail → {html.escape(to or "без адреса")}</a>')
    return "\n".join(out)


def compose_url(rec, to):
    """Ссылка, которая открывает приложение Gmail с готовым письмом (адрес, тема, текст).
    Данные — после «#», на сервер страницы они не уходят."""
    import base64
    import zlib
    subject, body = personalize(rec)
    raw = json.dumps({"to": to, "su": subject, "body": body}, ensure_ascii=False).encode()
    c = zlib.compressobj(9, zlib.DEFLATED, -15)          # deflate-raw — страница распакует сама
    z = base64.urlsafe_b64encode(c.compress(raw) + c.flush()).decode().rstrip("=")
    return MAIL_PAGE + "#z=" + z


def keyboard(jid, to_list, rec=None):
    rows = []
    for i, to in enumerate(to_list or [""]):   # нет e-mail в вакансии — письмо без адреса, впишешь сам
        url = compose_url(rec or {}, to)
        if len(url) <= URL_MAX:   # длинные ссылки Telegram в кнопке не примет — они в тексте сообщения
            rows.append([{"text": f"📱 Открыть в Gmail → {to or 'адрес впишешь сам'}", "url": url}])
    if rec and rec.get("url"):
        rows.append([{"text": "🔗 Открыть вакансию", "url": rec["url"]}])
    if mail_ready() and has_cv():
        # почта подключена (/gmail) — можно отправить сразу с CV, не открывая Gmail
        for i, to in enumerate(to_list):
            rows.append([{"text": f"⚡ Отправить сразу с CV → {to}", "callback_data": f"rs:{jid}:{i}"}])
    rows.append([{"text": "✖️ Закрыть", "callback_data": f"rc:{jid}:0"}])
    return json.dumps({"inline_keyboard": rows})


def setup_problems(full=False):
    """Чего не хватает для отклика (пустой список — всё готово).
    Для «Открыть в Gmail» нужен только текст письма; full=True — для отправки прямо из бота."""
    out = []
    if not load_letter().get("body"):
        out.append("нет текста письма — /letter")
    if full:
        if not mail_ready():
            out.append("не подключена почта — /gmail")
        if not has_cv():
            out.append("нет CV — пришли PDF файлом в этот чат")
    return out
