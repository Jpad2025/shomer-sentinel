"""Condición de carrera en _acquire_scan_lock() (hallazgo Medio, auditoría Tracker).

4 dic 2026: shomer-tools corre con --workers 2 (2 procesos). _acquire_scan_lock()
hacía "¿hay lock? -> escribir lock" sin ninguna exclusión entre esos dos pasos --
dos requests casi simultáneas (doble clic, panel + otra pestaña) podían pasar
ambas el chequeo antes de que cualquiera escribiera el suyo, lanzando dos
scanner.py concurrentes sobre la misma red. Fix: fcntl.flock (lock de kernel,
cruza procesos) alrededor de la sección crítica.

Este test no reproduce 2 procesos reales, pero prueba lo que sí podemos probar
en un solo proceso: con N llamadas concurrentes (hilos) y ningún scanner real
corriendo, como mucho una debe ganar el candado.
"""
import threading
from unittest.mock import patch

import pytest

from app.api import tracker_discovery as td


@pytest.fixture
def locks(tmp_path, monkeypatch):
    monkeypatch.setattr(td, "SCAN_LOCK_FILE", str(tmp_path / "scanner.pid"))
    monkeypatch.setattr(td, "SCAN_STATUS_FILE", str(tmp_path / "scanner_status.json"))
    monkeypatch.setattr(td, "_SCAN_ACQUIRE_LOCKFILE", str(tmp_path / "acquire.lock"))
    return td


def test_solo_un_hilo_gana_el_candado(locks):
    resultados = []
    barrera = threading.Barrier(20)

    def intento():
        barrera.wait()
        with patch.object(locks, "_find_scanner_pid", return_value=None):
            resultados.append(locks._acquire_scan_lock("quick"))

    hilos = [threading.Thread(target=intento) for _ in range(20)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(timeout=5)

    assert len(resultados) == 20
    assert resultados.count(True) == 1
