import json, shutil, sys, tempfile
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import import_pallok as ip

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=ZoneInfo("Europe/Rome"))
FIXTURE = """
<html><body>
<div class="tgme_widget_message" data-post="pallok/1">
 <div class="tgme_widget_message_text">👟 <b>adidas Breaknet Sleek</b><br>📉 Minimo storico a <b>23,95€</b><br>Prezzo precedente 33,00€<br>🔗 <a href="https://link.amazon/AAA">link</a></div>
 <time datetime="2026-12-25T08:00:00+01:00"></time></div>
<div class="tgme_widget_message" data-post="pallok/2">
 <div class="tgme_widget_message_text">🛍 Nuovi ribassi<br><b>HP OMEN RTX 5060</b><br>📉 A <b>1.170,00€</b> invece di 1.299,99€<br><a href="https://link.amazon/BBB">link</a><br><b>Bialetti Tumbler 600ml</b><br>📉 A <b>9,90€</b> invece di 14,95€ coupon in pagina<br><a href="https://www.amazon.it/dp/B08IU8UMZ1?tag=altro-21&linkId=x&keywords=pallok">link</a></div>
 <time datetime="2026-12-25T09:00:00+01:00"></time></div>
<div class="tgme_widget_message" data-post="pallok/3">
 <div class="tgme_widget_message_text"><b>Vecchia offerta</b><br>A <b>10,00€</b> invece di 20,00€<br><a href="https://link.amazon/CCC">link</a></div>
 <time datetime="2026-12-22T09:00:00+01:00"></time></div>
<div class="tgme_widget_message" data-post="pallok/4">
 <div class="tgme_widget_message_text"><b>Prezzo salito</b><br>Minimo storico a <b>5,00€</b> 🤚 Prezzo aumentato<br><a href="https://link.amazon/DDD">link</a></div>
 <time datetime="2026-12-25T10:00:00+01:00"></time></div>
<div class="tgme_widget_message" data-post="pallok/5">
 <div class="tgme_widget_message_text"><b>Con codice</b><br>A <b>15,00€</b> invece di 30,00€ codice sconto: SEGRETO50<br><a href="https://link.amazon/EEE">link</a></div>
 <time datetime="2026-12-25T10:05:00+01:00"></time></div>
<div class="tgme_widget_message" data-post="pallok/6">
 <div class="tgme_widget_message_text"><b>Unieuro Robot</b><br>A <b>64,99€</b> invece di 149,99€<br><a href="https://tidd.ly/xyz">link</a></div>
 <time datetime="2026-12-25T10:10:00+01:00"></time></div>
</body></html>"""

RESOLVED = {"https://link.amazon/AAA": ("B0F2F9R5ZJ", {"th": "1"}),
            "https://link.amazon/BBB": ("B0HPOMEN01", {})}
def resolver(url):
    if url in RESOLVED:
        asin, keep = RESOLVED[url]; return asin, keep, f"https://www.amazon.it/dp/{asin}"
    return ip.resolve_link(url, opener=lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))

def main():
    found, skipped = ip.candidates_from_html(FIXTURE, NOW, resolver)
    assert [o["asin"] for o in found] == ["B0F2F9R5ZJ", "B0HPOMEN01", "B08IU8UMZ1"], found
    assert found[0]["price_new"] == 23.95 and found[0]["price_old"] == 33.00
    assert "tag=orizzontiscon-21" in found[0]["amazon_url"] and "th=1" in found[0]["amazon_url"]
    assert "altro-21" not in found[2]["amazon_url"] and "keywords" not in found[2]["amazon_url"]
    assert found[2]["coupon_page"] is True
    reasons = " ".join(r for _, r in skipped)
    for needle in ("oltre 48 ore", "scaduta", "codice", "non Amazon"):
        assert needle in reasons, reasons

    tmp = Path(tempfile.mkdtemp())
    (tmp / "data").mkdir()
    ip.save_json(tmp/"data/state.json", {"paused": False, "seen": []})
    ip.save_json(tmp/"data/offers.json", {"offers": []})
    s1 = ip.phase_prepare(root=tmp, page_html=FIXTURE, now=NOW, resolver=resolver)
    assert s1["new"] == 3, s1
    data = json.loads((tmp/"data/offers.json").read_text())
    for o in data["offers"]:
        img = tmp / o["image"]; assert img.exists() and img.stat().st_size > 5000
        from PIL import Image
        assert Image.open(img).size == (1200, 630)
    s2 = ip.phase_prepare(root=tmp, page_html=FIXTURE, now=NOW, resolver=resolver)
    assert s2["new"] == 0, ("dedupe", s2)
    pub = ip.phase_publish(root=tmp, token="")
    assert pub["telegram_missing"] is True and pub["published"] == 0, pub
    data = json.loads((tmp/"data/offers.json").read_text())
    assert all(o["telegram_status"] == "pending_no_token" for o in data["offers"])
    shutil.rmtree(tmp)
    print("OK: parser, filtri, conversione, dedupe, immagini, publish senza token")

if __name__ == "__main__":
    main()
