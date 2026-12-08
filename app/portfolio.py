"""
Estadísticas del portfolio (https://matidevs.site).

La página manda una "visita" al cargar (POST /api/portfolio/visita, ver
app/routers/portfolio.py). Las estadísticas no se publican en ningún lado:
el dueño las ve sólo en el bot de Telegram con /portfolio.

Privacidad: no se guardan IPs ni se usan cookies. Cada visita lleva un hash
de IP + navegador + día con una sal secreta, que alcanza para contar
visitantes únicos por día pero no permite reconocer a nadie de un día a otro.
"""
import hashlib
import re
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional
from urllib.parse import urlparse

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import config, models
from app.scheduler import _ahora_argentina

# Una misma persona recargando la página no suma: se cuenta una visita por
# visitante y página cada este intervalo.
VENTANA_REPETIDA = 30 * 60

_BOT_UA = re.compile(
    r"bot|crawl|spider|slurp|preview|facebookexternalhit|whatsapp|telegram|discord|skype|"
    r"curl|wget|python|httpx|go-http|java/|headless|lighthouse|pagespeed|vercel|uptime|monitor",
    re.IGNORECASE,
)
_MOVIL_UA = re.compile(r"mobi|android|iphone|ipad|ipod", re.IGNORECASE)
_PROPIOS = ("matidevs.site", "www.matidevs.site")
_DIAS_CORTOS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]

_vistos: Dict[str, float] = {}
_vistos_lock = threading.Lock()


def _sal() -> str:
    return config.PORTFOLIO_SAL or config.TELEGRAM_BOT_TOKEN or "sin-sal"


def es_bot(user_agent: str) -> bool:
    return not user_agent or bool(_BOT_UA.search(user_agent))


def dispositivo(user_agent: str) -> str:
    return "movil" if _MOVIL_UA.search(user_agent or "") else "escritorio"


def limpiar_referente(referente: str) -> Optional[str]:
    """'https://www.linkedin.com/feed/?x=1' -> 'linkedin.com'. None si entró directo o desde el propio sitio."""
    if not referente:
        return None
    host = (urlparse(referente.strip()).hostname or "").lower()
    if not host or host in _PROPIOS:
        return None
    for prefijo in ("www.", "m.", "l."):  # www.linkedin.com, m.facebook.com, l.instagram.com
        if host.startswith(prefijo):
            host = host[len(prefijo):]
    return host[:120]


def limpiar_ruta(ruta: str) -> str:
    ruta = (ruta or "/").split("?")[0].split("#")[0].strip() or "/"
    if not ruta.startswith("/"):
        ruta = "/" + ruta
    return ruta[:120]


def hash_visitante(ip: str, user_agent: str, dia: date) -> str:
    base = f"{dia.isoformat()}|{ip}|{user_agent}|{_sal()}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:32]


def _repetida(clave: str, ahora: float) -> bool:
    with _vistos_lock:
        if len(_vistos) > 5000:  # limpieza simple para que no crezca sin límite
            for k in [k for k, t in _vistos.items() if ahora - t > VENTANA_REPETIDA]:
                del _vistos[k]
        previo = _vistos.get(clave)
        if previo is not None and ahora - previo < VENTANA_REPETIDA:
            return True
        _vistos[clave] = ahora
        return False


def registrar_visita(db: Session, ip: str, user_agent: str, ruta: str, referente: str,
                     pais: Optional[str]) -> bool:
    """Guarda la visita. Devuelve False si se descartó (bot o recarga)."""
    user_agent = (user_agent or "")[:400]
    if es_bot(user_agent):
        return False
    hoy = _ahora_argentina().date()
    visitante = hash_visitante(ip or "", user_agent, hoy)
    ruta = limpiar_ruta(ruta)
    if _repetida(visitante + ruta, time.monotonic()):
        return False
    pais = (pais or "").strip().upper()
    db.add(models.PortfolioVisita(
        creado=datetime.utcnow(),
        dia=hoy,
        visitante=visitante,
        ruta=ruta,
        referente=limpiar_referente(referente),
        pais=pais if re.fullmatch(r"[A-Z]{2}", pais) and pais not in ("XX", "T1") else None,
        dispositivo=dispositivo(user_agent),
    ))
    db.commit()
    return True


# ─── Estadísticas (para el bot) ───────────────────────────────────────────────

def _totales(db: Session, desde: Optional[date]) -> dict:
    V = models.PortfolioVisita
    q = db.query(func.count(V.id))
    v = db.query(V.dia, V.visitante).distinct()
    if desde:
        q = q.filter(V.dia >= desde)
        v = v.filter(V.dia >= desde)
    return {"visitas": q.scalar() or 0, "visitantes": v.count()}


def _top(valores: List[Optional[str]], n: int, vacio: str) -> List[tuple]:
    return [(k or vacio, c) for k, c in Counter(valores).most_common(n)]


def estadisticas(db: Session) -> dict:
    hoy = _ahora_argentina().date()
    V = models.PortfolioVisita
    hace_7 = hoy - timedelta(days=6)
    hace_30 = hoy - timedelta(days=29)

    por_dia = {hace_7 + timedelta(days=i): (0, 0) for i in range(7)}
    for dia, visitas, visitantes in (
        db.query(V.dia, func.count(V.id), func.count(func.distinct(V.visitante)))
        .filter(V.dia >= hace_7).group_by(V.dia).all()
    ):
        if dia in por_dia:
            por_dia[dia] = (visitas, visitantes)

    recientes = db.query(V).filter(V.dia >= hace_30).all()
    desfase = _ahora_argentina() - datetime.utcnow()
    return {
        "hoy": _totales(db, hoy),
        "semana": _totales(db, hace_7),
        "mes": _totales(db, hace_30),
        "siempre": _totales(db, None),
        "por_dia": sorted(por_dia.items()),
        "referentes": _top([r.referente for r in recientes], 5, "Directo"),
        "paises": _top([r.pais for r in recientes], 5, "Desconocido"),
        "paginas": _top([r.ruta for r in recientes], 5, "/"),
        "dispositivos": Counter(r.dispositivo for r in recientes),
        "ultimas": [
            ((u.creado + desfase).strftime("%d/%m %H:%M"), u.referente or "directo", u.pais or "—", u.dispositivo)
            for u in db.query(V).order_by(V.creado.desc()).limit(5).all()
        ],
    }


def _barra(valor: int, maximo: int, ancho: int = 10) -> str:
    if maximo <= 0 or valor <= 0:
        return ""
    return "▇" * max(1, round(valor * ancho / maximo))


def texto_estadisticas(db: Session) -> str:
    e = estadisticas(db)
    lineas = [
        "🌐 Portfolio — matidevs.site",
        "────────────────────────",
        f"Hoy: {e['hoy']['visitas']} visitas · {e['hoy']['visitantes']} personas",
        f"7 días: {e['semana']['visitas']} visitas · {e['semana']['visitantes']} visitantes",
        f"30 días: {e['mes']['visitas']} visitas · {e['mes']['visitantes']} visitantes",
        f"Desde el inicio: {e['siempre']['visitas']} visitas",
    ]
    if not e["siempre"]["visitas"]:
        lineas += ["", "Todavía no entró nadie."]
        return "\n".join(lineas)

    maximo = max(v for _, (v, _) in e["por_dia"])
    lineas += ["", "📅 Últimos 7 días"]
    for dia, (visitas, personas) in e["por_dia"]:
        lineas.append(f"{_DIAS_CORTOS[dia.weekday()]} {dia.strftime('%d/%m')}  {visitas:>3} {_barra(visitas, maximo)}")

    def bloque(titulo: str, filas: List[tuple]) -> None:
        if filas:
            lineas.extend(["", titulo] + [f"• {nombre}: {c}" for nombre, c in filas])

    bloque("🔗 De dónde llegan (30 días)", e["referentes"])
    bloque("🌎 Países (30 días)", e["paises"])
    bloque("📄 Páginas (30 días)", e["paginas"])
    d = e["dispositivos"]
    if d:
        lineas += ["", f"📱 Celular: {d.get('movil', 0)} · 💻 Computadora: {d.get('escritorio', 0)}"]
    lineas += ["", "🕒 Últimas visitas"] + [f"• {h} · {ref} · {pais} · {disp}" for h, ref, pais, disp in e["ultimas"]]
    lineas += ["", "Visitantes = personas distintas por día (sin cookies; no se guardan IPs)."]
    return "\n".join(lineas)
