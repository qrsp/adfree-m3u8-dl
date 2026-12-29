import argparse
import logging
import re
import subprocess
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin

import requests

from prefilter import Segment, prefilter

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s - %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


def media_chunks(chunks):
    """Skip a leading PNG only when followed by synchronized MPEG-TS packets."""
    signature = b"\x89PNG\r\n\x1a\n"
    end_marker = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"
    packet_size = 188
    chunks = iter(chunks)
    buffer = bytearray()
    for chunk in chunks:
        buffer.extend(chunk)
        if len(buffer) >= len(signature):
            break
    if buffer.startswith(signature):
        # Keep enough overlap to recognize IEND split across HTTP chunks.
        while (end := buffer.find(end_marker)) < 0:
            del buffer[: 1 - len(end_marker)]
            if (chunk := next(chunks, None)) is None:
                raise ValueError("Missing PNG end marker")
            buffer.extend(chunk)
        del buffer[: end + len(end_marker)]
        while len(buffer) < 3 * packet_size:
            if (chunk := next(chunks, None)) is None:
                raise ValueError("Missing or truncated MPEG-TS after PNG")
            buffer.extend(chunk)
        if buffer[: 3 * packet_size : packet_size] != b"\x47" * 3:
            raise ValueError("Invalid MPEG-TS sync after PNG")
    yield bytes(buffer)
    yield from chunks


class M3U8Processor:
    def __init__(
        self,
        m3u8_url: str,
        output_file: str,
        max_workers: int,
        headers: dict,
        retries: int,
        filter_ads: bool = True,
    ):
        self.m3u8_url = m3u8_url
        self.output_file = Path(output_file).absolute()
        self.max_workers = max_workers
        self.headers = headers
        self.retries = retries
        self.filter_ads = filter_ads
        self.segments: list[Segment] = []
        self.ads: list[Segment] = []

    def run(self) -> bool:
        self.ads = []
        with TemporaryDirectory(
            prefix="m3u8_temp_workspace-", dir=Path.cwd()
        ) as temp_dir:
            self.temp_dir = Path(temp_dir)
            self._parse_playlist()
            if not self.segments:
                logger.error("No media segments found in the playlist.")
                return False

            detection = prefilter(self.segments) if self.filter_ads else None
            if detection:
                fps, self.ads = detection
                logger.info("Detected main FPS: %.3f", float(fps))
                self._report_ads()

            excluded = {s.index for s in self.ads}
            selected = [s for s in self.segments if s.index not in excluded]
            paths = self._download_all_segments(selected)
            if not paths:
                return False
            if self.filter_ads and not detection:
                paths = self._filter_ads(selected, paths)
                self._report_ads()
            return self._concatenate_video(paths)

    def _report_ads(self):
        logger.info(
            "Filtered %d ad segments (%s)", len(self.ads), removed_time(self.ads)
        )

    def _parse_playlist(self):
        """Follows master playlists and extracts URLs from the media playlist."""
        url = self.m3u8_url
        visited = set()
        while True:
            if url in visited:
                raise ValueError(f"Playlist references itself: {url}")

            logger.info(f"Fetching playlist: {url}")
            response = requests.get(url, headers=self.headers, timeout=15)
            response.raise_for_status()
            if response.url in visited:
                raise ValueError(f"Playlist references itself: {response.url}")
            visited.update((url, response.url))

            lines = response.text.removeprefix("\ufeff").splitlines()
            if not lines or lines[0].strip() != "#EXTM3U":
                raise ValueError(f"Invalid HLS playlist: {response.url}")

            variants: list[tuple[int, str]] = []
            segments: list[Segment] = []
            duration = None
            group = 0
            bandwidth = None
            for line in lines[1:]:
                line = line.strip()
                if line.startswith("#EXT-X-STREAM-INF:"):
                    attributes = dict(
                        re.findall(
                            r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line.partition(":")[2]
                        )
                    )
                    bandwidth = int(attributes.get("BANDWIDTH", "0"))
                elif line == "#EXT-X-DISCONTINUITY":
                    group += 1
                elif line.startswith("#EXTINF:"):
                    value = line.partition(":")[2].partition(",")[0].strip()
                    duration = (
                        Fraction(value)
                        if re.fullmatch(r"[0-9]+(?:[.][0-9]+)?", value)
                        else None
                    )
                elif line and not line.startswith("#"):
                    entry_url = urljoin(response.url, line)
                    if bandwidth is None:
                        segments.append(
                            Segment(len(segments), entry_url, duration, group)
                        )
                        duration = None
                    else:
                        variants.append((bandwidth, entry_url))
                        bandwidth = None

            if variants:
                _, url = max(variants, key=lambda variant: variant[0])
            else:
                self.segments = segments
                logger.info(f"Found {len(segments)} segments.")
                return

    def _download_segment(self, index: int, url: str) -> Path | None:
        """Downloads a single segment and returns its path, with retry logic."""
        filename = f"segment_{index:05d}.ts"
        filepath = self.temp_dir / filename

        for attempt in range(self.retries + 1):
            try:
                response = requests.get(
                    url, headers=self.headers, stream=True, timeout=15
                )
                response.raise_for_status()
                with filepath.open("wb") as f:
                    f.writelines(media_chunks(response.iter_content(chunk_size=8192)))
                if not filepath.stat().st_size:
                    raise ValueError("Empty segment")
                return filepath
            except (requests.RequestException, OSError, ValueError) as e:
                if attempt < self.retries:
                    logger.warning(
                        f"Attempt {attempt + 1} failed for {filename}: {e}. Retrying..."
                    )
                    time.sleep(2)  # Briefly sleep before retrying
                else:
                    logger.error(
                        f"Failed on {filename} after {self.retries} retries: {e}"
                    )
                    return None

    def _download_all_segments(self, segments: list[Segment]) -> list[Path]:
        total = len(segments)
        paths = {}
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            futures = {
                executor.submit(self._download_segment, s.index, s.url): s.index
                for s in segments
            }
            for completed, future in enumerate(as_completed(futures), 1):
                if path := future.result():
                    paths[futures[future]] = path
                print(
                    f"Downloading: {completed}/{total} ({completed / total:.1%})",
                    end="\r",
                    flush=True,
                )
        print(flush=True)
        if len(paths) != total:
            logger.error("%d segments failed. Aborting video.", total - len(paths))
            return []
        return [paths[s.index] for s in segments]

    def _get_video_signature(self, file_path: Path) -> str | None:
        """Uses ffprobe to extract resolution and framerate."""
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,r_frame_rate",
            "-of",
            "csv=p=0",
            str(file_path),
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            # MPEG-TS can report the same stream under both program and stream.
            line = result.stdout.strip().partition("\n")[0]
            width, height, rate = line.split(",")[:3]
            if int(width) > 0 and int(height) > 0 and Fraction(rate) > 0:
                return f"{width},{height},{rate}"
            return None
        except subprocess.CalledProcessError, ValueError, ZeroDivisionError:
            return None

    def _filter_ads(self, segments: list[Segment], paths: list[Path]) -> list[Path]:
        logger.info("Analyzing video signatures (resolution + framerate)...")
        signatures = []
        for path in paths:
            sig = self._get_video_signature(path)
            if not sig:
                logger.warning(
                    "Unknown ffprobe signature for %s, keeping segment", path.name
                )
            signatures.append(sig)

        counts = Counter(sig for sig in signatures if sig)
        if not counts:
            return paths
        main_signature = counts.most_common(1)[0][0]
        logger.info("Main video signature: %s", main_signature)
        kept = []
        for segment, path, sig in zip(segments, paths, signatures, strict=True):
            if sig and sig != main_signature:
                self.ads.append(segment)
            else:
                kept.append(path)
        return kept

    def _concatenate_video(self, valid_segments: list[Path]) -> bool:
        """Combines all valid .ts files into the final .mp4 using FFmpeg."""
        logger.info(
            f"Combining {len(valid_segments)} valid segments into {self.output_file.name}..."
        )

        concat_list_path = self.temp_dir / "concat.txt"
        with concat_list_path.open("w") as f:
            for filepath in valid_segments:
                # Pathlib name property extracts just the filename for FFmpeg
                f.write(f"file '{filepath.name}'\n")

        with TemporaryDirectory(dir=self.output_file.parent) as staging:
            staged = Path(staging) / self.output_file.name
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    "concat.txt",
                    "-c",
                    "copy",
                    str(staged),
                ],
                cwd=self.temp_dir,
                stdout=subprocess.DEVNULL,
                check=True,
            )
            # Publish only successful merges so a rerun never skips partial output.
            staged.replace(self.output_file)
        return True


def removed_time(ads: list[Segment]) -> str:
    if any(s.duration is None or s.duration <= 0 for s in ads):
        return "duration unknown"
    return f"{float(sum(s.duration for s in ads)):.2f}s"


def read_jobs(
    urls: list[str], source: Path | None, output: Path | None
) -> list[tuple[str, Path]]:
    if source is None and len(urls) == 1:
        return [(urls[0], output or Path("cleaned_output.mp4"))]

    entries = [(url, "") for url in urls]
    if source:
        for number, line in enumerate(
            source.read_text(encoding="utf-8-sig").splitlines(), 1
        ):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            url, _, name = line.partition("\t")
            name = name.strip()
            if (
                not url.strip()
                or "\t" in name
                or (name and (Path(name).name != name or name == ".."))
            ):
                raise ValueError(f"Invalid URL or filename on line {number}")
            entries.append((url.strip(), name))
    if not entries:
        raise ValueError("No URLs in input file")

    directory = output or Path.cwd()
    seen = set()
    jobs = []
    for i, (url, name) in enumerate(entries, 1):
        path = directory / (name or f"{i:03d}.mp4")
        if path in seen:
            raise ValueError(f"Duplicate output filename: {path.name}")
        seen.add(path)
        jobs.append((url, path))
    directory.mkdir(parents=True, exist_ok=True)
    return jobs


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Download, clean, and combine m3u8 streams."
    )
    parser.add_argument("urls", nargs="*", help="The m3u8 playlist URL")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="Single output file or batch directory",
    )
    parser.add_argument(
        "-w",
        "--workers",
        type=int,
        default=10,
        help="Maximum concurrent download workers (default: 10)",
    )
    parser.add_argument(
        "-r",
        "--retries",
        type=int,
        default=3,
        help="Number of download retries for failed segments (default: 3)",
    )
    parser.add_argument(
        "-i",
        "--input",
        type=Path,
        help="UTF-8 list of URLs and optional tab-separated filenames",
    )
    parser.add_argument(
        "--no-ad-filter",
        action="store_true",
        help="Skip playlist filtering and ffprobe",
    )
    args = parser.parse_intermixed_args(argv)
    if bool(args.urls) == bool(args.input):
        parser.error("Provide either URLs or --input")
    if args.workers < 1 or args.retries < 0:
        parser.error("Workers must be positive and retries nonnegative")
    batch = args.input is not None or len(args.urls) > 1
    try:
        jobs = read_jobs(args.urls, args.input, args.output)
    except (ValueError, OSError) as error:
        parser.error(str(error))

    REQUEST_HEADERS = {
        "User-Agent": "mozilla/5.0 (x11; linux x86_64; rv:140.0) gecko/20100101 firefox/140.0",
        "Accept": "*/*",
        "Accept-Language": "zh-tw,zh;q=0.8,en-us;q=0.5,en;q=0.3",
        "Connection": "keep-alive",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "cross-site",
        "DNT": "1",
        "Sec-GPC": "1",
        "TE": "trailers",
    }

    completed = skipped = 0
    ads = []
    for index, (url, path) in enumerate(jobs, 1):
        logger.info("[%d/%d] %s", index, len(jobs), path.name)
        try:
            if batch and path.is_file():
                logger.info("Already exists, skipping")
                skipped += 1
                continue
            processor = M3U8Processor(
                url,
                str(path),
                args.workers,
                REQUEST_HEADERS,
                args.retries,
                filter_ads=not args.no_ad_filter,
            )
            if processor.run():
                completed += 1
                ads.extend(processor.ads)
                logger.info("Completed")
            else:
                logger.error("Failed: %s", path)
        except (
            OSError,
            ValueError,
            requests.RequestException,
            subprocess.SubprocessError,
        ) as error:
            logger.error("Failed: %s (%s)", path, error)

    failed = len(jobs) - completed - skipped
    print("========== Download Summary ==========")
    print(f"Total       {len(jobs)}")
    print(f"Completed   {completed}")
    print(f"Skipped     {skipped}")
    print(f"Failed      {failed}")
    print(f"Ads removed {len(ads)} segments ({removed_time(ads)})")
    print("======================================")
    return int(failed > 0)


if __name__ == "__main__":
    raise SystemExit(main())
