#!/usr/bin/env python3
"""Ежедневный дайджест новых публикаций.

Читает ссылки из sources.txt, находит новые статьи (через RSS, если он есть,
иначе разбором HTML), хранит историю за последние дни и собирает страницу
site/index.html. Если заданы переменные окружения, отправляет список
в Telegram и/или на почту.
"""
import calendar
import html
import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from urllib.parse import parse_qs, urljoin, urlparse
from zoneinfo import ZoneInfo

import feedparser
import requests
from bs4 import BeautifulSoup

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCES = os.path.join(HERE, "sources.txt")
STATE = os.path.join(HERE, "seen.json")
HISTORY = os.path.join(HERE, "history.json")
OUT_DIR = os.path.join(HERE, "site")

TZ = ZoneInfo("Europe/Prague")
NOW = datetime.now(TZ)
TODAY = NOW.date().isoformat()

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; DailyDigest/1.0)"}
TIMEOUT = 20
MAX_NEW_PER_SOURCE = 30
MAX_SEEN_PER_SOURCE = 2000
HISTORY_DAYS = 3
SHEET_SECTIONS = {"Взломы"}  # эти разделы уходят в Google Таблицу, а не на страницу
SHEET_QUEUE = os.path.join(HERE, "sheet_queue.json")  # что ещё не отправлено в таблицу (на случай сбоя)
SECTION_DAYS = {}  # у этих разделов срок хранения свой, у остальных HISTORY_DAYS
AI_MODEL = "claude-haiku-5-5"
MAX_CANDIDATES = 120
FEED_GUESSES = ["/feed", "/rss", "/feed.xml", "/rss.xml", "/atom.xml", "/index.xml"]
SKIP_PATH = re.compile(
    r"/(tag|tags|category|categories|author|authors|page|topic|topics|search|about|contact|login|subscribe)(/|$)",
    re.I,
)


# ---------- сбор статей ----------

def fetch(url):
    for attempt in range(3):
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        if r.status_code in (429, 503) and attempt < 2:
            # сайт просит подождать: ждём указанное время (не больше 30 с) и пробуем ещё раз
            ra = (r.headers.get("Retry-After") or "").strip()
            time.sleep(min(int(ra), 30) if ra.isdigit() else 10 * (attempt + 1))
            continue
        break
    r.raise_for_status()
    return r


def fetch_fresh(url):
    """Страница без кэша: просим сайт и промежуточные кэши не отдавать старую копию."""
    sep = "&" if "?" in url else "?"
    try:
        r = requests.get(f"{url}{sep}_={int(time.time())}",
                         headers={**HEADERS, "Cache-Control": "no-cache, no-store, max-age=0", "Pragma": "no-cache"},
                         timeout=TIMEOUT)
        r.raise_for_status()
        return r
    except Exception:
        return fetch(url)  # если сайт не принял параметр, берём обычным запросом


def clean(text, limit=250):
    text = BeautifulSoup(text or "", "html.parser").get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text)
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


GENERIC_SEGMENTS = {
    "all", "index", "feed", "rss", "atom", "news", "list", "page", "rubrics", "rubric", "category",
    "categories", "tag", "tags", "topic", "topics", "section", "sections", "ru", "en",
}


def feed_ok(page_url, feed_url):
    """Страница раздела не должна подменяться общей лентой всего сайта:
    берём найденную ленту, только если в её адресе есть название именно этого раздела."""
    p = urlparse(page_url)
    if "youtube.com" in p.netloc.lower():
        return True
    parts = [x for x in p.path.lower().split("/") if x]
    if not parts:
        return True  # главная страница: общая лента подходит
    keys = [x for x in parts if x not in GENERIC_SEGMENTS and len(x) >= 4 and not x.isdigit()]
    return bool(keys) and keys[-1] in feed_url.lower()


def find_feed(url, soup):
    """Ищем RSS/Atom, который относится именно к этой странице."""
    candidates = []
    for link in soup.find_all("link", href=True):
        t = (link.get("type") or "").lower()
        if "rss" in t or "atom" in t:
            c = urljoin(url, link["href"])
            if feed_ok(url, c):
                candidates.append(c)
    p = urlparse(url)
    if not [x for x in p.path.split("/") if x]:  # только для главной страницы
        root = "{0.scheme}://{0.netloc}".format(p)
        candidates += [root + g for g in FEED_GUESSES]
    for c in candidates:
        try:
            parsed = feedparser.parse(fetch(c).content)
            if parsed.entries:
                return parsed
        except Exception:
            continue
    return None


def from_feed(parsed):
    items = []
    for e in parsed.entries:
        link = e.get("link")
        title = clean(e.get("title"), 300)
        if link and title:
            item = {"title": title, "subtitle": clean(e.get("summary")), "url": link}
            tm = e.get("published_parsed") or e.get("updated_parsed")
            if tm:
                item["ts"] = calendar.timegm(tm)  # время публикации
            items.append(item)
    return items


def _links(url, host, scopes):
    items, seen = [], set()
    for scope in scopes:
        for a in scope.find_all("a", href=True):
            href = urljoin(url, a["href"]).split("#")[0]
            p = urlparse(href)
            if p.netloc != host or href.rstrip("/") == url.rstrip("/"):
                continue
            if SKIP_PATH.search(p.path) or (p.path.count("/") < 2 and "-" not in p.path):
                continue
            title = clean(a.get_text(" ", strip=True), 300)
            if len(title) < 25 or href in seen:
                continue
            seen.add(href)
            items.append({"title": title, "subtitle": "", "url": href})
    return items


def _label(tag):
    cls = ".".join((tag.get("class") or [])[:2])
    ident = "#" + tag["id"] if tag.get("id") else ""
    return (tag.name + ident + ("." + cls if cls else ""))[:40]


def candidates(url, soup):
    """Все ссылки на страницы, похожие на статьи, с контекстом: в каком блоке страницы стоит ссылка.
    Дальше ИИ решает, какие из них относятся к самому разделу (а не к меню, «популярному» и т.п.)."""
    host = urlparse(url).netloc
    for t in soup.find_all(["nav", "footer", "aside"]):
        t.extract()
    for t in soup.find_all("header"):
        if not t.find_parent("article"):
            t.extract()
    main = soup.find("main") or soup.find(attrs={"role": "main"})
    out, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = urljoin(url, a["href"]).split("#")[0]
        p = urlparse(href)
        if p.netloc != host or href.rstrip("/") == url.rstrip("/"):
            continue
        if SKIP_PATH.search(p.path) or (p.path.count("/") < 2 and "-" not in p.path):
            continue
        full = clean(a.get_text(" ", strip=True), 400)
        title, used_head = full, False
        hd = a.find(["h1", "h2", "h3", "h4", "h5"])
        if hd:
            ht = clean(hd.get_text(" ", strip=True), 300)
            if len(ht) >= 25:
                title, used_head = ht, True
        blob = (not used_head) and len(full) > 90
        if len(title) > 200:
            title = title[:200].rsplit(" ", 1)[0] + "…"
        if len(title) < 25 or href in seen:
            continue
        seen.add(href)
        ctx = "<".join(_label(x) for x in list(a.parents)[:5] if x.name not in ("[document]", "html", "body"))
        head = ""
        for h in a.find_all_previous(["h1", "h2", "h3", "h4", "h5"], limit=6):
            tx = clean(h.get_text(" ", strip=True), 60)
            if tx and len(tx) <= 40 and not h.find("a"):
                head = tx
                break
        sub = ""
        card = a.find_parent(["li", "article"])
        if card and card.find("p"):
            sub = clean(card.find("p").get_text(" ", strip=True), 200)
            if len(sub) < 30 or sub == title:
                sub = ""
        in_main = main is None or any(x is main for x in a.parents)
        out.append({"title": title, "subtitle": sub, "url": href, "ctx": ctx, "head": head, "in_main": in_main,
                    "blob": blob, "text": full if blob else ""})
    return out


def _norm(x):
    return re.sub(r"\s+", " ", x or "").strip()


def llm_pick(src, section, cands):
    """Просит модель Claude выбрать из ссылок те, что относятся именно к основному списку раздела,
    а у «склеенных» карточек (рубрика+заголовок+лид+дата в одной ссылке) ещё и выделить заголовок.
    Возвращает список (номер, заголовок или None, подзаголовок или None) либо None, если ответа нет."""
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key or not cands:
        return None
    lines = []
    for n, c in enumerate(cands):
        shown = c["text"] if c.get("blob") else c["title"]
        flag = " ⚑" if c.get("blob") else ""
        lines.append(f"{n}.{flag} [{c['ctx']}] блок: {c['head'] or '-'} | {shown} | {urlparse(c['url']).path}")
    prompt = (
        f"Ты помогаешь собирать новые материалы с сайта СМИ. Страница раздела: {src} "
        f"(пользователь называет этот раздел «{section}»).\n"
        "Ниже пронумерованные ссылки, найденные на странице. В квадратных скобках цепочка HTML-контейнеров "
        "(от ближайшего к дальнему), затем название ближайшего блока, текст ссылки и путь адреса.\n"
        "Выбери ссылки, которые ведут на материалы (статьи, расследования, репортажи, видео), относящиеся "
        "именно к этому разделу и входящие в его основной список. Не выбирай: баннеры, рекламу, блоки "
        "«популярное», «читайте также», «последние новости», «лента новостей», материалы других разделов, "
        "рубрики, теги, авторов, ссылки на разделы сайта, пагинацию. Если сомневаешься, выбирай только то, "
        "что уверенно относится к основному списку раздела.\n"
        "У ссылок с пометкой ⚑ в тексте склеены рубрика, заголовок, лид, автор и дата. Для выбранных ссылок "
        "с этой пометкой верни ещё поля title (только сам заголовок материала, дословно, без рубрики, даты и "
        "автора) и sub (лид или подзаголовок дословно, до 200 знаков, либо пустая строка). Ничего не "
        "перефразируй: title и sub должны быть кусками исходного текста.\n"
        'Ответ: только JSON-массив. Для обычных ссылок элемент это просто номер, для ссылок с ⚑ объект, '
        'например [0, 2, {"n": 5, "title": "...", "sub": "..."}]. Если подходящих нет, верни [].\n\n'
        + "\n".join(lines)
    )
    for attempt in range(2):
        try:
            r = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": AI_MODEL, "max_tokens": 4000, "messages": [{"role": "user", "content": prompt}]},
                timeout=90,
            )
            r.raise_for_status()
            text = "".join(b.get("text", "") for b in r.json().get("content", []))
            m = re.search(r"\[.*\]", text, re.S)
            if not m:
                time.sleep(3)
                continue
            picks = []
            for el in json.loads(m.group(0)):
                if isinstance(el, int):
                    n, t, sub = el, None, None
                elif isinstance(el, dict) and isinstance(el.get("n"), int):
                    n, t, sub = el["n"], el.get("title"), el.get("sub")
                else:
                    continue
                if not 0 <= n < len(cands):
                    continue
                c = cands[n]
                if c.get("blob") and isinstance(t, str) and 10 <= len(_norm(t)) <= 250 and _norm(t) in _norm(c["text"]):
                    sub_ok = isinstance(sub, str) and _norm(sub) and _norm(sub) in _norm(c["text"])
                    picks.append((n, _norm(t), _norm(sub)[:200] if sub_ok else ""))
                else:
                    picks.append((n, None, None))
            return picks
        except Exception as e:
            print(f"[!] ИИ ({src}): {why(e)}", file=sys.stderr)
        time.sleep(3)
    return None


def from_html(url, soup, selector=None):
    """Запасной вариант без RSS: берём ссылки, похожие на статьи, из основной части страницы.
    Если в sources.txt указан селектор, ищем только внутри него."""
    host = urlparse(url).netloc
    if selector:
        return _links(url, host, soup.select(selector))
    for t in soup.find_all(["nav", "footer", "aside"]):
        t.extract()
    for t in soup.find_all("header"):
        if not t.find_parent("article"):
            t.extract()
    main = soup.find("main") or soup.find(attrs={"role": "main"})
    items = _links(url, host, [main]) if main else []
    return items or _links(url, host, [soup])


TOOLS_PATH = os.path.join(HERE, "tools.json")
TOOLS = {}  # id репозитория -> {name, url, date, short, long}: подробные разборы, хранятся постоянно


AI_ERRORS = []  # причины сбоев ИИ за этот запуск (показываем знаком «!» в шапке)


def summarize_repo(item):
    """Новый репозиторий GitHub: читаем описание и README, Claude пишет по-русски (1) короткий абзац, он идёт
    в ленту вместо подзаголовка, и (2) подробный разбор, он сохраняется на странице tools.html, а в ленте
    на него ведёт ссылка. Без ключа или при ошибке остаётся прежнее описание репозитория."""
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        return
    name = urlparse(item["url"]).path.strip("/")
    headers = {"Accept": "application/vnd.github.raw+json", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "media-stalker"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    readme = ""
    try:
        r = requests.get(f"https://api.github.com/repos/{name}/readme", headers=headers, timeout=TIMEOUT)
        if r.ok:
            readme = r.text[:14000]
    except Exception:
        pass
    desc = item.get("subtitle") or ""
    if not (desc or readme):
        print(f"[!] ИИ-разбор {name}: нет ни описания, ни README", file=sys.stderr)
        return
    prompt = (
        "Ниже описание и README нового репозитория GitHub по теме OSINT (разведка по открытым источникам).\n"
        "Подготовь два текста по-русски, опираясь только на то, что есть в материалах ниже, ничего не выдумывай "
        "(если чего-то из текста не видно, так и скажи или пропусти).\n"
        "1) short: один краткий абзац, 2-4 предложения: что это за инструмент, для чего нужен, что умеет. "
        "Без вступлений вроде «Этот репозиторий».\n"
        "2) long: подробный разбор для человека, который решает, стоит ли пробовать инструмент. Несколько абзацев, "
        "разделённых пустой строкой: что это и какую задачу решает; что умеет (можно списком, строки начинаются "
        "с «- »); как устроен и что нужно для запуска, если это есть в README; для кого полезен; ограничения и на "
        "что обратить внимание (лицензия, зависимость от сторонних сервисов, возможные юридические нюансы, "
        "если они упомянуты). Без заголовков, без markdown кроме списков с «- ».\n"
        "3) category: категория инструмента, одно-два слова по-русски или общепринятый термин, например: GEOINT, Соцсети, "
        "Утечки, Телефоны, Домены и IP, Изображения, Транспорт, Компании, Крипто, Фреймворк, Прочее (если ничего не "
        "подходит, придумай свою короткую).\n"
        'Ответ: только JSON-объект {"short": "...", "long": "...", "category": "..."}.\n\n'
        f"Репозиторий: {name}\nОписание: {desc or '-'}\n\nREADME:\n{readme or '(нет)'}"
    )
    reason = "пустой ответ"
    for attempt in range(2):
        try:
            r = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": AI_MODEL, "max_tokens": 4000, "messages": [{"role": "user", "content": prompt}]},
                timeout=90,
            )
            r.raise_for_status()
            text = "".join(b.get("text", "") for b in r.json().get("content", [])).strip()
            m = re.search(r"\{.*\}", text, re.S)
            data = json.loads(m.group(0)) if m else {}
            short, long_ = (data.get("short") or "").strip(), (data.get("long") or "").strip()
            if short:
                item["subtitle"] = short
                item.pop("ai_failed", None)
                if data.get("category"):
                    item["category"] = clean(str(data["category"]), 40)
                if long_:
                    tid = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
                    item["tool"] = tid
                    TOOLS[tid] = {"name": name, "url": item["url"], "date": f"{NOW:%d.%m.%Y}",
                                  "added": int(time.time()), "short": short, "long": long_}
                return True
            reason = "ИИ ответил без текста разбора"
        except Exception as e:
            reason = why(e)
        print(f"[!] ИИ-разбор {name}: {reason}", file=sys.stderr)
        time.sleep(3)
    item["ai_failed"] = True  # повторим при следующем запуске
    AI_ERRORS.append(f"ИИ-разбор {name}: {reason}")
    return False


def tool_body(text):
    """Подробный разбор: абзацы разделены пустой строкой, строки с «- » это список (даже сразу после строки-подводки)."""
    out = []
    for block in re.split(r"\n\s*\n", text):
        para, items = [], []

        def flush():
            if para:
                out.append("<p>" + "<br>".join(esc(l) for l in para) + "</p>")
                para.clear()
            if items:
                out.append("<ul class='tl'>" + "".join(f"<li>{esc(l)}</li>" for l in items) + "</ul>")
                items.clear()

        for l in (x.strip() for x in block.split("\n")):
            if not l:
                continue
            if l.startswith("- "):
                if para:
                    flush()
                items.append(l[2:])
            else:
                if items:
                    flush()
                para.append(l)
        flush()
    return "".join(out)


def render_tools_page(tools):
    """tools.html: подробные разборы инструментов, новые сверху, хранятся постоянно."""
    cards = []
    for tid, t in sorted(tools.items(), key=lambda kv: kv[1].get("added", 0), reverse=True):
        cards.append(
            f"<section class='tool' id='{esc(tid)}'><h2>{esc(t['name'])}</h2>"
            f"<p class='when'>{esc(t.get('date', ''))} · <a href='{esc(t['url'])}' target='_blank' rel='noopener'>репозиторий на GitHub →</a></p>"
            f"<p class='lead'>{esc(t['short'])}</p>{tool_body(t['long'])}</section>"
        )
    body = "".join(cards) or "<p class='sub'>Подробных разборов пока нет.</p>"
    extra = (".tool{background:rgba(255,255,255,.95);border-radius:16px;margin:0 0 18px;padding:6px 24px 14px;max-width:860px}"
             ".tool h2{color:#1c1b29;font-size:20px;margin:14px 0 4px}.tool p{line-height:1.55;font-size:15px;margin:8px 0}"
             ".tool .when{color:#6b6880;font-size:13px}.tool a{color:#3a22b0;font-weight:600}.tool .lead{font-weight:600}"
             ".tool ul.tl{margin:8px 0;padding-left:20px;list-style:disc}.tool ul.tl li{border:0;padding:2px 0;font-size:15px}"
             ".back{display:inline-block;margin-bottom:16px;color:#fff;font-weight:600}")
    return ("<!doctype html><html lang='ru'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<meta name='robots' content='noindex, nofollow'><title>Media Stalker: OSINT-инструменты</title>"
            f"<style>{CSS}{extra}</style></head><body><main><a class='back' href='./'>← Дайджест</a>"
            f"<h1>OSINT-инструменты: подробные разборы</h1><p class='sub'>Новые сверху, разборы хранятся постоянно.</p>"
            f"{body}</main></body></html>")


YELLOW_CUT = None  # граница жёлтого (время), считается в yellow_boundary()


def yellow_boundary():
    """Жёлтое = найдено роботом сегодня. В 18:00 по Праге всё, что найдено в предыдущие дни, гаснет.
    До 18:00 ещё жёлтое найденное вчера (его погасят в сегодняшние 18:00), после 18:00 только найденное сегодня.
    Важна дата находки, время суток не важно; ручные запуски границу не двигают."""
    day0 = NOW.replace(hour=0, minute=0, second=0, microsecond=0)
    if NOW.hour < 18:
        day0 -= timedelta(days=1)
    return int(day0.timestamp())


TOOLS_SECTIONS = {"OSINT-инструменты"}       # инструменты из этих разделов копируются в таблицу «Инструменты»
TOOLS_SHEET = "Инструменты"
TOOLS_QUEUE = os.path.join(HERE, "tools_queue.json")
CATEGORY_GUESS = [  # запасное определение категории по словам, если ИИ недоступен
    (r"geo|геолок|спутник|карт[аыуе]|maps|street ?view", "GEOINT"),
    (r"phone|телефон|номер", "Телефоны"),
    (r"leak|breach|утечк|парол", "Утечки"),
    (r"instagram|telegram|twitter|tiktok|vkontakte|\bvk\b|соцсет|username|никнейм|social", "Соцсети"),
    (r"domain|dns|whois|домен|subdomain|\bip\b|shodan", "Домены и IP"),
    (r"image|photo|face|фото|изображени|лиц", "Изображения"),
    (r"crypto|bitcoin|wallet|крипт|кошел|blockchain", "Крипто"),
    (r"company|компани|egrul|реестр", "Компании"),
    (r"flight|vessel|ship|plane|aircraft|рейс|судн|самол", "Транспорт"),
]


def tool_category(item):
    """Категория инструмента одним-двумя словами: по ключу ИИ, иначе по словам в названии и описании."""
    if item.get("category"):
        return item["category"]
    text = f"{item.get('title', '')} {item.get('subtitle', '')}"
    key = os.getenv("ANTHROPIC_API_KEY")
    if key:
        prompt = ("Определи категорию OSINT-инструмента одним-двумя словами по-русски или общепринятым термином, "
                  "например: GEOINT, Соцсети, Утечки, Телефоны, Домены и IP, Изображения, Транспорт, Компании, Крипто, "
                  "Фреймворк, Прочее. Ответь только названием категории, без пояснений.\n\n" + text[:1500])
        try:
            r = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": AI_MODEL, "max_tokens": 30, "messages": [{"role": "user", "content": prompt}]},
                timeout=60,
            )
            r.raise_for_status()
            ans = clean("".join(b.get("text", "") for b in r.json().get("content", [])).strip(), 40).strip(" .\"«»")
            if ans:
                return ans
        except Exception as e:
            print(f"[!] категория {item.get('title')}: {why(e)}", file=sys.stderr)
    low = text.lower()
    for pat, label in CATEGORY_GUESS:
        if re.search(pat, low):
            return label
    return "Прочее"


def tool_row(item, day):
    name = item["title"]
    if urlparse(item["url"]).netloc == "github.com" and "/" in name:
        name = name.split("/", 1)[1]  # у репозитория берём само имя без владельца
    return {"date": datetime.fromisoformat(day).strftime("%d.%m.%Y"), "name": name,
            "description": item.get("subtitle") or "", "category": item.get("category") or "Прочее", "url": item["url"]}


TRANSLATE_SECTIONS = {"Расследования", "Утечки"}  # английские материалы этих разделов переводим на русский сразу


def is_english(text):
    letters = [c for c in text if c.isalpha()]
    return len(letters) >= 8 and sum(c.isascii() for c in letters) / len(letters) > 0.8


def translate_item(item):
    """Заголовок и описание английского материала переводим на русский (Claude). При сбое остаётся оригинал."""
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key or not is_english(item.get("title", "")):
        return
    prompt = ("Переведи на русский язык заголовок и описание материала. Названия организаций, изданий и имена людей "
              "передавай общепринятыми русскими написаниями (Bellingcat, OCCRP можно оставить латиницей). Ничего не "
              "добавляй и не пересказывай. Если описания нет, верни пустую строку.\n"
              'Ответ: только JSON-объект {"title": "...", "subtitle": "..."}.\n\n'
              f"Заголовок: {item['title']}\nОписание: {item.get('subtitle') or ''}")
    for attempt in range(2):
        try:
            r = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": AI_MODEL, "max_tokens": 700, "messages": [{"role": "user", "content": prompt}]},
                timeout=60,
            )
            r.raise_for_status()
            text = "".join(b.get("text", "") for b in r.json().get("content", [])).strip()
            m = re.search(r"\{.*\}", text, re.S)
            data = json.loads(m.group(0)) if m else {}
            if data.get("title"):
                item["orig_title"] = item["title"]
                item["title"] = clean(data["title"], 300)
                if item.get("subtitle"):
                    item["subtitle"] = clean(data.get("subtitle") or item["subtitle"])
                return
        except Exception as e:
            print(f"[!] перевод «{item.get('title')}»: {why(e)}", file=sys.stderr)
        time.sleep(3)


def enrich(item, section):
    fill_subtitle(item)
    if section in TRANSLATE_SECTIONS:
        translate_item(item)


def proekt_subtitle(item):
    """Проект: подзаголовок материала это курсивный H2 под заголовком H1 на странице материала
    (в RSS и в meta description его нет). Для остальных источников не используется."""
    try:
        soup = BeautifulSoup(fetch(item["url"]).text, "html.parser")
        h1 = soup.find("h1")
        h2 = h1.find_next("h2") if h1 else None
        text = clean(h2.get_text(" ", strip=True), 300) if h2 else ""
        if text and len(text) <= 200 and text != item["title"]:
            item["subtitle"] = text
        item["sub_fixed"] = True
    except Exception as e:
        print(f"[!] Проект, подзаголовок {item.get('url')}: {why(e)}", file=sys.stderr)


def fill_subtitle(item):
    """Подзаголовок для новой статьи берём из meta description страницы."""
    if urlparse(item["url"]).netloc == "github.com":
        summarize_repo(item)
        return
    if urlparse(item["url"]).netloc.endswith("proekt.media"):
        proekt_subtitle(item)
        if item.get("subtitle"):
            return
    if item["subtitle"] or urlparse(item["url"]).netloc in ("t.me", "fbk.info"):
        return
    try:
        soup = BeautifulSoup(fetch(item["url"]).text, "html.parser")
        for attrs in ({"property": "og:description"}, {"name": "description"}):
            tag = soup.find("meta", attrs=attrs)
            if tag and tag.get("content"):
                item["subtitle"] = clean(tag["content"])
                return
    except Exception:
        pass


LABELS = {}  # адрес источника -> понятное название (для Telegram-каналов)
DIAG = {}    # адрес источника -> что робот увидел на странице, когда статей не нашёл


def label_of(src):
    if src in LABELS:
        return LABELS[src]
    p = urlparse(src)
    return p.netloc + p.path.rstrip("/") if p.netloc in ("t.me", "telegram.me") else p.netloc


# посты, которые не нужны в ленте канала: слово может стоять в тексте, подписи, хэштеге, ссылке или превью ссылки
TG_EXCLUDE = {
    "zakharovchannel": re.compile(r"прослушк|новостн\w*\s+похмел|шепелин", re.I),
}


# Канал, где в ленту нужны только посты о новых инструментах и сервисах. Пост оценивается по баллам:
#  - «ядро»: слова, которыми называют инструмент или сервис (+3 за каждую группу, максимум 6);
#  - сигналы новизны: «запустили», «представил», «вышел», «новый», «бесплатно», ссылка на сторонний сайт или GitHub (+1, максимум 3);
#  - реклама и прочий шум: «#реклама», «erid», «промокод», «розыгрыш», «курс», «вебинар» (минус 6).
# В ленту попадает пост, у которого есть слово из ядра и сумма баллов не меньше TOOL_MIN_SCORE.
TOOL_CORE = [
    r"инструмент", r"сервис", r"утилит", r"плагин|расширени[ея] для|аддон|add-?on", r"приложени", r"платформ",
    r"парсер|скрапер|сканер|краулер", r"поисковик|поисковая система|агрегатор", r"\bбот\b|телеграм-бот|telegram-бот",
    r"скрипт|библиотек|open[ -]?source|опенсорс|github", r"\bсайт[а-я]* (?:для|позволяет)|веб-?сервис|онлайн-?сервис",
    r"программ[аыуе]|\bсофт\b|приложени|нейросет|\bии-(?:инструмент|сервис|бот|ассистент)",
]
TOOL_SIGNALS = [
    r"запустил|запустили|представил|представила|выпустил|выпустили|вышел|вышла|появил[а-я]*|открыл[а-я]* доступ",
    r"\bнов(?:ый|ая|ое|ые|ого|ому|ым)\b|\bнов(?:инка|шество)\b", r"бесплатн|без регистрации|доступен|доступна",
    r"https?://(?!t\.me/)\S+",
]
TOOL_NOISE = r"#реклама|реклама|erid|промокод|скидк|розыгрыш|конкурс|курс по|вебинар|запишись|записаться"
TOOL_MIN_SCORE = 4
TG_TOOLS_ONLY = {"irozysk"}  # каналы, где включён фильтр инструментов и формат «название + 1-2 предложения»


def tool_post_score(text):
    low = text.lower()
    if re.search(TOOL_NOISE, low):
        return -1, 0
    core = sum(1 for p in TOOL_CORE if re.search(p, low))
    sig = sum(1 for p in TOOL_SIGNALS if re.search(p, low))
    return core, min(core, 2) * 3 + min(sig, 3)


TOOL_STRONG = r"инструмент|утилит|плагин|расширени[ея] для|аддон|add-?on|парсер|скрапер|сканер|краулер|open[ -]?source|опенсорс|github"


def is_tool_post(text):
    """Пост берём, если в тексте назван инструмент, сервис, программа, утилита, бот, приложение и т.п.
    Новизну не оцениваем. Исключаем только явную рекламу."""
    core, _ = tool_post_score(text)
    return core >= 1


def ai_is_tool(item):
    """Пост без слов-ключей: ИИ читает текст и решает, рассказывает ли он об инструменте, сервисе, программе,
    боте, приложении или другом ресурсе. True/False; без ключа или при сбое False (сбой виден знаком «!»)."""
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        return bool(item.get("kw"))  # без ИИ остаётся только подсказка по ключевым словам
    prompt = ("Это пост из телеграм-канала про OSINT и поиск информации. Ответь ДА, только если пост представляет "
              "КОНКРЕТНЫЙ инструмент, сервис, программу, утилиту, бота, приложение, расширение, сайт-ресурс или базу "
              "для поиска и анализа информации: у него есть название или ссылка, и сказано, что он делает. "
              "Ответь НЕТ, если это новость, аналитика, рассуждение, разбор случая или расследование, обзор событий, "
              "реклама курса или услуги, даже если в тексте мельком встречаются слова «инструмент», «инструментарий», "
              "«сервис», «платформа» или «приложение». Ответь одним словом: ДА или НЕТ.\n\n" + item.get("ai_text", ""))
    for attempt in range(2):
        try:
            r = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": AI_MODEL, "max_tokens": 10, "messages": [{"role": "user", "content": prompt}]},
                timeout=60,
            )
            r.raise_for_status()
            ans = "".join(b.get("text", "") for b in r.json().get("content", [])).strip().upper()
            return ans.startswith("ДА")
        except Exception as e:
            reason = why(e)
            time.sleep(3)
    print(f"[!] ИИ-оценка поста {item.get('url')}: {reason}", file=sys.stderr)
    AI_ERRORS.append(f"ИИ-оценка поста: {reason}")
    return bool(item.get("kw"))  # ИИ не ответил: берём по ключевым словам, сбой виден знаком «!»


def tool_post_item(text, link):
    """Название и суть из самого поста: первая строка и первые 1-2 предложения после неё, без пересказа."""
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    lines = [l for l in lines if not re.fullmatch(r"(?:#\S+\s*)+", l) and not re.fullmatch(r"https?://\S+", l)]
    if not lines:
        return None
    head = re.sub(r"^[^\w«\"“(\[]+", "", lines[0]).strip()  # убираем эмодзи и значки в начале
    rest = " ".join(lines[1:])
    sentences = lambda t: [x for x in re.split(r"(?<=[.!?…])\s+", t) if x.strip()]
    if not rest and len(head) > 120:  # весь пост одной строкой: заголовок это первое предложение
        sents = sentences(head)
        head, rest = sents[0], " ".join(sents[1:])
    sub = " ".join(sentences(rest)[:2])
    return {"title": clean(head, 160), "subtitle": clean(sub, 300), "url": link}


def from_telegram(url):
    """Публичный Telegram-канал читаем через веб-версию t.me/s/<канал>."""
    name = urlparse(url).path.strip("/").split("/")[-1]
    soup = BeautifulSoup(fetch(f"https://t.me/s/{name}").text, "html.parser")
    title = soup.select_one(".tgme_channel_info_header_title")
    title = title.get_text(" ", strip=True) if title else ""
    if not title:
        og = soup.find("meta", property="og:title")
        title = (og.get("content") or "").strip() if og else ""
    if title:
        LABELS[url] = title
    items = []
    exclude = TG_EXCLUDE.get(name.lower())
    for w in soup.select(".tgme_widget_message_wrap"):
        if exclude and exclude.search(w.get_text(" ", strip=True) + " " + " ".join(x.get("href", "") for x in w.find_all("a", href=True))):
            continue
        a = w.select_one("a.tgme_widget_message_date")
        t = w.select_one(".tgme_widget_message_text")
        if not (a and t and a.get("href")):
            continue
        lines = [l for l in t.get_text("\n", strip=True).split("\n") if l.strip()]
        if name.lower() in TG_TOOLS_ONLY:
            full = t.get_text("\n", strip=True)
            kw = is_tool_post(full)
            if re.search(TOOL_NOISE, full.lower()):
                continue  # явная реклама
            item = tool_post_item(full, a["href"])
            if item:
                # слово-ключ только подсказка: окончательно решает ИИ, прочитав текст (для новых постов, см. main)
                item["maybe"], item["kw"], item["ai_text"] = True, kw, full[:1800]
                tag = w.select_one("time[datetime]")
                try:
                    item["ts"] = int(datetime.fromisoformat(tag["datetime"]).timestamp())
                except Exception:
                    pass
                items.append(item)
            continue
        if lines:
            item = {"title": clean(lines[0], 200), "subtitle": clean(" ".join(lines[1:])), "url": a["href"]}
            tag = w.select_one("time[datetime]")
            try:
                item["ts"] = int(datetime.fromisoformat(tag["datetime"]).timestamp())
            except Exception:
                pass
            items.append(item)
    return items


def from_substack(url):
    """Профиль Substack (substack.com/@имя или /@имя/posts): список записей на странице строится скриптами, но в коде
    страницы лежат данные профиля (номер и адрес публикации). Записи берём из публикации автора: сначала JSON архива
    с подзаголовками, затем RSS, затем список записей профиля по его номеру."""
    handle = urlparse(url).path.strip("/").split("/")[0].lstrip("@")
    bases, user_id, name = [], None, None
    try:
        page = fetch("https://substack.com/@" + handle).text
        m = re.search(r'id="preloads-json"[^>]*>(.*?)</script>', page, re.S)
        prof = (json.loads(m.group(1)).get("profile") or {}) if m else {}
        user_id = prof.get("id")
        pub = prof.get("primaryPublication") or {}
        name = pub.get("name")
        if pub.get("custom_domain"):
            bases.append("https://" + pub["custom_domain"])
        if pub.get("subdomain"):
            bases.append(f"https://{pub['subdomain']}.substack.com")
    except Exception:
        pass
    if f"https://{handle}.substack.com" not in bases:
        bases.append(f"https://{handle}.substack.com")

    def rows(data):
        items = []
        for d in data or []:
            link, title = d.get("canonical_url"), clean(d.get("title"), 300)
            if link and title:
                item = {"title": title, "subtitle": clean(d.get("subtitle") or d.get("description")), "url": link}
                try:
                    item["ts"] = int(datetime.fromisoformat(d["post_date"].replace("Z", "+00:00")).timestamp())
                except Exception:
                    pass
                items.append(item)
        return items

    items = []
    for base in bases:
        try:
            items = rows(fetch(base + "/api/v1/archive?sort=new&limit=15").json())
        except Exception:
            items = []
        if not items:
            try:
                parsed = feedparser.parse(fetch(base + "/feed").content)
                items = from_feed(parsed)
                name = name or parsed.feed.get("title")
            except Exception:
                items = []
        if items:
            break
    if not items and user_id:
        try:
            data = fetch(f"https://substack.com/api/v1/profile/posts?profile_user_id={user_id}&limit=15").json()
            items = rows(data.get("posts") if isinstance(data, dict) else data)
        except Exception:
            items = []
    if items:
        LABELS[url] = clean(name or handle, 60)
    return items


def from_explainer(url, page):
    """explainer.one (Next.js): карточки материалов лежат в данных страницы, в HTML-ссылок на них нет. Для каждой
    карточки: ссылка /materials/<адрес>, заголовок (h3), лид (p) и дата публикации. Если данных нет, запасной разбор по HTML."""
    text = page.decode("utf-8", "replace") if isinstance(page, bytes) else page
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', text)
    blob = "".join(json.loads('"' + c + '"') for c in chunks)
    marks = list(re.finditer(r'"href":"(/materials/[^"]+)"', blob))
    unq = lambda g: json.loads('"' + g + '"')
    items, seen_u = [], set()
    for n, m in enumerate(marks):
        chunk = blob[m.start(): marks[n + 1].start() if n + 1 < len(marks) else m.start() + 6000]
        link = urljoin(url, m.group(1))
        h = re.search(r'"h\d",null,\{[^{}]*"children":"((?:[^"\\]|\\.)*)"', chunk)
        p = re.search(r'"p",null,\{[^{}]*"children":"((?:[^"\\]|\\.)*)"', chunk)
        title = clean(unq(h.group(1)), 300) if h else ""
        if not title:
            alt = re.search(r'"alt":"((?:[^"\\]|\\.)*)"', chunk)
            title = clean(unq(alt.group(1)), 300) if alt else ""
        if not title or link in seen_u:
            continue
        seen_u.add(link)
        item = {"title": title, "subtitle": clean(unq(p.group(1))) if p else "", "url": link}
        d = re.search(r'"date":"(\d{4}-\d{2}-\d{2}T[^"]+)"', chunk)
        if d:
            try:
                item["ts"] = int(datetime.fromisoformat(d.group(1).replace("Z", "+00:00")).timestamp())
            except Exception:
                pass
        items.append(item)
    return items or explainer_dom(url, page)


EXPLAINER_PAGE = re.compile(r"^/materials/[^/]+/?$")


def explainer_dom(url, page):
    """Запасной разбор по HTML-ссылкам /materials/<адрес>. Карточка это рубрика, заголовок и лид; рубрику
    («Расследования» и подобные короткие подписи) и дату отбрасываем."""
    soup = BeautifulSoup(page, "html.parser")
    host = urlparse(url).netloc
    hrefs = {}
    for a in soup.find_all("a", href=True):
        link = urljoin(url, a["href"]).split("#")[0].split("?")[0]
        p = urlparse(link)
        if p.netloc == host and EXPLAINER_PAGE.match(p.path):
            hrefs.setdefault(link, []).append(a)

    def story_links(node):
        out = set()
        for a in node.find_all("a", href=True):
            link = urljoin(url, a["href"]).split("#")[0].split("?")[0]
            if link in hrefs:
                out.add(link)
        return out

    items = []
    for link, anchors in hrefs.items():
        node = anchors[0]
        while node.parent is not None and node.parent.name not in ("body", "html", "[document]", "main") \
                and len(story_links(node.parent)) <= 1:
            node = node.parent
        lines = [clean(l, 400) for l in node.get_text("\n", strip=True).split("\n") if l.strip()]
        lines = [l for l in lines if not re.fullmatch(r"\d{1,2}[ .][\w.]+ ?\d{0,4}", l)]
        if len(lines) >= 3 and len(lines[0]) <= 25 and len(lines[0].split()) <= 2:
            lines = lines[1:]  # первая короткая строка это рубрика
        if lines:
            items.append({"title": lines[0], "subtitle": clean(" ".join(lines[1:])), "url": link})
    return items


def from_fbk(url, page):
    """fbk.info (Next.js): список расследований лежит в данных страницы, а не в HTML-ссылках."""
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', page)
    blob = "".join(json.loads('"' + c + '"') for c in chunks)
    i = blob.find('"investigationsList":')
    if i < 0:
        return []
    start = blob.index("[", i)
    data, _ = json.JSONDecoder().raw_decode(blob[start:])
    base = "{0.scheme}://{0.netloc}/ru/investigations/".format(urlparse(url))
    items = []
    for d in data:
        title, slug = clean(d.get("title") or "", 300), d.get("slug")
        if title and slug:
            items.append({"title": title, "subtitle": clean(d.get("description") or ""), "url": base + slug})
    return items


ISTORIES_STORY = re.compile(r"^/stories/\d{4}/\d{2}/\d{2}/[^/]+/?$")


def from_vottak(url, page):
    """«Вот Так»: список материалов раздела лежит в коде страницы как JSON (window.__directoryData)."""
    marker = "window.__directoryData = "
    pos = page.find(marker)
    if pos < 0:
        return []
    data, _ = json.JSONDecoder().raw_decode(page[pos + len(marker):])
    items, seen_u = [], set()
    for it in data.get("items") or []:
        title, href = clean(it.get("title"), 200), it.get("url")
        if not (title and href):
            continue
        link = urljoin(url, href)
        if link in seen_u:
            continue
        seen_u.add(link)
        item = {"title": title, "subtitle": clean(it.get("lead")), "url": link}
        if isinstance(it.get("publication_start"), (int, float)):
            item["ts"] = int(it["publication_start"] / 1000)
        items.append(item)
    return items


def from_techora(url, page):
    """Techora: список раздела это <ol class="storyline-hub"> из <li> со ссылкой-заголовком и абзацем-лидом."""
    soup = BeautifulSoup(page, "html.parser")
    items, seen_u = [], set()
    for li in soup.select("ol.storyline-hub > li"):
        a = li.select_one("a.tl-title[href]")
        if not a:
            continue
        link = urljoin(url, a["href"]).split("#")[0]
        title = clean(a.get_text(" ", strip=True), 300)
        if not title or link in seen_u:
            continue
        seen_u.add(link)
        p = li.find("p")
        items.append({"title": title, "subtitle": clean(p.get_text(" ", strip=True)) if p else "", "url": link})
    return items


def techora_items(url):
    """Сайт может отдать устаревшую копию списка и обновить её только после этого запроса.
    Поэтому запрашиваем страницу минимум 3 раза с паузами и дальше, пока список не перестанет меняться (не больше 5 раз)."""
    prev, items = None, []
    for n in range(1, 6):
        items = from_techora(url, fetch_fresh(url).text)
        urls = [i["url"] for i in items]
        print(f"[i] techora, запрос {n}: найдено {len(urls)}, первая: {urls[0] if urls else '-'}", file=sys.stderr)
        if n >= 3 and urls == prev:
            break
        prev = urls
        time.sleep(8)
    return items


OCCRP_SKIP = {"regions", "topics", "tags", "page", "search", "about-us", "about", "support", "donate",
              "rss-listing", "newsletter", "contact", "events", "people", "careers"}


def from_occrp(url, page):
    """OCCRP, страница региона: материалы это ссылки вида /en/<тип>/<длинный-адрес>
    (scoop, investigation, news и т.п.) с заголовком в тексте ссылки. Категории и меню отсекаем."""
    soup = BeautifulSoup(page, "html.parser")
    for t in soup.find_all(["nav", "footer", "header"]):
        t.extract()
    host = urlparse(url).netloc
    items, seen_u = [], set()
    for a in soup.find_all("a", href=True):
        link = urljoin(url, a["href"]).split("#")[0].split("?")[0]
        p = urlparse(link)
        parts = [x for x in p.path.split("/") if x]
        if p.netloc != host or len(parts) != 3 or parts[0] != "en" or parts[1] in OCCRP_SKIP:
            continue
        if parts[2].count("-") < 3:  # адреса материалов длинные, у рубрик и тегов короткие
            continue
        title = clean(a.get_text(" ", strip=True), 300)
        if len(title) < 20 or link in seen_u:  # ссылка-картинка без текста пропускается, заголовок берём из следующей
            continue
        seen_u.add(link)
        items.append({"title": title, "subtitle": "", "url": link})
    return items


def from_tvrain(url, page):
    """Дождь, страница программы (/teleshow/...): список это блоки chrono_list__item--teleshow.
    Заголовок, ссылка и время публикации берутся прямо из блока."""
    soup = BeautifulSoup(page, "html.parser")
    items, seen_u = [], set()
    for card in soup.select("div.chrono_list__item--teleshow"):
        a = card.select_one("a.chrono_list__item__info__name[href]")
        if not a:
            continue
        link = urljoin(url, a["href"]).split("#")[0]
        title = clean(" ".join(a.find_all(string=True, recursive=False)), 300)
        if not title or link in seen_u:
            continue
        seen_u.add(link)
        sub = a.select_one(".chrono_list__item__info__name__sub")
        item = {"title": title, "subtitle": clean(sub.get_text(" ", strip=True)) if sub else "", "url": link}
        stamp = card.select_one("[data-short-timestamp]")
        try:
            item["ts"] = int(stamp["data-short-timestamp"]) // 1000
        except Exception:
            pass
        items.append(item)
    return items


GITHUB_NEW_DAYS = 14  # берём репозитории, созданные не раньше чем столько дней назад


def from_github_search(url):
    """Поиск по GitHub. Запрос берётся из адреса в sources.txt (параметр q), к нему добавляется
    «создан не раньше N дней назад»: в ленте оказываются новые репозитории, прошедшие условия запроса."""
    q = parse_qs(urlparse(url).query).get("q", [""])[0]
    since = (NOW - timedelta(days=GITHUB_NEW_DAYS)).date().isoformat()
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "media-stalker"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    r = requests.get("https://api.github.com/search/repositories", headers=headers, timeout=TIMEOUT,
                     params={"q": f"{q} created:>={since}", "sort": "created", "order": "desc", "per_page": 30})
    r.raise_for_status()
    LABELS[url] = "GitHub"
    items = []
    for repo in r.json().get("items", []):
        if repo.get("html_url") and repo.get("full_name"):
            items.append({"title": repo["full_name"], "subtitle": clean(repo.get("description")),
                          "url": repo["html_url"]})
    return items


def from_istories(url, page):
    """istories.media/stories/ — раздел «Истории». Настоящие истории имеют адрес /stories/ГГГГ/ММ/ДД/название/,
    а новости (/news/), дела (/cases/) и прочее лежат по другим адресам и отбрасываются.
    В карточке первая ссылка с текстом — заголовок, вторая — подзаголовок."""
    soup = BeautifulSoup(page, "html.parser")
    host = urlparse(url).netloc
    order, texts = [], {}
    for a in soup.find_all("a", href=True):
        href = urljoin(url, a["href"]).split("#")[0].split("?")[0]
        p = urlparse(href)
        if p.netloc != host or not ISTORIES_STORY.match(p.path):
            continue
        tx = clean(a.get_text(" ", strip=True), 300)
        if not tx:
            continue
        if href not in texts:
            order.append(href)
            texts[href] = []
        if tx not in texts[href]:
            texts[href].append(tx)
    return [
        {"title": texts[h][0], "subtitle": texts[h][1] if len(texts[h]) > 1 else "", "url": h}
        for h in order
    ]


def istories_from_rss(url):
    """Запасной путь: общая лента сайта, но только записи с адресом /stories/ГГГГ/..."""
    feed = feedparser.parse(fetch(urljoin(url, "/rss/all.xml")).content)
    return [i for i in from_feed(feed) if ISTORIES_STORY.match(urlparse(i["url"]).path)]


def youtube_videos_only(page, parsed):
    """Лента канала YouTube содержит Shorts; берём ленту «только видео» (UULF…), иначе фильтруем /shorts/."""
    m = re.search(r"channel_id=(UC[\w-]{22})", page)
    if m:
        try:
            alt = feedparser.parse(fetch("https://www.youtube.com/feeds/videos.xml?playlist_id=UULF" + m.group(1)[2:]).content)
            if alt.entries:
                parsed = alt
        except Exception:
            pass
    parsed.entries = [e for e in parsed.entries if "/shorts/" not in (e.get("link") or "")]
    return parsed


def from_dept(url, page):
    """dept.one, рубрика «Рассказываем»: карточки li.tile; ссылка a.absolute-link,
    заголовок .tile__title, аннотация .tile__description, дата .tile__date (только день)."""
    soup = BeautifulSoup(page, "html.parser")
    items, seen_u = [], set()
    for li in soup.select("li.tile"):
        a = li.select_one("a.absolute-link[href]")
        t = li.select_one(".tile__title")
        if not (a and t):
            continue
        link = urljoin(url, a["href"]).split("#")[0]
        title = clean(t.get_text(" ", strip=True), 300)
        if not title or link in seen_u:
            continue
        seen_u.add(link)
        d = li.select_one(".tile__description")
        sub = clean(d.get_text(" ", strip=True).replace("[...]", "")) if d else ""
        items.append({"title": title, "subtitle": sub, "url": link})
    return items


def from_ixbt(url, page):
    """iXBT, рубрика новостей: в карточке ссылка a.stretched-link (пустая), сразу за ней заголовок и лид (div),
    время публикации в time[datetime] (с часовым поясом)."""
    soup = BeautifulSoup(page, "html.parser")
    items, seen_u = [], set()
    for a in soup.select("a.stretched-link[href]"):
        link = urljoin(url, a["href"]).split("#")[0]
        if "/news/20" not in link or link in seen_u:
            continue
        box = a.parent
        divs = [d for d in box.find_all("div", recursive=False)]
        title = clean(divs[0].get_text(" ", strip=True), 300) if divs else clean(a.get("aria-label"), 300)
        if not title:
            continue
        lead = clean(divs[1].get_text(" ", strip=True)) if len(divs) > 1 else ""
        item = {"title": title, "subtitle": lead, "url": link}
        card = box
        for _ in range(6):  # поднимаемся до карточки, где есть время публикации
            card = card.parent
            if card is None:
                break
            tm = card.find("time", attrs={"datetime": True})
            if tm:
                try:
                    item["ts"] = int(datetime.fromisoformat(tm["datetime"]).timestamp())
                except Exception:
                    pass
                break
        seen_u.add(link)
        items.append(item)
    return items


RU_MONTHS = {"января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6, "июля": 7,
             "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12}


def from_bellingcat(url, page):
    """Bellingcat, рубрика News. Сначала пробуем RSS рубрики (там есть описания и точные даты);
    если его нет, берём ссылки вида /news/ГГГГ/ММ/ДД/название/ со страницы, дата читается из самой ссылки."""
    base = url.split("?")[0].rstrip("/")
    try:
        r = fetch(base + "/feed/")
        if r.content[:500].lstrip().lower().startswith((b"<?xml", b"<rss", b"<feed")):
            items = from_feed(feedparser.parse(r.content))
            if items:
                return items
    except Exception as e:
        print(f"[i] bellingcat RSS недоступен: {why(e)}", file=sys.stderr)
    soup = BeautifulSoup(page, "html.parser")
    items, seen_u = [], set()
    for a in soup.find_all("a", href=True):
        link = urljoin(url, a["href"]).split("#")[0]
        m = re.match(r"https?://(?:www\.)?bellingcat\.com/news/(\d{4})/(\d\d)/(\d\d)/[^/]+/?$", link)
        if not m or link in seen_u:
            continue
        title = clean(a.get_text(" ", strip=True), 300)
        if not title:
            continue
        seen_u.add(link)
        item = {"title": title, "subtitle": "", "url": link}
        try:
            item["ts"] = int(datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), 12, tzinfo=timezone.utc).timestamp())
        except ValueError:
            pass
        items.append(item)
    return items


def from_thebell(url, page):
    """The Bell, рубрика «Расследование»: карточки со ссылкой на материал, заголовком и датой вида «2 августа 2026».
    Берём ссылки на материалы (не на рубрики и не на теги), заголовок — самый длинный текст внутри карточки."""
    soup = BeautifulSoup(page, "html.parser")
    items, seen_u = [], set()
    base = urlparse(url)
    for a in soup.find_all("a", href=True):
        link = urljoin(url, a["href"]).split("#")[0].split("?")[0]
        p = urlparse(link)
        if p.netloc.replace("www.", "") != base.netloc.replace("www.", ""):
            continue
        parts = [x for x in p.path.split("/") if x]
        if len(parts) < 2 or parts[0] in ("category", "tag", "author", "page", "about", "search", "subscribe"):
            continue
        if link in seen_u:
            continue
        card = a
        text = ""
        for _ in range(5):  # поднимаемся до карточки, где есть заголовок и дата
            text = card.get_text("\n", strip=True)
            if re.search(r"\d{1,2}\s+[а-я]+\s+20\d\d", text):
                break
            if card.parent is None:
                break
            card = card.parent
        lines = [clean(x, 300) for x in text.split("\n") if x.strip()]
        lines = [x for x in lines if x.lower() != "расследование" and not re.fullmatch(r"\d{1,2}\s+[а-я]+\s+20\d\d", x)]
        title = max(lines, key=len) if lines else ""
        if len(title) < 15:
            continue
        seen_u.add(link)
        item = {"title": title, "subtitle": "", "url": link}
        m = re.search(r"(\d{1,2})\s+([а-я]+)\s+(20\d\d)", card.get_text(" ", strip=True))
        if m and m.group(2) in RU_MONTHS:
            try:
                item["ts"] = int(datetime(int(m.group(3)), RU_MONTHS[m.group(2)], int(m.group(1)), 12, tzinfo=timezone.utc).timestamp())
            except ValueError:
                pass
        rest = [x for x in lines if x != title and len(x) > 30]
        if rest:
            item["subtitle"] = rest[0]
        items.append(item)
    return items


def from_ddosecrets(url, page):
    """DDoSecrets: страница-список статей (у самой статьи списка нет). Карточка: ссылка на /article/..., строка
    «Published by ... on ГГГГ-ММ-ДД чч:мм», усечённое описание. Список не отсортирован по дате, поэтому сортируем сами."""
    soup = BeautifulSoup(page, "html.parser")
    items, seen_u = [], set()
    for a in soup.find_all("a", href=True):
        link = urljoin(url, a["href"]).split("#")[0].split("?")[0]
        if not re.match(r"https?://(?:www\.)?ddosecrets\.org/article/[^/]+/?$", link) or link in seen_u:
            continue
        title = clean(a.get_text(" ", strip=True), 300)
        if not title or title.lower().startswith(("read more", "...")):
            continue
        card, text = a, ""
        for _ in range(4):  # поднимаемся до карточки, где есть строка с датой
            card = card.parent
            if card is None:
                break
            text = card.get_text(" ", strip=True)
            if "Published by" in text or re.search(r"20\d\d-\d\d-\d\d", text):
                break
        seen_u.add(link)
        item = {"title": title, "subtitle": "", "url": link}
        m = re.search(r"(20\d\d)-(\d\d)-(\d\d)(?:\s+(\d\d):(\d\d))?", text or "")
        if m:
            try:
                item["ts"] = int(datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                                          int(m.group(4) or 12), int(m.group(5) or 0), tzinfo=timezone.utc).timestamp())
            except ValueError:
                pass
            desc = text[m.end():]
            desc = re.sub(r"\s*Read more.*$", "", desc, flags=re.S).strip(" .…")
            desc = re.sub(r"^\W+", "", desc)
            if len(desc) > 20:
                item["subtitle"] = clean(desc)
        items.append(item)
    items.sort(key=lambda i: i.get("ts", 0), reverse=True)
    return items[:40]


def collect(url, selector=None):
    """Возвращает (способ, элементы). Способ «html» значит: это кандидаты, их ещё нужно отфильтровать."""
    p = urlparse(url)
    host = p.netloc.lower()
    if host in ("t.me", "telegram.me"):
        return "telegram", from_telegram(url)
    if "youtube.com" in host and "list" in parse_qs(p.query):
        feed = "https://www.youtube.com/feeds/videos.xml?playlist_id=" + parse_qs(p.query)["list"][0]
        parsed = feedparser.parse(fetch(feed).content)
        if parsed.feed.get("title"):
            LABELS[url] = clean(parsed.feed.get("title"), 60)  # подпись: название плейлиста
        return "RSS", from_feed(parsed)
    if host == "api.github.com" and p.path == "/search/repositories":
        return "поиск GitHub", from_github_search(url)
    if host.endswith("techora.ru"):
        return "отдельный разбор techora", techora_items(url)  # без ИИ
    if host.endswith("substack.com") and p.path.startswith("/@"):
        return "отдельный разбор Substack", from_substack(url)
    resp = fetch(url)
    if host.endswith("fbk.info") and "investigations" in p.path:
        return "данные страницы", from_fbk(url, resp.text)
    if host.endswith("vot-tak.tv"):
        return "данные страницы", from_vottak(url, resp.text)
    if host.endswith("tvrain.tv") and p.path.startswith("/teleshow/"):
        return "отдельный разбор Дождя", from_tvrain(url, resp.content)
    if host.endswith("occrp.org"):
        return "отдельный разбор OCCRP", from_occrp(url, resp.text)
    if host.endswith("ddosecrets.org"):
        # у статьи списка нет: берём страницу-список статей про Россию (адрес статьи из sources.txt сюда не подходит)
        lst = "https://ddosecrets.org/country/Russian%20Federation"
        return "отдельный разбор DDoSecrets", from_ddosecrets(lst, fetch(lst).text)
    if host.endswith("bellingcat.com") and "/category/" in p.path:
        return "отдельный разбор Bellingcat", from_bellingcat(url, resp.text)
    if host.endswith("thebell.io") and "/category/" in p.path:
        return "отдельный разбор The Bell", from_thebell(url, resp.text)
    if host.endswith("explainer.one") and p.path.startswith("/category/"):
        return "отдельный разбор Explainer", from_explainer(url, resp.content)
    if host.endswith("dept.one") and p.path.startswith("/category/story"):
        return "отдельный разбор Dept", from_dept(url, resp.content)
    if host.endswith("ixbt.com") and "/news/categories/" in p.path:
        return "отдельный разбор iXBT", from_ixbt(url, resp.content)
    if host.endswith("istories.media") and p.path.rstrip("/") == "/stories":
        items = from_istories(url, resp.content)
        return "istories", items or istories_from_rss(url)
    if resp.content[:500].lstrip().lower().startswith((b"<?xml", b"<rss", b"<feed")):
        return "RSS", from_feed(feedparser.parse(resp.content))  # сама ссылка ведёт на RSS
    soup = BeautifulSoup(resp.text, "html.parser")
    if selector:
        return "селектор", from_html(url, soup, selector)
    parsed = find_feed(url, soup)
    if parsed:
        if "youtube.com" in host and parsed.feed.get("title"):
            LABELS[url] = clean(parsed.feed.get("title"), 60)  # подпись: название канала
        if "youtube.com" in host:
            parsed = youtube_videos_only(resp.text, parsed)
        return "RSS раздела", from_feed(parsed)
    return "html", candidates(url, soup)


def diagnose(src):
    """Коротко описывает, что отдаёт страница, если статьи на ней найти не удалось."""
    try:
        r = fetch(src)
        html = r.text
        soup = BeautifulSoup(html, "html.parser")
        host = urlparse(src).netloc
        hrefs, seen_h = [], set()
        for a in soup.find_all("a", href=True):
            h = urljoin(src, a["href"])
            if urlparse(h).netloc == host and h not in seen_h:
                seen_h.add(h)
                hrefs.append(f"{h}  «{a.get_text(' ', strip=True)[:50]}»")
        marks = [m for m in ("__NEXT_DATA__", "__NUXT__", "application/ld+json", "window.__", 'id="root"', 'id="app"')
                 if m in html]
        scripts = [x["src"] for x in soup.find_all("script", src=True)][:8]
        feeds = [x.get("href") for x in soup.find_all("link", rel="alternate") if x.get("href")][:4]
        body = soup.body.get_text(" ", strip=True)[:200] if soup.body else ""
        return (f"HTTP {r.status_code}, {len(r.content)} байт, тип {r.headers.get('content-type', '?')}\n"
                f"title: {soup.title.get_text(strip=True) if soup.title else '-'}\n"
                f"ссылок на сайте: {len(hrefs)}, тегов article: {len(soup.find_all('article'))}\n"
                f"признаки: {', '.join(marks) or 'нет'}\n"
                f"RSS/alternate: {', '.join(feeds) or 'нет'}\n"
                f"скрипты: {'; '.join(scripts) or 'нет'}\n"
                f"текст страницы: {body or '-'}\n"
                f"первые ссылки:\n" + "\n".join(hrefs[:15]))
    except Exception as e:
        return f"не удалось даже скачать: {why(e)}"


def why(e):
    r = getattr(e, "response", None)
    return f"ошибка {r.status_code}" if r is not None else type(e).__name__


DEFAULT_SECTION = "Расследования"


def load_sources():
    """sources.txt: заголовок раздела в квадратных скобках, под ним ссылки этого раздела."""
    section, out = DEFAULT_SECTION, []
    with open(SOURCES, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip() or DEFAULT_SECTION
            else:
                url, _, selector = line.partition("|")
                out.append((section, url.strip(), selector.strip() or None))
    return out


def load_json(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


# ---------- страница ----------

CSS = """
:root{color-scheme:light}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
background:linear-gradient(135deg,#3b2fd0 0%,#7b24a6 55%,#b01f7e 100%);background-attachment:fixed;color:#1c1b29;
padding:28px 16px 48px}
main{max-width:1480px;margin:0 auto}
h1{color:#fff;font-size:26px;margin:0 0 4px}
.sub{color:rgba(255,255,255,.8);margin:0 0 22px;font-size:14px}
details,.flat{background:rgba(255,255,255,.95);border-radius:16px;margin:0 0 14px;padding:4px 20px}
summary{cursor:pointer;font-weight:600;font-size:17px;padding:14px 0;list-style-position:outside}
.n{display:inline-block;background:#4a2fc4;color:#fff;border-radius:10px;padding:0 8px;font-size:13px;margin-left:6px}
h3{font-size:13px;text-transform:uppercase;letter-spacing:.04em;color:#6b6880;margin:14px 0 6px}
ul{list-style:none;margin:0 0 12px;padding:0}
li{position:relative;padding:10px 40px 10px 0;border-top:1px solid #ecebf3}
li a{color:#3a22b0;font-weight:600;text-decoration:none;font-size:16px;line-height:1.35}
li a:hover{text-decoration:underline}
li p{margin:4px 0 0;color:#4b4960;font-size:14px;line-height:1.45}
.stack{display:flex;flex-direction:column;gap:32px}
.flat .more{font-size:13px;font-weight:600}
.top{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;flex-wrap:wrap}
.top .sheetbtn{margin:2px 0 0;white-space:nowrap}
.btns{display:flex;gap:10px;flex-wrap:wrap}
.warn{display:inline-flex;align-items:center;justify-content:center;width:26px;height:26px;margin-left:12px;border-radius:50%;background:#ff3b5c;color:#fff;font-size:17px;font-weight:800;text-decoration:none;vertical-align:middle;box-shadow:0 0 0 4px rgba(255,59,92,.28)}
.warn:hover{background:#e0213f}
.sheetbtn{display:inline-block;margin:4px 0 18px;padding:9px 16px;border-radius:8px;background:#1f2937;color:#fff;text-decoration:none;font-weight:600}
.sheetbtn:hover{background:#374151}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,380px),1fr));gap:24px;align-items:start}
h2{color:#fff;font-size:21px;margin:0 0 12px}
h2 .n{background:rgba(255,255,255,.22)}
.sv{position:absolute;right:0;top:8px;border:0;background:none;font-size:21px;line-height:1;cursor:pointer;color:#8a86a3;padding:4px}
.sv:hover{color:#4a2fc4}
.sv.on{color:#d99a00}
.sv.del{right:34px;font-size:17px;top:10px}
.sv.del:hover{color:#d12b4a}
.saved-card{background:rgba(255,255,255,.95);border-radius:16px;padding:4px 20px}
.saved-card ul{margin:0}
.saved-card li:first-child{border-top:0}
.src{font-size:12px;color:#6b6880;margin:3px 0 0}
li.new{background:#fff3c2;border-radius:10px;padding-left:12px;margin:0 -12px;border-top-color:transparent}
.srcl{font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.04em;color:#6b6880;margin:0 0 4px}
.tools{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
.tools button{border:0;border-radius:12px;padding:8px 14px;background:rgba(255,255,255,.22);color:#fff;cursor:pointer;font-size:13px}
.tools button:hover{background:rgba(255,255,255,.34)}
.hint{color:#6b6880;font-size:14px;margin:14px 0}
.note{color:rgba(255,255,255,.75);font-size:12px;margin:8px 0 0}
.empty{background:rgba(255,255,255,.95);border-radius:16px;padding:18px 20px;margin:0 0 14px}
"""


def esc(s):
    return html.escape(s, quote=True)


def day_block(day, sources, is_open, interactive=True):
    n = sum(len(v) for v in sources.values())
    label = "" if day is None else ("Сегодня" if day == TODAY else datetime.fromisoformat(day).strftime("%d.%m.%Y"))
    parts = ["<div class='flat'>"] if day is None else [f"<details{' open' if is_open else ''}><summary>{label}<span class='n'>{n}</span></summary>"]
    for src, items in sources.items():
        parts.append(f"<h3>{esc(label_of(src))}</h3><ul>")
        for i in items:
            sub = f"<p>{esc(i['subtitle'])}</p>" if i.get("subtitle") else ""
            btn = "<button class='sv add' title='Сохранить' aria-label='Сохранить'>☆</button>" if interactive else ""
            parts.append(
                f"<li data-url='{esc(i['url'])}' data-title='{esc(i['title'])}' "
                f"data-sub='{esc(i.get('subtitle') or '')}' data-src='{esc(label_of(src))}'>"
                f"<a href='{esc(i['url'])}' target='_blank' rel='noopener'>{esc(i['title'])}</a>{btn}{sub}</li>"
            )
        parts.append("</ul>")
    parts.append("</div>" if day is None else "</details>")
    return "".join(parts)


def sort_key(item, day):
    """Время для сортировки: дата публикации; если её нет, время находки; для старых записей начало дня сбора."""
    return item.get("ts") or item.get("added") or datetime.fromisoformat(day).timestamp()


def flat_block(entries, interactive=True, new_after=None, deletable=False):
    """Одна общая лента колонки: (источник, публикация) в порядке от новых к старым."""
    parts = ["<div class='flat'><ul>"]
    for src, i in entries:
        sub = f"<p>{esc(i['subtitle'])}</p>" if i.get("subtitle") else ""
        if interactive and i.get("tool"):  # у репозиториев под абзацем ссылка на подробный разбор на странице инструментов
            sub += f"<p><a class='more' href='tools.html#{esc(i['tool'])}' target='_blank' rel='noopener'>Подробный разбор →</a></p>"
        btn = "<button class='sv add' title='Сохранить' aria-label='Сохранить'>☆</button>" if interactive else ""
        if interactive and deletable:
            btn += "<button class='sv del' title='Скрыть со страницы' aria-label='Скрыть'>✕</button>"
        parts.append(
            f"<li{' class=\'new\'' if new_after and (i.get('added') or 0) >= new_after else ''} "
            f"data-url='{esc(i['url'])}' data-title='{esc(i['title'])}' "
            f"data-sub='{esc(i.get('subtitle') or '')}' data-src='{esc(label_of(src))}'>"
            f"<div class='srcl'>{esc(label_of(src))}</div>"
            f"<a href='{esc(i['url'])}' target='_blank' rel='noopener'>{esc(i['title'])}</a>{btn}{sub}</li>"
        )
    parts.append("</ul></div>")
    return "".join(parts)


SAVED_HTML = (
    "<section><h2>Сохраненное<span class='n' id='saved-n'>0</span></h2>"
    "<div class='saved-card'><ul id='saved-list'></ul>"
    "<p class='hint' id='saved-empty'>Пока ничего не сохранено. Нажмите ☆ рядом с публикацией, "
    "и она появится здесь.</p></div>"
    "<div class='tools'><button id='saved-export'>Скопировать список</button>"
    "<button id='saved-import'>Вставить список</button>"
    "<button id='saved-clear'>Очистить всё</button></div>"
    "<p class='note'>Список хранится только в этом браузере на этом устройстве.</p></section>"
)

SAVED_JS = r"""
<script>
(function () {
  var KEY = 'digest_saved_v1';
  function load() {
    try { var v = JSON.parse(localStorage.getItem(KEY) || '[]'); return Array.isArray(v) ? v : []; }
    catch (e) { return []; }
  }
  function store(list) {
    try { localStorage.setItem(KEY, JSON.stringify(list)); return true; }
    catch (e) { alert('Не удалось сохранить: браузер не разрешает хранить данные на этой странице.'); return false; }
  }
  function isUrl(u) { return typeof u === 'string' && /^https?:\/\//i.test(u); }

  function syncStars() {
    var urls = load().map(function (x) { return x.url; });
    document.querySelectorAll('.sv.add').forEach(function (b) {
      var on = urls.indexOf(b.closest('li').dataset.url) >= 0;
      b.classList.toggle('on', on);
      b.textContent = on ? '★' : '☆';
      b.title = on ? 'Убрать из сохранённого' : 'Сохранить';
    });
  }

  function renderSaved() {
    var list = load(), ul = document.getElementById('saved-list');
    ul.textContent = '';
    document.getElementById('saved-n').textContent = list.length;
    document.getElementById('saved-empty').style.display = list.length ? 'none' : '';
    list.forEach(function (it) {
      var li = document.createElement('li');
      li.dataset.url = it.url;
      var a = document.createElement('a');
      a.href = it.url; a.target = '_blank'; a.rel = 'noopener'; a.textContent = it.title;
      var rm = document.createElement('button');
      rm.className = 'sv rm'; rm.title = 'Удалить из сохранённого'; rm.textContent = '✕';
      li.appendChild(a); li.appendChild(rm);
      if (it.sub) { var p = document.createElement('p'); p.textContent = it.sub; li.appendChild(p); }
      if (it.src) { var s = document.createElement('p'); s.className = 'src'; s.textContent = it.src; li.appendChild(s); }
      ul.appendChild(li);
    });
  }

  var HKEY = 'digest_hidden_v1';
  function hiddenList() {
    try { var v = JSON.parse(localStorage.getItem(HKEY) || '[]'); return Array.isArray(v) ? v : []; }
    catch (e) { return []; }
  }
  function applyHidden() {
    var h = hiddenList();
    document.querySelectorAll('li[data-url]').forEach(function (li) {
      if (li.querySelector('.sv.del') && h.indexOf(li.dataset.url) >= 0) li.style.display = 'none';
    });
  }
  function refresh() { syncStars(); renderSaved(); }

  document.addEventListener('click', function (e) {
    var t = e.target;
    if (t.classList.contains('del')) {
      var li0 = t.closest('li'), h = hiddenList();
      if (h.indexOf(li0.dataset.url) < 0) h.push(li0.dataset.url);
      try { localStorage.setItem(HKEY, JSON.stringify(h)); } catch (e) {}
      li0.style.display = 'none';
      return;
    }
    if (t.classList.contains('add')) {
      var li = t.closest('li'), url = li.dataset.url, list = load();
      var i = list.findIndex(function (x) { return x.url === url; });
      if (i >= 0) list.splice(i, 1);
      else list.unshift({ url: url, title: li.dataset.title, sub: li.dataset.sub, src: li.dataset.src, ts: Date.now() });
      if (store(list)) refresh();
    } else if (t.classList.contains('rm')) {
      var url2 = t.closest('li').dataset.url;
      if (store(load().filter(function (x) { return x.url !== url2; }))) refresh();
    } else if (t.id === 'saved-clear') {
      if (load().length && confirm('Удалить все сохранённые публикации?')) { if (store([])) refresh(); }
    } else if (t.id === 'saved-export') {
      var text = JSON.stringify(load());
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(function () { alert('Список скопирован.'); },
          function () { prompt('Скопируйте список:', text); });
      } else { prompt('Скопируйте список:', text); }
    } else if (t.id === 'saved-import') {
      var raw = prompt('Вставьте ранее скопированный список:');
      if (!raw) return;
      try {
        var incoming = JSON.parse(raw), cur = load();
        var have = {}; cur.forEach(function (x) { have[x.url] = 1; });
        incoming.forEach(function (x) {
          if (x && isUrl(x.url) && typeof x.title === 'string' && !have[x.url]) {
            cur.push({ url: x.url, title: x.title, sub: String(x.sub || ''), src: String(x.src || ''), ts: x.ts || Date.now() });
            have[x.url] = 1;
          }
        });
        if (store(cur)) refresh();
      } catch (err) { alert('Не удалось прочитать список: проверьте, что вставлен весь текст.'); }
    }
  });
  applyHidden();
  refresh();
})();
</script>
"""


UNDER_SECTION = {"Авиация": "OSINT-инструменты"}  # раздел показывается в той же колонке, под указанным
UNDER_SAVED = {"Утечки"}  # разделы, которые показываются не отдельной колонкой, а под «Сохраненным»


def digest_day():
    """Дата «дня дайджеста»: меняется в 18:00 по Праге, а не в полночь. По ней решаем, какие дни ещё хранить."""
    return (NOW if NOW.hour >= 18 else NOW - timedelta(days=1)).date()


def hidden(src, item):
    """Не показываем Shorts и старые видео YouTube (попали в ленту при смене источника)."""
    if "/shorts/" in item["url"]:
        return True
    if "youtube.com" in src and item.get("ts"):  # старые видео: тот же срок, что у остальных, смена в 18:00
        first = datetime.combine(digest_day() - timedelta(days=HISTORY_DAYS - 1), datetime.min.time(), tzinfo=TZ)
        return item["ts"] < first.timestamp()
    return False


def render_page(history, section_of, note="", failed=(), interactive=True, report=None):
    cols, under, html_of = [], [], {}
    for sec in dict.fromkeys(section_of.values()):
        if interactive and sec in SHEET_SECTIONS:
            continue  # этот раздел ведётся в Google Таблице, на странице только кнопка
        days = []
        for d in sorted(history, reverse=True):
            srcs = {u: it for u, it in history[d].items() if it and section_of.get(u) == sec}
            if srcs:
                days.append((d, srcs))
        # счётчик: сколько публикаций робот добавил после последних 18:00 по Праге
        cut = NOW.replace(hour=18, minute=0, second=0, microsecond=0)
        if NOW < cut:
            cut -= timedelta(days=1)
        last_n = sum(1 for _, srcs in days for u, its in srcs.items() for i in its
                     if not hidden(u, i) and (i.get("added") or 0) >= cut.timestamp())
        badge = f"+{last_n} с 18:00" + ("" if cut.date() == NOW.date() else f" ({cut:%d.%m})")
        col = [f"<section><h2>{esc(sec)}<span class='n'>{badge}</span></h2>"]
        entries, seen_u = [], set()
        for d, srcs in days:  # одна общая лента колонки, дальше сортируем по времени публикации
            for u, its in srcs.items():
                for i in its:
                    if hidden(u, i):
                        continue
                    if i["url"] not in seen_u:
                        seen_u.add(i["url"])
                        entries.append((sort_key(i, d), u, i))
        entries.sort(key=lambda e: e[0], reverse=True)  # сортировка устойчивая: при равенстве порядок сохраняется
        if entries:
            col.append(flat_block([(u, i) for _, u, i in entries], interactive, YELLOW_CUT or cut.timestamp(), True))
        col.append("</section>")
        html_of[sec] = "".join(col)
    for sec, h in html_of.items():
        if interactive and sec in UNDER_SAVED:
            under.append(h)
        elif sec in UNDER_SECTION and UNDER_SECTION[sec] in html_of:
            continue  # выводится вместе с разделом-хозяином колонки
        else:
            below = [html_of[k] for k, host in UNDER_SECTION.items() if host == sec and k in html_of]
            cols.append("<div class='stack'>" + h + "".join(below) + "</div>" if below else h)
    if interactive:
        cols.append("<div class='stack'>" + SAVED_HTML + "".join(under) + "</div>")
    body = []
    if note:
        body.append(f"<div class='empty'>{esc(note)}</div>")
    sheet_url = os.getenv("SHEET_URL")
    sheet_btn = ""
    if interactive and sheet_url and SHEET_SECTIONS:
        sheet_btn = (f"<a class='sheetbtn' href='{esc(sheet_url)}' target='_blank' rel='noopener'>"
                     f"{esc(next(iter(SHEET_SECTIONS)))} →</a>")
    tools_url = os.getenv("SHEET_URL_TOOLS")
    if interactive and tools_url:
        sheet_btn += (f"<a class='sheetbtn' href='{esc(tools_url)}' target='_blank' rel='noopener'>Инструменты →</a>")
    if sheet_btn:
        sheet_btn = f"<div class='btns'>{sheet_btn}</div>"
    warn = ""
    if interactive and failed:
        tip = "Не удалось прочитать: " + ", ".join(urlparse(u).netloc + urlparse(u).path for u, _ in failed)
        warn = f"<a class='warn' href='#errors' title='{esc(tip)}'>!</a>"
    body.append("<div class='grid'>" + "".join(cols) + "</div>")
    if interactive and report:
        rows = []
        for u, r in report.items():
            ex = "; ".join("«" + esc(t) + "»" for t in r["sample"])
            rows.append(
                f"<li><b>{esc(urlparse(u).netloc + urlparse(u).path)}</b><p>{esc(r['mode'])}: "
                f"найдено {r['found']}, новых {r['new']}" + (f"<br>примеры: {ex}" if ex else "") + "</p></li>"
            )
        body.append(
            "<details class='diag' style='margin-top:20px'><summary>Проверка источников "
            f"<span class='n'>{len(report)}</span></summary><ul style='margin:0 0 12px'>" + "".join(rows) + "</ul></details>"
        )
    if failed:
        names = ", ".join(esc(urlparse(u).netloc + urlparse(u).path) + f" ({esc(w)})" for u, w in failed)
        body.append(f"<p class='sub' id='errors' style='margin-top:20px'>Не удалось прочитать: {names}</p>")
        for u, d in DIAG.items():
            body.append(
                "<details class='diag' style='margin-top:10px'><summary>Что видит робот: "
                f"{esc(urlparse(u).netloc)}</summary><pre style='white-space:pre-wrap;word-break:break-all;"
                f"font-size:12px'>{esc(d)}</pre></details>"
            )
    return (
        "<!doctype html><html lang='ru'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<meta name='robots' content='noindex, nofollow'>"
        "<title>Media Stalker</title>"
        f"<style>{CSS}</style></head><body><main>"
        f"<div class='top'><div><h1>Media Stalker{warn}</h1>"
        f"<p class='sub'>Обновлено {NOW:%d.%m.%Y в %H:%M} (Прага)</p></div>{sheet_btn}</div>"
        + "".join(body)
        + "</main>" + (SAVED_JS if interactive else "") + "</body></html>"
    )


def render_text(results, section_of):
    lines = [f"Новые публикации — {NOW:%d.%m.%Y}", ""]
    for sec in dict.fromkeys(section_of.values()):
        srcs = {u: it for u, it in results.items() if section_of.get(u) == sec}
        if not srcs:
            continue
        lines += [f"=== {sec} ===", ""]
        for src, items in srcs.items():
            lines.append(label_of(src))
            for i in items:
                lines.append(f"• {i['title']}")
                if i.get("subtitle"):
                    lines.append(f"  {i['subtitle']}")
                lines.append(f"  {i['url']}")
                lines.append("")
    return "\n".join(lines)


# ---------- доставка (по желанию) ----------

def send_telegram(text):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return
    for i in range(0, len(text), 3900):
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat, "text": text[i:i + 3900], "disable_web_page_preview": True},
            timeout=TIMEOUT,
        )


def send_email(body_html):
    host, to = os.getenv("SMTP_HOST"), os.getenv("MAIL_TO")
    if not (host and to):
        return
    user, pwd = os.getenv("SMTP_USER", ""), os.getenv("SMTP_PASS", "")
    msg = MIMEText(body_html, "html", "utf-8")
    msg["Subject"] = f"Новые публикации — {NOW:%d.%m.%Y}"
    msg["From"] = user or to
    msg["To"] = to
    with smtplib.SMTP_SSL(host, int(os.getenv("SMTP_PORT", "465"))) as s:
        if user:
            s.login(user, pwd)
        s.send_message(msg)


# ---------- главный запуск ----------

def recent_items(mode, items, src, section, n):
    """Последние n материалов источника (для ручного запуска «показать последние»)."""
    if mode == "telegram":
        pool = items[-n:][::-1]  # страница канала идёт от старых постов к новым
    elif mode == "html":
        if os.getenv("ANTHROPIC_API_KEY"):
            picks = llm_pick(src, section, items[:40])
            out = []
            for i, t, sub in (picks or [])[:n]:
                c = dict(items[i])
                if t:
                    c["title"], c["subtitle"] = t, sub or c.get("subtitle", "")
                out.append(c)
            return out
        pool = [i for i in items if i.get("in_main")][:n]
    else:
        pool = items[:n]
    return [dict(i) for i in pool]


def sheet_row(item, day):
    ts = item.get("ts")
    when = datetime.fromtimestamp(ts, TZ) if ts else datetime.fromisoformat(day)
    return {"date": f"{when:%d.%m.%Y}", "title": item["title"], "subtitle": item.get("subtitle") or "", "url": item["url"]}


SHEET_ERRORS = []  # причины сбоев отправки в Google Таблицу за этот запуск


def push_sheet(queue, sheet=None):
    """Отправляет накопленные строки в Google Таблицу (скрипт Apps Script принимает их и ставит наверх).
    Возвращает оставшуюся очередь: пустую при успехе, прежнюю при ошибке, чтобы ничего не потерялось."""
    hook, token = os.getenv("SHEET_WEBHOOK"), os.getenv("SHEET_TOKEN")
    if not queue:
        return queue
    if not (hook and token):
        print("[!] Таблица: не заданы SHEET_WEBHOOK и SHEET_TOKEN, строки ждут в очереди", file=sys.stderr)
        SHEET_ERRORS.append("не заданы SHEET_WEBHOOK и SHEET_TOKEN")
        return queue
    try:
        payload = {"token": token, "rows": queue}
        if sheet:
            payload["sheet"] = sheet  # без имени строки идут на первый лист («Взломы»)
        r = requests.post(hook, json=payload, timeout=90)
        data = r.json()
        if data.get("ok"):
            print(f"Таблица: отправлено {len(queue)}, добавлено новых {data.get('added')}")
            return []
        print(f"[!] Таблица: ответ скрипта {data}", file=sys.stderr)
        SHEET_ERRORS.append(f"скрипт ответил {data.get('error') or data}")
    except Exception as e:
        print(f"[!] Таблица: не удалось отправить ({e}), строки ждут в очереди", file=sys.stderr)
        SHEET_ERRORS.append(f"не удалось отправить: {why(e)}")
    return queue


def main():
    state = load_json(STATE, {})
    history = load_json(HISTORY, {})
    TOOLS.update(load_json(TOOLS_PATH, {}))
    results, baselined, failed, report = {}, 0, [], {}
    sources = load_sources()
    section_of = {u: sec for sec, u, _ in sources}
    use_ai = bool(os.getenv("ANTHROPIC_API_KEY"))
    raw_recent = (os.getenv("RECENT") or "0").strip()
    recent_n = min(int(raw_recent), 10) if raw_recent.isdigit() else 0

    for _, src, selector in sources:
        try:
            mode, items = collect(src, selector)
        except Exception as e:
            print(f"[!] {src}: {e}", file=sys.stderr)
            failed.append((src, why(e)))
            continue
        if not items:
            print(f"[!] {src}: статьи не найдены", file=sys.stderr)
            failed.append((src, "статьи не найдены"))
            DIAG[src] = diagnose(src)
            print(DIAG[src], file=sys.stderr)
            continue
        if mode == "istories":
            # оставляем в ленте только материалы раздела /stories/ (новости, попавшие туда раньше, убираем)
            for d in history:
                if src in history[d]:
                    history[d][src] = [i for i in history[d][src] if ISTORIES_STORY.match(urlparse(i["url"]).path)]
        label = mode
        if mode == "html":
            label = "HTML + ИИ-фильтр" if use_ai else "HTML (без ИИ)"
        elif mode == "istories":
            label = "отдельный разбор: только материалы /stories/"
        rep = report[src] = {"mode": label, "found": len(items), "new": 0, "sample": []}
        known = state.get(src)
        urls = [i["url"] for i in items]
        extra = recent_items(mode, items, src, section_of[src], recent_n) if recent_n else []

        if known is None:
            # Первый запуск для источника: запоминаем текущие статьи, ничего не выдаём.
            if mode == "html" and use_ai:
                picks = llm_pick(src, section_of[src], items[:60])
                rep["sample"] = [t or items[i]["title"] for i, t, _ in (picks or [])[:3]]
            else:
                rep["sample"] = [i["title"] for i in items[:3]]
            if extra:
                for i in extra:
                    enrich(i, section_of[src])
                results[src] = extra
                rep["new"] = len(extra)
            state[src] = urls
            baselined += 1
            print(f"[i] {src}: первый запуск, запомнено {len(urls)} статей")
            continue

        known_set = set(known)
        unseen = [i for i in items if i["url"] not in known_set]
        if mode == "html":
            unseen = unseen[:MAX_CANDIDATES]
            if use_ai:
                picks = llm_pick(src, section_of[src], unseen) if unseen else []
                if picks is None:
                    # ИИ не ответил: ничего не запоминаем, попробуем в следующий раз
                    failed.append((src, "ИИ не ответил"))
                    continue
                new = []
                for i, t, sub in picks:
                    c = dict(unseen[i])
                    if t:
                        c["title"], c["subtitle"] = t, sub or c.get("subtitle", "")
                    new.append(c)
            else:
                new = [i for i in unseen if i.get("in_main")]
        else:
            new = unseen
        # посты без слов-ключей (канал инструментов): новые отдаём ИИ на оценку, служебные поля убираем
        kept = []
        for i in new:
            if i.get("maybe") and not ai_is_tool(i):
                continue
            for k in ("maybe", "kw", "ai_text"):
                i.pop(k, None)
            kept.append(i)
        new = kept[:MAX_NEW_PER_SOURCE]
        if extra:
            have = {i["url"] for i in new}
            new += [i for i in extra if i["url"] not in have]
        for i in new:
            enrich(i, section_of[src])
        if new:
            results[src] = new
        rep["new"] = len(new)
        rep["sample"] = [i["title"] for i in new[:2]]
        state[src] = list(dict.fromkeys(urls + known))[:MAX_SEEN_PER_SOURCE]

    # повтор ИИ-разбора: инструменты, у которых он не получился (метка ai_failed), и сегодняшние репозитории без разбора
    for d, srcs in history.items():
        for src, its in srcs.items():
            if section_of.get(src) not in TOOLS_SECTIONS:
                continue
            for i in its:
                if urlparse(i["url"]).netloc != "github.com" or i.get("tool"):
                    continue
                if i.get("ai_failed") or d == TODAY:
                    if summarize_repo(i):
                        i.pop("in_sheet", None)  # новое описание уйдёт в таблицу (если строку там удалить)
    for srcs in history.get(TODAY, {}).values():  # материалы Проекта, найденные сегодня до этой правки
        for i in srcs:
            if urlparse(i["url"]).netloc.endswith("proekt.media") and not i.get("sub_fixed"):
                proekt_subtitle(i)
    for msg in SHEET_ERRORS[:2]:
        failed.append(("https://docs.google.com/spreadsheets", msg))
    for msg in AI_ERRORS[:3]:
        failed.append(("https://api.anthropic.com", msg))
    if results:
        day = history.setdefault(TODAY, {})
        for src, items in results.items():
            if section_of.get(src) in SHEET_SECTIONS:
                continue
            have = {i["url"] for i in day.get(src, [])}
            fresh = [i for i in items if i["url"] not in have]
            for i in fresh:
                i["added"] = int(time.time())  # когда робот нашёл (если даты публикации нет)
                for k in ("maybe", "kw", "ai_text"):
                    i.pop(k, None)
            day[src] = fresh + day.get(src, [])  # свежие сверху
    # порядок как на сайте-источнике: в state[src] адреса идут в порядке страницы (новые первыми)
    for d in history:
        for src, its in history[d].items():
            pos = {u: n for n, u in enumerate(state.get(src, []))}
            its.sort(key=lambda i: pos.get(i["url"], 10**9))
    keep_from = (digest_day() - timedelta(days=HISTORY_DAYS - 1)).isoformat()  # старые дни уходят только в 18:00
    history = {d: history[d] for d in sorted(history) if d >= keep_from}
    for n in set(SECTION_DAYS.values()):  # короткий срок для отдельных разделов
        keep = set(sorted(history)[-n:])
        for d in history:
            if d not in keep:
                for src in list(history[d]):
                    if SECTION_DAYS.get(section_of.get(src)) == n:
                        del history[d][src]

    # разделы для Google Таблицы: новое и то, что уже лежало в ленте, уходит в таблицу и со страницы убирается
    queue = load_json(SHEET_QUEUE, [])
    have = {r["url"] for r in queue}
    fresh = []
    for src, items in results.items():
        if section_of.get(src) in SHEET_SECTIONS:
            fresh += [sheet_row(i, TODAY) for i in items if i["url"] not in have]
    for d in sorted(history, reverse=True):
        for src in list(history[d]):
            if section_of.get(src) in SHEET_SECTIONS:
                fresh += [sheet_row(i, d) for i in history[d][src] if i["url"] not in have]
                del history[d][src]
    seen_rows = set()
    queue = [r for r in fresh + queue if not (r["url"] in seen_rows or seen_rows.add(r["url"]))]  # новые сверху
    queue = push_sheet(queue)
    save_json(SHEET_QUEUE, queue)

    # инструменты: остаются на странице 3 дня (как все разделы) и сразу копируются в таблицу «Инструменты»
    tq = load_json(TOOLS_QUEUE, [])
    have_t = {r["url"] for r in tq}
    cand = []
    for d in sorted(history, reverse=True):
        for src, its in history[d].items():
            if section_of.get(src) in TOOLS_SECTIONS:
                cand += [(d, i) for i in its if not i.get("in_sheet") and i["url"] not in have_t]
    rows = []
    for d, i in cand:
        i["category"] = tool_category(i)
        rows.append(tool_row(i, d))
    sending = rows + tq
    tq = push_sheet(sending, TOOLS_SHEET)
    if sending and not tq:  # таблица подтвердила приём: только теперь помечаем (повторы таблица сама отбрасывает по ссылке)
        sent = {r["url"] for r in sending}
        for d in history:
            for src, its in history[d].items():
                if section_of.get(src) in TOOLS_SECTIONS:
                    for i in its:
                        if i["url"] in sent:
                            i["in_sheet"] = True
    save_json(TOOLS_QUEUE, tq)

    save_json(STATE, state)
    save_json(HISTORY, history)
    save_json(TOOLS_PATH, TOOLS)

    global YELLOW_CUT
    YELLOW_CUT = yellow_boundary()

    note = ""
    if baselined and not any(history.values()):
        note = "Источники подключены, текущие статьи запомнены. Новые публикации появятся после следующего запуска."
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(render_page(history, section_of, note, failed, report=report))
    with open(os.path.join(OUT_DIR, "tools.html"), "w", encoding="utf-8") as f:
        f.write(render_tools_page(TOOLS))

    if not results:
        print("Новых публикаций нет.")
        return
    text = render_text(results, section_of)
    print(text)
    send_telegram(text)
    send_email(render_page({TODAY: results}, section_of, interactive=False))


if __name__ == "__main__":
    main()
