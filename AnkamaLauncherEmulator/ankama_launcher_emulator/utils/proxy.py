from urllib.parse import quote, urlparse

from ankama_launcher_emulator.interfaces.schedule_profile import (
    ProxyConfig,
)


def _build_proxy_url(proxy: ProxyConfig, scheme: str, port: int) -> str:
    username = quote(proxy.username, safe="")
    password = quote(proxy.password, safe="")
    return f"{scheme}://{username}:{password}@{proxy.host}:{port}"


def build_http_proxy_url(proxy: ProxyConfig) -> str:
    return _build_proxy_url(proxy, "http", proxy.http_port)


def build_socks_proxy_url(proxy: ProxyConfig) -> str:
    return _build_proxy_url(proxy, "socks5", proxy.socks_port)


def get_info_by_proxy_url(proxy_url: str):
    parsed = urlparse(proxy_url)
    if parsed.scheme != "socks5":
        raise ValueError("Invalid proxy url")
    return parsed
