"""VaalAuras Glow 2 constantly rotating border animation for highlighted Reserve cards."""

from __future__ import annotations

from functools import lru_cache
import math

import numpy as np
from PIL import Image

EFFECT_GLOW_FPS = 30
GLOW_FRAMES = 84
_SAMPLES = 2


def glow2_frame_index(now: float) -> int:
    """Return the current animation frame in [0, GLOW_FRAMES) at 30 FPS."""
    return int(now * EFFECT_GLOW_FPS) % GLOW_FRAMES


@lru_cache(maxsize=24)
def _rounded_glow_geometry(width: int, height: int):
    x = (np.arange(width * _SAMPLES, dtype=np.float32) + 0.5) / _SAMPLES - width / 2.0
    y = (np.arange(height * _SAMPLES, dtype=np.float32) + 0.5) / _SAMPLES - height / 2.0
    radius = min(width, height) * 0.115
    dx = np.abs(x[None, :]) - width / 2.0 + radius
    dy = np.abs(y[:, None]) - height / 2.0 + radius
    distance = np.hypot(np.maximum(dx, 0.0), np.maximum(dy, 0.0)) + np.minimum(np.maximum(dx, dy), 0.0) - radius
    angle = np.arctan2(y[:, None] / max(1.0, float(height)), x[None, :] / max(1.0, float(width)))
    # Measure inset depth in VaalAuras reference-icon units so borders scale cleanly at any resolution.
    depth = -distance * (44.0 / max(1.0, float(min(width, height))))
    taper = np.clip((depth - 0.45) / 1.5, 0.0, 1.0) * np.clip((11.8 - depth) / 4.0, 0.0, 1.0)
    return depth - 1.35, angle, taper


@lru_cache(maxsize=512)
def glow2_rgba_image(
    width: int, height: int, color: tuple[int, int, int], frame: int, *, reverse: bool = False
) -> Image.Image:
    """Render one frame of VaalAuras 'Glow 2': two bright rotating arcs with opposite tails and white-hot tips.

    When `reverse=True`, mirrors angular flow so the white-hot heads lead counter-clockwise (used for red SWAP OUT cards).
    """
    depth, base_angle, taper = _rounded_glow_geometry(width, height)
    phase = (frame % GLOW_FRAMES) / float(GLOW_FRAMES)
    rotation = math.tau * phase

    angle = (-base_angle + rotation) if reverse else (base_angle + rotation)
    front = (1.0 + np.cos(angle)) * 0.5
    back = (1.0 + np.cos(angle + math.pi + 0.4)) * 0.5
    arcs = front ** 7 + 0.73 * back ** 9
    tips = ((1.0 + np.cos(angle - 0.55)) * 0.5) ** 64
    tips += 0.68 * ((1.0 + np.cos(angle + math.pi - 0.15)) * 0.5) ** 64

    offset = 0.9 + 1.6 * np.sin(angle * 2.0 - 0.4)
    rim = np.exp(-0.5 * ((depth - 0.65) / 0.85) ** 2)
    ribbon = np.exp(-0.5 * ((depth - offset - 2.8) / 1.12) ** 2)
    bloom = np.exp(-0.5 * ((depth - 1.8) / 3.8) ** 2)

    opacity = rim * (0.5 + 0.58 * arcs) + bloom * (0.12 + 0.32 * arcs)
    opacity += ribbon * (0.42 * arcs + 0.70 * tips)
    heat = np.clip(rim * (0.18 + 0.62 * arcs) + ribbon * (0.32 * arcs + 0.65 * tips), 0.0, 0.94)

    rgba = np.empty((*opacity.shape, 4), dtype=np.uint8)
    for channel, value in enumerate(color):
        rgba[:, :, channel] = np.rint(value + (255 - value) * heat)
    rgba[:, :, 3] = np.rint(255.0 * np.clip(opacity * taper, 0.0, 1.0))
    return Image.fromarray(rgba, mode="RGBA").resize((width, height), Image.Resampling.BOX)


@lru_cache(maxsize=512)
def glow2_premultiplied_bgra(
    width: int, height: int, color: tuple[int, int, int], frame: int, *, reverse: bool = False
) -> bytes:
    """Return premultiplied BGRA bytes ready for Win32 UpdateLayeredWindow (ULW_ALPHA)."""
    img = glow2_rgba_image(width, height, color, frame, reverse=reverse)
    arr = np.asarray(img, dtype=np.uint16)
    alpha = arr[:, :, 3:4]
    bgra = np.empty((height, width, 4), dtype=np.uint8)
    bgra[:, :, 0] = (arr[:, :, 2] * alpha[:, :, 0] + 127) // 255  # B
    bgra[:, :, 1] = (arr[:, :, 1] * alpha[:, :, 0] + 127) // 255  # G
    bgra[:, :, 2] = (arr[:, :, 0] * alpha[:, :, 0] + 127) // 255  # R
    bgra[:, :, 3] = arr[:, :, 3].astype(np.uint8)                 # A
    return bgra.tobytes()
