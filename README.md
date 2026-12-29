# adfree-m3u8-dl

Download HLS playlists with MPEG-TS segments and combine each video into an MP4.
Videos run in input order. Each video uses a pool of workers to download its
segments, then finishes merging and cleaning up before the next video starts.
If a segment starts with a PNG image, the downloader removes it after checking
for three consecutive MPEG-TS packets immediately after the PNG end marker.
Missing or invalid video data after a PNG triggers the usual segment retries.

## Setup

Use Python 3.14, uv, and FFmpeg with both `ffmpeg` and `ffprobe` on your PATH.
Run these commands from the project directory.

```sh
uv sync
uv run main.py --help
```

## Download one video

```sh
uv run main.py 'https://example.com/01/index.m3u8' -o movie.mp4
```

With one positional URL, the default filename is `cleaned_output.mp4`. A
successful merge replaces any existing file at the chosen path.

## Download a batch

```sh
uv run main.py 'https://example.com/01/index.m3u8' \
  'https://example.com/02/index.m3u8' 'https://example.com/03/index.m3u8' -o ./videos
```

This creates `videos/001.mp4`, `videos/002.mp4`, and `videos/003.mp4` in order.
Omit `-o` to use the current directory.

For custom filenames, save a UTF-8 file named `urls.txt`. Put one URL on each
line and separate the optional filename with a **tab**. Blank lines and lines
starting with `#` are ignored.

```text
# 第一季
https://example.com/01/index.m3u8	第01集.mp4
https://example.com/02/index.m3u8
https://example.com/03/index.m3u8	第03集.mp4
```

```sh
uv run main.py -i urls.txt -o ./videos -w 10 -r 3
```

The second entry becomes `002.mp4`. Use filenames without directory components.
Duplicate names, including collisions with automatic numbers, stop the batch
before any downloads. A list always uses batch mode, even with one entry.
Choose either positional URLs or `-i` / `--input`.

Batch mode skips existing output files without checking their contents. To retry
a failed batch, rerun the same command with the same input order. If a segment
exhausts its retries, the video fails without a merge and the queue continues.
The final summary counts completed, skipped and failed videos, plus ads removed
from completed videos. The exit code is 1 if any video failed, 2 for invalid
arguments or input lists, and 0 otherwise.

## Options

| Option | Meaning | Default |
| --- | --- | --- |
| `-i`, `--input` | UTF-8 list file | Use positional URLs |
| `-o`, `--output` | Single filename or batch directory | `cleaned_output.mp4` or current directory |
| `-w`, `--workers` | Concurrent segment downloads per video | 10 |
| `-r`, `--retries` | Extra attempts per failed segment | 3 |
| `--no-ad-filter` | Keep all segments and skip ffprobe | Filtering enabled |

## Ad filtering

The downloader selects the highest-bandwidth variant in a master playlist.
It checks whether the `EXTINF` durations in each `EXT-X-DISCONTINUITY` group
correspond to whole frames at common frame rates. A group of at most 60 seconds
can be skipped when it fits a different frame rate from the matching main
video groups on both sides. Compatible doubled rates are treated together.
When the breaks are clear, only the remaining segments are downloaded and
ffprobe is skipped.

For ambiguous timing, missing groups or inconclusive transitions, the downloader
fetches all segments and compares their resolution and frame rate with the most
common ffprobe signature. Unreadable signatures produce a warning and the
segments are kept. Both methods are heuristics. To preserve intentional changes
in video format, disable filtering.

```sh
uv run main.py 'https://example.com/01/index.m3u8' --no-ad-filter -o full.mp4
```

## Offline checks

```sh
uv run python -m unittest -v
uv run ruff check .
uv run ruff format --check .
```

The reference test uses the 673 original segment durations in
`test_durations.txt`, one discontinuity group per line. It verifies that the
downloader skips 9 segments (36.53 seconds), requests 664 segments in total
and runs no ffprobe commands. HTTP and media commands are mocked in these tests.
