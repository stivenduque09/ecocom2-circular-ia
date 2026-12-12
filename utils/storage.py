"""Capa de persistencia SQLite y respaldo en GitHub para EcoCom2 Circular IA."""

from __future__ import annotations

import base64
import json
import logging
import re
import sqlite3
import time
from datetime import datetime
from io import BytesIO
from pathlib import Path

import streamlit as st
from PIL import Image, ImageOps

from utils.security import (
    _LOCK_DB,
    nombre_archivo_seguro,
    pseudonimo_residente,
    sin_emojis,
)

_log = logging.getLogger("ecocom2")

# ====================================================================
# PERSISTENCIA — SQLite en vez de JSON en /tmp
# ====================================================================
DB_PATH = Path(__file__).resolve().parent.parent / "data" / "ecocom2.db"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

_CAMPOS = [
    "Código", "Sector", "Referencia", "Objetos", "Peso (Kg)",
    "Predominante", "Clasificación", "Lat", "Lon", "Fecha", "Estado", "FotoB64",
    "Observaciones", "NotaVozB64", "FotosExtraB64", "CodigoResidente", "PHash",
    "Confirmaciones", "FotoClasificadaB64", "FotoResueltaB64", "FotoResueltaURL",
    "FechaResuelto", "ReportesFalsos", "FotoURL", "FotoClasificadaURL",
]
_COLUMNAS = [
    "codigo", "sector", "referencia", "objetos", "peso_kg",
    "predominante", "clasificacion", "lat", "lon", "fecha", "estado", "foto_b64",
    "observaciones", "nota_voz_b64", "fotos_extra_b64", "residente_codigo", "phash",
    "confirmaciones", "foto_clasificada_b64", "foto_resuelta_b64", "foto_resuelta_url",
    "fecha_resuelto", "reportes_falsos", "foto_url", "foto_clasificada_url",
]

RESPALDO_PATH_REPO = "data_backup/reportes_backup.json"
_CAMPOS_RESPALDO = [
    "Código", "Sector", "Referencia", "Objetos", "Peso (Kg)",
    "Predominante", "Clasificación", "Lat", "Lon", "Fecha", "Estado",
    "Observaciones", "CodigoResidente", "Confirmaciones",
    "FechaResuelto", "FotoResueltaURL", "ReportesFalsos",
    "FotoURL", "FotoClasificadaURL",
]


def _conectar_db():
    """Conexión SQLite segura ante varias sesiones a la vez (modo WAL + timeout 30s)."""
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
    except sqlite3.Error:
        pass
    return conn


def _crear_tabla():
    try:
        with _conectar_db() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS reportes (
                    codigo TEXT PRIMARY KEY,
                    sector TEXT,
                    referencia TEXT,
                    objetos INTEGER,
                    peso_kg REAL,
                    predominante TEXT,
                    clasificacion TEXT,
                    lat REAL,
                    lon REAL,
                    fecha TEXT,
                    estado TEXT,
                    foto_b64 TEXT,
                    observaciones TEXT
                )
            """)
            for col_sql in [
                "observaciones TEXT", "nota_voz_b64 TEXT",
                "fotos_extra_b64 TEXT", "residente_codigo TEXT",
                "phash TEXT", "confirmaciones INTEGER DEFAULT 0",
                "foto_clasificada_b64 TEXT", "foto_resuelta_b64 TEXT",
                "foto_resuelta_url TEXT", "fecha_resuelto TEXT",
                "reportes_falsos INTEGER DEFAULT 0",
                "foto_url TEXT", "foto_clasificada_url TEXT",
            ]:
                try:
                    conn.execute(f"ALTER TABLE reportes ADD COLUMN {col_sql}")
                except Exception:
                    pass
    except Exception as e:
        _log.error("No se pudo crear/migrar la tabla de reportes: %s", e)


_crear_tabla()


def cargar_reportes_disco():
    try:
        with _conectar_db() as conn:
            filas = conn.execute("SELECT * FROM reportes ORDER BY fecha ASC").fetchall()
        lista = [
            {campo: fila[col] for campo, col in zip(_CAMPOS, _COLUMNAS)}
            for fila in filas
        ]
        for r in lista:
            for k in ("Estado", "Clasificación", "Predominante"):
                if k in r:
                    r[k] = sin_emojis(r[k])
        return lista
    except Exception as e:
        _log.error("No se pudieron cargar los reportes: %s", e)
        return []


def _guardar_sqlite(reportes, eliminados=None, borrar_todo=False):
    """Escribe los reportes en SQLite mediante UPSERT transaccional."""
    try:
        with _LOCK_DB:
            with _conectar_db() as conn:
                if borrar_todo:
                    conn.execute("DELETE FROM reportes")
                elif eliminados:
                    conn.executemany(
                        "DELETE FROM reportes WHERE codigo = ?",
                        [(c,) for c in eliminados],
                    )
                if reportes:
                    conn.executemany(
                        f"INSERT OR REPLACE INTO reportes ({','.join(_COLUMNAS)}) "
                        f"VALUES ({','.join('?' * len(_COLUMNAS))})",
                        [tuple(r.get(campo) for campo in _CAMPOS) for r in reportes],
                    )
        return True
    except Exception as e:
        _log.error("Fallo guardando en SQLite: %s", e)
        return False


def _sincronizar_con_db(reportes, eliminados=None):
    """Trae a la lista en memoria reportes guardados por otras sesiones."""
    try:
        excluidos = set(eliminados or [])
        conocidos = {r.get("Código") for r in reportes}
        for r_db in cargar_reportes_disco():
            cod = r_db.get("Código")
            if cod and cod not in conocidos and cod not in excluidos:
                reportes.append(r_db)
    except Exception as e:
        _log.error("Fallo sincronizando con la base: %s", e)


def generar_codigo(prefijo: str, base: int) -> str:
    """Genera un código único (REP-205, CRIT-512...) sin reutilizar eliminados."""
    usados = {r.get("Código") for r in st.session_state.get("reportes", [])}
    try:
        usados |= {r.get("Código") for r in cargar_reportes_disco()}
    except Exception:
        pass
    numeros = [
        int(m.group(1))
        for c in usados
        if c
        for m in [re.match(rf"^{re.escape(prefijo)}-(\d+)$", c)]
        if m
    ]
    n = max(numeros + [base - 1]) + 1
    return f"{prefijo}-{n}"


def _github_config():
    """Lee la configuración del respaldo desde st.secrets."""
    try:
        token = st.secrets.get("GITHUB_TOKEN", "").strip()
        repo = st.secrets.get("GITHUB_REPO", "").strip()
        branch = (
            str(st.secrets.get("GITHUB_BRANCH_DATOS", "")).strip()
            or st.secrets.get("GITHUB_BRANCH", "main").strip()
            or "main"
        )
        if token and repo:
            return token, repo, branch
    except Exception:
        pass
    return None, None, None


def respaldar_en_github(reportes: list):
    """Sube un respaldo liviano JSON de los reportes a GitHub con reintento ante HTTP 409."""
    token, repo, branch = _github_config()
    if not token:
        return False, "El respaldo no está configurado (falta GITHUB_TOKEN o GITHUB_REPO en Secrets)."
    try:
        import requests

        reportes_ligeros = [
            {c: r.get(c) for c in _CAMPOS_RESPALDO} for r in reportes
        ]
        for _rl in reportes_ligeros:
            _rl["CodigoResidente"] = pseudonimo_residente(_rl.get("CodigoResidente", ""))
        contenido = json.dumps(reportes_ligeros, ensure_ascii=False, indent=2)
        contenido_b64 = base64.b64encode(contenido.encode("utf-8")).decode("utf-8")

        url = f"https://api.github.com/repos/{repo}/contents/{RESPALDO_PATH_REPO}"
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
        }

        r_put = None
        for intento in range(3):
            r_get = requests.get(url, headers=headers, params={"ref": branch}, timeout=10)
            sha = r_get.json().get("sha") if r_get.status_code == 200 else None

            payload = {
                "message": f"Respaldo automático EcoCom2 — {datetime.now():%Y-%m-%d %H:%M} [skip ci]",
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

        detalle = ""
        try:
            detalle = r_put.json().get("message", "") if r_put is not None else ""
        except Exception:
            pass
        codigo_http = r_put.status_code if r_put is not None else "sin respuesta"
        return False, f"GitHub respondió {codigo_http}: {detalle or 'error desconocido'}"
    except Exception as e:
        return False, f"Error de conexión: {e}"


def subir_foto_evidencia_github(
    imagen_bytes: bytes,
    nombre_archivo: str,
    carpeta: str = "evidencias_resueltos",
):
    """Comprime (si >350 KB) y sube una foto JPEG al repo de GitHub con reintento ante HTTP 409."""
    token, repo, branch = _github_config()
    if not token:
        return None, "El respaldo en GitHub no está configurado (falta GITHUB_TOKEN o GITHUB_REPO en Secrets)."
    if not imagen_bytes:
        return None, "No hay imagen para subir."
    try:
        import requests

        if len(imagen_bytes) > 350 * 1024:
            try:
                _img = Image.open(BytesIO(imagen_bytes))
                _img = ImageOps.exif_transpose(_img).convert("RGB")
                if max(_img.size) > 1280:
                    _img.thumbnail((1280, 1280))
                _buf_comp = BytesIO()
                _img.save(_buf_comp, format="JPEG", quality=80, optimize=True)
                if _buf_comp.tell() < len(imagen_bytes):
                    imagen_bytes = _buf_comp.getvalue()
            except Exception as _e_comp:
                _log.warning("No se pudo comprimir evidencia %s: %s", nombre_archivo, _e_comp)

        contenido_b64 = base64.b64encode(imagen_bytes).decode("utf-8")
        ruta_repo = f"{nombre_archivo_seguro(carpeta)}/{nombre_archivo_seguro(nombre_archivo)}"
        url_api = f"https://api.github.com/repos/{repo}/contents/{ruta_repo}"
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
        }

        r_put = None
        for intento in range(3):
            r_get = requests.get(url_api, headers=headers, params={"ref": branch}, timeout=10)
            sha = r_get.json().get("sha") if r_get.status_code == 200 else None

            payload = {
                "message": f"Evidencia — {ruta_repo} [skip ci]",
                "content": contenido_b64,
                "branch": branch,
            }
            if sha:
                payload["sha"] = sha

            r_put = requests.put(url_api, headers=headers, json=payload, timeout=15)
            if r_put.status_code in (200, 201):
                return f"https://raw.githubusercontent.com/{repo}/{branch}/{ruta_repo}", ""
            if r_put.status_code == 409 and intento < 2:
                time.sleep(0.4 * (intento + 1))
                continue
            break

        detalle = ""
        try:
            detalle = r_put.json().get("message", "") if r_put is not None else ""
        except Exception:
            pass
        codigo_http = r_put.status_code if r_put is not None else "sin respuesta"
        return None, f"GitHub respondió {codigo_http}: {detalle or 'error desconocido'}"
    except Exception as e:
        return None, f"Error de conexión: {e}"


def restaurar_desde_github_si_vacio():
    """Recupera el último respaldo desde GitHub si el contenedor reinició con la BD vacía."""
    if st.session_state.get("reportes"):
        return
    token, repo, branch = _github_config()
    if not token:
        return
    try:
        import requests

        url = f"https://api.github.com/repos/{repo}/contents/{RESPALDO_PATH_REPO}"
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
        }
        r = requests.get(url, headers=headers, params={"ref": branch}, timeout=10)
        if r.status_code != 200:
            return
        contenido_b64 = r.json().get("content", "")
        contenido = base64.b64decode(contenido_b64).decode("utf-8")
        reportes_restaurados = json.loads(contenido)
        if reportes_restaurados:
            for _r in reportes_restaurados:
                for _k in ("Estado", "Clasificación", "Predominante"):
                    if _k in _r:
                        _r[_k] = sin_emojis(_r[_k])
            st.session_state.reportes = reportes_restaurados
            _guardar_sqlite(reportes_restaurados)
    except Exception:
        pass


def guardar_reportes_disco(reportes, eliminados=None, borrar_todo=False):
    """Guarda en SQLite local y respalda en GitHub."""
    if not borrar_todo:
        _sincronizar_con_db(reportes, eliminados)
    ok = _guardar_sqlite(reportes, eliminados=eliminados, borrar_todo=borrar_todo)
    if not ok:
        try:
            st.warning(
                "No se pudo guardar en la base local. Tu reporte sigue en "
                "pantalla, pero avísale a la administración si se repite."
            )
        except Exception:
            pass
    respaldar_en_github(reportes)
