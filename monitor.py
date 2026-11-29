"""مراقبة إعلانات عقار (sa.aqar.fm) وإرسال تنبيه تلغرام عند نزول إعلان جديد مطابق."""
import json
import os
import random
import sys
import time
from html.parser import HTMLParser
from urllib.parse import quote

try:
    from curl_cffi import requests as http  # يحاكي متصفح Chrome لتجاوز حماية Cloudflare
    IMPERSONATE = {"impersonate": "chrome"}
except ImportError:  # احتياطي
    import requests as http
    IMPERSONATE = {}

BASE = "https://sa.aqar.fm"
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
SEEN_PATH = os.path.join(HERE, "seen.json")
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "ar,en;q=0.8",
}


class LdJsonParser(HTMLParser):
    """يستخرج كتل <script type="application/ld+json"> من الصفحة."""

    def __init__(self):
        super().__init__()
        self.blocks, self._in, self._buf = [], False, []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("type") == "application/ld+json":
            self._in, self._buf = True, []

    def handle_endtag(self, tag):
        if tag == "script" and self._in:
            self._in = False
            self.blocks.append("".join(self._buf))

    def handle_data(self, data):
        if self._in:
            self._buf.append(data)


def fetch_listings(path):
    url = BASE + "/" + quote(path)
    r = http.get(url, headers=HEADERS, timeout=30, **IMPERSONATE)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    p = LdJsonParser()
    p.feed(r.text)
    for raw in p.blocks:
        if "RealEstateListing" not in raw:
            continue
        data = json.loads(raw)
        items = data.get("mainEntity", {}).get("itemListElement", [])
        out = []
        for el in items:
            it = el.get("item", {})
            me = it.get("mainEntity", {})
            out.append({
                "id": str(it.get("@id", "")).rstrip("/").split("/")[-1],
                "url": it.get("url") or me.get("url"),
                "name": it.get("name", ""),
                "district": me.get("address", {}).get("addressLocality", ""),
                "price": me.get("price"),
                "bedrooms": me.get("numberOfBedrooms"),
                "baths": me.get("numberOfBathroomsTotal"),
                "area": (me.get("floorSize") or {}).get("value"),
            })
        return out
    raise RuntimeError("no listings data found (possibly blocked)")


def matches(ad, cfg):
    price, beds = ad["price"], ad["bedrooms"]
    if not isinstance(price, (int, float)) or not (cfg["min_price"] <= price <= cfg["max_price"]):
        return False
    return beds in cfg["bedrooms"]


def send_telegram(text):
    if not (TG_TOKEN and TG_CHAT):
        print("TELEGRAM not configured:\n" + text)
        return
    r = http.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        json={"chat_id": TG_CHAT, "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": False},
        timeout=30,
    )
    if r.status_code != 200:
        print("Telegram error:", r.status_code, r.text[:300])


def fmt(ad):
    price = f"{int(ad['price']):,}" if ad["price"] else "—"
    lines = [
        "🏠 <b>إعلان جديد مطابق</b>",
        f"📍 {ad['district']}",
        f"💰 {price} ريال",
        f"🛏 {ad['bedrooms']} غرف" + (f" · 🚿 {ad['baths']}" if ad["baths"] else "")
        + (f" · 📐 {ad['area']} م²" if ad["area"] else ""),
        f"<a href=\"{ad['url']}\">فتح الإعلان</a>",
    ]
    return "\n".join(lines)


def load_state():
    if not os.path.exists(SEEN_PATH):
        return set(), set(), True
    data = json.load(open(SEEN_PATH, encoding="utf-8"))
    if isinstance(data, list):  # الصيغة القديمة: كل الأحياء السابقة كانت مفحوصة
        return set(data), None, False
    return set(data["ids"]), set(data["districts"]), False


def main():
    cfg = json.load(open(CONFIG_PATH, encoding="utf-8"))
    seen, seeded, first_run = load_state()
    all_districts = [d for s in cfg["searches"] for d in s["districts"]]
    if seeded is None:  # ترقية لمرة وحدة من الصيغة القديمة: هذي الأحياء أُضيفت بعد أول تشغيل
        seeded = set(all_districts) - {
            "شرق-الرياض/حي-إشبيلية", "غرب-الرياض/حي-ظهرة-لبن", "غرب-الرياض/حي-المهدية"}

    new_matches, ok, failed = [], 0, 0
    for search in cfg["searches"]:
        for d in search["districts"]:
            silent = d not in seeded  # حي جديد: نحفظ إعلاناته الحالية بدون تنبيه
            d_ok = False
            for page in range(1, cfg.get("pages_per_district", 1) + 1):
                path = f"{cfg['category']}/{cfg['city']}/{d}" + (f"/{page}" if page > 1 else "")
                try:
                    ads = fetch_listings(path)
                    ok += 1
                    d_ok = True
                except Exception as e:
                    failed += 1
                    print(f"[fail] {path}: {e}")
                    break
                for ad in ads:
                    if not ad["id"] or ad["id"] in seen:
                        continue
                    seen.add(ad["id"])
                    if not silent and matches(ad, search):
                        new_matches.append(ad)
                time.sleep(random.uniform(0.8, 2.0))
            if d_ok:
                seeded.add(d)

    print(f"pages ok={ok} failed={failed} new_matches={len(new_matches)} seen={len(seen)}")
    if ok == 0:
        print("All requests failed — the site is probably blocking this server.")
        sys.exit(1)

    json.dump({"ids": sorted(seen), "districts": sorted(seeded)},
              open(SEEN_PATH, "w", encoding="utf-8"), ensure_ascii=False)

    if first_run:
        send_telegram(f"✅ بدأت مراقبة عقار.\nتم حفظ {len(seen)} إعلان موجود حالياً، "
                      f"وبنبهك على أي إعلان جديد مطابق من الحين.")
        return
    for ad in new_matches[:15]:
        send_telegram(fmt(ad))
        time.sleep(1)
    if len(new_matches) > 15:
        send_telegram(f"…و {len(new_matches) - 15} إعلانات مطابقة أخرى.")


if __name__ == "__main__":
    main()
"""مراقبة إعلانات عقار (sa.aqar.fm) وإرسال تنبيه تلغرام عند نزول إعلان جديد مطابق."""
import json
import os
import random
import sys
import time
from html.parser import HTMLParser
from urllib.parse import quote

try:
    from curl_cffi import requests as http  # يحاكي متصفح Chrome لتجاوز حماية Cloudflare
    IMPERSONATE = {"impersonate": "chrome"}
except ImportError:  # احتياطي
    import requests as http
    IMPERSONATE = {}

BASE = "https://sa.aqar.fm"
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
SEEN_PATH = os.path.join(HERE, "seen.json")
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "ar,en;q=0.8",
}


class LdJsonParser(HTMLParser):
    """يستخرج كتل <script type="application/ld+json"> من الصفحة."""

    def __init__(self):
        super().__init__()
        self.blocks, self._in, self._buf = [], False, []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("type") == "application/ld+json":
            self._in, self._buf = True, []

    def handle_endtag(self, tag):
        if tag == "script" and self._in:
            self._in = False
            self.blocks.append("".join(self._buf))

    def handle_data(self, data):
        if self._in:
            self._buf.append(data)


def fetch_listings(path):
    url = BASE + "/" + quote(path)
    r = http.get(url, headers=HEADERS, timeout=30, **IMPERSONATE)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    p = LdJsonParser()
    p.feed(r.text)
    for raw in p.blocks:
        if "RealEstateListing" not in raw:
            continue
        data = json.loads(raw)
        items = data.get("mainEntity", {}).get("itemListElement", [])
        out = []
        for el in items:
            it = el.get("item", {})
            me = it.get("mainEntity", {})
            out.append({
                "id": str(it.get("@id", "")).rstrip("/").split("/")[-1],
                "url": it.get("url") or me.get("url"),
                "name": it.get("name", ""),
                "district": me.get("address", {}).get("addressLocality", ""),
                "price": me.get("price"),
                "bedrooms": me.get("numberOfBedrooms"),
                "baths": me.get("numberOfBathroomsTotal"),
                "area": (me.get("floorSize") or {}).get("value"),
            })
        return out
    raise RuntimeError("no listings data found (possibly blocked)")


def matches(ad, cfg):
    price, beds = ad["price"], ad["bedrooms"]
    if not isinstance(price, (int, float)) or not (cfg["min_price"] <= price <= cfg["max_price"]):
        return False
    return beds in cfg["bedrooms"]


def send_telegram(text):
    if not (TG_TOKEN and TG_CHAT):
        print("TELEGRAM not configured:\n" + text)
        return
    r = http.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        json={"chat_id": TG_CHAT, "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": False},
        timeout=30,
    )
    if r.status_code != 200:
        print("Telegram error:", r.status_code, r.text[:300])


def fmt(ad):
    price = f"{int(ad['price']):,}" if ad["price"] else "—"
    lines = [
        "🏠 <b>إعلان جديد مطابق</b>",
        f"📍 {ad['district']}",
        f"💰 {price} ريال",
        f"🛏 {ad['bedrooms']} غرف" + (f" · 🚿 {ad['baths']}" if ad["baths"] else "")
        + (f" · 📐 {ad['area']} م²" if ad["area"] else ""),
        f"<a href=\"{ad['url']}\">فتح الإعلان</a>",
    ]
    return "\n".join(lines)


def main():
    cfg = json.load(open(CONFIG_PATH, encoding="utf-8"))
    first_run = not os.path.exists(SEEN_PATH)
    seen = set() if first_run else set(json.load(open(SEEN_PATH, encoding="utf-8")))

    new_matches, ok, failed = [], 0, 0
    for d in cfg["districts"]:
        for page in range(1, cfg.get("pages_per_district", 1) + 1):
            path = f"{cfg['category']}/{cfg['city']}/{d}" + (f"/{page}" if page > 1 else "")
            try:
                ads = fetch_listings(path)
                ok += 1
            except Exception as e:
                failed += 1
                print(f"[fail] {path}: {e}")
                break
            for ad in ads:
                if not ad["id"] or ad["id"] in seen:
                    continue
                seen.add(ad["id"])
                if matches(ad, cfg):
                    new_matches.append(ad)
            time.sleep(random.uniform(0.8, 2.0))

    print(f"pages ok={ok} failed={failed} new_matches={len(new_matches)} seen={len(seen)}")
    if ok == 0:
        print("All requests failed — the site is probably blocking this server.")
        sys.exit(1)

    json.dump(sorted(seen), open(SEEN_PATH, "w", encoding="utf-8"))

    if first_run:
        send_telegram(f"✅ بدأت مراقبة عقار.\nتم حفظ {len(seen)} إعلان موجود حالياً، "
                      f"وبنبهك على أي إعلان جديد مطابق من الحين.")
        return
    for ad in new_matches[:15]:
        send_telegram(fmt(ad))
        time.sleep(1)
    if len(new_matches) > 15:
        send_telegram(f"…و {len(new_matches) - 15} إعلانات مطابقة أخرى.")


if __name__ == "__main__":
    main()
