"""
Registro interno de visitas al perfil público (/p/<codigo>) con alertas en Telegram.
No guarda IPs crudas: usa hash diario con sal (igual que app/portfolio.py) y sólo
conserva la ubicación aproximada (ciudad/provincia/país; en Mendoza, el departamento).
Para ubicarla consulta la IP en ip-api.com y, si es de Mendoza, también en db-ip.com.
"""
import ipaddress
import json
import logging
import re
import threading
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple
from urllib.parse import urlparse

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import departamentos_mendoza, models, portfolio, telegram_api
from app.database import SessionLocal
from app.scheduler import _ahora_argentina

logger = logging.getLogger(__name__)

VENTANA_REPETIDA = 30 * 60  # 30 minutos para no duplicar recargas
_GEO_TTL = 6 * 3600  # cache de geolocalización en memoria (6 horas)

_vistos: Dict[str, float] = {}
_vistos_lock = threading.Lock()
_geo_cache: Dict[str, Tuple[float, Optional[str], Optional[str]]] = {}
_geo_lock = threading.Lock()

_PAISES = {
    "AR": "Argentina",
    "UY": "Uruguay",
    "CL": "Chile",
    "BR": "Brasil",
    "PY": "Paraguay",
    "BO": "Bolivia",
    "PE": "Perú",
    "EC": "Ecuador",
    "CO": "Colombia",
    "VE": "Venezuela",
    "MX": "México",
    "ES": "España",
    "US": "Estados Unidos",
    "CA": "Canadá",
    "IT": "Italia",
    "FR": "Francia",
    "DE": "Alemania",
    "GB": "Reino Unido",
    "PT": "Portugal",
}

_PROPIOS = (
    "matidevs.site",
    "www.matidevs.site",
    "app.matidevs.site",
    "quepuedocursar.matidevs.site",
    "localhost",
    "127.0.0.1",
)


def _bandera(codigo: Optional[str]) -> str:
    if not codigo or not re.fullmatch(r"[A-Z]{2}", codigo):
        return "🌍"
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in codigo)


def formatear_ubicacion(pais: Optional[str], ciudad: Optional[str] = None) -> str:
    pais_ok = pais if (pais and re.fullmatch(r"[A-Z]{2}", pais) and pais not in ("XX", "T1")) else None
    if ciudad and pais_ok:
        return f"{ciudad} ({pais_ok})"
    if ciudad:
        return ciudad
    if pais_ok:
        return _PAISES.get(pais_ok, pais_ok)
    return "Ubicación desconocida"


def _armar_ciudad(ciudad: Optional[str], region: Optional[str]) -> Optional[str]:
    c = (ciudad or "").strip()
    r = (region or "").strip()
    if departamentos_mendoza.es_mendoza(r):
        return departamentos_mendoza.describir(c)[:120]
    if c and r and c.lower() != r.lower():
        return f"{c}, {r}"[:120]
    return (c or r or None)[:120] if (c or r) else None


def _es_ip_publica(ip: str) -> bool:
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip.strip())
        return addr.is_global
    except ValueError:
        return False


def _pedir_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "QuePuedoCursar/1.0"})
    with urllib.request.urlopen(req, timeout=3.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _localidad_mendoza(ip: str) -> Optional[str]:
    """Localidad según db-ip.com, que distingue los departamentos del Gran Mendoza
    (ip-api suele decir sólo «Mendoza»). Devuelve None si falla o si no coincide en la
    provincia: con datos móviles a veces la ubica en Buenos Aires."""
    try:
        data = _pedir_json(f"https://api.db-ip.com/v2/free/{urllib.parse.quote(ip)}")
        if data.get("countryCode") == "AR" and departamentos_mendoza.es_mendoza(data.get("stateProv")):
            return (data.get("city") or "").strip() or None
    except Exception:
        logger.debug("db-ip no respondió para una visita pública")
    return None


def _resolver_ubicacion(
    ip: str,
    pais_header: Optional[str],
    ciudad_header: Optional[str],
    region_header: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    pais = (pais_header or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", pais) or pais in ("XX", "T1"):
        pais = None

    ciudad, region = ciudad_header, region_header
    if not _es_ip_publica(ip):
        return pais, _armar_ciudad(ciudad, region)

    ip = ip.strip()
    ahora = time.monotonic()
    with _geo_lock:
        cached = _geo_cache.get(ip)
        if cached and ahora - cached[0] < _GEO_TTL:
            return cached[1] or pais, cached[2]

    geo_pais = pais
    if not _armar_ciudad(ciudad, region):
        try:
            data = _pedir_json(
                f"http://ip-api.com/json/{urllib.parse.quote(ip)}"
                "?fields=status,countryCode,regionName,city&lang=es"
            )
            if data.get("status") == "success":
                cc = (data.get("countryCode") or "").strip().upper()
                if re.fullmatch(r"[A-Z]{2}", cc):
                    geo_pais = cc
                ciudad, region = data.get("city"), data.get("regionName")
        except Exception:
            logger.debug("No se pudo geolocalizar IP para visita pública")

    if geo_pais in (None, "AR") and departamentos_mendoza.es_mendoza(region):
        ciudad = _localidad_mendoza(ip) or ciudad
    geo_ciudad = _armar_ciudad(ciudad, region)

    with _geo_lock:
        if len(_geo_cache) > 1000:
            for k in [k for k, v in _geo_cache.items() if ahora - v[0] > _GEO_TTL]:
                del _geo_cache[k]
        _geo_cache[ip] = (ahora, geo_pais, geo_ciudad)

    return geo_pais, geo_ciudad


def detectar_origen(user_agent: str, referer: str) -> str:
    ua = user_agent or ""
    if re.search(r"Instagram", ua, re.IGNORECASE):
        return "Instagram"
    if re.search(r"FBAN|FBAV|FB_IAB", ua, re.IGNORECASE):
        return "Facebook"
    if re.search(r"TikTok|BytedanceWebview|musical_ly", ua, re.IGNORECASE):
        return "TikTok"
    if re.search(r"LinkedInApp", ua, re.IGNORECASE):
        return "LinkedIn"
    if re.search(r"Twitter", ua, re.IGNORECASE):
        return "X / Twitter"
    if re.search(r"WhatsApp", ua, re.IGNORECASE):
        return "WhatsApp"

    if referer:
        host = (urlparse(referer.strip()).hostname or "").lower()
        for prefijo in ("www.", "m.", "l."):
            if host.startswith(prefijo):
                host = host[len(prefijo):]
        if host and host not in _PROPIOS:
            if "instagram" in host:
                return "Instagram"
            if "facebook" in host or host == "fb.com":
                return "Facebook"
            if host in ("t.co", "twitter.com", "x.com"):
                return "X / Twitter"
            if "linkedin" in host or host == "lnkd.in":
                return "LinkedIn"
            if "tiktok" in host:
                return "TikTok"
            if "whatsapp" in host or host == "wa.me":
                return "WhatsApp"
            return host[:60]

    return "Directo"


def _es_repetida(clave: str, ahora: float) -> bool:
    with _vistos_lock:
        if len(_vistos) > 5000:
            for k in [k for k, t in _vistos.items() if ahora - t > VENTANA_REPETIDA]:
                del _vistos[k]
        previo = _vistos.get(clave)
        if previo is not None and ahora - previo < VENTANA_REPETIDA:
            return True
        _vistos[clave] = ahora
        return False


def registrar_y_notificar(
    db: Session,
    usuario: models.Usuario,
    codigo: str,
    ip: str,
    user_agent: str,
    referer: str,
    pais: Optional[str],
    ciudad: Optional[str] = None,
    region: Optional[str] = None,
) -> bool:
    """Agenda en segundo plano el registro (con ciudad) y la alerta en Telegram.
    Devuelve False si era un bot o recarga reciente."""
    ua = (user_agent or "")[:400]
    if portfolio.es_bot(ua):
        return False

    hoy = _ahora_argentina().date()
    visitante = portfolio.hash_visitante(ip or "", ua, hoy)
    if _es_repetida(f"{codigo}:{visitante}", time.monotonic()):
        return False

    origen = detectar_origen(ua, referer or "")
    disp = portfolio.dispositivo(ua)
    usuario_id = usuario.id
    nombre_mostrar = usuario.perfil_publico_nombre or usuario.apodo

    def _procesar():
        pais_res, ciudad_res = _resolver_ubicacion(ip or "", pais, ciudad, region)
        sesion = SessionLocal()
        try:
            sesion.add(
                models.PerfilPublicoVisita(
                    usuario_id=usuario_id,
                    codigo=codigo,
                    creado=datetime.utcnow(),
                    dia=hoy,
                    visitante=visitante,
                    origen=origen,
                    pais=pais_res,
                    ciudad=ciudad_res,
                    dispositivo=disp,
                )
            )
            sesion.commit()

            V = models.PerfilPublicoVisita
            total_visitas = sesion.query(func.count(V.id)).filter(V.usuario_id == usuario_id).scalar() or 0
            total_personas = (
                sesion.query(V.dia, V.visitante)
                .filter(V.usuario_id == usuario_id)
                .distinct()
                .count()
            )
        except Exception:
            logger.exception("No se pudo guardar visita del perfil público")
            return
        finally:
            sesion.close()

        ubicacion_txt = formatear_ubicacion(pais_res, ciudad_res)
        disp_txt = "Móvil" if disp == "movil" else "Escritorio"
        alerta = (
            f"Nueva visita a tu progreso ({nombre_mostrar})\n"
            f"Ubicación aprox.: {ubicacion_txt}\n"
            f"Origen: {origen} · {disp_txt}\n"
            f"Total: {total_visitas} visitas · {total_personas} personas"
        )
        if telegram_api.esta_configurado():
            botones = [[(f"Ver visitas ({total_personas})", "cmd:visitasprogreso")]]
            telegram_api.enviar_mensaje(alerta, botones=botones)

    threading.Thread(target=_procesar, daemon=True).start()
    return True


def texto_visitas(db: Session) -> str:
    V = models.PerfilPublicoVisita
    hoy = _ahora_argentina().date()
    hace_7 = hoy - timedelta(days=6)

    def _contar(desde=None):
        q_v = db.query(func.count(V.id))
        q_p = db.query(V.dia, V.visitante).distinct()
        if desde:
            q_v = q_v.filter(V.dia >= desde)
            q_p = q_p.filter(V.dia >= desde)
        return (q_v.scalar() or 0), q_p.count()

    v_hoy, p_hoy = _contar(hoy)
    v_7, p_7 = _contar(hace_7)
    v_tot, p_tot = _contar(None)

    if v_tot == 0:
        return (
            "Visitas a tu progreso público\n"
            "────────────────────────\n"
            "Sin visitas registradas todavía."
        )

    todas = db.query(V).order_by(V.creado.desc()).all()
    top_origenes = Counter(r.origen or "Directo" for r in todas).most_common(5)
    top_ubicaciones = Counter(formatear_ubicacion(r.pais, r.ciudad) for r in todas).most_common(6)

    desfase = _ahora_argentina() - datetime.utcnow()
    ultimas = todas[:20]

    lineas = [
        "Visitas a tu progreso público",
        "────────────────────────",
        f"Hoy: {v_hoy} visitas ({p_hoy} personas)",
        f"Últimos 7 días: {v_7} visitas ({p_7} personas)",
        f"Total: {v_tot} visitas ({p_tot} personas)",
        "",
        "Orígenes:",
    ]
    for orig, cant in top_origenes:
        lineas.append(f"- {orig}: {cant}")

    lineas.append("")
    lineas.append("Ubicaciones:")
    for u_txt, cant in top_ubicaciones:
        lineas.append(f"- {u_txt}: {cant}")

    lineas.append("")
    lineas.append(f"Últimas {len(ultimas)} visitas:")
    for r in ultimas:
        fecha_ar = (r.creado + desfase).strftime("%d/%m %H:%M")
        disp_txt = "Móvil" if r.dispositivo == "movil" else "Escritorio"
        lineas.append(f"- {fecha_ar} | {formatear_ubicacion(r.pais, r.ciudad)} | {r.origen} | {disp_txt}")

    return "\n".join(lineas)
