"""Protección de la cuenta de servicio del agente (SHOMER_SERVICE_USERNAME).

4 dic 2026: el agente Telegram usaba literalmente el usuario "admin" -- cualquier
admin que le cambiara la contraseña (sin saber que el agente la usa) rompía la
conexión del bot sin aviso (incidente real, 21 nov 2026). Ahora el agente usa una
cuenta de servicio separada ("shomer_agent" por defecto), y el panel bloquea
cambiarle la contraseña o eliminarla -- sin tocar al usuario "admin" humano, que
ahora puede cambiar su propia contraseña libremente.
"""
import importlib

import pytest
from fastapi import HTTPException


@pytest.fixture()
def anyio_backend():
    return "asyncio"


@pytest.fixture
def auth(tmp_path, monkeypatch):
    from app.backend import db as db_module
    from app.api import auth_api as auth_mod

    db_path = str(tmp_path / "network_monitor_test.db")
    monkeypatch.setattr(db_module, "DB_PATH", db_path)
    monkeypatch.setenv("SHOMER_SERVICE_USERNAME", "shomer_agent")
    importlib.reload(auth_mod)

    auth_mod._ensure_users_table()
    conn = auth_mod._get_conn()
    conn.execute(
        "INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
        ("admin", auth_mod._hash_password("x"), "admin"),
    )
    conn.execute(
        "INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
        ("shomer_agent", auth_mod._hash_password("y"), "admin"),
    )
    conn.commit()
    conn.close()
    return auth_mod


def _user_id(auth_mod, username: str) -> int:
    conn = auth_mod._get_conn()
    row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    conn.close()
    return row["id"]


@pytest.mark.anyio
async def test_no_se_puede_cambiar_password_de_la_cuenta_de_servicio(auth):
    uid = _user_id(auth, "shomer_agent")
    current = {"username": "admin", "role": "admin"}
    with pytest.raises(HTTPException) as exc:
        await auth.change_user_password(uid, auth.ChangePasswordRequest(password="nuevacontra123"), current)
    assert exc.value.status_code == 403
    assert "cuenta de servicio" in exc.value.detail


@pytest.mark.anyio
async def test_no_se_puede_eliminar_la_cuenta_de_servicio(auth):
    uid = _user_id(auth, "shomer_agent")
    current = {"username": "admin", "role": "admin"}
    with pytest.raises(HTTPException) as exc:
        await auth.delete_user(uid, current)
    assert exc.value.status_code == 403
    assert "cuenta de servicio" in exc.value.detail


@pytest.mark.anyio
async def test_admin_humano_si_puede_cambiar_su_propia_password(auth):
    uid = _user_id(auth, "admin")
    current = {"username": "admin", "role": "admin"}
    result = await auth.change_user_password(uid, auth.ChangePasswordRequest(password="otracontra123"), current)
    assert result["success"] is True
