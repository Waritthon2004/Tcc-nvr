# Copyright (c) 2026 OpenNVR
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
"""Decoding, the read area, the vote that keeps misreads out, and the
events the app files — driven with synthetic labels, no broker, no core."""
from __future__ import annotations

import numpy as np
import pytest
import zxingcpp
import cv2

import barcode_engine as engine
from barcode_capture import AppConfig, BarcodeCapture
from opennvr_app_sdk.testing import RecorderChannel, app_config

W, H = 1920, 1080

pytestmark = pytest.mark.filterwarnings("ignore:write_barcode:DeprecationWarning")


def code(fmt, text: str, width: int) -> np.ndarray:
    height = width if fmt == zxingcpp.BarcodeFormat.QRCode else width // 3
    img = np.array(zxingcpp.write_barcode(fmt, text, width=width, height=height))
    return cv2.cvtColor(img, cv2.COLOR_GRAY2BGR) if img.ndim == 2 else img


def scene(*codes: tuple[np.ndarray, int, int]) -> np.ndarray:
    """A brown 'box' with white labels pasted at (x, y)."""
    s = np.full((H, W, 3), (90, 120, 150), np.uint8)
    for img, x, y in codes:
        s[y:y + img.shape[0], x:x + img.shape[1]] = img
    return s


def jpeg(img: np.ndarray) -> bytes:
    return engine.to_jpeg(img, 92)


EAN = code(zxingcpp.BarcodeFormat.EAN13, "8850999220017", 420)
C128 = code(zxingcpp.BarcodeFormat.Code128, "AG3201899", 360)
LABEL = scene((EAN, 700, 400), (C128, 700, 700))   # EAN is 452x220, C128 396x150


# ── engine ────────────────────────────────────────────────────────────


def test_decode_reads_every_code_on_a_label():
    texts = {r["text"] for r in engine.decode(LABEL)}
    assert texts == {"8850999220017", "AG3201899"}


def test_decode_inside_a_read_area_reports_frame_coordinates():
    reads = engine.decode(LABEL, roi=(650, 350, 600, 550))
    by_text = {r["text"]: r for r in reads}
    assert set(by_text) == {"8850999220017", "AG3201899"}
    cx, cy = by_text["8850999220017"]["pts"].mean(axis=0)
    assert 700 < cx < 1152 and 400 < cy < 620          # where it was pasted, not ROI-relative


def test_a_code_outside_the_read_area_is_not_read():
    reads = engine.decode(LABEL, roi=(0, 0, 500, 300))
    assert reads == []


def test_formats_filter():
    reads = engine.decode(LABEL, formats=engine.parse_formats("Code128"))
    assert {r["text"] for r in reads} == {"AG3201899"}


def test_roi_from_polygon_accepts_normalized_and_pixels_and_rejects_junk():
    assert engine.roi_from_polygon([[0.25, 0.5], [0.75, 0.5], [0.75, 1.0]], 1000, 800) == (250, 400, 500, 400)
    assert engine.roi_from_polygon([[100, 50], [300, 50], [300, 250]], 1000, 800) == (100, 50, 200, 200)
    assert engine.roi_from_polygon(None, 1000, 800) is None
    assert engine.roi_from_polygon([[0.1, 0.1], [0.2, 0.2]], 1000, 800) is None   # two points
    assert engine.roi_from_polygon([["a", 1], [2, 3], [4, 5]], 1000, 800) is None


def _read(text, x=500.0, fmt="EAN13", length=200):
    pts = np.array([[x, 100], [x + length, 100], [x + length, 130], [x, 130]], dtype=np.float32)
    return {"text": text, "format": fmt, "pts": pts, "length": length}


def test_voter_keeps_a_check_digit_valid_misread_out():
    """The pattern seen on the real camera: the true EAN dominates, a wrong
    value that passes the check digit turns up now and then."""
    v = engine.Voter(window=3, votes=3, share=0.7, cooldown=10)
    seq = ["6941264094692"] * 2 + ["6941284092692"] + ["6941264094692"] * 6 + ["7941263094692"]
    confirmed = []
    for i, text in enumerate(seq):
        best, _ = v.add(_read(text), i * 0.1)
        if best:
            confirmed.append(best["text"])
    assert confirmed == ["6941264094692"]


def test_voter_refuses_when_reads_disagree_too_much():
    v = engine.Voter(window=3, votes=3, share=0.7, cooldown=10)
    for i, text in enumerate(["A1", "B2", "A1", "B2", "A1", "B2"]):
        best, _ = v.add(_read(text, fmt="Code128"), i * 0.1)
        assert best is None


def test_voter_keeps_two_labels_at_different_spots_apart():
    v = engine.Voter(window=3, votes=3, share=0.7, cooldown=10)
    got = []
    for i in range(3):
        for text, x in (("LEFT", 100.0), ("RIGHT", 1200.0)):
            best, _ = v.add(_read(text, x=x, fmt="Code128"), i * 0.1)
            if best:
                got.append(best["text"])
    assert sorted(got) == ["LEFT", "RIGHT"]


def test_voter_waits_out_the_cooldown_before_confirming_again():
    v = engine.Voter(window=3, votes=1, share=0.5, cooldown=10)
    assert v.add(_read("X"), 0)[0] is not None
    best, info = v.add(_read("X"), 5)
    assert best is None and info.get("repeat")
    assert v.add(_read("X"), 11)[0] is not None


# ── the app ───────────────────────────────────────────────────────────


class Source:
    def __init__(self) -> None:
        self.frames: dict[str, bytes] = {}

    def get_frame(self, camera_id: str) -> bytes | None:
        return self.frames.get(camera_id)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def make_app(**overrides):
    # These tests hand the app stills, as snapshot mode does.
    base = {**AppConfig().__dict__, "attach_photos": False, "opennvr_url": None,
            "source": "snapshot", **overrides}
    cfg = app_config(**base)
    rec = RecorderChannel()
    src = Source()
    app = BarcodeCapture(cfg, rec.dispatcher(), frame_source=src, cameras=["cam1"],
                         poll_interval_seconds=0.2)
    clock = Clock()
    app._clock = clock
    return app, rec, src, clock


def run(app, src, clock, frame: bytes, n: int, step: float = 0.3):
    for _ in range(n):
        src.frames["cam1"] = frame
        app.handle_tick()
        clock.t += step


def test_files_each_code_once_after_the_vote():
    app, rec, src, clock = make_app()
    run(app, src, clock, jpeg(LABEL), 8)
    by_code = {a.evidence["barcode"]: a for a in rec.alerts}
    assert set(by_code) == {"8850999220017", "AG3201899"}
    a = by_code["8850999220017"]
    assert a.alert_type == "barcode_read" and a.camera_id == "cam1" and a.severity == "low"
    assert a.evidence["format"] == "EAN13" and a.evidence["votes"] >= 3
    state = app.state_snapshot()
    assert state["today"]["codes"] == 2 and state["today"]["unique"] == 2
    assert state["per_camera"][0]["looks"] == 8 and len(state["gallery"]) == 2


def test_the_same_code_is_not_filed_again_within_repeat_seconds():
    app, rec, src, clock = make_app(repeat_seconds=30)
    run(app, src, clock, jpeg(LABEL), 30)                # 9 s of the same box
    assert len(rec.alerts) == 2
    clock.t += 31
    run(app, src, clock, jpeg(LABEL), 4)
    assert len(rec.alerts) == 4


def test_codes_shorter_than_min_length_are_ignored():
    small = scene((code(zxingcpp.BarcodeFormat.EAN13, "8850999220017", 150), 900, 500))
    app, rec, src, clock = make_app(min_length_px=190)
    run(app, src, clock, jpeg(small), 6)
    assert rec.alerts == []
    assert app.state_snapshot()["per_camera"][0]["too_small"] > 0


def test_a_drawn_read_area_arrives_live_and_limits_the_search():
    app, rec, src, clock = make_app()
    # Only the Code128 lies inside this area (normalized, as the catalog sends it).
    area = [[600 / W, 660 / H], [1150 / W, 660 / H], [1150 / W, 900 / H], [600 / W, 900 / H]]
    app.on_config_update({"read_area": {"1": area}})
    run(app, src, clock, jpeg(LABEL), 6)
    assert {a.evidence["barcode"] for a in rec.alerts} == {"AG3201899"}
    assert app.state_snapshot()["per_camera"][0]["read_area"] == "drawn"


def test_bad_live_edits_are_skipped_and_good_ones_apply():
    app, *_ = make_app()
    app.on_config_update({"votes": 0, "vote_share": 0.8, "formats": "NotAType"})
    assert app.cfg.votes == 3 and app.cfg.vote_share == 0.8 and app.cfg.formats == ""


def test_config_validation():
    with pytest.raises(ValueError):
        AppConfig(rotate_photos=45)
    with pytest.raises(ValueError):
        AppConfig(vote_share=0)
    with pytest.raises(ValueError):
        AppConfig(alert_severity="loud")


class FakeOverlay:
    def __init__(self) -> None:
        self.sent: list[tuple[str, list]] = []

    def publish_overlay(self, camera_id, boxes, *, frame=None, seq=None):
        self.sent.append((camera_id, boxes))
        return True


def test_live_tags_follow_the_vote_and_clear_when_the_box_leaves():
    app, rec, src, clock = make_app()
    app._overlay = FakeOverlay()
    run(app, src, clock, jpeg(LABEL), 4)
    labels = [b["label"] for _, boxes in app._overlay.sent for b in boxes]
    assert any(l.startswith("8850999220017  (1/3)") for l in labels)       # still voting
    assert any(l == "✓ EAN13 8850999220017" for l in labels)          # confirmed
    last = app._overlay.sent[-1][1]
    assert all(0 <= v <= 1 for b in last for v in b["box"])                # normalized
    empty = scene()
    run(app, src, clock, jpeg(empty), 3)
    assert app._overlay.sent[-1][1] == []                                  # cleared once
    n = len(app._overlay.sent)
    run(app, src, clock, jpeg(empty), 3)
    assert len(app._overlay.sent) == n                                     # then quiet


def test_live_tags_can_be_switched_off():
    app, rec, src, clock = make_app(live_tags=False)
    app._overlay = FakeOverlay()
    run(app, src, clock, jpeg(LABEL), 4)
    assert app._overlay.sent == [] and len(rec.alerts) == 2


def test_closeup_margin_widens_the_close_up_photo():
    pts = np.array([[1000, 500], [1200, 500], [1200, 530], [1000, 530]])
    tight = engine.crop_code(LABEL, pts, 0.35)
    wide = engine.crop_code(LABEL, pts, 0.8)
    # boundingRect counts both edges: the code is 201 px wide.
    assert tight.shape[1] == 201 + 2 * 70 and wide.shape[1] == 201 + 2 * 160
    app, *_ = make_app()
    app.on_config_update({"closeup_margin": 1.5})
    assert app.cfg.closeup_margin == 1.5
    app.on_config_update({"closeup_margin": 99})            # out of range: ignored
    assert app.cfg.closeup_margin == 1.5
