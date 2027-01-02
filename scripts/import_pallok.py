#!/usr/bin/env python3
"""OrizzontiSconti: importa @pallok (ultime 48 ore, Europe/Rome), genera card,
salva dati/immagini nel repo e pubblica su Telegram. Nessun segreto nei file:
il token arriva solo dalla variabile d'ambiente TELEGRAM_BOT_TOKEN."""
import argparse, hashlib, html, json, os, re, sys, textwrap, time, unicodedata
import urllib.error, urllib.parse, urllib.request, uuid
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

ROME = ZoneInfo("Europe/Rome")
ROOT = Path(__file__).resolve().parent.parent
TAG = os.environ.get("AMAZON_TAG", "orizzontiscon-21")
CHANNEL = os.environ.get("TELEGRAM_CHANNEL", "@orizzontisconti")
SOURCE_URLS = [u.strip() for u in os.environ.get("SOURCE_URLS", "https://t.me/s/pallok,https://t.me/s/ultimaofferta,https://t.me/s/salvatore_aranzulla_offerte").split(",") if u.strip()]
RAW_BASE = "https://raw.githubusercontent.com/gipacu83/orizzontisconti-data/main"
MAX_NEW = int(os.environ.get("MAX_NEW_PER_RUN", "40"))
# 0 = nessun limite: pubblica tutta la coda a ogni run (ordine Gianpaolo 2 gen 2027).
MAX_TELEGRAM = int(os.environ.get("MAX_TELEGRAM_PER_RUN", "0"))
TELEGRAM_PAUSE = float(os.environ.get("TELEGRAM_PAUSE_SECONDS", "1.2"))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36", "Accept-Language": "it-IT,it;q=0.9"}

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
    return host in ("link.amazon", "tidd.ly", "amzn.to", "amzn.eu","amzn.to","link.amazon.com") or host.endswith(".amazon.it") or host == "amazon.it"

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
        final = url
    asin, keep = extract_asin(final)
    if asin: return asin, keep, final
    # link.amazon a volte non redirige ai bot: fallback amzlinks
    mcode = re.search(r"link\.amazon/([A-Za-z0-9]+)", url)
    if mcode:
        try:
            req2 = urllib.request.Request(f"https://amzlinks.in/{mcode.group(1)}", headers=UA)
            with urllib.request.urlopen(req2, timeout=20) as resp:
                body = resp.read().decode("utf-8", "replace")
            href = re.search(r'href="([^"]+)"', body)
            if href:
                final2 = html.unescape(href.group(1))
                asin, keep = extract_asin(final2)
                if asin: return asin, keep, final2
        except Exception:
            pass
    return None, {}, final

def candidates_from_html(page_html, now, resolver=resolve_link):
    found, skipped = [], []
    for msg in parse_messages(page_html):
        if msg["datetime"] < now - timedelta(hours=48) or msg["datetime"] > now + timedelta(minutes=5):
            skipped.append((msg["id"], "oltre 48 ore")); continue
        msg_segments = segments_for_message(msg)
        if msg["id"].startswith("salvatore_aranzulla_offerte/"):
            products=[]; seen_asin=set()
            for segment, link in msg_segments:
                if any(b in segment.lower() for b in BAD_MARKERS) or "~~" in segment or CODE_RE.search(segment): continue
                title=title_from_segment(segment); new,oldp=extract_prices(segment)
                asin,keep,_f=resolver(link)
                if not asin or asin in seen_asin or not title or new is None: continue
                seen_asin.add(asin)
                products.append({"asin":asin,"title":title,"price_new":new,"price_old":oldp,"discount":round((1-new/oldp)*100) if oldp else None,"amazon_url":build_amazon_url(asin,keep)})
            if not products or not msg.get("photo"):
                skipped.append((msg["id"],"Aranzulla senza prodotti/foto")); continue
            desc=re.sub(r"\[\[LINK\d+\]\]","",msg["text"]).replace("**","")
            desc=re.sub(r"\n{3,}","\n\n",desc).strip()
            first=products[0]
            found.append({"id":f"{msg['datetime'].astimezone(ROME):%Y%m%d}-{msg['id'].split('/')[-1]}","asin":first["asin"],"title":first["title"] if len(products)==1 else "Riassunto migliori offerte","category":guess_category(desc),"description":desc,"price_new":first["price_new"],"price_old":first["price_old"],"discount":first["discount"],"coupon_page":"coupon" in desc.lower(),"amazon_url":first["amazon_url"],"products":products,"source_message_id":msg["id"],"source_image_url":msg["photo"],"source_published_at":iso(msg["datetime"]),"status":"published","telegram_status":"pending","telegram_message_id":None})
            continue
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
    if str(offer.get("source_message_id","")).startswith("salvatore_aranzulla_offerte/") and offer.get("source_image_url"):
        urls.append(offer["source_image_url"])
    # 1) ID immagine dalla pagina prodotto Amazon -> versione SL1500
    for host in (() if urls else ("www.amazon.it", "www.amazon.de", "www.amazon.fr", "www.amazon.es", "www.amazon.co.uk", "www.amazon.com", "www.amazon.nl", "www.amazon.pl")):
        try:
            req = urllib.request.Request(
                f"https://{host}/dp/{asin}",
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
                         "Accept-Language": "it-IT,it;q=0.9"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                page = resp.read().decode("utf-8", "replace")
            hires = re.findall(r'"hiRes":"(https://m\.media-amazon\.com/images/I/[^"]+\.jpg)"', page)
            if hires:
                urls.append(hires[0])  # prima immagine prodotto della pagina Amazon
            if urls:
                break
        except Exception:
            continue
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
        try:
            img = Image.open(io.BytesIO(best[1])).convert("RGB")
            import base64 as _b64
            if True:
                logo = Image.open(io.BytesIO(_b64.b64decode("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"))).convert("RGBA")
                size = max(45, int(img.width * 0.08))
                logo = logo.resize((size, size))
                mask = Image.new("L", (size, size), 0)
                from PIL import ImageDraw
                ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
                img.paste(logo, (img.width - size - 18, img.height - size - 18), mask)
            img.save(dest, "JPEG", quality=90)
        except Exception:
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
    # Protezione anti-blocco Telegram: su 429 aspetta retry_after e riprova,
    # senza perdere l'offerta (resta in coda solo se Telegram limita oltre i tentativi).
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 5:
                raise
            wait = 5
            try:
                payload = json.loads(exc.read().decode("utf-8", "ignore"))
                wait = int(payload.get("parameters", {}).get("retry_after", wait))
            except Exception:
                pass
            time.sleep(min(wait, 120) + 1)

def telegram_caption(offer):
    if str(offer.get("source_message_id","")).startswith("salvatore_aranzulla_offerte/"):
        txt=html.escape(offer.get("description") or offer.get("title") or "")
        return txt[:900] + "\n\n" + '<a href="https://provasitoora.it/sconti/disclaimer/">Disclaimer</a>'

    lines = [f"<b>{html.escape(offer['title'])}</b>", ""]
    price = f"<b>{money(offer['price_new'])}</b>"
    if offer.get("price_old"): price += f" invece di <s>{money(offer['price_old'])}</s>"
    if offer.get("discount"): price += f"  (-{offer['discount']}%)"
    lines.append(price)
    if offer.get("coupon_page"): lines.append("Coupon da spuntare nella pagina Amazon.")
    lines += ["", '<a href="https://provasitoora.it/sconti/disclaimer/">Disclaimer</a>']
    return "\n".join(lines)

def publish_telegram(token, offer, image_path):
    prods=offer.get("products") or [{"title":"Vedi l'offerta su Amazon","amazon_url":offer["amazon_url"]}]
    keyboard = {"inline_keyboard": [[{"text": (p.get("title") or "Vedi su Amazon")[:60], "url": p["amazon_url"]}] for p in prods]}
    res = telegram_call(token, "sendPhoto",
                        {"chat_id": CHANNEL, "caption": telegram_caption(offer),
                         "parse_mode": "HTML", "reply_markup": json.dumps(keyboard)},
                        "photo", image_path)
    if not res.get("ok"): raise RuntimeError(str(res.get("description", "Telegram error")))
    return res["result"]["message_id"]

def edit_telegram(token, offer, image_path):
    prods=offer.get("products") or [{"title":"Vedi l'offerta su Amazon","amazon_url":offer["amazon_url"]}]
    keyboard = {"inline_keyboard": [[{"text": (p.get("title") or "Vedi su Amazon")[:60], "url": p["amazon_url"]}] for p in prods]}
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
    active_asins = {o["asin"] for o in offers} | {p["asin"] for o in offers for p in o.get("products",[])}  # mai duplicati, nemmeno scaduti/nascosti
    seen_titles = {re.sub(r"[^a-z0-9]", "", (o.get("title") or "").lower()) + "|" + str(o.get("price_new")) for o in offers}
    added = 0
    for cand in found:
        key = f"{cand['source_message_id']}|{cand['asin']}"
        title_key = re.sub(r"[^a-z0-9]", "", (cand.get("title") or "").lower()) + "|" + str(cand.get("price_new"))
        if key in seen or cand["asin"] in active_asins or any(p["asin"] in active_asins for p in cand.get("products",[])) or title_key in seen_titles:
            summary["skipped"] += 1; continue
        if added >= MAX_NEW:
            summary["skipped"] += 1; continue  # resta per il prossimo controllo
        cand["checked_at"] = iso(now_rome()); cand["published_at"] = cand["checked_at"]
        cand["expires_at"] = iso(now_rome() + timedelta(days=5))
        rel = download_amazon_image(cand, root, now)
        if not rel:
            summary["skipped_no_image"] = summary.get("skipped_no_image", 0) + 1
            continue
        cand["image"] = rel; cand["image_url"] = f"{RAW_BASE}/{rel}"; cand["image_source"] = "channel_logo" if str(cand.get("source_message_id","")).startswith("salvatore_aranzulla_offerte/") else "amazon_logo"
        seen.add(key); active_asins.add(cand["asin"]); active_asins.update(p["asin"] for p in cand.get("products",[])); seen_titles.add(title_key)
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
        if str(offer.get("source_message_id","")).startswith("ultimaofferta/") and offer.get("source_image_url"):
            offer["source_image_url"] = None; offer["image_source"] = None
            if offer.get("telegram_message_id"): offer["telegram_dirty"] = True
        if offer.get("image_source") == "amazon_logo" and not offer.get("logo_small"):
            offer["logo_small"] = True
            if offer.get("telegram_message_id"): offer["telegram_dirty"] = True
        if offer.get("status") in ("published", "hidden_no_image"):
            try:
                rel = download_amazon_image(offer, root, now)
            except Exception:
                rel = None
            if rel:
                offer["status"] = "published"
                want_source = "channel_logo" if str(offer.get("source_message_id","")).startswith("salvatore_aranzulla_offerte/") else "amazon_logo"
                if offer.get("image_source") != want_source:
                    offer["image_source"] = want_source
                    if offer.get("telegram_message_id"):
                        offer["telegram_dirty"] = True
                if rel != offer.get("image"):
                    offer["image"] = rel; offer["image_url"] = f"{RAW_BASE}/{rel}"
                    if offer.get("telegram_message_id"):
                        offer["telegram_dirty"] = True
            elif offer.get("image_source") in ("amazon_logo","channel_logo") and str(offer.get("image", "")).endswith(".jpg") and (root / offer["image"]).exists():
                pass  # già prima foto Amazon con logo OrizzontiSconti
            elif str(offer.get("image", "")).endswith(".jpg") and (root / offer["image"]).exists():
                # immagine vecchia non verificata (possibile logo Pallok): nascondi finché Amazon non la sostituisce
                offer["status"] = "hidden_no_image"
                summary["hidden_no_image"] = summary.get("hidden_no_image", 0) + 1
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
    for offer in offers:
        if offer.get("status") == "hidden_no_image" and offer.get("telegram_message_id") and offer.get("telegram_status") != "deleted":
            if token:
                try:
                    pass  # Telegram: post lasciati sempre
                    summary["deleted_expired"] += 1
                except Exception:
                    summary["errors"] += 1
    for offer in sorted(offers, key=lambda o: o.get("source_published_at") or "", reverse=True):
        expired = offer.get("expires_at") and datetime.fromisoformat(offer["expires_at"]) <= now
        if expired and offer.get("status") == "published":
            offer["status"] = "expired"
            if token and offer.get("telegram_message_id"):
                try:
                    pass  # Telegram: post lasciati sempre
                    summary["deleted_expired"] += 1
                except Exception:
                    summary["errors"] += 1
            if not offer.get("telegram_message_id"): offer["telegram_status"] = "expired"
            continue
        if offer.get("status") != "published":
            continue
        if offer.get("telegram_status") == "published" and not offer.get("telegram_dirty"):
            continue
        if not token:
            offer["telegram_status"] = "pending_no_token"; continue
        if MAX_TELEGRAM > 0 and summary["published"] >= MAX_TELEGRAM:
            if offer.get("telegram_status") != "published":
                offer["telegram_status"] = "pending_queue"
            summary["queued"] += 1; continue
        try:
            if offer.get("telegram_dirty") and offer.get("telegram_message_id"):
                try:
                    edit_telegram(token, offer, root/offer["image"])
                except Exception as exc:
                    msg = str(exc)
                    if hasattr(exc, "read"):
                        try: msg += " " + exc.read().decode("utf-8", "ignore")
                        except Exception: pass
                    if "message is not modified" in msg:
                        pass
                    elif "message to edit not found" in msg:
                        offer["telegram_message_id"] = publish_telegram(token, offer, root/offer["image"])
                    else:
                        raise
                offer.pop("telegram_dirty", None)
            else:
                offer["telegram_message_id"] = publish_telegram(token, offer, root/offer["image"])
            offer["telegram_status"] = "published"; offer["telegram_published_at"] = iso(now)
            summary["published"] += 1
            time.sleep(TELEGRAM_PAUSE)  # pausa breve tra messaggi, anti flood Telegram
        except Exception as exc:  # mai loggare il token
            offer["telegram_status"] = "error"
            detail = str(exc)
            if hasattr(exc, "read"):
                try: detail += " " + exc.read().decode("utf-8", "ignore")
                except Exception: pass
            offer["telegram_error"] = re.sub(r"bot[0-9]+:[A-Za-z0-9_-]+", "bot***", detail)[:500]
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

def phase_hidden(root=ROOT):
    data = load_json(root/"data/offers.json", {"offers": []}); offers = data.get("offers", [])
    now = now_rome(); recovered = 0; still = 0
    for offer in offers:
        if offer.get("status") != "hidden_no_image": continue
        import time as _time; _time.sleep(5)
        rel = download_amazon_image(offer, root, now)
        if rel:
            offer["status"] = "published"; offer["image"] = rel; offer["image_url"] = f"{RAW_BASE}/{rel}"
            offer["image_source"] = "amazon_logo"; offer["logo_small"] = True
            if offer.get("telegram_message_id"): offer["telegram_dirty"] = True
            recovered += 1
        else: still += 1
    save_json(root/"data/offers.json", {"updated_at": iso(now), "offers": offers})
    return {"hidden_recovered": recovered, "hidden_still": still}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", choices=["prepare", "publish", "all", "hidden"], default="all")
    args = ap.parse_args()
    if args.phase in ("prepare", "all"):
        write_summary("OrizzontiSconti — import Pallok", phase_prepare())
    if args.phase == "hidden":
        write_summary("OrizzontiSconti — recupero nascosti", phase_hidden())
        write_summary("OrizzontiSconti — pubblicazione Telegram", phase_publish())
    if args.phase in ("publish", "all"):
        write_summary("OrizzontiSconti — pubblicazione Telegram", phase_publish())
    return 0

if __name__ == "__main__":
    sys.exit(main())
