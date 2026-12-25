"""
test_agenda_gemini.py — Agenda por voz con Gemini: anotar, corregir, borrar,
deshacer, modelos de respaldo y que nunca toque eventos ajenos. Sin red:
urlopen se reemplaza por un Gemini falso.
"""
import json
import urllib.error
from datetime import date, time

import pytest

from app import config, models, notas_voz, telegram_bot
from tests.test_notas_voz import AHORA, CHAT, _eventos, bot  # noqa: F401  (bot es un fixture)


class _Resp:
    def __init__(self, cuerpo):
        self.cuerpo = cuerpo

    def read(self):
        return self.cuerpo

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _gemini_responde(monkeypatch, acciones, pedidos=None, fallan=()):
    """Gemini falso: los modelos de `fallan` dan 503; el resto devuelve `acciones`."""
    cuerpo = json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps({"acciones": acciones})}]}}]})

    def falso(req, timeout=None):
        if pedidos is not None:
            pedidos.append(req)
        if any(m in req.full_url for m in fallan):
            raise urllib.error.HTTPError(req.full_url, 503, "alta demanda", {}, None)
        return _Resp(cuerpo.encode("utf-8"))
    monkeypatch.setattr(notas_voz.urllib.request, "urlopen", falso)


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_API_KEY", "CLAVE-FALSA")
    monkeypatch.setattr(config, "GEMINI_MODELOS", ["modelo-a", "modelo-b"])
    monkeypatch.setattr(notas_voz.pausa, "sleep", lambda s: None)  # sin esperar entre reintentos


AGENDA = [notas_voz.EventoAgenda(7, date(2026, 11, 16), None, "Global de Inglés 2")]


def test_separa_eventos_y_descarta_lo_invalido(gemini, monkeypatch):
    pedidos = []
    _gemini_responde(monkeypatch, [
        {"tipo": "crear", "titulo": "global de Inglés 2", "fecha": "2026-11-16"},
        {"tipo": "crear", "titulo": "Global de Calidad", "fecha": "2026-11-16", "hora": "18:30", "detalle": "Aula 5"},
        {"tipo": "crear", "titulo": "roto", "fecha": "no-es-fecha"},
        {"tipo": "borrar", "id": 999},  # no está en la agenda que se le pasó
        {"tipo": "modificar", "id": 999, "titulo": "x", "fecha": "2026-11-20"},
        {"tipo": "otra-cosa"},
    ], pedidos)
    acciones, motor = notas_voz.interpretar("para el lunes inglés y calidad", AHORA, AGENDA)
    assert motor == "gemini"
    assert [(a.tipo, a.titulo, a.fecha, a.hora, a.detalle) for a in acciones] == [
        ("crear", "Global de Inglés 2", date(2026, 11, 16), None, ""),
        ("crear", "Global de Calidad", date(2026, 11, 16), time(18, 30), "Aula 5"),
    ]
    req = pedidos[0]
    assert req.get_header("X-goog-api-key") == "CLAVE-FALSA" and "CLAVE" not in req.full_url
    enviado = req.data.decode("utf-8")
    assert "2026-11-10" in enviado and "7 | 2026-11-16" in enviado  # la fecha de hoy y la agenda


def test_con_un_modelo_saturado_contesta_otro(gemini, monkeypatch):
    pedidos = []
    _gemini_responde(monkeypatch, [{"tipo": "crear", "titulo": "Dentista", "fecha": "2026-11-11"}], pedidos,
                     fallan=("modelo-a",))
    acciones, motor = notas_voz.interpretar("mañana dentista", AHORA, [])
    assert motor == "gemini" and acciones[0].titulo == "Dentista"
    assert sorted("modelo-a" in p.full_url for p in pedidos) == [False, True]  # se le preguntó a los dos


def test_todos_los_modelos_caidos(gemini, monkeypatch):
    pedidos = []
    _gemini_responde(monkeypatch, [], pedidos, fallan=("modelo-a", "modelo-b"))
    acciones, motor = notas_voz.interpretar("mañana a las 9 dentista", AHORA, [])
    assert motor == "caido" and (acciones[0].tipo, acciones[0].titulo) == ("crear", "Dentista")
    assert len(pedidos) == 4  # dos modelos, dos intentos


def test_bot_con_gemini_caido_no_toca_la_agenda(bot, gemini, monkeypatch):  # noqa: F811
    db, _ = bot
    _gemini_responde(monkeypatch, [], fallan=("modelo-a", "modelo-b"))
    texto, botones = telegram_bot._guardar_notas("el dentista se pasó a mañana a las 9", CHAT)
    assert "saturado" in texto and _eventos(db) == []
    datos = [d for fila in botones for _, d in fila]
    assert datos == ["nota:reintentar", "nota:simple", "nota:descartar"]
    # Reintentar cuando Gemini ya contesta:
    _gemini_responde(monkeypatch, [{"tipo": "crear", "titulo": "Dentista", "fecha": "2026-11-11", "hora": "09:00"}])
    texto, _ = telegram_bot.responder_boton("nota:reintentar", CHAT)
    assert "Anotado" in texto and "🗣️" in texto and len(_eventos(db)) == 1


def test_bot_modo_simple_no_llama_a_gemini(bot, gemini, monkeypatch):  # noqa: F811
    db, _ = bot
    _gemini_responde(monkeypatch, [], fallan=("modelo-a", "modelo-b"))
    telegram_bot._guardar_notas("mañana a las 9 dentista", CHAT, dictado=False)

    def prohibido(req, timeout=None):
        raise AssertionError("modo simple no usa Gemini")
    monkeypatch.setattr(notas_voz.urllib.request, "urlopen", prohibido)
    texto, _ = telegram_bot.responder_boton("nota:simple", CHAT)
    assert "Modo simple" in texto
    [e] = _eventos(db)
    assert (e.titulo, e.fecha, e.hora_inicio) == ("Dentista", date(2026, 11, 11), time(9, 0))


def test_texto_suelto_con_gemini_caido_sigue_como_comando(bot, gemini, monkeypatch):  # noqa: F811
    _gemini_responde(monkeypatch, [], fallan=("modelo-a", "modelo-b"))
    texto, _ = telegram_bot.responder_completo("Banana", CHAT)
    assert "No entendí" in texto


def test_sin_clave_no_llama_a_gemini(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")

    def prohibido(req, timeout=None):
        raise AssertionError("no debía llamar a Gemini")
    monkeypatch.setattr(notas_voz.urllib.request, "urlopen", prohibido)
    assert notas_voz.interpretar("mañana dentista", AHORA, [])[1] == "reglas"


def test_bot_crea_lo_que_dice_gemini(bot, gemini, monkeypatch):  # noqa: F811
    db, _ = bot
    _gemini_responde(monkeypatch, [
        {"tipo": "crear", "titulo": "Global de Inglés 2", "fecha": "2026-11-16"},
        {"tipo": "crear", "titulo": "Global de Calidad", "fecha": "2026-11-16", "hora": "10:00", "detalle": "Llevar DNI"},
    ])
    texto, botones = telegram_bot._guardar_notas("para el lunes global de inglés y de calidad", CHAT)
    assert "Anoté 2 fechas" in texto and "⚠️" not in texto and "deshacer" not in str(botones)
    eventos = _eventos(db)
    assert sorted(e.titulo for e in eventos) == ["Global de Calidad", "Global de Inglés 2"]
    assert any(e.descripcion.startswith("Llevar DNI") for e in eventos)


def test_bot_corrige_borra_y_deshace(bot, gemini, monkeypatch):  # noqa: F811
    db, u = bot
    ingles = models.Evento(titulo="Global de Inglés 2", fecha=date(2026, 11, 16), personal=True, creado_por_id=u.id,
                           descripcion="original")
    dentista = models.Evento(titulo="Dentista", fecha=date(2026, 11, 11), hora_inicio=time(9, 0), personal=True,
                             creado_por_id=u.id)
    db.add_all([ingles, dentista])
    db.commit()
    id_ingles, id_dentista = ingles.id, dentista.id
    pedidos = []
    _gemini_responde(monkeypatch, [
        {"tipo": "modificar", "id": id_ingles, "titulo": "Global de Inglés 2", "fecha": "2026-11-19", "hora": "10:00"},
        {"tipo": "borrar", "id": id_dentista},
        {"tipo": "crear", "titulo": "Entrega TP", "fecha": "2026-11-20"},
    ], pedidos)
    texto, botones = telegram_bot.responder_completo(
        "el global de inglés se pasó al jueves a las 10, cancelá el dentista y el viernes entrega del TP", CHAT)
    assert "✏️ Corregí" in texto and "Antes: Lunes 16/11" in texto and "Ahora: Jueves 19/11 · 10:00" in texto
    assert "🗑️ Borré" in texto and "Dentista" in texto and "✅ Anotado" in texto
    assert f"{id_ingles} | 2026-11-16" in pedidos[0].data.decode("utf-8")  # Gemini vio la agenda
    eventos = {e.titulo: e for e in _eventos(db)}
    assert set(eventos) == {"Global de Inglés 2", "Entrega TP"}
    e = eventos["Global de Inglés 2"]
    assert (e.id, e.fecha, e.hora_inicio) == (id_ingles, date(2026, 11, 19), time(10, 0))
    assert e.descripcion.endswith("original")  # se conserva la descripción anterior

    deshacer = [d for fila in botones for _, d in fila if d.startswith("nota:deshacer:")]
    texto, _ = telegram_bot.responder_boton(deshacer[0], CHAT)
    assert "como estaba" in texto
    eventos = {e.titulo: e for e in _eventos(db)}
    assert set(eventos) == {"Global de Inglés 2", "Dentista"}
    assert (eventos["Global de Inglés 2"].fecha, eventos["Global de Inglés 2"].descripcion) == (date(2026, 11, 16), "original")
    assert eventos["Dentista"].hora_inicio == time(9, 0)
    texto, _ = telegram_bot.responder_boton(deshacer[0], CHAT)  # dos veces no
    assert "Ya no puedo" in texto


def test_no_toca_eventos_ajenos_ni_institucionales(bot, gemini, monkeypatch):  # noqa: F811
    db, u = bot
    otro = models.Usuario(email="otro@mail.com", password_hash="x", rol=models.RolEnum.USER)
    db.add(otro)
    db.commit()
    ajeno = models.Evento(titulo="Ajeno", fecha=date(2026, 11, 20), personal=True, creado_por_id=otro.id)
    inst = models.Evento(titulo="Feriado", fecha=date(2026, 11, 20), personal=False)
    db.add_all([ajeno, inst])
    db.commit()
    pedidos = []
    _gemini_responde(monkeypatch, [{"tipo": "borrar", "id": ajeno.id}, {"tipo": "borrar", "id": inst.id}], pedidos)
    telegram_bot.responder_completo("cancelá todo lo del 20", CHAT)
    assert len(_eventos(db)) == 2
    enviado = pedidos[0].data.decode("utf-8")
    assert "Ajeno" not in enviado and "Feriado" not in enviado  # ni siquiera se los muestra


def test_texto_sin_nada_que_hacer_sigue_como_comando(bot, gemini, monkeypatch):  # noqa: F811
    _gemini_responde(monkeypatch, [])
    texto, _ = telegram_bot.responder_completo("Banana", CHAT)
    assert "No entendí" in texto
    assert telegram_bot._notas_sin_fecha == {}
