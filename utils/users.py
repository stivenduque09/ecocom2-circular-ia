"""Gestión de cuentas de usuario (registro, login PBKDF2, SQLite y respaldo en GitHub)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from datetime import datetime

import streamlit as st

from utils.security import _LOCK_DB, limpiar_texto_libre
from utils.storage import _conectar_db, _github_config

_log = logging.getLogger("ecocom2")

USUARIOS_RESPALDO_PATH = "data_backup/usuarios_backup.json"
PBKDF2_ITERACIONES = 120_000
MAX_INTENTOS_LOGIN_USER = 5
BLOQUEO_LOGIN_USER_SEG = 300        # 5 min de bloqueo por usuario
MAX_REGISTROS_GLOBAL_HORA = 20      # anti-spam de creación masiva de cuentas
_USUARIO_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,23}$")


@st.cache_resource
def _estado_rate_limit_usuarios():
    return {
        "lock": threading.Lock(),
        "fallos": {},           # usuario -> (intentos, bloqueado_hasta)
        "registros_ts": [],     # timestamps de registros en la última hora
    }


def _crear_tabla_usuarios():
    try:
        with _conectar_db() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS usuarios (
                    usuario TEXT PRIMARY KEY,
                    nombre TEXT NOT NULL,
                    barrio TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    creado_en TEXT NOT NULL
                )
            """)
    except Exception as e:
        _log.error("No se pudo crear la tabla de usuarios: %s", e)


_crear_tabla_usuarios()


def _hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERACIONES
    )
    return f"pbkdf2_sha256${PBKDF2_ITERACIONES}${salt.hex()}${dk.hex()}"


def _verificar_password(password: str, stored_hash: str) -> bool:
    try:
        alg, iters_s, salt_hex, dk_hex = stored_hash.split("$", 3)
        if alg != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iters_s),
        )
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


def _normalizar_usuario(usuario: str) -> str:
    return (usuario or "").strip().lower().lstrip("@")


def cargar_usuarios_disco() -> list[dict]:
    try:
        with _conectar_db() as conn:
            filas = conn.execute(
                "SELECT usuario, nombre, barrio, password_hash, creado_en "
                "FROM usuarios ORDER BY creado_en ASC"
            ).fetchall()
        return [dict(f) for f in filas]
    except Exception as e:
        _log.error("No se pudieron cargar los usuarios: %s", e)
        return []


def respaldar_usuarios_github() -> tuple[bool, str]:
    """Respalda la tabla de usuarios (solo hashes PBKDF2, nunca claves en claro) en GitHub."""
    token, repo, branch = _github_config()
    if not token:
        return False, "Respaldo en GitHub no configurado."
    try:
        import requests

        usuarios = cargar_usuarios_disco()
        contenido = json.dumps(usuarios, ensure_ascii=False, indent=2)
        contenido_b64 = base64.b64encode(contenido.encode("utf-8")).decode("utf-8")

        url = f"https://api.github.com/repos/{repo}/contents/{USUARIOS_RESPALDO_PATH}"
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
        }

        r_put = None
        for intento in range(3):
            r_get = requests.get(url, headers=headers, params={"ref": branch}, timeout=10)
            sha = r_get.json().get("sha") if r_get.status_code == 200 else None
            payload = {
                "message": f"Respaldo usuarios EcoCom2 — {datetime.now():%Y-%m-%d %H:%M} [skip ci]",
                "content": contenido_b64,
                "branch": branch,
            }
            if sha:
                payload["sha"] = sha
            r_put = requests.put(url, headers=headers, json=payload, timeout=10)
            if r_put.status_code in (200, 201):
                return True, ""
            if r_put.status_code == 409 and intento < 2:
                time.sleep(0.4 * (intento + 1))
                continue
            break
        return False, f"GitHub respondió {r_put.status_code if r_put else 'sin respuesta'}"
    except Exception as e:
        _log.warning("Error respaldando usuarios en GitHub: %s", e)
        return False, str(e)


def restaurar_usuarios_desde_github_si_vacio() -> None:
    """Restaura usuarios desde GitHub si el contenedor reinició con SQLite vacío."""
    if st.session_state.get("_usuarios_restaurados"):
        return
    st.session_state._usuarios_restaurados = True
    if cargar_usuarios_disco():
        return
    token, repo, branch = _github_config()
    if not token:
        return
    try:
        import requests

        url = f"https://api.github.com/repos/{repo}/contents/{USUARIOS_RESPALDO_PATH}"
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
        }
        r = requests.get(url, headers=headers, params={"ref": branch}, timeout=10)
        if r.status_code != 200:
            return
        contenido = base64.b64decode(r.json().get("content", "")).decode("utf-8")
        usuarios = json.loads(contenido)
        if usuarios:
            with _LOCK_DB:
                with _conectar_db() as conn:
                    conn.executemany(
                        "INSERT OR IGNORE INTO usuarios "
                        "(usuario, nombre, barrio, password_hash, creado_en) "
                        "VALUES (?, ?, ?, ?, ?)",
                        [
                            (
                                u["usuario"],
                                u["nombre"],
                                u["barrio"],
                                u["password_hash"],
                                u["creado_en"],
                            )
                            for u in usuarios
                            if u.get("usuario") and u.get("password_hash")
                        ],
                    )
    except Exception as e:
        _log.warning("No se pudieron restaurar usuarios desde GitHub: %s", e)


def registrar_usuario(
    usuario: str,
    nombre: str,
    barrio: str,
    password: str,
    password_confirm: str,
) -> tuple[bool, str, dict | None]:
    """Valida y crea una nueva cuenta de usuario comunitario."""
    u = _normalizar_usuario(usuario)
    nom = limpiar_texto_libre(nombre, max_len=60)
    bar = (barrio or "").strip()

    if not _USUARIO_RE.match(u):
        return (
            False,
            "El usuario debe tener entre 3 y 24 caracteres (letras minúsculas, números, '.', '_' o '-').",
            None,
        )
    if len(nom) < 2:
        return False, "Ingresa tu nombre o apodo (mínimo 2 caracteres).", None
    if not bar:
        return False, "Selecciona tu barrio de la Comuna 2.", None
    if len(password or "") < 8:
        return False, "La contraseña debe tener al menos 8 caracteres.", None
    if password != password_confirm:
        return False, "Las contraseñas no coinciden.", None

    ahora = time.time()
    rl = _estado_rate_limit_usuarios()
    with rl["lock"]:
        recientes = [t for t in rl["registros_ts"] if ahora - t < 3600]
        if len(recientes) >= MAX_REGISTROS_GLOBAL_HORA:
            rl["registros_ts"] = recientes
            return (
                False,
                "Se alcanzó temporalmente el límite de registros nuevos. Intenta en unos minutos.",
                None,
            )

    creado_en = datetime.now().strftime("%Y-%m-%d %H:%M")
    pwd_hash = _hash_password(password)

    try:
        with _LOCK_DB:
            with _conectar_db() as conn:
                existe = conn.execute(
                    "SELECT 1 FROM usuarios WHERE usuario = ?", (u,)
                ).fetchone()
                if existe:
                    return False, f"El usuario '@{u}' ya existe. Elige otro o inicia sesión.", None
                conn.execute(
                    "INSERT INTO usuarios (usuario, nombre, barrio, password_hash, creado_en) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (u, nom, bar, pwd_hash, creado_en),
                )
    except Exception as e:
        _log.error("Error registrando usuario %s: %s", u, e)
        return False, "No se pudo crear el usuario en este momento. Intenta de nuevo.", None

    with rl["lock"]:
        rl["registros_ts"].append(ahora)

    respaldar_usuarios_github()
    perfil = {"usuario": u, "nombre": nom, "barrio": bar, "creado_en": creado_en}
    return True, f"Usuario '@{u}' creado con éxito.", perfil


def autenticar_usuario(usuario: str, password: str) -> tuple[bool, str, dict | None]:
    """Autentica un usuario registrado con protección contra fuerza bruta."""
    u = _normalizar_usuario(usuario)
    if not u or not password:
        return False, "Ingresa tu usuario y contraseña.", None

    ahora = time.time()
    rl = _estado_rate_limit_usuarios()
    with rl["lock"]:
        intentos_prev, bloqueado_hasta = rl["fallos"].get(u, (0, 0.0))
        if ahora < bloqueado_hasta:
            return (
                False,
                f"Demasiados intentos fallidos para '@{u}'. Intenta de nuevo en {int(bloqueado_hasta - ahora)} s.",
                None,
            )

    try:
        with _conectar_db() as conn:
            fila = conn.execute(
                "SELECT usuario, nombre, barrio, password_hash, creado_en "
                "FROM usuarios WHERE usuario = ?",
                (u,),
            ).fetchone()
    except Exception as e:
        _log.error("Error consultando usuario %s: %s", u, e)
        return False, "Error al consultar la cuenta. Intenta de nuevo.", None

    if fila and _verificar_password(password, fila["password_hash"]):
        with rl["lock"]:
            rl["fallos"].pop(u, None)
        perfil = {
            "usuario": fila["usuario"],
            "nombre": fila["nombre"],
            "barrio": fila["barrio"],
            "creado_en": fila["creado_en"],
        }
        return True, f"Bienvenido, {perfil['nombre']}.", perfil

    with rl["lock"]:
        intentos = intentos_prev + 1
        if intentos >= MAX_INTENTOS_LOGIN_USER:
            rl["fallos"][u] = (0, ahora + BLOQUEO_LOGIN_USER_SEG)
            return False, "Cuenta bloqueada temporalmente por 5 minutos tras demasiados intentos fallidos.", None
        rl["fallos"][u] = (intentos, 0.0)
        restantes = MAX_INTENTOS_LOGIN_USER - intentos
    return False, f"Usuario o contraseña incorrectos. Intentos restantes: {restantes}.", None


def usuario_sesion_activa() -> dict | None:
    """Devuelve el perfil del usuario autenticado en sesión o None."""
    u = st.session_state.get("usuario_activo")
    return u if isinstance(u, dict) and u.get("usuario") else None


def cerrar_sesion_usuario() -> None:
    st.session_state.pop("usuario_activo", None)
    st.session_state.pop("mi_codigo_residente", None)
