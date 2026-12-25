"""
test_notas_voz.py — Agenda por voz: fechas y horas en castellano, y el flujo
del bot (anotar, pedir fecha, borrar, /agenda ordenada). Sin red: el
transcriptor y Telegram se reemplazan por falsos.
"""
from datetime import date, datetime, time

import pytest
from sqlalchemy.orm import sessionmaker

from app import config, models, notas_voz, telegram_api, telegram_bot

AHORA = datetime(2026, 11, 10, 10, 0)  # martes
CHAT = "555"


def _notas(texto):
    return [(n.fecha, n.hora, n.titulo) for n in notas_voz.extraer_notas(texto, AHORA)]


@pytest.mark.parametrize("texto, esperado", [
    ("Che, recordame que el jueves a las 6 de la tarde tengo parcial de física, y el 15 de noviembre vence la cuota del gimnasio.",
     [(date(2026, 11, 12), time(18, 0), "Parcial de física"), (date(2026, 11, 15), None, "Vence la cuota del gimnasio")]),
    ("Mañana a las 9 y media dentista y el viernes entrega del TP",
     [(date(2026, 11, 11), time(9, 30), "Dentista"), (date(2026, 11, 13), None, "Entrega del TP")]),
    ("Anotá que pasado mañana tengo que llamar a mamá", [(date(2026, 11, 12), None, "Llamar a mamá")]),
    ("El 3/12 a las 14:30 final de Análisis", [(date(2026, 12, 3), time(14, 30), "Final de Análisis")]),
    ("Turno con el médico el lunes que viene a las 8 de la mañana", [(date(2026, 11, 16), time(8, 0), "Turno con el médico")]),
    ("En 2 semanas vence el seguro del auto", [(date(2026, 11, 24), None, "Vence el seguro del auto")]),
    ("Hoy a las 21 hs reunión del grupo", [(date(2026, 11, 10), time(21, 0), "Reunión del grupo")]),
    ("El miércoles 19 de noviembre a las 10 menos cuarto exposición", [(date(2026, 11, 19), time(9, 45), "Exposición")]),
    ("Mañana a la mañana ir al banco", [(date(2026, 11, 11), None, "Ir al banco")]),
    ("El 5 de enero viaje a Córdoba al mediodía", [(date(2027, 1, 5), time(12, 0), "Viaje a Córdoba")]),
    ("El 2 cumpleaños de Juan", [(date(2026, 12, 2), None, "Cumpleaños de Juan")]),  # el 2 ya pasó: el mes que viene
])
def test_extrae_fechas(texto, esperado):
    assert _notas(texto) == esperado


def test_sin_fecha():
    assert _notas("Comprar pan y leche") == []


def test_las_sueltas_no_son_hora():
    assert _notas("el viernes repasar las dos materias")[0][1] is None


# ─── Bot ──────────────────────────────────────────────────────────────────────

@pytest.fixture
def bot(db_session, monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "123:TOKEN")
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", CHAT)
    monkeypatch.setattr(config, "TELEGRAM_USUARIO_EMAIL", "dueno@mail.com")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")  # los tests nunca le hablan a Google
    fabrica = sessionmaker(autocommit=False, autoflush=False, bind=db_session.bind)
    monkeypatch.setattr(telegram_bot, "SessionLocal", fabrica)
    monkeypatch.setattr(telegram_bot, "_ahora_argentina", lambda: AHORA)
    telegram_bot._esperando.clear()
    telegram_bot._notas_sin_fecha.clear()
    u = models.Usuario(email="dueno@mail.com", password_hash="x", rol=models.RolEnum.USER)
    db_session.add(u)
    db_session.commit()
    return db_session, u


def _eventos(db):
    db.expire_all()
    return db.query(models.Evento).order_by(models.Evento.fecha).all()


def test_texto_con_fecha_se_anota(bot):
    db, u = bot
    texto, botones = telegram_bot.responder_completo("el jueves a las 18 parcial de física", CHAT)
    assert "Anotado" in texto and "Parcial de física" in texto
    [e] = _eventos(db)
    assert (e.fecha, e.hora_inicio, e.personal, e.creado_por_id) == (date(2026, 11, 12), time(18, 0), True, u.id)
    assert botones[0][0][1] == f"nota:borrar:{e.id}"


def test_chat_ajeno_no_anota(bot):
    db, _ = bot
    assert telegram_bot.responder_completo("el jueves parcial", "999") is None
    assert _eventos(db) == []


def test_sin_fecha_pregunta_y_despues_anota(bot):
    db, _ = bot
    texto, botones = telegram_bot.responder_completo("/anotar comprar pan", CHAT)
    assert "¿Para cuándo" in texto and _eventos(db) == []
    texto, _ = telegram_bot.responder_completo("el viernes a las 10", CHAT)
    assert "Anotado" in texto and "No entendí" not in texto
    assert telegram_bot._notas_sin_fecha == {}
    [e] = _eventos(db)
    assert (e.fecha, e.hora_inicio, e.titulo) == (date(2026, 11, 13), time(10, 0), "Comprar pan")


def test_sin_fecha_boton_manana(bot):
    db, _ = bot
    telegram_bot._guardar_notas("llamar al plomero", CHAT)
    telegram_bot.responder_boton("nota:manana", CHAT)
    [e] = _eventos(db)
    assert (e.fecha, e.titulo) == (date(2026, 11, 11), "Llamar al plomero")


def test_borrar_solo_lo_propio(bot):
    db, u = bot
    otro = models.Usuario(email="otro@mail.com", password_hash="x", rol=models.RolEnum.USER)
    db.add(otro)
    db.commit()
    ajeno = models.Evento(titulo="ajeno", fecha=date(2026, 11, 20), personal=True, creado_por_id=otro.id)
    inst = models.Evento(titulo="feriado", fecha=date(2026, 11, 20), personal=False)
    db.add_all([ajeno, inst])
    db.commit()
    for e in (ajeno, inst):
        texto, _ = telegram_bot.responder_boton(f"nota:borrar:{e.id}", CHAT)
        assert "No encontré" in texto
    assert len(_eventos(db)) == 2
    telegram_bot.responder_completo("el viernes dentista", CHAT)
    propio = [e for e in _eventos(db) if e.titulo == "Dentista"][0]
    texto, _ = telegram_bot.responder_boton(f"nota:borrar:{propio.id}", CHAT)
    assert "Borré" in texto and len(_eventos(db)) == 2


def test_agenda_ordenada_y_solo_mias(bot):
    db, u = bot
    db.add_all([
        models.Evento(titulo="Final", fecha=date(2026, 12, 3), hora_inicio=time(14, 30), personal=True, creado_por_id=u.id),
        models.Evento(titulo="Dentista", fecha=date(2026, 11, 11), hora_inicio=time(9, 30), personal=True, creado_por_id=u.id),
        models.Evento(titulo="Cuota", fecha=date(2026, 11, 11), personal=True, creado_por_id=u.id),
        models.Evento(titulo="Viejo", fecha=date(2026, 11, 1), personal=True, creado_por_id=u.id),
        models.Evento(titulo="Feriado", fecha=date(2026, 11, 20), personal=False),
    ])
    db.commit()
    texto, _ = telegram_bot.responder_completo("/agenda", CHAT)
    assert texto.index("Cuota") < texto.index("Dentista") < texto.index("Final")
    assert "Viejo" not in texto and "Feriado" not in texto
    texto, _ = telegram_bot.responder_boton("cmd:agendatodo", CHAT)
    assert "Feriado" in texto


def test_nota_de_voz(bot, monkeypatch):
    db, _ = bot
    enviados = []
    monkeypatch.setattr(telegram_api, "descargar_archivo", lambda fid: b"OGG")
    monkeypatch.setattr(notas_voz, "transcribir", lambda audio, pista=None: "Mañana a las 9 dentista")
    monkeypatch.setattr(telegram_bot, "_enviar", lambda chat, r: enviados.append(r))
    telegram_bot._procesar_voz(CHAT, "FILE")
    assert "Dentista" in enviados[0][0] and "🗣️" in enviados[0][0]
    assert len(_eventos(db)) == 1


def test_transcriptor_caido(bot, monkeypatch):
    enviados = []
    monkeypatch.setattr(telegram_api, "descargar_archivo", lambda fid: b"OGG")

    def caido(audio, pista=None):
        raise notas_voz.TranscriptorCaido()
    monkeypatch.setattr(notas_voz, "transcribir", caido)
    monkeypatch.setattr(telegram_bot, "_enviar", lambda chat, r: enviados.append(r))
    telegram_bot._procesar_voz(CHAT, "FILE")
    assert "transcriptor" in enviados[0][0]
