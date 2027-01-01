#!/usr/bin/env python3
"""Live check of the OAuth quality contract (see tidaldl-py/docs/tidal-oauth-quality.md).

Hi-Res tracks must stay Hi-Res through the default client; CD-only tracks
must come back as FLAC through the Web-client fallback. Prints JSON and exits
nonzero on any failure. No audio is downloaded.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tidaldl-py"))

from tidalapi.media import Quality  # noqa: E402

from tidal_dl.config import Settings, Tidal  # noqa: E402
from tidal_dl.download import Download  # noqa: E402
from tidal_dl.download.quality import delivered_quality_label  # noqa: E402

HIRES_TRACK_ID = "226311162"  # Rammstein - Armee der Tristen (24-bit/48 kHz)
CD_TRACK_ID = "2317867"  # Rammstein - Mein Herz brennt (16-bit/44.1 kHz)
LOSSLESS_LABELS = {"LOSSLESS", "HI_RES", "HI_RES_LOSSLESS"}


def _stream_info(tidal: Tidal, track_id: str, out_dir: str) -> dict[str, object]:
    logger = logging.getLogger("check_oauth_quality")
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    dl = Download(tidal, out_dir, logger)
    media = tidal.session.track(track_id)
    manifest, file_extension, _extract, stream = dl._get_stream_info(
        media, quality_audio=Quality.hi_res_lossless
    )
    if manifest is None or stream is None:
        return {"track_id": track_id, "codecs": None, "label": None, "ext": file_extension}
    quality = getattr(stream, "audio_quality", None)
    bit_depth = getattr(stream, "bit_depth", None) or getattr(manifest, "bit_depth", None)
    sample_rate = getattr(stream, "sample_rate", None) or getattr(manifest, "sample_rate", None)
    return {
        "track_id": track_id,
        "name": getattr(media, "name", None),
        "codecs": getattr(manifest, "codecs", None),
        "label": delivered_quality_label(quality, bit_depth, sample_rate),
        "ext": file_extension,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hires-track", default=HIRES_TRACK_ID)
    parser.add_argument("--cd-track", default=CD_TRACK_ID)
    args = parser.parse_args(argv)

    with contextlib.redirect_stdout(io.StringIO()):
        settings = Settings()
        tidal = Tidal(settings)
        logged_in = tidal.login_token(quiet=True)
        if logged_in:
            settings.data.download_dolby_atmos = False
            with tempfile.TemporaryDirectory() as tmp:
                try:
                    hires = _stream_info(tidal, args.hires_track, tmp)
                except Exception as exc:  # noqa: BLE001
                    hires = {"track_id": args.hires_track, "error": f"{type(exc).__name__}: {exc}"}
                try:
                    cd = _stream_info(tidal, args.cd_track, tmp)
                except Exception as exc:  # noqa: BLE001
                    cd = {"track_id": args.cd_track, "error": f"{type(exc).__name__}: {exc}"}
    if not logged_in:
        print(json.dumps({"ok": False, "error": "login failed"}))
        return 1

    hires_ok = str(hires.get("codecs") or "").upper() == "FLAC" and hires.get("label") in {"HI_RES", "HI_RES_LOSSLESS"}
    cd_ok = str(cd.get("codecs") or "").upper() == "FLAC" and cd.get("label") in LOSSLESS_LABELS
    result = {"ok": hires_ok and cd_ok, "hires": hires, "cd": cd}
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
