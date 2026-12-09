# Copyright (c) 2026 OpenNVR
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
"""The Tracker: votes per label as it moves — boxes on a conveyor."""
from __future__ import annotations

import numpy as np

import barcode_engine as engine

FPS = 12.0
DT = 1.0 / FPS


def read(text, x, y=500.0, fmt="EAN13", length=220):
    pts = np.array([[x, y], [x + length, y], [x + length, y + 40], [x, y + 40]], dtype=np.float32)
    return {"text": text, "format": fmt, "pts": pts}


def run(tracker, frames, t0=0.0):
    """frames: list of lists of reads, one list per frame at FPS."""
    filed, closed = [], []
    for i, reads in enumerate(frames):
        f, c = tracker.update(reads, t0 + i * DT)
        filed += [(t.filed, t.id) for t, _ in f]
        closed += c
    return filed, closed


def test_a_label_moving_across_the_frame_is_confirmed_once():
    """1 m/s on a ~1 m wide view of 2560 px: ~210 px between frames at 12 fps.
    The old spot-based Voter never gathered 3 votes for this."""
    tr = engine.Tracker(votes=3, share=0.7, max_speed_px_s=3000)
    frames = [[read("6941264094692", 100 + i * 210)] for i in range(10)]
    filed, _ = run(tr, frames)
    assert [v for v, _ in filed] == ["6941264094692"]


def test_a_misread_on_a_moving_label_is_outvoted():
    tr = engine.Tracker(votes=3, share=0.7, max_speed_px_s=3000)
    texts = ["6941264094692", "6941284092692", "6941264094692", "6941264094692", "6941264094692"]
    filed, _ = run(tr, [[read(t, 100 + i * 150)] for i, t in enumerate(texts)])
    assert [v for v, _ in filed] == ["6941264094692"]
    assert len(tr.tracks) == 1


def test_two_labels_side_by_side_on_one_box_stay_two_tracks():
    tr = engine.Tracker(votes=3, share=0.7, max_speed_px_s=3000)
    frames = [[read("AG3201899", 300 + i * 150, fmt="Code128"),
               read("(30)1802041", 750 + i * 150, fmt="Code128")] for i in range(5)]
    filed, _ = run(tr, frames)
    assert sorted(v for v, _ in filed) == ["(30)1802041", "AG3201899"]


def test_successive_boxes_with_the_same_code_are_each_filed():
    """Identical products: same EAN on every box, 2 s apart."""
    tr = engine.Tracker(votes=3, share=0.7, max_speed_px_s=3000, timeout=0.5, repeat=1.0)
    box = [[read("8850999220017", 200 + i * 200)] for i in range(8)]   # ~0.67 s in view
    gap = [[] for _ in range(16)]                                      # ~1.33 s empty belt
    filed, _ = run(tr, box + gap + box + gap + box)
    assert [v for v, _ in filed] == ["8850999220017"] * 3
    assert len({tid for _, tid in filed}) == 3


def test_a_box_held_still_is_filed_once_even_through_a_short_flicker():
    tr = engine.Tracker(votes=3, share=0.7, max_speed_px_s=3000, timeout=1.0, repeat=3.0)
    still = [[read("AG3201899", 900, fmt="Code128")] for _ in range(12)]
    blink = [[] for _ in range(15)]                    # 1.25 s unread: the track closes
    filed, _ = run(tr, still + blink + still)
    assert [v for v, _ in filed] == ["AG3201899"]      # reappearing within repeat: same box


def test_a_label_too_blurred_to_agree_is_reported_as_closed_unfiled():
    tr = engine.Tracker(votes=3, share=0.7, max_speed_px_s=3000, timeout=0.5)
    texts = ["111", "222", "333", "111"]
    filed, closed = run(tr, [[read(t, 100 + i * 200, fmt="Code128")] for i, t in enumerate(texts)]
                        + [[] for _ in range(10)])
    assert filed == []                                   # never a value from a blur
    assert closed and all(t.filed is None for t in closed)


def test_two_codes_on_one_moving_box_are_both_filed():
    """A label carries two codes ~390 px apart; some frames read only one.
    The other must not be pulled into its track by the movement allowance."""
    tr = engine.Tracker(votes=3, share=0.7, max_speed_px_s=3000, timeout=1.0)
    frames = []
    for i in range(12):
        x = 100 + i * 30
        both = [read("AAA111", x, fmt="Code128"), read("BBB222", x + 390, fmt="Code128")]
        frames.append(both if i % 3 == 0 else both[1:] if i % 3 == 1 else both[:1])
    filed, _ = run(tr, frames + [[] for _ in range(20)])
    assert sorted(v for v, _ in filed) == ["AAA111", "BBB222"]
