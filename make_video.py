#!/usr/bin/env python3
"""
Join a folder of photos and videos into one 4K (3840x2160) MP4, with text.

    python make_video.py "C:\\Temp\\Trip"
    python make_video.py "C:\\Temp\\Trip" --title "Cairns 2026" --folder-captions
    python make_video.py "C:\\Temp\\Trip" --music "C:\\Music\\song.mp3" --encoder libx264

Files are put in date order (date in the file name, else the photo's EXIF date
or the video's creation time, else the file's modified date). Subfolders are
included, so it works on folders made by organise_media.py; --folder-captions
then shows each folder's name ("12 Dec - Fitzroy Island") when it begins.

Photos are shown for --image-seconds each. Photos and videos that aren't 16:9
(portrait phone shots, for example) sit on a blurred copy of themselves rather
than black bars (--background black to change). iPhone HDR videos are
tone-mapped so they don't look washed out.

Text:
  --title "..."          big centred title over the first item
  --folder-captions      subfolder name, bottom left, when a new folder starts
  --captions FILE        your own caption per file. One line per file:
                             IMG_1234.jpg | Snorkelling at the reef
                             20261212_124643.mp4 | Cable car to Kuranda

The original photos and videos are only read, never changed. The finished video
goes next to the folder ("<folder name> - 4K.mp4") unless you give --output.
Each item is first encoded to a temporary part in "<output name>_parts"; those
parts are removed once the final video is written. If the run is interrupted,
run the same command again and finished parts are reused.

Requires:  python -m pip install pillow pillow-heif imageio-ffmpeg
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

W, H = 3840, 2160
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".bmp", ".tif", ".tiff"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp", ".mts", ".m2ts", ".wmv"}
FONT_CANDIDATES = [r"C:\Windows\Fonts\segoeuib.ttf", r"C:\Windows\Fonts\arialbd.ttf",
                   r"C:\Windows\Fonts\arial.ttf"]
PART_PATTERNS = ("seg_*.mp4", "img_*.jpg", "txt_*.txt", "font.ttf", "list.txt",
                 "*.part.mp4", "filter_*.txt")


@dataclass
class Item:
    path: Path
    kind: str                 # "image" or "video"
    when: datetime
    duration: float = 0.0     # seconds on screen
    has_audio: bool = False
    hdr: bool = False
    caption: str = ""

# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #

def find_ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        sys.exit("ffmpeg not found. Install it with:\n    python -m pip install imageio-ffmpeg")


def run(cmd: list[str], cwd: Path) -> None:
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, errors="replace")
    if r.returncode != 0:
        lines = [l for l in r.stderr.strip().splitlines() if l.strip()]
        raise RuntimeError("\n      ".join(lines[-6:]) or "ffmpeg error")

# --------------------------------------------------------------------------- #
# Scanning and ordering
# --------------------------------------------------------------------------- #

NAME_DATE = re.compile(r"(20\d{2})(\d{2})(\d{2})[_\-]?(\d{2})(\d{2})(\d{2})")


def date_from_name(p: Path) -> datetime | None:
    m = NAME_DATE.search(p.stem)
    if m:
        try:
            return datetime(*map(int, m.groups()))
        except ValueError:
            pass
    return None


def image_date(p: Path) -> datetime | None:
    try:
        from PIL import Image
        with Image.open(p) as im:
            exif = im.getexif()
            raw = exif.get_ifd(0x8769).get(36867) or exif.get(306)  # DateTimeOriginal / DateTime
        return datetime.strptime(str(raw).strip()[:19], "%Y:%m:%d %H:%M:%S") if raw else None
    except Exception:
        return None


def probe_video(ffmpeg: str, p: Path) -> tuple[float, bool, bool, datetime | None]:
    """(duration, has_audio, is_hdr, creation_time) from `ffmpeg -i` output."""
    out = subprocess.run([ffmpeg, "-hide_banner", "-i", str(p)],
                         capture_output=True, text=True, errors="replace").stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", out)
    dur = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0
    video_lines = re.findall(r"Stream #0:\d+.*?: Video: .*", out)
    first_video = video_lines[0] if video_lines else ""
    hdr = "arib-std-b67" in first_video or "smpte2084" in first_video
    has_audio = bool(re.search(r"Stream #0:\d+.*?: Audio: ", out))
    when = None
    c = re.search(r"creation_time\s*:\s*(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})", out)
    if c:
        try:
            # Stored in UTC: convert to local time so it sorts alongside photos.
            utc = datetime.fromisoformat(f"{c[1]}T{c[2]}+00:00")
            when = utc.astimezone().replace(tzinfo=None)
        except ValueError:
            pass
    return dur, has_audio, hdr, when


def read_captions(path: Path) -> dict[str, str]:
    caps = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if "|" in line and not line.lstrip().startswith("#"):
            name, text = line.split("|", 1)
            caps[name.strip().lower()] = text.strip()
    return caps

# --------------------------------------------------------------------------- #
# Encoding settings
# --------------------------------------------------------------------------- #

def encoder_args(encoder: str, quality: int, preset: str) -> list[str]:
    hevc = ["-tag:v", "hvc1"] if "265" in encoder or "hevc" in encoder else []
    q = str(quality)
    if encoder in ("libx264", "libx265"):
        return ["-c:v", encoder, "-preset", preset, "-crf", q] + hevc
    if encoder.endswith("_nvenc"):
        return ["-c:v", encoder, "-preset", "p5", "-rc", "vbr", "-cq", q, "-b:v", "0"] + hevc
    if encoder.endswith("_qsv"):
        return ["-c:v", encoder, "-preset", "medium", "-global_quality", q] + hevc
    if encoder.endswith("_amf"):
        return ["-c:v", encoder, "-rc", "cqp", "-qp_i", q, "-qp_p", q] + \
               ([] if "hevc" in encoder else ["-qp_b", q]) + hevc
    sys.exit(f"Unknown encoder: {encoder}")


def encoder_works(ffmpeg: str, args) -> bool:
    """Encode a few 4K frames to nowhere to see if the encoder is usable."""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
           "-i", f"color=black:s={W}x{H}:r={args.fps}:d=0.2"]
    cmd += encoder_args(args.encoder, args.quality, args.preset)
    cmd += ["-pix_fmt", "yuv420p", "-f", "null", "-"]
    return subprocess.run(cmd, capture_output=True).returncode == 0


TONEMAP = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
           "tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p")


def fade_alpha(length: float, ramp: float = 0.5) -> str:
    ramp = min(ramp, length / 3)
    return (f"'if(lt(t,{ramp:.3f}),t/{ramp:.3f},"
            f"if(lt(t,{length - ramp:.3f}),1,max(0,({length:.3f}-t)/{ramp:.3f})))'")


def text_filters(item: Item, idx: int, args, parts: Path) -> list[str]:
    """drawtext filters for the title and/or caption, text read from files in `parts`."""
    out = []
    common = "fontfile=font.ttf:expansion=none:fontcolor=white"
    if idx == 0 and args.title:
        tf = parts / "txt_title.txt"
        tf.write_text(args.title, encoding="utf-8")
        t = min(args.title_seconds, item.duration)
        out.append(f"drawtext={common}:textfile={tf.name}:fontsize={args.title_size}"
                   f":shadowcolor=black@0.7:shadowx=6:shadowy=6"
                   f":x=(w-text_w)/2:y=(h-text_h)/2"
                   f":alpha={fade_alpha(t)}:enable='lt(t,{t:.3f})'")
    if item.caption:
        tf = parts / f"txt_{idx:04d}.txt"
        tf.write_text(item.caption, encoding="utf-8")
        t = min(args.caption_seconds, item.duration)
        out.append(f"drawtext={common}:textfile={tf.name}:fontsize={args.caption_size}"
                   f":box=1:boxcolor=black@0.45:boxborderw=36"
                   f":x=140:y=h-text_h-160"
                   f":alpha={fade_alpha(t)}:enable='lt(t,{t:.3f})'")
    return out


def fades(d: float, f: float) -> tuple[list[str], list[str]]:
    if f <= 0:
        return [], []
    f = min(f, d / 3)
    st = max(0.0, d - f)
    return ([f"fade=t=in:st=0:d={f:.3f}", f"fade=t=out:st={st:.3f}:d={f:.3f}"],
            [f"afade=t=in:st=0:d={f:.3f}", f"afade=t=out:st={st:.3f}:d={f:.3f}"])

# --------------------------------------------------------------------------- #
# Making each part
# --------------------------------------------------------------------------- #

def render_still(src: Path, dst: Path, background: str) -> None:
    """Fit a photo into a 3840x2160 frame (correct rotation, sRGB colour)."""
    from PIL import Image, ImageOps, ImageFilter, ImageEnhance
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        icc = im.info.get("icc_profile")
        im = im.convert("RGB")
        if icc:
            try:
                import io
                from PIL import ImageCms
                im = ImageCms.profileToProfile(im, ImageCms.ImageCmsProfile(io.BytesIO(icc)),
                                               ImageCms.createProfile("sRGB"))
            except Exception:
                pass
    scale = min(W / im.width, H / im.height)
    fg = im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))),
                   Image.LANCZOS)
    if background == "blur" and fg.size != (W, H):
        bg = ImageOps.fit(im, (W // 4, H // 4), Image.BILINEAR)
        bg = bg.filter(ImageFilter.GaussianBlur(18))
        bg = ImageEnhance.Brightness(bg).enhance(0.6).resize((W, H), Image.BICUBIC)
    else:
        bg = Image.new("RGB", (W, H), "black")
    bg.paste(fg, ((W - fg.width) // 2, (H - fg.height) // 2))
    bg.save(dst, "JPEG", quality=95, subsampling=0)


def make_part(item: Item, idx: int, out: Path, ffmpeg: str, args, parts: Path) -> None:
    d = item.duration
    vfade, afade = fades(d, args.fade)
    texts = text_filters(item, idx, args, parts)
    # Same colour range/tags for every part (photos decode as full-range), so they join cleanly.
    tail = [f"fps={args.fps}", "setsar=1", "scale=out_range=tv", "format=yuv420p",
            "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"] + texts + vfade

    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    if item.kind == "image":
        still = parts / f"img_{idx:04d}.jpg"
        render_still(item.path, still, args.background)
        cmd += ["-loop", "1", "-framerate", str(args.fps), "-t", f"{d:.3f}", "-i", still.name]
        graph = f"[0:v]{','.join(tail)}[v]"
        use_source_audio = False
    else:
        cmd += ["-t", f"{d:.3f}", "-i", str(item.path)]
        pre = (TONEMAP + ",") if item.hdr else ""
        if args.background == "blur":
            graph = (f"[0:v]{pre}split=2[a][b];"
                     f"[a]scale=960:540:force_original_aspect_ratio=increase,crop=960:540,"
                     f"boxblur=20:2,scale={W}:{H},eq=brightness=-0.15[bg];"
                     f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos[fg];"
                     f"[bg][fg]overlay=(W-w)/2:(H-h)/2,{','.join(tail)}[v]")
        else:
            graph = (f"[0:v]{pre}scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos,"
                     f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:black,{','.join(tail)}[v]")
        use_source_audio = item.has_audio and args.video_sound

    if use_source_audio:
        achain = ["aresample=48000", "aformat=sample_fmts=fltp:channel_layouts=stereo"] + afade
        graph += f";[0:a:0]{','.join(achain)}[a]"
    else:
        cmd += ["-f", "lavfi", "-t", f"{d:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
        graph += ";[1:a]anull[a]"

    script = parts / f"filter_{idx:04d}.txt"
    script.write_text(graph, encoding="utf-8")
    tmp = out.with_name(out.stem + ".part.mp4")
    cmd += ["-/filter_complex", script.name, "-map", "[v]", "-map", "[a]",
            "-t", f"{d:.3f}", "-r", str(args.fps)]
    cmd += encoder_args(args.encoder, args.quality, args.preset)
    cmd += ["-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709",
            "-color_trc", "bt709", "-video_track_timescale", "90000",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", tmp.name]
    run(cmd, parts)
    os.replace(tmp, out)

# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", type=Path, help="folder of photos and videos (subfolders included)")
    ap.add_argument("--output", type=Path, help='output MP4 (default: "<folder> - 4K.mp4" next to the folder)')
    ap.add_argument("--no-subfolders", action="store_true", help="only use files directly in the folder")
    ap.add_argument("--order", choices=["date", "name"], default="date", help="order of items (default date)")
    ap.add_argument("--image-seconds", type=float, default=4, help="how long each photo shows (default 4)")
    ap.add_argument("--max-video-seconds", type=float, default=0,
                    help="cut each video to at most this many seconds (default: full length)")
    ap.add_argument("--fade", type=float, default=0.4,
                    help="fade through black between items, in seconds (0 = hard cuts; default 0.4)")
    ap.add_argument("--background", choices=["blur", "black"], default="blur",
                    help="fill around non-16:9 items (default blur)")
    ap.add_argument("--fps", type=int, default=30, help="frames per second (default 30)")
    ap.add_argument("--title", help="title text over the first item")
    ap.add_argument("--title-seconds", type=float, default=5)
    ap.add_argument("--title-size", type=int, default=170, help="title font size in pixels (default 170)")
    ap.add_argument("--folder-captions", action="store_true",
                    help="show the subfolder name when each new folder starts")
    ap.add_argument("--captions", type=Path, help='text file of "filename | caption" lines')
    ap.add_argument("--caption-seconds", type=float, default=4)
    ap.add_argument("--caption-size", type=int, default=90, help="caption font size in pixels (default 90)")
    ap.add_argument("--font", type=Path, help="a .ttf/.otf font file (default Segoe UI Bold)")
    ap.add_argument("--music", type=Path, help="background music file, looped to the video's length")
    ap.add_argument("--music-volume", type=float, default=0.35, help="default 0.35")
    ap.add_argument("--video-volume", type=float, default=1.0,
                    help="volume of the videos' own sound, with --video-sound and --music (default 1.0)")
    ap.add_argument("--video-sound", action="store_true",
                    help="keep the videos' own sound (default: videos are silent)")
    ap.add_argument("--encoder", default=None,
                    help="hevc_nvenc (default: NVIDIA GPU, fast; falls back to libx264 if the GPU "
                         "can't be used), h264_nvenc, libx264 (CPU), libx265 (CPU, smaller, slower), "
                         "h264_qsv / hevc_qsv (Intel), h264_amf / hevc_amf (AMD)")
    ap.add_argument("--quality", type=int, default=20,
                    help="lower = better quality, bigger file (default 20; 18 is near-lossless)")
    ap.add_argument("--preset", default="medium",
                    help="libx264/libx265 speed: faster, fast, medium (default), slow")
    ap.add_argument("--keep-parts", action="store_true", help="don't remove the temporary parts afterwards")
    args = ap.parse_args()

    root = args.folder.resolve()
    if not root.is_dir():
        sys.exit(f"Not a folder: {root}")
    output = (args.output or root.parent / f"{root.name} - 4K.mp4").resolve()
    if output.suffix.lower() != ".mp4":
        output = output.with_suffix(".mp4")
    parts = output.with_name(output.stem + "_parts")
    ffmpeg = find_ffmpeg()

    # Check the encoder works before spending time on the parts.
    chosen = args.encoder
    args.encoder = chosen or "hevc_nvenc"
    if not encoder_works(ffmpeg, args):
        if chosen:
            sys.exit(f"The {chosen} encoder doesn't work on this PC (no such GPU, or the "
                     f"graphics driver is too old). Try --encoder libx264.")
        print("NVIDIA encoder not available (no NVIDIA GPU, or the driver is too old): "
              "using the CPU encoder (libx264), which is slower.")
        args.encoder = "libx264"

    font = args.font or next((Path(f) for f in FONT_CANDIDATES if Path(f).exists()), None)
    if (args.title or args.folder_captions or args.captions) and not (font and font.exists()):
        sys.exit("No font found: pass one with --font")
    try:
        import PIL  # noqa: F401
    except ImportError:
        sys.exit("Missing libraries. Install them with:\n"
                 "    python -m pip install pillow pillow-heif imageio-ffmpeg")

    # ---- collect files ----
    files = (root.iterdir() if args.no_subfolders else root.rglob("*"))
    files = [p for p in files if p.is_file() and p.suffix.lower() in IMAGE_EXT | VIDEO_EXT
             and parts not in p.parents and p != output]
    # Skip iPhone MOVs that convert_media.py already turned into MP4s (same name).
    stems = {(p.parent, p.stem.lower()) for p in files if p.suffix.lower() == ".mp4"}
    files = [p for p in files if not (p.suffix.lower() == ".mov" and (p.parent, p.stem.lower()) in stems)]
    stems = {(p.parent, p.stem.lower()) for p in files if p.suffix.lower() in {".jpg", ".jpeg"}}
    files = [p for p in files
             if not (p.suffix.lower() in {".heic", ".heif"} and (p.parent, p.stem.lower()) in stems)]
    if not files:
        sys.exit("No photos or videos found.")

    print(f"Reading {len(files)} files ...")
    items: list[Item] = []
    for p in files:
        mtime = datetime.fromtimestamp(p.stat().st_mtime)
        if p.suffix.lower() in IMAGE_EXT:
            when = date_from_name(p) or image_date(p) or mtime
            items.append(Item(p, "image", when, args.image_seconds))
        else:
            dur, has_audio, hdr, created = probe_video(ffmpeg, p)
            if dur <= 0.1:
                print(f"  ! skipping {p.name}: can't read it as a video")
                continue
            if args.max_video_seconds > 0:
                dur = min(dur, args.max_video_seconds)
            items.append(Item(p, "video", date_from_name(p) or created or mtime, dur, has_audio, hdr))
    if args.order == "date":
        items.sort(key=lambda i: (i.when, i.path.name.lower()))
    else:
        items.sort(key=lambda i: str(i.path.relative_to(root)).lower())

    caps = read_captions(args.captions) if args.captions else {}
    prev_folder = None
    for it in items:
        folder = it.path.parent
        if args.folder_captions and folder != root and folder != prev_folder:
            it.caption = folder.name
        prev_folder = folder
        if it.path.name.lower() in caps:
            it.caption = caps[it.path.name.lower()]

    total = sum(i.duration for i in items)
    n_img = sum(i.kind == "image" for i in items)
    print(f"{n_img} photos, {len(items) - n_img} videos, {total / 60:.1f} minutes in all.")
    print(f"Output: {output}  (encoder: {args.encoder})")

    # ---- encode each item ----
    parts.mkdir(parents=True, exist_ok=True)
    if font:
        shutil.copyfile(font, parts / "font.ttf")
    settings = repr((args.fps, args.fade, args.background, args.encoder, args.quality, args.preset,
                     args.title, args.title_seconds, args.title_size, args.caption_seconds,
                     args.caption_size, args.video_sound, str(font)))
    seg_names, failed, joined = [], [], 0.0
    started = time.time()
    for idx, it in enumerate(items):
        st = it.path.stat()
        key = hashlib.sha1(f"{it.path}|{st.st_size}|{st.st_mtime}|{it.duration}|{it.caption}|"
                           f"{idx == 0}|{settings}".encode()).hexdigest()[:10]
        seg = parts / f"seg_{idx:04d}_{key}.mp4"
        label = f"[{idx + 1}/{len(items)}] {it.path.relative_to(root)} ({it.kind}, {it.duration:.0f}s)"
        if seg.exists():
            print(f"{label} - already done")
            seg_names.append(seg.name)
            joined += it.duration
            continue
        print(label, end="", flush=True)
        t0 = time.time()
        try:
            make_part(it, idx, seg, ffmpeg, args, parts)
            seg_names.append(seg.name)
            joined += it.duration
            print(f" - {time.time() - t0:.0f}s")
        except Exception as e:
            failed.append(it.path.name)
            print(f"\n  ! failed: {e}")
    if not seg_names:
        sys.exit("Nothing was encoded.")

    # ---- join ----
    print("Joining parts ...")
    (parts / "list.txt").write_text("".join(f"file '{n}'\n" for n in seg_names), encoding="utf-8")
    tmp = output.with_name(output.stem + ".part.mp4")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "concat", "-safe", "0", "-i", "list.txt"]
    if args.music:
        if not args.music.is_file():
            sys.exit(f"Music file not found: {args.music}")
        out_fade = max(0.0, joined - 3)
        cmd += ["-stream_loop", "-1", "-i", str(args.music.resolve()),
                "-filter_complex",
                f"[0:a]volume={args.video_volume}[a0];[1:a]volume={args.music_volume},"
                f"aresample=48000[a1];[a0][a1]amix=inputs=2:duration=first:normalize=0,"
                f"afade=t=out:st={out_fade:.3f}:d=3[a]",
                "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-map", "0:v", "-map", "0:a", "-c", "copy"]
    cmd += ["-movflags", "+faststart", str(tmp)]
    try:
        run(cmd, parts)
    except RuntimeError as e:
        tmp.unlink(missing_ok=True)
        sys.exit(f"Joining failed: {e}\nThe parts are kept in {parts}; fix the problem and run again.")
    os.replace(tmp, output)

    # ---- tidy up our own temporary files (never the originals) ----
    if not args.keep_parts and not failed:
        for pattern in PART_PATTERNS:
            for f in parts.glob(pattern):
                f.unlink(missing_ok=True)
        try:
            parts.rmdir()
        except OSError:
            pass

    mins = (time.time() - started) / 60
    size = output.stat().st_size / 1e9
    print(f"Done in {mins:.1f} min: {output} ({size:.2f} GB).")
    if failed:
        print(f"{len(failed)} file(s) failed and were left out: {', '.join(failed)}")
        print(f"Parts were kept in {parts} so a re-run only redoes the failed ones.")
    print("Original photos and videos were left untouched.")


if __name__ == "__main__":
    main()
