# Local Media File Organiser

Sorts trip photos and videos into folders named by **date and place**:

```
12 Dec - Fitzroy Island      <- attraction / island / park / beach / national park
14 Dec - Kuranda             <- otherwise the suburb or town
16 Dec                       <- no GPS in the file
```

The folders are created inside the same folder, and the files are **moved** into them. Moving takes no extra disk space and is instant. The photos and videos themselves are never changed.

## Requirements

- Python 3.9 or newer. Nothing else to install: the script uses only the standard library.
- An internet connection the first time you run it on a set of photos. After that, place names are cached in `%USERPROFILE%\.media_organiser_geocache.json`.

## Quick start

```powershell
python organise_media.py "C:\Temp\Cairns 10th Dec - 17th Dec 2026 - Combined"
```

The script prints the folders it creates and how many files went into each.

## Options

| Option | Default | What it does |
|---|---|---|
| `--radius-km N` | 2 | Files taken within N km of each other on the same day share a folder. Use a bigger number for fewer folders. |
| `--min-files N` | 3 | Groups with fewer than N files are named after the suburb or town, not a specific attraction. |
| `--infer-minutes N` | 0 (off) | A file without GPS gets the location of the closest-in-time file from the same day, if that file was taken within N minutes. This helps when the phone hadn't locked GPS yet. `30` works well. |
| `--offline` | off | Don't look anything up online: use cached place names only. |

## How it works

1. **Date.** Taken from the file name (for example `20261212_124643.jpg`). If the name has no date, the script uses the photo's EXIF date or the video's creation time, and finally the file's modified date.
2. **Location.** GPS is read from JPEG EXIF data and from the MP4/MOV location tag (Samsung and Apple phones both write one).
3. **Grouping.** For each day, nearby GPS points are grouped (`--radius-km`).
4. **Naming.** Each group's coordinates are looked up on [OpenStreetMap Nominatim](https://nominatim.org/), at about one request per second, as their usage policy requires. In order of preference, a group is named after:
   - an attraction, island, beach, park, viewpoint, waterfall, national park or historic site, if one matches
   - otherwise the suburb, village or town
   - otherwise only the date
5. **Moving.** Files are moved into `<folder>\<date - place>\`. If a file with the same name is already there, it's saved as `name (2).jpg`, so nothing is overwritten.

## Converting iPhone files: HEIC to JPG and MOV to MP4 (`convert_media.py`)

iPhones save photos as HEIC and videos as MOV. This script makes a JPG or MP4 copy of each one.

```powershell
python -m pip install pillow pillow-heif imageio-ffmpeg     # one-time setup

python convert_media.py "C:\Temp\Cairns 10th Dec - 17th Dec 2026 - Combined"
```

- `IMG_1234.HEIC` gets an `IMG_1234.jpg` next to it, and `IMG_1234.MOV` gets an `IMG_1234.mp4`. The originals are **never modified or deleted**. Delete them yourself once you're happy with the converted files.
- Date and GPS are kept in both, so you can run `organise_media.py` afterwards to sort the converted files.
- Run the conversion before organising: the organiser only sorts JPG, MP4 and similar files, not HEIC.

**Photos (HEIC to JPG)** keep the full resolution, full colour detail (4:4:4, no chroma subsampling), the colour profile (iPhone Display P3), all EXIF data (date, GPS, camera settings) and the file timestamps. JPEG always compresses with some loss, so this conversion can't be mathematically lossless. At the default quality of 95 the difference is invisible (tested at 42–51 dB PSNR). Expect each JPG to be about 2 to 2.5 times the size of its HEIC.

**Videos (MOV to MP4)** are **truly lossless**. The video and audio are copied into the MP4 unchanged, with no re-encoding, so quality is bit-for-bit identical, HDR included. This takes seconds, and the MP4 is about the same size as the MOV. Only if a stream isn't allowed in an MP4 (rare on phones, for example ProRes video or PCM audio) is it re-encoded: video to very high quality H.265 (CRF 16), audio to lossless ALAC. The script reports whenever that happens.

| Option | Default | What it does |
|---|---|---|
| `--quality N` | 95 | JPG quality, from 80 to 100. 100 is the maximum but makes files roughly twice as big. Videos aren't affected. |
| `--recursive` | off | Also convert files in subfolders. |
| `--overwrite` | off | Replace JPG or MP4 files that already exist. By default they're skipped, so running the script again is safe. |
| `--photos-only` | off | Convert only HEIC files. |
| `--videos-only` | off | Convert only MOV files. |

## Renaming files to their date taken (`rename_media.py`)

Renames every photo and video in a folder **and all its subfolders** to `YYYYMMDD_HHMMSS`:

```
IMG_5558.jpg                    ->  20261210_150855.jpg
DJI_20261210160323_0199_D.MP4   ->  20261210_160323.mp4
```

```powershell
python rename_media.py "C:\Temp\Cairns 10th Dec - 17th Dec 2026 - Combined"
```

- **Nothing is ever deleted or overwritten.** If two files in the same folder have the same date and time (burst shots, or duplicate copies), they're all kept, as `20261210_150855.jpg`, `20261210_150855_1.jpg`, `20261210_150855_2.jpg` and so on.
- File contents aren't touched: only the name changes. Extensions are made lowercase (`.MP4` becomes `.mp4`).
- Where the date comes from, best first:
  - **photos:** the EXIF "date taken", then a date in the file name
  - **videos:** the iPhone's local-time creation date, then a date in the file name, then the video's creation time
- Files with no date anywhere are left as they are and listed at the end. Add `--use-modified-date` to name them by their Windows "date modified" instead.
- Running it again is safe: files that already have the right name are left alone.
- It needs `organise_media.py` in the same folder, because it reuses that script's date readers.

## Notes

- Only files directly inside the folder are processed (`.jpg .jpeg .mp4 .mov .m4v .3gp`), not files already in subfolders. Running it again later only sorts new files you've added.
- Only GPS coordinates are sent to OpenStreetMap. No file names or images leave your computer.
- Place names come from OpenStreetMap and are sometimes surprising (for example, a "Coral Sea" folder for photos taken on a boat). Rename any folder you like after running the script.

## Making a 4K video (`make_video.py`)

Joins all the photos and videos in a folder (subfolders included) into one 3840×2160 MP4, in date order, with optional text and music. The originals are only read, never changed.

```powershell
python make_video.py "C:\Temp\Trip" --title "Cairns 2026" --folder-captions --music "C:\Music\song.mp3"
```

The video is saved next to the folder as `<folder name> - 4K.mp4`. Each item is encoded to a temporary part in `<folder name> - 4K_parts` first. Those parts are removed when the video is finished. If a run is interrupted, run the same command again and finished parts are reused.

| Option | Default | What it does |
|---|---|---|
| `--title "..."` | none | Big centred title over the first item. |
| `--folder-captions` | off | Shows the subfolder name (for example `12 Dec - Fitzroy Island`) when each folder starts. |
| `--captions FILE` | none | Your own captions, one line per file: `IMG_1234.jpg \| Snorkelling at the reef`. |
| `--image-seconds N` | 4 | How long each photo is shown. |
| `--max-video-seconds N` | full length | Cuts long videos short. |
| `--fade N` | 0.4 | Fade through black between items (0 = hard cuts). |
| `--background blur\|black` | blur | What fills the sides of portrait photos and videos. |
| `--music FILE` | none | Background music, looped. Set its volume with `--music-volume` (0.35). |
| `--video-sound` | off | Keep the videos' own sound. By default videos are silent. With `--music` too, the two are mixed; set the videos' level with `--video-volume` (1.0). |
| `--encoder` | hevc_nvenc | NVIDIA graphics card encoding (needs driver 610+), about 4–5× faster than the processor. If it can't be used, the script says so and switches to `libx264` (processor). Other options: `h264_nvenc`, `libx264`, `libx265` (processor, smaller files, slower), `h264_amf`/`hevc_amf` (AMD), `h264_qsv`/`hevc_qsv` (Intel). |
| `--quality N` | 20 | Lower = better quality and bigger file. 18 is near-lossless. |

Disk space: 4K video at the default quality is about 2–4 GB per 10 minutes. You need roughly double that free while it runs, for the parts.

## YouTube title, description and tags (`youtube_info.py`)

Reads the GPS locations of every photo and video in a folder (subfolders included) and writes a YouTube title, description and tags that name the places visited. The photos and videos are only read.

```powershell
python youtube_info.py "C:\Temp\Trip"
python youtube_info.py "C:\Temp\Trip" --trip-name "Cairns Family Holiday"
```

The result is printed and saved next to the folder as `<folder name> - YouTube.txt`, ready to paste into YouTube Studio:

- **Title** (max 100 characters): the main town, then the top attractions, then the month. For example: `Cairns in 4K – Hartley's Crocodile Adventures, Kuranda & Fitzroy Island | December 2026`.
- **Description**: the trip dates, every place in the order visited with its dates, and hashtags.
- **Tags**: attractions and places first, then general travel tags, within YouTube's 500-character limit.

Place names come from the same OpenStreetMap lookups as `organise_media.py`, so they match its folder names, and the same cache is used. Places with at least `--min-files` photos are also checked against OpenStreetMap's Overpass service for a named attraction there (a zoo, waterfall, gorge, national park ...). If one is found, its name is used instead of the suburb's. Those servers are busy at times: if they don't answer, the suburb name is used, and running the script again later fills in the rest. Answers are cached.

| Option | Default | What it does |
|---|---|---|
| `--trip-name "..."` | main town | Used at the start of the title and in the description. |
| `--offline` | off | Use cached names only: no internet lookups. |
| `--infer-minutes N` | 30 | A file without GPS takes the place of a file taken within N minutes on the same day. |
| `--radius-km`, `--min-files` | 2, 3 | As in `organise_media.py`. |
