# SPDX-License-Identifier: GPL-2.0-or-later
"""Bottens närvaro i röstkanalen: går in, följer med vid flytt, och går ut."""
import asyncio
import logging
from typing import Any, Callable

from .gateway import Gateway

log = logging.getLogger("voice")

JOIN_TIMEOUT = 15
RETRY_DELAYS = (0.5, 2, 5, 10)


class VoiceError(Exception):
    pass


class VoiceSession:
    def __init__(
        self,
        gateway: Gateway,
        guild_id: str,
        channel_id: str,
        room_factory: Callable[[Callable[[Any], None]], Any],
        on_lost: Callable[[str], None],
    ) -> None:
        self._gw = gateway
        self._guild = guild_id
        self._channel = channel_id
        self._make_room = room_factory
        self._on_lost = on_lost
        self._lock = asyncio.Lock()
        self._room: Any = None
        self._connection_id: str | None = None
        self._grant: asyncio.Future | None = None
        self._tasks: set[asyncio.Task] = set()
        gateway.on_event = self._on_event
        gateway.on_error = self._on_error
        gateway.on_new_session = self._on_new_session

    @property
    def connected(self) -> bool:
        return self._room is not None

    async def join(self) -> None:
        async with self._lock:
            if self._room is None:
                await self._join()

    async def leave(self) -> None:
        async with self._lock:
            await self._leave()

    async def _join(self) -> None:
        self._grant = asyncio.get_running_loop().create_future()
        try:
            await self._gw.voice_state(self._guild, self._channel)
            grant = await asyncio.wait_for(self._grant, JOIN_TIMEOUT)
            await self._open(grant)
        except VoiceError:
            await self._leave()
            raise
        except asyncio.TimeoutError:
            await self._leave()
            raise VoiceError(
                "Fluxer svarade inte. Kontrollera server- och kanal-ID och att boten är med"
            ) from None
        except Exception as exc:
            await self._leave()
            raise VoiceError(str(exc) or repr(exc)) from exc
        finally:
            self._grant = None

    async def _open(self, grant: dict) -> None:
        self._connection_id = grant.get("connection_id")
        endpoint, token = grant.get("endpoint"), grant.get("token")
        if grant.get("fluxer_voice") or not endpoint or not token:
            raise VoiceError("Fluxer gav ingen LiveKit-anslutning för kanalen")
        room = self._make_room(self._room_lost)
        try:
            await room.connect(endpoint, token, grant.get("e2ee_key"))
        except BaseException:
            await room.close()
            raise
        self._room = room

    async def _leave(self) -> None:
        room, self._room = self._room, None
        connection_id, self._connection_id = self._connection_id, None
        if room:
            await room.close()
        if connection_id:
            try:
                await self._gw.voice_state(self._guild, None, connection_id)
            except Exception as exc:
                log.debug("Kunde inte meddela att boten lämnar: %r", exc)

    # Händelser från gatewayen och rummet

    def _on_event(self, name: str, data: dict) -> None:
        if name == "VOICE_SERVER_UPDATE" and str(data.get("guild_id")) == self._guild:
            if self._grant and not self._grant.done():
                self._grant.set_result(data)
            elif self._connection_id:
                self._spawn(self._move(data))
        elif name == "VOICE_STATE_UPDATE":
            if (
                self._room
                and str(data.get("user_id")) == self._gw.user_id
                and data.get("connection_id") == self._connection_id
                and data.get("channel_id") is None
            ):
                self._spawn(self._kicked())

    def _on_error(self, data: dict) -> None:
        code = data.get("code", "okänt fel")
        if code == "VOICE_E2EE_REQUIRED" and data.get("fluxer_voice"):
            text = "kanalen använder Fluxers nya röstserver, som inte släpper in botar"
        else:
            text = f"{code}: {data.get('message', '')}"
        if self._grant and not self._grant.done():
            self._grant.set_exception(VoiceError(text))
        else:
            log.warning("Fluxer nekade en röständring: %s", text)

    def _on_new_session(self) -> None:
        # Den gamla sessionen gick inte att återuppta, så dess röstanslutning är borta.
        if self._room:
            self._connection_id = None
            self._spawn(self._rejoin(self._room))

    def _room_lost(self, room: Any) -> None:
        self._spawn(self._rejoin(room))

    async def _move(self, grant: dict) -> None:
        async with self._lock:
            if self._room is None:
                return
            log.info("Boten flyttas till ett nytt rum")
            old, self._room = self._room, None
            await old.close()
            try:
                await self._open(grant)
                return
            except Exception as exc:
                log.warning("Flytten misslyckades: %s", exc)
                await self._leave()
        self._on_lost("flytten misslyckades")

    async def _kicked(self) -> None:
        async with self._lock:
            if self._room is None:
                return
            self._connection_id = None
            await self._leave()
        self._on_lost("boten kopplades bort från röstkanalen")

    async def _rejoin(self, room: Any) -> None:
        # Vänta kort: en flytt eller bortkoppling syns ofta i rummet först.
        await asyncio.sleep(RETRY_DELAYS[0])
        async with self._lock:
            if self._room is not room:
                return
            await self._leave()
            for delay in RETRY_DELAYS:
                try:
                    await self._join()
                    log.info("Tillbaka i röstkanalen")
                    return
                except VoiceError as exc:
                    log.warning("Kunde inte gå in igen: %s", exc)
                    await asyncio.sleep(delay)
        self._on_lost("röstanslutningen gick inte att återställa")

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
