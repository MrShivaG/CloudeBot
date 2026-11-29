"""
reel_maker.py - Turn a folder of clips + a JSON file of titles into 9:16 Reels.

Templates (parameter: template="1st" ... "6th", or 1-6)
  1st : blurred background, clip scaled to the full frame width (edges flush with
        the sides), centered top-to-bottom, title ABOVE the clip
  2nd : blurred background, clip zoomed so it leaves `vertical_margin` px (107)
        at the top and bottom; the sides are cropped. Title overlays the clip
  3rd : same as 2nd but the background is plain black
  4th : full-bleed zoom, 0 px top/bottom space, sides cropped. Title overlays
  5th : like 4th, plus a slow push-in (gentle zoom) over the length of the clip
  6th : "floating card": the clip sits inside the blurred background with rounded
        corners and a soft shadow, margins left/right. Title ABOVE the card

`template` can be ONE value for every clip, or a LIST with one template per clip:
  template=["1st", "4th", "6th"]   -> clip 1 uses 1st, clip 2 uses 4th, clip 3 uses 6th
(if the list is shorter than the number of clips it repeats from the start)

`push_in` can also be switched on for any template (e.g. push_in=0.05).
Optional channel/page watermark at the bottom (text or logo image), with its own
font option (`watermark_font_path`), separate from the title font.

Works fully offline. Needs: moviepy (v1 or v2), Pillow, numpy.
"""

import json
import os
import re
from typing import List, Optional, Sequence, Union

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

try:  # MoviePy v2
    from moviepy import VideoClip, VideoFileClip
    _V2 = True
except ImportError:  # MoviePy v1
    from moviepy.editor import VideoClip, VideoFileClip
    _V2 = False

VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")

# Handwritten-style fonts that often exist on a system (checked in order).
_FONT_CANDIDATES = [
    # ── project-local (drop a .ttf in fonts/ to use it) ──────────────────────
    "fonts/PermanentMarker-Regular.ttf",
    "fonts/Caveat-Bold.ttf",
    "fonts/Kalam-Bold.ttf",
    # ── Linux (Oracle Linux / RHEL / Ubuntu / Debian) ─────────────────────────
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",        # Debian/Ubuntu
    "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",      # RHEL/Oracle Linux
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/liberation-sans/LiberationSans-Bold.ttf",    # RHEL/Oracle Linux
    "/usr/share/fonts/google-noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    # ── macOS ─────────────────────────────────────────────────────────────────
    "/System/Library/Fonts/Supplemental/Bradley Hand Bold.ttf",
    "/System/Library/Fonts/Noteworthy.ttc",
    # ── Windows (kept as last-resort if ever run locally) ─────────────────────
    "C:/Windows/Fonts/segoeprb.ttf",
    "C:/Windows/Fonts/inkfree.ttf",
]

# window: how the foreground clip is sized | bg: background | title: placement
# zoom: default push-in amount (0.08 = zooms in by 8% over the clip)
TEMPLATES = {
    1: dict(window="fit_width", bg="blur",  title="above",   zoom=0.0),
    2: dict(window="margin",    bg="blur",  title="overlay", zoom=0.0),
    3: dict(window="margin",    bg="black", title="overlay", zoom=0.0),
    4: dict(window="full",      bg="none",  title="overlay", zoom=0.0),
    5: dict(window="full",      bg="none",  title="overlay", zoom=0.08),
    6: dict(window="card",      bg="blur",  title="above",   zoom=0.0),
}


def _natural_key(name: str):
    """Sort 1, 2, 10 in numeric order instead of 1, 10, 2."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def parse_template(t: Union[int, str]) -> int:
    """Accepts 1-6, '1', '1st', '2nd', '3rd', '4th' (and the typo '4rth'), ..."""
    m = re.search(r"[1-9]", str(t))
    if not m or int(m.group()) not in TEMPLATES:
        raise ValueError(f"template must be 1st ... 6th (got {t!r})")
    return int(m.group())


class ReelMaker:
    def __init__(
        self,
        clips_dir: str,
        json_path: str,
        output_dir: str,
        template: Union[int, str, Sequence[Union[int, str]]] = "1st",
        font_path: Optional[str] = None,   # title font
        size: tuple = (1080, 1920),
        blur: float = 40.0,            # blur radius in output px (0 = no blur)
        bg_zoom: float = 1.0,          # extra zoom on the blurred background
        vertical_margin: int = 107,    # top/bottom space for templates 2nd and 3rd
        push_in: Optional[float] = None,  # None = template default; 0 = off; 0.08 = +8%
        # floating card (6th template)
        card_margin: int = 40,         # left/right space around the card
        card_radius: int = 40,         # corner radius
        shadow_blur: int = 24,
        shadow_opacity: float = 0.55,
        shadow_offset: int = 14,       # shadow drops this many px downward
        # title
        title_size: int = 84,          # starting font size (auto-shrinks to fit)
        title_tilt: float = 4.0,       # degrees, positive = counter-clockwise
        title_margin: int = 60,        # side margin
        title_gap: int = 40,           # gap above the clip ("above" templates)
        title_top_safe: int = 140,     # min distance from top (UI safe area)
        title_y: Optional[int] = None, # fixed y for overlay titles (2nd/3rd/4th/5th)
        max_title_lines: int = 3,
        # watermark (optional)
        watermark: Optional[str] = None,   # text like "@mychannel" OR path to a logo image
        watermark_font_path: Optional[str] = None,  # None = same font as the title
        watermark_size: int = 56,          # text font size, or logo height in px
        watermark_opacity: float = 0.85,
        watermark_bottom: int = 180,       # distance from the bottom edge (raise to move up)
        watermark_position: str = "center",  # "left" | "center" | "right"
        watermark_margin_x: int = 60,
        # encoding
        crf: int = 16,
        preset: str = "veryfast",
        audio_bitrate: str = "320k",
        fps: Optional[float] = None,   # None = keep source fps
        overwrite: bool = True,
        threads: Optional[int] = None, # None = os.cpu_count(); set 1 on low-RAM servers
    ):
        if not os.path.isdir(clips_dir):
            raise NotADirectoryError(f"Clips folder not found: {clips_dir}")
        if not os.path.isfile(json_path):
            raise FileNotFoundError(f"JSON file not found: {json_path}")
        if not 0 <= crf <= 51:
            raise ValueError("crf must be between 0 and 51")
        if blur < 0 or bg_zoom < 1.0:
            raise ValueError("blur must be >= 0 and bg_zoom must be >= 1.0")
        if push_in is not None and push_in < 0:
            raise ValueError("push_in must be >= 0")
        if watermark_position not in ("left", "center", "right"):
            raise ValueError('watermark_position must be "left", "center" or "right"')

        tpl_list = list(template) if isinstance(template, (list, tuple)) else [template]
        if not tpl_list:
            raise ValueError("template list is empty")
        self.templates = [parse_template(t) for t in tpl_list]

        self.clips_dir = clips_dir
        self.output_dir = output_dir
        self.W, self.H = size
        self.blur = blur
        self.bg_zoom = bg_zoom
        self.vertical_margin = vertical_margin
        self.push_in = push_in
        self.card_margin = card_margin
        self.card_radius = card_radius
        self.shadow_blur = shadow_blur
        self.shadow_opacity = max(0.0, min(1.0, shadow_opacity))
        self.shadow_offset = shadow_offset
        self.title_size = title_size
        self.title_tilt = title_tilt
        self.title_margin = title_margin
        self.title_gap = title_gap
        self.title_top_safe = title_top_safe
        self.title_y = title_y
        self.max_title_lines = max_title_lines
        self.watermark = watermark
        self.watermark_size = watermark_size
        self.watermark_opacity = max(0.0, min(1.0, watermark_opacity))
        self.watermark_bottom = watermark_bottom
        self.watermark_position = watermark_position
        self.watermark_margin_x = watermark_margin_x
        self.crf = crf
        self.preset = preset
        self.audio_bitrate = audio_bitrate
        self.fps = fps
        self.overwrite = overwrite
        self.threads = threads
        self.font_path = self._resolve_font(font_path)

        if watermark_font_path and not os.path.isfile(watermark_font_path):
            raise FileNotFoundError(f"Watermark font not found: {watermark_font_path}")
        self.watermark_font_path = watermark_font_path or self.font_path

        if watermark and watermark.lower().endswith(IMAGE_EXTS) and not os.path.isfile(watermark):
            raise FileNotFoundError(f"Watermark image not found: {watermark}")

        self.titles = self._load_titles(json_path)
        self.clips = self._list_clips()
        os.makedirs(output_dir, exist_ok=True)

        if len(self.titles) != len(self.clips):
            print(f"[warn] {len(self.clips)} clips but {len(self.titles)} titles. "
                  f"Titles are matched by position; extra clips get no title.")
        if len(self.templates) > 1 and len(self.templates) != len(self.clips):
            print(f"[warn] {len(self.clips)} clips but {len(self.templates)} templates. "
                  f"The template list repeats from the start when it runs out.")

        self._wm_overlay = self._build_watermark()  # same for every reel

    def template_for(self, index: int) -> int:
        """Template number for clip `index` (1-based)."""
        return self.templates[(index - 1) % len(self.templates)]

    # ------------------------------------------------------------------ setup
    @staticmethod
    def _resolve_font(font_path: Optional[str]) -> Optional[str]:
        if font_path:
            if not os.path.isfile(font_path):
                raise FileNotFoundError(f"Font not found: {font_path}")
            return font_path
        for cand in _FONT_CANDIDATES:
            if os.path.isfile(cand):
                print(f"[info] using font: {cand}")
                return cand
        print("[warn] no handwritten font found, using Pillow's default font. "
              "Pass font_path=... for the handwritten look.")
        return None

    @staticmethod
    def _load_titles(json_path: str) -> List[str]:
        with open(json_path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("JSON root must be an object")
        key = next((k for k in data if k.lower() in ("title", "titles")), None)
        if key is None:
            raise KeyError('JSON has no "Title" array')
        titles = data[key]
        if not isinstance(titles, list):
            raise ValueError('"Title" must be an array of strings')
        return [str(t).strip() for t in titles]

    def _list_clips(self) -> List[str]:
        names = [n for n in os.listdir(self.clips_dir) if n.lower().endswith(VIDEO_EXTS)]
        names.sort(key=_natural_key)
        if not names:
            raise FileNotFoundError(f"No video files found in {self.clips_dir}")
        return [os.path.join(self.clips_dir, n) for n in names]

    # ---------------------------------------------------------- text / overlays
    def _font(self, size: int, path: Optional[str] = None):
        path = path or self.font_path
        if path:
            return ImageFont.truetype(path, size)
        try:
            return ImageFont.load_default(size)  # Pillow >= 10.1
        except TypeError:
            return ImageFont.load_default()

    @staticmethod
    def _wrap(text: str, font, max_width: int) -> List[str]:
        lines, line = [], ""
        for word in text.split():
            trial = f"{line} {word}".strip()
            if font.getlength(trial) <= max_width or not line:
                line = trial
            else:
                lines.append(line)
                line = word
        if line:
            lines.append(line)
        return lines

    def _text_image(self, text: str, size: int, tilt: float, max_lines: int,
                    min_size: int, max_w: int,
                    font_path: Optional[str] = None) -> Optional[Image.Image]:
        """White bold text with a black outline on a transparent RGBA image."""
        if not text:
            return None
        while True:
            font = self._font(size, font_path)
            lines = self._wrap(text, font, max_w)
            widest = max(font.getlength(l) for l in lines)
            if (len(lines) <= max_lines and widest <= max_w) or size <= min_size:
                break
            size = max(min_size, int(size * 0.93))

        stroke = max(3, size // 9)
        bold = max(1, size // 45)
        pad = stroke * 2 + 20
        canvas = Image.new("RGBA", (self.W, size * (len(lines) + 2) + 2 * pad), (0, 0, 0, 0))
        d = ImageDraw.Draw(canvas)
        pos = (self.W // 2, pad)
        kw = dict(font=font, anchor="ma", align="center", spacing=int(size * 0.15))
        body = "\n".join(lines)
        # thick black outline first, then white fill (+ thin white stroke = faux bold)
        d.multiline_text(pos, body, fill=(0, 0, 0, 255), stroke_width=stroke + bold,
                         stroke_fill=(0, 0, 0, 255), **kw)
        d.multiline_text(pos, body, fill=(255, 255, 255, 255), stroke_width=bold,
                         stroke_fill=(255, 255, 255, 255), **kw)

        box = canvas.getbbox()
        if box is None:
            return None
        img = canvas.crop(box)
        if tilt:
            img = img.rotate(tilt, resample=Image.BICUBIC, expand=True)
        return img

    def _fit_to_canvas(self, img: Image.Image) -> Image.Image:
        r = min(1.0, self.W / img.width, self.H / img.height)
        if r < 1.0:
            img = img.resize((max(1, int(img.width * r)), max(1, int(img.height * r))),
                             Image.LANCZOS)
        return img

    @staticmethod
    def _premultiply(img: Image.Image, opacity: float = 1.0):
        """(premultiplied rgb, inverse alpha) as float32 arrays for fast blending."""
        arr = np.asarray(img.convert("RGBA"), dtype=np.float32)
        alpha = arr[..., 3:4] / 255.0 * opacity
        return arr[..., :3] * alpha, 1.0 - alpha

    def _clip_overlay(self, rgb, inv, x: int, y: int):
        """Crop an overlay to the canvas. Returns (rgb, inv, x, y) or None."""
        h, w = rgb.shape[:2]
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(self.W, x + w), min(self.H, y + h)
        if x1 <= x0 or y1 <= y0:
            return None
        return rgb[y0 - y:y1 - y, x0 - x:x1 - x], inv[y0 - y:y1 - y, x0 - x:x1 - x], x0, y0

    def _build_title(self, text: str, window_top: int, tpl: int):
        """Returns (rgb, inv_alpha, x, y) or None."""
        img = self._text_image(text, self.title_size, self.title_tilt,
                               self.max_title_lines, 28, self.W - 2 * self.title_margin)
        if img is None:
            return None
        img = self._fit_to_canvas(img)
        rgb, inv = self._premultiply(img)
        th, tw = rgb.shape[:2]
        x = (self.W - tw) // 2
        if TEMPLATES[tpl]["title"] == "above":
            y = max(self.title_top_safe, window_top - self.title_gap - th)
        else:
            y = self.title_y if self.title_y is not None else self.title_top_safe
        return self._clip_overlay(rgb, inv, x, max(0, min(y, self.H - th)))

    def _build_watermark(self):
        wm = self.watermark
        if not wm:
            return None
        max_w = self.W - 2 * self.watermark_margin_x
        if os.path.isfile(wm) and wm.lower().endswith(IMAGE_EXTS):
            img = Image.open(wm).convert("RGBA")
            r = min(self.watermark_size / img.height, max_w / img.width)
            img = img.resize((max(1, int(img.width * r)), max(1, int(img.height * r))),
                             Image.LANCZOS)
        else:
            img = self._text_image(wm, self.watermark_size, 0, 1, 16, max_w,
                                   font_path=self.watermark_font_path)
            if img is None:
                return None
        img = self._fit_to_canvas(img)
        rgb, inv = self._premultiply(img, self.watermark_opacity)
        h, w = rgb.shape[:2]
        if self.watermark_position == "left":
            x = self.watermark_margin_x
        elif self.watermark_position == "right":
            x = self.W - w - self.watermark_margin_x
        else:
            x = (self.W - w) // 2
        y = self.H - self.watermark_bottom - h
        return self._clip_overlay(rgb, inv, max(0, min(x, self.W - w)), max(0, min(y, self.H - h)))

    # ------------------------------------------------------------ card (6th)
    @staticmethod
    def _rounded_mask(w: int, h: int, r: int) -> np.ndarray:
        """Anti-aliased rounded-rectangle mask, float32 (h, w, 1) in 0..1."""
        s = 4  # supersample for smooth corners
        r = max(0, min(r, w // 2, h // 2))
        m = Image.new("L", (w * s, h * s), 0)
        ImageDraw.Draw(m).rounded_rectangle((0, 0, w * s - 1, h * s - 1), radius=r * s, fill=255)
        m = m.resize((w, h), Image.LANCZOS)
        return np.asarray(m, dtype=np.float32)[..., None] / 255.0

    def _card_shadow(self, ww: int, wh: int, wx: int, wy: int):
        pad = int(self.shadow_blur * 3)
        r = max(0, min(self.card_radius, ww // 2, wh // 2))
        m = Image.new("L", (ww + 2 * pad, wh + 2 * pad), 0)
        off = self.shadow_offset
        ImageDraw.Draw(m).rounded_rectangle(
            (pad, pad + off, pad + ww - 1, pad + wh - 1 + off), radius=r, fill=255)
        if self.shadow_blur > 0:
            m = m.filter(ImageFilter.GaussianBlur(self.shadow_blur))
        alpha = np.asarray(m, dtype=np.float32)[..., None] / 255.0 * self.shadow_opacity
        rgb = np.zeros(alpha.shape[:2] + (3,), dtype=np.float32)
        return self._clip_overlay(rgb, 1.0 - alpha, wx - pad, wy - pad)

    # ------------------------------------------------------------- frame logic
    def _make_background(self, frame: np.ndarray) -> np.ndarray:
        """Cover-crop to 9:16, optional extra zoom, blur at low-res (cheap), upscale."""
        h, w = frame.shape[:2]
        target = self.W / self.H
        if w / h > target:
            ch, cw = float(h), h * target
        else:
            cw, ch = float(w), w / target
        cw /= self.bg_zoom
        ch /= self.bg_zoom
        x0, y0 = (w - cw) / 2, (h - ch) / 2
        box = (x0, y0, x0 + cw, y0 + ch)

        ds = 4  # blur at 1/4 resolution: ~16x cheaper, visually identical for a blur
        small = Image.fromarray(frame).resize(
            (self.W // ds, self.H // ds), Image.BILINEAR, box=box)
        if self.blur > 0:
            small = small.filter(ImageFilter.GaussianBlur(self.blur / ds))
        return np.array(small.resize((self.W, self.H), Image.BILINEAR))  # writable copy

    def _window(self, sw: int, sh: int, tpl: int):
        """Where the foreground goes: (width, height, crop_box or None)."""
        mode = TEMPLATES[tpl]["window"]
        if mode == "fit_width":  # whole clip, no crop; fit height only if too tall
            if sh * self.W / sw <= self.H:
                return self.W, int(round(sh * self.W / sw)) // 2 * 2, None
            return int(round(sw * self.H / sh)) // 2 * 2, self.H, None
        if mode == "card":  # whole clip inside side margins, no crop
            ww = max(2, (self.W - 2 * self.card_margin) // 2 * 2)
            wh = int(round(sh * ww / sw)) // 2 * 2
            max_h = max(2, (self.H - 2 * self.card_margin) // 2 * 2)
            if wh > max_h:
                wh = max_h
                ww = int(round(sw * wh / sh)) // 2 * 2
            return ww, wh, None
        wh = self.H if mode == "full" else self.H - 2 * self.vertical_margin
        wh = max(2, wh // 2 * 2)
        ww = self.W
        ar = ww / wh  # cover-crop the source to the window's aspect ratio
        if sw / sh > ar:
            cw, ch = sh * ar, float(sh)
        else:
            cw, ch = float(sw), sw / ar
        x0, y0 = (sw - cw) / 2, (sh - ch) / 2
        return ww, wh, (x0, y0, x0 + cw, y0 + ch)

    # ------------------------------------------------------------------ render
    def _render_one(self, index: int, clip_path: str, title: str) -> str:
        out = os.path.join(self.output_dir, f"reel_{index}.mp4")
        if os.path.exists(out) and not self.overwrite:
            print(f"[reel {index}] exists, skipped")
            return out

        tpl = self.template_for(index)
        cfg = TEMPLATES[tpl]
        bg_mode = cfg["bg"]
        zoom = self.push_in if self.push_in is not None else cfg["zoom"]
        src = VideoFileClip(clip_path)
        final = None
        try:
            sw, sh = src.size
            dur = max(float(src.duration), 1e-6)
            ww, wh, box = self._window(sw, sh, tpl)
            wx, wy = (self.W - ww) // 2, (self.H - wh) // 2
            direct = (ww, wh) == (sw, sh) and zoom <= 0  # no resizing needed
            base = box or (0.0, 0.0, float(sw), float(sh))

            under = []  # drawn before the clip (card shadow)
            if cfg["window"] == "card":
                sh_ov = self._card_shadow(ww, wh, wx, wy)
                if sh_ov is not None:
                    under.append(sh_ov)
                mask = self._rounded_mask(ww, wh, self.card_radius)
                inv_mask = 1.0 - mask
            else:
                mask = inv_mask = None

            overlays = []  # drawn after the clip (title, watermark)
            t_ov = self._build_title(title, wy, tpl)
            if t_ov is not None:
                overlays.append(t_ov)
            if self._wm_overlay is not None:
                overlays.append(self._wm_overlay)

            black = np.zeros((self.H, self.W, 3), dtype=np.uint8) if bg_mode == "black" else None

            def crop_box(t):
                if zoom <= 0:
                    return box
                z = 1.0 + zoom * min(1.0, t / dur)  # linear push-in toward the center
                x0, y0, x1, y1 = base
                cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
                hw, hh = (x1 - x0) / (2 * z), (y1 - y0) / (2 * z)
                return (cx - hw, cy - hh, cx + hw, cy + hh)

            def blend(canvas, rgb, inv, ox, oy):
                h, w = rgb.shape[:2]
                region = canvas[oy:oy + h, ox:ox + w].astype(np.float32)
                canvas[oy:oy + h, ox:ox + w] = (region * inv + rgb).astype(np.uint8)

            def make_frame(t):
                frame = src.get_frame(t)
                if direct:
                    fg = frame
                else:
                    fg = np.asarray(Image.fromarray(frame).resize(
                        (ww, wh), Image.LANCZOS, box=crop_box(t)))

                if bg_mode == "blur":
                    canvas = self._make_background(frame)
                elif bg_mode == "black":
                    canvas = black.copy()
                else:  # full bleed: the foreground already fills the frame
                    canvas = None

                if canvas is None:
                    canvas = np.array(fg)
                else:
                    for ov in under:
                        blend(canvas, *ov)
                    if mask is None:
                        canvas[wy:wy + wh, wx:wx + ww] = fg
                    else:  # rounded card
                        region = canvas[wy:wy + wh, wx:wx + ww].astype(np.float32)
                        canvas[wy:wy + wh, wx:wx + ww] = (
                            region * inv_mask + fg.astype(np.float32) * mask).astype(np.uint8)

                for ov in overlays:
                    blend(canvas, *ov)
                return canvas

            final = VideoClip(make_frame, duration=src.duration)
            if src.audio is not None:
                final = final.with_audio(src.audio) if _V2 else final.set_audio(src.audio)

            final.write_videofile(
                out,
                fps=self.fps or src.fps or 30,
                codec="libx264",
                audio_codec="aac",
                audio_bitrate=self.audio_bitrate,
                preset=self.preset,
                ffmpeg_params=["-crf", str(self.crf), "-pix_fmt", "yuv420p",
                               "-movflags", "+faststart"],
                threads=self.threads or os.cpu_count() or 1,
                logger=None,
            )
            return out
        finally:
            if final is not None:
                final.close()
            src.close()

    def run(self) -> List[Optional[str]]:
        results: List[Optional[str]] = []
        for i, path in enumerate(self.clips, start=1):
            title = self.titles[i - 1] if i - 1 < len(self.titles) else ""
            try:
                results.append(self._render_one(i, path, title))
                print(f"[reel {i}] template {self.template_for(i)} saved -> {results[-1]}")
            except Exception as err:  # one bad clip must not stop the batch
                print(f"[reel {i}] failed ({os.path.basename(path)}): {err}")
                results.append(None)
        return results


def make_reels(clips_dir, json_path, output_dir, **kwargs):
    return ReelMaker(clips_dir, json_path, output_dir, **kwargs).run()


if __name__ == "__main__":
    make_reels(
        clips_dir="clips_out",
        json_path="reel_data.json",
        output_dir="reels_out",
        template=["1st", "2nd", "3rd", "4th", "5th", "6th"],  # one per clip, or a single value
        font_path=None,              # title font, e.g. "fonts/PermanentMarker-Regular.ttf"
        blur=40,                     # raise for a stronger blur
        title_tilt=2,                # degrees
        watermark="@None",              # e.g. "@mychannel" or "logo.png"
        watermark_font_path=None,    # None = same as title; or e.g. "fonts/Caveat-Bold.ttf"
        watermark_bottom=200,        # distance from the bottom edge
    )