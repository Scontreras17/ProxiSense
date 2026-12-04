"""Servicio de presencia: avisa por Telegram cuando algo se queda cerca del LiDAR.

Es el antiguo proxisense.py, con la misma logica (confirmacion sostenida, una alerta por evento,
modo privacidad, reconexion) pero con las credenciales en variables de entorno y, opcionalmente,
ignorando el fondo calibrado.
"""
from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, time as clock_time

import numpy as np
import requests
import serial

from .baseline import Baseline
from .config import MonitorConfig
from .reporter import Reporter
from .sensor import parse_row


@dataclass
class DetectionState:
    """Exige que la presencia se mantenga antes de notificar."""
    confirm_seconds: float = 1.0
    detected_since: float | None = None
    notification_sent: bool = False
    last_near_at: float | None = None

    def update(self, object_near: bool, now: float) -> bool:
        # El monitor requiere presencia sostenida; no calcula entradas ni
        # salidas. Una interrupción breve de hasta 0,5 s no reinicia el estado.
        if object_near:
            self.last_near_at = now
        elif self.last_near_at is None or now - self.last_near_at > 0.5:
            self.detected_since, self.notification_sent = None, False
            return False
        if self.detected_since is None:
            self.detected_since = now
            return False
        # Se emite una sola notificación por presencia continua. Para volver
        # a avisar debe desaparecer la presencia durante el tiempo de rearme.
        if now - self.detected_since >= self.confirm_seconds and not self.notification_sent:
            self.notification_sent = True
            return True
        return False


def parse_distances(line: str) -> list[float]:
    """Acepta `742` y filas como `y0: 1200 1300 ...`. Todo esta en mm."""
    line = re.sub(r"^\s*y[0-7]\s*:\s*", "", line, flags=re.IGNORECASE)
    return [float(value) for value in re.findall(r"\d+(?:\.\d+)?", line)]


def privacy_active(config: MonitorConfig, now: datetime | None = None) -> bool:
    if not config.privacy_enabled:
        return False
    # El intervalo puede cruzar medianoche; si inicio y fin coinciden,
    # el código considera activa la privacidad durante todo el día.
    current = (now or datetime.now()).time()
    start = datetime.strptime(config.privacy_start, "%H:%M").time()
    end = datetime.strptime(config.privacy_end, "%H:%M").time()
    if start == end:
        return True
    return start <= current < end if start < end else current >= start or current < end


class TelegramNotifier:
    """Envia alertas; un fallo de red queda registrado sin detener el servicio."""

    def __init__(self, token: str | None = None, chat_id: str | None = None) -> None:
        # Las credenciales se leen del entorno para evitar escribir secretos
        # en el código fuente o subirlos accidentalmente al repositorio.
        self.token = (token if token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
        self.chat_id = (chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")).strip()

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id) and not (self.token.startswith("PON_AQUI") or self.chat_id.startswith("PON_AQUI"))

    def send(self, distance_mm: float) -> bool:
        if not self.configured:
            logging.warning("Telegram no esta configurado (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID): alerta omitida.")
            return False
        message = ("ProxiSense detecto una presencia sostenida.\n"
                   f"Distancia minima: {distance_mm:.0f} mm.\n"
                   f"Hora: {datetime.now():%Y-%m-%d %H:%M:%S}")
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={"chat_id": self.chat_id, "text": message}, timeout=10,
            )
            response.raise_for_status()
            logging.info("Alerta de Telegram enviada.")
            return True
        except requests.RequestException as error:
            # El mensaje de requests incluye la URL, y la URL contiene el token: se oculta.
            logging.error("No se pudo enviar Telegram: %s", str(error).replace(self.token, "***"))
            return False


def process_stream(lines: Iterable[str], state: DetectionState, config: MonitorConfig,
                   baseline: Baseline | None, notifier: TelegramNotifier, reporter: Reporter | None = None) -> None:
    # Esta ruta acepta filas de la matriz o una distancia simple por línea.
    # Mantiene el estado de presencia, distinto del contador de cruces.
    matrix = np.full((8, 8), 4000.0)
    for line in lines:
        parsed = parse_row(line)
        frame = None
        if parsed is not None:           # trama 8x8: fila yN
            row, values = parsed
            matrix[row] = values
            frame = matrix
            visible = (matrix > 0) & (matrix < 4000)
            # Si hay calibración, ignora mediciones que corresponden al fondo.
            if baseline is not None:
                visible &= baseline.foreground(matrix)
            valid = matrix[visible].tolist()
        else:                            # una distancia por linea
            valid = [v for v in parse_distances(line) if 0 < v < 10000]
        nearest = min(valid) if valid else None
        if reporter is not None:
            reporter.heartbeat(frame, nearest, sum(1 for v in valid if v <= config.distance_mm))
        if not valid:                    # nada nuevo a la vista: rearma el detector si corresponde
            state.update(False, time.monotonic())
            continue
        # Solo avisa cuando la distancia está dentro del umbral durante el
        # tiempo de confirmación y todavía no se notificó esta presencia.
        if state.update(nearest <= config.distance_mm, time.monotonic()):
            if privacy_active(config):
                logging.info("Presencia a %.0f mm; alerta silenciada por privacidad.", nearest)
                if reporter is not None:
                    reporter.event("presence", nearest, silenced=True, message="Silenciada por modo privacidad")
            else:
                logging.warning("Presencia confirmada a %.0f mm.", nearest)
                sent = notifier.send(nearest)
                if reporter is not None:
                    reporter.event("alert", nearest, message="Aviso enviado a Telegram" if sent else "Telegram no disponible o sin configurar")


def run_monitor(open_source: Callable[[], object], config: MonitorConfig,
                baseline: Baseline | None, notifier: TelegramNotifier, reporter: Reporter | None = None) -> None:
    """Servicio de fondo con reconexion ante una desconexion USB."""
    state = DetectionState(config.confirm_seconds)
    while True:
        try:
            with open_source() as source:
                logging.info("Sensor conectado.")
                process_stream(source.lines(), state, config, baseline, notifier, reporter)
            logging.info("La fuente de datos termino.")
            return
        # En modo monitor, una desconexión serie se informa y se reintenta.
        # Este comportamiento no debe asumirse para todos los demás modos.
        except serial.SerialException as error:
            logging.error("Sensor no disponible o desconectado: %s", error)
        except (OSError, UnicodeError) as error:
            logging.error("Error durante la lectura: %s", error)
        except KeyboardInterrupt:
            logging.info("Monitor detenido por el usuario.")
            return
        logging.info("Reintentando en %.0f segundos...", config.reconnect_seconds)
        time.sleep(config.reconnect_seconds)
