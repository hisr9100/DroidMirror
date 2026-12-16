import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import itertools
import math
import re
import unittest

import mirror_crop as mc


def _fit(w, h, area_w, area_h):
    scale = min(area_w / w, area_h / h)
    return max(1, round(w * scale)), max(1, round(h * scale))


class ConstantsTest(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(mc.NO_CROP, (0.0, 0.0))
        self.assertEqual(mc.EDGE_GRAB_PX, 8)
        self.assertEqual(mc.MIN_VISIBLE_FRACTION, 0.05)
        self.assertEqual(mc.MIN_VISIBLE_PX, 48)


class IsCroppedTest(unittest.TestCase):
    def test_is_cropped(self):
        self.assertFalse(mc.is_cropped((0.0, 0.0)))
        self.assertFalse(mc.is_cropped(mc.NO_CROP))
        self.assertTrue(mc.is_cropped((0.1, 0.0)))
        self.assertTrue(mc.is_cropped((0.0, 0.1)))
        self.assertTrue(mc.is_cropped((0.1, 0.2)))


class WindowHeightTest(unittest.TestCase):
    def test_no_crop(self):
        self.assertEqual(mc.window_height(1000, 2.0, (0.0, 0.0)), 500)

    def test_with_crop(self):
        self.assertEqual(mc.window_height(1000, 2.0, (0.25, 0.25)), 250)
        self.assertEqual(mc.window_height(540, 1080 / 2400, (0.1, 0.2)),
                         round(540 * 0.7 / (1080 / 2400)))

    def test_min_one(self):
        self.assertEqual(mc.window_height(1, 1000.0, (0.0, 0.0)), 1)
        self.assertGreaterEqual(mc.window_height(10, 5.0, (0.5, 0.45)), 1)

    def test_returns_int(self):
        self.assertIsInstance(mc.window_height(333, 0.45, (0.1, 0.1)), int)


class HitEdgeTest(unittest.TestCase):
    def test_height_400(self):
        h = 400
        self.assertEqual(mc.hit_edge(0, h), "top")
        self.assertEqual(mc.hit_edge(7, h), "top")
        self.assertIsNone(mc.hit_edge(8, h))
        self.assertIsNone(mc.hit_edge(200, h))
        self.assertIsNone(mc.hit_edge(391, h))
        self.assertEqual(mc.hit_edge(392, h), "bottom")
        self.assertEqual(mc.hit_edge(399, h), "bottom")

    def test_height_20_shrunk_band(self):
        h = 20
        self.assertEqual(mc.hit_edge(4, h), "top")
        self.assertIsNone(mc.hit_edge(5, h))
        self.assertIsNone(mc.hit_edge(14, h))
        self.assertEqual(mc.hit_edge(15, h), "bottom")

    def test_height_3_never(self):
        for y in range(-1, 5):
            self.assertIsNone(mc.hit_edge(y, 3))

    def test_custom_grab(self):
        self.assertEqual(mc.hit_edge(15, 400, grab_px=16), "top")
        self.assertIsNone(mc.hit_edge(5, 400, grab_px=0))


class DragCropTest(unittest.TestCase):
    def test_top_down_increases_top(self):
        t, b = mc.drag_crop((0.0, 0.0), "top", 100, 1000)
        self.assertAlmostEqual(t, 0.1)
        self.assertEqual(b, 0.0)

    def test_top_keeps_bottom(self):
        t, b = mc.drag_crop((0.1, 0.2), "top", 100, 1000)
        self.assertAlmostEqual(t, 0.2)
        self.assertEqual(b, 0.2)

    def test_dy_zero_exact(self):
        for start in [(0.1, 0.2), (0.0, 0.0), (0.33, 0.017), (0.5, 0.4)]:
            for edge in ("top", "bottom"):
                for full_h in (1000, 1234.5, 2000):
                    self.assertEqual(mc.drag_crop(start, edge, 0, full_h), start,
                                     (start, edge, full_h))

    def test_top_clamped_at_zero(self):
        t, b = mc.drag_crop((0.1, 0.2), "top", -5000, 1000)
        self.assertEqual(t, 0.0)
        self.assertEqual(b, 0.2)

    def test_bottom_up_increases_bottom(self):
        t, b = mc.drag_crop((0.1, 0.0), "bottom", -200, 1000)
        self.assertEqual(t, 0.1)
        self.assertAlmostEqual(b, 0.2)

    def test_bottom_down_decreases_bottom_and_clamps_zero(self):
        t, b = mc.drag_crop((0.1, 0.2), "bottom", 100, 1000)
        self.assertAlmostEqual(b, 0.1)
        t, b = mc.drag_crop((0.1, 0.2), "bottom", 5000, 1000)
        self.assertEqual(b, 0.0)
        self.assertEqual(t, 0.1)

    def test_min_visible_fraction_effective_full_h_2000(self):
        # 48/2000 = 0.024 < 0.05, so 5% applies
        t, b = mc.drag_crop((0.0, 0.0), "top", 100000, 2000)
        self.assertAlmostEqual(t, 0.95)
        t, b = mc.drag_crop((0.0, 0.2), "top", 100000, 2000)
        self.assertAlmostEqual(t, 0.75)
        t, b = mc.drag_crop((0.0, 0.0), "bottom", -100000, 2000)
        self.assertAlmostEqual(b, 0.95)
        t, b = mc.drag_crop((0.2, 0.0), "bottom", -100000, 2000)
        self.assertAlmostEqual(b, 0.75)

    def test_min_visible_px_effective_full_h_500(self):
        # 48/500 = 0.096 > 0.05, so 48px applies
        t, b = mc.drag_crop((0.0, 0.0), "top", 100000, 500)
        self.assertAlmostEqual(t, 0.904)
        t, b = mc.drag_crop((0.0, 0.0), "bottom", -100000, 500)
        self.assertAlmostEqual(b, 0.904)
        t, b = mc.drag_crop((0.0, 0.1), "top", 100000, 500)
        self.assertAlmostEqual(t, 0.804)

    def test_custom_min_visible_px(self):
        t, b = mc.drag_crop((0.0, 0.0), "top", 100000, 500, min_visible_px=100)
        self.assertAlmostEqual(t, 0.8)

    def test_start_beyond_limit_does_not_jump(self):
        # full_h=500: upper would be 0.904, start 0.95 is past it -> stays allowed
        t, b = mc.drag_crop((0.95, 0.0), "top", 0, 500)
        self.assertEqual(t, 0.95)
        t, b = mc.drag_crop((0.95, 0.0), "top", 100, 500)
        self.assertEqual(t, 0.95)  # cannot grow past start
        t, b = mc.drag_crop((0.95, 0.0), "top", -100, 500)
        self.assertAlmostEqual(t, 0.75)  # can shrink
        t, b = mc.drag_crop((0.0, 0.95), "bottom", 0, 500)
        self.assertEqual(b, 0.95)
        t, b = mc.drag_crop((0.0, 0.95), "bottom", -100, 500)
        self.assertEqual(b, 0.95)

    def test_start_within_limit_clamped_to_upper(self):
        t, b = mc.drag_crop((0.9, 0.0), "top", 1000, 500)
        self.assertAlmostEqual(t, 0.904)

    def test_under_half_pixel_is_zero(self):
        t, b = mc.drag_crop((0.0, 0.0), "top", 0.4, 1000)
        self.assertEqual(t, 0.0)
        t, b = mc.drag_crop((0.0, 0.0), "bottom", -0.4, 1000)
        self.assertEqual(b, 0.0)
        t, b = mc.drag_crop((0.0, 0.0), "top", 0.6, 1000)
        self.assertGreater(t, 0.0)
        # dragging back near the start from a cropped state
        t, b = mc.drag_crop((0.1, 0.0), "top", -99.7, 1000)
        self.assertEqual(t, 0.0)

    def test_not_accumulated(self):
        start = (0.1, 0.2)
        a = mc.drag_crop(start, "top", 150, 1000)
        b = mc.drag_crop(start, "top", 150, 1000)
        self.assertEqual(a, b)
        self.assertEqual(mc.drag_crop(start, "top", 0, 1000), start)

    def test_invalid_edge(self):
        with self.assertRaises(ValueError):
            mc.drag_crop((0.0, 0.0), "left", 10, 1000)
        with self.assertRaises(ValueError):
            mc.drag_crop((0.0, 0.0), None, 10, 1000)


class RecropGeometryTest(unittest.TestCase):
    W, ASPECT = 540, 1080 / 2400

    def test_bottom_anchor_keeps_bottom(self):
        x, y, w, h = 100, 50, self.W, mc.window_height(self.W, self.ASPECT, (0, 0))
        new = (0.2, 0.0)
        rx, ry, rw, rh = mc.recrop_geometry(x, y, w, h, self.ASPECT, (0, 0), new, "bottom")
        self.assertEqual((rx, rw), (x, w))
        self.assertEqual(rh, mc.window_height(w, self.ASPECT, new))
        self.assertEqual(ry + rh, y + h)

    def test_top_anchor_keeps_top(self):
        x, y, w, h = 100, 50, self.W, mc.window_height(self.W, self.ASPECT, (0, 0))
        new = (0.0, 0.3)
        rx, ry, rw, rh = mc.recrop_geometry(x, y, w, h, self.ASPECT, (0, 0), new, "top")
        self.assertEqual((rx, ry, rw), (x, y, w))
        self.assertEqual(rh, mc.window_height(w, self.ASPECT, new))

    def test_content_release_moves_up(self):
        old = (0.2, 0.1)
        w = self.W
        h = mc.window_height(w, self.ASPECT, old)
        x, y = 30, 400
        rx, ry, rw, rh = mc.recrop_geometry(x, y, w, h, self.ASPECT, old, mc.NO_CROP, "content")
        self.assertEqual(ry, y - round(0.2 * w / self.ASPECT))
        self.assertEqual(rh, mc.window_height(w, self.ASPECT, mc.NO_CROP))
        self.assertEqual((rx, rw), (x, w))

    def test_content_new_crop_moves_down(self):
        w = self.W
        h = mc.window_height(w, self.ASPECT, mc.NO_CROP)
        rx, ry, rw, rh = mc.recrop_geometry(0, 100, w, h, self.ASPECT, mc.NO_CROP, (0.1, 0.0), "content")
        self.assertEqual(ry, 100 + round(0.1 * w / self.ASPECT))

    def test_invalid_anchor(self):
        with self.assertRaises(ValueError):
            mc.recrop_geometry(0, 0, 500, 500, 1.0, (0, 0), (0.1, 0), "middle")


class DecodeSizeTest(unittest.TestCase):
    def test_no_crop_matches_fit(self):
        srcs = [(1080, 2400), (1080, 2340), (1440, 3120), (720, 1600), (2400, 1080), (1920, 1080)]
        areas = [(540, 1200), (400, 700), (1000, 500), (333, 777), (1600, 900), (160, 355), (800, 800)]
        for (sw, sh), (aw, ah) in itertools.product(srcs, areas):
            dw, dh = mc.decode_size(sw, sh, mc.NO_CROP, aw, ah)
            fw, fh = _fit(sw, sh, aw, ah)
            with self.subTest(src=(sw, sh), area=(aw, ah)):
                self.assertLessEqual(abs(dh - fh), 1)
                self.assertLessEqual(abs(dw - fw), 1)

    def test_width_wins_when_fits(self):
        # vis rows fit in area height -> scale = area_w/src_w
        self.assertEqual(mc.decode_size(1000, 2000, (0.25, 0.25), 500, 500), (500, 1000))

    def test_height_wins_when_too_tall(self):
        # width scale would show 2000*0.5*0.5=500 rows... use a smaller area_h
        # src 1000x2000 vis 0.5: visible 1000 rows at scale 1; area 1000x400
        # -> scale = 400 / 1000 = 0.4 -> (400, 800)
        self.assertEqual(mc.decode_size(1000, 2000, (0.25, 0.25), 1000, 400), (400, 800))

    def test_tolerance_of_one_px(self):
        # visible would be 501 rows, area_h 500 -> within +1, width wins
        self.assertEqual(mc.decode_size(1000, 1002, (0.0, 0.5), 1000, 500), (1000, 1002))

    def test_min_one(self):
        w, h = mc.decode_size(1000, 1000, (0.0, 0.0), 0, 0)
        self.assertGreaterEqual(w, 1)
        self.assertGreaterEqual(h, 1)


class CropRowsTest(unittest.TestCase):
    def test_always_valid(self):
        crops = [(0, 0), (0.1, 0.2), (0.5, 0.45), (0.95, 0.0), (0.0, 0.95), (0.9, 0.9),
                 (1.0, 1.0), (0.3, 0.0), (2.0, 0.0), (0.0, 2.0)]
        areas = [-5, 0, 1, 2, 3, 10, 50, 100, 1000, 100000]
        for fh in list(range(1, 13)) + [100, 997, 2400, 3120]:
            for crop, area in itertools.product(crops, areas):
                start, stop = mc.crop_rows(fh, crop, area)
                with self.subTest(fh=fh, crop=crop, area=area):
                    self.assertTrue(0 <= start < stop <= fh, (start, stop))

    def test_stale_frame_keeps_true_range(self):
        fh, crop = 1000, (0.1, 0.2)
        self.assertEqual(mc.crop_rows(fh, crop, 300), (round(0.1 * fh), fh - round(0.2 * fh)))
        self.assertEqual(mc.crop_rows(fh, crop, 5000), (100, 800))
        self.assertEqual(mc.crop_rows(fh, mc.NO_CROP, 10), (0, fh))

    def test_snap_to_area_h(self):
        # true range 700 rows (100..800); area_h=701 -> snapped to 701 rows
        self.assertEqual(mc.crop_rows(1000, (0.1, 0.2), 701), (100, 801))
        self.assertEqual(mc.crop_rows(1000, (0.1, 0.2), 699), (100, 799))
        self.assertEqual(mc.crop_rows(1000, (0.1, 0.2), 700), (100, 800))
        # out of tolerance (3) -> untouched
        self.assertEqual(mc.crop_rows(1000, (0.1, 0.2), 703), (100, 800))

    def test_snap_limited_by_frame(self):
        start, stop = mc.crop_rows(1000, (0.0, 0.0), 1001)
        self.assertEqual((start, stop), (0, 1000))


class InvariantGridTest(unittest.TestCase):
    def test_grid(self):
        srcs = [(1080, 2400), (1080, 2340), (1440, 3120), (720, 1600), (2400, 1080)]
        vals = [0, 0.03, 0.1, 0.25, 0.4]
        failures = []
        count = 0
        for (sw, sh) in srcs:
            aspect = sw / sh
            for top, bottom in itertools.product(vals, vals):
                if top + bottom > 0.95:
                    continue
                crop = (top, bottom)
                for W in range(160, 1601, 13):
                    count += 1
                    H = mc.window_height(W, aspect, crop)
                    dw, dh = mc.decode_size(sw, sh, crop, W, H)
                    problems = []
                    if dw != W:
                        problems.append(f"dw={dw}!=W")
                    start, stop = mc.crop_rows(dh, crop, H)
                    vh = stop - start
                    if not (0 <= H - vh <= 1):
                        problems.append(f"H-vh={H - vh} (H={H}, vh={vh})")
                    if abs(start - top * dh) > 1:
                        problems.append(f"start={start} top*dh={top * dh}")
                    if problems:
                        failures.append(((sw, sh), crop, W, problems))
        self.assertGreater(count, 1000)
        self.assertEqual(failures[:20], [], f"{len(failures)} of {count} combinations failed")


class SettingTest(unittest.TestCase):
    SRC = (1080, 2400)

    def good(self, **kw):
        d = {"top": 0.1, "bottom": 0.2, "src": [1080, 2400]}
        d.update(kw)
        return d

    def test_valid(self):
        self.assertEqual(mc.crop_from_setting(self.good(), self.SRC), (0.1, 0.2))
        self.assertEqual(mc.crop_from_setting(self.good(top=0, bottom=1 / 4), self.SRC), (0.0, 0.25))

    def test_src_as_tuple_and_ints(self):
        d = self.good(src=(1080, 2400))
        self.assertEqual(mc.crop_from_setting(d, self.SRC), (0.1, 0.2))

    def test_floats_returned(self):
        r = mc.crop_from_setting(self.good(top=0, bottom=0), self.SRC)
        self.assertEqual(r, (0.0, 0.0))
        self.assertIsInstance(r[0], float)
        r = mc.crop_from_setting(self.good(top=0, bottom=1), self.SRC)
        self.assertEqual(r, mc.NO_CROP)  # 1 > 0.95

    def test_sum_exactly_limit_accepted(self):
        self.assertEqual(mc.crop_from_setting(self.good(top=0.82654, bottom=0.12346), self.SRC),
                         (0.82654, 0.12346))
        self.assertEqual(mc.crop_from_setting(self.good(top=0.5, bottom=0.45), self.SRC), (0.5, 0.45))
        self.assertEqual(mc.crop_from_setting(self.good(top=0.95, bottom=0), self.SRC), (0.95, 0.0))

    def test_sum_over_limit_rejected(self):
        self.assertEqual(mc.crop_from_setting(self.good(top=0.5, bottom=0.46), self.SRC), mc.NO_CROP)
        self.assertEqual(mc.crop_from_setting(self.good(top=0.96, bottom=0), self.SRC), mc.NO_CROP)
        self.assertEqual(mc.crop_from_setting(self.good(top=0.9, bottom=0.9), self.SRC), mc.NO_CROP)

    def test_bad_values(self):
        nan, inf = float("nan"), float("inf")
        bad = [
            None, "x", "", 5, 1.5, [], [0.1, 0.2], True, (),
            self.good(src=[720, 1600]),
            self.good(src=[2400, 1080]),
            self.good(src=[1080]),
            self.good(src=[1080, 2400, 1]),
            self.good(src=None),
            self.good(src="1080x2400"),
            self.good(src=[True, True]),
            self.good(src=["1080", "2400"]),
            self.good(top=True),
            self.good(bottom=True),
            self.good(top=-0.1),
            self.good(bottom=-0.01),
            self.good(top=nan),
            self.good(bottom=nan),
            self.good(top=inf),
            self.good(bottom=-inf),
            self.good(top="0.1"),
            self.good(bottom=None),
            self.good(top=[0.1]),
            {"top": 0.1, "bottom": 0.2},
            {"bottom": 0.2, "src": [1080, 2400]},
            {"top": 0.1, "src": [1080, 2400]},
            {},
        ]
        for v in bad:
            with self.subTest(value=repr(v)):
                self.assertEqual(mc.crop_from_setting(v, self.SRC), mc.NO_CROP)

    def test_bad_src_size_does_not_raise(self):
        for s in [(0, 0), (720, 1600), (1080.0, 2400.0)]:
            r = mc.crop_from_setting(self.good(), s)
            self.assertIn(r, [mc.NO_CROP, (0.1, 0.2)])

    def test_to_setting_none_when_not_cropped(self):
        self.assertIsNone(mc.crop_to_setting(mc.NO_CROP, self.SRC))
        self.assertIsNone(mc.crop_to_setting((0.0, 0.0), self.SRC))

    def test_to_setting_format(self):
        self.assertEqual(mc.crop_to_setting((0.123456789, 0.2), self.SRC),
                         {"top": 0.12346, "bottom": 0.2, "src": [1080, 2400]})
        self.assertEqual(mc.crop_to_setting((0.0, 0.3), self.SRC),
                         {"top": 0.0, "bottom": 0.3, "src": [1080, 2400]})

    def test_roundtrip(self):
        for crop in [(0.1, 0.2), (0.0, 0.3), (0.25, 0.0), (0.123456789, 0.234567891),
                     (0.82654, 0.12346), (0.5, 0.45), (0.9, 0.05), (0.000004, 0.1)]:
            for src in [(1080, 2400), (2400, 1080)]:
                with self.subTest(crop=crop, src=src):
                    saved = mc.crop_to_setting(crop, src)
                    self.assertIsNotNone(saved)
                    back = mc.crop_from_setting(saved, src)
                    self.assertAlmostEqual(back[0], crop[0], delta=5e-6)
                    self.assertAlmostEqual(back[1], crop[1], delta=5e-6)

    def test_roundtrip_at_limit_survives(self):
        # dragged right up to the limit (vis = 5%), saved, loaded: must not vanish
        crop = (0.82654, 0.95 - 0.82654)
        saved = mc.crop_to_setting(crop, self.SRC)
        self.assertNotEqual(mc.crop_from_setting(saved, self.SRC), mc.NO_CROP)

    def test_roundtrip_src_mismatch(self):
        saved = mc.crop_to_setting((0.1, 0.2), (1080, 2400))
        self.assertEqual(mc.crop_from_setting(saved, (1080, 2340)), mc.NO_CROP)

    def test_json_roundtrip(self):
        import json
        saved = json.loads(json.dumps(mc.crop_to_setting((0.1, 0.2), self.SRC)))
        self.assertEqual(mc.crop_from_setting(saved, self.SRC), (0.1, 0.2))


class PurityTest(unittest.TestCase):
    def test_no_tk_or_numpy_imports(self):
        src = (Path(mc.__file__)).read_text(encoding="utf-8")
        pattern = re.compile(r"^\s*(import|from)\s+(tkinter|numpy|PIL|cv2|av)\b", re.M)
        self.assertIsNone(pattern.search(src))

    def test_not_loaded_as_side_effect(self):
        for name in ("tkinter", "numpy"):
            self.assertFalse(hasattr(mc, name))


class AnchorForEdgeTest(unittest.TestCase):
    def test_top_anchors_bottom(self):
        self.assertEqual(mc.anchor_for_edge("top"), "bottom")

    def test_bottom_anchors_top(self):
        self.assertEqual(mc.anchor_for_edge("bottom"), "top")

    def test_invalid_raises(self):
        for bad in ("left", "", None, "TOP", "content", 0):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    mc.anchor_for_edge(bad)


class DragStepTest(unittest.TestCase):
    ASPECTS = (1080 / 2400, 720 / 1600, 16 / 9)
    WIDTHS = (360, 540, 1080)
    CROPS = (mc.NO_CROP, (0.1, 0.2), (0.3, 0.0), (0.0, 0.25))
    EDGES = ("top", "bottom")
    DYS = (-5000, -300, -37.5, -1, 0, 1, 42.25, 300, 5000)

    def cases(self):
        for aspect, w, crop, edge in itertools.product(
            self.ASPECTS, self.WIDTHS, self.CROPS, self.EDGES
        ):
            h = mc.window_height(w, aspect, crop)
            yield aspect, (30, 70, w, h), crop, edge

    def test_dy_zero_returns_start(self):
        for aspect, geo, crop, edge in self.cases():
            with self.subTest(aspect=aspect, geo=geo, crop=crop, edge=edge):
                c, g = mc.drag_step(geo, aspect, crop, edge, 0)
                self.assertEqual(c, crop)
                self.assertEqual(g, geo)

    def test_top_drag_keeps_bottom_edge(self):
        for aspect, geo, crop, _ in self.cases():
            for dy in self.DYS:
                with self.subTest(aspect=aspect, geo=geo, crop=crop, dy=dy):
                    _, g = mc.drag_step(geo, aspect, crop, "top", dy)
                    self.assertEqual(g[1] + g[3], geo[1] + geo[3])

    def test_bottom_drag_keeps_top_edge(self):
        for aspect, geo, crop, _ in self.cases():
            for dy in self.DYS:
                with self.subTest(aspect=aspect, geo=geo, crop=crop, dy=dy):
                    _, g = mc.drag_step(geo, aspect, crop, "bottom", dy)
                    self.assertEqual(g[1], geo[1])

    def test_x_and_width_unchanged(self):
        for aspect, geo, crop, edge in self.cases():
            for dy in self.DYS:
                with self.subTest(aspect=aspect, geo=geo, crop=crop, edge=edge, dy=dy):
                    _, g = mc.drag_step(geo, aspect, crop, edge, dy)
                    self.assertEqual(g[0], geo[0])
                    self.assertEqual(g[2], geo[2])

    def test_min_visible_respected(self):
        for aspect, geo, crop, edge in self.cases():
            full_h = geo[2] / aspect
            floor = max(mc.MIN_VISIBLE_FRACTION, mc.MIN_VISIBLE_PX / full_h)
            for dy in (-100000, -5000, 5000, 100000):
                with self.subTest(aspect=aspect, geo=geo, crop=crop, edge=edge, dy=dy):
                    c, _ = mc.drag_step(geo, aspect, crop, edge, dy)
                    self.assertGreaterEqual(1 - c[0] - c[1], floor - 1e-9)

    def test_drag_back_restores_zero_and_keeps_other_side(self):
        for aspect, geo, _, _ in self.cases():
            with self.subTest(aspect=aspect, geo=geo):
                c, _ = mc.drag_step(geo, aspect, (0.2, 0.1), "top", -100000)
                self.assertEqual(c, (0.0, 0.1))
                c, _ = mc.drag_step(geo, aspect, (0.2, 0.1), "bottom", 100000)
                self.assertEqual(c, (0.2, 0.0))

    def test_other_side_unchanged(self):
        for aspect, geo, crop, edge in self.cases():
            idx = 1 if edge == "top" else 0
            for dy in self.DYS:
                with self.subTest(aspect=aspect, geo=geo, crop=crop, edge=edge, dy=dy):
                    c, _ = mc.drag_step(geo, aspect, crop, edge, dy)
                    self.assertEqual(c[idx], crop[idx])

    def test_height_matches_window_height(self):
        for aspect, geo, crop, edge in self.cases():
            for dy in self.DYS:
                with self.subTest(aspect=aspect, geo=geo, crop=crop, edge=edge, dy=dy):
                    c, g = mc.drag_step(geo, aspect, crop, edge, dy)
                    self.assertEqual(g[3], mc.window_height(geo[2], aspect, c))

    def test_composition_matches_primitives(self):
        for aspect, geo, crop, edge in self.cases():
            x, y, w, h = geo
            for dy in self.DYS:
                with self.subTest(aspect=aspect, geo=geo, crop=crop, edge=edge, dy=dy):
                    exp_c = mc.drag_crop(crop, edge, dy, w / aspect)
                    exp_g = mc.recrop_geometry(
                        x, y, w, h, aspect, crop, exp_c, mc.anchor_for_edge(edge)
                    )
                    self.assertEqual(mc.drag_step(geo, aspect, crop, edge, dy), (exp_c, exp_g))

    def test_invalid_edge_raises(self):
        with self.assertRaises(ValueError):
            mc.drag_step((0, 0, 540, 1200), 0.45, mc.NO_CROP, "left", 10)

    def test_custom_min_visible_px(self):
        geo = (0, 0, 540, mc.window_height(540, 0.45, mc.NO_CROP))
        c, _ = mc.drag_step(geo, 0.45, mc.NO_CROP, "top", 100000, min_visible_px=300)
        self.assertAlmostEqual(1 - c[0], 300 / (540 / 0.45), places=9)


class UpdatedCropSettingTest(unittest.TestCase):
    PORTRAIT = (1080, 2400)
    LANDSCAPE = (2400, 1080)

    def saved_portrait(self):
        return {"top": 0.1, "bottom": 0.2, "src": [1080, 2400]}

    def test_cropped_gives_new_value(self):
        r = mc.updated_crop_setting(None, (0.1, 0.2), self.LANDSCAPE)
        self.assertEqual(r, mc.crop_to_setting((0.1, 0.2), self.LANDSCAPE))
        self.assertEqual(r["src"], [2400, 1080])

    def test_not_cropped_same_src_returns_none(self):
        saved = self.saved_portrait()
        self.assertIsNone(mc.updated_crop_setting(saved, mc.NO_CROP, self.PORTRAIT))

    def test_not_cropped_other_src_keeps_saved(self):
        saved = self.saved_portrait()
        r = mc.updated_crop_setting(saved, mc.NO_CROP, self.LANDSCAPE)
        self.assertIs(r, saved)

    def test_not_cropped_invalid_saved_returns_none(self):
        nan = float("nan")
        bad = [
            None,
            "x",
            [1, 2],
            {},
            {"top": 0.1, "bottom": 0.2},
            {"top": 0.1, "bottom": 0.2, "src": [nan, 2400]},
            {"top": 0.1, "bottom": 0.2, "src": [1080]},
            {"top": 0.1, "bottom": 0.2, "src": ["a", "b"]},
            {"top": nan, "bottom": 0.2, "src": [1080, 2400]},
            {"top": -0.1, "bottom": 0.2, "src": [1080, 2400]},
            {"top": 0.6, "bottom": 0.6, "src": [1080, 2400]},
            {"top": 0.0, "bottom": 0.0, "src": [1080, 2400]},
        ]
        for saved in bad:
            with self.subTest(saved=saved):
                self.assertIsNone(mc.updated_crop_setting(saved, mc.NO_CROP, self.LANDSCAPE))

    def test_cropped_overwrites_other_src(self):
        saved = self.saved_portrait()
        r = mc.updated_crop_setting(saved, (0.3, 0.1), self.LANDSCAPE)
        self.assertEqual(r, mc.crop_to_setting((0.3, 0.1), self.LANDSCAPE))
        self.assertEqual(r["src"], [2400, 1080])
        self.assertEqual(saved, self.saved_portrait())


if __name__ == "__main__":
    unittest.main()
