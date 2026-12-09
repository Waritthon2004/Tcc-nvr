# Copyright (c) 2026 OpenNVR
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
"""Scan recordings: a synthetic recorded clip is read through a fake
recordings API and each box is filed at the time it was recorded."""
from __future__ import annotations

import datetime as dt
import time

import cv2
import numpy as np
import pytest
import zxingcpp

from barcode_capture import AppConfig, BarcodeCapture
from opennvr_app_sdk.testing import RecorderChannel, app_config

pytestmark = pytest.mark.filterwarnings("ignore:write_barcode:DeprecationWarning")

W, H, FPS = 1280, 720, 25


def clip(path: str, seconds: float = 4.0) -> None:
    """A box label sliding left to right across the frame, like a conveyor."""
    code = np.array(zxingcpp.write_barcode(zxingcpp.BarcodeFormat.Code128, "BOX-0001", width=360, height=120))
    code = cv2.cvtColor(code, cv2.COLOR_GRAY2BGR)
    out = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), FPS, (W, H))
    n = int(seconds * FPS)
    for i in range(n):
        f = np.full((H, W, 3), (90, 120, 150), np.uint8)
        x = int(20 + (W - code.shape[1] - 40) * i / (n - 1))
        f[300:300 + code.shape[0], x:x + code.shape[1]] = code
        out.write(f)
    out.release()


class FakeRecordings:
    def __init__(self, path: str) -> None:
        self.path, self.asked = path, []

    def url(self, start, duration):
        self.asked.append((start, duration))
        return self.path if len(self.asked) == 1 else None   # only the first minute exists


class FakeNVR:
    def __init__(self, path: str) -> None:
        self.rec = FakeRecordings(path)

    def recordings(self, camera):
        return self.rec


def test_scan_files_each_box_at_its_recorded_time(tmp_path):
    path = str(tmp_path / "rec.mp4")
    clip(path)
    cfg = app_config(**{**AppConfig().__dict__, "attach_photos": False, "source": "snapshot",
                        "min_length_px": 100, "decode_workers": 2})
    rec = RecorderChannel()
    app = BarcodeCapture(cfg, rec.dispatcher(), frame_source=None, cameras=[], poll_interval_seconds=1)
    app._nvr = FakeNVR(path)
    start = "2026-12-09 11:34:00"
    out = app.on_action("scan_recordings", {"camera": "2", "start": start, "minutes": 0.5,
                                            "sample_fps": 12.5})
    assert out["status"] == "started" and out["camera"] == "cam2"
    job = app._scans[0]
    for _ in range(300):
        if job.status not in ("queued", "running"):
            break
        time.sleep(0.1)
    assert job.status == "done", job.row()
    assert [a.evidence["barcode"] for a in rec.alerts] == ["BOX-0001"]     # one box, one event
    a = rec.alerts[0]
    assert "recording" in a.tags and a.evidence["recorded_at"].startswith("2026-12-09T11:34:00")
    fired = dt.datetime.fromisoformat(a.fired_at)
    assert fired.astimezone(dt.timezone(dt.timedelta(hours=7))).strftime("%H:%M") == "11:34"
    assert app.state_snapshot()["scans"][0]["codes"] == 1
    assert app.state_snapshot()["today"]["codes"] == 0              # the live counters are untouched


def test_scan_refuses_bad_requests():
    cfg = app_config(**{**AppConfig().__dict__, "source": "snapshot"})
    app = BarcodeCapture(cfg, RecorderChannel().dispatcher(), frame_source=None, cameras=[],
                         poll_interval_seconds=1)
    with pytest.raises(ValueError):
        app.on_action("scan_recordings", {"camera": "two", "start": "2026-12-09 11:00"})
    with pytest.raises(ValueError):
        app.on_action("scan_recordings", {"camera": "2", "start": "yesterday"})
    with pytest.raises(ValueError):
        app.on_action("scan_recordings", {"camera": "2", "start": "2099-01-01 00:00"})   # not recorded yet
    with pytest.raises(KeyError):
        app.on_action("no_such_action", {})


class EveryMinute(FakeRecordings):
    """Every minute is recorded (the same clip)."""

    def url(self, start, duration):
        self.asked.append((start, duration))
        return self.path


def test_recordings_mode_follows_each_minute_and_keeps_its_place(tmp_path, monkeypatch):
    from barcode_capture import AutoScan
    path = str(tmp_path / "rec.mp4")
    clip(path)
    monkeypatch.setenv("BARCODE_STATE_DIR", str(tmp_path))
    cfg = app_config(**{**AppConfig().__dict__, "attach_photos": False, "source": "recordings",
                        "min_length_px": 100, "decode_workers": 2, "recordings_delay_seconds": 90})
    rec = RecorderChannel()
    app = BarcodeCapture(cfg, rec.dispatcher(), frame_source=None, cameras=[], poll_interval_seconds=1)
    nvr = FakeNVR(path)
    nvr.rec = EveryMinute(path)
    app._nvr = nvr
    tz = dt.timezone(dt.timedelta(hours=7))
    now = [dt.datetime(2026, 12, 9, 11, 36, 40, tzinfo=tz)]
    app._wall = lambda: now[0]

    job = AutoScan(app, "cam2")
    assert job.start_at.strftime("%H:%M:%S") == "11:34:00"      # 90 s delay + the minute being written
    job.start()
    for _ in range(300):                                        # 11:34 is ready; 11:35 is not yet
        if job.end_at.minute == 35:
            break
        time.sleep(0.05)
    assert job.end_at.strftime("%H:%M") == "11:35"
    time.sleep(0.3)
    assert len(nvr.rec.asked) == 1                              # waits for 11:35's file to finish
    assert [a.evidence["barcode"] for a in rec.alerts] == ["BOX-0001"]
    assert app.state_snapshot()["today"]["codes"] == 1          # recordings mode feeds the dashboard
    job.stop()
    job._thread.join(10)
    assert (tmp_path / "cursor-cam2.txt").read_text().startswith("2026-12-09T11:35:00")

    now[0] += dt.timedelta(minutes=5)                           # restart later: carries on from 11:35
    assert AutoScan(app, "cam2").start_at.strftime("%H:%M") == "11:35"
    now[0] += dt.timedelta(hours=3)                             # long off: at most catch_up_minutes back
    assert AutoScan(app, "cam2").start_at == (now[0] - dt.timedelta(minutes=61, seconds=30)).replace(second=0)


class VisitNVR(FakeNVR):
    def __init__(self, path):
        super().__init__(path)
        self.visits, self.saved = [], 0

    def save_evidence(self, jpeg):
        self.saved += 1
        return f"ab/{self.saved:064x}.jpg"

    def record_visit(self, camera, label, started_at, **kw):
        self.visits.append({"camera": camera, "label": label, "started_at": started_at, **kw})
        return len(self.visits)


def test_each_box_is_also_a_search_visit(tmp_path):
    path = str(tmp_path / "rec.mp4")
    clip(path)
    cfg = app_config(**{**AppConfig().__dict__, "attach_photos": False, "source": "snapshot",
                        "min_length_px": 100, "decode_workers": 2})
    rec = RecorderChannel()
    app = BarcodeCapture(cfg, rec.dispatcher(), frame_source=None, cameras=[], poll_interval_seconds=1)
    app._nvr = nvr = VisitNVR(path)
    app.on_action("scan_recordings", {"camera": "2", "start": "2026-12-09 11:34:00", "minutes": 0.5})
    job = app._scans[0]
    for _ in range(300):
        if job.status not in ("queued", "running"):
            break
        time.sleep(0.1)
    assert job.status == "done", job.row()
    [v] = nvr.visits
    assert v["label"] == "barcode" and v["camera"] == "cam2"
    assert v["claims"] == {"barcode": "BOX-0001", "barcode_format": "code128"}
    assert v["evidence_path"] and v["scene_evidence_path"]          # the photos go to the visit
    assert v["started_at"].startswith("2026-12-09T04:34:0")          # 11:34 Bangkok, in UTC
    assert rec.alerts[0].images == {}                                # attach_photos off: the event has none
