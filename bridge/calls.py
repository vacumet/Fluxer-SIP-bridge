# SPDX-License-Identifier: GPL-2.0-or-later
"""The list of current calls and the history, for voice and fax alike."""
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .numbers import parse_number, printable

log = logging.getLogger("calls")

MAX_TEXT = 1900  # characters in one message, a little below the limit of Fluxer


@dataclass
class Call:
    id: int
    kind: str  # "voice" or "fax"
    number: str
    outgoing: bool
    started: float  # Unix time
    answered: float = 0
    ended: float = 0
    result: str = ""  # why it was not connected, or what went wrong
    state: str = field(default="ringing", compare=False)
    hang_up: Callable[[], None] = field(default=lambda: None, repr=False, compare=False)
    clock: float = field(default=0, repr=False, compare=False)
    seconds: float = 0

    def answer(self) -> None:
        if not self.answered:
            self.answered, self.clock = time.time(), time.monotonic()

    @property
    def duration(self) -> float:
        """Seconds since the answer. Not affected if the system clock is set."""
        if self.ended or not self.clock:
            return self.seconds
        return time.monotonic() - self.clock

    def describe(self) -> str:
        return f"#{self.id} · {self.kind} · {'to' if self.outgoing else 'from'} {printable(self.number)}"


def format_duration(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def join_lines(title: str, lines: Iterable[str]) -> str:
    text = title
    for line in lines:
        if len(text) + len(line) + 1 > MAX_TEXT:
            break
        text += "\n" + line
    return text


class CallLog:
    def __init__(self, path: str = "", size: int = 200) -> None:
        self._path = Path(path) if path and size else None
        self._size = size
        self._current: dict[int, Call] = {}
        self._past: list[Call] = []
        self._load()
        self._next_id = max((c.id for c in self._past), default=0) + 1

    def _load(self) -> None:
        if not self._path:
            return
        try:
            for item in json.loads(self._path.read_text()):
                self._past.append(Call(**item))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError) as exc:
            log.warning("Could not read the call history in %s: %s", self._path, exc)
        del self._past[:-self._size]

    def _save(self) -> None:
        if not self._path:
            return
        keys = ("id", "kind", "number", "outgoing", "started", "answered", "ended", "result", "seconds")
        data = [{key: getattr(call, key) for key in keys} for call in self._past]
        temporary = self._path.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(data))
            temporary.replace(self._path)
        except OSError as exc:
            log.warning("Could not save the call history: %s", exc)

    def start(self, kind: str, number: str, outgoing: bool, hang_up: Callable[[], None],
              state: str = "ringing") -> Call:
        call = Call(self._next_id, kind, number, outgoing, time.time(), state=state, hang_up=hang_up)
        self._next_id += 1
        self._current[call.id] = call
        return call

    def end(self, call: Call, result: str = "") -> None:
        if self._current.pop(call.id, None) is None:
            return
        call.seconds = call.duration
        call.ended = time.time()
        call.result = call.result or result
        self._past.append(call)
        del self._past[:-self._size or len(self._past)]
        self._save()

    def current(self, kinds: Iterable[str]) -> list[Call]:
        return [call for call in self._current.values() if call.kind in kinds]

    def find(self, text: str, kinds: Iterable[str]) -> list[Call]:
        """Finds current calls by "#id", by number, or by id without the #."""
        calls = self.current(kinds)
        if text.startswith("#"):
            return [c for c in calls if str(c.id) == text[1:].strip()]
        number = parse_number(text)
        by_number = [c for c in calls if c.number == text or (number and c.number == number)]
        return by_number or [c for c in calls if str(c.id) == text]

    def current_text(self, kinds: Iterable[str]) -> str:
        calls = self.current(kinds)
        if not calls:
            return "There are no calls."
        return join_lines("**Current calls**", (
            f"{c.describe()} · {format_duration(c.duration) if c.answered else c.state}" for c in calls))

    def history_text(self, count: int, kinds: Iterable[str]) -> str:
        calls = [c for c in reversed(self._past) if c.kind in kinds][:count]
        if not calls:
            return "There are no earlier calls."
        lines = []
        for c in calls:
            # Fluxer shows <t:...> in the time zone of each reader.
            line = f"{c.describe()} · <t:{int(c.started)}:f> · "
            line += format_duration(c.seconds) if c.answered else "not answered"
            lines.append(line + (f" · {printable(c.result)}" if c.result else ""))
        return join_lines("**Earlier calls**, newest first", lines)
