"""LanBeam — token-protected LAN file sharing, standard library only."""

from .server import create_server, detect_lan_ip

__version__ = "0.1.0"
__all__ = ["create_server", "detect_lan_ip", "__version__"]
