# Barcode Capture

Reads the barcodes on boxes presented to a camera and files each one as an
OpenNVR event, with a photo of the scene and a close-up of the code.

| Event | Severity | When |
|---|---|---|
| `barcode_read` | low (configurable) | a code was read, and repeated reads of the same label agreed on its value |

Each event carries `barcode`, `format`, `length_px` (the code's length in
the picture), the vote (`votes`, `vote_group`, `vote_share`) and two photos:
`scene` (the frame, the code boxed in green, the read area in blue) and
`barcode` (a close-up).

## How a value gets filed

1. **Look only where boxes are presented.** Draw the *read area* on the
   camera in the App Catalog. Searching a whole 4MP frame misses small 1D
   codes that read fine once cropped; the area is also decoded at 2x with
   denoising, which is what lets narrow bars read.
2. **Ignore codes too small to trust** (`min_length_px`). EAN-13 has 95
   bars; below ~2 px per bar (190 px) wrong values start to appear.
3. **Vote.** A blurred EAN-13 occasionally decodes to a *different* number
   that still passes the check digit. Such misreads are scattered while the
   true value repeats, so a value is filed only when it has `votes` reads
   and at least `vote_share` of the reads of that label within
   `vote_window_seconds`. Two labels at different spots vote separately.
4. **Once per box.** The same code on the same camera is filed again only
   after `repeat_seconds`.

Measured on a Hikvision iDS-2CD7146G0-IZS (2560x1440) holding a switch box:
three codes (EAN-13, two Code128) read ~3,000 times each in 3 minutes, and
21 check-digit-valid EAN misreads (0.7%) were all outvoted.

## Setting it up

1. **Camera.** Use the *main* stream (e.g. Hikvision `/Streaming/Channels/101`).
   What made the difference in testing:
   - constant bitrate at the camera's maximum and Smart Codec (H.264+/H.265+) off;
   - a fast shutter (1/500 s or faster) so a moving box does not smear;
   - zoom until the smallest code is 250 px or more across.
2. **Pick the camera** for Barcode Capture in the App Catalog, and **draw the
   read area** around where boxes are shown.
3. A camera mounted upside down: set `rotate_photos: 180` (the photos are
   turned; decoding does not care), or better, flip the image in the camera.

`tools/barcode_test` is the same engine as a stand-alone script with a live
preview, for trying a camera position before setting the app up.

## Settings

| Setting | Default | |
|---|---|---|
| `read_area` | whole frame | per camera, drawn on the camera |
| `poll_interval_seconds` | 0.2 | pause between looks |
| `formats` | all | e.g. `EAN13,Code128,QRCode` |
| `min_length_px` | 170 | |
| `votes` / `vote_share` / `vote_window_seconds` | 3 / 0.7 / 3 | |
| `repeat_seconds` | 30 | |
| `rotate_photos` | 0 | 0, 90, 180, 270 |
| `alert_severity` | low | |
| `attach_photos` | true | |

## Limits

- It reads codes; it does not see boxes. A box whose code faces away, or is
  too small or blurred, passes without an event.
- Each look is one snapshot through core (~3-5 looks a second per camera
  with a read area). Boxes on a fast conveyor need the code in view for at
  least about a second.

## Development

```bash
uv sync && uv run pytest -q
```
