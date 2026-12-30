"""Бот-поисковик вакансий: LinkedIn + морские сайты -> Telegram.

Запуск:
  python bot.py            # проверить сайты и прислать новые вакансии
  python bot.py --dry-run  # только напечатать найденное, ничего не отправлять и не запоминать
  python bot.py --test     # отправить тестовое сообщение в Telegram

Нужна переменная окружения TELEGRAM_TOKEN. TELEGRAM_CHAT_ID необязательна:
без неё бот возьмёт чат из последнего сообщения, которое ему написали.
"""
import html
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus, urljoin, urlsplit, urlunsplit

import requests
import yaml
from bs4 import BeautifulSoup

from extract import company as extract_company, contacts, extract

HERE = os.path.dirname(os.path.abspath(__file__))
# где хранить состояние (отправленные вакансии, чат, настройки); на сервере — отдельная папка
DATA_DIR = os.environ.get("DATA_DIR", HERE)
SEEN_FILE = os.path.join(DATA_DIR, "seen.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
KEEP_DAYS = 90

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


# ---------- сопоставление ключевых слов ----------

def make_pattern(words):
    parts = []
    for w in words:
        w = w.strip()
        if not w:
            continue
        # гибкие пробелы и точки: "Ch. Engineer" == "Ch Engineer" == "Ch.Engineer"
        esc = re.escape(w).replace(r"\ ", r"\s*").replace(r"\.", r"\.?")
        parts.append(rf"(?<![\w/]){esc}(?![\w/])")
    return re.compile("|".join(parts), re.I) if parts else None


VESSEL_SYNONYMS = {
    "anchorhandling": "AHTS", "aht": "AHTS", "ahts": "AHTS", "tugsupply": "AHTS", "platformsupply": "PSV", "supplyvessel": "PSV",
    "jackup": "Jack-Up", "divesupport": "DSV", "constructionvessel": "CSV", "walktowork": "W2W",
    "pipelay": "Pipelay", "oil-gas": "Oil & Gas", "oilgas": "Oil & Gas", "dp2": "DP2", "dp3": "DP3",
    "windfarm": "Wind farm", "offshorewind": "Offshore Wind", "multicat": "Multicat", "tugs": "Tug", "tugboat": "Tug", "asdtug": "ASD Tug",
    "towing": "Tug", "towage": "Tug", "буксир": "Tug",
}


class Matcher:
    def __init__(self, keywords, exclude, fleet=None, companies=None):
        self.inc = make_pattern(keywords)
        self.exc = make_pattern(exclude or [])
        self.fleet = make_pattern((fleet or []) + (companies or [])) if fleet else None
        vterms = [f for f in (fleet or []) if len(f) > 2 or f.isupper()]
        self.vessel_canon = {re.sub(r"[\s.-]", "", f.lower()): f for f in vterms}
        # для судов разрешаем «ERRV/MRV» и множественное число «PSVs»
        self.vessel_pat = re.compile("|".join(
            rf"(?<![\w]){re.escape(f).replace(chr(92) + ' ', r'[\s-]*')}s?(?![\w])" for f in vterms), re.I) if vterms else None
        self.company_pat = make_pattern(companies or [])

    def rank(self, text):
        """Должность в нормальном виде."""
        m = self.inc.search(text or "") if self.inc else None
        if not m:
            return ""
        r = m.group(0).lower()
        if "super" in r or "суперинт" in r:
            return "Technical Superintendent"
        if "механик" in r or "стармех" in r:
            return "Chief Engineer"
        if "manager" in r:
            return "Technical Manager"
        if re.search(r"c\s*/\s*e|ch\.?\s*eng|chief", r):
            return "Chief Engineer"
        return squash(m.group(0))

    def vessels(self, *texts):
        """Тип судна / работ: AHTS, PSV, DP2... (сначала из названия, потом из описания)."""
        out, seen = [], set()
        for t in texts:
            for m in (self.vessel_pat.finditer(t or "") if self.vessel_pat else []):
                v = re.sub(r"(?<=[A-Za-z]{3})s$", "", squash(m.group(0)))  # PSVs → PSV
                key = re.sub(r"[\s.-]", "", v.lower())
                v = self.vessel_canon.get(key, v)
                v = VESSEL_SYNONYMS.get(re.sub(r"[\s.-]", "", v.lower()), v)
                key = re.sub(r"[\s.-]", "", v.lower())
                if key not in seen:
                    seen.add(key)
                    out.append(v)
        generic = {"offshore", "oil&gas", "drilling", "subsea"}
        specific = [v for v in out if re.sub(r"\s", "", v.lower()) not in generic]
        return ", ".join((specific or out)[:3])

    def company(self, text):
        m = self.company_pat.search(text or "") if self.company_pat else None
        return squash(m.group(0)) if m else ""

    def __call__(self, text):
        if not text or not self.inc or not self.inc.search(text):
            return False
        return not (self.exc and self.exc.search(text))

    def is_fleet(self, text):
        """Есть ли в тексте вакансии признак нужного флота (offshore, PSV, AHTS...)."""
        return self.fleet is None or bool(text and self.fleet.search(text))


# ---------- утилиты ----------

def clean_url(url):
    """Убираем трекинговые хвосты (?utm=..., #...) чтобы не было дублей."""
    p = urlsplit(url.strip())
    query = "" if "linkedin.com" in p.netloc else p.query
    scheme = "https" if p.scheme in ("http", "https") else p.scheme
    return urlunsplit((scheme, p.netloc, p.path.rstrip("/") or "/", query, ""))


def squash(text, limit=None):
    text = re.sub(r"\s+", " ", text or "").strip()
    if limit and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def get(url, **kw):
    r = requests.get(url, headers=HEADERS, timeout=30, **kw)
    r.raise_for_status()
    return r


# явно не офшорный флот — такие вакансии без признаков офшора даже не открываем
OTHER_FLEET = re.compile(
    r"\b(bulk|bulker|container|tanker|lng|lpg|vlcc|vlgc|aframax|suezmax|panamax|capesize|chemical|"
    r"car carrier|pctc|ro-?ro|reefer|cruise|passenger|ferry|yacht|general cargo|gen\.? ?cargo|mpp|"
    r"multi-?purpose ship|cement|livestock|heavy lift ship|ropax|bunker)", re.I)
FLEET_CACHE = os.path.join(DATA_DIR, "fleetcheck.json")
MAX_FLEET_CHECKS = 25  # сколько страниц вакансий открывать за одну проверку


def resolve_fleet(jobs, match, seen=None):
    """Вакансии, где в списке не указан тип судна: открываем страницу и ищем признаки офшора.
    Результат запоминаем, чтобы не открывать одну и ту же страницу каждые 5 минут."""
    try:
        with open(FLEET_CACHE, encoding="utf-8") as f:
            cache = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        cache = {}
    seen = seen or {}
    out, checks = [], 0
    for j in jobs:
        if not j.pop("need_fleet", False):
            out.append(j)
            continue
        url = j["url"]
        if url in seen:
            out.append(j)  # уже присылали — значит, когда-то подошла
            continue
        if url not in cache:
            if checks >= MAX_FLEET_CHECKS:
                continue  # проверим в следующий раз
            checks += 1
            try:
                page = page_text(j.get("detail_url") or url)[:4000]
                head = page[:1500]
                ok = bool(match.is_fleet(page)) and not (OTHER_FLEET.search(head) and not match.is_fleet(head))
                cache[url] = {"ok": ok, "t": datetime.now(timezone.utc).isoformat()}
                if ok:
                    j["page"] = page
            except Exception as e:  # noqa: BLE001
                print(f"[тип судна] {url}: {e}")
                continue
            time.sleep(0.5)
        if cache[url]["ok"]:
            out.append(j)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    cache = {k: v for k, v in cache.items() if v.get("t", "") >= cutoff}
    with open(FLEET_CACHE, "w", encoding="utf-8") as f:
        json.dump(cache, f)
    if checks:
        print(f"[тип судна] открыл страниц: {checks}")
    return out


# ---------- источник: LinkedIn (публичный гостевой поиск) ----------

LINKEDIN_PAUSE = {"until": 0.0, "hits": 0}   # LinkedIn отвечает 429 — даём ему остыть


def search_linkedin(cfg, match):
    jobs = []
    hours = int(cfg.get("posted_within_hours", 24))
    if time.time() < LINKEDIN_PAUSE["until"]:
        return jobs   # пауза после 429 ещё идёт — не дразним LinkedIn
    for q in cfg.get("queries", []):
        for loc in cfg.get("locations", ["Worldwide"]):
            url = (
                "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
                f"?keywords={quote_plus(q)}&location={quote_plus(loc)}"
                f"&f_TPR=r{hours * 3600}&start=0"
            )
            try:
                r = requests.get(url, headers=HEADERS, timeout=30)
            except requests.RequestException as e:
                print(f"[LinkedIn] ошибка сети: {e}")
                continue
            if r.status_code == 429:
                # ограничил по частоте: остальные запросы сейчас тоже получат 429 — ждём (30 мин, 1 ч, 2 ч… до 4 ч)
                LINKEDIN_PAUSE["hits"] += 1
                pause = min(30 * 2 ** (LINKEDIN_PAUSE["hits"] - 1), 240)
                LINKEDIN_PAUSE["until"] = time.time() + pause * 60
                print(f"[LinkedIn] просит реже (HTTP 429) — пауза {pause} мин, потом продолжу сам")
                return jobs
            if r.status_code != 200:
                print(f"[LinkedIn] '{q}' / {loc}: HTTP {r.status_code}")
                continue
            LINKEDIN_PAUSE["hits"] = 0
            soup = BeautifulSoup(r.text, "html.parser")
            for card in soup.select("div.base-card") or soup.select("li"):
                a = card.select_one("a.base-card__full-link, a[href*='/jobs/view/']")
                title_el = card.select_one(".base-search-card__title, h3")
                if not a or not title_el:
                    continue
                title = squash(title_el.get_text())
                if not match(title):
                    continue
                company = card.select_one(".base-search-card__subtitle, h4")
                # офшор: признак в названии вакансии или известная офшорная компания
                if not match.is_fleet(title + " " + (company.get_text() if company else "")):
                    continue
                location = card.select_one(".job-search-card__location")
                when = card.select_one("time")
                details = squash(when.get_text()) if when else ""
                jobs.append({
                    "source": "LinkedIn",
                    "title": title,
                    "details": details,
                    "url": clean_url(a["href"]),
                    "text": title,
                    "fetch_details": True,
                    "company": squash(company.get_text()) if company else "",
                    "location": squash(location.get_text()) if location else "",
                })
            time.sleep(6)
    return jobs


# ---------- источник: любой сайт (без привязки к разметке) ----------

def card_node(a, max_len=400, link_re=None):
    """«Карточка» вокруг ссылки: поднимаемся по родителям, пока это одна вакансия."""
    node, best = a, a
    for _ in range(6):
        node = node.parent
        if node is None or node.name in ("body", "html"):
            break
        # дошли до блока, где уже несколько разных вакансий — это список, а не одна карточка
        hrefs = {x.get("href", "").split("?")[0].rstrip("/") for x in node.find_all("a", href=True)
                 if not link_re or link_re.search(x.get("href", ""))}
        if len(hrefs) > (1 if link_re else 2):
            break
        if len(squash(node.get_text(" "))) > max_len:
            break
        best = node
    return best


def card_text(a, max_len=400, link_re=None):
    return squash(card_node(a, max_len, link_re).get_text(" "), 300)


def search_rss(feed_url, site_name, match, whole_feed_fleet=False):
    jobs = []
    soup = BeautifulSoup(get(feed_url).content, "xml")
    for item in soup.find_all(["item", "entry"]):
        title = squash(item.title.get_text() if item.title else "")
        link_el = item.find("link")
        link = (link_el.get("href") or link_el.get_text()) if link_el else ""
        desc_el = item.find(["description", "summary"])
        desc = BeautifulSoup(desc_el.get_text(), "html.parser").get_text(" ") if desc_el else ""
        title = re.sub(r"^\[[^\]]*\]\s*", "", title)  # убираем «[Full-time]»
        if link and match(title):
            fleet = whole_feed_fleet or match.is_fleet(title + " " + desc)
            if not fleet and OTHER_FLEET.search(title + " " + desc[:300]):
                continue  # явно не офшор (балкер, танкер, контейнеровоз…)
            jobs.append({"source": site_name, "title": title,
                         "details": squash(desc, 250), "url": clean_url(link.strip()),
                         "text": title + "\n" + desc, "fetch_details": True,
                         **({} if fleet else {"need_fleet": True})})
    return jobs


def search_lever(site, match):
    """Карьерные сайты на Lever (например, Columbia Shipmanagement) — открытый JSON."""
    jobs = []
    host = "api.eu.lever.co" if site.get("eu") else "api.lever.co"
    url = f"https://{host}/v0/postings/{site['lever']}?mode=json"
    try:
        data = get(url).json()
    except Exception as e:  # noqa: BLE001
        print(f"[{site['name']}] Lever: ошибка {e}")
        return jobs
    for p in data:
        title = squash(p.get("text", ""))
        cats = p.get("categories", {}) or {}
        meta = " · ".join(x for x in (cats.get("department"), cats.get("team"),
                                       cats.get("location"), cats.get("commitment")) if x)
        desc = p.get("descriptionPlain", "") or ""
        if match(title) and (site.get("offshore") or match.is_fleet(f"{title} {meta} {desc[:1500]}")):
            jobs.append({"source": site["name"], "title": title, "details": meta,
                         "company": site["name"], "location": cats.get("location", ""),
                         "url": clean_url(p.get("hostedUrl", "")), "text": f"{title}\n{meta}\n{desc}"})
    print(f"[{site['name']}] Lever: всего {len(data)}, подходящих {len(jobs)}")
    return jobs


def search_workable(site, match):
    """Карьерные сайты на Workable (например, DOF) — открытый JSON."""
    acc = site["workable"]
    data = get(f"https://apply.workable.com/api/v1/widget/accounts/{acc}").json()
    jobs = []
    for p in data.get("jobs", []):
        title = squash(html.unescape(p.get("title", "")))
        loc = ", ".join(x for x in (p.get("city"), p.get("country")) if x)
        meta = " · ".join(x for x in (p.get("department"), loc, p.get("published_on") and f"опубликовано {p['published_on']}") if x)
        if match(title) and (site.get("offshore") or match.is_fleet(f"{title} {meta}")):
            jobs.append({"source": site["name"], "title": title, "details": meta,
                         "company": site["name"], "location": loc,
                         "url": p.get("url") or p.get("shortlink", ""),
                         "detail_url": f"https://apply.workable.com/{acc}/jobs/view/{p.get('shortcode')}.md",
                         "text": f"{title}\n{meta}", "fetch_details": True})
    print(f"[{site['name']}] Workable: всего {len(data.get('jobs', []))}, подходящих {len(jobs)}")
    return jobs


TG_HARD_SEP = re.compile(r"\n\s*(?:[=\-_*~•]{3,}|(?:➖\s*){3,}|(?:—\s*){3,})\s*(?=\n|$)")
TG_BLANK = re.compile(r"\n\s*\n")
CONTACT_HINT = re.compile(r"@[\w-]+\.\w|https?://|t\.me/|\+\d[\d\s()-]{7,}|wa\.me", re.I)


ANY_RANK = re.compile(r"\b(master|captain|officer|mate|engineer|eto|electrician|bosun|ab|os|oiler|motorman|"
                      r"fitter|cook|steward|wiper|cadet|dpo|crane|superintendent|механик|капитан|помощник)\b", re.I)


TG_SPAM = None  # заполняется из config.yaml (tg_spam)
SKIP_SITES = None  # config.yaml skip_sites — сайты, где без регистрации не видно контору


APP_LINK = re.compile(r"(^|\.)(t\.me|telegram\.me|telegram\.org|apps\.apple\.com|play\.google\.com|"
                      r"appgallery\.huawei\.com|onelink\.me|app\.link|linktr\.ee)$|\.app$", re.I)


def skip_site(url):
    host = urlsplit(url or "").netloc.lower().split(":")[0]
    return bool(SKIP_SITES and host and SKIP_SITES.search(host))


def vacancy_link(url):
    """Ссылка на страницу вакансии на сайте (не бот, не приложение, не реклама)."""
    host = urlsplit(url).netloc.lower().split(":")[0]
    path = urlsplit(url).path
    if not host or APP_LINK.search(host) or (TG_SPAM and TG_SPAM.search(url)) or skip_site(url):
        return False
    return len(path.strip("/")) > 3  # не просто главная страница сайта


def tg_segments(text):
    """Пост-подборка → отдельные вакансии.
    Если есть разделители (===, ➖➖➖, ---) — каждая вакансия это блок между ними.
    Иначе режем по пустым строкам. Блок-список («▪️ Chief Engineer | LPG — $12,000» на каждой строке)
    режем ещё и по строкам."""
    blocks = [b.strip() for b in TG_HARD_SEP.split("\n" + text) if b and b.strip()]
    if len(blocks) < 2:
        blocks = [b.strip() for b in TG_BLANK.split(text) if b and b.strip()]
    out = []
    for seg in blocks:
        lines = [ln for ln in seg.split("\n") if ln.strip()]
        rank_lines = [ln for ln in lines if ANY_RANK.search(ln)]
        if len(rank_lines) >= 2 and len(rank_lines) * 2 >= len(lines):
            out += lines  # почти каждая строка — своя должность: это список
        else:
            out.append(seg)
    return out


def search_telegram(site, match):
    """Публичный Telegram-канал с вакансиями: читаем веб-ленту t.me/s/<канал>.
    Посты-подборки режем на абзацы: должность и признак офшора должны быть в одном абзаце,
    иначе «Chief Engineer на балкере» в подборке с «Offshore» проскакивал бы."""
    ch = site["telegram"]
    soup = BeautifulSoup(get(f"https://t.me/s/{ch}").text, "html.parser")
    jobs, no_contact = [], 0
    for msg in soup.select("div.tgme_widget_message[data-post]"):
        body = msg.select_one(".tgme_widget_message_text")
        if not body:
            continue
        hrefs = " ".join(a["href"] for a in body.find_all("a", href=True))
        for br in body.find_all("br"):
            br.replace_with("\n")
        # «𝗖𝗛𝗜𝗘𝗙 𝗘𝗡𝗚𝗜𝗡𝗘𝗘𝗥» (жирный шрифт из Unicode) → обычные буквы
        raw = unicodedata.normalize("NFKC", body.get_text(""))
        if TG_SPAM and TG_SPAM.search(raw + " " + hrefs):
            continue  # реклама / скам
        segs = tg_segments(raw)
        hit = [g for g in segs if match(g) and (site.get("offshore") or match.is_fleet(g))]
        if not hit:
            # короткий пост целиком про одну вакансию: должность и признак флота могут быть в разных абзацах
            if len(segs) <= 3 and match(raw) and (site.get("offshore") or match.is_fleet(raw)):
                hit = [raw]
            else:
                continue
        whole = False
        bare = lambda g: len(squash(g)) < 35 and not re.search(r"[\d$€£|—–:]", g)
        if all(bare(g) for g in hit) and (site.get("offshore") or match.is_fleet(raw)):
            # должность просто строкой в списке («• Chief Engineer») — это одна вакансия, берём весь пост
            hit, whole = [raw], True
        # абзацы только с контактами (подпись поста), без других вакансий
        extra = [g for g in segs if g not in hit and not ANY_RANK.search(g) and not match.inc.search(g)
                 and CONTACT_HINT.search(g) and len(g) <= 200 and g.count("\n") <= 2]
        if len(segs) > 6:
            extra = extra[-1:]  # в длинной подборке — только общая подпись в конце поста
        post_links = hrefs if (whole or len(segs) <= 3) else ""
        ign_tg = CONTACT_IGNORE["tg"] + [ch.lower()]
        post_url = f"https://t.me/{msg['data-post']}"
        # каждая вакансия из подборки — отдельным сообщением и только со своим контактом
        for i, unit in enumerate(hit):
            text = unit + ("\n" + post_links if post_links else "")
            if not contacts(text, CONTACT_IGNORE["domains"], ign_tg):
                # у самой вакансии контакта нет — берём общую подпись поста (если она есть)
                text = unit + ("\n\n" + "\n\n".join(extra) if extra else "") + ("\n" + post_links if post_links else "")
            # без живого контакта (почта, телефон, WhatsApp, @рекрутер) — это замануха «перейди в наш бот».
            # Исключение: ссылка на страницу вакансии на сайте (jobatsea.online/job/... и т.п.),
            # но не на ботов, приложения и магазины приложений.
            job_link = ""
            if not contacts(text, CONTACT_IGNORE["domains"], ign_tg):
                links = re.findall(r"https?://[^\s\"'<>]+", unit + "\n" + post_links)
                job_link = next((u for u in links if vacancy_link(u)), "")
                if not job_link:
                    no_contact += 1
                    continue
            lines = [squash(x) for x in unit.split("\n") if squash(x)]
            title = next((x for x in lines if match(x)), lines[0] if lines else "")
            if lines and lines[0] != title and not match(lines[0]) and len(lines[0]) > 3:
                title = f"{title} — {lines[0]}"  # «Chief Engineer — ORCA ... AHTS DP2 vessel ...»
            title = squash(re.sub(r"^[^\w(]+", "", html.unescape(title)), 120)
            jobs.append({"source": site["name"], "title": title, "details": html.unescape(squash(" ".join(lines), 300)),
                         "url": clean_url(job_link) if job_link else (post_url if i == 0 else f"{post_url}?v={i + 1}"),
                         "text": text, "fetch_details": bool(job_link), "aggregator": bool(job_link)})
    print(f"[{site['name']}] Telegram @{ch}: подходящих {len(jobs)}"
          + (f", без контактов пропущено {no_contact}" if no_contact else ""))
    return jobs


def search_orca(site, match):
    """Orca Crew (orca-crew.lt): открытый список вакансий JobPublic/GetAll."""
    api = site["orca_api"].rstrip("/")
    r = requests.get(f"{api}/api/services/app/JobPublic/GetAll",
                     params={"Sorting": "", "SkipCount": 0, "MaxResultCount": 500},
                     headers={**HEADERS, "Accept": "application/json"}, timeout=30)
    r.raise_for_status()
    data = r.json()
    items = (data.get("result") or {}).get("items", [])
    jobs = []
    for p in items:
        title = squash(p.get("positionClassifierName") or "")
        vessel = squash(p.get("vesselTypeClassifierName") or "")
        start = (p.get("vacancyStartDate") or "")[:10]
        start = f"{start[8:10]}.{start[5:7]}.{start[:4]}" if start else ""
        loc = p.get("locationClassifierName") or ""
        if not match(title) or not (site.get("offshore") or match.is_fleet(f"{title} {vessel}")):
            continue
        meta = " · ".join(x for x in (vessel, loc, p.get("tripLengthClassifierName"),
                                       p.get("contractTypeClassifierName")) if x)
        text = f"{title} on {vessel}\n{meta}\n" + (f"Joining: {start}\n" if start else "") + \
               (f"Contract: {p['tripLengthClassifierName']}" if p.get("tripLengthClassifierName") else "")
        jobs.append({"source": site["name"], "title": f"{title} — {vessel}" if vessel else title,
                     "details": meta, "company": "Orca Crew", "location": loc,
                     "url": f"{site.get('base', 'https://orca-crew.lt')}/account/vacancies?id={p['id']}",
                     "text": text, "fetch_details": False})
    print(f"[{site['name']}] Orca: всего {len(items)}, подходящих {len(jobs)}")
    return jobs


def search_osma(site, match):
    """Сайты вакансий на платформе OSMA (OSM Thome): открытый JSON со всеми вакансиями."""
    portal = site["osma"].rstrip("/")
    site_url = site.get("base", portal)
    r = requests.get(f"{portal}/api/jobs", params={"_raw": 1, "filters": "{}"},
                     headers={**HEADERS, "Accept": "application/json", "X-Job-Portal": "yes",
                              "Origin": site_url, "Referer": site_url + "/"}, timeout=60)
    if r.status_code == 403:
        # сайт не пускает запросы с адресов дата-центров (наш VPS) — это не поломка бота
        print(f"[{site['name']}] сайт закрыт для запросов с сервера (HTTP 403), пропускаю")
        return []
    r.raise_for_status()
    data = r.json().get("data", [])
    jobs = []
    for p in data:
        if not p.get("is_active", True) or p.get("is_expired"):
            continue
        title = squash(p.get("name", ""))
        labels = lambda k: ", ".join(x.get("label", "") for x in p.get(k) or [] if x.get("label"))
        types, loc = labels("types"), labels("locations")
        desc = BeautifulSoup(p.get("description") or "", "html.parser").get_text("\n")
        meta_bits = [types, loc, labels("employment_types")]
        if p.get("deadline_asap"):
            meta_bits.append("ASAP")
        elif p.get("deadline"):
            meta_bits.append(f"приём заявок до {p['deadline'][:10]}")
        meta = " · ".join(x for x in meta_bits if x)
        if not match(title) or not (site.get("offshore") or match.is_fleet(f"{title} {types} {desc[:1500]}")):
            continue
        offices = labels("manning_offices")
        cont = [c.get("email") for c in p.get("contact_persons") or [] if c.get("email")]
        text = f"{title}\n{meta}\n{desc}\n" + " ".join(cont)
        if p.get("deadline_asap"):
            text += "\nJoining: ASAP"
        jobs.append({"source": site["name"], "title": title, "details": meta,
                     "company": site.get("company", site["name"]), "location": loc,
                     "url": p.get("url") or f"{site.get('base', portal)}/jobs/{p['id']}",
                     "text": text, "fetch_details": False,
                     **({"contacts": "офисы: " + offices} if offices and not cont else {})})
    print(f"[{site['name']}] OSMA: всего {len(data)}, подходящих {len(jobs)}")
    return jobs


CREWELL_LINK = re.compile(r"/en/vacancies/(\d+)/?$")


def _crewell_cards(html_text, base):
    """Карточки вакансий Crewell: «Chief Engineer on AHTS» + зарплата / дата / срок."""
    soup = BeautifulSoup(html_text, "html.parser")
    for a in soup.find_all("a", href=CREWELL_LINK):
        title = squash(a.get_text(" "))
        if not title or "Details" in title:
            continue
        ctx = card_text(a, 400, CREWELL_LINK)
        ctx = squash(re.sub(r"Compare|View comparison \(\s*\)\s*»|Details\s*»", " ", ctx))
        ctx = re.sub(r"\s*Vacancy ID:\s*\d+\s*(\d\d\.\d\d\.20\d\d)?[\s\d:]*$",
                     lambda m: f" · опубликовано {m.group(1)}" if m.group(1) else "", ctx)
        yield title, ctx, clean_url(urljoin(base, a["href"]))


def search_crewell(site, match):
    """crewell.net: свежие вакансии из общего списка + блок «More Vacancies for Chief Engineer
    on Offshore fleet» со страницы любой офшорной вакансии C/E (гостям фильтр поиска недоступен)."""
    base = "https://crewell.net"
    found, anchors = {}, list(site.get("crewell_anchors", []))

    def take(html_text, offshore_block=False):
        for title, ctx, url in _crewell_cards(html_text, base):
            if url in found or not match(title):
                continue
            if not (offshore_block or match.is_fleet(f"{title} {ctx}")):
                continue
            found[url] = {"source": site["name"], "title": title, "details": ctx, "url": url,
                          "text": f"{title}\n{ctx.replace('Join date:', 'Joining:')}", "fetch_details": False}

    for page in range(1, int(site.get("pages", 2)) + 1):
        try:
            take(get(f"{base}/en/vacancies/?page={page}").text)
        except requests.RequestException as e:
            print(f"[{site['name']}] список, стр. {page}: {e}")
        time.sleep(1)
    # якорь — свежая офшорная вакансия C/E из списка (если есть), затем из config.yaml
    anchors = [u for u in found if "chief engineer" in found[u]["title"].lower()][:1] + \
              [f"{base}/en/vacancies/{a}/" for a in anchors]
    for url in anchors:
        try:
            h = get(url).text
        except requests.RequestException as e:
            print(f"[{site['name']}] якорь {url}: {e}")
            continue
        i = h.find("More Vacancies")
        if i > 0 and "Offshore fleet" in h[i:i + 600]:
            take(h[i:], offshore_block=True)
            break
    jobs = list(found.values())
    print(f"[{site['name']}] Crewell: подходящих {len(jobs)}")
    return jobs


def search_site(site, match):
    if site.get("lever"):
        return search_lever(site, match)
    if site.get("workable"):
        return search_workable(site, match)
    if site.get("telegram"):
        return search_telegram(site, match)
    if site.get("osma"):
        return search_osma(site, match)
    if site.get("orca_api"):
        return search_orca(site, match)
    if site.get("crewell"):
        return search_crewell(site, match)
    name = site["name"]
    jobs = []
    link_re = re.compile(site["link_pattern"]) if site.get("link_pattern") else None
    for feed in site.get("rss", []):
        fleet_ok = isinstance(feed, dict) and feed.get("offshore")
        feed = feed["url"] if isinstance(feed, dict) else feed
        try:
            got = search_rss(feed, name, match, fleet_ok)
            for j in got:
                j["fetch_details"] = site.get("details", True)
            print(f"[{name}] RSS {feed}: подходящих {len(got)}")
            jobs += got
        except Exception as e:  # noqa: BLE001
            print(f"[{name}] RSS {feed}: ошибка {e}")
    for entry in site.get("urls", []):
        # url может быть строкой или {url: ..., offshore: true} — для разделов, где всё и так офшор
        url = entry["url"] if isinstance(entry, dict) else entry
        whole_page_fleet = isinstance(entry, dict) and entry.get("offshore")
        before = len(jobs)
        try:
            r = get(url)
        except requests.RequestException as e:
            print(f"[{name}] не удалось открыть {url}: {e}")
            continue
        soup = BeautifulSoup(r.text, "html.parser")

        page_host = urlsplit(url).netloc
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href.startswith(("#", "mailto:", "tel:", "javascript:")):
                continue
            full = urljoin(url, href)
            if site.get("strip_query"):
                full = full.split("?")[0]
            if urlsplit(full).netloc != page_host:
                continue  # ссылки на чужие сайты (соцсети и т.п.) пропускаем
            if link_re and not link_re.search(full):
                continue  # не ссылка на вакансию (меню, разделы)
            link_text = squash(a.get_text(" ") or a.get("title", ""))
            full_text = link_text
            if len(link_text) > 90:
                lines = [squash(x) for x in a.get_text("\n").split("\n") if squash(x)]
                link_text = lines[0] if lines else link_text
            if site.get("match_card"):
                # ссылка вида «Details & apply» — название берём из заголовка карточки
                node = card_node(a, 800, link_re)
                head = node.find(["h1", "h2", "h3", "h4", "strong"]) if node is not a else None
                if head:
                    link_text = squash(head.get_text(" "), 120)
                else:
                    lines = [squash(x) for x in node.get_text("\n").split("\n") if squash(x)]
                    link_text = lines[0] if lines else ""
                    # «Chief Engineer» + «- Offshore Vessel» на соседней строке
                    for extra in lines[1:3]:
                        if extra.startswith(("-", "–", "|")) or (len(link_text) < 25 and not re.match(r"^(in\s+\d|\d)", extra)):
                            link_text = f"{link_text} {extra}"
                        else:
                            break
                    link_text = squash(link_text, 120)
                full_text = link_text
                ctx = squash(re.sub(r"Details\s*&\s*apply|View Details|Apply now", " ", node.get_text(" "), flags=re.I), 300)
            else:
                ctx = card_text(a, 400, link_re)
            if len(link_text) < 3 or not match(full_text):
                continue
            need_fleet = False
            if not whole_page_fleet and not match.is_fleet(link_text + " " + ctx + " " + full):
                if OTHER_FLEET.search(link_text + " " + ctx + " " + full) or not site.get("details", True):
                    continue  # явно не офшор — или страницу вакансии не открыть
                need_fleet = True  # тип судна не указан в списке — посмотрим на странице вакансии
            jobs.append({
                **({"need_fleet": True} if need_fleet else {}),
                "source": name,
                "title": squash(link_text, 120),
                "details": ctx if ctx != link_text else "",
                "url": clean_url(full),
                "text": full_text + "\n" + ctx,
                "fetch_details": site.get("details", True),
            })
        print(f"[{name}] {url}: подходящих {len(jobs) - before}")
        time.sleep(1)
    return jobs


# ---------- Telegram ----------

CHAT_FILE = os.path.join(DATA_DIR, "chat.json")
_chat_id = None


def get_chat_id(token):
    """chat_id берём из переменной, из chat.json или из последнего сообщения боту."""
    global _chat_id
    if _chat_id:
        return _chat_id
    _chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not _chat_id and os.path.exists(CHAT_FILE):
        with open(CHAT_FILE, encoding="utf-8") as f:
            _chat_id = str(json.load(f).get("chat_id", ""))
    if not _chat_id:
        r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=30)
        r.raise_for_status()
        chats = [u["message"]["chat"]["id"] for u in r.json().get("result", []) if "message" in u]
        if not chats:
            sys.exit("Не знаю, кому писать: открой своего бота в Telegram, нажми Start "
                     "(или напиши ему что угодно) и запусти снова.")
        _chat_id = str(chats[-1])
        with open(CHAT_FILE, "w", encoding="utf-8") as f:
            json.dump({"chat_id": _chat_id}, f)
        print(f"Запомнил chat_id из последнего сообщения боту")
    return _chat_id


def send_telegram(text, reply_markup=None):
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    if not token:
        sys.exit("Не задан TELEGRAM_TOKEN")
    chat_id = get_chat_id(token)
    for attempt in range(3):
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                  "disable_web_page_preview": "true",
                  **({"reply_markup": reply_markup} if reply_markup else {})},
            timeout=30,
        )
        if r.status_code == 429:  # слишком часто — ждём, сколько скажет Telegram
            time.sleep(r.json().get("parameters", {}).get("retry_after", 5) + 1)
            continue
        if not r.ok:
            print(f"[Telegram] ошибка {r.status_code}: {r.text}")
        return r.ok
    return False


def page_text(url):
    """Текст страницы вакансии (без меню, скриптов и подвала) + ссылки на контакты."""
    if "linkedin.com/jobs/view/" in url:
        m = re.search(r"(\d{6,})$", url)
        if not m:
            return ""
        url = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{m.group(1)}"
    raw = get(url).text
    soup = BeautifulSoup(raw, "html.parser")
    for t in soup(["script", "style", "nav", "header", "footer", "noscript", "form"]):
        t.decompose()
    main = soup.find("main") or soup.find("article") or soup.select_one(".description__text") or soup.body or soup
    links = [a["href"] for a in main.find_all("a", href=True)
             if a["href"].startswith(("mailto:", "tel:", "https://wa.me", "https://t.me", "/cdn-cgi/l/email-protection"))]
    cf = [f'data-cfemail="{x["data-cfemail"]}"' for x in main.select("[data-cfemail]")]
    return main.get_text("\n")[:8000] + "\n" + " ".join(links + cf)


# чьи контакты не показываем (сами сайты-агрегаторы, их поддержка); дополняется из config.yaml
CONTACT_IGNORE = {"domains": [], "tg": []}


def enrich(job, match=None):
    """Добавляем зарплату / дату посадки / контракт, должность, судно, компанию."""
    text = job.get("text") or f"{job['title']} {job.get('details', '')}"
    # «Chief Engineer ... at Select Offshore» → компания отдельно
    m = re.search(r"\s+at\s+([A-Z][^|–]{2,60})$", job["title"])
    if m and not job.get("company"):
        job["company"] = squash(m.group(1))
        job["title"] = job["title"][:m.start()].strip()
    if match:
        job.setdefault("rank", match.rank(job["title"]) or match.rank(text))
        job.setdefault("vessel", match.vessels(job["title"] + " " + job["url"], text))
        if not job.get("company"):
            job["company"] = match.company(job["title"] + " " + text)
    if not job.get("company"):
        job["company"] = real_company(extract_company(text), job)
    info = extract(text)
    cont = contacts(text, CONTACT_IGNORE["domains"], CONTACT_IGNORE["tg"])
    need_employer = job.get("aggregator") and not (job.get("company") or cont)
    if job.get("fetch_details") and (need_employer or not (info.get("salary") and info.get("joining") and cont)):
        try:
            page = job.pop("page", None) or page_text(job.get("detail_url") or job["url"])
            if not job.get("company"):
                job["company"] = real_company(extract_company(page) or (match.company(page) if match else ""), job)
            for k, v in extract(page).items():
                info.setdefault(k, v)
            for c in contacts(page, CONTACT_IGNORE["domains"], CONTACT_IGNORE["tg"]):
                if c not in cont:
                    cont.append(c)
        except Exception as e:  # noqa: BLE001
            print(f"[детали] {job['url']}: {e}")
        time.sleep(1)
    job.update(info)
    if cont:
        job["contacts"] = ", ".join(cont[:5])
    return job


def real_company(name, job):
    """Название конторы, но не самого сайта-доски («Martide», «Job at Sea»)."""
    name = squash(name or "")
    if not name:
        return ""
    low = re.sub(r"[^a-z0-9а-я]", "", name.lower())
    src = re.sub(r"[^a-z0-9а-я]", "", re.sub(r"^TG:\s*", "", job.get("source", "")).lower())
    host = re.sub(r"[^a-z0-9]", "", urlsplit(job.get("url", "")).netloc.lower().replace("www.", "").split(".")[0])
    if (src and (low in src or src in low)) or (host and (host in low or low in host)):
        return ""
    return name


def no_employer(job):
    """Вакансия с доски, где не видно ни конторы, ни почты/телефона — «зарегистрируйтесь, чтобы увидеть»."""
    return bool(job.get("aggregator") and not job.get("company") and not job.get("contacts"))


def format_job(job):
    e = html.escape
    lines = [f"<b>👷 {e(job.get('rank') or job['title'])}</b>"]
    if job.get("vessel"):
        lines.append(f"🚢 Судно: {e(job['vessel'])}")
    lines.append(f"📅 Посадка: {e(job.get('joining') or 'не указана')}")
    lines.append(f"💰 Зарплата: {e(job.get('salary') or 'не указана')}")
    if job.get("contract"):
        lines.append(f"⏱ Контракт: {e(job['contract'])}")
    if job.get("company"):
        lines.append(f"🏢 Компания: {e(job['company'])}")
    if job.get("contacts"):
        lines.append(f"📞 Контакты: {e(job['contacts'])}")
    if job.get("location"):
        lines.append(f"📍 Место: {e(job['location'])}")

    # остальная информация: оригинальное название + описание без повторов
    lines.append("")
    lines.append(f"📝 <i>{e(job['title'])}</i>")
    details = squash(re.sub(r"^(?:Location:\s*)?(?:Description:\s*)?", "", squash(job.get("details", ""))))
    if details.lower().startswith(job["title"].lower()):
        details = details[len(job["title"]):].strip(" ·|-–")
    if details:
        lines.append(e(squash(details, 300)))
    lines.append("")
    lines.append(f"🔗 <a href=\"{e(job['url'], quote=True)}\">Открыть вакансию</a> · {e(job['source'])}")
    return "\n".join(lines)


# ---------- память о уже отправленном ----------

def load_seen():
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_seen(seen):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat()
    seen = {k: v for k, v in seen.items() if v >= cutoff}
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(seen, f, ensure_ascii=False, indent=0, sort_keys=True)


# ---------- главное ----------

def inspect(url):
    """Диагностика: показать, что сайт отдаёт боту."""
    r = requests.get(url, headers=HEADERS, timeout=30)
    print("STATUS", r.status_code, "| final url:", r.url)
    for k in ("content-type", "server", "cf-ray", "location"):
        if k in r.headers:
            print(f"{k}: {r.headers[k]}")
    if "javascript" in r.headers.get("content-type", "") or url.endswith(".js"):
        found = sorted(set(re.findall(r"""["'`]((?:https?:)?//[^"'`\s]{6,}|[^"'`\s]*api[^"'`\s]*|[^"'`\s]*assets/[^"'`\s]+\.js|/v\d/[^"'`\s]*)["'`]""", r.text)))
        print("JS URLS:")
        for f in found[:150]:
            print("  ", f)
        return
    soup = BeautifulSoup(r.text, "html.parser")
    for link in soup.select("link[type*='rss'], link[type*='atom']"):
        print("FEED:", urljoin(url, link.get("href", "")))
    print("TITLE:", squash(soup.title.get_text() if soup.title else ""))
    for sc in soup.find_all("script", src=True):
        print("SCRIPT:", urljoin(url, sc["src"]))
    print("---- LINKS ----")
    for a in soup.find_all("a", href=True)[:200]:
        print(squash(a.get_text(" "), 80), "=>", urljoin(url, a["href"]))
    print("---- HTML (первые 6000 символов body) ----")
    body = soup.body or soup
    print(str(body)[:6000])


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_settings(st):
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def load_config():
    """config.yaml + изменения, сделанные командами бота (/add, /remove)."""
    with open(os.path.join(HERE, "config.yaml"), encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    st = load_settings()
    if st.get("keywords"):
        cfg["keywords"] = st["keywords"]
    return cfg


def make_matcher(cfg):
    global TG_SPAM, SKIP_SITES
    skip = cfg.get("skip_sites") or []
    SKIP_SITES = re.compile(r"(^|\.)(" + "|".join(re.escape(d.strip().lower()) for d in skip) + r")$") if skip else None
    spam = [w for w in (cfg.get("tg_spam") or []) if w and w.strip()]
    # простое вхождение без границ слов: «SeaformatBot», «t.me/SeaformatBot» тоже ловятся
    TG_SPAM = re.compile("|".join(re.escape(w.strip()) for w in spam), re.I) if spam else None
    ign = cfg.get("ignore_contacts", {}) or {}
    CONTACT_IGNORE["domains"] = [d.lower() for d in ign.get("domains", [])]
    CONTACT_IGNORE["tg"] = [t.lower().lstrip("@") for t in ign.get("telegram", [])] + \
        [s["telegram"].lower() for s in cfg.get("sites", []) if s.get("telegram")]
    return Matcher(cfg.get("keywords", []), cfg.get("exclude", []), cfg.get("fleet"),
                   cfg.get("offshore_companies"))


def collect(cfg, match, linkedin=True):
    """Обходим все источники и возвращаем подходящие вакансии без дублей."""
    found = []
    if linkedin and cfg.get("linkedin", {}).get("enabled"):
        found += search_linkedin(cfg["linkedin"], match)
    for site in cfg.get("sites", []):
        try:
            got = search_site(site, match)
            if site.get("aggregator"):
                for j in got:
                    j["aggregator"] = True
            found += got
        except Exception as e:  # noqa: BLE001 — один сломанный сайт не должен ронять остальные
            print(f"[{site.get('name')}] ошибка: {e}")
    unique = {}
    for j in found:
        if skip_site(j.get("url")):
            continue
        unique.setdefault(j["url"], j)
    return resolve_fleet(list(unique.values()), match, load_seen())


def main():
    if "--inspect" in sys.argv:
        for u in sys.argv[sys.argv.index("--inspect") + 1:]:
            print("=" * 30, u)
            try:
                inspect(u)
            except Exception as e:  # noqa: BLE001
                print("ERROR", e)
        return
    dry = "--dry-run" in sys.argv
    if not dry and not os.environ.get("TELEGRAM_TOKEN", "").strip():
        sys.exit("Не задан TELEGRAM_TOKEN: добавь его в Settings → Secrets and variables → Actions")
    if "--test" in sys.argv:
        ok = send_telegram("✅ Бот вакансий на связи. Ищу: Chief Engineer / Technical Superintendent, офшорный флот.")
        sys.exit(0 if ok else 1)

    cfg = load_config()
    match = make_matcher(cfg)
    found = collect(cfg, match)

    seen = load_seen()
    first_run = not seen
    resend = int(os.environ.get("RESEND", "0") or 0)
    if dry or resend:
        # пробный запуск и повторная отправка показывают всё найденное, даже уже отправленное
        new = found[:resend] if resend else found
        first_run = False
    else:
        new = [j for j in found if j["url"] not in seen]
    print(f"Найдено: {len(found)}, новых: {len(new)}")

    if dry:
        for j in new[:15]:
            enrich(j, match)
            if no_employer(j):
                print("ПРОПУСК (не видно конторы):", j["title"], j["url"])
                continue
            print(format_job(j).replace("\n", " / "))
        return

    now = datetime.now(timezone.utc).isoformat()
    limit = int(cfg.get("max_messages_per_run", 30))
    if first_run and new:
        send_telegram(f"🚀 Первый запуск: нашёл {len(new)} подходящих вакансий, "
                      f"присылаю первые {min(limit, len(new))}. Дальше — только новые.")
    sent = 0
    for j in new:
        if sent < limit:
            if send_telegram(format_job(enrich(j, match))):
                sent += 1
                seen[j["url"]] = now
            time.sleep(1.1)
        elif first_run:
            seen[j["url"]] = now  # при первом запуске не заваливаем старыми вакансиями
        else:
            break  # остальные пришлём в следующий запуск
    save_seen(seen)
    print(f"Отправлено: {sent}")


if __name__ == "__main__":
    main()
