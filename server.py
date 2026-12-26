#!/usr/bin/env python3
"""Servidor del dashboard de trading.

Sirve site/, guarda los escenarios en DATA_DIR/escenarios.json y junta
noticias cripto de varios feeds RSS en /api/noticias.
Solo usa la librería estándar de Python.
"""
import email.utils
import html
import json
import os
import re
import tempfile
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "80"))
SITE = os.environ.get("SITE_DIR", "/opt/interes/site")
DATA_DIR = os.environ.get("DATA_DIR", "/var/lib/interes")
DATA = os.path.join(DATA_DIR, "escenarios.json")
MAX_BYTES = 2 * 1024 * 1024
API = "/api/escenarios"

# ---------------------------------------------------------------------------
# Noticias: el servidor descarga los feeds (el navegador no puede por CORS)
# y los guarda en memoria NEWS_TTL segundos para no saturar a los medios.
# ---------------------------------------------------------------------------
NEWS_API = "/api/noticias"
NEWS_TTL = 60
NEWS_MAX = 300
NEWS_GUARDA = 48 * 3600  # si un medio falla, sus últimas noticias se conservan este tiempo
# CoinDesk rechaza a ratos a los servidores: se le pide menos seguido y, si falla, se usa su feed de respaldo
CADA = {"CoinDesk": 600}
RESPALDO = {"CoinDesk": "https://feeds.feedburner.com/CoinDesk"}
RESPALDO_MAX_DIAS = 3  # un respaldo sin noticias recientes no sirve
# Cada sección es un tab. Si un feed deja de responder, se cambia aquí.
SECCIONES = {
    "cripto": [
        ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
        ("Cointelegraph", "https://cointelegraph.com/rss"),
        ("The Block", "https://www.theblock.co/rss.xml"),
        ("Decrypt", "https://decrypt.co/feed"),
        ("Bitcoin Magazine", "https://bitcoinmagazine.com/.rss/full/"),
    ],
    "mundo": [
        ("Fed", "https://www.federalreserve.gov/feeds/press_all.xml"),
        ("BCE", "https://www.ecb.europa.eu/rss/press.html"),
        ("CNBC", "https://www.cnbc.com/id/100003114/device/rss/rss.html"),
        ("CNBC", "https://www.cnbc.com/id/20910258/device/rss/rss.html"),
        ("CNBC", "https://www.cnbc.com/id/100727362/device/rss/rss.html"),
        ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
        ("Financial Times", "https://www.ft.com/rss/home/international"),
        ("NYT", "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml"),
        ("BBC", "https://feeds.bbci.co.uk/news/business/rss.xml"),
        ("BBC", "https://feeds.bbci.co.uk/news/world/rss.xml"),
        ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
    ],
}
# Fuentes oficiales: siempre cuentan como banco central. Solo son "alto impacto"
# si tratan de política monetaria (no avisos administrativos o sanciones a bancos).
OFICIALES = {"Fed", "BCE"}
_OFICIAL_ALTO = re.compile(r"fomc|monetary policy|interest rates?|policy rates?|minutes|press conference|projections|powell|lagarde|governing council|beige book", re.I)

# Temas y palabras clave (en inglés, como vienen los titulares).
# Peso 3 = suele mover el mercado el mismo día; 2 = relevante; 1 = contexto.
TEMAS = {
    "Bancos centrales": [
        (3, r"\bfed\b|\bfomc\b|powell|federal reserve|rate (cut|hike)|interest rates?|\becb\b|lagarde|bank of japan|\bboj\b|\bueda\b|bank of england|\bboe\b|central bank|quantitative|balance sheet"),
        (2, r"\bbasis points?\b|\bdovish|\bhawkish|monetary policy|banxico|\bpboc\b"),
    ],
    "Macro": [
        (3, r"\bcpi\b|inflation|payrolls?|jobs report|unemployment|\bgdp\b|recession|\bpce\b|treasury yields?|bond yields?|10-year"),
        (2, r"\bpmi\b|retail sales|jobless claims|consumer (confidence|sentiment)|housing starts|deficit|debt ceiling|credit rating|downgrade"),
    ],
    "Geopolítica": [
        (3, r"\bwar\b|invasion|missile|airstrike|sanctions?|nuclear|ceasefire|military|(?<!heart )(?<!panic )\battack"),
        (2, r"ukraine|russia|putin|china|chinese|beijing|taiwan|xi jinping|iran|israel|gaza|north korea|middle east|\bnato\b|red sea|strait of hormuz"),
    ],
    "Política": [
        (3, r"tariffs?|trade war|trade deal|executive order|government shutdown|white house"),
        (2, r"\btrump\b|congress|senate|\belections?\b|treasury secretary|bessent|regulation|\bsec\b|antitrust"),
    ],
    "Negocios": [
        (3, r"earnings|guidance|bankruptcy|default|layoffs|merger|acquisition|takeover|\bipo\b"),
        (2, r"nvidia|\bapple\b|microsoft|tesla|amazon|alphabet|google|\bmeta\b|openai|jpmorgan|goldman|blackrock|wall street|s&p 500|nasdaq|dow jones|stocks?|market rally|sell-?off"),
    ],
    "Energía y metales": [
        (3, r"\boil\b|crude|\bopec\b|\bgold\b|\bsilver\b"),
        (2, r"natural gas|\bbrent\b|\bwti\b|copper|commodit|precious metals?"),
    ],
    "Cripto": [
        (2, r"bitcoin|crypto|stablecoin|ethereum|\betf\b"),
    ],
}
# Noticias cripto: aquí "bitcoin" sale en todo, así que el peso 3 pide un hecho (un hackeo grande, un movimiento fuerte), no solo un nombre.
_ATAQUE = r"\b(hack(s|ed|ers?|ing)?|exploit(s|ed)?|stolen|stole|steals?|thefts?|drain(s|ed)?|breach(es|ed)?)\b"
_GRANDE = r"(\bbillion\b|\$\d{3,}(\.\d+)?\s?(m|million)\b|\b(binance|coinbase|kraken|okx|bybit|bitfinex|tether|circle|ledger|metamask|lido|aave|uniswap)\b)"
_MONEDA = r"\b(bitcoin|btc|ether|ethereum|eth|crypto market)\b"
_AUTORIDAD = r"\b(sec|cftc|treasury|congress|senate|house|white house|supreme court|judge|trump|doj)\b"
TEMAS_CRIPTO = {
    "Seguridad": [(3, rf"^(?!.*(\brecover|data breach))(?=.*{_ATAQUE})(?=.*{_GRANDE})"), (2, _ATAQUE + r"|ponzi|scams?\b|phishing|rug pull")],
    "Precio": [
        (3, rf"(?=.*{_MONEDA})(?=.*\b(crash(es|ed)?|plunges?|plummets?|tumbles?|slumps?|surges?|soars?|(all-time|record) (high|low)|taps|breaks|falls? below|drops? below|tops)\b)|\bliquidations?\b|\bliquidated\b"),
        (2, rf"(?=.*{_MONEDA})(?=.*\b(rally|rall(ies|ying)|gains|jumps?|slides?|falls?|drops?|nears?|near|holds?|climbs?|rebounds?|bottom)\b)|\bwhales?\b|satoshi"),
    ],
    "ETF": [(3, r"(?=.*\b(bitcoin|btc|ether|ethereum|eth|spot)\b)(?=.*\betfs?\b)(?=.*\b(inflows?|outflows?|draws?|shed|lose|bleed|approv(es|ed|al)|rejects?|record)\b)"), (2, r"\betfs?\b")],
    "Regulación": [
        (3, rf"(?=.*{_AUTORIDAD})(?=.*\b(approv(es|ed)|finaliz(es|ed)|sues?|charges|bans?|pass(es|ed)|confirms|rejects|blocks|vetoes|signs)\b)|\bexecutive order\b"),
        (2, r"\b(sec|cftc|occ|doj|fca|mica|lawmakers?|senate|congress|court|judge|lawsuit|sues|sanction(s|ed)?|prosecutors)\b|regulat|genius act|clarity act|stablecoin rules|signs law|\bbans?\b|crackdown|china.*mining"),
    ],
    "Macro": [
        (3, r"\bfed\b|\bfomc\b|powell|rate (cuts?|hikes?)|interest rates?|\bcpi\b|inflation|payrolls?|jobs report|tariffs?|trade (war|truce|deal)|recession"),
        (2, r"\btrump\b|global tensions|\bwar\b|treasury|\bstocks\b"),
    ],
    "Empresas": [
        (3, r"bankruptcy|insolven|(halts?|pauses?|suspends?|freezes?) withdrawals|depegs?\b|loses (its )?peg"),
        (2, r"\b(strategy|microstrategy|saylor|binance|coinbase|kraken|tether|circle|blackrock|bitmine|galaxy digital|grayscale|robinhood|bitgo)\b|acquisition|merger|shut down"),
    ],
    "Tecnología": [(2, r"quantum|hard fork|\bupgrades?\b|validators?|mainnet|outage")],
}
# Recuentos, listas y guías: no son noticia del momento
_RESUMEN = re.compile(r"^the year in|year in data|a year of|of the year|^morning minute|here.s what happened|^how to|\btop \d+|\b\d+ (of the )?(biggest|best|standout|unsettling|charts)|best[- ]performing|most[- ]hyped|roundup|^the best|biggest (crypto )?stories", re.I)


def _compila(temas):
    return {t: [(w, re.compile(rx, re.I)) for w, rx in reglas] for t, reglas in temas.items()}


_TEMAS_RE = _compila(TEMAS)
_CRIPTO_RE = _compila(TEMAS_CRIPTO)
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
_news = {}  # sección -> {"t": epoch, "data": dict}
_feeds = {}  # url -> {"t": último intento, "ok": última vez que respondió, "items": [...], "error": str|None}
_news_lock = threading.Lock()


def _clasificar_cripto(item):
    """Alto solo si el hecho está en el titular; si solo se menciona en el resumen, queda en medio."""
    temas, score = [], 0
    for tema, reglas in _CRIPTO_RE.items():
        peso = max((w for w, rx in reglas if rx.search(item["titulo"])), default=0)
        if peso:
            temas.append(tema)
        elif any(w == 3 and rx.search(item["resumen"]) for w, rx in reglas):
            peso = 2
            temas.append(tema)
        score = max(score, peso)
    if _RESUMEN.search(item["titulo"]):
        score = 0
    item["temas"] = temas
    item["impacto"] = "alto" if score >= 3 else ("medio" if score else "bajo")
    return item


def _clasificar(item):
    """Agrega temas e impacto. Alto = tiene una palabra de peso 3; juntar varias relevantes no la vuelve alta."""
    texto = item["titulo"] + " " + item["resumen"]
    temas, score = [], 0
    for tema, reglas in _TEMAS_RE.items():
        peso = max((w for w, rx in reglas if rx.search(texto)), default=0)
        if peso:
            temas.append(tema)
            score = max(score, peso)
    if item["fuente"] in OFICIALES:
        score = 3 if _OFICIAL_ALTO.search(texto) else 1
        temas = ["Bancos centrales"] + [t for t in temas if t != "Bancos centrales"]
    item["temas"] = temas
    item["impacto"] = "alto" if score >= 3 else ("medio" if score >= 1 else "bajo")
    return item


def _local(tag):
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _fecha(texto):
    """Fecha RSS (RFC 822) o Atom (ISO 8601) -> milisegundos epoch, o None."""
    texto = (texto or "").strip()
    if not texto:
        return None
    try:
        d = email.utils.parsedate_to_datetime(texto)
    except (TypeError, ValueError, IndexError):
        try:
            d = datetime.fromisoformat(texto.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp() * 1000)


def _limpio(texto, n=240):
    texto = re.sub(r"<[^>]+>", " ", texto or "")
    texto = re.sub(r"\s+", " ", html.unescape(texto)).strip()
    return texto if len(texto) <= n else texto[: n - 1].rsplit(" ", 1)[0] + "…"


def _parsear(fuente, raw):
    root = ET.fromstring(raw)
    out = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        d = {"fuente": fuente, "titulo": "", "link": "", "fecha": None, "resumen": ""}
        for c in el:
            n = _local(c.tag)
            if n == "title":
                d["titulo"] = _limpio(c.text, 300)
            elif n == "link":
                href = c.get("href")
                if href and c.get("rel", "alternate") == "alternate":
                    d["link"] = href.strip()
                elif not href and c.text:
                    d["link"] = c.text.strip()
            elif n in ("pubdate", "published", "updated", "date") and d["fecha"] is None:
                d["fecha"] = _fecha(c.text)
            elif n in ("description", "summary") and not d["resumen"]:
                d["resumen"] = _limpio(c.text)
        if d["titulo"] and d["link"].startswith(("http://", "https://")):
            out.append(d)
    return out


def _pedir(fuente, url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"})
    with urllib.request.urlopen(req, timeout=10) as r:
        items = _parsear(fuente, r.read(5 * 1024 * 1024))
    if not items:
        raise ValueError("el feed llegó vacío")
    return items


def _pedir_respaldo(fuente):
    items = _pedir(fuente, RESPALDO[fuente])
    if max(i["fecha"] or 0 for i in items) < (time.time() - RESPALDO_MAX_DIAS * 86400) * 1000:
        raise ValueError("el respaldo no tiene noticias recientes")
    return items


def _bajar(fuente_url):
    """Actualiza un feed y regresa (fuente, su registro en _feeds)."""
    fuente, url = fuente_url
    f = _feeds.setdefault(url, {"t": 0, "ok": 0, "items": [], "error": None})
    ahora = time.time()
    if ahora - f["t"] < CADA.get(fuente, 0):
        return fuente, f
    f["t"] = ahora
    try:  # un medio caído no debe tumbar a los demás
        try:
            items = _pedir(fuente, url)
        except Exception as e:
            f["error"] = f"{type(e).__name__}: {e}"[:160]
            if fuente not in RESPALDO:
                raise
            items = _pedir_respaldo(fuente)
        f.update(items=items, ok=ahora, error=None)
    except Exception as e:
        f["error"] = f["error"] or f"{type(e).__name__}: {e}"[:160]
        if ahora - f["ok"] > NEWS_GUARDA:
            f["items"] = []
    return fuente, f


def noticias(seccion):
    feeds = SECCIONES.get(seccion)
    if feeds is None:
        return None
    with _news_lock:
        cache = _news.get(seccion)
        if cache and time.time() - cache["t"] < NEWS_TTL:
            return cache["data"]
        with ThreadPoolExecutor(max_workers=len(feeds)) as ex:
            resultados = list(ex.map(_bajar, feeds))
        vistos, todas, fuentes = set(), [], {}
        for fuente, r in resultados:
            f = fuentes.setdefault(fuente, {"nombre": fuente, "ok": False, "total": 0, "error": None, "ultimo": None})
            if r["error"] is None:
                f["ok"] = True
            else:
                f["error"] = r["error"]
            if r["ok"]:
                f["ultimo"] = max(f["ultimo"] or 0, int(r["ok"] * 1000))
            for it in r["items"]:
                if it["link"] not in vistos:
                    vistos.add(it["link"])
                    todas.append(_clasificar_cripto(it) if seccion == "cripto" else _clasificar(it))
                    f["total"] += 1
        for f in fuentes.values():
            if f["ok"]:
                f["error"] = None
        todas.sort(key=lambda x: x["fecha"] or 0, reverse=True)
        data = {"actualizado": int(time.time() * 1000), "seccion": seccion,
                "fuentes": list(fuentes.values()), "noticias": todas[:NEWS_MAX]}
        _news[seccion] = {"t": time.time(), "data": data}
        return data


def leer():
    try:
        with open(DATA, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def guardar(lista):
    os.makedirs(DATA_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(lista, f, ensure_ascii=False, indent=1)
        os.replace(tmp, DATA)  # escritura atómica: nunca queda un archivo a medias
    except BaseException:
        os.unlink(tmp)
        raise


class Handler(SimpleHTTPRequestHandler):
    def end_headers(self):
        # El navegador revalida siempre: al actualizar index.html se ve sin Ctrl+F5
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def list_directory(self, path):
        self.send_error(404)
        return None

    def _json(self, status, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _is_api(self):
        return self.path.split("?")[0].rstrip("/") == API

    def do_GET(self):
        if self._is_api():
            return self._json(200, leer())
        ruta, _, query = self.path.partition("?")
        if ruta.rstrip("/") == NEWS_API:
            params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
            data = noticias(params.get("seccion", "cripto"))
            return self._json(200, data) if data else self._json(404, {"error": "sección desconocida"})
        return super().do_GET()

    def do_PUT(self):
        if not self._is_api():
            return self._json(404, {"error": "no existe"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n < 0:
            return self._json(400, {"error": "Content-Length inválido"})
        if n > MAX_BYTES:
            return self._json(413, {"error": "demasiado grande"})
        try:
            lista = json.loads(self.rfile.read(n) or b"null")
        except ValueError:
            lista = None
        if not isinstance(lista, list):
            return self._json(400, {"error": "se esperaba una lista JSON"})
        guardar(lista)
        return self._json(200, {"ok": True, "total": len(lista)})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print(f"Dashboard en http://0.0.0.0:{PORT} — datos en {DATA}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), partial(Handler, directory=SITE)).serve_forever()
