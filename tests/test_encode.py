"""Encode engine tests. Split from tests/test_shrinkray.py (2026-10-23)."""

import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

from shrinkray import config as config_helper
from shrinkray import db
from shrinkray.engine import encoders as engine_encoders
from shrinkray.engine import pipeline as encode
from shrinkray.engine import pipeline as engine_pipeline
from shrinkray.tools import ffprobe as tools_ffprobe
from shrinkray.tools import handbrake as tools_handbrake
from shrinkray.tools import process as tools_process
from shrinkray.tools import vmaf as tools_vmaf


def _track(kind: str, language: str, default: bool = False, forced: bool = False, name: str = ""):
    """Builds one pipeline track record for the mocked ffprobe seam."""
    return engine_pipeline._TrackInfo(
        kind=kind, language=language, default=default, forced=forced, name=name
    )


def _layout(
    streams: dict[str, int] | None = None,
    chapters: int = 0,
) -> engine_pipeline._StreamLayout:
    """Builds one pipeline file layout for the mocked ffprobe seam."""
    return engine_pipeline._StreamLayout(
        streams=streams if streams is not None else {"video": 1, "audio": 1, "subtitle": 1},
        chapters=chapters,
    )


class TestEncode(unittest.TestCase):
    def test_tracks_survived_reports_a_lost_track(self):
        """Issue #240's verification: an output with fewer audio/subtitle
        streams than the source is reported, not silently accepted."""
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")

            def fake_tracks(file: Path):
                if file == src:
                    return [
                        _track("audio", "deu"),
                        _track("audio", "deu"),
                        _track("subtitle", "eng"),
                    ]
                return [_track("audio", "deu")]

            with mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks):
                ok, detail = tracks_survived(src, out)
        self.assertFalse(ok)
        self.assertIn("1 audio track(s)", detail)
        self.assertIn("1 subtitle track(s)", detail)

    def test_tracks_survived_passes_when_everything_survived(self):
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")

            def fake_tracks(file: Path):
                return [
                    _track("audio", "deu"),
                    _track("audio", "deu"),
                    _track("subtitle", "eng"),
                ]

            with mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks):
                ok, detail = tracks_survived(src, out)
        self.assertTrue(ok)
        self.assertEqual(detail, "")

    def test_tracks_survived_honours_the_language_filters(self):
        """Review finding 2 (mechanical half): a track the configured filter
        removes on purpose is expected missing - only a track the filter
        should have kept can fail the check."""
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")

            # source: deu + fra audio, eng subtitles; output: only deu audio
            def fake_tracks(file: Path):
                if file == src:
                    return [
                        _track("audio", "deu"),
                        _track("audio", "fra"),
                        _track("subtitle", "eng"),
                    ]
                return [_track("audio", "deu")]

            with mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks):
                # the defaults: fra audio is outside the filter (expected
                # missing, NOT a failure) and eng subtitles are inside it
                ok, detail = tracks_survived(
                    src,
                    out,
                    audio_languages=["deu", "eng", "und", "jpn"],
                    subtitle_languages=["eng", "deu", "und"],
                )
                self.assertFalse(ok)
                self.assertNotIn("audio", detail)
                self.assertIn("1 subtitle track(s)", detail)

                # the eng subtitle SURVIVES: only the fra loss remains, and
                # the filter covers it => the check passes
                def fake_tracks_ok(file: Path):
                    if file == src:
                        return [
                            _track("audio", "deu"),
                            _track("audio", "fra"),
                            _track("subtitle", "eng"),
                        ]
                    return [_track("audio", "deu"), _track("subtitle", "eng")]

                with mock.patch(
                    "shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks_ok
                ):
                    ok, detail = tracks_survived(
                        src,
                        out,
                        audio_languages=["deu", "eng", "und", "jpn"],
                        subtitle_languages=["eng", "deu", "und"],
                    )
                    self.assertTrue(ok)
                    self.assertEqual(detail, "")
                # no filter: both losses are failures (the 1:1 default)
                ok, detail = tracks_survived(src, out)
                self.assertFalse(ok)
                self.assertIn("1 audio track(s)", detail)
                self.assertIn("1 subtitle track(s)", detail)

    def test_tracks_survived_knows_every_639_2_b_t_pair(self):
        """Review of #287: only ger/deu and fre/fra were paired, so a filter of
        `chi` with a `zho`-tagged output reported a lost track on a good
        encode. Every B/T pair is the same language."""
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")
            for b_code, t_code in (("chi", "zho"), ("cze", "ces"), ("dut", "nld"), ("wel", "cym")):

                def fake_tracks(file: Path, b=b_code, t=t_code):
                    return [_track("audio", b)] if file == src else [_track("audio", t)]

                with mock.patch(
                    "shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks
                ):
                    ok, detail = tracks_survived(src, out, audio_languages=[b_code])
                self.assertTrue(ok, f"{b_code}/{t_code}: {detail}")

    def test_tracks_survived_matches_both_639_2_spellings(self):
        """HandBrake accepts B and T codes; the muxer tags the output with
        whichever spelling the container carried. deu/ger and fra/fre are
        the same language for the 1:1 check."""
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("audio", "deu"), _track("audio", "fra")]
                # the muxer wrote B-code tags
                return [_track("audio", "ger"), _track("audio", "fre")]

            with mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks):
                ok, detail = tracks_survived(src, out, audio_languages=["deu", "fre"])
        self.assertTrue(ok)
        self.assertEqual(detail, "")

    def test_tracks_survived_reports_unverifiable_as_failure(self):
        """Review finding 4: an ffprobe failure is UNMEASURED, not passed -
        the check fails with unverifiable, and the swap gate treats an
        unverified artifact like a broken one."""
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")
            with mock.patch(
                "shrinkray.engine.pipeline._stream_tracks",
                side_effect=RuntimeError("ffprobe not found"),
            ):
                ok, detail = tracks_survived(src, out)
        self.assertFalse(ok)
        self.assertTrue(detail.startswith("unverifiable:"))
        self.assertNotIn("1 audio track", detail)

    def test_the_encode_command_carries_the_240_contract(self):
        """Issue #240: the container is pinned to MKV, the copy mask covers
        the passthru vocabulary, the fallback is lossless, chapters survive,
        and the language filters ride WITH the all-track flags."""
        from shrinkray.tools.handbrake import build_encode_command

        command = build_encode_command(
            "hb",
            Path("in.mkv"),
            Path("out.mkv"),
            20,
            "svt_av1",
            "3",
            audio_languages=["deu", "eng", "und", "jpn"],
            subtitle_languages=["eng", "deu", "und"],
        )
        joined = command
        # the muxer is pinned: a non-MKV source cannot silently drop
        # PGS/DVB subtitles into an MP4
        self.assertIn("-f", joined)
        self.assertEqual(joined[joined.index("-f") + 1], "av_mkv")
        # the passthru mask: the 12 names that exist in 1.6-1.11
        mask = joined[joined.index("--audio-copy-mask") + 1]
        for name in (
            "aac",
            "ac3",
            "dts",
            "dtshd",
            "eac3",
            "flac",
            "alac",
            "mp2",
            "mp3",
            "opus",
            "truehd",
            "vorbis",
        ):
            self.assertIn(f"copy:{name}", mask)
        self.assertNotIn("copy:pcm", mask, "copy:pcm fails the job on 1.6-1.9")
        # the fallback is lossless
        self.assertEqual(joined[joined.index("--audio-fallback") + 1], "flac24")
        # chapters survive
        self.assertIn("--markers", joined)
        # the filter flags travel WITH the all-track flags (the list alone
        # sets selection to first and would drop every track after it)
        self.assertLess(joined.index("--all-audio"), joined.index("--audio-lang-list"))
        self.assertLess(joined.index("--all-subtitles"), joined.index("--subtitle-lang-list"))
        self.assertEqual(joined[joined.index("--audio-lang-list") + 1], "deu,eng,und,jpn")
        self.assertEqual(joined[joined.index("--subtitle-lang-list") + 1], "eng,deu,und")

    def test_the_language_filters_default_to_every_language(self):
        """None/empty lists = no filter flags at all: every track, every
        language (the old behaviour, and the documented opt-out)."""
        from shrinkray.tools.handbrake import build_encode_command

        command = build_encode_command("hb", Path("in.mkv"), Path("out.mkv"), 20, "svt_av1", "3")
        self.assertNotIn("--audio-lang-list", command)
        self.assertNotIn("--subtitle-lang-list", command)

    def test_the_container_follows_the_source_extension(self):
        """Review finding 3: the muxer is pinned (av_mkv) for an .mkv source
        only - a non-MKV source keeps the extension-derived muxer so its
        bytes and name agree; the 1:1 check catches what that muxer drops."""
        from shrinkray.tools.handbrake import build_encode_command

        mkv = build_encode_command("hb", Path("in.mkv"), Path("out.mkv"), 20, "svt_av1", "3")
        self.assertIn("-f", mkv)
        self.assertEqual(mkv[mkv.index("-f") + 1], "av_mkv")

        mp4 = build_encode_command("hb", Path("in.mp4"), Path("out.mp4"), 20, "svt_av1", "3")
        self.assertNotIn("-f", mp4)

        # uppercase suffix: same rule
        m4v = build_encode_command("hb", Path("in.MKV"), Path("out.MKV"), 20, "svt_av1", "3")
        self.assertIn("-f", m4v)

    def test_cap_threads(self):
        """The thread cap normalizes 0/None/negative to uncapped."""
        self.assertIsNone(engine_pipeline.cap_threads(None))
        self.assertIsNone(engine_pipeline.cap_threads(0))
        self.assertIsNone(engine_pipeline.cap_threads(-3))
        self.assertEqual(engine_pipeline.cap_threads(8), 8)

    def test_encoder_for_is_the_single_source_of_the_codec(self):
        """encoder_for is the only place the output codec is chosen.

        PRODUCT.md makes AV1 the single output codec (issue #21): SDR uses
        svt_av1 and HDR svt_av1_10bit. The six HDR ternaries that used to
        be written per call site had already drifted once (#26), so the choice
        lives in one function and every caller reads it from there. Since
        issue #234 the source's bit depth joins the decision.
        """
        self.assertEqual(engine_encoders.encoder_for(8), "svt_av1")
        self.assertEqual(engine_encoders.encoder_for(10), "svt_av1_10bit")

    def test_no_handbrake_command_emits_h264_or_h265(self):
        """No code path emits H.264 or H.265 any more (issue #21).

        x265 is gone from every path - not demoted to a fallback, not kept
        as an option. The check is on the HandBrake command only: the
        ffmpeg sample extraction uses libx264 for intermediate clips, which
        is not an output codec.
        """
        for command in (
            tools_handbrake.build_encode_command(
                "hb",
                Path("in.mkv"),
                Path("out.mkv"),
                30,
                engine_encoders.encoder_for(8),
                "3",
            ),
            tools_handbrake.build_encode_command(
                "hb",
                Path("in.mkv"),
                Path("out.mkv"),
                30,
                engine_encoders.encoder_for(10),
                "3",
            ),
        ):
            joined = " ".join(command)
            for gone in ("x265", "x264", "x265_10bit", "h265", "h264"):
                self.assertNotIn(gone, joined)
            self.assertIn("svt_av1", joined)

    def test_saved_percent(self):
        result = encode.EncodeResult(
            input=Path("in.mkv"),
            output=Path("out.mkv"),
            success=True,
            input_size=1000,
            output_size=400,
        )
        self.assertEqual(result.saved_percent, 60.0)
        # larger output => negative
        result = encode.EncodeResult(
            input=Path("in.mkv"),
            output=Path("out.mkv"),
            success=True,
            input_size=1000,
            output_size=1500,
        )
        self.assertEqual(result.saved_percent, -50.0)
        # zero sizes => 0
        result = encode.EncodeResult(input=Path("in.mkv"), output=Path("out.mkv"), success=True)
        self.assertEqual(result.saved_percent, 0.0)

    def test_streamed_encode_reaps_exit_code(self):
        """The streamed encode (progress path) must reap the process: at EOF
        Popen.returncode is still None, and reading it without wait() marked
        every successful streamed encode as failed with the whole HandBrake
        log as its error (job #20 was the first full streamed encode and
        exposed this)."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x" * 8)
            # cmd exits 0 and closes its pipes: EOF on stdout is reached,
            # so the streamed loop ends without cancellation
            command = ["cmd", "/c", "exit 0"] if os.name == "nt" else ["true"]
            result = engine_pipeline._encode_with_command(
                src, out, command, progress=lambda p: None
            )
            # the fake encode wrote no output file: the command itself must
            # still have been reaped as SUCCESS (exit 0), reaching the
            # "no output file" check rather than "handbrake failed"
            self.assertIn(result.error in (None, "no output file was written"), (True,))
            self.assertTrue(
                result.success or result.error == "no output file was written",
                f"streamed run misread exit code: success={result.success} error={result.error!r}",
            )

    def test_cancel_responds_during_silence(self):
        """The cancel event must interrupt an encode whose child has gone
        SILENT: the old readline() loop only checked cancel between lines,
        so a hung HandBrake was uninterruptible even by an explicit user
        cancel. The queue-based loop polls every 0.2s."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.mkv"
            out = Path(tmp) / "enc" / "out.mkv"
            (Path(tmp) / "enc").mkdir()
            src.write_bytes(b"x" * 8)
            # a child that emits one line, then goes silent forever
            if os.name == "nt":
                stub = Path(tmp) / "hb_stub.cmd"
                stub.write_bytes(
                    b"@echo off\r\necho Encoding: task 1 of 1, 42.31 %%\r\n"
                    b"ping -n 60 127.0.0.1 >nul\r\n"
                )
            else:
                stub = Path(tmp) / "hb_stub.sh"
                stub.write_bytes(b'#!/bin/sh\necho "Encoding: task 1 of 1, 42.31 %"\nsleep 60\n')
                stub.chmod(0o755)
            cancel = threading.Event()
            result_holder: list = []

            def runner():
                result_holder.append(
                    engine_pipeline._encode_with_command(
                        src, out, [str(stub)], progress=lambda p: None, cancel=cancel
                    )
                )

            thread = threading.Thread(target=runner)
            thread.start()
            time.sleep(2.0)  # let the child print its one line and go silent
            self.assertEqual(len(result_holder), 0, "encode returned before cancel")
            cancel.set()
            thread.join(timeout=15)
            self.assertFalse(thread.is_alive(), "cancel was not honored during silence")
            result = result_holder[0]
            self.assertTrue(result.cancelled)
            self.assertEqual(result.error, "cancelled by user")
            self.assertFalse(out.exists())

    def test_cr_progress_never_looks_stalled(self):
        """THE round-6.11 regression: a child streaming \\r-separated
        progress (real HandBrake's piped shape — measured: progress lines
        contain NO \\n, largest real gap 0.27s) must NEVER be killed by
        the stall watchdog. The old readline() pump never saw those bytes,
        so a healthy encode died after 10 min ('stalled') with its cores
        fully busy. Percent values split across chunks must still parse."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.mkv"
            out = Path(tmp) / "enc" / "out.mkv"
            (Path(tmp) / "enc").mkdir()
            src.write_bytes(b"x" * 8)
            # a child that streams \r-only progress CONTINUOUSLY (gaps of
            # 0.2s, far inside the watchdog window) for ~6s and then
            # exits: with the chunk pump the watchdog can never fire while
            # updates flow — the old readline() pump saw NOTHING and would
            # have killed this child at the 5s mark
            stub = Path(tmp) / "hb_stub.py"
            stub.write_text(
                "import sys, time\n"
                "for i in range(1, 31):\n"
                "    sys.stdout.write(f'Encoding: task 1 of 1, {i}.00 %')\n"
                "    sys.stdout.write('\\r')\n"
                "    sys.stdout.flush()\n"
                "    time.sleep(0.2)\n",
                encoding="utf-8",
            )
            percents: list[float] = []
            with (
                mock.patch("shrinkray.engine.pipeline.stall_timeout_seconds", return_value=5.0),
                mock.patch("shrinkray.engine.pipeline.durations_match", return_value=True),
            ):
                result = engine_pipeline._encode_with_command(
                    src,
                    out,
                    [sys.executable, str(stub)],
                    progress=lambda d: percents.append(d["encode"]["percent"]),
                )
            # ~40 \r-updates over ~12-40s of child runtime: the watchdog
            # (2s) must NEVER have fired despite updates being \r-only...
            self.assertFalse(
                (result.error or "").startswith("stalled"),
                f"watchdog killed a \\r-streaming child: {result.error!r}",
            )
            # ...and the percent parser was fed by the \r lines
            self.assertGreaterEqual(len(percents), 10, f"percents: {percents[:5]}...")
            self.assertIn(1.0, percents)
            self.assertIn(30.0, percents)

    def test_percent_split_across_chunks_still_parses(self):
        """A percent value split mid-number across raw writes ('12.3' | '4 %')
        must still produce one percent event (the tail buffer)."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.mkv"
            out = Path(tmp) / "enc" / "out.mkv"
            (Path(tmp) / "enc").mkdir()
            src.write_bytes(b"x" * 8)
            # printf byte-exact pieces: 'Encoding: task 1 of 1, 12.3' then '4 %'
            stub = Path(tmp) / "hb_stub_split.py"
            stub.write_text(
                "import sys, time\n"
                "sys.stdout.write('Encoding: task 1 of 1, 12.3')\n"
                "sys.stdout.flush()\n"
                "time.sleep(0.5)\n"
                "sys.stdout.write('4 %')\n"
                "sys.stdout.flush()\n",
                encoding="utf-8",
            )
            percents: list[float] = []
            with mock.patch("shrinkray.engine.pipeline.durations_match", return_value=True):
                engine_pipeline._encode_with_command(
                    src,
                    out,
                    [sys.executable, str(stub)],
                    progress=lambda d: percents.append(d["encode"]["percent"]),
                )
            self.assertIn(12.34, percents, f"percents: {percents}")

    def test_stall_watchdog_terminates_hung_child(self):
        """No child output for stall_minutes => the engine terminates the
        hung child itself, removes the partial and reports a FAILURE
        (cancelled=False) so callers do not retry a stalling encode."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.mkv"
            out = Path(tmp) / "enc" / "out.mkv"
            (Path(tmp) / "enc").mkdir()
            src.write_bytes(b"x" * 8)
            if os.name == "nt":
                stub = Path(tmp) / "hb_stub.cmd"
                stub.write_bytes(
                    b"@echo off\r\necho Encoding: task 1 of 1, 42.31 %%\r\n"
                    b"ping -n 60 127.0.0.1 >nul\r\n"
                )
            else:
                stub = Path(tmp) / "hb_stub.sh"
                stub.write_bytes(b'#!/bin/sh\necho "Encoding: task 1 of 1, 42.31 %"\nsleep 60\n')
                stub.chmod(0o755)
            with mock.patch("shrinkray.engine.pipeline.stall_timeout_seconds", return_value=1.0):
                result = engine_pipeline._encode_with_command(
                    src, out, [str(stub)], progress=lambda p: None
                )
            self.assertFalse(result.success)
            self.assertFalse(result.cancelled, "a stall must be a failure, not a cancel")
            self.assertIn("stall", (result.error or "").lower())
            self.assertFalse(out.exists())

    def test_stall_disabled_never_terminates(self):
        """stall_minutes=0 disables the watchdog: a silent child runs until
        it finishes or the user cancels."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.mkv"
            out = Path(tmp) / "enc" / "out.mkv"
            (Path(tmp) / "enc").mkdir()
            src.write_bytes(b"x" * 8)
            with mock.patch("shrinkray.engine.pipeline.stall_timeout_seconds", return_value=None):
                # a silent-but-finishing child: no percent lines at all
                command = ["cmd", "/c", "exit 0"] if os.name == "nt" else ["true"]
                result = engine_pipeline._encode_with_command(
                    src, out, command, progress=lambda p: None
                )
            self.assertFalse(result.cancelled)

    def test_configure_stall_knob(self):
        """The config knob maps minutes to seconds; 0/negative disables."""

        old = tools_process.stall_timeout_seconds()
        try:
            tools_process.configure_stall(2.5)
            self.assertEqual(tools_process.stall_timeout_seconds(), 150.0)
            tools_process.configure_stall(0)
            self.assertIsNone(tools_process.stall_timeout_seconds())
            tools_process.configure_stall(-1)
            self.assertIsNone(tools_process.stall_timeout_seconds())
        finally:
            tools_process.configure_stall((old or 600.0) / 60.0)

    def test_quality_probe_run_stall_is_failure_not_cancel(self):
        """_run reports a stall as code -2 with a stall message - the probe
        callers map it to RuntimeError (failure), never Cancelled."""
        from shrinkray.tools.process import _run

        # a SILENT child (ping's own replies would count as progress)
        command = ["cmd", "/c", "ping -n 60 127.0.0.1 >nul"] if os.name == "nt" else ["sleep", "60"]
        # _run lives in tools.process now (phase 2): the stall lookup happens
        # in ITS namespace, so patch there (patch where the name is looked up)
        with mock.patch("shrinkray.tools.process.stall_timeout_seconds", return_value=1.0):
            code, err = _run(command)
        self.assertEqual(code, -2)
        self.assertIn("stalled", err)

    def test_run_timeout_terminates_the_child_without_a_cancel_event(self):
        """Issue #384: a bounded read (the crop pass's duration ceiling)
        passes timeout= and no cancel event; with the stall watchdog off,
        the runner must still take the watched path and terminate the child
        at the ceiling, reporting -2 like a stall."""
        from shrinkray.tools.process import _run

        command = ["cmd", "/c", "ping -n 60 127.0.0.1 >nul"] if os.name == "nt" else ["sleep", "60"]
        with mock.patch("shrinkray.tools.process.stall_timeout_seconds", return_value=None):
            started = time.monotonic()
            code, err = _run(command, timeout=0.5)
            elapsed = time.monotonic() - started
        self.assertEqual(code, -2)
        self.assertIn("timed out", err)
        self.assertLess(elapsed, 10.0, "the child ran past its ceiling")

    def test_terminated_tree_does_not_hang_on_orphaned_grandchild(self):
        """Regression (the 59-second hang): killing the direct child must
        not leave the caller waiting for an orphaned grandchild that holds
        the pipe write-ends. taskkill /T /F (Windows) kills the whole tree;
        the drain threads reach EOF immediately."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.mkv"
            out = Path(tmp) / "enc" / "out.mkv"
            (Path(tmp) / "enc").mkdir()
            src.write_bytes(b"x" * 8)
            # parent (cmd) spawns a LONG-running grandchild (ping) that
            # inherits the pipes and would keep them open for ~58s
            if os.name == "nt":
                stub = Path(tmp) / "hb_stub.cmd"
                stub.write_bytes(b"@echo off\r\nping -n 60 127.0.0.1 >nul\r\n")
            else:
                stub = Path(tmp) / "hb_stub.sh"
                stub.write_bytes(b'#!/bin/sh\nsh -c "sleep 60" & sleep 60\n')
                stub.chmod(0o755)
            with mock.patch("shrinkray.engine.pipeline.stall_timeout_seconds", return_value=1.0):
                started = time.monotonic()
                result = engine_pipeline._encode_with_command(
                    src, out, [str(stub)], progress=lambda p: None
                )
                elapsed = time.monotonic() - started
            # the stall watchdog fired at ~1s and the FUNCTION RETURNED
            # promptly (old code: 58s waiting for the orphan)
            self.assertFalse(result.success)
            self.assertFalse(result.cancelled)
            self.assertLess(elapsed, 15.0, f"orphan hang: returned after {elapsed:.1f}s")
            self.assertFalse(out.exists())

    def test_stall_writes_telemetry_bundle(self):
        """A stall kill with db_file leaves the evidence bundle in logs/
        (regression: the stall path returned silently - logs/ never even
        existed after one - and the child's collected stderr was
        overwritten by the one-line stall message)."""
        import tempfile

        from shrinkray.telemetry import LOGS_DIRNAME

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.mkv"
            out = Path(tmp) / "enc" / "out.mkv"
            (Path(tmp) / "enc").mkdir()
            src.write_bytes(b"x" * 8)
            db_path = Path(tmp) / "test.db"
            db_path.write_bytes(b"")  # logs/ is created next to it
            stub = Path(tmp) / "hb_stub.cmd"
            if os.name == "nt":
                stub.write_bytes(b"@echo off\r\nping -n 60 127.0.0.1 >nul\r\n")
            else:
                stub.write_bytes(b"#!/bin/sh\nsleep 60\n")
                stub.chmod(0o755)
            with mock.patch("shrinkray.engine.pipeline.stall_timeout_seconds", return_value=1.0):
                result = engine_pipeline._encode_with_command(
                    src, out, [str(stub)], progress=lambda p: None, db_file=db_path
                )
            self.assertFalse(result.success)
            self.assertFalse(result.cancelled)
            bundles = list((db_path.parent / LOGS_DIRNAME).iterdir())
            self.assertEqual(len(bundles), 1, f"expected one stall bundle: {bundles}")
            # the bundle carries the stall reason AND the child's stderr
            text = (bundles[0] / "stderr.txt").read_text(encoding="utf-8", errors="replace")
            self.assertIn("stalled", text)

    def test_disk_watchdog_cancels_when_space_drops(self):
        """When free space on the output drive drops below the floor, the
        streamed encode is cancelled: the process is terminated, the partial
        output (our own product) is removed and the failure names the
        reason - never fill a shared disk."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.mkv"
            out = Path(tmp) / "out.mkv"
            out_dir = Path(tmp) / "enc"
            out_dir.mkdir()
            out = out_dir / "out.mkv"
            src.write_bytes(b"x" * 8)
            # a stub "HandBrake" that writes a partial file and emits percent
            # lines forever (until killed)
            if os.name == "nt":
                script = out_dir / "hb_stub.cmd"
                script.write_bytes(
                    b"@echo off\r\n"
                    b":loop\r\n"
                    b"echo Encoding: task 1 of 1, 42.31 %%\r\n"
                    b"timeout /t 1 /nobreak >nul\r\n"
                    b"goto loop\r\n"
                )
                command = [str(script)]
            else:
                script = out_dir / "hb_stub.sh"
                script.write_bytes(
                    b'#!/bin/sh\nwhile true; do echo "Encoding: task 1 of 1, 42.31 %"; sleep 1; done\n'
                )
                script.chmod(0o755)
                command = [str(script)]
            with mock.patch(
                "shrinkray.engine.pipeline.disk_free_bytes", return_value=1_000_000
            ):  # ~1 MB: below the 1 GiB floor
                result = engine_pipeline._encode_with_command(
                    src, out, command, progress=lambda p: None
                )
            self.assertFalse(result.success)
            self.assertTrue(result.cancelled)
            self.assertIn("disk space", result.error or "")
            self.assertTrue(result.disk_full)
            # the partial output was removed by the engine itself
            self.assertFalse(out.exists())

    def test_disk_watchdog_ignores_unreadable_drive(self):
        """An unreadable drive (disk_free_bytes None) never crashes or
        cancels an encode - the watchdog degrades gracefully."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x" * 8)
            command = ["cmd", "/c", "exit 0"] if os.name == "nt" else ["true"]
            with mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=None):
                result = engine_pipeline._encode_with_command(
                    src, out, command, progress=lambda p: None
                )
            # no cancellation: the watchdog stayed out of the way
            self.assertFalse(result.cancelled)
            self.assertIn(result.success or result.error == "no output file was written", (True,))


class TestEncodeLock(unittest.TestCase):
    """The per-output-dir encode slot: collision-proof, stale-aware."""

    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name).resolve() / "out"

    def tearDown(self):
        self.tmp.cleanup()

    def test_acquire_and_release(self):
        from shrinkray.engine.lock import guard_encodes

        with guard_encodes(self.out, holder="test") as lock:
            self.assertTrue(lock.is_file())
            # pid-stamped, and the holder is named for the busy message
            fields = lock.read_text().split()
            self.assertEqual(int(fields[0]), os.getpid())
            self.assertEqual(fields[1], "test")
            self.assertEqual(len(fields), 3, "the ownership token is written")
        self.assertFalse(lock.exists())

    def test_second_claimant_is_rejected(self):
        from shrinkray.engine.lock import EncodeBusyError, guard_encodes

        with guard_encodes(self.out), self.assertRaises(EncodeBusyError) as ctx:
            guard_encodes(self.out).__enter__()
        self.assertIn("pid", str(ctx.exception))
        self.assertIn("heartbeat", str(ctx.exception))

    def test_the_busy_message_names_the_wait_until_the_slot_goes_stale(self):
        """Issue #1035: a dead holder's lock names the wait left before the
        folder's encode lock can be taken over, conditioned on the holder
        having stopped, and that wait shrinks as the last heartbeat ages."""
        from shrinkray.engine import lock as lock_mod

        self.out.mkdir(parents=True, exist_ok=True)
        lock = lock_mod._lock_path(self.out)
        lock.write_text("999999999 retained-restore 0123456789ab", encoding="ascii")
        with self.assertRaises(lock_mod.EncodeBusyError) as ctx:
            lock_mod.acquire_encode_slot(self.out, holder="test")
        message = str(ctx.exception)
        self.assertIn("retained-restore", message)
        self.assertIn("last heartbeat 0 min ago", message)
        self.assertIn(
            "the folder's encode lock can be taken over after 5 min without a heartbeat", message
        )
        self.assertIn(
            "if its holder has stopped, run the command again after at most 5 min", message
        )

        # a live holder that keeps beating its lock stays refused; the wait is
        # only for a holder that has stopped, never a deadline while it lives
        for _ in range(2):
            os.utime(lock, None)
            with self.assertRaises(lock_mod.EncodeBusyError) as ctx:
                lock_mod.acquire_encode_slot(self.out, holder="test")
            self.assertIn(
                "if its holder has stopped, run the command again after at most 5 min",
                str(ctx.exception),
            )

        # 90 s of silence: 3.5 min of the 5 min window remain
        old = time.time() - 90
        os.utime(lock, (old, old))
        with self.assertRaises(lock_mod.EncodeBusyError) as ctx:
            lock_mod.acquire_encode_slot(self.out, holder="test")
        message = str(ctx.exception)
        self.assertIn("last heartbeat 1 min ago", message)
        self.assertIn("run the command again after at most 4 min", message)

        # an mtime in the future (clock skew) cannot give a countdown, but the
        # rule that frees the lock is still stated
        future = time.time() + 30
        os.utime(lock, (future, future))
        with self.assertRaises(lock_mod.EncodeBusyError) as ctx:
            lock_mod.acquire_encode_slot(self.out, holder="test")
        message = str(ctx.exception)
        self.assertIn(
            "the folder's encode lock can be taken over after 5 min without a heartbeat", message
        )
        self.assertNotIn("at most", message)
        self.assertNotIn("last heartbeat", message)
        lock.unlink()

    def test_the_busy_message_never_counts_down_zero_or_negative_minutes(self):
        """Issue #1035: a steal race can hand the message a lock at or past
        the stale threshold; it states the rule alone, never `after at most
        0 min` or a negative countdown."""
        from shrinkray.engine import lock as lock_mod

        self.out.mkdir(parents=True, exist_ok=True)
        lock = lock_mod._lock_path(self.out)
        lock.write_text("999999999 retained-restore 0123456789ab", encoding="ascii")
        for silence in (lock_mod._LOCK_STALE_SECONDS, lock_mod._LOCK_STALE_SECONDS + 5):
            message = lock_mod._busy_message(self.out, lock, silence)
            self.assertIn(
                "the folder's encode lock can be taken over after 5 min without a heartbeat",
                message,
            )
            self.assertNotIn("at most", message)
            self.assertNotIn("last heartbeat", message)
        lock.unlink()

    def test_a_silent_lock_is_stolen(self):
        """A lock whose holder stopped beating is reclaimed (issue #383):
        the window measures silence, never the pid or the run's age."""
        from shrinkray.engine.lock import _LOCK_STALE_SECONDS, _lock_path, acquire_encode_slot

        self.out.mkdir(parents=True, exist_ok=True)
        lock = _lock_path(self.out)
        lock.write_text("999999999")
        old = time.time() - _LOCK_STALE_SECONDS - 60
        os.utime(lock, (old, old))
        acquired = acquire_encode_slot(self.out, holder="test")
        self.assertEqual(acquired, lock)
        self.assertEqual(int(lock.read_text().split()[0]), os.getpid())
        lock.unlink()

    def test_a_steal_the_filesystem_refuses_is_reported_not_called_busy(self):
        """A rename the filesystem refuses (a read-only library, EBUSY) is not
        "another encoder": reporting it as one names a phantom holder and hides
        the real fault (PR #389's review finding 4, invariant 5)."""
        from shrinkray.engine import lock as lock_mod

        self.out.mkdir(parents=True, exist_ok=True)
        lock = lock_mod._lock_path(self.out)
        lock.write_text("999999999 encode 0123456789ab")
        old = time.time() - lock_mod._LOCK_STALE_SECONDS - 60
        os.utime(lock, (old, old))
        with (
            mock.patch.object(lock_mod.os, "rename", side_effect=OSError("read-only")),
            mock.patch.object(lock_mod, "log_error") as error,
            self.assertRaises(lock_mod.EncodeBusyError) as ctx,
        ):
            lock_mod.acquire_encode_slot(self.out, holder="test")
        self.assertIn("could not take the stale encode lock", str(ctx.exception))
        self.assertNotIn("another encoder is already using", str(ctx.exception))
        messages = " ".join(str(c.args[0]) for c in error.call_args_list)
        self.assertIn("read-only", messages)

    def test_an_unusable_directory_raises_busy_not_oserror(self):
        """A read-only or unmounted library must reach the caller as
        EncodeBusyError: the watcher catches only that (plus Cancelled and
        RuntimeError), so a raw OSError would end the unattended loop.

        Three separate sites are covered, because each is a different call the
        filesystem can refuse: mkdir, resolve, and the exclusive open. Patching only
        mkdir certified a branch the code already wrapped and left the open
        uncovered (PR #409's review round 5, finding 1).
        """
        from shrinkray.engine import lock as lock_mod

        cases = {
            "mkdir": mock.patch.object(Path, "mkdir", side_effect=OSError("EROFS")),
            "resolve": mock.patch.object(Path, "resolve", side_effect=OSError("EACCES")),
            "open": mock.patch.object(lock_mod.os, "open", side_effect=OSError("EROFS")),
        }
        for name, patcher in cases.items():
            with self.subTest(site=name), patcher, self.assertRaises(lock_mod.EncodeBusyError):
                lock_mod.acquire_encode_slot(self.out, holder="test")

    def test_a_failed_stamp_write_removes_the_empty_lock(self):
        """A stamp write that fails (a full disk) must not leave an empty lock that
        reads as a live claim for the whole stale window (PR #409's review
        finding 2)."""
        from shrinkray.engine import lock as lock_mod

        with (
            mock.patch.object(lock_mod.os, "fdopen", side_effect=OSError("ENOSPC")),
            self.assertRaises(lock_mod.EncodeBusyError) as ctx,
        ):
            lock_mod.acquire_encode_slot(self.out, holder="test")
        self.assertIn("could not write the encode lock", str(ctx.exception))
        self.assertFalse(lock_mod._lock_path(self.out).exists())

    def test_a_second_acquisition_on_one_path_survives_the_first_release(self):
        """_OWNED must be per acquisition, not per path: a holder that lost its slot
        and re-acquired it holds two acquisitions in turn, and the first release
        must not delete the second's live lock (PR #409's review finding 1). With a
        path-keyed dict the second acquisition overwrote the first's token and this
        release unlinked a live lock."""
        from shrinkray.engine import lock as lock_mod

        first = lock_mod.acquire_encode_slot(self.out, holder="first")
        # the first holder stalls past the window and a rival steals the slot
        old = time.time() - lock_mod._LOCK_STALE_SECONDS - 60
        os.utime(first, (old, old))
        rival = lock_mod.acquire_encode_slot(self.out, holder="rival")
        self.assertEqual(rival, first)
        # the first holder now finishes, naming its OWN acquisition: the rival's
        # lock must survive
        first_token = lock_mod._OWNED[first][0]
        lock_mod.release_encode_slot(first, first_token)
        self.assertTrue(rival.exists(), "the rival's live lock was deleted")
        self.assertEqual(rival.read_text().split()[1], "rival")
        lock_mod.release_encode_slot(rival)
        self.assertFalse(rival.exists())

    def test_a_failed_release_is_reported(self):
        """A release that cannot unlink is logged, not swallowed: the next encode
        of that directory would be refused for the whole stale window with no
        explanation (PR #389's review finding 5)."""
        from shrinkray.engine import lock as lock_mod

        with (
            mock.patch.object(Path, "unlink", side_effect=OSError("busy")),
            mock.patch.object(lock_mod, "log_error") as error,
            lock_mod.guard_encodes(self.out, holder="test"),
        ):
            pass
        messages = " ".join(str(c.args[0]) for c in error.call_args_list)
        self.assertIn("Could not release the encode lock", messages)

    def test_a_live_holder_in_another_pid_namespace_keeps_the_lock(self):
        """Issue #383's acceptance criterion: two holders whose pids collide
        (the server and a one-shot container are both pid 1) must still
        exclude each other. The heartbeat decides, so the pid is irrelevant.
        """
        from shrinkray.engine.lock import EncodeBusyError, _lock_path, acquire_encode_slot

        self.out.mkdir(parents=True, exist_ok=True)
        lock = _lock_path(self.out)
        # a holder in another namespace: pid 1, which is NOT us here
        lock.write_text("1 serve")
        with self.assertRaises(EncodeBusyError):
            acquire_encode_slot(self.out, holder="test")
        self.assertTrue(lock.exists())
        lock.unlink()

    def test_a_silent_lock_from_a_live_pid_is_reclaimed(self):
        """The pid is not the test: a lock naming a process that IS alive
        (ours) but has not beaten for the stale window is reclaimed, so a
        SIGKILLed run's lock cannot outlive it for hours (issue #383)."""
        from shrinkray.engine.lock import _LOCK_STALE_SECONDS, _lock_path, acquire_encode_slot

        self.out.mkdir(parents=True, exist_ok=True)
        lock = _lock_path(self.out)
        lock.write_text(f"{os.getpid()} encode")
        old = time.time() - _LOCK_STALE_SECONDS - 60
        os.utime(lock, (old, old))
        acquired = acquire_encode_slot(self.out, holder="test")
        self.assertEqual(acquired, lock)
        self.assertEqual(int(lock.read_text().split()[0]), os.getpid())
        lock.unlink()

    def test_an_old_pid_only_lock_is_reclaimed_by_its_mtime(self):
        """Issue #383's upgrade criterion: a lock written before this change
        carries only a pid - and that pid may be ALIVE (the restarted server is
        pid 1 again). It is judged by its mtime like any other, so an upgrade
        never keeps a dead run's lock for the old six-hour window."""
        from shrinkray.engine.lock import _LOCK_STALE_SECONDS, _lock_path, acquire_encode_slot

        self.out.mkdir(parents=True, exist_ok=True)
        lock = _lock_path(self.out)
        # a LIVE pid (ours) in the old, token-less format: pid-only locks must
        # not be honoured on liveness alone
        lock.write_text(str(os.getpid()))
        old = time.time() - _LOCK_STALE_SECONDS - 60
        os.utime(lock, (old, old))
        self.assertEqual(acquire_encode_slot(self.out, holder="test"), lock)
        lock.unlink()

    def test_the_heartbeat_keeps_a_held_slot_alive(self):
        """The holder touches the lock while it runs, so the stale window
        measures silence: a slot held PAST the window is still ours
        (issue #383). The wait proceeds on the BEAT the test is waiting
        for — a beat landing AFTER the stale window has elapsed since
        acquisition — not on a wall-clock guess that the daemon thread got
        scheduled (issue #545: under full-suite CPU stress a 0.2 s sleep
        guaranteed nothing, the lock aged stale and the rival legitimately
        stole the slot). The wait exits only on a beat strictly past the
        window: a heartbeat that beats once BEFORE the window and then
        stops fails here; what the wait proves is that a fresh beat exists
        at assertion time even after the window elapsed — not a cadence
        guarantee (a continuity assertion would be load-fragile by
        nature)."""
        from shrinkray.engine import lock as lock_mod

        with (
            mock.patch.object(lock_mod, "_HEARTBEAT_SECONDS", 0.01),
            mock.patch.object(lock_mod, "_LOCK_STALE_SECONDS", 0.05),
            lock_mod.guard_encodes(self.out, holder="test") as held,
        ):
            acquired = held.stat().st_mtime
            # the assertion must hold the slot PAST the stale window (the
            # #383 contract): wait for a beat whose mtime is later than
            # acquisition + the window. 0.01 s beats against a 0.05 s window
            # put that beat at ~0.06 s; allow ~100x scheduling slack and
            # fail loudly if the heartbeat stopped before then (that is the
            # defect this test exists to catch, not something to wait out)
            deadline = time.monotonic() + 1.0
            while held.stat().st_mtime <= acquired + lock_mod._LOCK_STALE_SECONDS:
                if time.monotonic() >= deadline:
                    self.fail("the heartbeat did not keep the slot alive past the stale window")
                time.sleep(0.005)
            # a beat landed strictly past the window: the lock is provably
            # fresh at assertion time, so a rival's acquisition must be
            # refused
            with self.assertRaises(lock_mod.EncodeBusyError):
                lock_mod.acquire_encode_slot(self.out, holder="rival")
        self.assertFalse(held.exists())

    def test_a_stat_that_fails_is_not_read_as_stale(self):
        """A stat that fails for any reason other than absence must not be read as
        "stale": that unlinks a live holder's lock with no log (PR #409's review
        finding 1)."""
        from shrinkray.engine import lock as lock_mod

        self.out.mkdir(parents=True, exist_ok=True)
        lock = lock_mod._lock_path(self.out)
        lock.write_text("1 encode-job 0123456789ab")
        old = time.time() - lock_mod._LOCK_STALE_SECONDS - 60
        os.utime(lock, (old, old))
        real_stat = Path.stat

        def lock_stat_fails(self_, *a, **k):
            # only the LOCK's stat fails: mkdir/is_dir on the directory must work
            if self_.name.startswith(lock.name):
                raise OSError("EIO")
            return real_stat(self_, *a, **k)

        with (
            mock.patch.object(Path, "stat", lock_stat_fails),
            mock.patch.object(lock_mod, "log_error") as error,
            self.assertRaises(lock_mod.EncodeBusyError) as ctx,
        ):
            lock_mod.acquire_encode_slot(self.out, holder="test")
        self.assertIn("could not inspect the encode lock", str(ctx.exception))
        self.assertNotIn("another encoder is already using", str(ctx.exception))
        self.assertTrue(lock.exists(), "the live holder's lock was deleted")
        messages = " ".join(str(c.args[0]) for c in error.call_args_list)
        self.assertIn("EIO", messages)
        lock.unlink()

    def test_a_stat_failure_during_the_steal_restores_the_lock(self):
        """The steal re-stats the renamed-aside file; if that stat fails it must
        put the lock back and report an error, never discard it (finding 1)."""
        from shrinkray.engine import lock as lock_mod

        self.out.mkdir(parents=True, exist_ok=True)
        lock = lock_mod._lock_path(self.out)
        lock.write_text("1 encode-job 0123456789ab")
        old = time.time() - lock_mod._LOCK_STALE_SECONDS - 60
        os.utime(lock, (old, old))

        real_stat = Path.stat

        def stat_then_fail(self_, *a, **k):
            # the first stat judges the lock stale; the second (on the renamed
            # file) fails
            if self_.name.startswith(lock.name):
                if not hasattr(stat_then_fail, "n"):
                    stat_then_fail.n = 0
                stat_then_fail.n += 1
                if stat_then_fail.n > 1:
                    raise OSError("EIO")
            return real_stat(self_, *a, **k)

        with (
            mock.patch.object(Path, "stat", stat_then_fail),
            mock.patch.object(lock_mod, "log_error") as error,
            self.assertRaises(lock_mod.EncodeBusyError),
        ):
            lock_mod.acquire_encode_slot(self.out, holder="test")
        self.assertTrue(lock.exists(), "the lock was discarded on a failed stat")
        messages = " ".join(str(c.args[0]) for c in error.call_args_list)
        self.assertIn("Could not inspect the stale encode lock", messages)
        lock.unlink()

    def test_a_non_ascii_lock_does_not_crash_the_beat(self):
        """A corrupt lock with a non-ASCII byte raises UnicodeDecodeError from
        read_text, which is not an OSError: unhandled it killed the heartbeat
        thread and escaped into the watcher (PR #409's review finding 3)."""
        from shrinkray.engine import lock as lock_mod

        with (
            mock.patch.object(lock_mod, "_HEARTBEAT_SECONDS", 0.01),
            mock.patch.object(lock_mod, "log_warning") as warning,
            lock_mod.guard_encodes(self.out, holder="test") as held,
        ):
            held.write_bytes(b"\xff\xfe\x00not-a-stamp")
            time.sleep(0.15)  # the beat must survive this without raising
        messages = " ".join(str(c.args[0]) for c in warning.call_args_list)
        self.assertIn("Could not read the encode lock", messages)
        # an unreadable lock is left alone: ownership is unknown, so neither
        # releasing nor stealing it is safe
        self.assertTrue(held.exists())

    def test_a_refused_restore_is_reported_as_itself(self):
        """A restore the filesystem refuses must not be reported as another
        encoder: that names a phantom holder (finding 5)."""
        from shrinkray.engine import lock as lock_mod

        self.out.mkdir(parents=True, exist_ok=True)
        lock = lock_mod._lock_path(self.out)
        lock.write_text("1 encode-job 0123456789ab")
        old = time.time() - lock_mod._LOCK_STALE_SECONDS - 60
        os.utime(lock, (old, old))

        real_stat = Path.stat
        calls = {"n": 0}

        def stale_then_beat(self_, *a, **k):
            if self_.name.startswith(lock.name):
                calls["n"] += 1
                if calls["n"] == 2:
                    # the holder beat before this stat reads the mtime (the file
                    # being inspected is the renamed-aside one)
                    os.utime(self_, None)
            return real_stat(self_, *a, **k)

        with (
            mock.patch.object(Path, "stat", stale_then_beat),
            mock.patch.object(lock_mod.os, "link", side_effect=OSError("EPERM")),
            mock.patch.object(lock_mod, "log_error") as error,
            self.assertRaises(lock_mod.EncodeBusyError) as ctx,
        ):
            lock_mod.acquire_encode_slot(self.out, holder="test")
        self.assertIn("could not take the stale encode lock", str(ctx.exception))
        self.assertNotIn("another encoder is already using", str(ctx.exception))
        messages = " ".join(str(c.args[0]) for c in error.call_args_list)
        self.assertIn("Could not restore", messages)

    def test_a_read_error_is_not_a_takeover(self):
        """A lock that cannot be READ (an EIO or EACCES on a NAS mount) must not
        be reported as a rival taking the slot: the beat says "failed", warns,
        and keeps beating, so the holder's own lease is not abandoned on a
        transient filesystem error (PR #409's review finding 1).

        The real read path is exercised (a lock file the process cannot decode),
        not a patched private helper: patching _read_fields left the conflation in
        _read_fields itself unpinned (round-3 finding 5).
        """
        from shrinkray.engine import lock as lock_mod

        with (
            mock.patch.object(lock_mod, "_HEARTBEAT_SECONDS", 0.01),
            mock.patch.object(lock_mod, "log_error") as error,
            mock.patch.object(lock_mod, "log_warning") as warning,
            lock_mod.guard_encodes(self.out, holder="test") as held,
        ):
            # a corrupt stamp: read_text raises UnicodeDecodeError, not OSError
            held.write_bytes(b"\xff\xfe\x00not-a-stamp")
            time.sleep(0.2)
        errors = " ".join(str(c.args[0]) for c in error.call_args_list)
        warnings = " ".join(str(c.args[0]) for c in warning.call_args_list)
        self.assertNotIn("Another encoder took the slot", errors)
        self.assertIn("Could not read the encode lock", warnings)
        self.assertTrue(held.exists())

    def test_a_failed_heartbeat_is_reported(self):
        """A beat that cannot write is logged, never swallowed: the holder must
        learn its slot is on a timer (invariant 5)."""
        from shrinkray.engine import lock as lock_mod

        with (
            mock.patch.object(lock_mod, "_HEARTBEAT_SECONDS", 0.01),
            mock.patch.object(lock_mod, "log_warning") as warning,
            mock.patch.object(lock_mod.os, "utime", side_effect=OSError("read-only")),
            lock_mod.guard_encodes(self.out, holder="test"),
        ):
            time.sleep(0.2)
        messages = " ".join(str(c.args[0]) for c in warning.call_args_list)
        self.assertIn("Could not refresh the encode lock", messages)

    def test_a_beat_never_refreshes_a_lock_that_is_no_longer_ours(self):
        """A holder that lost its slot must not keep the rival's lease alive: the
        beat compares the token BEFORE touching the file, reports the loss as an
        error, and stops (PR #389's review finding 2).

        The rival's mtime is asserted too: asserting only the content left
        "utime before the token check" passing green (round-3 finding 4).
        """
        from shrinkray.engine import lock as lock_mod

        with (
            mock.patch.object(lock_mod, "_HEARTBEAT_SECONDS", 0.01),
            mock.patch.object(lock_mod, "log_error") as error,
            lock_mod.guard_encodes(self.out, holder="test") as held,
        ):
            # a rival steals the slot and writes its own stamp, then never beats
            held.write_text("1 rival fedcba987654")
            rival_mtime = held.stat().st_mtime
            time.sleep(0.2)
            self.assertEqual(held.read_text(), "1 rival fedcba987654", "the rival's stamp changed")
            self.assertEqual(
                held.stat().st_mtime,
                rival_mtime,
                "the rival's lease was refreshed by the holder that lost the slot",
            )
        messages = " ".join(str(c.args[0]) for c in error.call_args_list)
        self.assertIn("Another encoder took the slot", messages)

    def test_garbage_lock_content_is_busy_until_it_goes_silent(self):
        """Unreadable content is not evidence of a dead holder: the mtime is
        (issue #383). A fresh garbage file is busy; a silent one is stolen."""
        from shrinkray.engine.lock import (
            _LOCK_STALE_SECONDS,
            EncodeBusyError,
            _lock_path,
            acquire_encode_slot,
        )

        self.out.mkdir(parents=True, exist_ok=True)
        lock = _lock_path(self.out)
        lock.write_text("not-a-pid")
        with self.assertRaises(EncodeBusyError):
            acquire_encode_slot(self.out)
        old = time.time() - _LOCK_STALE_SECONDS - 60
        os.utime(lock, (old, old))
        self.assertEqual(acquire_encode_slot(self.out), lock)
        lock.unlink()

    def test_the_steal_loses_to_a_heartbeat_that_lands_first(self):
        """Between judging a lock stale and taking it, the holder may beat
        again (PR #389's review finding 4). The steal restores the lock, never
        discarding a live holder's slot."""
        from shrinkray.engine import lock as lock_mod
        from shrinkray.engine.lock import _LOCK_STALE_SECONDS, EncodeBusyError, _lock_path

        self.out.mkdir(parents=True, exist_ok=True)
        lock = _lock_path(self.out)
        lock.write_text("999999999 encode 0123456789ab")
        old = time.time() - _LOCK_STALE_SECONDS - 60
        os.utime(lock, (old, old))

        real_silence = lock_mod._silence_seconds
        calls = {"n": 0}

        def raced(path):
            calls["n"] += 1
            if calls["n"] == 2:
                # the holder beat between the judgement and the steal
                os.utime(path, None)
            return real_silence(path)

        with (
            mock.patch.object(lock_mod, "_silence_seconds", side_effect=raced),
            self.assertRaises(EncodeBusyError),
        ):
            lock_mod.acquire_encode_slot(self.out, holder="test")
        self.assertTrue(lock.exists(), "the live holder's lock was not restored")
        lock.unlink()

    def test_two_claimants_judging_the_same_lock_only_one_wins(self):
        """Two claimants that both read the same stale lock must not each
        delete the other's brand-new lock (PR #389's review finding 4). Both
        judge it stale here; the steal is a rename, so exactly one wins it and
        the other raises instead of unlinking a live lock."""
        from shrinkray.engine import lock as lock_mod
        from shrinkray.engine.lock import _LOCK_STALE_SECONDS, EncodeBusyError, _lock_path

        self.out.mkdir(parents=True, exist_ok=True)
        lock = _lock_path(self.out)
        lock.write_text("999999999 encode 0123456789ab")
        old = time.time() - _LOCK_STALE_SECONDS - 60
        os.utime(lock, (old, old))

        real_silence = lock_mod._silence_seconds

        def always_stale(path):
            # both claimants read the SAME stale stamp before either takes it
            return real_silence(path) if path != lock else _LOCK_STALE_SECONDS + 60

        with mock.patch.object(lock_mod, "_silence_seconds", side_effect=always_stale):
            first = lock_mod.acquire_encode_slot(self.out, holder="first")
            self.assertEqual(first, lock)
            # the second claimant judged the same stamp stale: the rename loses
            # (the file it read is gone), so it never deletes the first's lock
            with self.assertRaises(EncodeBusyError):
                lock_mod.acquire_encode_slot(self.out, holder="second")
            self.assertTrue(lock.exists(), "the winner's lock was deleted")
            self.assertEqual(lock.read_text().split()[1], "first")
        lock.unlink()

    def test_a_lost_holder_does_not_release_the_new_holders_lock(self):
        """A holder that stalled past the window must not delete the new
        holder's lock when it finally exits (issue #383). The pid cannot tell
        them apart - the server and a one-shot container are both pid 1 - so
        the token written at acquisition decides.

        This acquires through the API first, so the token comparison is reached:
        the missing-_OWNED early return is a different path."""
        from shrinkray.engine.lock import acquire_encode_slot, release_encode_slot

        acquired = acquire_encode_slot(self.out, holder="test")
        # a rival in another namespace takes the slot and writes its own stamp
        acquired.write_text("1 encode-job 0123456789ab")
        release_encode_slot(acquired)
        self.assertTrue(acquired.exists(), "the rival's lock was deleted")
        self.assertEqual(acquired.read_text(), "1 encode-job 0123456789ab")
        acquired.unlink()

    def test_a_holder_whose_lock_was_stolen_does_not_delete_the_new_one(self):
        """This process acquires, a rival steals the silent lock and writes its
        own, and then we exit: release must leave the rival's lock alone. The
        pid is identical in the container, so the token decides (issue #383)."""
        from shrinkray.engine.lock import _lock_path, acquire_encode_slot, release_encode_slot

        acquired = acquire_encode_slot(self.out, holder="test")
        self.assertEqual(acquired, _lock_path(self.out))
        # the rival stole it and wrote its own stamp (pid 1, a different token)
        acquired.write_text("1 encode-job fedcba987654")
        release_encode_slot(acquired)
        self.assertTrue(acquired.exists(), "the rival's lock was deleted")
        self.assertEqual(acquired.read_text().split()[2], "fedcba987654")
        acquired.unlink()

    def test_releasing_our_own_lock_removes_it(self):
        """The positive case of the token check: our own lock is removed."""
        from shrinkray.engine.lock import acquire_encode_slot, release_encode_slot

        acquired = acquire_encode_slot(self.out, holder="test")
        self.assertTrue(acquired.exists())
        release_encode_slot(acquired)
        self.assertFalse(acquired.exists())

    def test_quality_progress_callback_maps_percent(self):
        """The CLI progress callback maps engine percent events onto the
        rich task (encoding description + completed percent); probe step
        events update the description only (the task's total is the movie
        count, so a probe must not move the bar)."""
        from shrinkray.__main__ import _quality_progress_callback

        updates: list[dict] = []

        class FakeProgress:
            def update(self, task, **kwargs):
                updates.append(kwargs)

        callback = _quality_progress_callback(FakeProgress(), "task1")
        callback({"stage": "crf-search", "detail": "probe encode (CRF 22)"})
        callback(
            {
                "stage": "encode",
                "file": {"movie": "m.mkv"},
                "encode": {"percent": 42.31},
            }
        )
        self.assertEqual(
            updates,
            [
                {"description": "Probing: probe encode (CRF 22)"},
                {"description": "Encoding 'm.mkv'", "completed": 42.31},
            ],
        )

    def test_encode_quality_cli_passes_progress(self):
        """The CLI quality path hands a progress callback to the engine (a
        4-hour encode must not be silent)."""
        import tempfile

        from shrinkray.__main__ import _record_encodes
        from shrinkray.engine.plan import QualityResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            db_file = root / "metadata.db"
            connection = db.connect(db_file)
            try:
                captured: dict = {}

                def fake_quality(movie_in, output_file, **kwargs):
                    captured["progress"] = kwargs.get("progress")
                    captured["encoder_preset"] = kwargs.get("encoder_preset")
                    return QualityResult(
                        input=movie_in,
                        output=output_file,
                        success=True,
                        input_size=100,
                        output_size=50,
                    )

                with (
                    mock.patch(
                        "shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_quality
                    ),
                    mock.patch("shrinkray.__main__.record_quality_results"),
                    # the fresh fixture would sit out the real stability wait
                    # (~60 s, issue #478); its own tests are test_file_stability's
                    mock.patch("shrinkray.engine.watch.wait_until_settled", return_value=None),
                ):
                    _record_encodes(
                        connection,
                        [movie],
                        root / "enc",
                        config_helper.load_config(),
                        dry_run=False,
                        overwrite=False,
                        quality=True,
                        target_vmaf=95.0,
                        threads=None,
                        db_file=db_file,
                        encoder_preset="6",
                    )
                # the CLI passed a callable, and calling it does not crash
                self.assertTrue(callable(captured["progress"]))
                # the CLI's --encoder-preset reaches the engine (issue #31:
                # the preset was a constant no caller could override)
                self.assertEqual(captured["encoder_preset"], "6")
                captured["progress"](
                    {
                        "stage": "encode",
                        "file": {"movie": "movie.mkv"},
                        "encode": {"percent": 10.0},
                    }
                )
            finally:
                connection.close()

    def test_encode_quality_cli_resolves_the_probe_windows(self):
        """The CLI quality path resolves the probe windows with the one
        precedence (issue #526): density by default (an unset count leaves
        `sample_every` in charge), a configured count when set, and an explicit
        `--sample-every` over both - the reviewer's mutation: reverting this
        resolution left the whole file green."""
        import tempfile

        from shrinkray.__main__ import _record_encodes
        from shrinkray.config import Conf
        from shrinkray.engine.plan import QualityResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            db_file = root / "metadata.db"
            connection = db.connect(db_file)
            try:
                captured: dict = {}

                def fake_quality(movie_in, output_file, **kwargs):
                    captured["sample_every"] = kwargs.get("sample_every")
                    captured["sample_count"] = kwargs.get("sample_count")
                    return QualityResult(
                        input=movie_in,
                        output=output_file,
                        success=True,
                        input_size=100,
                        output_size=50,
                    )

                def run(config, sample_every=None, sample_count=None):
                    with (
                        mock.patch(
                            "shrinkray.engine.pipeline.encode_with_quality",
                            side_effect=fake_quality,
                        ),
                        mock.patch("shrinkray.__main__.record_quality_results"),
                        mock.patch("shrinkray.engine.watch.wait_until_settled", return_value=None),
                    ):
                        _record_encodes(
                            connection,
                            [movie],
                            root / "enc",
                            config,
                            dry_run=False,
                            overwrite=True,
                            quality=True,
                            target_vmaf=95.0,
                            threads=None,
                            db_file=db_file,
                            sample_every=sample_every,
                            sample_count=sample_count,
                        )

                # density by default: the count is unset and sample_every decides
                run(Conf())
                self.assertEqual(captured["sample_every"], 240.0)
                self.assertIsNone(captured["sample_count"])
                # a configured count overrides density
                run(Conf({"quality": {"sample_count": 5}}))
                self.assertEqual(captured["sample_count"], 5)
                # an explicit --sample-every wins over the configured count
                run(Conf({"quality": {"sample_count": 5}}), sample_every=300.0)
                self.assertEqual(captured["sample_every"], 300.0)
                self.assertIsNone(captured["sample_count"])
            finally:
                connection.close()

    def test_encode_quality_cli_passes_the_language_filters(self):
        """The CLI quality path hands the config's language filters to the
        engine (issue #240): _record_encodes reads them from the loaded
        config, never a literal."""
        import tempfile

        from shrinkray.__main__ import _record_encodes
        from shrinkray.engine.plan import QualityResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            db_file = root / "metadata.db"
            connection = db.connect(db_file)
            try:
                captured: dict = {}

                def fake_quality(movie_in, output_file, **kwargs):
                    captured["audio_languages"] = kwargs.get("audio_languages")
                    captured["subtitle_languages"] = kwargs.get("subtitle_languages")
                    return QualityResult(
                        input=movie_in,
                        output=output_file,
                        success=True,
                        input_size=100,
                        output_size=50,
                    )

                with (
                    mock.patch(
                        "shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_quality
                    ),
                    mock.patch("shrinkray.__main__.record_quality_results"),
                    # the fresh fixture would sit out the real stability wait
                    # (~60 s, issue #478); its own tests are test_file_stability's
                    mock.patch("shrinkray.engine.watch.wait_until_settled", return_value=None),
                ):
                    _record_encodes(
                        connection,
                        [movie],
                        root / "enc",
                        config_helper.load_config(),
                        dry_run=False,
                        overwrite=False,
                        quality=True,
                        target_vmaf=95.0,
                        threads=None,
                        db_file=db_file,
                        encoder_preset="6",
                    )
                # the config's lists reach the engine (loaded from config,
                # not restated in the CLI); the DEFAULT config is empty —
                # every track kept (issue #297's decision) — so the CLI
                # passes no filter lists at all
                self.assertEqual(captured["audio_languages"], [])
                self.assertEqual(captured["subtitle_languages"], [])
            finally:
                connection.close()

    def test_encode_summary_counts_and_exit_code(self):
        """The run ends with one honest closing line and exits 1 when any
        file failed (issue #792): a failure used to be logged and the command
        still exited 0 with no summary at all."""
        import tempfile

        from shrinkray.__main__ import app
        from shrinkray.engine.plan import QualityResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            lib = root / "movies"
            lib.mkdir()
            out = root / "out"
            first = lib / "first.mkv"
            second = lib / "second.mkv"
            first.write_bytes(b"x" * 16)
            second.write_bytes(b"x" * 16)
            calls = {"n": 0}

            def fake_quality(movie_in, output_file, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    Path(output_file).parent.mkdir(parents=True, exist_ok=True)
                    Path(output_file).write_bytes(b"y" * 8)
                    return QualityResult(
                        input=movie_in,
                        output=output_file,
                        success=True,
                        chosen_crf=20,
                        achieved_vmaf=96.0,
                        input_size=1024**3,
                        output_size=512 * 1024**2,
                    )
                return QualityResult(
                    input=movie_in,
                    output=output_file,
                    success=False,
                    error="boom",
                    input_size=1024**3,
                    output_size=0,
                )

            with (
                mock.patch("shrinkray.service.all_problems", return_value=[]),
                mock.patch(
                    "shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_quality
                ),
                mock.patch("shrinkray.engine.watch.wait_until_settled", return_value=None),
            ):
                from typer.testing import CliRunner

                result = CliRunner().invoke(app, ["encode", str(lib), str(out)])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn(
                "Encoded 1 file(s), skipped 0, failed 1: 2.00 GB -> 1.50 GB "
                f"(25.0% saved). Sources are untouched; outputs are in '{out}'.",
                result.output,
            )
            self.assertEqual(first.read_bytes(), b"x" * 16, "the source was touched")
            self.assertEqual(second.read_bytes(), b"x" * 16, "the source was touched")

    def test_encode_summary_of_an_all_skipped_run(self):
        """A run where every file is skipped still ends with the honest
        summary and exits 0 (issue #792)."""
        import tempfile

        from shrinkray.__main__ import app
        from shrinkray.engine.plan import QualityResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            lib = root / "movies"
            lib.mkdir()
            out = root / "out"
            for name in ("first.mkv", "second.mkv"):
                (lib / name).write_bytes(b"x" * 16)

            def fake_quality(movie_in, output_file, **kwargs):
                return QualityResult(
                    input=movie_in,
                    output=output_file,
                    success=False,
                    skipped_reason="no size gain",
                    input_size=1024**3,
                )

            with (
                mock.patch("shrinkray.service.all_problems", return_value=[]),
                mock.patch(
                    "shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_quality
                ),
                mock.patch("shrinkray.engine.watch.wait_until_settled", return_value=None),
            ):
                from typer.testing import CliRunner

                result = CliRunner().invoke(app, ["encode", str(lib), str(out)])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn(
                "Encoded 0 file(s), skipped 2, failed 0: 2.00 GB -> 2.00 GB "
                "(0.0% saved). No file was encoded; every source is untouched.",
                result.output,
            )

    def test_encode_summary_of_one_success_and_one_skip_exits_zero(self):
        """The mixed case (the plan's IS-2 scenario): one encoded file and one
        skip end in one honest summary and exit 0; the skipped file counts on
        both sides of the saving (issue #792)."""
        import tempfile

        from shrinkray.__main__ import app
        from shrinkray.engine.plan import QualityResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            lib = root / "movies"
            lib.mkdir()
            out = root / "out"
            first = lib / "first.mkv"
            second = lib / "second.mkv"
            first.write_bytes(b"x" * 16)
            second.write_bytes(b"x" * 16)
            calls = {"n": 0}

            def fake_quality(movie_in, output_file, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    Path(output_file).parent.mkdir(parents=True, exist_ok=True)
                    Path(output_file).write_bytes(b"y" * 8)
                    return QualityResult(
                        input=movie_in,
                        output=output_file,
                        success=True,
                        chosen_crf=20,
                        achieved_vmaf=96.0,
                        input_size=1024**3,
                        output_size=512 * 1024**2,
                    )
                return QualityResult(
                    input=movie_in,
                    output=output_file,
                    success=False,
                    skipped_reason="saving below minimum",
                    input_size=1024**3,
                    output_size=1024**3,
                )

            with (
                mock.patch("shrinkray.service.all_problems", return_value=[]),
                mock.patch(
                    "shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_quality
                ),
                mock.patch("shrinkray.engine.watch.wait_until_settled", return_value=None),
            ):
                from typer.testing import CliRunner

                result = CliRunner().invoke(app, ["encode", str(lib), str(out)])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn(
                "Encoded 1 file(s), skipped 1, failed 0: 2.00 GB -> 1.50 GB "
                f"(25.0% saved). Sources are untouched; outputs are in '{out}'.",
                result.output,
            )
            self.assertEqual(first.read_bytes(), b"x" * 16, "the source was touched")
            self.assertEqual(second.read_bytes(), b"x" * 16, "the source was touched")

    def test_encode_summary_in_place_follows_the_swap_outcome(self):
        """In place, an accepted swap counts as encoded and names where the
        originals are kept; a declined swap keeps the source and counts as
        skipped, as the resident job classifies it (issue #792)."""
        from shrinkray.__main__ import app
        from shrinkray.engine.plan import QualityResult
        from shrinkray.service import SwapOutcome

        def fake_quality(movie_in, output_file, **kwargs):
            return QualityResult(
                input=movie_in,
                output=output_file,
                success=True,
                chosen_crf=20,
                achieved_vmaf=96.0,
                input_size=1024**3,
                output_size=512 * 1024**2,
            )

        cases = [
            (
                SwapOutcome(replaced=True),
                "Encoded 1 file(s), skipped 0, failed 0: 1.00 GB -> 0.50 GB (50.0% saved). "
                "Originals of encoded files are kept as '<name>.shrinkray-original'.",
            ),
            (
                SwapOutcome(replaced=False, reason="source changed"),
                "Encoded 0 file(s), skipped 1, failed 0: 1.00 GB -> 1.00 GB (0.0% saved). "
                "No file was encoded; every source is untouched.",
            ),
        ]
        for swap, expected in cases:
            with self.subTest(replaced=swap.replaced), tempfile.TemporaryDirectory() as tmp:
                lib = Path(tmp).resolve() / "movies"
                lib.mkdir()
                (lib / "movie.mkv").write_bytes(b"x" * 16)
                with (
                    mock.patch("shrinkray.service.all_problems", return_value=[]),
                    mock.patch(
                        "shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_quality
                    ),
                    mock.patch("shrinkray.engine.watch.wait_until_settled", return_value=None),
                    mock.patch("shrinkray.__main__._swap_into_place", return_value=swap),
                ):
                    from typer.testing import CliRunner

                    result = CliRunner().invoke(app, ["encode", str(lib)])
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertIn(expected, result.output)

    def test_encode_summary_counts_a_swap_that_left_the_source_missing_as_failed(self):
        """A swap whose second rename and restore both fail leaves the source's
        path empty (the original survives only under its retained name): that
        is a failure, never a skip, and never "every source is untouched"
        (issue #792)."""
        from shrinkray.__main__ import app
        from shrinkray.engine.plan import QualityResult

        def fake_quality(movie_in, output_file, **kwargs):
            Path(output_file).parent.mkdir(parents=True, exist_ok=True)
            Path(output_file).write_bytes(b"y" * 8)
            st = Path(movie_in).stat()
            return QualityResult(
                input=movie_in,
                output=output_file,
                success=True,
                chosen_crf=20,
                achieved_vmaf=96.0,
                input_size=st.st_size,
                output_size=8,
                input_mtime=st.st_mtime,
            )

        real_rename = os.rename
        renames = {"n": 0}

        def rename_then_fail(src, dst):
            # the first rename (source -> retained) succeeds; the move into
            # place and the restore both fail
            renames["n"] += 1
            if renames["n"] >= 2:
                raise OSError("simulated")
            return real_rename(src, dst)

        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp).resolve() / "movies"
            lib.mkdir()
            source = lib / "movie.mkv"
            source.write_bytes(b"x" * 16)
            with (
                mock.patch("shrinkray.service.all_problems", return_value=[]),
                mock.patch(
                    "shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_quality
                ),
                mock.patch("shrinkray.engine.watch.wait_until_settled", return_value=None),
                mock.patch("shrinkray.replace.os.rename", side_effect=rename_then_fail),
                mock.patch("shrinkray.service.stage_for_swap", side_effect=lambda o, s, **k: o),
            ):
                from typer.testing import CliRunner

                result = CliRunner().invoke(app, ["encode", str(lib)])
            self.assertFalse(source.exists(), "the double failure was not simulated")
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn(
                "Encoded 0 file(s), skipped 0, failed 1: 0.00 GB -> 0.00 GB (0.0% saved). "
                "1 source path(s) left empty by a failed swap; the originals are kept as "
                "'<name>.shrinkray-original' (see the errors above).",
                result.output,
            )
            self.assertNotIn("untouched", result.output)

    def test_encode_summary_counts_a_source_that_vanished_mid_encode_as_skipped(self):
        """A source deleted or moved during the encode declines the swap
        before anything is renamed: no original was moved aside, so the run
        neither claims a retained original nor counts a failure - the job
        classifies a declined swap as skipped too (issue #792)."""
        from shrinkray.__main__ import app
        from shrinkray.engine.plan import QualityResult

        def fake_quality(movie_in, output_file, **kwargs):
            Path(output_file).parent.mkdir(parents=True, exist_ok=True)
            Path(output_file).write_bytes(b"y" * 8)
            st = Path(movie_in).stat()
            result = QualityResult(
                input=movie_in,
                output=output_file,
                success=True,
                chosen_crf=20,
                achieved_vmaf=96.0,
                input_size=st.st_size,
                output_size=8,
                input_mtime=st.st_mtime,
            )
            Path(movie_in).unlink()
            return result

        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp).resolve() / "movies"
            lib.mkdir()
            (lib / "movie.mkv").write_bytes(b"x" * 16)
            with (
                mock.patch("shrinkray.service.all_problems", return_value=[]),
                mock.patch(
                    "shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_quality
                ),
                mock.patch("shrinkray.engine.watch.wait_until_settled", return_value=None),
            ):
                from typer.testing import CliRunner

                result = CliRunner().invoke(app, ["encode", str(lib)])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("Encoded 0 file(s), skipped 1, failed 0", result.output)
            self.assertNotIn(".shrinkray-original", result.output)
            self.assertIn("1 source(s) missing or unreadable at the end of the run", result.output)
            self.assertNotIn("untouched", result.output)
            self.assertEqual(list(lib.iterdir()), [], "a file was left in the library")

    def test_encode_summary_is_absent_on_a_dry_run(self):
        """A --dry-run never reaches the loop, so it prints no summary and
        exits 0 (issue #792)."""
        import tempfile

        from shrinkray.__main__ import app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            lib = root / "movies"
            lib.mkdir()
            out = root / "out"
            (lib / "first.mkv").write_bytes(b"x" * 16)

            with (
                mock.patch("shrinkray.service.all_problems", return_value=[]),
                mock.patch("shrinkray.engine.pipeline.encode_with_quality") as fake_quality,
            ):
                from typer.testing import CliRunner

                result = CliRunner().invoke(app, ["encode", str(lib), str(out), "--dry-run"])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertNotIn("file(s), skipped", result.output)
            fake_quality.assert_not_called()

    def test_encode_summary_is_not_printed_on_a_cancel(self):
        """A cancel keeps its old behaviour: exit 1, no closing line - the
        summary would claim a run that did not finish (issue #792)."""
        import tempfile

        from shrinkray.__main__ import app
        from shrinkray.engine.plan import QualityResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            lib = root / "movies"
            lib.mkdir()
            out = root / "out"
            movie = lib / "first.mkv"
            movie.write_bytes(b"x" * 16)
            cancelled = threading.Event()
            cancelled.set()

            def fake_quality(movie_in, output_file, **kwargs):
                return QualityResult(
                    input=movie_in,
                    output=output_file,
                    success=True,
                    chosen_crf=20,
                    achieved_vmaf=96.0,
                    input_size=1024**3,
                    output_size=512 * 1024**2,
                )

            @contextlib.contextmanager
            def fake_cancel_scope():
                yield cancelled

            with (
                mock.patch("shrinkray.service.all_problems", return_value=[]),
                mock.patch(
                    "shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_quality
                ),
                mock.patch("shrinkray.engine.watch.wait_until_settled", return_value=None),
                mock.patch(
                    "shrinkray.__main__._cancel_on_terminal_close",
                    side_effect=fake_cancel_scope,
                ),
            ):
                from typer.testing import CliRunner

                result = CliRunner().invoke(app, ["encode", str(lib), str(out)])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertNotIn("file(s), skipped", result.output)
            self.assertEqual(movie.read_bytes(), b"x" * 16, "the source was touched")

    def test_build_vmaf_command_subsample(self):
        """n_subsample lands in the filtergraph only when > 1 (None/0/1
        measure every frame)."""
        from shrinkray.tools.vmaf import build_vmaf_command

        cmd = build_vmaf_command(Path("d.mkv"), Path("r.mkv"), 4, style="modern", subsample=10)
        self.assertIn("n_subsample=10", " ".join(cmd))
        plain = build_vmaf_command(Path("d.mkv"), Path("r.mkv"), 4, style="modern")
        self.assertNotIn("n_subsample", " ".join(plain))
        one = build_vmaf_command(Path("d.mkv"), Path("r.mkv"), 4, style="modern", subsample=1)
        self.assertNotIn("n_subsample", " ".join(one))

    def test_vmaf_model_follows_ab_av1_thresholds(self):
        """Issue #309: the 4K model above 2560x1440 (both axes), the 1080p
        model otherwise - ab-av1's rule, read at v0.11.7. The dimensions are
        the POST-CROP ones, so a 4K scope film cropped to 3840x1390 stays on
        the 1080p model exactly as ab-av1 would score it."""
        from shrinkray.tools.vmaf import vmaf_model

        # below or at either threshold => 1080p model
        self.assertEqual(vmaf_model(1920, 1080), "vmaf_v0.6.1.json")
        self.assertEqual(vmaf_model(2560, 1440), "vmaf_v0.6.1.json")
        self.assertEqual(vmaf_model(2561, 1440), "vmaf_v0.6.1.json")
        self.assertEqual(vmaf_model(2560, 1441), "vmaf_v0.6.1.json")
        # above BOTH => 4K model
        self.assertEqual(vmaf_model(2561, 1441), "vmaf_4k_v0.6.1.json")
        self.assertEqual(vmaf_model(3840, 2160), "vmaf_4k_v0.6.1.json")
        # 4K scope: wide enough, too short => 1080p model (ab-av1's edge)
        self.assertEqual(vmaf_model(3840, 1390), "vmaf_v0.6.1.json")
        # unknown dimensions never guess the 4K model
        self.assertEqual(vmaf_model(None, 2160), "vmaf_v0.6.1.json")
        self.assertEqual(vmaf_model(3840, None), "vmaf_v0.6.1.json")

    def test_vmaf_auto_scale_follows_ab_av1_thresholds(self):
        """Issue #309: ab-av1's --vmaf-scale auto. The 1080p model upscales
        below 1728x972 towards 1080p, the 4K model below 3456x1944 towards
        4K, minimally on one axis so the aspect ratio is kept."""
        from shrinkray.tools.vmaf import vmaf_auto_scale

        # at or above a threshold: no scaling
        self.assertIsNone(vmaf_auto_scale("vmaf_v0.6.1.json", 1920, 1080))
        self.assertIsNone(vmaf_auto_scale("vmaf_v0.6.1.json", 1728, 972))
        self.assertIsNone(vmaf_auto_scale("vmaf_4k_v0.6.1.json", 3840, 2160))
        self.assertIsNone(vmaf_auto_scale("vmaf_4k_v0.6.1.json", 3456, 1944))
        # below both: the proportionally further axis is scaled, the other -1
        self.assertEqual(vmaf_auto_scale("vmaf_v0.6.1.json", 1280, 720), (1920, -1))
        self.assertEqual(vmaf_auto_scale("vmaf_4k_v0.6.1.json", 3008, 1692), (3840, -1))
        self.assertEqual(vmaf_auto_scale("vmaf_v0.6.1.json", 640, 480), (-1, 1080))
        # unknown dimensions: no scaling rather than a guess
        self.assertIsNone(vmaf_auto_scale("vmaf_v0.6.1.json", None, 1080))

    def test_vmaf_recipe_uses_the_cropped_dimensions(self):
        """Issue #308/#309: the model and scale follow the dimensions the
        ENCODER produces, i.e. the source minus the crop - the distorted side
        of the comparison is already cropped by HandBrake."""
        from shrinkray.tools.vmaf import vmaf_recipe

        # 3840x2160 with 140+140 vertical bars => 3840x1880: still 4K
        self.assertEqual(
            vmaf_recipe(crop=(140, 140, 0, 0), width=3840, height=2160).model,
            "vmaf_4k_v0.6.1.json",
        )
        # the same source cropped to 3840x1390 is NOT 4K by ab-av1's rule
        self.assertEqual(
            vmaf_recipe(crop=(385, 385, 0, 0), width=3840, height=2160).model,
            "vmaf_v0.6.1.json",
        )

    def test_vmaf_recipe_pixel_format_follows_bit_depth(self):
        """Issue #308: one explicit format for both inputs, 10-bit for a
        10-bit source (dropping the two extra bits would score a conversion
        the encode never made)."""
        from shrinkray.tools.vmaf import vmaf_pix_fmt, vmaf_recipe

        self.assertEqual(vmaf_pix_fmt(10), "yuv420p10le")
        self.assertEqual(vmaf_pix_fmt(12), "yuv420p10le")
        self.assertEqual(vmaf_pix_fmt(8), "yuv420p")
        self.assertEqual(vmaf_pix_fmt(None), "yuv420p")
        self.assertEqual(vmaf_recipe(bit_depth=10).pix_fmt, "yuv420p10le")

    def test_vmaf_recipe_identifier_covers_every_score_moving_input(self):
        """Issue #308: the recipe identifier is the cache key's measurement
        half, so each field that can move a score must change it - and the plan
        fingerprint must stay stable across the crop, which it cannot know."""
        from shrinkray.tools.vmaf import vmaf_recipe

        base = vmaf_recipe(width=1920, height=1080, bit_depth=8)
        self.assertIn("model=vmaf_v0.6.1.json", base.identifier())
        self.assertIn("fmt=yuv420p", base.identifier())
        self.assertIn("hdr=no", base.identifier())
        # a different model / pixel format => a different identifier
        self.assertNotEqual(base.identifier(), vmaf_recipe(width=3840, height=2160).identifier())
        self.assertNotEqual(base.identifier(), vmaf_recipe(bit_depth=10).identifier())
        # the plan fingerprint ignores the crop-dependent model/scale: the plan
        # lookup runs before bar detection and cannot know them
        self.assertEqual(
            base.fingerprint(),
            vmaf_recipe(crop=(140, 140, 0, 0), width=1920, height=1080).fingerprint(),
        )
        self.assertNotEqual(base.fingerprint(), vmaf_recipe(bit_depth=10).fingerprint())

    def test_build_vmaf_command_rebases_timestamps_and_syncs(self):
        """Issue #308: ab-av1's alignment. Both inputs are rebased to PTS 0
        with a common timebase and paired by nearest timestamp, so a probe
        sample cut before -i on an open-GOP source cannot pair frames one or
        two apart (which silently lowers every score)."""
        from shrinkray.tools.vmaf import build_vmaf_command

        command = build_vmaf_command(Path("d.mkv"), Path("r.mkv"), 4, style="modern")
        joined = " ".join(command)
        self.assertIn("setpts=PTS-STARTPTS", joined)
        self.assertIn("settb=AVTB", joined)
        self.assertIn("shortest=true", joined)
        self.assertIn("ts_sync_mode=nearest", joined)
        # one explicit pixel format on BOTH inputs, before the sync
        self.assertEqual(joined.count("format=yuv420p"), 2)
        self.assertIn("[0:v]format=yuv420p,setpts=PTS-STARTPTS,settb=AVTB[d]", joined)
        self.assertIn("[1:v]format=yuv420p,setpts=PTS-STARTPTS,settb=AVTB[r]", joined)

    def test_build_vmaf_command_10bit_formats_both_inputs(self):
        """Issue #308: a 10-bit source converts BOTH sides to 10-bit, so the
        comparison is not an 8-bit conversion of one side only."""
        from shrinkray.tools.vmaf import build_vmaf_command, vmaf_recipe

        command = build_vmaf_command(
            Path("d.mkv"),
            Path("r.mkv"),
            4,
            style="modern",
            recipe=vmaf_recipe(bit_depth=10),
        )
        joined = " ".join(command)
        self.assertEqual(joined.count("format=yuv420p10le"), 2)
        self.assertNotIn("format=yuv420p,", joined)

    def test_build_vmaf_command_4k_uses_the_4k_model(self):
        """Issue #309: a 4K measurement names the 4K model in the
        filtergraph (the shipped file, by bare filename like the 1080p one)."""
        from shrinkray.tools.vmaf import build_vmaf_command, vmaf_recipe

        command = build_vmaf_command(
            Path("d.mkv"),
            Path("r.mkv"),
            4,
            style="modern",
            recipe=vmaf_recipe(width=3840, height=2160),
        )
        self.assertIn("model=path=vmaf_4k_v0.6.1.json", " ".join(command))

    def test_build_vmaf_command_scales_both_inputs(self):
        """Issue #309: an auto scale applies to BOTH inputs, after the
        reference's crop (so the scale target matches the cropped geometry)."""
        from shrinkray.tools.vmaf import build_vmaf_command, vmaf_recipe

        recipe = vmaf_recipe(crop=(140, 140, 0, 0), width=1280, height=720)
        command = build_vmaf_command(
            Path("d.mkv"), Path("r.mkv"), 4, style="modern", crop=(140, 140, 0, 0), recipe=recipe
        )
        joined = " ".join(command)
        self.assertEqual(joined.count("scale=1920:-1:flags=bicubic"), 2)
        # the reference crops first, then scales
        self.assertIn("crop=iw-0:ih-280:0:140,format=yuv420p,scale=1920:-1:flags=bicubic", joined)

    def test_vmaf_model_and_4k_model_ship_as_package_data(self):
        """Both models are shipped (old libvmaf cannot load embedded models)
        and the 4K file is the model the identifier names."""
        from shrinkray.tools.vmaf import VMAF_4K_MODEL, VMAF_MODEL, vmaf_model

        self.assertTrue(VMAF_MODEL.is_file())
        self.assertTrue(VMAF_4K_MODEL.is_file())
        self.assertEqual(VMAF_4K_MODEL.name, vmaf_model(3840, 2160))

    def test_encode_with_quality_forwards_crop_sample_count(self):
        """The encode re-detects the crop with the SAME window count the
        plan fingerprint carries (issue #327): the parameter existed on
        _probe_movie and in the fingerprint, but the encode path never
        forwarded it - --crop-samples 3 fingerprinted 3 and measured 10, so
        the fallback detector could decide a different crop than the plan
        predicted.
        """
        import tempfile

        from shrinkray.engine.pipeline import encode_with_quality

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = root / "in.mkv"
            out_dir = root / "enc"
            out_dir.mkdir()
            out = out_dir / "in.mkv"
            src.write_bytes(b"x" * 8)
            stub = root / "hb_stub.cmd" if os.name == "nt" else root / "hb_stub.sh"
            if os.name == "nt":
                stub.write_bytes(b"@echo off\r\necho x > %~4\r\nexit 0\r\n")
            else:
                stub.write_bytes(b'#!/bin/sh\necho x > "$4"\nexit 0\n')
                stub.chmod(0o755)
            with (
                mock.patch(
                    "shrinkray.engine.pipeline._probe_movie", return_value=(20, 95.2, [], None)
                ) as probe,
                mock.patch("shrinkray.engine.pipeline.find_handbrake", return_value=str(stub)),
                mock.patch("shrinkray.engine.pipeline.durations_match", return_value=True),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=None),
            ):
                encode_with_quality(src, out, progress=None, crop_sample_count=3)
            self.assertEqual(probe.call_args.kwargs.get("crop_sample_count"), 3)

    def test_tool_versions_never_fail_the_encode_without_ffmpeg(self):
        """CI regression (run 160): ffmpeg is absent and result construction
        crashed anyway because _tool_versions() probed ffmpeg unguarded. Version
        metadata must never fail an encode."""
        import tempfile

        from shrinkray.engine.pipeline import encode_with_quality

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = root / "in.mkv"
            out_dir = root / "enc"
            out_dir.mkdir()
            out = out_dir / "in.mkv"
            src.write_bytes(b"x" * 8)
            stub = root / "hb_stub.cmd" if os.name == "nt" else root / "hb_stub.sh"
            if os.name == "nt":
                stub.write_bytes(b"@echo off\r\necho x > %~4\r\nexit 0\r\n")
            else:
                stub.write_bytes(b'#!/bin/sh\necho x > "$4"\nexit 0\n')
                stub.chmod(0o755)
            with (
                mock.patch(
                    "shrinkray.engine.pipeline._probe_movie", return_value=(20, 95.2, [], None)
                ),
                mock.patch("shrinkray.engine.pipeline.find_handbrake", return_value=str(stub)),
                mock.patch("shrinkray.engine.pipeline.durations_match", return_value=True),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=None),
                mock.patch(
                    "shrinkray.tools.vmaf.detect_vmaf_style",
                    side_effect=RuntimeError("ffmpeg not found"),
                ),
            ):
                result = encode_with_quality(src, out, progress=None)
            self.assertTrue(result.success)

    def test_tool_versions_omits_libvmaf_without_ffmpeg(self):
        """_tool_versions degrades to the handbrake token (or an empty
        string) when ffmpeg is absent - no exception."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            hb = Path(tmp) / "hb.cmd"
            hb.write_bytes(b"@echo off\r\necho HandBrake 1.11.2\r\n")
            with mock.patch(
                "shrinkray.tools.vmaf.detect_vmaf_style",
                side_effect=RuntimeError("ffmpeg not found"),
            ):
                versions = tools_vmaf._tool_versions(str(hb))
            self.assertNotIn("libvmaf=", versions)

    def test_check_disk_space_insufficient(self):
        """free < required => ok=False with a descriptive message."""
        import tempfile

        from shrinkray.engine.pipeline import check_disk_space

        with tempfile.TemporaryDirectory() as tmp:
            ok, message, _free = check_disk_space(Path(tmp), 10**15)  # 1 PB: never free
            self.assertFalse(ok)
            self.assertIn("not enough disk space", message)
            self.assertIn("worst case", message)

    def test_check_disk_space_plenty(self):
        """free >> required => ok=True, empty message."""
        import tempfile

        from shrinkray.engine.pipeline import check_disk_space

        with tempfile.TemporaryDirectory() as tmp:
            ok, message, _free = check_disk_space(Path(tmp), 1)  # 1 byte
            self.assertTrue(ok)
            self.assertEqual(message, "")

    def test_check_disk_space_unreadable_degrades(self):
        """An unreadable drive must not block encodes (graceful degrade)."""
        import tempfile

        from shrinkray.engine.pipeline import check_disk_space

        with tempfile.TemporaryDirectory() as tmp:
            # a path that cannot exist as a directory (file in the way)
            blocker = Path(tmp) / "blocker"
            blocker.write_bytes(b"x")
            ok, _message, _free = check_disk_space(blocker / "sub", 10)
            self.assertTrue(ok)  # degraded, not failed
            self.assertIn("could not be checked", _message)


class TestSubprocessTimeouts(unittest.TestCase):
    """probe_duration_seconds turns a TimeoutExpired into its documented
    failure path (None, logged) instead of hanging forever (issue #62: a
    stale NFS/SMB mount blocks the kernel read with no timeout)."""

    def test_probe_duration_timeout_returns_none_and_logs(self):
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp) / "movie.mkv"
            movie.write_bytes(b"x")
            with (
                patch(
                    "shrinkray.tools.ffprobe.subprocess.run",
                    side_effect=subprocess.TimeoutExpired(cmd="ffprobe", timeout=60),
                ),
                patch("shrinkray.tools.ffprobe.log") as logged,
            ):
                self.assertIsNone(tools_ffprobe.probe_duration_seconds(movie))
            self.assertTrue(logged.called)
            self.assertIn("movie.mkv", logged.call_args.args[0])
            self.assertIn("60", logged.call_args.args[0])


class TestSubtitleFlags(unittest.TestCase):
    """Issue #889: HandBrake 1.11.2 sets the forced disposition on a default
    subtitle and drops a source forced flag; ShrinkRay restores the source's
    default/forced flags and the 1:1 check reports any changed flag."""

    def test_tracks_survived_reports_a_default_subtitle_given_forced(self):
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")

            def fake_tracks(file: Path):
                if file == src:
                    return [
                        _track("subtitle", "eng", default=True, forced=False),
                        _track("subtitle", "ger", default=False, forced=False),
                    ]
                return [
                    _track("subtitle", "eng", default=True, forced=True),
                    _track("subtitle", "ger", default=False, forced=False),
                ]

            with mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks):
                ok, detail = tracks_survived(src, out)
        self.assertFalse(ok)
        self.assertIn("subtitle flags", detail)
        self.assertIn("track 1 (eng)", detail)
        self.assertIn("forced 0->1", detail)
        self.assertNotIn("track 2", detail)

    def test_tracks_survived_reports_a_lost_forced_flag(self):
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=False, forced=True)]
                return [_track("subtitle", "eng", default=False, forced=False)]

            with mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks):
                ok, detail = tracks_survived(src, out)
        self.assertFalse(ok)
        self.assertIn("forced 1->0", detail)

    def test_tracks_survived_reports_a_changed_default_flag(self):
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=True, forced=False)]
                return [_track("subtitle", "eng", default=False, forced=False)]

            with mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks):
                ok, detail = tracks_survived(src, out)
        self.assertFalse(ok)
        self.assertIn("default 1->0", detail)

    def test_tracks_survived_passes_when_subtitle_flags_match(self):
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")

            def fake_tracks(file: Path):
                if file == src:
                    return [
                        _track("subtitle", "eng", default=True, forced=False),
                        _track("subtitle", "ger", default=False, forced=True),
                    ]
                return [
                    _track("subtitle", "eng", default=True, forced=False),
                    _track("subtitle", "ger", default=False, forced=True),
                ]

            with mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks):
                ok, detail = tracks_survived(src, out)
        self.assertTrue(ok, detail)
        self.assertEqual(detail, "")

    def test_tracks_survived_pairs_subtitles_independent_of_filter_order(self):
        """HandBrake's --subtitle-lang-list --all-subtitles emits matching
        tracks grouped by the filter's language order while the source keeps
        its own order; pairing each output stream with the next unused source
        track of the same language connects them without depending on either
        order."""
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")

            # source interleaves the languages: ger is in the middle
            def fake_tracks(file: Path):
                if file == src:
                    return [
                        _track("subtitle", "ger", default=False, forced=True),
                        _track("subtitle", "eng", default=True, forced=False),
                        _track("subtitle", "ger", default=False, forced=False),
                    ]
                # filter order eng,ger: output eng comes first, then ger tracks
                return [
                    _track("subtitle", "eng", default=True, forced=False),
                    _track("subtitle", "ger", default=False, forced=True),
                    _track("subtitle", "ger", default=False, forced=False),
                ]

            with mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks):
                ok, detail = tracks_survived(src, out, subtitle_languages=["eng", "ger"])
                self.assertTrue(ok, detail)

                def fake_tracks_wrong_flag(file: Path):
                    if file == src:
                        return [
                            _track("subtitle", "ger", default=False, forced=True),
                            _track("subtitle", "eng", default=True, forced=False),
                            _track("subtitle", "ger", default=False, forced=False),
                        ]
                    return [
                        _track("subtitle", "eng", default=True, forced=False),
                        _track("subtitle", "ger", default=False, forced=False),
                        _track("subtitle", "ger", default=False, forced=False),
                    ]

                with mock.patch(
                    "shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks_wrong_flag
                ):
                    ok, detail = tracks_survived(src, out, subtitle_languages=["eng", "ger"])
                    self.assertFalse(ok)
                    self.assertIn("track 2 (ger)", detail)
                    self.assertIn("forced 1->0", detail)

    def test_tracks_survived_matches_handbrake_normalized_languages(self):
        """HandBrake resolves a source tag through libhb's lang_for_code2:
        2-letter tags, BCP 47 tags whose first three characters are not a
        639-2 code, and unknown codes become 'und'; a 639-2 prefix resolves
        to its language, and the deprecated Croatian 'scr' becomes 'hrv'."""
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")
            for source_lang, output_lang in (
                ("en", "und"),
                ("en-US", "und"),
                ("zxx", "und"),
                ("cmn", "und"),
                ("iw", "und"),
                ("scr", "hrv"),
                ("ger", "deu"),
            ):

                def fake_tracks(file: Path, sl=source_lang, ol=output_lang):
                    if file == src:
                        return [_track("subtitle", sl, default=True, forced=False)]
                    return [_track("subtitle", ol, default=True, forced=False)]

                with mock.patch(
                    "shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks
                ):
                    ok, detail = tracks_survived(src, out)
                self.assertTrue(ok, f"{source_lang}/{output_lang}: {detail}")

            def fake_tracks_different(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=True, forced=False)]
                return [_track("subtitle", "ger", default=True, forced=False)]

            with mock.patch(
                "shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks_different
            ):
                ok, detail = tracks_survived(src, out)
            self.assertFalse(ok)
            self.assertIn("could not be matched", detail)
            self.assertIn("eng", detail)
            self.assertIn("ger", detail)

    def test_handbrake_language_lookup_mirrors_lang_c(self):
        """The filter follows HandBrake's lang_lookup: ISO 639-1, ISO 639-2/T
        and /B, English/native names and obsolete codes map to the T code;
        an unknown entry is HandBrake's 'any'."""
        self.assertEqual(tools_handbrake.lookup_language("en"), "eng")
        self.assertEqual(tools_handbrake.lookup_language("English"), "eng")
        self.assertEqual(tools_handbrake.lookup_language("ger"), "deu")
        self.assertEqual(tools_handbrake.lookup_language("Deutsch"), "deu")
        self.assertEqual(tools_handbrake.lookup_language("scr"), "hrv")
        self.assertEqual(tools_handbrake.lookup_language("iw"), "heb")
        self.assertEqual(tools_handbrake.lookup_language("nonsense"), "any")
        # like HandBrake's single argv entry, lookup_language does not trim
        self.assertEqual(tools_handbrake.lookup_language(" ger"), "any")
        self.assertEqual(tools_handbrake.canonical_language("en"), "und")
        self.assertEqual(tools_handbrake.canonical_language("en-US"), "und")
        self.assertEqual(tools_handbrake.canonical_language("eng-US"), "eng")
        self.assertEqual(tools_handbrake.canonical_language("ger"), "deu")
        self.assertEqual(tools_handbrake.canonical_language("ger-AT"), "deu")
        self.assertEqual(tools_handbrake.canonical_language("scr"), "hrv")
        self.assertEqual(tools_handbrake.canonical_language("cmn"), "und")
        # the configured filter trims, drops blanks and resolves once
        self.assertEqual(
            tools_handbrake.resolved_language_filter([" ger", "", " ", "Greek, Modern", "en"]),
            ["deu", "ell", "eng"],
        )
        self.assertEqual(tools_handbrake.resolved_language_filter(["", " "]), [])
        self.assertEqual(tools_handbrake.resolved_language_filter(None), [])
        # a source tag resolved by name, including its BCP 47 prefix
        self.assertEqual(tools_handbrake.tag_lookup_language("en"), "eng")
        self.assertEqual(tools_handbrake.tag_lookup_language("en-US"), "eng")
        self.assertEqual(tools_handbrake.tag_lookup_language("en_US"), "eng")
        self.assertEqual(tools_handbrake.tag_lookup_language("eng-US"), "eng")
        self.assertEqual(tools_handbrake.tag_lookup_language("iw"), "heb")
        self.assertEqual(tools_handbrake.tag_lookup_language("scr"), "hrv")
        self.assertEqual(tools_handbrake.tag_lookup_language("cmn"), "any")

    def test_build_encode_command_passes_the_resolved_language_codes(self):
        """The CLI receives one comma-joined string parsed by hb_str_vsplit
        and lang_lookup; resolving entries first keeps a name with a comma
        and padded entries from splitting or missing differently."""
        command = tools_handbrake.build_encode_command(
            "hb",
            Path("in.mkv"),
            Path("out.mkv"),
            20,
            "svt_av1",
            "3",
            audio_languages=["English", " ger", "", " "],
            subtitle_languages=["Greek, Modern"],
        )
        self.assertEqual(command[command.index("--audio-lang-list") + 1], "eng,deu")
        self.assertEqual(command[command.index("--subtitle-lang-list") + 1], "ell")
        blank = tools_handbrake.build_encode_command(
            "hb", Path("in.mkv"), Path("out.mkv"), 20, "svt_av1", "3", audio_languages=["", " "]
        )
        self.assertNotIn("--audio-lang-list", blank)

    def test_tracks_survived_reports_a_two_letter_tag_dropped_under_a_filter(self):
        """HandBrake scans a source tag 'en' as 'und' (lang_for_code2), so a
        filter resolving to 'eng' drops the track. The expectation must still
        count the track and name the tag and the fix instead of approving the
        silent drop."""
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")

            def fake_tracks(file: Path):
                if file == src:
                    return [
                        _track("audio", "en", default=True),
                        _track("subtitle", "en", default=True),
                    ]
                return []

            with mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks):
                ok, detail = tracks_survived(
                    src, out, audio_languages=["en"], subtitle_languages=["en"]
                )
        self.assertFalse(ok)
        self.assertIn("1 audio track(s)", detail)
        self.assertIn("1 subtitle track(s)", detail)
        self.assertIn("'en'", detail)
        self.assertIn("read as 'und' by HandBrake", detail)
        self.assertIn("re-tag the track", detail)
        self.assertNotIn("unverifiable", detail)

    def test_tracks_survived_accepts_a_whitespace_padded_or_comma_filter(self):
        """The filter is resolved once and handed to HandBrake as the same
        canonical code, so ' ger' and 'Greek, Modern' select and pair the
        tracks both sides see."""
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")

            def fake_tracks(file: Path):
                if file == src:
                    return [
                        _track("subtitle", "ger", default=False, forced=True),
                        _track("subtitle", "ell", default=False, forced=True),
                        _track("subtitle", "eng", default=True, forced=False),
                    ]
                return [
                    _track("subtitle", "deu", default=False, forced=False),
                    _track("subtitle", "ell", default=False, forced=False),
                ]

            with mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks):
                ok, detail = tracks_survived(src, out, subtitle_languages=[" ger", "Greek, Modern"])
        self.assertFalse(ok)
        self.assertNotIn("unverifiable", detail)
        self.assertIn("track 1 (ger): forced 1->0", detail)
        self.assertIn("track 2 (ell): forced 1->0", detail)

    def test_tracks_survived_checks_flags_with_a_two_letter_or_named_filter(self):
        """HandBrake resolves filter 'en' and 'English' to eng; the flag
        comparison must keep the track instead of checking zero tracks."""
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=True, forced=False)]
                return [_track("subtitle", "eng", default=True, forced=True)]

            for language_filter in (["en"], ["English"], ["any"], ["not-a-language"]):
                with (
                    self.subTest(language_filter=language_filter),
                    mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                ):
                    ok, detail = tracks_survived(src, out, subtitle_languages=language_filter)
                self.assertFalse(ok, detail)
                self.assertIn("forced 0->1", detail)

    def test_remux_command_sets_each_subtitle_disposition(self):
        command = tools_vmaf.build_disposition_remux_command(
            Path("in.mkv"),
            Path("out.mkv"),
            [(True, False), (False, True), (False, False)],
        )
        self.assertEqual(command[0], tools_vmaf.FFMPEG_BINARY)
        for token in ("-y", "-nostdin", "-c", "copy", "-map_chapters", "0"):
            self.assertIn(token, command)
        self.assertEqual(command[command.index("-c") + 1], "copy")
        self.assertEqual(command[command.index("-i") + 1], "in.mkv")
        # content streams only: a container chapter data stream is not copied
        # as a second, mislabelled data track beside -map_chapters 0
        mappings = [command[i + 1] for i, token in enumerate(command) if token == "-map"]
        self.assertEqual(mappings, ["0:v?", "0:a?", "0:s?", "0:t?"])
        self.assertNotIn("0", mappings)
        self.assertEqual(command[command.index("-map_chapters") + 1], "0")
        self.assertEqual(command[command.index("-map_metadata") + 1], "0")
        self.assertEqual(command[-1], "out.mkv")
        self.assertEqual(command[command.index("-progress") + 1], "pipe:1")
        self.assertEqual(command[command.index("-disposition:s:0") + 1], "default")
        self.assertEqual(command[command.index("-disposition:s:1") + 1], "forced")
        self.assertEqual(command[command.index("-disposition:s:2") + 1], "0")
        self.assertEqual(command[command.index("-f") + 1], "matroska")
        self.assertNotIn("-movflags", command)
        self.assertNotIn("-movie_timescale", command)

    def test_remux_command_pins_handbrakes_muxer_and_mp4_options(self):
        """HandBrake picks the container by extension (libhb/common.c and the
        CLI default preset): .mkv -> Matroska, .webm -> WebM, and every other
        extension - including .mov (HandBrake 1.6-1.10 write MP4 for it; 1.11's
        MOV muxer cannot carry AV1, #1005) - -> MP4. ffmpeg's suffix-derived
        muxer disagrees for .m4v/.3gp/.ts/.avi and rejects AV1 in some, so the
        remux names -f and HandBrake's MP4 muxer options."""
        for suffix, muxer, movflags in (
            (".mkv", "matroska", None),
            (".MKV", "matroska", None),
            (".mp4", "mp4", "+faststart+disable_chpl+write_colr"),
            (".MP4", "mp4", "+faststart+disable_chpl+write_colr"),
            (".m4v", "mp4", "+faststart+disable_chpl+write_colr"),
            (".ts", "mp4", "+faststart+disable_chpl+write_colr"),
            (".m2ts", "mp4", "+faststart+disable_chpl+write_colr"),
            (".avi", "mp4", "+faststart+disable_chpl+write_colr"),
            (".3gp", "mp4", "+faststart+disable_chpl+write_colr"),
            (".3g2", "mp4", "+faststart+disable_chpl+write_colr"),
            (".mov", "mp4", "+faststart+disable_chpl+write_colr"),
            (".webm", "webm", None),
        ):
            with self.subTest(suffix=suffix):
                command = tools_vmaf.build_disposition_remux_command(
                    Path("in.mp4"), Path(f"out{suffix}"), [(True, False)]
                )
                self.assertEqual(command[command.index("-f") + 1], muxer)
                self.assertEqual(command[-1], f"out{suffix}")
                if movflags is None:
                    self.assertNotIn("-movflags", command)
                    self.assertNotIn("-brand", command)
                    self.assertNotIn("-strict", command)
                    self.assertNotIn("-movie_timescale", command)
                else:
                    self.assertEqual(command[command.index("-movflags") + 1], movflags)
                    self.assertEqual(command[command.index("-brand") + 1], "mp42")
                    self.assertEqual(command[command.index("-strict") + 1], "experimental")
                    # a long chapter's duration overflows the mov muxer's
                    # default audio-derived movie timescale and ffmpeg drops
                    # the chapter silently; milliseconds hold ~24 days
                    self.assertEqual(command[command.index("-movie_timescale") + 1], "1000")
                    self.assertLess(command.index("-movie_timescale"), command.index("-f"))

    def test_remux_command_carries_track_titles_and_handbrakes_mp4_options(self):
        titles = [
            ("audio", 0, "English audio"),
            ("audio", 1, "Mono"),
            ("subtitle", 0, "English subs"),
        ]
        command = tools_vmaf.build_disposition_remux_command(
            Path("in.mp4"), Path("out.mp4"), [(True, False)], stream_titles=titles
        )
        for kind, index, title in titles:
            letter = {"audio": "a", "subtitle": "s"}[kind]
            option = f"-metadata:s:{letter}:{index}"
            self.assertEqual(command[command.index(option) + 1], f"title={title}")
        self.assertLess(command.index("-metadata:s:a:0"), command.index("-f"))
        # other muxers keep their own title tags; no metadata override there
        mkv = tools_vmaf.build_disposition_remux_command(
            Path("in.mkv"), Path("out.mkv"), [(True, False)], stream_titles=titles
        )
        self.assertFalse(any(token.startswith("-metadata:s:") for token in mkv))

    def test_output_muxer_matches_handbrake_extension_choice(self):
        self.assertEqual(tools_handbrake.output_muxer(Path("x.mkv")), "matroska")
        self.assertEqual(tools_handbrake.output_muxer(Path("x.webm")), "webm")
        for suffix in (".mp4", ".m4v", ".mov", ".3gp", ".3g2", ".ts", ".m2ts", ".avi", ".txt"):
            with self.subTest(suffix=suffix):
                self.assertEqual(tools_handbrake.output_muxer(Path(f"x{suffix}")), "mp4")

    def test_remux_subtitle_dispositions_keeps_the_stall_watchdog(self):
        cancel = threading.Event()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.mkv"
            out.write_bytes(b"remuxed")
            with mock.patch("shrinkray.tools.vmaf._run", return_value=(0, "")) as run:
                tools_vmaf.remux_subtitle_dispositions(
                    Path("in.mkv"), out, [(True, False)], cancel=cancel
                )
            self.assertEqual(run.call_args.kwargs.get("cancel"), cancel)
            self.assertNotEqual(run.call_args.kwargs.get("watchdog"), False)
            command = run.call_args.args[0]
            self.assertEqual(command[command.index("-progress") + 1], "pipe:1")
            self.assertIn("-disposition:s:0", command)

            with (
                mock.patch("shrinkray.tools.vmaf._run", return_value=(1, "ffmpeg\nbroke\x1b")),
                self.assertRaises(RuntimeError) as broken,
            ):
                tools_vmaf.remux_subtitle_dispositions(Path("in.mkv"), out, [(True, False)])
            self.assertIn("ffmpeg\\x0abroke\\x1b", str(broken.exception))
            self.assertNotIn("\n", str(broken.exception))
            self.assertNotIn("\x1b", str(broken.exception))
            with (
                mock.patch(
                    "shrinkray.tools.vmaf._run",
                    return_value=(-2, "stalled: no output for 10 min (terminated)"),
                ),
                self.assertRaisesRegex(RuntimeError, "stalled"),
            ):
                tools_vmaf.remux_subtitle_dispositions(Path("in.mkv"), out, [(True, False)])
            with (
                mock.patch("shrinkray.tools.vmaf._run", return_value=(-1, "cancelled by user")),
                self.assertRaises(tools_process.Cancelled),
            ):
                tools_vmaf.remux_subtitle_dispositions(Path("in.mkv"), out, [(True, False)])
            with (
                mock.patch("shrinkray.tools.vmaf._run", side_effect=OSError("no ffmpeg")),
                self.assertRaisesRegex(RuntimeError, "no ffmpeg"),
            ):
                tools_vmaf.remux_subtitle_dispositions(Path("in.mkv"), out, [(True, False)])
            out.unlink()
            with (
                mock.patch("shrinkray.tools.vmaf._run", return_value=(0, "")),
                self.assertRaisesRegex(RuntimeError, "wrote no file"),
            ):
                tools_vmaf.remux_subtitle_dispositions(Path("in.mkv"), out, [(True, False)])

    def test_restore_subtitle_flags_remuxes_a_default_track_and_replaces_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=True, forced=False)]
                if file == out:
                    return [_track("subtitle", "eng", default=True, forced=True)]
                return [_track("subtitle", "eng", default=True, forced=False)]

            seen = {}

            def fake_remux(input_file, output_file, dispositions, cancel=None, stream_titles=None):
                seen["args"] = (input_file, output_file, dispositions, cancel)
                self.assertTrue(output_file.exists(), "temp file is created before ffmpeg")
                self.assertEqual(output_file.parent, out.parent)
                self.assertEqual(output_file.suffix, ".mkv")
                self.assertTrue(output_file.name.startswith(".shrinkray-flags-"))
                self.assertEqual(output_file, engine_pipeline.flags_temp_path(out))
                output_file.write_bytes(b"fixed!!")

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions", side_effect=fake_remux
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNone(problem)
            self.assertEqual(seen["args"][0], out)
            self.assertEqual(seen["args"][2], [(True, False)])
            self.assertIsNone(seen["args"][3])
            self.assertEqual(out.read_bytes(), b"fixed!!")
            self.assertEqual(list(Path(tmp).glob(".shrinkray-flags-*")), [])

    def test_restore_subtitle_flags_restores_a_forced_track_from_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [
                        _track("subtitle", "eng", default=False, forced=False),
                        _track("subtitle", "ger", default=False, forced=True),
                    ]
                if file == out:
                    return [
                        _track("subtitle", "eng", default=False, forced=False),
                        _track("subtitle", "ger", default=False, forced=False),
                    ]
                return [
                    _track("subtitle", "eng", default=False, forced=False),
                    _track("subtitle", "ger", default=False, forced=True),
                ]

            dispositions = []

            def fake_remux(input_file, output_file, wanted, cancel=None, stream_titles=None):
                dispositions.append(wanted)
                output_file.write_bytes(b"fixed!!")

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions", side_effect=fake_remux
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNone(problem)
            self.assertEqual(dispositions, [[(False, False), (False, True)]])
            self.assertEqual(out.read_bytes(), b"fixed!!")

    def test_restore_subtitle_flags_skips_when_flags_already_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                return [
                    _track("subtitle", "eng", default=True, forced=False),
                    _track("subtitle", "ger", default=False, forced=True),
                ]

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch("shrinkray.engine.pipeline.remux_subtitle_dispositions") as remux,
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNone(problem)
            remux.assert_not_called()
            self.assertEqual(out.read_bytes(), b"encoded")

    def test_restore_subtitle_flags_honours_the_language_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [
                        _track("subtitle", "eng", default=True, forced=False),
                        _track("subtitle", "ger", default=False, forced=True),
                    ]
                if file == out:
                    return [_track("subtitle", "eng", default=True, forced=True)]
                return [_track("subtitle", "eng", default=True, forced=False)]

            dispositions = []

            def fake_remux(input_file, output_file, wanted, cancel=None, stream_titles=None):
                dispositions.append(wanted)
                output_file.write_bytes(b"fixed!!")

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions", side_effect=fake_remux
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
            ):
                problem = engine_pipeline.restore_subtitle_flags(
                    src, out, subtitle_languages=["eng"]
                )
            self.assertIsNone(problem)
            self.assertEqual(dispositions, [[(True, False)]])
            self.assertEqual(out.read_bytes(), b"fixed!!")

    def test_restore_subtitle_flags_accepts_a_two_letter_or_named_filter(self):
        for language_filter in (["en"], ["English"], [" en"], [" eng"]):
            with (
                self.subTest(language_filter=language_filter),
                tempfile.TemporaryDirectory() as tmp,
            ):
                src = Path(tmp) / "src.mkv"
                out = Path(tmp) / "out.mkv"
                src.write_bytes(b"source")
                out.write_bytes(b"encoded")

                def fake_tracks(file: Path, src=src, out=out):
                    if file == src:
                        return [_track("subtitle", "eng", default=True, forced=False)]
                    if file == out:
                        return [_track("subtitle", "eng", default=True, forced=True)]
                    return [_track("subtitle", "eng", default=True, forced=False)]

                dispositions = []

                def fake_remux(
                    input_file,
                    output_file,
                    wanted,
                    cancel=None,
                    dispositions=dispositions,
                    stream_titles=None,
                ):
                    dispositions.append(wanted)
                    output_file.write_bytes(b"fixed!!")

                with (
                    mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                    mock.patch(
                        "shrinkray.engine.pipeline.remux_subtitle_dispositions",
                        side_effect=fake_remux,
                    ),
                    mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                    mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
                    mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
                ):
                    problem = engine_pipeline.restore_subtitle_flags(
                        src, out, subtitle_languages=language_filter
                    )
                self.assertIsNone(problem)
                self.assertEqual(dispositions, [[(True, False)]])
                self.assertEqual(out.read_bytes(), b"fixed!!")

    def test_restore_subtitle_flags_skips_when_a_filter_dropped_a_two_letter_tag(self):
        """HandBrake scans source tag 'en' as 'und' and drops it under a
        filter resolving to eng; the restore cannot pair the streams and
        leaves the output for the 1:1 check to decline."""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "en", default=True, forced=False)]
                return []

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch("shrinkray.engine.pipeline.remux_subtitle_dispositions") as remux,
            ):
                problem = engine_pipeline.restore_subtitle_flags(
                    src, out, subtitle_languages=["en"]
                )
            self.assertIsNone(problem)
            remux.assert_not_called()
            self.assertEqual(out.read_bytes(), b"encoded")

    def test_restore_subtitle_flags_preserves_output_mode(self):
        if os.name == "nt":
            self.skipTest("POSIX mode bits")
        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")
            out.chmod(0o640)

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=True, forced=False)]
                if file == out:
                    return [_track("subtitle", "eng", default=True, forced=True)]
                return [_track("subtitle", "eng", default=True, forced=False)]

            def fake_remux(input_file, output_file, wanted, cancel=None, stream_titles=None):
                output_file.write_bytes(b"fixed!!")

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions", side_effect=fake_remux
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNone(problem)
            self.assertEqual(out.stat().st_mode & 0o777, 0o640)
            target = Path(tmp) / "published.mkv"
            reason = service.publish_output(
                None,
                src,
                out,
                target,
                overwrite=False,
                encode_id=None,
                error=None,
                input_size=None,
                input_mtime=None,
            )
            self.assertIsNone(reason)
            self.assertEqual(target.stat().st_mode & 0o777, 0o640)

    def test_restore_subtitle_flags_verifies_the_remuxed_flags_before_replacing(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=True, forced=False)]
                if file == out:
                    return [_track("subtitle", "eng", default=True, forced=True)]
                # ffmpeg's remux did not take the forced flag
                return [_track("subtitle", "eng", default=True, forced=True)]

            def fake_remux(input_file, output_file, wanted, cancel=None, stream_titles=None):
                output_file.write_bytes(b"fixed!!")

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions", side_effect=fake_remux
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
                mock.patch("shrinkray.engine.pipeline.log") as logged,
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNotNone(problem)
            self.assertIn("did not take", problem)
            self.assertIn("forced 1", problem)
            self.assertEqual(out.read_bytes(), b"encoded")
            self.assertEqual(list(Path(tmp).glob(".shrinkray-flags-*")), [])
            self.assertFalse(any("Restored" in str(call) for call in logged.call_args_list))

    def test_restore_subtitle_flags_rejects_a_remux_that_dropped_a_chapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mp4"
            out = Path(tmp) / "out.mp4"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=True, forced=False)]
                if file == out:
                    return [_track("subtitle", "eng", default=True, forced=True)]
                return [_track("subtitle", "eng", default=True, forced=False)]

            def fake_layout(file: Path):
                if file == out:
                    return _layout(chapters=6)
                return _layout(chapters=0)

            def fake_remux(input_file, output_file, wanted, cancel=None, stream_titles=None):
                output_file.write_bytes(b"fixed!!")

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch("shrinkray.engine.pipeline._stream_layout", side_effect=fake_layout),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions", side_effect=fake_remux
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertEqual(problem, "the remuxed file has 0 chapter(s), expected 6")
            self.assertEqual(out.read_bytes(), b"encoded")
            self.assertEqual(list(Path(tmp).glob(".shrinkray-flags-*")), [])

    def test_restore_subtitle_flags_rejects_a_remux_that_dropped_a_stream(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mp4"
            out = Path(tmp) / "out.mp4"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=True, forced=False)]
                if file == out:
                    return [
                        _track("audio", "eng", default=True, forced=False),
                        _track("audio", "ger", default=False, forced=False),
                        _track("subtitle", "eng", default=True, forced=True),
                    ]
                return [_track("subtitle", "eng", default=True, forced=False)]

            def fake_layout(file: Path):
                if file == out:
                    return _layout({"video": 1, "audio": 2, "subtitle": 1})
                return _layout({"video": 1, "audio": 1, "subtitle": 1})

            def fake_remux(input_file, output_file, wanted, cancel=None, stream_titles=None):
                output_file.write_bytes(b"fixed!!")

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch("shrinkray.engine.pipeline._stream_layout", side_effect=fake_layout),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions", side_effect=fake_remux
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertEqual(
                problem,
                "the remuxed file changed the stream counts: audio: 1 (expected 2)",
            )
            self.assertEqual(out.read_bytes(), b"encoded")
            self.assertEqual(list(Path(tmp).glob(".shrinkray-flags-*")), [])

    def test_restore_subtitle_flags_rejects_a_truncated_remux(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=True, forced=False)]
                if file == out:
                    return [_track("subtitle", "eng", default=True, forced=True)]
                return [_track("subtitle", "eng", default=True, forced=False)]

            def fake_remux(input_file, output_file, wanted, cancel=None, stream_titles=None):
                output_file.write_bytes(b"fixed!!")

            def fake_duration(file: Path):
                return 30.0 if file not in (src, out) else 100.0

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions", side_effect=fake_remux
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
                mock.patch(
                    "shrinkray.engine.pipeline.probe_duration_seconds", side_effect=fake_duration
                ),
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNotNone(problem)
            self.assertIn("duration", problem)
            self.assertEqual(out.read_bytes(), b"encoded")
            self.assertEqual(list(Path(tmp).glob(".shrinkray-flags-*")), [])

    def test_restore_subtitle_flags_rejects_a_truncated_but_parseable_remux(self):
        """An MKV or faststart MP4 truncated to a fraction of its bytes still
        reports its header's full duration; the size check catches it before
        it replaces the verified output."""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"source")
            out.write_bytes(b"x" * 1000)

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=True, forced=False)]
                if file == out:
                    return [_track("subtitle", "eng", default=True, forced=True)]
                return [_track("subtitle", "eng", default=True, forced=False)]

            def fake_remux(input_file, output_file, wanted, cancel=None, stream_titles=None):
                # 10% of the bytes, like the measured 57,862 of 578,628
                output_file.write_bytes(b"x" * 100)

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions", side_effect=fake_remux
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
                mock.patch("shrinkray.engine.pipeline.probe_duration_seconds", return_value=100.0),
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNotNone(problem)
            self.assertIn("truncated", problem)
            self.assertIn("100 bytes", problem)
            self.assertIn("expected about 1000", problem)
            self.assertEqual(out.read_bytes(), b"x" * 1000)
            self.assertEqual(list(Path(tmp).glob(".shrinkray-flags-*")), [])

    def test_restore_subtitle_flags_keeps_cancel_and_problem_when_cleanup_fails(self):
        for outcome in ("cancel", "ffmpeg"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / "src.mkv"
                out = Path(tmp) / "out.mkv"
                src.write_bytes(b"source")
                out.write_bytes(b"encoded")

                def fake_tracks(file: Path, src=src):
                    if file == src:
                        return [_track("subtitle", "eng", default=True, forced=False)]
                    return [_track("subtitle", "eng", default=True, forced=True)]

                error = (
                    tools_process.Cancelled("cancelled")
                    if outcome == "cancel"
                    else RuntimeError("ffmpeg broke")
                )
                remux_failed = []

                def fake_remux(
                    input_file,
                    output_file,
                    wanted,
                    cancel=None,
                    stream_titles=None,
                    remux_failed=remux_failed,
                    error=error,
                ):
                    remux_failed.append(True)
                    raise error

                original_unlink = Path.unlink

                def failing_cleanup(
                    path,
                    *args,
                    original_unlink=original_unlink,
                    remux_failed=remux_failed,
                    **kwargs,
                ):
                    if remux_failed:
                        raise OSError("read-only")
                    return original_unlink(path, *args, **kwargs)

                with (
                    mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                    mock.patch(
                        "shrinkray.engine.pipeline.remux_subtitle_dispositions",
                        side_effect=fake_remux,
                    ),
                    mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                    mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
                    mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
                    mock.patch.object(Path, "unlink", failing_cleanup),
                    mock.patch("shrinkray.engine.pipeline.log_error") as logged,
                ):
                    if outcome == "cancel":
                        with self.assertRaises(tools_process.Cancelled):
                            engine_pipeline.restore_subtitle_flags(src, out)
                    else:
                        problem = engine_pipeline.restore_subtitle_flags(src, out)
                        self.assertIn("ffmpeg broke", problem)
                        self.assertNotIn("read-only", problem)
                    self.assertTrue(logged.called)

    def test_flags_temp_path_is_deterministic_and_recovery_removes_it(self):
        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.mkv"
            first = engine_pipeline.flags_temp_path(out)
            self.assertEqual(first, engine_pipeline.flags_temp_path(out))
            self.assertNotEqual(first, engine_pipeline.flags_temp_path(Path(tmp) / "other.mkv"))
            self.assertEqual(first.suffix, ".mkv")
            self.assertTrue(first.name.startswith(".shrinkray-flags-"))

            root = Path(tmp).resolve()
            library = root / "lib"
            target_dir = root / "out"
            movie = library / "A" / "movie.mkv"
            movie.parent.mkdir(parents=True)
            movie.write_bytes(b"source")
            layout = service.MirroredLayout.of(target_dir, [library])
            target = layout.target(movie)
            target.parent.mkdir(parents=True)
            partial = service.partial_output_path(target)
            leftover = engine_pipeline.flags_temp_path(partial)

            partial.write_bytes(b"partial")
            leftover.write_bytes(b"flags")
            service.clear_stale_partial(movie, target)
            self.assertFalse(partial.exists())
            self.assertFalse(leftover.exists())

            # only the flags temp left beside the output: clear_interrupted
            # still finds and removes it
            leftover.write_bytes(b"flags")
            service.clear_interrupted(None, target_dir, layout, movie)
            self.assertFalse(leftover.exists())

            # a flags-temp-only leftover is never the encode's last copy: it
            # is removed even when the source is gone, without TargetOccupied
            leftover.write_bytes(b"flags")
            movie.unlink()
            service.clear_stale_partial(movie, target)
            self.assertFalse(leftover.exists())

            # with the partial itself present and the source gone, the partial
            # stays (last copy) and TargetOccupied names it, not the temp; the
            # remux temp is still removed
            partial.write_bytes(b"partial")
            leftover.write_bytes(b"flags")
            with self.assertRaises(service.TargetOccupied) as occupied:
                service.clear_stale_partial(movie, target)
            self.assertIn(str(partial), str(occupied.exception))
            self.assertNotIn("subtitle-flags", str(occupied.exception))
            self.assertTrue(partial.exists())
            self.assertFalse(leftover.exists())

    def test_tracks_survived_mp4_accepts_the_container_required_first_default(self):
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mp4"
            out = Path(tmp) / "out.mp4"
            src.write_bytes(b"x")
            out.write_bytes(b"x")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=False, forced=False)]
                return [_track("subtitle", "eng", default=True, forced=False)]

            with mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks):
                ok, detail = tracks_survived(src, out)
            self.assertTrue(ok, detail)

            mkv_out = Path(tmp) / "out.mkv"
            mkv_out.write_bytes(b"x")
            with mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks):
                ok, detail = tracks_survived(src, mkv_out)
            self.assertFalse(ok)
            self.assertIn("default 0->1", detail)

            def fake_two_tracks(file: Path):
                if file == src:
                    return [
                        _track("subtitle", "eng", default=False, forced=False),
                        _track("subtitle", "ger", default=False, forced=True),
                    ]
                return [
                    _track("subtitle", "eng", default=True, forced=False),
                    _track("subtitle", "ger", default=False, forced=False),
                ]

            with mock.patch(
                "shrinkray.engine.pipeline._stream_tracks", side_effect=fake_two_tracks
            ):
                ok, detail = tracks_survived(src, out)
            self.assertFalse(ok)
            self.assertIn("track 2 (ger)", detail)
            self.assertIn("forced 1->0", detail)
            self.assertNotIn("track 1", detail)

    def test_restore_subtitle_flags_mp4_accepts_container_default_and_restores_forced(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mp4"
            out = Path(tmp) / "out.mp4"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [
                        _track("subtitle", "eng", default=False, forced=False),
                        _track("subtitle", "ger", default=False, forced=True),
                    ]
                if file == out:
                    return [
                        _track("subtitle", "eng", default=True, forced=False),
                        _track("subtitle", "ger", default=False, forced=False),
                    ]
                return [
                    _track("subtitle", "eng", default=True, forced=False),
                    _track("subtitle", "ger", default=False, forced=True),
                ]

            dispositions = []

            def fake_remux(input_file, output_file, wanted, cancel=None, stream_titles=None):
                dispositions.append(wanted)
                output_file.write_bytes(b"fixed!!")

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions", side_effect=fake_remux
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNone(problem)
            self.assertEqual(dispositions, [[(True, False), (False, True)]])
            self.assertEqual(out.read_bytes(), b"fixed!!")

            # no default and no mismatch after the container rule: no remux
            def fake_matching_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=False, forced=False)]
                return [_track("subtitle", "eng", default=True, forced=False)]

            with (
                mock.patch(
                    "shrinkray.engine.pipeline._stream_tracks", side_effect=fake_matching_tracks
                ),
                mock.patch("shrinkray.engine.pipeline.remux_subtitle_dispositions") as remux,
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNone(problem)
            remux.assert_not_called()

    def test_restore_logs_the_container_default_and_actual_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mp4"
            out = Path(tmp) / "out.mp4"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_matching_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=False, forced=False)]
                return [_track("subtitle", "eng", default=True, forced=False)]

            with (
                mock.patch(
                    "shrinkray.engine.pipeline._stream_tracks", side_effect=fake_matching_tracks
                ),
                mock.patch("shrinkray.engine.pipeline.log") as logged,
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNone(problem)
            messages = [str(call.args[0]) for call in logged.call_args_list]
            self.assertTrue(any("source had no default subtitle" in m for m in messages), messages)
            self.assertFalse(any("Restored" in m for m in messages), messages)

            def fake_mismatch_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=False, forced=False)]
                if file == out:
                    return [_track("subtitle", "eng", default=True, forced=True)]
                return [_track("subtitle", "eng", default=True, forced=False)]

            def fake_remux(input_file, output_file, wanted, cancel=None, stream_titles=None):
                output_file.write_bytes(b"fixed!!")

            with (
                mock.patch(
                    "shrinkray.engine.pipeline._stream_tracks", side_effect=fake_mismatch_tracks
                ),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions", side_effect=fake_remux
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
                mock.patch("shrinkray.engine.pipeline.log") as logged,
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNone(problem)
            messages = [str(call.args[0]) for call in logged.call_args_list]
            self.assertTrue(any("source had no default subtitle" in m for m in messages), messages)
            self.assertTrue(
                any("Restored subtitle flags from the source" in m for m in messages), messages
            )

    def test_restore_subtitle_flags_leaves_output_when_ffmpeg_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=True, forced=False)]
                return [_track("subtitle", "eng", default=False, forced=False)]

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions",
                    side_effect=RuntimeError("ffmpeg broke"),
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNotNone(problem)
            self.assertEqual(problem, "ffmpeg broke")
            self.assertEqual(out.read_bytes(), b"encoded")
            self.assertEqual(list(Path(tmp).glob(".shrinkray-flags-*")), [])

    def test_restore_subtitle_flags_removes_output_on_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=True, forced=False)]
                return [_track("subtitle", "eng", default=True, forced=True)]

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions",
                    side_effect=tools_process.Cancelled("cancelled"),
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
                self.assertRaises(tools_process.Cancelled),
            ):
                engine_pipeline.restore_subtitle_flags(src, out)
            self.assertFalse(out.exists())
            self.assertEqual(list(Path(tmp).glob(".shrinkray-flags-*")), [])

    def test_restore_subtitle_flags_skips_when_a_track_was_lost(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [
                        _track("subtitle", "eng", default=True, forced=False),
                        _track("subtitle", "ger", default=False, forced=False),
                    ]
                return [_track("subtitle", "eng", default=True, forced=True)]

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch("shrinkray.engine.pipeline.remux_subtitle_dispositions") as remux,
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNone(problem)
            remux.assert_not_called()
            self.assertEqual(out.read_bytes(), b"encoded")

    def test_restore_subtitle_flags_refuses_without_disk_space(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=True, forced=False)]
                return [_track("subtitle", "eng", default=True, forced=True)]

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch("shrinkray.engine.pipeline.remux_subtitle_dispositions") as remux,
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=1),
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNotNone(problem)
            self.assertIn("disk space", problem)
            self.assertIn("GB needed plus the", problem)
            self.assertIn("GB free-space reserve", problem)
            self.assertIn("GB free", problem)
            self.assertNotIn("bytes needed", problem)
            remux.assert_not_called()
            self.assertEqual(out.read_bytes(), b"encoded")

    def test_encode_restores_subtitle_flags_before_the_1to1_check(self):
        from shrinkray.engine.pipeline import encode_with_quality

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = root / "in.mkv"
            out_dir = root / "enc"
            out_dir.mkdir()
            out = out_dir / "in.mkv"
            src.write_bytes(b"x" * 64)
            order: list[str] = []
            restore_kwargs: dict = {}

            def fake_encode(input_file, output_file, command, progress=None, **kwargs):
                output_file.write_bytes(b"x" * 32)
                return engine_pipeline.EncodeResult(
                    input=input_file, output=output_file, success=True
                )

            def fake_restore(input_file, output_file, subtitle_languages=None, cancel=None):
                order.append("restore")
                restore_kwargs.update(
                    input_file=input_file,
                    output_file=output_file,
                    subtitle_languages=subtitle_languages,
                    cancel=cancel,
                )
                return None

            def fake_tracks(input_file, output_file, audio_languages=None, subtitle_languages=None):
                order.append("tracks")
                return True, ""

            with (
                mock.patch(
                    "shrinkray.engine.pipeline._source_snapshot",
                    return_value={
                        "width": 1920,
                        "height": 1080,
                        "codec": "h264",
                        "duration": 6000.0,
                        "bit_depth": 8,
                        "bitrate": None,
                    },
                ),
                mock.patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=6000.0),
                mock.patch.object(engine_pipeline, "source_codec", return_value="h264"),
                mock.patch.object(
                    engine_pipeline, "_probe_movie", return_value=(20, 96.0, [], None)
                ),
                mock.patch.object(engine_pipeline, "_encode_with_command", side_effect=fake_encode),
                mock.patch.object(engine_pipeline, "find_handbrake", return_value="hb"),
                mock.patch.object(
                    engine_pipeline, "check_disk_space", return_value=(True, "", None)
                ),
                mock.patch.object(engine_pipeline, "durations_match", return_value=True),
                mock.patch.object(
                    engine_pipeline, "restore_subtitle_flags", side_effect=fake_restore
                ),
                mock.patch.object(engine_pipeline, "tracks_survived", side_effect=fake_tracks),
                mock.patch.object(engine_pipeline, "_output_bitrate", return_value=None),
            ):
                result = encode_with_quality(src, out, target_vmaf=95.0, subtitle_languages=["eng"])
            self.assertTrue(result.success, result.error)
            self.assertIsNone(result.error)
            self.assertEqual(order, ["restore", "tracks"])
            self.assertEqual(restore_kwargs["input_file"], src)
            self.assertEqual(restore_kwargs["output_file"], out)
            self.assertEqual(restore_kwargs["subtitle_languages"], ["eng"])

    def test_encode_keeps_the_size_gate_after_restoring_flags(self):
        from shrinkray.engine.pipeline import encode_with_quality

        for encode_size, restore_called, restored_size in (
            (100, False, None),  # grown output is discarded before any remux
            (32, True, 100),  # a remux that makes the output grow is discarded too
        ):
            with (
                self.subTest(encode_size=encode_size, restored_size=restored_size),
                tempfile.TemporaryDirectory() as tmp,
            ):
                root = Path(tmp).resolve()
                src = root / "in.mkv"
                out_dir = root / "enc"
                out_dir.mkdir()
                out = out_dir / "in.mkv"
                src.write_bytes(b"x" * 64)

                def fake_encode(
                    input_file,
                    output_file,
                    command,
                    progress=None,
                    _encode_size=encode_size,
                    **kwargs,
                ):
                    output_file.write_bytes(b"x" * _encode_size)
                    return engine_pipeline.EncodeResult(
                        input=input_file, output=output_file, success=True
                    )

                def fake_restore(
                    input_file,
                    output_file,
                    subtitle_languages=None,
                    cancel=None,
                    _restored_size=restored_size,
                ):
                    if _restored_size is not None:
                        output_file.write_bytes(b"x" * _restored_size)
                    return None

                with (
                    mock.patch(
                        "shrinkray.engine.pipeline._source_snapshot",
                        return_value={
                            "width": 1920,
                            "height": 1080,
                            "codec": "h264",
                            "duration": 6000.0,
                            "bit_depth": 8,
                            "bitrate": None,
                        },
                    ),
                    mock.patch(
                        "shrinkray.tools.ffprobe.probe_duration_seconds", return_value=6000.0
                    ),
                    mock.patch.object(engine_pipeline, "source_codec", return_value="h264"),
                    mock.patch.object(
                        engine_pipeline, "_probe_movie", return_value=(20, 96.0, [], None)
                    ),
                    mock.patch.object(
                        engine_pipeline, "_encode_with_command", side_effect=fake_encode
                    ),
                    mock.patch.object(engine_pipeline, "find_handbrake", return_value="hb"),
                    mock.patch.object(
                        engine_pipeline, "check_disk_space", return_value=(True, "", None)
                    ),
                    mock.patch.object(engine_pipeline, "durations_match", return_value=True),
                    mock.patch.object(
                        engine_pipeline, "restore_subtitle_flags", side_effect=fake_restore
                    ) as restore,
                    mock.patch.object(engine_pipeline, "tracks_survived") as tracks,
                ):
                    result = encode_with_quality(src, out, target_vmaf=95.0)
                self.assertEqual(restore.called, restore_called)
                tracks.assert_not_called()
                self.assertFalse(result.success)
                self.assertEqual(result.skipped_reason, db.OUTPUT_NOT_SMALLER)
                self.assertFalse(out.exists())

    def test_tracks_survived_escapes_a_subtitle_language_tag(self):
        from shrinkray.engine.pipeline import tracks_survived

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mkv"
            out = Path(tmp) / "out.mkv"
            src.write_bytes(b"x")
            out.write_bytes(b"x")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "x\nFAKE LOG", default=True, forced=False)]
                return [_track("subtitle", "und", default=True, forced=True)]

            with mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks):
                ok, detail = tracks_survived(src, out)
        self.assertFalse(ok)
        self.assertIn("\\x0a", detail)
        self.assertNotIn("\n", detail)

    def test_a_restore_problem_rides_on_the_verification_finding(self):
        from shrinkray.engine.pipeline import encode_with_quality

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = root / "in.mkv"
            out_dir = root / "enc"
            out_dir.mkdir()
            out = out_dir / "in.mkv"
            src.write_bytes(b"x" * 64)

            def fake_encode(input_file, output_file, command, progress=None, **kwargs):
                output_file.write_bytes(b"x" * 32)
                return engine_pipeline.EncodeResult(
                    input=input_file, output=output_file, success=True
                )

            problem = (
                "not enough disk space: 0.0 GB needed plus the 1.0 GB free-space reserve, "
                "0.0 GB free"
            )
            with (
                mock.patch(
                    "shrinkray.engine.pipeline._source_snapshot",
                    return_value={
                        "width": 1920,
                        "height": 1080,
                        "codec": "h264",
                        "duration": 6000.0,
                        "bit_depth": 8,
                        "bitrate": None,
                    },
                ),
                mock.patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=6000.0),
                mock.patch.object(engine_pipeline, "source_codec", return_value="h264"),
                mock.patch.object(
                    engine_pipeline, "_probe_movie", return_value=(20, 96.0, [], None)
                ),
                mock.patch.object(engine_pipeline, "_encode_with_command", side_effect=fake_encode),
                mock.patch.object(engine_pipeline, "find_handbrake", return_value="hb"),
                mock.patch.object(
                    engine_pipeline, "check_disk_space", return_value=(True, "", None)
                ),
                mock.patch.object(engine_pipeline, "durations_match", return_value=True),
                mock.patch.object(engine_pipeline, "restore_subtitle_flags", return_value=problem),
                mock.patch.object(
                    engine_pipeline,
                    "tracks_survived",
                    return_value=(
                        False,
                        "output changed subtitle flags: track 1 (eng): forced 0->1",
                    ),
                ),
                mock.patch.object(engine_pipeline, "log_error") as log_error,
                mock.patch.object(engine_pipeline, "_output_bitrate", return_value=None),
            ):
                result = encode_with_quality(src, out, target_vmaf=95.0)
        self.assertTrue(result.success, result.error)
        self.assertIn("output changed subtitle flags", result.error)
        self.assertIn(f"(cause: {problem})", result.error)
        # the cause is logged once, on the finding, not again on a derived line
        self.assertEqual(log_error.call_count, 1)
        self.assertIn("(cause: ", str(log_error.call_args.args[0]))

    def test_restore_subtitle_flags_accepts_forced_tracks_in_a_mov_output(self):
        """A .mov output is the MP4 HandBrake 1.6-1.10 write for .mov (1.11's
        MOV muxer cannot carry AV1, #1005), so its forced flags are restored
        through the MP4 muxer rather than refused."""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mov"
            out = Path(tmp) / "out.mov"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [
                        _track("subtitle", "eng", default=True, forced=False),
                        _track("subtitle", "ger", default=False, forced=True),
                    ]
                if file == out:
                    return [
                        _track("subtitle", "eng", default=True, forced=True),
                        _track("subtitle", "ger", default=False, forced=False),
                    ]
                return [
                    _track("subtitle", "eng", default=True, forced=False),
                    _track("subtitle", "ger", default=False, forced=True),
                ]

            dispositions = []

            def fake_remux(input_file, output_file, wanted, cancel=None, stream_titles=None):
                dispositions.append(wanted)
                output_file.write_bytes(b"fixed!!")

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions", side_effect=fake_remux
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNone(problem)
            self.assertEqual(dispositions, [[(True, False), (False, True)]])
            self.assertEqual(out.read_bytes(), b"fixed!!")

    def test_restore_subtitle_flags_passes_output_stream_titles_to_remux(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mp4"
            out = Path(tmp) / "out.mp4"
            src.write_bytes(b"source")
            out.write_bytes(b"encoded")

            def fake_tracks(file: Path):
                if file == src:
                    return [_track("subtitle", "eng", default=True, forced=False)]
                if file == out:
                    return [
                        _track("audio", "eng", default=True, name="English audio"),
                        _track("audio", "ger", default=False, name="Mono"),
                        _track("subtitle", "eng", default=True, forced=True, name="English subs"),
                    ]
                return [_track("subtitle", "eng", default=True, forced=False)]

            seen_titles = []

            def fake_remux(input_file, output_file, wanted, cancel=None, stream_titles=None):
                seen_titles.append(stream_titles)
                output_file.write_bytes(b"fixed!!")

            with (
                mock.patch("shrinkray.engine.pipeline._stream_tracks", side_effect=fake_tracks),
                mock.patch(
                    "shrinkray.engine.pipeline.remux_subtitle_dispositions", side_effect=fake_remux
                ),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=10**12),
                mock.patch("shrinkray.engine.pipeline._stream_layout", return_value=_layout()),
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNone(problem)
            self.assertEqual(
                seen_titles,
                [
                    [
                        ("audio", 0, "English audio"),
                        ("audio", 1, "Mono"),
                        ("subtitle", 0, "English subs"),
                    ]
                ],
            )

    def test_encode_budgets_the_remux_copy_before_the_final_encode(self):
        from shrinkray.engine.pipeline import encode_with_quality

        def run(free: int):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                src = root / "in.mkv"
                out_dir = root / "enc"
                out_dir.mkdir()
                out = out_dir / "in.mkv"
                src.write_bytes(b"x" * 1000)
                encoded = []

                def fake_probe(input_file, *args, **kwargs):
                    estimated = kwargs.get("estimated_bytes_out")
                    if estimated is not None:
                        estimated.append(600)
                    return 20, 96.0, [], None

                def fake_encode(input_file, output_file, command, progress=None, **kwargs):
                    encoded.append(True)
                    output_file.write_bytes(b"x" * 32)
                    return engine_pipeline.EncodeResult(
                        input=input_file, output=output_file, success=True
                    )

                with (
                    mock.patch(
                        "shrinkray.engine.pipeline._source_snapshot",
                        return_value={
                            "width": 1920,
                            "height": 1080,
                            "codec": "h264",
                            "duration": 6000.0,
                            "bit_depth": 8,
                            "bitrate": None,
                        },
                    ),
                    mock.patch(
                        "shrinkray.tools.ffprobe.probe_duration_seconds", return_value=6000.0
                    ),
                    mock.patch.object(engine_pipeline, "source_codec", return_value="h264"),
                    mock.patch.object(engine_pipeline, "_probe_movie", side_effect=fake_probe),
                    mock.patch.object(
                        engine_pipeline, "_encode_with_command", side_effect=fake_encode
                    ),
                    mock.patch.object(engine_pipeline, "find_handbrake", return_value="hb"),
                    mock.patch.object(
                        engine_pipeline, "check_disk_space", return_value=(True, "", None)
                    ),
                    mock.patch.object(engine_pipeline, "disk_free_bytes", return_value=free),
                    mock.patch.object(engine_pipeline, "DISK_FREE_FLOOR_BYTES", 100),
                    mock.patch.object(
                        engine_pipeline,
                        "_stream_tracks",
                        return_value=[_track("subtitle", "eng", default=True, forced=False)],
                    ),
                    mock.patch.object(engine_pipeline, "durations_match", return_value=True),
                    mock.patch.object(engine_pipeline, "restore_subtitle_flags", return_value=None),
                    mock.patch.object(engine_pipeline, "tracks_survived", return_value=(True, "")),
                    mock.patch.object(engine_pipeline, "_output_bitrate", return_value=None),
                ):
                    result = encode_with_quality(src, out, target_vmaf=95.0)
                return result, encoded

        tight, encoded = run(1200)
        self.assertFalse(tight.success)
        self.assertEqual(encoded, [])
        self.assertIn("not enough disk space", tight.error)
        self.assertIn("subtitle flags", tight.error)
        self.assertEqual(tight.disk_free_bytes, 1200)
        self.assertEqual(tight.disk_needed_bytes, 1300)

        enough, encoded = run(1400)
        self.assertTrue(enough.success, enough.error)
        self.assertEqual(encoded, [True])


FFMPEG_FFPROBE_OK = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


@unittest.skipUnless(FFMPEG_FFPROBE_OK, "ffmpeg and ffprobe not on PATH")
class TestSubtitleFlagRemuxWithRealFfmpeg(unittest.TestCase):
    """The .mov/AV1 remux path and the MP4 metadata preservation, against real
    ffmpeg/ffprobe; skipped where the binaries or an AV1 encoder are absent."""

    def _encoders(self) -> str:
        ffmpeg = shutil.which("ffmpeg")
        assert ffmpeg is not None
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        return proc.stdout if proc.returncode == 0 else ""

    def _av1_args(self) -> list[str] | None:
        encoders = self._encoders()
        if "libsvtav1" in encoders:
            return ["-c:v", "libsvtav1", "-preset", "12", "-crf", "60"]
        if "libaom-av1" in encoders:
            return ["-c:v", "libaom-av1", "-cpu-used", "8", "-crf", "60", "-b:v", "0"]
        return None

    def test_restore_subtitle_flags_remuxes_a_low_rate_mp3_in_mp4(self):
        """HandBrake's MP4 muxer sets strict=experimental and passes low-rate
        MP3 through; the remux must set it too or ffmpeg refuses the output."""
        if "libmp3lame" not in self._encoders():
            self.skipTest("ffmpeg has no libmp3lame encoder")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srt = root / "sub.srt"
            srt.write_text("1\n00:00:00,000 --> 00:00:00,800\nHi\n", encoding="utf-8")

            def make(path: Path, disposition: str) -> None:
                subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-v",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        "color=c=black:s=160x120:d=1:r=5",
                        "-f",
                        "lavfi",
                        "-i",
                        "sine=frequency=440:duration=1",
                        "-i",
                        str(srt),
                        "-map",
                        "0:v",
                        "-map",
                        "1:a",
                        "-map",
                        "2:s",
                        "-c:v",
                        "mpeg4",
                        "-q:v",
                        "10",
                        "-c:a",
                        "libmp3lame",
                        "-ar",
                        "11025",
                        "-c:s",
                        "mov_text",
                        "-strict",
                        "-2",
                        "-disposition:s:0",
                        disposition,
                        "-f",
                        "mp4",
                        str(path),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=300,
                )

            src = root / "source.mp4"
            out = root / "encoded.mp4"
            make(src, "default")
            make(out, "default+forced")
            problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNone(problem)
            ok, detail = engine_pipeline.tracks_survived(src, out)
            self.assertTrue(ok, detail)

    def test_mp4_container_default_is_logged_not_refused(self):
        """The MP4 muxer enables the first subtitle track by itself; a source
        with no default subtitle keeps that container default, logged instead
        of refusing the film after a full encode."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srt = root / "sub.srt"
            srt.write_text("1\n00:00:00,000 --> 00:00:00,800\nHi\n", encoding="utf-8")
            src = root / "source.mkv"
            out = root / "encoded.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=160x120:d=1:r=5",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=1",
                    "-i",
                    str(srt),
                    "-map",
                    "0:v",
                    "-map",
                    "1:a",
                    "-map",
                    "2:s",
                    "-c:v",
                    "mpeg4",
                    "-q:v",
                    "10",
                    "-c:a",
                    "aac",
                    "-c:s",
                    "srt",
                    "-disposition:s:0",
                    "0",
                    "-f",
                    "matroska",
                    str(src),
                ],
                check=True,
                capture_output=True,
                timeout=300,
            )
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(src),
                    "-map",
                    "0:v",
                    "-map",
                    "0:a",
                    "-map",
                    "0:s",
                    "-c:v",
                    "copy",
                    "-c:a",
                    "copy",
                    "-c:s",
                    "mov_text",
                    "-disposition:s:0",
                    "forced",
                    "-f",
                    "mp4",
                    str(out),
                ],
                check=True,
                capture_output=True,
                timeout=300,
            )
            with (
                mock.patch.object(engine_pipeline, "disk_free_bytes", return_value=10**12),
                mock.patch.object(engine_pipeline, "log") as logged,
            ):
                problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNone(problem)
            messages = [str(call.args[0]) for call in logged.call_args_list]
            self.assertTrue(
                any("source had no default subtitle" in message for message in messages),
                messages,
            )
            ok, detail = engine_pipeline.tracks_survived(src, out)
            self.assertTrue(ok, detail)
            after = tools_ffprobe.run_ffprobe(out)
            sub = next(s for s in after["streams"] if s.get("codec_type") == "subtitle")
            self.assertEqual(
                (sub["disposition"]["default"], sub["disposition"]["forced"]),
                (1, 0),
            )

    def test_remux_keeps_long_chapters_in_mp4(self):
        """Without -movie_timescale 1000 the mov muxer derives a huge movie
        timescale from the audio/video timebases; a long chapter's duration
        overflows the 32-bit chapter sample and ffmpeg silently drops the
        chapter while exiting 0 (issue #889 review)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta = root / "chapters.txt"
            meta.write_text(
                ";FFMETADATA1\n"
                "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=600000\ntitle=First half\n"
                "[CHAPTER]\nTIMEBASE=1/1000\nSTART=600000\nEND=1200000\ntitle=Second half\n",
                encoding="utf-8",
            )
            src = root / "source.mp4"
            out = root / "remuxed.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=64x64:r=1/10:d=1200",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=44100:cl=mono",
                    "-i",
                    str(meta),
                    "-map",
                    "0:v",
                    "-map",
                    "1:a",
                    "-map_metadata",
                    "2",
                    "-map_chapters",
                    "2",
                    "-c:v",
                    "mpeg4",
                    "-q:v",
                    "10",
                    "-t",
                    "1200",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "16k",
                    "-movie_timescale",
                    "44100",
                    "-f",
                    "mp4",
                    str(src),
                ],
                check=True,
                capture_output=True,
                timeout=300,
            )
            before = tools_ffprobe.run_ffprobe(src)
            self.assertEqual(len(before.get("chapters", [])), 2)
            tools_vmaf.remux_subtitle_dispositions(src, out, [])
            after = tools_ffprobe.run_ffprobe(out)
            self.assertEqual(len(after.get("chapters", [])), 2)
            titles = [(c.get("tags") or {}).get("title") for c in after["chapters"]]
            self.assertEqual(titles, ["First half", "Second half"])

    def test_mov_av1_output_remuxes_through_mp4_and_keeps_flags_titles_and_brand(self):
        av1 = self._av1_args()
        if av1 is None:
            self.skipTest("ffmpeg has no AV1 encoder")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srt_en = root / "en.srt"
            srt_ger = root / "ger.srt"
            srt_en.write_text("1\n00:00:00,000 --> 00:00:00,800\nHello\n", encoding="utf-8")
            srt_ger.write_text("1\n00:00:00,000 --> 00:00:00,800\nHallo\n", encoding="utf-8")

            def make(path: Path, subtitle_flags: list[str]) -> None:
                command = [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=160x120:d=1:r=10",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=1",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=48000:cl=mono:d=1",
                    "-i",
                    str(srt_en),
                    "-i",
                    str(srt_ger),
                    "-map",
                    "0:v",
                    "-map",
                    "1:a",
                    "-map",
                    "2:a",
                    "-map",
                    "3:s",
                    "-map",
                    "4:s",
                    *av1,
                    "-c:a",
                    "aac",
                    "-c:s",
                    "mov_text",
                    "-metadata:s:a:0",
                    "title=English audio",
                    "-metadata:s:a:1",
                    "title=Mono",
                    "-metadata:s:s:0",
                    "title=English subs",
                    "-metadata:s:s:1",
                    "title=German subs",
                    "-t",
                    "1",
                    "-disposition:s:0",
                    subtitle_flags[0],
                    "-disposition:s:1",
                    subtitle_flags[1],
                    "-brand",
                    "mp42",
                    "-f",
                    "mp4",
                    str(path),
                ]
                subprocess.run(command, check=True, capture_output=True, timeout=300)

            src = root / "source.mov"
            out = root / "encoded.mov"
            make(src, ["default", "forced"])
            make(out, ["default+forced", "0"])
            before = tools_ffprobe.run_ffprobe(out)
            subs_before = [s for s in before["streams"] if s.get("codec_type") == "subtitle"]
            self.assertEqual(subs_before[0]["disposition"]["forced"], 1)
            self.assertEqual(subs_before[1]["disposition"]["forced"], 0)

            problem = engine_pipeline.restore_subtitle_flags(src, out)
            self.assertIsNone(problem)
            ok, detail = engine_pipeline.tracks_survived(src, out)
            self.assertTrue(ok, detail)
            after = tools_ffprobe.run_ffprobe(out)
            streams = after["streams"]
            video = next(s for s in streams if s.get("codec_type") == "video")
            self.assertEqual(video["codec_name"], "av1")
            subs = [s for s in streams if s.get("codec_type") == "subtitle"]
            self.assertEqual(
                (subs[0]["disposition"]["default"], subs[0]["disposition"]["forced"]),
                (1, 0),
            )
            self.assertEqual(
                (subs[1]["disposition"]["default"], subs[1]["disposition"]["forced"]),
                (0, 1),
            )
            audio_names = [
                (s.get("tags") or {}).get("name") for s in streams if s.get("codec_type") == "audio"
            ]
            self.assertEqual(audio_names, ["English audio", "Mono"])
            subtitle_names = [(s.get("tags") or {}).get("name") for s in subs]
            self.assertEqual(subtitle_names, ["English subs", "German subs"])
            self.assertEqual((after.get("format") or {}).get("tags", {}).get("major_brand"), "mp42")


if __name__ == "__main__":
    unittest.main()


class TestEncodeOutcomeLine(unittest.TestCase):
    """Issue #471: the transcript is silent from 'Chosen CRF n' until the
    encode ends; the outcome line names the file, the CRF and the output size."""

    def test_the_outcome_line_names_the_result(self) -> None:
        import tempfile
        from unittest.mock import patch

        from loguru import logger

        from shrinkray.engine import pipeline as engine_pipeline

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 64)
            out = Path(tmp) / "out.mkv"

            def fake_encode(input_file, output_file, command, progress=None, **kwargs):
                output_file.write_bytes(b"x" * 32)
                return engine_pipeline.EncodeResult(
                    input=input_file, output=output_file, success=True
                )

            captured: list[str] = []
            sink_id = logger.add(lambda message: captured.append(str(message)), level="INFO")
            try:
                with (
                    patch.object(
                        engine_pipeline,
                        "_source_snapshot",
                        return_value={
                            "width": 1920,
                            "height": 1080,
                            "codec": "h264",
                            "duration": 6000.0,
                            "bit_depth": 8,
                            "bitrate": None,
                        },
                    ),
                    patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=6000.0),
                    patch.object(engine_pipeline, "source_codec", return_value="h264"),
                    patch.object(
                        engine_pipeline, "_probe_movie", return_value=(20, 96.0, [], None)
                    ),
                    patch.object(engine_pipeline, "_encode_with_command", side_effect=fake_encode),
                    patch.object(engine_pipeline, "find_handbrake", return_value="hb"),
                ):
                    result = engine_pipeline.encode_with_quality(
                        src,
                        out,
                        target_vmaf=95.0,
                        encoder="svt_av1",
                    )
            finally:
                logger.remove(sink_id)
            self.assertTrue(result.success, result.error)
            text = "".join(captured)
            self.assertIn("Encode result for 'movie.mkv'", text, text)
            self.assertIn("CRF 20", text, text)
            self.assertIn("50% of source", text, text)
