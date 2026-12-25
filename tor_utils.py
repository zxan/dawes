import socket

import requests


TOR_PORTS = (9050, 9150)  # the Tor service, then Tor Browser
DEFAULT_PROXY = f"socks5h://127.0.0.1:{TOR_PORTS[0]}"
TOR_CHECK_URL = "https://check.torproject.org/api/ip"


def proxies(proxy=DEFAULT_PROXY):
    return {"http": proxy, "https": proxy}


def _listening_port():
    for port in TOR_PORTS:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return port
        except OSError:
            continue
    return None


def tor_listening():
    """Cheap local check that Tor is up. It does not prove Tor is routing."""
    return _listening_port() is not None


def local_proxy():
    """Proxy URL of the running Tor service, or else of an open Tor Browser."""
    return f"socks5h://127.0.0.1:{_listening_port() or TOR_PORTS[0]}"


def check_tor(proxy=DEFAULT_PROXY, timeout=20):
    """Return (healthy, message) after verifying traffic exits through Tor."""
    try:
        response = requests.get(
            TOR_CHECK_URL,
            proxies=proxies(proxy),
            timeout=timeout,
            headers={"User-Agent": "OnionChurnTracker/1.0"},
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("IsTor") is True:
            return True, f"Tor ready (exit IP {payload.get('IP', 'unknown')})"
        return False, "Tor check responded, but IsTor was not true"
    except (requests.RequestException, ValueError) as exc:
        return False, f"Tor health check failed: {exc}"
