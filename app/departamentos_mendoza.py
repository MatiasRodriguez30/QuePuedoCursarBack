"""
Departamentos de Mendoza y sus localidades (lista oficial de Georef Argentina).
Sirve para mostrar «Mendoza - Guaymallén» cuando un servicio de geolocalización
devuelve una localidad como «Villa Nueva».
"""
import unicodedata
from typing import Dict, Optional

# Quedan afuera los nombres que existen en dos departamentos (San José, Medrano,
# Jocolí y San Francisco del Monte): se muestran tal cual, sin adivinar.
_LOCALIDADES = {
    "Godoy Cruz": "Gobernador Benegas|Las Tortugas|Presidente Sarmiento",
    "Guaymallén": (
        "Bermejo|Buena Nueva|Capilla del Rosario|Colonia Segovia|Dorrego|El Sauce|General Belgrano|"
        "Jesús Nazareno|La Primavera|Las Cañas|Los Corralitos|Nueva Ciudad|Pedro Molina|"
        "Puente de Hierro|Rodeo de la Cruz|Villa Nueva"
    ),
    "Las Heras": (
        "Blanco Encalada|Capdevila|El Algarrobal|El Borbollón|El Challao|El Plumerillo|El Resguardo|"
        "El Zapallar|La Cieneguita|Las Cuevas|Los Penitentes|Panquehuá|Polvaredas|Puente del Inca|"
        "Punta de Vacas|Sierras de Encalada|Uspallata"
    ),
    "Luján de Cuyo": (
        "Agrelo|Cacheuta|Carrodilla|Chacras de Coria|Costa Flores|El Carrizal|El Salto|La Puntilla|"
        "Las Compuertas|Las Vegas|Mayor Drummond|Perdriel|Potrerillos|Ugarteche|Vistalba"
    ),
    "Maipú": (
        "Barrancas|Coquimbito|Cruz de Piedra|El Pedregal|Fray Luis Beltrán|General Gutiérrez|"
        "Luzuriaga|Rodeo del Medio|San Roque|Villa Teresa"
    ),
    "General Alvear": "Bowen|Carmensa|Los Compartos",
    "Junín": "Ingeniero Giagnoni|La Colonia|Los Barriales|Phillips|Rodríguez Peña",
    "La Paz": "Desaguadero|Villa Antigua",
    "Lavalle": (
        "3 de Mayo|Costa de Araujo|El Paramillo|El Vergel|Ingeniero Gustavo André|Jocolí Viejo|"
        "Las Violetas|Villa Tulumaya"
    ),
    "Malargüe": "Agua Escondida|Las Leñas",
    "Rivadavia": (
        "Andrade|Cuadro Ortega|El Mirador|La Central|La Esperanza|La Florida|La Libertad|"
        "Los Campamentos|Los Árboles|Mundo Nuevo|Reducción de Abajo|Santa María de Oro"
    ),
    "San Carlos": "Chilecito|Eugenio Bustos|La Consulta|Pareditas",
    "San Martín": (
        "Alto Verde|Chapanay|Chivilcoy|El Espino|El Ramblón|Montecaseros|Nueva California|Palmira|"
        "Tres Porteñas"
    ),
    "San Rafael": (
        "25 de Mayo|Capitán Montoya|Cuadro Benegas|Cuadro Nacional|El Nihuil|El Sosneado|El Tropezón|"
        "Goudge|Jaime Prats|La Llave Nueva|Las Malvinas|Los Reyunos|Monte Comán|Pobre Diablo|"
        "Punta del Agua|Rama Caída|Real del Padre|Salto de las Rosas|Villa Atuel|Villa Atuel Norte"
    ),
    "Santa Rosa": "La Dormida|Las Catitas",
    "Tunuyán": "Campo Los Andes|Colonia Las Rosas|El Manzano|Los Sauces|Vista Flores",
    "Tupungato": "Cordón del Plata|El Peral|El Zampal|La Arboleda|Villa Bastias",
}


def _normalizar(texto: Optional[str]) -> str:
    sin_acentos = unicodedata.normalize("NFKD", texto or "")
    limpio = "".join(c for c in sin_acentos if not unicodedata.combining(c))
    return " ".join(limpio.lower().split())


_DEPARTAMENTO: Dict[str, str] = {}
for _depto, _lista in _LOCALIDADES.items():
    for _nombre in (_depto, "Ciudad de " + _depto, *_lista.split("|")):
        _DEPARTAMENTO[_normalizar(_nombre)] = _depto


def es_mendoza(provincia: Optional[str]) -> bool:
    return _normalizar(provincia) in ("mendoza", "mendoza province", "provincia de mendoza")


def describir(localidad: Optional[str]) -> str:
    """«Villa Nueva» -> «Mendoza - Guaymallén». Si sólo se sabe «Mendoza», deja «Mendoza»:
    los servicios usan ese nombre tanto para la capital como para «no sé dónde»."""
    nombre, _, seccion = (localidad or "").strip().partition(" (")
    nombre = nombre.strip()
    if not nombre or es_mendoza(nombre):
        return "Mendoza - Capital" if nombre and seccion else "Mendoza"
    return "Mendoza - " + _DEPARTAMENTO.get(_normalizar(nombre), nombre)
