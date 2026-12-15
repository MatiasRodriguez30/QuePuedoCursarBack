from __future__ import annotations
from datetime import date, datetime, time
from typing import Dict, Optional, List
from pydantic import BaseModel, constr
from app.models import TipoPrerequisito, EstadoEnum, RolEnum, OrigenEvento


# ─────────────────────────────────────────────
# Auth
# ─────────────────────────────────────────────

class RegisterRequest(BaseModel):
    email: str
    password: str


class LoginRequest(BaseModel):
    email: str
    password: str


class UsuarioOut(BaseModel):
    id: int
    email: str
    rol: RolEnum
    apodo: str

    class Config:
        orm_mode = True


# Letras (con acentos), números, espacios y _ - . ; 2 a 20 caracteres.
class ApodoUpdate(BaseModel):
    apodo: constr(strip_whitespace=True, min_length=2, max_length=20, regex=r"^[\w .\-]+$")


# ─────────────────────────────────────────────
# Grupos
# ─────────────────────────────────────────────

class GrupoCreate(BaseModel):
    nombre: constr(strip_whitespace=True, min_length=2, max_length=40)


class GrupoUnirse(BaseModel):
    codigo: constr(strip_whitespace=True, min_length=4, max_length=16)


class GrupoPreferenciasUpdate(BaseModel):
    comparte: bool


class MiembroOut(BaseModel):
    usuario_id: int
    apodo: str
    comparte: bool
    en_linea: bool


class GrupoYoOut(BaseModel):
    usuario_id: int
    apodo: str
    comparte: bool


class GrupoOut(BaseModel):
    id: int
    nombre: str
    codigo: str
    creado_en: datetime
    yo: GrupoYoOut
    miembros: List[MiembroOut]


class CursandoEntry(BaseModel):
    """Un miembro del grupo (que comparte progreso) cursando una materia."""
    materia_id: int
    usuario_id: int
    apodo: str


class RankingEntry(BaseModel):
    posicion: int
    usuario_id: int
    apodo: str
    materias_aprobadas: int
    soy_yo: bool


class AnioResumen(BaseModel):
    anio: int
    cantidad: int


class MateriaAprobadaEntry(BaseModel):
    materia_id: int
    codigo: str
    nombre: str
    fecha_aprobacion: datetime


class PerfilUsuarioOut(BaseModel):
    usuario_id: int
    apodo: str
    total_aprobadas: int
    por_anio: List[AnioResumen]
    materias: List[MateriaAprobadaEntry]


class UsuarioAdminOut(BaseModel):
    """Igual que UsuarioOut, más datos que sólo le interesan al panel de
    administración (ver GET /usuarios, admin-only)."""
    id: int
    email: str
    rol: RolEnum
    creado_en: datetime

    class Config:
        orm_mode = True


class UsuarioRolUpdate(BaseModel):
    rol: RolEnum


class TokenOut(BaseModel):
    token: str
    usuario: UsuarioOut


class ForgotPasswordRequest(BaseModel):
    email: str


class ResetPasswordRequest(BaseModel):
    token: str
    password: str


# ─────────────────────────────────────────────
# Carrera
# ─────────────────────────────────────────────

class CarreraCreate(BaseModel):
    nombre: str
    plan_nombre: Optional[str] = None
    horas_excepcion_ultimo_anio: Optional[int] = None


class CarreraUpdate(BaseModel):
    nombre: Optional[str] = None
    plan_nombre: Optional[str] = None
    horas_excepcion_ultimo_anio: Optional[int] = None


class CarreraOut(BaseModel):
    id: int
    nombre: str
    plan_nombre: Optional[str] = None
    horas_excepcion_ultimo_anio: Optional[int] = None

    class Config:
        orm_mode = True


# ─────────────────────────────────────────────
# Materia
# ─────────────────────────────────────────────

class MateriaBase(BaseModel):
    codigo: str
    nombre: str
    descripcion: Optional[str] = None
    anio: Optional[int] = None
    cuatrimestre: Optional[int] = None
    horas_semanales: Optional[int] = None
    es_basica_compartida: bool = False


class MateriaCreate(MateriaBase):
    carrera_id: int
    # Si se omite (o se manda vacío), el backend lo autogenera a partir del ID interno.
    codigo: Optional[str] = None


class MateriaUpdate(BaseModel):
    codigo: Optional[str] = None
    nombre: Optional[str] = None
    descripcion: Optional[str] = None
    anio: Optional[int] = None
    cuatrimestre: Optional[int] = None
    horas_semanales: Optional[int] = None
    es_basica_compartida: Optional[bool] = None


class MateriaOut(MateriaBase):
    id: int
    carrera_id: Optional[int] = None

    class Config:
        orm_mode = True


# ─────────────────────────────────────────────
# Prerequisito
# ─────────────────────────────────────────────

class PrerequisitoCreate(BaseModel):
    materia_id: int
    materia_requerida_id: int
    tipo: TipoPrerequisito


class PrerequisitoOut(BaseModel):
    id: int
    materia_id: int
    materia_requerida_id: int
    tipo: TipoPrerequisito
    materia_requerida: MateriaOut

    class Config:
        orm_mode = True


# ─────────────────────────────────────────────
# Estado
# ─────────────────────────────────────────────

class EstadoMateriaUpdate(BaseModel):
    estado: EstadoEnum


class EstadoMateriaOut(BaseModel):
    materia_id: int
    usuario_id: int
    estado: EstadoEnum
    fecha_aprobacion: Optional[datetime] = None
    materia: MateriaOut

    class Config:
        orm_mode = True


# ─────────────────────────────────────────────
# Consultas
# ─────────────────────────────────────────────

class MateriaConEstado(BaseModel):
    materia: MateriaOut
    estado: EstadoEnum
    puede_cursar: bool
    prerequisitos: List[PrerequisitoOut]

    class Config:
        orm_mode = True


# ─────────────────────────────────────────────
# Configuración por carrera (año / cuatrimestre actual del alumno)
# ─────────────────────────────────────────────

class ConfigUpdate(BaseModel):
    anio_actual: Optional[int] = None
    cuatrimestre_actual: Optional[int] = None


class ConfigOut(BaseModel):
    carrera_id: Optional[int] = None
    anio_actual: Optional[int] = None
    cuatrimestre_actual: Optional[int] = None

    class Config:
        orm_mode = True


# ─────────────────────────────────────────────
# Evento (agenda)
# ─────────────────────────────────────────────

class EventoCreate(BaseModel):
    titulo: str
    descripcion: Optional[str] = None
    ubicacion: Optional[str] = None
    fecha: date
    hora_inicio: Optional[time] = None
    hora_fin: Optional[time] = None
    # True = sólo lo va a ver quien lo crea. False = institucional, para
    # todos (sólo un ADMIN puede crear uno institucional).
    personal: bool = False


class EventoUpdate(BaseModel):
    titulo: Optional[str] = None
    descripcion: Optional[str] = None
    ubicacion: Optional[str] = None
    fecha: Optional[date] = None
    hora_inicio: Optional[time] = None
    hora_fin: Optional[time] = None
    personal: Optional[bool] = None


class EventoOut(BaseModel):
    id: int
    titulo: str
    descripcion: Optional[str] = None
    ubicacion: Optional[str] = None
    fecha: date
    hora_inicio: Optional[time] = None
    hora_fin: Optional[time] = None
    origen: OrigenEvento
    personal: bool
    creado_por_id: Optional[int] = None

    class Config:
        orm_mode = True


# ─────────────────────────────────────────────
# Perfil Público Compartible
# ─────────────────────────────────────────────

class PerfilPublicoConfigOut(BaseModel):
    activo: bool
    codigo: Optional[str] = None
    carrera_id: Optional[int] = None
    apodo: str
    nombre: Optional[str] = None


class PerfilPublicoConfigUpdate(BaseModel):
    activo: Optional[bool] = None
    carrera_id: Optional[int] = None
    nombre: Optional[str] = None


class CarreraPublicaOut(BaseModel):
    id: int
    nombre: str
    plan_nombre: Optional[str] = None
    horas_excepcion_ultimo_anio: Optional[int] = None

    class Config:
        orm_mode = True


class MateriaPublicaOut(BaseModel):
    id: int
    codigo: str
    nombre: str
    anio: Optional[int] = None
    cuatrimestre: Optional[int] = None
    horas_semanales: Optional[int] = None
    es_basica_compartida: bool = False

    class Config:
        orm_mode = True


class PrerequisitoPublicoOut(BaseModel):
    id: int
    materia_id: int
    materia_requerida_id: int
    tipo: TipoPrerequisito

    class Config:
        orm_mode = True


class PerfilPublicoResumen(BaseModel):
    total_obligatorias: int
    aprobadas: int
    regulares: int
    cursando: int
    aprobadas_electivas: int
    porcentaje_aprobadas: float


class PerfilPublicoOut(BaseModel):
    apodo: str
    carrera: CarreraPublicaOut
    resumen: PerfilPublicoResumen
    materias: List[MateriaPublicaOut]
    prerequisitos: List[PrerequisitoPublicoOut]
    estados: Dict[int, EstadoEnum]
    actualizado_en: Optional[datetime] = None
