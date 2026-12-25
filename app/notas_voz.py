"""
Notas de voz → fechas de la agenda.

El bot recibe una nota de voz, el transcriptor local (servicio
`transcriptor-control`, faster-whisper en el mismo servidor, gratis y sin
mandar el audio a nadie) la pasa a texto, y este módulo busca en ese texto
las fechas y horas en castellano rioplatense:

    "el jueves a las 18 tengo parcial de física"
    "recordame que el 15 de noviembre vence la cuota"
    "mañana a las 9 y media dentista y el viernes entrega del TP"

Cada fecha encontrada se vuelve un evento personal (models.Evento), que se ve
en /agenda, /hoy, /manana, en la web de Qué Puedo Cursar y en el recordatorio
de las 21:00. Todo es por reglas (sin IA paga): predecible y testeable.
"""
import json
import logging
import time as pausa
from concurrent import futures
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import List, Optional, Tuple

from app import config

logger = logging.getLogger(__name__)

TRANSCRIPTOR_URL = "http://127.0.0.1:47994/transcribir"

DIAS_SEMANA = ["lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"]
DIAS_MOSTRAR = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MESES = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6, "julio": 7,
    "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12,
    "ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6, "jul": 7, "ago": 8,
    "sep": 9, "sept": 9, "set": 9, "oct": 10, "nov": 11, "dic": 12,
}
NUMEROS = {
    "un": 1, "uno": 1, "una": 1, "primero": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6,
    "siete": 7, "ocho": 8, "nueve": 9, "diez": 10, "once": 11, "doce": 12, "trece": 13,
    "catorce": 14, "quince": 15, "dieciseis": 16, "diecisiete": 17, "dieciocho": 18,
    "diecinueve": 19, "veinte": 20, "veintiuno": 21, "veintidos": 22, "veintitres": 23,
    "veinticuatro": 24, "veinticinco": 25, "veintiseis": 26, "veintisiete": 27,
    "veintiocho": 28, "veintinueve": 29, "treinta": 30, "treinta y uno": 31,
}
_NUM = r"(\d{1,2}|" + "|".join(sorted(NUMEROS, key=len, reverse=True)) + r")"
_MES = r"(" + "|".join(sorted(MESES, key=len, reverse=True)) + r")\.?"
_DIA = r"(lunes|martes|miercoles|jueves|viernes|sabado|domingo)"

# Frases de relleno que no van en el título del evento.
RELLENO = re.compile(
    r"^(?:(?:che|bueno|ok|dale|eh+|este|hola)\b[ ,]*)*"
    r"(?:(?:recordame|recorda|acordate|anota(?:me)?|agenda(?:me)?|apunta(?:me)?|anotar|agendar)\b"
    r"(?:\s+(?:que|de|el|la|lo))?\s*)?",
)


def normalizar(texto: str) -> str:
    """Minúsculas y sin tildes (la ñ pasa a n). Mantiene la longitud del texto
    original, así las posiciones de las coincidencias sirven sobre el original."""
    sin = []
    for c in texto.lower():
        base = unicodedata.normalize("NFKD", c).encode("ascii", "ignore").decode("ascii")
        sin.append(base[:1] if base else c)
    return "".join(sin)


def _numero(s: str) -> int:
    return int(s) if s.isdigit() else NUMEROS[s]


@dataclass
class Fecha:
    inicio: int  # posición en el texto
    fin: int
    fecha: date


@dataclass
class Hora:
    inicio: int
    fin: int
    hora: time


@dataclass
class Nota:
    titulo: str
    fecha: date
    hora: Optional[time]
    texto: str  # el pedazo de la transcripción del que salió
    detalle: str = ""


# ─── Fechas ───────────────────────────────────────────────────────────────────

def _proximo_dia_semana(hoy: date, dia: int, semana_siguiente: bool = False) -> date:
    delta = (dia - hoy.weekday()) % 7 or 7
    if semana_siguiente and delta < 7 and (hoy + timedelta(days=delta)).isocalendar()[1] == hoy.isocalendar()[1]:
        delta += 7
    return hoy + timedelta(days=delta)


def _dia_del_mes(hoy: date, dia: int, mes: Optional[int] = None, anio: Optional[int] = None) -> Optional[date]:
    """'el 15' → el próximo 15 (este mes o el siguiente); '15 de marzo' → el
    próximo 15 de marzo (este año o el que viene)."""
    try:
        if mes is None:
            d = date(hoy.year, hoy.month, dia)
            if d < hoy:
                m = hoy.month % 12 + 1
                d = date(hoy.year + (hoy.month == 12), m, dia)
            return d
        if anio is not None:
            return date(anio + 2000 if anio < 100 else anio, mes, dia)
        d = date(hoy.year, mes, dia)
        return d if d >= hoy else date(hoy.year + 1, mes, dia)
    except ValueError:
        return None


PATRONES_FECHA: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"\b(?:el\s+)?(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\b"), "numerica"),
    (re.compile(r"\b(?:el\s+)?(?:" + _DIA + r"\s+)?" + _NUM + r"\s+de\s+" + _MES + r"(?:\s+(?:de|del)\s+(\d{4}))?"), "dia_mes"),
    (re.compile(r"\bpasado\s+manana\b"), "pasado"),
    (re.compile(r"\b(?:de\s+)?hoy\b|\besta\s+(?:noche|tarde)\b"), "hoy"),
    # "mañana" es el día siguiente salvo en "a la mañana" / "de la mañana" / "por la mañana".
    (re.compile(r"(?<!la )(?<!las )\bmanana\b"), "manana"),
    (re.compile(r"\b(?:en|dentro\s+de)\s+" + _NUM + r"\s+(dias?|semanas?|mes(?:es)?)\b"), "en"),
    (re.compile(r"\b(?:la\s+)?(?:semana\s+que\s+viene|proxima\s+semana)\b"), "semana"),
    (re.compile(r"\b(?:el\s+|este\s+|esta\s+|para\s+el\s+)?(?:proximo\s+)?" + _DIA + r"(\s+que\s+viene|\s+proximo)?\b"), "dia_semana"),
    (re.compile(r"\bel\s+(?:dia\s+)?" + _NUM + r"\b(?!\s*(?::|hs|horas|y\s+media|de\s+la|[/-]))"), "dia_suelto"),
]


def buscar_fechas(texto_norm: str, hoy: date) -> List[Fecha]:
    encontradas: List[Fecha] = []
    ocupado = [False] * len(texto_norm)
    for patron, tipo in PATRONES_FECHA:
        for m in patron.finditer(texto_norm):
            if any(ocupado[m.start():m.end()]):
                continue
            g = m.groups()
            f: Optional[date] = None
            if tipo == "numerica":
                f = _dia_del_mes(hoy, int(g[0]), int(g[1]), int(g[2]) if g[2] else None)
            elif tipo == "dia_mes":
                f = _dia_del_mes(hoy, _numero(g[1]), MESES[g[2]], int(g[3]) if g[3] else None)
            elif tipo == "pasado":
                f = hoy + timedelta(days=2)
            elif tipo == "hoy":
                f = hoy
            elif tipo == "manana":
                f = hoy + timedelta(days=1)
            elif tipo == "en":
                n = _numero(g[0])
                unidad = g[1]
                if unidad.startswith("dia"):
                    f = hoy + timedelta(days=n)
                elif unidad.startswith("semana"):
                    f = hoy + timedelta(weeks=n)
                else:
                    mes = hoy.month - 1 + n
                    f = _dia_del_mes(hoy, min(hoy.day, 28), mes % 12 + 1, hoy.year + mes // 12)
            elif tipo == "semana":
                f = hoy + timedelta(days=7 - hoy.weekday())  # el lunes que viene
            elif tipo == "dia_semana":
                f = _proximo_dia_semana(hoy, DIAS_SEMANA.index(g[0]), bool(g[1]) or "proximo" in m.group(0))
            elif tipo == "dia_suelto":
                n = _numero(g[0])
                if 1 <= n <= 31:
                    f = _dia_del_mes(hoy, n)
            if f is None:
                continue
            for i in range(m.start(), m.end()):
                ocupado[i] = True
            encontradas.append(Fecha(m.start(), m.end(), f))
    return sorted(encontradas, key=lambda x: x.inicio)


# ─── Horas ────────────────────────────────────────────────────────────────────

_HORA = re.compile(
    r"\b(?:a\s+las?|a\s+eso\s+de\s+las?|tipo|desde\s+las?|para\s+las?)\s+" + _NUM +
    r"(?:\s*[:.]\s*(\d{2})|\s+y\s+(media|cuarto|" + _NUM + r")|\s+menos\s+(cuarto|" + _NUM + r"))?"
    r"(?:\s*(?:hs|horas|h)\b)?"
    r"(?:\s+(?:de\s+la|por\s+la|a\s+la)\s+(manana|tarde|noche|madrugada))?"
)
_HORA_HS = re.compile(r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(?:hs|horas|h)\b")
_HORA_DOS_PUNTOS = re.compile(r"\b(\d{1,2}):(\d{2})\b")
_MEDIODIA = re.compile(r"\b(?:al\s+|a\s+)?mediodia\b")


def buscar_hora(texto_norm: str) -> Optional[Hora]:
    m = _HORA.search(texto_norm)
    if m:
        g = m.groups()
        h = _numero(g[0])
        minutos = 0
        if g[1]:
            minutos = int(g[1])
        elif g[2]:
            minutos = 30 if g[2] == "media" else 15 if g[2] == "cuarto" else _numero(g[2])
        elif g[4]:
            resta = 15 if g[4] == "cuarto" else _numero(g[4])
            h, minutos = h - 1, 60 - resta
        momento = g[6]
        if momento in ("tarde", "noche") and h < 12:
            h += 12
        elif momento is None and 1 <= h <= 7:
            h += 12  # "a las 5" casi nunca es de madrugada
        if 0 <= h <= 23 and 0 <= minutos <= 59:
            return Hora(m.start(), m.end(), time(h, minutos))
    for patron in (_HORA_HS, _HORA_DOS_PUNTOS):
        m = patron.search(texto_norm)
        if m:
            h, minutos = int(m.group(1)), int(m.group(2) or 0)
            if 0 <= h <= 23 and 0 <= minutos <= 59:
                return Hora(m.start(), m.end(), time(h, minutos))
    m = _MEDIODIA.search(texto_norm)
    if m:
        return Hora(m.start(), m.end(), time(12, 0))
    return None


# ─── Texto → notas ────────────────────────────────────────────────────────────

_CORTE = re.compile(r"[.;!?]\s+|,\s+|\s+y\s+(?:despues\s+|tambien\s+|ademas\s+)?|\s+tambien\s+|\s+ademas\s+")


def _cortes(texto_norm: str, fechas: List[Fecha]) -> List[Tuple[int, int]]:
    """Parte el texto en un tramo por fecha: cada fecha a partir de la segunda
    empieza un tramo nuevo en el último separador (punto, coma, ' y ') que
    haya entre la fecha anterior y ella."""
    tramos = []
    inicio = 0
    for anterior, actual in zip(fechas, fechas[1:]):
        corte = None
        for m in _CORTE.finditer(texto_norm, anterior.fin, actual.inicio):
            corte = m
        if corte is None:
            continue  # dos fechas pegadas sin separador: un solo evento
        tramos.append((inicio, corte.start()))
        inicio = corte.end()
    tramos.append((inicio, len(texto_norm)))
    return tramos


def _limpiar_titulo(original: str, quitar: List[Tuple[int, int]]) -> str:
    chars = list(original)
    for a, b in quitar:
        for i in range(a, b):
            chars[i] = " "
    t = re.sub(r"\b(?:a|por|de|en)\s+la\s+(?:mañana|manana|tarde|noche)\b", " ", "".join(chars), flags=re.I)
    t = re.sub(r"\s+", " ", t).strip(" ,.;:-¿?¡!")
    norm = normalizar(t)
    m = RELLENO.match(norm)
    if m and m.end():
        t = t[m.end():].strip(" ,.;:-")
    t = re.sub(r"^(?:que|de|el|la|para|y|tengo\s+que|tengo|hay)\s+", "", t, flags=re.I) if len(t.split()) > 2 else t
    t = re.sub(r"\s+(?:a\s+las?|el|para\s+el|para|de|y|a)$", "", t, flags=re.I).strip(" ,.;:-")
    if not t:
        return ""
    t = t[0].upper() + t[1:]
    return t if len(t) <= 80 else t[:77].rstrip() + "…"


def extraer_notas(texto: str, ahora: datetime) -> List[Nota]:
    """Las notas con fecha que hay en el texto. Lista vacía si no hay ninguna fecha."""
    norm = normalizar(texto)
    fechas = buscar_fechas(norm, ahora.date())
    if not fechas:
        return []
    notas = []
    for a, b in _cortes(norm, fechas):
        en_tramo = [f for f in fechas if a <= f.inicio < b]
        if not en_tramo:
            continue
        f = en_tramo[0]
        tramo_norm = norm[a:b]
        hora = buscar_hora(tramo_norm)
        quitar = [(x.inicio - a, x.fin - a) for x in en_tramo]
        if hora:
            quitar.append((hora.inicio, hora.fin))
        original = texto[a:b]
        titulo = _limpiar_titulo(original, quitar) or "Nota de voz"
        notas.append(Nota(titulo=titulo, fecha=f.fecha, hora=hora.hora if hora else None, texto=original.strip()))
    return notas


# ─── Gemini ───────────────────────────────────────────────────────────────────
# Entiende el texto mucho mejor que las reglas (separa varias tareas del mismo
# día, arma títulos limpios, corrige nombres mal transcriptos). Le llega sólo el
# texto, nunca el audio. Si no hay clave o falla, se usan las reglas de arriba.

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent"

ESQUEMA_GEMINI = {
    "type": "OBJECT",
    "properties": {
        "acciones": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "tipo": {"type": "STRING", "enum": ["crear", "modificar", "borrar"]},
                    "id": {"type": "INTEGER", "nullable": True, "description": "id del evento existente (modificar/borrar)"},
                    # Obligatorios aunque sea "borrar": si se dejan opcionales, el modelo a veces los
                    # omite en "modificar"/"crear" y la acción se pierde.
                    "titulo": {"type": "STRING", "description": "como debe quedar (en borrar, el actual)"},
                    "fecha": {"type": "STRING", "description": "AAAA-MM-DD, como debe quedar (en borrar, la actual)"},
                    "hora": {"type": "STRING", "nullable": True, "description": "HH:MM en 24 h, o null si no tiene"},
                    "detalle": {"type": "STRING", "nullable": True},
                },
                "required": ["tipo", "titulo", "fecha", "hora"],
                "propertyOrdering": ["tipo", "id", "titulo", "fecha", "hora", "detalle"],
            },
        },
    },
    "required": ["acciones"],
}


@dataclass
class Accion:
    tipo: str  # "crear", "modificar" o "borrar"
    titulo: str = ""
    fecha: Optional[date] = None
    hora: Optional[time] = None
    detalle: str = ""
    id: Optional[int] = None  # evento existente (modificar/borrar)


@dataclass
class EventoAgenda:
    """Lo que Gemini ve de un evento ya anotado, para poder corregirlo."""
    id: int
    fecha: date
    hora: Optional[time]
    titulo: str

PROMPT_GEMINI = """Sos el asistente de agenda de un estudiante universitario argentino. Te paso lo que dictó por voz \
o escribió (si es dictado, la transcripción automática puede tener errores). Puede estar anotando cosas nuevas, \
corrigiendo o cancelando cosas que ya tiene anotadas, o las dos cosas. Devolvé las acciones para dejar su agenda \
como corresponde.

Ahora es {dia} {fecha} a las {hora} (hora de Argentina).
Calendario para calcular fechas:
{calendario}

Su agenda actual (id | fecha | hora | título):
{agenda}

Acciones:
- "crear": algo nuevo con fecha. Lleva titulo, fecha, hora y detalle.
- "modificar": cambia algo que YA está en la agenda (otra fecha u hora, otro título, se agrega un dato). Lleva el \
"id" del evento y el evento COMPLETO como debe quedar (titulo, fecha, hora, detalle); lo que no cambia se copia \
tal cual de la agenda.
- "borrar": se cancela, se suspende o ya no va algo de la agenda. Lleva el "id" y su título y fecha actuales.
- Toda acción lleva SIEMPRE "titulo" y "fecha" (AAAA-MM-DD) completos, y "hora" (HH:MM o null).
- Si menciona algo que ya está en la agenda, nunca lo crees de nuevo: modificalo (o no hagas nada si no cambia).
- Si no queda claro a qué evento de la agenda se refiere, no lo toques.

Reglas:
- Un evento por cada cosa distinta, aunque caigan el mismo día ("el lunes global de inglés y también global de \
calidad" son 2 eventos con la misma fecha).
- "titulo": corto y claro (máximo 60 caracteres), con mayúscula inicial, sin la fecha ni la hora y sin muletillas \
("tengo que", "recordame que", "también"). Corregí errores obvios de transcripción en nombres de materias o cosas.
- "fecha": AAAA-MM-DD. Un día de la semana suelto ("el lunes") es el próximo de ese nombre; si coincide con hoy, \
es el de la semana que viene salvo que diga "hoy". "La semana que viene" sin día es el lunes que viene. Una fecha \
sin año es la próxima vez que ocurre.
- "hora": HH:MM en 24 h, o null si no se dice. "A las 6 de la tarde" = 18:00. Una hora de 1 a 7 sin aclarar es de \
la tarde.
- "detalle": información extra útil (aula, qué llevar, temas, con quién) o null.
- Si no hay nada para anotar, corregir ni borrar, devolvé "acciones" vacío. No inventes nada que no se haya dicho.

Texto dictado:
\"\"\"{texto}\"\"\""""


def _calendario(hoy: date, dias: int = 21) -> str:
    return "\n".join(
        f"{DIAS_MOSTRAR[d.weekday()]} {d.isoformat()}" + (" (hoy)" if d == hoy else "")
        for d in (hoy + timedelta(days=i) for i in range(dias))
    )


def _pedir_modelo(modelo: str, cuerpo: bytes, timeout: int) -> Optional[list]:
    req = urllib.request.Request(
        GEMINI_URL.format(modelo=modelo), data=cuerpo, method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": config.GEMINI_API_KEY},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            datos = json.loads(resp.read().decode("utf-8"))
        acciones = json.loads(datos["candidates"][0]["content"]["parts"][0]["text"])["acciones"]
        return acciones if isinstance(acciones, list) else []
    except urllib.error.HTTPError as e:
        logger.warning("Gemini %s: HTTP %s", modelo, e.code)  # sin la URL ni la clave
    except Exception as e:
        logger.warning("Gemini %s: no se pudo usar (%s)", modelo, e.__class__.__name__)
    return None


def _pedir_gemini(prompt: str, timeout: int, intentos: int = 2) -> Optional[list]:
    """Le pregunta a todos los modelos de config.GEMINI_MODELOS a la vez y se
    queda con la primera respuesta válida: en el plan gratis cualquiera puede
    estar saturado (503) o colgado en un momento dado. Si ninguno contesta,
    reintenta. None si no hubo caso."""
    cuerpo = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "responseSchema": ESQUEMA_GEMINI, "temperature": 0},
    }).encode("utf-8")
    for intento in range(intentos):
        if intento:
            pausa.sleep(3)
        pool = futures.ThreadPoolExecutor(max_workers=max(1, len(config.GEMINI_MODELOS)))
        pedidos = []
        try:
            pedidos = [pool.submit(_pedir_modelo, m, cuerpo, timeout) for m in config.GEMINI_MODELOS]
            for f in futures.as_completed(pedidos):
                if f.result() is not None:
                    return f.result()
        finally:
            # Igual que shutdown(cancel_futures=True), que no existe en Python 3.8:
            # se cancelan los que no arrancaron y los que tardan terminan solos.
            for p in pedidos:
                p.cancel()
            pool.shutdown(wait=False)
    return None


def _validar(crudas: list, ids_validos: set) -> List[Accion]:
    """Descarta lo mal formado y cualquier id que no sea de la agenda que se le pasó."""
    acciones = []
    for a in crudas:
        if not isinstance(a, dict):
            continue
        tipo = a.get("tipo")
        try:
            id_ = int(a["id"]) if a.get("id") is not None else None
        except (TypeError, ValueError):
            continue
        if tipo == "borrar":
            if id_ in ids_validos:
                acciones.append(Accion("borrar", id=id_))
            continue
        if tipo not in ("crear", "modificar") or (tipo == "modificar" and id_ not in ids_validos):
            continue
        try:
            titulo = str(a.get("titulo") or "").strip()
            fecha = date.fromisoformat(str(a.get("fecha"))[:10])
            hora = time.fromisoformat(str(a["hora"])[:5]) if a.get("hora") else None
        except (ValueError, TypeError):
            continue
        if not titulo:
            continue
        titulo = titulo[0].upper() + titulo[1:]
        titulo = titulo if len(titulo) <= 80 else titulo[:77].rstrip() + "…"
        acciones.append(Accion(tipo, titulo, fecha, hora, str(a.get("detalle") or "").strip(),
                               id_ if tipo == "modificar" else None))
    return acciones


def interpretar(texto: str, ahora: datetime, agenda: List[EventoAgenda], timeout: int = 20,
                usar_gemini: bool = True) -> Tuple[List[Accion], str]:
    """(acciones, motor). Con Gemini ("gemini") puede crear, modificar o borrar
    eventos de `agenda`. Las reglas sólo saben crear: motor "reglas" si no hay
    clave (o `usar_gemini` es False) y "caido" si hay clave pero Gemini no
    contestó (las acciones son las de las reglas, para ofrecerlas)."""
    if config.GEMINI_API_KEY and usar_gemini:
        hoy = ahora.date()
        lineas = [f"{e.id} | {e.fecha.isoformat()} ({DIAS_MOSTRAR[e.fecha.weekday()]}) | "
                  f"{e.hora.strftime('%H:%M') if e.hora else 'sin hora'} | {e.titulo}" for e in agenda]
        prompt = PROMPT_GEMINI.format(dia=DIAS_MOSTRAR[hoy.weekday()], fecha=hoy.isoformat(), hora=ahora.strftime("%H:%M"),
                                      calendario=_calendario(hoy), agenda="\n".join(lineas) or "(vacía)", texto=texto)
        crudas = _pedir_gemini(prompt, timeout)
        if crudas is not None:
            return _validar(crudas, {e.id for e in agenda}), "gemini"
    motor = "caido" if config.GEMINI_API_KEY and usar_gemini else "reglas"
    return [Accion("crear", n.titulo, n.fecha, n.hora, n.detalle) for n in extraer_notas(texto, ahora)], motor


def describir_fecha(f: date, hoy: date) -> str:
    base = f"{DIAS_MOSTRAR[f.weekday()]} {f.strftime('%d/%m')}"
    if f.year != hoy.year:
        base += f"/{f.year}"
    if f == hoy:
        return f"Hoy, {base}"
    if f == hoy + timedelta(days=1):
        return f"Mañana, {base}"
    return base[0].upper() + base[1:]


# ─── Transcriptor ─────────────────────────────────────────────────────────────

class TranscriptorCaido(Exception):
    """El servicio local de transcripción no responde."""


def transcribir(audio: bytes, timeout: int = 600, pista: Optional[str] = None) -> str:
    """Manda el audio al transcriptor local (127.0.0.1, el mismo servidor) y
    devuelve el texto. El audio no sale de la máquina."""
    headers = {"Content-Type": "application/octet-stream", "User-Agent": "TelegramBot/1.0"}
    if pista:
        headers["X-Prompt"] = urllib.parse.quote(pista, safe="")
    req = urllib.request.Request(
        TRANSCRIPTOR_URL, data=audio, method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            datos = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        logger.warning("Transcriptor: no respondió (%s)", e.__class__.__name__)
        raise TranscriptorCaido() from e
    if not datos.get("ok"):
        raise TranscriptorCaido(datos.get("error", ""))
    return (datos.get("texto") or "").strip()
