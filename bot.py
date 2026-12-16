#!/usr/bin/env python3
"""Bot de avisos: nuevas PS5 en willhaben.at -> mensaje de Telegram."""
import html
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

import requests

# ---------------- Configuración (se puede cambiar con variables de entorno) ----
KEYWORD = os.getenv("KEYWORD", "Playstation 5")
PRICE_MIN = int(os.getenv("PRICE_MIN", "300"))
PRICE_MAX = int(os.getenv("PRICE_MAX", "600"))
ROWS = int(os.getenv("ROWS", "100"))
# Un anuncio con ID menor al máximo ya visto solo se avisa si se publicó
# hace menos de estos minutos (si willhaben informa la fecha).
MAX_AGE_MIN = int(os.getenv("MAX_AGE_MIN", "60"))
# Palabras que descartan un anuncio (separadas por coma)
EXCLUDE_WORDS = [
    w.strip().lower()
    for w in os.getenv(
        "EXCLUDE_WORDS", "defekt,kaputt,bastler,ersatzteil,ersatzteile,suche"
    ).split(",")
    if w.strip()
]
# El título debe mencionar PS5 / Playstation 5
REQUIRE_RE = re.compile(r"ps\s*-?\s*5|playstation\s*-?\s*5", re.I)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

BASE_URL = "https://www.willhaben.at/iad/kaufen-und-verkaufen/marktplatz"
STATE_FILE = Path(__file__).with_name("seen.json")
MAX_SEEN = 2000
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-AT,de;q=0.9,en;q=0.8",
}


def to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


# ---------------- Estado ----------------
def load_state():
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    data.setdefault("initialized", False)
    data.setdefault("seen", [])
    data.setdefault("error_notified", False)
    if data.get("max_id") is None and data["seen"]:
        # Migración desde la versión anterior: el ID más alto ya visto
        data["max_id"] = max(to_int(x) for x in data["seen"])
    return data


def save_state(state):
    state["seen"] = state["seen"][-MAX_SEEN:]
    STATE_FILE.write_text(json.dumps(state, indent=1), encoding="utf-8")


# ---------------- Telegram ----------------
def send_telegram(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Faltan TELEGRAM_TOKEN / TELEGRAM_CHAT_ID", file=sys.stderr)
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            data={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "false",
            },
            timeout=20,
        )
        if r.status_code != 200:
            print(f"Telegram error {r.status_code}: {r.text}", file=sys.stderr)
            return False
        return True
    except requests.RequestException as e:
        print(f"Telegram error: {e}", file=sys.stderr)
        return False


# ---------------- willhaben ----------------
def search_url():
    params = {
        "keyword": KEYWORD,
        "PRICE_FROM": PRICE_MIN,
        "PRICE_TO": PRICE_MAX,
        "rows": ROWS,
        "sort": 1,  # más nuevos primero
    }
    return f"{BASE_URL}?{urlencode(params)}"


def parse_published(raw):
    """Devuelve la fecha de publicación en segundos epoch, o None."""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    if v > 1e11:  # milisegundos
        v /= 1000
    return v


def parse_ads(page_html):
    m = re.search(
        r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page_html, re.S
    )
    if not m:
        raise RuntimeError("No se encontró __NEXT_DATA__ (¿bloqueo o cambio de web?)")
    data = json.loads(m.group(1))
    try:
        summaries = data["props"]["pageProps"]["searchResult"][
            "advertSummaryList"
        ]["advertSummary"]
    except KeyError as e:
        raise RuntimeError(f"Estructura JSON inesperada, falta {e}")

    ads = []
    for ad in summaries:
        attrs = {}
        for a in ad.get("attributes", {}).get("attribute", []):
            vals = a.get("values") or []
            attrs[a.get("name")] = vals[0] if vals else ""
        ad_id = str(ad.get("id", "")).strip()
        if not ad_id:
            continue
        price = None
        raw_price = attrs.get("PRICE") or attrs.get("PRICE/AMOUNT") or ""
        digits = re.sub(r"[^\d.,]", "", str(raw_price)).replace(",", ".")
        try:
            price = float(digits)
        except ValueError:
            pass
        seo = attrs.get("SEO_URL", "")
        url = (
            f"https://www.willhaben.at/iad/{seo.lstrip('/')}"
            if seo
            else f"https://www.willhaben.at/iad/object?adId={ad_id}"
        )
        ads.append(
            {
                "id": ad_id,
                "title": (ad.get("description") or attrs.get("HEADING") or "").strip(),
                "price": price,
                "location": attrs.get("LOCATION", ""),
                "url": url,
                "published": parse_published(attrs.get("PUBLISHED")),
            }
        )
    return ads


def fetch_ads():
    r = requests.get(search_url(), headers=HEADERS, timeout=30)
    r.raise_for_status()
    return parse_ads(r.text)


def is_fresh(ad, start_max_id):
    """True si el anuncio es realmente nuevo y no uno viejo que reapareció
    (porque otro se vendió, bajó de precio, se renovó, etc.)."""
    if start_max_id is None:
        return True
    if to_int(ad["id"]) > start_max_id:
        return True
    if ad["published"] and time.time() - ad["published"] <= MAX_AGE_MIN * 60:
        return True
    return False


def is_relevant(ad):
    title = ad["title"].lower()
    if not REQUIRE_RE.search(title):
        return False
    for w in EXCLUDE_WORDS:
        if re.search(r"\b" + re.escape(w) + r"\b", title):
            return False
    if ad["price"] is not None and not (PRICE_MIN <= ad["price"] <= PRICE_MAX):
        return False
    return True


def format_message(ad):
    price = f"{ad['price']:.0f} €" if ad["price"] is not None else "precio no indicado"
    lines = [
        "🎮 <b>Nueva PS5 en willhaben</b>",
        html.escape(ad["title"]),
        f"💶 {price}",
    ]
    if ad["location"]:
        lines.append(f"📍 {html.escape(ad['location'])}")
    lines.append(f"🔗 {ad['url']}")
    return "\n".join(lines)


# ---------------- Main ----------------
def main():
    state = load_state()
    seen = set(state["seen"])

    try:
        ads = fetch_ads()
    except Exception as e:  # noqa: BLE001
        print(f"Error consultando willhaben: {e}", file=sys.stderr)
        if not state["error_notified"]:
            if send_telegram(f"⚠️ El bot de willhaben falló: {html.escape(str(e))}"):
                state["error_notified"] = True
        save_state(state)
        return 0
    state["error_notified"] = False

    new_ads = [a for a in ads if a["id"] not in seen]
    print(f"{len(ads)} anuncios leídos, {len(new_ads)} no vistos antes")

    if not state["initialized"]:
        # Primera ejecución: memorizar lo que ya existe sin avisar
        state["seen"].extend(a["id"] for a in new_ads)
        state["max_id"] = max((to_int(a["id"]) for a in ads), default=0)
        state["initialized"] = True
        send_telegram(
            f"✅ Bot activado. Vigilando «{html.escape(KEYWORD)}» "
            f"({PRICE_MIN}-{PRICE_MAX} €). Ya existen {len(new_ads)} anuncios; "
            "te avisaré solo de los nuevos."
        )
        save_state(state)
        return 0

    start_max_id = state.get("max_id")
    new_max_id = start_max_id or 0
    frozen = False  # si falla un envío, no se avanza max_id para reintentar

    # Del más antiguo al más nuevo (por ID)
    for ad in sorted(new_ads, key=lambda a: to_int(a["id"])):
        if not is_fresh(ad, start_max_id):
            print(f"Ignorado (anuncio antiguo que reapareció): {ad['id']} {ad['title']}")
            state["seen"].append(ad["id"])
            continue
        if is_relevant(ad):
            if not send_telegram(format_message(ad)):
                frozen = True
                continue  # no se marca como visto: se reintenta en la próxima
            time.sleep(0.5)
        state["seen"].append(ad["id"])
        if not frozen:
            new_max_id = max(new_max_id, to_int(ad["id"]))

    state["max_id"] = new_max_id
    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
