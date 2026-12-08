def test_docs_apagadas_por_defecto(app_test):
    for ruta in ("/docs", "/redoc", "/openapi.json"):
        assert app_test.get(ruta).status_code == 404


def test_health_responde(app_test):
    r = app_test.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
