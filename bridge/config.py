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
    fax_sip_user: str = ""
    fax_sip_password: str = field(default="", repr=False)
    fax_sip_port: int = 5064
    fax_channel_id: str = ""
    fax_id: str = ""
    fax_t38: bool = True
    fax_modem: str = "dmodemd"
    history_file: str = ""
    history_size: int = 200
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
        history_size = _int("HISTORY_SIZE", 200)
        if history_size < 0:
            raise ConfigError("HISTORY_SIZE must not be negative")
        channel = _req("FLUXER_CHANNEL_ID")
        fax_user, fax_id = _opt("FAX_SIP_USER"), _opt("FAX_ID")
        if ":" in fax_user:
            raise ConfigError("FAX_SIP_USER must not contain a colon")
        if not re.fullmatch(r'[ !#-~]{0,20}', fax_id):
            raise ConfigError("FAX_ID must be at most 20 plain characters, such as +46101234567")
        fax_t38 = _opt("FAX_T38", "yes").lower()
        if fax_t38 not in ("yes", "no"):
            raise ConfigError("FAX_T38 must be yes or no")
        return cls(
            fluxer_url=url,
            gateway_url=gateway,
            bot_token=_req("FLUXER_BOT_TOKEN"),
            guild_id=_req("FLUXER_GUILD_ID"),
            channel_id=channel,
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
            fax_sip_user=fax_user,
            fax_sip_password=_req("FAX_SIP_PASSWORD") if fax_user else "",
            fax_sip_port=_int("FAX_SIP_PORT", 5064),
            fax_channel_id=_opt("FAX_CHANNEL_ID", channel),
            fax_id=fax_id,
            fax_t38=fax_t38 == "yes",
            fax_modem=_opt("FAX_MODEM", "dmodemd"),
            history_file=_opt("HISTORY_FILE"),
            history_size=history_size,
            log_level=_opt("LOG_LEVEL", "INFO").upper(),
            sip_log_level=_int("SIP_LOG_LEVEL", 1),
        )
