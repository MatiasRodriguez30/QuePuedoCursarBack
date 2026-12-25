import secrets
from collections import Counter

from fastapi import APIRouter, Depends, HTTPException, Request
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy.orm import Session

from app import auth, models, schemas, visitas_progreso
from app.database import get_db

router = APIRouter(tags=["Perfil Público"])
limiter = Limiter(key_func=get_remote_address)

# Alfabeto corto sin caracteres ambiguos (0/o, 1/l/i) para links fáciles de leer
_ALFABETO = "abcdefghjkmnpqrstuvwxyz23456789"
_LONGITUD_CODIGO = 6


def _generar_codigo_unico(db: Session) -> str:
    for _ in range(30):
        codigo = "".join(secrets.choice(_ALFABETO) for _ in range(_LONGITUD_CODIGO))
        existe = (
            db.query(models.Usuario.id)
            .filter(models.Usuario.perfil_publico_codigo == codigo)
            .first()
        )
        if not existe:
            return codigo
    raise HTTPException(status_code=500, detail="No se pudo generar un código único")


def _resolver_carrera(db: Session, usuario: models.Usuario):
    if usuario.perfil_publico_carrera_id is not None:
        carrera = (
            db.query(models.Carrera)
            .filter(models.Carrera.id == usuario.perfil_publico_carrera_id)
            .first()
        )
        if carrera is not None:
            return carrera

    # Si no eligió carrera explícita, tomar la que tenga más materias marcadas
    estados_usuario = (
        db.query(models.EstadoMateria, models.Materia.carrera_id)
        .join(models.Materia, models.EstadoMateria.materia_id == models.Materia.id)
        .filter(
            models.EstadoMateria.usuario_id == usuario.id,
            models.EstadoMateria.estado != models.EstadoEnum.NO_CURSADA,
            models.Materia.carrera_id.isnot(None),
        )
        .all()
    )
    if estados_usuario:
        carrera_mas_usada_id = Counter(cid for _, cid in estados_usuario).most_common(1)[0][0]
        carrera = db.query(models.Carrera).filter(models.Carrera.id == carrera_mas_usada_id).first()
        if carrera is not None:
            return carrera

    return db.query(models.Carrera).order_by(models.Carrera.id).first()


def _config_out(usuario: models.Usuario) -> schemas.PerfilPublicoConfigOut:
    return schemas.PerfilPublicoConfigOut(
        activo=bool(usuario.perfil_publico_activo),
        codigo=usuario.perfil_publico_codigo,
        carrera_id=usuario.perfil_publico_carrera_id,
        apodo=usuario.apodo,
        nombre=usuario.perfil_publico_nombre,
    )


@router.get("/perfil-publico/mio", response_model=schemas.PerfilPublicoConfigOut)
def obtener_mi_perfil_publico(
    usuario: models.Usuario = Depends(auth.get_current_user),
):
    """Devuelve la configuración del link público del usuario autenticado."""
    return _config_out(usuario)


@router.put("/perfil-publico/mio", response_model=schemas.PerfilPublicoConfigOut)
def actualizar_mi_perfil_publico(
    datos: schemas.PerfilPublicoConfigUpdate,
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(auth.get_current_user),
):
    """Activa/desactiva el perfil público o cambia la carrera que se muestra."""
    if datos.carrera_id is not None:
        carrera = db.query(models.Carrera).filter(models.Carrera.id == datos.carrera_id).first()
        if not carrera:
            raise HTTPException(status_code=404, detail="Carrera no encontrada")
        usuario.perfil_publico_carrera_id = carrera.id

    if datos.activo is not None:
        usuario.perfil_publico_activo = datos.activo
        if datos.activo and not usuario.perfil_publico_codigo:
            usuario.perfil_publico_codigo = _generar_codigo_unico(db)

    if datos.nombre is not None:
        limpio = datos.nombre.strip()
        if len(limpio) > 40:
            raise HTTPException(status_code=400, detail="El nombre público no puede superar 40 caracteres")
        usuario.perfil_publico_nombre = limpio or None

    db.commit()
    db.refresh(usuario)
    return _config_out(usuario)


@router.post("/perfil-publico/mio/regenerar", response_model=schemas.PerfilPublicoConfigOut)
def regenerar_codigo_perfil_publico(
    db: Session = Depends(get_db),
    usuario: models.Usuario = Depends(auth.get_current_user),
):
    """Genera un nuevo código corto aleatorio e invalida el link anterior."""
    usuario.perfil_publico_codigo = _generar_codigo_unico(db)
    db.commit()
    db.refresh(usuario)
    return _config_out(usuario)


@router.get("/p/{codigo}", response_model=schemas.PerfilPublicoOut)
@limiter.limit("60/minute")
def ver_perfil_publico(
    request: Request,
    codigo: str,
    db: Session = Depends(get_db),
):
    """Devuelve el progreso público (solo lectura) asociado a un código corto.
    No expone email, id interno, eventos personales ni datos de grupo."""
    codigo_norm = codigo.strip().lower()
    if not codigo_norm or len(codigo_norm) > 16:
        raise HTTPException(status_code=404, detail="Perfil público no encontrado")

    usuario = (
        db.query(models.Usuario)
        .filter(
            models.Usuario.perfil_publico_codigo == codigo_norm,
            models.Usuario.perfil_publico_activo.is_(True),
        )
        .first()
    )
    if not usuario:
        raise HTTPException(status_code=404, detail="Perfil público no encontrado")

    carrera = _resolver_carrera(db, usuario)
    if not carrera:
        raise HTTPException(status_code=404, detail="No hay una carrera disponible para mostrar")

    # Registro interno de visita + alerta en Telegram (nunca rompe la respuesta pública)
    try:
        ip = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "")
        referer = request.query_params.get("ref") or request.headers.get("referer") or ""
        visitas_progreso.registrar_y_notificar(
            db,
            usuario=usuario,
            codigo=codigo_norm,
            ip=ip,
            user_agent=request.headers.get("user-agent", ""),
            referer=referer,
            pais=request.headers.get("cf-ipcountry"),
            ciudad=request.headers.get("cf-ipcity"),
            region=request.headers.get("cf-region"),
        )
    except Exception:
        pass

    materias = (
        db.query(models.Materia)
        .filter(models.Materia.carrera_id == carrera.id)
        .order_by(models.Materia.anio, models.Materia.cuatrimestre, models.Materia.id)
        .all()
    )
    materia_ids = [m.id for m in materias]

    prerequisitos = (
        db.query(models.Prerequisito)
        .filter(models.Prerequisito.materia_id.in_(materia_ids))
        .all()
        if materia_ids
        else []
    )

    estados_db = (
        db.query(models.EstadoMateria)
        .filter(
            models.EstadoMateria.usuario_id == usuario.id,
            models.EstadoMateria.materia_id.in_(materia_ids),
        )
        .all()
        if materia_ids
        else []
    )
    estados_map = {e.materia_id: e.estado for e in estados_db}
    fechas = [e.fecha_aprobacion for e in estados_db if e.fecha_aprobacion is not None]
    actualizado_en = max(fechas) if fechas else None

    obligatorias = [m for m in materias if not m.codigo.startswith("E-")]
    electivas = [m for m in materias if m.codigo.startswith("E-")]

    aprobadas = sum(1 for m in obligatorias if estados_map.get(m.id) == models.EstadoEnum.PROMOCIONADA)
    regulares = sum(1 for m in obligatorias if estados_map.get(m.id) == models.EstadoEnum.REGULAR)
    cursando = sum(1 for m in materias if estados_map.get(m.id) == models.EstadoEnum.CURSANDO)
    aprobadas_electivas = sum(1 for m in electivas if estados_map.get(m.id) == models.EstadoEnum.PROMOCIONADA)
    total_obligatorias = len(obligatorias)
    porcentaje = round((aprobadas / total_obligatorias) * 100, 1) if total_obligatorias > 0 else 0.0

    return schemas.PerfilPublicoOut(
        apodo=usuario.perfil_publico_nombre or usuario.apodo,
        carrera=schemas.CarreraPublicaOut.from_orm(carrera),
        resumen=schemas.PerfilPublicoResumen(
            total_obligatorias=total_obligatorias,
            aprobadas=aprobadas,
            regulares=regulares,
            cursando=cursando,
            aprobadas_electivas=aprobadas_electivas,
            porcentaje_aprobadas=porcentaje,
        ),
        materias=[schemas.MateriaPublicaOut.from_orm(m) for m in materias],
        prerequisitos=[schemas.PrerequisitoPublicoOut.from_orm(p) for p in prerequisitos],
        estados=estados_map,
        actualizado_en=actualizado_en,
    )
