import io
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import Mock, patch

import requests

from main import M3U8Processor, main, media_chunks, read_jobs, removed_time
from prefilter import FRAME_RATES, Segment, matches_fps, prefilter


def groups(*blocks):
    result = []
    for i, block in enumerate(blocks):
        for duration in block:
            result.append(
                Segment(
                    len(result), "test.ts", Fraction(duration) if duration else None, i
                )
            )
    return result


class PrefilterTests(unittest.TestCase):
    def test_frame_rates_and_tolerance(self):
        for fps in FRAME_RATES:
            self.assertTrue(matches_fps(101 / fps, fps))
        self.assertTrue(matches_fps(Fraction("3.336667"), Fraction(30000, 1001)))
        self.assertFalse(matches_fps(Fraction("3.337"), Fraction(30000, 1001)))
        self.assertFalse(matches_fps(Fraction("4.000004"), Fraction(25)))

    def test_fallback_for_ambiguous_or_normal_transitions(self):
        movie = ["3.203200", "3.336667"] * 12
        ad = ["3.366667"]
        for blocks in [
            [movie],
            [movie, movie, movie],
            [movie, ad],
            [ad, movie, movie],
            [movie, ["4"], movie],
            [movie, [None], movie],
            [movie, ["3.333"], movie],
            [movie, ad * 19, movie],
            [movie, ad, ["4.040000"]],
            [movie, ad, ["4.040000"], movie],
            [["3.366667"], ["3.350000"], ["3.366667"]],
            [["4.040000"], ["3.020000"], ["4.040000"]],
            [movie, ["3.353350"], movie],
        ]:
            with self.subTest(blocks=blocks):
                self.assertIsNone(prefilter(groups(*blocks)))

    def test_sixty_second_boundary(self):
        movie = ["3.203200"] * 20
        segments = groups(movie, ["3.366667", "56.633333"], movie)
        rate, ads = prefilter(segments)
        self.assertEqual(rate, Fraction(30000, 1001))
        self.assertEqual(ads, segments[20:22])


class MediaChunkTests(unittest.TestCase):
    signature = b"\x89PNG\r\n\x1a\n"
    end = b"\0\0\0\0IEND\xaeB\x60\x82"
    video = (b"\x47" + bytes(187)) * 5

    def test_plain_ts_unchanged(self):
        chunks = [self.video[:3], self.video[3:], self.end]
        self.assertEqual(b"".join(media_chunks(chunks)), b"".join(chunks))

    def test_variable_png_size_and_split_boundaries(self):
        for size in (161, 9000):
            data = self.signature + bytes(size) + self.end + self.video
            for step in (1, 13, 8192):
                chunks = (data[i : i + step] for i in range(0, len(data), step))
                self.assertEqual(b"".join(media_chunks(chunks)), self.video)

    def test_bad_png_or_invalid_payload(self):
        for suffix in (
            self.video,
            self.end,
            self.end + self.video[:200],
            self.end + b"\x47" + bytes(939),
        ):
            with self.assertRaises(ValueError):
                list(media_chunks([self.signature + suffix]))


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.output = self.directory / "movie.mp4"
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.logs = self.enterContext(self.assertLogs("main", level="INFO"))
        self.get = self.enterContext(patch("main.requests.get"))
        self.get.side_effect = self.fetch
        self.run_command = self.enterContext(patch("main.subprocess.run"))
        self.run_command.side_effect = self.command
        self.playlist = "#EXTM3U\n#EXTINF:4,\na.ts\n#EXTINF:4,\nb.ts\n"
        self.workspaces = []

    def fetch(self, url, **kwargs):
        if url.endswith(".ts"):
            return Mock(iter_content=Mock(return_value=[url.encode()]))
        return Mock(url=url, text=self.playlist)

    def command(self, cmd, **kwargs):
        if cmd[0] == "ffprobe":
            return Mock(stdout="1280,720,30/1")
        self.assertEqual(cmd[0], "ffmpeg")
        folder = kwargs["cwd"]
        self.workspaces.append(folder)
        filenames = (folder / "concat.txt").read_text().splitlines()
        Path(cmd[-1]).write_bytes(
            b"".join((folder / line.split("'")[1]).read_bytes() for line in filenames)
        )

    @patch("main.time.sleep")
    def test_retry_png_without_video(self, sleep):
        png = MediaChunkTests.signature + MediaChunkTests.end
        self.get.side_effect = [
            Mock(url="https://host/list", text="#EXTM3U\n#EXTINF:4,\na.png\n"),
            Mock(iter_content=Mock(return_value=[png])),
            Mock(iter_content=Mock(return_value=[png, MediaChunkTests.video])),
        ]
        self.assertEqual(
            main(["https://host/list", "-o", str(self.output), "-r", "1"]), 0
        )
        sleep.assert_called_once()
        self.assertEqual(self.output.read_bytes(), MediaChunkTests.video)

    def test_reference_playlist(self):
        # Original EXTINF durations, one line per discontinuity group.
        blocks = Path(__file__).with_name("test_durations.txt").read_text().splitlines()
        lines = ["#EXTM3U"]
        index = 0
        for block in blocks:
            lines.append("#EXT-X-DISCONTINUITY")
            for duration in block.split():
                lines.extend([f"#EXTINF:{duration},", f"{index}.ts"])
                index += 1
        self.assertEqual(index, 673)
        self.playlist = "\n".join(lines)
        url = "https://host/list"
        self.assertEqual(main([url, "-o", str(self.output)]), 0)
        excluded = {*range(74, 79), *range(379, 383)}
        expected = [f"https://host/{i}.ts" for i in range(index) if i not in excluded]
        self.assertCountEqual(
            [call.args[0] for call in self.get.call_args_list], [url, *expected]
        )
        self.assertEqual(self.output.read_text(), "".join(expected))
        self.assertEqual(self.run_command.call_count, 1)
        self.assertIn("664/664", self.stdout.getvalue())
        self.assertIn("9 segments (36.53s)", self.stdout.getvalue())
        self.assertTrue(any("29.970" in line for line in self.logs.output))

    def test_single_master_playlist_and_default_name(self):
        self.assertEqual(
            read_jobs(["url"], None, None), [("url", Path("cleaned_output.mp4"))]
        )
        self.get.side_effect = [
            Mock(
                url="https://host/master",
                text="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nlow\n#EXT-X-STREAM-INF:BANDWIDTH=20\nhigh/list",
            ),
            self.fetch("https://host/high/list"),
            self.fetch("a.ts"),
            self.fetch("b.ts"),
        ]
        self.output.write_text("old")
        self.assertEqual(
            main(["https://host/master", "-o", str(self.output), "-w", "1"]), 0
        )
        self.assertEqual(self.get.call_args_list[1].args[0], "https://host/high/list")
        self.assertEqual(self.output.read_bytes(), b"a.tsb.ts")
        self.assertEqual(
            [c.args[0][0] for c in self.run_command.call_args_list],
            ["ffprobe", "ffprobe", "ffmpeg"],
        )

    def test_list_order_skip_and_cleanup(self):
        source = self.directory / "urls.txt"
        source.write_text(
            "\ufeff  # first season\n\nhttps://a/list\t第01集.mp4\nhttps://b/list\nhttps://c/list\n",
            encoding="utf-8",
        )
        skipped = self.directory / "002.mp4"
        skipped.write_text("original")
        barrier = Barrier(2, timeout=3)
        started = []

        def fetch(url, **kwargs):
            if url.endswith("list"):
                self.assertTrue(all(not path.exists() for path in self.workspaces))
                self.assertEqual(len(started), len(self.workspaces))
                started.append(url)
            else:
                barrier.wait()
            return self.fetch(url)

        self.get.side_effect = fetch
        self.assertEqual(
            main(
                [
                    "-i",
                    str(source),
                    "-o",
                    str(self.directory),
                    "-w",
                    "2",
                    "--no-ad-filter",
                ]
            ),
            0,
        )
        self.assertEqual(started, ["https://a/list", "https://c/list"])
        self.assertEqual(
            (self.directory / "第01集.mp4").read_text(), "https://a/a.tshttps://a/b.ts"
        )
        self.assertEqual(skipped.read_text(), "original")
        self.assertTrue((self.directory / "003.mp4").exists())
        self.assertEqual(self.run_command.call_count, 2)
        self.assertIn("Skipped     1", self.stdout.getvalue())

    @patch("main.time.sleep")
    def test_failures_continue_in_order(self, sleep):
        attempts = []

        def fetch(url, **kwargs):
            if url.endswith("list"):
                attempts.append(url)
            if url == "https://a/a.ts":
                raise requests.Timeout()
            return self.fetch(url)

        def command(cmd, **kwargs):
            self.command(cmd, **kwargs)
            if cmd[-1].endswith("002.mp4"):
                raise subprocess.CalledProcessError(1, cmd)

        self.get.side_effect = fetch
        self.run_command.side_effect = command
        urls = [f"https://{host}/list" for host in "abc"]
        out = self.directory / "new"
        self.assertEqual(main([*urls, "-r", "1", "-o", str(out), "--no-ad-filter"]), 1)
        self.assertEqual(attempts, urls)
        sleep.assert_called_once()
        self.assertEqual(self.run_command.call_count, 2)
        self.assertEqual(list(out.iterdir()), [out / "003.mp4"])
        self.assertIn("Failed      2", self.stdout.getvalue())

    def test_all_unknown_signatures_are_kept(self):
        self.run_command.side_effect = [
            Mock(stdout="0,0,0/0"),
            subprocess.CalledProcessError(1, "ffprobe"),
        ]
        proc = M3U8Processor("url", str(self.output), 1, {}, 0)
        paths = [Path("a.ts"), Path("b.ts")]
        self.assertEqual(proc._filter_ads(groups(["4", "4"]), paths), paths)
        self.assertEqual(proc.ads, [])
        self.assertEqual(sum("WARNING" in line for line in self.logs.output), 2)

    def test_unknown_signatures_are_kept(self):
        proc = M3U8Processor("url", str(self.output), 1, {}, 0)
        segments = groups(["4"] * 4)
        paths = [Path(f"{n}.ts") for n in range(4)]
        with patch.object(
            proc, "_get_video_signature", side_effect=["movie", None, "ad", "movie"]
        ):
            self.assertEqual(
                proc._filter_ads(segments, paths), [paths[0], paths[1], paths[3]]
            )
        self.assertEqual(removed_time(proc.ads), "4.00s")
        self.assertTrue(any("WARNING" in line for line in self.logs.output))


class InputTests(unittest.TestCase):
    def test_invalid_input_before_network(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        source = directory / "urls.txt"
        for content in [
            "# empty",
            "a\t002.mp4\nb",
            "a\t../out.mp4",
            "a\t片.mp4\nb\t片.mp4",
        ]:
            source.write_text(content, encoding="utf-8")
            with self.assertRaises(ValueError):
                read_jobs([], source, directory)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["url", "-i", str(source)])
