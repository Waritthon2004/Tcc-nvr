# Copyright (c) 2026 OpenNVR
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
"""
barcode-capture — reads the barcodes on boxes in front of a camera and
files each one, with a photo, as an OpenNVR event.

No model runs. Every ``poll_interval_seconds`` the app fetches the newest
frame of each picked camera through core, searches the drawn read area
(the ROI) with zxing-cpp, and confirms a value only when repeated reads of
the same label agree (see barcode_engine.Voter). Each confirmed code
raises one ``barcode_read`` event carrying the value, its format, the
whole scene and a close-up of the code.

Run::

    python barcode_capture.py --config config.yml           # daemon
    python barcode_capture.py --config config.yml --once    # one pass
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import datetime as _dt
import logging
import os
import signal
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field
from typing import Any, Iterable

import cv2
import numpy as np

from opennvr_app_sdk import (
    Action,
    Alert,
    AlertType,
    AppManifest,
    BaseAppConfig,
    CoreSnapshotSource,
    FrameApp,
    FrameSource,
    Param,
    StateView,
    build_dispatcher,
    build_frame_source,
    load_app_config,
)
from opennvr_app_sdk.domain_events import DomainEventPublisher
from opennvr_app_sdk.alerts import AlertSource

import barcode_engine as engine

logger = logging.getLogger("barcode-capture")

APP_ID = "barcode-capture"
#: Live-view layers; a viewer can switch each off as a whole.
LAYER_CONFIRMED, LAYER_READING, LAYER_SMALL, LAYER_AREA = (
    "Barcodes", "Reading", "Too small", "Read area")
SEVERITIES = ("low", "medium", "high", "critical")


MANIFEST = AppManifest(
    id=APP_ID,
    name="Barcode Capture",
    version="1.0.0",
    category="operations",
    summary=(
        "Reads the barcodes on boxes in front of a camera and files each one, "
        "with a photo of the scene and a close-up of the code, as an event. "
        "Repeated reads must agree before a value counts, so a blurred "
        "misread is not recorded."
    ),
    requires_tasks=[],
    # Draws each code, with its value, over the live video (the operator
    # allows it per app in the App Catalog; off by default).
    overlay=True,
    # Declaring a capability is what grants publish rights on
    # opennvr.events.> — without it the bus refuses overlay.boxes.v1.
    provides=["barcode_reads"],
    params=[
        Param("read_area", "geometry.polygon", per_camera=True,
              description="Where boxes are presented. Codes are searched here only, and "
                          "enlarged 2x, which is what lets small labels read. Whole frame when not drawn "
                          "(slower, and small codes may be missed)."),
        Param("source", str, default="stream", choices=["stream", "snapshot", "recordings"],
              description="stream: read the camera's video continuously (10-20 looks a second, "
                          "needed for boxes on a conveyor). snapshot: one still at a time (~3 a second, "
                          "less CPU; boxes held still only). recordings: read each recorded minute "
                          "automatically, recordings_delay_seconds behind live, and catch up after a "
                          "restart (the camera must be recording)."),
        Param("stream_fps", float, default=12.0,
              description="stream / recordings: frames a second taken from the video."),
        Param("recordings_delay_seconds", int, default=90,
              description="recordings: how far behind live to read, so each minute's file is complete."),
        Param("catch_up_minutes", int, default=60,
              description="recordings: after the app was off, read back at most this far."),
        Param("stream_width", int, default=2560,
              description="stream: frame width in pixels. Keep the camera's full width: barcodes need it."),
        Param("decode_workers", int, default=3,
              description="stream: frames decoded in parallel per camera."),
        Param("poll_interval_seconds", float, default=0.2,
              description="snapshot: pause between looks at each camera."),
        Param("formats", str, default="",
              description="Only these code types, e.g. EAN13,Code128,QRCode. Empty: every type."),
        Param("min_length_px", int, default=170,
              description="Ignore codes shorter than this in the picture. Narrow bars misread; "
                          "EAN-13 needs about 190 px (2 px per bar)."),
        Param("votes", int, default=3,
              description="Reads of the same value needed before it counts."),
        Param("vote_share", float, default=0.7,
              description="Share of the reads of that label the value must have (0-1)."),
        Param("max_speed_px_s", float, default=3000.0,
              description="How fast a label may move across the picture, in pixels a second. "
                          "Reads are followed as one label within this; raise it for a fast conveyor."),
        Param("track_timeout_seconds", float, default=1.0,
              description="A label not read for this long has left: its box is finished."),
        Param("repeat_seconds", float, default=3.0,
              description="A label that reappears with a code filed this recently on the same camera "
                          "is the same box seen again, not a new one. Lower it if identical boxes "
                          "follow each other closer than this."),
        Param("rotate_photos", int, default=0, choices=[0, 90, 180, 270],
              description="Turn the saved photos clockwise, for a camera mounted upside down (180)."),
        Param("alert_severity", str, default="low", choices=list(SEVERITIES),
              description="Severity of a barcode_read event."),
        Param("closeup_margin", float, default=0.8,
              description="How much of the label around the code the close-up photo takes in, "
                          "as a multiple of the code's length on every side (0.35 tight, 0.8 the label, "
                          "2 a wide view)."),
        Param("attach_photos", bool, default=True,
              description="Attach the scene and a close-up of the code to each event."),
        Param("timezone", str, default="Asia/Bangkok",
              description="Time zone the start of a recording scan is typed in."),
        Param("search_visits", bool, default=True,
              description="Also file each box as a 'barcode' visit, so the Search page finds it like a "
                          "person or a car: type 'barcode', or the code itself."),
        Param("live_tags", bool, default=True,
              description="Tag each code with its value on the live video, as it is read. "
                          "An administrator must also allow this app's overlay in the App Catalog."),
    ],
    actions=[
        Action(
            "scan_recordings", "Scan recordings",
            description=("Read the barcodes in recorded video and file each box as a barcode_read "
                         "event at the time it was recorded (tagged 'recording'). Runs in the "
                         "background; progress shows under Recording scans. Uses the camera's read area."),
            confirm=True,
            params=[
                Param("camera", str, required=True,
                      description="The camera, e.g. cam2 (or just 2)."),
                Param("start", str, required=True,
                      description="Where to start, local time: YYYY-MM-DD HH:MM[:SS]."),
                Param("minutes", float, default=10.0,
                      description="How much video to read, from the start (max 480)."),
                Param("sample_fps", float, default=12.5,
                      description="Frames a second read from the video (recordings are 25)."),
            ],
        ),
    ],
    emits=[
        AlertType("barcode_read", "low", "A barcode was read and confirmed by repeated reads."),
    ],
    state_schema=[
        StateView("codes_today", "Codes filed today", kind="metric", path="today.codes"),
        StateView("unique_today", "Different codes today", kind="metric", path="today.unique"),
        StateView("rejected_today", "Labels not confirmed today", kind="metric", path="today.rejected",
                  description="Labels read but never confirmed: a misread the vote kept out, or a box "
                              "that passed too fast or too blurred to agree on."),
        StateView("per_camera", "Per camera", kind="table", path="per_camera",
                  columns=["camera", "source", "looks_per_s", "last_code", "last_format", "last_at",
                           "looks", "reads", "too_small", "ms_per_look", "read_area", "error"]),
        StateView("scans", "Recording scans", kind="table", path="scans",
                  columns=["job", "camera", "from", "to", "status", "done_pct", "codes", "speed", "error"]),
        StateView("recent", "Recent codes", kind="log", path="recent", limit=20),
        StateView("gallery", "Close-ups", kind="gallery", path="gallery", limit=8),
    ],
)


# ── config ────────────────────────────────────────────────────────────


@dataclass
class AppConfig(BaseAppConfig):
    source: str = "stream"
    stream_fps: float = 12.0
    recordings_delay_seconds: int = 90
    catch_up_minutes: int = 60
    stream_width: int = 2560
    decode_workers: int = 3
    poll_interval_seconds: float = 0.2
    formats: str = ""
    min_length_px: int = 170
    votes: int = 3
    vote_share: float = 0.7
    max_speed_px_s: float = 3000.0
    track_timeout_seconds: float = 1.0
    repeat_seconds: float = 3.0
    rotate_photos: int = 0
    alert_severity: str = "low"
    closeup_margin: float = 0.8
    timezone: str = "Asia/Bangkok"
    attach_photos: bool = True
    search_visits: bool = True
    live_tags: bool = True
    #: Standalone only: ``[{camera_id, frame_url, read_area?}]``. On a compose
    #: install the picked cameras are fetched through core instead.
    cameras: list = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0")
        if int(self.votes) < 1:
            raise ValueError("votes must be at least 1")
        if not (0 < float(self.vote_share) <= 1):
            raise ValueError("vote_share must be between 0 and 1")
        if self.source not in ("stream", "snapshot", "recordings"):
            raise ValueError("source must be stream, snapshot or recordings")
        if not (30 <= int(self.recordings_delay_seconds) <= 3600):
            raise ValueError("recordings_delay_seconds must be 30-3600")
        if not (0 <= int(self.catch_up_minutes) <= 1440):
            raise ValueError("catch_up_minutes must be 0-1440")
        if not (0 < float(self.stream_fps) <= 30):
            raise ValueError("stream_fps must be between 0 and 30")
        if int(self.stream_width) < 320:
            raise ValueError("stream_width must be at least 320")
        if not (1 <= int(self.decode_workers) <= 8):
            raise ValueError("decode_workers must be 1-8")
        if float(self.max_speed_px_s) < 0 or float(self.track_timeout_seconds) <= 0:
            raise ValueError("max_speed_px_s must be >= 0 and track_timeout_seconds > 0")
        try:
            ZoneInfo(str(self.timezone))
        except Exception:
            raise ValueError(f"unknown timezone: {self.timezone!r}") from None
        if not (0.1 <= float(self.closeup_margin) <= 5):
            raise ValueError("closeup_margin must be between 0.1 and 5")
        if float(self.repeat_seconds) < 0:
            raise ValueError("repeat_seconds must be >= 0")
        if int(self.min_length_px) < 0:
            raise ValueError("min_length_px must be >= 0")
        if int(self.rotate_photos) not in (0, 90, 180, 270):
            raise ValueError("rotate_photos must be 0, 90, 180 or 270")
        if self.alert_severity not in SEVERITIES:
            raise ValueError(f"alert_severity must be one of {SEVERITIES}")
        engine.parse_formats(self.formats)        # raises on an unknown type


def _knob_values(cfg: Any) -> dict[str, Any]:
    return {k: getattr(cfg, k) for k in BarcodeCapture.LIVE_KNOBS if hasattr(cfg, k)}


@dataclass
class CameraState:
    read_area: list | None = None            # the drawn polygon, as the catalog sends it
    tracker: engine.Tracker = field(default_factory=engine.Tracker)
    lock: threading.Lock = field(default_factory=threading.Lock)
    worker: Any = None                       # StreamWorker in stream mode
    looks: int = 0
    rate: float = 0.0                        # looks a second (smoothed)
    last_look: float = 0.0
    error: str | None = None
    reads: int = 0
    too_small: int = 0
    ms_total: float = 0.0
    last_code: str | None = None
    last_format: str | None = None
    last_at: str | None = None
    tagged: bool = False                     # the live view currently shows our tags


# ── the app ───────────────────────────────────────────────────────────


class BarcodeCapture(FrameApp):
    manifest = MANIFEST

    LIVE_KNOBS = {
        "source": str, "stream_fps": float, "stream_width": int, "decode_workers": int,
        "poll_interval_seconds": float, "formats": str, "min_length_px": int, "votes": int,
        "vote_share": float, "max_speed_px_s": float, "track_timeout_seconds": float,
        "repeat_seconds": float, "recordings_delay_seconds": int, "catch_up_minutes": int,
        "rotate_photos": int, "alert_severity": str, "closeup_margin": float, "timezone": str, "attach_photos": bool,
        "live_tags": bool, "search_visits": bool,
    }

    def setup(self) -> None:
        self._state: dict[str, CameraState] = {}
        self._clock = time.monotonic
        self._wall = lambda: _dt.datetime.now().astimezone()
        self._nvr = None
        self._formats = engine.parse_formats(self.cfg.formats)
        self._today_key = self._wall().date().isoformat()
        self._today = {"codes": 0, "rejected": 0}
        self._today_values: set[str] = set()
        self._recent: deque = deque(maxlen=50)
        self._gallery: deque = deque(maxlen=8)
        self._lock = threading.Lock()            # app-wide counters, from several threads
        self._scans: deque = deque(maxlen=10)     # RecordingScan jobs, newest first
        url = getattr(self.cfg, "nats_alerts_url", None)
        self._overlay = (DomainEventPublisher(url, token=getattr(self.cfg, "nats_alerts_token", None),
                                              producer=f"app:{APP_ID}") if url else None)
        for cam in getattr(self.cfg, "cameras", None) or []:
            cid = str(cam.get("camera_id") or "") if isinstance(cam, dict) else ""
            if cid and isinstance(cam.get("read_area"), list):
                self._camera(cid).read_area = cam["read_area"]

    def _camera(self, camera_id: str) -> CameraState:
        st = self._state.get(camera_id)
        if st is None:
            st = self._state[camera_id] = CameraState(tracker=self._new_tracker())
        return st

    def _new_tracker(self) -> engine.Tracker:
        c = self.cfg
        return engine.Tracker(votes=int(c.votes), share=float(c.vote_share),
                              max_speed_px_s=float(c.max_speed_px_s),
                              timeout=float(c.track_timeout_seconds), repeat=float(c.repeat_seconds))

    def _roll_day(self) -> None:
        key = self._wall().date().isoformat()
        if key != self._today_key:
            self._today_key = key
            self._today = {"codes": 0, "rejected": 0}
            self._today_values = set()

    # -- one frame --

    def on_frame(self, camera_id: str, frame_bytes: bytes) -> Iterable[Alert] | None:
        """snapshot mode: one still from core."""
        img = cv2.imdecode(np.frombuffer(frame_bytes, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return None
        return self.process(camera_id, img, self._clock())

    def process(self, camera_id: str, img: np.ndarray, now: float) -> list[Alert]:
        """Read one frame and update the camera's tracks; returns the events
        to fire. Thread-safe: decoding runs unlocked, so several frames of
        one camera can be decoded at once (stream mode)."""
        st = self._camera(camera_id)
        H, W = img.shape[:2]
        roi = engine.roi_from_polygon(st.read_area, W, H)
        # The skew retry costs ~5x a plain look on a frame with no code:
        # every third look is plenty at several looks a second.
        # Every other look, while labels are in view, re-reads just those
        # labels (engine.decode_near): votes come in at several times the
        # rate. The looks between search the whole frame for new ones.
        with st.lock:
            n = st.looks
            places = [(t.center, t.length, max(0.0, now - t.last_t)) for t in st.tracker.tracks]
        t0 = time.perf_counter()
        if roi is None and places and n % 2 == 1:
            reads = engine.decode_near(img, places, formats=self._formats,
                                       max_speed_px_s=float(self.cfg.max_speed_px_s))
        else:
            reads = engine.decode(img, formats=self._formats, roi=roi, skew_retry=(n % 3 == 0))
        ms = (time.perf_counter() - t0) * 1000

        with st.lock:
            st.looks += 1
            st.ms_total += ms
            if st.last_look and now > st.last_look:
                inst = 1.0 / (now - st.last_look)
                st.rate = 0.9 * st.rate + 0.1 * inst if st.rate else inst
            st.last_look = max(st.last_look, now)
            tags: list[tuple[dict, str, str]] = []          # (read, label, layer)
            usable = []
            for r in reads:
                r["length"] = engine.code_length_px(r["pts"])
                if self.cfg.min_length_px and r["length"] < int(self.cfg.min_length_px):
                    st.too_small += 1
                    tags.append((r, f"{r['text']}  (too small: {r['length']} px)", LAYER_SMALL))
                else:
                    r["frame"] = img
                    usable.append(r)
            st.reads += len(usable)
            filed, closed = st.tracker.update(usable, now)
            fired = [self._alert(camera_id, best, st.tracker.info(t), roi) for t, best in filed]
            for r in usable:
                t = r["track"]
                if t.filed is not None and t.filed == r["text"]:
                    tags.append((r, f"\u2713 {r['format']} {r['text']}", LAYER_CONFIRMED))
                else:
                    n = t.counts.get(r["text"], 0)
                    tags.append((r, f"{r['text']}  ({min(n, self.cfg.votes)}/{self.cfg.votes})",
                                 LAYER_READING))
                if r is not t.best:
                    r.pop("frame", None)             # keep only the frame a photo may need
            self._publish_tags(camera_id, st, tags, roi, W, H, seq=st.looks)
        unconfirmed = sum(1 for t in closed if t.filed is None)
        if unconfirmed:
            with self._lock:
                self._roll_day()
                self._today["rejected"] += unconfirmed
        return fired

    def _publish_tags(self, camera_id: str, st: CameraState, tags, roi, W: int, H: int,
                      seq: int | None = None) -> None:
        """Tag the codes just read on the live video. An empty list is
        sent once after the last tag, so a box that left does not stay."""
        if self._overlay is None or not self.cfg.live_tags:
            return
        if not tags and not st.tagged:
            return
        boxes = []
        for r, label, layer in tags:
            x, y, w, h = cv2.boundingRect(np.asarray(r["pts"], dtype=np.int32))
            pad = max(4, int(0.15 * max(w, h)))     # zxing's 1D box hugs one scan line
            x0, y0 = max(0, x - pad), max(0, y - pad)
            x1, y1 = min(W, x + w + pad), min(H, y + h + pad)
            boxes.append({"label": label, "layer": layer,
                          "box": [x0 / W, y0 / H, (x1 - x0) / W, (y1 - y0) / H]})
        if boxes and roi is not None:
            x, y, w, h = roi
            boxes.append({"label": "Read area", "layer": LAYER_AREA,
                          "box": [x / W, y / H, w / W, h / H]})
        try:
            self._overlay.publish_overlay(camera_id, boxes, seq=seq)
        except Exception:  # noqa: BLE001 - the bus blinking must not stop reading
            logger.debug("overlay publish failed", exc_info=True)
        st.tagged = bool(boxes)

    # -- stream mode --

    def handle_tick(self) -> list[Alert]:
        if self.cfg.source == "snapshot":
            self._stop_workers()
            return super().handle_tick()
        self._reconcile_workers()
        return []

    def _reconcile_workers(self) -> None:
        """One worker per picked camera while the app is switched on: a
        StreamWorker (live video) or an AutoScan (recordings)."""
        wanted = set(self._cameras) if self.app_enabled is not False else set()
        kind = AutoScan if self.cfg.source == "recordings" else StreamWorker
        for cam in wanted:
            st = self._camera(cam)
            if st.worker is not None and not isinstance(st.worker, kind):
                st.worker.stop()
                st.worker = None
            if st.worker is None or not st.worker.alive:
                st.worker = kind(self, cam)
                st.worker.start()
        for cam, st in list(self._state.items()):
            if cam not in wanted and st.worker is not None:
                st.worker.stop()
                st.worker = None

    def _stop_workers(self) -> None:
        for st in list(self._state.values()):
            if st.worker is not None:
                st.worker.stop()
                st.worker = None

    def fire(self, alerts: list[Alert]) -> None:
        """Events found by a stream worker (snapshot mode returns them)."""
        for alert in alerts:
            try:
                self._dispatcher.fire(alert)
            except Exception:  # noqa: BLE001
                logger.exception("could not file %s", alert.title)
        if alerts:
            with self._lock:
                self._contract_note_alerts(len(alerts))

    def stop(self) -> None:
        self._stop_workers()
        super().stop()

    # -- events --

    def _alert(self, camera_id: str, best: dict, info: dict, roi,
               recorded_at: _dt.datetime | None = None) -> Alert:
        """The event for one confirmed label. ``recorded_at`` marks one found
        in a recording scan: it is filed at that time and tagged 'recording',
        and the live dashboard (last code, today's counts) is left alone."""
        value, fmt, length = best["text"], best["format"], int(best["length"])
        when = (recorded_at or self._wall()).isoformat(timespec="seconds")
        # Recordings mode is this app's main reading: it feeds the dashboard.
        if recorded_at is None or self.cfg.source == "recordings":
            st = self._camera(camera_id)
            st.last_code, st.last_format, st.last_at = value, fmt, when
            with self._lock:
                self._roll_day()
                self._today["codes"] += 1
                self._today_values.add(value)
                self._recent.appendleft({"message": f"{fmt} {value}", "time": when,
                                         "level": "info", "camera": camera_id})

        images: dict[str, str] = {}
        frame = best.get("frame")
        if frame is not None:
            turn = int(self.cfg.rotate_photos or 0)
            scene = engine.turn(engine.annotate(frame, best, roi), turn)
            close = engine.turn(engine.crop_code(frame, best["pts"], float(self.cfg.closeup_margin)), turn)
            thumb = _data_uri(close)
            if thumb:
                with self._lock:
                    self._gallery.appendleft({"image": thumb, "label": f"{fmt} {value}"
                                              + (" (recording)" if recorded_at else ""), "time": when})
            if self.cfg.attach_photos or self.cfg.search_visits:
                images = self._save({"scene": engine.to_jpeg(scene), "barcode": engine.to_jpeg(close)})
        if self.cfg.search_visits:
            self._file_visit(camera_id, value, fmt, info, recorded_at or self._wall(), images)
        if not self.cfg.attach_photos:
            images = {}

        logger.info("barcode %s %s on %s%s (track %d: %d/%d votes in %.1fs, %d px)", fmt, value,
                    camera_id, f" recorded {when}" if recorded_at else "", info["track"],
                    info["votes"], info["group"], info["seconds"], length)
        extra = {"fired_at": recorded_at.astimezone(_dt.timezone.utc).isoformat()} if recorded_at else {}
        return Alert(
            title=f"Barcode {value}",
            description=(f"{fmt} {value} read on camera {camera_id}"
                         + (f" in the recording at {when}." if recorded_at else ".")),
            camera_id=camera_id,
            severity=self.cfg.alert_severity,
            alert_type="barcode_read",
            source=AlertSource(kind="app", name=APP_ID),
            evidence={
                "barcode": value,
                "format": fmt,
                "length_px": length,
                "votes": info["votes"],
                "vote_group": info["group"],
                "vote_share": round(info["share"], 3),
                "track_seconds": info["seconds"],
                "read_area": list(roi) if roi else None,
                **({"recorded_at": when} if recorded_at else {}),
            },
            tags=["barcode", fmt.lower()] + (["recording"] if recorded_at else []),
            images=images,
            **extra,
        )

    def _file_visit(self, camera_id: str, value: str, fmt: str, info: dict,
                    seen_at: _dt.datetime, images: dict[str, str]) -> None:
        """The box as a visit labelled 'barcode', its code a claim, so the
        Search page finds it like a person or a car."""
        nvr = self._platform()
        if nvr is None or not hasattr(nvr, "record_visit"):
            return
        seconds = max(0.0, float(info.get("seconds") or 0.0))
        started = seen_at - _dt.timedelta(seconds=seconds)
        vid = nvr.record_visit(
            camera_id, "barcode", started.astimezone(_dt.timezone.utc).isoformat(),
            ended_at=seen_at.astimezone(_dt.timezone.utc).isoformat(),
            score=round(float(info.get("share") or 1.0), 3),
            track_id=f"bc{info.get('track')}-{int(seen_at.timestamp())}",
            evidence_path=images.get("barcode"), scene_evidence_path=images.get("scene"),
            claims={"barcode": value, "barcode_format": fmt.lower()})
        if vid is not None:
            logger.debug("barcode %s filed as visit %s", value, vid)

    def _platform(self):
        if self._nvr is None and getattr(self.cfg, "opennvr_url", None):
            try:
                from opennvr_app_sdk import OpenNVR
                self._nvr = OpenNVR(self.cfg.opennvr_url, timeout=5.0)
            except Exception as exc:  # pragma: no cover - import/boot edge
                logger.warning("platform client unavailable: %s", exc)
        return self._nvr

    def _save(self, photos: dict[str, bytes]) -> dict[str, str]:
        """Store each photo through core and return {name: path}. An event
        is a NATS message with a 1 MB ceiling: photos go by path, never inline."""
        nvr = self._platform()
        if nvr is None:
            return {}
        out = {}
        for name, jpeg in photos.items():
            if not jpeg:
                continue
            try:
                path = nvr.save_evidence(jpeg)
            except Exception as exc:
                logger.warning("saving the %s photo failed: %s", name, exc)
                continue
            if path:
                out[name] = path
        return out

    # -- live config from the catalog --

    def on_config_update(self, config: dict[str, Any]) -> None:
        changed: list[str] = []
        for key, typ in self.LIVE_KNOBS.items():
            if key not in config or config[key] is None:
                continue
            try:
                value = bool(config[key]) if typ is bool else typ(config[key])
                trial = AppConfig(**{**_knob_values(self.cfg), key: value})   # validates
            except (TypeError, ValueError) as exc:
                logger.warning("config edit %s=%r ignored: %s", key, config[key], exc)
                continue
            if getattr(self.cfg, key, None) != getattr(trial, key):
                setattr(self.cfg, key, getattr(trial, key))
                changed.append(key)
        if "poll_interval_seconds" in changed:
            self._interval = float(self.cfg.poll_interval_seconds)
        if "formats" in changed:
            self._formats = engine.parse_formats(self.cfg.formats)
        if {"votes", "vote_share", "max_speed_px_s", "track_timeout_seconds", "repeat_seconds"} & set(changed):
            for st in self._state.values():
                st.tracker = self._new_tracker()
        if {"source", "stream_fps", "stream_width", "decode_workers"} & set(changed):
            self._stop_workers()                     # the next tick restarts them with the new settings
        areas = config.get("read_area")
        if isinstance(areas, dict):
            for raw_key, drawn in areas.items():
                cam = str(raw_key)
                cam = cam if cam.startswith("cam") else f"cam{cam}"
                st = self._camera(cam)
                new = drawn if isinstance(drawn, list) and len(drawn) >= 3 else None
                if new != st.read_area:
                    st.read_area = new
                    st.tracker = self._new_tracker()  # reads from the old area no longer apply
                    changed.append(f"read_area[{cam}]")
        if changed:
            logger.info("config applied live: %s", ", ".join(changed))

    # -- recording scans --

    def on_action(self, name: str, params: dict[str, Any]) -> Any:
        if name != "scan_recordings":
            raise KeyError(name)
        camera = str(params.get("camera") or "").strip().lower()
        camera = camera if camera.startswith("cam") else f"cam{camera}"
        if not camera[3:].lstrip("-").isdigit():
            raise ValueError("camera: give a camera like cam2 or 2")
        try:
            tz = ZoneInfo(str(self.cfg.timezone))
            start = _dt.datetime.fromisoformat(str(params.get("start") or "").strip().replace(" ", "T"))
        except ValueError:
            raise ValueError("start: use YYYY-MM-DD HH:MM[:SS]") from None
        start = start if start.tzinfo else start.replace(tzinfo=tz)
        minutes = float(params.get("minutes") or 10.0)
        sample_fps = float(params.get("sample_fps") or 12.5)
        if not (0 < minutes <= 480):
            raise ValueError("minutes: 0 to 480")
        if not (0.5 <= sample_fps <= 30):
            raise ValueError("sample_fps: 0.5 to 30")
        if start + _dt.timedelta(minutes=minutes) > self._wall():
            raise ValueError("that period has not been fully recorded yet")
        with self._lock:
            if any(j.status in ("queued", "running") for j in self._scans):
                raise ValueError("a scan is already running; wait for it to finish")
            job = RecordingScan(self, camera, start, minutes, sample_fps)
            self._scans.appendleft(job)
        job.start()
        return {"status": "started", "job": job.id, "camera": camera,
                "from": job.start_at.isoformat(timespec="seconds"),
                "to": job.end_at.isoformat(timespec="seconds"),
                "message": "Scanning in the background: see Recording scans for progress."}

    # -- contract surface --

    def state_snapshot(self) -> dict[str, Any]:
        self._roll_day()
        per_camera = [{
            "camera": cam,
            "source": self.cfg.source,
            "looks_per_s": round(st.rate, 1) if st.rate else None,
            "last_code": st.last_code,
            "last_format": st.last_format,
            "last_at": st.last_at,
            "looks": st.looks,
            "reads": st.reads,
            "too_small": st.too_small,
            "ms_per_look": round(st.ms_total / st.looks) if st.looks else None,
            "read_area": "drawn" if st.read_area else "whole frame",
            "error": st.error,
        } for cam, st in self._state.items()]
        return {
            "today": {"codes": self._today["codes"], "unique": len(self._today_values),
                      "rejected": self._today["rejected"], "since": self._today_key},
            "per_camera": per_camera,
            "scans": [st.worker.row() for st in list(self._state.values())
                      if isinstance(st.worker, AutoScan)] + [j.row() for j in list(self._scans)],
            "recent": list(self._recent),
            "gallery": list(self._gallery),
        }


def _data_uri(img: np.ndarray, width: int = 360) -> str | None:
    """A small JPEG data URI for the catalog's gallery."""
    try:
        h, w = img.shape[:2]
        if w > width:
            img = cv2.resize(img, (width, max(1, int(h * width / w))), interpolation=cv2.INTER_AREA)
        jpeg = engine.to_jpeg(img, 75)
    except Exception:
        return None
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode() if jpeg else None


class RecordingScan:
    """Reads one stretch of recorded video and files what it finds.

    Video comes through core's recordings API in one-minute pieces (a
    MediaMTX playback URL); frames are decoded on ``decode_workers``
    threads, in order, through a Tracker of the scan's own, timed by the
    recording's clock. Each confirmed box becomes a barcode_read event at
    the moment it was recorded.
    """

    CHUNK_S = 60.0
    _ids = 0

    def __init__(self, app: "BarcodeCapture", camera: str, start: _dt.datetime,
                 minutes: float, sample_fps: float) -> None:
        RecordingScan._ids += 1
        self.id = RecordingScan._ids
        self.app, self.camera = app, camera
        self.start_at = start
        self.end_at = start + _dt.timedelta(minutes=minutes)
        self.sample_fps = sample_fps
        self.status, self.error = "queued", None
        self.done_s, self.codes, self.frames = 0.0, 0, 0
        self.began = 0.0
        self._cancel = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, name=f"scan-{self.id}", daemon=True).start()

    def row(self) -> dict[str, Any]:
        total = (self.end_at - self.start_at).total_seconds()
        took = time.monotonic() - self.began if self.began else 0
        return {"job": self.id, "camera": self.camera,
                "from": self.start_at.strftime("%Y-%m-%d %H:%M:%S"),
                "to": self.end_at.strftime("%H:%M:%S"),
                "status": self.status, "done_pct": round(100 * self.done_s / total) if total else 100,
                "codes": self.codes,
                "speed": f"{self.done_s / took:.1f}x" if took > 1 and self.done_s else None,
                "error": self.error}

    def _run(self) -> None:
        self.status, self.began = "running", time.monotonic()
        app, cfg = self.app, self.app.cfg
        nvr = app._platform()
        if nvr is None:
            self.status, self.error = "failed", "no platform client (opennvr_url not set)"
            return
        tracker = app._new_tracker()
        st = app._camera(self.camera)
        pool = ThreadPoolExecutor(max_workers=int(cfg.decode_workers), thread_name_prefix=f"scan{self.id}")
        logger.info("scan %d: %s %s -> %s at %.1f fps", self.id, self.camera,
                    self.start_at.isoformat(), self.end_at.isoformat(), self.sample_fps)
        try:
            t = self.start_at
            while t < self.end_at and not self._cancel.is_set():
                span = min(self.CHUNK_S, (self.end_at - t).total_seconds())
                self._chunk(nvr, pool, tracker, st, t, span)
                t += _dt.timedelta(seconds=span)
                self.done_s = (t - self.start_at).total_seconds()
            self.status = "done"
        except Exception as exc:  # noqa: BLE001
            logger.exception("scan %d failed", self.id)
            self.status, self.error = "failed", str(exc)[:200]
        finally:
            pool.shutdown(wait=False)
            logger.info("scan %d %s: %d codes from %d frames", self.id, self.status, self.codes, self.frames)

    def _chunk(self, nvr, pool, tracker, st, t: _dt.datetime, span: float) -> None:
        url = nvr.recordings(self.camera).url(t.astimezone(_dt.timezone.utc).isoformat(), span)
        if not url:
            raise RuntimeError(f"core gave no recording URL for {t.isoformat(timespec='seconds')}")
        cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
        if not cap.isOpened():
            self.error = f"no recording at {t.strftime('%H:%M:%S')} (gap?)"
            logger.warning("scan %d: %s", self.id, self.error)
            return
        # Sample and time by each frame's own timestamp: over MediaMTX
        # playback OpenCV reports 64 fps for a 25 fps recording, so a
        # frame count would sample too sparsely and squeeze the clock.
        period_ms = 1000.0 / self.sample_fps
        next_ms = 0.0
        formats, min_len = self.app._formats, int(self.app.cfg.min_length_px)
        batch: list[tuple[float, np.ndarray]] = []
        i = 0

        def flush() -> None:
            def work(item):
                offset, img = item
                H, W = img.shape[:2]
                roi = engine.roi_from_polygon(st.read_area, W, H)
                try:
                    reads = engine.decode(img, formats=formats, roi=roi, skew_retry=False)
                except Exception:  # noqa: BLE001 - one bad frame must not lose the minute
                    logger.exception("scan %s: a frame at %.1fs failed", self.id, offset)
                    reads = []
                return offset, img, roi, [r for r in reads
                                          if engine.code_length_px(r["pts"]) >= min_len or not min_len]
            for offset, img, roi, reads in pool.map(work, batch):
                self.frames += 1
                for r in reads:
                    r["frame"] = img
                filed, _ = tracker.update(reads, offset)
                for track, best in filed:
                    when = t + _dt.timedelta(seconds=offset)
                    alert = self.app._alert(self.camera, best, tracker.info(track), roi, recorded_at=when)
                    self.app.fire([alert])
                    self.codes += 1
                for r in reads:
                    if r is not r["track"].best:
                        r.pop("frame", None)
            batch.clear()

        try:
            while not self._cancel.is_set():
                ok = cap.grab()
                if not ok:
                    break
                pos_ms = cap.get(cv2.CAP_PROP_POS_MSEC) or i * 40.0
                if pos_ms >= next_ms:
                    next_ms = pos_ms + period_ms
                    ok, img = cap.retrieve()
                    if ok:
                        batch.append((pos_ms / 1000.0, img))
                if len(batch) >= 2 * int(self.app.cfg.decode_workers):
                    flush()
                i += 1
            if batch:
                flush()
        finally:
            cap.release()
        # The tracker's clock restarts at 0 each chunk: shift its tracks so a
        # box straddling the minute boundary carries on.
        for tr in tracker.tracks:
            tr.last_t -= span
            tr.first_t -= span
        tracker._filed_at = {v: ts - span for v, ts in tracker._filed_at.items()}


class AutoScan(RecordingScan):
    """recordings mode: follows one camera's recordings minute by minute.

    Each whole minute is read once it is ``recordings_delay_seconds`` old
    (its file complete), through one Tracker kept across minutes so a box
    crossing a minute boundary is still one box. Where it got to is kept
    in ``$BARCODE_STATE_DIR`` (a volume), so after a restart it carries on
    from there, reading back at most ``catch_up_minutes``.
    """

    RETRY_S = 30.0

    def __init__(self, app: "BarcodeCapture", camera: str) -> None:
        cfg = app.cfg
        now = app._wall()
        floor = now - _dt.timedelta(minutes=int(cfg.catch_up_minutes),
                                    seconds=int(cfg.recordings_delay_seconds))
        start = self._load(camera) or now - _dt.timedelta(seconds=int(cfg.recordings_delay_seconds) + 60)
        start = max(start, floor).replace(second=0, microsecond=0)
        super().__init__(app, camera, start, 0.0, float(cfg.stream_fps))
        self.id = "auto"
        self._thread: threading.Thread | None = None

    # -- worker surface (same as StreamWorker) --

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"auto-{self.camera}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._cancel.set()

    # -- where it got to --

    @staticmethod
    def _file(camera: str) -> str | None:
        d = os.environ.get("BARCODE_STATE_DIR", "/app/state")
        return os.path.join(d, f"cursor-{camera}.txt") if os.path.isdir(d) else None

    @classmethod
    def _load(cls, camera: str) -> _dt.datetime | None:
        path = cls._file(camera)
        try:
            with open(path, encoding="ascii") as f:          # type: ignore[arg-type]
                return _dt.datetime.fromisoformat(f.read().strip())
        except Exception:
            return None

    def _keep(self) -> None:
        path = self._file(self.camera)
        if path:
            try:
                with open(path + ".tmp", "w", encoding="ascii") as f:
                    f.write(self.end_at.isoformat())
                os.replace(path + ".tmp", path)
            except OSError as exc:
                logger.warning("auto %s: cannot keep the cursor: %s", self.camera, exc)

    def row(self) -> dict[str, Any]:
        r = super().row()
        behind = (self.app._wall() - self.end_at).total_seconds()
        r.update({"from": self.start_at.strftime("%Y-%m-%d %H:%M"), "to": self.end_at.strftime("%H:%M:%S"),
                  "done_pct": None,
                  "status": self.status if self.status != "running"
                  else ("catching up" if behind > int(self.app.cfg.recordings_delay_seconds) + 120
                        else "following") + f" ({behind / 60:.0f} min behind)"})
        return r

    def _run(self) -> None:
        self.status, self.began = "running", time.monotonic()
        app, cfg = self.app, self.app.cfg
        nvr = app._platform()
        if nvr is None:
            self.status, self.error = "failed", "no platform client (opennvr_url not set)"
            return
        tracker = app._new_tracker()
        st = app._camera(self.camera)
        pool = ThreadPoolExecutor(max_workers=int(cfg.decode_workers), thread_name_prefix=f"auto-{self.camera}")
        logger.info("auto %s: reading recordings from %s at %.1f fps", self.camera,
                    self.start_at.isoformat(timespec="seconds"), self.sample_fps)
        try:
            while not self._cancel.is_set():
                t = self.end_at
                ready = app._wall() - _dt.timedelta(seconds=int(cfg.recordings_delay_seconds))
                if t + _dt.timedelta(seconds=self.CHUNK_S) > ready:
                    self._cancel.wait(5.0)
                    continue
                self.error = None
                try:
                    self._chunk(nvr, pool, tracker, st, t, self.CHUNK_S)
                except Exception as exc:  # noqa: BLE001
                    self.error = str(exc)[:200]
                    logger.warning("auto %s: %s at %s: %s", self.camera, type(exc).__name__,
                                   t.strftime("%H:%M"), exc)
                    st.error = self.error
                    # Give it a moment; a minute that will not read is passed
                    # over once it falls out of the catch-up window.
                    if (ready - t).total_seconds() < 60 * max(1, int(cfg.catch_up_minutes)):
                        self._cancel.wait(self.RETRY_S)
                        continue
                if self._cancel.is_set():
                    break                                 # a half-read minute is read again next time
                st.error = self.error
                self.end_at = t + _dt.timedelta(seconds=self.CHUNK_S)
                self.done_s += self.CHUNK_S
                self._keep()
            self.status = "stopped"
        finally:
            pool.shutdown(wait=False)
            logger.info("auto %s stopped at %s: %d codes from %d frames", self.camera,
                        self.end_at.isoformat(timespec="seconds"), self.codes, self.frames)


class StreamWorker:
    """Reads one camera's video and decodes it on a few threads.

    ``nvr.stream`` keeps the newest frame only (an app too slow for the
    camera skips frames, it never falls behind); each decode thread takes
    the newest frame no other thread has taken, so no frame is decoded or
    voted twice. A broken stream is reopened after a pause.
    """

    def __init__(self, app: "BarcodeCapture", camera_id: str) -> None:
        self.app = app
        self.camera_id = camera_id
        self._stop = threading.Event()
        self._take = threading.Lock()
        self._last_seq = -1
        self._thread: threading.Thread | None = None

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"stream-{self.camera_id}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        st = self.app._camera(self.camera_id)
        while not self._stop.is_set():
            nvr = self.app._platform()
            if nvr is None:
                st.error = "no platform client (opennvr_url not set)"
                self._stop.wait(10)
                continue
            cfg = self.app.cfg
            # Core gives apps a camera's SUBSTREAM when it has one. At
            # 640-ish pixels a barcode's bars merge: nothing would ever
            # read, silently. Say so, and read full-resolution snapshots
            # meanwhile; look again every minute.
            try:
                grant = nvr.stream_grant(self.camera_id)
            except Exception:  # noqa: BLE001
                grant = None
            if grant and grant.get("substream"):
                st.error = ("this camera has a substream, and apps are given it: too small for "
                            "barcodes. Reading snapshots instead (~3 a second). Remove the camera's "
                            "substream (Cameras > edit) to read the full stream.")
                logger.warning("%s: %s", self.camera_id, st.error)
                self._snapshots(nvr, seconds=60.0)
                continue
            try:
                stream = nvr.stream(self.camera_id, width=int(cfg.stream_width), fps=float(cfg.stream_fps))
            except Exception as exc:  # noqa: BLE001
                st.error = f"stream not available: {exc}"
                logger.warning("%s: %s", self.camera_id, st.error)
                self._stop.wait(10)
                continue
            logger.info("%s: reading the stream at %dpx, %.0f fps, %d decode threads",
                        self.camera_id, int(cfg.stream_width), float(cfg.stream_fps), int(cfg.decode_workers))
            st.error = None
            decoders = [threading.Thread(target=self._decode, args=(stream,), daemon=True,
                                         name=f"decode-{self.camera_id}-{i}")
                        for i in range(int(cfg.decode_workers))]
            for d in decoders:
                d.start()
            while not self._stop.is_set() and all(d.is_alive() for d in decoders):
                self._stop.wait(1.0)
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass
            for d in decoders:
                d.join(timeout=5)

    def _snapshots(self, nvr, seconds: float) -> None:
        """Full-resolution stills from core for ``seconds`` (the fallback)."""
        until = time.monotonic() + seconds
        while not self._stop.is_set() and time.monotonic() < until:
            try:
                jpeg = nvr.snapshot(self.camera_id)
            except Exception:  # noqa: BLE001
                jpeg = None
            img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR) if jpeg else None
            if img is None:
                self._stop.wait(2.0)
                continue
            try:
                alerts = self.app.process(self.camera_id, img, time.monotonic())
                with self.app._lock:
                    self.app._contract_note_event()
                self.app.fire(alerts)
            except Exception:  # noqa: BLE001
                logger.exception("%s: snapshot failed", self.camera_id)
            self._stop.wait(float(self.app.cfg.poll_interval_seconds))

    def _decode(self, stream) -> None:
        while not self._stop.is_set():
            frame = stream.latest(timeout=2.0)
            if frame is None:
                continue
            with self._take:
                if frame.seq <= self._last_seq:
                    continue
                self._last_seq = frame.seq
            try:
                alerts = self.app.process(self.camera_id, frame.to_ndarray(), frame.mono_ts)
                with self.app._lock:
                    self.app._contract_note_event()
                self.app.fire(alerts)
            except Exception:  # noqa: BLE001 - one bad frame must not stop the camera
                logger.exception("%s: frame %s failed", self.camera_id, frame.seq)


# ── wiring ────────────────────────────────────────────────────────────


class _StandaloneSource:
    """Frames for the cameras listed in config.yml (standalone runs)."""

    def __init__(self, cameras: list[dict[str, Any]]) -> None:
        self._sources: dict[str, FrameSource] = {}
        for cam in cameras or []:
            cid = str(cam.get("camera_id") or "")
            url = str(cam.get("frame_url") or "")
            if cid and url:
                self._sources[cid] = build_frame_source(camera_id=cid, url=url)

    def get_frame(self, camera_id: str) -> bytes | None:
        src = self._sources.get(camera_id)
        return src.get_frame(camera_id) if src else None

    @property
    def camera_ids(self) -> list[str]:
        return list(self._sources)


class _EitherSource:
    """Core for picked cameras; the config's own list for standalone ones."""

    def __init__(self, standalone: _StandaloneSource, core: CoreSnapshotSource) -> None:
        self._standalone = standalone
        self._core = core

    def get_frame(self, camera_id: str) -> bytes | None:
        if camera_id in self._standalone.camera_ids:
            return self._standalone.get_frame(camera_id)
        return self._core.get_frame(camera_id)


def build_app(config: AppConfig, dispatcher) -> BarcodeCapture:
    standalone = _StandaloneSource(config.cameras)
    source = _EitherSource(standalone, CoreSnapshotSource())
    return BarcodeCapture(config, dispatcher, frame_source=source,
                          cameras=standalone.camera_ids,
                          poll_interval_seconds=config.poll_interval_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenNVR barcode-capture app")
    parser.add_argument("--config", default="config.yml")
    parser.add_argument("--once", action="store_true", help="one pass over the cameras, then exit")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    config = load_app_config(args.config, AppConfig)
    dispatcher = build_dispatcher(
        webhook_url=config.webhook_url,
        nats_alerts_url=config.nats_alerts_url,
        nats_alerts_token=config.nats_alerts_token,
        nats_alerts_subject_prefix=config.nats_alerts_subject_prefix,
    )
    app = build_app(config, dispatcher)
    if not config.cameras and not config.opennvr_url and not args.once:
        raise SystemExit("config: list cameras, or set opennvr_url and pick cameras in the App Catalog")

    loop = asyncio.new_event_loop()

    def _stop(signum, _frame):
        logger.info("signal %s: stopping", signum)
        loop.call_soon_threadsafe(app.stop)

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    try:
        loop.run_until_complete(app.run(once=args.once))
    finally:
        try:
            dispatcher.close()
        finally:
            loop.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
