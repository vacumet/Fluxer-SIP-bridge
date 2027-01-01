# SPDX-License-Identifier: GPL-2.0-or-later
import asyncio
import logging
import signal
import sys

from .app import Bridge
from .audio import Mixer, Uplink
from .calls import CallLog
from .chat import Chat
from .config import Config, ConfigError
from .fax import FaxService
from .gateway import FatalGatewayError, Gateway
from .room import LiveKitRoom
from .sip import SipClient
from .voice import VoiceSession

log = logging.getLogger("bridge")


async def run(cfg: Config, room_class: type = LiveKitRoom) -> None:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    mixer, uplink = Mixer(), Uplink(loop)
    gateway = Gateway(cfg.bot_token, instance_url=cfg.fluxer_url, gateway_url=cfg.gateway_url)
    sip = SipClient(cfg, mixer, uplink, loop)
    bridge: Bridge

    voice = VoiceSession(
        gateway, cfg.guild_id, cfg.channel_id,
        room_factory=lambda on_lost: room_class(mixer, uplink, on_lost),
        on_lost=lambda reason: bridge.voice_lost(reason),
    )
    chat = Chat(cfg.bot_token, cfg.channel_id, instance_url=cfg.fluxer_url, api_url=cfg.api_url)
    calls = CallLog(cfg.history_file, cfg.history_size)
    fax = FaxService(cfg, chat, calls) if cfg.fax_sip_user else None
    bridge = Bridge(cfg, sip, voice, chat, calls, fax)
    gateway.on_message = bridge.on_message

    gateway_task = asyncio.create_task(gateway.run())
    stop_task = asyncio.create_task(stop.wait())
    await sip.start()
    fax_task = asyncio.create_task(fax.run()) if fax else None
    try:
        await asyncio.wait({gateway_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        if gateway_task.done():
            gateway_task.result()
    finally:
        log.info("Shutting down")
        await voice.leave()
        await sip.stop()
        if fax_task:
            fax_task.cancel()
            await asyncio.gather(fax_task, return_exceptions=True)
        await chat.close()
        await gateway.close()
        gateway_task.cancel()
        stop_task.cancel()


def main() -> None:
    try:
        cfg = Config.from_env()
    except ConfigError as exc:
        sys.exit(f"Configuration error: {exc}")
    logging.basicConfig(level=cfg.log_level, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    try:
        asyncio.run(run(cfg))
    except (FatalGatewayError, RuntimeError) as exc:
        sys.exit(f"Aborting: {exc}")


if __name__ == "__main__":
    main()
