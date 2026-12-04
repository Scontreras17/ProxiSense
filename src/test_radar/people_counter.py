"""Contador experimental de cruces para una puerta usando el LiDAR 8x8.

El algoritmo cuenta cruces de una zona lateral a la opuesta; no identifica personas.
La frecuencia de salida depende del sensor y del flujo serie real.

Con un fondo calibrado (`Baseline`) solo cuentan las celdas que estan mas cerca que la habitacion
vacia; sin fondo se usa unicamente el umbral de distancia, de modo que paredes o muebles dentro del
umbral cuentan como presencia permanente. Las celdas se agrupan por vecindad y se descartan los
grupos pequenos (ruido); el cruce se sigue con el centroide del grupo mas grande.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass

import numpy as np

from .baseline import Baseline


@dataclass
class CountSnapshot:
    people_in: int = 0
    people_out: int = 0
    occupancy: int = 0
    sample_hz: float = 0.0
    active_cells: int = 0
    centroid_column: float | None = None
    last_direction: str | None = None


def largest_group(mask: np.ndarray, min_cells: int = 1) -> tuple[list[tuple[int, int]], int]:
    """Agrupa celdas activas vecinas (8 direcciones).

    Devuelve (celdas del grupo mas grande, total de celdas en grupos de al menos `min_cells`).
    """
    # La máscara marca las celdas candidatas a objeto. Recorremos sus vecinas
    # en ocho direcciones y evitamos visitar dos veces la misma celda.
    visited = np.zeros(mask.shape, dtype=bool)
    best: list[tuple[int, int]] = []
    kept = 0
    for row, column in zip(*np.nonzero(mask)):
        if visited[row, column]:
            continue
        group, pending = [], [(int(row), int(column))]
        visited[row, column] = True
        # Búsqueda por vecindad: una pila reúne las celdas conectadas.
        # Así se separan grupos espaciales en vez de contar píxeles sueltos.
        while pending:
            r, c = pending.pop()
            group.append((r, c))
            for dr in (-1, 0, 1):
                for dc in (-1, 0, 1):
                    nr, nc = r + dr, c + dc
                    if (dr or dc) and 0 <= nr < mask.shape[0] and 0 <= nc < mask.shape[1] and mask[nr, nc] and not visited[nr, nc]:
                        visited[nr, nc] = True
                        pending.append((nr, nc))
        # Los grupos pequeños pueden ser ruido. Se conserva el grupo válido
        # más grande, por lo que no se sigue a varias personas por separado.
        if len(group) >= min_cells:
            kept += len(group)
            if len(group) > len(best):
                best = group
    return best, kept


class DoorwayCounter:
    """Cuenta cruces de izquierda/derecha en una zona de paso, con anti-rebote."""

    def __init__(
        self,
        threshold_mm: float = 1800.0,
        entry_side: str = "left",
        initial_occupancy: int = 0,
        stable_frames: int = 2,
        cooldown_seconds: float = 0.25,
        release_seconds: float = 0.4,
        baseline: Baseline | None = None,
        min_cells: int = 2,
    ) -> None:
        if entry_side not in {"left", "right"}:
            raise ValueError("entry_side debe ser 'left' o 'right'.")
        self.threshold_mm = threshold_mm
        self.baseline = baseline
        self.min_cells = max(1, min_cells)
        self.entry_side = entry_side
        self.stable_frames = max(1, stable_frames)
        self.cooldown_seconds = cooldown_seconds
        self.release_seconds = release_seconds
        # La ocupación inicial debe conocerse: el sensor no sabe cuántas
        # personas estaban dentro antes de encender el programa.
        self.snapshot = CountSnapshot(occupancy=max(0, initial_occupancy))
        # Estas variables guardan el estado temporal de una trayectoria:
        # lado candidato, lado confirmado, paso central y último cruce.
        self._candidate_side: str | None = None
        self._candidate_count = 0
        self._last_side: str | None = None
        self._last_cross = float("-inf")
        self._last_presence: float | None = None
        self._saw_center = False
        self.foreground_frame = np.zeros((8, 8))
        self._sample_times: deque[float] = deque(maxlen=100)

    def update(self, frame: np.ndarray, now: float | None = None) -> dict | None:
        now = time.monotonic() if now is None else now
        # Cada actualización procesa una matriz de distancias en milímetros.
        # Se descartan valores no finitos, sin retorno o fuera del umbral.
        matrix = np.asarray(frame, dtype=float).reshape(8, 8)
        # Filtra mediciones imposibles y, si está disponible, el fondo calibrado.
        valid = np.isfinite(matrix) & (matrix > 0) & (matrix < 4000) & (matrix <= self.threshold_mm)
        # El fondo calibrado ayuda a excluir paredes y objetos estáticos.
        # Sin él se depende del umbral, con mayor riesgo de falsas presencias.
        if self.baseline is not None:
            valid &= self.baseline.foreground(matrix)
        # Se sigue únicamente el grupo conectado más grande que supera el mínimo.
        group, _ = largest_group(valid, self.min_cells)
        # Se calcula la posición usando las columnas del grupo, no una foto
        # ni una identificación de la persona que pudo generar el reflejo.
        cols = np.array([column for _, column in group], dtype=float)
        self.snapshot.active_cells = len(group)
        self.foreground_frame.fill(0)
        for row, column in group:
            self.foreground_frame[row, column] = matrix[row, column]
        # La frecuencia se calcula con tiempos observados; no es el objetivo configurado.
        # La frecuencia se estima con los tiempos de las muestras recibidas;
        # configurar un intervalo deseado no garantiza esa frecuencia real.
        self._sample_times.append(now)
        if len(self._sample_times) >= 2:
            elapsed = max(self._sample_times[-1] - self._sample_times[0], 1e-6)
            self.snapshot.sample_hz = (len(self._sample_times) - 1) / elapsed
        # Tras una ausencia suficiente se olvida la trayectoria anterior.
        if self._last_presence is not None and now - self._last_presence >= self.release_seconds:
            self._last_side = None
            self._saw_center = False
            self._candidate_side = None
            self._candidate_count = 0
        # Si no existe grupo válido no hay posición que seguir ni cruce.
        # Después de una ausencia prolongada se reinicia la trayectoria.
        if not cols.size:
            self.snapshot.centroid_column = None
            self._candidate_side = None
            self._candidate_count = 0
            return None

        self._last_presence = now
        # El centroide es la columna media del grupo detectado. A partir de
        # ella se clasifica la posición en izquierda, centro o derecha.
        centroid = float(np.mean(cols))
        self.snapshot.centroid_column = centroid
        # La columna media divide el campo en izquierda, centro y derecha.
        side = "left" if centroid <= 2.75 else "right" if centroid >= 4.25 else None
        if side is None:
            self._saw_center = self._last_side is not None
            self._candidate_side = None
            self._candidate_count = 0
            return None

        # Exige varias lecturas estables antes de confirmar un lado.
        if side == self._candidate_side:
            self._candidate_count += 1
        else:
            self._candidate_side = side
            self._candidate_count = 1
        # Pedir lecturas consecutivas en el mismo lado reduce decisiones
        # causadas por un salto aislado; no elimina todos los falsos positivos.
        if self._candidate_count < self.stable_frames:
            return None

        # Un cruce requiere origen, paso por el centro y llegada al lado opuesto.
        # Un cruce necesita un origen confirmado, observar el centro y llegar
        # al lado opuesto. Acercarse y regresar no debería sumar un cruce.
        origin = self._last_side
        if side == origin:
            self._saw_center = False
            return None
        crossed_center = self._saw_center
        self._last_side = side
        self._saw_center = False
        # El intervalo mínimo entre cruces limita duplicados inmediatos.
        # Si falta alguna condición se actualiza el seguimiento, sin contar.
        if origin is None or not crossed_center or now - self._last_cross < self.cooldown_seconds:
            return None

        # El lado de origen configurado decide si el cruce es entrada o salida.
        # El lado configurado como entrada define la dirección: invertir el
        # montaje puede requerir cambiar entry_side de left a right.
        entering = origin == self.entry_side
        direction = "in" if entering else "out"
        if direction == "in":
            self.snapshot.people_in += 1
            self.snapshot.occupancy += 1
        else:
            self.snapshot.people_out += 1
            # Se registra la salida, pero la ocupación no puede ser negativa.
            # El resultado es estimado y puede desviarse si se pierde un cruce.
            self.snapshot.occupancy = max(0, self.snapshot.occupancy - 1)
        self.snapshot.last_direction = direction
        self._last_cross = now
        self._last_side = side
        # Este evento reúne el resultado local para informar a la terminal
        # y al servidor; el conteo no se decide en la página web.
        return {
            "direction": direction,
            "people_in": self.snapshot.people_in,
            "people_out": self.snapshot.people_out,
            "occupancy": self.snapshot.occupancy,
            "centroid_column": round(centroid, 2),
            "sample_hz": round(self.snapshot.sample_hz, 1),
            "timestamp": time.time(),
        }

    def telemetry(self) -> dict:
        return {
            "sample_hz": round(self.snapshot.sample_hz, 1),
            "people_in": self.snapshot.people_in,
            "people_out": self.snapshot.people_out,
            "occupancy": self.snapshot.occupancy,
        }
