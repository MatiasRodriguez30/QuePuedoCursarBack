"""
Cliente mínimo de la API de bots de Telegram, sólo con `urllib` de la
librería estándar (igual que app/email_utils.py): en la tablet no se puede
compilar nada, así que se evita sumar `python-telegram-bot` y compañía.

Nunca loguea ni devuelve el token: viaja sólo en la URL de cada pedido, y los
mensajes de error que se registran no incluyen la URL.
"""
import json
import logging
import urllib.error
import urllib.request
from typing import List, Optional, Tuple

from app import config

logger = logging.getLogger(__name__)

API = "https://api.telegram.org/bot{token}/{metodo}"
LIMITE_MENSAJE = 3500  # Telegram corta en 4096; se deja margen


class ConflictoPolling(Exception):
    """Otro proceso está haciendo getUpdates con el mismo token (HTTP 409).
    Pasa un rato después de reiniciar el servidor, hasta que el pedido largo
    del proceso anterior expira."""


class TokenInvalido(Exception):
    """Telegram rechazó el token (HTTP 401): reintentar no sirve."""


def esta_configurado() -> bool:
    return bool(config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID)


def _pedir(metodo: str, datos: dict, timeout: float) -> dict:
    url = API.format(token=config.TELEGRAM_BOT_TOKEN, metodo=metodo)
    req = urllib.request.Request(url, data=json.dumps(datos).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "QuePuedoCursar/1.0 (+https://matidevs.site)")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # e.read() es el JSON de error de Telegram; no incluye el token.
        if e.code == 409:
            raise ConflictoPolling()
        if e.code == 401:
            raise TokenInvalido()
        raise


def _boton(texto: str, dato: str) -> dict:
    if dato.startswith("url:"):
        return {"text": texto, "url": dato[4:]}
    return {"text": texto, "callback_data": dato}


def enviar_mensaje(texto: str, chat_id: Optional[str] = None, botones: Optional[List[List[Tuple[str, str]]]] = None) -> bool:
    """Manda un mensaje de texto plano. Devuelve True si Telegram lo aceptó.
    Nunca levanta excepciones: un aviso que falla no debe romper a quien lo
    llama (el deploy, el recordatorio de las 21:00, etc.).

    `botones`: filas de (texto, dato) que se muestran como botones debajo del
    mensaje; al tocar uno llega un callback_query con ese dato (máx. 64 bytes).
    Si el dato empieza con "url:", el botón abre ese enlace en vez de volver al bot."""
    destino = chat_id or config.TELEGRAM_CHAT_ID
    if not config.TELEGRAM_BOT_TOKEN or not destino:
        return False
    datos = {"chat_id": destino, "text": texto[:LIMITE_MENSAJE]}
    if botones:
        datos["reply_markup"] = _teclado(botones)
    try:
        r = _pedir("sendMessage", datos, timeout=10)
        return bool(r.get("ok"))
    except Exception as e:
        logger.warning("Telegram: no se pudo enviar el mensaje (%s: %s)", e.__class__.__name__, repr(getattr(e, "reason", ""))[:80])
        return False


def _teclado(botones: List[List[Tuple[str, str]]]) -> dict:
    return {"inline_keyboard": [[_boton(t, d) for t, d in fila] for fila in botones]}


def editar_mensaje(chat_id, message_id, texto: str, botones: Optional[List[List[Tuple[str, str]]]] = None) -> bool:
    """Reemplaza el texto y los botones de un mensaje del bot (al tocar un botón
    el menú cambia en el lugar, sin llenar el chat de mensajes). Devuelve True si
    quedó como se pidió (también si ya estaba igual); False si hay que mandar uno
    nuevo. Nunca levanta excepciones."""
    if not message_id:
        return False
    datos = {"chat_id": chat_id, "message_id": message_id, "text": texto[:LIMITE_MENSAJE],
             "reply_markup": _teclado(botones or [])}
    try:
        return bool(_pedir("editMessageText", datos, timeout=10).get("ok"))
    except urllib.error.HTTPError as e:
        try:
            detalle = e.read().decode("utf-8", "replace")
        except Exception:
            detalle = ""
        if e.code == 400 and "message is not modified" in detalle:
            return True
        logger.info("Telegram: no se pudo editar un mensaje (HTTP %s)", e.code)
        return False
    except Exception as e:
        logger.warning("Telegram: no se pudo editar un mensaje (%s)", e.__class__.__name__)
        return False


def configurar_comandos(comandos: List[Tuple[str, str]]) -> bool:
    """Carga la lista que Telegram muestra al tocar «/» o el botón Menú.
    Nunca levanta excepciones."""
    try:
        datos = {"commands": [{"command": c, "description": d} for c, d in comandos]}
        return bool(_pedir("setMyCommands", datos, timeout=10).get("ok"))
    except Exception as e:
        logger.warning("Telegram: no se pudo cargar el menú de comandos (%s)", e.__class__.__name__)
        return False


def borrar_mensaje(chat_id, message_id) -> bool:
    """Borra un mensaje del chat (en un chat privado el bot puede borrar los
    del usuario, hasta 48 h después). Devuelve True si se borró; nunca levanta
    excepciones."""
    if not message_id:
        return False
    try:
        return bool(_pedir("deleteMessage", {"chat_id": chat_id, "message_id": message_id}, timeout=10).get("ok"))
    except Exception as e:
        logger.warning("Telegram: no se pudo borrar un mensaje (%s)", e.__class__.__name__)
        return False


def responder_boton(callback_id: str) -> None:
    """Avisa a Telegram que se atendió el toque de un botón (si no, el botón
    queda 'cargando' en el celular). Nunca levanta excepciones."""
    try:
        _pedir("answerCallbackQuery", {"callback_query_id": callback_id}, timeout=10)
    except Exception as e:
        logger.warning("Telegram: no se pudo responder el botón (%s)", e.__class__.__name__)


ARCHIVO = "https://api.telegram.org/file/bot{token}/{ruta}"
MAX_ARCHIVO = 20 * 1024 * 1024  # la API de bots no deja bajar archivos más grandes


def descargar_archivo(file_id: str, timeout: float = 60) -> bytes:
    """Baja un archivo que mandaron al bot (una nota de voz, por ejemplo).
    Levanta excepción si no se puede: quien llama decide qué contestar. Los
    errores no incluyen la URL (lleva el token)."""
    r = _pedir("getFile", {"file_id": file_id}, timeout=15)
    ruta = (r.get("result") or {}).get("file_path")
    if not r.get("ok") or not ruta:
        raise RuntimeError("Telegram no devolvió la ruta del archivo")
    url = ARCHIVO.format(token=config.TELEGRAM_BOT_TOKEN, ruta=ruta)
    req = urllib.request.Request(url, headers={"User-Agent": "QuePuedoCursar/1.0 (+https://matidevs.site)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            datos = resp.read(MAX_ARCHIVO + 1)
    except urllib.error.URLError as e:
        raise RuntimeError(f"no se pudo bajar el archivo ({e.__class__.__name__})") from None
    if len(datos) > MAX_ARCHIVO:
        raise RuntimeError("archivo demasiado grande")
    return datos


def obtener_updates(offset: Optional[int], timeout: int = 30) -> List[dict]:
    """getUpdates con long polling. `offset` = id del último update + 1."""
    datos = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
    if offset is not None:
        datos["offset"] = offset
    r = _pedir("getUpdates", datos, timeout=timeout + 10)
    return r.get("result", [])
