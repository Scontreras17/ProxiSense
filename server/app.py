"""Servidor ProxiSense: recibe eventos y latidos desde casa y los muestra en un panel web.

Variables de entorno:
    PROXISENSE_API_KEY    clave que deben enviar los dispositivos (cabecera X-API-Key). Obligatoria.
    DASHBOARD_PASSWORD    contrasena para abrir el panel en el navegador. Obligatoria.
    DASHBOARD_USER        usuario del panel (por defecto "admin").
    PROXISENSE_DB         ruta de la base SQLite (por defecto data/proxisense.db).
    PROXISENSE_RETENTION_DAYS  dias que se conserva el historial (por defecto 90).

Si falta alguna clave obligatoria, el servidor rechaza las peticiones en vez de quedar abierto.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

STATIC = Path(__file__).resolve().parent / "static"
ONLINE_SECONDS = 30.0        # sin latidos durante este tiempo = "sin señal"
RECENT_EVENTS = 30
HOURS = 24
_state_revision = 0

app = FastAPI(title="ProxiSense", docs_url=None, redoc_url=None, openapi_url=None)
basic = HTTPBasic(auto_error=False)


# ---------------------------------------------------------------- base de datos
def db_path() -> Path:
    return Path(os.environ.get("PROXISENSE_DB", "data/proxisense.db"))


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # El archivo SQLite pertenece al equipo donde se ejecuta este servidor:
    # puede ser Lightsail o el PC local, con bases de datos independientes.
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        # WAL facilita la convivencia de lecturas y escrituras concurrentes.
        # devices conserva el último estado; events guarda el historial.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS devices (
                device TEXT PRIMARY KEY, last_seen REAL NOT NULL,
                nearest_mm REAL, cells_near INTEGER, frame TEXT,
                sample_hz REAL, people_in INTEGER NOT NULL DEFAULT 0,
                people_out INTEGER NOT NULL DEFAULT 0, occupancy INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, device TEXT NOT NULL,
                kind TEXT NOT NULL, distance_mm REAL, silenced INTEGER NOT NULL DEFAULT 0, message TEXT);
            CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
            """
        )
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(devices)")}
        for name, declaration in (
            ("sample_hz", "REAL"),
            ("people_in", "INTEGER NOT NULL DEFAULT 0"),
            ("people_out", "INTEGER NOT NULL DEFAULT 0"),
            ("occupancy", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in columns:
                conn.execute("ALTER TABLE devices ADD COLUMN " + name + " " + declaration)
        yield conn
        conn.commit()
    finally:
        conn.close()


def purge_old(conn: sqlite3.Connection) -> None:
    days = float(os.environ.get("PROXISENSE_RETENTION_DAYS", "90"))
    conn.execute("DELETE FROM events WHERE ts < ?", (time.time() - days * 86400,))


# ---------------------------------------------------------------- autenticacion
def _same(a: str, b: str) -> bool:
    return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def require_device_key(x_api_key: str = Header(default="")) -> None:
    # La API del dispositivo requiere una clave compartida en X-API-Key.
    # Si no está configurada, el servidor rechaza la solicitud.
    expected = os.environ.get("PROXISENSE_API_KEY", "")
    if not expected:
        raise HTTPException(503, "Servidor sin PROXISENSE_API_KEY configurada.")
    if not _same(x_api_key, expected):
        raise HTTPException(401, "Clave de API invalida.")


def require_dashboard_login(credentials: HTTPBasicCredentials | None = Depends(basic)) -> None:
    # El acceso al panel utiliza credenciales HTTP Basic independientes de
    # la clave del dispositivo; se comparan sin imprimirlas en el registro.
    password = os.environ.get("DASHBOARD_PASSWORD", "")
    if not password:
        raise HTTPException(503, "Servidor sin DASHBOARD_PASSWORD configurada.")
    user = os.environ.get("DASHBOARD_USER", "admin")
    if credentials is None or not (_same(credentials.username, user) and _same(credentials.password, password)):
        raise HTTPException(401, "Usuario o contrasena incorrectos.", headers={"WWW-Authenticate": 'Basic realm="ProxiSense"'})


# ---------------------------------------------------------------- modelos
class Heartbeat(BaseModel):
    device: str = Field(min_length=1, max_length=64)
    # Pydantic valida que, si llega una matriz, contenga exactamente 64 valores.
    # Los contadores opcionales no pueden ser negativos.
    frame: list[float] | None = Field(default=None, min_length=64, max_length=64, description="matriz 8x8 por filas, en mm")
    nearest_mm: float | None = None
    cells_near: int | None = Field(default=None, ge=0, le=64)
    sample_hz: float | None = Field(default=None, ge=0, le=10000)
    people_in: int | None = Field(default=None, ge=0)
    people_out: int | None = Field(default=None, ge=0)
    occupancy: int | None = Field(default=None, ge=0)


class Event(BaseModel):
    device: str = Field(min_length=1, max_length=64)
    kind: str = Field(pattern="^(alert|presence|info|count_in|count_out)$", description="alert/presence/info o cruce de entrada/salida")
    distance_mm: float | None = None
    silenced: bool = False
    message: str | None = Field(default=None, max_length=300)


# ---------------------------------------------------------------- API para los dispositivos
def _notify_state_changed() -> None:
    global _state_revision
    _state_revision = time.monotonic_ns()


@app.post("/api/heartbeat", dependencies=[Depends(require_device_key)])
def heartbeat(body: Heartbeat) -> dict[str, bool]:
    import json

    # Conserva el último estado del dispositivo; los cruces se guardan por separado.
    # El estado del sensor se guarda asociado a su identificador. La matriz
    # se serializa en JSON porque SQLite almacena aquí ese campo como texto.
    frame = json.dumps([round(v) for v in body.frame]) if body.frame is not None else None
    with connect() as conn:
        conn.execute(
            """INSERT INTO devices(device, last_seen, nearest_mm, cells_near, frame, sample_hz, people_in, people_out, occupancy)
               VALUES(:device, :ts, :nearest_mm, :cells_near, :frame, :sample_hz,
                      COALESCE(:people_in, 0), COALESCE(:people_out, 0), COALESCE(:occupancy, 0))
               ON CONFLICT(device) DO UPDATE SET last_seen=:ts, nearest_mm=:nearest_mm,
               cells_near=:cells_near, frame=COALESCE(:frame, devices.frame),
               sample_hz=COALESCE(:sample_hz, devices.sample_hz),
               people_in=COALESCE(:people_in, devices.people_in),
               people_out=COALESCE(:people_out, devices.people_out),
               occupancy=COALESCE(:occupancy, devices.occupancy)""",
            {"device": body.device, "ts": time.time(), "nearest_mm": body.nearest_mm,
             "cells_near": body.cells_near, "frame": frame, "sample_hz": body.sample_hz,
             "people_in": body.people_in, "people_out": body.people_out, "occupancy": body.occupancy},
        )
    # Avisar del cambio permite que las vistas conectadas reciban un estado
    # actualizado mediante la transmisión en vivo.
    _notify_state_changed()
    return {"ok": True}


@app.post("/api/events", dependencies=[Depends(require_device_key)])
def add_event(body: Event) -> dict[str, bool]:
    # El evento se persiste en SQLite y luego se notifica a las vistas conectadas.
    with connect() as conn:
        # Un evento registra un hecho concreto y su instante de recepción.
        # Los parámetros SQL evitan construir la consulta con datos crudos.
        conn.execute(
            "INSERT INTO events(ts, device, kind, distance_mm, silenced, message) VALUES(?,?,?,?,?,?)",
            (time.time(), body.device, body.kind, body.distance_mm, int(body.silenced), body.message),
        )
        conn.execute(
            "INSERT INTO devices(device, last_seen) VALUES(?, ?) ON CONFLICT(device) DO UPDATE SET last_seen=excluded.last_seen",
            (body.device, time.time()),
        )
        purge_old(conn)
    _notify_state_changed()
    return {"ok": True}


# ---------------------------------------------------------------- panel
def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


@app.get("/api/state", dependencies=[Depends(require_dashboard_login)])
def state() -> JSONResponse:
    import json

    now = time.time()
    with connect() as conn:
        devices = [
            {
                # En línea significa que hubo actividad dentro del plazo;
                # no verifica físicamente la exactitud de los cruces.
                "device": row["device"], "online": now - row["last_seen"] <= ONLINE_SECONDS,
                "seconds_ago": round(now - row["last_seen"], 1), "nearest_mm": row["nearest_mm"],
                "cells_near": row["cells_near"], "frame": json.loads(row["frame"]) if row["frame"] else None,
                "sample_hz": row["sample_hz"], "people_in": row["people_in"],
                "people_out": row["people_out"], "occupancy": row["occupancy"],
            }
            for row in conn.execute("SELECT * FROM devices ORDER BY device")
        ]
        events = [
            {"ts": _iso(row["ts"]), "device": row["device"], "kind": row["kind"], "distance_mm": row["distance_mm"],
             "silenced": bool(row["silenced"]), "message": row["message"]}
            for row in conn.execute("SELECT * FROM events ORDER BY ts DESC LIMIT ?", (RECENT_EVENTS,))
        ]
        buckets = [{"alerts": 0, "presences": 0, "entries": 0, "exits": 0} for _ in range(HOURS)]
        for row in conn.execute(
            "SELECT CAST((? - ts) / 3600 AS INTEGER) AS age, kind, COUNT(*) AS n FROM events "
            "WHERE ts > ? AND kind IN ('alert','presence','count_in','count_out') GROUP BY age, kind", (now, now - HOURS * 3600)
        ):
            if 0 <= row["age"] < HOURS:
                buckets[HOURS - 1 - row["age"]][{"alert": "alerts", "presence": "presences", "count_in": "entries", "count_out": "exits"}[row["kind"]]] += row["n"]
    for index, bucket in enumerate(buckets):
        bucket["hour_start"] = _iso(now - (HOURS - index) * 3600)
    return JSONResponse({"now": _iso(now), "online_seconds": ONLINE_SECONDS, "devices": devices, "events": events, "hourly": buckets},
                        headers={"Cache-Control": "no-store"})



@app.get("/api/history", dependencies=[Depends(require_dashboard_login)])
def history(start: str | None = None, end: str | None = None, device: str | None = None, kind: str | None = None) -> JSONResponse:
    conditions, params = [], []
    for value, operator in ((start, ">="), (end, "<")):
        if value:
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    raise ValueError("timezone required")
                params.append(parsed.timestamp())
            except (ValueError, OverflowError):
                raise HTTPException(400, "Fecha inválida")
            conditions.append("ts " + operator + " ?")
    if device:
        conditions.append("device = ?")
        params.append(device)
    if kind:
        if kind not in {"count_in", "count_out", "alert", "presence", "info"}:
            raise HTTPException(400, "Tipo inválido")
        conditions.append("kind = ?")
        params.append(kind)
    sql = "SELECT * FROM events" + (" WHERE " + " AND ".join(conditions) if conditions else "") + " ORDER BY ts DESC, id DESC LIMIT 501"
    with connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return JSONResponse({"events": [{"id": r["id"], "ts": _iso(r["ts"]), "device": r["device"], "kind": r["kind"], "distance_mm": r["distance_mm"]} for r in rows[:500]], "truncated": len(rows) > 500}, headers={"Cache-Control": "no-store"})

async def _stream_state() -> AsyncIterator[bytes]:
    # SSE envía cambios y también actualiza periódicamente el estado de conexión.
    revision = None
    next_refresh = 0.0
    # SSE mantiene abierta una respuesta HTTP y entrega instantáneas cuando
    # cambia el estado; también refresca para detectar dispositivos sin señal.
    while True:
        if revision != _state_revision or time.monotonic() >= next_refresh:
            revision = _state_revision
            snapshot = await run_in_threadpool(state)
            yield b"data: " + snapshot.body + b"\n\n"
            # Refresh even if no writes arrive so disconnected devices expire.
            next_refresh = time.monotonic() + 2.0
        await asyncio.sleep(0.05)


@app.get("/api/live", dependencies=[Depends(require_dashboard_login)])
def live() -> StreamingResponse:
    # El navegador recibe mensajes del servidor mediante Server-Sent Events.
    # No se trata de WebSocket ni de un canal bidireccional.
    return StreamingResponse(
        _stream_state(), media_type="text/event-stream",
        headers={"Cache-Control": "no-store, no-transform"},
    )


@app.get("/", dependencies=[Depends(require_dashboard_login)])
def dashboard() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/assets/sensor-online.png", dependencies=[Depends(require_dashboard_login)], include_in_schema=False)
def sensor_online_art() -> FileResponse:
    return FileResponse(STATIC / "sensor-online.png", media_type="image/png")


@app.get("/assets/music-icon.png", dependencies=[Depends(require_dashboard_login)], include_in_schema=False)
def music_icon() -> FileResponse:
    return FileResponse(STATIC / "music-icon.png", media_type="image/png")


@app.get("/assets/midnight-platform.mp3", dependencies=[Depends(require_dashboard_login)], include_in_schema=False)
def background_music() -> FileResponse:
    return FileResponse(STATIC / "midnight-platform.mp3", media_type="audio/mpeg")


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}
