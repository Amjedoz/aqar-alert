"""مراقبة إعلانات عقار (sa.aqar.fm) وإرسال تنبيه تلغرام عند نزول إعلان جديد مطابق.
يدعم أوامر تلغرام وأزرار على الإعلانات وتقرير دوري وتنبيه عند التعطل."""
import json
import os
import random
import re
import time
from html import escape
from html.parser import HTMLParser
from urllib.parse import quote, unquote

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
TG_API = f"https://api.telegram.org/bot{TG_TOKEN}"
ID_BUFFER = 500  # هامش بسيط لإعلانات نُشرت قبل شوي وتأخرت مراجعتها
REPORT_EVERY = 6 * 3600  # التقرير الدوري كل ٦ ساعات
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "ar,en;q=0.8",
}

HELP = """<b>أوامر البوت</b>
/list — الإعدادات الحالية
/add اسم الحي — إضافة حي (مثال: /add النخيل)
/remove اسم الحي — حذف حي
/min 20000 — أقل سعر
/max 45000 — أعلى سعر
/rooms 2 3 — عدد غرف النوم المقبولة
/pause — إيقاف مؤقت للتنبيهات
/resume — تشغيل التنبيهات
/saved — الإعلانات اللي حفظتها
/status — حالة البوت الآن

⏱ الأوامر تتنفذ في التشغيل الجاي (خلال ١٠–٢٠ دقيقة)."""


# ---------------------------------------------------------------- عقار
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


SESSION = None


def get_session():
    """جلسة وحدة لكل التشغيل (مثل المتصفح): نفس الاتصال والكوكيز، وتبدأ بزيارة الصفحة الرئيسية."""
    global SESSION
    if SESSION is None:
        SESSION = http.Session(**IMPERSONATE) if IMPERSONATE else http.Session()
        SESSION.headers.update(HEADERS)
        try:
            SESSION.get(BASE + "/", timeout=30)
            time.sleep(random.uniform(1.5, 3.0))
        except Exception as e:
            print("[warmup]", e)
    return SESSION


def fetch_listings(path):
    url = BASE + "/" + quote(path)
    r = get_session().get(url, timeout=30)
    if r.status_code in (403, 429):  # محاولة ثانية بعد انتظار قصير
        time.sleep(random.uniform(8, 15))
        r = get_session().get(url, timeout=30)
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


# ---------------------------------------------------------------- تلغرام
def tg(method, **payload):
    if not (TG_TOKEN and TG_CHAT):
        print(f"[telegram disabled] {method}: {payload.get('text', '')[:200]}")
        return None
    try:
        r = http.post(f"{TG_API}/{method}", json=payload, timeout=30)
        data = r.json()
        if not data.get("ok"):
            print("Telegram error:", method, str(data)[:300])
        return data
    except Exception as e:  # تلغرام لا يوقف المراقبة
        print("Telegram exception:", method, e)
        return None


def send(text, buttons=None):
    payload = {"chat_id": TG_CHAT, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": True}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    return tg("sendMessage", **payload)


def fmt(ad):
    price = f"{int(ad['price']):,}" if ad["price"] else "—"
    lines = [
        "🏠 <b>إعلان جديد مطابق</b>",
        f"📍 {escape(ad['district'])}",
        f"💰 {price} ريال",
        f"🛏 {ad['bedrooms']} غرف" + (f" · 🚿 {ad['baths']}" if ad["baths"] else "")
        + (f" · 📐 {ad['area']} م²" if ad["area"] else ""),
        f"<a href=\"{escape(ad['url'] or '')}\">فتح الإعلان</a>",
    ]
    return "\n".join(lines)


def ad_buttons(ad_id):
    return [[{"text": "⭐ مهتم", "callback_data": f"fav:{ad_id}"},
             {"text": "🚫 مو مناسب", "callback_data": f"hide:{ad_id}"}]]


# ---------------------------------------------------------------- أسماء الأحياء
def norm(s):
    s = s.strip().replace("حي ", "").replace("-", " ")
    s = re.sub("[إأآا]", "ا", s)
    s = s.replace("ى", "ي").replace("ة", "ه")
    s = re.sub(r"\s+", " ", s)
    return s[2:] if s.startswith("ال") else s


REGIONS = ["شمال-الرياض", "شرق-الرياض", "غرب-الرياض", "جنوب-الرياض", "وسط-الرياض"]


def district_table(cfg):
    """يجيب قائمة الأحياء من صفحات مناطق الرياض في عقار: {اسم الحي: [روابطه]}."""
    table = {}
    for region in REGIONS:
        url = BASE + "/" + quote(f"{cfg['category']}/{cfg['city']}/{region}")
        try:
            html = http.get(url, headers=HEADERS, timeout=30, **IMPERSONATE).text
        except Exception as e:
            print("[districts]", region, e)
            continue
        for slug in set(re.findall(r'href="/[^"/]+/[^"/]+/[^"/]+/(%D8%AD%D9%8A-[^"/?]+|حي-[^"/?]+)"', html)):
            slug = unquote(slug)
            name = slug[3:].replace("-", " ")
            table.setdefault(name, []).append(f"{region}/{slug}")
    return table


def resolve_district(name, cfg):
    """يرجّع روابط الحي في عقار (بعض الأحياء موجودة في منطقتين)."""
    table = district_table(cfg)
    target = norm(name)
    exact = [paths for n, paths in table.items() if norm(n) == target]
    if exact:
        return exact[0]
    partial = [p for n, paths in table.items() if target and target in norm(n) for p in paths]
    return partial if len(partial) <= 2 else []


def district_label(path):
    return path.split("/")[-1].replace("حي-", "").replace("-", " ")


# ---------------------------------------------------------------- الحالة
def load_state():
    if not os.path.exists(SEEN_PATH):
        return {"ids": [], "districts": [], "max_id": 0, "first_run": True}
    data = json.load(open(SEEN_PATH, encoding="utf-8"))
    if isinstance(data, list):  # أقدم صيغة
        data = {"ids": data, "districts": None}
    if data.get("max_id") is None:
        data["max_id"] = max((int(i) for i in data["ids"] if str(i).isdigit()), default=0)
    return data


def new_stats():
    return {"runs": 0, "pages": 0, "failed_pages": 0, "new_ads": 0, "alerts": 0}


# ---------------------------------------------------------------- الأوامر والأزرار
def process_updates(state, cfg):
    """يقرأ رسائل وأزرار تلغرام اللي وصلت من آخر تشغيل. يرجّع True لو تغيّرت الإعدادات."""
    if not (TG_TOKEN and TG_CHAT):
        return False
    data = tg("getUpdates", offset=state.get("tg_offset", 0), timeout=0,
              allowed_updates=["message", "callback_query"])
    if not data or not data.get("ok"):
        return False
    changed = False
    search = cfg["searches"][0]
    saved = state.setdefault("saved", [])
    hidden = set(state.setdefault("hidden", []))
    ads_index = state.setdefault("recent_ads", {})

    for upd in data["result"]:
        state["tg_offset"] = upd["update_id"] + 1

        cq = upd.get("callback_query")
        if cq:
            msg = cq.get("message") or {}
            if str(msg.get("chat", {}).get("id")) != str(TG_CHAT):
                continue  # أمان: نتجاهل أي أحد غيرك
            action, _, ad_id = (cq.get("data") or "").partition(":")
            tg("answerCallbackQuery", callback_query_id=cq["id"])  # قد يكون انتهى وقته، عادي
            if action == "fav":
                if ad_id not in [s["id"] for s in saved]:
                    info = ads_index.get(ad_id, {})
                    saved.append({"id": ad_id, **info})
                tg("editMessageReplyMarkup", chat_id=TG_CHAT, message_id=msg["message_id"],
                   reply_markup={"inline_keyboard": [[{"text": "✅ محفوظ في /saved",
                                                       "callback_data": "noop:"}]]})
            elif action == "hide":
                hidden.add(ad_id)
                saved[:] = [s for s in saved if s["id"] != ad_id]
                res = tg("deleteMessage", chat_id=TG_CHAT, message_id=msg["message_id"])
                if not res or not res.get("ok"):  # بعد ٤٨ ساعة ما ينحذف، فنعدّل الأزرار
                    tg("editMessageReplyMarkup", chat_id=TG_CHAT, message_id=msg["message_id"],
                       reply_markup={"inline_keyboard": [[{"text": "🚫 مخفي",
                                                           "callback_data": "noop:"}]]})
            continue

        msg = upd.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != str(TG_CHAT):
            continue
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            continue
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()

        if cmd in ("/start", "/help"):
            send(HELP)
        elif cmd == "/list":
            names = "، ".join(district_label(d) for d in search["districts"])
            send(f"<b>الإعدادات الحالية</b>\n"
                 f"{'⏸ متوقف مؤقتاً' if state.get('paused') else '▶️ شغّال'}\n"
                 f"💰 من {search['min_price']:,} إلى {search['max_price']:,} ريال\n"
                 f"🛏 الغرف: {' أو '.join(map(str, search['bedrooms']))}\n"
                 f"📍 {len(search['districts'])} رابط حي:\n{names}")
        elif cmd == "/add":
            paths = resolve_district(arg, cfg) if arg else []
            added = [p for p in paths if p not in search["districts"]]
            if not paths:
                send(f"ما لقيت حي باسم «{escape(arg)}» في الرياض. اكتب الاسم مثل ما يطلع في عقار.")
            elif not added:
                send(f"«{escape(district_label(paths[0]))}» موجود أصلاً في القائمة.")
            else:
                search["districts"].extend(added)
                changed = True
                send(f"✅ أضفت حي {escape(district_label(added[0]))}"
                     + (f" ({len(added)} روابط)" if len(added) > 1 else "")
                     + ". الإعلانات الحالية فيه بتنحفظ بدون تنبيه، والجديدة بتوصلك.")
        elif cmd == "/remove":
            target = norm(arg) if arg else ""
            removed = [d for d in search["districts"] if target and norm(district_label(d)) == target]
            if removed:
                search["districts"] = [d for d in search["districts"] if d not in removed]
                changed = True
                send(f"🗑 حذفت حي {escape(district_label(removed[0]))}.")
            else:
                send(f"«{escape(arg)}» مو موجود في القائمة. شوف /list")
        elif cmd in ("/min", "/max"):
            num = re.sub(r"[^\d]", "", arg.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")))
            if not num:
                send(f"اكتب رقم، مثال: {cmd} 40000")
            else:
                key = "min_price" if cmd == "/min" else "max_price"
                search[key] = int(num)
                changed = True
                send(f"✅ {'أقل' if cmd == '/min' else 'أعلى'} سعر صار {int(num):,} ريال.")
        elif cmd == "/rooms":
            nums = sorted({int(n) for n in re.findall(r"\d+", arg.translate(
                str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")))})
            if not nums:
                send("اكتب عدد الغرف، مثال: /rooms 2 3")
            else:
                search["bedrooms"] = nums
                changed = True
                send(f"✅ الغرف المقبولة: {' أو '.join(map(str, nums))}.")
        elif cmd == "/pause":
            state["paused"] = True
            send("⏸ وقفت التنبيهات مؤقتاً. ارجع شغّلها بـ /resume")
        elif cmd == "/resume":
            state["paused"] = False
            send("▶️ رجعت التنبيهات تشتغل.")
        elif cmd == "/saved":
            if not saved:
                send("ما عندك إعلانات محفوظة. اضغط ⭐ مهتم على أي إعلان.")
            else:
                rows = []
                for i, s in enumerate(saved[-30:], 1):
                    price = f"{int(s['price']):,}" if s.get("price") else "—"
                    rows.append(f"{i}. {escape(s.get('district', ''))} · {price} ريال · "
                                f"<a href=\"{escape(s.get('url', ''))}\">فتح</a>")
                send("<b>⭐ إعلاناتك المحفوظة</b>\n" + "\n".join(rows))
        elif cmd == "/status":
            st = state.get("stats", new_stats())
            send(f"<b>حالة البوت</b>\n"
                 f"{'⏸ متوقف مؤقتاً' if state.get('paused') else '▶️ شغّال'}\n"
                 f"منذ آخر تقرير: {st['runs']} تشغيل، {st['pages']} صفحة، "
                 f"{st['alerts']} تنبيه.")
        else:
            send("ما فهمت الأمر. اكتب /help")

    state["hidden"] = sorted(hidden)
    return changed


# ---------------------------------------------------------------- التشغيل
def main():
    cfg = json.load(open(CONFIG_PATH, encoding="utf-8"))
    state = load_state()
    first_run = state.pop("first_run", False)
    seen = set(state["ids"])
    all_districts = [d for s in cfg["searches"] for d in s["districts"]]
    seeded = set(state["districts"]) if state["districts"] is not None else set(all_districts)
    stats = state.setdefault("stats", new_stats())
    now = int(time.time())
    state.setdefault("last_report", now)

    config_changed = process_updates(state, cfg)
    if config_changed:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            f.write(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")

    threshold = state["max_id"] - ID_BUFFER
    run_max = state["max_id"]
    hidden = set(state.get("hidden", []))
    ads_index = state.setdefault("recent_ads", {})
    new_matches, ok, failed, new_ads = [], 0, 0, 0
    consecutive_fail = 0

    if not state.get("paused"):
        for search in cfg["searches"]:
            for d in search["districts"]:
                if consecutive_fail >= 3 and ok == 0:
                    print("[abort] first districts all blocked; skipping the rest of this run")
                    failed += 1
                    continue
                silent = d not in seeded  # حي جديد: نحفظ إعلاناته الحالية بدون تنبيه
                d_ok = False
                for page in range(1, cfg.get("pages_per_district", 1) + 1):
                    path = f"{cfg['category']}/{cfg['city']}/{d}" + (f"/{page}" if page > 1 else "")
                    try:
                        ads = fetch_listings(path)
                        ok += 1
                        d_ok = True
                        consecutive_fail = 0
                    except Exception as e:
                        failed += 1
                        consecutive_fail += 1
                        print(f"[fail] {path}: {e}")
                        break
                    for ad in ads:
                        if not ad["id"] or ad["id"] in seen:
                            continue
                        seen.add(ad["id"])
                        new_ads += 1
                        ad_num = int(ad["id"]) if ad["id"].isdigit() else 0
                        run_max = max(run_max, ad_num)
                        # إعلان قديم رجع للواجهة بعد "تحديث" المعلن: رقمه أقل من الحد، فنتجاهله
                        if (not silent and ad_num > threshold and ad["id"] not in hidden
                                and matches(ad, search)):
                            new_matches.append(ad)
                    time.sleep(random.uniform(2.0, 4.0))
                if d_ok:
                    seeded.add(d)

    print(f"pages ok={ok} failed={failed} new_matches={len(new_matches)} seen={len(seen)}")

    # تنبيه التعطل: مرة وحدة عند التعطل، ومرة عند الرجوع
    if not state.get("paused"):
        blocked = ok == 0
        if blocked and not state.get("blocked"):
            send("⚠️ البوت ما قدر يفتح عقار في هذا التشغيل (ممكن حظر أو عطل في الموقع). "
                 "بيحاول تلقائياً كل ١٠ دقائق، وبعلمك أول ما يرجع.")
        elif not blocked and state.get("blocked"):
            send("✅ رجع البوت يقرأ عقار بشكل طبيعي.")
        state["blocked"] = blocked

    # التنبيهات
    if first_run and ok:
        send(f"✅ بدأت مراقبة عقار.\nتم حفظ {len(seen)} إعلان موجود حالياً، "
             f"وبنبهك على أي إعلان جديد مطابق من الحين.\nاكتب /help لقائمة الأوامر.")
    else:
        for ad in new_matches[:15]:
            ads_index[ad["id"]] = {"url": ad["url"], "district": ad["district"],
                                   "price": ad["price"]}
            send(fmt(ad), ad_buttons(ad["id"]))
            time.sleep(1)
        if len(new_matches) > 15:
            send(f"…و {len(new_matches) - 15} إعلانات مطابقة أخرى.")

    # الإحصائيات والتقرير الدوري
    stats["runs"] += 1
    stats["pages"] += ok
    stats["failed_pages"] += failed
    stats["new_ads"] += new_ads
    stats["alerts"] += min(len(new_matches), 15) if not first_run else 0
    if now - state["last_report"] >= REPORT_EVERY:
        total = stats["pages"] + stats["failed_pages"]
        fail_pct = round(100 * stats["failed_pages"] / total) if total else 0
        send(f"📊 <b>تقرير آخر ٦ ساعات</b>\n"
             f"{'⏸ متوقف مؤقتاً' if state.get('paused') else '▶️ البوت شغّال'}\n"
             f"🔄 {stats['runs']} تشغيل\n"
             f"📄 {stats['pages']} صفحة مفحوصة"
             + (f" ({fail_pct}٪ فشل)" if fail_pct else "") + "\n"
             f"🆕 {stats['new_ads']} إعلان جديد في أحيائك\n"
             f"🔔 {stats['alerts']} تنبيه مطابق لطلبك")
        state["stats"] = new_stats()
        state["last_report"] = now

    # حفظ الحالة (نحتفظ بآخر ٣٠٠ إعلان مرسل فقط لأزرار الحفظ)
    if len(ads_index) > 300:
        for k in sorted(ads_index, key=lambda x: int(x) if x.isdigit() else 0)[:-300]:
            del ads_index[k]
    state.update({"ids": sorted(seen), "districts": sorted(seeded), "max_id": run_max})
    with open(SEEN_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)


if __name__ == "__main__":
    main()
