# Copyright (c) 2026 OpenNVR
# Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
"""
Barcode finding, decoding and vote-confirmation — no OpenNVR imports, so it
is testable on its own and identical to what tools/barcode_test runs.

Measured on a Hikvision iDS-2CD7146G0-IZS (2560x1440, H.265 8 Mbps):

* Searching the whole 4MP frame at once missed every small 1D code on the
  label; the same codes read once cropped. So the search runs on the ROI
  (or on overlapping tiles when no ROI is drawn), and the ROI is decoded
  again at 2x with denoising, which is what made narrow Code128 bars read.
* Blurred EAN-13 bars decode, now and then, to a WRONG value that still
  passes the check digit (0.7% of reads in a 3-minute test). Such misreads
  are scattered while the true value repeats, so a code is only confirmed
  when repeated reads of the same label agree (the Voter).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import logging

import cv2
import numpy as np
import zxingcpp

logger = logging.getLogger("barcode-capture.engine")

SKEW_ANGLES = (15, -15, 30, -30)


# ── decoding ──────────────────────────────────────────────────────────


def parse_formats(text: str | None):
    """'EAN13,Code128' -> zxing format flags; empty -> None (all formats)."""
    text = (text or "").strip()
    if not text:
        return None
    return zxingcpp.barcode_formats_from_str(text)


def _zxing(img, kwargs):
    """zxing-cpp 3.x has ``try_denoise``; 2.x refuses the keyword. Fall
    back without it rather than fail every frame on an older install.

    zxing-cpp can raise ValueError on a damaged symbol ("Invalid number of
    error correction symbols"): that is no read, not a failed frame."""
    try:
        return zxingcpp.read_barcodes(img, **kwargs)
    except ValueError as exc:
        logger.debug("zxing gave up on a symbol: %s", exc)
        return []
    except TypeError:
        if "try_denoise" not in kwargs:
            raise
        try:
            return zxingcpp.read_barcodes(img, **{k: v for k, v in kwargs.items() if k != "try_denoise"})
        except ValueError:
            return []


def _read(img, kwargs, scale=1.0, M_inv=None) -> list[dict]:
    out = []
    for r in _zxing(img, kwargs):
        if hasattr(r, "valid") and not r.valid:
            continue
        p = r.position
        pts = np.array([[p.top_left.x, p.top_left.y], [p.top_right.x, p.top_right.y],
                        [p.bottom_right.x, p.bottom_right.y], [p.bottom_left.x, p.bottom_left.y]],
                       dtype=np.float32)
        if M_inv is not None:                      # back to the unturned image
            pts = cv2.transform(pts.reshape(-1, 1, 2), M_inv).reshape(-1, 2)
        pts /= scale
        fmt = str(r.format).split(".")[-1].replace(" ", "").replace("-", "")
        out.append({"text": r.text, "format": fmt, "pts": pts})
    return out


def _tiles(img, cols=3, rows=2, overlap=0.25):
    H, W = img.shape[:2]
    th, tw = min(H, int(H / rows * (1 + overlap))), min(W, int(W / cols * (1 + overlap)))
    for i in range(rows):
        for j in range(cols):
            y = min(int(i * H / rows), H - th)
            x = min(int(j * W / cols), W - tw)
            yield x, y, img[y:y + th, x:x + tw]


def _merge(found: list[dict], more: list[dict]) -> list[dict]:
    """Add reads not already present (same value at about the same spot)."""
    for r in more:
        c = r["pts"].mean(axis=0)
        if not any(o["text"] == r["text"] and np.linalg.norm(o["pts"].mean(axis=0) - c) < 50
                   for o in found):
            found.append(r)
    return found


def decode(img: np.ndarray, *, formats=None, roi: tuple[int, int, int, int] | None = None,
           upscale: bool = True, skew_retry: bool = True, tiles: bool = True) -> list[dict]:
    """Every barcode in the frame as ``{text, format, pts}`` (pts: 4 corners
    in frame pixels). In order, until something reads:

    1. no ROI: overlapping tiles (every label in view)
    2. the ROI (or, when the tiles found nothing, the whole frame) as is
    3. the image turned +-15/30 degrees, for skewed labels
    4. the ROI at 2x with denoising (always with an ROI: a label usually
       carries more than one code, and narrow bars need it)
    """
    kwargs = {"try_rotate": True, "try_downscale": True}
    if formats is not None:
        kwargs["formats"] = formats
    ox = oy = 0
    if roi is not None:
        x, y, w, h = roi
        H, W = img.shape[:2]
        ox, oy = max(0, min(x, W - 1)), max(0, min(y, H - 1))
        img = img[oy:min(H, y + h), ox:min(W, x + w)]
        if img.size == 0:
            return []
    # A whole 4MP frame reads about one code a look (zxing settles for the
    # biggest); overlapping tiles read every label in view for about the
    # same time (measured on cam2: 254 reads vs 95 over 102 frames). So
    # without a read area the tiles come first and the whole frame is the
    # fallback, for a code too big for a tile.
    found: list[dict] = []
    if tiles and roi is None:
        for tx, ty, tile in _tiles(img):
            for r in _read(tile, kwargs):
                r["pts"] = r["pts"] + np.array([tx, ty], dtype=np.float32)
                _merge(found, [r])
    if not found:
        found = _read(img, kwargs)
    if not found and skew_retry:
        h, w = img.shape[:2]
        for a in SKEW_ANGLES:
            M = cv2.getRotationMatrix2D((w / 2, h / 2), a, 1.0)
            turned = cv2.warpAffine(img, M, (w, h), borderValue=(255, 255, 255))
            found = _read(turned, kwargs, M_inv=cv2.invertAffineTransform(M))
            if found:
                break
    # Only the read area is enlarged: a whole 4MP frame at 2x (5120x2880)
    # with denoising took ~1 s per frame and starved a live stream.
    if upscale and roi is not None:
        big = cv2.resize(img, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
        _merge(found, _read(big, {**kwargs, "try_denoise": True}, scale=2.0))
    for r in found:
        r["pts"] = (r["pts"] + np.array([ox, oy], dtype=np.float32)).astype(int)
    return found


def decode_near(img: np.ndarray, places: list[tuple[np.ndarray, int, float]], *, formats=None,
                max_speed_px_s: float = 3000.0, max_pad: int = 900) -> list[dict]:
    """Re-read codes already seen: decode only a window around each
    ``(center, length, seconds since last read)``, grown by how far the
    label may have moved since. A few small crops cost a fraction of a
    tiled sweep, so a label in view gets its votes at several times the
    rate; new labels are left to the next full look."""
    H, W = img.shape[:2]
    found: list[dict] = []
    for center, length, dt in places:
        pad = int(min(max_pad, 1.2 * length + max_speed_px_s * max(0.0, dt)))
        cx, cy = int(center[0]), int(center[1])
        x0, y0 = max(0, cx - pad), max(0, cy - pad)
        x1, y1 = min(W, cx + pad), min(H, cy + pad)
        if x1 - x0 < 16 or y1 - y0 < 16:
            continue
        reads = decode(img, formats=formats, roi=(x0, y0, x1 - x0, y1 - y0),
                       upscale=False, skew_retry=False)
        for r in reads:
            r["pts"] = r["pts"].astype(np.float32)
        _merge(found, reads)
    for r in found:
        r["pts"] = r["pts"].astype(int)
    return found


def code_length_px(pts: np.ndarray) -> int:
    """The longer side of the code's box, in pixels."""
    w = max(np.linalg.norm(pts[1] - pts[0]), np.linalg.norm(pts[2] - pts[3]))
    h = max(np.linalg.norm(pts[3] - pts[0]), np.linalg.norm(pts[2] - pts[1]))
    return int(max(w, h))


def roi_from_polygon(polygon, width: int, height: int) -> tuple[int, int, int, int] | None:
    """The bounding box (x, y, w, h) of a drawn zone, which the catalog
    sends normalized 0-1 (pixels are accepted too). None when unusable."""
    if not polygon or len(polygon) < 3:
        return None
    try:
        pts = np.array([[float(p[0]), float(p[1])] for p in polygon], dtype=np.float32)
    except (TypeError, ValueError, IndexError):
        return None
    if float(pts.max()) <= 1.0:
        pts *= np.array([width, height], dtype=np.float32)
    x0, y0 = np.clip(pts.min(axis=0), 0, [width, height])
    x1, y1 = np.clip(pts.max(axis=0), 0, [width, height])
    if x1 - x0 < 16 or y1 - y0 < 16:
        return None
    return int(x0), int(y0), int(x1 - x0), int(y1 - y0)


# ── pictures ──────────────────────────────────────────────────────────

ROTATIONS = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}


def crop_code(img: np.ndarray, pts: np.ndarray, margin: float = 0.8) -> np.ndarray:
    """The code with a margin of ``margin`` x its length on every side.
    zxing's box for a 1D code hugs its scan lines, not the bars' full
    height, so the margin follows the length; 0.8 takes in the label
    around the code (the printed digits, the product name)."""
    x, y, w, h = cv2.boundingRect(np.asarray(pts, dtype=np.int32))
    pad = max(40, int(float(margin) * max(w, h)))
    H, W = img.shape[:2]
    return img[max(0, y - pad):min(H, y + h + pad), max(0, x - pad):min(W, x + w + pad)]


def annotate(img: np.ndarray, read: dict, roi=None) -> np.ndarray:
    out = img.copy()
    if roi is not None:
        x, y, w, h = roi
        cv2.rectangle(out, (x, y), (x + w, y + h), (255, 160, 0), 3)
    pts = np.asarray(read["pts"], dtype=np.int32)
    cv2.polylines(out, [pts.reshape(-1, 1, 2)], True, (0, 200, 0), 4)
    return out


def turn(img: np.ndarray, degrees: int) -> np.ndarray:
    code = ROTATIONS.get(int(degrees or 0))
    return img if code is None else cv2.rotate(img, code)


def to_jpeg(img: np.ndarray, quality: int = 90) -> bytes:
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    return bytes(buf.tobytes()) if ok else b""


# ── confirmation ──────────────────────────────────────────────────────


@dataclass
class Voter:
    """Confirms a value only when repeated reads of the same label agree.

    For each read, every read of the same format at about the same spot in
    the last ``window`` seconds forms its group; the most common value is
    confirmed once it has ``votes`` reads and at least ``share`` of the
    group. The same value is not confirmed again for ``cooldown`` seconds.
    """

    window: float = 3.0
    votes: int = 3
    share: float = 0.7
    cooldown: float = 10.0
    reads: list = field(default_factory=list)
    confirmed_at: dict = field(default_factory=dict)

    def add(self, read: dict, now: float) -> tuple[dict | None, dict]:
        """Returns (the best read of a newly confirmed value or None, info)."""
        self.reads = [r for r in self.reads if now - r["t"] <= self.window]
        read = {**read, "t": now, "center": np.asarray(read["pts"]).mean(axis=0),
                "length": read.get("length") or code_length_px(read["pts"])}
        self.reads.append(read)
        group = [r for r in self.reads
                 if r["format"] == read["format"]
                 and np.linalg.norm(r["center"] - read["center"]) < max(r["length"], read["length"])]
        counts: dict[str, int] = {}
        for r in group:
            counts[r["text"]] = counts.get(r["text"], 0) + 1
        top, n = max(counts.items(), key=lambda kv: kv[1])
        info = {"value": top, "votes": n, "group": len(group), "share": n / len(group)}
        if top != read["text"] or n < self.votes or info["share"] < self.share:
            return None, info
        if now - self.confirmed_at.get(top, -1e9) < self.cooldown:
            return None, {**info, "repeat": True}
        self.confirmed_at[top] = now
        best = max((r for r in group if r["text"] == top), key=lambda r: r["length"])
        return best, info

    def forget_old(self, now: float) -> None:
        """Drop cooldown entries long past, so memory stays bounded."""
        horizon = max(self.cooldown, self.window) * 4
        self.confirmed_at = {k: t for k, t in self.confirmed_at.items() if now - t < horizon}


@dataclass
class Track:
    """One physical label, followed from frame to frame."""

    id: int
    format: str
    center: np.ndarray
    length: int
    first_t: float
    last_t: float
    counts: dict = field(default_factory=dict)      # value -> reads
    best: dict | None = None                         # the longest read of the leading value
    filed: str | None = None                         # the value filed for this track, if any

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def leader(self) -> tuple[str, int]:
        return max(self.counts.items(), key=lambda kv: kv[1])


@dataclass
class Tracker:
    """Vote per LABEL, following it as it moves — for boxes on a conveyor
    as well as boxes held still.

    The ``Voter`` groups reads made at one spot, so a moving box never
    gathers its votes. Here each read joins the track of the nearest
    label of the same format, measured from that track's LAST position,
    within ``reach = 0.75 x code length + max_speed_px_s x elapsed``.
    Matching against the last position (not every read in a window) is
    what keeps two labels side by side on separate tracks, and lets a
    track travel across the whole frame.

    A track is filed once, when its leading value has ``votes`` reads and
    at least ``share`` of the track's reads. Each box is its own track, so
    successive boxes carrying the SAME code are each filed. ``repeat``
    seconds only stop a box that flickers out and back (a new track with a
    value just filed on this camera) from being filed twice. A track not
    read for ``timeout`` seconds is closed; closed tracks that were never
    filed are reported (a box that passed unread, or read inconsistently).
    """

    votes: int = 3
    share: float = 0.7
    max_speed_px_s: float = 3000.0
    timeout: float = 1.0
    repeat: float = 3.0
    tracks: list = field(default_factory=list)
    _next_id: int = 1
    _filed_at: dict = field(default_factory=dict)   # value -> when it was last filed

    def update(self, reads: list[dict], now: float) -> tuple[list[tuple[Track, dict]], list[Track]]:
        """Feed one frame's reads (each with ``text, format, pts``; optional
        ``frame``). Returns (newly filed [(track, best read)], closed tracks).
        Every read gets ``read["track"]`` set to its Track."""
        closed = [t for t in self.tracks if now - t.last_t > self.timeout]
        self.tracks = [t for t in self.tracks if now - t.last_t <= self.timeout]

        # Nearest-first assignment, one read per track per frame.
        pairs = []
        for i, r in enumerate(reads):
            r["center"] = np.asarray(r["pts"], dtype=np.float32).mean(axis=0)
            r["length"] = r.get("length") or code_length_px(r["pts"])
            for t in self.tracks:
                if t.format != r["format"]:
                    continue
                # Only a value this track has read may have MOVED to here.
                # Another value counts against it only at its own spot (a
                # misread happens where the label is): two codes on one box,
                # a few hundred px apart, are two tracks, not one contest.
                same = r["text"] in t.counts
                reach = 0.75 * max(t.length, r["length"])
                if same:
                    reach += self.max_speed_px_s * max(0.0, now - t.last_t)
                d = float(np.linalg.norm(r["center"] - t.center))
                if d <= reach:
                    pairs.append((0 if same else 1, d, i, t))
        taken_reads, taken_tracks, match = set(), set(), {}
        for _, d, i, t in sorted(pairs, key=lambda p: (p[0], p[1])):
            if i in taken_reads or t.id in taken_tracks:
                continue
            taken_reads.add(i)
            taken_tracks.add(t.id)
            match[i] = t

        filed = []
        for i, r in enumerate(reads):
            t = match.get(i)
            if t is None:
                t = Track(self._next_id, r["format"], r["center"], r["length"], now, now)
                self._next_id += 1
                self.tracks.append(t)
            t.center, t.length, t.last_t = r["center"], max(t.length, r["length"]), now
            t.counts[r["text"]] = t.counts.get(r["text"], 0) + 1
            r["track"] = t
            value, n = t.leader()
            if r["text"] == value and (t.best is None or t.best["text"] != value
                                       or r["length"] >= t.best["length"]):
                t.best = r
            if t.filed is None and n >= self.votes and n / t.total >= self.share:
                if now - self._filed_at.get(value, -1e9) < self.repeat:
                    t.filed = value                  # the same box, seen again: already filed
                    continue
                t.filed = value
                self._filed_at[value] = now
                filed.append((t, t.best))
        horizon = max(self.repeat, self.timeout) * 4
        self._filed_at = {v: ts for v, ts in self._filed_at.items() if now - ts < horizon}
        return filed, closed

    def info(self, t: Track) -> dict:
        value, n = t.leader()
        return {"value": value, "votes": n, "group": t.total, "share": n / t.total, "track": t.id,
                "seconds": round(t.last_t - t.first_t, 2)}
