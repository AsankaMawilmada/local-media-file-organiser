#!/usr/bin/env python3
"""
Convert iPhone media to widely supported formats, without losing quality:

    HEIC / HEIF photos  ->  JPG
    MOV videos          ->  MP4

    python convert_media.py "C:\\Temp\\Trip"                 # files in the folder
    python convert_media.py "C:\\Temp\\Trip" --recursive     # ... and all subfolders
    python convert_media.py "C:\\Temp\\Trip" --quality 100   # max JPG quality (bigger files)

Each IMG_1234.HEIC gets an IMG_1234.jpg next to it, and each IMG_1234.MOV an
IMG_1234.mp4. The originals are never modified or deleted.

Photos keep: full resolution, full colour detail (4:4:4), the colour profile
(iPhone "Display P3"), all EXIF (date, GPS, camera settings), file timestamps.

Videos are *remuxed*: the video and audio streams are copied into the MP4
container untouched (no re-encoding, so bit-for-bit identical quality, HDR
included). Date and GPS location are kept. Only when a stream can't legally go
into an MP4 (e.g. ProRes video or PCM audio) is it re-encoded, at very high
quality: H.265 CRF 16 for video, lossless ALAC for audio.

Requires:  python -m pip install pillow pillow-heif imageio-ffmpeg
(an ffmpeg already on your PATH is used instead of imageio-ffmpeg if present)
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import struct
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

HEIC_EXT = {".heic", ".heif"}
MOV_EXT = {".mov"}

# Codecs that can be copied into an MP4 as-is.
MP4_VIDEO_OK = {"h264", "hevc", "av1", "mpeg4", "vp9"}
MP4_AUDIO_OK = {"aac", "mp3", "alac", "ac3", "eac3", "opus", "flac"}

# --------------------------------------------------------------------------- #
# HEIC -> JPG
# --------------------------------------------------------------------------- #

def _reset_orientation(exif: bytes) -> bytes:
    """Set the EXIF Orientation tag to 1 (normal).

    The HEIC decoder already rotates the pixels, so keeping the original
    orientation value would make viewers rotate the JPG a second time.
    """
    if not exif:
        return exif
    data = bytearray(exif)
    base = 6 if data[:6] == b"Exif\x00\x00" else 0
    try:
        end = "<" if data[base:base + 2] == b"II" else ">"
        ifd0 = base + struct.unpack_from(end + "I", data, base + 4)[0]
        for i in range(struct.unpack_from(end + "H", data, ifd0)[0]):
            e = ifd0 + 2 + i * 12
            if struct.unpack_from(end + "H", data, e)[0] == 0x0112:
                struct.pack_into(end + "H", data, e + 8, 1)
                break
    except struct.error:
        return exif
    return bytes(data)


def convert_heic(src: Path, quality: int, overwrite: bool) -> tuple[str, str]:
    from PIL import Image
    import pillow_heif

    dst = src.with_suffix(".jpg")
    if dst.exists() and not overwrite:
        return "skipped", f"{src.name} (JPG already exists)"
    pillow_heif.register_heif_opener()
    with Image.open(src) as im:
        exif = _reset_orientation(im.info.get("exif") or b"")
        icc = im.info.get("icc_profile")
        xmp = im.info.get("xmp")
        img = im.convert("RGB") if im.mode != "RGB" else im
        save_args = {
            "quality": quality,
            "subsampling": 0,      # 4:4:4, keeps full colour resolution
            "optimize": True,      # smaller file, no quality cost
        }
        if exif:
            save_args["exif"] = exif
        if icc:
            save_args["icc_profile"] = icc
        if xmp:
            save_args["xmp"] = xmp
        tmp = dst.with_name(dst.name + ".part")
        img.save(tmp, "JPEG", **save_args)
    os.replace(tmp, dst)  # only appears once fully written
    st = src.stat()
    os.utime(dst, (st.st_atime, st.st_mtime))
    return "converted", f"{src.name} -> {dst.name}"

# --------------------------------------------------------------------------- #
# MOV -> MP4
# --------------------------------------------------------------------------- #

def find_ffmpeg() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _probe_codecs(ffmpeg: str, src: Path) -> tuple[str | None, list[str]]:
    """Return (first video codec, [audio codecs]) by parsing `ffmpeg -i` output."""
    out = subprocess.run([ffmpeg, "-hide_banner", "-i", str(src)],
                         capture_output=True, text=True, errors="replace").stderr
    video = re.findall(r"Stream #0:\d+.*?: Video: (\w+)", out)
    audio = re.findall(r"Stream #0:\d+.*?: Audio: (\w+)", out)
    return (video[0] if video else None), audio


def convert_mov(src: Path, ffmpeg: str, overwrite: bool) -> tuple[str, str]:
    dst = src.with_suffix(".mp4")
    if dst.exists() and not overwrite:
        return "skipped", f"{src.name} (MP4 already exists)"
    vcodec, acodecs = _probe_codecs(ffmpeg, src)
    if not vcodec:
        return "failed", f"{src.name}: no video stream found"

    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
           "-map", "0:v:0", "-map", "0:a?",          # main video + all audio
           "-map_metadata", "0",                      # date, GPS, make/model
           "-movflags", "+faststart+use_metadata_tags"]
    notes = []
    if vcodec in MP4_VIDEO_OK:
        cmd += ["-c:v", "copy"]
        if vcodec == "hevc":
            cmd += ["-tag:v", "hvc1"]  # lets Windows/Apple players open HEVC MP4s
    else:
        cmd += ["-c:v", "libx265", "-crf", "16", "-preset", "slow", "-tag:v", "hvc1"]
        notes.append(f"video re-encoded from {vcodec}")
    if all(a in MP4_AUDIO_OK for a in acodecs):
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "alac"]
        notes.append("audio converted to lossless ALAC")

    tmp = dst.with_name(dst.stem + ".part.mp4")
    r = subprocess.run(cmd + [str(tmp)], capture_output=True, text=True, errors="replace")
    if r.returncode != 0:
        tmp.unlink(missing_ok=True)
        return "failed", f"{src.name}: {r.stderr.strip().splitlines()[-1] if r.stderr.strip() else 'ffmpeg error'}"
    os.replace(tmp, dst)
    st = src.stat()
    os.utime(dst, (st.st_atime, st.st_mtime))
    how = "; ".join(notes) if notes else "lossless remux"
    return "converted", f"{src.name} -> {dst.name} ({how})"

# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", type=Path, help="folder containing HEIC/MOV files")
    ap.add_argument("--recursive", action="store_true", help="also convert files in subfolders")
    ap.add_argument("--quality", type=int, default=95, choices=range(80, 101), metavar="80-100",
                    help="JPG quality for photos (default 95: indistinguishable from the "
                         "original; 100 = maximum, roughly double the file size)")
    ap.add_argument("--overwrite", action="store_true", help="replace JPG/MP4 files that already exist")
    ap.add_argument("--photos-only", action="store_true", help="convert HEIC only")
    ap.add_argument("--videos-only", action="store_true", help="convert MOV only")
    args = ap.parse_args()

    root = args.folder.resolve()
    if not root.is_dir():
        sys.exit(f"Not a folder: {root}")
    all_files = sorted(p for p in (root.rglob("*") if args.recursive else root.iterdir())
                       if p.is_file())
    heics = [] if args.videos_only else [p for p in all_files if p.suffix.lower() in HEIC_EXT]
    movs = [] if args.photos_only else [p for p in all_files if p.suffix.lower() in MOV_EXT]
    if not heics and not movs:
        sys.exit("No HEIC or MOV files found." + ("" if args.recursive else " (Try --recursive.)"))

    counts = {"converted": 0, "skipped": 0, "failed": 0}

    def record(status, msg, verbose=False):
        counts[status] += 1
        if status == "failed":
            print(f"  ! {msg}")
        elif verbose:
            print(f"  {msg}")

    if heics:
        try:
            import PIL, pillow_heif  # noqa: F401
        except ImportError:
            sys.exit("Missing libraries. Install them with:\n"
                     "    python -m pip install pillow pillow-heif imageio-ffmpeg")
        print(f"Converting {len(heics)} HEIC photos to JPG (quality {args.quality}) ...")
        with ProcessPoolExecutor() as pool:
            jobs = {pool.submit(convert_heic, f, args.quality, args.overwrite): f for f in heics}
            for n, job in enumerate(as_completed(jobs), 1):
                try:
                    record(*job.result())
                except Exception as e:
                    record("failed", f"{jobs[job].name}: {e}")
                if n % 25 == 0 or n == len(heics):
                    print(f"  {n}/{len(heics)}")

    if movs:
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            sys.exit("ffmpeg not found. Install it with:\n    python -m pip install imageio-ffmpeg")
        print(f"Converting {len(movs)} MOV videos to MP4 ...")
        for f in movs:
            try:
                record(*convert_mov(f, ffmpeg, args.overwrite), verbose=True)
            except Exception as e:
                record("failed", f"{f.name}: {e}")

    print(f"Done: {counts['converted']} converted, {counts['skipped']} skipped, "
          f"{counts['failed']} failed. Original files were left untouched.")


if __name__ == "__main__":
    main()
