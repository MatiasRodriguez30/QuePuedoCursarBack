"""Registro de visitas del portfolio (ver app/portfolio.py). Las estadísticas
no se exponen por la API: se ven sólo en el bot de Telegram (/portfolio)."""
import json
import logging

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session

from app import portfolio
from app.database import get_db

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/portfolio", tags=["portfolio"])

TAMANO_MAXIMO = 2048


@router.post("/visita", status_code=204)
async def registrar_visita(request: Request, db: Session = Depends(get_db)):
    """La página lo llama con navigator.sendBeacon (cuerpo text/plain con JSON:
    así el navegador no hace preflight de CORS). Siempre responde 204: una
    visita que no se pudo contar no le importa a quien está mirando."""
    cuerpo = await request.body()
    datos = {}
    if len(cuerpo) <= TAMANO_MAXIMO:
        try:
            datos = json.loads(cuerpo or b"{}")
        except ValueError:
            datos = {}
    if not isinstance(datos, dict):
        datos = {}
    ip = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "")
    try:
        portfolio.registrar_visita(
            db,
            ip=ip,
            user_agent=request.headers.get("user-agent", ""),
            ruta=str(datos.get("ruta") or "/"),
            referente=str(datos.get("ref") or ""),
            pais=request.headers.get("cf-ipcountry"),
        )
    except Exception:
        logger.exception("Portfolio: no se pudo guardar la visita")
    return Response(status_code=204)
