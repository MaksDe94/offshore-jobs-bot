"""Достаём из текста вакансии зарплату, дату посадки и контракт/ротацию."""
import re

CUR = r"(?:USD|EUR|GBP|NOK|SGD|AUD|\$|€|£|usd|eur|долл\.?|евро)"
NUM = r"\d{1,3}(?:[,.\s]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"  # 12,000 / 12 000 / 350 / 8.5
RANGE = rf"(?:{NUM})(?:\s?k)?(?:\s?(?:-|–|to|до)\s?(?:{NUM})(?:\s?k)?)?"
PER = r"(?:\s?(?:/|per|a|в)\s?(?:day|month|mo|d|m|день|сутки|мес\.?|месяц))?"
SALARY_RE = re.compile(
    rf"(?:{CUR}\s?{RANGE}{PER}|{RANGE}\s?{CUR}{PER}|(?:day\s?rate|salary|wage|зарплата|зп|оплата)\s*[:\-–]?\s*{CUR}?\s?{RANGE}\s?{CUR}?{PER})",
    re.I,
)

MONTHS = (r"(?:January|February|March|April|May|June|July|August|September|October|November|December"
          r"|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)(?![a-z])\.?"
          r"|(?:январ|феврал|март|апрел|ма[йя]|июн|июл|август|сентябр|октябр|ноябр|декабр)[а-я]*")
DATE = (rf"\d{{1,2}}[./-]\d{{1,2}}[./-]\d{{2,4}}"
        rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:{MONTHS})(?:\s+\d{{4}})?"
        rf"|(?:early|mid|middle of|end of|late|beginning of|начало|середина|конец)?\s*(?:{MONTHS})(?:\s+\d{{1,2}}(?:st|nd|rd|th)?(?![\d]))?(?:,?\s+\d{{4}})?")
JOIN_RE = re.compile(
    rf"(?:join(?:ing)?(?:\s+date)?|embark\w*|start(?:ing)?(?:\s+date)?|sign[\s-]?on|available\s+from|дата\s+посадки|посадка|выезд)"
    rf"\s*[:\-–]?\s*(?:on|in|from|around|approx\.?|с)?\s*({DATE}|ASAP|immediate(?:ly)?|urgent(?:ly)?|asap|срочно)",
    re.I,
)
URGENT_RE = re.compile(r"\b(ASAP|urgent(?:ly)?|immediate(?:ly)?|срочно)\b", re.I)
LOOSE_DATE_RE = re.compile(rf"(?:^|[–\-|,(]\s*)(\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{MONTHS})(?:\s+\d{{4}})?)", re.I)

FULL_DATE_RE = re.compile(rf"\b(\d{{1,2}}\s+(?:{MONTHS})(?:\s+20\d\d)?)(?![a-zа-я])", re.I)

NUM_DATE_RE = re.compile(r"(?<![\d/.])(\d{1,2}[./]\d{1,2}[./]20\d\d)(?!\d)")

ROT_RE = re.compile(
    r"((?<![\d/.])\d{1,2}\s?/\s?\d{1,2}(?![\d/.])\s?(?:weeks|wks|w|days|недел\w*)?"
    r"|(?:rotation|contract|duration|контракт|ротация)\s*[:\-–]?\s*(?:of\s+)?[+\-/±]*\s*\d{1,2}(?:\s?[-–+/]\s?\d{1,2})?\s?(?:weeks|wks|months|mos|days|недел\w*|мес\w*)"
    r"|\d{1,2}(?:\s?[-–]\s?\d{1,2})?\s?(?:weeks|months)\s+(?:on|contract|rotation)"
    r"|\d{1,2}(?:\s?[-–]\s?\d{1,2})?\s?(?:weeks|months?)\s?\(?\s?(?:\+/?-|±)\s?\d{1,2}\s?\)?)",
    re.I,
)


def is_past(val):
    """Дата с годом, которая уже прошла (скорее дата публикации, а не посадки)."""
    from datetime import date, datetime
    for fmt in ("%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y", "%d.%m.%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(re.sub(r"(st|nd|rd|th)\b|,", "", val), fmt).date() <= date.today()
        except ValueError:
            pass
    return False


def _clean(s):
    return re.sub(r"\s+", " ", s).strip(" .,;:-–")


def extract(text):
    text = text or ""
    out = {}
    m = SALARY_RE.search(text)
    if m and re.search(r"\d{3}|\dk", m.group(0), re.I):  # отсекаем «$5» и т.п.
        out["salary"] = _clean(re.sub(r"^(?:salary|wage|зарплата|зп|оплата)\s*[:\-–]?\s*", "", m.group(0), flags=re.I))
    m = JOIN_RE.search(text)
    if m and not is_past(_clean(m.group(1))):
        out["joining"] = _clean(m.group(1))
    else:
        m = URGENT_RE.search(text)
        if m:
            out["joining"] = _clean(m.group(1))
        else:
            # дата без слова «joining» — может оказаться датой публикации, проверяем позже
            for m in list(LOOSE_DATE_RE.finditer(text)) + list(FULL_DATE_RE.finditer(text)) + list(NUM_DATE_RE.finditer(text)):
                val = _clean(m.group(1))
                if not is_past(val):
                    out["joining"] = val
                    break
    for m in ROT_RE.finditer(text):
        val = m.group(1)
        nums = re.fullmatch(r"(\d{1,2})\s?/\s?(\d{1,2})", val.strip())
        if nums and nums.group(1) != nums.group(2):
            # «25/11» без единиц — скорее дата; «28/28», «4/4» — ротация
            before = text[max(0, m.start() - 25):m.start()].lower()
            if not re.search(r"rotation|rota|ротац|schedule|swing", before):
                continue
        out["contract"] = _clean(re.sub(r"^(?:duration|contract|rotation|контракт|ротация)\s*[:\-–]?\s*(?:of\s+)?",
                                        "", val, flags=re.I)) or _clean(val)
        break
    return out


# ---------- контакты ----------

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}", re.I)
PHONE_RE = re.compile(r"(?<![\w/])\+\d[\d\s().-]{7,18}\d")
TG_JUNK = {"share", "joinchat", "addstickers", "proxy", "socks", "iv", "telegram", "username", "channel"}
TG_RE = re.compile(r"(?:t\.me/|telegram\.me/|(?<![\w.])@)([A-Za-z][\w]{4,31})\b")
WA_RE = re.compile(r"(?:wa\.me/|whatsapp[^\d+]{0,15})(\+?\d[\d\s-]{7,16}\d)", re.I)
JUNK_EMAIL = re.compile(r"^(?:no-?reply|privacy|gdpr|support|webmaster|admin|abuse|example|wordpress|dpo)@|"
                        r"\.(?:png|jpg|jpeg|gif|webp|svg)$|@(?:sentry|example|domain|email)\.", re.I)


def decode_cfemail(hexstr):
    """Cloudflare прячет email в виде hex-строки (data-cfemail) — расшифровываем."""
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except ValueError:
        return ""


def contacts(text, ignore_domains=(), ignore_tg=()):
    """Email, телефоны, Telegram, WhatsApp из текста вакансии (не больше 5 штук)."""
    text = text or ""
    for h in re.findall(r"(?:data-cfemail=\"|email-protection#)([0-9a-f]{10,})", text, re.I):
        text += " " + decode_cfemail(h)
    out = []

    def add(v):
        v = re.sub(r"\s+", " ", v).strip(" .,;:")
        if v and v.lower() not in [x.lower() for x in out]:
            out.append(v)

    for e in EMAIL_RE.findall(text):
        dom = e.split("@")[-1].lower()
        if not JUNK_EMAIL.search(e) and not any(dom.endswith(d) for d in ignore_domains):
            add(e)
    for p in PHONE_RE.findall(text):
        digits = re.sub(r"\D", "", p)
        if 9 <= len(digits) <= 15:
            add(p)
    for w in WA_RE.findall(text):
        digits = re.sub(r"\D", "", w)
        same = [i for i, x in enumerate(out) if re.sub(r"\D", "", x) == digits]
        if same:
            out[same[0]] = f"WhatsApp {out[same[0]]}"
        else:
            add(f"WhatsApp +{digits}")
    for t in TG_RE.findall(text):
        if not any(t.lower().startswith(x) for x in ignore_tg) and t.lower() not in TG_JUNK and not t.lower().endswith("bot"):
            add(f"@{t}")
    return out[:5]


# Кто разместил вакансию на доске: «Posted by: Ryan Ship Management», «Company: …», Martide «Apply now X Posted 2 months ago»
_STOP = (r"(?=\s*(?:\||·|•|Category|Vessel|Salary|Location|Updated|Posted|Rank|Joining|Contract|Date|Flag|"
         r"Apply|Description|Requirements|Тип|Зарплата|Должность|Дата|Флаг|$))")
COMPANY_RE = re.compile(
    r"(?:Posted by|Company(?:\s+name)?|Employer|Ship\s?owner|Manning(?:\s+agent|\s+agency)?|Crewing(?:\s+agency)?|"
    r"Agency|Recruiter|Компания|Работодатель|Судовладелец|Крюинг(?:овая компания)?)\s*[:\-–]\s*"
    r"([A-ZА-Я0-9][^\n|·•:]{1,60}?)" + _STOP
    + r"|Apply now\s+([A-Z][^\n|·•:]{2,60}?)\s+Posted\b", re.M)


def company(text):
    m = COMPANY_RE.search(re.sub(r"[ \t]+", " ", text or ""))
    if not m:
        return ""
    return (m.group(1) or m.group(2) or "").strip(" .,-–")
