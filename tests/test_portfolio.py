import json
from datetime import date, datetime

import pytest
from sqlalchemy.orm import sessionmaker

from app import config, models, portfolio, telegram_bot

CHAT = "123"
CHROME = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"


@pytest.fixture(autouse=True)
def limpio(monkeypatch):
    portfolio._vistos.clear()
    monkeypatch.setattr(portfolio, "_ahora_argentina", lambda: datetime(2026, 12, 8, 10, 0))
    monkeypatch.setattr(config, "PORTFOLIO_SAL", "sal-de-prueba")


def _visita(client, cuerpo, ua=CHROME, ip="200.1.1.1", pais="AR"):
    return client.post(
        "/api/portfolio/visita",
        content=json.dumps(cuerpo) if not isinstance(cuerpo, (bytes, str)) else cuerpo,
        headers={"user-agent": ua, "cf-connecting-ip": ip, "cf-ipcountry": pais, "content-type": "text/plain"},
    )


def test_registra_una_visita_sin_guardar_la_ip(client, db_session):
    r = _visita(client, {"ruta": "/", "ref": "https://www.linkedin.com/feed/?trk=x"})
    assert r.status_code == 204
    v = db_session.query(models.PortfolioVisita).one()
    assert v.ruta == "/" and v.referente == "linkedin.com" and v.pais == "AR"
    assert v.dia == date(2026, 12, 8) and v.dispositivo == "escritorio"
    assert "200.1.1.1" not in v.visitante and len(v.visitante) == 32


def test_recargar_no_suma_pero_otra_persona_si(client, db_session):
    _visita(client, {"ruta": "/"})
    _visita(client, {"ruta": "/"})
    _visita(client, {"ruta": "/"}, ip="190.2.2.2", ua=IPHONE)
    visitas = db_session.query(models.PortfolioVisita).all()
    assert len(visitas) == 2
    assert {v.dispositivo for v in visitas} == {"escritorio", "movil"}


def test_ignora_bots_y_cuerpos_invalidos(client, db_session):
    assert _visita(client, {"ruta": "/"}, ua="Googlebot/2.1").status_code == 204
    assert _visita(client, {"ruta": "/"}, ua="TelegramBot (like TwitterBot)").status_code == 204
    assert _visita(client, "no es json", ip="9.9.9.9").status_code == 204
    assert _visita(client, "x" * 5000, ip="8.8.8.8").status_code == 204
    assert [v.ruta for v in db_session.query(models.PortfolioVisita).all()] == ["/", "/"]


def test_el_propio_sitio_y_paises_raros_no_cuentan_como_origen():
    assert portfolio.limpiar_referente("https://matidevs.site/#proyectos") is None
    assert portfolio.limpiar_referente("") is None
    assert portfolio.limpiar_referente("https://l.instagram.com/?u=x") == "instagram.com"
    assert portfolio.limpiar_ruta("estadisticas?x=1#y") == "/estadisticas"


def test_no_hay_endpoint_publico_de_estadisticas(client):
    assert client.get("/api/portfolio/estadisticas").status_code in (404, 405)


@pytest.fixture
def bot(db_session, monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "TOKEN")
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", CHAT)
    monkeypatch.setattr(telegram_bot, "SessionLocal", sessionmaker(bind=db_session.get_bind()))


def test_portfolio_en_telegram_sin_visitas(bot):
    texto, botones = telegram_bot.responder_completo("/portfolio", CHAT)
    assert "Todavía no entró nadie" in texto
    assert [d for fila in botones for _, d in fila] == ["cmd:portfolioadmin", "cmd:portfolio", "cmd:trabajo", "cmd:servicios"]


def test_portfolio_en_telegram_muestra_estadisticas(bot, client):
    _visita(client, {"ruta": "/", "ref": "https://www.linkedin.com/in/x"})
    _visita(client, {"ruta": "/", "ref": "https://github.com/x"}, ip="190.2.2.2", ua=IPHONE, pais="CL")
    texto, _ = telegram_bot.responder_boton("cmd:portfolio", CHAT)
    assert "Hoy: 2 visitas · 2 personas" in texto
    assert "linkedin.com: 1" in texto and "github.com: 1" in texto
    assert "AR: 1" in texto and "CL: 1" in texto
    assert "Celular: 1" in texto and "Computadora: 1" in texto


def test_portfolio_solo_para_el_dueno(bot):
    assert telegram_bot.responder_completo("/portfolio", "999") is None


def test_servicios_tiene_boton_de_portfolio(bot):
    _, botones = telegram_bot.responder_completo("/servicios", CHAT)
    assert "cmd:trabajo" in [d for fila in botones for _, d in fila]
    _, botones = telegram_bot.responder_boton("cmd:trabajo", CHAT)
    assert "cmd:portfolio" in [d for fila in botones for _, d in fila]


class _RespJson:
    def __init__(self, datos):
        self._raw = json.dumps(datos).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_portfolio_admin_sin_clave_avisa_y_no_llama(bot, monkeypatch):
    monkeypatch.setattr(config, "PORTFOLIO_CLAVE_INTERNA", "")
    llamadas = []
    monkeypatch.setattr(telegram_bot.urllib.request, "urlopen", lambda *a, **k: llamadas.append(a))
    texto, botones = telegram_bot.responder_completo("/portfolioadmin", CHAT)
    assert "PORTFOLIO_CLAVE_INTERNA" in texto
    assert [d for fila in botones for _, d in fila] == ["cmd:portfolio"]
    assert llamadas == []


def test_portfolio_admin_pide_enlace_y_arma_boton_url(bot, monkeypatch):
    monkeypatch.setattr(config, "PORTFOLIO_CLAVE_INTERNA", "clave-interna-test")
    monkeypatch.setattr(config, "PORTFOLIO_API_URL", "http://127.0.0.1:8095")
    capturado = {}

    def falso_urlopen(req, timeout=None):
        capturado.update(
            url=req.full_url,
            metodo=req.get_method(),
            cabeceras={k.lower(): v for k, v in req.header_items()},
        )
        return _RespJson({"url": "https://www.matidevs.site/admin#enlace=tok123", "vence_minutos": 5})

    monkeypatch.setattr(telegram_bot.urllib.request, "urlopen", falso_urlopen)
    texto, botones = telegram_bot.responder_boton("cmd:portfolioadmin", CHAT)
    assert capturado["url"] == "http://127.0.0.1:8095/api/interno/enlace"
    assert capturado["metodo"] == "POST"
    assert capturado["cabeceras"]["x-clave-interna"] == "clave-interna-test"
    assert "5 min" in texto and "clave-interna-test" not in texto
    assert [d for fila in botones for _, d in fila] == [
        "url:https://www.matidevs.site/admin#enlace=tok123",
        "cmd:portfolioadmin",
        "cmd:portfolio",
    ]
    assert telegram_bot.responder_completo("/portfolioadmin", "999") is None


def test_portfolio_admin_con_api_caida_responde_claro(bot, monkeypatch):
    monkeypatch.setattr(config, "PORTFOLIO_CLAVE_INTERNA", "clave-interna-test")

    def roto(*a, **k):
        raise OSError("connection refused")

    monkeypatch.setattr(telegram_bot.urllib.request, "urlopen", roto)
    texto, botones = telegram_bot.responder_completo("/portfolioadmin", CHAT)
    assert "No pude generar el enlace" in texto
    assert "clave-interna-test" not in texto
    assert [d for fila in botones for _, d in fila] == ["cmd:portfolio"]
