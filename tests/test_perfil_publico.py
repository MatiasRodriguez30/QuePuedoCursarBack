from app import models


def _poblar_materias(db_session, carrera):
    m1 = models.Materia(
        carrera_id=carrera.id, codigo="1", nombre="Análisis Matemático I", anio=1, cuatrimestre=1, horas_semanales=5
    )
    m2 = models.Materia(
        carrera_id=carrera.id, codigo="2", nombre="Análisis Matemático II", anio=2, cuatrimestre=1, horas_semanales=5
    )
    m3 = models.Materia(
        carrera_id=carrera.id, codigo="E-UX", nombre="Diseño UX (Electiva)", anio=4, cuatrimestre=1, horas_semanales=3
    )
    db_session.add_all([m1, m2, m3])
    db_session.commit()
    db_session.refresh(m1)
    db_session.refresh(m2)
    db_session.refresh(m3)

    pr = models.Prerequisito(
        materia_id=m2.id, materia_requerida_id=m1.id, tipo=models.TipoPrerequisito.REGULARIZADA
    )
    db_session.add(pr)
    db_session.commit()
    return m1, m2, m3


def test_perfil_publico_apagado_por_defecto_y_activacion(user_client, client, db_session, carrera):
    auth_client, _, usuario_id = user_client
    m1, m2, m3 = _poblar_materias(db_session, carrera)

    # Por defecto apagado y sin código
    r = auth_client.get("/perfil-publico/mio")
    assert r.status_code == 200
    data = r.json()
    assert data["activo"] is False
    assert data["codigo"] is None

    # Cargar progreso del usuario
    db_session.add(models.EstadoMateria(usuario_id=usuario_id, materia_id=m1.id, estado=models.EstadoEnum.PROMOCIONADA))
    db_session.add(models.EstadoMateria(usuario_id=usuario_id, materia_id=m2.id, estado=models.EstadoEnum.CURSANDO))
    db_session.add(models.EstadoMateria(usuario_id=usuario_id, materia_id=m3.id, estado=models.EstadoEnum.PROMOCIONADA))
    db_session.commit()

    # Activar perfil público -> genera código corto de 6 caracteres
    r = auth_client.put("/perfil-publico/mio", json={"activo": True, "carrera_id": carrera.id})
    assert r.status_code == 200
    cfg = r.json()
    assert cfg["activo"] is True
    assert cfg["codigo"] is not None
    assert len(cfg["codigo"]) == 6
    assert cfg["carrera_id"] == carrera.id
    codigo = cfg["codigo"]

    # Consultar sin autenticación (visitante de Instagram)
    pub = client.get(f"/p/{codigo}")
    assert pub.status_code == 200
    payload = pub.json()
    assert "email" not in payload
    assert payload["carrera"]["nombre"] == carrera.nombre
    assert payload["resumen"]["total_obligatorias"] == 2
    assert payload["resumen"]["aprobadas"] == 1
    assert payload["resumen"]["cursando"] == 1
    assert payload["resumen"]["aprobadas_electivas"] == 1
    assert payload["resumen"]["porcentaje_aprobadas"] == 50.0
    assert len(payload["materias"]) == 3
    assert len(payload["prerequisitos"]) == 1
    assert payload["estados"][str(m1.id)] == "PROMOCIONADA"
    assert payload["estados"][str(m2.id)] == "CURSANDO"

    # Desactivar -> el link deja de funcionar (404)
    r = auth_client.put("/perfil-publico/mio", json={"activo": False})
    assert r.status_code == 200
    assert r.json()["activo"] is False
    assert client.get(f"/p/{codigo}").status_code == 404


def test_perfil_publico_regenerar_codigo(user_client, client, db_session, carrera):
    auth_client, _, _ = user_client
    _poblar_materias(db_session, carrera)

    r = auth_client.put("/perfil-publico/mio", json={"activo": True, "carrera_id": carrera.id})
    codigo_viejo = r.json()["codigo"]
    assert client.get(f"/p/{codigo_viejo}").status_code == 200

    r2 = auth_client.post("/perfil-publico/mio/regenerar")
    assert r2.status_code == 200
    codigo_nuevo = r2.json()["codigo"]
    assert len(codigo_nuevo) == 6
    assert codigo_nuevo != codigo_viejo

    # Viejo devuelve 404, nuevo devuelve 200
    assert client.get(f"/p/{codigo_viejo}").status_code == 404
    assert client.get(f"/p/{codigo_nuevo}").status_code == 200


def test_perfil_publico_nombre_personalizado(user_client, client, db_session, carrera):
    auth_client, _, _ = user_client
    _poblar_materias(db_session, carrera)

    r = auth_client.put(
        "/perfil-publico/mio",
        json={"activo": True, "carrera_id": carrera.id, "nombre": "Matías"},
    )
    assert r.status_code == 200
    assert r.json()["nombre"] == "Matías"
    codigo = r.json()["codigo"]

    pub = client.get(f"/p/{codigo}")
    assert pub.status_code == 200
    assert pub.json()["apodo"] == "Matías"

    # Limpiar nombre vuelve al apodo por defecto
    r2 = auth_client.put("/perfil-publico/mio", json={"nombre": ""})
    assert r2.status_code == 200
    assert r2.json()["nombre"] is None
    assert client.get(f"/p/{codigo}").json()["apodo"] == r2.json()["apodo"]


def test_perfil_publico_inexistente_404(client):
    assert client.get("/p/zzzzzz").status_code == 404
