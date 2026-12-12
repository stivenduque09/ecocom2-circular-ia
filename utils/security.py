"""Utilidades de seguridad, sanitización, pseudonimización y rate-limiting para EcoCom2."""

from __future__ import annotations

import hashlib
import hmac
import html as _html
import logging
import os
import re
import threading
import time

import streamlit as st

_log = logging.getLogger("ecocom2")

# ====================================================================
# SEGURIDAD — constantes
# ====================================================================
MAX_INTENTOS_ADMIN = 5
BLOQUEO_ADMIN_SEGUNDOS = 300          # 5 min de bloqueo tras demasiados intentos
DURACION_SESION_ADMIN_SEG = 60 * 60   # la sesión de admin caduca a la hora
MAX_BYTES_FOTO = 8 * 1024 * 1024      # 8 MB por foto
MAX_PIXELES_FOTO = 40_000_000         # evita "bombas de descompresión"
MAX_LADO_FOTO = 1600                  # lado mayor al que se reducen las fotos para analizarlas
APP_BUILD = "19-oct-2026 voz"         # sello para comprobar qué versión está corriendo
MAX_LARGO_MENSAJE_BOT = 500           # caracteres por mensaje a EcoBot
MAX_MENSAJES_BOT_HORA = 30            # mensajes a EcoBot por sesión y hora
MAX_MENSAJES_BOT_GLOBAL_HORA = 120    # tope global por hora para proteger la cuota de Gemini
MAX_BUSQUEDAS_HIST_GLOBAL = 40        # tope global cada 10 min contra barrido multi-sesión
MAX_LARGO_TEXTO_LIBRE = 600           # observaciones / referencia

_LOCK_DB = threading.Lock()

_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2300-\u23FF\u2600-\u27BF\u2B00-\u2BFF"
    "\uFE0F\u200D\u20E3\u2139\u2122]"
)


# ====================================================================
# SANITIZACIÓN Y FORMATO SEGURO
# ====================================================================
def esc(valor) -> str:
    """Escapa cualquier texto escrito por un usuario antes de meterlo en HTML
    (unsafe_allow_html, popups de folium, etc.). Evita XSS almacenado."""
    return _html.escape(str(valor if valor is not None else ""), quote=True)


def limpiar_texto_libre(txt: str, max_len: int = MAX_LARGO_TEXTO_LIBRE) -> str:
    """Quita caracteres de control, enlaces y celulares de un texto libre."""
    txt = "".join(ch for ch in (txt or "") if ch == "\n" or ch >= " ")
    txt = re.sub(r"(https?://|www\.)\S+", "[enlace eliminado]", txt, flags=re.IGNORECASE)
    txt = re.sub(
        r"(?<!\d)(?:\+?57[\s.-]?)?3\d{2}[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)",
        "[número oculto]",
        txt,
    )
    return txt.strip()[:max_len]


def seguro_excel(valor):
    """Evita inyección de fórmulas en Excel anteponiendo un apóstrofo."""
    if isinstance(valor, str) and valor[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + valor
    return valor


def sin_emojis(txt):
    """Quita emojis de un texto y deja los espacios ordenados."""
    if not isinstance(txt, str):
        return txt
    return re.sub(r"\s{2,}", " ", _EMOJI_RE.sub("", txt)).strip()


def semaforo(niv) -> str:
    """Devuelve 'rojo', 'amarillo' o 'verde' a partir del texto de clasificación."""
    t = str(niv or "").lower()
    if "\U0001F534" in t or "crítico" in t or "critico" in t or "rojo" in t:
        return "rojo"
    if "\U0001F7E1" in t or "amarillo" in t or "mixto" in t:
        return "amarillo"
    return "verde"


def solo_b64(valor) -> str:
    """Deja únicamente caracteres válidos de base64."""
    return re.sub(r"[^A-Za-z0-9+/=]", "", str(valor or ""))


def nombre_archivo_seguro(nombre: str) -> str:
    """Deja solo letras, números, guion y punto — sin rutas ni '..'."""
    base = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(nombre or ""))
    return base.lstrip(".")[:80] or "archivo.jpg"


# ====================================================================
# PSEUDONIMIZACIÓN DE RESIDENTES
# ====================================================================
def _sal_respaldo() -> str:
    """Secreto para ocultar los teléfonos en el respaldo (BACKUP_SALT)."""
    try:
        sal = str(st.secrets.get("BACKUP_SALT", "")).strip()
    except Exception:
        sal = ""
    return sal or os.environ.get("ECOCOM2_BACKUP_SALT", "").strip()


def pseudonimo_residente(codigo: str) -> str:
    """Convierte el teléfono/código de un residente en una huella HMAC-SHA256.
    Sin BACKUP_SALT devuelve '' (privacidad primero)."""
    codigo = (codigo or "").strip().lower()
    sal = _sal_respaldo()
    if not codigo or not sal:
        return ""
    if codigo.startswith("h:"):
        return codigo
    return "h:" + hmac.new(
        sal.encode("utf-8"), codigo.encode("utf-8"), hashlib.sha256
    ).hexdigest()[:32]


def coincide_residente(guardado, buscado) -> bool:
    """True si el código/teléfono buscado corresponde al guardado en un reporte."""
    g = (guardado or "").strip().lower()
    b = (buscado or "").strip().lower()
    if not g or not b:
        return False
    if g == b:
        return True
    if g.startswith("h:"):
        h = pseudonimo_residente(b)
        return bool(h) and hmac.compare_digest(g, h)
    return False


def contacto_visible(valor) -> str:
    """Para exportar: no mostrar huellas como si fueran teléfonos."""
    v = valor or ""
    return "(protegido)" if str(v).startswith("h:") else v


# ====================================================================
# RATE-LIMITING COMPARTIDO Y AUTENTICACIÓN ADMIN
# ====================================================================
@st.cache_resource
def _estado_rate_limit():
    """Estado compartido entre sesiones (nivel servidor) para que los límites
    de seguridad no se reinicien al recargar la página o abrir otra pestaña."""
    return {
        "lock": threading.Lock(),
        "admin_intentos": 0,
        "admin_bloqueado_hasta": 0.0,
        "ecobot_global": [],
        "hist_global": [],
    }


def verificar_credenciales_admin(password_ingresada: str):
    """Verifica la contraseña de administrador desde st.secrets / entorno en
    tiempo constante y con bloqueo compartido a nivel de servidor."""
    ahora = time.time()
    rl = _estado_rate_limit()
    with rl["lock"]:
        bloqueado_hasta = rl["admin_bloqueado_hasta"]
        if ahora < bloqueado_hasta:
            return False, (
                f"Demasiados intentos fallidos. Intenta de nuevo en "
                f"{int(bloqueado_hasta - ahora)} segundos."
            )

    if not password_ingresada:
        return False, "Ingresa la contraseña de administrador."

    hash_ingresado = hashlib.sha256(password_ingresada.encode("utf-8")).hexdigest()
    hash_configurado = ""
    try:
        if "ADMIN_PASS_SHA256" in st.secrets:
            hash_configurado = str(st.secrets["ADMIN_PASS_SHA256"]).strip().lower()
        elif "ADMIN_PASSWORD" in st.secrets:
            hash_configurado = hashlib.sha256(
                str(st.secrets["ADMIN_PASSWORD"]).encode("utf-8")
            ).hexdigest()
    except Exception:
        pass
    if not hash_configurado:
        hash_configurado = os.environ.get("ECOCOM2_ADMIN_HASH", "").strip().lower()
    if not hash_configurado:
        return False, (
            "El acceso de administrador no está configurado. Agrega "
            "ADMIN_PASS_SHA256 (o ADMIN_PASSWORD) en Settings → Secrets."
        )

    if hmac.compare_digest(hash_ingresado, hash_configurado):
        with rl["lock"]:
            rl["admin_intentos"] = 0
            rl["admin_bloqueado_hasta"] = 0.0
        st.session_state.admin_intentos = 0
        st.session_state.admin_login_ts = ahora
        return True, "Sesión iniciada"

    with rl["lock"]:
        intentos = rl["admin_intentos"] + 1
        rl["admin_intentos"] = intentos
        st.session_state.admin_intentos = intentos
        _log.warning("Intento fallido de acceso admin (%s/%s)", intentos, MAX_INTENTOS_ADMIN)
        if intentos >= MAX_INTENTOS_ADMIN:
            rl["admin_bloqueado_hasta"] = ahora + BLOQUEO_ADMIN_SEGUNDOS
            rl["admin_intentos"] = 0
            return False, "Acceso bloqueado 5 minutos por demasiados intentos fallidos."
        restantes = MAX_INTENTOS_ADMIN - intentos
    return False, f"Contraseña incorrecta. Intentos restantes: {restantes}."


def ecobot_cupo_disponible() -> bool:
    """Limita cuántas veces por hora se puede llamar a Gemini desde EcoBot
    (por sesión y con tope global compartido a nivel de servidor)."""
    ahora = time.time()
    marcas = [t for t in st.session_state.get("ecobot_marcas", []) if ahora - t < 3600]
    if len(marcas) >= MAX_MENSAJES_BOT_HORA:
        st.session_state.ecobot_marcas = marcas
        return False

    rl = _estado_rate_limit()
    with rl["lock"]:
        globales = [t for t in rl["ecobot_global"] if ahora - t < 3600]
        if len(globales) >= MAX_MENSAJES_BOT_GLOBAL_HORA:
            rl["ecobot_global"] = globales
            return False
        globales.append(ahora)
        rl["ecobot_global"] = globales

    marcas.append(ahora)
    st.session_state.ecobot_marcas = marcas
    return True


def admin_sesion_vigente() -> bool:
    """True si hay sesión admin y no ha caducado. Si caducó, la cierra."""
    if not st.session_state.get("admin_ok", False):
        return False
    inicio = st.session_state.get("admin_login_ts", 0.0)
    if time.time() - inicio > DURACION_SESION_ADMIN_SEG:
        st.session_state.admin_ok = False
        return False
    return True
