"""Ubicación aproximada de las visitas al link público, sin salir a internet."""
import json
from io import BytesIO

import pytest

from app import departamentos_mendoza, visitas_progreso as vp

IP = "8.8.8.8"
MENDOZA = {"status": "success", "countryCode": "AR", "regionName": "Mendoza", "city": "Mendoza"}


@pytest.fixture
def servicios(monkeypatch):
    """Respuestas falsas de los dos servicios; una excepción simula que no responde."""
    estado = {"ip-api": MENDOZA, "db-ip": OSError("sin red"), "pedidos": []}

    def urlopen(req, timeout=None):
        cual = "db-ip" if "db-ip.com" in req.full_url else "ip-api"
        estado["pedidos"].append(cual)
        if isinstance(estado[cual], Exception):
            raise estado[cual]
        return BytesIO(json.dumps(estado[cual]).encode("utf-8"))

    monkeypatch.setattr(vp.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(vp, "_geo_cache", {})
    return estado


def _dbip(ciudad, provincia="Mendoza"):
    return {"countryCode": "AR", "stateProv": provincia, "city": ciudad}


@pytest.mark.parametrize(
    "localidad, esperado",
    [
        ("Villa Nueva", "Mendoza - Guaymallén"),
        ("Los Corralitos", "Mendoza - Guaymallén"),
        ("Godoy Cruz", "Mendoza - Godoy Cruz"),
        ("Maipu", "Mendoza - Maipú"),
        ("El Challao", "Mendoza - Las Heras"),
        ("Mendoza (Quinta Sección)", "Mendoza - Capital"),
        ("Mendoza", "Mendoza"),
        ("San José", "Mendoza - San José"),  # existe en dos departamentos
    ],
)
def test_muestra_el_departamento(servicios, localidad, esperado):
    servicios["db-ip"] = _dbip(localidad)
    assert vp._resolver_ubicacion(IP, "AR", None, None) == ("AR", esperado)


def test_db_ip_en_otra_provincia_no_se_usa(servicios):
    servicios["db-ip"] = _dbip("Buenos Aires (Palermo)", "Buenos Aires F.D.")
    assert vp._resolver_ubicacion(IP, "AR", None, None) == ("AR", "Mendoza")


def test_si_db_ip_no_responde_queda_lo_de_ip_api(servicios):
    servicios["ip-api"] = dict(MENDOZA, city="Godoy Cruz")
    assert vp._resolver_ubicacion(IP, "AR", None, None) == ("AR", "Mendoza - Godoy Cruz")


def test_si_no_responde_ninguno_queda_el_pais(servicios):
    servicios["ip-api"] = OSError("sin red")
    assert vp._resolver_ubicacion(IP, "AR", None, None) == ("AR", None)


def test_fuera_de_mendoza_no_cambia_ni_consulta_db_ip(servicios):
    servicios["ip-api"] = dict(MENDOZA, regionName="Santa Fe", city="Rosario")
    assert vp._resolver_ubicacion(IP, "AR", None, None) == ("AR", "Rosario, Santa Fe")
    assert servicios["pedidos"] == ["ip-api"]


def test_con_la_ciudad_de_cloudflare_tambien_busca_el_departamento(servicios):
    servicios["db-ip"] = _dbip("Villa Nueva")
    assert vp._resolver_ubicacion(IP, "AR", "Mendoza", "Mendoza") == ("AR", "Mendoza - Guaymallén")
    assert servicios["pedidos"] == ["db-ip"]


def test_la_misma_ip_se_consulta_una_sola_vez(servicios):
    servicios["db-ip"] = _dbip("Villa Nueva")
    primera = vp._resolver_ubicacion(IP, "AR", None, None)
    assert vp._resolver_ubicacion(IP, "AR", None, None) == primera
    assert servicios["pedidos"] == ["ip-api", "db-ip"]


def test_una_ip_privada_no_se_consulta(servicios):
    assert vp._resolver_ubicacion("192.168.1.5", "AR", None, None) == ("AR", None)
    assert servicios["pedidos"] == []


def test_texto_final():
    assert vp.formatear_ubicacion("AR", departamentos_mendoza.describir("Villa Nueva")) == "Mendoza - Guaymallén (AR)"
