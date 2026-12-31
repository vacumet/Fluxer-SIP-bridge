# SPDX-License-Identifier: GPL-2.0-or-later
"""Settings from environment variables."""
import os
import re
from dataclasses import dataclass, field


class ConfigError(Exception):
    pass


def _req(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is missing")
    return value


def _opt(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def _int(name: str, default: int) -> int:
    raw = _opt(name, str(default))
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, not {raw!r}") from None


def _list(name: str) -> list[str]:
    return [p.strip() for p in _opt(name).split(",") if p.strip()]


@dataclass
class Config:
    fluxer_url: str
    gateway_url: str
    bot_token: str = field(repr=False)
    guild_id: str
    channel_id: str
    sip_server: str
    sip_server_port: int
    sip_user: str
    sip_password: str = field(repr=False)
    sip_transport: str = "udp"
    sip_local_port: int = 5062
    sip_allowed_peers: list[str] = field(default_factory=list)
    rtp_port: int = 21000
    pin: str = field(default="", repr=False)
    allowed_callers: list[str] = field(default_factory=list)
    max_calls: int = 10
    leave_delay: int = 3
    api_url: str = ""
    command_prefix: str = "!"
    dial_roles: list[str] = field(default_factory=list)
    dial_timeout: int = 60
    log_level: str = "INFO"
    sip_log_level: int = 1

    @classmethod
    def from_env(cls) -> "Config":
        transport = _opt("SIP_TRANSPORT", "udp").lower()
        if transport not in ("udp", "tcp", "tls"):
            raise ConfigError("SIP_TRANSPORT must be udp, tcp or tls")
        url, gateway = _opt("FLUXER_URL").rstrip("/"), _opt("FLUXER_GATEWAY_URL")
        if not url and not gateway:
            raise ConfigError("FLUXER_URL is missing")
        pin = _opt("PIN")
        if pin and (not pin.isascii() or not pin.isdigit() or len(pin) < 4):
            raise ConfigError("PIN must be at least four digits")
        max_calls = _int("MAX_CALLS", 10)
        if not 1 <= max_calls <= 30:
            raise ConfigError("MAX_CALLS must be 1-30")
        prefix = _opt("COMMAND_PREFIX", "!")
        if re.search(r"\s", prefix):
            raise ConfigError("COMMAND_PREFIX must not contain spaces")
        return cls(
            fluxer_url=url,
            gateway_url=gateway,
            bot_token=_req("FLUXER_BOT_TOKEN"),
            guild_id=_req("FLUXER_GUILD_ID"),
            channel_id=_req("FLUXER_CHANNEL_ID"),
            sip_server=_req("SIP_SERVER"),
            sip_server_port=_int("SIP_SERVER_PORT", 5061 if transport == "tls" else 5060),
            sip_user=_req("SIP_USER"),
            sip_password=_req("SIP_PASSWORD"),
            sip_transport=transport,
            sip_local_port=_int("SIP_LOCAL_PORT", 5062),
            sip_allowed_peers=_list("SIP_ALLOWED_PEERS"),
            rtp_port=_int("RTP_PORT", 21000),
            pin=pin,
            allowed_callers=_list("ALLOWED_CALLERS"),
            max_calls=max_calls,
            leave_delay=_int("LEAVE_DELAY", 3),
            api_url=_opt("FLUXER_API_URL").rstrip("/"),
            command_prefix=prefix,
            dial_roles=_list("DIAL_ROLES"),
            dial_timeout=_int("DIAL_TIMEOUT", 60),
            log_level=_opt("LOG_LEVEL", "INFO").upper(),
            sip_log_level=_int("SIP_LOG_LEVEL", 1),
        )
