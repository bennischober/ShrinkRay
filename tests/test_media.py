"""Media probing tests. Split from tests/test_shrinkray.py (2026-10-23)."""

import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from shrinkray.tools import ffprobe as read_media
from shrinkray.tools import process as tools_process


class _FakeProc:
    def __init__(self, stdout: bytes, returncode: int | None = None) -> None:
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(b"")
        self.pid = os.getpid()
        self.returncode = returncode

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            raise subprocess.TimeoutExpired("ffprobe", timeout)
        return self.returncode

    def terminate(self) -> None:
        self.returncode = -15

    def kill(self) -> None:
        self.returncode = -9


class TestReadMedia(unittest.TestCase):
    def test_parse_frame_rate(self):
        self.assertEqual(read_media.parse_frame_rate("25/1"), 25.0)
        self.assertAlmostEqual(read_media.parse_frame_rate("30000/1001"), 29.97002997, places=6)
        self.assertEqual(read_media.parse_frame_rate("29.97"), 29.97)
        self.assertIsNone(read_media.parse_frame_rate("0/0"))
        self.assertIsNone(read_media.parse_frame_rate(None))
        self.assertIsNone(read_media.parse_frame_rate("garbage"))

    def test_get_raw_duration(self):
        self.assertEqual(
            read_media.get_raw_duration(
                {"tags": {"NUMBER_OF_FRAMES-eng": 100}, "avg_frame_rate": "25/1"}
            ),
            4.0,
        )
        self.assertEqual(
            read_media.get_raw_duration({"nb_frames": 100, "avg_frame_rate": "30000/1001"}),
            100 / (30000 / 1001),
        )
        self.assertIsNone(read_media.get_raw_duration({}))
        self.assertIsNone(
            read_media.get_raw_duration({"tags": {"NUMBER_OF_FRAMES": 10}, "avg_frame_rate": "0/0"})
        )

    def test_get_duration(self):
        self.assertEqual(
            read_media.get_duration({"tags": {"DURATION-eng": "01:02:03.400000000"}}), "01:02:03"
        )
        self.assertEqual(
            read_media.get_duration({"tags": {"DURATION-de": "01:02:03.400000000"}}), "01:02:03"
        )
        self.assertEqual(
            read_media.get_duration({"tags": {"DURATION": "01:02:03.400000000"}}), "01:02:03"
        )
        self.assertIsNone(read_media.get_duration({"tags": {}}))
        self.assertIsNone(read_media.get_duration({}))
        # configured language takes precedence
        self.assertEqual(
            read_media.get_duration(
                {"tags": {"DURATION-de": "02:00:00", "DURATION-eng": "01:00:00"}}, "de"
            ),
            "02:00:00",
        )
        self.assertEqual(
            read_media.get_duration(
                {"tags": {"DURATION-de": "02:00:00", "DURATION-eng": "01:00:00"}}, "en"
            ),
            "01:00:00",
        )

    def test_get_video_stream(self):
        streams = [{"codec_type": "audio"}, {"codec_type": "video", "codec_name": "h264"}]
        self.assertEqual(read_media.get_video_stream(streams)["codec_name"], "h264")
        self.assertIsNone(read_media.get_video_stream([]))
        self.assertIsNone(read_media.get_video_stream([{"codec_type": "audio"}]))

    def test_get_audio_languages(self):
        streams = [
            {"codec_type": "audio", "tags": {"language": "de"}},
            {"codec_type": "audio", "tags": {"language": "en"}},
            {"codec_type": "audio", "tags": {}},
            {"codec_type": "video", "tags": {"language": "de"}},
        ]
        self.assertEqual(read_media.get_audio_languages(streams), "de, en")
        self.assertEqual(read_media.get_audio_languages([]), "")

    def test_get_aspect_ratio(self):
        self.assertEqual(read_media.get_aspect_ratio(1920, 1080), "16x9")
        self.assertEqual(read_media.get_aspect_ratio(3840, 2160), "16x9")

    def test_is_hdr(self):
        """Issue #518: the detection is code-fixed on the transfer set - no
        config reaches it; a bt2020nc SDR stream (an SDR transfer) is not HDR."""
        hdr_stream = {"color_space": "bt2020nc", "color_transfer": "smpte2084"}
        sdr_stream = {"color_space": "bt709", "color_transfer": "bt709"}
        self.assertTrue(read_media.is_hdr(hdr_stream))
        self.assertFalse(read_media.is_hdr(sdr_stream))
        self.assertFalse(read_media.is_hdr({}))


class TestFfprobeMetadataBound(unittest.TestCase):
    """Issue #1041: run_ffprobe asks for chapters, so a file with very many
    chapters can produce a large metadata json; the captured read stays capped
    while a normal chaptered file parses as before."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.movie = Path(self.tmp.name) / "movie.mkv"
        self.movie.write_bytes(b"x" * 8)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_run_ffprobe_bounds_a_large_chapter_list(self) -> None:
        payload = json.dumps(
            {"chapters": [{"id": i, "tags": {"title": f"chapter {i}"}} for i in range(100)]}
        ).encode()
        self.assertGreater(len(payload), 100)
        with (
            patch.object(read_media, "FFPROBE_METADATA_MAX_BYTES", 100),
            patch.object(tools_process, "terminate_tree"),
            patch.object(tools_process.subprocess, "Popen", return_value=_FakeProc(payload)),
            self.assertRaises(RuntimeError) as ctx,
        ):
            read_media.run_ffprobe(self.movie)
        self.assertIn("exceeded 100 bytes", str(ctx.exception))
        self.assertIn("movie.mkv", str(ctx.exception))

    def test_run_ffprobe_reports_the_default_ceiling_in_mib_and_bytes(self) -> None:
        proc = _FakeProc(b"x" * (read_media.FFPROBE_METADATA_MAX_BYTES + 1))
        with (
            patch.object(tools_process, "terminate_tree"),
            patch.object(tools_process.subprocess, "Popen", return_value=proc),
            self.assertRaises(RuntimeError) as ctx,
        ):
            read_media.run_ffprobe(self.movie)
        self.assertIn("exceeded 2 MiB (2097152 bytes)", str(ctx.exception))
        self.assertIn("movie.mkv", str(ctx.exception))

    def test_run_ffprobe_keeps_normal_chapters_within_the_ceiling(self) -> None:
        self.assertEqual(read_media.FFPROBE_METADATA_MAX_BYTES, 2 * 1024 * 1024)
        payload = json.dumps(
            {
                "streams": [{"codec_type": "video", "codec_name": "h264"}],
                "format": {"duration": "60.0"},
                "chapters": [
                    {"id": 0, "end_time": "30.000000", "tags": {"title": "One"}},
                    {"id": 1, "end_time": "60.000000", "tags": {"title": "Two"}},
                ],
            }
        ).encode()
        commands: list[list[str]] = []

        def fake_popen(command: list[str], **_kwargs: object) -> _FakeProc:
            commands.append(command)
            return _FakeProc(payload, returncode=0)

        with (
            patch.object(tools_process, "terminate_tree"),
            patch.object(tools_process.subprocess, "Popen", side_effect=fake_popen),
        ):
            probe = read_media.run_ffprobe(self.movie)
        self.assertIn("-show_chapters", commands[0])
        self.assertEqual(
            [chapter["tags"]["title"] for chapter in probe["chapters"]],
            ["One", "Two"],
        )

    def test_run_ffprobe_timeout_names_the_path_and_seconds(self) -> None:
        with (
            patch.object(tools_process, "terminate_tree"),
            patch.object(tools_process.subprocess, "Popen", return_value=_FakeProc(b"")),
            patch.object(tools_process.time, "monotonic", side_effect=[0.0, 0.0, 61.0]),
            self.assertRaises(RuntimeError) as ctx,
        ):
            read_media.run_ffprobe(self.movie)
        self.assertIn("timed out after 60s", str(ctx.exception))
        self.assertIn("movie.mkv", str(ctx.exception))

    def test_run_ffprobe_child_shares_the_callers_process_group(self) -> None:
        """The short metadata probe keeps the caller's process group, so a
        terminal Ctrl-C reaches ffprobe directly as it did under
        subprocess.run (issue #1041 integration review)."""
        seen: list[dict] = []

        def fake_popen(command: list[str], **kwargs: object) -> _FakeProc:
            seen.append(kwargs)
            return _FakeProc(b'{"streams": []}', returncode=0)

        with (
            patch.object(tools_process, "session_kwargs", return_value={"start_new_session": True}),
            patch.object(tools_process.subprocess, "Popen", side_effect=fake_popen),
        ):
            read_media.run_ffprobe(self.movie)
        self.assertNotIn("start_new_session", seen[0])

    def test_run_ffprobe_does_not_mistake_a_signal_killed_child_for_a_timeout(self) -> None:
        """SIGINT kills ffprobe with Popen returncode -2; that must stay a
        probe failure, not the runner's timed-out sentinel (issue #1041
        review)."""
        with (
            patch.object(tools_process, "terminate_tree"),
            patch.object(
                tools_process.subprocess, "Popen", return_value=_FakeProc(b"", returncode=-2)
            ),
            self.assertRaises(RuntimeError) as ctx,
        ):
            read_media.run_ffprobe(self.movie)
        self.assertIn("ffprobe error for", str(ctx.exception))
        self.assertNotIn("timed out", str(ctx.exception))

    def test_run_ffprobe_returns_without_a_fixed_poll_sleep(self) -> None:
        """A probe whose child exits during the wait returns at once: the
        runner waits on the child's exit instead of sleeping a fixed poll
        interval (issue #1041 integration review)."""

        class FastExitProc(_FakeProc):
            def __init__(self, stdout: bytes) -> None:
                super().__init__(stdout)
                self.polls = 0

            def poll(self) -> int | None:
                self.polls += 1
                return None if self.polls == 1 else 0

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

        payload = b'{"streams": [], "format": {}}'
        with (
            patch.object(tools_process.subprocess, "Popen", return_value=FastExitProc(payload)),
            patch.object(tools_process.time, "sleep") as slept,
        ):
            probe = read_media.run_ffprobe(self.movie)
        self.assertEqual(probe["streams"], [])
        slept.assert_not_called()

    def test_run_ffprobe_terminates_the_child_when_interrupted(self) -> None:
        """An unwind out of the wait (Ctrl-C raises KeyboardInterrupt in the
        main thread) stops the child tree before the pipes are closed, so the
        probe neither leaves ffprobe running nor blocks in the close (issue
        #1041 integration review)."""

        class InterruptedProc(_FakeProc):
            def wait(self, timeout: float | None = None) -> int:
                raise KeyboardInterrupt

        proc = InterruptedProc(b"{}")
        with (
            patch.object(tools_process, "terminate_tree") as terminate,
            patch.object(tools_process.subprocess, "Popen", return_value=proc),
            patch.object(tools_process.time, "sleep", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            read_media.run_ffprobe(self.movie)
        terminate.assert_called_once_with(proc)
        self.assertTrue(proc.stdout.closed)
        self.assertTrue(proc.stderr.closed)


if __name__ == "__main__":
    unittest.main()
