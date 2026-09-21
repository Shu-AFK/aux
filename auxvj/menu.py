"""On-screen menu for managing presets and the look.

Drawn into the character grid rather than in a separate toolkit window, so it
needs no extra dependency, works on the projected output, and can be driven
one-handed while the visuals keep running behind it.

Open it with Tab. Arrow keys (or hjkl) move and adjust, Enter activates, Esc
goes back and finally closes.
"""

from __future__ import annotations

import os

import numpy as np

from . import palette
from .config import Config, list_presets
from .config import save as save_preset
from .glyphs import RAMPS

RAMP_NAMES = list(RAMPS.keys())
HUD_MODES = ("off", "min", "full")


class Menu:
    def __init__(self, app):
        self.app = app
        self.open = False
        self.mode = "main"          # main | load | save
        self.sel = 0
        self.buffer = ""
        self.message = ""
        self.presets: list[tuple[str, str]] = []
        #: (y, x, h, w) of the panel as last drawn, for the mixed render path.
        self.last_rect: tuple[int, int, int, int] | None = None

    # -- state ------------------------------------------------------------
    def toggle(self) -> None:
        self.open = not self.open
        self.mode = "main"
        self.sel = 0
        self.message = ""

    def _items(self) -> list[tuple[str, str, str]]:
        """(key, label, value) for the main screen."""
        a = self.app
        cur = os.path.basename(a.preset_path or "live.toml")
        n_on = len(a.scenes)
        return [
            ("load", "load preset", f"{len(list_presets())} available"),
            ("saveas", "save preset as...", ""),
            ("newtext", "new text scene...", ""),
            ("mixer", "scene mixer", "on" if a.mixer_on else "off"),
            ("deckb", "deck B", a.scenes[a.deck[1]].name if a.mixer_on else "-"),
            ("mix", "crossfader", a.mix_bar() if a.mixer_on else "-"),
            ("transition", "transition", a.trans_style),
            ("record", "recording", a.rec_status()),
            ("save", "overwrite", cur),
            ("palette", "palette", palette.PALETTE_NAMES[a.palette_i]),
            ("ramp", "ramp", RAMP_NAMES[a.ramp_i]),
            ("brightness", "brightness", f"{a.brightness:.2f}"),
            ("cols", "grid width", str(a.cols)),
            ("hud", "hud", a.hud_mode),
            ("auto", "auto-switch", "on" if a.auto else "off"),
            ("fx", "post-fx", "on" if a.fx.cfg.enabled else "off"),
            ("scene", "scene", f"{a.scene.name}  ({n_on} enabled)"),
            ("close", "close menu", ""),
        ]

    # -- input ------------------------------------------------------------
    def handle_key(self, key, mods, pg) -> bool:
        """Returns True if the menu consumed the key."""
        if not self.open:
            if key == pg.K_TAB:
                self.toggle()
                return True
            return False

        if self.mode in ("save", "text"):
            return self._handle_entry(key, mods, pg)

        n = len(self._items()) if self.mode == "main" else max(1, len(self.presets))
        if key in (pg.K_TAB,):
            self.toggle()
        elif key == pg.K_ESCAPE:
            if self.mode == "main":
                self.open = False
            else:
                self.mode = "main"
                self.sel = 0
        elif key in (pg.K_UP, pg.K_k):
            self.sel = (self.sel - 1) % n
        elif key in (pg.K_DOWN, pg.K_j):
            self.sel = (self.sel + 1) % n
        elif key in (pg.K_LEFT, pg.K_h):
            self._adjust(-1)
        elif key in (pg.K_RIGHT, pg.K_l):
            self._adjust(1)
        elif key in (pg.K_RETURN, pg.K_KP_ENTER, pg.K_SPACE):
            self._activate()
        return True

    def _char(self, key, mods, pg) -> str | None:
        """Map a keypress to a printable character for the entry fields."""
        name = getattr(pg.key, "name", lambda k: "")(key)
        if name == "space":
            return " "
        if len(name) != 1:
            return None
        if name.isalpha():
            return name.upper() if (mods & pg.KMOD_SHIFT) else name
        return name

    def _handle_entry(self, key, mods, pg) -> bool:
        """Text entry, shared by "save as" and "new text scene"."""
        saving = self.mode == "save"
        allowed = "-_" if saving else " -_.,!?'&:/+"
        limit = 28 if saving else 48

        if key == pg.K_ESCAPE:
            self.mode = "main"
            self.buffer = ""
        elif key in (pg.K_RETURN, pg.K_KP_ENTER):
            if saving:
                name = self.buffer.strip() or "live"
                try:
                    written = save_preset(name, self.app.current_preset())
                    self.app.preset_path = written
                    self.message = f"saved {os.path.basename(written)}"
                except Exception as exc:
                    self.message = f"save failed: {exc}"
            else:
                made = self.app.add_text_scene(self.buffer)
                self.message = f"created scene '{made}'" if made else "no text entered"
                if made:
                    self.open = False        # get out of the way and show it
            self.mode = "main"
            self.buffer = ""
        elif key == pg.K_BACKSPACE:
            self.buffer = self.buffer[:-1]
        else:
            ch = self._char(key, mods, pg)
            if ch and (ch.isalnum() or ch in allowed) and len(self.buffer) < limit:
                self.buffer += ch
        return True

    def _adjust(self, d: int) -> None:
        if self.mode != "main":
            return
        a = self.app
        key = self._items()[self.sel][0]
        if key == "palette":
            a.palette_i = (a.palette_i + d) % len(palette.PALETTE_NAMES)
        elif key == "ramp":
            a.ramp_i = (a.ramp_i + d) % len(RAMP_NAMES)
        elif key == "brightness":
            a.brightness = float(np.clip(a.brightness + 0.1 * d, 0.2, 3.0))
        elif key == "cols":
            a.args.cols = int(np.clip(a.args.cols + 10 * d, 40, 400))
            a._relayout()
        elif key == "hud":
            a.hud_i = (a.hud_i + d) % len(HUD_MODES)
        elif key == "auto":
            a.auto = not a.auto
        elif key == "fx":
            a.fx.cfg.enabled = not a.fx.cfg.enabled
            a.fx.reset()
        elif key == "scene":
            a.next_scene(d)
        elif key == "mixer":
            a.toggle_mixer()
        elif key == "deckb":
            if a.mixer_on:
                a.cycle_deck(1, d)
        elif key == "mix":
            if a.mixer_on:
                a.nudge_mix(0.1 * d)
        elif key == "transition":
            a.cycle_transition(d)

    def _activate(self) -> None:
        a = self.app
        if self.mode == "load":
            if self.presets:
                name, path = self.presets[self.sel % len(self.presets)]
                try:
                    cfg = Config.load(path)
                    a.apply_config(cfg)
                    a.preset_path = path
                    self.message = f"loaded {name}"
                except Exception as exc:
                    self.message = f"load failed: {exc}"
            self.mode = "main"
            self.sel = 0
            return

        key = self._items()[self.sel][0]
        if key == "load":
            self.presets = list_presets()
            self.mode = "load"
            self.sel = 0
            if not self.presets:
                self.message = "no presets found"
                self.mode = "main"
        elif key == "saveas":
            self.mode = "save"
            self.buffer = ""
        elif key == "newtext":
            self.mode = "text"
            self.buffer = ""
        elif key == "save":
            try:
                written = save_preset(a.preset_path or "live.toml", a.current_preset())
                a.preset_path = written
                self.message = f"saved {os.path.basename(written)}"
            except Exception as exc:
                self.message = f"save failed: {exc}"
        elif key == "record":
            a.toggle_recording()
        elif key == "close":
            self.open = False
        else:
            self._adjust(1)

    # -- drawing ----------------------------------------------------------
    def draw(self, canvas) -> None:
        if not self.open:
            self.last_rect = None
            return
        rows, cols = canvas.rows, canvas.cols
        if self.mode == "load":
            body = [f"  {n}" for n, _ in self.presets] or ["  (none found)"]
            title = "load preset"
            footer = "enter load   esc back"
        elif self.mode == "save":
            body = ["", f"  name: {self.buffer}_", ""]
            title = "save preset as"
            footer = "enter save   esc cancel"
        elif self.mode == "text":
            body = ["", f"  text: {self.buffer}_", "",
                    "  becomes its own scene; save the preset to keep it"]
            title = "new text scene"
            footer = "enter create   esc cancel"
        else:
            body = []
            for k, label, value in self._items():
                body.append(f"  {label:<20}{value}")
            title = "aux"
            footer = "arrows move/adjust   enter ok   tab close"

        w = min(cols - 4, max(38, max((len(b) for b in body), default=0) + 6,
                              len(footer) + 6))
        h = len(body) + 4
        h = min(h, rows - 2)
        y0 = max(0, (rows - h) // 2)
        x0 = max(0, (cols - w) // 2)

        self.last_rect = (y0, x0, h, w)
        # Dim what is behind the panel so the text stays readable over any scene.
        canvas.inten[y0:y0 + h, x0:x0 + w] *= 0.10

        border = (120, 190, 230)
        canvas.text(y0, x0, "+" + "-" * (w - 2) + "+", border)
        canvas.text(y0, x0 + 2, f" {title} ", (230, 245, 255))
        for i in range(1, h - 1):
            canvas.text(y0 + i, x0, "|", border)
            canvas.text(y0 + i, x0 + w - 1, "|", border)
        canvas.text(y0 + h - 1, x0, "+" + "-" * (w - 2) + "+", border)

        for i, line in enumerate(body):
            row = y0 + 1 + i
            if row >= y0 + h - 2:
                break
            selected = (i == self.sel % max(1, len(body))) and self.mode not in ("save", "text")
            colour = (255, 240, 150) if selected else (190, 205, 215)
            if selected:
                canvas.text(row, x0 + 1, ">", (255, 240, 150))
            canvas.text(row, x0 + 2, line[: w - 4], colour)

        foot = self.message or footer
        canvas.text(y0 + h - 2, x0 + 2, foot[: w - 4],
                    (255, 200, 120) if self.message else (130, 150, 165))
