# SPDX-License-Identifier: GPL-2.0-or-later
"""Telephone numbers from the chat, and text from the telephone side."""
import re

# Digits and * only, so that a chat message can never become some other SIP address.
NUMBER = re.compile(r"\+?[0-9*]{1,20}", re.ASCII)


def parse_number(text: str) -> str | None:
    """Returns the number without common separators, or None if it is not a number."""
    number = re.sub(r"[\s()/.-]", "", text)
    return number if NUMBER.fullmatch(number) else None


def printable(text: str) -> str:
    """Keeps text from the telephone side from being read as formatting, links or mentions."""
    text = re.sub(r"[^\w +#*.-]", "", text)[:64].strip()
    return re.sub(r"([*_])", r"\\\1", text) or "unknown"
