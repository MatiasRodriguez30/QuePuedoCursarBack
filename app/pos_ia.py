"""
Asistente del POS Takana en Telegram (/posia).

Reutiliza toda la lógica de IA de TakanaPOS por las rutas internas
(`/api/interno/ai/*`), protegidas con `X-Interno-Token` en 127.0.0.1.
Mientras el chat está en modo `/posia`, los audios y textos van al POS en lugar
de la agenda personal.
"""
import re
import secrets
import threading
import time
import unicodedata
from typing import Callable, Dict, List, Optional, Set, Tuple

Botones = List[List[Tuple[str, str]]]
Respuesta = Tuple[str, Optional[Botones]]
PedirPos = Callable[..., Tuple[Optional[dict], Optional[str]]]

_lock = threading.Lock()
_activos: Set[str] = set()
_historial: Dict[str, List[dict]] = {}
_propuestas: Dict[str, dict] = {}
_esperando_sku: Dict[str, Tuple[int, int]] = {}
_MAX_PROPUESTAS = 30
_MAX_HISTORIAL = 4
_CACHE_PISTA_TTL = 6 * 3600  # 6 horas

_pista_cache: Optional[str] = None
_marcas_fon_cache: Set[str] = set()
_pista_ts: float = 0.0

_BTN_SALIR = ("Salir del asistente", "posia:salir")

_CLAVES_POS = {
    "producto", "productos", "precio", "precios", "stock", "sku",
    "presentacion", "presentaciones", "kilo", "kilos", "kg", "kgs",
    "bolsa", "bolsas", "petshop", "forrajeria", "takana", "pos",
    "categoria", "categorias", "etiqueta", "etiquetas", "alimento", "balanceado",
    "subile", "subilo", "bajale", "bajalo", "aumentale", "actualizale", "cambiale",
}
_FRASES_POS = (
    "codigo de barra", "codigos de barra", "dar de baja", "da de baja",
    "cuanto sale", "cuanto esta", "cuanto cuesta", "cuanto vale",
    "nuevo producto", "crear producto", "crea un producto",
    "baja el producto", "subir el precio", "bajar el precio",
    "cambiar el precio", "actualizar el precio", "modificar el precio",
)
_CLAVES_VENTAS_POS = {
    "venta", "ventas", "vendido", "vendidos", "vendimos", "facturado",
    "facturacion", "facturamos", "caja", "recaudado", "recaudamos",
    "medio de pago", "medios de pago", "transferencia", "efectivo",
}
_CLAVES_RECORDATORIO = (
    "recordame", "recorda", "acordate", "anotame", "agendame", "apuntame",
    "parcial", "final", "examen", "dentista", "medico", "turno", "clase",
    "cursar", "reunion", "cumple", "cumpleanos", "entrega", "facultad",
)


def _normalizar(texto: str) -> str:
    sin = unicodedata.normalize("NFD", (texto or "").lower())
    limpio = "".join(c for c in sin if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9\s]", " ", limpio)


def _fonetico(texto: str) -> str:
    t = _normalizar(texto)
    t = t.replace("h", "").replace("v", "b").replace("z", "s")
    t = re.sub(r"c([ei])", r"s\1", t)
    return t.replace("ll", "y").replace("qu", "k").replace("w", "b").replace("k", "c")


def _pesos(valor) -> str:
    try:
        num = float(valor)
    except (TypeError, ValueError):
        num = 0.0
    if num == int(num):
        return f"${int(num):,}".replace(",", ".")
    entero, dec = f"{num:,.2f}".split(".")
    return f"${entero.replace(',', '.')},{dec}"


def esta_activo(chat_id) -> bool:
    with _lock:
        return str(chat_id) in _activos


def esperando_sku(chat_id) -> bool:
    with _lock:
        return str(chat_id) in _esperando_sku


def limpiar_sku(chat_id) -> None:
    with _lock:
        _esperando_sku.pop(str(chat_id), None)


def entrar(chat_id) -> Respuesta:
    cid = str(chat_id)
    with _lock:
        _activos.add(cid)
        _esperando_sku.pop(cid, None)
    texto = (
        "Asistente POS Takana activado.\n"
        "────────────────────────\n"
        "Mandame un audio o mensaje de texto para consultar precios, crear, "
        "modificar o dar de baja productos.\n"
        "• Ningún cambio se guarda sin tu confirmación.\n"
        "• Mientras esté activo, tus audios van al POS (no a tu agenda).\n"
        "• Para salir: tocá el botón o escribí /cancelar."
    )
    return texto, [[_BTN_SALIR]]


def salir(chat_id) -> Respuesta:
    cid = str(chat_id)
    with _lock:
        _activos.discard(cid)
        _historial.pop(cid, None)
        _esperando_sku.pop(cid, None)
    return (
        "Saliste del Asistente POS. Tus notas de voz vuelven a ir a tu agenda.",
        [[("POS Takana", "cmd:pos"), ("Servicios", "cmd:servicios")]],
    )


def _actualizar_cache_pista(pista: str) -> None:
    global _pista_cache, _marcas_fon_cache, _pista_ts
    marcas: Set[str] = set()
    parte = pista.split("Marcas y productos:", 1)[1] if "Marcas y productos:" in pista else ""
    for tok in re.findall(r"[A-Za-zÁÉÍÓÚáéíóúÑñ0-9]+", parte):
        f = _fonetico(tok).strip()
        if len(f) >= 4 and not f.isdigit():
            marcas.add(f)
    with _lock:
        _pista_cache = pista
        _marcas_fon_cache = marcas
        _pista_ts = time.time()


def obtener_pista(pedir_pos: PedirPos, forzar: bool = False) -> Optional[str]:
    with _lock:
        if not forzar and _pista_cache and (time.time() - _pista_ts) < _CACHE_PISTA_TTL:
            return _pista_cache
    datos, err = pedir_pos("GET", "/api/interno/ai/pista", timeout=10)
    if err or not isinstance(datos, dict):
        with _lock:
            return _pista_cache
    pista = (datos.get("pista") or "").strip()
    if pista:
        _actualizar_cache_pista(pista)
        return pista
    return None


def obtener_pista_mixta(pedir_pos: PedirPos) -> str:
    """Combina pista de agenda + marcas del POS para audios sueltos fuera de /posia."""
    base_agenda = "Recordatorio: el jueves 13 de noviembre a las 18:30 tengo parcial. Mañana a las 9 dentista. "
    pista_pos = obtener_pista(pedir_pos)
    if not pista_pos:
        return base_agenda.strip()
    return (base_agenda + pista_pos)[:900]


def es_sobre_productos(texto: str, tiene_fecha: bool = False) -> bool:
    """Detecta localmente (0 tokens) si un audio/texto suelto apunta al POS
    en lugar de la agenda personal."""
    norm = _normalizar(texto)
    tokens = set(norm.split())
    if not tokens:
        return False

    # Consultas de ventas/facturación del POS (incluso si mencionan "hoy" o "ayer").
    if tokens & _CLAVES_VENTAS_POS and not any(k in norm for k in _CLAVES_RECORDATORIO):
        return True

    # Si trae un recordatorio explícito con fecha/hora, prioriza la agenda.
    if tiene_fecha and any(k in norm for k in _CLAVES_RECORDATORIO):
        return False

    senial_pos = bool(tokens & _CLAVES_POS) or any(f in norm for f in _FRASES_POS)
    if not senial_pos:
        fon_junto = _fonetico(texto).replace(" ", "")
        with _lock:
            marcas = set(_marcas_fon_cache)
        if any(m in fon_junto for m in marcas):
            senial_pos = True

    if not senial_pos:
        return False

    # Si trajo fecha/hora sin ser consulta de ventas, solo va a POS si dice una
    # palabra muy explícita de precio/producto/acción (no "mañana comprar bolsa").
    if tiene_fecha:
        explicitas = {"precio", "precios", "producto", "productos", "sku", "stock",
                      "subile", "bajale", "actualizale", "cambiale"}
        return bool(tokens & explicitas) or any(f in norm for f in _FRASES_POS)

    return True


def _guardar_propuesta(chat_id: str, propuesta: dict) -> str:
    pid = secrets.token_hex(4)
    with _lock:
        if len(_propuestas) >= _MAX_PROPUESTAS:
            viejo = next(iter(_propuestas))
            _propuestas.pop(viejo, None)
        _propuestas[pid] = {"chat_id": chat_id, "propuesta": propuesta}
    return pid


def _agregar_historial(chat_id: str, rol: str, texto: str) -> None:
    t = (texto or "").strip()[:500]
    if not t:
        return
    with _lock:
        hist = _historial.setdefault(chat_id, [])
        hist.append({"rol": rol, "texto": t})
        if len(hist) > _MAX_HISTORIAL:
            _historial[chat_id] = hist[-_MAX_HISTORIAL:]


def _formatear_producto(p: dict) -> Tuple[str, List[Tuple[str, str]]]:
    lineas = [f"📦 {p.get('nombre', 'Producto')}"]
    cats = p.get("categorias") or []
    if cats:
        lineas.append(f"   Categorías: {', '.join(cats)}")
    btns: List[Tuple[str, str]] = []
    for pp in p.get("presentaciones") or []:
        nom = pp.get("nombreTipo") or (pp.get("tipo_presentacion") or {}).get("nombreTipoPresentacion") or f"#{pp.get('codTipoPresentacion')}"
        precio = _pesos(pp.get("precio"))
        sku = pp.get("sku")
        if sku:
            lineas.append(f"   • {nom}: {precio}  ({sku})")
        else:
            lineas.append(f"   • {nom}: {precio}  (sin código)")
            cod = pp.get("codTipoPresentacion")
            if p.get("id") and cod:
                btns.append((f"Cargar código ({nom})", f"posia:sku:{p['id']}:{cod}"))
    return "\n".join(lineas), btns


def _formatear_propuesta(prop: dict, pid: str) -> Tuple[str, Botones]:
    tipo = prop.get("tipo")
    lineas: List[str] = ["────────────────────────"]
    if tipo == "baja":
        lineas.append(f"Dar de baja: {prop.get('nombre')}")
        for pp in prop.get("presentaciones") or []:
            lineas.append(f"• {pp.get('nombreTipo')}: {_pesos(pp.get('precio'))}")
        lineas.append("Baja lógica: no borra el historial de ventas.")
        return "\n".join(lineas), [[("Confirmar baja", f"posia:ok:{pid}"), ("Cancelar", f"posia:no:{pid}")]]

    if tipo == "crear":
        lineas.append(f"Nuevo producto: {prop.get('nombre')}")
    else:
        nom = prop.get("nombre")
        ant = prop.get("nombreAnterior")
        if ant and ant != nom:
            lineas.append(f"Modificar: {ant} → {nom}")
        else:
            lineas.append(f"Modificar: {nom}")

    for pp in prop.get("presentaciones") or []:
        estado = pp.get("estado") or "nueva"
        nom_tipo = pp.get("nombreTipo") or pp.get("nombreTipoNuevo") or "?"
        if pp.get("codTipoPresentacion") is None and pp.get("nombreTipoNuevo"):
            nom_tipo = f"{pp['nombreTipoNuevo']} (se creará)"
        precio = _pesos(pp.get("precio"))
        if estado == "quitar":
            lineas.append(f"• [Quitar] {nom_tipo}")
        elif estado == "modificada" and pp.get("precioAnterior") is not None and pp["precioAnterior"] != pp.get("precio"):
            lineas.append(f"• {nom_tipo}: {_pesos(pp['precioAnterior'])} → {precio}")
        elif estado == "nueva":
            extra = " · cód. interno auto" if pp.get("requiereCodigoInterno") and not pp.get("sku") else ""
            pref = "[+] " if tipo == "modificar" else ""
            lineas.append(f"• {pref}{nom_tipo}: {precio}{extra}")
        else:
            lineas.append(f"• {nom_tipo}: {precio} (sin cambios)")

    etiqueta_ok = "Confirmar y crear" if tipo == "crear" else "Confirmar cambios"
    return "\n".join(lineas), [[(etiqueta_ok, f"posia:ok:{pid}"), ("Cancelar", f"posia:no:{pid}")]]


def recibir_sku(chat_id, texto: str, pedir_pos: PedirPos) -> Respuesta:
    cid = str(chat_id)
    with _lock:
        dato = _esperando_sku.pop(cid, None)
    if not dato:
        return "No había ningún código pendiente.", None
    codigo = (texto or "").strip()
    if not codigo:
        return "El código está vacío. Probá de nuevo.", None
    id_prod, cod_pres = dato
    _, err = pedir_pos(
        "PATCH",
        f"/api/interno/productos/{id_prod}/presentaciones/{cod_pres}/sku",
        {"sku": codigo},
        timeout=30,
    )
    if err:
        return f"No se pudo guardar el código: {err}", ([[_BTN_SALIR]] if esta_activo(cid) else None)
    botones: Botones = [[_BTN_SALIR]] if esta_activo(cid) else []
    return f"Código guardado: {codigo}", botones or None


def procesar_texto(chat_id, texto: str, pedir_pos: PedirPos, dictado: bool = False) -> Respuesta:
    cid = str(chat_id)
    limpio = (texto or "").strip()
    if not limpio:
        return "El mensaje está vacío.", ([[_BTN_SALIR]] if esta_activo(cid) else None)

    if esperando_sku(cid) and not dictado:
        return recibir_sku(cid, limpio, pedir_pos)

    with _lock:
        hist = list(_historial.get(cid, []))

    datos, err = pedir_pos(
        "POST",
        "/api/interno/ai/asistente",
        {"texto": limpio, "historial": hist},
        timeout=90,
    )
    if err or not isinstance(datos, dict):
        return f"No pude procesar el pedido: {err or 'error desconocido'}", ([[_BTN_SALIR]] if esta_activo(cid) else None)

    respuesta = (datos.get("respuesta") or "").strip() or "Listo."
    _agregar_historial(cid, "user", limpio)
    _agregar_historial(cid, "ia", respuesta)

    partes: List[str] = []
    if dictado:
        partes.append(f"🎙️ «{limpio}»\n")
    partes.append(respuesta)

    botones: Botones = []

    productos = datos.get("productos") or []
    for p in productos:
        bloque, btns_p = _formatear_producto(p)
        partes.append("\n" + bloque)
        for b in btns_p[:2]:
            botones.append([b])

    propuesta = datos.get("propuesta")
    if isinstance(propuesta, dict):
        pid = _guardar_propuesta(cid, propuesta)
        bloque, btns_prop = _formatear_propuesta(propuesta, pid)
        partes.append("\n" + bloque)
        botones.extend(btns_prop)

    if esta_activo(cid):
        botones.append([_BTN_SALIR])

    return "\n".join(partes), botones or None


def manejar_boton(resto: str, chat_id, pedir_pos: PedirPos) -> Optional[Respuesta]:
    cid = str(chat_id)
    if resto == "entrar":
        return entrar(cid)
    if resto == "salir":
        return salir(cid)

    accion, _, arg = resto.partition(":")
    if accion == "no":
        with _lock:
            _propuestas.pop(arg, None)
        return "Acción cancelada. No se modificó ningún dato.", ([[_BTN_SALIR]] if esta_activo(cid) else None)

    if accion == "ok":
        with _lock:
            entrada = _propuestas.pop(arg, None)
        if not entrada or entrada.get("chat_id") != cid:
            return "Esa propuesta ya expiró o fue procesada.", ([[_BTN_SALIR]] if esta_activo(cid) else None)
        prop = entrada["propuesta"]
        tipo = prop.get("tipo")
        if tipo == "baja":
            payload = {"tipo": "baja", "idProducto": prop.get("idProducto")}
        else:
            payload = {
                "tipo": tipo,
                "idProducto": prop.get("idProducto") if tipo == "modificar" else None,
                "nombre": prop.get("nombre"),
                "categorias": prop.get("categorias"),
                "presentaciones": [
                    {
                        "codTipoPresentacion": pp.get("codTipoPresentacion"),
                        "nombreTipoNuevo": pp.get("nombreTipoNuevo") if not pp.get("codTipoPresentacion") else None,
                        "precio": pp.get("precio", 0),
                        "sku": pp.get("sku"),
                        "quitar": pp.get("estado") == "quitar",
                    }
                    for pp in (prop.get("presentaciones") or [])
                ],
            }
        res, err = pedir_pos("POST", "/api/interno/ai/ejecutar", payload, timeout=60)
        if err or not isinstance(res, dict):
            return f"No se pudo guardar: {err or 'error desconocido'}", ([[_BTN_SALIR]] if esta_activo(cid) else None)

        lineas = [f"✓ {res.get('mensaje', 'Cambios aplicados.')}"]
        botones: Botones = []
        prod = res.get("producto")
        if isinstance(prod, dict):
            bloque, btns_p = _formatear_producto(prod)
            lineas.append("\n" + bloque)
            for b in btns_p[:4]:
                botones.append([b])
        if esta_activo(cid):
            botones.append([_BTN_SALIR])
        return "\n".join(lineas), botones or None

    if accion == "sku":
        id_str, _, cod_str = arg.partition(":")
        try:
            id_prod, cod_pres = int(id_str), int(cod_str)
        except ValueError:
            return None
        with _lock:
            _esperando_sku[cid] = (id_prod, cod_pres)
        return (
            "Escribí o pegá el código de barras para guardarlo (o /cancelar para omitir).\n"
            "También podés escanearlo con cámara desde https://pos.matidevs.site.",
            [[("Cancelar", "cmd:cancelar")]],
        )

    return None
