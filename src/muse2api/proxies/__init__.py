"""Per-account outbound proxies: HTTP, SOCKS5 and WireGuard (through ``wireproxy``)."""

from .pool import MAX_ACCOUNTS_PER_PROXY, ProxyEntry, ProxyError, ProxyPool

__all__ = ["MAX_ACCOUNTS_PER_PROXY", "ProxyEntry", "ProxyError", "ProxyPool"]
