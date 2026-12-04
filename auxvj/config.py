"""Presets: everything about a look in one editable file.

A config is a TOML file that captures the whole visual setup -- which scenes
are in rotation, the palette, the grid, the post-FX, your own video clips, and
which look each part of the track should take. Tweak the visuals live with the
hotkeys, press `w` to write the preset back out, and `--config` it next time.

Reading uses stdlib tomllib; writing uses a small emitter here, so there is no
third-party dependency for either direction.
"""

from __future__ import annotations

import os
import sys
import tomllib
from typing import Any


def _user_config_dir() -> str:
    """Where personal presets live: ~/.config/aux, or on Windows
    %APPDATA%\\auxvj -- AUX is a reserved device name there, which no folder
    can take, so ~/.config/aux cannot be created at all."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser(r"~\AppData\Roaming")
        return os.path.join(base, "auxvj")
    return os.path.expanduser("~/.config/aux")


USER_CONFIG_DIR = _user_config_dir()
CONFIG_DIRS = [
    USER_CONFIG_DIR,
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "presets"),
]

#: config path -> argparse dest. Anything not listed is handled explicitly.
ARG_MAP = {
    "display.cols": "cols",
    "display.cell": "cell",
    "display.fullscreen": "fullscreen",
    "display.display": "display",
    "display.fps": "fps",
    "display.brightness": "brightness",
    "display.gamma": "gamma",
    "display.font": "font",
    "look.palette": "palette",
    "look.ramp": "ramp",
    "look.hud": "hud",
    "audio.target": "target",
    "audio.device": "device",
    "audio.sensitivity": "sensitivity",
    "audio.bpm_range": "bpm_range",
    "camera.index": "camera",
    "scenes.start": "scene",
    "scenes.switch_phrases": "switch_phrases",
    "scenes.switch_seconds": "switch_seconds",
}


def _get(d: dict, dotted: str, default=None):
    cur: Any = d
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


class Config:
    def __init__(self, data: dict | None = None, path: str | None = None):
        self.data = data or {}
        self.path = path

    # -- loading ---------------------------------------------------------
    @classmethod
    def load(cls, path: str) -> "Config":
        full = resolve(path)
        if full is None:
            raise FileNotFoundError(f"no config found for {path!r}")
        with open(full, "rb") as fh:
            return cls(tomllib.load(fh), full)

    def get(self, dotted: str, default=None):
        return _get(self.data, dotted, default)

    # -- structured accessors -------------------------------------------
    @property
    def enabled_scenes(self) -> list[str]:
        return list(self.get("scenes.enabled", []) or [])

    @property
    def videos(self) -> list[str]:
        return list(self.get("content.videos", []) or [])

    @property
    def messages(self) -> list[str]:
        return list(self.get("content.messages", []) or [])

    @property
    def text_scenes(self) -> dict:
        """name -> message, for user-defined text scenes."""
        raw = self.get("text", {}) or {}
        return {str(k): str(v) for k, v in raw.items() if isinstance(v, (str, int, float))}

    @property
    def sections(self) -> dict:
        """section name -> {palette, ramp, scenes, brightness}."""
        raw = self.get("sections", {}) or {}
        return {k: v for k, v in raw.items() if isinstance(v, dict)}

    @property
    def fx(self) -> dict:
        return dict(self.get("look.fx", {}) or {})

    def apply_to_args(self, args, parser) -> None:
        """Fill in args from the config, but never override a flag the user
        actually typed -- an explicit command line always wins."""
        for dotted, dest in ARG_MAP.items():
            val = self.get(dotted)
            if val is None or not hasattr(args, dest):
                continue
            if getattr(args, dest) != parser.get_default(dest):
                continue                      # explicitly set on the command line
            if dest in ("target", "device") and val == "":
                continue
            setattr(args, dest, val)

        cam = self.get("camera.enabled")
        if cam is not None and not args.no_camera:
            args.no_camera = not bool(cam)
        auto = self.get("scenes.auto")
        if auto is not None and not args.no_auto:
            args.no_auto = not bool(auto)
        fx_on = self.get("look.fx.enabled")
        if fx_on is not None and not args.no_fx:
            args.no_fx = not bool(fx_on)


def resolve(name: str) -> str | None:
    """Accept a path, or a bare preset name looked up in the config dirs."""
    cand = os.path.expanduser(name)
    if os.path.isfile(cand):
        return cand
    if not cand.endswith(".toml"):
        cand += ".toml"
    if os.path.isfile(cand):
        return cand
    for d in CONFIG_DIRS:
        p = os.path.join(d, os.path.basename(cand))
        if os.path.isfile(p):
            return p
    return None


def list_presets() -> list[tuple[str, str]]:
    out = []
    for d in CONFIG_DIRS:
        if not os.path.isdir(d):
            continue
        for fn in sorted(os.listdir(d)):
            if fn.endswith(".toml"):
                out.append((fn[:-5], os.path.join(d, fn)))
    return out


# -- writing -------------------------------------------------------------
def _fmt(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int,)) and not isinstance(v, bool):
        return str(v)
    if isinstance(v, float):
        return f"{v:g}"
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_fmt(x) for x in v) + "]"
    return '"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _emit(data: dict, prefix: str = "") -> list[str]:
    lines: list[str] = []
    scalars = {k: v for k, v in data.items() if not isinstance(v, dict)}
    tables = {k: v for k, v in data.items() if isinstance(v, dict)}
    if scalars and prefix:
        lines.append(f"[{prefix}]")
    for k, v in scalars.items():
        lines.append(f"{k} = {_fmt(v)}")
    if scalars:
        lines.append("")
    for k, v in tables.items():
        lines += _emit(v, f"{prefix}.{k}" if prefix else k)
    return lines


HEADER = """\
# aux preset
#
# Run it with:   ./aux --config <this file>
# Overwrite it from a running session with the `w` key, which saves whatever
# the visuals currently look like.
"""


def save(path: str, data: dict) -> str:
    path = os.path.expanduser(path)
    if not path.endswith(".toml"):
        path += ".toml"
    if not os.path.isabs(path) and os.sep not in path:
        os.makedirs(CONFIG_DIRS[0], exist_ok=True)
        path = os.path.join(CONFIG_DIRS[0], path)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    body = "\n".join(_emit(data)).rstrip() + "\n"
    with open(path, "w", encoding="utf-8") as fh:   # tomllib reads UTF-8
        fh.write(HEADER + "\n" + body)
    return path
