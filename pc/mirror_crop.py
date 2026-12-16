"""Top/bottom cropping of the mirror window: the pure geometry behind it.

Dragging the top or bottom edge of the borderless mirror window hides that
many rows of the video. Everything here is plain arithmetic (no Tk, no numpy)
so it can be unit-tested on its own; receiver.py wires it to the window.

Terms:
- crop = (top, bottom): fractions of the full (uncropped) frame's height,
  floats >= 0. top is the share hidden from the top, bottom the share hidden
  from the bottom. The visible share is vis = 1 - top - bottom.
- aspect = src_w / src_h: the source video's aspect. Cropping never changes
  it; it only hides rows.
- The window's height is always width * vis / aspect.
"""

import math

NO_CROP = (0.0, 0.0)

# How close (px) to the top/bottom edge a press has to be to grab that edge.
EDGE_GRAB_PX = 8

# A crop always leaves at least this share of the frame, and at least this
# many screen pixels, visible (whichever is larger).
MIN_VISIBLE_FRACTION = 0.05
MIN_VISIBLE_PX = 48

# Float noise allowance when checking a saved crop against the visible-share
# limit: a crop dragged right up to the limit and rounded to 5 digits for the
# settings file may add up to a hair over it.
_SUM_EPS = 1e-9

_ANCHORS = ("top", "bottom", "content")


def is_cropped(crop: tuple[float, float]) -> bool:
    """True when any rows are hidden."""
    top, bottom = crop
    return top > 0 or bottom > 0


def window_height(width: int, aspect: float, crop: tuple[float, float]) -> int:
    """Window height for this width: width * vis / aspect, at least 1 px."""
    top, bottom = crop
    return max(1, round(width * (1 - top - bottom) / aspect))


def hit_edge(y: int, height: int, grab_px: int = EDGE_GRAB_PX) -> str | None:
    """Which edge a press at y (px from the window's top) grabs, if any.

    The grab band shrinks to a quarter of the height on tiny windows so the
    middle can still be used to move the window; below 4 px there is none.
    """
    grab = min(grab_px, height // 4)
    if grab <= 0:
        return None
    if y < grab:
        return "top"
    if y >= height - grab:
        return "bottom"
    return None


def drag_crop(
    start_crop: tuple[float, float],
    edge: str,
    dy: float,
    full_h: float,
    min_visible_px: int = MIN_VISIBLE_PX,
) -> tuple[float, float]:
    """The crop while dragging `edge` by dy screen px (down is positive).

    Recomputed from the crop at the start of the drag and the total movement
    so far each time (never accumulated), so dy == 0 gives the start crop back.
    full_h is the full frame's height on screen (width / aspect), > 0.
    """
    top, bottom = start_crop
    min_vis = min(1.0, max(MIN_VISIBLE_FRACTION, min_visible_px / full_h))
    if edge == "top":
        value, other, start_value = top + dy / full_h, bottom, top
    elif edge == "bottom":
        value, other, start_value = bottom - dy / full_h, top, bottom
    else:
        raise ValueError(f"unknown edge: {edge!r}")

    # Never below 0, and never hide so much that less than min_vis shows. A
    # start value already past that limit (e.g. the window shrank since) stays
    # allowed so grabbing the edge does not make it jump.
    upper = max(0.0, 1.0 - other - min_vis, start_value)
    value = min(max(value, 0.0), upper)
    # Less than half a pixel hidden is no crop at all.
    if value * full_h < 0.5:
        value = 0.0

    if edge == "top":
        return value, bottom
    return top, value


def recrop_geometry(
    x: int,
    y: int,
    width: int,
    height: int,
    aspect: float,
    old_crop: tuple[float, float],
    new_crop: tuple[float, float],
    anchor: str,
) -> tuple[int, int, int, int]:
    """Window (x, y, w, h) after changing the crop from old_crop to new_crop.

    The width never changes. anchor picks what stays put on screen:
    - "bottom": the bottom edge (for dragging the top edge),
    - "top": the top edge (for dragging the bottom edge),
    - "content": the video itself (for removing a crop: the window grows
      around the picture instead of the picture moving).
    """
    if anchor not in _ANCHORS:
        raise ValueError(f"unknown anchor: {anchor!r}")
    new_h = window_height(width, aspect, new_crop)
    if anchor == "bottom":
        new_y = y + height - new_h
    elif anchor == "top":
        new_y = y
    else:
        full_h = width / aspect
        new_y = y + round(new_crop[0] * full_h) - round(old_crop[0] * full_h)
    return x, new_y, width, new_h


def anchor_for_edge(edge: str) -> str:
    """The recrop_geometry anchor for dragging `edge`: the opposite edge stays put."""
    if edge == "top":
        return "bottom"
    if edge == "bottom":
        return "top"
    raise ValueError(f"unknown edge: {edge!r}")


def drag_step(
    start_geometry: tuple[int, int, int, int],
    aspect: float,
    start_crop: tuple[float, float],
    edge: str,
    dy: float,
    min_visible_px: int = MIN_VISIBLE_PX,
) -> tuple[tuple[float, float], tuple[int, int, int, int]]:
    """(crop, (x, y, w, h)) while dragging `edge` by dy screen px (down is positive).

    start_geometry is the window's (x, y, w, h) when the drag began, start_crop
    its crop then. Like drag_crop, always recomputed from the start state and
    the total movement so far (never accumulated); the edge opposite the one
    dragged stays where it is.
    """
    x, y, width, height = start_geometry
    full_h = width / aspect
    crop = drag_crop(start_crop, edge, dy, full_h, min_visible_px)
    geometry = recrop_geometry(
        x, y, width, height, aspect, start_crop, crop, anchor_for_edge(edge)
    )
    return crop, geometry


def decode_size(
    src_w: int,
    src_h: int,
    crop: tuple[float, float],
    area_w: int,
    area_h: int,
) -> tuple[int, int]:
    """Full-frame size to have the decoder scale to, for a crop shown in area_w x area_h.

    Width wins: the frame is scaled to the area's width unless its visible
    rows would then be more than a pixel taller than the area, in which case
    the visible rows are fitted to the area's height. With no crop this is
    the plain aspect fit, give or take a pixel of height.
    """
    top, bottom = crop
    vis = 1 - top - bottom
    if src_h * vis * (area_w / src_w) <= area_h + 1:
        scale = area_w / src_w
    else:
        scale = area_h / (src_h * vis)
    return max(1, round(src_w * scale)), max(1, round(src_h * scale))


def crop_rows(frame_h: int, crop: tuple[float, float], area_h: int) -> tuple[int, int]:
    """Row range [start, stop) of a frame frame_h rows tall to draw for crop.

    Always 0 <= start < stop <= frame_h (frame_h >= 1 expected). When the
    range is within 2 rows of area_h it is snapped to exactly area_h rows (as
    far as the frame allows), so a frame decoded for the current window is
    drawn 1:1 despite rounding. Frames of a clearly different (stale) size
    keep their true range.
    """
    if frame_h < 1:
        return 0, 0  # nothing to draw; outside the expected input
    top, bottom = crop
    start = round(top * frame_h)
    stop = frame_h - round(bottom * frame_h)
    start = min(max(0, start), frame_h - 1)
    stop = min(max(start + 1, stop), frame_h)
    if abs((stop - start) - area_h) <= 2:
        stop = max(start + 1, min(frame_h, start + area_h))
    return start, stop


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def crop_from_setting(value, src_size) -> tuple[float, float]:
    """The crop saved in the settings file, or NO_CROP if it is unusable.

    Expects {"top": n, "bottom": n, "src": [w, h]} saved for this same source
    size, with sane values. Anything else (missing, malformed, saved for a
    different phone/orientation, out of range) is NO_CROP. Never raises.
    """
    try:
        if not isinstance(value, dict):
            return NO_CROP
        src = value.get("src")
        src_w, src_h = src_size
        if not isinstance(src, (list, tuple)) or len(src) != 2:
            return NO_CROP
        if not all(_is_number(v) for v in src):
            return NO_CROP
        if src[0] != src_w or src[1] != src_h:
            return NO_CROP
        top, bottom = value.get("top"), value.get("bottom")
        if not (_is_number(top) and _is_number(bottom)):
            return NO_CROP
        top, bottom = float(top), float(bottom)
        if not (math.isfinite(top) and math.isfinite(bottom)):
            return NO_CROP
        if top < 0 or bottom < 0:
            return NO_CROP
        if top + bottom > 1 - MIN_VISIBLE_FRACTION + _SUM_EPS:
            return NO_CROP
        return top, bottom
    except (TypeError, ValueError, OverflowError):
        return NO_CROP


def crop_to_setting(crop: tuple[float, float], src_size) -> dict | None:
    """What to save in the settings file for crop (None when not cropped)."""
    if not is_cropped(crop):
        return None
    top, bottom = crop
    src_w, src_h = src_size
    return {
        "top": round(float(top), 5),
        "bottom": round(float(bottom), 5),
        "src": [int(src_w), int(src_h)],
    }


def updated_crop_setting(saved, crop: tuple[float, float], src_size) -> dict | None:
    """The settings value to keep after a session that ended with crop (None: delete it).

    saved is what the settings file held (anything, possibly malformed);
    src_size the source size of the session that just ended.
    - Cropped now: the new value for src_size (replaces whatever was saved).
    - Not cropped, saved holds a crop for this same src_size: None (the crop
      was removed, so forget it).
    - Not cropped, saved holds a valid crop for another src_size (another
      phone/orientation): saved unchanged, so it applies again next time that
      size connects.
    - Not cropped, saved missing or unusable: None.
    Never raises.
    """
    value = crop_to_setting(crop, src_size)
    if value is not None:
        return value
    if not isinstance(saved, dict):
        return None
    src = saved.get("src")
    if not isinstance(src, (list, tuple)) or len(src) != 2:
        return None
    # Validate saved against its own src: unusable values are dropped.
    if not is_cropped(crop_from_setting(saved, tuple(src))):
        return None
    # A valid crop for this very size: the user removed it this session.
    if is_cropped(crop_from_setting(saved, src_size)):
        return None
    return saved
