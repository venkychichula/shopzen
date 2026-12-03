# =====================================================================
# SHOPZEN AI - VERIFIED RETAILER SHOPPING ASSISTANT
# Product relevance, retailer-owned links and verified live-price extraction
# Prices and history are shown only when supported by retailer observations
# =====================================================================
from fastapi import FastAPI, Response, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import os, json, random, hashlib, hmac, uuid, time, re, socket, tempfile
import urllib.parse, urllib.request, concurrent.futures, html, base64
from html.parser import HTMLParser
from datetime import datetime, timedelta
from collections import OrderedDict
from dotenv import load_dotenv
from shopzen_engine.providers import complete_json
from shopzen_engine.intent import classify_request
from shopzen_engine.runtime import get_engine_status
load_dotenv()

app = FastAPI(title="ShopZen AI", version="32.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
try:
    from openai import OpenAI
    # Keep the app importable for tests and local UI work without an API key.
    client = OpenAI(api_key=GROQ_API_KEY, base_url="https://api.groq.com/openai/v1") if GROQ_API_KEY else None
except ImportError:
    OpenAI = None
    client = None
MODELS = [m.strip() for m in os.getenv("SHOPZEN_CLOUD_MODELS", "openai/gpt-oss-20b").split(",") if m.strip()]
VISION_MODEL = os.getenv("SHOPZEN_VISION_MODEL", "qwen/qwen3.8-27b")
STORE_FILE = os.getenv(
    "SHOPZEN_STORE_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent_store.json")
)
USERS, FEEDBACK, SEARCH_HISTORY, CONVERSATIONS, ROOMS, WISHLISTS = {}, [], {}, {}, {}, {}
LAST_ACTIVE, RATE_BUCKETS, ASKED, CLARIFY_STATE = {}, {}, {}, {}
SESSION_TTL = 60 * 60 * 24 * 7
CHAT_COUNT = 0
CACHE = OrderedDict(); CACHE_MAX = 100
LIVE_CACHE = {}
LIVE_CACHE_MAX = 200
PRICE_OBSERVATIONS = {}

def _cache_live_results(key, results):
    """Store bounded retailer results so arbitrary searches cannot grow RAM forever."""
    LIVE_CACHE[key] = {"ts": time.time(), "results": results}
    while len(LIVE_CACHE) > LIVE_CACHE_MAX:
        LIVE_CACHE.pop(next(iter(LIVE_CACHE)), None)

def load_store():
    global USERS, FEEDBACK, SEARCH_HISTORY, CONVERSATIONS, ROOMS, WISHLISTS, PRICE_OBSERVATIONS
    try:
        if os.path.exists(STORE_FILE):
            with open(STORE_FILE, encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                raise ValueError("Stored data must be a JSON object")
            USERS = d.get("users", {}) if isinstance(d.get("users", {}), dict) else {}
            FEEDBACK = d.get("feedback", []) if isinstance(d.get("feedback", []), list) else []
            SEARCH_HISTORY = d.get("search_history", {}) if isinstance(d.get("search_history", {}), dict) else {}
            CONVERSATIONS = d.get("conversations", {}) if isinstance(d.get("conversations", {}), dict) else {}
            ROOMS = d.get("rooms", {}) if isinstance(d.get("rooms", {}), dict) else {}
            WISHLISTS = d.get("wishlists", {}) if isinstance(d.get("wishlists", {}), dict) else {}
            PRICE_OBSERVATIONS = d.get("price_observations", {}) if isinstance(d.get("price_observations", {}), dict) else {}
    except Exception as exc:
        print("STORE LOAD ERROR:", str(exc)[:160])

def save_store():
    """Write the JSON store atomically so an interrupted write cannot corrupt user data."""
    temp_path = None
    try:
        target = os.path.abspath(STORE_FILE)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        payload = {"users": USERS, "feedback": FEEDBACK, "search_history": SEARCH_HISTORY,
                   "conversations": CONVERSATIONS, "rooms": ROOMS, "wishlists": WISHLISTS,
                   "price_observations": PRICE_OBSERVATIONS}
        fd, temp_path = tempfile.mkstemp(prefix=".shopzen-", suffix=".tmp", dir=os.path.dirname(target))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, target)
    except Exception as exc:
        print("STORE SAVE ERROR:", str(exc)[:160])
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
load_store()

APP_SECRET = os.getenv("SHOPZEN_APP_SECRET", "").strip() or GROQ_API_KEY or uuid.uuid4().hex
def make_token(uid):
    exp = int(time.time()) + SESSION_TTL
    payload = uid + "." + str(exp)
    sig = hmac.new(APP_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return payload + "." + sig

def verify_token(tok):
    try:
        uid, exp, sig = tok.rsplit(".", 2)
        if int(exp) <= time.time(): return None
        expect = hmac.new(APP_SECRET.encode(), (uid + "." + exp).encode(), hashlib.sha256).hexdigest()
        return uid if hmac.compare_digest(sig, expect) else None
    except Exception:
        return None

# --------------- VERIFIED RETAILER PRICE ENGINE ---------------
# Static catalogue prices are intentionally not used as current-price evidence.

# ------------------- RETAILER ENGINE V2 -------------------
# ShopZen V2:
# EXACT  = verified retailer product URL
# LIKELY = product page found, but exact variant is not guaranteed
# SEARCH = safe retailer search page
#
# IMPORTANT:
# We never expose DuckDuckGo/search-engine URLs to users.

STORE_LIST = [
    "Amazon", "Flipkart", "Croma", "Tata CLiQ",
    "Reliance Digital", "Vijay Sales", "Snapdeal",
    "Myntra", "AJIO", "H&M", "Zara", "Levi's"
]

STORE_DOMAINS = {
    "Amazon": "amazon.in",
    "Flipkart": "flipkart.com",
    "Croma": "croma.com",
    "Tata CLiQ": "tatacliq.com",
    "Reliance Digital": "reliancedigital.in",
    "Vijay Sales": "vijaysales.com",
    "Snapdeal": "snapdeal.com",
    "Myntra": "myntra.com",
    "AJIO": "ajio.com",
    "H&M": "hm.com",
    "Zara": "zara.com",
    "Levi's": "levi.in"
}


# ---------------------------------------------------------
# Basic HTTP helper
# ---------------------------------------------------------

def _http_get(url):
    """Fetch a bounded HTML response and reject unsafe cross-domain redirects."""
    parsed = urllib.parse.urlparse(str(url or ""))
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Only valid HTTP(S) URLs are allowed")

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-IN,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Cache-Control": "no-cache"
        }
    )
    requested_host = parsed.hostname.lower().rstrip(".")
    with urllib.request.urlopen(req, timeout=12) as response:
        final = urllib.parse.urlparse(response.geturl())
        final_host = (final.hostname or "").lower().rstrip(".")
        same_site_host = (
            final_host == requested_host
            or final_host.endswith("." + requested_host)
            or requested_host.endswith("." + final_host)
        )
        if final.scheme not in ("http", "https") or not same_site_host:
            raise ValueError("Retailer/search request redirected to an unrelated host")
        body = response.read(8 * 1024 * 1024 + 1)
        if len(body) > 8 * 1024 * 1024:
            raise ValueError("Upstream page exceeded the 8 MB response limit")
        charset = response.headers.get_content_charset() or "utf-8"
        return body.decode(charset, "replace")


# ---------------------------------------------------------
# Product text normalization
# ---------------------------------------------------------

def _normalize_product_text(text):
    text = (text or "").lower()

    # Common separators
    text = re.sub(r"[-_/|,:;()\[\]{}]+", " ", text)

    # Keep letters/numbers/spaces
    text = re.sub(r"[^a-z0-9\s]+", " ", text)

    # Normalize whitespace
    text = re.sub(r"\s+", " ", text).strip()

    return text


def _product_tokens(text):
    normalized = _normalize_product_text(text)
    # Treat "8 GB" and "8GB" as the same variant token.
    normalized = re.sub(r"\b(\d+)\s+(gb|tb)\b", r"\1\2", normalized)

    # Ignore very generic shopping words
    stop_words = {
        "buy",
        "best",
        "price",
        "online",
        "india",
        "new",
        "latest",
        "official",
        "store",
        "shop",
        "product",
        "products"
    }

    synonyms = {"trousers": "pants", "trouser": "pants", "pant": "pants",
                "jeans": "jean", "shirts": "shirt", "sneakers": "shoe",
                "trainers": "shoe", "tees": "tshirt"}
    return {
        synonyms.get(token, token)
        for token in normalized.split()
        if len(token) >= 2 and token not in stop_words
    }


def _match_confidence(query, candidate):
    """
    Returns a simple token-overlap confidence score.

    This is NOT an AI guarantee.
    It is only used to decide whether a discovered retailer URL
    looks sufficiently related to the requested product.
    """

    q_tokens = _product_tokens(query)
    c_tokens = _product_tokens(candidate)

    if not q_tokens or not c_tokens:
        return 0.0

    overlap = len(q_tokens & c_tokens)

    return round(overlap / max(len(q_tokens), 1), 2)

def _retailer_match_confidence(query, candidate):
    """Conservative product-page match; reject conflicting model/variant details."""
    q = _normalize_product_text(query)
    c = _normalize_product_text(candidate)
    qt, ct = _product_tokens(q), _product_tokens(c)
    if not qt or not ct:
        return 0.0

    accessory_terms = {
        "case", "cover", "charger", "cable", "screen protector",
        "tempered glass", "back cover", "phone holder", "laptop bag",
        "laptop sleeve", "keyboard cover", "watch strap"
    }
    if any(term in c for term in accessory_terms) and not any(term in q for term in accessory_terms):
        return 0.0

    q_models = {t for t in qt if re.search(r"\d", t)}
    c_models = {t for t in ct if re.search(r"\d", t)}
    if q_models and not q_models.issubset(c_models):
        return 0.0

    # Missing variant details are not proof of an exact match.
    q_ram = re.search(r"\b(\d{1,2})\s*gb\s*(?:ram|memory)\b|\b(?:ram|memory)\s*(\d{1,2})\s*gb\b", q)
    c_ram = re.search(r"\b(\d{1,2})\s*gb\s*(?:ram|memory)\b|\b(?:ram|memory)\s*(\d{1,2})\s*gb\b", c)
    if q_ram:
        requested_ram = next((x for x in q_ram.groups() if x), None)
        candidate_ram = next((x for x in c_ram.groups() if x), None) if c_ram else None
        if not candidate_ram or candidate_ram != requested_ram:
            return 0.0

    q_storage = set(re.findall(r"\b(\d{2,4})\s?(gb|tb)\b", q))
    c_storage = set(re.findall(r"\b(\d{2,4})\s?(gb|tb)\b", c))
    if q_storage and not q_storage.issubset(c_storage):
        return 0.0

    variants = {"pro", "plus", "ultra", "max", "mini", "lite", "fe", "neo", "se", "fold", "flip"}
    q_variants, c_variants = qt & variants, ct & variants
    if q_variants != c_variants and (q_variants or c_variants):
        return 0.0

    q_garment, c_garment = extract_garment_type(q), extract_garment_type(c)
    if q_garment and c_garment and q_garment != c_garment:
        return 0.0

    score = len(qt & ct) / max(1, len(qt))
    return round(score, 2) if score >= 0.65 else 0.0


# ---------------------------------------------------------
# Retailer URL validation
# ---------------------------------------------------------

def _is_allowed_retailer_url(store, url):
    """
    Security + correctness check.

    Only accept URLs belonging to the expected retailer.
    """

    if not url:
        return False

    try:
        parsed = urllib.parse.urlparse(url)

        if parsed.scheme not in ("http", "https"):
            return False

        hostname = (parsed.hostname or "").lower()

        expected = STORE_DOMAINS.get(store, "").lower()

        if not expected:
            return False

        return (
            hostname == expected
            or hostname.endswith("." + expected)
        )

    except Exception:
        return False


# ---------------------------------------------------------
# Safe retailer search URL
# ---------------------------------------------------------

def direct_url(store, name):
    """
    Always return a retailer-owned search page.

    This is the final fallback when ShopZen cannot safely
    identify an exact product page.
    """

    q = urllib.parse.quote_plus(name)

    SEARCH_URLS = {
        "Amazon": f"https://www.amazon.in/s?k={q}",

        "Flipkart": f"https://www.flipkart.com/search?q={q}",

        "Croma": f"https://www.croma.com/search/?text={q}",

        "Tata CLiQ": (
            f"https://www.tatacliq.com/search/?searchText={q}"
        ),

        "Reliance Digital": (
            f"https://www.reliancedigital.in/search?q={q}"
        ),

        "Vijay Sales": (
            f"https://www.vijaysales.com/search/{q}"
        ),

        "Snapdeal": (
            f"https://www.snapdeal.com/search?keyword={q}"
        ),
        "Myntra": f"https://www.myntra.com/search?q={q}",
        "AJIO": f"https://www.ajio.com/search/?text={q}",
        "H&M": f"https://www2.hm.com/en_in/search-results.html?q={q}",
        "Zara": f"https://www.zara.com/in/en/search?searchTerm={q}",
        "Levi's": f"https://www.levi.in/search?q={q}"
    }

    return SEARCH_URLS.get(
        store,
        "https://www.google.com/search?q=" + q
    )


# ---------------------------------------------------------
# Discover retailer product URL
# ---------------------------------------------------------


class _SearchAnchorParser(HTMLParser):
    """Parse result links regardless of href/class attribute order."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            attrs = dict(attrs)
            if attrs.get("href"):
                self.current = {"url": attrs["href"], "title": ""}

    def handle_data(self, data):
        if self.current is not None:
            self.current["title"] += data

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self.current is not None:
            item = self.current
            item["title"] = re.sub(r"\s+", " ", item["title"]).strip()
            if item["title"]:
                self.results.append(item)
            self.current = None


def _unwrap_search_result_url(raw_url):
    """Unwrap common DuckDuckGo and Bing organic-result redirects."""
    raw_url = html.unescape(str(raw_url or "")).strip()
    parsed = urllib.parse.urlparse(raw_url)
    params = urllib.parse.parse_qs(parsed.query)
    target = params.get("uddg", [""])[0] or params.get("url", [""])[0]
    if not target and params.get("u"):
        encoded = params["u"][0]
        if encoded.startswith("a1"):
            try:
                payload = encoded[2:]
                payload += "=" * (-len(payload) % 4)
                decoded = base64.urlsafe_b64decode(payload).decode("utf-8", "ignore")
                if decoded.startswith(("http://", "https://")):
                    target = decoded
            except Exception:
                pass
    if not target and raw_url.startswith("//duckduckgo.com/l/"):
        target = urllib.parse.parse_qs(
            urllib.parse.urlparse("https:" + raw_url).query
        ).get("uddg", [""])[0]
    return urllib.parse.unquote(html.unescape(target or raw_url))


def _search_engine_results(query, expected_domain=None):
    """Try independent HTML search providers and parse their organic links."""
    providers = (
        "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(query),
        "https://www.bing.com/search?q=" + urllib.parse.quote_plus(query),
    )
    for search_url in providers:
        try:
            page = _http_get(search_url)
            parser = _SearchAnchorParser()
            parser.feed(page)
            parsed = []
            for item in parser.results:
                target = _unwrap_search_result_url(item["url"])
                if target.startswith(("http://", "https://")):
                    parsed.append((target, item["title"]))
            if expected_domain:
                parsed = [
                    (url, title) for url, title in parsed
                    if (urllib.parse.urlparse(url).hostname or "").lower() == expected_domain
                    or (urllib.parse.urlparse(url).hostname or "").lower().endswith("." + expected_domain)
                ]
            if parsed:
                return parsed
        except Exception as exc:
            print("SEARCH PROVIDER ERROR:", urllib.parse.urlparse(search_url).netloc, str(exc)[:120])
    return []


def _resolve_exact(domain, name):
    """Find an exact retailer PDP using resilient search-result parsing."""
    store = next((k for k, v in STORE_DOMAINS.items() if v == domain), None)
    if not store:
        return None
    try:
        results = _search_engine_results("site:" + domain + " " + name, domain)
        candidates = []
        for target, result_title in results[:30]:
            if not _is_allowed_retailer_url(store, target):
                continue
            path = urllib.parse.urlparse(target).path.lower()
            if not path or any(x in path for x in (
                "/search", "/category", "/collections", "/sale", "/help"
            )):
                continue
            score = max(
                _match_confidence(name, result_title),
                _match_confidence(name, path.replace("/", " "))
            )
            if score >= 0.35:
                candidates.append((score, target, result_title))
        candidates.sort(key=lambda x: x[0], reverse=True)
        for score, target, result_title in candidates[:8]:
            details = _fetch_product_metadata(target)
            actual_title = details.get("title") or result_title
            if _retailer_match_confidence(name, actual_title) >= 0.65:
                return {"url": target, "details": details, "result_title": result_title}
    except Exception as exc:
        print("RETAILER SEARCH ERROR:", domain, str(exc)[:160])
    return None


def _fetch_product_metadata(url):
    """Extract a price tied to retailer Product/Offer metadata, not arbitrary page text."""
    empty = {"title": "", "image_url": "", "brand": "", "price": None, "sizes": []}
    try:
        page = _http_get(url)
        title = image_url = brand = ""
        candidates = []
        sizes = []

        def tag_attrs(tag):
            return {k.lower(): html.unescape(v) for k, _, v in re.findall(
                r"""([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*(["'])(.*?)\2""", tag, re.I | re.S
            )}

        for tag in re.findall(r"<meta\b[^>]*>", page, re.I | re.S):
            a = tag_attrs(tag)
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            value = (a.get("content") or "").strip()
            if key in ("og:title", "twitter:title") and value and not title:
                title = value
            elif key in ("og:image", "twitter:image") and value and not image_url:
                image_url = value
            elif key in ("product:brand", "brand") and value and not brand:
                brand = value
            elif key in ("product:price:amount", "og:price:amount", "price", "product:price") and value:
                candidates.append((value, a.get("currency", "")))
            elif key in ("product:price:currency", "og:price:currency", "pricecurrency") and value and candidates:
                candidates[-1] = (candidates[-1][0], value)

        title_box, image_box, brand_box = [title], [image_url], [brand]

        def walk(node):
            if isinstance(node, list):
                for child in node:
                    walk(child)
            elif isinstance(node, dict):
                typ = node.get("@type", [])
                types = [str(x).lower() for x in (typ if isinstance(typ, list) else [typ])]
                if any("product" in x for x in types) or ("offers" in node and "name" in node):
                    node_title = str(node.get("name") or "").strip()
                    if node_title and not title_box[0]:
                        title_box[0] = node_title
                    # Product pages often embed recommendations alongside the main
                    # product. Only accept structured offers tied to the page title.
                    same_product = bool(
                        node_title and title_box[0]
                        and _retailer_match_confidence(title_box[0], node_title) >= 0.65
                    )
                    if same_product:
                        img = node.get("image")
                        if img and not image_box[0]:
                            image_box[0] = str(img[0] if isinstance(img, list) else img)
                        b = node.get("brand")
                        if b and not brand_box[0]:
                            brand_box[0] = str(b.get("name") if isinstance(b, dict) else b)
                        size = node.get("size")
                        if size:
                            sizes.extend(size if isinstance(size, list) else [str(size)])
                        offers = node.get("offers") or []
                        for offer in (offers if isinstance(offers, list) else [offers]):
                            if isinstance(offer, dict):
                                value = offer.get("price") or offer.get("lowPrice")
                                if value is not None:
                                    candidates.append((str(value), str(offer.get("priceCurrency") or "")))
                for child in node.values():
                    if isinstance(child, (dict, list)):
                        walk(child)

        for block in re.findall(
            r"""<script\b[^>]*type=["']application/ld\+json["'][^>]*>(.*?)</script>""",
            page, re.I | re.S
        ):
            try:
                walk(json.loads(block.strip().replace("<!--", "").replace("-->", "")))
            except Exception:
                continue

        # Many modern retailer PDPs keep the live offer inside hydration
        # JSON (Next.js / React state) rather than JSON-LD. Read only product-
        # shaped objects that carry their own title and price fields.
        price_keys = (
            "price", "saleprice", "sellingprice", "finalprice",
            "discountedprice", "offerprice", "currentprice"
        )
        title_keys = ("name", "title", "productname", "producttitle")

        def walk_embedded(node):
            if isinstance(node, list):
                for child in node:
                    walk_embedded(child)
                return
            if not isinstance(node, dict):
                return

            product_title = next(
                (str(node.get(k)).strip() for k in title_keys
                 if isinstance(node.get(k), (str, int, float)) and str(node.get(k)).strip()),
                ""
            )
            if product_title:
                if not title_box[0]:
                    title_box[0] = product_title
                same_product = _retailer_match_confidence(title_box[0], product_title) >= 0.65
                if same_product:
                    for key, raw_value in node.items():
                        if str(key).lower() not in price_keys or raw_value is None:
                            continue
                        currency = (
                            node.get("priceCurrency") or node.get("currency")
                            or node.get("currencyCode") or node.get("price_currency") or ""
                        )
                        if isinstance(raw_value, dict):
                            currency = (
                                raw_value.get("currency") or raw_value.get("currencyCode")
                                or raw_value.get("priceCurrency") or currency
                            )
                            raw_value = (
                                raw_value.get("amount") or raw_value.get("value")
                                or raw_value.get("price")
                            )
                        if raw_value is not None:
                            candidates.append((str(raw_value), str(currency)))

            for child in node.values():
                if isinstance(child, (dict, list)):
                    walk_embedded(child)

        for attrs, block in re.findall(
            r"""<script\b([^>]*)>(.*?)</script>""", page, re.I | re.S
        ):
            if len(block) > 2_000_000:
                continue
            attr_text = attrs.lower()
            if "application/ld+json" in attr_text:
                continue
            if not any(token in attr_text for token in (
                "application/json", "__next_data__", "initial-state",
                "initial_state", "product-data", "product_data", "pdp-state"
            )):
                continue
            try:
                raw_json = block.strip()
                if not raw_json.startswith(("{", "[")):
                    start = min(
                        (pos for pos in (raw_json.find("{"), raw_json.find("[")) if pos >= 0),
                        default=-1
                    )
                    if start < 0:
                        continue
                    raw_json = raw_json[start:]
                walk_embedded(json.loads(raw_json))
            except Exception:
                continue

        title, image_url, brand = title_box[0], image_box[0], brand_box[0]
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        indian_host = any(host == d or host.endswith("." + d) for d in (
            "amazon.in", "flipkart.com", "croma.com", "tatacliq.com", "reliancedigital.in",
            "vijaysales.com", "snapdeal.com", "myntra.com", "ajio.com", "hm.com", "zara.com", "levi.in"
        ))
        price = None
        for raw, currency in candidates:
            cur = str(currency).strip().upper()
            if cur and cur not in ("INR", "RS", "₹"):
                continue
            if not cur and not indian_host:
                continue
            try:
                value = float(re.sub(r"[^0-9.]", "", str(raw).replace(",", "")))
                if 1 <= value <= 10000000:
                    price = int(value) if value.is_integer() else round(value, 2)
                    break
            except Exception:
                continue

        if not title:
            m = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
            if m:
                title = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        if image_url:
            image_url = urllib.parse.urljoin(url, image_url)
            if not image_url.startswith("https://"):
                image_url = ""
        return {
            "title": html.unescape(title)[:240],
            "image_url": image_url[:1000],
            "brand": brand[:100],
            "price": price,
            "sizes": list(dict.fromkeys(str(x) for x in sizes if x))[:12]
        }
    except Exception as exc:
        print("PRODUCT METADATA ERROR:", urllib.parse.urlparse(url).netloc, str(exc)[:160])
        return empty


def _price_from_page(url):
    """Return a retailer-published INR price when structured product metadata exposes it."""
    return _fetch_product_metadata(url).get("price")


def _fashion_candidate_matches(query, title):
    q = _product_tokens(query)
    t = _product_tokens(title)
    if not q or not t:
        return False, 0.0
    # Require the requested garment identity; do not accept generic accessories.
    qn = _normalize_product_text(query)
    tn = _normalize_product_text(title)
    garment_groups = [
        (("cargo",), ("pant", "pants", "trouser", "trousers")),
        (("jean", "jeans", "denim"), ("jean", "jeans", "denim")),
        (("shirt", "shirts", "tshirt", "t shirt"), ("shirt", "shirts", "tshirt")),
        (("hoodie",), ("hoodie",)),
        (("jacket",), ("jacket",)),
        (("dress",), ("dress",)),
        (("short", "shorts"), ("short", "shorts"))
    ]
    for triggers, required in garment_groups:
        if any(x in qn for x in triggers):
            if not any(x in tn for x in required):
                return False, 0.0
            break
    # If user named a brand, require that brand in the actual listing title.
    known_brands = ["levi's", "levis", "zara", "h&m", "roadster", "snitch", "puma", "adidas", "nike"]
    requested_brand = next((b for b in known_brands if b in qn), "")
    if requested_brand and requested_brand.replace("'", "") not in tn.replace("'", ""):
        return False, 0.0
    overlap = len(q & t)
    score = overlap / max(1, len(q))
    return score >= 0.45, score


def _discover_fashion_listing(store, query):
    domain = STORE_DOMAINS[store]
    try:
        results = _search_engine_results("site:" + domain + " " + query, domain)
        for target, title in results[:20]:
            if not _is_allowed_retailer_url(store, target):
                continue
            path = urllib.parse.urlparse(target).path.lower()
            if not path or any(x in path for x in ("/search", "/category", "/collections", "/sale")):
                continue
            if len(path.strip("/").split("/")) < 2:
                continue
            matched, score = _fashion_candidate_matches(query, title)
            if not matched:
                continue
            details = _fetch_product_metadata(target)
            actual_title = details.get("title") or title
            matched_page, page_score = _fashion_candidate_matches(query, actual_title)
            if not matched_page or page_score < 0.65:
                continue
            details["title"] = actual_title
            details["url"] = target
            # The retailer PDP title is stronger evidence than a shortened
            # search-engine snippet. Score the verified page title, not both.
            details["confidence"] = round(page_score, 2)
            return details
    except Exception as exc:
        print("FASHION LISTING ERROR:", store, str(exc)[:160])
    return None


# ---------------------------------------------------------
# Standard retailer result
# ---------------------------------------------------------

def _store_result(
    store, name, url, price=None, live=False,
    match_type="search", confidence=0.0,
    product_title="", image_url="", brand="", sizes=None
):
    """
    Keep every retailer response in the same format.

    match_type:
        exact
        likely
        search

    price_status:
        live
        unavailable
    """

    if match_type not in {
        "exact",
        "likely",
        "search"
    }:
        match_type = "search"

    # A price is publishable only when the URL belongs to this retailer and
    # the exact product title passed the conservative match threshold.
    title_score = _retailer_match_confidence(name, product_title) if product_title else 0.0
    try:
        numeric_price = float(price) if price is not None else None
        valid_price = numeric_price is not None and 0 < numeric_price <= 10000000
    except (TypeError, ValueError, OverflowError):
        numeric_price = None
        valid_price = False
    trusted_exact = (
        match_type == "exact" and confidence >= 0.65 and title_score >= 0.65
        and _is_allowed_retailer_url(store, url)
    )
    verified_price = trusted_exact and live and valid_price
    if not trusted_exact:
        live = False
        price = None
        if match_type == "exact":
            match_type = "likely" if _is_allowed_retailer_url(store, url) else "search"
    elif verified_price:
        price = int(numeric_price) if numeric_price.is_integer() else round(numeric_price, 2)
    else:
        live = False
        price = None

    if verified_price:
        price_status = "live"
    else:
        price_status = "unavailable"

    return {
        "store": store,
        "price": price,
        "url": url,
        "live": bool(live and price is not None),

        # NEW V2 fields
        "match_type": match_type,
        "confidence": round(
            max(0.0, min(1.0, confidence)),
            2
        ),
        "price_status": "verified" if price_status == "live" else "unavailable",
        "status": "price_verified" if live and price is not None else (
            "product_found_price_unavailable" if match_type in {"exact", "likely"} else "search_only"
        ),
        "price_source": "retailer_product_metadata" if live and price is not None else None,
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "product_title": product_title,
        "image_url": image_url,
        "brand": brand,
        "sizes": sizes or []
    }


# ---------------------------------------------------------
def _scrape_product_search(store, name, search_url, link_pattern, base_url):
    """Resolve several product cards, then read the price from each product page."""
    try:
        page = _http_get(search_url)
        raw_links = re.findall(link_pattern, page, re.I)
        urls = []
        for raw in raw_links[:12]:
            href = html.unescape(raw).replace("&amp;", "&")
            url = urllib.parse.urljoin(base_url, href.split("?")[0])
            if _is_allowed_retailer_url(store, url) and url not in urls:
                urls.append(url)
        for url in urls[:6]:
            details = _fetch_product_metadata(url)
            title = details.get("title") or ""
            score = _retailer_match_confidence(name, title) if title else 0.0
            # Keep a verified matching product link even when its price is hidden.
            if not title or score < 0.65:
                continue
            price = details.get("price")
            return _store_result(
                store, name, url, price=price, live=price is not None,
                match_type="exact",
                confidence=score, product_title=title,
                image_url=details.get("image_url", ""),
                brand=details.get("brand", ""),
                sizes=details.get("sizes", [])
            )
    except Exception as exc:
        print("STORE SEARCH PRICE ERROR:", store, str(exc)[:160])
    return None


def _scrape_flipkart(name):
    return _scrape_product_search(
        "Flipkart", name,
        "https://www.flipkart.com/search?q=" + urllib.parse.quote(name),
        r'href=["\']([^"\']*/p/itm[^"\']*)["\']',
        "https://www.flipkart.com"
    )


def _scrape_amazon(name):
    return _scrape_product_search(
        "Amazon", name,
        "https://www.amazon.in/s?k=" + urllib.parse.quote(name),
        r'href=["\']([^"\']*/(?:dp|gp/product)/[A-Z0-9]{10}[^"\']*)["\']',
        "https://www.amazon.in"
    )


def _live_store(store, name):
    if store == "Amazon":
        result = _scrape_amazon(name)
        if result: return result
    if store == "Flipkart":
        result = _scrape_flipkart(name)
        if result: return result
    domain = STORE_DOMAINS.get(store)
    if not domain: return _store_result(store, name, direct_url(store, name))
    candidate = _resolve_exact(domain, name)
    if candidate:
        candidate_url = candidate["url"]
        details = candidate["details"]
        actual_title = details.get("title") or candidate.get("result_title", "")
        score = _retailer_match_confidence(name, actual_title) if actual_title else 0.0
        if _is_allowed_retailer_url(store, candidate_url) and score >= 0.65:
            price = details.get("price")
            return _store_result(
                store, name, candidate_url, price=price, live=price is not None,
                match_type="exact" if score >= 0.60 else "likely",
                confidence=score, product_title=actual_title,
                image_url=details.get("image_url", ""), brand=details.get("brand", ""),
                sizes=details.get("sizes", [])
            )
    return _store_result(store, name, direct_url(store, name),
                         price=None, live=False, match_type="search", confidence=0.0)


def record_price_observations(name, results):
    """Persist one daily observation per retailer, but only for verified live prices."""
    key = _normalize_product_text(name)
    if not key:
        return
    checked = datetime.now().astimezone()
    day = checked.date().isoformat()
    for result in results or []:
        if result.get("status") != "price_verified" or result.get("price") is None:
            continue
        store = str(result.get("store") or "")
        if not store:
            continue
        entries = PRICE_OBSERVATIONS.setdefault(key, {}).setdefault(store, [])
        observation = {
            "date": day,
            "checked_at": checked.isoformat(timespec="seconds"),
            "price": result["price"],
            "url": result.get("url", ""),
            "product_title": result.get("product_title", "")
        }
        if entries and entries[-1].get("date") == day:
            entries[-1] = observation
        else:
            entries.append(observation)
        if len(entries) > 180:
            del entries[:-180]
    if len(PRICE_OBSERVATIONS) > 500:
        oldest_key = next(iter(PRICE_OBSERVATIONS))
        if oldest_key != key:
            PRICE_OBSERVATIONS.pop(oldest_key, None)


def fetch_live_prices(name):
    # Fashion gets retailer-specific listing discovery, never electronics scrapers.
    if extract_category(name) == "clothing":
        key = "fashion:" + _normalize_product_text(name)
        cached = LIVE_CACHE.get(key)
        if cached:
            cache_ttl = 300 if any(x.get("live") and x.get("price") is not None for x in cached["results"]) else 30
            if time.time() - cached["ts"] < cache_ttl:
                return cached["results"]
        results = []
        stores = ["Myntra", "AJIO", "H&M", "Zara", "Levi's", "Amazon", "Flipkart"]
        def search_fashion_store(store):
            if store in STORE_DOMAINS:
                found = _discover_fashion_listing(store, name)
                if found:
                    return _store_result(
                        store, name, found["url"],
                        price=found.get("price"), live=found.get("price") is not None,
                        match_type="exact", confidence=found.get("confidence", 0.0),
                        product_title=found.get("title", ""),
                        image_url=found.get("image_url", ""),
                        brand=found.get("brand", ""),
                        sizes=found.get("sizes", [])
                    )
            return _store_result(store, name, direct_url(store, name),
                                 match_type="search", confidence=0.0)
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=7) as ex:
                futures = [ex.submit(search_fashion_store, store) for store in stores]
                for future in concurrent.futures.as_completed(futures, timeout=35):
                    try:
                        result = future.result()
                        if result: results.append(result)
                    except Exception as exc:
                        print("FASHION STORE TASK ERROR:", str(exc)[:160])
        except concurrent.futures.TimeoutError:
            print("FASHION PRICE LOOKUP: retailer batch exceeded 35 seconds")
        except Exception as exc:
            print("FASHION PRICE LOOKUP ERROR:", str(exc)[:160])
        order = {store: i for i, store in enumerate(stores)}
        results.sort(key=lambda x: order.get(x["store"], 99))
        record_price_observations(name, results)
        if any(x.get("status") == "price_verified" for x in results):
            save_store()
        LIVE_CACHE[key] = {"ts": time.time(), "results": results}
        return results

    key = (
        _normalize_product_text(name)
        or "unknown"
    )

    now = time.time()

    # 5-minute cache
    c = LIVE_CACHE.get(key)

    if c:
        cache_ttl = 300 if any(x.get("live") and x.get("price") is not None for x in c["results"]) else 30
        if now - c["ts"] < cache_ttl:
            return c["results"]

    results = []

    try:

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=len(STORE_LIST)
        ) as ex:

            futs = [
                ex.submit(
                    _live_store,
                    store,
                    name
                )
                for store in STORE_LIST
            ]

            for f in concurrent.futures.as_completed(
                futs,
                timeout=35
            ):

                try:

                    result = f.result()

                    if result:
                        results.append(result)

                except Exception as exc:
                    print("STORE PRICE TASK ERROR:", str(exc)[:160])

    except concurrent.futures.TimeoutError:
        print("STORE PRICE LOOKUP: retailer batch exceeded 35 seconds")
    except Exception as exc:
        print("STORE PRICE LOOKUP ERROR:", str(exc)[:160])

    # Preserve the original retailer order
    order = {
        store: i
        for i, store in enumerate(STORE_LIST)
    }

    results.sort(
        key=lambda x:
        order.get(x["store"], 99)
    )

    record_price_observations(name, results)
    if any(x.get("status") == "price_verified" for x in results):
        save_store()
    LIVE_CACHE[key] = {
        "ts": now,
        "results": results
    }

    return results
# ------------------------------ AI CORE ------------------------------
SYSTEM_PROMPT = """You are ShopZen AI, a capable general-purpose AI assistant with specialized shopping intelligence. Be warm, clear and useful. For general questions, answer directly; for shopping requests, use the product and evidence rules below. Talk like a helpful friend, 1-2 light emojis, concise summaries.
Respond with ONLY valid JSON. No markdown. No ```json.
ABSOLUTE RULES:
- NEVER repeat your previous answer.
- If the user switches category, treat as brand-new query.
- Return only products that belong to the requested category. For phones, recommend phones only — never cases, covers, chargers, cables, screen protectors or other accessories.
- For fashion, preserve the requested garment exactly (cargo pants means cargo pants, not shirts, jackets or accessories).
- The brand field must be the actual manufacturer/label of that exact product. It must also appear in the product name; otherwise set brand to an empty string. Never attach H&M, Zara, Levi's or another brand just because it is popular.
- Do not invent retailer availability, product URLs or prices.
- Return up to 4 relevant products; never add unrelated products just to reach four.
- Respect user preferences STRICTLY.
- Never guess or invent a current price. Set price to null unless a reliable current retailer price is available.
- Never invent ratings, review counts, retailer availability, or product specifications. Set rating to null when no verified rating source is available.
- Product summaries, specifications, pros and cons are AI-generated guidance; tell users to confirm critical specifications on the manufacturer or retailer page.
- Never fabricate customer reviews or a fake-review percentage. If no source reviews are supplied, say that review evidence is unavailable.
INTENTS:
1) "chat": {"intent":"chat","summary":"friendly answer"}
2) "clarify": {"intent":"clarify","summary":"friendly question line","questions":[{"q":"...","options":["..."]}]}
3) "search": {"intent":"search","summary":"2-sentence friendly highlight","products":[{"name":"real Indian model","brand":"b","price":null,"rating":null,"specs":{},"pros":["p1","p2"],"cons":["c1"],"ai_reason":"why it fits THIS user"}]}
4) "decide": {"intent":"decide","summary":"verdict","winner":{...same as product...},"runner_up":""}
5) "timing": {"intent":"timing","summary":"explain that verified price history is unavailable","timing":{"product":"m","verdict":"NOT ENOUGH VERIFIED DATA","reason":"why"}}
6) "compare": {"intent":"compare","summary":"s","products":["A","B"],"comparison":[{"feature":"Price","values":["100","200"]}]}
7) "review": {"intent":"review","summary":"review evidence unavailable until a retailer review source is connected","trust_score":null,"fake_pct":null,"reviews":[]}
8) "negotiate": {"intent":"negotiate","summary":"s","original_price":5000,"final_price":4500,"script":["AI: Hi","Seller: Yes"]}
"""

CATEGORY_DICT = {
    "laptop": ["laptop", "notebook", "macbook"], "phone": ["phone", "mobile", "smartphone", "iphone", "samsung"],
    "shoes": ["shoe", "shoes", "sneaker", "trainers", "footwear"], "earbuds": ["earbud", "earbuds", "tws", "buds", "airpods"],
    "headphones": ["headphone", "headset"], "watch": ["watch", "smartwatch"], "tablet": ["tablet", "ipad"],
    "tv": ["tv", "television"], "camera": ["camera", "dslr"],
    "clothing": ["cargo", "cargo pants", "cargo trousers", "trousers", "pants", "jeans", "shirt", "shirts", "tshirt", "t-shirt", "dress", "hoodie", "jacket", "kurta", "shorts"],
}
USE_WORDS = ["gaming","coding","college","office","running","gym","fitness","travel","study","daily","music","camera","editing"]
PRICE_BOUNDS = {
    "laptop": (25000, 120000), "phone": (6000, 80000), "shoes": (900, 12000),
    "earbuds": (800, 12000), "headphones": (1200, 20000), "watch": (1200, 25000),
    "tablet": (9000, 60000), "tv": (10000, 80000), "camera": (15000, 90000), "clothing": (500, 15000)
}
def clamp_price(cat, price):
    mn, mx = PRICE_BOUNDS.get(cat, (500, 500000))
    return int(max(mn, min(price, mx)))

BRAND_OPTIONS = {
    "phone": ["Redmi", "Samsung", "Realme", "OnePlus", "Vivo"],
    "laptop": ["HP", "Dell", "Lenovo", "Asus", "Acer", "Apple"],
    "earbuds": ["boAt", "Noise", "JBL", "Sony", "OnePlus"],
    "headphones": ["JBL", "Sony", "boAt", "Sennheiser"],
    "shoes": ["Nike", "Adidas", "Puma", "Campus"],
    "watch": ["Noise", "Fire-Boltt", "boAt", "Titan"],
    "tablet": ["Samsung", "Apple", "Lenovo"], "tv": ["Samsung", "LG", "Xiaomi", "Sony"],
    "camera": ["Canon", "Nikon", "Sony"],
    "clothing": ["H&M", "Zara", "Levi's", "Myntra", "Roadster", "Snitch", "Bewakoof", "Puma", "Adidas", "Nike"],
}

def clarify_questions(cat, query=""):
    query = (query or "").lower()
    qs = []
    if not extract_budget(query):
        qs.append({"key":"budget","q":"What's your budget for this "+cat+"? 💰","options":["Under 5000","Under 20000","Under 60000","Under 100000","No limit"]})
    specific = {
      "phone":[{"key":"priority","q":"What matters most in your phone? 📱","options":["Camera","Battery life","Gaming & performance","Balanced all-rounder"]}],
      "laptop":[{"key":"usage","q":"What will you mainly use the laptop for? 💻","options":["Programming & college","Gaming","Editing & creative work","Office & everyday use"]},{"key":"priority","q":"Which laptop feature matters most?","options":["Performance","Battery life","Lightweight & portable","Display quality"]}],
      "shoes":[{"key":"purpose","q":"What will you use these shoes for? 👟","options":["Daily casual wear","Running","Gym & training","Sports"]},{"key":"size","q":"What shoe size do you wear?","options":["UK 6","UK 7","UK 8","UK 9","UK 10","UK 11"]}],
      "earbuds":[{"key":"priority","q":"What's most important in earbuds? 🎧","options":["Sound & bass","Noise cancellation","Clear calling","Battery life"]}],
      "headphones":[{"key":"purpose","q":"Where will you use your headphones most?","options":["Music & entertainment","Online classes & calls","Gaming","Travel"]},{"key":"priority","q":"Which feature do you prefer?","options":["Noise cancellation","Strong bass","Comfort for long use","Low latency"]}],
      "watch":[{"key":"purpose","q":"What do you need the smartwatch for? ⌚","options":["Fitness & health tracking","Notifications & calls","Style & daily use","Sports"]},{"key":"compatibility","q":"Which phone do you use?","options":["Android","iPhone","No preference"]}],
      "tablet":[{"key":"purpose","q":"What will you mainly use the tablet for?","options":["Study & notes","Reading & browsing","Drawing & design","Gaming & entertainment"]}],
      "tv":[{"key":"size","q":"What TV size are you looking for? 📺","options":["32–43 inch","50–55 inch","65 inch or larger","No preference"]},{"key":"priority","q":"What's your main TV use?","options":["Movies & OTT","Gaming","Sports","Everyday viewing"]}],
      "camera":[{"key":"purpose","q":"What do you want to shoot most? 📷","options":["Travel & portraits","YouTube & vlogging","Professional photography","Wildlife & action"]}],
      "clothing":[{"key":"fit","q":"What fit do you prefer?","options":["Relaxed / baggy","Regular fit","Slim fit","Oversized"]},{"key":"style","q":"What style are you looking for?","options":["Utility / streetwear","Casual everyday","Smart casual","Minimal"]}]
    }
    category_qs = specific.get(cat, [])
    qs.extend(category_qs)
    if not category_qs and cat in BRAND_OPTIONS:
        qs.append({"key":"brand","q":"Any preferred "+cat+" brand? ✨","options":BRAND_OPTIONS.get(cat,[])+["Any brand"]})
    qs = qs[:2]
    for q in qs:
        q["options"] = q["options"] + ["⏭️ Skip, show now"]
    return qs

def is_broad_product_request(message, cat):
    text=(message or "").lower().strip()
    if not cat:return False
    if re.search(r"\b[a-z]+[- ]?\d{1,4}[a-z0-9-]*\b",text):return False
    if any(x in text for x in ["compare","review","vs ","versus","price of"]):return False
    return any(x in text for x in ["want","need","looking for","suggest","recommend","best","buy","show me","find me"]) or len(text.split())<=3

FRIENDLY_NEXT = {"budget": "Perfect! 💸", "brand": "Great taste! ✨", "color": "Love that! 🎨", "who": "Got it! 🙂"}

def store_price_comparison(name, base=None):
    # Never fabricate retailer-specific prices.
    return []

def to_num(v, default=0):
    try:
        if v is None: return default
        s = str(v).replace(",", "").replace("₹", "").lower().replace("rs", "").strip()
        m = re.search(r"-?\d+(\.\d+)?", s)
        return float(m.group(0)) if m else default
    except Exception:
        return default

def extract_category(text):
    text = _normalize_product_text(text)
    tokens = set(text.split())
    # Match whole words so "headphones" is not mistaken for "phone".
    for cat, words in CATEGORY_DICT.items():
        if any(_normalize_product_text(w) in tokens for w in words):
            return cat
    return None

def extract_budget(text):
    text = text.lower()
    for pattern in [r"(?:under|below|budget|around)\s*(?:₹|rs\.?|inr)?\s*([0-9,]{3,})", r"(?:₹|rs\.?|inr)\s*([0-9,]{3,})"]:
        m = re.search(pattern, text)
        if m: return int(m.group(1).replace(",", ""))
    return None

def is_fragment(msg):
    m = msg.lower().strip()
    if extract_category(m): return False
    return len(m) <= 40

def get_image_url(prompt, name):
    # AI-generated illustrations must not be presented as product photos.
    return ""

def condense(data):
    intent = data.get("intent"); summ = str(data.get("summary") or "")[:140]
    if intent == "search" and data.get("products"):
        names = [str(p.get("name") or "") for p in data["products"][:4] if isinstance(p, dict)]
        return "Previous product suggestions: " + ", ".join(names) + ". " + summ
    if intent == "decide" and data.get("winner"):
        winner = data["winner"] if isinstance(data["winner"], dict) else {}
        return "Previous final pick: " + str(winner.get("name") or "unspecified product") + ". " + summ
    if intent == "timing" and data.get("timing"):
        timing = data["timing"] if isinstance(data["timing"], dict) else {}
        return "Price-history status: " + str(timing.get("verdict") or "unavailable") + " for " + str(timing.get("product") or "this product") + ". " + summ
    return "Previous assistant response: " + summ

def get_stats():
    total = len(FEEDBACK)
    up = sum(1 for item in FEEDBACK if isinstance(item, dict) and item.get("rating") == "up")
    return {"total": total, "up": up, "down": total - up, "score": round(up / total * 100) if total else 0}

def call_llm(messages):
    """Use the provider-neutral engine gateway; preserve the legacy JSON contract."""
    last_error = None
    for attempt in range(3):
        try:
            return complete_json(messages, cloud_client=client, cloud_models=MODELS)
        except Exception as exc:
            last_error = exc
            print(f"AI ENGINE ERROR | Attempt: {attempt + 1} | {str(exc)[:300]}")
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"All AI provider attempts failed: {str(last_error)[:300]}")

def llm_text(prompt):
    try:
        messages = [
            {"role": "system", "content": "You are ShopZen AI, a friendly shopping buddy. Reply in plain text, max 3 sentences, warm tone."},
            {"role": "user", "content": prompt},
        ]
        response, _model = complete_text(messages, cloud_client=client, cloud_models=MODELS)
        return response
    except Exception as exc:
        print("AI TEXT ERROR:", str(exc)[:240])
        return None

def analyse_product_image(image_data, mime_type):
    if not client: raise RuntimeError("Groq API key is not configured.")
    prompt = ("Inspect this shopping photo and identify the main sellable product, not accessories or background objects. "
              "Return ONLY JSON keys: description (one or two factual sentences), category "
              "(phone,laptop,shoes,earbuds,headphones,watch,tablet,tv,camera,other), "
              "search_query (concise phrase for similar products of the same type and visible style), "
              "attributes (array of visible attributes). Never guess an unreadable brand or model.")
    response=client.chat.completions.create(
      model=VISION_MODEL,
      messages=[{"role":"user","content":[{"type":"text","text":prompt},{"type":"image_url","image_url":{"url":image_data}}]}],
      temperature=0.1,max_tokens=500,response_format={"type":"json_object"})
    result=json.loads(response.choices[0].message.content or "{}")
    if result.get("category") not in set(CATEGORY_DICT)|{"other"}:result["category"]="other"
    result["description"]=str(result.get("description") or "A product is visible in your photo.")[:500]
    result["search_query"]=str(result.get("search_query") or "similar product")[:180]
    result["attributes"]=[str(x)[:80] for x in result.get("attributes",[])[:8] if x]
    return result

def rate_limit(key, limit=20, window=60):
    now = time.time()
    # Bound in-memory limiter growth on long-lived public deployments.
    if len(RATE_BUCKETS) > 10000:
        for old_key, timestamps in list(RATE_BUCKETS.items()):
            if not timestamps or now - timestamps[-1] >= 600:
                RATE_BUCKETS.pop(old_key, None)
    bucket = RATE_BUCKETS.setdefault(key, [])
    RATE_BUCKETS[key] = [t for t in bucket if now - t < window]
    if len(RATE_BUCKETS[key]) >= limit:
        raise HTTPException(status_code=429, detail="Too many requests.")
    RATE_BUCKETS[key].append(now)

def hash_pw(pw):
    salt = os.urandom(16); digest = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, 100_000)
    return "pbkdf2$100000$" + salt.hex() + "$" + digest.hex()

def verify_pw(pw, stored):
    if stored.startswith("pbkdf2$"):
        try:
            _, iterations, salt_hex, digest_hex = stored.split("$", 3)
            digest = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations))
            return hmac.compare_digest(digest.hex(), digest_hex), False
        except Exception: return False, False
    return hmac.compare_digest(hashlib.sha256(pw.encode("utf-8")).hexdigest(), stored), True

def current_user(authorization=""):
    if not authorization.startswith("Bearer "): return None
    return verify_token(authorization[7:].strip())

def require_user(authorization, requested_uid=None):
    uid = current_user(authorization)
    if not uid: raise HTTPException(status_code=401, detail="Authentication required")
    if requested_uid and requested_uid != uid: raise HTTPException(status_code=403, detail="Forbidden")
    return uid

ALLOWED_INTENTS = {"chat", "clarify", "explain", "search", "compare", "review", "negotiate", "decide", "timing"}

def is_accessory_name(name, cat=None):
    n = _normalize_product_text(name)
    accessory_terms = {
        "phone": ["case", "cover", "charger", "charging cable", "screen protector", "tempered glass", "power bank", "mobile stand", "phone holder", "back cover", "skin"],
        "laptop": ["laptop bag", "laptop sleeve", "keyboard", "mouse", "laptop stand", "cooling pad", "charger", "adapter"],
        "tablet": ["case", "cover", "stylus", "screen protector", "tempered glass", "keyboard", "tablet stand"],
        "tv": ["tv stand", "wall mount", "remote", "screen guard"],
        "camera": ["camera bag", "camera strap", "tripod", "lens filter", "battery", "charger"]
    }
    return any(term in n for term in accessory_terms.get(cat, []))

def extract_garment_type(text):
    """Return an explicit garment family from a query or product title."""
    n = " " + _normalize_product_text(text) + " "
    garment_terms = [
        ("cargo", ["cargo", "cargo pant", "cargo pants", "cargo trouser", "cargo trousers"]),
        ("jeans", ["jean", "jeans", "denim pant", "denim jeans"]),
        ("trousers", ["trouser", "trousers", "formal pant", "formal pants", "chino", "chinos"]),
        # Check compound T-shirt names before the broader "shirt" term.
        ("tshirt", ["tshirt", "t shirt", "tee", "tees"]),
        ("shirt", ["shirt", "shirts", "formal shirt", "casual shirt"]),
        ("hoodie", ["hoodie", "hoodies", "sweatshirt", "sweatshirts"]),
        ("jacket", ["jacket", "jackets", "coat", "coats"]),
        ("dress", ["dress", "dresses", "gown", "gowns"]),
        ("kurta", ["kurta", "kurtas"]),
        ("shorts", ["short", "shorts"])
    ]
    for garment, terms in garment_terms:
        if any(" " + term + " " in n for term in terms):
            return garment
    # Generic pants is intentionally weaker than a specific trouser type.
    if " pants " in n or n.strip() == "pant":
        return "pants"
    return None

def normalize_llm_data(data, cat=None, query=None):
    if not isinstance(data, dict): data = {}
    intent = data.get("intent")
    if intent not in ALLOWED_INTENTS:
        raise ValueError("AI returned an invalid response intent. Expected a valid ShopZen response.")
    data["summary"] = str(data.get("summary") or "")[:800]
    if data.get("intent") == "decide" and isinstance(data.get("winner"), dict):
        data["winner"]["rating"] = None
        data["winner"]["price"] = None
        data["winner"].pop("price_range", None)
        data["winner"]["image_url"] = ""
    if data.get("intent") == "search":
        products = data.get("products") or []
        if not isinstance(products, list): products = []
        clean, seen = [], set()
        for p in products:
            if not isinstance(p, dict): continue
            name = str(p.get("name") or "").strip()[:160]
            if not name or name.lower() in seen or is_accessory_name(name, cat): continue

            # Reject clearly wrong product families (for example, a laptop
            # returned for a phone search). Keep uncertain titles rather than
            # risking false negatives. Clothing is handled separately because
            # its garment type (cargo, shirt, jeans, etc.) needs query context.
            detected_cat = extract_category(name)
            if cat and cat != "clothing" and detected_cat and detected_cat != cat:
                continue

            # For clothing, enforce the garment explicitly requested by the
            # user. Do not guess when either side lacks a clear garment label.
            requested_garment = extract_garment_type(query or "")
            detected_garment = extract_garment_type(name)
            if cat == "clothing" and requested_garment and detected_garment and detected_garment != requested_garment:
                continue

            seen.add(name.lower())
            p["name"] = name
            p["category"] = cat or ""
            proposed_brand = str(p.get("brand") or "").strip()[:80]
            # A brand label is displayed only when it is present in the product title.
            p["brand"] = proposed_brand if proposed_brand and proposed_brand.casefold() in name.casefold() else ""
            p["price"] = None
            p["image_url"] = ""  # Images must come from a retailer product page, not AI output.
            p["store_prices"] = []
            p.pop("price_range", None)
            p["rating"] = None  # No verified retailer-rating source is connected yet.
            p["price_trend"] = "unverified"
            clean.append(p)
            if len(clean) >= 4: break
        data["products"] = clean
        if not clean:
            data["intent"] = "chat"
            data["summary"] = "I couldn't find a reliable product match in that category yet. Try adding a brand or exact model name, and I'll narrow it down."
    if data.get("intent") == "compare":
        if not isinstance(data.get("products"), list): data["products"] = []
        if not isinstance(data.get("comparison"), list): data["comparison"] = []
    if data.get("intent") == "review":
        data["trust_score"] = None
        data["fake_pct"] = None
        data["reviews"] = []
        data["summary"] = "ShopZen does not currently retrieve verified retailer reviews, so I won't invent review quotes or fake-review scores."
    return data

class ChatReq(BaseModel): message: str; user_id: str = "demo"
class ResetReq(BaseModel): user_id: str = "demo"
class FeedbackReq(BaseModel): rating: str; reason: str = ""; summary: str = ""; user_id: str = "demo"
class AuthReq(BaseModel): name: str; password: str = ""
class RoomCreateReq(BaseModel): user: str = "friend"
class RoomJoinReq(BaseModel): code: str; user: str = "friend"
class RoomSendReq(BaseModel): code: str; user: str = "friend"; text: str = ""
class WishAddReq(BaseModel): user_id: str; product: dict
class WishRemoveReq(BaseModel): user_id: str; name: str

HISTORY = {}; LAST_QUERY = {}

@app.post("/register")
def register(req: AuthReq, request: Request):
    rate_limit("reg:" + request.client.host, 8, 600)
    name = (req.name or "").strip(); key = name.lower()
    if not name: return {"ok": False, "error": "Name required"}
    if len(name) > 80: return {"ok": False, "error": "Name must be 80 characters or fewer"}
    if len(req.password) < 8: return {"ok": False, "error": "Password must be at least 8 characters"}
    if len(req.password) > 256: return {"ok": False, "error": "Password is too long"}
    if key in USERS: return {"ok": False, "error": "User exists"}
    USERS[key] = {"name": name, "pass": hash_pw(req.password), "created": datetime.now().isoformat()}
    save_store()
    return {"ok": True, "token": make_token(key), "uid": key, "user": name}

@app.post("/login")
def login(req: AuthReq, request: Request):
    rate_limit("login:" + request.client.host, 10, 300)
    name = (req.name or "").strip()
    if not name or len(name) > 80 or len(req.password) > 256:
        return {"ok": False, "error": "Invalid username or password"}
    key = name.lower(); u = USERS.get(key)
    # Login must never silently register an unknown username. Use Sign Up instead.
    if not u:
        return {"ok": False, "error": "Invalid username or password"}
    valid, legacy = verify_pw(req.password, u.get("pass", ""))
    if not valid: return {"ok": False, "error": "Invalid password"}
    if legacy: u["pass"] = hash_pw(req.password); save_store()
    return {"ok": True, "token": make_token(key), "uid": key, "user": u["name"]}

@app.post("/guest")
def guest(request: Request):
    rate_limit("guest:" + request.client.host, 10, 300)
    gid = "guest_" + uuid.uuid4().hex[:6]
    return {"ok": True, "token": make_token(gid), "uid": gid, "user": "Guest " + gid[-4:].upper()}

@app.post("/reset")
def reset(req: ResetReq, authorization: str = Header(default="")):
    uid = require_user(authorization, req.user_id)
    HISTORY.pop(uid, None); LAST_QUERY.pop(uid, None); CONVERSATIONS.pop(uid, None); ASKED.pop(uid, None); CLARIFY_STATE.pop(uid, None)
    save_store(); return {"ok": True}

@app.get("/history")
def history(user_id: str = "demo", authorization: str = Header(default="")):
    return SEARCH_HISTORY.get(require_user(authorization, user_id), [])

@app.get("/conversation")
def conversation(user_id: str = "demo", authorization: str = Header(default="")):
    return CONVERSATIONS.get(require_user(authorization, user_id), [])

@app.post("/visual-search")
async def visual_search(request: Request, authorization: str = Header(default="")):
    uid=require_user(authorization)
    rate_limit("visual:"+uid,5,300)
    try:
        payload=await request.json()
        image_data=str(payload.get("image_data") or "")
        if not image_data.startswith("data:image/") or ";base64," not in image_data:
            raise HTTPException(status_code=400,detail="Please upload a JPG, PNG or WebP image.")
        header,encoded=image_data.split(",",1)
        mime_type=header[5:].split(";",1)[0].lower()
        if mime_type not in {"image/jpeg","image/png","image/webp"}:
            raise HTTPException(status_code=400,detail="Supported formats: JPG, PNG and WebP.")
        if len(encoded)>7_000_000:raise HTTPException(status_code=413,detail="Image is too large. Please choose a smaller photo.")
        import base64
        try:decoded=base64.b64decode(encoded,validate=True)
        except Exception:raise HTTPException(status_code=400,detail="The uploaded image could not be read.")
        if len(decoded)>5*1024*1024:raise HTTPException(status_code=413,detail="Please use an image smaller than 5 MB.")
        analysis=analyse_product_image("data:"+mime_type+";base64,"+encoded,mime_type)
        query=analysis["search_query"]
        if analysis["category"]!="other":query=analysis["category"]+" "+query
        result=await chat(ChatReq(message="Find similar products to this photo: "+query,user_id=uid),request,authorization)
        result["visual_analysis"]=analysis
        result["summary"]="From your photo: "+analysis["description"]+" "+str(result.get("summary") or "")
        return result
    except HTTPException:raise
    except Exception as e:
        print("VISUAL SEARCH ERROR:",str(e)[:250])
        raise HTTPException(status_code=502,detail="I couldn't analyse this image right now. Check the vision model/API key and try again.")

@app.get("/liveprices")
def liveprices(name: str = "", authorization: str = Header(default="")):
    uid = require_user(authorization)
    rate_limit("prices:" + uid, 12, 60)
    name = (name or "").strip()[:180]
    if not name:
        raise HTTPException(status_code=400, detail="A product name is required.")
    return {"results": fetch_live_prices(name)}

@app.get("/pricehistory")
def pricehistory(name: str = "", authorization: str = Header(default="")):
    uid = require_user(authorization)
    rate_limit("history:" + uid, 30, 60)
    name = (name or "").strip()[:180]
    key = _normalize_product_text(name)
    by_store = PRICE_OBSERVATIONS.get(key, {})
    by_day = {}
    for store, observations in by_store.items():
        for item in observations:
            day, price = item.get("date"), item.get("price")
            if not day or price is None:
                continue
            current = by_day.get(day)
            if current is None or price < current["price"]:
                by_day[day] = {
                    "date": day, "price": price, "store": store,
                    "checked_at": item.get("checked_at", ""),
                    "url": item.get("url", "")
                }
    points = [by_day[d] for d in sorted(by_day)]
    values = [x["price"] for x in points]
    return {
        "product": name, "observations": points, "history": values,
        "labels": [x["date"] for x in points],
        "lowest": min(values) if values else None,
        "highest": max(values) if values else None,
        "count": len(points), "stores_observed": len(by_store)
    }


@app.get("/analytics")
def analytics():
    now = time.time()
    return {"online": sum(1 for t in LAST_ACTIVE.values() if now - t < 120), "users": len(LAST_ACTIVE), "chats": CHAT_COUNT, "stats": get_stats()}

@app.get("/stats")
def stats(): return get_stats()

@app.post("/feedback")
def feedback(req: FeedbackReq, authorization: str = Header(default="")):
    uid = require_user(authorization, req.user_id)
    rating = req.rating if req.rating in {"up", "down"} else "down"
    FEEDBACK.append({"rating": rating, "reason": req.reason[:120], "summary": req.summary[:200], "user": uid})
    save_store(); return {"ok": True, "stats": get_stats()}

@app.get("/wishlist")
def wishlist(authorization: str = Header(default="")):
    return WISHLISTS.get(require_user(authorization), [])

@app.post("/wishlist/add")
def wish_add(req: WishAddReq, authorization: str = Header(default="")):
    uid = require_user(authorization, req.user_id); wl = WISHLISTS.setdefault(uid, [])
    if not any(w.get("name") == req.product.get("name") for w in wl): wl.append(req.product); save_store()
    return {"ok": True}

@app.post("/wishlist/remove")
def wish_remove(req: WishRemoveReq, authorization: str = Header(default="")):
    uid = require_user(authorization, req.user_id)
    WISHLISTS[uid] = [w for w in WISHLISTS.get(uid, []) if w.get("name") != req.name]
    save_store(); return {"ok": True}

@app.post("/room/create")
def room_create(req: RoomCreateReq, authorization: str = Header(default="")):
    uid = require_user(authorization)
    code = "".join(random.choices("ABCDEFGHJKMNPQRSTUVWXYZ23456789", k=5))
    ROOMS[code] = {"members": [uid], "messages": [{"user": "ShopZen", "text": "Room " + code + " created! Tip: type @zen to ask AI.", "ts": time.time()}]}
    save_store(); return {"ok": True, "code": code}

@app.post("/room/join")
def room_join(req: RoomJoinReq, authorization: str = Header(default="")):
    uid = require_user(authorization); code = req.code.strip().upper(); r = ROOMS.get(code)
    if not r: return {"ok": False, "error": "Not found"}
    if uid not in r["members"]:
        r["members"].append(uid); r["messages"].append({"user": "ShopZen", "text": uid + " joined", "ts": time.time()}); save_store()
    return {"ok": True, "code": code}

@app.post("/room/send")
def room_send(req: RoomSendReq, authorization: str = Header(default="")):
    uid = require_user(authorization); rate_limit("room:" + uid, 30, 60)
    code = req.code.strip().upper(); r = ROOMS.get(code); msg = (req.text or "").strip()[:500]
    if not r or uid not in r["members"] or not msg: return {"ok": False, "error": "Invalid"}
    r["messages"].append({"user": uid, "text": msg, "ts": time.time()})
    if len(r["messages"]) > 200: del r["messages"][0:-200]
    if msg.lower().startswith("@zen"):
        ans = llm_text("Group asks: " + msg[4:].strip())
        if ans:
            r["messages"].append({"user": "ShopZen AI", "text": ans, "ts": time.time()})
            if len(r["messages"]) > 200: del r["messages"][0:-200]
    save_store(); return {"ok": True}

@app.get("/room/messages")
def room_messages(code: str = "", since: float = 0, authorization: str = Header(default="")):
    uid = require_user(authorization); r = ROOMS.get(code.strip().upper())
    if not r or uid not in r["members"]: return {"messages": [], "now": time.time()}
    return {"messages": [m for m in r["messages"] if m["ts"] > since], "now": time.time()}

@app.post("/chat")
async def chat(req: ChatReq, request: Request, authorization: str = Header(default="")):
    global CHAT_COUNT
    uid = require_user(authorization, req.user_id); rate_limit("chat:" + uid); LAST_ACTIVE[uid] = time.time()
    msg_text = (req.message or "").strip()[:1200]
    if not msg_text: return {"intent": "chat", "summary": "Tell me what you'd like to shop for! 😊"}
    CHAT_COUNT += 1

    # Greetings and simple social messages should never depend on a retailer
    # search or an LLM round-trip. This also keeps the chat welcoming when
    # the optional Groq integration is temporarily unavailable.
    normalized_message = re.sub(r"[^a-z0-9 ]+", "", msg_text.lower()).strip()
    greeting_replies = {
        "hi": "Hey! 👋 I'm ShopZen AI. I can help you find products, compare options, check retailer prices, or just answer shopping questions. What are you looking for today?",
        "hello": "Hello! 😊 Welcome to ShopZen. Tell me what you're shopping for, or ask me anything about choosing a product.",
        "hey": "Hey there! 👋 What can I help you with today?",
        "hii": "Hii! 😊 I'm here to help. Want to explore products, compare choices, or just chat?",
        "hiii": "Hiii! 😊 What are we looking for today?",
        "good morning": "Good morning! ☀️ Ready when you are. What can I help you with?",
        "good afternoon": "Good afternoon! 😊 What can I help you with today?",
        "good evening": "Good evening! 🌙 What are you shopping for today?",
        "thanks": "You're welcome! 😊 Anything else I can help you with?",
        "thank you": "You're very welcome! 💜 Let me know whenever you need a hand.",
        "how are you": "I'm doing great and ready to help! 😊 How can I make your shopping easier today?",
        "who are you": "I'm ShopZen AI, your shopping assistant. I help discover products, compare options, and check prices from supported retailers."
    }
    if normalized_message in greeting_replies:
        reply = {"intent": "chat", "summary": greeting_replies[normalized_message]}
        history = HISTORY.setdefault(uid, [])
        history.append({"role": "user", "content": msg_text})
        history.append({"role": "assistant", "content": reply["summary"]})
        if len(history) > 24: del history[:-24]
        conv = CONVERSATIONS.setdefault(uid, [])
        conv.extend([{"role": "user", "text": msg_text}, {"role": "agent", "data": reply}])
        if len(conv) > 40: del conv[:-40]
        save_store()
        return reply

    if not client and not os.getenv("SHOPZEN_LOCAL_BASE_URL", "").strip():
        return {"intent": "chat", "summary": "I am here! 😊 My AI conversation service is not connected right now. Please configure GROQ_API_KEY or an OpenAI-compatible SHOPZEN_LOCAL_BASE_URL. Basic greetings remain available."}

    current_cat = extract_category(msg_text)
    personalized = False; prefs = {}
    effective = None

    st = CLARIFY_STATE.get(uid)
    # A new product category must cancel an unfinished clarification flow.
    if st and current_cat and current_cat != st.get("cat") and not is_fragment(msg_text):
        CLARIFY_STATE.pop(uid, None)
        HISTORY[uid] = []
        ASKED[uid] = False
        st = None
    if st:
        cur = st["qs"][st["step"]]
        ans = msg_text
        skipped = "Skip" in ans
        if not skipped: st["answers"][cur["key"]] = ans
        st["step"] += 1
        if not skipped and st["step"] < len(st["qs"]):
            return {"intent": "clarify", "summary": FRIENDLY_NEXT.get(cur["key"], "Perfect! 😊") + " Now tell me:", "questions": [st["qs"][st["step"]]]}
        a=st["answers"];cat=st["cat"];parts=[st.get("original_query",""),"best",cat]
        for key,value in a.items():
            if value and "Any " not in value and "No preference" not in value:parts.append(str(value))
        effective=" ".join(parts)+" suitable models"
        prefs = a; CLARIFY_STATE.pop(uid, None); ASKED[uid] = True; personalized = True
        history = HISTORY.setdefault(uid, [])
    else:
        history = HISTORY.setdefault(uid, [])
        last_query = LAST_QUERY.get(uid, ""); last_cat = extract_category(last_query)
        if current_cat and not is_fragment(msg_text):
            # Every complete new product query starts with clean context.
            history = HISTORY[uid] = []
            ASKED[uid] = False
            CLARIFY_STATE.pop(uid, None)
        elif current_cat and last_cat and current_cat != last_cat:
            history = HISTORY[uid] = []; ASKED[uid] = False
        if current_cat and not ASKED.get(uid) and is_broad_product_request(msg_text,current_cat):
            qs=clarify_questions(current_cat,msg_text)
            if qs:
                CLARIFY_STATE[uid]={"cat":current_cat,"qs":qs,"step":0,"answers":{},"original_query":msg_text}
                return {"intent":"clarify","summary":"Let's narrow down the right "+current_cat+" for you. I'll only ask what's useful for this product 😊","questions":[qs[0]]}
            ASKED[uid]=True
        effective = last_query + ", " + msg_text if (last_query and is_fragment(msg_text)) else msg_text

    LAST_QUERY[uid] = effective
    ck = (uid, effective)
    if ck in CACHE: return CACHE[ck]

    user_content = effective
    if personalized:
        user_content += "\n(User answered in chat: " + json.dumps(prefs) + "). Respect brand/colour/who/budget STRICTLY. First product MUST be the single best exact match for THIS user."
    route = classify_request(effective)
    routing_hint = f"\nREQUEST ROUTING HINT: {route.intent} (confidence {route.confidence:.2f}). Treat this as an advisory routing signal; answer the actual user request."
    messages = [{"role": "system", "content": SYSTEM_PROMPT + routing_hint}]; messages.extend(history[-10:]); messages.append({"role": "user", "content": user_content})
    try:
        raw, model = call_llm(messages)
        data = normalize_llm_data(json.loads(raw), current_cat or extract_category(effective), query=effective)
        if personalized: data["personalized"] = True
        if data.get("intent") == "search" and data.get("products"):
            for p in data["products"]:
                p["image_url"] = ""
                p.pop("image_prompt", None)
                p.pop("price_data", None)
                p.pop("price_range", None)
                p["store_prices"] = []
            hlist = SEARCH_HISTORY.setdefault(uid, [])
            if effective not in hlist: hlist.insert(0, effective)
            if len(hlist) > 8: del hlist[8:]
        if data.get("intent") == "decide" and data.get("winner"):
            try:
                w = data["winner"]
                w["price"] = None
                w["image_url"] = ""
                w.pop("image_prompt", None)
                w.pop("price_data", None)
                w.pop("price_range", None)
                w["store_prices"] = []
                data["winner"] = w
            except Exception: pass
        if data.get("intent") == "timing" and data.get("timing"):
            t = data["timing"]
            t["price_now"] = None
            t["predicted_price"] = None
            t["expected_drop_pct"] = None
            t["price_data"] = None
            t["verdict"] = "NOT ENOUGH VERIFIED DATA"
            t["best_window"] = ""
            t["reason"] = "ShopZen does not yet have enough timestamped retailer price observations for this product. I won't invent a current price or prediction."
            data["timing"] = t
        history.append({"role": "user", "content": effective}); history.append({"role": "assistant", "content": condense(data)})
        if len(history) > 24: del history[:-24]
        conv = CONVERSATIONS.setdefault(uid, [])
        conv.append({"role": "user", "text": req.message}); conv.append({"role": "agent", "data": data})
        if len(conv) > 40: del conv[:-40]
        CACHE[ck] = data; CACHE.move_to_end(ck)
        while len(CACHE) > CACHE_MAX: CACHE.popitem(last=False)
        save_store(); return data
    except Exception as e:
        import traceback
        print("AI REQUEST FAILED:", str(e)[:200])
        traceback.print_exc()
        return {
            "intent": "chat",
            "summary": "⚠️ I couldn't complete that request right now. Please try again in a moment."
        }

HTML_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ShopZen AI — Your Intent. Our Intelligence.</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800;900&display=swap" rel="stylesheet">
<style>
:root{--bg:#f8f8fc;--glass:rgba(255,255,255,.85);--card:#fff;--card-2:#f1f1f8;--border:rgba(23,23,43,.08);--border-2:rgba(23,23,43,.16);--text:#17172b;--dim:#67677d;--a1:#6d5cf5;--a2:#9b4df7;--a3:#ec4899;--green:#059669;--red:#dc2626;--amber:#d97706;--grad:linear-gradient(135deg,var(--a1),var(--a2) 55%,var(--a3));--accent-soft:#5b4bd6;--skel1:#ececf4;--skel2:#f8f8fd;--modal-bg:#fff;--shadow:0 10px 30px rgba(23,23,43,.08);--shadow-lg:0 24px 70px rgba(23,23,43,.14)}
:root[data-theme=dark]{--bg:#08080a;--glass:rgba(16,16,20,.72);--card:#14141a;--card-2:#1a1a22;--border:rgba(255,255,255,.08);--border-2:rgba(255,255,255,.14);--text:#f5f5f7;--dim:#8f8f9a;--accent-soft:#c7c3ff;--green:#34d399;--red:#f87171;--amber:#fbbf24;--skel1:#15151b;--skel2:#1e1e26;--modal-bg:#121218;--shadow:0 12px 34px rgba(0,0,0,.45);--shadow-lg:0 30px 90px rgba(0,0,0,.6)}
:root[data-theme=lavender]{--bg:#f4f1fc;--glass:rgba(255,255,255,.88);--card:#fff;--card-2:#efeafb;--border:rgba(88,64,180,.1);--border-2:rgba(88,64,180,.2);--text:#2b2150;--dim:#6f6699;--a1:#8b5cf6;--a2:#a78bfa;--a3:#f472b6;--accent-soft:#7c3aed;--green:#059669;--red:#dc2626;--amber:#d97706;--skel1:#ece6fa;--skel2:#f8f5ff;--modal-bg:#fff;--shadow:0 10px 30px rgba(124,58,237,.1);--shadow-lg:0 24px 70px rgba(124,58,237,.16)}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:Inter,system-ui,sans-serif;height:100vh;overflow:hidden}
.hidden{display:none!important}
.shell{display:flex;height:100vh}
.sidebar{width:270px;background:var(--glass);backdrop-filter:blur(20px);border-right:1px solid var(--border);display:flex;flex-direction:column;padding:18px 14px;gap:12px}
.logo{font-weight:800;font-size:16px;background:var(--grad);-webkit-background-clip:text;-webkit-text-fill-color:transparent}
.new-chat-btn{width:100%;background:var(--grad);color:#fff;border:none;border-radius:14px;padding:12px;font-weight:700;cursor:pointer}
.side-item{background:transparent;border:none;color:var(--dim);text-align:left;border-radius:10px;padding:9px 10px;font-size:12px;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;width:100%}
.side-item:hover{background:var(--border);color:var(--text)}
.side-empty{font-size:11px;color:var(--dim);padding:6px;opacity:.7}
.side-bottom{border-top:1px solid var(--border);padding-top:12px;display:flex;flex-direction:column;gap:8px}
.about-btn{width:100%;background:rgba(124,108,246,.05);border:1px solid var(--border);color:var(--text);border-radius:12px;padding:10px;font-size:12px;font-weight:600;cursor:pointer}
.about-btn:hover{border-color:var(--a1)}
.user-row{display:flex;align-items:center;gap:10px;padding:4px 6px}
.user-avatar{width:36px;height:36px;border-radius:12px;background:var(--grad);display:flex;align-items:center;justify-content:center;font-weight:800;color:#fff;font-size:14px}
.user-meta{flex:1;min-width:0}
.user-name{font-size:13px;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.user-plan{font-size:10px;color:var(--dim)}
.main{flex:1;display:flex;flex-direction:column;min-width:0}
.topbar{height:58px;padding:0 20px;border-bottom:1px solid var(--border);display:flex;align-items:center;gap:10px;background:var(--glass);backdrop-filter:blur(20px)}
.top-title{font-weight:800;font-size:15px;flex:1}
.head-right{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.badge{font-size:11px;padding:6px 12px;border-radius:99px;background:rgba(124,108,246,.1);color:var(--accent-soft);font-weight:600;border:1px solid var(--border-2)}
.badge.live{background:rgba(52,211,153,.08);color:var(--green);border-color:rgba(52,211,153,.22)}
.icon-btn{background:rgba(255,255,255,.04);border:1px solid var(--border);color:var(--text);border-radius:11px;padding:7px 11px;font-size:12px;font-weight:600;cursor:pointer}
.icon-btn:hover{border-color:var(--a1)}
.theme-switch{display:flex;background:var(--glass);border:1px solid var(--border);border-radius:99px;padding:3px;gap:2px}
.theme-switch button{border:none;background:transparent;color:var(--dim);border-radius:99px;padding:4px 10px;font-size:12px;cursor:pointer}
.theme-switch button.active{background:var(--card);color:var(--text);box-shadow:var(--shadow)}
#hero{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:16px;padding:28px;overflow-y:auto}
.hero-title{font-size:clamp(26px,4vw,40px);font-weight:900;text-align:center;line-height:1.15}
.grad{background:var(--grad);-webkit-background-clip:text;-webkit-text-fill-color:transparent}
.hero-cap{letter-spacing:4px;font-size:10px;text-transform:uppercase;font-weight:700}
.hero-sub{color:var(--dim);font-size:14px;text-align:center;max-width:540px;line-height:1.6}
.sugg-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px;max-width:860px;width:100%;margin-top:18px}
.sugg{background:var(--card);border:1px solid var(--border);border-radius:18px;padding:14px;text-align:left;cursor:pointer;display:flex;gap:12px;align-items:flex-start;transition:all .2s;box-shadow:var(--shadow)}
.sugg:hover{border-color:var(--a1);transform:translateY(-3px)}
.sugg-ic{width:40px;height:40px;border-radius:13px;background:linear-gradient(135deg,rgba(124,108,246,.22),rgba(236,72,153,.14));border:1px solid rgba(124,108,246,.3);display:flex;align-items:center;justify-content:center;font-size:18px;flex-shrink:0}
.sugg-tx b{font-size:13.5px;display:block}
.sugg-tx small{color:var(--dim);font-size:11px}
#chat-area{flex:1;overflow-y:auto;padding:24px;display:flex;flex-direction:column;gap:20px}
.msg{display:flex;gap:12px;max-width:85%;animation:fadeIn .3s}
.msg.user{align-self:flex-end;flex-direction:row-reverse}
.avatar{width:34px;height:34px;border-radius:11px;display:flex;align-items:center;justify-content:center;font-weight:700;font-size:13px;flex-shrink:0}
.avatar.user{background:var(--grad);color:#fff}
.avatar.ai{background:var(--card);border:1px solid var(--border)}
.bubble{padding:14px 18px;border-radius:18px;font-size:14px;line-height:1.65}
.msg.user .bubble{background:var(--grad);color:#fff;border-bottom-right-radius:6px}
.msg.agent .bubble{background:var(--glass);backdrop-filter:blur(14px);border:1px solid var(--border);border-bottom-left-radius:6px;width:100%}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
.chip{background:var(--card);border:1px solid var(--border);color:var(--text);border-radius:99px;padding:6px 13px;font-size:11px;font-weight:600;cursor:pointer}
.chip:hover{border-color:var(--a1)}
.cq{font-size:12px;font-weight:700;margin:12px 0 4px;color:var(--accent-soft)}
.disclaimer{font-size:10.5px;color:var(--dim);margin-top:10px}
.products-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:12px;margin-top:14px}
.product-card{background:var(--card);border:1px solid var(--border);border-radius:16px;overflow:hidden;transition:all .2s;box-shadow:var(--shadow)}
.product-card:hover{transform:translateY(-3px);border-color:var(--a1)}
.img-wrap{width:100%;height:140px;background:var(--skel1);overflow:hidden;cursor:pointer}
.img-wrap img{width:100%;height:100%;object-fit:cover}
.product-info{padding:12px;display:flex;flex-direction:column;gap:4px}
.brand{font-size:10px;color:var(--dim);text-transform:uppercase;letter-spacing:1px;font-weight:700}
.name{font-weight:700;font-size:14px;line-height:1.35;cursor:pointer}
.name:hover{color:var(--accent-soft)}
.price{font-size:16px;font-weight:800;color:var(--a1)}
.bestline{font-size:10px;color:var(--green);font-weight:800}
.reason{font-size:11px;color:var(--dim);font-style:italic;margin-top:4px;line-height:1.4}
.winner-card{margin-top:14px;border:1px solid var(--amber);background:linear-gradient(135deg,rgba(251,191,36,.1),rgba(52,211,153,.05));border-radius:18px;padding:14px}
.winner-title{font-size:12px;font-weight:800;color:var(--amber);letter-spacing:1.5px;margin-bottom:10px}
.timing-card{margin-top:14px;border:1px solid var(--a1);background:linear-gradient(135deg,rgba(124,108,246,.08),rgba(236,72,153,.05));border-radius:18px;padding:14px}
.timing-title{font-size:12px;font-weight:800;color:var(--accent-soft);letter-spacing:1.5px;margin-bottom:8px}
table{width:100%;border-collapse:collapse;margin-top:14px;font-size:13px;background:var(--card);border-radius:12px;overflow:hidden;border:1px solid var(--border)}
th,td{padding:10px 14px;text-align:left;border-bottom:1px solid var(--border)}
th{background:var(--card-2);font-weight:700;color:var(--dim)}
.panel{margin-top:14px;padding:14px;background:rgba(124,108,246,.05);border:1px solid rgba(124,108,246,.2);border-radius:14px}
.panel h4{font-size:12px;color:var(--accent-soft);margin-bottom:8px;text-transform:uppercase;letter-spacing:1px}
.input-area{padding:16px 20px;border-top:1px solid var(--border);background:var(--glass);backdrop-filter:blur(20px);display:flex;gap:10px}
.input-wrap{max-width:860px;margin:0 auto;display:flex;gap:10px;flex:1}
#input{flex:1;background:var(--card);border:1px solid var(--border);border-radius:14px;padding:14px 18px;color:var(--text);font-size:14px;outline:none}
#input:focus{border-color:var(--a1)}
button.send{background:var(--grad);color:#fff;border:none;border-radius:14px;padding:0 24px;font-weight:700;cursor:pointer}
button.send:disabled{opacity:.5;cursor:not-allowed}
.fine{max-width:860px;margin:8px auto 0;text-align:center;font-size:10px;color:var(--dim)}
.typing{display:flex;gap:4px;padding:8px 0}
.typing span{width:6px;height:6px;background:var(--dim);border-radius:50%;animation:bounce 1.4s infinite ease-in-out both}
.typing span:nth-child(1){animation-delay:-.32s}.typing span:nth-child(2){animation-delay:-.16s}
@keyframes bounce{0%,80%,100%{transform:scale(0)}40%{transform:scale(1)}}
@keyframes fadeIn{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:translateY(0)}}
.overlay{position:fixed;inset:0;background:rgba(10,10,20,.5);backdrop-filter:blur(8px);display:flex;align-items:center;justify-content:center;z-index:100;padding:20px}
:root[data-theme=dark] .overlay{background:rgba(4,4,8,.72)}
.modal{background:var(--modal-bg);border:1px solid var(--border-2);border-radius:22px;max-width:760px;width:100%;max-height:88vh;overflow-y:auto;padding:26px;position:relative;box-shadow:var(--shadow-lg)}
.modal.small{max-width:480px}
.modal-close{position:absolute;top:14px;right:14px;background:var(--card-2);border:1px solid var(--border);color:var(--dim);width:32px;height:32px;border-radius:10px;cursor:pointer;font-size:14px}
.modal-head{display:flex;gap:18px;align-items:flex-start}
.modal-img-wrap{width:150px;height:120px;flex:0 0 150px;position:relative;border-radius:14px;overflow:hidden;background:var(--skel1)}
.modal-img{width:150px;height:120px;object-fit:cover;border-radius:14px;background:var(--skel1)}
.modal-img-fallback{display:none;width:100%;height:100%;align-items:center;justify-content:center;text-align:center;padding:12px;box-sizing:border-box;color:var(--dim);font-size:11px}
.modal-price{font-size:24px;font-weight:800;margin:4px 0}
.modal-reason{color:var(--dim);font-size:13px;font-style:italic;margin:12px 0}
.shop-links{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}
.shop-btn{background:var(--card-2);border:1px solid var(--border);color:var(--text);border-radius:11px;padding:10px 16px;font-size:12px;font-weight:700;text-decoration:none;cursor:pointer}
.shop-btn:hover{border-color:var(--green);color:var(--green)}
.buy-btn{background:var(--grad);border:none;color:#fff;border-radius:11px;padding:11px 18px;font-size:12px;font-weight:800;text-decoration:none;cursor:pointer;display:inline-block}
.chart-box{background:var(--card);border:1px solid var(--border);border-radius:16px;padding:16px;margin:14px 0}
.chart-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px}
.chart-head h3{font-size:13px;font-weight:700}
.verdict{font-size:11px;font-weight:800;padding:4px 12px;border-radius:99px}
.verdict-WAIT{background:rgba(251,191,36,.15);color:var(--amber)}
.verdict-BUYNOW{background:rgba(52,211,153,.15);color:var(--green)}
.chart{width:100%;height:auto}
.line-hist{fill:none;stroke:var(--a1);stroke-width:2.5;stroke-linecap:round}
.line-fc{fill:none;stroke:var(--amber);stroke-width:2;stroke-dasharray:6 5}
.dot-now{fill:var(--card);stroke:var(--a1);stroke-width:3}
.tick{fill:var(--dim);font-size:10px}
.advice{font-size:12.5px;margin-top:10px;line-height:1.5}
.range{font-size:11px;color:var(--dim);margin-top:6px}
.specs{display:flex;flex-wrap:wrap;gap:6px;margin:10px 0}
.spec{font-size:11px;background:var(--card-2);padding:5px 10px;border-radius:9px;border:1px solid var(--border)}
.pros-cons{font-size:12px;display:flex;flex-direction:column;gap:4px}
.pros{color:var(--green)}
.cons{color:var(--red)}
.toast{position:fixed;bottom:96px;left:50%;transform:translateX(-50%) translateY(10px);background:var(--modal-bg);border:1px solid var(--border-2);color:var(--text);padding:11px 22px;border-radius:99px;font-size:13px;font-weight:600;opacity:0;transition:all .3s;z-index:200;pointer-events:none;box-shadow:var(--shadow-lg)}
.toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
.auth-logo-wrap{display:flex;flex-direction:column;align-items:center;gap:6px;margin-bottom:10px}
.auth-name{font-weight:900;font-size:22px;letter-spacing:-.5px}
.auth-tabs{display:flex;gap:8px;margin:16px 0}
.auth-tabs button{flex:1;background:var(--card-2);border:1px solid var(--border);color:var(--dim);border-radius:12px;padding:10px;font-weight:700;font-size:12px;cursor:pointer}
.auth-tabs button.active{border-color:var(--a1);color:var(--accent-soft)}
.auth-input{width:100%;background:var(--card-2);border:1px solid var(--border);border-radius:13px;padding:13px 15px;color:var(--text);font-size:14px;outline:none;margin-bottom:10px}
.auth-input:focus{border-color:var(--a1)}
.auth-err{color:var(--red);font-size:12px;margin-bottom:8px;min-height:16px}
.auth-btn{width:100%;margin-bottom:10px;padding:13px}
.guest-btn{width:100%;background:transparent;border:1px dashed var(--border-2);color:var(--dim);border-radius:13px;padding:12px;font-size:13px;font-weight:600;cursor:pointer}
.guest-btn:hover{color:var(--text);border-color:var(--dim)}
.fab{position:fixed;right:20px;bottom:96px;z-index:65;width:56px;height:56px;border-radius:18px;background:var(--grad);border:none;color:#fff;font-size:22px;cursor:pointer;box-shadow:0 12px 34px rgba(124,108,246,.5)}
.fab:hover{transform:translateY(-2px)}
.gdrawer{position:fixed;top:0;right:0;bottom:0;width:360px;max-width:94vw;background:var(--modal-bg);border-left:1px solid var(--border-2);z-index:70;display:flex;flex-direction:column;transform:translateX(105%);transition:transform .25s}
.gdrawer.open{transform:none}
.g-head{padding:14px;border-bottom:1px solid var(--border);display:flex;align-items:center;gap:8px}
.g-code{font-weight:800;letter-spacing:2px;color:var(--accent-soft)}
.g-msgs{flex:1;overflow-y:auto;padding:14px;display:flex;flex-direction:column;gap:10px}
.g-msg{background:var(--card);border:1px solid var(--border);border-radius:14px;padding:9px 12px;font-size:12.5px;line-height:1.55}
.g-msg.g-ai{border-color:var(--a1);background:rgba(124,108,246,.08)}
.g-user{font-weight:700;color:var(--accent-soft);font-size:11px;margin-bottom:2px}
.g-input{display:flex;gap:8px;padding:12px;border-top:1px solid var(--border)}
.g-input input{flex:1;background:var(--card-2);border:1px solid var(--border);border-radius:12px;padding:11px 13px;color:var(--text);outline:none}
.wish-row{display:flex;align-items:center;gap:8px;background:var(--card);border:1px solid var(--border);border-radius:12px;padding:10px;margin-bottom:8px}
.wish-row img{width:44px;height:44px;border-radius:10px;object-fit:cover}
.wish-info{flex:1;min-width:0}
.wish-info b{font-size:12.5px;display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wish-info span{font-size:11px;color:var(--dim)}
.about-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
@media(max-width:640px){.about-grid{grid-template-columns:1fr}}
.about-card{background:var(--card);border:1px solid var(--border);border-radius:14px;padding:13px;font-size:12px}
.about-card b{font-size:13px;display:block;margin-bottom:4px}
.about-card span{color:var(--dim);line-height:1.5}
.menu-btn{display:none;background:transparent;border:1px solid var(--border);color:var(--text);border-radius:10px;padding:6px 10px;font-size:16px;cursor:pointer}
.side-backdrop{position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:55;display:none}
.side-backdrop.open{display:block}
@media(max-width:860px){.menu-btn{display:inline-flex}.sidebar{position:fixed;left:0;top:0;bottom:0;transform:translateX(-100%);transition:transform .25s;z-index:60;box-shadow:var(--shadow-lg)}.sidebar.open{transform:none}}
::-webkit-scrollbar{width:8px}::-webkit-scrollbar-track{background:transparent}::-webkit-scrollbar-thumb{background:var(--border-2);border-radius:4px}
</style></head><body>

<svg width="0" height="0" style="position:absolute"><defs><linearGradient id="lz" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#6d5cf5"/><stop offset=".5" stop-color="#9b4df7"/><stop offset="1" stop-color="#ec4899"/></linearGradient></defs>
<symbol id="logo" viewBox="0 0 64 64"><rect x="2" y="2" width="60" height="60" rx="18" fill="url(#lz)"/><path d="M22.5 27h19l2.6 17.2a3.2 3.2 0 0 1-3.2 3.8H23.1a3.2 3.2 0 0 1-3.2-3.8L22.5 27z" fill="none" stroke="#fff" stroke-width="3" stroke-linejoin="round"/><path d="M26 27v-2.5a6 6 0 0 1 12 0V27" fill="none" stroke="#fff" stroke-width="3" stroke-linecap="round"/><circle cx="45.5" cy="18.5" r="3" fill="#fff" opacity=".95"/></symbol></svg>

<div id="auth-overlay" class="overlay"><div class="modal small">
<div class="auth-logo-wrap"><svg width="58" height="58"><use href="#logo"/></svg><div class="auth-name">ShopZen AI</div><div class="hero-cap grad">Your Intent. Our Intelligence.</div></div>
<div class="auth-tabs"><button id="tab-login" class="active" onclick="setAuthMode('login')">Login</button><button id="tab-signup" onclick="setAuthMode('signup')">Sign Up</button></div>
<input id="auth-name" class="auth-input" placeholder="Your name" maxlength="80" autocomplete="username"><input id="auth-pass" class="auth-input" type="password" placeholder="Password (8+ characters for new accounts)" maxlength="256" autocomplete="current-password">
<div id="auth-err" class="auth-err"></div>
<button class="new-chat-btn auth-btn" onclick="doAuth()">Continue →</button>
<button class="guest-btn" onclick="doGuest()">👋 Continue as Guest</button>
</div></div>

<div class="shell">
<aside class="sidebar">
<div class="logo">ShopZen AI</div>
<button class="new-chat-btn" onclick="newChat()">＋ New Chat</button>
<div style="font-size:10px;color:var(--dim);font-weight:700;letter-spacing:1.5px;padding:6px 6px 0">RECENT SEARCHES</div>
<div id="side-history" style="flex:1;overflow-y:auto;display:flex;flex-direction:column;gap:4px"></div>
<div class="side-bottom">
<button class="about-btn" onclick="openWish()">🔖 Wishlist</button>
<button class="about-btn" onclick="exportChat()">📥 Export chat</button>
<button class="about-btn" onclick="openAbout()">ℹ️ About ShopZen</button>
<div class="user-row">
<div class="user-avatar" id="user-avatar">U</div>
<div class="user-meta"><div class="user-name" id="user-name-side">User</div><div class="user-plan" id="user-plan">Free plan</div></div>
<button class="icon-btn" onclick="logout()" title="Logout">⎋</button>
</div></div></aside>
<div class="side-backdrop" id="side-backdrop" onclick="toggleSidebar()"></div>
<main class="main">
<header class="topbar">
<button class="menu-btn" onclick="toggleSidebar()">☰</button>
<div class="top-title">ShopZen AI</div>
<div class="head-right">
<div class="badge live" id="live-badge">🟢 –</div>
<div class="badge" id="stats-badge">👍 100%</div>
<div class="theme-switch" id="theme-switch">
<button data-t="light" onclick="setTheme('light')" title="Light">☀️</button>
<button data-t="dark" onclick="setTheme('dark')" title="Dark">🌙</button>
<button data-t="lavender" onclick="setTheme('lavender')" title="Lavender">🪻</button>
</div>
<button class="icon-btn" id="tts-btn" onclick="toggleTTS()" title="AI voice">🔇</button>
<button class="icon-btn" onclick="openShare(null)" title="Share">🔗</button>
<button class="icon-btn" onclick="openAbout()" title="About">ℹ️</button>
</div></header>

<div id="hero">
<div style="display:flex;align-items:center;gap:8px;font-size:11px;font-weight:700;color:var(--dim);border:1px solid var(--border);border-radius:99px;padding:7px 14px;background:var(--card)"><span style="width:7px;height:7px;border-radius:50%;background:var(--grad)"></span> SHOPZEN AI • TRUSTED REAL PRICES</div>
<h1 class="hero-title">Hello, <span class="grad" id="hero-name">friend</span> —<br>what are we shopping today? 😊</h1>
<div class="hero-cap grad">Your Intent. Our Intelligence.</div>
<p class="hero-sub">Tell me what matters to you. I'll find relevant products, check retailer listings and show prices only when I can verify them.</p>
<div class="sugg-grid">
<button class="sugg" onclick="sendMessage('redmi note 13 under 20000')"><span class="sugg-ic">📱</span><span class="sugg-tx"><b>Redmi Note 13 ₹20k</b><small>Find matching models and retailer prices</small></span></button>
<button class="sugg" onclick="sendMessage('i want earbuds')"><span class="sugg-ic">🎧</span><span class="sugg-tx"><b>I want earbuds</b><small>Friendly Q&A → exact match</small></span></button>
<button class="sugg" onclick="sendMessage('macbook air m1')"><span class="sugg-ic">💻</span><span class="sugg-tx"><b>MacBook Air M1</b><small>Check matching retailer listings</small></span></button>
<button class="sugg" onclick="sendMessage('when is the best time to buy redmi note 13?')"><span class="sugg-ic">⏳</span><span class="sugg-tx"><b>Best time to buy?</b><small>Sale-window foresight</small></span></button>
</div></div>

<div id="chat-area" class="hidden"></div>

<div class="input-area"><div class="input-wrap">
<input id="input" placeholder="Tell me what you want… or find similar products from a photo" onkeydown="if(event.key==='Enter')send()">
<input id="photo-file" type="file" accept="image/jpeg,image/png,image/webp" hidden onchange="handlePhotoFile(this.files&&this.files[0])">
<button class="icon-btn" title="Upload a product photo" onclick="document.getElementById('photo-file').click()">📷 Upload</button>
<button class="icon-btn" title="Open camera" onclick="openCamera()">Camera</button>
<button class="icon-btn" onclick="startVoice()">🎤</button>
<button class="send" id="send-btn" onclick="send()">Send</button>
</div></div>
<div class="fine">Retailer prices are shown only when verified from a matching product page. • Your Intent. Our Intelligence.</div>
</main></div>

<button class="fab" onclick="openGroup()" title="Group Chat">👥</button>

<div id="gdrawer" class="gdrawer">
<div class="g-head"><b style="flex:1">👥 Group Chat</b><span class="g-code" id="g-code"></span><button class="icon-btn" onclick="copyRoom()">📋</button><button class="icon-btn" onclick="closeGroup()">✕</button></div>
<div id="g-setup" style="padding:14px;display:flex;flex-direction:column;gap:10px">
<button class="new-chat-btn" onclick="createRoom()">＋ Create a room</button>
<div style="text-align:center;color:var(--dim);font-size:11px">— or join with a code —</div>
<input id="g-join-code" class="auth-input" style="margin:0" placeholder="ROOM CODE">
<button class="icon-btn" style="padding:11px" onclick="joinRoom()">Join room</button>
</div>
<div id="g-chat" class="hidden" style="display:flex;flex-direction:column;flex:1;min-height:0">
<div id="g-msgs" class="g-msgs"></div>
<div style="padding:0 12px 8px"><button class="chip" onclick="document.getElementById('g-text').value='@zen which is the best pick for us under 20k?'">@zen ask the AI for us…</button></div>
<div class="g-input"><input id="g-text" placeholder="Message… (use @zen to ask AI)" onkeydown="if(event.key==='Enter')sendGroup()"><button class="send" style="padding:0 16px" onclick="sendGroup()">➤</button></div>
</div></div>

<div id="overlay" class="overlay hidden" onclick="closeModal()"><div class="modal" onclick="event.stopPropagation()">
<button class="modal-close" onclick="closeModal()">✕</button>
<div class="modal-head"><div class="modal-img-wrap"><img id="m-img" class="modal-img" alt=""><div id="m-img-fallback" class="modal-img-fallback">Verified product photo unavailable</div></div><div>
<div id="m-brand" class="brand"></div><h2 id="m-name" style="font-size:18px"></h2>
<div id="m-price" class="modal-price"></div><div id="m-rating" style="color:var(--dim);font-size:12px">Retailer rating not verified</div>
</div></div>
<p id="m-reason" class="modal-reason"></p>
<div id="m-links" class="shop-links"></div>
<div id="m-stores"></div>
<div class="chart-box">
<div class="chart-head"><h3>📈 Observed Retailer Price History</h3><span id="m-verdict" class="verdict"></span></div>
<div id="m-chart"></div>
<p id="m-advice" class="advice"></p>
<p id="m-range" class="range"></p>
</div>
<div id="m-specs" class="specs"></div>
<div id="m-proscons" class="pros-cons"></div>
</div></div>

<div id="wish-overlay" class="overlay hidden" onclick="closeWish()"><div class="modal small" onclick="event.stopPropagation()">
<button class="modal-close" onclick="closeWish()">✕</button>
<div style="font-size:16px;font-weight:800;margin-bottom:12px">🔖 Your Wishlist</div>
<div id="w-list"></div>
</div></div>

<div id="share-overlay" class="overlay hidden" onclick="closeShare()"><div class="modal small" onclick="event.stopPropagation()">
<button class="modal-close" onclick="closeShare()">✕</button>
<div style="font-size:16px;font-weight:800;margin-bottom:4px">Share ShopZen AI</div>
<div class="hero-cap grad" style="margin-bottom:12px">Your Intent. Our Intelligence.</div>
<div id="share-links" class="shop-links"></div>
</div></div>

<div id="about-overlay" class="overlay hidden" onclick="closeAbout()"><div class="modal" onclick="event.stopPropagation()">
<button class="modal-close" onclick="closeAbout()">✕</button>
<div style="display:flex;align-items:center;gap:10px;font-weight:900;font-size:18px"><svg width="28" height="28"><use href="#logo"/></svg> ShopZen AI</div>
<div class="hero-cap grad" style="margin:6px 0 10px">Your Intent. Our Intelligence.</div>
<p style="color:var(--dim);font-size:13px;margin-bottom:16px;line-height:1.6">A shopping assistant that checks retailer product pages, distinguishes exact matches from search links, and records only verified prices.</p>
<div class="about-grid">
<div class="about-card"><b>💯 Trusted Prices</b><span>Live retailer prices appear only when a matching product page exposes a verifiable amount.</span></div>
<div class="about-card"><b>🗣️ Conversational Discovery</b><span>Budget → brand → colour/who → exact match.</span></div>
<div class="about-card"><b>🎯 One Exact Buy Button</b><span>Only the store you tap opens, on the exact product page.</span></div>
<div class="about-card"><b>🛍️ Retailer Comparison</b><span>Matching product pages and verified prices where available.</span></div>
<div class="about-card"><b>🏆 Final Decisions</b><span>One decisive winner with trophy card.</span></div>
<div class="about-card"><b>⏳ Best-Time-To-Buy</b><span>Price graph + BUY/WAIT verdict.</span></div>
<div class="about-card"><b>🔐 Persistent Login</b><span>Signed 7-day tokens — never re-login.</span></div>
<div class="about-card"><b>👥 Group Chat + 🌓 Themes</b><span>Rooms, @zen, TTS, wishlist, 3 themes.</span></div>
</div>
<div style="margin-top:14px;font-size:11px;color:var(--dim);background:rgba(217,119,6,.06);border:1px solid rgba(217,119,6,.2);border-radius:12px;padding:11px;line-height:1.6">⚠️ VERIFIED = price read from a matching retailer product page. Search links are not price quotes.</div>
</div></div>

<div id="camera-overlay" class="overlay hidden" onclick="closeCamera()"><div class="modal small" onclick="event.stopPropagation()">
<button class="modal-close" onclick="closeCamera()">✕</button><h3 style="margin-bottom:12px">Take a product photo</h3>
<video id="camera-video" autoplay playsinline style="width:100%;border-radius:14px;background:#111"></video>
<button class="new-chat-btn" style="margin-top:12px" onclick="capturePhoto()">📸 Capture & analyse</button>
</div></div>
<div id="toast" class="toast"></div>

<script>
function setTheme(t){document.documentElement.setAttribute('data-theme',t);localStorage.setItem('theme',t);document.querySelectorAll('#theme-switch button').forEach(function(b){b.classList.toggle('active',b.dataset.t===t)})}
setTheme(localStorage.getItem('theme')||'light');

var TTS=localStorage.getItem('tts')==='1';
function toggleTTS(){TTS=!TTS;localStorage.setItem('tts',TTS?'1':'0');document.getElementById('tts-btn').textContent=TTS?'🔊':'';if(!TTS&&'speechSynthesis' in window)speechSynthesis.cancel();toast(TTS?'AI voice ON':'AI voice OFF')}
document.getElementById('tts-btn').textContent=TTS?'🔊':'';
function speak(text){if(!TTS||!('speechSynthesis' in window)||!text)return;speechSynthesis.cancel();var u=new SpeechSynthesisUtterance(text);u.lang='en-IN';u.rate=1.05;speechSynthesis.speak(u)}

document.addEventListener('keydown',function(e){if(e.key==='/'&&document.activeElement!==document.getElementById('input')&&!e.ctrlKey&&!e.metaKey){e.preventDefault();document.getElementById('input').focus()}});
document.addEventListener('click',function(e){var t=e.target;var chip=t.closest?t.closest('.chip'):null;if(chip&&chip.dataset.o){sendMessage(chip.dataset.o)}});

var chatArea=document.getElementById('chat-area'),input=document.getElementById('input'),sendBtn=document.getElementById('send-btn');
var PSTORE=[],RSTORE=[],CHAT_LOG=[],LIVEQ=[];
var UID=localStorage.getItem('uid')||'',TOKEN=localStorage.getItem('token')||'',UNAME=localStorage.getItem('uname')||'';
var AUTH_MODE='login',ROOM={code:'',joined:false,lastTs:0,timer:null},MODAL_IDX=-1;

function inr(v){var n=Number(v);return new Intl.NumberFormat('en-IN',{style:'currency',currency:'INR',maximumFractionDigits:0}).format(isFinite(n)?n:0)}
function numSafe(v){var n=Number(v);return isFinite(n)?n:0}
function arr(x){return Array.isArray(x)?x:[]}
function esc(v){return String(v==null?'':v).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;')}
function stars(r){var n=Math.max(0,Math.min(5,Math.round(numSafe(r))));return '★'.repeat(n)+'☆'.repeat(5-n)}
function toast(msg){var t=document.getElementById('toast');t.textContent=msg;t.classList.add('show');setTimeout(function(){t.classList.remove('show')},2200)}
function directUrl(domain,name){
  var q=encodeURIComponent(name||'');
  var urls={
    'amazon.in':'https://www.amazon.in/s?k='+q,
    'flipkart.com':'https://www.flipkart.com/search?q='+q,
    'croma.com':'https://www.croma.com/search/?text='+q,
    'tatacliq.com':'https://www.tatacliq.com/search/?searchText='+q,
    'reliancedigital.in':'https://www.reliancedigital.in/search?q='+q,
    'vijaysales.com':'https://www.vijaysales.com/search/'+q,
    'snapdeal.com':'https://www.snapdeal.com/search?keyword='+q,
    'myntra.com':'https://www.myntra.com/search?q='+q,
    'ajio.com':'https://www.ajio.com/search/?text='+q,
    'hm.com':'https://www2.hm.com/en_in/search-results.html?q='+q,
    'zara.com':'https://www.zara.com/in/en/search?searchTerm='+q,
    'levi.in':'https://www.levi.in/search?q='+q
  };
  return urls[domain]||('https://www.google.com/search?q='+encodeURIComponent('site:'+domain+' '+name));
}

function apiFetch(url,options){
  options=options||{};options.headers=options.headers||{};
  if(TOKEN)options.headers['Authorization']='Bearer '+TOKEN;
  return fetch(url,options).then(function(res){
    if(res.status===401){localStorage.removeItem('uid');localStorage.removeItem('uname');localStorage.removeItem('token');TOKEN='';UID='';location.reload()}
    return res;
  });
}

function setAuthMode(m){AUTH_MODE=m;document.getElementById('tab-login').classList.toggle('active',m==='login');document.getElementById('tab-signup').classList.toggle('active',m==='signup')}
function doAuth(){
  var name=document.getElementById('auth-name').value.trim();
  var pass=document.getElementById('auth-pass').value;
  fetch(AUTH_MODE==='login'?'/login':'/register',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name,password:pass})})
  .then(function(r){return r.json()}).then(function(d){
    if(!d.ok){document.getElementById('auth-err').textContent=d.error||'Failed';return}
    localStorage.setItem('uid',d.uid);localStorage.setItem('uname',d.user);localStorage.setItem('token',d.token||'');
    UID=d.uid;UNAME=d.user;TOKEN=d.token||'';enterApp();
  }).catch(function(){document.getElementById('auth-err').textContent='Server error'});
}
function doGuest(){
  fetch('/guest',{method:'POST'}).then(function(r){return r.json()}).then(function(d){
    localStorage.setItem('uid',d.uid);localStorage.setItem('uname',d.user);localStorage.setItem('token',d.token||'');
    UID=d.uid;UNAME=d.user;TOKEN=d.token||'';enterApp();
  });
}
function logout(){localStorage.removeItem('uid');localStorage.removeItem('uname');localStorage.removeItem('token');location.reload()}
function enterApp(){
  document.getElementById('auth-overlay').classList.add('hidden');
  document.getElementById('hero-name').textContent=UNAME.split(' ')[0];
  document.getElementById('user-name-side').textContent=UNAME;
  document.getElementById('user-avatar').textContent=(UNAME[0]||'U').toUpperCase();
  document.getElementById('user-plan').textContent=UID.indexOf('guest')===0?'Guest mode':'Free plan';
  loadConversation();refreshSidebar();refreshAnalytics();
}
function toggleSidebar(){
  var sb=document.querySelector('.sidebar'), bd=document.getElementById('side-backdrop');
  var isOpen=sb.classList.contains('open');
  sb.classList.toggle('open',!isOpen);bd.classList.toggle('open',!isOpen);
}
function showHero(){document.getElementById('hero').classList.remove('hidden');chatArea.classList.add('hidden');chatArea.innerHTML='';PSTORE=[];RSTORE=[]}
function startChatView(){document.getElementById('hero').classList.add('hidden');chatArea.classList.remove('hidden')}
function loadConversation(){
  apiFetch('/conversation?user_id='+encodeURIComponent(UID)).then(function(r){return r.json()}).then(function(c){
    if(c&&c.length){startChatView();c.forEach(function(m){addMsg(m.role,m.text||m.data,false)})}else{showHero()}
  }).catch(function(){showHero()});
}
function newChat(){apiFetch('/reset',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:UID})}).then(function(){CHAT_LOG=[];showHero();refreshSidebar();toast('New chat started');if(window.innerWidth<860)toggleSidebar()})}
function refreshSidebar(){
  apiFetch('/history?user_id='+encodeURIComponent(UID)).then(function(r){return r.json()}).then(function(h){
    var el=document.getElementById('side-history');
    if(h&&h.length){
      el.innerHTML=h.map(function(x,i){return '<button class="side-item" data-i="'+i+'">'+esc('🕘 '+x)+'</button>'}).join('');
      el.querySelectorAll('.side-item').forEach(function(btn,idx){btn.addEventListener('click',function(){sendMessage(h[idx])})});
    }else{el.innerHTML='<div class="side-empty">No searches yet — ask anything!</div>'}
  });
}
function refreshAnalytics(){
  fetch('/analytics').then(function(r){return r.json()}).then(function(a){
    document.getElementById('live-badge').textContent='🟢 '+a.online+' online • '+a.chats+' chats';
    updateStats(a.stats);
  });
}
setInterval(refreshAnalytics,10000);
function updateStats(s){if(!s)return;document.getElementById('stats-badge').textContent=s.total?'👍 '+s.score+'% helpful • '+s.total+' rating'+(s.total===1?'':'s'):'No feedback yet'}
fetch('/stats').then(function(r){return r.json()}).then(updateStats);

function openAbout(){document.getElementById('about-overlay').classList.remove('hidden')}
function closeAbout(){document.getElementById('about-overlay').classList.add('hidden')}
function openGroup(){document.getElementById('gdrawer').classList.add('open')}
function closeGroup(){document.getElementById('gdrawer').classList.remove('open')}
function createRoom(){apiFetch('/room/create',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user:UID})}).then(function(r){return r.json()}).then(function(d){if(d.ok)joinRoomUI(d.code)})}
function joinRoom(){var code=document.getElementById('g-join-code').value.trim().toUpperCase();if(!code)return;apiFetch('/room/join',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({code:code,user:UID})}).then(function(r){return r.json()}).then(function(d){if(d.ok)joinRoomUI(code);else toast(d.error||'Room not found')})}
function joinRoomUI(code){ROOM.code=code;ROOM.joined=true;ROOM.lastTs=0;document.getElementById('g-code').textContent=code;document.getElementById('g-setup').classList.add('hidden');document.getElementById('g-chat').classList.remove('hidden');document.getElementById('g-msgs').innerHTML='';if(!ROOM.timer)ROOM.timer=setInterval(pollGroup,1800);pollGroup();toast('Joined room '+code)}
function pollGroup(){if(!ROOM.joined)return;apiFetch('/room/messages?code='+ROOM.code+'&since='+ROOM.lastTs).then(function(r){return r.json()}).then(function(d){d.messages.forEach(function(m){if(m.ts>ROOM.lastTs)ROOM.lastTs=m.ts;var el=document.getElementById('g-msgs');var div=document.createElement('div');div.className='g-msg'+(String(m.user).indexOf('ShopZen')===0?' g-ai':'');div.innerHTML='<div class="g-user">'+esc(m.user)+'</div>'+esc(m.text);el.appendChild(div);el.scrollTop=el.scrollHeight})})}
function sendGroup(){var t=document.getElementById('g-text').value.trim();if(!t||!ROOM.joined)return;apiFetch('/room/send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({code:ROOM.code,user:UID,text:t})});document.getElementById('g-text').value=''}
function copyRoom(){if(!ROOM.code)return toast('Create or join a room first');navigator.clipboard.writeText('Join my ShopZen AI group chat! Room code: '+ROOM.code).then(function(){toast('Invite copied!')})}
function shareToGroup(){var p=window._modalProduct;if(!p)return;if(!ROOM.joined){toast('Open 👥 Group Chat & join a room first');openGroup();return}apiFetch('/room/send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({code:ROOM.code,user:UID,text:'🛍️ '+p.name+' — '+(p.price!=null?'verified retailer price '+inr(p.price):'price not verified')+' — '+(p.ai_reason||'')})}).then(function(){toast('Shared to group 👥')})}

function fetchLive(idx){
  var p=PSTORE[idx];if(!p)return Promise.resolve();
  if(p._liveLoading)return Promise.resolve();
  p._liveLoading=true;
  return apiFetch('/liveprices?name='+encodeURIComponent(p.name)).then(function(r){
    if(!r.ok)throw new Error('Retailer check returned '+r.status);
    return r.json();
  }).then(function(d){
    var live=arr(d.results);
    p.live_prices=live;
    var withPrice=live.filter(function(s){
      return s.match_type==='exact'&&s.status==='price_verified'&&s.live===true&&
        s.price!=null&&s.url&&s.product_title;
    }).sort(function(a,b){return a.price-b.price});
    var exact=withPrice[0]||live.find(function(s){
      return s.match_type==='exact'&&s.url&&s.product_title;
    });
    var pe=document.getElementById('price-'+idx);
    var b=document.getElementById('best-'+idx);
    if(exact){
      if(exact.image_url){
        p.image_url=exact.image_url;
        var photo=document.getElementById('photo-'+idx);
        if(photo)photo.innerHTML='<img src="'+esc(exact.image_url)+'" alt="'+esc(exact.product_title||p.name)+'" loading="lazy" onerror="imageFallback(this)">';
        if(MODAL_IDX===idx)setModalImage(exact.image_url, exact.product_title||p.name);
      }
      p.brand=exact.brand||'';
      var brandEl=document.getElementById('brand-'+idx);
      if(brandEl)brandEl.textContent=p.brand;
      if(MODAL_IDX===idx)document.getElementById('m-brand').textContent=p.brand.toUpperCase();
      if(b)b.textContent=(exact.status==='price_verified'&&exact.live&&exact.price!=null
        ?'Verified exact-variant price: '+inr(exact.price)+' at '+exact.store+'. '
        :'Exact product page found at '+exact.store+', but its price is not verified. ')+
        'Listing title: '+(exact.product_title||p.name)+'. Check final variant and price on the retailer page.';
      var bb=document.getElementById('buy-'+idx);
      if(bb){bb.href=exact.url;bb.innerHTML='🛒 View matching listing • '+esc(exact.store)}
    }else if(b){
      b.textContent='No exact product page verified yet. Open a retailer search link to check available listings.';
    }
    if(withPrice.length){
      p.price=withPrice[0].price;p.price_store=withPrice[0].store;
      if(pe)pe.innerHTML='₹'+inr(withPrice[0].price)+' <span style="color:var(--green);font-size:9px;font-weight:800">VERIFIED EXACT-VARIANT PRICE</span>';
    }else{
      p.price=null;p.price_store='';
      if(pe)pe.textContent='Price unavailable — exact variant price not verified';
    }
    if(MODAL_IDX===idx){
      document.getElementById('m-price').textContent=p.price!=null?'₹'+inr(p.price):'Price unavailable';
      document.getElementById('m-stores').innerHTML=renderStorePrices(p);
      document.getElementById('m-links').innerHTML=bestDealBar(p);
    }
    apiFetch('/pricehistory?name='+encodeURIComponent(p.name)).then(function(r){return r.json()}).then(function(history){
      p.price_data=history||{};
      if(MODAL_IDX===idx){
        document.getElementById('m-chart').innerHTML=renderChart(p.price_data);
        document.getElementById('m-verdict').textContent=(numSafe(p.price_data.count)>=2?'OBSERVED PRICES':'NOT ENOUGH DATA');
        document.getElementById('m-advice').textContent='These are actual retailer prices ShopZen recorded. No future price prediction is shown.';
        var points=arr(p.price_data.history);
        document.getElementById('m-range').textContent=points.length
          ?'Observed range: '+inr(p.price_data.lowest)+' – '+inr(p.price_data.highest)+' • '+points.length+' recorded date(s)'
          :'No verified historical observations yet.';
      }
    }).catch(function(){});
  }).catch(function(){
    p.live_prices=[];p.price=null;p.price_store='';
    var pe=document.getElementById('price-'+idx),best=document.getElementById('best-'+idx);
    if(pe)pe.textContent='Retailer check temporarily unavailable. Please try again shortly.';
    if(best)best.textContent='ShopZen could not reach retailer sources right now. No price has been assumed.';
    if(MODAL_IDX===idx){
      document.getElementById('m-price').textContent='Price check unavailable';
      document.getElementById('m-stores').innerHTML='<p class="range">Retailer sources could not be reached. Please try again shortly.</p>';
      document.getElementById('m-links').innerHTML=bestDealBar(p);
    }
  }).finally(function(){p._liveLoading=false});
}
var LIVE_BUSY=false;
function drainLive(){
  if(LIVE_BUSY||!LIVEQ.length)return;
  LIVE_BUSY=true;
  var idx=LIVEQ.shift();
  fetchLive(idx).finally(function(){LIVE_BUSY=false;drainLive()});
}

function bestDealBar(p){
  var live=arr(p.live_prices).filter(function(s){
    return s.match_type==='exact'&&s.status==='price_verified'&&s.live===true&&
      s.price!=null&&s.url&&s.product_title;
  }).sort(function(a,b){return a.price-b.price});
  var bs=live.length?live[0]:null;
  var html=bs?'<a class="buy-btn" target="_blank" rel="noopener noreferrer" href="'+esc(bs.url)+'">🛒 Verified exact-variant listing — '+esc(bs.store)+' • '+inr(bs.price)+'</a> ':'';
  return html+'<button class="shop-btn" onclick="shareToGroup()">👥 Share</button><button class="shop-btn" onclick="saveWish()">🔖 Wishlist</button>';
}

function renderStorePrices(p){
  var liveArr=arr(p.live_prices);
  var merged=liveArr.map(function(s){
    var verified=s.match_type==='exact'&&s.status==='price_verified'&&s.live===true&&
      s.price!=null&&s.product_title;
    return {store:s.store, price:verified?s.price:null, url:s.url, live:!!verified,
      status:verified?'price_verified':(s.match_type==='exact'?'product_found_price_unavailable':'search_only'),
      checked_at:s.checked_at||"", match_type:s.match_type||"search",
      product_title:s.product_title||"", sizes:arr(s.sizes)};
  });
  merged.sort(function(a,b){
    if(a.live!==b.live)return a.live?-1:1;
    return (a.price==null?9e9:a.price)-(b.price==null?9e9:b.price);
  });
  var lowest=null;
  for(var i=0;i<merged.length;i++){if(merged[i].price!=null){lowest=merged[i];break}}
  var rows=merged.map(function(s){
    var isBest=lowest&&s.store===lowest.store&&s.price!=null;
    return '<tr'+(isBest?' style="background:rgba(52,211,153,.10)"':'')+'>'+
      '<td><b>'+esc(s.store)+'</b> '+(s.status==='price_verified'
        ?'<span style="color:var(--green);font-size:9px;font-weight:800">PRICE VERIFIED</span>'
        :(s.status==='product_found_price_unavailable'
          ?'<span style="color:var(--amber);font-size:9px;font-weight:800">PRODUCT FOUND · PRICE HIDDEN</span>'
          :'<span style="color:var(--dim);font-size:9px;font-weight:700">SEARCH LINK</span>'))+
      (isBest?' <span style="color:var(--green);font-size:10px;font-weight:800">BEST PRICE</span>':'')+
      (s.product_title?'<div style="font-size:10px;color:var(--dim);margin-top:3px">'+esc(s.product_title)+'</div>':'')+
      (s.checked_at?'<div style="font-size:9px;color:var(--dim);margin-top:2px">Checked '+esc(s.checked_at)+'</div>':'')+
      (s.sizes.length?'<div style="font-size:10px;color:var(--dim)">Sizes listed: '+esc(s.sizes.join(', '))+'</div>':'')+'</td>'+
      '<td style="font-weight:700">'+(s.price!=null?inr(s.price):'Not retrieved')+'</td>'+
      '<td><a class="shop-btn" target="_blank" rel="noopener noreferrer" href="'+esc(s.url)+'">View ↗</a></td></tr>';
  }).join('');
  if(!rows)return '<p class="range">No retailer price could be retrieved right now. Use the product search link to check current listings.</p>';
  return '<div class="chart-box" style="margin:12px 0"><div class="chart-head"><h3>🛒 '+esc(p.name)+' — retailer results</h3>'+(lowest?'<span class="verdict verdict-BUYNOW">Lowest retrieved: '+inr(lowest.price)+'</span>':'')+'</div>'+
    '<table style="margin-top:4px"><tr><th>Store</th><th>Retrieved price</th><th>Retailer page</th></tr>'+rows+'</table>'+
    '<p class="range">Retailer prices can change; confirm the final amount on the retailer page.</p></div>';
}

function trendBadge(t){
  if(t==='falling')return '<span style="font-size:10px;font-weight:700;padding:2px 8px;border-radius:99px;background:rgba(52,211,153,.12);color:var(--green)">▼ falling</span>';
  if(t==='rising')return '<span style="font-size:10px;font-weight:700;padding:2px 8px;border-radius:99px;background:rgba(248,113,113,.12);color:var(--red)">▲ rising</span>';
  return '<span style="font-size:10px;font-weight:700;padding:2px 8px;border-radius:99px;background:var(--card-2);color:var(--dim)">● stable</span>';
}
function renderChart(pd){
  var history=arr(pd&&pd.history),labels=arr(pd&&pd.labels);
  if(!history.length)return '<p class="range">No verified retailer observations have been recorded for this product yet.</p>';
  if(history.length===1)return '<p class="range">One verified price observation recorded ('+esc(labels[0]||'first check')+'). Search again on another date to establish a real trend.</p>';
  var W=600,H=210,PAD=34,all=history;
  var min=Math.min.apply(null,all)*0.98,max=Math.max.apply(null,all)*1.02;
  if(max<=min)max=min+1;
  var n=all.length;
  var x=function(i){return PAD+i*(W-2*PAD)/(n-1)};
  var y=function(v){return H-PAD-(v-min)*(H-2*PAD)/(max-min)};
  var histPts=history.map(function(v,i){return x(i)+','+y(v)}).join(' ');
  return '<svg viewBox="0 0 '+W+' '+H+'" class="chart">'+
    '<line x1="'+PAD+'" y1="'+y(max)+'" x2="'+(W-PAD)+'" y2="'+y(max)+'" stroke="var(--border-2)" stroke-width="1"/>'+
    '<line x1="'+PAD+'" y1="'+y(min)+'" x2="'+(W-PAD)+'" y2="'+y(min)+'" stroke="var(--border-2)" stroke-width="1"/>'+
    '<polyline points="'+histPts+'" class="line-hist"/>'+
    '<circle cx="'+x(n-1)+'" cy="'+y(history[n-1])+'" r="4.5" class="dot-now"/>'+
    '<text x="'+PAD+'" y="'+(H-10)+'" class="tick">'+esc(labels[0]||'First check')+'</text>'+
    '<text x="'+(W-PAD)+'" y="'+(H-10)+'" text-anchor="end" class="tick">'+esc(labels[n-1]||'Latest check')+'</text>'+
    '<text x="'+(W-PAD)+'" y="'+(y(max)-6)+'" text-anchor="end" class="tick">'+inr(max)+'</text>'+
    '<text x="'+(W-PAD)+'" y="'+(y(min)+14)+'" class="tick">'+inr(min)+'</text></svg>';
}
function imageFallback(img){
  if(!img)return;
  img.onerror=null;img.removeAttribute('src');
  img.parentNode.innerHTML='<div style="display:flex;align-items:center;justify-content:center;height:100%;min-height:150px;color:var(--dim);font-size:12px;text-align:center;padding:12px">Verified product photo unavailable</div>';
}
function setModalImage(url,alt){
  var img=document.getElementById('m-img'),fallback=document.getElementById('m-img-fallback');
  if(!img||!fallback)return;
  img.onerror=function(){img.style.display='none';fallback.style.display='flex'};
  img.alt=alt||'Product image';
  if(url&&/^https?:\/\//i.test(url)){
    fallback.style.display='none';img.style.display='block';img.src=url;
  }else{
    img.removeAttribute('src');img.style.display='none';fallback.style.display='flex';
  }
}
function openModal(idx){
  var p=PSTORE[idx]||{};window._modalProduct=p;MODAL_IDX=idx;
  setModalImage(p.image_url, p.name);
  document.getElementById('m-brand').textContent=String(p.brand||'').toUpperCase();
  document.getElementById('m-name').textContent=p.name||'';
  document.getElementById('m-price').textContent=p.price!=null?'₹'+inr(p.price):'Price unavailable';
  document.getElementById('m-rating').textContent='Retailer rating not verified';
  document.getElementById('m-reason').textContent='"'+(p.ai_reason||'')+'"';
  document.getElementById('m-links').innerHTML=bestDealBar(p);
  document.getElementById('m-stores').innerHTML=renderStorePrices(p);
  var pd=p.price_data||{};
  document.getElementById('m-chart').innerHTML=renderChart(pd);
  var v=document.getElementById('m-verdict');
  v.textContent=pd.verdict||'NOT ENOUGH DATA';
  v.className='verdict';
  document.getElementById('m-advice').textContent=(pd.advice||'Predictions will appear after ShopZen has collected enough verified price history.')+(p.festival_tip?' 💡 '+p.festival_tip:'');
  var rangeTxt=pd.lowest?('Observed retailer range: '+inr(pd.lowest)+' – '+inr(pd.highest)+' • '+arr(pd.history).length+' recorded date(s)'):'';
  if(arr(p.price_range).length===2){rangeTxt+='  •  Store range: ₹'+Number(numSafe(p.price_range[0])).toLocaleString('en-IN')+' – ₹'+Number(numSafe(p.price_range[1])).toLocaleString('en-IN')}
  document.getElementById('m-range').textContent=rangeTxt;
  document.getElementById('m-specs').innerHTML=p.specs?Object.keys(p.specs).map(function(k){return '<span class="spec">'+esc(k)+': <b>'+esc(p.specs[k])+'</b></span>'}).join(''):'';
  document.getElementById('m-proscons').innerHTML=arr(p.pros).map(function(x){return '<div class="pros">✅ '+esc(x)+'</div>'}).join('')+arr(p.cons).map(function(x){return '<div class="cons">⚠️ '+esc(x)+'</div>'}).join('');
  document.getElementById('overlay').classList.remove('hidden');
  // Restored conversation cards do not auto-fetch prices; fetch when the user opens one.
  if(!p.live_prices&&!p._liveLoading)fetchLive(idx);
}
function closeModal(){document.getElementById('overlay').classList.add('hidden');MODAL_IDX=-1}
function closeShare(){document.getElementById('share-overlay').classList.add('hidden')}
function closeWish(){document.getElementById('wish-overlay').classList.add('hidden')}
document.addEventListener('keydown',function(e){if(e.key==='Escape'){closeModal();closeShare();closeAbout();closeWish()}});

function saveWish(){var p=window._modalProduct;if(!p)return;apiFetch('/wishlist/add',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:UID,product:{name:p.name,brand:p.brand,price:p.price,rating:p.rating,image_url:p.image_url}})}).then(function(){toast('🔖 Saved to wishlist')})}
function openWish(){
  apiFetch('/wishlist').then(function(r){return r.json()}).then(function(list){
    var el=document.getElementById('w-list');window.WISH=arr(list);
    if(!window.WISH.length){el.innerHTML='<div style="color:var(--dim);text-align:center;padding:20px">Wishlist is empty. Save products from chat!</div>'}
    else{el.innerHTML=window.WISH.map(function(w){return '<div class="wish-row"><img src="'+esc(w.image_url||'')+'" alt=""><div class="wish-info"><b>'+esc(w.name)+'</b><span>'+esc(w.brand||'')+' • '+(w.price!=null?'₹'+inr(w.price):'Price not verified')+'</span></div><button class="icon-btn" data-wish-name="'+esc(w.name)+'">🗑</button></div>'}).join('');
    el.querySelectorAll('[data-wish-name]').forEach(function(btn){btn.addEventListener('click',function(){removeWish(btn.getAttribute('data-wish-name'))})})}
    document.getElementById('wish-overlay').classList.remove('hidden');
  });
}
function removeWish(name){apiFetch('/wishlist/remove',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user_id:UID,name:name})}).then(function(){openWish()})}

function openShare(idx){
  var text='🛍️ Try ShopZen AI — product discovery with retailer price checks.';
  if(idx!=null&&RSTORE[idx]&&RSTORE[idx].summary)text='🛍️ ShopZen AI says: '+RSTORE[idx].summary;
  var url=location.href.split('?')[0];var full=encodeURIComponent(text+' '+url);var eu=encodeURIComponent(url);
  var html='';
  if(navigator.share){html+='<button class="shop-btn" onclick="nativeShare()">📱 Native Share</button>'}
  html+='<a class="shop-btn" target="_blank" href="https://wa.me/?text='+full+'">🟢 WhatsApp</a>'+
    '<a class="shop-btn" target="_blank" href="https://t.me/share/url?url='+eu+'&text='+encodeURIComponent(text)+'">✈️ Telegram</a>'+
    '<a class="shop-btn" target="_blank" href="https://twitter.com/intent/tweet?text='+full+'">🐦 X / Twitter</a>'+
    '<a class="shop-btn" href="mailto:?subject='+encodeURIComponent('ShopZen AI')+'&body='+full+'">✉️ Email</a>'+
    '<button class="shop-btn" onclick="copyLink()">📋 Copy Link</button>';
  document.getElementById('share-links').innerHTML=html;window._shareText=text;
  document.getElementById('share-overlay').classList.remove('hidden');
}
function nativeShare(){navigator.share({title:'ShopZen AI',text:window._shareText||'',url:location.href.split('?')[0]}).then(function(){toast('Shared!')})}
function copyLink(){var txt=(window._shareText||'')+' '+location.href.split('?')[0];navigator.clipboard.writeText(txt).then(function(){toast('Link copied!')})}

function fbUp(idx){sendFeedback('up','',idx)}
function fbDown(idx){
  var el=document.getElementById('fb-'+idx);if(!el)return;
  var html='<span style="font-size:11px;color:var(--dim);margin-right:4px">What went wrong?</span>';
  ['Wrong price','Not relevant','Out of budget','Weak info'].forEach(function(r){html+='<button class="chip" data-reason="'+r+'">'+r+'</button>'});
  html+='<button class="chip" data-reason="">Skip</button>';el.innerHTML=html;
  el.querySelectorAll('[data-reason]').forEach(function(b){b.addEventListener('click',function(){sendFeedback('down',b.dataset.reason,idx)})});
}
function sendFeedback(rating,reason,idx){
  var summary=(RSTORE[idx]&&RSTORE[idx].summary)||'';
  apiFetch('/feedback',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({rating:rating,reason:reason,summary:summary,user_id:UID})})
  .then(function(r){return r.json()}).then(function(d){
    var el=document.getElementById('fb-'+idx);
    if(el)el.innerHTML='<span style="font-size:12px;color:var(--green);font-weight:600">'+(rating==='up'?'👍 Thanks! Glad it helped.':'🙏 Noted — I will improve.')+'</span>';
    toast(rating==='up'?'Feedback recorded. Thank you!':'Thanks! I will do better next time.');updateStats(d.stats);
  });
}
function exportChat(){
  var txt='SHOPZEN AI — CONVERSATION EXPORT\n'+new Date().toLocaleString()+'\n'+'='.repeat(46)+'\n\n';
  CHAT_LOG.forEach(function(m){txt+=(m.role==='user'?'YOU: ':'SHOPZEN: ')+m.text+'\n\n'});
  var a=document.createElement('a');a.href=URL.createObjectURL(new Blob([txt],{type:'text/plain'}));a.download='shopzen-conversation.txt';a.click();
  toast('📥 Conversation exported');
}

function productCardHTML(p){
  p=p||{};PSTORE.push(p);var idx=PSTORE.length-1;LIVEQ.push(idx);
  var best=null;
  var buyUrl=directUrl('flipkart.com',p.name);
  var buyLabel='🛒 Search on Flipkart';
  return '<div class="product-card">'+
    '<div class="img-wrap" id="photo-'+idx+'" onclick="openModal('+idx+')">'+(p.image_url?'<img src="'+esc(p.image_url)+'" alt="'+esc(p.name)+'" onerror="imageFallback(this)">':'<div style="display:flex;align-items:center;justify-content:center;height:100%;min-height:150px;color:var(--dim);font-size:12px;text-align:center;padding:12px">Verified product photo unavailable</div>')+'</div>'+
    '<div class="product-info">'+
      '<div style="display:flex;justify-content:space-between;align-items:center"><span class="brand" id="brand-'+idx+'">'+esc(p.brand)+'</span><span style="font-size:10px;color:var(--dim)">Retailer rating not verified</span></div>'+
      '<div class="name" onclick="openModal('+idx+')">'+esc(p.name)+'</div>'+
      '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap"><span class="price" id="price-'+idx+'">Price unavailable — checking stores…</span></div>'+
      '<div class="bestline" id="best-'+idx+'">Only retrieved retailer prices will appear here.</div>'+
      '<div class="reason">"'+esc(p.ai_reason)+'"</div>'+
      '<div style="display:flex;gap:6px;margin-top:8px;flex-wrap:wrap">'+
        '<a id="buy-'+idx+'" class="buy-btn" target="_blank" rel="noopener noreferrer" href="'+buyUrl+'">'+buyLabel+'</a>'+
        '<button class="icon-btn" onclick="openModal('+idx+')" style="flex:1">📊 Compare</button>'+
      '</div>'+
    '</div></div>';
}

function renderResponse(data){
  data=data||{};
  var html='<p>'+esc(data.summary||'')+'</p>';
  if(data.visual_analysis){
    html+='<div class="panel"><h4>🔎 What I found in your photo</h4><p>'+esc(data.visual_analysis.description||'')+'</p>'+
      '<p style="font-size:11px;color:var(--dim);margin-top:6px">Category: '+esc(data.visual_analysis.category||'')+
      (arr(data.visual_analysis.attributes).length?' • '+esc(data.visual_analysis.attributes.join(', ')):'')+'</p></div>';
  }
  if(data.intent==='clarify'&&arr(data.questions).length){
    arr(data.questions).forEach(function(q){
      q=q||{};html+='<div class="cq">'+esc(q.q)+'</div><div class="chips">';
      arr(q.options).forEach(function(o){html+='<button class="chip" data-o="'+esc(o)+'">'+esc(o)+'</button>'});
      html+='</div>';
    });
  }
  if(data.intent==='search'&&arr(data.products).length){
    var prods=arr(data.products);
    if(data.personalized){
      html+='<div class="winner-card"><div class="winner-title">🎯 EXACT MATCH FOR YOU</div>'+productCardHTML(prods[0])+'</div>';
      if(prods.length>1)html+='<div class="cq">Alternatives you may also like 🙂</div><div class="products-grid">'+prods.slice(1).map(productCardHTML).join('')+'</div>';
    }else{
      html+='<div class="products-grid">'+prods.map(productCardHTML).join('')+'</div>';
    }
    html+='<div class="disclaimer">Prices are shown only when verified from a matching retailer page. Product summaries and specifications are AI-generated guidance; confirm important details with the retailer or manufacturer.</div>';
  }
  if(data.intent==='decide'&&data.winner){
    html+='<div class="winner-card"><div class="winner-title">🏆 FINAL PICK — ONE DECISION</div>'+productCardHTML(data.winner)+
      (data.runner_up?'<div style="margin-top:10px;font-size:12px;color:var(--dim)">Runner-up: '+esc(data.runner_up)+'</div>':'')+'</div>';
  }
  if(data.intent==='timing'&&data.timing){
    var t=data.timing||{};
    html+='<div class="timing-card"><div class="timing-title">⏳ PRICE HISTORY — '+esc(t.product||'')+'</div>'+
      '<div class="chart-box" style="margin:8px 0">'+renderChart(t.price_data||null)+'</div>'+
      '<p class="advice"><b>'+esc(t.verdict||'Not enough verified data')+'</b></p>'+
      '<p class="range">'+esc(t.reason||'')+'</p></div>';
  }
  if(data.intent==='compare'&&(arr(data.products).length||arr(data.comparison).length)){
    var cprods=arr(data.products),crow=arr(data.comparison);
    html+='<table><tr><th>Feature</th>';
    cprods.forEach(function(p){html+='<th>'+esc(typeof p==='string'?p:((p&&p.name)||''))+'</th>'});
    html+='</tr>';
    crow.forEach(function(row){row=row||{};var vals=arr(row.values);html+='<tr><td><b>'+esc(row.feature||'')+'</b></td>';cprods.forEach(function(_,i){html+='<td>'+esc(vals[i]!=null?vals[i]:'-')+'</td>'});html+='</tr>'});
    html+='</table>';
  }
  if(data.intent==='review'){
    html+='<div class="panel"><h4>Retailer review data unavailable</h4><p>ShopZen is not connected to a verified review feed yet. I will not make up review quotes, trust scores or fake-review percentages. Open the retailer listing to read current customer reviews.</p></div>';
  }
  if(data.intent==='negotiate'){
    html+='<div class="panel"><h4>Suggested negotiation script</h4><p>ShopZen has not contacted the seller or agreed a price. Use this as a draft only.</p>'+
      '<div style="background:var(--card-2);padding:12px;border-radius:12px;font-size:13px;margin-top:10px">';
    arr(data.script).forEach(function(s){var parts=String(s).split(':');html+='<p style="margin-bottom:6px"><b>'+esc(parts[0])+':</b>'+esc(parts.slice(1).join(':'))+'</p>'});
    html+='</div></div>';
  }
  return html;
}

function addMsg(role,dataOrText,fetchNow){
  if(fetchNow===undefined)fetchNow=true;
  startChatView();
  var msg=document.createElement('div');msg.className='msg '+role;
  var content=role==='user'?esc(dataOrText):renderResponse(dataOrText);
  if(role!=='user'){
    RSTORE.push(dataOrText);CHAT_LOG.push({role:'agent',text:(dataOrText&&dataOrText.summary)||''});
    speak((dataOrText&&dataOrText.summary)||'');
    var idx=RSTORE.length-1;
    content+='<div style="display:flex;gap:6px;align-items:center;margin-top:12px;padding-top:10px;border-top:1px dashed var(--border)" id="fb-'+idx+'">'+
      '<button class="icon-btn" data-fb="up">👍</button>'+
      '<button class="icon-btn" data-fb="down">👎</button>'+
      '<button class="icon-btn" data-share="1">🔗 Share</button></div>';
    if(dataOrText&&dataOrText.intent==='search'){
      content+='<div class="chips">'+
        '<button class="chip" data-o="which is the best one for me?">🏆 Pick the best one</button>'+
        '<button class="chip" data-o="when is the best time to buy?">⏳ Best time to buy?</button>'+
        '<button class="chip" data-o="Compare the top two">⚖️ Compare top 2</button>'+
        '<button class="chip" data-o="cheaper options">💸 Cheaper options</button></div>';
    }
  }else{CHAT_LOG.push({role:'user',text:dataOrText})}
  var avatarHtml=role==='user'
    ? '<div class="avatar user">'+esc((UNAME[0]||'U').toUpperCase())+'</div>'
    : '<div class="avatar ai"><svg width="20" height="20"><use href="#logo"/></svg></div>';
  msg.innerHTML=avatarHtml+'<div class="bubble">'+content+'</div>';
  chatArea.appendChild(msg);chatArea.scrollTop=chatArea.scrollHeight;
  if(role!=='user'){
    msg.querySelectorAll('[data-fb]').forEach(function(b){b.addEventListener('click',function(){if(b.dataset.fb==='up')fbUp(idx);else fbDown(idx)})});
    msg.querySelectorAll('[data-share]').forEach(function(b){b.addEventListener('click',function(){openShare(idx)})});
    if(fetchNow)drainLive();
  }
}

function showTyping(){sendBtn.disabled=true;var msg=document.createElement('div');msg.className='msg agent';msg.id='typing-indicator';msg.innerHTML='<div class="avatar ai"><svg width="20" height="20"><use href="#logo"/></svg></div><div class="bubble"><div class="typing"><span></span><span></span><span></span></div></div>';chatArea.appendChild(msg);chatArea.scrollTop=chatArea.scrollHeight}
function hideTyping(){sendBtn.disabled=false;var el=document.getElementById('typing-indicator');if(el)el.remove()}

function sendMessage(text){
  if(!text||!text.trim())return;
  startChatView();addMsg('user',text);input.value='';showTyping();
  apiFetch('/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({message:text,user_id:UID})})
  .then(function(r){return r.json().then(function(data){if(!r.ok)throw new Error(data.detail||'Request failed ('+r.status+')');return data})})
  .then(function(data){hideTyping();addMsg('agent',data);if(data&&data.intent==='search')refreshSidebar()})
  .catch(function(e){hideTyping();addMsg('agent',{intent:'chat',summary:'⚠️ '+(e.message||'Connection lost. Check backend.')})});
}
function send(){sendMessage(input.value)}
var CAMERA_STREAM=null;
function closeCamera(){
  document.getElementById('camera-overlay').classList.add('hidden');
  if(CAMERA_STREAM){CAMERA_STREAM.getTracks().forEach(function(t){t.stop()});CAMERA_STREAM=null}
}
function openCamera(){
  if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia){toast('Camera access is not supported here. Use Upload instead.');document.getElementById('photo-file').click();return}
  navigator.mediaDevices.getUserMedia({video:{facingMode:{ideal:'environment'}},audio:false}).then(function(stream){
    CAMERA_STREAM=stream;document.getElementById('camera-video').srcObject=stream;
    document.getElementById('camera-overlay').classList.remove('hidden');
  }).catch(function(){toast('Camera permission denied or camera unavailable. You can upload a photo instead.')});
}
function capturePhoto(){
  var video=document.getElementById('camera-video');
  if(!video.videoWidth){toast('Camera is not ready yet.');return}
  var canvas=document.createElement('canvas'),scale=Math.min(1,1280/video.videoWidth);
  canvas.width=Math.round(video.videoWidth*scale);canvas.height=Math.round(video.videoHeight*scale);
  canvas.getContext('2d').drawImage(video,0,0,canvas.width,canvas.height);
  var data=canvas.toDataURL('image/jpeg',0.82);closeCamera();analysePhotoData(data);
}
function handlePhotoFile(file){
  if(!file)return;
  if(!/^image\/(jpeg|png|webp)$/.test(file.type)){toast('Please choose a JPG, PNG or WebP image.');return}
  var reader=new FileReader();
  reader.onload=function(){
    var img=new Image();
    img.onload=function(){
      var canvas=document.createElement('canvas'),scale=Math.min(1,1280/Math.max(img.width,img.height));
      canvas.width=Math.round(img.width*scale);canvas.height=Math.round(img.height*scale);
      canvas.getContext('2d').drawImage(img,0,0,canvas.width,canvas.height);
      analysePhotoData(canvas.toDataURL('image/jpeg',0.82));
    };
    img.onerror=function(){toast('Could not read that image.')};img.src=reader.result;
  };
  reader.readAsDataURL(file);document.getElementById('photo-file').value='';
}
function analysePhotoData(dataUrl){
  startChatView();addMsg('user','📷 Find similar products from my photo');showTyping();
  apiFetch('/visual-search',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({image_data:dataUrl,user_id:UID})})
  .then(function(r){return r.json().then(function(d){if(!r.ok)throw new Error(d.detail||'Image analysis failed');return d})})
  .then(function(data){hideTyping();addMsg('agent',data);if(data&&data.intent==='search')refreshSidebar()})
  .catch(function(e){hideTyping();addMsg('agent',{intent:'chat',summary:'⚠️ '+(e.message||'Could not analyse the photo. Please try again.')})});
}
function startVoice(){
  var SR=window.SpeechRecognition||window.webkitSpeechRecognition;
  if(!SR)return alert('Voice not supported');
  var r=new SR();r.lang='en-IN';r.onresult=function(e){sendMessage(e.results[0][0].transcript)};r.start();
}

if(UID&&TOKEN){enterApp()}else{document.getElementById('auth-overlay').classList.remove('hidden')}
</script></body></html>"""

@app.get("/health")
def health():
    """Lightweight liveness endpoint for Render and deployment smoke checks."""
    return {
        "ok": True,
        "service": "ShopZen AI",
        "version": app.version,
        "ai_configured": bool((client and GROQ_API_KEY) or os.getenv("SHOPZEN_LOCAL_BASE_URL", "").strip())
    }

@app.get("/engine/status")
def engine_status():
    """Expose non-secret AI engine capabilities for deployment diagnostics."""
    return get_engine_status(cloud_client=client)

@app.get("/")
def home():
    return Response(content=HTML_PAGE, media_type="text/html", headers={"Cache-Control": "no-store"})

def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.connect(("8.8.8.8", 80)); ip = s.getsockname()[0]; s.close(); return ip
    except Exception:
        return "127.0.0.1"

def pick_port(preferred):
    for p in [preferred, 8000, 8080, 6789, 5000, 9000, 4173, 3000]:
        try:
            t = socket.socket(); t.bind(("0.0.0.0", p)); t.close(); return p
        except OSError:
            continue
    return preferred

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "0")) or pick_port(8080)
    print("\n========== SHOPZEN AI - VERIFIED RETAILER EDITION ==========")
    if client:
        try:
            client.chat.completions.create(model=MODELS[0], messages=[{"role": "user", "content": "READY"}], max_tokens=5)
            print("✅ Groq brain ONLINE")
        except Exception as e:
            print("⚠️ note:", str(e)[:60])
    else:
        print("❌ Run: py -m pip install openai")
    print("\n  LINK 1 (VS Code / this PC) : http://127.0.0.1:" + str(port))
    print("  LINK 2 (Mobile / WiFi)     : http://" + lan_ip() + ":" + str(port) + "\n")
    uvicorn.run(app, host="0.0.0.0", port=port)
