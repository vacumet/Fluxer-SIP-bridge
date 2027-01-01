# SPDX-License-Identifier: GPL-2.0-or-later
"""Runs D-Modem's dmodemd and sends and receives faxes with it.

dmodemd is a program of its own with its own SIP registration. It gives a serial port, and
the bridge controls it there with the AT commands of fax class 2.0 (T.32). In that class
the modem does the fax protocol, and only whole pages go over the serial port.
"""
import asyncio
import logging
import os
import re
import tty
from dataclasses import dataclass, field

log = logging.getLogger("fax")

DLE, ETX, SUB, DC2 = b"\x10", b"\x03", b"\x1a", b"\x12"

SETUP = (
    "ATE0V1Q0X3",       # no echo, text results, no wait for a dial tone
    "AT+FCLASS=2.0",
    "AT+FCC=1,5,0,2,0,2,0,0",  # fine, up to 14400 bit/s, A4 of any length, error correction
    "AT+FNR=1,1,1,0",   # report the session and the identity of the other machine
    "AT+FBO=1",         # the first pixel in the top bit
    "AT+VCID=1",
    "ATS7=120",
)
CALL_TIMEOUT = 150      # dialing, answer and the first handshake
PAGE_TIMEOUT = 600      # a dense page at the lowest speed
MAX_PAGES = 100
DEAD_LINE = ("NO CARRIER", "ERROR", "BUSY", "NO ANSWER", "NO DIALTONE", "NO DIAL TONE")


class ModemError(Exception):
    """The modem itself does not work and has to be started again."""


class FaxError(Exception):
    """One fax failed."""


@dataclass
class ReceivedFax:
    caller: str
    sender_id: str = ""
    pages: list[tuple[bytes, bool]] = field(default_factory=list)  # data, fine resolution
    complete: bool = False


def hangup_reason(code: int) -> str:
    """The +FHS hangup status of T.32 in words."""
    if code == 0x11:
        return "no fax machine answered"
    if 0x20 <= code < 0x40:
        return "the fax machines could not agree on a connection"
    if 0x40 <= code < 0x70:
        return "the connection was lost while sending"
    return f"the call ended early (status {code:02X})"


class FaxModem:
    def __init__(
        self, *, program: str, server: str, user: str, password: str, sip_port: int,
        allowed_peers: list[str], t38: bool, local_id: str, home: str,
    ) -> None:
        self._program = program
        self._local_id = local_id
        self._home = home
        # The modem gets only the settings it needs, and not the bot token.
        self._env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": home,
            "SIP_LOGIN": f"{user}:{password}@{server}",
            "SIP_PORT": str(sip_port),
            "SIP_ACCEPT_FROM": ",".join(allowed_peers),
            "SIP_CODECS": "g711",
            "SIP_T38": "yes" if t38 else "no",
            "SIP_LOG_LEVEL": "3",
            "DMODEM_NVRAM": "none",
        }
        if "LD_LIBRARY_PATH" in os.environ:
            self._env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
        self._process: asyncio.subprocess.Process | None = None
        self._log_task: asyncio.Task | None = None
        self._fd = -1
        self._buffer = bytearray()
        self._data = asyncio.Event()
        self._closed = False

    # The process and its serial port

    async def start(self) -> None:
        try:
            self._process = await asyncio.create_subprocess_exec(
                self._program, "-L", "-n", "-p", "0600", env=self._env, cwd=self._home,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise ModemError(f"could not start {self._program}: {exc}") from exc
        port: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._log_task = asyncio.create_task(self._read_log(port))
        try:
            path = await asyncio.wait_for(port, 20)
            self._fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except (OSError, asyncio.TimeoutError) as exc:
            raise ModemError(f"no serial port from the modem: {exc}") from exc
        tty.setraw(self._fd)
        asyncio.get_running_loop().add_reader(self._fd, self._readable)
        for command in SETUP:
            await self._command(command)
        if self._local_id:
            await self._command(f'AT+FLI="{self._local_id}"')

    async def _read_log(self, port: asyncio.Future) -> None:
        assert self._process and self._process.stderr
        async for raw in self._process.stderr:
            line = raw.decode(errors="replace").rstrip()
            match = re.search(r"TTY is `([^']+)'", line)
            if match and not port.done():
                port.set_result(match.group(1))
            if "registration with" in line and "found by DNS" not in line:
                log.error("Fax line: %s", line)
            elif "registered with" in line:
                log.info("Fax line registered with Asterisk")
            else:
                log.debug("dmodemd: %s", line)
        if not port.done():
            port.set_exception(ModemError("the modem stopped at once"))
        self._closed = True
        self._data.set()

    def _readable(self) -> None:
        try:
            data = os.read(self._fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            self._buffer += data
        else:
            self._closed = True
            asyncio.get_running_loop().remove_reader(self._fd)
        self._data.set()

    async def stop(self) -> None:
        if self._fd >= 0:
            asyncio.get_running_loop().remove_reader(self._fd)
            asyncio.get_running_loop().remove_writer(self._fd)
            os.close(self._fd)
            self._fd = -1
        if self._process and self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), 5)
            except asyncio.TimeoutError:
                self._process.kill()
                await self._process.wait()
        if self._log_task:
            await asyncio.gather(self._log_task, return_exceptions=True)

    # Reading and writing

    async def _more(self) -> None:
        if self._closed:
            raise ModemError("the modem stopped")
        self._data.clear()
        await self._data.wait()

    async def line(self) -> str:
        """The next line that is not empty. Safe to cancel: nothing is lost."""
        while True:
            end = self._buffer.find(b"\n")
            if end >= 0:
                raw = bytes(self._buffer[:end])
                del self._buffer[:end + 1]
                text = re.sub(rb"[\x00-\x1f]", b"", raw).decode("latin-1").strip()
                if text:
                    log.debug("< %s", text)
                    return text
            else:
                await self._more()

    async def _write(self, data: bytes) -> None:
        loop = asyncio.get_running_loop()
        view = memoryview(data)
        while view:
            if self._closed:
                raise ModemError("the modem stopped")
            try:
                view = view[os.write(self._fd, view):]
            except BlockingIOError:
                ready = loop.create_future()
                loop.add_writer(self._fd, lambda: ready.done() or ready.set_result(None))
                try:
                    await ready
                finally:
                    loop.remove_writer(self._fd)
            except OSError as exc:
                raise ModemError(str(exc)) from exc

    async def _results(self, command: str, timeout: float) -> tuple[str, list[str]]:
        """Sends a command. Returns its final result and the reports before it."""
        log.debug("> %s", command)
        await self._write(command.encode() + b"\r")
        reports: list[str] = []
        try:
            async with asyncio.timeout(timeout):
                while True:
                    line = await self.line()
                    if line in ("OK", "CONNECT", *DEAD_LINE):
                        return line, reports
                    reports.append(line)
        except TimeoutError:
            raise ModemError(f"no answer to {command}") from None

    async def _command(self, command: str) -> None:
        result, _ = await self._results(command, 10)
        if result != "OK":
            raise ModemError(f"{command} gave {result}")

    async def _read_page(self) -> bytes:
        """Page data up to <DLE><ETX>."""
        page, position = bytearray(), 0
        while True:
            mark = self._buffer.find(DLE, position)
            if mark < 0 or mark + 1 >= len(self._buffer):
                position = mark if mark >= 0 else len(self._buffer)
                await self._more()
                continue
            code = self._buffer[mark + 1:mark + 2]
            page += self._buffer[:mark]
            del self._buffer[:mark + 2]
            position = 0
            if code == ETX:
                return bytes(page)
            if code == DLE:
                page += DLE
            elif code == SUB:
                page += DLE + DLE

    # Faxes

    @staticmethod
    def _check(result: str, reports: list[str]) -> None:
        for report in reports:
            if report.startswith("+FHS:"):
                code = int(report[5:].strip() or "0", 16)
                if code:
                    raise FaxError(hangup_reason(code))
        if result in DEAD_LINE:
            raise FaxError({
                "BUSY": "the line is busy", "NO ANSWER": "no answer",
            }.get(result, "no connection"))

    async def _hang_up(self) -> None:
        """Back to the command state, whatever the call was doing."""
        await self._results("ATH", 30)
        # Results that were on their way belong to the finished call, except a new ring.
        if b"RING" not in self._buffer:
            self._buffer.clear()

    async def send(self, number: str, pages: list[bytes]) -> None:
        try:
            self._check(*await self._results(f"ATDT{number}", CALL_TIMEOUT))
            for index, page in enumerate(pages):
                result, reports = await self._results("AT+FDT", CALL_TIMEOUT)
                self._check(result, reports)
                if result != "CONNECT":
                    raise FaxError("the fax machines could not agree on a connection")
                try:
                    async with asyncio.timeout(PAGE_TIMEOUT):
                        await self._write(page.replace(DLE, DLE + DLE) + DLE + ETX)
                        while (line := await self.line()) != "OK":
                            self._check(line, [line])
                except TimeoutError:
                    raise FaxError("the page took too long") from None
                last = index == len(pages) - 1
                result, reports = await self._results(f"AT+FET={2 if last else 0}", PAGE_TIMEOUT)
                status = next((r for r in reports if r.startswith("+FPS:")), "")
                if last and re.match(r"\+FPS:\s*[13]", status):
                    return  # all pages are confirmed, so it does not matter how the call ends
                self._check(result, reports)
                if re.match(r"\+FPS:\s*[24]", status):
                    raise FaxError(f"page {index + 1} did not arrive in readable condition")
        finally:
            await self._hang_up()

    async def receive(self) -> ReceivedFax | None:
        """Answers after the first RING. Returns None if there was no page."""
        fax = ReceivedFax("unknown")
        try:
            async with asyncio.timeout(3):
                while True:
                    line = await self.line()
                    if line.startswith("NMBR"):
                        number = line.partition("=")[2].strip()
                        fax.caller = {"P": "anonymous", "O": "unknown", "": "unknown"}.get(number, number)
                        break
        except TimeoutError:
            pass
        log.info("Fax call from %s", fax.caller)
        fine = True
        try:
            command, timeout = "ATA", CALL_TIMEOUT
            while len(fax.pages) < MAX_PAGES:
                result, reports = await self._results(command, timeout)
                for report in reports:
                    name, _, value = report.partition(":")
                    if name == "+FTI":
                        fax.sender_id = value.strip().strip('"').strip()
                    elif name == "+FCS":
                        fine = value.strip().split(",")[0] not in ("", "0")
                    elif name == "+FHS" and int(value.strip() or "0", 16) == 0:
                        fax.complete = bool(fax.pages)
                        return fax if fax.pages else None
                self._check(result, reports)
                if result == "CONNECT":
                    await self._write(DC2)
                    async with asyncio.timeout(PAGE_TIMEOUT):
                        page = await self._read_page()
                        fax.pages.append((page, fine))
                        reports = []
                        while (line := await self.line()) not in ("OK", *DEAD_LINE):
                            reports.append(line)
                    if any(re.match(r"\+FET:\s*2", r) for r in reports):
                        fax.complete = True  # the last page of the fax
                    self._check(line, reports)
                command, timeout = "AT+FDR", PAGE_TIMEOUT
        except (FaxError, TimeoutError) as exc:
            if not fax.complete:
                log.warning("Fax from %s stopped after %d pages: %s",
                            fax.caller, len(fax.pages), exc or "timeout")
        finally:
            await self._hang_up()
        return fax if fax.pages else None
