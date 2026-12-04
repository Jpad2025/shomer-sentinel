"""Casador — bloqueo firewall, lista blocked_ips, circuit breaker."""
import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional

_log = logging.getLogger("shomer.casador")

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.api.auth_api import get_current_user, verify_token

_security_optional = HTTPBearer(auto_error=False)

from app.api.casador_support import (
    _cb_record_success,
    _get_config,
    _get_redis,
    _is_blocked,
    _is_external_ip,
    _mikrotik_block,
    _mikrotik_sync_block,
    _mikrotik_unblock,
    _routeros_block,
    _routeros_ensure_drop_rule,
    _routeros_sync_block,
    _routeros_unblock,
    _routeros_verify_setup,
    _require_hunter,
    _CB_FAIL_KEY,
    _CB_STATUS_KEY,
    _CB_THRESHOLD,
)
from app.api.casador_support_hunter_recurrence import (
    hunter_high_recurrence_warn_telegram,
    hunter_recurrence_bump,
)
from app.backend.db import get_connection

router = APIRouter()


_FW_TYPES_SOPORTADOS = ("openwrt", "routeros")


def _fw_type() -> str:
    """Lee hunter.firewall_type desde system_state, SIN normalizar valores
    desconocidos a "openwrt" -- un typo o un vendor no contemplado (ej.
    "fortinet", "pfsense") debe fallar explícito, no ejecutar comandos
    iptables a ciegas contra un equipo que puede ser de otra marca.
    (1 dic 2026, auditoría de código, hallazgo crítico Hunter #2.)"""
    return (_get_config("hunter.firewall_type", "openwrt") or "openwrt").strip().lower()


def _fw_type_error(fw_type: str) -> str:
    return (
        f"Tipo de firewall no soportado: {fw_type!r} "
        f"(hunter.firewall_type debe ser {_FW_TYPES_SOPORTADOS})"
    )


async def _fw_block(ip: str) -> tuple[bool, str]:
    t = _fw_type()
    if t not in _FW_TYPES_SOPORTADOS:
        return False, _fw_type_error(t)
    return await (_routeros_block(ip) if t == "routeros" else _mikrotik_block(ip))


async def _fw_unblock(ip: str) -> tuple[bool, str]:
    t = _fw_type()
    if t not in _FW_TYPES_SOPORTADOS:
        return False, _fw_type_error(t)
    return await (_routeros_unblock(ip) if t == "routeros" else _mikrotik_unblock(ip))


async def _fw_sync_block(ip: str) -> tuple[bool, str]:
    t = _fw_type()
    if t not in _FW_TYPES_SOPORTADOS:
        return False, _fw_type_error(t)
    return await (_routeros_sync_block(ip) if t == "routeros" else _mikrotik_sync_block(ip))


def _to_int(v: Any, default: int) -> int:
    try:
        return int(v)
    except Exception:
        return default


def _auto_block_policy() -> Dict[str, Any]:
    """
    Política de autobloqueo configurable desde system_state.
    Defaults prudentes para producción:
    - enabled: true
    - min_severity: 2 (critical/high)
    - only_external: true
    - exceptions: [] (IPs o subredes en CIDR)
    """
    return {
        "enabled": bool(_get_config("hunter.auto_block_enabled", False)),
        "min_severity": _to_int(_get_config("hunter.auto_block_min_severity", 2), 2),
        "only_external": bool(_get_config("hunter.auto_block_only_external", True)),
        "exceptions": _get_config("hunter.auto_block_exceptions", []) or [],
        # ALTA: N eventos en ventana (Suricata → panel); 1 = sin requisito extra. CRITICAL (1) no usa esto.
        "high_recurrence_min": _to_int(_get_config("hunter.high_recurrence_min", 3), 3),
        "high_recurrence_window_sec": _to_int(
            _get_config("hunter.high_recurrence_window_sec", 600), 600
        ),
        "high_recurrence_warn_at": _to_int(
            _get_config("hunter.high_recurrence_warn_at", 2), 2
        ),
    }


# Clases de regla que NUNCA deben autobloquear, venga la severidad que venga.
# No describen un ataque: son tráfico informativo o anomalías de protocolo que
# cualquier red real produce sola. Bloquearlas cortó internet legítimo del hotel
# (Google por "STREAM ESTABLISHED SYNACK resend", Canonical por "HTTP unable to
# match response", y varias IPs por STUN, que es cómo funciona toda videollamada).
# El umbral de severidad por sí solo no alcanza: la misma firma puede llegar
# etiquetada con otra severidad según la fuente (Suricata directo vs Wazuh), así
# que el filtro va por lo que la regla DICE, no por el número que la acompaña.
NUNCA_AUTOBLOQUEAR = (
    "ET INFO",                  # informativas por definición
    "ET POLICY",                # uso aceptable, no amenaza
    "SURICATA STREAM",          # anomalías de reensamblado TCP
    "SURICATA HTTP",            # respuestas que el motor no logró parear
    "SURICATA TCP",             # opciones TCP raras, no ataque
    "SURICATA IPV4",
    "SURICATA UDP",
    "SURICATA IKEV2",           # parámetros débiles: hallazgo, no intrusión
    "SURICATA TLS",
    "STREAM ESTABLISHED",
)


# Infraestructura de la que depende que el sitio "tenga internet". Nunca se
# autobloquea, ni con severidad 1: si un día una regla marca al DNS de Google
# como amenaza, el error es de la regla, no del DNS. Es el cinturón de
# seguridad que faltaba el 8 sep 2026, cuando Hunter bloqueó 8.8.8.8 y 8.8.4.4
# y dejó al hotel sin resolución DNS -- lo que se vivió como "no hay internet".
# El bloqueo MANUAL sigue permitido: esto solo frena la decisión automática.
INFRA_CRITICA_IPS = frozenset({
    "8.8.8.8", "8.8.4.4",              # Google DNS
    "1.1.1.1", "1.0.0.1",              # Cloudflare DNS
    "208.67.222.222", "208.67.220.220",  # OpenDNS
    "9.9.9.9", "149.112.112.112",      # Quad9
    "208.67.222.220",
})
# Rangos de servicios de los que depende la operación diaria (CDN, nube,
# actualizaciones). Se comparan como prefijo de texto sobre la IP.
INFRA_CRITICA_REDES = (
    "142.250.", "142.251.", "172.217.", "216.58.", "216.239.",  # Google
    "13.107.", "20.190.", "204.79.197.",                        # Microsoft
    "17.253.", "17.248.",                                       # Apple
    "185.125.190.", "91.189.",                                  # Canonical/Ubuntu
    "23.2.", "23.218.", "2.21.", "23.32.", "23.36.",            # Akamai
    "151.101.",                                                 # Fastly
    "104.16.", "104.17.", "104.18.",                            # Cloudflare CDN
)


def _es_infra_critica(ip: str) -> str:
    """Devuelve el nombre del servicio si la IP es infraestructura crítica."""
    ip = (ip or "").strip()
    if not ip:
        return ""
    if ip in INFRA_CRITICA_IPS:
        return "DNS público"
    for pref in INFRA_CRITICA_REDES:
        if ip.startswith(pref):
            return "servicio esencial (CDN/nube/actualizaciones)"
    return ""


def _firma_es_ruido(alert_signature: Any) -> str:
    """Devuelve la clase de ruido si la firma no justifica un bloqueo, o ''."""
    firma = str(alert_signature or "").strip().upper()
    if not firma:
        return ""
    for marca in NUNCA_AUTOBLOQUEAR:
        if firma.startswith(marca) or marca in firma:
            return marca
    return ""


def _ip_in_exceptions(ip: str, exceptions: Any) -> bool:
    import ipaddress

    if not isinstance(exceptions, list):
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except Exception:
        return False
    for item in exceptions:
        raw = str(item or "").strip()
        if not raw:
            continue
        try:
            if "/" in raw:
                if addr in ipaddress.ip_network(raw, strict=False):
                    return True
            elif raw == ip:
                return True
        except Exception:
            continue
    return False


def _wazuh_integration_key_configured() -> bool:
    if (os.environ.get("SHOMER_WAZUH_INTEGRATION_KEY") or "").strip():
        return True
    v = _get_config("hunter.integration_key", "")
    return bool((str(v) if v is not None else "").strip())


def _wazuh_integration_key_match(provided: Optional[str]) -> bool:
    p = (provided or "").strip()
    if not p:
        return False
    env_k = (os.environ.get("SHOMER_WAZUH_INTEGRATION_KEY") or "").strip()
    if env_k and p == env_k:
        return True
    cfg = (str(_get_config("hunter.integration_key", "") or "")).strip()
    if cfg and p == cfg:
        return True
    return False


async def execute_hunter_block(
    ip: str,
    *,
    blocked_by: str = "manual",
    alert_sid=None,
    alert_signature: str = "",
    severity=3,
    integration_key: Optional[str] = None,
    alert_timestamp: str = "",
) -> Dict[str, Any]:
    """Bloqueo central — panel, Wazuh, poller servidor y bot.

    `alert_timestamp` (7 sep 2026, re-auditoría Hunter): el panel (navegador)
    y el poller automático del servidor procesan el mismo eve.json cada uno
    por su cuenta, con su propio dedup en memoria -- pero son dos procesos
    distintos, así que cada uno cree ser "la primera vez que ve" la MISMA
    alerta real, y ambos llaman a esta función para severidad ALTA,
    inflando el contador de recurrencia al doble. El dedup por sesión del
    navegador (ver hunter.html) no alcanza a cubrir esto porque el poller
    corre en un proceso aparte. Con el timestamp propio de la alerta (el
    mismo campo que ya usa el poller para SU dedup interno, _alert_key),
    un SET NX de Redis de corta duración asegura que solo el primer
    llamador (panel o poller, el que llegue primero) cuenta el evento.
    """
    # 7 sep 2026 (auditoría Hunter): antes solo la ruta HTTP manual validaba
    # el formato de la IP con ipaddress.ip_address() -- esta función central
    # (compartida con el poller automático, que toma src_ip directo de
    # eve.json sin validar) no lo hacía. Esa IP termina en un comando de
    # shell remoto por SSH (iptables/RouterOS) -- sin este chequeo, un
    # src_ip malformado en el log de Suricata sería ejecución de comandos
    # en el firewall real. Defensa en profundidad, no una explotación
    # confirmada (Suricata no emite esto hoy), pero es la única barrera.
    try:
        import ipaddress as _ipaddress
        parsed_ip = _ipaddress.ip_address(ip)
    except ValueError:
        return {
            "success": False,
            "detail": f"Formato de IP inválido: {ip!r}",
            "_http_status": 400,
        }
    # 2 dic 2026 (auditoría de código): ip_address() acepta IPv6 válidas,
    # pero ningún backend de firewall las soporta (_mikrotik_* usa iptables
    # IPv4; _routeros_* opera sobre /ip firewall address-list, IPv4). Sin
    # este chequeo, una alerta con src_ip IPv6 fallaba el comando remoto
    # sin mensaje claro y contaba como fallo de circuit breaker en vez de
    # avisar explícito que IPv6 no está soportado.
    if parsed_ip.version == 6:
        return {
            "success": False,
            "detail": "IPv6 no soportado por el firewall configurado (solo IPv4)",
            "_http_status": 400,
        }

    blocked_by = (blocked_by or "manual").strip().lower()
    if blocked_by not in ("manual", "auto", "wazuh"):
        blocked_by = "manual"

    # Cadena Wazuh → Shomer: filtrado/escalado en Wazuh; aquí solo confianza + excepciones globales.
    if blocked_by == "wazuh":
        if not _wazuh_integration_key_configured():
            return {
                "success": False,
                "detail": "Integración Wazuh: configure SHOMER_WAZUH_INTEGRATION_KEY o hunter.integration_key en Shomer",
                "_http_status": 503,
            }
        if not _wazuh_integration_key_match(integration_key):
            return {
                "success": False,
                "detail": "X-Shomer-Integration-Key inválida o ausente",
                "_http_status": 401,
            }
        policy = _auto_block_policy()
        if _ip_in_exceptions(ip, policy["exceptions"]):
            return {
                "success": False,
                "skipped": True,
                "detail": "IP en lista de excepciones (hunter.auto_block_exceptions)",
            }
        # "Solo externas" también aplica a la cadena Wazuh (antes SOLO lo aplicaba el
        # camino 'auto'). Los equipos internos del sitio (LAN del cliente en hunter.subnets)
        # NO se autobloquean aunque una regla POLICY de Suricata/Wazuh dispare sobre ellos
        # (p. ej. "ET POLICY ... pin= in cleartext"): evita cortar equipos del hotel por
        # falsos positivos. El bloqueo manual desde el panel sigue disponible si es intencional.
        if policy["only_external"] and not _is_external_ip(ip):
            return {
                "success": False,
                "skipped": True,
                "detail": "IP interna del sitio; Hunter solo autobloquea externas (política only_external). Use bloqueo manual si es intencional.",
            }
        # 1 dic 2026 (auditoría de código): el camino Wazuh nunca aplicaba
        # estas dos protecciones -- las mismas que se crearon justo después
        # del incidente del 8 sep 2026 (Hunter bloqueó 8.8.8.8/8.8.4.4 y el
        # hotel se quedó sin DNS). Solo el camino "auto" las tenía. Sin esto,
        # conectar Wazuh en un sitio nuevo puede repetir el mismo apagón.
        critica = _es_infra_critica(ip)
        if critica:
            return {
                "success": False,
                "skipped": True,
                "detail": (
                    f"IP de infraestructura crítica ({critica}): nunca se autobloquea. "
                    "Cortarla dejaría al sitio sin servicio. Use bloqueo manual si "
                    "realmente lo requiere."
                ),
            }
        ruido = _firma_es_ruido(alert_signature)
        if ruido:
            return {
                "success": False,
                "skipped": True,
                "detail": (
                    f"Regla informativa/de protocolo ({ruido}): no justifica bloquear. "
                    "Se registra el evento, no se corta el tráfico."
                ),
            }
        sev_i_wazuh = _to_int(severity, 3)
        if sev_i_wazuh > int(policy["min_severity"]):
            return {
                "success": False,
                "skipped": True,
                "detail": f"Severidad fuera de política (min <= {policy['min_severity']})",
            }

    # Defensa en backend: el autobloqueo NO depende solo del frontend.
    if blocked_by == "auto":
        # 7 sep 2026 (auditoría Hunter): antes el contador de recurrencia
        # (más abajo) se incrementaba ANTES de este chequeo -- una IP ya
        # bloqueada que sigue generando alertas (tráfico que llega y se
        # dropea, pero que Suricata ya registró) seguía inflando el
        # contador de recurrencia sin ningún efecto real, solo ruido en
        # las estadísticas.
        if _is_blocked(ip):
            return {"success": False, "skipped": True, "detail": "Ya bloqueada", "already_blocked": True}
        policy = _auto_block_policy()
        if not policy["enabled"]:
            return {
                "success": False,
                "skipped": True,
                "detail": "Autobloqueo deshabilitado por política",
            }
        critica = _es_infra_critica(ip)
        if critica:
            return {
                "success": False,
                "skipped": True,
                "detail": (
                    f"IP de infraestructura crítica ({critica}): nunca se autobloquea. "
                    "Cortarla dejaría al sitio sin servicio. Use bloqueo manual si "
                    "realmente lo requiere."
                ),
            }
        ruido = _firma_es_ruido(alert_signature)
        if ruido:
            return {
                "success": False,
                "skipped": True,
                "detail": (
                    f"Regla informativa/de protocolo ({ruido}): no justifica bloquear. "
                    "Se registra el evento, no se corta el tráfico."
                ),
            }
        sev_i = _to_int(severity, 3)
        if sev_i > int(policy["min_severity"]):
            return {
                "success": False,
                "skipped": True,
                "detail": f"Severidad fuera de política (min <= {policy['min_severity']})",
            }
        # Solo externas, excepto crítico (1): en interna solo autobloquea CRITICAL.
        if policy["only_external"] and not _is_external_ip(ip) and sev_i != 1:
            return {
                "success": False,
                "skipped": True,
                "detail": "IP interna; autobloqueo automático no aplica a esta severidad (use manual o ajuste política)",
            }
        if _ip_in_exceptions(ip, policy["exceptions"]):
            return {
                "success": False,
                "skipped": True,
                "detail": "IP en lista de excepciones de autobloqueo",
            }
        # ALTA (2): requiere N eventos en ventana (recurrencia = ataque sostenido). CRITICAL/otras: sin esto.
        hmin = max(1, int(policy.get("high_recurrence_min") or 1))
        wsec = max(30, int(policy.get("high_recurrence_window_sec") or 600))
        warn_at = int(policy.get("high_recurrence_warn_at") or 0)
        if sev_i == 2 and hmin > 1:
            if alert_timestamp:
                try:
                    r_dedup = _get_redis()
                    dedup_key = f"hunter:evtdedup:{ip}:{alert_sid}:{alert_timestamp}"
                    if r_dedup and not r_dedup.set(dedup_key, "1", nx=True, ex=120):
                        return {
                            "success": False,
                            "skipped": True,
                            "detail": "Alerta ya procesada por otro origen (panel/poller) — recurrencia no duplicada",
                        }
                except Exception:
                    pass  # si Redis falla acá, seguir sin dedup -- no bloquear el autobloqueo real
            cnt = hunter_recurrence_bump(
                ip, alert_sid, str(alert_signature or ""), wsec
            )
            if cnt is None:
                return {
                    "success": False,
                    "skipped": True,
                    "detail": "Redis requerido para contar recurrencia de alertas ALTA (autobloqueo)",
                }
            if warn_at > 0:
                hunter_high_recurrence_warn_telegram(
                    ip, alert_sid, str(alert_signature or ""),
                    cnt, warn_at, wsec,
                )
            if cnt < hmin:
                return {
                    "success": False,
                    "skipped": True,
                    "detail": f"ALTA: recurrencia {cnt}/{hmin} en {wsec}s (misma IP/regla) — requisito de política",
                }

    if _is_blocked(ip):
        if blocked_by == "wazuh":
            _log.warning(
                "Bloqueo Wazuh: %s ya estaba en lista — no se envía Telegram (evento atendido, sin re-notificar)",
                ip,
            )
        return {"success": True, "message": f"{ip} ya estaba bloqueada", "already_blocked": True}

    ok, msg = await _fw_block(ip)
    if not ok:
        firewall_not_configured = "no configurada" in msg or "no configurado" in msg
        if not firewall_not_configured:
            _log.error(
                "Firewall block FAILED para %s — BD no actualizada, IP NO bloqueada en firewall. Causa: %s",
                ip, msg,
            )
            return {
                "success": False,
                "firewall_ok": False,
                "ip": ip,
                "message": msg,
                "detail": "Bloqueo en firewall falló — IP no registrada en BD",
            }
        # Firewall no configurado: modo solo-BD (monitoreo sin firewall)
        _log.warning("Firewall no configurado — %s solo se registrará en BD sin bloqueo real en red", ip)

    def _write_block_row():
        with get_connection(timeout=10) as conn:
            # 7 sep 2026 (auditoría Hunter): archivar la fila cerrada
            # existente ANTES de que INSERT OR REPLACE la borre -- ip es
            # UNIQUE en blocked_ips, así que re-bloquear un reincidente
            # destruía su historial de bloqueos/desbloqueos anteriores.
            conn.execute(
                """
                INSERT INTO blocked_ips_history
                    (ip, blocked_at, blocked_by, alert_sid, alert_signature, severity, unblocked_at, firewall_blocked)
                SELECT ip, blocked_at, blocked_by, alert_sid, alert_signature, severity, unblocked_at, firewall_blocked
                FROM blocked_ips WHERE ip = ? AND unblocked_at IS NOT NULL
                """,
                (ip,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO blocked_ips (ip, blocked_at, blocked_by, alert_sid, alert_signature, severity, firewall_blocked) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    ip,
                    datetime.now(timezone.utc).isoformat(),
                    blocked_by,
                    alert_sid,
                    alert_signature,
                    severity,
                    1 if ok else 0,
                ),
            )
            conn.commit()

    try:
        # to_thread: esta escritura competía por el lock de SQLite directo en el hilo
        # único de Guardian -- durante una ráfaga real de alertas Suricata (el momento
        # donde más importa que el panel siga respondiendo) cada autobloqueo podía
        # esperar hasta 10s bloqueando todo el servidor, no solo este endpoint.
        await asyncio.to_thread(_write_block_row)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    telegram_sent: Optional[bool] = None
    if blocked_by in ("auto", "wazuh"):
        try:
            from app.scripts.alerts import send_telegram_alert
            from app.api.hunter_signature_labels import format_hunter_telegram_block

            telegram_sent = bool(
                send_telegram_alert(
                    format_hunter_telegram_block(
                        ip,
                        alert_signature,
                        severity=int(severity or 3),
                        firewall_ok=ok,
                        blocked_by=blocked_by,
                    )
                )
            )
            if not telegram_sent:
                _log.warning("Telegram: no se envió aviso de bloqueo (token/chat, filtro o API Telegram). blocked_by=%s", blocked_by)
        except Exception as ex:
            _log.warning("Telegram: excepción al enviar: %s", ex)
            telegram_sent = False

    try:
        from app.api.shomer_incidents import create_incident
        create_incident(ip, alert_signature or "", int(severity or 3), blocked_by, ok)
    except Exception as _ci_err:
        _log.warning("create_incident failed (ip=%s): %s", ip, _ci_err)

    out: Dict[str, Any] = {"success": True, "message": msg, "ip": ip, "firewall_ok": ok}
    if telegram_sent is not None:
        out["telegram_sent"] = telegram_sent
    return out


@router.post("/block")
async def block_ip(
    request: Request,
    body: Dict[str, Any] = Body(...),
    x_shomer_integration_key: Optional[str] = Header(default=None, alias="X-Shomer-Integration-Key"),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_security_optional),
):
    """
    Bloquea una IP en el firewall y la registra en BD.

    Auth HTTP:
    - `blocked_by=wazuh` → cabecera `X-Shomer-Integration-Key` (Wazuh en localhost).
    - `manual` / `auto` vía HTTP → sesión JWT (Bearer o cookie). El poller interno
      llama `execute_hunter_block` en proceso, no este endpoint.
    """
    _require_hunter()
    ip = (body.get("ip") or "").strip()
    if not ip:
        raise HTTPException(status_code=400, detail="IP requerida")
    try:
        import ipaddress as _ipa; _ipa.ip_address(ip)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Formato de IP inválido: {ip}")

    blocked_by = (body.get("blocked_by") or "manual").strip().lower()
    if blocked_by not in ("manual", "auto", "wazuh"):
        blocked_by = "manual"

    if blocked_by == "wazuh":
        # Confianza solo por integration key (validada en execute_hunter_block)
        pass
    else:
        token = (
            credentials.credentials
            if credentials and credentials.credentials
            else None
        ) or request.cookies.get("access_token")
        if not verify_token(token):
            raise HTTPException(
                status_code=401,
                detail="Token requerido para bloqueo manual/auto por API",
            )

    result = await execute_hunter_block(
        ip,
        blocked_by=blocked_by,
        alert_sid=body.get("alert_sid"),
        alert_signature=body.get("alert_signature", ""),
        severity=body.get("severity", 3),
        integration_key=x_shomer_integration_key,
        alert_timestamp=str(body.get("alert_timestamp") or ""),
    )
    status = result.pop("_http_status", None)
    if status:
        raise HTTPException(status_code=int(status), detail=result.get("detail") or "Error")
    return result


@router.post("/unblock")
async def unblock_ip(body: Dict[str, Any] = Body(...), user=Depends(get_current_user)):
    # 2 dic 2026 (auditoría de código): a diferencia de /block, esta ruta
    # no llamaba _require_hunter() -- con el módulo Hunter deshabilitado
    # para un sitio, igual se podía desbloquear una IP vía API.
    _require_hunter()
    ip = (body.get("ip") or "").strip()
    if not ip:
        raise HTTPException(status_code=400, detail="IP requerida")
    try:
        import ipaddress as _ipa; _ipa.ip_address(ip)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Formato de IP inválido: {ip}")

    ok, msg = await _fw_unblock(ip)

    # 7 sep 2026 (auditoría Hunter): antes esto marcaba unblocked_at aunque
    # el firewall hubiera rechazado el comando -- la IP quedaba bloqueada
    # de verdad en la red pero desaparecía de /remedies/blocked, así que
    # nadie podía volver a encontrarla para reintentar. Asimétrico con
    # block_ip(), que sí se niega a escribir la BD si el firewall falla.
    if not ok:
        raise HTTPException(
            status_code=502,
            detail=f"Firewall rechazó el desbloqueo — IP sigue bloqueada en la red: {msg}",
        )

    try:
        with get_connection(timeout=10) as conn:
            conn.execute(
                "UPDATE blocked_ips SET unblocked_at = ? WHERE ip = ? AND unblocked_at IS NULL",
                (datetime.now(timezone.utc).isoformat(), ip),
            )
            conn.commit()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    incidents_closed = 0
    try:
        from app.api.shomer_incidents import close_incidents_on_unblock

        raw_id = body.get("incident_id")
        incident_id = int(raw_id) if raw_id is not None and str(raw_id).strip() else None
        incidents_closed = close_incidents_on_unblock(
            ip,
            user.get("username", "?"),
            incident_id=incident_id,
            notes="Desbloqueo manual desde panel",
        )
    except Exception as _ci_err:
        _log.warning("close_incidents_on_unblock failed (ip=%s): %s", ip, _ci_err)

    out = {"success": True, "message": msg, "ip": ip, "firewall_ok": ok}
    if incidents_closed:
        out["incidents_closed"] = incidents_closed
        out["message"] = f"{msg} — {incidents_closed} incidente(s) cerrado(s)"
    return out


@router.get("/blocked")
async def list_blocked(user=Depends(get_current_user)):
    try:
        with get_connection(timeout=10) as conn:
            rows = conn.execute(
                "SELECT ip, blocked_at, blocked_by, alert_signature, severity, firewall_blocked FROM blocked_ips WHERE unblocked_at IS NULL ORDER BY blocked_at DESC"
            ).fetchall()
        from app.api.hunter_signature_labels import enrich_hunter_row

        return {"success": True, "blocked": [enrich_hunter_row(dict(r)) for r in rows]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/history")
async def list_history(limit: int = 200, user=Depends(get_current_user)):
    """Historial de IPs que ya fueron desbloqueadas (unblocked_at IS NOT NULL).

    7 sep 2026 (re-auditoría Hunter): `limit` sin validar -- SQLite
    interpreta LIMIT -1 como "sin límite", así que ?limit=-1 devolvía la
    tabla completa. Acotado a [1, 1000].

    7 sep 2026 (auditoría Hunter): UNION con blocked_ips_history -- si una IP
    se reincidió y se volvió a bloquear, su ciclo anterior quedó archivado
    ahí (ver _write_block_row) en vez de perderse.
    """
    limit = max(1, min(int(limit), 1000))
    try:
        with get_connection(timeout=10) as conn:
            rows = conn.execute(
                """
                SELECT ip, blocked_at, unblocked_at, blocked_by, alert_signature, severity, firewall_blocked
                FROM blocked_ips WHERE unblocked_at IS NOT NULL
                UNION ALL
                SELECT ip, blocked_at, unblocked_at, blocked_by, alert_signature, severity, firewall_blocked
                FROM blocked_ips_history
                ORDER BY unblocked_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        from app.api.hunter_signature_labels import enrich_hunter_row

        return {"success": True, "history": [enrich_hunter_row(dict(r)) for r in rows]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/signature/humanize")
async def humanize_signature(signature: str = "", user=Depends(get_current_user)):
    """Traduce firma Suricata a lenguaje claro (panel / integraciones)."""
    from app.api.hunter_signature_labels import humanize_hunter_signature

    return {"success": True, **humanize_hunter_signature(signature)}


@router.get("/history/csv")
async def export_history_csv(user=Depends(get_current_user)):
    """Descarga historial de bloqueos desbloqueados como CSV."""
    import csv
    import io
    from fastapi.responses import StreamingResponse

    try:
        with get_connection(timeout=10) as conn:
            rows = conn.execute(
                """
                SELECT ip, blocked_at, unblocked_at, blocked_by, alert_signature, severity, firewall_blocked
                FROM blocked_ips WHERE unblocked_at IS NOT NULL
                UNION ALL
                SELECT ip, blocked_at, unblocked_at, blocked_by, alert_signature, severity, firewall_blocked
                FROM blocked_ips_history
                ORDER BY unblocked_at DESC
                """
            ).fetchall()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ip", "bloqueada_en", "desbloqueada_en", "origen", "firma_alerta", "severidad", "bloqueado_en_firewall"])
    for r in rows:
        writer.writerow([
            r["ip"],
            r["blocked_at"],
            r["unblocked_at"],
            r["blocked_by"],
            r["alert_signature"] or "",
            r["severity"] or "",
            "si" if r["firewall_blocked"] else "no",
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=hunter_historial_bloqueos.csv"},
    )


@router.get("/is_blocked/{ip}")
async def check_blocked(ip: str, user=Depends(get_current_user)):
    from app.api.casador_support import _is_external_ip

    return {"success": True, "ip": ip, "blocked": _is_blocked(ip), "external": _is_external_ip(ip)}


@router.get("/firewall/status")
async def firewall_circuit_status(user=Depends(get_current_user)):
    r = _get_redis()
    fail_count = 0
    is_open = False
    if r:
        try:
            fail_count = int(r.get(_CB_FAIL_KEY) or 0)
            is_open = bool(r.get(_CB_STATUS_KEY))
        except Exception:
            pass
    return {
        "success": True,
        "circuit_open": is_open,
        "fail_count": fail_count,
        "threshold": _CB_THRESHOLD,
        "message": "Firewall unreachable — bloqueo automático desactivado"
        if is_open
        else "Firewall operativo",
    }


@router.post("/firewall/reset")
async def firewall_circuit_reset(user=Depends(get_current_user)):
    # 2 dic 2026 (auditoría de código): mismo caso que /unblock -- resetear
    # el circuit breaker es una acción real de Hunter, debe exigir el
    # módulo habilitado igual que /block.
    _require_hunter()
    _cb_record_success()
    return {"success": True, "message": "Circuit breaker reseteado — firewall habilitado"}


@router.get("/firewall/routeros/verify")
async def firewall_routeros_verify(user=Depends(get_current_user)):
    """Comprueba regla DROP y entradas en address-list (solo MikroTik RouterOS)."""
    _require_hunter()
    if _fw_type() != "routeros":
        raise HTTPException(
            status_code=400,
            detail="Verificación RouterOS solo aplica con hunter.firewall_type=routeros",
        )
    data = await _routeros_verify_setup()
    if not data.get("success"):
        raise HTTPException(status_code=502, detail=data.get("message", "Error al verificar"))
    return data


@router.post("/firewall/routeros/ensure-drop-rule")
async def firewall_routeros_ensure_drop(user=Depends(get_current_user)):
    """Crea la regla DROP en forward si falta (idempotente)."""
    _require_hunter()
    if _fw_type() != "routeros":
        raise HTTPException(
            status_code=400,
            detail="Solo aplica con hunter.firewall_type=routeros",
        )
    if not _get_config("hunter.routeros_auto_drop_enabled", False):
        raise HTTPException(
            status_code=403,
            detail="Aplicación automática desactivada en este sitio — crear la regla DROP manualmente en el MikroTik",
        )
    ok, msg = await _routeros_ensure_drop_rule()
    if not ok:
        raise HTTPException(status_code=502, detail=msg)
    verify = await _routeros_verify_setup()
    return {"success": True, "message": msg, "verify": verify}


@router.post("/firewall/sync")
async def firewall_sync(user=Depends(get_current_user)):
    """
    Re-aplica en el firewall todas las IPs activas en BD (unblocked_at IS NULL).
    Usa check-then-insert (iptables -C) para evitar duplicados.
    Útil tras reboot del router — las reglas iptables son volátiles.
    Actualiza firewall_blocked en BD según resultado de cada IP.
    """
    _require_hunter()
    try:
        with get_connection(timeout=10) as conn:
            rows = conn.execute(
                "SELECT ip FROM blocked_ips WHERE unblocked_at IS NULL ORDER BY blocked_at ASC"
            ).fetchall()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    if not rows:
        return {"success": True, "message": "No hay IPs activas en BD — nada que sincronizar", "synced": 0, "failed": 0, "total": 0}

    synced, failed, skipped = 0, 0, 0
    errors: list = []

    for row in rows:
        ip = row["ip"]
        ok, msg = await _fw_sync_block(ip)
        cb_abierto = (not ok) and ("circuito abierto" in msg.lower() or "unreachable" in msg.lower())
        if ok:
            synced += 1
        elif cb_abierto:
            skipped += 1
            errors.append({"ip": ip, "error": msg})
        else:
            failed += 1
            errors.append({"ip": ip, "error": msg})

        try:
            with get_connection(timeout=10) as conn:
                conn.execute(
                    "UPDATE blocked_ips SET firewall_blocked = ? WHERE ip = ? AND unblocked_at IS NULL",
                    (1 if ok else 0, ip),
                )
                conn.commit()
        except Exception as e:
            # 7 sep 2026 (auditoría Hunter): antes se tragaba en silencio --
            # el sync podía reportar éxito general mientras la bandera
            # firewall_blocked de esta IP puntual quedaba desactualizada,
            # sin ningún rastro de que la escritura a BD falló.
            _log.warning("firewall_sync: no se pudo actualizar firewall_blocked para %s: %s", ip, e)
            errors.append({"ip": ip, "error": f"Sync OK pero no se pudo guardar en BD: {e}"})

        if cb_abierto:
            # 3 dic 2026 (auditoría Hunter, pendiente cosmético): el break iba
            # ANTES del UPDATE -- la IP cuyo intento abrió el circuit breaker
            # nunca actualizaba su firewall_blocked, quedando con el valor
            # previo (típicamente 1) en el panel ("✔ red") aunque este intento
            # de sync falló. Ahora el UPDATE corre primero y el break después.
            break  # CB abierto — no seguir intentando el resto

    total = len(rows)
    cb_open = skipped > 0
    return {
        "success": not cb_open and failed == 0,
        "total": total,
        "synced": synced,
        "failed": failed,
        "skipped_cb_open": skipped,
        "circuit_open": cb_open,
        "errors": errors,
        "message": (
            f"Sync completo: {synced}/{total} IPs aplicadas al firewall"
            if not cb_open and failed == 0
            else f"Sync parcial: {synced} OK, {failed} fallos, {skipped} omitidas (circuit breaker)"
        ),
    }


@router.get("/stats")
async def hunter_stats(user=Depends(get_current_user)):
    """Contadores resumen para el panel: alertas hoy, bloqueadas activas, por origen."""
    from datetime import date

    today_str = date.today().isoformat()

    # Bloqueadas activas
    active_blocks = 0
    total_historico = 0
    by_origin: Dict[str, int] = {"manual": 0, "auto": 0, "wazuh": 0}
    try:
        with get_connection(timeout=10) as conn:
            rows = conn.execute(
                "SELECT blocked_by FROM blocked_ips WHERE unblocked_at IS NULL"
            ).fetchall()
            active_blocks = len(rows)
            for r in rows:
                k = (r["blocked_by"] or "manual").strip().lower()
                by_origin[k] = by_origin.get(k, 0) + 1
            # 16 sep 2026: "active_blocks" no responde "cuántos ataques ha
            # detenido Shomer" -- excluye todo lo que se bloqueó y después se
            # liberó solo (ej. reglas de ruido ya corregidas). El chat solo
            # tenía alerts_today (de hoy) y active_blocks (solo lo activo
            # ahora); ninguno es el total histórico real.
            total_historico = conn.execute(
                "SELECT COUNT(*) FROM blocked_ips"
            ).fetchone()[0]
    except Exception as e:
        # 7 sep 2026 (re-auditoría Hunter): un error real de BD acá quedaba
        # invisible -- el panel mostraba "0 bloqueos activos" (parece buena
        # noticia) en vez de reflejar que la consulta falló.
        _log.warning("hunter_stats: no se pudo leer blocked_ips: %s", e)

    # Alertas hoy desde EVE (archivo completo — sin tope 2000 del tail)
    alerts_today = 0
    try:
        from app.api.casador_support_suricata import _count_suricata_alerts_for_day

        alerts_today = _count_suricata_alerts_for_day(today_str)
    except Exception:
        pass

    # Alta recurrencia activa (claves hunter:rec:* en Redis)
    # 7 sep 2026 (auditoría Hunter): el patrón "*.*.*.*" intentaba matchear
    # la forma de una IPv4, pero el glob de Redis no entiende esa
    # estructura -- "*" también matchea ":", así que las claves de
    # anti-spam de aviso (hunter:rec:warn:<ip>:<sid>, escritas por
    # casador_support_hunter_recurrence.py) también entraban en el conteo,
    # duplicando el número de "IPs con alta recurrencia" en el panel.
    high_rec_ips = 0
    try:
        r = _get_redis()
        if r:
            keys = r.keys("hunter:rec:*")
            # 7 sep 2026, re-auditoría: el primer fix usaba str(k) sobre
            # bytes -- _get_redis() no usa decode_responses=True, así que
            # str(b'hunter:rec:warn:...') da literalmente "b'hunter:rec:
            # warn:...'", que nunca empieza con "hunter:rec:warn:" --
            # seguía contando doble. Probado en vivo contra el Redis real
            # (2 claves de prueba, una normal y una de warn): el bug daba
            # 2, esto da 1 (correcto).
            def _kstr(k):
                return k.decode("utf-8", "ignore") if isinstance(k, bytes) else str(k)
            high_rec_ips = sum(1 for k in (keys or []) if not _kstr(k).startswith("hunter:rec:warn:"))
    except Exception:
        pass

    return {
        "success": True,
        "alerts_today": alerts_today,
        "active_blocks": active_blocks,
        "total_blocks_historico": total_historico,
        "blocks_by_origin": by_origin,
        "high_recurrence_ips": high_rec_ips,
    }
