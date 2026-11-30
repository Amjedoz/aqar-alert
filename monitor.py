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
STATS_PATH = os.path.join(HERE, "stats.json")
REPORT_EVERY = 3600  # تقرير كل ساعة
RUN_BUDGET = 9 * 60  # أقصى مدة للبحث في التشغيل الواحد، عشان يحفظ ويرسل قبل ما ينقطع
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
    if r.status_code in (403, 429):  # عقار يحد من كثرة الطلبات: ننتظر ونحاول مرة ثانية
        time.sleep(random.uniform(8, 12))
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


def hourly_report(run_ok, pages_ok, pages_failed, done_districts, all_districts, new_ads, n_matches):
    """يجمع إحصائيات كل تشغيل، ويرسل ملخص على تلغرام كل ساعة."""
    now = int(time.time())
    try:
        st = json.load(open(STATS_PATH, encoding="utf-8"))
    except Exception:
        st = {}
    st.setdefault("since", now)
    for k in ("runs", "runs_failed", "pages", "pages_failed", "new_ads", "matches"):
        st.setdefault(k, 0)
    done = set(st.get("districts_done", []))
    st["runs"] += 1
    st["runs_failed"] += 0 if run_ok else 1
    st["pages"] += pages_ok
    st["pages_failed"] += pages_failed
    st["new_ads"] += new_ads
    st["matches"] += n_matches
    done |= set(done_districts)
    st["districts_done"] = sorted(done)

    total_districts = len(all_districts)
    if now - st["since"] >= REPORT_EVERY:
        lines = [
            "📊 <b>ملخص آخر ساعة</b>",
            f"🔄 عمليات البحث: {st['runs']}" + (f" (منها {st['runs_failed']} انحظرت)" if st["runs_failed"] else ""),
            f"📍 الأحياء اللي انفحصت كاملة: {len(done)} من {total_districts}",
            f"📄 الصفحات المقروءة: {st['pages']}" + (f" (ورُفض {st['pages_failed']} طلب)" if st["pages_failed"] else ""),
            f"🆕 إعلانات جديدة نزلت في أحيائك: {st['new_ads']}",
            f"🔔 منها مطابق لطلبك: {st['matches']}",
        ]
        missing = [d.split("/")[-1].replace("حي-", "").replace("-", " ")
                   for d in all_districts if d not in done]
        if missing:
            lines.append("⚠️ ما اكتمل فحصها (بسبب الحظر): " + "، ".join(missing))
            lines.append("بتنفحص في الساعة الجاية.")
        send_telegram("\n".join(lines))
        st = {"since": now}
    json.dump(st, open(STATS_PATH, "w", encoding="utf-8"), ensure_ascii=False)


def main():
    cfg = json.load(open(CONFIG_PATH, encoding="utf-8"))
    first_run = not os.path.exists(SEEN_PATH)
    seen = set() if first_run else set(json.load(open(SEEN_PATH, encoding="utf-8")))

    # عقار ما يرتب الإعلانات من الأحدث، فنقرأ كل صفحات كل حي (مفلترة بالسعر من عقار نفسه)
    # وأي إعلان ما شفناه قبل = إعلان جديد في السوق
    filter_path = cfg.get("filter_path", "")
    max_pages = cfg.get("max_pages", 40)
    new_matches, ok, failed, new_ads, done_districts = [], 0, 0, 0, []
    districts = list(cfg["districts"])
    random.shuffle(districts)  # ترتيب مختلف كل مرة، عشان لو انقطع التشغيل ما تتأثر نفس الأحياء دايماً
    consecutive_fail = 0
    started = time.time()
    for d in districts:
        if time.time() - started > RUN_BUDGET:
            print("[stop] time budget reached; remaining districts next run")
            break
        if consecutive_fail >= 3:
            print("[stop] too many blocked requests in a row; ending this run early")
            break
        base = f"{cfg['category']}/{cfg['city']}/{d}" + (f"/{filter_path}" if filter_path else "")
        run_ids = set()
        district_failed = False
        for page in range(1, max_pages + 1):
            path = base + (f"/{page}" if page > 1 else "")
            try:
                ads = fetch_listings(path)
                ok += 1
                consecutive_fail = 0
            except Exception as e:
                failed += 1
                consecutive_fail += 1
                district_failed = True
                print(f"[fail] {path}: {e}")
                break
            # أحياناً عقار يعرض إعلانات من مدن ثانية لما الحي ما فيه نتائج كفاية؛ نتجاهلها
            slug = d.split("/")[-1]
            local = [ad for ad in ads if slug in (ad["url"] or "")]
            if not local:
                break
            fresh = [ad for ad in local if ad["id"] and ad["id"] not in run_ids]
            if not fresh:  # آخر الصفحات: عقار يعيد نفس الإعلانات
                break
            for ad in fresh:
                run_ids.add(ad["id"])
                if ad["id"] in seen:
                    continue
                seen.add(ad["id"])
                new_ads += 1
                if matches(ad, cfg):
                    new_matches.append(ad)
            time.sleep(random.uniform(2.0, 3.5))
            if len(ads) < 20:
                break
        if not district_failed:
            done_districts.append(d)

    print(f"pages ok={ok} failed={failed} new_matches={len(new_matches)} seen={len(seen)}")
    if ok == 0:
        print("All requests failed — the site is probably blocking this server.")
        hourly_report(False, 0, failed, [], cfg["districts"], 0, 0)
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
    hourly_report(True, ok, failed, done_districts, cfg["districts"], new_ads, len(new_matches))


if __name__ == "__main__":
    main()
