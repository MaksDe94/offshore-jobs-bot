"""Учёт вакансий: кнопки ⭐ Сохранить / ✉️ Отправил CV / 🚫 Не интересно и фильтр по зарплате."""
import hashlib
import html
import json
import os
import re
import threading
from datetime import datetime, timedelta, timezone

import bot

JOBS_FILE = os.path.join(bot.DATA_DIR, "jobs.json")
KEEP_DAYS = 120
_lock = threading.Lock()

def job_id(url):
    return hashlib.sha1(url.encode()).hexdigest()[:12]


def load():
    try:
        with open(JOBS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save(jobs):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat()
    # сохранённые и «отправил CV» храним всегда, остальное — KEEP_DAYS
    jobs = {k: v for k, v in jobs.items() if v.get("saved") or v.get("applied") or v.get("sent", "") >= cutoff}
    tmp = JOBS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(jobs, f, ensure_ascii=False, indent=0)
    os.replace(tmp, JOBS_FILE)


FIELDS = ("title", "rank", "vessel", "salary", "joining", "company", "contacts", "location", "url", "source")


def remember(job):
    """Запоминаем отправленную вакансию; возвращаем её id для кнопок."""
    jid = job_id(job["url"])
    with _lock:
        jobs = load()
        rec = jobs.get(jid, {})
        rec.update({k: job.get(k) for k in FIELDS if job.get(k)})
        rec.setdefault("sent", datetime.now(timezone.utc).isoformat())
        jobs[jid] = rec
        save(jobs)
    return jid


def toggle(jid, flag):
    """Переключаем отметку saved / applied / hidden (повторное нажатие снимает). Возвращаем (запись, включена ли)."""
    with _lock:
        jobs = load()
        rec = jobs.get(jid)
        if rec is None:
            return None, False
        on = not rec.get(flag)
        if on:
            rec[flag] = datetime.now(timezone.utc).isoformat()
        else:
            rec.pop(flag, None)
        save(jobs)
        return rec, on


def keyboard(jid, rec=None):
    rec = rec or {}
    if rec.get("hidden"):
        rows = [[{"text": "↩️ Вернуть", "callback_data": f"h:{jid}"}]]
    else:
        rows = [[
            {"text": ("✅ Сохранено" if rec.get("saved") else "⭐ Сохранить"), "callback_data": f"s:{jid}"},
            {"text": ("✅ CV отправлено" if rec.get("applied") else "✉️ Отправил CV"), "callback_data": f"a:{jid}"},
        ], [
            {"text": "🚫 Не интересно", "callback_data": f"h:{jid}"},
        ]]
        import apply  # здесь, чтобы не было циклического импорта
        if apply.emails(rec):
            rows.insert(1, [{"text": "📧 Откликнуться" + (" ещё раз" if rec.get("applied_to") else ""),
                             "callback_data": f"r:{jid}"}])
    return json.dumps({"inline_keyboard": rows})


def get(jid):
    return load().get(jid)


def mark(jid, flag, **extra):
    """Ставим отметку (без переключения) и дописываем поля."""
    with _lock:
        jobs = load()
        rec = jobs.get(jid)
        if rec is None:
            return None
        rec[flag] = datetime.now(timezone.utc).isoformat()
        rec.update(extra)
        save(jobs)
        return rec


def hidden_text(rec):
    e = html.escape
    return (f"🚫 <s>{e(rec.get('rank') or rec.get('title') or 'Вакансия')}"
            + (f" · {e(rec['vessel'])}" if rec.get("vessel") else "") + "</s>\n"
            f"<i>Скрыто. Нажми «Вернуть», если передумал.</i>")


# ---------- зарплата ----------

def per_day(salary):
    """Грубая оценка зарплаты в $/сутки: «$350-375 / day» → 375, «€6500 / month» → 217.
    Единицы на сайтах часто перепутаны, поэтому решаем по величине: ≥2000 — в месяц, иначе — в сутки."""
    if not salary:
        return None
    nums = [float(n.replace(",", "").replace(" ", "")) for n in re.findall(r"\d[\d, ]*\d|\d", salary)]
    nums = [n for n in nums if 50 <= n <= 60000]
    if not nums:
        return None
    v = max(nums)
    return round(v / 30) if v >= 2000 else round(v)


def too_cheap(job, min_day):
    if not min_day:
        return False
    d = per_day(job.get("salary"))
    return d is not None and d < min_day


# ---------- списки ----------

def listing(flag, limit=30):
    e = html.escape
    jobs = load()
    items = sorted((r for r in jobs.values() if r.get(flag)), key=lambda r: r[flag], reverse=True)
    if not items:
        return None
    head = {"saved": "⭐ <b>Сохранённые вакансии</b>", "applied": "✉️ <b>Куда отправил CV</b>"}[flag]
    lines = [f"{head} ({len(items)})", ""]
    for i, r in enumerate(items[:limit], 1):
        when = r[flag][:10]
        when = f"{when[8:10]}.{when[5:7]}"
        bits = [x for x in (r.get("vessel"), r.get("salary") and "💰 " + r["salary"],
                            r.get("joining") and "📅 " + r["joining"], r.get("company")) if x]
        mark = " ✉️" if flag == "saved" and r.get("applied") else ""
        lines.append(f"{i}. <a href=\"{e(r['url'], quote=True)}\">{e(r.get('rank') or r.get('title', ''))}</a>{mark}"
                     + (f" — {e(' · '.join(bits))}" if bits else "")
                     + (f" <i>(отправил {when})</i>" if flag == "applied" else ""))
        if flag == "applied" and r.get("contacts"):
            lines.append(f"    📞 {e(r['contacts'])}")
    if len(items) > limit:
        lines.append(f"\n…и ещё {len(items) - limit}")
    return "\n".join(lines)
