#!/usr/bin/env python3
"""OrizzontiSconti: importa @pallok (ultime 48 ore, Europe/Rome), genera card,
salva dati/immagini nel repo e pubblica su Telegram. Nessun segreto nei file:
il token arriva solo dalla variabile d'ambiente TELEGRAM_BOT_TOKEN."""
import argparse, hashlib, html, json, os, re, sys, textwrap, unicodedata
import urllib.error, urllib.parse, urllib.request, uuid
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

ROME = ZoneInfo("Europe/Rome")
ROOT = Path(__file__).resolve().parent.parent
TAG = os.environ.get("AMAZON_TAG", "orizzontiscon-21")
CHANNEL = os.environ.get("TELEGRAM_CHANNEL", "@orizzontisconti")
SOURCE_URLS = [u.strip() for u in os.environ.get("SOURCE_URLS", "https://t.me/s/pallok,https://t.me/s/ultimaofferta").split(",") if u.strip()]
RAW_BASE = "https://raw.githubusercontent.com/gipacu83/orizzontisconti-data/main"
MAX_NEW = int(os.environ.get("MAX_NEW_PER_RUN", "40"))
MAX_TELEGRAM = int(os.environ.get("MAX_TELEGRAM_PER_RUN", "10"))
UA = {"User-Agent": "Mozilla/5.0 (compatible; OrizzontiSconti/2.0)"}

# ---------- util ----------
def now_rome():
    return datetime.now(ROME)

def iso(dt):
    return dt.astimezone(ROME).isoformat(timespec="seconds")

def load_json(path, fallback):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return fallback

def save_json(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)

def money(v):
    if v is None: return ""
    return f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " €"

def parse_price(raw):
    raw = raw.strip().replace(".", "").replace(",", ".")
    try: return round(float(raw), 2)
    except ValueError: return None

# ---------- parsing Telegram preview ----------
class Node:
    def __init__(self, tag, attrs):
        self.tag, self.attrs, self.children = tag, dict(attrs), []
    def text(self):
        out = []
        for c in self.children:
            out.append(c if isinstance(c, str) else c.text())
        return "".join(out)
    def find_all(self, pred):
        found = [self] if pred(self) else []
        for c in self.children:
            if isinstance(c, Node): found += c.find_all(pred)
        return found

class Dom(HTMLParser):
    VOID = {"br","img","hr","meta","link","input"}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("root", {}); self.stack = [self.root]
    def handle_starttag(self, tag, attrs):
        n = Node(tag, attrs); self.stack[-1].children.append(n)
        if tag not in self.VOID: self.stack.append(n)
    def handle_startendtag(self, tag, attrs):
        self.stack[-1].children.append(Node(tag, attrs))
    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]; break
    def handle_data(self, data):
        self.stack[-1].children.append(data)

def has_class(node, name):
    return name in (node.attrs.get("class") or "").split()

def marked_text(node, links):
    """Testo con [[LINKn]] al posto dei link e **grassetto** preservato."""
    parts = []
    def walk(n):
        if isinstance(n, str):
            parts.append(n); return
        if n.tag == "br":
            parts.append("\n"); return
        if n.tag == "a" and n.attrs.get("href"):
            links.append(html.unescape(n.attrs["href"]))
            parts.append(f" [[LINK{len(links)-1}]] ")
            return
        if n.tag in ("b", "strong"): parts.append("**")
        if n.tag in ("s", "del", "strike"): parts.append("~~")
        for c in n.children: walk(c)
        if n.tag in ("b", "strong"): parts.append("**")
        if n.tag in ("s", "del", "strike"): parts.append("~~")
        if n.tag in ("p", "div"): parts.append("\n")
    walk(node)
    txt = "".join(parts)
    txt = re.sub(r"[ \t]+", " ", txt)
    txt = re.sub(r"\n\s*\n+", "\n", txt)
    return txt.strip()

def parse_messages(page_html):
    dom = Dom(); dom.feed(page_html)
    msgs = []
    for node in dom.root.find_all(lambda n: "data-post" in n.attrs):
        post_id = node.attrs.get("data-post", "")
        times = node.find_all(lambda n: n.tag == "time" and n.attrs.get("datetime"))
        texts = node.find_all(lambda n: has_class(n, "tgme_widget_message_text"))
        if not times or not texts: continue
        links = []
        text = marked_text(texts[0], links)
        # pulsanti inline sotto il messaggio
        for a in node.find_all(lambda n: n.tag == "a" and has_class(n, "tgme_widget_message_inline_button")):
            href = html.unescape(a.attrs.get("href") or "")
            if href and href not in links:
                links.append(href); text += f"\n[[LINK{len(links)-1}]]"
        try:
            dt = datetime.fromisoformat(times[0].attrs["datetime"].replace("Z", "+00:00"))
        except ValueError:
            continue
        photo = None
        for n in node.find_all(lambda x: "telesco.pe" in (x.attrs.get("style") or "")):
            m = re.search(r"background-image:url\('([^']+)'\)", n.attrs.get("style") or "")
            if m: photo = html.unescape(m.group(1)); break
        msgs.append({"id": post_id, "datetime": dt, "text": text, "links": links, "photo": photo})
    return msgs

# ---------- estrazione offerte ----------
BAD_MARKERS = ("prezzo aumentato", "offerta scaduta", "scaduta", "terminata",
               "non disponibile", "esaurita", "prezzo tornato")
CODE_RE = re.compile(r"(?:codice|code|coupon)\s*(?:sconto\s*)?[:\-]?\s*([A-Z0-9]{5,20})\b")
PRICE_RE = re.compile(r"(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2})\s*€")

def strip_emoji(text):
    text = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]", "", str(text or ""))
    return re.sub(r"\s+", " ", text).strip()

def clean_title(raw):
    t = re.sub(r"\*\*|~~", "", raw)
    t = re.sub(r"^[^\wÀ-ÿ]+", "", t).strip(" -–—:👉")
    t = re.sub(r"\s+", " ", t)
    return t[:140]

def guess_category(text):
    t = text.lower()
    rules = [
        ("Tecnologia", "smartphone iphone samsung xiaomi cuffie auricolari laptop notebook monitor tv ssd micro sd tablet console playstation xbox router smartwatch rtx omen gaming"),
        ("Casa e cucina", "cucina padella pentola friggitrice aspirapolvere robot caffè bialetti olio asse da stiro tumbler borraccia lampada materasso"),
        ("Moda", "scarpe sneakers adidas nike puma giacca bomber cintura maglia pantaloni vestito borsa occhiali"),
        ("Sport", "running palestra manubri bici bicicletta trekking zaino sport"),
        ("Bellezza", "profumo crema shampoo balsamo trucco skincare massaggiatore"),
        ("Bambini", "bambini neonato giocattolo lego peluche"),
        ("Animali", "cane gatto crocchette lettiera acquario"),
        ("Auto e fai da te", "auto trapano avvitatore utensili presa multipla hama cavo caricatore"),
    ]
    for cat, words in rules:
        if any(re.search(r"\b" + re.escape(w) + r"\b", t) for w in words.split()): return cat
    return "Altro"

def extract_prices(segment):
    low = segment.lower()
    prices = [parse_price(p) for p in PRICE_RE.findall(segment)]
    prices = [p for p in prices if p]
    new = old = None
    m = re.search(r"(?:a|minimo storico a|in offerta a|ora a|solo)\s*\**\s*(\d{1,3}(?:\.\d{3})*,\d{2})\s*€", low)
    if m: new = parse_price(m.group(1))
    m = re.search(r"invece di\s*\**\s*(\d{1,3}(?:\.\d{3})*,\d{2})\s*€", low)
    if m: old = parse_price(m.group(1))
    m = re.search(r"prezzo precedente\s*\**\s*(\d{1,3}(?:\.\d{3})*,\d{2})\s*€", low)
    if m: old = parse_price(m.group(1))
    if new is None and prices: new = min(prices)
    if old is None and len(prices) > 1:
        cand = [p for p in prices if p != new]
        if cand: old = max(cand)
    if old is not None and new is not None and old <= new: old = None
    return new, old

def segments_for_message(msg):
    """Divide un post multi-prodotto: solo i link Amazon chiudono un segmento.

    Pallok inserisce anche link su emoji/immagini prima del prezzo: quelli non
    devono separare il titolo del prodotto dal suo prezzo e link affiliato.
    """
    text = msg["text"]
    out, pos = [], 0
    for m in re.finditer(r"\[\[LINK(\d+)\]\]", text):
        link = msg["links"][int(m.group(1))]
        if not is_amazon_link(link):
            continue
        seg = re.sub(r"\[\[LINK\d+\]\]", "", text[pos:m.start()]).strip()
        out.append((seg, link))
        pos = m.end()
    return out

def title_from_segment(segment):
    lines = [l.strip() for l in segment.splitlines() if l.strip()]
    bold = [l for l in lines if "**" in l and "€" not in l]
    for cand in list(reversed(bold)) + lines:
        t = clean_title(cand)
        low = t.lower()
        if len(t) >= 4 and "€" not in t and not any(k in low for k in ("minimo storico","prezzo precedente","invece di","in offerta a","nuovi ribassi","disclaimer","attiva le notifiche")):
            return t
    return ""

def is_amazon_link(url):
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host in ("link.amazon","amzn.to","link.amazon.com") or host.endswith(".amazon.it") or host == "amazon.it"

def extract_asin(url):
    m = re.search(r"/(?:dp|gp/product|product)/([A-Z0-9]{10})\b", url)
    if m: return m.group(1), {}
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    for key in ("asin","ASIN"):
        if q.get(key) and re.fullmatch(r"[A-Z0-9]{10}", q[key][0]):
            return q[key][0], {}
    keep = {k: q[k][0] for k in ("th","psc","smid") if q.get(k)}
    return None, keep

def build_amazon_url(asin, keep=None):
    params = dict(keep or {}); params["tag"] = TAG
    return f"https://www.amazon.it/dp/{asin}?" + urllib.parse.urlencode(params)

def resolve_link(url, opener=None):
    """Segue i redirect e restituisce (asin, parametri_da_conservare, url_finale)."""
    asin, keep = extract_asin(url)
    if asin: return asin, keep, url
    req = urllib.request.Request(url, headers=UA, method="GET")
    try:
        with (opener or urllib.request.urlopen)(req, timeout=20) as resp:
            final = resp.geturl()
    except Exception:
        return None, {}, url
    asin, keep = extract_asin(final)
    return asin, keep, final

def candidates_from_html(page_html, now, resolver=resolve_link):
    found, skipped = [], []
    for msg in parse_messages(page_html):
        if msg["datetime"] < now - timedelta(hours=48) or msg["datetime"] > now + timedelta(minutes=5):
            skipped.append((msg["id"], "oltre 48 ore")); continue
        msg_segments = segments_for_message(msg)
        multi_product = len({link for _seg, link in msg_segments}) > 1
        for segment, link in msg_segments:
            low = segment.lower()
            if not is_amazon_link(link):
                skipped.append((msg["id"], "link non Amazon")); continue
            if any(b in low for b in BAD_MARKERS) or "~~" in segment:
                skipped.append((msg["id"], "scaduta/prezzo aumentato")); continue
            if CODE_RE.search(segment):
                skipped.append((msg["id"], "codice promozionale riservato")); continue
            title = title_from_segment(segment)
            new, old = extract_prices(segment)
            if not title or new is None:
                skipped.append((msg["id"], "titolo/prezzo mancanti")); continue
            asin, keep, _final = resolver(link)
            if not asin:
                skipped.append((msg["id"], "ASIN non risolto")); continue
            discount = round((1 - new/old) * 100) if old else None
            found.append({
                "id": f"{msg['datetime'].astimezone(ROME):%Y%m%d}-{asin}",
                "asin": asin, "title": title, "category": guess_category(segment),
                "description": "Offerta segnalata nelle ultime 48 ore e controllata da OrizzontiSconti. Verifica variante, venditore e totale finale su Amazon prima di acquistare.",
                "price_new": new, "price_old": old, "discount": discount,
                "coupon_page": "coupon" in low,
                "amazon_url": build_amazon_url(asin, keep),
                "source_message_id": msg["id"],
                "source_image_url": None,
                "source_published_at": iso(msg["datetime"]),
                "status": "published", "telegram_status": "pending",
                "telegram_message_id": None,
            })
    return found, skipped

# ---------- immagine card ----------
def font(size, bold=True):
    from PIL import ImageFont
    names = ["DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
             "LiberationSans-Bold.ttf" if bold else "LiberationSans-Regular.ttf"]
    for base in ("/usr/share/fonts/truetype/dejavu/", "/usr/share/fonts/truetype/liberation/"):
        for n in names:
            p = base + n
            if os.path.exists(p): return ImageFont.truetype(p, size)
    return ImageFont.load_default()

def make_card(offer, dest):
    from PIL import Image, ImageDraw
    W, H = 1200, 630
    img = Image.new("RGB", (W, H), (23, 23, 23))
    d = ImageDraw.Draw(img)
    for x in range(W):  # gradiente arancione/giallo in alto
        t = x / W
        d.line([(x, 0), (x, 150)], fill=(int(255), int(122 + 70*t), int(24 + 30*t)))
    d.rounded_rectangle([48, 34, 132, 118], 22, fill=(23, 23, 23))
    d.text((90, 76), "%", font=font(58), fill=(255, 176, 32), anchor="mm")
    d.text((156, 58), "OrizzontiSconti", font=font(46), fill=(36, 19, 0))
    d.text((158, 108), offer["category"].upper(), font=font(25), fill=(90, 50, 0))
    if offer.get("discount"):
        label = f"-{offer['discount']}%"
        d.rounded_rectangle([W-250, 36, W-48, 116], 40, fill=(230, 57, 70))
        d.text((W-149, 76), label, font=font(52), fill=(255, 255, 255), anchor="mm")
    title = offer["title"]
    lines = textwrap.wrap(title, width=34)[:4]
    y = 205
    for line in lines:
        d.text((56, y), line, font=font(52), fill=(255, 255, 255)); y += 64
    price_y = max(y + 18, 452)
    d.text((56, price_y), money(offer["price_new"]), font=font(76), fill=(255, 176, 32))
    if offer.get("price_old"):
        pw = d.textlength(money(offer["price_new"]), font=font(76))
        old = money(offer["price_old"])
        d.text((76 + pw, price_y + 26), old, font=font(40, False), fill=(170, 160, 150))
        ow = d.textlength(old, font=font(40, False))
        d.line([(76+pw, price_y+48), (76+pw+ow, price_y+48)], fill=(170,160,150), width=4)
    if offer.get("coupon_page"):
        d.rounded_rectangle([W-360, price_y+8, W-56, price_y+76], 34, fill=(255,176,32))
        d.text((W-208, price_y+42), "COUPON IN PAGINA", font=font(27), fill=(36,19,0), anchor="mm")
    d.text((56, H-58), "Prezzo controllato oggi · verifica su Amazon prima dell'acquisto",
           font=font(27, False), fill=(210, 198, 182))
    dest.parent.mkdir(parents=True, exist_ok=True)
    img.save(dest, "PNG", optimize=True)
    return dest

def download_amazon_image(offer, root, now):
    """Foto prodotto ad alta risoluzione: pagina Amazon, varianti ASIN, foto post."""
    asin = offer["asin"]
    rel = f"images/{now.date().isoformat()}/{asin}.jpg"
    dest = root / rel
    urls = []
    # 1) ID immagine dalla pagina prodotto Amazon -> versione SL1500
    for host in ("www.amazon.it", "www.amazon.de", "www.amazon.fr", "www.amazon.es"):
        try:
            req = urllib.request.Request(
                f"https://{host}/dp/{asin}",
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
                         "Accept-Language": "it-IT,it;q=0.9"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                page = resp.read().decode("utf-8", "replace")
            ids = re.findall(r"m\.media-amazon\.com/images/I/([A-Za-z0-9%+_-]+?)\.", page)
            for image_id in dict.fromkeys(ids[:5]):
                urls.append(f"https://m.media-amazon.com/images/I/{image_id}._AC_SL1500_.jpg")
            if urls:
                break
        except Exception:
            continue
    # 2) varianti dirette per ASIN
    urls += [
        f"https://images-na.ssl-images-amazon.com/images/P/{asin}.01._AC_SL1200_.jpg",
        f"https://images-na.ssl-images-amazon.com/images/P/{asin}.01.LZZZZZZZ.jpg",
        f"https://images-na.ssl-images-amazon.com/images/P/{asin}.01._SCLZZZZZZZ_.jpg",
        f"https://m.media-amazon.com/images/P/{asin}.01._AC_SL1200_.jpg",
    ]
    # Solo foto prodotto Amazon: mai foto del canale sorgente (logo Pallok).
    from PIL import Image
    import io
    best = None
    for url in urls:
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
            if len(data) < 3000 or not (data.startswith(b"\xff\xd8") or data.startswith(b"\x89PNG")):
                continue
            img = Image.open(io.BytesIO(data)); img.verify()
            w, h = img.size
            if w < 200 or h < 200:
                continue
            score = min(w, h) * 1000 + len(data) // 1024
            if best is None or score > best[0]:
                best = (score, data)
            if min(w, h) >= 900:
                break
        except Exception:
            continue
    if best is not None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(best[1])
        return rel
    return None  # nessuna card generata: senza foto vera l'offerta non si pubblica

# ---------- Telegram ----------
def telegram_call(token, method, fields, file_field=None, file_path=None):
    url = f"https://api.telegram.org/bot{token}/{method}"
    if file_field:
        boundary = "----os" + uuid.uuid4().hex
        body = b""
        for k, v in fields.items():
            body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
                 f"filename=\"{Path(file_path).name}\"\r\nContent-Type: image/png\r\n\r\n").encode()
        body += Path(file_path).read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
        req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(),
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))

def telegram_caption(offer):
    lines = [f"<b>{html.escape(offer['title'])}</b>", ""]
    price = f"<b>{money(offer['price_new'])}</b>"
    if offer.get("price_old"): price += f" invece di <s>{money(offer['price_old'])}</s>"
    if offer.get("discount"): price += f"  (-{offer['discount']}%)"
    lines.append(price)
    if offer.get("coupon_page"): lines.append("Coupon da spuntare nella pagina Amazon.")
    lines += ["", '<a href="https://provasitoora.it/sconti/disclaimer/">Disclaimer</a>']
    return "\n".join(lines)

def publish_telegram(token, offer, image_path):
    keyboard = {"inline_keyboard": [[{"text": "Vedi l'offerta su Amazon", "url": offer["amazon_url"]}]]}
    res = telegram_call(token, "sendPhoto",
                        {"chat_id": CHANNEL, "caption": telegram_caption(offer),
                         "parse_mode": "HTML", "reply_markup": json.dumps(keyboard)},
                        "photo", image_path)
    if not res.get("ok"): raise RuntimeError(str(res.get("description", "Telegram error")))
    return res["result"]["message_id"]

def publish_telegram_group(token, group, root):
    """Un post multi-prodotto: foto del primo, elenco e un pulsante per prodotto."""
    lines = []
    for offer in group:
        price = f"<b>{money(offer['price_new'])}</b>"
        if offer.get("price_old"): price += f" invece di <s>{money(offer['price_old'])}</s>"
        if offer.get("discount"): price += f"  (-{offer['discount']}%)"
        lines.append(f"<b>{html.escape(offer['title'])}</b>\n{price}")
    lines += ["", '<a href="https://provasitoora.it/sconti/disclaimer/">Disclaimer</a>']
    keyboard = {"inline_keyboard": [
        [{"text": f"Vedi su Amazon: {offer['title'][:45]}", "url": offer["amazon_url"]}]
        for offer in group
    ]}
    res = telegram_call(token, "sendPhoto",
                        {"chat_id": CHANNEL, "caption": "\n\n".join(lines),
                         "parse_mode": "HTML", "reply_markup": json.dumps(keyboard)},
                        "photo", root / group[0]["image"])
    if not res.get("ok"): raise RuntimeError(str(res.get("description", "Telegram error")))
    return res["result"]["message_id"]

def edit_telegram(token, offer, image_path):
    keyboard = {"inline_keyboard": [[{"text": "Vedi l'offerta su Amazon", "url": offer["amazon_url"]}]]}
    media = {"type": "photo", "media": "attach://photo",
             "caption": telegram_caption(offer), "parse_mode": "HTML"}
    res = telegram_call(token, "editMessageMedia",
                        {"chat_id": CHANNEL, "message_id": offer["telegram_message_id"],
                         "media": json.dumps(media), "reply_markup": json.dumps(keyboard)},
                        "photo", image_path)
    if not res.get("ok"): raise RuntimeError(str(res.get("description", "Telegram error")))
    return offer["telegram_message_id"]

# ---------- fasi ----------
def fetch_url(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", "replace")

def fetch_source(now=None):
    """Legge le pagine preview dei canali sorgente indietro fino a 48 ore."""
    now = now or now_rome()
    cutoff = now - timedelta(hours=48)
    pages = []
    for source_url in SOURCE_URLS:
        url = source_url
        for _ in range(12):
            try:
                page = fetch_url(url)
            except Exception:
                break
            pages.append(page)
            msgs = parse_messages(page)
            if not msgs:
                break
            oldest = min(msgs, key=lambda m: m["datetime"])
            if oldest["datetime"] < cutoff:
                break
            mid = oldest["id"].split("/")[-1]
            if not mid.isdigit():
                break
            url = f"{source_url}?before={mid}"
    return "\n".join(pages)

def phase_prepare(root=ROOT, page_html=None, now=None, resolver=resolve_link):
    state = load_json(root/"data/state.json", {"paused": False, "seen": []})
    data = load_json(root/"data/offers.json", {"offers": []})
    offers = data.get("offers", [])
    summary = {"new": 0, "skipped": 0, "paused": bool(state.get("paused"))}
    if state.get("paused"):
        state["last_run_at"] = iso(now_rome()); state["last_summary"] = summary
        save_json(root/"data/state.json", state); return summary
    now = now or now_rome()
    found, skipped = candidates_from_html(page_html if page_html is not None else fetch_source(now), now, resolver)
    seen = set(state.get("seen", []))
    active_asins = {o["asin"] for o in offers}  # mai duplicati, nemmeno scaduti/nascosti
    seen_titles = {re.sub(r"[^a-z0-9]", "", (o.get("title") or "").lower()) + "|" + str(o.get("price_new")) for o in offers}
    added = 0
    for cand in found:
        key = f"{cand['source_message_id']}|{cand['asin']}"
        title_key = re.sub(r"[^a-z0-9]", "", (cand.get("title") or "").lower()) + "|" + str(cand.get("price_new"))
        if key in seen or cand["asin"] in active_asins or title_key in seen_titles:
            summary["skipped"] += 1; continue
        if added >= MAX_NEW:
            summary["skipped"] += 1; continue  # resta per il prossimo controllo
        seen.add(key); active_asins.add(cand["asin"]); seen_titles.add(title_key)
        cand["checked_at"] = iso(now_rome()); cand["published_at"] = cand["checked_at"]
        cand["expires_at"] = iso(now_rome() + timedelta(days=5))
        rel = download_amazon_image(cand, root, now)
        if not rel:
            summary["skipped_no_image"] = summary.get("skipped_no_image", 0) + 1
            continue
        cand["image"] = rel; cand["image_url"] = f"{RAW_BASE}/{rel}"
        offers.append(cand); added += 1
    fresh = {c["asin"]: c for c in found}
    for offer in offers:
        c = fresh.get(offer.get("asin"))
        if c:
            if c.get("source_image_url"): offer["source_image_url"] = c["source_image_url"]
            if offer.get("title", "").lower().startswith(("in offerta", "altri ribassi", "ribassi", "2 pezzi")) and c.get("title"):
                offer["title"] = c["title"]
                if offer.get("telegram_message_id"): offer["telegram_dirty"] = True
    summary["new"] = added; summary["skipped"] += len(skipped)
    state["seen"] = sorted(seen)[-5000:]
    for offer in offers:
        if offer.get("status") == "published":
            try:
                rel = download_amazon_image(offer, root, now)
            except Exception:
                rel = None
            if rel:
                if offer.get("image_source") != "amazon":
                    offer["image_source"] = "amazon"
                    if offer.get("telegram_message_id"):
                        offer["telegram_dirty"] = True
                if rel != offer.get("image"):
                    offer["image"] = rel; offer["image_url"] = f"{RAW_BASE}/{rel}"
                    if offer.get("telegram_message_id"):
                        offer["telegram_dirty"] = True
            elif str(offer.get("image", "")).endswith(".jpg") and (root / offer["image"]).exists():
                pass  # foto vera già presente nel repo
            else:
                offer["status"] = "hidden_no_image"
                summary["hidden_no_image"] = summary.get("hidden_no_image", 0) + 1
    state["last_run_at"] = iso(now_rome()); state["last_summary"] = summary
    save_json(root/"data/offers.json", {"updated_at": iso(now_rome()), "offers": offers})
    save_json(root/"data/state.json", state)
    return summary

def phase_publish(root=ROOT, token=None):
    token = token if token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")
    data = load_json(root/"data/offers.json", {"offers": []})
    offers = data.get("offers", [])
    summary = {"published": 0, "deleted_expired": 0, "telegram_missing": not bool(token), "errors": 0, "queued": 0}
    now = now_rome()
    try:
        req = urllib.request.Request("https://provasitoora.it/sconti/?votes=1", headers=UA)
        with urllib.request.urlopen(req, timeout=15) as resp:
            site_votes = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        site_votes = {}
    for offer in offers:
        v = site_votes.get(offer.get("asin", ""), {}) if isinstance(site_votes, dict) else {}
        if v.get("hidden") and offer.get("status") == "published":
            offer["status"] = "hidden_votes"
            if token and offer.get("telegram_message_id"):
                try:
                    pass  # Telegram: post lasciati sempre
                    summary["deleted_expired"] += 1
                except Exception:
                    summary["errors"] += 1
            offer["telegram_status"] = "deleted"
    for offer in offers:
        if offer.get("status") == "hidden_no_image" and offer.get("telegram_message_id") and offer.get("telegram_status") != "deleted":
            if token:
                try:
                    pass  # Telegram: post lasciati sempre
                    summary["deleted_expired"] += 1
                except Exception:
                    summary["errors"] += 1
            offer["telegram_status"] = "deleted"
    for offer in offers:
        expired = offer.get("expires_at") and datetime.fromisoformat(offer["expires_at"]) <= now
        if expired and offer.get("status") == "published":
            offer["status"] = "expired"
            if token and offer.get("telegram_message_id"):
                try:
                    pass  # Telegram: post lasciati sempre
                    summary["deleted_expired"] += 1
                except Exception:
                    summary["errors"] += 1
            offer["telegram_status"] = "deleted" if offer.get("telegram_message_id") else "expired"
            continue
        if offer.get("status") != "published":
            continue
        if offer.get("telegram_status") == "published" and not offer.get("telegram_dirty"):
            continue
        if not token:
            offer["telegram_status"] = "pending_no_token"; continue
        if summary["published"] >= MAX_TELEGRAM:
            if offer.get("telegram_status") != "published":
                offer["telegram_status"] = "pending_queue"
            summary["queued"] += 1; continue
        group = [o for o in offers if o.get("source_message_id") == offer.get("source_message_id")
                 and o.get("status") == "published" and o.get("telegram_status") != "published"
                 and not o.get("telegram_message_id")]
        if len(group) > 1 and not offer.get("telegram_dirty"):
            try:
                mid = publish_telegram_group(token, group, root)
                for o in group:
                    o["telegram_message_id"] = mid
                    o["telegram_status"] = "published"; o["telegram_published_at"] = iso(now)
                summary["published"] += 1
            except Exception as exc:
                for o in group:
                    o["telegram_status"] = "error"
                    o["telegram_error"] = re.sub(r"bot[0-9]+:[A-Za-z0-9_-]+", "bot***", str(exc))[:300]
                summary["errors"] += 1
            continue
        try:
            if offer.get("telegram_dirty") and offer.get("telegram_message_id"):
                edit_telegram(token, offer, root/offer["image"])
                offer.pop("telegram_dirty", None)
            else:
                offer["telegram_message_id"] = publish_telegram(token, offer, root/offer["image"])
            offer["telegram_status"] = "published"; offer["telegram_published_at"] = iso(now)
            summary["published"] += 1
        except Exception as exc:  # mai loggare il token
            offer["telegram_status"] = "error"
            offer["telegram_error"] = re.sub(r"bot[0-9]+:[A-Za-z0-9_-]+", "bot***", str(exc))[:300]
            summary["errors"] += 1
    save_json(root/"data/offers.json", {"updated_at": iso(now), "offers": offers})
    state = load_json(root/"data/state.json", {"paused": False, "seen": []})
    state["last_publish_at"] = iso(now); state["last_publish_summary"] = summary
    save_json(root/"data/state.json", state)
    return summary

def write_summary(title, summary):
    text = f"## {title}\n\n" + "\n".join(f"- {k}: {v}" for k, v in summary.items()) + "\n"
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh: fh.write(text)
    out = os.environ.get("GITHUB_OUTPUT")
    if out and "telegram_missing" in summary:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"telegram_missing={'true' if summary['telegram_missing'] else 'false'}\n")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=["prepare", "publish", "all"], default="all")
    args = ap.parse_args()
    if args.phase in ("prepare", "all"):
        write_summary("OrizzontiSconti — import Pallok", phase_prepare())
    if args.phase in ("publish", "all"):
        write_summary("OrizzontiSconti — pubblicazione Telegram", phase_publish())
    return 0

if __name__ == "__main__":
    sys.exit(main())
