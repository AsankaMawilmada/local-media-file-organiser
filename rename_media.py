#!/usr/bin/env python3
"""
Rename photos and videos to the date and time they were taken:

    IMG_5558.jpg                    ->  20261210_150855.jpg
    DJI_20261210160323_0199_D.MP4   ->  20261210_160323.mp4

    python rename_media.py "C:\\Temp\\Trip"

Works through the folder and all its subfolders. Files are only renamed; their
contents are never changed, and nothing is ever deleted or overwritten. If two
files have the same date and time, the second becomes 20261210_150855_1.jpg,
the third _2, and so on.

Where the date comes from, best first:
  photos: EXIF "date taken" -> date in the file name
  videos: iPhone local creation date -> date in the file name -> video creation time
Files with no date anywhere are left alone and listed at the end (use
--use-modified-date to name them by their "date modified" instead).

Needs organise_media.py in the same folder. HEIC files are read if pillow-heif
is installed.
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from organise_media import _date_from_name, _parse_tiff, _read_exif, read_mp4_details  # noqa: E402

PHOTO_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".dng"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".3gp"}


def _heic_date(path: Path) -> datetime | None:
    try:
        from PIL import Image
        import pillow_heif
        pillow_heif.register_heif_opener()
        with Image.open(path) as im:
            exif = im.info.get("exif") or b""
        if exif[:6] == b"Exif\x00\x00":
            exif = exif[6:]
        return _parse_tiff(exif)[0] if exif else None
    except Exception:
        return None


def date_taken(path: Path, use_mtime: bool) -> tuple[datetime | None, str]:
    """Return (datetime, source) for a media file."""
    ext = path.suffix.lower()
    name_dt = _date_from_name(path.name)
    try:
        if ext in (".jpg", ".jpeg"):
            dt = _read_exif(path)[0]
            if dt:
                return dt, "EXIF"
        elif ext in (".heic", ".heif"):
            dt = _heic_date(path)
            if dt:
                return dt, "EXIF"
        elif ext in VIDEO_EXT:
            apple, mvhd, _ = read_mp4_details(path)
            if apple:
                return apple, "iPhone date"
            if name_dt:
                return name_dt, "file name"
            if mvhd:
                return mvhd, "video metadata"
    except Exception as e:
        print(f"  ! could not read {path}: {e}")
    if name_dt:
        return name_dt, "file name"
    if use_mtime:
        return datetime.fromtimestamp(path.stat().st_mtime), "date modified"
    return None, ""


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", type=Path, help="folder to rename files in (subfolders included)")
    ap.add_argument("--use-modified-date", action="store_true",
                    help="name files that have no date taken by their 'date modified'")
    args = ap.parse_args()

    root = args.folder.resolve()
    if not root.is_dir():
        sys.exit(f"Not a folder: {root}")

    files = [p for p in root.rglob("*")
             if p.is_file() and p.suffix.lower() in PHOTO_EXT | VIDEO_EXT]
    print(f"Reading dates of {len(files)} files ...")

    by_dir = defaultdict(list)
    no_date = []
    for p in files:
        dt, src = date_taken(p, args.use_modified_date)
        if dt is None:
            no_date.append(p)
        else:
            by_dir[p.parent].append((dt, p))

    renamed = unchanged = duplicates = failed = 0
    for folder, entries in by_dir.items():
        # Every name currently in the folder is "taken" (case-insensitive, like
        # Windows), so a rename can never overwrite another file.
        taken = {q.name.lower() for q in folder.iterdir()}
        # Files that already have their correct name keep it.
        todo = []
        for dt, p in entries:
            if p.name == f"{dt:%Y%m%d_%H%M%S}{p.suffix.lower()}":
                unchanged += 1
            else:
                todo.append((dt, p))
        for dt, p in sorted(todo, key=lambda e: (e[0], e[1].name.lower())):
            base, ext = f"{dt:%Y%m%d_%H%M%S}", p.suffix.lower()
            new, n = f"{base}{ext}", 0
            # Renaming only the case (e.g. .MP4 -> .mp4) is fine: it's the same file.
            while new.lower() in taken and new.lower() != p.name.lower():
                n += 1
                new = f"{base}_{n}{ext}"
            if new == p.name:
                unchanged += 1
                continue
            try:
                p.rename(p.with_name(new))
            except OSError as e:
                print(f"  ! could not rename {p}: {e}")
                failed += 1
                continue
            taken.discard(p.name.lower())
            taken.add(new.lower())
            renamed += 1
            duplicates += n > 0

    print(f"Done: {renamed} renamed ({duplicates} had the same date/time as another file "
          f"and got a _1, _2 ... suffix), {unchanged} already correctly named, {failed} failed.")
    if no_date:
        print(f"\n{len(no_date)} files have no date taken and were left as they are:")
        for p in sorted(no_date):
            print(f"  {p.relative_to(root)}")
        print("Run again with --use-modified-date to name them by their 'date modified'.")


if __name__ == "__main__":
    main()
