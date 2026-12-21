#!/usr/bin/env python3
"""
Organise photos and videos into folders by date and location.

    "12 Dec - Fitzroy Island"   (attraction / island / park / beach ...)
    "13 Dec - Cairns City"      (fallback: suburb / town)
    "14 Dec"                    (no GPS found)

The folders are created inside the same folder and the files are moved into
them (no extra disk space needed). File contents are never modified.

Usage:
    python organise_media.py "C:\\Temp\\Trip"

Only the Python standard library is needed. Location names come from
OpenStreetMap's Nominatim service (GPS coordinates are sent to it; nothing else).
Results are cached so re-runs are fast.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import struct
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

PHOTO_EXT = {".jpg", ".jpeg"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".3gp"}
CACHE_FILE = Path.home() / ".media_organiser_geocache.json"
USER_AGENT = "local-media-file-organiser/1.0"

# --------------------------------------------------------------------------- #
# Metadata readers (read-only)
# --------------------------------------------------------------------------- #

def _read_exif(path: Path) -> tuple[datetime | None, tuple[float, float] | None]:
    """Return (DateTimeOriginal, (lat, lon)) from a JPEG's EXIF block."""
    with open(path, "rb") as f:
        if f.read(2) != b"\xff\xd8":
            return None, None
        while True:
            marker = f.read(2)
            if len(marker) < 2 or marker[0] != 0xFF:
                return None, None
            if marker[1] in (0xD9, 0xDA):  # end / start of scan
                return None, None
            seg_len = struct.unpack(">H", f.read(2))[0]
            data = f.read(seg_len - 2)
            if marker[1] == 0xE1 and data[:6] == b"Exif\x00\x00":
                return _parse_tiff(data[6:])


def _parse_tiff(t: bytes):
    end = "<" if t[:2] == b"II" else ">"
    u16 = lambda o: struct.unpack(end + "H", t[o:o + 2])[0]
    u32 = lambda o: struct.unpack(end + "I", t[o:o + 4])[0]

    def ifd(off):
        tags = {}
        try:
            for i in range(u16(off)):
                e = off + 2 + i * 12
                tags[u16(e)] = (u16(e + 2), u32(e + 4), e + 8)
        except struct.error:
            pass
        return tags

    def value(entry):
        typ, cnt, voff = entry
        if typ == 2:  # ASCII
            off = voff if cnt <= 4 else u32(voff)
            return t[off:off + cnt].rstrip(b"\x00").decode("ascii", "ignore")
        if typ == 5:  # RATIONAL
            off = u32(voff)
            out = []
            for k in range(cnt):
                n, d = u32(off + 8 * k), u32(off + 8 * k + 4)
                out.append(n / d if d else 0.0)
            return out
        return None

    dt = gps = None
    try:
        ifd0 = ifd(u32(4))
        if 0x8769 in ifd0:
            ex = ifd(u32(ifd0[0x8769][2]))
            raw = value(ex[0x9003]) if 0x9003 in ex else None
            if raw:
                try:
                    dt = datetime.strptime(raw[:19], "%Y:%m:%d %H:%M:%S")
                except ValueError:
                    pass
        if 0x8825 in ifd0:
            g = ifd(u32(ifd0[0x8825][2]))
            if all(k in g for k in (1, 2, 3, 4)):
                lat_d, lon_d = value(g[2]), value(g[4])
                lat = lat_d[0] + lat_d[1] / 60 + lat_d[2] / 3600
                lon = lon_d[0] + lon_d[1] / 60 + lon_d[2] / 3600
                if value(g[1]).upper().startswith("S"):
                    lat = -lat
                if value(g[3]).upper().startswith("W"):
                    lon = -lon
                if abs(lat) > 1e-6 or abs(lon) > 1e-6:
                    gps = (lat, lon)
    except (struct.error, IndexError, TypeError, KeyError):
        pass
    return dt, gps


_ISO6709 = re.compile(rb"([+-]\d{1,2}\.\d+)([+-]\d{1,3}\.\d+)")


# iPhone 'com.apple.quicktime.creationdate', e.g. 2026-12-13T11:27:14+1000 (local wall time)
_APPLE_DATE = re.compile(rb"(20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d)[+-]\d\d:?\d\d")


def _read_mp4(path: Path) -> tuple[datetime | None, tuple[float, float] | None]:
    """Return (creation time, (lat, lon)) from an MP4/MOV 'moov' box."""
    apple, mvhd, gps = read_mp4_details(path)
    return apple or mvhd, gps


def read_mp4_details(path: Path):
    """Return (apple_local_time, mvhd_time_utc_to_pc_local, (lat, lon))."""
    size_total = path.stat().st_size
    with open(path, "rb") as f:
        pos = 0
        while pos < size_total:
            f.seek(pos)
            hdr = f.read(8)
            if len(hdr) < 8:
                break
            size, kind = struct.unpack(">I4s", hdr)
            hlen = 8
            if size == 1:
                size = struct.unpack(">Q", f.read(8))[0]
                hlen = 16
            elif size == 0:
                size = size_total - pos
            if kind == b"moov":
                moov = f.read(min(size - hlen, 50 * 1024 * 1024))
                break
            if size < 8:
                break
            pos += size
        else:
            return None, None, None
        if pos >= size_total:
            return None, None, None

    gps = None
    m = _ISO6709.search(moov)  # Samsung '©xyz' / Apple ISO6709 location
    if m:
        lat, lon = float(m.group(1)), float(m.group(2))
        if abs(lat) > 1e-6 or abs(lon) > 1e-6:
            gps = (lat, lon)

    dt = None
    i = moov.find(b"mvhd")
    if i >= 0:
        ver = moov[i + 4]
        secs = (struct.unpack(">Q", moov[i + 8:i + 16])[0] if ver == 1
                else struct.unpack(">I", moov[i + 8:i + 12])[0])
        if secs > 0:
            utc = datetime(1904, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=secs)
            if utc.year > 1971:
                dt = utc.astimezone().replace(tzinfo=None)

    apple = None
    m = _APPLE_DATE.search(moov)
    if m:
        try:
            apple = datetime.strptime(m.group(1).decode(), "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            pass
    return apple, dt, gps


_NAME_DATE = re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})[_-]?(\d{2})(\d{2})(\d{2})")


def _date_from_name(name: str) -> datetime | None:
    m = _NAME_DATE.search(name)
    if m:
        try:
            return datetime(*map(int, m.groups()))
        except ValueError:
            return None
    return None


def read_media(path: Path) -> dict:
    ext = path.suffix.lower()
    meta_dt = gps = None
    try:
        if ext in PHOTO_EXT:
            meta_dt, gps = _read_exif(path)
        else:
            meta_dt, gps = _read_mp4(path)
    except (OSError, struct.error) as e:
        print(f"  ! could not read metadata of {path.name}: {e}")
    # Filename (phone local time) is most reliable, then metadata, then mtime.
    dt = (_date_from_name(path.name) or meta_dt
          or datetime.fromtimestamp(path.stat().st_mtime))
    return {"path": path, "dt": dt, "gps": gps}

# --------------------------------------------------------------------------- #
# Reverse geocoding (OpenStreetMap Nominatim) with cache
# --------------------------------------------------------------------------- #

# Result types that count as an "attraction" when they are the matched object.
ATTRACTION = {
    "tourism": {"attraction", "viewpoint", "theme_park", "zoo", "aquarium",
                "museum", "gallery", "picnic_site", "artwork"},
    "leisure": {"park", "nature_reserve", "water_park", "garden", "marina",
                "beach_resort", "swimming_area"},
    "natural": {"beach", "peak", "waterfall", "bay", "cape", "reef", "island",
                "wood", "cliff", "volcano", "spring", "gorge", "valley"},
    "boundary": {"national_park", "protected_area"},
    "historic": None,  # any
    "waterway": {"waterfall"},
    "place": {"island", "islet"},
}
# Address fields, best first, used when the matched object isn't an attraction.
# ("tourism" is deliberately absent: it is usually a hotel/apartment name.)
ADDRESS_PRIORITY = ["island", "leisure", "natural", "national_park",
                    "suburb", "neighbourhood", "quarter", "village", "hamlet",
                    "town", "city_district", "city", "municipality", "county"]
LOCALITY = ["suburb", "neighbourhood", "village", "hamlet", "town", "city",
            "municipality", "county", "state"]


class Geocoder:
    def __init__(self, offline: bool = False):
        self.offline = offline
        self.cache = {}
        if CACHE_FILE.exists():
            try:
                self.cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.cache = {}
        self._last = 0.0

    def save(self):
        try:
            CACHE_FILE.write_text(json.dumps(self.cache), encoding="utf-8")
        except OSError:
            pass

    def _query(self, lat, lon, zoom):
        key = f"{lat:.4f},{lon:.4f},{zoom}"
        if key in self.cache:
            return self.cache[key]
        if self.offline:
            return None
        wait = 1.1 - (time.time() - self._last)  # Nominatim: max 1 request/sec
        if wait > 0:
            time.sleep(wait)
        url = "https://nominatim.openstreetmap.org/reverse?" + urllib.parse.urlencode(
            {"lat": f"{lat:.5f}", "lon": f"{lon:.5f}", "format": "jsonv2",
             "zoom": zoom, "addressdetails": 1, "accept-language": "en"})
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        data = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.loads(r.read().decode("utf-8"))
                break
            except Exception as e:  # network hiccup: retry, then give up
                if attempt == 2:
                    print(f"  ! geocoding failed for {lat:.5f},{lon:.5f}: {e}")
                    return None
                time.sleep(3)
        self._last = time.time()
        self.cache[key] = data
        if len(self.cache) % 20 == 0:
            self.save()
        return data

    def name_for(self, lat: float, lon: float) -> str | None:
        # zoom 18 = nearest building/POI; 14 = suburb level fallback.
        for zoom in (18, 14):
            d = self._query(lat, lon, zoom)
            if not d or "error" in d:
                continue
            cat, typ, name = d.get("category"), d.get("type"), d.get("name")
            addr = d.get("address", {})
            if name and cat in ATTRACTION and (ATTRACTION[cat] is None or typ in ATTRACTION[cat]):
                return name
            for k in ADDRESS_PRIORITY:
                if addr.get(k):
                    return addr[k]
        return None

    def locality_for(self, lat: float, lon: float) -> str | None:
        d = self._query(lat, lon, 14)
        if d and "error" not in d:
            addr = d.get("address", {})
            for k in LOCALITY:
                if addr.get(k):
                    return addr[k]
        return None

# --------------------------------------------------------------------------- #
# Planning
# --------------------------------------------------------------------------- #

def haversine_km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = (math.sin((la2 - la1) / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2)
    return 2 * 6371 * math.asin(math.sqrt(h))


def cluster(points, radius_km):
    """Greedy clustering: each point joins the first cluster whose centre is within radius."""
    clusters = []  # [centre_lat, centre_lon, members]
    for idx, p in points:
        for c in clusters:
            if haversine_km((c[0], c[1]), p) <= radius_km:
                c[2].append((idx, p))
                n = len(c[2])
                c[0] += (p[0] - c[0]) / n
                c[1] += (p[1] - c[1]) / n
                break
        else:
            clusters.append([p[0], p[1], [(idx, p)]])
    return clusters


def safe_folder(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", name).strip(" .")
    return name[:80] or "Unknown"


def plan(items, geocoder, radius_km, min_files, infer_minutes):
    # Optionally borrow GPS from the nearest-in-time file on the same day.
    if infer_minutes > 0:
        located = sorted((it["dt"], it["gps"]) for it in items if it["gps"])
        for it in items:
            if it["gps"] or not located:
                continue
            best = min(located, key=lambda x: abs((x[0] - it["dt"]).total_seconds()))
            if (best[0].date() == it["dt"].date()
                    and abs((best[0] - it["dt"]).total_seconds()) <= infer_minutes * 60):
                it["gps"], it["inferred"] = best[1], True

    by_day = defaultdict(list)
    for i, it in enumerate(items):
        by_day[it["dt"].date()].append(i)

    for day, idxs in sorted(by_day.items()):
        label = f"{day.day} {day:%b}"
        pts = [(i, items[i]["gps"]) for i in idxs if items[i]["gps"]]
        for c in cluster(pts, radius_km):
            # Name each cluster by majority vote over a few member coordinates.
            members = c[2]
            step = max(1, len(members) // 5)
            sample = [members[k][1] for k in range(0, len(members), step)][:5]
            votes = Counter(n for n in (geocoder.name_for(*p) for p in sample) if n)
            place = votes.most_common(1)[0][0] if votes else None
            if place is None:
                place = geocoder.locality_for(c[0], c[1])
            # Tiny clusters (a stray photo) are named by locality to avoid clutter.
            if len(members) < min_files:
                place = geocoder.locality_for(c[0], c[1]) or place
            for i, _ in members:
                items[i]["folder"] = f"{label} - {safe_folder(place)}" if place else label
        for i in idxs:
            items[i].setdefault("folder", label)
    return items

# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def unique_target(dest: Path) -> Path:
    if not dest.exists():
        return dest
    n = 2
    while True:
        cand = dest.with_name(f"{dest.stem} ({n}){dest.suffix}")
        if not cand.exists():
            return cand
        n += 1


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", type=Path, help="folder containing the photos/videos")
    ap.add_argument("--radius-km", type=float, default=2.0,
                    help="files within this distance on the same day share a folder (default 2)")
    ap.add_argument("--min-files", type=int, default=3,
                    help="clusters smaller than this are named by suburb/town (default 3)")
    ap.add_argument("--infer-minutes", type=float, default=0,
                    help="give files without GPS the location of a file taken within N minutes "
                         "on the same day (default 0 = off: they go in the date-only folder)")
    ap.add_argument("--offline", action="store_true", help="use cached place names only")
    args = ap.parse_args()

    root = args.folder.resolve()
    if not root.is_dir():
        sys.exit(f"Not a folder: {root}")

    files = sorted(p for p in root.iterdir()
                   if p.is_file() and p.suffix.lower() in PHOTO_EXT | VIDEO_EXT)
    if not files:
        sys.exit("No photos or videos found (only files directly in the folder are processed).")
    print(f"Reading metadata of {len(files)} files ...")
    items = [read_media(p) for p in files]
    with_gps = sum(1 for it in items if it["gps"])
    print(f"  {with_gps} have GPS, {len(items) - with_gps} do not.")

    print("Looking up place names (cached after the first run) ...")
    geo = Geocoder(offline=args.offline)
    try:
        plan(items, geo, args.radius_km, args.min_files, args.infer_minutes)
    finally:
        geo.save()

    summary = Counter(it["folder"] for it in items)
    print("\nFolders:")
    for folder in sorted(summary, key=lambda f: (min(it["dt"] for it in items if it["folder"] == f))):
        print(f"  {summary[folder]:5d}  {folder}")

    print("\nMoving files ...")
    for it in items:
        target_dir = root / it["folder"]
        target_dir.mkdir(exist_ok=True)
        # Same-drive move = rename: instant, no extra space, file bytes untouched.
        shutil.move(str(it["path"]), str(unique_target(target_dir / it["path"].name)))
    print(f"Done: {len(items)} files moved into {len(summary)} folders in {root}")


if __name__ == "__main__":
    main()
