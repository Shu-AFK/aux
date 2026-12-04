"""aux -- audio-reactive ASCII visuals for DJ sets.

Listens to whatever the speakers are playing, renders a character grid, and
throws it at a second screen. Built to be driven with one hand while the other
is on the mixer, so every control is a single keypress and nothing ever blocks.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

import numpy as np

from . import palette
from .analysis import FOLD_HI, FOLD_LO, Analyzer, Features, parse_bpm_range
from .config import USER_CONFIG_DIR, Config, list_presets
from .config import save as save_preset
from .audio import (list_monitor_sources, list_wasapi_loopbacks, make_source,
                    parse_channels)
from .camera import Camera, list_cameras
from .canvas import Canvas
from .glyphs import RAMPS, GlyphAtlas, find_font
from .menu import Menu
from .postfx import FXConfig, PostFX
from .recorder import Recorder
from . import fastops, winsys
from .scenes import SCENE_CLASSES, SCENES_BY_NAME, Context, TextScene, slug
from .transitions import SECTION_DEFAULTS, STYLE_NAMES, STYLES, Progress, Transitioner

RAMP_NAMES = list(RAMPS.keys())
HUD_MODES = ("off", "min", "full")
#: `auto` picks the transition from the section of the track.
TRANS_CHOICES = ["auto"] + STYLE_NAMES
#: How long a palette or ramp change takes when you make it by hand. A section
#: change takes one bar instead.
LOOK_BLEND = 0.3
#: What `z` / `Z` switch back on to when the preset had them off.
FX_DEFAULTS = {"zoom": FXConfig.zoom, "punch": FXConfig.punch}


class App:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.running = True
        self.config: Config | None = None
        self.hud_i = HUD_MODES.index(args.hud) if args.hud in HUD_MODES else 1
        if args.clean:
            self.hud_i = 0
        self.auto = not args.no_auto
        self.fullscreen = args.fullscreen
        self.paused = False

        self.palette_i = max(0, palette.PALETTE_NAMES.index(args.palette)
                             if args.palette in palette.PALETTE_NAMES else 0)
        self.ramp_i = max(0, RAMP_NAMES.index(args.ramp) if args.ramp in RAMP_NAMES else 0)
        self.hue = 0.0
        self.gamma = args.gamma
        self.brightness = args.brightness

        self._fps_hist: list[float] = []
        self._last_switch = time.monotonic()
        self._last_phrase = 0
        self._last_section = ""
        self.section_cfg: dict = {}
        # Scene mixer: two decks and a crossfader, like a DJ mixer. `mix` is
        # 0 for deck A, 1 for deck B.
        self.mixer_on = bool(args.mixer)
        self.deck = [0, 1]
        self.mix = 0.0
        self._mix_from = 0.0
        self._mix_to = 0.0
        self._mix_prog: Progress | None = None
        #: Deck the current transition is heading for. Fixed when the fader
        #: leaves an end, so pulling it back runs the transition in reverse.
        self._mix_toward = 1
        self.recorder: Recorder | None = None
        self.preset_path = args.save_config or "live.toml"
        # Scene transitions.
        self.trans_style = "auto"
        self.trans_drop = "flash"
        self.trans_prog: Progress | None = None
        self.prev_scene = None
        # Palette and ramp changes blend in rather than snapping.
        self._lut_key = None
        self._lut_cur: np.ndarray | None = None
        self._lut_from: np.ndarray | None = None
        self._ramp_shown = self.ramp_i
        self._ramp_from: int | None = None
        self._look_t = 0.0
        self._look_dur = LOOK_BLEND
        self._next_look_dur: float | None = None
        self._look_k = 1.0
        self._fx_saved: dict[str, float] = {}
        self.status_msg = ""
        self.status_until = 0.0
        self._windowed_pos: tuple[int, int] | None = None
        self._borderless_on: dict | None = None    # display the window covers
        self._audio_error_shown = False
        self._finishing: list[Recorder] = []      # Windows: still muxing

    # -- setup -----------------------------------------------------------
    def init_pygame(self) -> None:
        import pygame

        self.pygame = pygame
        os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
        # Give the window a stable identity so a compositor rule can pin it to
        # the TV. Must be set before the video subsystem initialises.
        for var in ("SDL_APP_ID", "SDL_VIDEO_WAYLAND_WMCLASS", "SDL_VIDEO_X11_WMCLASS"):
            os.environ.setdefault(var, "aux")
        if self.args.position:
            os.environ["SDL_VIDEO_WINDOW_POS"] = self.args.position
        if sys.platform == "win32":
            # Belt and braces: "fullscreen" is a borderless window on Windows
            # (see _set_borderless), but should anything ever go exclusive it
            # must not minimise when the DJ clicks into Traktor.
            os.environ.setdefault("SDL_VIDEO_MINIMIZE_ON_FOCUS_LOSS", "0")
        pygame.init()
        pygame.display.set_caption("aux")
        self._set_mode()

    def _set_mode(self) -> None:
        pygame = self.pygame
        if sys.platform == "win32" and self.fullscreen and self._set_borderless():
            return
        flags = pygame.RESIZABLE
        size = (self.args.width, self.args.height)
        if self.fullscreen:
            flags = pygame.FULLSCREEN
            size = (0, 0)
        try:
            self.screen = pygame.display.set_mode(size, flags, display=self.args.display)
        except Exception:
            self.screen = pygame.display.set_mode(size, flags)
        self.win_w, self.win_h = self.screen.get_size()
        if sys.platform == "win32":
            if self._windowed_pos is not None:      # back from borderless
                winsys.move_window(self._hwnd(), *self._windowed_pos)
            elif self._borderless_on is not None:
                # Started borderless, so there is no old spot to go back to.
                # Centre on that display: left where it is, the title bar
                # would sit above the top edge, out of reach.
                d = self._borderless_on
                w, h = self.win_w, self.win_h
                winsys.move_window(self._hwnd(), d["x"] + (d["w"] - w) // 2,
                                   d["y"] + (d["h"] - h) // 2)
            self._windowed_pos = None
            self._borderless_on = None
            pygame.mouse.set_visible(True)

    def _set_borderless(self) -> bool:
        """Windows fullscreen: a borderless window covering display N exactly.

        Exclusive fullscreen belongs to whichever window has focus. During a
        set the focus is in Traktor on the laptop screen, and an exclusive
        window on the projector then minimises, or flickers through a mode
        change, every time the DJ touches the other screen. A borderless
        window the size of the display looks identical and simply stays put.
        Returns False (and leaves the window as it was) if display N is not
        connected, rather than covering the DJ's own screen.
        """
        pygame = self.pygame
        n = self.args.display
        screens = winsys.displays()
        if not 0 <= n < len(screens) or screens[n]["x"] is None:
            print(f"[display] display {n} not found ({len(screens)} connected); staying "
                  f"windowed. See --list-displays.", file=sys.stderr)
            self.notify(f"display {n} not connected")
            self.fullscreen = False
            return False
        d = screens[n]
        if pygame.display.get_surface() is None:
            # First window: create it in place, so it never flashes up over
            # the DJ's screen on its way to the projector.
            os.environ["SDL_VIDEO_WINDOW_POS"] = f"{d['x']},{d['y']}"
        elif self._windowed_pos is None:
            self._windowed_pos = winsys.window_position(self._hwnd())
        self.screen = pygame.display.set_mode((d["w"], d["h"]), pygame.NOFRAME)
        winsys.move_window(self._hwnd(), d["x"], d["y"])
        self._borderless_on = d
        self.win_w, self.win_h = self.screen.get_size()
        pygame.mouse.set_visible(False)
        return True

    def _hwnd(self) -> int:
        return int(self.pygame.display.get_wm_info()["window"])

    def init_render(self) -> None:
        font_path = self.args.font or find_font()
        self.atlas = GlyphAtlas(font_path, cell_h=self.args.cell, bold=self.args.bold)
        self.font_path = font_path
        self._layout()

    def _layout(self) -> None:
        """Pick a grid that matches the window's aspect, so the scaled-up
        buffer never distorts the glyphs."""
        cw, ch = self.atlas.pixel_size
        self.cols = max(20, int(self.args.cols))
        rows = int(round(self.cols * cw * self.win_h / (ch * max(self.win_w, 1))))
        self.rows = max(8, rows)

        self.canvas = Canvas(self.atlas, self.rows, self.cols)
        self.canvas_b = Canvas(self.atlas, self.rows, self.cols)
        # HUD and menu are composited separately when two decks are mixed,
        # otherwise they would fade in and out with the crossfader.
        self.canvas_ui = Canvas(self.atlas, self.rows, self.cols)
        if not hasattr(self, "trans"):
            self.trans = Transitioner(self.atlas, self.rows, self.cols, np.random.default_rng())
        else:
            self.trans.resize(self.rows, self.cols)
        self._ramp_noise = np.random.default_rng().random((self.rows, self.cols),
                                                          dtype=np.float32)
        buf_w, buf_h = self.cols * cw, self.rows * ch
        self.render_surf = self.pygame.Surface((buf_w, buf_h))
        self.buf_size = (buf_w, buf_h)

    def init_audio(self) -> None:
        self.source = make_source(self.args.audio, target=self.args.target,
                                  device=self.args.device, channels=self.args.channels)
        # Verify before starting. Falling back to a microphone without saying so
        # would mean the visuals follow the room instead of the mix.
        verify = getattr(self.source, "verify", None)
        if verify is not None:
            problem = verify()
            if problem:
                print(f"[audio] {problem}", file=sys.stderr)
                print("[audio] run with --list-audio to see valid sources",
                      file=sys.stderr)
                raise SystemExit(2)
        if hasattr(self.source, "is_monitor") and not self.source.is_monitor:
            print(f"[audio] WARNING: {getattr(self.source, 'target', '?')} is not a "
                  f"monitor source -- this is probably a microphone, not the mix.",
                  file=sys.stderr)
        self.source.start()
        self.analyzer = Analyzer(self.source, sensitivity=self.args.sensitivity,
                                 bpm_range=self.args.bpm_range)
        self.analyzer.start()

    def init_camera(self) -> None:
        self.camera = None
        if self.args.no_camera:
            return
        cam = Camera(index=self.args.camera, width=self.args.cam_width,
                     height=self.args.cam_height)
        if cam.start():
            self.camera = cam
        else:
            print(f"[camera] unavailable: {cam.error} -- camera scenes will use "
                  f"their fallback pattern", file=sys.stderr)

    def init_scenes(self) -> None:
        cfg = self.config
        self.ctx = Context(
            atlas=self.atlas, camera=self.camera, rng=np.random.default_rng(),
            videos=(cfg.videos if cfg else []),
            messages=(cfg.messages if cfg else []),
        )
        classes = SCENE_CLASSES
        if cfg and cfg.enabled_scenes:
            picked = [SCENES_BY_NAME[n] for n in cfg.enabled_scenes if n in SCENES_BY_NAME]
            unknown = [n for n in cfg.enabled_scenes if n not in SCENES_BY_NAME]
            if unknown:
                print(f"[config] unknown scene(s): {', '.join(unknown)}", file=sys.stderr)
            if picked:
                classes = picked
        # Drop scenes that cannot work in this session, so the number keys stay
        # dense and nothing in the rotation is a dead screen.
        usable = [c for c in classes if c.available(self.ctx)]
        skipped = [c.name for c in classes if c not in usable]
        if skipped:
            print(f"[aux] not available, skipped: {', '.join(skipped)}", file=sys.stderr)
        self.scenes = [cls(self.ctx, self.rows, self.cols) for cls in (usable or classes)]
        self.scenes += self._build_text_scenes(cfg.text_scenes if cfg else {})
        self.section_cfg = cfg.sections if cfg else {}
        start = 0
        if self.args.scene:
            for i, s in enumerate(self.scenes):
                if s.name.startswith(self.args.scene):
                    start = i
                    break
        self.scene_i = start
        fxc = FXConfig(enabled=not self.args.no_fx)
        for k, v in (self.config.fx if self.config else {}).items():
            if k != "enabled" and hasattr(fxc, k):
                setattr(fxc, k, float(v))
        self.fx = PostFX(fxc)
        self.menu = Menu(self)

    # -- helpers ---------------------------------------------------------
    @property
    def hud_mode(self) -> str:
        return HUD_MODES[self.hud_i]

    @property
    def scene(self):
        if self.mixer_on:
            return self.scenes[self.deck[self.active_deck]]
        return self.scenes[self.scene_i]

    @property
    def lut(self) -> np.ndarray:
        """The LUT on screen this frame, part-way through a blend if one is
        running."""
        return self._lut_cur if self._lut_cur is not None else self._target_lut()

    def _target_lut(self) -> np.ndarray:
        base = palette.get(palette.PALETTE_NAMES[self.palette_i])
        if self.hue:
            base = palette.hue_shift(base, self.hue)
        if self.brightness != 1.0:
            base = np.clip(base.astype(np.float32) * self.brightness, 0, 255).astype(np.uint8)
        return base

    @property
    def ramp(self) -> np.ndarray:
        return self.atlas.ramp(RAMP_NAMES[self.ramp_i])

    @property
    def active_deck(self) -> int:
        return 0 if self.mix < 0.5 else 1

    def mix_bar(self, width: int = 9) -> str:
        pos = int(round(self.mix * (width - 1)))
        return "".join("|" if i == pos else "-" for i in range(width))

    def toggle_mixer(self) -> None:
        self.mixer_on = not self.mixer_on
        if self.mixer_on:
            # Deck A takes over from whatever was showing, so nothing jumps.
            self.deck[0] = self.scene_i
            self.deck[1] = (self.scene_i + 1) % len(self.scenes)
            self.mix = 0.0
            self._mix_prog = None
            self.prev_scene = None
            self.trans_prog = None
        else:
            self.scene_i = self.deck[self.active_deck]
        self.notify(f"mixer {'on' if self.mixer_on else 'off'}")

    def cycle_deck(self, deck: int, delta: int) -> None:
        n = len(self.scenes)
        i = self.deck[deck]
        for _ in range(n):
            i = (i + delta) % n
            if self._usable(self.scenes[i]):
                break
        self.deck[deck] = i
        self.notify(f"deck {'AB'[deck]}: {self.scenes[i].name}")

    def _mix_begin(self, toward: int, style: str) -> None:
        """Set up the transition the crossfader drives, but only when the fader
        is at an end. Mid-way, the one already running carries on."""
        if 0.001 < self.mix < 0.999:
            return
        self._mix_toward = toward
        self.trans.begin(style)

    def nudge_mix(self, delta: float) -> None:
        self._mix_prog = None                   # a manual move cancels any fade
        f = self.analyzer.get()
        self._mix_begin(1 if delta > 0 else 0, self._style_for(f.section))
        self.mix = float(np.clip(self.mix + delta, 0.0, 1.0))

    def start_crossfade(self, to_deck: int, style: str | None = None) -> None:
        """Ride the crossfader over to a deck, taking as long as the transition
        style does (one bar for most)."""
        f = self.analyzer.get()
        style = style or self._style_for(f.section)
        self._mix_begin(to_deck, style)
        self._mix_from = self.mix
        self._mix_to = float(to_deck)
        self._mix_prog = Progress(self.trans.style, f)

    def _advance_mix(self, dt: float, f: Features) -> None:
        if self._mix_prog is None:
            return
        k = self._mix_prog.advance(dt, f)
        self.mix = self._mix_from + (self._mix_to - self._mix_from) * k
        if self._mix_prog.done:
            self.mix = self._mix_to
            self._mix_prog = None

    def _style_for(self, section: str, drop: bool = False) -> str:
        """Which transition to use now. A drop has its own; otherwise a fixed
        choice wins, then the section's own, then the built-in default."""
        if drop:
            return self.trans_drop
        if self.trans_style != "auto":
            return self.trans_style
        s = (self.section_cfg.get(section) or {}).get("transition")
        return s if s in STYLES else SECTION_DEFAULTS.get(section, "dissolve")

    def cycle_transition(self, delta: int) -> None:
        i = TRANS_CHOICES.index(self.trans_style) if self.trans_style in TRANS_CHOICES else 0
        self.trans_style = TRANS_CHOICES[(i + delta) % len(TRANS_CHOICES)]
        self.notify(f"transition: {self.trans_style}")

    def rec_status(self) -> str:
        r = self.recorder
        if r is None or not r.active:
            return "off"
        drop = f" -{r.dropped}" if r.dropped else ""
        return f"REC {int(r.elapsed // 60):d}:{int(r.elapsed % 60):02d}{drop}"

    def toggle_recording(self) -> None:
        if self.recorder is not None and self.recorder.active:
            path = self.recorder.stop()
            if self.recorder.finishing:
                # Windows: video and audio are being muxed on a thread.
                self._finishing.append(self.recorder)
                self.notify("saving recording...")
                print(f"[aux] finishing {os.path.basename(path or '')} in the background"
                      f"  ({self.recorder.frames} frames, {self.recorder.dropped} dropped)")
            elif self.recorder.error:
                self.notify(f"rec error: {self.recorder.error}"[:60])
                print(f"[aux] recording failed: {self.recorder.error}", file=sys.stderr)
            else:
                self.notify(f"saved {os.path.basename(path or '')}")
                print(f"[aux] recording saved to {path}"
                      f"  ({self.recorder.frames} frames, {self.recorder.dropped} dropped)")
            self.recorder = None
            return
        w, h = self.buf_size
        self.recorder = Recorder(
            w, h, fps=self.args.rec_fps,
            audio_target=getattr(self.source, "target", None),
            out_dir=self.args.rec_dir, scale=self.args.rec_scale,
            audio_source=self.source,
        )
        if self.recorder.start():
            self.notify("recording")
            print(f"[aux] recording to {self.recorder.path}")
            if self.recorder.mux is not None and self.recorder.mux.warning:
                print(f"[aux] WARNING: {self.recorder.mux.warning}", file=sys.stderr)
        else:
            self.notify(f"rec failed: {self.recorder.error}"[:60])
            print(f"[aux] {self.recorder.error}", file=sys.stderr)
            self.recorder = None

    def _check_finished_recordings(self) -> None:
        for rec in [r for r in self._finishing if not r.finishing]:
            self._finishing.remove(rec)
            self._report_saved(rec)

    def _report_saved(self, rec: Recorder) -> None:
        mux = rec.mux
        if mux is not None and mux.error:
            self.notify(f"rec error: {mux.error}"[:60], seconds=6.0)
            print(f"[aux] recording failed: {mux.error}", file=sys.stderr)
            return
        if mux is not None and mux.warning:
            print(f"[aux] WARNING: {mux.warning}", file=sys.stderr)
        self.notify(f"saved {os.path.basename(rec.path or '')}")
        print(f"[aux] recording saved to {rec.path}")

    def notify(self, msg: str, seconds: float = 1.6) -> None:
        self.status_msg = msg
        self.status_until = time.monotonic() + seconds

    def set_scene(self, i: int, fade: bool = True, announce: bool = True,
                  style: str | None = None) -> None:
        i %= len(self.scenes)
        if self.mixer_on:
            # With the mixer up, "the scene" means whichever deck is audible.
            self.deck[self.active_deck] = i
            self._last_switch = time.monotonic()
            if announce:
                self.notify(f"deck {'AB'[self.active_deck]}: {self.scenes[i].name}")
            return
        if i == self.scene_i:
            return
        f = self.analyzer.get()
        style = style or self._style_for(f.section)
        if fade and style != "cut":
            self.prev_scene = self.scene
            self.trans.begin(style)
            self.trans_prog = Progress(style, f)
        else:
            self.prev_scene = None
            self.trans_prog = None
        self.scene_i = i
        self._last_switch = time.monotonic()
        if announce:
            self.notify(f"scene: {self.scene.name}")

    def next_scene(self, delta: int = 1) -> None:
        self.set_scene(self.scene_i + delta)

    def _auto_switch(self, f: Features) -> None:
        if not self.auto or self.trans_prog is not None or self._mix_prog is not None:
            return
        now = time.monotonic()
        if f.bpm_confidence > 0.25 and f.bpm > 0:
            phrase = f.beat_count // 16
            if phrase != self._last_phrase and phrase % self.args.switch_phrases == 0:
                self._last_phrase = phrase
                if now - self._last_switch > 8.0:
                    self._pick_next(self._section_pool(f.section))
            self._last_phrase = phrase
        elif now - self._last_switch > self.args.switch_seconds:
            self._pick_next(self._section_pool(f.section))

    def _usable(self, scene) -> bool:
        if scene.wants_camera and (self.camera is None or not self.camera.available):
            return False
        return True

    def _pick_next(self, pool: list[int] | None = None, announce: bool = False,
                   style: str | None = None) -> None:
        """Move on, skipping camera scenes when there's no camera. `pool`
        restricts the choice to the scenes this section prefers."""
        if self.mixer_on:
            # Cue the next scene on the idle deck, then ride the fader across.
            target = 1 - self.active_deck
            options = [i for i in (pool or range(len(self.scenes)))
                       if self._usable(self.scenes[i]) and i != self.deck[self.active_deck]]
            if not options:
                options = [i for i in range(len(self.scenes))
                           if self._usable(self.scenes[i]) and i != self.deck[self.active_deck]]
            if options:
                self.deck[target] = int(self.ctx.rng.choice(options))
                self.start_crossfade(target, style)
                self._last_switch = time.monotonic()
            return
        if pool:
            choices = [i for i in pool if i != self.scene_i and self._usable(self.scenes[i])]
            if choices:
                self.set_scene(int(self.ctx.rng.choice(choices)), announce=announce,
                               style=style)
                return
        for step in range(1, len(self.scenes) + 1):
            i = (self.scene_i + step) % len(self.scenes)
            if self._usable(self.scenes[i]):
                self.set_scene(i, announce=announce, style=style)
                return

    def _section_pool(self, section: str) -> list[int]:
        names = (self.section_cfg.get(section) or {}).get("scenes") or []
        by_name = {s.name: i for i, s in enumerate(self.scenes)}
        return [by_name[n] for n in names if n in by_name]

    def _apply_section(self, f: Features) -> None:
        """React to the music's structure: restyle on a section change, and cut
        to a new scene the moment a drop lands."""
        changed = f.section != self._last_section
        if not changed and not f.drop_event:
            return
        self._last_section = f.section
        look = self.section_cfg.get(f.section) or {}
        if changed:
            # The music moved on, so the look follows over one bar.
            self._next_look_dur = (4 * 60.0 / f.bpm) if f.bpm > 0 else 1.5
            pal = look.get("palette")
            if pal in palette.PALETTE_NAMES:
                self.palette_i = palette.PALETTE_NAMES.index(pal)
            ramp = look.get("ramp")
            if ramp in RAMP_NAMES:
                self.ramp_i = RAMP_NAMES.index(ramp)
            bri = look.get("brightness")
            if bri is not None:
                self.brightness = float(np.clip(float(bri), 0.2, 3.0))
        # A drop is the one moment worth cutting on, regardless of the phrase clock.
        if f.drop_event and self.auto:
            self._pick_next(self._section_pool(f.section),
                            style=self._style_for(f.section, drop=True))
            self._last_switch = time.monotonic()

    def _update_look(self, dt: float) -> None:
        """Blend palette and ramp changes in, whoever made them: a key, the
        menu, a preset or a section change."""
        target = self._target_lut()
        key = (self.palette_i, self.hue)
        if self._lut_cur is None:
            self._lut_key, self._lut_cur = key, target
            return
        changed = key != self._lut_key or self.ramp_i != self._ramp_shown
        if changed:
            if key != self._lut_key:
                self._lut_from = self._lut_cur.copy()
                self._lut_key = key
            if self.ramp_i != self._ramp_shown:
                self._ramp_from = self._ramp_shown
                self._ramp_shown = self.ramp_i
            self._look_t = 0.0
            self._look_dur = self._next_look_dur or LOOK_BLEND
        self._next_look_dur = None

        if self._lut_from is None and self._ramp_from is None:
            self._lut_cur = target
            return
        self._look_t += dt
        k = min(1.0, self._look_t / self._look_dur)
        self._look_k = k * k * (3.0 - 2.0 * k)
        if self._lut_from is not None:
            self._lut_cur = fastops.blend(self._lut_from, target, self._look_k)
        else:
            self._lut_cur = target
        if k >= 1.0:
            self._lut_from = None
            self._ramp_from = None

    # -- rendering -------------------------------------------------------
    def _render_scene(self, scene, canvas: Canvas, dt: float, f: Features):
        """Run a scene and resolve it to a (glyph idx, fg) grid."""
        canvas.clear()
        canvas.active_lut = self.lut
        scene.update(dt, f, canvas)
        ramp_from = keep = None
        if self._ramp_from is not None:
            ramp_from = self.atlas.ramp(RAMP_NAMES[self._ramp_from])
            keep = self._ramp_noise >= self._look_k
        return canvas.resolve(self.ramp, self.lut, gamma=self.gamma,
                              ramp_from=ramp_from, keep=keep)

    def _draw_ui_layer(self, frame: np.ndarray, f: Features) -> np.ndarray:
        """Composite HUD and menu over an already-blended frame."""
        self.canvas_ui.clear()
        self.draw_hud(self.canvas_ui, f)
        self.menu.draw(self.canvas_ui)
        if not (self.canvas_ui.ov_idx >= 0).any():
            return frame
        rect = self.menu.last_rect
        if rect is not None:
            cw, ch = self.atlas.pixel_size
            y, x, h, w = rect
            frame = frame.copy()
            frame[y * ch:(y + h) * ch, x * cw:(x + w) * cw] = (
                frame[y * ch:(y + h) * ch, x * cw:(x + w) * cw] * 0.12
            ).astype(np.uint8)
        idx, fg = self.canvas_ui.resolve(self.ramp, self.lut, gamma=self.gamma)
        return np.maximum(frame, self.atlas.compose(idx, fg))

    def _render_mixed(self, dt: float, f: Features) -> np.ndarray:
        self._advance_mix(dt, f)
        a, b = (self.scenes[d] for d in self.deck)
        if self.mix <= 0.001:
            return self.atlas.compose(*self._render_scene(a, self.canvas, dt, f))
        if self.mix >= 0.999:
            return self.atlas.compose(*self._render_scene(b, self.canvas_b, dt, f))
        ga = self._render_scene(a, self.canvas, dt, f)
        gb = self._render_scene(b, self.canvas_b, dt, f)
        if self._mix_toward == 1:
            return self.trans.render(self.mix, ga, gb, self.lut, f)
        return self.trans.render(1.0 - self.mix, gb, ga, self.lut, f)

    def _render_single(self, dt: float, f: Features) -> np.ndarray:
        new = self._render_scene(self.scene, self.canvas, dt, f)
        if self.trans_prog is None or self.prev_scene is None:
            return self.atlas.compose(*new)
        t = self.trans_prog.advance(dt, f)
        old = self._render_scene(self.prev_scene, self.canvas_b, dt, f)
        frame = self.trans.render(t, old, new, self.lut, f)
        if self.trans_prog.done:
            self.trans_prog = None
            self.prev_scene = None
        return frame

    def _hud_lines(self, f: Features) -> list[str]:
        fps = (len(self._fps_hist) / sum(self._fps_hist)) if self._fps_hist else 0.0
        bpm = f"{f.bpm:5.1f}" if f.bpm > 0 else "  -- "
        conf = int(f.bpm_confidence * 100)
        mode = getattr(self.scene, "mode", "")
        sec = f.section
        src = self.source.name
        if getattr(self.source, "endpoint", None):
            src += f"<{self.source.label}>"
        state = getattr(self.source, "state", "live")
        if state == "reconnecting":
            src += " RECONNECTING"
        elif state == "waiting":
            src += " (no signal, retrying)"
        elif self.source.error:
            src += " ERR"
        elif f.silent:
            src += " (silent)"
        if hasattr(self.source, "is_monitor") and not self.source.is_monitor:
            src += " !MIC?"
        cam = "on" if (self.camera and self.camera.available) else "off"
        return [
            f"aux  {self.cols}x{self.rows}  {fps:4.1f}fps  audio:{src}  cam:{cam}",
            f"scene:{self.scene.name}{('/' + mode) if mode else ''}  "
            f"pal:{palette.PALETTE_NAMES[self.palette_i]}  "
            f"ramp:{RAMP_NAMES[self.ramp_i]}  bri:{self.brightness:.1f}  "
            f"auto:{'on' if self.auto else 'off'}  "
            f"trans:{self.trans_style}"
            + (f"({self._style_for(sec)})" if self.trans_style == "auto" else ""),
            f"bpm:{bpm} ({conf:3d}%)  beat:{f.beat_count % 16:2d}/16  "
            f"rms:{f.rms:4.2f}  bass:{f.bass:4.2f}  high:{f.high:4.2f}",
            f"vibe:{sec:<7} tension:{'|' * int(f.tension * 12):<12} "
            f"{'DROP' if f.since_drop < 2.0 else ''}",
        ] + ([
            f"A:{self.scenes[self.deck[0]].name:<10}{self.mix_bar()}"
            f"  B:{self.scenes[self.deck[1]].name:<10}"
            + (f"  {self.rec_status()}" if self.rec_status() != "off" else "")
        ] if self.mixer_on else (
            [self.rec_status()] if self.rec_status() != "off" else []
        ))

    def draw_hud(self, canvas: Canvas, f: Features) -> None:
        """`off` draws nothing at all -- that is the mode to project."""
        mode = self.hud_mode
        if mode == "off":
            return
        if mode == "full":
            for i, line in enumerate(self._hud_lines(f)):
                canvas.text(i, 1, line[: self.cols - 2], (150, 220, 255))
        if self.status_msg and time.monotonic() < self.status_until:
            canvas.text(self.rows - 2, 0, self.status_msg, (255, 235, 140), center=True)

    # -- input -----------------------------------------------------------
    def handle_key(self, key, mods) -> None:
        pygame = self.pygame
        K = pygame

        # The menu takes precedence while open, so Esc backs out of it rather
        # than quitting the app.
        if self.menu.handle_key(key, mods, pygame):
            return

        if key in (K.K_ESCAPE, K.K_q):
            self.running = False
        elif K.K_1 <= key <= K.K_9:
            i = key - K.K_1
            if i < len(self.scenes):
                if self.mixer_on and (mods & K.KMOD_SHIFT):
                    self.deck[1 - self.active_deck] = i
                    self.notify(f"cued {self.scenes[i].name} on "
                                f"deck {'AB'[1 - self.active_deck]}")
                else:
                    self.set_scene(i)
        elif key in (K.K_RIGHT, K.K_n):
            self.next_scene(1)
        elif key in (K.K_LEFT, K.K_p):
            self.next_scene(-1)
        elif key == K.K_SPACE:
            self.auto = not self.auto
            self.notify(f"auto-switch {'on' if self.auto else 'off'}")
        elif key == K.K_m:
            fn = getattr(self.scene, "cycle_mode", None)
            if fn:
                fn(-1 if mods & K.KMOD_SHIFT else 1)
                self.notify(f"mode: {getattr(self.scene, 'mode', '?')}")
            else:
                self.notify("scene has no modes")
        elif key == K.K_RIGHTBRACKET:
            self.palette_i = (self.palette_i + 1) % len(palette.PALETTE_NAMES)
            self.notify(f"palette: {palette.PALETTE_NAMES[self.palette_i]}")
        elif key == K.K_LEFTBRACKET:
            self.palette_i = (self.palette_i - 1) % len(palette.PALETTE_NAMES)
            self.notify(f"palette: {palette.PALETTE_NAMES[self.palette_i]}")
        elif key == K.K_PERIOD:
            self.ramp_i = (self.ramp_i + 1) % len(RAMP_NAMES)
            self.notify(f"ramp: {RAMP_NAMES[self.ramp_i]}")
        elif key == K.K_COMMA:
            self.ramp_i = (self.ramp_i - 1) % len(RAMP_NAMES)
            self.notify(f"ramp: {RAMP_NAMES[self.ramp_i]}")
        elif key == K.K_h:
            self.hud_i = (self.hud_i + 1) % len(HUD_MODES)
            if self.hud_mode != "off":
                self.notify(f"hud: {self.hud_mode}")
        elif key == K.K_w:
            self.save_preset()
        elif key == K.K_v:
            sc = self.scene
            player = getattr(sc, "player", None)
            if player is not None:
                player.next_clip(-1 if mods & K.KMOD_SHIFT else 1)
                import os as _os
                self.notify(f"clip: {_os.path.basename(player.current or '?')[:28]}")
            else:
                self.notify("no video scene active")
        elif key == K.K_x:
            self.fx.cfg.enabled = not self.fx.cfg.enabled
            self.fx.reset()
            self.notify(f"post-fx {'on' if self.fx.cfg.enabled else 'off'}")
        elif key == K.K_t:
            self.fx.cfg.trails = 0.0 if self.fx.cfg.trails > 0 else 0.60
            self.notify(f"trails {'on' if self.fx.cfg.trails else 'off'}")
        elif key == K.K_k:
            self.cycle_transition(-1 if mods & K.KMOD_SHIFT else 1)
        elif key == K.K_z:
            # Toggle back to whatever the preset asked for, or a sane default.
            name = "punch" if mods & K.KMOD_SHIFT else "zoom"
            cur = getattr(self.fx.cfg, name)
            if cur > 0:
                self._fx_saved[name] = cur
            setattr(self.fx.cfg, name,
                    0.0 if cur > 0 else self._fx_saved.get(name, FX_DEFAULTS[name]))
            self.notify(f"{'kick punch' if name == 'punch' else 'feedback zoom'} "
                        f"{'on' if getattr(self.fx.cfg, name) else 'off'}")
        elif key == K.K_c:
            self.toggle_camera()
        elif key == K.K_f:
            self.fullscreen = not self.fullscreen
            self._set_mode()
            self._layout()
            self._resize_scenes()
            self.fx.reset()
        elif key in (K.K_MINUS, K.K_KP_MINUS):
            self.args.cols = max(40, int(self.args.cols * 0.85))
            self._relayout()
        elif key in (K.K_EQUALS, K.K_PLUS, K.K_KP_PLUS):
            self.args.cols = min(400, int(self.args.cols / 0.85))
            self._relayout()
        elif key == K.K_b:
            step = -0.1 if mods & K.KMOD_SHIFT else 0.1
            self.brightness = float(np.clip(self.brightness + step, 0.2, 3.0))
            self.notify(f"brightness {self.brightness:.2f}")
        elif key == K.K_g:
            self.gamma = 1.0 if self.gamma != 1.0 else 0.7
            self.notify(f"gamma {self.gamma:.2f}")
        elif key == K.K_u:
            if mods & K.KMOD_SHIFT:
                self.hue = 0.0
                self.notify("hue reset")
            else:
                self.hue = (self.hue + 0.08) % 1.0
                self.notify(f"hue {self.hue:.2f}")
        elif key == K.K_r:
            self.toggle_recording()
        elif key == K.K_0:
            self.toggle_mixer()
        elif key == K.K_SEMICOLON:
            self.nudge_mix(-0.12)
        elif key == K.K_QUOTE:
            self.nudge_mix(0.12)
        elif key == K.K_BACKSLASH:
            if self.mixer_on:
                self._mix_prog = None
                self.mix = 0.0 if self.mix >= 0.5 else 1.0
                self.notify(f"cut to deck {'AB'[self.active_deck]}")
        elif key == K.K_SLASH:
            if self.mixer_on:
                self.start_crossfade(1 - self.active_deck)
                self.notify(f"crossfading ({self.trans.style})")
        elif key == K.K_s:
            step = -0.1 if mods & K.KMOD_SHIFT else 0.1
            self.analyzer.sensitivity = float(np.clip(self.analyzer.sensitivity + step, 0.3, 3.0))
            self.notify(f"sensitivity {self.analyzer.sensitivity:.2f}")

    def _build_text_scenes(self, entries: dict) -> list:
        """Instantiate the user-defined text scenes from a preset."""
        out = []
        for name, message in entries.items():
            try:
                out.append(TextScene(self.ctx, self.rows, self.cols,
                                     label=str(name), message=str(message)))
            except Exception as exc:
                print(f"[config] bad text scene {name!r}: {exc}", file=sys.stderr)
        return out

    def add_text_scene(self, message: str) -> str:
        """Create a text scene live and switch to it. Returns its name."""
        message = (message or "").strip()
        if not message:
            return ""
        name = slug(message, {sc.name for sc in self.scenes})
        scene = TextScene(self.ctx, self.rows, self.cols, label=name, message=message)
        self.scenes.append(scene)
        self.set_scene(len(self.scenes) - 1)
        return name

    def apply_config(self, cfg: Config) -> None:
        """Apply a preset to the running session, without a restart."""
        self.config = cfg

        pal = cfg.get("look.palette")
        if pal in palette.PALETTE_NAMES:
            self.palette_i = palette.PALETTE_NAMES.index(pal)
        ramp = cfg.get("look.ramp")
        if ramp in RAMP_NAMES:
            self.ramp_i = RAMP_NAMES.index(ramp)
        hud = cfg.get("look.hud")
        if hud in HUD_MODES:
            self.hud_i = HUD_MODES.index(hud)

        for key, attr in (("display.brightness", "brightness"), ("display.gamma", "gamma")):
            val = cfg.get(key)
            if val is not None:
                setattr(self, attr, float(val))
        sens = cfg.get("audio.sensitivity")
        if sens is not None:
            self.analyzer.sensitivity = float(sens)
        rng = cfg.get("audio.bpm_range")
        if rng is not None:
            try:
                self.analyzer.fold_lo, self.analyzer.fold_hi = parse_bpm_range(rng)
            except ValueError as exc:
                print(f"[config] {exc}", file=sys.stderr)

        fx_on = cfg.get("look.fx.enabled")
        if fx_on is not None:
            self.fx.cfg.enabled = bool(fx_on)
        for k, v in cfg.fx.items():
            if k != "enabled" and hasattr(self.fx.cfg, k):
                setattr(self.fx.cfg, k, float(v))
        self.fx.reset()

        auto = cfg.get("scenes.auto")
        if auto is not None:
            self.auto = bool(auto)
        for key, dest in (("scenes.switch_phrases", "switch_phrases"),
                          ("scenes.switch_seconds", "switch_seconds")):
            val = cfg.get(key)
            if val is not None:
                setattr(self.args, dest, val)

        self.ctx.videos = cfg.videos
        self.ctx.messages = cfg.messages
        self.section_cfg = cfg.sections
        self._last_section = ""

        # Rebuild the rotation. Scene objects hold grid-sized state, so they are
        # recreated rather than reconfigured.
        classes = SCENE_CLASSES
        names = cfg.enabled_scenes
        if names:
            picked = [SCENES_BY_NAME[n] for n in names if n in SCENES_BY_NAME]
            if picked:
                classes = picked
        usable = [c for c in classes if c.available(self.ctx)] or classes
        current = self.scene.name
        self.scenes = [c(self.ctx, self.rows, self.cols) for c in usable]
        self.scenes += self._build_text_scenes(cfg.text_scenes)
        self.scene_i = next((i for i, sc in enumerate(self.scenes) if sc.name == current), 0)
        self.prev_scene = None
        self.trans_prog = None
        self._mix_prog = None

        style = cfg.get("transitions.style")
        if style in TRANS_CHOICES:
            self.trans_style = style
        drop = cfg.get("transitions.drop")
        if drop in STYLES:
            self.trans_drop = drop

        by_name = {sc.name: i for i, sc in enumerate(self.scenes)}
        mx = cfg.get("mixer.enabled")
        if mx is not None:
            self.mixer_on = bool(mx)
        for slot, key in ((0, "mixer.deck_a"), (1, "mixer.deck_b")):
            nm = cfg.get(key)
            if nm in by_name:
                self.deck[slot] = by_name[nm]
        self.deck = [min(d, len(self.scenes) - 1) for d in self.deck]
        for key, dest in (("recording.fps", "rec_fps"), ("recording.scale", "rec_scale"),
                          ("recording.dir", "rec_dir")):
            val = cfg.get(key)
            if val not in (None, ""):
                setattr(self.args, dest, val)

        cols = cfg.get("display.cols")
        if cols is not None and int(cols) != self.args.cols:
            self.args.cols = int(cols)
            self._relayout()

    def current_preset(self) -> dict:
        """Everything needed to reproduce what is on screen right now."""
        fx = self.fx.cfg
        data = {
            "display": {
                "cols": int(self.args.cols), "cell": int(self.args.cell),
                "fullscreen": bool(self.fullscreen), "display": int(self.args.display),
                "fps": int(self.args.fps), "brightness": round(float(self.brightness), 3),
                "gamma": round(float(self.gamma), 3),
            },
            "look": {
                "palette": palette.PALETTE_NAMES[self.palette_i],
                "ramp": RAMP_NAMES[self.ramp_i],
                "hud": self.hud_mode,
                "fx": {
                    "enabled": bool(fx.enabled), "trails": round(fx.trails, 3),
                    "bloom": round(fx.bloom, 3), "scanlines": round(fx.scanlines, 3),
                    "chroma": round(fx.chroma, 3), "vignette": round(fx.vignette, 3),
                    "zoom": round(fx.zoom, 4), "spin": round(fx.spin, 3),
                    "punch": round(fx.punch, 3),
                },
            },
            "transitions": {"style": self.trans_style, "drop": self.trans_drop},
            "audio": {
                # `target` is a PulseAudio source name; other backends name
                # their device in `device`, so a Windows preset never hands
                # Linux a source that cannot exist there.
                "target": (str(getattr(self.source, "target", "") or "")
                           if self.source.name == "pulse" else ""),
                "device": str(self.args.device or ""),
                "sensitivity": round(float(self.analyzer.sensitivity), 3),
                "bpm_range": f"{self.analyzer.fold_lo:g}-{self.analyzer.fold_hi:g}",
            },
            "camera": {
                "enabled": bool(self.camera is not None), "index": int(self.args.camera),
            },
            "scenes": {
                "enabled": [s.name for s in self.scenes],
                "start": self.scene.name,
                "auto": bool(self.auto),
                "switch_phrases": int(self.args.switch_phrases),
                "switch_seconds": float(self.args.switch_seconds),
            },
            "content": {
                "videos": list(self.ctx.videos),
                "messages": list(self.ctx.messages),
            },
        }
        data["mixer"] = {
            "enabled": bool(self.mixer_on),
            "deck_a": self.scenes[self.deck[0]].name,
            "deck_b": self.scenes[self.deck[1]].name,
        }
        data["recording"] = {
            "fps": int(self.args.rec_fps),
            "scale": str(self.args.rec_scale or ""),
            "dir": str(self.args.rec_dir or ""),
        }
        texts = {sc.name: sc.message for sc in self.scenes if isinstance(sc, TextScene)}
        if texts:
            data["text"] = texts
            # Built-in scenes only; text scenes are restored from [text].
            data["scenes"]["enabled"] = [sc.name for sc in self.scenes
                                         if not isinstance(sc, TextScene)]
        if self.section_cfg:
            data["sections"] = self.section_cfg
        return data

    def save_preset(self, path: str | None = None) -> None:
        try:
            written = save_preset(path or self.preset_path, self.current_preset())
        except Exception as exc:
            self.notify(f"save failed: {exc}")
            return
        self.preset_path = written
        self.notify(f"saved {os.path.basename(written)}")
        print(f"[aux] preset saved to {written}")

    def _relayout(self) -> None:
        self._layout()
        self._resize_scenes()
        self.fx.reset()
        self.notify(f"grid {self.cols}x{self.rows}")

    def _resize_scenes(self) -> None:
        for s in self.scenes:
            s.resize(self.rows, self.cols)

    def toggle_camera(self) -> None:
        if self.camera and self.camera.available:
            self.camera.stop()
            self.camera = None
            self.ctx.camera = None
            self.notify("camera off")
            return
        cam = Camera(index=self.args.camera, width=self.args.cam_width,
                     height=self.args.cam_height)
        if cam.start():
            self.camera = cam
            self.ctx.camera = cam
            self.notify("camera on")
        else:
            self.notify(f"camera failed: {cam.error}")

    # -- main loop -------------------------------------------------------
    def run(self) -> int:
        pygame = self.pygame
        clock = pygame.time.Clock()
        last = time.monotonic()

        while self.running:
            for ev in pygame.event.get():
                if ev.type == pygame.QUIT:
                    self.running = False
                elif ev.type == pygame.KEYDOWN:
                    self.handle_key(ev.key, ev.mod)
                elif ev.type == pygame.VIDEORESIZE and not self.fullscreen:
                    self.win_w, self.win_h = ev.w, ev.h
                    self.args.width, self.args.height = ev.w, ev.h
                    self._relayout()

            self._check_finished_recordings()

            now = time.monotonic()
            dt = min(0.1, now - last)
            last = now
            self._fps_hist.append(max(dt, 1e-4))
            if len(self._fps_hist) > 60:
                self._fps_hist.pop(0)

            if self.source.error and not self._audio_error_shown:
                # The capture thread can die mid-set (controller unplugged).
                # Say so where the DJ is looking; the visuals keep running.
                self._audio_error_shown = True
                retrying = getattr(self.source, "state", "") == "reconnecting"
                if not retrying:
                    print(f"[audio] {self.source.error}", file=sys.stderr)
                self.notify(("AUDIO LOST, reconnecting..." if retrying else
                             f"AUDIO LOST: {self.source.error}")[:70], seconds=15.0)
            elif (getattr(self.source, "state", "") == "reconnecting"
                  and time.monotonic() > self.status_until):
                # Keep the message up for as long as the outage lasts, even
                # with the HUD in `min`.
                self.notify("AUDIO LOST, reconnecting...", seconds=2.0)
            elif self._audio_error_shown and not self.source.error:
                self._audio_error_shown = False
                self.notify(f"audio back: {getattr(self.source, 'label', '')}", seconds=4.0)

            f = self.analyzer.get()
            self._apply_section(f)
            self._auto_switch(f)
            self._update_look(dt)

            frame = (self._render_mixed(dt, f) if self.mixer_on
                     else self._render_single(dt, f))
            frame = self.fx.apply(frame, beat_pulse=f.beat_pulse, energy=f.energy)
            # HUD and menu go on after the post-FX, so they never ghost, glow
            # or jump with the kick.
            frame = self._draw_ui_layer(frame, f)
            if self.recorder is not None:
                self.recorder.offer(frame)

            pygame.surfarray.blit_array(self.render_surf, frame.swapaxes(0, 1))
            pygame.transform.scale(self.render_surf, (self.win_w, self.win_h), self.screen)
            pygame.display.flip()
            clock.tick(self.args.fps)

        self.shutdown()
        return 0

    def shutdown(self) -> None:
        if self.recorder is not None and self.recorder.active:
            path = self.recorder.stop()
            if self.recorder.finishing:
                self._finishing.append(self.recorder)
            else:
                print(f"[aux] recording saved to {path}")
        for rec in self._finishing:
            print(f"[aux] finishing {os.path.basename(rec.path or '')}...")
            rec.mux.wait()
            self._report_saved(rec)
        try:
            self.analyzer.stop()
            self.source.stop()
        except Exception:
            pass
        if self.camera:
            self.camera.stop()
        self.pygame.quit()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="aux",
        description="Audio-reactive ASCII visuals for DJ sets.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=KEYS_HELP,
    )
    a = p.add_argument
    a("--audio", default="auto",
      choices=["auto", "pulse", "wasapi", "sounddevice", "silent"],
      help="audio backend (default: auto = pulse on Linux, wasapi on Windows)")
    a("--target", default=None,
      help="source to record; defaults to the monitor of the default sink, "
           "i.e. exactly what the speakers are playing")
    a("--device", default=None,
      help="Windows: part of the name of the output whose loopback to record, "
           "e.g. \"Kontrol S3\" (default: the Windows default output). "
           "sounddevice: input index or name")
    a("--channels", type=channels_arg, default=None, metavar="A,B",
      help="Windows: 1-based channels of that output to analyse (default 1,2, the "
           "master on a Kontrol S3; 3,4 is the headphone cue)")
    a("--sensitivity", type=float, default=1.0, help="audio reactivity gain (default 1.0)")
    a("--bpm-range", default=None, metavar="LO-HI",
      help=f"one-octave range the tempo is reported in (default "
           f"{FOLD_LO:g}-{FOLD_HI:g}; e.g. 95-190 for drum & bass)")

    a("--camera", type=int, default=0, help="camera index (default 0)")
    a("--no-camera", action="store_true", help="never open a camera")
    a("--cam-width", type=int, default=640)
    a("--cam-height", type=int, default=480)

    a("--cols", type=int, default=160, help="grid width in characters (default 160)")
    a("--cell", type=int, default=16, help="glyph cell height in pixels (default 16)")
    a("--font", default=None, help="path to a monospace font file")
    a("--bold", action="store_true", help="render glyphs bold (brighter on a TV)")
    a("--gamma", type=float, default=1.0, help="intensity gamma (default 1.0)")
    a("--brightness", type=float, default=1.0,
      help="output brightness multiplier; raise it for a dim TV (default 1.0)")

    a("--width", type=int, default=1280)
    a("--height", type=int, default=720)
    a("--fullscreen", "-f", action="store_true")
    a("--display", type=int, default=0,
      help="monitor index for fullscreen (see --list-displays)")
    a("--position", default=None, help="windowed position as X,Y")
    a("--fps", type=int, default=30 if sys.platform == "win32" else 60,
      help="frame-rate cap (default 60; 30 on Windows, to leave the CPU to the "
           "DJ software)")

    a("--scene", default=None, help="starting scene name")
    a("--palette", default="synthwave", help="starting palette")
    a("--ramp", default="classic", help="starting density ramp")
    a("--no-auto", action="store_true", help="disable automatic scene switching")
    a("--switch-phrases", type=int, default=2, help="phrases (16 beats) between switches")
    a("--switch-seconds", type=float, default=25.0, help="fallback switch interval")
    a("--mixer", action="store_true",
      help="start with the two-deck scene mixer enabled")
    a("--record", action="store_true", help="start recording immediately")
    a("--rec-fps", type=int, default=30, help="recording frame rate (default 30)")
    a("--rec-dir", default=None, help="where recordings go (default ~/Videos/aux)")
    a("--rec-scale", default=None, metavar="WxH",
      help="scale recordings, e.g. 1280x720, to keep the encoder light")
    a("--no-fx", action="store_true", help="disable post-processing")
    a("--hud", default="min", choices=["off", "min", "full"],
      help="off = nothing drawn over the visuals; min = brief messages when you "
           "press a key; full = the diagnostic overlay (default: min)")
    a("--clean", action="store_true", help="shorthand for --hud off")

    a("--config", "-c", default=None, metavar="FILE|NAME",
      help=f"load a preset (a path, or a name in {USER_CONFIG_DIR} or presets/)")
    a("--save-config", default=None, metavar="FILE",
      help=f"where the `w` key writes the preset (default: live.toml in "
           f"{USER_CONFIG_DIR})")
    a("--list-presets", action="store_true", help="list available presets and exit")

    a("--probe", nargs="?", type=float, const=20.0, default=None,
      metavar="SECONDS",
      help="no window: print live audio features in the terminal, to check "
           "that capture and beat detection work (default 20s)")
    a("--list-audio", action="store_true", help="list audio sources and exit")
    a("--list-cameras", action="store_true", help="list working cameras and exit")
    a("--list-displays", action="store_true",
      help="list displays with their index, resolution and position, and exit")
    a("--list-scenes", action="store_true", help="list scenes, palettes, ramps and exit")
    return p


KEYS_HELP = r"""
live controls:
  1-9            select a scene          n / p, arrows   next / previous scene
  space          auto-switching on/off   m / M           cycle a scene's modes
  [ / ]          palette                 , / .           density ramp
  b / B          brighter / dimmer       g               gamma toggle
  u / U          hue shift / reset       s / S           audio sensitivity
  c              camera on/off           v / V           next / prev video clip
  x / t          post-fx / trails        - / =           grid resolution
  k / K          transition style        z / Z           feedback zoom / kick punch
  h              HUD: min, full, off     f               fullscreen
  tab            preset / look menu      w               quick-save preset
  r              record on/off           q, esc          quit

scene mixer (two decks and a crossfader):
  0              mixer on/off            ; / '           crossfader toward A / B
  \              hard cut to other deck  /               transition to other deck
  shift+1-9      cue a scene on the idle deck
"""


def channels_arg(spec: str) -> tuple[int, int]:
    try:
        return parse_channels(spec)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc))


def list_audio_windows() -> None:
    try:
        loopbacks, default = list_wasapi_loopbacks()
    except ImportError:
        print("PyAudioWPatch is not installed (pip install -r requirements.txt)")
        return
    print("WASAPI outputs (aux records their loopback: what the device plays):")
    for d in loopbacks:
        name = d["name"].removesuffix(" [Loopback]")
        mark = "  <- default output, recorded without --device" if name == default else ""
        print(f"  {name:<44} {int(d['maxInputChannels'])} ch  "
              f"{float(d['defaultSampleRate']):.0f} Hz{mark}")
    print("choose one with --device \"<part of the name>\"; channels with --channels 1,2")


def run_probe(args) -> int:
    """Terminal-only meter. Verifies capture, levels and beat tracking without
    involving the display at all -- the first thing to run when something looks
    wrong, and the quickest way to confirm it is hearing the mix."""
    import time

    source = make_source(args.audio, target=args.target, device=args.device,
                         channels=args.channels)
    verify = getattr(source, "verify", None)
    if verify is not None:
        problem = verify()
        if problem:
            print(f"[audio] {problem}", file=sys.stderr)
            return 2
    endpoint = getattr(source, "endpoint", None)
    if endpoint:
        print(f"listening to: {endpoint}  channels {source.channels[0]},{source.channels[1]}"
              f" of {source.native_channels}  {source.native_rate} Hz -> {source.samplerate} Hz")
    else:
        tgt = getattr(source, "target", None)
        print(f"listening to: {tgt or source.name}")

    if hasattr(source, "is_monitor") and not source.is_monitor:
        print("WARNING: not a monitor source -- this is probably a microphone.",
              file=sys.stderr)
    print("play something through your speakers now (ctrl-c to stop)\n")

    source.start()
    analyzer = Analyzer(source, sensitivity=args.sensitivity, bpm_range=args.bpm_range)
    analyzer.start()

    def bar(v: float, n: int = 14) -> str:
        filled = int(round(max(0.0, min(1.0, v)) * n))
        return "#" * filled + "." * (n - filled)

    print(f"{'level':<16}{'bass':<16}{'mid':<16}{'high':<16}{'bpm':>7}{'conf':>6}  beat")
    t0 = time.monotonic()
    silent_for = 0.0
    try:
        while time.monotonic() - t0 < args.probe:
            time.sleep(0.1)
            f = analyzer.get()
            silent_for = silent_for + 0.1 if f.silent else 0.0
            beat = "*" if f.beat_pulse > 0.5 else " "
            marks = "".join("|" if (f.beat_count % 4) == i else "." for i in range(4))
            print(f"\r{bar(f.rms):<16}{bar(f.bass):<16}{bar(f.mid):<16}"
                  f"{bar(f.high):<16}{f.bpm:>7.1f}{f.bpm_confidence:>6.2f}  {marks}{beat}",
                  end="", flush=True)
    except KeyboardInterrupt:
        pass
    print()
    f = analyzer.get()
    analyzer.stop()
    source.stop()

    print()
    if source.error:
        print(f"FAIL: {source.error}")
        return 1
    if silent_for > 3.0 or f.rms <= 0.0:
        print("FAIL: no audio detected. Is something actually playing, and is")
        print("      the sink above the one your music is going to?")
        if sys.platform == "win32":
            print("      Without --device aux records the Windows default output. If")
            print("      your DJ software plays through its own interface, name it,")
            print("      e.g. --device \"Kontrol S3\" (see --list-audio).")
        else:
            print("      Check `pactl get-default-sink` and ./aux --list-audio")
        return 1
    print(f"OK: audio captured. last tempo {f.bpm:.1f} BPM "
          f"(confidence {f.bpm_confidence:.0%})")
    if f.bpm_confidence < 0.4:
        print("    Low confidence is normal for ambient or rubato material;")
        print("    beat phase is still corrected against onsets.")
    return 0


def list_displays() -> None:
    import pygame
    pygame.display.init()
    for d in winsys.displays():
        pos = f"at {d['x']},{d['y']}" if d["x"] is not None else ""
        print(f"  {d['index']}: {d['w']}x{d['h']} @ {d['hz']} Hz  {pos:<14} {d['name']}")
    print("fullscreen on one with:  --fullscreen --display N")
    pygame.display.quit()


def main(argv: list[str] | None = None) -> int:
    # Before anything can touch the display: at 125 % scaling an unaware
    # process gets virtualised sizes and a blurry, stretched window.
    winsys.enable_dpi_awareness()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_presets:
        presets = list_presets()
        if not presets:
            print(f"no presets found in {USER_CONFIG_DIR} or presets/")
        for name, path in presets:
            print(f"  {name:<18} {path}")
        return 0

    cfg = None
    if args.config:
        try:
            cfg = Config.load(args.config)
        except Exception as exc:
            print(f"[config] {exc}", file=sys.stderr)
            return 2
        cfg.apply_to_args(args, parser)
        print(f"[aux] preset: {cfg.path}")

    # Parsed after the preset is applied, so both sources are validated alike.
    try:
        args.bpm_range = (parse_bpm_range(args.bpm_range) if args.bpm_range is not None
                          else (FOLD_LO, FOLD_HI))
    except ValueError as exc:
        parser.error(str(exc))

    if args.probe is not None:
        return run_probe(args)

    if args.list_audio and sys.platform == "win32":
        list_audio_windows()
        return 0
    if args.list_audio:
        print("PipeWire sources (monitors capture what the speakers play):")
        for n in list_monitor_sources():
            mark = "  <- monitor" if n.endswith(".monitor") else ""
            print(f"  {n}{mark}")
        return 0
    if args.list_displays:
        list_displays()
        return 0
    if args.list_cameras:
        cams = list_cameras()
        print("working cameras:", ", ".join(map(str, cams)) if cams else "none")
        return 0
    if args.list_scenes:
        print("scenes:  ", ", ".join(f"{i+1}={c.name}" for i, c in enumerate(SCENE_CLASSES)))
        print("palettes:", ", ".join(palette.PALETTE_NAMES))
        print("ramps:   ", ", ".join(RAMP_NAMES))
        return 0

    if winsys.lower_priority():
        print("[aux] running at below-normal priority, so the DJ software always wins")
    app = App(args)
    app.config = cfg
    app.init_pygame()
    app.init_render()
    app.init_audio()
    app.init_camera()
    app.init_scenes()

    print(f"[aux] grid {app.cols}x{app.rows}  cell {app.atlas.cell_w}x{app.atlas.cell_h}"
          f"  font {os.path.basename(app.font_path or 'sysfont')}")
    print(f"[aux] scenes: {', '.join(s.name for s in app.scenes)}")
    tgt = getattr(app.source, "endpoint", None) or getattr(app.source, "target", None)
    print(f"[aux] audio: {app.source.name}" + (f"  <- {tgt}" if tgt else ""))
    if args.record:
        app.toggle_recording()
    print("[aux] h = HUD, tab = menu, r = record, 0 = mixer, q = quit")
    return app.run()
