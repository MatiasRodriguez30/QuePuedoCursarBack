"""
Bot de Telegram personal: responde comandos desde el celular del dueño con
datos de sus servicios, agrupados en /servicios (con botones): Qué Puedo
Cursar, el servidor de Minecraft y el POS Takana. Es también el ÚNICO lugar
donde se dan de alta los usuarios del POS.

Corre como un hilo en segundo plano dentro del mismo proceso de uvicorn
(arrancado en el startup de FastAPI, ver app/main.py), con long polling:
no necesita URL pública, túnel ni abrir puertos. Sin TELEGRAM_BOT_TOKEN y
TELEGRAM_CHAT_ID no arranca.

Seguridad: sólo se le hace caso al chat de TELEGRAM_CHAT_ID. Cualquier otro
mensaje se ignora sin responder (para que un desconocido no sepa ni que el
bot está vivo).
"""
import ipaddress
import json
import logging
import os
import re
import ssl
import subprocess
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from sqlalchemy import func

from app import config, models, notas_voz, portfolio, pos_ia, sistema_info, telegram_api, visitas_progreso
from app.database import DB_PATH, SessionLocal
from app.routers.consultas import _estados_map, _puede_cursar
from app.scheduler import _ahora_argentina, _formatear_texto, _segundos_hasta_proximo_envio, eventos_visibles
from app.ws_manager import manager

logger = logging.getLogger(__name__)

RAIZ = Path(__file__).resolve().parent.parent
ARRANQUE = time.time()
EDAD_MAXIMA_MENSAJE = 600  # un comando de hace más de 10 min ya no tiene sentido responderlo
DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]

LINEA = "────────────────────────"
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
         "septiembre", "octubre", "noviembre", "diciembre"]

AYUDA = (
    "❓ Ayuda — Todos los comandos\n"
    f"{LINEA}\n"
    "Lo más cómodo: /menu y navegás con botones.\n"
    "\n"
    "📅 Agenda\n"
    "  /agenda — Próximas fechas\n"
    "  /anotar <texto> — Anotar escribiendo\n"
    "  🎙️ O mandame una nota de voz (o un texto) con la fecha:\n"
    "  «el jueves a las 18 parcial de física». También corrige:\n"
    "  «el parcial se pasó al jueves», «cancelá el dentista».\n"
    "\n"
    "🎓 Facultad\n"
    "  /hoy · /manana — Agenda del día\n"
    "  /cursar — Materias que podés cursar ahora\n"
    "  /qpcestado — Estado de Qué Puedo Cursar\n"
    "  /campus · /vencimientos · /materias — Campus UTN\n"
    "  /arqui — Práctica de Arquitectura\n"
    "  /ingles · /inglesrepaso — Inglés y tarjetas del día\n"
    "\n"
    "🖥️ Homelab\n"
    "  /pc — Batería, temperatura, RAM, discos y Wi-Fi\n"
    "  /consumo — Consumo eléctrico\n"
    "  /panel — Panel web del servidor\n"
    "  /descargas — Gestor de descargas\n"
    "  /streaming — Streaming a la TV Box\n"
    "  /mc · /panelservidormc · /token — Minecraft\n"
    "\n"
    "💼 Trabajo\n"
    "  /pos — POS Takana · /posia — Asistente por voz o texto\n"
    "  /posalta · /posusuarios · /posestado · /posbusqueda\n"
    "  /portfolio · /portfolioadmin — matidevs.site\n"
    "\n"
    "🤖 Agentes IA\n"
    "  /agentes — Tablero agy\n"
    "  /tarea <repo>: <qué hacer> — Crear una tarea\n"
    "  /agy2 — Agente #2 en Docker\n"
    "  /artex — Pentest autónomo: dormir o despertar\n"
    "\n"
    "⚙️ General\n"
    "  /estado — Resumen de servicios y equipo\n"
    "  /cancelar — Cancela lo que esté pendiente"
)

# Secciones del menú principal: clave -> (icono, nombre, descripción, botones).
SECCIONES = {
    "facultad": ("🎓", "Facultad", "Cursada, campus y estudio", [
        ("📚 Qué Puedo Cursar", "cmd:qpc"), ("🏫 Campus UTN", "cmd:campus"),
        ("📝 Arquitectura", "cmd:arqui"), ("🇬🇧 Inglés", "cmd:ingles"),
    ]),
    "homelab": ("🖥️", "Homelab", "El servidor y sus servicios", [
        ("💻 Estado del equipo", "cmd:pc"), ("⚡ Consumo", "cmd:consumo"),
        ("🗂️ Panel web", "cmd:panel"), ("⬇️ Descargador", "cmd:descargas"),
        ("🎮 Streaming TV", "cmd:streaming"), ("⛏️ Minecraft", "cmd:mc"),
    ]),
    "trabajo": ("💼", "Trabajo", "Negocio y proyectos", [
        ("💳 POS Takana", "cmd:pos"), ("🌐 Portfolio", "cmd:portfolio"),
    ]),
    "ia": ("🤖", "Agentes IA", "Tareas automáticas con agy", [
        ("📋 Tablero de agentes", "cmd:agentes"), ("🚀 Agente #2 (Docker)", "cmd:agy2"),
        ("🛡️ ARTEX (pentest)", "cmd:artex"),
    ]),
}
# A qué sección vuelve cada pantalla con «⬅️».
SECCION_DE = {
    "qpc": "facultad", "campus": "facultad", "arqui": "facultad", "ingles": "facultad",
    "pc": "homelab", "consumo": "homelab", "panel": "homelab", "descargas": "homelab",
    "streaming": "homelab", "mc": "homelab",
    "pos": "trabajo", "portfolio": "trabajo",
    "agentes": "ia", "agy2": "ia", "artex": "ia",
}
# Lo que Telegram muestra al tocar «/» o el botón Menú.
COMANDOS_MENU = [
    ("menu", "🎛️ Menú principal"),
    ("agenda", "📅 Mis próximas fechas"),
    ("hoy", "🗓️ Agenda de hoy"),
    ("pc", "💻 Estado del servidor"),
    ("descargas", "⬇️ Gestor de descargas"),
    ("pos", "💳 POS Takana"),
    ("agentes", "🤖 Tablero de agentes"),
    ("ayuda", "❓ Todos los comandos"),
    ("cancelar", "✖️ Cancelar lo pendiente"),
]

# Filas de botones: (texto, dato). El dato vuelve en el callback_query al tocarlo.
Botones = List[List[Tuple[str, str]]]
Respuesta = Tuple[str, Optional[Botones]]

# Lo que el bot espera como próximo mensaje de texto, por chat: el nombre de un
# alta del POS ("pos_alta",), su contraseña ("pos_alta_clave", nombre, rol) o la
# contraseña nueva de un usuario ("pos_clave", nombre). En memoria: un reinicio
# corta lo que estaba a medio hacer y listo.
_esperando: Dict[str, Tuple[str, ...]] = {}
PASOS_CON_CONTRASENA = ("pos_alta_clave", "pos_clave")
USUARIO_POS = re.compile(r"[a-z0-9._-]{3,30}")  # la misma regla que valida el POS
FALTA_TOKEN_POS = "Falta POS_INTERNO_TOKEN en el .env del bot: sin eso no puedo tocar los usuarios del POS."
ROLES_POS = (
    ("admin", "Admin: todo, incluidos productos y precios"),
    ("vendedor", "Vendedor: cobrar y ver ventas"),
    ("invitado", "Invitado: sólo consultar precios"),
)


# ─── Datos ────────────────────────────────────────────────────────────────────

def _usuario_del_bot(db) -> Optional[models.Usuario]:
    email = config.TELEGRAM_USUARIO_EMAIL.strip().lower()
    if not email:
        return None
    return db.query(models.Usuario).filter(func.lower(models.Usuario.email) == email).first()


def _agenda(db, fecha, etiqueta: str) -> str:
    usuario = _usuario_del_bot(db)
    eventos = eventos_visibles(db, fecha, usuario.id if usuario else None)
    titulo = f"Agenda de {etiqueta} ({DIAS[fecha.weekday()]} {fecha.strftime('%d/%m')})"
    if not eventos:
        return titulo + "\nNo hay nada anotado."
    return _formatear_texto(eventos, titulo)


def _cursar(db) -> str:
    usuario = _usuario_del_bot(db)
    if usuario is None:
        return "No sé de qué cuenta hablás: falta configurar TELEGRAM_USUARIO_EMAIL en el .env de la tablet."
    estados = _estados_map(db, usuario.id)
    materias = [
        m for m in db.query(models.Materia).order_by(models.Materia.anio, models.Materia.nombre).all()
        if estados.get(m.id, models.EstadoEnum.NO_CURSADA) == models.EstadoEnum.NO_CURSADA
        and _puede_cursar(m, estados)
    ]
    if not materias:
        return "Ahora mismo no tenés materias habilitadas para cursar."
    lineas = ["Podés cursar ({}):".format(len(materias))]
    for m in materias[:40]:
        anio = f" — {m.anio}º año" if m.anio else ""
        lineas.append(f"• {m.nombre}{anio}")
    if len(materias) > 40:
        lineas.append(f"… y {len(materias) - 40} más (mirá la app).")
    return "\n".join(lineas)


def _proceso_vivo(archivo_pid: str) -> Optional[str]:
    """'activo' o 'NO responde' si existe ese .pid (modo tablet); None si no hay."""
    ruta = RAIZ / archivo_pid
    if not ruta.exists():
        return None
    try:
        os.kill(int(ruta.read_text().strip()), 0)
        return "activo"
    except Exception:
        return "NO responde"


def _probar_publico() -> str:
    """Pide el dominio público de la API: prueba de punta a punta (internet →
    Cloudflare → túnel → API), que es justo lo que ven los usuarios."""
    return _probar_url(config.API_PUBLICA_URL.rstrip("/") + "/health")


def _probar_url(url: str) -> str:
    inicio = time.time()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "QuePuedoCursar-bot/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            ms = int((time.time() - inicio) * 1000)
            return f"OK (HTTP {resp.status}, {ms} ms)" if resp.status == 200 else f"responde con HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return f"ERROR HTTP {e.code} (530 = túnel caído)"
    except Exception as e:
        return f"NO responde ({e.__class__.__name__})"


def _commit() -> str:
    try:
        return subprocess.check_output(
            ["git", "log", "-1", "--format=%h %s"], cwd=str(RAIZ), timeout=5, stderr=subprocess.DEVNULL
        ).decode("utf-8", errors="replace").strip()
    except Exception:
        return "n/d"


def _ultimo_deploy() -> str:
    """Última línea 'Redeploy completo' de deploy.out (su fecha va al inicio)."""
    try:
        lineas = (RAIZ / "deploy.out").read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
        for linea in reversed(lineas):
            if "Redeploy completo" in linea:
                return linea.split("]")[0].lstrip("[")
    except Exception:
        pass
    return "n/d"


def _servicios(db) -> str:
    lineas = [
        "📚 Servicios de Qué Puedo Cursar",
        "────────────────────────",
        f"• ⏱️ API: activa hace {sistema_info.duracion(time.time() - ARRANQUE)}",
    ]
    try:
        usuarios = db.query(func.count(models.Usuario.id)).scalar()
        try:
            tam = f", {os.path.getsize(str(DB_PATH)) / 1024 ** 2:.1f} MB"
        except Exception:
            tam = ""
        lineas.append(f"• Base de datos: OK ({usuarios} usuarios{tam})")
    except Exception as e:
        lineas.append(f"• Base de datos: ERROR ({e.__class__.__name__})")
    lineas.append(f"• Dominio público: {_probar_publico()}")
    tunel = _proceso_vivo(".cloudflared.pid")
    if tunel:
        lineas.append(f"• Túnel (cloudflared): {tunel}")
    lineas.append(f"• Recordatorio de las 21:00: programado, próximo en {sistema_info.duracion(_segundos_hasta_proximo_envio())}")
    lineas.append("• Mails (Resend): " + ("configurado" if config.RESEND_API_KEY else "SIN configurar"))
    lineas.append(f"• Conexiones en vivo: {len(manager.active_connections)} dispositivos, {len(manager.usuarios_en_linea())} usuarios")
    commit = _commit()
    if commit != "n/d":
        lineas.append(f"• Versión: {commit}")
    deploy = _ultimo_deploy()
    if deploy != "n/d":
        lineas.append(f"• Último deploy: {deploy}")
    return "\n".join(lineas)


# ─── Panel del servidor de Minecraft ──────────────────────────────────────────

def _llamar_panel(ruta: str, cuerpo: Optional[dict] = None, timeout: int = 6):
    """Habla con el panel del servidor de Minecraft (red de casa). Devuelve (código HTTP, JSON).

    El panel tiene un certificado autofirmado, así que no se valida; por eso solo se le habla a una IP privada
    (red de casa o Tailscale) y solo se le manda un nombre de usuario (el código llega por Telegram, no por acá).
    Levanta OSError/ValueError si no se puede.
    """
    partes = urllib.parse.urlsplit(config.PANEL_MC_URL)
    if not partes.hostname or not ipaddress.ip_address(partes.hostname).is_private:
        raise ValueError("PANEL_MC_URL tiene que ser una IP privada (red de casa)")
    contexto = ssl.create_default_context()
    contexto.check_hostname = False
    contexto.verify_mode = ssl.CERT_NONE
    datos = json.dumps(cuerpo).encode("utf-8") if cuerpo is not None else None
    req = urllib.request.Request(
        config.PANEL_MC_URL.rstrip("/") + ruta, data=datos, method="POST" if datos is not None else "GET",
        headers={"Content-Type": "application/json", "X-Panel": "1", "User-Agent": "QuePuedoCursar-bot/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=contexto) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def _probar_panel_mc() -> str:
    try:
        codigo, _ = _llamar_panel("/api/session", timeout=4)
        return "disponible" if codigo == 200 else f"responde con HTTP {codigo}"
    except Exception as e:
        return f"NO responde ({e.__class__.__name__})"


def _panel_mc() -> str:
    lineas = [
        "⛏️ Panel de administración del servidor de Minecraft",
        "────────────────────────",
        "Link: " + config.PANEL_MC_URL,
    ]
    if config.PANEL_MC_URL_TAILSCALE:
        lineas.append("Por Tailscale: " + config.PANEL_MC_URL_TAILSCALE)
    lineas += [
        f"Usuario: {config.PANEL_MC_USUARIO}",
        "Solo se abre desde la red de casa o por Tailscale (no está en internet). El navegador avisa por el certificado: aceptalo una vez.",
        "/token — te mando el código para entrar",
    ]
    return "\n".join(lineas)


def _token_panel() -> str:
    try:
        codigo, datos = _llamar_panel("/api/telegram/request", {"usuario": config.PANEL_MC_USUARIO})
    except Exception as e:
        logger.warning("Telegram: no se pudo pedir el código del panel (%s)", e.__class__.__name__)
        return "No pude hablar con el panel del servidor de Minecraft (¿está apagado o fuera de la red de casa?)."
    if codigo == 200:
        return (f"Pedí el código de acceso para {config.PANEL_MC_USUARIO}: te llega en otro mensaje y vence en 5 minutos. "
                "Escribilo en la pantalla de ingreso del panel (/panelservidormc tiene el link).")
    if codigo == 429:
        return "Pediste demasiados códigos seguidos. Esperá unos minutos y probá de nuevo."
    if codigo == 409:
        return "El panel todavía no tiene el acceso por Telegram configurado (scripts/panel-telegram.sh en el servidor)."
    return f"El panel respondió con un error (HTTP {codigo})."


def _equipo() -> str:
    lineas = [
        "💻 El equipo (Homelab)",
        "────────────────────────",
    ]
    b = sistema_info.bateria()
    lineas.append("• Batería: " + (sistema_info.describir_bateria(b) if b else "este equipo no tiene (o no se puede leer)"))
    t = sistema_info.temperatura_cpu()
    if t is not None:
        lineas.append(f"• Temperatura CPU: {t:.0f} °C" + (" (caliente)" if t >= 85 else ""))
    rpm = sistema_info.ventilador_rpm()
    if rpm is not None:
        lineas.append(f"• Ventilador: {rpm} rpm" + (" (parado)" if rpm == 0 else ""))
    c = sistema_info.carga()
    if c:
        lineas.append(f"• Carga: {c[0]:.2f} / {c[1]:.2f} / {c[2]:.2f} (1, 5 y 15 min; {os.cpu_count() or 1} núcleos)")
    m = sistema_info.memoria()
    if m:
        lineas.append(f"• RAM: {m[1]} MB libres de {m[0]} MB")
    for nombre, libre, total in sistema_info.discos([("Disco del sistema", "/"), ("Disco de datos", "/data")]):
        lineas.append(f"• {nombre}: {libre:.1f} GB libres de {total:.0f} GB")
    w = sistema_info.wifi()
    if w:
        lineas.append(f"• Wi-Fi ({w[0]}): {w[1]} dBm, señal {sistema_info.calidad_wifi(w[1])}")
    lineas.extend(sistema_info.describir_consumo())
    up = sistema_info.uptime_segundos()
    if up is not None:
        lineas.append(f"• Encendido hace: {sistema_info.duracion(up)}")
    return "\n".join(lineas)


# ─── POS Takana ───────────────────────────────────────────────────────────────

def _llamar_pos(metodo: str, ruta: str, cuerpo: Optional[dict] = None, timeout: int = 8):
    """Habla con las rutas internas del POS (mismo servidor). Devuelve (código HTTP, JSON).

    Sólo a una dirección local: el token interno nunca sale del equipo. Levanta
    OSError/ValueError si no se puede.
    """
    if urllib.parse.urlsplit(config.POS_API_URL).hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("POS_API_URL tiene que ser local (127.0.0.1)")
    req = urllib.request.Request(
        config.POS_API_URL.rstrip("/") + ruta, method=metodo,
        data=json.dumps(cuerpo).encode("utf-8") if cuerpo is not None else None,
        headers={"Content-Type": "application/json", "X-Interno-Token": config.POS_INTERNO_TOKEN,
                 "User-Agent": "QuePuedoCursar-bot/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def _pedir_pos(metodo: str, ruta: str, cuerpo: Optional[dict] = None, timeout: int = 8):
    """(datos, None) si salió bien, o (None, texto del error para el chat)."""
    if not config.POS_INTERNO_TOKEN:
        return None, FALTA_TOKEN_POS
    try:
        codigo, datos = _llamar_pos(metodo, ruta, cuerpo, timeout)
    except Exception as e:
        logger.warning("Telegram: no se pudo hablar con el POS (%s)", e.__class__.__name__)
        return None, "No pude hablar con el POS (¿está levantado el contenedor takanapos?)."
    if 200 <= codigo < 300:
        return datos, None
    if codigo in (400, 409) and isinstance(datos, dict) and datos.get("detail"):
        return None, str(datos["detail"])
    if codigo == 404 and ruta == "/api/interno/usuarios":
        return None, "El POS rechazó el token interno: revisá que POS_INTERNO_TOKEN sea igual al INTERNO_TOKEN del POS."
    if codigo == 404 and ruta.startswith("/api/interno/busqueda"):
        return None, "El POS no tiene la búsqueda por significado o rechazó el token interno."
    if codigo == 404 and (ruta.startswith("/api/interno/ai/") or ruta.startswith("/api/interno/productos/")):
        if isinstance(datos, dict) and datos.get("detail") and datos.get("detail") != "Not Found":
            return None, str(datos["detail"])
        return None, "El POS no tiene el asistente interno o rechazó el token interno."
    if codigo == 404:
        return None, "Ese usuario no existe."
    return None, f"El POS respondió con un error (HTTP {codigo})."


def _pos_estado() -> str:
    lineas = [
        "💳 POS Takana — Estado",
        "────────────────────────",
        "• Web: https://pos.matidevs.site",
        f"• API pública: {_probar_url(config.POS_PUBLICA_URL.rstrip('/') + '/api/salud')}",
    ]
    usuarios, error = _pedir_pos("GET", "/api/interno/usuarios")
    lineas.append(f"• Usuarios: {len(usuarios)}" if error is None else "• Usuarios: " + error)
    return "\n".join(lineas)


def _pos_usuarios() -> Respuesta:
    usuarios, error = _pedir_pos("GET", "/api/interno/usuarios")
    if error:
        return error, None
    alta = [("➕ Dar de alta usuario", "pos:alta")]
    volver = [("⬅️ POS", "cmd:pos"), ("🏠 Inicio", "cmd:servicios")]
    if not usuarios:
        return "El POS no tiene usuarios todavía.", [alta, volver]
    texto = (
        "👥 Usuarios del POS Takana:\n"
        "────────────────────────\n"
        + "\n".join(f"• {u['username']} ({u['rol']})" for u in usuarios)
    )
    botones = [[("🔑 Clave: " + u["username"], "pos:clave:" + u["username"]),
                ("🗑️ Borrar: " + u["username"], "pos:borrar:" + u["username"])] for u in usuarios]
    return texto, botones + [alta, volver]


def _pos_alta_inicio(chat_id) -> Respuesta:
    if not config.POS_INTERNO_TOKEN:
        return FALTA_TOKEN_POS, None
    _esperando[str(chat_id)] = ("pos_alta",)
    return ("Alta de usuario del POS. Escribí el nombre de usuario: de 3 a 30 letras minúsculas, "
            "números, punto o guion, sin espacios. /cancelar para salir."), None


def _pos_alta_pedir_rol(nombre: str) -> Respuesta:
    nombre = nombre.strip().lower()
    if not USUARIO_POS.fullmatch(nombre):
        return ("Ese nombre no sirve: de 3 a 30 letras minúsculas, números, punto o guion, sin espacios. "
                "Tocá de nuevo para reintentar."), [[("Dar de alta usuario", "pos:alta")]]
    botones = [[(etiqueta, f"pos:rol:{rol}:{nombre}")] for rol, etiqueta in ROLES_POS]
    return f"¿Qué rol tiene {nombre}?", botones + [[("Cancelar", "cmd:cancelar")]]


def _pedir_contrasena(chat_id, paso: Tuple[str, ...], nombre: str, generar: str) -> Respuesta:
    _esperando[str(chat_id)] = paso
    return (f"Escribí la contraseña para {nombre} (de 8 a 72 caracteres). Borro tu mensaje apenas la leo. "
            "O tocá «Generar una al azar».",
            [[("Generar una al azar", generar)], [("Cancelar", "cmd:cancelar")]])


def _contrasena_valida(contrasena: str) -> bool:
    # bcrypt (el POS) sólo usa los primeros 72 bytes.
    return 8 <= len(contrasena) and len(contrasena.encode("utf-8")) <= 72


def _pos_recibir_contrasena(paso: Tuple[str, ...], contrasena: str, chat_id) -> Respuesta:
    contrasena = contrasena.strip()
    if not _contrasena_valida(contrasena):
        _esperando[str(chat_id)] = paso  # se sigue esperando
        return "Tiene que tener entre 8 y 72 caracteres. Escribila de nuevo (/cancelar para salir).", None
    if paso[0] == "pos_alta_clave":
        return _pos_crear(paso[1], paso[2], contrasena), None
    return _pos_nueva_clave(paso[1], contrasena), None


AVISO_GUARDAR = "Para no olvidarla: al entrar en https://pos.matidevs.site aceptá cuando el navegador ofrezca guardarla."


def _pos_crear(nombre: str, rol: str, contrasena: Optional[str] = None) -> str:
    cuerpo = {"username": nombre, "rol": rol}
    if contrasena:
        cuerpo["contrasena"] = contrasena
    datos, error = _pedir_pos("POST", "/api/interno/usuarios", cuerpo)
    if error:
        return "No se creó: " + error
    texto = f"Usuario creado en el POS\nUsuario: {nombre}\nRol: {rol}\n"
    if datos.get("contrasena"):
        texto += (f"Contraseña: {datos['contrasena']}\n\nNo se vuelve a mostrar: si se pierde, generá otra desde "
                  "/posusuarios. Conviene borrar este mensaje después de anotarla.\n")
    else:
        texto += "Contraseña: la que escribiste.\n"
    return texto + "\nEntrá en https://pos.matidevs.site o en la app. " + AVISO_GUARDAR


def _pos_nueva_clave(nombre: str, contrasena: Optional[str] = None) -> str:
    datos, error = _pedir_pos("POST", f"/api/interno/usuarios/{urllib.parse.quote(nombre)}/contrasena",
                              {"contrasena": contrasena} if contrasena else None)
    if error:
        return "No se cambió: " + error
    if datos.get("contrasena"):
        return (f"Contraseña nueva para {nombre}: {datos['contrasena']}\n"
                "La anterior ya no funciona. Conviene borrar este mensaje después de anotarla. " + AVISO_GUARDAR)
    return f"Listo, {nombre} ya tiene la contraseña que escribiste. La anterior ya no funciona."


def _pos_borrar(nombre: str) -> str:
    _, error = _pedir_pos("DELETE", f"/api/interno/usuarios/{urllib.parse.quote(nombre)}")
    if error:
        return "No se borró: " + error
    return f"Usuario {nombre} borrado del POS."


def _pos_busqueda(accion: Optional[str] = None) -> Respuesta:
    """Estado de la búsqueda por significado del POS; accion = "encender"/"apagar" la cambia.
    El modelo corre en un proceso aparte del POS: apagado no ocupa RAM."""
    if accion:
        # Prender carga el modelo y calcula los vectores que falten: puede tardar unos segundos.
        estado, error = _pedir_pos("POST", f"/api/interno/busqueda/{accion}", timeout=60)
    else:
        estado, error = _pedir_pos("GET", "/api/interno/busqueda")
    if error:
        return "Búsqueda del POS: " + error, None
    if estado.get("activa"):
        ram = f"{estado['ram_mb']} MB" if estado.get("ram_mb") else "sin dato"
        texto = (f"Búsqueda por significado del POS: 🟢 prendida\n• RAM del modelo: {ram}\n"
                 f"• Productos con vector: {estado.get('con_vector')} de {estado.get('productos')}")
        boton = ("Apagar (libera la RAM)", "pos:busqueda:apagar")
    else:
        texto = ("Búsqueda por significado del POS: 🔴 apagada\n"
                 "El POS busca por texto (palabras exactas, sin importar acentos).")
        boton = ("Prender", "pos:busqueda:encender")
    return texto, [[boton], [("⬅️ POS", "cmd:pos"), ("🏠 Inicio", "cmd:servicios")]]


def _boton_pos(accion: str, chat_id) -> Optional[Respuesta]:
    tipo, _, arg = accion.partition(":")
    if tipo == "busqueda":
        return _pos_busqueda(arg) if arg in ("encender", "apagar") else None
    if tipo == "alta":
        return _pos_alta_inicio(chat_id)
    if tipo in ("rol", "crear"):
        rol, _, nombre = arg.partition(":")
        if rol not in dict(ROLES_POS) or not USUARIO_POS.fullmatch(nombre):
            return None
        if tipo == "rol":
            return _pedir_contrasena(chat_id, ("pos_alta_clave", nombre, rol), nombre, f"pos:crear:{rol}:{nombre}")
        return _pos_crear(nombre, rol), None
    if tipo == "clave":
        return _pedir_contrasena(chat_id, ("pos_clave", arg), arg, "pos:clave!:" + arg)
    if tipo == "clave!":
        return _pos_nueva_clave(arg), None
    if tipo == "borrar":
        return (f"¿Borrar el usuario {arg} del POS? No se puede deshacer.",
                [[("Sí, borrar", "pos:borrar!:" + arg), ("Cancelar", "cmd:cancelar")]])
    if tipo == "borrar!":
        return _pos_borrar(arg), None
    return None


# ─── Menús ────────────────────────────────────────────────────────────────────

def _llamar_streaming(metodo: str, ruta: str, timeout: int = 5) -> Optional[dict]:
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:47999{ruta}",
            headers={"User-Agent": "TelegramBot/1.0"},
            method=metodo,
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        logger.warning("Streaming controller error: %s", e)
        return None


def _menu_streaming() -> Respuesta:
    info = _llamar_streaming("GET", "/status")
    if not info:
        return (
            "🎮 Streaming TV Box (Moonlight / Sunshine)\n"
            "Estado: ⚠️ Controlador local no responde\n\n"
            "Revisá sunshine-control.service en el servidor.",
            [_nav_de("streaming")],
        )

    running = info.get("running", False)
    web_url = info.get("web_url", "https://localhost:47990")

    if running:
        texto = (
            "🎮 Streaming TV Box (Moonlight / Sunshine)\n"
            "Estado: 🟢 Activo (Contenedor Docker encendido)\n\n"
            f"🔗 Panel Web Sunshine:\n{web_url}\n"
            "👤 Usuario: admin\n"
            "🔑 Clave: admin123\n"
            "📍 IP Servidor: 192.168.1.44\n\n"
            "🎮 En la TV Box:\n"
            "Abrí Moonlight para conectar tu DualShock 4 y jugar a New Super Mario Bros. Wii a 60 FPS."
        )
        botones = [
            [("⏹️ Detener", "streaming:stop"), ("🔄 Actualizar", "cmd:streaming")],
            _nav_de("streaming"),
        ]
    else:
        texto = (
            "🎮 Streaming TV Box (Moonlight / Sunshine)\n"
            "Estado: 🔴 Detenido (Contenedor Docker apagado)\n\n"
            "📍 IP Servidor: 192.168.1.44\n"
            "👤 Usuario Sunshine: admin\n"
            "🔑 Clave Sunshine: admin123\n\n"
            "Tocá el botón para encender el servidor y jugar en el televisor."
        )
        botones = [
            [("▶️ Iniciar", "streaming:start"), ("🔄 Actualizar", "cmd:streaming")],
            _nav_de("streaming"),
        ]
    return texto, botones


def _boton_streaming(accion: str, chat_id) -> Optional[Respuesta]:
    if accion == "start":
        res = _llamar_streaming("POST", "/start")
        if res and res.get("ok"):
            return "Iniciando Sunshine en Docker... 🎮\n\n" + _menu_streaming()[0], _menu_streaming()[1]
        return "No se pudo iniciar el contenedor de Sunshine. Revisá los logs.", [
            [("🔄 Reintentar", "streaming:start"), ("⬅️ Volver", "cmd:streaming")]
        ]
    if accion == "stop":
        res = _llamar_streaming("POST", "/stop")
        if res and res.get("ok"):
            return "Streaming detenido correctamente. ⏹️\n\n" + _menu_streaming()[0], _menu_streaming()[1]
        return "No se pudo detener el contenedor de Sunshine.", [
            [("🔄 Reintentar", "streaming:stop"), ("⬅️ Volver", "cmd:streaming")]
        ]
    return _menu_streaming()


def _llamar_descargas(metodo: str, ruta: str, timeout: int = 5) -> Optional[dict]:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:47996{ruta}", method=metodo)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        logger.warning("Descargas controller error: %s", e)
        return None


def _menu_descargas() -> Respuesta:
    titulo = "⬇️ Descargador (aria2 + AriaNg)\n────────────────────────\n"
    volver = _nav_de("descargas")
    actualizar = ("🔄 Actualizar", "cmd:descargas")
    info = _llamar_descargas("GET", "/status")
    if not info:
        return (titulo + "Estado: ⚠️ Controlador local no responde\n\n"
                "Revisá aria2-control.service en el servidor."), [[actualizar], volver]
    libre = f"💾 Espacio libre: {info.get('libre', 0) / 1024 ** 3:.0f} GB"
    if not info.get("running"):
        return (titulo + f"Estado: 🔴 Apagado\n{libre}\n\n"
                "Al prenderlo, sigue con lo que haya quedado pendiente."), [
            [("▶️ Prender", "descargas:start"), actualizar], volver]
    lineas = [f"Estado: 🟢 Prendido\n{libre}", f"🏠 En casa (Wi-Fi): {info.get('web_url', '')}", ""]
    activas = info.get("descargas")
    if activas is None:
        lineas.append("Arrancando… tocá Actualizar en unos segundos.")
    elif not activas:
        lineas.append("Sin descargas en curso.")
    for d in (activas or [])[:10]:
        pct = f"{d['hecho'] * 100 / d['total']:.1f}%" if d.get("total") else "…"
        lineas.append(f"• {d['nombre'][:80]} — {pct} a {d['velocidad'] / 1024 ** 2:.1f} MB/s")
    return titulo + "\n".join(lineas), [[("⏹️ Apagar", "descargas:stop"), actualizar], volver]


def _boton_descargas(accion: str) -> Respuesta:
    if accion in ("start", "stop"):
        res = _llamar_descargas("POST", f"/{accion}", timeout=25)
        if not (res and res.get("ok")):
            verbo = "prender" if accion == "start" else "apagar"
            return f"No se pudo {verbo} el descargador.", [
                [("🔄 Reintentar", f"descargas:{accion}"), ("⬅️ Volver", "cmd:descargas")]]
    return _menu_descargas()


def _llamar_agy2(metodo: str, ruta: str, timeout: int = 5) -> Optional[dict]:
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:47993{ruta}",
            headers={"User-Agent": "TelegramBot/1.0"},
            method=metodo,
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        logger.warning("AGY2 controller error: %s", e)
        return None


def _menu_agy2() -> Respuesta:
    info = _llamar_agy2("GET", "/status")
    if not info:
        return (
            "🚀 Agente agy #2 (Docker)\n"
            "Estado: ⚠️ Controlador local no responde\n\n"
            "Revisá agy2-control.service en el servidor.",
            [_nav_de("agy2")],
        )

    running = info.get("running", False)

    if running:
        texto = (
            "🚀 Agente agy #2 (Docker)\n"
            "Estado: 🟢 Activo (Contenedor Docker encendido)\n\n"
            "📦 Contenedor: agy-worker2\n"
            "💻 Hostname: dev-workstation-02 (Aislado)\n"
            "📂 Workspace: /home/leciloft\n\n"
            "Para interactuar desde tu terminal:\n"
            "👉 `docker exec -it agy-worker2 agy`"
        )
        botones = [
            [("⏹️ Detener", "agy2:stop"), ("🔄 Actualizar", "cmd:agy2")],
            _nav_de("agy2"),
        ]
    else:
        texto = (
            "🚀 Agente agy #2 (Docker)\n"
            "Estado: 🔴 Detenido (Contenedor Docker apagado)\n\n"
            "📦 Contenedor: agy-worker2\n\n"
            "Tocá el botón para encender el contenedor y poder usar la segunda cuenta."
        )
        botones = [
            [("▶️ Iniciar", "agy2:start"), ("🔄 Actualizar", "cmd:agy2")],
            _nav_de("agy2"),
        ]
    return texto, botones


def _boton_agy2(accion: str, chat_id) -> Optional[Respuesta]:
    if accion == "start":
        res = _llamar_agy2("POST", "/start")
        if res and res.get("ok"):
            return "Iniciando Agente 2 en Docker... 🚀\n\n" + _menu_agy2()[0], _menu_agy2()[1]
        return "No se pudo iniciar el contenedor agy-worker2. Revisá los logs.", [
            [("🔄 Reintentar", "agy2:start"), ("⬅️ Volver", "cmd:agy2")]
        ]
    if accion == "stop":
        res = _llamar_agy2("POST", "/stop")
        if res and res.get("ok"):
            return "Agente 2 detenido correctamente. ⏹️\n\n" + _menu_agy2()[0], _menu_agy2()[1]
        return "No se pudo detener el contenedor agy-worker2.", [
            [("🔄 Reintentar", "agy2:stop"), ("⬅️ Volver", "cmd:agy2")]
        ]
    return _menu_agy2()


# ─── ARTEX ────────────────────────────────────────────────────────────────────

def _llamar_artex(metodo: str, ruta: str, timeout: int = 5) -> Optional[dict]:
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:47992{ruta}",
            headers={"User-Agent": "TelegramBot/1.0"},
            method=metodo,
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        logger.warning("ARTEX controller error: %s", e)
        return None


def _menu_artex() -> Respuesta:
    info = _llamar_artex("GET", "/status")
    if not info:
        return (
            "🛡️ ARTEX — Pentest autónomo\n"
            "Estado: ⚠️ Controlador local no responde\n\n"
            "Revisá artex-control.service en el servidor.",
            [_nav_de("artex")],
        )
    if info.get("running", False):
        texto = (
            "🛡️ ARTEX — Pentest autónomo\n"
            "Estado: 🟢 Despierto\n\n"
            "🌐 Panel: " + info.get("url", "http://192.168.1.44:8787") + "\n"
            "💤 Se duerme solo si queda sin actividad."
        )
        botones = [
            [("💤 Dormir", "artex:stop"), ("🔄 Actualizar", "cmd:artex")],
            _nav_de("artex"),
        ]
    else:
        texto = (
            "🛡️ ARTEX — Pentest autónomo\n"
            "Estado: 💤 Dormido\n\n"
            "Está apagado para no gastar RAM. Tocá el botón para despertarlo."
        )
        botones = [
            [("▶️ Despertar", "artex:start"), ("🔄 Actualizar", "cmd:artex")],
            _nav_de("artex"),
        ]
    return texto, botones


def _boton_artex(accion: str, chat_id) -> Optional[Respuesta]:
    if accion == "start":
        res = _llamar_artex("POST", "/start", timeout=60)
        if res and res.get("ok"):
            texto, botones = _menu_artex()
            return "Despertando ARTEX... 🛡️\n\n" + texto, botones
        return "No se pudo despertar ARTEX. Revisá los logs.", [
            [("🔄 Reintentar", "artex:start"), ("⬅️ Volver", "cmd:artex")]
        ]
    if accion == "stop":
        res = _llamar_artex("POST", "/stop")
        if res and res.get("ok"):
            texto, botones = _menu_artex()
            return "ARTEX se fue a dormir. 💤\n\n" + texto, botones
        return "No se pudo dormir ARTEX. Revisá los logs.", [
            [("🔄 Reintentar", "artex:stop"), ("⬅️ Volver", "cmd:artex")]
        ]
    return _menu_artex()


def _llamar_campus(metodo: str, ruta: str, timeout: int = 15) -> Optional[dict]:
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:47995{ruta}",
            headers={"User-Agent": "TelegramBot/1.0"},
            method=metodo,
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        logger.warning("Campus controller error: %s", e)
        return None


def _menu_campus() -> Respuesta:
    return (
        f"🏫 Campus Virtual UTN FRM\n{LINEA}\n"
        "Elegí qué querés consultar:",
        [
            [("⏰ Vencimientos", "campus:vencimientos"), ("📚 Mis materias", "campus:materias")],
            _nav_de("campus"),
        ],
    )


def _boton_campus(accion: str, chat_id) -> Optional[Respuesta]:
    partes = accion.split(":")
    tipo = partes[0]

    if tipo == "vencimientos":
        res = _llamar_campus("GET", "/vencimientos")
        if not res or not res.get("ok"):
            return "No se pudieron obtener los vencimientos del campus.", [
                [("🔄 Reintentar", "campus:vencimientos"), ("⬅️ Volver", "cmd:campus")]
            ]
        texto = "⏰ Próximos Vencimientos:\n\n" + (res.get("resultado") or "No hay vencimientos próximos.")
        return texto, [[("⬅️ Volver a Campus", "cmd:campus")]]

    if tipo == "materias":
        res = _llamar_campus("GET", "/materias")
        if not res or not res.get("ok"):
            return "No se pudieron obtener las materias del campus.", [
                [("🔄 Reintentar", "campus:materias"), ("⬅️ Volver", "cmd:campus")]
            ]
        materias = res.get("materias", [])
        if not materias:
            return "No tenés materias inscriptas actualmente.", [[("⬅️ Volver", "cmd:campus")]]

        lineas = ["📚 Tus Materias:\n"]
        botones: Botones = []
        for m in materias:
            cid = m["id"]
            nom = m["name"].strip()
            lineas.append(f"• {cid}: {nom}")
            label = nom if len(nom) <= 28 else (nom[:25] + "...")
            botones.append([(f"📘 {label}", f"campus:mat:{cid}")])

        botones.append([("⬅️ Volver a Campus", "cmd:campus")])
        return "\n".join(lineas), botones

    if tipo == "mat":
        cid = partes[1] if len(partes) > 1 else "0"
        return (
            f"🎯 Materia ID: {cid}\n¿Qué querés consultar de esta materia?",
            [
                [("⏰ Vencimientos", f"campus:venc:{cid}"), ("📝 Entregas", f"campus:entr:{cid}")],
                [("📢 Avisos", f"campus:avis:{cid}")],
                [("⬅️ Volver a materias", "campus:materias")],
            ],
        )

    if tipo == "venc":
        cid = partes[1] if len(partes) > 1 else "0"
        res = _llamar_campus("GET", f"/vencimientos?course_id={cid}")
        if not res or not res.get("ok"):
            return f"No se pudieron obtener los vencimientos de la materia {cid}.", [
                [("⬅️ Volver", f"campus:mat:{cid}")]
            ]
        texto = f"⏰ Vencimientos de la materia {cid}:\n\n" + (res.get("resultado") or "No hay vencimientos próximos.")
        return texto, [[("⬅️ Volver a la materia", f"campus:mat:{cid}")]]

    if tipo == "entr":
        cid = partes[1] if len(partes) > 1 else "0"
        res = _llamar_campus("GET", f"/entregas?course_id={cid}")
        if not res or not res.get("ok"):
            return f"No se pudieron obtener las entregas de la materia {cid}.", [
                [("⬅️ Volver", f"campus:mat:{cid}")]
            ]
        texto = f"📝 Entregas / Tareas (Materia {cid}):\n\n" + (res.get("resultado") or "Sin tareas.")
        return texto, [[("⬅️ Volver a la materia", f"campus:mat:{cid}")]]

    if tipo == "avis":
        cid = partes[1] if len(partes) > 1 else "0"
        res = _llamar_campus("GET", f"/avisos?course_id={cid}&cantidad=5")
        if not res or not res.get("ok"):
            return f"No se pudieron obtener los avisos de la materia {cid}.", [
                [("⬅️ Volver", f"campus:mat:{cid}")]
            ]
        texto = f"📢 Avisos de la materia {cid}:\n\n" + (res.get("resultado") or "Sin avisos.")
        return texto, [[("⬅️ Volver a la materia", f"campus:mat:{cid}")]]

    return _menu_campus()


def _llamar_agentes(metodo: str, ruta: str, cuerpo: Optional[dict] = None, timeout: int = 35) -> Optional[dict]:
    """Habla con agy-kanban-control. Devuelve el JSON también en errores HTTP (p. ej. el 409 de "hay agentes")."""
    try:
        datos = json.dumps(cuerpo).encode("utf-8") if cuerpo is not None else None
        req = urllib.request.Request(
            config.AGENTES_CONTROL_URL + ruta,
            data=datos,
            headers={"User-Agent": "TelegramBot/1.0", "Content-Type": "application/json"},
            method=metodo,
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8"))
        except Exception:
            return None
    except Exception as e:
        logger.warning("Agentes controller error: %s", e)
        return None


def _tablero(metodo: str, ruta: str, cuerpo: Optional[dict] = None, timeout: int = 70) -> dict:
    """Pide algo al tablero a través del controlador (que le agrega el token de control)."""
    res = _llamar_agentes("POST", "/tablero", {"metodo": metodo, "ruta": ruta, "cuerpo": cuerpo}, timeout=timeout)
    return res or {"ok": False, "error": "El controlador local no responde"}


ESTADOS_AGENTES = {
    "todo": "📝 Por hacer", "waiting": "⏳ Esperando otra tarea", "queued": "⏳ En cola", "running": "🏃 Corriendo",
    "checking": "🧪 Verificando", "review": "👀 Para revisar", "failed": "❌ Con error", "listo": "✅ Listo",
    "done": "✅ Aceptada / mergeada", "cleaning": "🧹 Limpiando",
}
VEREDICTOS = {"OK": "✅ se puede aceptar", "CAMBIOS": "⚠️ sugiere cambios", "PROBLEMAS": "❌ encontró problemas",
              "running": "⏳ revisando…", "queued": "⏳ en cola", "error": "— no se pudo revisar"}
# Lo que espera para crearse mientras se elige el repo (por chat).
_tarea_pendiente: Dict[str, str] = {}


def _corto(texto: str, n: int) -> str:
    texto = texto or ""
    return texto if len(texto) <= n else texto[: n - 1] + "…"


def _texto_agentes(info: dict) -> str:
    t = info.get("tareas") or {}
    links = info.get("links") or {}
    gasto = info.get("gasto_hoy") or 0
    if info.get("estado") == "active":
        return (
            "🤖 Tablero de agentes (agy)\n"
            "Estado: 🟢 Prendido\n\n"
            f"Corriendo: {t.get('corriendo', 0)} · En cola: {t.get('en_cola', 0)} · Para revisar: {t.get('para_revisar', 0)} · Listas: {t.get('listas', 0)}\n"
            + (f"Gasto de hoy: US${gasto:.3f}\n" if gasto else "")
            + "\n🔗 Entrar al tablero:\n"
            f"🏠 En casa: {links.get('casa', '?')}\n"
            f"🌍 Desde afuera (Tailscale): {links.get('tailscale', '?')}"
        )
    texto = f"🤖 Tablero de agentes (agy)\nEstado: 🔴 Apagado ({info.get('estado', '?')})\n\nPrendelo para usar el tablero."
    if t.get("para_revisar"):
        texto += f"\nTenés {t['para_revisar']} tarea(s) para revisar."
    return texto


def _menu_agentes() -> Respuesta:
    info = _llamar_agentes("GET", "/status", timeout=5)
    if not info:
        return (
            "🤖 Tablero de agentes (agy)\n"
            "Estado: ⚠️ Controlador local no responde\n\n"
            "Revisá agy-kanban-control.service en el servidor.",
            [_nav_de("agentes")],
        )
    if info.get("estado") == "active":
        principal = ("⏹️ Apagar tablero", "agentes:stop")
    else:
        principal = ("▶️ Prender tablero", "agentes:start")
    t = info.get("tareas") or {}
    pendientes = t.get("para_revisar", 0) + t.get("listas", 0)
    return _texto_agentes(info), [
        [("📋 Para revisar" + (f" ({pendientes})" if pendientes else ""), "agentes:lista"), ("➕ Nueva tarea", "agentes:nueva")],
        [principal, ("🔄 Actualizar", "cmd:agentes")],
        _nav_de("agentes"),
    ]


def _agentes_lista() -> Respuesta:
    res = _llamar_agentes("GET", "/tareas", timeout=5)
    if not res or not res.get("ok"):
        return "No pude leer las tareas del tablero.", [[("⬅️ Volver", "cmd:agentes")]]
    tareas = res.get("tareas") or []
    if not tareas:
        return "🤖 No hay tareas para revisar. 🎉", [[("➕ Nueva tarea", "agentes:nueva")], [("⬅️ Volver", "cmd:agentes")]]
    lineas = ["🤖 Tareas que piden atención", "────────────────────────"]
    botones: Botones = []
    for t in tareas[:12]:
        icono = ESTADOS_AGENTES.get(t["estado"], t["estado"]).split()[0]
        extra = []
        if t.get("verificacion"):
            extra.append("🧪✅" if t["verificacion"] == "ok" else "🧪❌")
        if t.get("revision") in ("OK", "CAMBIOS", "PROBLEMAS"):
            extra.append({"OK": "👁✅", "CAMBIOS": "👁⚠️", "PROBLEMAS": "👁❌"}[t["revision"]])
        lineas.append(f"{icono} {t['titulo']} · {t['repo']} {' '.join(extra)}".rstrip())
        botones.append([(_corto(f"{icono} {t['titulo']}", 40), f"agentes:t:{t['id']}")])
    if len(tareas) > 12:
        lineas.append(f"… y {len(tareas) - 12} más (abrí el tablero).")
    botones.append([("🔄 Actualizar", "agentes:lista"), ("⬅️ Volver", "cmd:agentes")])
    return "\n".join(lineas), botones


def _agentes_tarea(tid: str, prefijo: str = "") -> Respuesta:
    res = _llamar_agentes("GET", f"/tarea?id={urllib.parse.quote(tid)}", timeout=20)
    if not res or not res.get("ok"):
        return prefijo + "No encontré esa tarea (¿la borraron?).", [[("📋 Lista", "agentes:lista")]]
    t = res["tarea"]
    lineas = [f"🤖 {t['titulo']}", f"📁 {t['repo']} · {t.get('modelo') or '?'}", f"Estado: {ESTADOS_AGENTES.get(t['estado'], t['estado'])}"]
    if t.get("archivos") is not None and t["estado"] not in ("todo", "queued", "waiting"):
        lineas[-1] += f" · {t['archivos']} archivo(s)"
    if t.get("costo"):
        lineas.append(f"Costo: US${t['costo']:.3f}")
    if t.get("verificacion"):
        lineas.append("Verificación: " + ("✅ pasó" if t["verificacion"] == "ok" else "❌ falló"))
    if t.get("revision"):
        lineas.append("Revisión cruzada: " + VEREDICTOS.get(t["revision"], t["revision"]))
    if t.get("error"):
        lineas.append(f"\n⚠️ {_corto(t['error'], 500)}")
    if t.get("revision_texto") and t.get("revision") in ("CAMBIOS", "PROBLEMAS"):
        lineas.append("\n👁 " + _corto(t["revision_texto"], 1200))
    if t.get("diffstat"):
        lineas.append("\n" + _corto(t["diffstat"].rstrip(), 1200))
    lineas.append("\n📝 " + _corto(t.get("prompt") or "", 300))
    i = t["id"]
    botones: Botones = []
    # Las tareas por carpeta trabajan directo en la carpeta: "aceptar" y "deshacer" en vez de mergear y descartar.
    carpeta = t.get("modo") == "folder"
    ok_txt = ("✅ Aceptar", "↩ Deshacer") if carpeta else ("🔀 Mergear", "🗑 Descartar")
    if t["estado"] in ("review", "listo"):
        botones += [[("📄 Ver cambios", f"agentes:d:{i}"), (ok_txt[0], f"agentes:m:{i}")]]
        if carpeta:
            botones.append([("✍️ Pedir más", f"agentes:mas:{i}"), (ok_txt[1], f"agentes:x:{i}")])
            botones.append([("👁 Revisar de nuevo", f"agentes:rv:{i}")])
        else:
            botones.append([("👁 Revisar de nuevo", f"agentes:rv:{i}"), (ok_txt[1], f"agentes:x:{i}")])
    elif t["estado"] == "failed":
        botones += [[("↻ " + ("Arreglar" if t.get("verificacion") == "falla" else "Retomar"), f"agentes:r:{i}"), ("📄 Ver cambios", f"agentes:d:{i}")],
                    [(ok_txt[1], f"agentes:x:{i}")]]
    elif t["estado"] == "done" and carpeta:
        botones.append([(ok_txt[1], f"agentes:x:{i}")])
    elif t["estado"] == "todo":
        botones.append([("▶️ Ejecutar", f"agentes:run:{i}")])
    botones.append([("🔄 Actualizar", f"agentes:t:{i}"), ("📋 Lista", "agentes:lista")])
    return prefijo + _corto("\n".join(lineas), 3900), botones


def _agentes_diff(tid: str) -> Respuesta:
    res = _tablero("GET", f"/api/tasks/{tid}/diff", timeout=30)
    if not res.get("ok"):
        return "No pude traer los cambios: " + str(res.get("error")), [[("⬅️ Volver", f"agentes:t:{tid}")]]
    texto = (res.get("texto") or "").strip() or "Sin cambios."
    if len(texto) > 3600:
        texto = texto[:3600] + f"\n\n… ({len(texto) - 3600} caracteres más: mirá el diff completo en el tablero)"
    return "📄 Cambios\n\n" + texto, [[("⬅️ Volver a la tarea", f"agentes:t:{tid}")]]


def _modo_tarea(tid: str) -> str:
    """'folder' si la tarea trabaja directo en una carpeta; 'worktree' si es una de las viejas con rama."""
    res = _llamar_agentes("GET", f"/tarea?id={urllib.parse.quote(tid)}", timeout=10)
    return ((res or {}).get("tarea") or {}).get("modo") or "worktree"


def _agentes_deshacer(tid: str, forzar: bool = False) -> Respuesta:
    """Deshace lo que hizo una tarea por carpeta. Si después se tocaron los mismos archivos, pide confirmación."""
    res = _tablero("POST", f"/api/tasks/{tid}/undo", {"force": True} if forzar else {})
    if res.get("ok"):
        return _agentes_tarea(tid, "↩ Deshecho: la carpeta volvió a como estaba.\n\n")
    if res.get("needsForce"):
        return (f"⚠️ {_corto(str(res.get('error')), 800)}\n\n¿Deshacer igual?",
                [[("↩ Sí, deshacer igual", f"agentes:xf:{tid}"), ("Cancelar", f"agentes:t:{tid}")]])
    return f"No se pudo deshacer: {_corto(str(res.get('error')), 1500)}", [[("⬅️ Volver a la tarea", f"agentes:t:{tid}")]]


def _agentes_mas(tid: str, texto: str) -> Respuesta:
    """Reclamo escrito desde el celular: el agente sigue en la misma carpeta con lo que falta."""
    texto = (texto or "").strip()
    if not texto:
        return "No escribiste nada. Tocá ✍️ Pedir más de nuevo.", [[("⬅️ Volver a la tarea", f"agentes:t:{tid}")]]
    res = _tablero("POST", f"/api/tasks/{tid}/resume", {"note": texto})
    if res.get("ok"):
        return _agentes_tarea(tid, "↻ El agente retoma con tus indicaciones. Te aviso cuando termine.\n\n")
    return f"No se pudo: {_corto(str(res.get('error')), 1500)}", [[("⬅️ Volver a la tarea", f"agentes:t:{tid}")]]


def _agentes_accion(tid: str, ruta: str, ok_texto: str) -> Respuesta:
    res = _tablero("POST", f"/api/tasks/{tid}/{ruta}")
    if res.get("ok"):
        return _agentes_tarea(tid, ok_texto + "\n\n") if ruta not in ("merge",) else (ok_texto, [[("📋 Lista", "agentes:lista"), ("⬅️ Tablero", "cmd:agentes")]])
    return f"No se pudo: {_corto(str(res.get('error')), 1500)}", [[("⬅️ Volver a la tarea", f"agentes:t:{tid}")]]


def _agentes_nueva(texto: str, chat_id) -> Respuesta:
    """/tarea <descripción> o el botón ➕: crea la tarea y la ejecuta (modelo automático)."""
    texto = (texto or "").strip()
    if not texto:
        _esperando[str(chat_id)] = ("agy_tarea",)
        return (
            "➕ Nueva tarea para los agentes\n\n"
            "Escribí qué tiene que hacer. Para elegir el repositorio empezá con su nombre y dos puntos, "
            "por ejemplo:\nprueba: agregar un endpoint /salud que devuelva ok\n\n/cancelar para salir.",
            None,
        )
    res = _llamar_agentes("GET", "/repos", timeout=5)
    repos = (res or {}).get("repos") or []
    if not repos:
        return "El tablero no tiene repositorios. Agregá uno desde la página del tablero.", [[("⬅️ Volver", "cmd:agentes")]]
    m = re.match(r"^([\w.\-]+)\s*:\s*(.+)$", texto, re.S)
    if m:
        elegido = [r for r in repos if r["nombre"].lower() == m.group(1).lower()]
        if elegido:
            return _agentes_crear(elegido[0]["path"], m.group(2).strip())
    if len(repos) == 1:
        return _agentes_crear(repos[0]["path"], texto)
    _tarea_pendiente[str(chat_id)] = texto
    return "¿En qué repositorio?", [[(r["nombre"], f"agentes:repo:{i}")] for i, r in enumerate(repos[:10])] + [[("Cancelar", "cmd:agentes")]]


def _agentes_crear(repo: str, prompt: str) -> Respuesta:
    res = _tablero("POST", "/api/tasks", {"repo": repo, "prompt": prompt, "model": "auto", "run": True})
    if not res.get("ok"):
        botones: Botones = [[("⬅️ Volver", "cmd:agentes")]]
        if "no responde" in str(res.get("error", "")):
            botones.insert(0, [("▶️ Prender tablero", "agentes:start")])
        return "No pude crear la tarea: " + str(res.get("error")), botones
    t = res.get("task") or {}
    return _agentes_tarea(t.get("id", ""), f"🚀 Tarea creada y en cola ({Path(repo).name}). Te aviso cuando termine.\n\n")


def _boton_agentes(accion: str, chat_id) -> Optional[Respuesta]:
    if accion == "start":
        res = _llamar_agentes("POST", "/start")
        if res and res.get("ok"):
            texto, botones = _menu_agentes()
            return "Tablero prendido. ▶️\n\n" + texto, botones
        detalle = f"\n{res['error']}" if res and res.get("error") else ""
        return "No se pudo prender el tablero." + detalle, [
            [("🔄 Reintentar", "agentes:start"), ("⬅️ Volver", "cmd:agentes")]
        ]
    if accion in ("stop", "stop!"):
        # "stop" se niega si hay agentes trabajando; "stop!" es la confirmación de apagar igual.
        res = _llamar_agentes("POST", "/stop", {"force": accion == "stop!"})
        if res and res.get("ok"):
            texto, botones = _menu_agentes()
            return "Tablero apagado. ⏹️\n\n" + texto, botones
        corriendo = ((res or {}).get("tareas") or {}).get("corriendo", 0)
        if corriendo and accion == "stop":
            return (
                f"Hay {corriendo} agente(s) trabajando. Siguen corriendo con el tablero apagado y se "
                "reenganchan al prenderlo, pero mientras tanto no se verifican ni avisan. ¿Apagar igual?",
                [[("Sí, apagar igual", "agentes:stop!"), ("Cancelar", "cmd:agentes")]],
            )
        detalle = f"\n{res['error']}" if res and res.get("error") else ""
        return "No se pudo apagar el tablero." + detalle, [
            [("🔄 Reintentar", "agentes:stop"), ("⬅️ Volver", "cmd:agentes")]
        ]
    if accion == "lista":
        return _agentes_lista()
    if accion == "nueva":
        return _agentes_nueva("", chat_id)
    tipo, _, tid = accion.partition(":")
    if tipo == "repo":
        texto = _tarea_pendiente.pop(str(chat_id), None)
        repos = ((_llamar_agentes("GET", "/repos", timeout=5) or {}).get("repos")) or []
        if not texto or not tid.isdigit() or int(tid) >= len(repos):
            return "Se perdió la tarea pendiente: escribila de nuevo con /tarea.", None
        return _agentes_crear(repos[int(tid)]["path"], texto)
    if not re.fullmatch(r"[0-9a-f]{1,12}", tid or ""):
        return _menu_agentes()
    if tipo == "t":
        return _agentes_tarea(tid)
    if tipo == "d":
        return _agentes_diff(tid)
    if tipo == "mas":
        # El próximo mensaje de texto es el reclamo (se maneja en responder_completo).
        _esperando[str(chat_id)] = ("agy_mas", tid)
        return ("✍️ Escribí qué falta o qué está mal. El agente sigue en la misma carpeta con lo que digas.\n\n"
                "/cancelar para salir."), [[("⬅️ Volver a la tarea", f"agentes:t:{tid}")]]
    carpeta = _modo_tarea(tid) == "folder" if tipo in ("m", "m!", "x", "x!", "xf") else False
    if tipo == "m":
        if carpeta:
            return "¿Aceptar esta tarea? Lo que hizo ya está en la carpeta: aceptar solo la da por buena.", [
                [("✅ Sí, aceptar", f"agentes:m!:{tid}"), ("Cancelar", f"agentes:t:{tid}")]
            ]
        return "¿Mergear esta tarea en su rama base? Después se borran su rama y su worktree.", [
            [("🔀 Sí, mergear", f"agentes:m!:{tid}"), ("Cancelar", f"agentes:t:{tid}")]
        ]
    if tipo == "m!":
        return _agentes_accion(tid, "merge", "✅ Aceptada." if carpeta else "🔀 Mergeada.")
    if tipo == "x":
        if carpeta:
            return ("¿Deshacer lo que hizo esta tarea? Los archivos que cambió vuelven a como estaban y los que creó se "
                    "borran de la carpeta. La tarea vuelve a Por hacer."), [
                [("↩ Sí, deshacer", f"agentes:x!:{tid}"), ("Cancelar", f"agentes:t:{tid}")]
            ]
        return "¿Descartar los cambios de esta tarea? Se borran su rama y su worktree y vuelve a Por hacer.", [
            [("🗑 Sí, descartar", f"agentes:x!:{tid}"), ("Cancelar", f"agentes:t:{tid}")]
        ]
    if tipo == "x!":
        return _agentes_deshacer(tid) if carpeta else _agentes_accion(tid, "discard", "🗑 Descartada.")
    if tipo == "xf":
        return _agentes_deshacer(tid, forzar=True)
    if tipo == "r":
        return _agentes_accion(tid, "resume", "↻ En cola para seguir.")
    if tipo == "rv":
        return _agentes_accion(tid, "rereview", "👁 Revisión cruzada en cola.")
    if tipo == "run":
        return _agentes_accion(tid, "run", "▶️ En cola.")
    return _menu_agentes()


# Eventos del tablero que se avisan por Telegram: (ícono, texto).
AVISOS_AGENTES = {
    "review": ("✅", "terminó, lista para revisar"),
    "failed": ("❌", "falló"),
    "reviewed": ("👁", "revisión cruzada"),
    "escalated": ("⬆️", "se reintenta con el modelo grande"),
    "stale": ("⏳", "está olvidada en Listo"),
    "guard": ("⚠️", "un revisor tocó archivos"),
    "budget": ("💸", "tope de gasto"),
    "plan": ("✂️", "plan"),
}


def _aviso_agente(e: dict) -> Optional[Respuesta]:
    if e.get("type") not in AVISOS_AGENTES:
        return None
    icono, que = AVISOS_AGENTES[e["type"]]
    if e.get("title"):
        texto = f"{icono} Agentes · {e['title']} ({e.get('repo') or '?'})\n{e.get('text') or que}"
    else:
        texto = f"{icono} Agentes · {e.get('text') or que}"
    botones = [[("🔍 Ver tarea", f"agentes:t:{e['taskId']}")]] if e.get("taskId") else [[("🤖 Tablero", "cmd:agentes")]]
    return _corto(texto, 1500), botones


def _vigilar_agentes(detener: threading.Event, intervalo: int = 20) -> None:
    """Avisa por Telegram lo que pasa en el tablero (tareas terminadas, fallidas, revisadas…).
    Al arrancar no repite lo viejo: arranca desde el último evento que haya."""
    desde: Optional[int] = None
    while True:
        try:
            res = _llamar_agentes("GET", f"/eventos?desde={desde or 0}", timeout=5)
            if res and res.get("ok"):
                seq = int(res.get("seq") or 0)
                if desde is not None and seq >= desde:
                    for e in res.get("eventos") or []:
                        aviso = _aviso_agente(e)
                        if aviso:
                            telegram_api.enviar_mensaje(aviso[0], botones=aviso[1])
                desde = seq
        except Exception:
            logger.exception("Telegram: falló la vigilancia del tablero de agentes")
        if detener.wait(intervalo):
            return


# ─── Agenda por voz ───────────────────────────────────────────────────────────
# Nota de voz → transcriptor local (app/notas_voz.py, servicio
# transcriptor-control en 127.0.0.1:47994) → fechas → eventos personales de la
# cuenta de TELEGRAM_USUARIO_EMAIL (los mismos que se ven en la web y en /hoy).

DIAS_AGENDA = 90
MAX_AGENDA = 40
DURACION_MAXIMA_VOZ = 600  # segundos
# Texto dictado que no traía fecha, a la espera de que el dueño diga cuándo.
_notas_sin_fecha: Dict[str, str] = {}


def _horario(hora) -> str:
    return hora.strftime("%H:%M") if hora else "Todo el día"


# Para el botón «Deshacer»: qué revertir de cada mensaje que cambió la agenda.
# En memoria (un reinicio los pierde) y sólo los últimos MAX_DESHACER.
_deshacer: Dict[int, List[dict]] = {}
MAX_DESHACER = 30


def _campos(e: "models.Evento") -> dict:
    return {"titulo": e.titulo, "descripcion": e.descripcion, "fecha": e.fecha, "hora_inicio": e.hora_inicio}


def _agenda_para_ia(db, usuario) -> list:
    """Los eventos personales que Gemini puede corregir: de una semana atrás a un año adelante."""
    hoy = _ahora_argentina().date()
    eventos = (db.query(models.Evento)
               .filter(models.Evento.personal == True, models.Evento.creado_por_id == usuario.id)  # noqa: E712
               .filter(models.Evento.fecha >= hoy - timedelta(days=7), models.Evento.fecha <= hoy + timedelta(days=365))
               .order_by(models.Evento.fecha, models.Evento.hora_inicio).limit(150).all())
    return [notas_voz.EventoAgenda(e.id, e.fecha, e.hora_inicio, e.titulo) for e in eventos]


# Texto que no se pudo procesar porque Gemini no contestó: (texto, dictado), por chat.
_notas_sin_ia: Dict[str, Tuple[str, bool]] = {}


def _guardar_notas(texto: str, chat_id, dictado: bool = True, pendiente: Optional[str] = None,
                   preguntar: bool = True, modo_simple: bool = False) -> Optional[Respuesta]:
    """Anota, corrige o borra eventos según `texto`. Si no hay nada que hacer:
    con `preguntar` pide la fecha (y guarda `pendiente`, por defecto el mismo
    texto); sin `preguntar` devuelve None. Si Gemini no contesta, no anota a
    ciegas: ofrece reintentar o anotar en `modo_simple` (sólo reglas)."""
    texto = texto.strip()
    db = SessionLocal()
    try:
        usuario = _usuario_del_bot(db)
        if usuario is None:
            if not preguntar:
                return None
            return "No sé en qué cuenta anotarlo: falta TELEGRAM_USUARIO_EMAIL en el .env del bot.", None
        acciones, motor = notas_voz.interpretar(texto, _ahora_argentina(), _agenda_para_ia(db, usuario),
                                                usar_gemini=not modo_simple)
        oido = f"🗣️ «{_corto(texto, 600)}»\n\n" if dictado else ""
        if motor == "caido":
            if not acciones and not preguntar:
                return None  # un texto suelto sin fecha: que siga como comando
            _notas_sin_ia[str(chat_id)] = (texto, dictado)
            botones: Botones = [[("🔁 Reintentar", "nota:reintentar")]]
            if acciones:
                botones.append([("📏 Anotar en modo simple", "nota:simple")])
            botones.append([("❌ Descartar", "nota:descartar")])
            return (oido + "⚠️ Gemini (la IA de Google) está saturado y no contestó, así que no toqué tu agenda.\n"
                    "Reintentá en un rato, o anotalo en modo simple (sólo crea eventos nuevos, no corrige)."), botones
        if modo_simple:
            oido += "📏 Modo simple: revisá que esté bien.\n\n"
        if not acciones:
            if not preguntar:
                return None
            _notas_sin_fecha[str(chat_id)] = pendiente if pendiente is not None else texto
            _esperando[str(chat_id)] = ("nota_fecha",)
            return (
                oido + "No encontré ninguna fecha ni nada para corregir. ¿Para cuándo lo anoto?\n"
                "Tocá un botón o escribime la fecha (ej.: «el viernes a las 10»).",
                [[("📅 Hoy", "nota:hoy"), ("📅 Mañana", "nota:manana")], [("❌ No anotar", "nota:descartar")]],
            )
        hoy = _ahora_argentina().date()
        origen = f"{'Dictado' if dictado else 'Anotado'} por Telegram: {texto}"
        creados, cambiados, borrados, revertir = [], [], [], []
        for a in acciones:
            if a.tipo == "crear":
                e = models.Evento(titulo=a.titulo, descripcion=(((a.detalle + "\n\n") if a.detalle else "") + origen)[:2000],
                                  fecha=a.fecha, hora_inicio=a.hora, personal=True, creado_por_id=usuario.id)
                db.add(e)
                creados.append(e)
                continue
            e = db.get(models.Evento, a.id)
            # interpretar() ya filtra ids, pero se vuelve a chequear que sea un evento personal propio.
            if e is None or not e.personal or e.creado_por_id != usuario.id:
                continue
            antes = _campos(e)
            if a.tipo == "borrar":
                revertir.append({"op": "recrear", **antes})
                borrados.append(antes)
                db.delete(e)
            else:
                revertir.append({"op": "restaurar", "id": e.id, **antes})
                e.titulo, e.fecha, e.hora_inicio = a.titulo, a.fecha, a.hora
                nota = ((a.detalle + "\n\n") if a.detalle else "") + f"Corregido por Telegram: {texto}"
                e.descripcion = (nota + ("\n\n" + antes["descripcion"] if antes["descripcion"] else ""))[:2000]
                cambiados.append((antes, e))
        db.commit()

        def linea(fecha, hora, titulo):
            return f"{notas_voz.describir_fecha(fecha, hoy)} · {_horario(hora)} — {titulo}"

        lineas = [oido.rstrip()] if oido else []
        botones: Botones = []
        if creados:
            lineas.append("✅ Anotado:" if len(creados) == 1 else f"✅ Anoté {len(creados)} fechas:")
            for e in creados:
                lineas.append("• " + linea(e.fecha, e.hora_inicio, e.titulo))
                botones.append([(f"🗑️ Borrar «{_corto(e.titulo, 30)}»", f"nota:borrar:{e.id}")])
        if cambiados:
            lineas.append("✏️ Corregí:")
            for antes, e in cambiados:
                lineas.append(f"• Antes: {linea(antes['fecha'], antes['hora_inicio'], antes['titulo'])}\n"
                              f"  Ahora: {linea(e.fecha, e.hora_inicio, e.titulo)}")
        if borrados:
            lineas.append("🗑️ Borré:")
            for antes in borrados:
                lineas.append("• " + linea(antes["fecha"], antes["hora_inicio"], antes["titulo"]))
        if not (creados or cambiados or borrados):
            return oido + "No encontré en tu agenda lo que querés corregir. Mirá /agenda.", [[("📅 Ver mi agenda", "cmd:agenda")]]
        if revertir:
            revertir += [{"op": "borrar", "id": e.id} for e in creados]
            clave = max(_deshacer, default=0) + 1
            _deshacer[clave] = revertir
            for viejo in sorted(_deshacer)[:-MAX_DESHACER]:
                _deshacer.pop(viejo, None)
            botones.append([("↩️ Deshacer estos cambios", f"nota:deshacer:{clave}")])
        botones.append([("📅 Ver mi agenda", "cmd:agenda")])
        return "\n".join(lineas), botones
    except Exception:
        db.rollback()
        logger.exception("Telegram: no se pudo guardar una nota")
        return "No pude guardar los cambios en la agenda. Revisá los logs del servidor.", None
    finally:
        db.close()


def _deshacer_cambios(clave: str) -> Respuesta:
    pasos = _deshacer.pop(int(clave), None) if clave.isdigit() else None
    if pasos is None:
        return "Ya no puedo deshacer eso (se deshizo antes o se reinició el bot).", [[("📅 Ver mi agenda", "cmd:agenda")]]
    db = SessionLocal()
    try:
        usuario = _usuario_del_bot(db)
        for p in pasos:
            datos = {k: v for k, v in p.items() if k not in ("op", "id")}
            if p["op"] == "recrear":
                db.add(models.Evento(**datos, personal=True, creado_por_id=usuario.id))
                continue
            e = db.get(models.Evento, p["id"])
            if e is None or not e.personal or e.creado_por_id != usuario.id:
                continue
            if p["op"] == "borrar":
                db.delete(e)
            else:
                for k, v in datos.items():
                    setattr(e, k, v)
        db.commit()
        return "↩️ Listo, dejé la agenda como estaba.", [[("📅 Ver mi agenda", "cmd:agenda")]]
    finally:
        db.close()


def _nota_con_fecha(respuesta: str, chat_id) -> Respuesta:
    """El dueño contestó con la fecha de una nota que no la traía."""
    pendiente = _notas_sin_fecha.pop(str(chat_id), None)
    if pendiente is None:
        return _ejecutar(_normalizar_comando(respuesta), chat_id)
    texto, botones = _guardar_notas(f"{respuesta.strip()}: {pendiente}", chat_id, dictado=False, pendiente=pendiente)
    if str(chat_id) in _notas_sin_fecha:  # tampoco encontró fecha: sigue esperando
        return "No entendí esa fecha. Probá con «mañana», «el viernes a las 10» o «el 20/11».", botones
    return texto, botones


def _boton_nota(accion: str, chat_id) -> Optional[Respuesta]:
    if accion in ("hoy", "manana"):
        pendiente = _notas_sin_fecha.pop(str(chat_id), None)
        if pendiente is None:
            return "Esa nota ya no está pendiente.", None
        return _guardar_notas(f"{'hoy' if accion == 'hoy' else 'mañana'}: {pendiente}", chat_id, dictado=False,
                              pendiente=pendiente)
    if accion in ("reintentar", "simple"):
        guardado = _notas_sin_ia.pop(str(chat_id), None)
        if guardado is None:
            return "Ese mensaje ya no está pendiente.", None
        texto, dictado = guardado
        return _guardar_notas(texto, chat_id, dictado=dictado, modo_simple=accion == "simple")
    if accion == "descartar":
        _notas_sin_fecha.pop(str(chat_id), None)
        _notas_sin_ia.pop(str(chat_id), None)
        return "Listo, no la anoté.", None
    if accion.startswith("borrar:"):
        return _borrar_nota(accion.split(":", 1)[1])
    if accion.startswith("deshacer:"):
        return _deshacer_cambios(accion.split(":", 1)[1])
    return None


def _borrar_nota(evento_id: str) -> Respuesta:
    if not evento_id.isdigit():
        return "No encontré esa nota.", None
    db = SessionLocal()
    try:
        usuario = _usuario_del_bot(db)
        e = db.get(models.Evento, int(evento_id))
        # Sólo eventos personales de la cuenta del bot: nunca uno institucional ni de otro usuario.
        if e is None or usuario is None or not e.personal or e.creado_por_id != usuario.id:
            return "No encontré esa nota (¿ya la borraste?).", [[("📅 Ver mi agenda", "cmd:agenda")]]
        titulo = e.titulo
        db.delete(e)
        db.commit()
        return f"🗑️ Borré «{titulo}».", [[("📅 Ver mi agenda", "cmd:agenda")]]
    finally:
        db.close()


def _agenda_proxima(incluir_institucionales: bool = False) -> Respuesta:
    """Las próximas fechas, ordenadas por día y hora, agrupadas por día."""
    db = SessionLocal()
    try:
        usuario = _usuario_del_bot(db)
        if usuario is None and not incluir_institucionales:
            return "No sé de qué cuenta hablás: falta TELEGRAM_USUARIO_EMAIL en el .env del bot.", None
        hoy = _ahora_argentina().date()
        hasta = hoy + timedelta(days=DIAS_AGENDA)
        propios = models.Evento.personal == True  # noqa: E712
        if usuario is not None:
            propios = propios & (models.Evento.creado_por_id == usuario.id)
        cond = (propios | (models.Evento.personal == False)) if incluir_institucionales else propios  # noqa: E712
        if usuario is None:
            cond = models.Evento.personal == False  # noqa: E712
        eventos = (db.query(models.Evento)
                   .filter(models.Evento.fecha >= hoy, models.Evento.fecha <= hasta).filter(cond).all())
        eventos.sort(key=lambda e: (e.fecha, e.hora_inicio is not None, e.hora_inicio))
        titulo = "📅 Tu agenda" + (" + calendario UTN" if incluir_institucionales else "")
        lineas = [titulo, f"Próximos {DIAS_AGENDA} días", "────────────────────────"]
        if not eventos:
            lineas.append("No tenés nada anotado. Mandame una nota de voz con una fecha y la agrego.")
        dia_actual = None
        for e in eventos[:MAX_AGENDA]:
            if e.fecha != dia_actual:
                dia_actual = e.fecha
                lineas.append(f"\n{notas_voz.describir_fecha(e.fecha, hoy)}")
            marca = "" if e.personal else " 🏫"
            lineas.append(f"  • {_horario(e.hora_inicio)} — {e.titulo}{marca}")
        if len(eventos) > MAX_AGENDA:
            lineas.append(f"\n…y {len(eventos) - MAX_AGENDA} más.")
        otro = ("👤 Sólo mis fechas", "cmd:agenda") if incluir_institucionales else ("🏫 Sumar calendario UTN", "cmd:agendatodo")
        return "\n".join(lineas), [[otro], [("🔄 Actualizar", "cmd:agendatodo" if incluir_institucionales else "cmd:agenda")]]
    finally:
        db.close()


def _procesar_voz(chat_id, file_id: str) -> None:
    """Corre en un hilo aparte: transcribir puede tardar y no debe frenar al bot."""
    try:
        audio = telegram_api.descargar_archivo(file_id)
        modo_pos = pos_ia.esta_activo(chat_id)
        pista = pos_ia.obtener_pista(_pedir_pos) if modo_pos else pos_ia.obtener_pista_mixta(_pedir_pos)
        texto = notas_voz.transcribir(audio, pista=pista)
        if not texto:
            _enviar(chat_id, ("No escuché nada en el audio. ¿Probás de nuevo?", None))
            return
        if modo_pos:
            _enviar(chat_id, pos_ia.procesar_texto(chat_id, texto, _pedir_pos, dictado=True))
            return
        # Audio suelto: detecta localmente si habla de productos/ventas del POS
        # sin exigir entrar antes a /posia (las notas con fecha siguen yendo a agenda).
        tiene_fecha = bool(notas_voz.extraer_notas(texto, _ahora_argentina()))
        if pos_ia.es_sobre_productos(texto, tiene_fecha=tiene_fecha):
            _enviar(chat_id, pos_ia.procesar_texto(chat_id, texto, _pedir_pos, dictado=True))
            return
        _enviar(chat_id, _guardar_notas(texto, chat_id))
    except notas_voz.TranscriptorCaido:
        _enviar(chat_id, ("⚠️ El transcriptor no responde. Revisá transcriptor-control.service en el servidor.", None))
    except Exception:
        logger.exception("Telegram: falló una nota de voz")
        _enviar(chat_id, ("No pude procesar la nota de voz. Revisá los logs del servidor.", None))


def _recibir_voz(mensaje: dict, chat_id) -> None:
    audio = mensaje.get("voice") or mensaje.get("audio") or mensaje.get("video_note") or {}
    if not audio.get("file_id"):
        return
    if (audio.get("duration") or 0) > DURACION_MAXIMA_VOZ:
        _enviar(chat_id, ("Ese audio es muy largo: mandame notas de hasta 10 minutos.", None))
        return
    _esperando.pop(str(chat_id), None)
    telegram_api.enviar_mensaje("🎙️ Escuchando tu nota de voz…", chat_id=chat_id)
    threading.Thread(target=_procesar_voz, args=(chat_id, audio["file_id"]), daemon=True, name="telegram-voz").start()


def _nav(seccion: Optional[str] = None) -> List[Tuple[str, str]]:
    """Fila de navegación: volver a la sección (si hay) y al inicio."""
    if seccion in SECCIONES:
        return [(f"⬅️ {SECCIONES[seccion][1]}", f"cmd:{seccion}"), ("🏠 Inicio", "cmd:servicios")]
    return [("🏠 Inicio", "cmd:servicios")]


def _nav_de(pantalla: str) -> List[Tuple[str, str]]:
    return _nav(SECCION_DE.get(pantalla))


def _en_pares(botones: List[Tuple[str, str]]) -> Botones:
    return [botones[i:i + 2] for i in range(0, len(botones), 2)]


def _resumen_equipo() -> str:
    partes = []
    try:
        up = sistema_info.uptime_segundos()
        if up is not None:
            partes.append(f"🟢 Servidor en línea hace {sistema_info.duracion(up)}")
        t = sistema_info.temperatura_cpu()
        if t is not None:
            partes.append(f"🌡️ {t:.0f} °C" + (" ⚠️" if t >= 85 else ""))
        b = sistema_info.bateria()
        if b and b.get("porcentaje") is not None:
            partes.append(("🔌" if b.get("enchufado") is not False else "🪫") + f" {b['porcentaje']}%")
    except Exception:
        logger.exception("Telegram: no se pudo armar el resumen del equipo")
    return " · ".join(partes)


def _menu_servicios() -> Respuesta:
    ahora = _ahora_argentina()
    saludo = "Buen día" if 6 <= ahora.hour < 13 else "Buenas tardes" if ahora.hour < 20 else "Buenas noches"
    fecha = f"{DIAS[ahora.weekday()]} {ahora.day} de {MESES[ahora.month - 1]}, {ahora:%H:%M}"
    lineas = ["🎛️ Centro de Control", f"{saludo} 👋 · {fecha}", LINEA]
    resumen = _resumen_equipo()
    if resumen:
        lineas += [resumen, ""]
    lineas.append("Elegí una sección 👇")
    return "\n".join(lineas), [
        [("📅 Mi agenda", "cmd:agenda"), ("🗓️ Hoy", "cmd:hoy")],
        [("🎓 Facultad", "cmd:facultad"), ("🖥️ Homelab", "cmd:homelab")],
        [("💼 Trabajo", "cmd:trabajo"), ("🤖 Agentes IA", "cmd:ia")],
        [("❓ Ayuda", "cmd:ayuda"), ("🔄 Actualizar", "cmd:servicios")],
    ]


def _menu_seccion(clave: str) -> Respuesta:
    icono, nombre, descripcion, botones = SECCIONES[clave]
    texto = f"{icono} {nombre}\n{LINEA}\n{descripcion}.\nElegí una opción 👇"
    return texto, _en_pares(botones) + [_nav()]


ARQUI_ONLINE_URL = os.environ.get("ARQUI_ONLINE_URL", "http://127.0.0.1:8766/status")
_ARQUI_GEO_CACHE: Dict[str, Tuple[float, str]] = {}
_ARQUI_GEO_TTL = 21600.0  # 6 horas


def _llamar_arqui_online(timeout: float = 2.0) -> Optional[dict]:
    try:
        req = urllib.request.Request(ARQUI_ONLINE_URL, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _ubicacion_ip(ip: str) -> str:
    ip = (ip or "").strip()
    if not ip:
        return "Ubicación desconocida"
    try:
        obj = ipaddress.ip_address(ip)
        if obj.is_private or obj.is_loopback:
            return "Red local"
    except ValueError:
        return "Ubicación desconocida"

    ahora = time.time()
    cached = _ARQUI_GEO_CACHE.get(ip)
    if cached and (ahora - cached[0]) < _ARQUI_GEO_TTL:
        return cached[1]

    url = (
        "http://ip-api.com/json/"
        + urllib.parse.quote(ip, safe="")
        + "?fields=status,city,regionName,country,isp"
    )
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=2.5) as r:
            data = json.loads(r.read().decode("utf-8"))
        if data.get("status") == "success":
            city = (data.get("city") or "").strip()
            region = (data.get("regionName") or "").strip()
            country = (data.get("country") or "").strip()
            isp = (data.get("isp") or "").strip()
            partes = []
            if city:
                partes.append(city)
            if region and region.lower() != city.lower():
                partes.append(region)
            if not partes and country:
                partes.append(country)
            elif country and country.lower() != "argentina":
                partes.append(country)
            loc = ", ".join(partes) if partes else "Ubicación desconocida"
            if isp:
                loc = f"{loc} ({isp})"
            _ARQUI_GEO_CACHE[ip] = (ahora, loc)
            return loc
    except Exception:
        pass
    return "Ubicación desconocida"


def _resumen_arqui_online() -> str:
    info = _llamar_arqui_online()
    if not isinstance(info, dict):
        return "👥 Sesiones conectadas ahora: no disponible"
    sesiones = info.get("sesiones")
    if not isinstance(sesiones, list):
        n = int(info.get("online") or 0)
        return f"👥 Sesiones conectadas ahora: {n}"
    n = len(sesiones)
    if n == 0:
        return "👥 Sesiones conectadas ahora: 0 (nadie conectado)"
    etiqueta = "sesión" if n == 1 else "sesiones"
    conteo: Dict[str, int] = {}
    for s in sesiones:
        loc = _ubicacion_ip(s.get("ip", "") if isinstance(s, dict) else "")
        conteo[loc] = conteo.get(loc, 0) + 1
    lineas = [f"👥 Sesiones conectadas ahora: {n} {etiqueta}"]
    for loc, cnt in conteo.items():
        sufijo = f" (×{cnt})" if cnt > 1 else ""
        lineas.append(f"• {loc}{sufijo}")
    return "\n".join(lineas)


def _menu_arqui() -> Respuesta:
    texto = (
        "📝 Práctica de teoría — Arquitectura de Computadoras\n"
        "────────────────────────\n"
        "Santo Grial U4 (Blue), U5 (MEI) y U6 (8088), con opción múltiple.\n\n"
        f"{_resumen_arqui_online()}\n\n"
        "Abrila desde el celular:\n"
        "https://arqui.matidevs.site\n\n"
        "Tip: en el navegador, Agregar a pantalla de inicio la deja como app."
    )
    return texto, [
        [("🔄 Actualizar", "cmd:arqui")],
        _nav_de("arqui"),
    ]


def _menu_visitas_progreso() -> Respuesta:
    db = SessionLocal()
    try:
        texto = visitas_progreso.texto_visitas(db)
    except Exception:
        logger.exception("Telegram: no se pudieron leer las visitas del progreso público")
        texto = "No pude leer las visitas de tu progreso público."
    finally:
        db.close()
    return texto, [
        [("🔄 Actualizar", "cmd:visitasprogreso")],
        [("⬅️ Qué Puedo Cursar", "cmd:qpc"), ("🏠 Inicio", "cmd:servicios")],
    ]


def _menu_portfolio() -> Respuesta:
    db = SessionLocal()
    try:
        texto = portfolio.texto_estadisticas(db)
    except Exception:
        logger.exception("Telegram: no se pudieron leer las visitas del portfolio")
        texto = "No pude leer las visitas del portfolio. Revisá los logs del servidor."
    finally:
        db.close()
    return texto, [
        [("🔐 Entrar al admin", "cmd:portfolioadmin"), ("🔄 Actualizar", "cmd:portfolio")],
        _nav_de("portfolio"),
    ]


def _portfolio_admin() -> Respuesta:
    """Pide a la API del portfolio un enlace de entrada al admin (un solo uso, 5 min)."""
    volver = [("⬅️ Volver al portfolio", "cmd:portfolio")]
    if not config.PORTFOLIO_CLAVE_INTERNA:
        return ("Falta PORTFOLIO_CLAVE_INTERNA en el .env del servidor: sin ella no puedo "
                "pedir enlaces al admin del portfolio.", [volver])
    try:
        req = urllib.request.Request(
            config.PORTFOLIO_API_URL.rstrip("/") + "/api/interno/enlace", data=b"", method="POST",
            headers={"X-Clave-Interna": config.PORTFOLIO_CLAVE_INTERNA, "User-Agent": "TelegramBot/1.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as r:
            datos = json.loads(r.read().decode("utf-8"))
        url, minutos = datos["url"], int(datos.get("vence_minutos", 5))
    except Exception as e:
        logger.warning("Telegram: no se pudo pedir el enlace del portfolio (%s)", e.__class__.__name__)
        return ("No pude generar el enlace: la API del portfolio no respondió. "
                "Revisá el contenedor portfolio-api-1 en el servidor.", [volver])
    texto = (
        "🔐 Admin del portfolio\n"
        "────────────────────────\n"
        "Tocá el botón para entrar a www.matidevs.site/admin sin código.\n\n"
        f"⏱️ Vence en {minutos} min y sirve una sola vez. No lo reenvíes: "
        "quien lo abra entra como vos."
    )
    return texto, [[("🔐 Abrir el admin", "url:" + url)], [("🔄 Otro enlace", "cmd:portfolioadmin")], volver]



INGLES_API_URL = os.environ.get("INGLES_API_URL", "http://127.0.0.1:8750")
INGLES_LAN_URL = "http://192.168.1.44:8750"
INGLES_TAILSCALE_URL = "http://100.107.211.46:8750"


def _llamar_ingles(ruta: str, timeout: float = 2.5) -> Optional[dict]:
    try:
        req = urllib.request.Request(
            INGLES_API_URL.rstrip("/") + ruta,
            method="GET",
            headers={"User-Agent": "TelegramBot/1.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _menu_ingles() -> Respuesta:
    datos = _llamar_ingles("/api/curriculum")
    if not datos:
        texto = (
            "🇬🇧 Inglés — Ruta de Verano\n"
            "────────────────────────\n"
            "Estado: 🔴 No respondió (revisá el contenedor ingles-verano-app)\n\n"
            f"🏠 Wi-Fi casa: {INGLES_LAN_URL}\n"
            f"📱 Tailscale: {INGLES_TAILSCALE_URL}"
        )
        return texto, [
            [("🔄 Reintentar", "cmd:ingles")],
            _nav_de("ingles"),
        ]

    s = datos.get("summary") or {}
    unidades = datos.get("units") or []
    activa = next((u for u in unidades if u.get("unlocked") and not u.get("completed")), unidades[0] if unidades else None)
    linea_activa = (
        f"• Siguiente: {activa['code']} — {activa['title']} (p.{activa['book_ref']['book_page']})\n"
        if activa and activa.get("book_ref")
        else ""
    )
    tutor = "Gemini IA" if s.get("ai_enabled") else "Evaluador local"
    texto = (
        "🇬🇧 Inglés — Ruta de Verano (B1+ → B2)\n"
        "────────────────────────\n"
        "Estado: 🟢 Activo\n"
        f"• Files superadas: {s.get('completed_units', 0)}/{s.get('total_units', 0)}\n"
        f"• Racha: {s.get('streak_current', 0)}d (máx {s.get('streak_best', 0)}d) · XP: {s.get('total_xp', 0)}\n"
        f"• Tarjetas SRS hoy: {s.get('due_srs_count', 0)}\n"
        f"• Meta de verano: faltan {s.get('days_remaining', 0)}d ({s.get('daily_goal_minutes', 45)} min/día)\n"
        f"• Tutor oral: {tutor}\n"
        f"{linea_activa}\n"
        f"🏠 Wi-Fi casa: {INGLES_LAN_URL}\n"
        f"📱 Tailscale: {INGLES_TAILSCALE_URL}\n\n"
        "Tip: en Chrome/Safari tocá 'Agregar a pantalla de inicio' para dejarla como app."
    )
    return texto, [
        [("🃏 Tarjetas de hoy", "cmd:inglesrepaso"), ("🔄 Actualizar", "cmd:ingles")],
        _nav_de("ingles"),
    ]


def _ingles_repaso() -> Respuesta:
    datos = _llamar_ingles("/api/srs/due?limit=5")
    volver = [("⬅️ Volver a Inglés", "cmd:ingles")]
    if not datos:
        return ("No pude consultar el mazo de Inglés ahora.", [[("🔄 Reintentar", "cmd:inglesrepaso")], volver])
    tarjetas = datos.get("cards") or []
    pendientes = int(datos.get("due_count", 0))
    if not tarjetas:
        return (
            "🇬🇧 Repaso SRS — Inglés\n"
            "────────────────────────\n"
            "🎉 ¡Al día por hoy! No te quedan tarjetas vencidas.",
            [[("🔄 Actualizar", "cmd:inglesrepaso")], volver],
        )
    lineas = [
        f"🇬🇧 Repaso rápido ({len(tarjetas)} de {pendientes} pendientes)",
        "────────────────────────",
    ]
    for i, c in enumerate(tarjetas, start=1):
        cat = "Error tuyo" if c.get("category") == "error_refuerzo" else str(c.get("category", "")).replace("_", " ")
        lineas.append(f"{i}. {c.get('front', '')} → {c.get('back', '')}")
        if c.get("example"):
            lineas.append(f"   Ej: {c['example'][:110]}")
        lineas.append(f"   [{c.get('unit_id', '')} · {cat}]")
    lineas.append(f"\nPara calificarlas y escuchar audio: {INGLES_TAILSCALE_URL}")
    return "\n".join(lineas), [[("🔄 Actualizar", "cmd:inglesrepaso")], volver]


def _menu_panel() -> Respuesta:
    texto = (
        "🖥️ Panel del Homelab\n"
        "────────────────────────\n"
        "Terminal, archivos, servicios y Docker desde el navegador.\n\n"
        "🏠 En casa (Wi-Fi):\n"
        "http://192.168.1.44:4382\n\n"
        "🔒 Sin login: solo funciona dentro de la red de casa. "
        "Tip: en el navegador, Agregar a pantalla de inicio lo instala como app."
    )
    return texto, [_nav_de("panel")]


def _menu_qpc() -> Respuesta:
    texto = (
        "📚 Qué Puedo Cursar\n"
        "────────────────────────\n"
        "Consultá tu plan de estudio, materias habilitadas y horarios:"
    )
    return texto, [
        [("📅 Hoy", "cmd:hoy"), ("📅 Mañana", "cmd:manana")],
        [("📖 Para cursar", "cmd:cursar"), ("👀 Visitas", "cmd:visitasprogreso")],
        [("📊 Estado del servicio", "cmd:qpcestado")],
        _nav_de("qpc"),
    ]


def _menu_mc() -> Respuesta:
    estado = _probar_panel_mc()
    icono = "🟢" if "disponible" in estado.lower() or "ok" in estado.lower() else "🔴"
    texto = (
        "⛏️ Servidor de Minecraft\n"
        "────────────────────────\n"
        f"Panel: {estado} {icono}\n\n"
        "Comandos directos:\n"
        "• /panelservidormc — Link del panel\n"
        "• /token — Solicitar código de acceso"
    )
    return texto, [
        [("🔗 Link del panel", "cmd:panelservidormc"), ("🔑 Código de acceso", "cmd:token")],
        _nav_de("mc"),
    ]


def _menu_pos() -> Respuesta:
    texto = (
        "💳 POS Takana\n"
        "────────────────────────\n"
        "Punto de venta y facturación.\n"
        "Nota: Los usuarios del sistema sólo se dan de alta desde acá."
    )
    return texto, [
        [("🤖 Asistente (voz o texto)", "posia:entrar")],
        [("👥 Usuarios", "cmd:posusuarios"), ("➕ Alta de usuario", "pos:alta")],
        [("🔍 Búsqueda IA", "cmd:posbusqueda"), ("📊 Estado", "cmd:posestado")],
        _nav_de("pos"),
    ]


# ─── Comandos ─────────────────────────────────────────────────────────────────

def _normalizar_comando(texto: str) -> str:
    """'/Mañana@MiBot extra' -> 'manana'."""
    primero = texto.strip().split()[0].lstrip("/").split("@")[0].lower() if texto.strip() else ""
    return unicodedata.normalize("NFKD", primero).encode("ascii", "ignore").decode("ascii")


def _es_del_dueno(chat_id) -> bool:
    return bool(config.TELEGRAM_CHAT_ID) and str(chat_id) == str(config.TELEGRAM_CHAT_ID).strip()


def responder(texto: str, chat_id) -> Optional[str]:
    """Texto de respuesta a un mensaje, o None si hay que ignorarlo."""
    r = responder_completo(texto, chat_id)
    return r[0] if r else None


def responder_completo(texto: str, chat_id) -> Optional[Respuesta]:
    """(texto, botones) de respuesta a un mensaje, o None si hay que ignorarlo."""
    if not _es_del_dueno(chat_id):
        return None
    esperando = _esperando.pop(str(chat_id), None)
    if esperando and not texto.strip().startswith("/"):
        if esperando[0] == "pos_alta":
            return _pos_alta_pedir_rol(texto)
        if esperando[0] in PASOS_CON_CONTRASENA:
            return _pos_recibir_contrasena(esperando, texto, chat_id)
        if esperando[0] == "agy_tarea":
            return _agentes_nueva(texto, chat_id)
        if esperando[0] == "agy_mas":
            return _agentes_mas(esperando[1], texto)
        if esperando[0] == "nota_fecha":
            return _nota_con_fecha(texto, chat_id)
    if pos_ia.esperando_sku(chat_id) and not texto.strip().startswith("/"):
        return pos_ia.recibir_sku(chat_id, texto, _pedir_pos)
    cmd_norm = _normalizar_comando(texto)
    if cmd_norm == "posia":
        partes = texto.strip().split(None, 1)
        if len(partes) > 1:
            threading.Thread(
                target=lambda: _enviar(chat_id, pos_ia.procesar_texto(chat_id, partes[1], _pedir_pos)),
                daemon=True, name="telegram-posia",
            ).start()
            return "⏳ Procesando pedido del POS…", None
        return pos_ia.entrar(chat_id)
    if pos_ia.esta_activo(chat_id) and not texto.strip().startswith("/"):
        threading.Thread(
            target=lambda: _enviar(chat_id, pos_ia.procesar_texto(chat_id, texto, _pedir_pos)),
            daemon=True, name="telegram-posia",
        ).start()
        return "⏳ Procesando pedido del POS…", None
    if cmd_norm == "tarea":
        partes = texto.strip().split(None, 1)
        return _agentes_nueva(partes[1] if len(partes) > 1 else "", chat_id)
    if _normalizar_comando(texto) == "anotar":
        partes = texto.strip().split(None, 1)
        if len(partes) < 2:
            return "Escribí qué anoto, por ejemplo:\n/anotar el viernes a las 10 dentista", None
        return _guardar_notas(partes[1], chat_id, dictado=False)
    # Un texto suelto (no comando) se trata como una nota de voz: puede anotar,
    # corregir o borrar. Sin Gemini, sólo si trae una fecha. Si no hay nada que
    # hacer, sigue como un comando cualquiera ("No entendí...").
    if not texto.strip().startswith("/"):
        if config.GEMINI_API_KEY or notas_voz.extraer_notas(texto, _ahora_argentina()):
            r = _guardar_notas(texto, chat_id, dictado=False, preguntar=False)
            if r:
                return r
    return _ejecutar(_normalizar_comando(texto), chat_id)


def _espera_contrasena(chat_id, texto: str) -> bool:
    """¿Este mensaje es una contraseña que el bot estaba esperando? (hay que borrarlo del chat)."""
    paso = _esperando.get(str(chat_id))
    return bool(paso) and paso[0] in PASOS_CON_CONTRASENA and not texto.strip().startswith("/")


def responder_boton(dato: str, chat_id) -> Optional[Respuesta]:
    """(texto, botones) al tocar un botón, o None si hay que ignorarlo."""
    if not _es_del_dueno(chat_id):
        return None
    _esperando.pop(str(chat_id), None)
    tipo, _, resto = dato.partition(":")
    if tipo == "cmd":
        return _ejecutar(resto, chat_id)
    if tipo == "pos":
        return _boton_pos(resto, chat_id)
    if tipo == "posia":
        return pos_ia.manejar_boton(resto, chat_id, _pedir_pos)
    if tipo == "streaming":
        return _boton_streaming(resto, chat_id)
    if tipo == "descargas":
        return _boton_descargas(resto)
    if tipo == "campus":
        return _boton_campus(resto, chat_id)
    if tipo == "agentes":
        return _boton_agentes(resto, chat_id)
    if tipo == "agy2":
        return _boton_agy2(resto, chat_id)
    if tipo == "artex":
        return _boton_artex(resto, chat_id)
    if tipo == "nota":
        return _boton_nota(resto, chat_id)
    return None


COMANDOS_CON_BASE = ("hoy", "manana", "cursar", "estado", "pc", "consumo", "qpcestado")


def _ejecutar(comando: str, chat_id) -> Respuesta:
    if comando in ("start", "menu", "inicio"):
        return _menu_servicios()
    if comando in ("ayuda", "help"):
        return AYUDA, [_nav()]
    if comando in SECCIONES:
        return _menu_seccion(comando)
    if comando in ("cancelar", "salir"):
        if pos_ia.esperando_sku(chat_id):
            pos_ia.limpiar_sku(chat_id)
            return "Carga de código cancelada.", None
        if pos_ia.esta_activo(chat_id):
            return pos_ia.salir(chat_id)
        if comando == "cancelar":
            return "Listo, cancelado.", None
    menus = {"servicios": _menu_servicios, "qpc": _menu_qpc, "mc": _menu_mc, "pos": _menu_pos,
             "posusuarios": _pos_usuarios, "posbusqueda": _pos_busqueda, "streaming": _menu_streaming,
             "descargas": _menu_descargas, "artex": _menu_artex,
             "campus": _menu_campus, "agentes": _menu_agentes, "agy2": _menu_agy2,
             "panel": _menu_panel, "arqui": _menu_arqui, "ingles": _menu_ingles, "inglesrepaso": _ingles_repaso,
             "portfolio": _menu_portfolio, "portfolioadmin": _portfolio_admin,
             "visitasprogreso": _menu_visitas_progreso, "visitas": _menu_visitas_progreso}
    if comando in menus:
        return menus[comando]()
    if comando in ("agenda", "fechas", "agendatodo"):
        return _agenda_proxima(incluir_institucionales=comando == "agendatodo")
    if comando in ("vencimientos", "campusvencimientos"):
        return _boton_campus("vencimientos", chat_id)
    if comando in ("materias", "campusmaterias"):
        return _boton_campus("materias", chat_id)
    if comando == "posalta":
        return _pos_alta_inicio(chat_id)
    simples = {"panelservidormc": _panel_mc, "token": _token_panel, "posestado": _pos_estado}
    if comando in simples:
        return simples[comando](), BOTONES_DE.get(comando)
    if comando not in COMANDOS_CON_BASE:
        return "No entendí ese comando 🤔\nUsá los botones o escribí /ayuda.", _menu_servicios()[1]
    respuesta = _ejecutar_con_base(comando)
    return respuesta[0], BOTONES_DE.get(comando, [_nav()])


# Botones al pie de las respuestas de los comandos sueltos, para seguir navegando.
BOTONES_DE: Dict[str, Botones] = {
    "hoy": [[("📅 Mañana", "cmd:manana"), ("📖 Para cursar", "cmd:cursar")], [("⬅️ Qué Puedo Cursar", "cmd:qpc")] + _nav()],
    "manana": [[("📅 Hoy", "cmd:hoy"), ("📖 Para cursar", "cmd:cursar")], [("⬅️ Qué Puedo Cursar", "cmd:qpc")] + _nav()],
    "cursar": [[("📅 Hoy", "cmd:hoy"), ("📅 Mañana", "cmd:manana")], [("⬅️ Qué Puedo Cursar", "cmd:qpc")] + _nav()],
    "qpcestado": [[("🔄 Actualizar", "cmd:qpcestado")], [("⬅️ Qué Puedo Cursar", "cmd:qpc")] + _nav()],
    "pc": [[("🔄 Actualizar", "cmd:pc"), ("⚡ Consumo", "cmd:consumo")], _nav_de("pc")],
    "consumo": [[("🔄 Actualizar", "cmd:consumo"), ("💻 Equipo", "cmd:pc")], _nav_de("consumo")],
    "estado": [[("🔄 Actualizar", "cmd:estado")], _nav()],
    "panelservidormc": [[("🔑 Código de acceso", "cmd:token")], [("⬅️ Minecraft", "cmd:mc")] + _nav()],
    "token": [[("🔗 Link del panel", "cmd:panelservidormc")], [("⬅️ Minecraft", "cmd:mc")] + _nav()],
    "posestado": [[("🔄 Actualizar", "cmd:posestado")], [("⬅️ POS", "cmd:pos")] + _nav()],
}


def _ejecutar_con_base(comando: str) -> Respuesta:

    db = SessionLocal()
    try:
        if comando == "hoy":
            return _agenda(db, _ahora_argentina().date(), "hoy"), None
        if comando == "manana":
            return _agenda(db, (_ahora_argentina() + timedelta(days=1)).date(), "mañana"), None
        if comando == "cursar":
            return _cursar(db), None
        if comando == "pc":
            return _equipo(), None
        if comando == "consumo":
            lineas = sistema_info.describir_consumo()
            texto = ("\n".join(["Consumo del equipo", "────────────────────────"] + lineas) if lineas else "Este equipo no informa su consumo.")
            return texto, None
        if comando == "qpcestado":
            return _servicios(db), None
        return _servicios(db) + "\n\n" + _equipo(), None
    except Exception:
        logger.exception("Telegram: falló el comando %s", comando)
        return "Algo falló procesando ese comando. Revisá los logs del servidor.", None
    finally:
        db.close()


# ─── Polling ──────────────────────────────────────────────────────────────────

def _enviar(chat_id, respuesta: Respuesta) -> None:
    texto, botones = respuesta
    print(f"[BOT_AUDIT] Enviando a chat_id={chat_id} (con_botones={bool(botones)}): {texto[:40]!r}", flush=True)
    if botones:
        telegram_api.enviar_mensaje(texto, chat_id=chat_id, botones=botones)
    else:
        telegram_api.enviar_mensaje(texto, chat_id=chat_id)


def _procesar_update(update: dict) -> None:
    boton = update.get("callback_query")
    if boton:
        _procesar_boton(boton)
        return
    mensaje = update.get("message") or {}
    texto = mensaje.get("text")
    chat = mensaje.get("chat") or {}
    if "id" not in chat or time.time() - mensaje.get("date", 0) > EDAD_MAXIMA_MENSAJE:
        return
    if not texto:
        if _es_del_dueno(chat["id"]) and any(k in mensaje for k in ("voice", "audio", "video_note")):
            print(f"[BOT_AUDIT] Nota de voz recibida id={mensaje.get('message_id')}", flush=True)
            _recibir_voz(mensaje, chat["id"])
        return
    # Una contraseña escrita se borra del chat antes de contestar.
    borrar = _es_del_dueno(chat["id"]) and _espera_contrasena(chat["id"], texto)
    borrado = borrar and telegram_api.borrar_mensaje(chat["id"], mensaje.get("message_id"))
    print(f"[BOT_AUDIT] Mensaje recibido id={mensaje.get('message_id')} texto={texto!r}", flush=True)
    respuesta = responder_completo(texto, chat["id"])
    if respuesta and borrar and not borrado:
        respuesta = (respuesta[0] + "\n\nNo pude borrar tu mensaje con la contraseña: borralo vos.", respuesta[1])
    if respuesta:
        _enviar(chat["id"], respuesta)


def _procesar_boton(boton: dict) -> None:
    chat = (boton.get("message") or {}).get("chat") or {}
    if "id" not in chat or not _es_del_dueno(chat["id"]):
        return  # de un chat ajeno: ni se contesta
    telegram_api.responder_boton(boton.get("id", ""))
    respuesta = responder_boton(boton.get("data") or "", chat["id"])
    if not respuesta:
        return
    # El menú cambia en el lugar (no llena el chat). Si no se puede (mensaje muy
    # viejo, por ejemplo), se manda uno nuevo como antes.
    message_id = (boton.get("message") or {}).get("message_id")
    texto, botones = respuesta
    if message_id and telegram_api.editar_mensaje(chat["id"], message_id, texto, botones):
        return
    _enviar(chat["id"], respuesta)


def _loop(detener: threading.Event) -> None:
    telegram_api.configurar_comandos(COMANDOS_MENU)
    offset = None
    espera = 5
    while not detener.is_set():
        try:
            updates = telegram_api.obtener_updates(offset, timeout=30)
            espera = 5
        except telegram_api.ConflictoPolling:
            detener.wait(15)
            continue
        except telegram_api.TokenInvalido:
            logger.error("Telegram: el token del bot fue rechazado; el bot se detiene.")
            return
        except Exception as e:
            logger.warning("Telegram: error consultando updates (%s: %s)", e.__class__.__name__, repr(getattr(e, "reason", ""))[:80])
            detener.wait(espera)
            espera = min(espera * 2, 300)
            continue
        for update in updates:
            offset = update["update_id"] + 1
            try:
                _procesar_update(update)
            except Exception:
                logger.exception("Telegram: falló procesando un mensaje")


def _procesar_energia(estado: dict, b: Optional[dict], umbral_bajo: int = 20) -> List[str]:
    """Una lectura de la batería -> avisos a mandar. `estado` guarda lo que se
    recuerda entre lecturas. El primer estado se fija sin avisar, y un cambio
    sólo se confirma si aparece en dos lecturas seguidas (así un parpadeo del
    sensor no dispara una falsa alarma de corte de luz)."""
    if b is None:
        return []
    ahora = b.get("estado") == "Discharging"
    pct = b.get("porcentaje")
    avisos: List[str] = []
    if estado.get("confirmado") is None:
        estado["confirmado"] = ahora
    elif ahora != estado["confirmado"]:
        if estado.get("candidato") == ahora:
            estado["confirmado"], avisos = sistema_info.evaluar_energia(estado["confirmado"], b)
            estado["candidato"] = None
            estado["bajo_avisado"] = False
        else:
            estado["candidato"] = ahora
    else:
        estado["candidato"] = None
    if estado["confirmado"] and pct is not None and pct <= umbral_bajo and not estado.get("bajo_avisado"):
        avisos.append(f"Batería baja: {pct}%. Si no vuelve la corriente, el servidor se apaga pronto.")
        estado["bajo_avisado"] = True
    return avisos


def _vigilar_energia(detener: threading.Event, intervalo: int = 30) -> None:
    """Avisa por Telegram cuando se corta o vuelve la luz y cuando la batería
    queda baja. Si el equipo no tiene batería no hace nada."""
    if sistema_info.bateria() is None:
        return
    estado: dict = {}
    while True:
        try:
            for aviso in _procesar_energia(estado, sistema_info.bateria()):
                telegram_api.enviar_mensaje(aviso)
        except Exception:
            logger.exception("Telegram: falló la vigilancia de energía")
        if detener.wait(intervalo):
            return


def _procesar_temperatura(estado: dict, temp: Optional[float], umbral: int = 90, normal: int = 80, lecturas: int = 5) -> List[str]:
    """Una lectura de la temperatura de la CPU -> avisos a mandar. Sólo avisa si
    se mantiene >= `umbral` durante `lecturas` lecturas seguidas (con una cada
    30 s son ~2 minutos): un pico corto es normal, por ejemplo al empezar una
    carga el firmware deja subir la CPU unos 27 s antes de aplicar el límite de
    potencia. Avisa una vez por episodio, y una vez más cuando baja de `normal`."""
    if temp is None:
        return []
    avisos: List[str] = []
    if temp >= umbral:
        estado["calientes"] = estado.get("calientes", 0) + 1
        if estado["calientes"] >= lecturas and not estado.get("avisado"):
            avisos.append(f"CPU caliente: {temp:.0f} °C sostenidos por más de 2 minutos. Revisá la ventilación y qué está usando el equipo (/pc).")
            estado["avisado"] = True
    else:
        estado["calientes"] = 0
        if estado.get("avisado") and temp < normal:
            avisos.append(f"La temperatura de la CPU volvió a la normalidad ({temp:.0f} °C).")
            estado["avisado"] = False
    return avisos


def _vigilar_temperatura(detener: threading.Event, intervalo: int = 30) -> None:
    """Avisa por Telegram si la CPU se queda caliente de forma sostenida. Si el
    equipo no expone la temperatura no hace nada."""
    if sistema_info.temperatura_cpu() is None:
        return
    estado: dict = {}
    while True:
        try:
            for aviso in _procesar_temperatura(estado, sistema_info.temperatura_cpu()):
                telegram_api.enviar_mensaje(aviso)
        except Exception:
            logger.exception("Telegram: falló la vigilancia de temperatura")
        if detener.wait(intervalo):
            return


def iniciar_bot() -> Optional[threading.Thread]:
    """Arranca el hilo del bot si está configurado. Devuelve el hilo, o None."""
    if not telegram_api.esta_configurado():
        logger.info("Bot de Telegram sin configurar (falta token o chat id): no se inicia.")
        return None
    detener = threading.Event()
    hilo = threading.Thread(target=_loop, args=(detener,), daemon=True, name="telegram-bot")
    hilo.start()
    threading.Thread(target=_vigilar_energia, args=(detener,), daemon=True, name="telegram-energia").start()
    threading.Thread(target=_vigilar_temperatura, args=(detener,), daemon=True, name="telegram-temperatura").start()
    threading.Thread(target=_vigilar_agentes, args=(detener,), daemon=True, name="telegram-agentes").start()
    logger.info("Bot de Telegram iniciado.")
    return hilo
