"""Static configuration from config.toml (things that must be known before the DB is open).

Everything else (paths, API keys, intervals, ...) lives in the settings table and is editable in the web UI.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


@dataclass
class Config:
    host: str = "0.0.0.0"
    port: int = 8765
    data_dir: Path = BASE_DIR / "data"
    log_level: str = "INFO"
    # Home network: may connect without a password (unless one is set). Empty list = everyone counts as home network.
    allowed_networks: list[str] = field(
        default_factory=lambda: ["127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12",
                                 "192.168.0.0/16", "fc00::/7", "fe80::/10"]
    )
    # Devices in the own tailnet count as home network.
    allow_tailscale: bool = True
    # Clients from elsewhere may connect too, but only once a password is set. False = home network only.
    remote_access: bool = True
    # Reverse proxies whose X-Forwarded-For/-Proto headers are believed.
    trusted_proxies: list[str] = field(default_factory=lambda: ["127.0.0.0/8", "::1/128"])

    @property
    def db_path(self) -> Path:
        return self.data_dir / "mediathek.db"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"


def load_config() -> Config:
    path = Path(os.environ.get("MEDIATHEK_CONFIG", BASE_DIR / "config.toml"))
    cfg = Config()
    if path.exists():
        with open(path, "rb") as f:
            raw = tomllib.load(f)
        server = raw.get("server", {})
        cfg.host = server.get("host", cfg.host)
        cfg.port = int(server.get("port", cfg.port))
        cfg.allowed_networks = server.get("allowed_networks", cfg.allowed_networks)
        cfg.allow_tailscale = bool(server.get("allow_tailscale", cfg.allow_tailscale))
        cfg.remote_access = bool(server.get("remote_access", cfg.remote_access))
        cfg.trusted_proxies = server.get("trusted_proxies", cfg.trusted_proxies)
        app = raw.get("app", {})
        if "data_dir" in app:
            d = Path(app["data_dir"])
            cfg.data_dir = d if d.is_absolute() else (BASE_DIR / d)
        cfg.log_level = app.get("log_level", cfg.log_level).upper()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    return cfg


config = load_config()
