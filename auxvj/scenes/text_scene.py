"""User-defined text scenes.

Created from the menu (Tab -> new text scene) or declared in a preset. Each one
is its own entry in the rotation with its own name, so you can keep a shout-out,
a set title and a "last track" card side by side and jump straight to any of
them with a number key.

Rendering is inherited from the banner scene, so custom text gets the same
beat-driven pulse, bass shear and spectrum floor.
"""

from __future__ import annotations

import re

from .banner import Banner

MAX_LEN = 48


def slug(text: str, taken: set[str] | None = None) -> str:
    """A short, unique, keyboard-friendly scene name derived from the text."""
    base = re.sub(r"[^a-z0-9]+", "", text.lower())[:12] or "text"
    taken = taken or set()
    if base not in taken:
        return base
    i = 2
    while f"{base}{i}" in taken:
        i += 1
    return f"{base}{i}"


class TextScene(Banner):
    """A banner pinned to one message instead of cycling the configured list."""

    blurb = "custom text"

    def __init__(self, ctx, rows: int, cols: int, label: str = "text",
                 message: str = "AUX"):
        self._label = label
        self._message = message[:MAX_LEN]
        super().__init__(ctx, rows, cols)
        # Instance attribute shadows Banner.name, so each one is addressable.
        self.name = label

    @property
    def messages(self) -> list[str]:
        return [self._message]

    @property
    def message(self) -> str:
        return self._message

    def cycle_mode(self, delta: int = 1) -> None:
        """One message, so there is nothing to cycle."""
        return
