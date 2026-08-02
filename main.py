import argparse
import logging
import re
import subprocess
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin

import requests

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s - %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


class M3U8Processor:
    def __init__(
        self,
        m3u8_url: str,
        output_file: str,
        max_workers: int,
        headers: dict,
        retries: int,
    ):
        self.m3u8_url = m3u8_url
        self.output_file = Path(output_file).resolve()
        self.max_workers = max_workers
        self.headers = headers
        self.retries = retries
        self.ts_urls: list[str] = []
        self.downloaded_segments: list[Path] = []

    def run(self) -> bool:
        """Main execution flow."""
        self.downloaded_segments.clear()
        with TemporaryDirectory(
            prefix="m3u8_temp_workspace-", dir=Path.cwd()
        ) as temp_dir:
            self.temp_dir = Path(temp_dir)
            logger.info(f"Created temporary workspace: {self.temp_dir}")

            try:
                self._parse_playlist()
            except (requests.RequestException, ValueError) as error:
                logger.error(f"Failed to fetch/parse m3u8: {error}")
                return False

            if not self.ts_urls:
                logger.error("No media segments found in the playlist.")
                return False

            self._download_all_segments()
            if not self.downloaded_segments:
                logger.error("No segments downloaded. Aborting.")
                return False

            valid_segments = self._filter_ads()
            if not valid_segments:
                logger.error("No valid segments left after filtering. Aborting.")
                return False

            if not self._concatenate_video(valid_segments):
                return False
            logger.info("All done!")
            return True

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
            segments: list[str] = []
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
                elif line and not line.startswith("#"):
                    entry_url = urljoin(response.url, line)
                    if bandwidth is None:
                        segments.append(entry_url)
                    else:
                        variants.append((bandwidth, entry_url))
                        bandwidth = None

            if variants:
                _, url = max(variants, key=lambda variant: variant[0])
            else:
                self.ts_urls = segments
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
                    for chunk in response.iter_content(chunk_size=8192):
                        f.write(chunk)
                return filepath
            except Exception as e:  # noqa: BLE001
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

    def _download_all_segments(self):
        """Downloads all segments concurrently."""
        logger.info(f"Starting parallel download ({self.max_workers} concurrent)...")
        failed_count = 0

        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            future_to_url = {
                executor.submit(self._download_segment, i, url): url
                for i, url in enumerate(self.ts_urls)
            }

            for completed, future in enumerate(as_completed(future_to_url), 1):
                filepath = future.result()

                # Simple progress indicator
                print(
                    f"Downloaded {completed}/{len(self.ts_urls)} segments...", end="\r"
                )

                if filepath:
                    self.downloaded_segments.append(filepath)
                else:
                    failed_count += 1

        print()  # Clear the progress line
        logger.info("Download phase complete.")
        if failed_count:
            logger.warning(f"{failed_count} segments failed to download.")

        # Ensure correct chronological order
        self.downloaded_segments.sort()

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
            return result.stdout.strip()
        except subprocess.CalledProcessError:
            return None

    def _filter_ads(self) -> list[Path]:
        """Removes segments that don't match the main video signature."""
        logger.info("Analyzing video signatures (Resolution + Framerate)...")

        signatures = {}
        for filepath in self.downloaded_segments:
            sig = self._get_video_signature(filepath)
            if sig:
                signatures[filepath] = sig

        if not signatures:
            logger.error("Could not determine signature for any files.")
            return []

        # Assume the most common signature belongs to the main movie
        main_signature = Counter(signatures.values()).most_common(1)[0][0]
        logger.info(f"Main video signature detected as: {main_signature}")

        valid_files = []
        for filepath in self.downloaded_segments:
            if signatures.get(filepath) == main_signature:
                valid_files.append(filepath)
            else:
                logger.info(
                    f"Removing injected ad: {filepath.name} (Signature: {signatures.get(filepath)})"
                )
                filepath.unlink()  # Delete the ad segment

        return valid_files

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

        ffmpeg_cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            "concat.txt",
            "-c",
            "copy",
            str(self.output_file),
        ]

        try:
            subprocess.run(
                ffmpeg_cmd,
                cwd=self.temp_dir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                check=True,
            )
            logger.info(f"Success! File saved as {self.output_file}")
            return True
        except subprocess.CalledProcessError:
            logger.error("FFmpeg failed to combine the files.")
            return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Download, clean, and combine m3u8 streams."
    )
    parser.add_argument("url", help="The m3u8 playlist URL")
    parser.add_argument(
        "-o",
        "--output",
        default="cleaned_output.mp4",
        help="Output filename (e.g., movie.mp4)",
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
    args = parser.parse_args()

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

    processor = M3U8Processor(
        m3u8_url=args.url,
        output_file=args.output,
        max_workers=args.workers,
        headers=REQUEST_HEADERS,
        retries=args.retries,
    )
    raise SystemExit(0 if processor.run() else 1)
