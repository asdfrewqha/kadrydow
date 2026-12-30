"""External IP / VPN activity check using the OS default network stack (trust_env=True)."""
from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path
from typing import Optional

import httpx

from app.config import is_windows
from app.models import AppSettings, NetworkStatus

TUNNEL_PATTERNS = re.compile(
    r"\b(tun\d*|utun\d*|wg\d*|wireguard|tap\d*|ppp\d*|nordlynx|proton|mullvad|tailscale|warp|openvpn|wintun)\b",
    re.IGNORECASE,
)


def detect_tunnel_interfaces() -> list[str]:
    """Best-effort detection of active VPN/tunnel network interfaces across OSes."""
    found: set[str] = set()
    try:
        if is_windows():
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Get-NetAdapter | Where-Object {$_.Status -eq 'Up'} | Select-Object -ExpandProperty Name"],
                capture_output=True,
                text=True,
                timeout=4,
            )
            for line in proc.stdout.splitlines():
                name = line.strip()
                if name and TUNNEL_PATTERNS.search(name):
                    found.add(name)
        else:
            sys_net = Path("/sys/class/net")
            if sys_net.is_dir():
                for item in sys_net.iterdir():
                    name = item.name.strip()
                    if not name or not TUNNEL_PATTERNS.search(name):
                        continue
                    try:
                        oper = (item / "operstate").read_text(encoding="utf-8", errors="ignore").strip().lower()
                        if oper in ("up", "unknown"):
                            found.add(name)
                    except OSError:
                        found.add(name)
            else:
                proc = subprocess.run(
                    ["ifconfig"],
                    capture_output=True,
                    text=True,
                    timeout=4,
                )
                for line in proc.stdout.splitlines():
                    if not line.startswith((" ", "\t")) and ":" in line:
                        iface = line.split(":", 1)[0].strip()
                        if TUNNEL_PATTERNS.search(iface):
                            found.add(iface)
    except Exception:
        pass
    return sorted(found)


async def fetch_external_ip_info() -> dict[str, str]:
    """Query public IP & country through the OS default routing/VPN stack."""
    endpoints = [
        ("ipwho", "https://ipwho.is/"),
        ("ipapi", "https://ipapi.co/json/"),
        ("ipify", "https://api.ipify.org?format=json"),
    ]
    async with httpx.AsyncClient(trust_env=True, timeout=6.0, follow_redirects=True) as client:
        for kind, url in endpoints:
            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                if kind == "ipwho" and data.get("success", True):
                    conn = data.get("connection") or {}
                    return {
                        "ip": str(data.get("ip") or ""),
                        "country": str(data.get("country") or ""),
                        "country_code": str(data.get("country_code") or "").upper(),
                        "isp": str(conn.get("isp") or conn.get("org") or ""),
                    }
                if kind == "ipapi":
                    return {
                        "ip": str(data.get("ip") or ""),
                        "country": str(data.get("country_name") or ""),
                        "country_code": str(data.get("country_code") or "").upper(),
                        "isp": str(data.get("org") or ""),
                    }
                if kind == "ipify":
                    return {"ip": str(data.get("ip") or ""), "country": "", "country_code": "", "isp": ""}
            except Exception:
                continue
    return {}


async def check_network_status(settings: Optional[AppSettings] = None) -> NetworkStatus:
    """Return live external IP, tunnel interfaces, and whether VPN guard passes."""
    cfg = settings or AppSettings()
    tunnels, info = await asyncio.gather(
        asyncio.to_thread(detect_tunnel_interfaces),
        fetch_external_ip_info(),
    )
    ip = info.get("ip", "")
    cc = info.get("country_code", "").upper()
    country = info.get("country", "")
    isp = info.get("isp", "")

    if not ip:
        return NetworkStatus(
            tunnel_interfaces=tunnels,
            vpn_likely_active=bool(tunnels),
            vpn_ok=not cfg.vpn_require_active,
            reason="Не удалось определить внешний IP" if cfg.vpn_require_active else "",
            error="Сервис определения IP временно недоступен",
        )

    home_ip = (cfg.vpn_home_ip or "").strip()
    blocked = {c.strip().upper() for c in cfg.vpn_blocked_countries if c.strip()}

    vpn_likely = bool(tunnels)
    if home_ip and ip != home_ip:
        vpn_likely = True

    vpn_ok = True
    reason = ""
    if cfg.vpn_require_active:
        if home_ip and ip == home_ip:
            vpn_ok = False
            reason = f"Внешний IP совпадает с домашним ({home_ip}) — VPN не активен"
        elif cc and cc in blocked:
            vpn_ok = False
            reason = f"Текущая страна ({cc}) в списке без VPN"
        elif not home_ip and not blocked and not tunnels:
            vpn_ok = False
            reason = "VPN-интерфейс не обнаружен (или задайте домашний IP для точной проверки)"

    return NetworkStatus(
        ip=ip,
        country=country,
        country_code=cc,
        isp=isp,
        tunnel_interfaces=tunnels,
        vpn_likely_active=vpn_likely,
        vpn_ok=vpn_ok,
        reason=reason,
    )
