#!/usr/bin/env python3
"""
Write a YouTube title, description and tags for a video made from a folder of
photos and videos, naming every place found in their GPS data.

    python youtube_info.py "C:\\Temp\\Trip"
    python youtube_info.py "C:\\Temp\\Trip" --trip-name "Cairns Family Holiday"

The result is printed and saved next to the folder as "<folder name> - YouTube.txt",
ready to copy and paste into YouTube Studio:

  TITLE        up to 100 characters: the main town, the top places, month and year
  DESCRIPTION  the trip dates, every place in the order visited, hashtags
  TAGS         comma separated, within YouTube's 500-character limit

Places are found the same way organise_media.py names its folders (GPS ->
OpenStreetMap, shared cache), so the names match. Files without GPS use their
folder name if it looks like "12 Dec - Fitzroy Island". Photos and videos are
only read, never changed.

Requires:  python -m pip install pillow pillow-heif   (for HEIC/PNG GPS; JPG/MP4/MOV need nothing)
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from datetime import date
from pathlib import Path

from organise_media import Geocoder, plan, read_media

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".tif", ".tiff"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".3gp"}
TITLE_MAX = 100
TAGS_MAX = 500
DESCRIPTION_MAX = 5000
FOLDER_PLACE = re.compile(r"^\d{1,2} [A-Za-z]{3} - (.+)$")   # "12 Dec - Fitzroy Island"
AREA_KEYS = ["city", "town", "village", "municipality", "county"]

# --------------------------------------------------------------------------- #
# Locations
# --------------------------------------------------------------------------- #

def gps_from_image(path: Path) -> tuple[float, float] | None:
    """GPS from any image Pillow can open (HEIC, PNG ...), for files the JPEG reader skips."""
    try:
        from PIL import Image
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except ImportError:
            pass
        with Image.open(path) as im:
            g = im.getexif().get_ifd(0x8825)
        if not all(k in g for k in (1, 2, 3, 4)):
            return None
        dms = lambda v: float(v[0]) + float(v[1]) / 60 + float(v[2]) / 3600
        lat, lon = dms(g[2]), dms(g[4])
        if str(g[1]).upper().startswith("S"):
            lat = -lat
        if str(g[3]).upper().startswith("W"):
            lon = -lon
        return (lat, lon) if abs(lat) > 1e-6 or abs(lon) > 1e-6 else None
    except Exception:
        return None


# Kinds of named things, best first. Ranks 0-3 may rename a place ("Hartley's Crocodile
# Adventures" instead of "Wangetti"); 4 is only listed as "also ...".
ATTRACTION_RANK = [
    ("tourism", {"zoo", "theme_park", "aquarium"}),
    ("natural", {"waterfall", "gorge", "beach", "peak", "bay", "cape", "reef", "volcano"}),
    ("waterway", {"waterfall"}),
    ("boundary", {"national_park"}),
    ("leisure", {"nature_reserve"}),
    ("tourism", {"attraction"}),
    ("leisure", {"garden", "water_park"}),
]
RANK_OF = [0, 1, 1, 2, 2, 3, 4]       # ATTRACTION_RANK index -> rank
RENAME_MAX_RANK = 3
OVERPASS_URLS = ["https://overpass-api.de/api/interpreter",
                 "https://overpass.kumi.systems/api/interpreter"]
KEEP_TAGS = ("tourism", "natural", "waterway", "boundary", "leisure")
# Areas so big they'd label every place on the coast.
TOO_BIG = re.compile(r"marine park|world heritage|protected area|sea country|habitat area", re.I)


def _rank(tags: dict) -> int | None:
    for i, (k, values) in enumerate(ATTRACTION_RANK):
        if k in tags and tags[k] in values:
            return RANK_OF[i]
    return None


_overpass_failures = 0      # in a row; after 3 the service is skipped for this run


def named_things_at(geocoder: Geocoder, points: list, offline: bool) -> list | None:
    """For each point: [name, tags] of the named areas it lies in and named things within
    250 m, from OpenStreetMap's Overpass service. Answers are kept in the organiser's cache.
    None if the service doesn't answer (not cached, so a later run tries again)."""
    global _overpass_failures
    import json, time, urllib.parse, urllib.request
    key = "ovp2|" + ";".join(f"{la:.4f},{lo:.4f}" for la, lo in points)
    if key in geocoder.cache:
        return geocoder.cache[key]
    if offline or _overpass_failures >= 3:
        return None
    # Asking for all names and sorting them out here is much quicker for the server
    # than filtering by tag.
    q = ["[out:json][timeout:50];"]
    for la, lo in points:
        q.append(f"is_in({la},{lo})->.a;(area.a[name];nwr(around:250,{la},{lo})[name];)->.r;"
                 f".r out tags;out count;")
    data = None
    for attempt in range(3):     # the public servers often answer 502/504 for a moment
        req = urllib.request.Request(OVERPASS_URLS[attempt % 2],
                                     data=urllib.parse.urlencode({"data": "".join(q)}).encode(),
                                     headers={"User-Agent": "local-media-file-organiser/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=70) as r:
                data = json.loads(r.read().decode("utf-8"))
            if "remark" in data and not data.get("elements"):   # server-side timeout
                raise RuntimeError(data["remark"])
            break
        except Exception:
            data = None
            time.sleep(2 + 2 * attempt)
    if data is None:
        _overpass_failures += 1
        if _overpass_failures == 3:
            print("  ! the attraction service isn't answering: using suburb names for the "
                  "rest. Run again later to fill them in.")
        return None
    _overpass_failures = 0
    per_point, current = [], []
    for e in data.get("elements", []):
        if e.get("type") == "count":        # end of one point's results
            per_point.append(current)
            current = []
            continue
        tags = e.get("tags", {})
        kept = {k: tags[k] for k in KEEP_TAGS if k in tags}
        if tags.get("name") and kept:
            current.append([tags["name"], kept])
    geocoder.cache[key] = per_point
    geocoder.save()          # keep progress if the run is interrupted
    time.sleep(1)
    return per_point


def pick_attractions(per_point: list, place: str) -> tuple[str | None, list[str], bool]:
    """(a name to use instead of `place` or None, other attractions there to mention,
    whether the place is a sight in itself: a title candidate)."""
    n = len(per_point)
    found = {}                                   # name -> [rank, points it showed up at]
    for things in per_point:
        for name in {nm for nm, tags in things
                     if _rank(tags) is not None and not TOO_BIG.search(nm)}:
            rank = min(_rank(t) for nm, t in things if nm == name)
            r, hits = found.get(name, (rank, 0))
            found[name] = [min(r, rank), hits + 1]
    order = sorted(found, key=lambda nm: (found[nm][0], -found[nm][1], nm))
    rename, notable = None, False
    for nm in order:
        rank, hits = found[nm]
        if rank <= RENAME_MAX_RANK and hits * 2 >= n:          # at half the photo spots or more
            notable = True
            # Keep a place name that is already in the attraction's ("Fitzroy Island
            # National Park" stays "Fitzroy Island").
            if place.lower() not in nm.lower() and nm.lower() not in place.lower():
                rename = nm
            break
    also = [nm for nm in order if nm != rename and (found[nm][1] >= 2 or n == 1)
            and place.lower() not in nm.lower()][:2]
    return rename, also, notable


def spread_sample(points: list, n: int = 5) -> list:
    if len(points) <= n:
        return points
    step = (len(points) - 1) / (n - 1)
    return [points[round(i * step)] for i in range(n)]


def trip_days(dates: list[date]) -> list[date]:
    """Days of the trip, ignoring a stray file or two dated well apart from the rest
    (an edited export saved later, for example)."""
    counts = Counter(dates)
    days = sorted(counts)
    small = max(2, len(dates) // 100)
    while len(days) > 1 and counts[days[-1]] <= small and (days[-1] - days[-2]).days > 2:
        days.pop()
    while len(days) > 1 and counts[days[0]] <= small and (days[1] - days[0]).days > 2:
        days.pop(0)
    return days


def short_range(ds: list[date]) -> str:
    a, b = min(ds), max(ds)
    if a == b:
        return f"{a.day} {a:%b}"
    if a.month == b.month:
        return f"{a.day}–{b.day} {b:%b}"
    return f"{a.day} {a:%b} – {b.day} {b:%b}"


def area_of(geocoder: Geocoder, gps) -> dict:
    """Town/city, state and country around a point (suburb-level lookup, cached)."""
    d = geocoder._query(gps[0], gps[1], 14)
    if not d or "error" in d:
        return {}
    a = d.get("address", {})
    return {"area": next((a[k] for k in AREA_KEYS if a.get(k)), None),
            "state": a.get("state"), "country": a.get("country")}

# --------------------------------------------------------------------------- #
# Text helpers
# --------------------------------------------------------------------------- #

def date_range(days: list[date]) -> str:
    a, b = min(days), max(days)
    if a == b:
        return f"{a.day} {a:%B %Y}"
    if (a.year, a.month) == (b.year, b.month):
        return f"{a.day}–{b.day} {b:%B %Y}"
    if a.year == b.year:
        return f"{a.day} {a:%B} – {b.day} {b:%B %Y}"
    return f"{a.day} {a:%B %Y} – {b.day} {b:%B %Y}"


def month_label(days: list[date]) -> str:
    a, b = min(days), max(days)
    if (a.year, a.month) == (b.year, b.month):
        return f"{a:%B %Y}"
    if a.year == b.year:
        return f"{a:%b}–{b:%b %Y}"
    return f"{a:%b %Y}–{b:%b %Y}"


def hashtag(text: str) -> str:
    return "#" + re.sub(r"[^\w]", "", text.title())


def join_names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " & " + names[-1]


def unique(seq):
    seen, out = set(), []
    for s in seq:
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out

# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", type=Path, help="the folder of photos and videos (subfolders included)")
    ap.add_argument("--output", type=Path,
                    help='text file to write (default: "<folder> - YouTube.txt" next to the folder)')
    ap.add_argument("--trip-name", help='use this in the title instead of the main town, '
                                        'e.g. "Cairns Family Holiday"')
    ap.add_argument("--offline", action="store_true", help="use cached place names only")
    ap.add_argument("--radius-km", type=float, default=2, help="as organise_media.py (default 2)")
    ap.add_argument("--min-files", type=int, default=3, help="as organise_media.py (default 3)")
    ap.add_argument("--infer-minutes", type=int, default=30,
                    help="a file without GPS takes the place of a file taken within this many "
                         "minutes on the same day (default 30, 0 = off)")
    args = ap.parse_args()

    root = args.folder.resolve()
    if not root.is_dir():
        sys.exit(f"Not a folder: {root}")
    out_file = (args.output or root.parent / f"{root.name} - YouTube.txt").resolve()

    files = sorted(p for p in root.rglob("*")
                   if p.is_file() and p.suffix.lower() in IMAGE_EXT | VIDEO_EXT)
    if not files:
        sys.exit("No photos or videos found.")

    # ---- when and where was each file taken? ----
    print(f"Reading dates and GPS from {len(files)} files ...")
    media = []
    for p in files:
        m = read_media(p)            # date: file name > metadata > modified time
        if m["gps"] is None and p.suffix.lower() in IMAGE_EXT:
            m["gps"] = gps_from_image(p)
        media.append(m)
    n_gps = sum(m["gps"] is not None for m in media)
    print(f"  {n_gps} of {len(media)} files have GPS.")

    print("Looking up place names (OpenStreetMap, cached) ...")
    geocoder = Geocoder(offline=args.offline)
    try:
        # Same file order and grouping as organise_media.py, so names match its folders.
        plan(media, geocoder, args.radius_km, args.min_files, args.infer_minutes)
        media.sort(key=lambda m: m["dt"])
        place_of = []
        for m in media:
            label = m.get("folder", "")
            place = label.split(" - ", 1)[1] if " - " in label else None
            if place is None and m["path"].parent != root:
                fm = FOLDER_PLACE.match(m["path"].parent.name)
                place = fm[1] if fm else None
            place_of.append(place)
        counts = Counter(p for p in place_of if p)

        # Town / state / country of each place.
        place_info: dict[str, dict] = {}
        points: dict[str, list] = {}
        for m, p in zip(media, place_of):
            if p and m["gps"]:
                points.setdefault(p, []).append(m["gps"])
        for p, pts in points.items():
            place_info[p] = area_of(geocoder, pts[0])

        # Attractions at each place with enough photos (skips drive-by suburbs).
        big = [p for p in points if counts[p] >= args.min_files]
        if big and not args.offline:
            print(f"Looking for attractions at {len(big)} places (OpenStreetMap Overpass, cached) ...")
        display = {p: p for p in counts}
        extras = {p: [] for p in counts}
        is_attraction = {p: False for p in counts}
        for p in big:
            per_point = named_things_at(geocoder, spread_sample(points[p]), args.offline)
            if per_point:
                rename, also, notable = pick_attractions(per_point, p)
                display[p], extras[p], is_attraction[p] = rename or p, also, notable
    finally:
        geocoder.save()

    trip = set(trip_days([m["dt"].date() for m in media]))
    days = sorted(trip)
    area_count, state_count, country_count = Counter(), Counter(), Counter()
    for p, info in place_info.items():
        area_count[info.get("area")] += counts[p]
        state_count[info.get("state")] += counts[p]
        country_count[info.get("country")] += counts[p]
    for c in (area_count, state_count, country_count):
        c.pop(None, None)
    main_area = area_count.most_common(1)[0][0] if area_count else None
    states = [s for s, _ in state_count.most_common()]
    countries = [c for c, _ in country_count.most_common()]
    base = args.trip_name or main_area or (states[0] if states else None) or root.name

    # Places (by display name) in the order first visited, with their days and file counts.
    visited, v_days, v_count, v_suburbs, v_extra, v_attr, v_state = [], {}, Counter(), {}, {}, {}, {}
    for m, p in zip(media, place_of):
        if not p:
            continue
        name = display[p]
        if name not in v_days:
            visited.append(name)
            v_days[name], v_suburbs[name], v_extra[name] = set(), [], []
        if m["dt"].date() in trip:
            v_days[name].add(m["dt"].date())
        v_count[name] += 1
        if p not in v_suburbs[name]:
            v_suburbs[name].append(p)
            v_extra[name] += [e for e in extras[p] if e not in v_extra[name] and e != name]
        v_attr[name] = v_attr.get(name, False) or is_attraction[p]
        v_state.setdefault(name, place_info.get(p, {}).get("state"))

    # ---- title: attractions first, then the most-photographed places, as many as fit ----
    main_state = states[0] if states else None
    highlights = [n for n in sorted(visited, key=lambda n: (not v_attr[n], -v_count[n]))
                  if n.lower() != base.lower() and v_count[n] >= args.min_files
                  and "airport" not in n.lower() and (not main_state or v_state[n] in (main_state, None))]
    when = month_label(days)
    title = f"{base} in 4K | {when}"
    for k in range(len(highlights), 0, -1):
        cand = f"{base} in 4K – {join_names(highlights[:k])} | {when}"
        if len(cand) <= TITLE_MAX:
            title = cand
            break
    title = title[:TITLE_MAX]

    # ---- description ----
    region = ", ".join(unique([main_area] + states[:1] + countries[:2]))
    if args.trip_name:
        intro = f"{args.trip_name}{f' – {region}' if region else ''}, {date_range(days)}."
    elif region:
        intro = f"Highlights from a trip to {region}, {date_range(days)}."
    else:
        intro = f"Highlights from {base}, {date_range(days)}."
    lines = [intro + " Filmed in 4K."]
    if visited:
        lines += ["", "📍 Places in this video:"]
        for n in visited:
            when_n = short_range(sorted(v_days[n])) + " – " if v_days[n] else ""
            near = [s for s in v_suburbs[n] if s.lower() != n.lower()][:2]
            where = f" ({', '.join(near)})" if near else ""
            also = f" – also {join_names(v_extra[n])}" if v_extra[n] else ""
            lines.append(f"• {when_n}{n}{where}{also}")
    hashtags = [hashtag(h) for h in unique([main_area or base] + states[:1] + countries[:1])][:3]
    lines += ["", " ".join(unique(hashtags + ["#4K", "#Travel"]))]
    description = "\n".join(lines)
    if len(description) > DESCRIPTION_MAX:
        description = description[:DESCRIPTION_MAX - 1] + "…"

    # ---- tags: highlights, then every other place, then general travel tags (500 chars max) ----
    loc = main_area or base
    year = str(max(days).year)
    other = [n for n in sorted(visited, key=lambda n: -v_count[n]) if n not in highlights]
    candidates = unique(
        [base, loc] + highlights + [e for n in highlights for e in v_extra[n]] + states[:1] +
        countries + [f"{loc} travel", f"things to do in {loc}", f"{loc} 4K", f"{loc} {year}"] +
        [f"{s} travel" for s in states[:1]] + [f"{c} travel" for c in countries[:1]] +
        ["travel vlog", "4K travel video"] + other + ["travel", when])
    tags, used = [], 0
    for tag in candidates:
        tag = re.sub(r"[,<>]", " ", tag).strip()
        cost = len(tag) + (2 if " " in tag else 0) + (1 if tags else 0)   # YouTube counts quotes + commas
        if len(tag) <= 100 and used + cost <= TAGS_MAX:
            tags.append(tag)
            used += cost

    text = f"TITLE\n{title}\n\nDESCRIPTION\n{description}\n\nTAGS\n{', '.join(tags)}\n"
    out_file.write_text(text, encoding="utf-8")
    print("\n" + "=" * 70 + "\n" + text + "=" * 70)
    print(f"Saved to {out_file}")
    if not visited:
        print("No places found: none of the files have GPS and the folder names don't name "
              "a place. Use --trip-name to set the title.")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
