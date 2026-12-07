#!/usr/bin/env python3
"""recipes-bridge: app API for Zayi Recipes in front of Mealie.

The Android app signs in with the site ID and password. This
server checks them with zayi-auth inside the network and
returns a device token. It holds the Mealie API token. The
token never leaves this server. The app never sees a second
password and never talks to Mealie directly.

Search is bilingual by design. Mealie search alone is not:
typing "ayam" and "chicken" gave different totals on
2026-12-07 (433 vs 115, measured). This bridge indexes title,
tags, categories, tools, and ingredient foods, so both
languages find the same recipes. Twin tags and categories
(ayam/chicken, goreng/fried) are paired by identical recipe
sets and shown as one chip.

Stdlib only. Runs in python:3.12-alpine, blue and green.
"""
import difflib
import hashlib
import json
import os
import random
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.0.1"
PORT = int(os.environ.get("PORT", "8080"))
MEALIE_URL = os.environ.get("MEALIE_URL", "http://mealie:9000").rstrip("/")
AUTH_URL = os.environ.get("AUTH_URL", "http://zayi-auth:5072").rstrip("/")
APP_DATA = os.environ.get("APP_DATA", "/app/app-data")
UPDATE_DIR = os.environ.get("UPDATE_DIR", "/app/app-update")
INDEX_MAX_AGE = 6 * 3600


def _read_secret(path):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return ""


SERVICE_SECRET = _read_secret(os.environ.get(
    "SERVICE_SECRET_FILE", "/app/service-secret.txt"))
MEALIE_TOKEN = _read_secret(os.environ.get(
    "MEALIE_TOKEN_FILE", "/app/mealie-token.txt"))


# ---------------------------------------------------------------- Mealie

class MealieError(Exception):
    def __init__(self, status, detail=""):
        super().__init__(detail or str(status))
        self.status = status


def mealie(method, path, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        MEALIE_URL + "/api" + path, data=data, method=method,
        headers={"Authorization": "Bearer " + MEALIE_TOKEN,
                 "Content-Type": "application/json",
                 "User-Agent": "zayi-recipes-bridge/" + VERSION})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raise MealieError(e.code, e.read().decode("utf-8", "replace")[:500])
    except Exception as e:  # connection, timeout
        raise MealieError(0, str(e))


def mealie_raw(path, timeout=30):
    req = urllib.request.Request(
        MEALIE_URL + path, method="GET",
        headers={"Authorization": "Bearer " + MEALIE_TOKEN,
                 "User-Agent": "zayi-recipes-bridge/" + VERSION})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), resp.headers.get("Content-Type", "image/webp")


_user_id = {"value": "", "at": 0}


def mealie_user_id():
    if _user_id["value"] and time.time() - _user_id["at"] < 3600:
        return _user_id["value"]
    me = mealie("GET", "/users/self")
    _user_id.update(value=me.get("id", ""), at=time.time())
    return _user_id["value"]


# ---------------------------------------------------------------- helpers

ID_WORDS = {
    "ayam", "sapi", "ikan", "telur", "goreng", "panggang", "bakar",
    "rebus", "kukus", "kukusan", "tumis", "sayur", "sayuran", "nasi",
    "mie", "tepung", "pedas", "manis", "gurih", "kuah", "sup",
    "bahan", "pokok", "seafood", "udang", "cumi", "kambing", "babi",
    "tahu", "tempe", "santan", "cabe", "cabai", "bawang", "jahe",
    "kunyit", "serai", "daun", "jeruk", "gula", "garam", "minyak",
    "kering", "basah", "daging", "buah", "minuman", "kue", "roti",
    "sarapan", "makan", "malam", "siang", "cemilan", "jajanan",
    "olahan", "masakan", "resep", "ide", "jualan", "untuk", "dan",
    "dengan", "tanpa", "ala", "rumahan", "sederhana", "enak",
    "keju", "susu", "kopi", "teh", "coklat", "cokelat", "kacang",
    "jagung", "kentang", "wortel", "bayam", "kangkung", "terong",
    "labu", "singkong", "ubi", "pisang", "mangga", "apel", "nanas",
    "presto", "teflon", "wajan", "panci", "oven", "blender",
    "mixer", "rice-cooker", "air-fryer", "steamer", "kukusan",
}
# Words that are the same in both languages or are brands.
NEUTRAL_WORDS = {"oven", "blender", "mixer", "rice-cooker",
                 "air-fryer", "seafood", "sup", "mie", "tahu", "tempe"}


def lang_of(name):
    words = [w for w in re.split(r"[^a-z]+", name.lower()) if w]
    if not words:
        return "en"
    if any(w in ID_WORDS - NEUTRAL_WORDS for w in words):
        return "id"
    return "en"


def parse_minutes(item):
    secs = item.get("totalTimeSeconds")
    if secs:
        return max(1, round(secs / 60))
    title = (item.get("name") or "").lower()
    m = re.search(r"(\d{1,3})\s*(menit|minutes|minute|min)\b", title)
    if m:
        return int(m.group(1))
    return None


def parse_servings(item):
    y = item.get("recipeYield") or ""
    m = re.match(r"\s*(\d+(?:[.,]\d+)?)\s*[-–]\s*(\d+(?:[.,]\d+)?)", y)
    if m:
        return (float(m.group(1).replace(",", ".")) +
                float(m.group(2).replace(",", "."))) / 2
    m = re.match(r"\s*(\d+(?:[.,]\d+)?)", y)
    if m:
        return float(m.group(1).replace(",", "."))
    if item.get("recipeServings"):
        return float(item["recipeServings"])
    return None


def card_of(item, favourites, cooked):
    slug = item.get("slug", "")
    return {
        "slug": slug,
        "title": item.get("name") or "Untitled",
        "description": item.get("description") or "",
        "has_image": bool(item.get("image")),
        "yield_text": item.get("recipeYield") or "",
        "servings": parse_servings(item),
        "minutes": parse_minutes(item),
        "tags": [t.get("name", "") for t in item.get("tags") or []],
        "categories": [c.get("name", "")
                       for c in item.get("recipeCategory") or []],
        "tools": [t.get("name", "") for t in item.get("tools") or []],
        "favourite": slug in favourites,
        "last_cooked": cooked.get(slug, ""),
        "added_at": item.get("dateUpdated") or item.get("updatedAt") or "",
        "source_url": item.get("orgURL") or "",
    }


# ---------------------------------------------------------------- index

_index_lock = threading.Lock()
_index = {"built_at": 0, "cards": [], "foods": {}, "by_slug": {}}
_index_building = threading.Event()


def _index_path():
    return os.path.join(APP_DATA, "index.json")


def load_index_cache():
    try:
        with open(_index_path()) as fh:
            data = json.load(fh)
        _index.update(built_at=data.get("built_at", 0),
                      cards=data.get("cards", []),
                      foods=data.get("foods", {}))
        _index["by_slug"] = {c["slug"]: c for c in _index["cards"]}
    except Exception:
        pass


def build_index():
    """Fetch every recipe summary plus ingredient foods.

    953 recipes on 2026-12-07. Summaries come in one call.
    Ingredient foods need one detail call per recipe; eight
    workers inside the network finish in well under a minute.
    The result is cached on disk so a restart answers at once.
    """
    if _index_building.is_set():
        return
    _index_building.set()
    try:
        page = mealie("GET", "/recipes?perPage=2000&orderBy=dateUpdated"
                             "&orderDirection=desc", timeout=60)
        items = page.get("items", [])

        def foods_for(item):
            try:
                detail = mealie("GET", "/recipes/" + item["slug"],
                                timeout=30)
                foods = []
                for ing in detail.get("recipeIngredient") or []:
                    food = (ing.get("food") or {}).get("name") or ""
                    if food:
                        foods.append(food)
                return item["slug"], foods
            except Exception:
                return item["slug"], []

        foods = {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            for slug, names in pool.map(foods_for, items):
                foods[slug] = names
        cards = [card_of(i, set(), {}) for i in items]
        with _index_lock:
            _index.update(built_at=int(time.time()), cards=cards,
                          foods=foods)
            _index["by_slug"] = {c["slug"]: c for c in cards}
        os.makedirs(APP_DATA, exist_ok=True)
        tmp = _index_path() + "." + os.uname().nodename + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"built_at": _index["built_at"], "cards": cards,
                       "foods": foods}, fh)
        os.replace(tmp, _index_path())
    except Exception:
        pass  # keep the old index; a stale index beats no index
    finally:
        _index_building.clear()


def ensure_index():
    if not _index["cards"]:
        build_index()
    elif time.time() - _index["built_at"] > INDEX_MAX_AGE:
        threading.Thread(target=build_index, daemon=True).start()


_fav_cache = {"slugs": set(), "at": 0}
_fav_lock = threading.Lock()


def favourite_slugs(force=False):
    with _fav_lock:
        if not force and time.time() - _fav_cache["at"] < 60:
            return set(_fav_cache["slugs"])
    try:
        uid = mealie_user_id()
        data = mealie("GET", "/users/%s/favorites" % uid)
        ids = {r.get("recipeId") for r in data.get("ratings", [])
               if r.get("isFavorite")}
        # Ratings carry recipe ids; the index carries slugs.
        # Resolve through one summary page keyed by id.
        slugs = set()
        if ids:
            page = mealie("GET", "/recipes?perPage=2000", timeout=60)
            for item in page.get("items", []):
                if item.get("id") in ids:
                    slugs.add(item.get("slug", ""))
        with _fav_lock:
            _fav_cache.update(slugs=slugs, at=time.time())
        return slugs
    except Exception:
        return set(_fav_cache["slugs"])


# ---------------------------------------------------------------- cooked log

_cooked_lock = threading.Lock()


def cooked_log():
    try:
        with open(os.path.join(APP_DATA, "cooked.json")) as fh:
            return json.load(fh)
    except Exception:
        return {}


def mark_cooked(slug, note=""):
    with _cooked_lock:
        log = cooked_log()
        entry = log.get(slug, {"count": 0, "notes": []})
        entry["count"] = entry.get("count", 0) + 1
        entry["last"] = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                      time.gmtime())
        if note:
            entry.setdefault("notes", []).append(
                {"at": entry["last"], "text": note[:500]})
        log[slug] = entry
        os.makedirs(APP_DATA, exist_ok=True)
        tmp = os.path.join(APP_DATA, "cooked." + os.uname().nodename + ".tmp")
        with open(tmp, "w") as fh:
            json.dump(log, fh)
        os.replace(tmp, os.path.join(APP_DATA, "cooked.json"))
        return entry


def cooked_map():
    return {slug: e.get("last", "") for slug, e in cooked_log().items()}


# ---------------------------------------------------------------- pairing

def pair_twins(cards, field):
    """Pair names that sit on exactly the same recipes.

    ayam and chicken each tag the same 274 recipes, so they
    are one chip with two labels. A name with no exact twin
    stays a single chip. Creator names stay single.
    """
    sets = {}
    for card in cards:
        for name in card.get(field, []):
            sets.setdefault(name, set()).add(card["slug"])
    by_set = {}
    for name, slugs in sets.items():
        by_set.setdefault(frozenset(slugs), []).append(name)
    out = []
    used = set()
    for slugs, names in by_set.items():
        names = sorted(names)
        # Pair one Indonesian name with one English name.
        id_names = [n for n in names if lang_of(n) == "id"]
        en_names = [n for n in names if lang_of(n) == "en"]
        while id_names and en_names:
            a, b = id_names.pop(0), en_names.pop(0)
            out.append({"id_label": a, "en_label": b,
                        "values": [a, b], "count": len(slugs)})
            used.update([a, b])
        for name in id_names + en_names:
            if name in used:
                continue
            lang = lang_of(name)
            out.append({
                "id_label": name if lang == "id" else "",
                "en_label": name if lang == "en" else "",
                "values": [name], "count": len(slugs)})
            used.add(name)
    out.sort(key=lambda x: (-x["count"],
                            (x["id_label"] or x["en_label"]).lower()))
    return out


def ingredient_options(cards, foods):
    counts = {}
    for slug, names in foods.items():
        for name in set(names):
            counts[name] = counts.get(name, 0) + 1
    out = []
    for name, count in counts.items():
        if count < 3:
            continue
        # Food names hold both languages: "ayam (chicken)".
        m = re.match(r"^(.*?)\s*\((.*?)\)\s*$", name)
        if m:
            id_label, en_label = m.group(1).strip(), m.group(2).strip()
        else:
            lang = lang_of(name)
            id_label = name if lang == "id" else ""
            en_label = name if lang == "en" else ""
        out.append({"id_label": id_label, "en_label": en_label,
                    "values": [name], "count": count})
    out.sort(key=lambda x: (-x["count"],
                            (x["id_label"] or x["en_label"]).lower()))
    return out[:300]


# ---------------------------------------------------------------- search

def _haystacks(card, foods):
    return {
        "title": card["title"].lower(),
        "tags": " ".join(card["tags"] + card["categories"]).lower(),
        "foods": " ".join(foods).lower(),
        "tools": " ".join(card["tools"]).lower(),
        "desc": card["description"].lower(),
    }


_WEIGHTS = {"title": 5, "tags": 4, "foods": 3, "tools": 2, "desc": 1}


def search_cards(cards, foods_map, query):
    tokens = [t for t in re.split(r"[^a-z0-9]+", query.lower()) if t]
    if not tokens:
        return [(0, c) for c in cards]
    scored = []
    for card in cards:
        hay = _haystacks(card, foods_map.get(card["slug"], []))
        score = 0
        matched = True
        for token in tokens:
            best = 0
            for field, text in hay.items():
                if token in text:
                    best = max(best, _WEIGHTS[field])
            if best == 0 and len(token) >= 4:
                # Typo tolerance, same spirit as Reader search.
                words = set(re.split(r"[^a-z0-9]+",
                                     " ".join(hay.values())))
                for word in words:
                    if abs(len(word) - len(token)) <= 2 and \
                            difflib.SequenceMatcher(
                                None, token, word).ratio() >= 0.82:
                        best = 1
                        break
            if best == 0:
                matched = False
                break
            score += best
        if matched:
            scored.append((score, card))
    scored.sort(key=lambda x: (-x[0], x[1]["title"].lower()))
    return scored


def fridge_cards(cards, foods_map, wanted):
    """Recipes using the picked ingredients, most matches first."""
    wanted = [w.lower() for w in wanted if w.strip()]
    out = []
    for card in cards:
        foods = [f.lower() for f in foods_map.get(card["slug"], [])]
        have, missing = [], []
        for want in wanted:
            if any(want in food for food in foods):
                have.append(want)
            else:
                missing.append(want)
        if have:
            out.append((len(have), missing, card))
    out.sort(key=lambda x: (-x[0], x[2]["title"].lower()))
    return out


# ---------------------------------------------------------------- tokens

_token_lock = threading.Lock()


def _tokens():
    try:
        with open(os.path.join(APP_DATA, "tokens.json")) as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save_tokens(tokens):
    os.makedirs(APP_DATA, exist_ok=True)
    tmp = os.path.join(APP_DATA, "tokens." + os.uname().nodename + ".tmp")
    with open(tmp, "w") as fh:
        json.dump(tokens, fh)
    os.replace(tmp, os.path.join(APP_DATA, "tokens.json"))


def _token_hash(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


# ---------------------------------------------------------------- shopping

_list_lock = threading.Lock()
_list_id = {"value": ""}


def shopping_list_id():
    with _list_lock:
        if _list_id["value"]:
            return _list_id["value"]
    page = mealie("GET", "/households/shopping/lists?perPage=50")
    items = page.get("items", [])
    chosen = None
    for item in items:
        if (item.get("name") or "").lower() == "shopping list":
            chosen = item
            break
    if chosen is None and items:
        chosen = items[0]
    if chosen is None:
        chosen = mealie("POST", "/households/shopping/lists",
                        {"name": "Shopping List"})
    with _list_lock:
        _list_id["value"] = chosen.get("id", "")
    return _list_id["value"]


def shopping_payload():
    lid = shopping_list_id()
    data = mealie("GET", "/households/shopping/lists/" + lid)
    items = []
    for item in data.get("listItems") or []:
        food = (item.get("food") or {}).get("name") or ""
        unit = (item.get("unit") or {}).get("name") or ""
        items.append({
            "id": item.get("id", ""),
            "display": item.get("display") or item.get("note") or food,
            "note": item.get("note") or "",
            "food": food,
            "unit": unit,
            "quantity": item.get("quantity") or 0,
            "checked": bool(item.get("checked")),
            "label": (item.get("label") or {}).get("name") or "",
            "position": item.get("position") or 0,
        })
    items.sort(key=lambda x: (x["checked"], x["position"],
                              x["display"].lower()))
    return {"list_id": lid, "name": data.get("name", "Shopping List"),
            "items": items}


# ---------------------------------------------------------------- meal plan

def plan_payload(start, days=7):
    import datetime
    start_date = datetime.date.fromisoformat(start)
    end_date = start_date + datetime.timedelta(days=days - 1)
    page = mealie(
        "GET", "/households/mealplans?start_date=%s&end_date=%s"
               "&perPage=100" % (start_date.isoformat(),
                                 end_date.isoformat()))
    ensure_index()
    by_id = {}
    entries = []
    for entry in page.get("items", []):
        recipe = entry.get("recipe") or {}
        slug = recipe.get("slug", "")
        card = _index["by_slug"].get(slug)
        entries.append({
            "id": entry.get("id"),
            "date": entry.get("date", ""),
            "entry_type": entry.get("entryType", "dinner"),
            "title": entry.get("title") or recipe.get("name") or "",
            "slug": slug,
            "has_image": bool(card and card["has_image"]),
        })
    entries.sort(key=lambda x: (x["date"], x["entry_type"]))
    return {"start": start_date.isoformat(), "entries": entries}


# ---------------------------------------------------------------- detail

def detail_payload(slug):
    item = mealie("GET", "/recipes/" + urllib.parse.quote(slug))
    favourites = favourite_slugs()
    cooked = cooked_map()
    card = card_of(item, favourites, cooked)
    ingredients = []
    for ing in item.get("recipeIngredient") or []:
        ingredients.append({
            "quantity": ing.get("quantity") or 0,
            "unit": (ing.get("unit") or {}).get("name") or "",
            "food": (ing.get("food") or {}).get("name") or "",
            "note": ing.get("note") or "",
            "display": ing.get("display") or "",
            "title": ing.get("title") or "",
        })
    steps = []
    for step in item.get("recipeInstructions") or []:
        text = (step.get("text") or "").strip()
        if text:
            steps.append({"title": step.get("title") or "",
                          "text": text})
    notes = [{"title": n.get("title") or "", "text": n.get("text") or ""}
             for n in item.get("notes") or []]
    card.update({"ingredients": ingredients, "steps": steps,
                 "notes": notes})
    return card


# ---------------------------------------------------------------- handler

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 1_000_000:
            return {}
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return {}

    def app_user(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        with _token_lock:
            return _tokens().get(_token_hash(auth[7:].strip()))

    def do_HEAD(self):
        self.route()

    def do_GET(self):
        self.route()

    def do_POST(self):
        self.route()

    def do_DELETE(self):
        self.route()

    def route(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)

        def one(key, default=""):
            return (query.get(key, [default])[0] or default).strip()

        try:
            if path == "/health":
                return self.send_json({"ok": True, "version": VERSION,
                                       "recipes": len(_index["cards"])})
            if path == "/api/app-update" and self.command in ("GET", "HEAD"):
                try:
                    with open(os.path.join(UPDATE_DIR,
                                           "manifest.json")) as fh:
                        return self.send_json(json.load(fh))
                except Exception:
                    return self.send_json({"error": "no update"}, 404)
            if path == "/api/app-update/download" and \
                    self.command in ("GET", "HEAD"):
                return self.update_download()
            if path == "/api/app/login" and self.command == "POST":
                return self.login()
            if not path.startswith("/api/app/"):
                return self.send_json({"error": "not found"}, 404)
            rec = self.app_user()
            if not rec:
                return self.send_json({"error": "sign in again"}, 401)
            return self.app_route(path, one)
        except MealieError as e:
            code = 404 if e.status == 404 else 502
            return self.send_json({"error": "recipes server problem"},
                                  code)
        except Exception:
            return self.send_json({"error": "try again"}, 500)

    def update_download(self):
        try:
            with open(os.path.join(UPDATE_DIR, "manifest.json")) as fh:
                manifest = json.load(fh)
        except Exception:
            return self.send_json({"error": "no update"}, 404)
        name = os.path.basename(manifest.get("apk_file") or "")
        fpath = os.path.join(UPDATE_DIR, name)
        if not name or not os.path.isfile(fpath):
            return self.send_json({"error": "no update"}, 404)
        size = os.path.getsize(fpath)
        start, end = 0, size - 1
        range_header = self.headers.get("Range", "")
        m = re.match(r"bytes=(\d*)-(\d*)", range_header or "")
        status = 200
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.end_headers()
                return
            status = 206
        self.send_response(status)
        self.send_header("Content-Type",
                         "application/vnd.android.package-archive")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if status == 206:
            self.send_header("Content-Range",
                             "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(fpath, "rb") as fh:
            fh.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def login(self):
        data = self.read_json()
        user = str(data.get("username", "")).strip()
        password = str(data.get("password", ""))
        device = str(data.get("device_name", ""))[:80]
        if not user or not password or not SERVICE_SECRET:
            return self.send_json({"error": "bad login"}, 401)
        req = urllib.request.Request(
            AUTH_URL + "/internal/verify-password",
            data=json.dumps({"username": user,
                             "password": password}).encode(),
            headers={"Content-Type": "application/json",
                     "X-Service-Secret": SERVICE_SECRET,
                     "X-Forwarded-For":
                         self.headers.get("CF-Connecting-IP", "")})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                ok = json.load(resp).get("ok")
        except urllib.error.HTTPError as e:
            return self.send_json({"error": "bad login"},
                                  429 if e.code == 429 else 401)
        except Exception:
            return self.send_json({"error": "try again"}, 502)
        if not ok:
            return self.send_json({"error": "bad login"}, 401)
        tok = secrets.token_urlsafe(32)
        with _token_lock:
            tokens = _tokens()
            tokens[_token_hash(tok)] = {
                "user": user, "device": device,
                "created": int(time.time()),
                "last_used": int(time.time())}
            _save_tokens(tokens)
        return self.send_json({"token": tok, "username": user})

    def app_route(self, path, one):
        method = self.command
        if path == "/api/app/me" and method == "GET":
            rec = self.app_user() or {}
            return self.send_json({"username": rec.get("user", ""),
                                   "device": rec.get("device", "")})
        if path == "/api/app/logout" and method == "POST":
            auth = self.headers.get("Authorization", "")
            with _token_lock:
                tokens = _tokens()
                tokens.pop(_token_hash(auth[7:].strip()), None)
                _save_tokens(tokens)
            return self.send_json({"ok": True})

        ensure_index()
        favourites = favourite_slugs()
        cooked = cooked_map()
        cards = []
        for card in _index["cards"]:
            fresh = dict(card)
            fresh["favourite"] = card["slug"] in favourites
            fresh["last_cooked"] = cooked.get(card["slug"], "")
            cards.append(fresh)
        by_slug = {c["slug"]: c for c in cards}

        if path == "/api/app/home" and method == "GET":
            favs = [c for c in cards if c["favourite"]]
            recent = cards[:30]
            pool = cards[:]
            random.shuffle(pool)
            again = [c for c in cards if c["last_cooked"]]
            again.sort(key=lambda c: c["last_cooked"], reverse=True)
            return self.send_json({
                "total": len(cards),
                "rows": {"favourites": favs[:30], "recent": recent,
                         "random": pool[:30],
                         "cook_again": again[:30]}})

        if path == "/api/app/filters" and method == "GET":
            return self.send_json({
                "tags": pair_twins(cards, "tags"),
                "categories": pair_twins(cards, "categories"),
                "tools": pair_twins(cards, "tools"),
                "ingredients": ingredient_options(cards,
                                                  _index["foods"]),
                "total": len(cards)})

        if path == "/api/app/recipes" and method == "GET":
            return self.recipes_list(cards, one)

        m = re.match(r"^/api/app/recipes/([^/]+)$", path)
        if m and method == "GET":
            return self.send_json(
                detail_payload(urllib.parse.unquote(m.group(1))))

        m = re.match(r"^/api/app/recipes/([^/]+)/favourite$", path)
        if m and method == "POST":
            slug = urllib.parse.unquote(m.group(1))
            want = bool(self.read_json().get("favourite"))
            uid = mealie_user_id()
            if want:
                mealie("POST", "/users/%s/favorites/%s" % (uid, slug))
            else:
                mealie("DELETE", "/users/%s/favorites/%s" % (uid, slug))
            favourite_slugs(force=True)
            return self.send_json({"ok": True, "favourite": want})

        m = re.match(r"^/api/app/recipes/([^/]+)/cooked$", path)
        if m and method == "POST":
            slug = urllib.parse.unquote(m.group(1))
            note = str(self.read_json().get("note", ""))
            entry = mark_cooked(slug, note)
            return self.send_json({"ok": True, "count": entry["count"],
                                   "last_cooked": entry["last"]})

        m = re.match(r"^/api/app/img/([^/]+)$", path)
        if m and method in ("GET", "HEAD"):
            return self.image(urllib.parse.unquote(m.group(1)))

        if path == "/api/app/shopping" and method == "GET":
            return self.send_json(shopping_payload())
        if path == "/api/app/shopping/add-recipe" and method == "POST":
            data = self.read_json()
            slug = str(data.get("slug", ""))
            scale = float(data.get("scale") or 1)
            return self.send_json(self.add_recipe_to_list(slug, scale))
        if path == "/api/app/shopping/item" and method == "POST":
            note = str(self.read_json().get("note", "")).strip()
            if not note:
                return self.send_json({"error": "empty"}, 400)
            mealie("POST", "/households/shopping/items",
                   {"shoppingListId": shopping_list_id(),
                    "note": note[:200], "quantity": 1})
            return self.send_json(shopping_payload())
        m = re.match(r"^/api/app/shopping/item/([^/]+)/checked$", path)
        if m and method == "POST":
            item_id = m.group(1)
            want = bool(self.read_json().get("checked"))
            current = None
            for item in mealie(
                    "GET", "/households/shopping/lists/" +
                    shopping_list_id()).get("listItems") or []:
                if item.get("id") == item_id:
                    current = item
                    break
            if current is None:
                return self.send_json({"error": "not found"}, 404)
            current["checked"] = want
            mealie("PUT", "/households/shopping/items/" + item_id,
                   current)
            return self.send_json(shopping_payload())
        m = re.match(r"^/api/app/shopping/item/([^/]+)$", path)
        if m and method == "DELETE":
            mealie("DELETE", "/households/shopping/items/" + m.group(1))
            return self.send_json(shopping_payload())
        if path == "/api/app/shopping/clear-checked" and method == "POST":
            data = mealie("GET", "/households/shopping/lists/" +
                          shopping_list_id())
            for item in data.get("listItems") or []:
                if item.get("checked"):
                    mealie("DELETE", "/households/shopping/items/" +
                           item["id"])
            return self.send_json(shopping_payload())

        if path == "/api/app/plan" and method == "GET":
            start = one("start") or time.strftime("%Y-%m-%d")
            return self.send_json(plan_payload(start))
        if path == "/api/app/plan" and method == "POST":
            data = self.read_json()
            return self.send_json(self.plan_add(data, by_slug))
        m = re.match(r"^/api/app/plan/(\d+)$", path)
        if m and method == "DELETE":
            mealie("DELETE", "/households/mealplans/" + m.group(1))
            return self.send_json({"ok": True})
        if path == "/api/app/plan/shuffle" and method == "POST":
            data = self.read_json()
            favs = [c for c in cards if c["favourite"]]
            pool = favs if len(favs) >= 3 else cards
            pick = random.choice(pool) if pool else None
            if not pick:
                return self.send_json({"error": "no recipes"}, 404)
            data["slug"] = pick["slug"]
            return self.send_json(self.plan_add(data, by_slug))
        if path == "/api/app/plan/shopping" and method == "POST":
            start = str(self.read_json().get("start") or
                        time.strftime("%Y-%m-%d"))
            plan = plan_payload(start)
            added = 0
            for entry in plan["entries"]:
                if entry["slug"]:
                    self.add_recipe_to_list(entry["slug"], 1)
                    added += 1
            payload = shopping_payload()
            payload["recipes_added"] = added
            return self.send_json(payload)
        if path == "/api/app/plan/copy-last-week" and method == "POST":
            import datetime
            start = str(self.read_json().get("start") or
                        time.strftime("%Y-%m-%d"))
            start_date = datetime.date.fromisoformat(start)
            last = plan_payload(
                (start_date - datetime.timedelta(days=7)).isoformat())
            copied = 0
            for entry in last["entries"]:
                if not entry["slug"]:
                    continue
                old = datetime.date.fromisoformat(entry["date"])
                new = old + datetime.timedelta(days=7)
                self.plan_add({"date": new.isoformat(),
                               "entry_type": entry["entry_type"],
                               "slug": entry["slug"]}, by_slug)
                copied += 1
            payload = plan_payload(start)
            payload["copied"] = copied
            return self.send_json(payload)

        if path == "/api/app/import" and method == "POST":
            return self.import_url()

        return self.send_json({"error": "not found"}, 404)

    def recipes_list(self, cards, one):
        query = one("q")
        tag = one("tag")
        category = one("category")
        tool = one("tool")
        ingredient = one("ingredient")
        fridge = [w for w in one("fridge").split(",") if w.strip()]
        max_minutes = one("max_minutes")
        favourites_only = one("favourites") in ("1", "true")
        sort = one("sort", "match")
        page = max(1, int(one("page", "1") or 1))
        per_page = min(120, max(1, int(one("per_page", "60") or 60)))

        missing_map = {}
        if fridge:
            ranked = fridge_cards(cards, _index["foods"], fridge)
            result = []
            for _have, missing, card in ranked:
                fresh = dict(card)
                fresh["missing"] = missing
                result.append(fresh)
        elif query:
            result = [c for _s, c in
                      search_cards(cards, _index["foods"], query)]
        else:
            result = list(cards)

        def has_value(card, field, value):
            return value.lower() in [v.lower() for v in card[field]]

        if tag:
            wanted = [w.strip() for w in tag.split("|") if w.strip()]
            result = [c for c in result
                      if any(has_value(c, "tags", w) for w in wanted)]
        if category:
            wanted = [w.strip() for w in category.split("|") if w.strip()]
            result = [c for c in result if any(
                has_value(c, "categories", w) for w in wanted)]
        if tool:
            wanted = [w.strip() for w in tool.split("|") if w.strip()]
            result = [c for c in result
                      if any(has_value(c, "tools", w) for w in wanted)]
        if ingredient:
            wanted = [w.strip().lower()
                      for w in ingredient.split("|") if w.strip()]
            result = [c for c in result if any(
                w in food.lower()
                for food in _index["foods"].get(c["slug"], [])
                for w in wanted)]
        if favourites_only:
            result = [c for c in result if c["favourite"]]
        if max_minutes:
            limit = int(max_minutes)
            result = [c for c in result
                      if c["minutes"] is not None
                      and c["minutes"] <= limit]
        if sort == "fastest":
            result.sort(key=lambda c: (c["minutes"] is None,
                                       c["minutes"] or 9999,
                                       c["title"].lower()))
        elif sort == "newest":
            result.sort(key=lambda c: c["added_at"], reverse=True)
        elif sort == "az":
            result.sort(key=lambda c: c["title"].lower())
        total = len(result)
        start = (page - 1) * per_page
        return self.send_json({
            "items": result[start:start + per_page],
            "page": page, "pages": max(1, (total + per_page - 1)
                                       // per_page),
            "total": total})

    def add_recipe_to_list(self, slug, scale):
        detail = mealie("GET", "/recipes/" +
                        urllib.parse.quote(slug))
        lid = shopping_list_id()
        added = 0
        for ing in detail.get("recipeIngredient") or []:
            food = ing.get("food") or {}
            unit = ing.get("unit") or {}
            quantity = (ing.get("quantity") or 0) * scale
            note = ing.get("note") or ""
            if not food.get("id") and not note and not ing.get("display"):
                continue
            body = {"shoppingListId": lid,
                    "quantity": quantity if quantity else 1,
                    "note": note or ("" if food.get("id")
                                     else ing.get("display") or "")}
            if food.get("id"):
                body["foodId"] = food["id"]
            if unit.get("id"):
                body["unitId"] = unit["id"]
            mealie("POST", "/households/shopping/items", body)
            added += 1
        payload = shopping_payload()
        payload["items_added"] = added
        return payload

    def plan_add(self, data, by_slug):
        slug = str(data.get("slug", ""))
        date = str(data.get("date", ""))
        entry_type = str(data.get("entry_type", "dinner"))
        if entry_type not in ("breakfast", "lunch", "dinner", "side",
                              "snack", "drink", "dessert"):
            entry_type = "dinner"
        recipe_id = None
        title = str(data.get("title", ""))
        if slug:
            detail = mealie("GET", "/recipes/" +
                            urllib.parse.quote(slug))
            recipe_id = detail.get("id")
            title = title or detail.get("name") or ""
        created = mealie("POST", "/households/mealplans", {
            "date": date, "entryType": entry_type,
            "recipeId": recipe_id, "title": title, "text": ""})
        return {"id": created.get("id"), "date": date,
                "entry_type": entry_type, "title": title, "slug": slug,
                "has_image": bool(by_slug.get(slug, {})
                                  .get("has_image"))}

    def image(self, slug):
        # Mealie serves recipe images under /api/media/recipes/<id>/.
        # The id is not in the index card, so resolve it live and
        # cache the mapping in memory.
        recipe_id = _image_ids.get(slug)
        if not recipe_id:
            detail = mealie("GET", "/recipes/" +
                            urllib.parse.quote(slug))
            recipe_id = detail.get("id", "")
            if recipe_id:
                _image_ids[slug] = recipe_id
        if not recipe_id:
            return self.send_json({"error": "no image"}, 404)
        last_error = None
        for name in ("original.webp", "min-original.webp",
                     "tiny-original.webp"):
            try:
                body, ctype = mealie_raw(
                    "/api/media/recipes/%s/images/%s"
                    % (recipe_id, name))
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control",
                                 "private, max-age=86400")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
                return
            except Exception as e:
                last_error = e
        return self.send_json({"error": "no image"}, 404)

    def import_url(self):
        url = str(self.read_json().get("url", "")).strip()
        if not re.match(r"^https?://", url):
            return self.send_json({"error": "bad link"}, 400)
        # Same link twice saves once. The index knows source URLs.
        ensure_index()
        for card in _index["cards"]:
            if card.get("source_url") == url:
                return self.send_json({
                    "ok": True, "link_only": False,
                    "slug": card["slug"], "title": card["title"],
                    "already_saved": True})
        try:
            slug = mealie("POST", "/recipes/create/url",
                          {"url": url}, timeout=90)
            if isinstance(slug, str) and slug:
                detail = detail_payload(slug)
                threading.Thread(target=build_index,
                                 daemon=True).start()
                return self.send_json({
                    "ok": True, "link_only": False, "slug": slug,
                    "title": detail["title"]})
        except MealieError:
            pass
        # Honest fallback: save the link itself as a recipe.
        # Never silence, never a fake recipe.
        host = urllib.parse.urlparse(url).netloc
        words = re.sub(r"[^a-zA-Z0-9 ]", " ",
                       urllib.parse.urlparse(url).path).strip()
        name = (words.title()[:80] or host or "Saved link")
        try:
            slug = mealie("POST", "/recipes", {"name": name})
            if isinstance(slug, str) and slug:
                mealie("PATCH", "/recipes/" + slug,
                       {"orgURL": url,
                        "description": "Saved link. The recipe text "
                                       "could not be read."})
                threading.Thread(target=build_index,
                                 daemon=True).start()
                return self.send_json({
                    "ok": True, "link_only": True, "slug": slug,
                    "title": name})
        except MealieError:
            pass
        return self.send_json({"error": "could not save"}, 502)


_image_ids = {}


def main():
    os.makedirs(APP_DATA, exist_ok=True)
    load_index_cache()
    threading.Thread(target=build_index, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("recipes-bridge %s on %d, %d cached recipes"
          % (VERSION, PORT, len(_index["cards"])), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
