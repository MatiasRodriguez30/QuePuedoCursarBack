"""
Carga variables de entorno desde un archivo .env en la raíz del proyecto
(si existe), sin depender de python-dotenv. Parser deliberadamente simple:
líneas KEY=VALUE, ignora comentarios (#) y líneas vacías. No pisa variables
que ya estén seteadas en el entorno real (esas tienen prioridad).
"""
import os
from pathlib import Path

_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def _cargar_env():
    if not _ENV_PATH.exists():
        return
    for linea in _ENV_PATH.read_text(encoding="utf-8").splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, _, valor = linea.partition("=")
        clave = clave.strip()
        valor = valor.strip().strip('"').strip("'")
        os.environ.setdefault(clave, valor)


_cargar_env()

RESEND_API_KEY = os.environ.get("RESEND_API_KEY")
MAIL_FROM = os.environ.get("MAIL_FROM", "Qué Puedo Cursar <no-reply@matidevs.site>")
FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://app.matidevs.site")

# Bot de Telegram (ver app/telegram_api.py y app/telegram_bot.py). Sin token
# o sin chat id, el bot simplemente no arranca y los avisos no se envían.
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
# Cuenta de Qué Puedo Cursar a la que responde el bot (/hoy, /cursar...).
TELEGRAM_USUARIO_EMAIL = os.environ.get("TELEGRAM_USUARIO_EMAIL", "")
# Agenda por voz (app/notas_voz.py): Gemini entiende el texto dictado y arma los eventos.
# Sin clave (o si Gemini falla) se usa el extractor por reglas. A Google le llega sólo el texto, nunca el audio.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
# Se le pregunta a todos a la vez y gana el primero que contesta: en el plan gratis cualquier modelo puede dar 503 (alta demanda) o colgarse.
# Los alias genéricos (gemini-flash, gemini-pro) no existen en la API; gemini-flash-latest se colgaba.
GEMINI_MODELOS = [m.strip() for m in os.environ.get(
    "GEMINI_MODELOS", "gemini-3.5-flash,gemini-3.6-flash,gemini-3.7-flash,gemini-3-flash-preview,gemini-3.5-flash-lite,gemini-flash-lite-latest").split(",") if m.strip()]
# Dominio público de la API: el bot lo consulta en /servicios (prueba de punta a punta).
API_PUBLICA_URL = os.environ.get("API_PUBLICA_URL", "https://quepuedocursar.matidevs.site")
# Panel de administración del servidor de Minecraft (corre en el mismo servidor, SOLO en la red de casa / Tailscale): el bot da el
# link (/panelservidormc) y le pide el código de acceso por Telegram (/token). El usuario es el del panel, no el de esta app.
PANEL_MC_URL = os.environ.get("PANEL_MC_URL", "https://192.168.1.44:8443")
PANEL_MC_URL_TAILSCALE = os.environ.get("PANEL_MC_URL_TAILSCALE", "https://100.107.211.46:8443")
PANEL_MC_USUARIO = os.environ.get("PANEL_MC_USUARIO", "Leciloft")
# POS Takana (corre en el mismo servidor): el bot es el ÚNICO lugar donde se dan de alta sus usuarios, por rutas
# internas que sólo aceptan pedidos locales con POS_INTERNO_TOKEN (= el INTERNO_TOKEN del .env del POS).
POS_API_URL = os.environ.get("POS_API_URL", "http://127.0.0.1:8060")
POS_PUBLICA_URL = os.environ.get("POS_PUBLICA_URL", "https://posapi.matidevs.site")
POS_INTERNO_TOKEN = os.environ.get("POS_INTERNO_TOKEN", "")
# Portfolio (matidevs.site): sal secreta para el hash de visitantes (ver app/portfolio.py);
# sin ella se usa el token del bot.
PORTFOLIO_SAL = os.environ.get("PORTFOLIO_SAL", "")
# API del portfolio (mismo servidor, /srv/datos/portfolio): el bot le pide enlaces de
# entrada de un solo uso al admin de www.matidevs.site con una clave compartida.
PORTFOLIO_API_URL = os.environ.get("PORTFOLIO_API_URL", "http://127.0.0.1:8095")
PORTFOLIO_CLAVE_INTERNA = os.environ.get("PORTFOLIO_CLAVE_INTERNA", "")
# Tablero de agentes agy (corre en el mismo servidor, en /srv/datos/orquestador-agy): el bot lo prende, apaga y da su
# link a través de agy-kanban-control, que escucha sólo en 127.0.0.1.
AGENTES_CONTROL_URL = os.environ.get("AGENTES_CONTROL_URL", "http://127.0.0.1:47998")
