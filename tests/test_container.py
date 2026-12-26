"""Tests for the container image's constraints (issue #34).

The image is a claim only if the things it must never bake in are excluded and
the CPU share it is given is the one it plans with. Both are checkable here
without building the image, which is what keeps them from rotting.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from shrinkray.tools import process as resources

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))

import console_banner  # noqa: E402 - tools/ is not a package; the path is set above
import healthcheck  # noqa: E402 - tools/ is not a package; the path is set above


class TestCpuCount(unittest.TestCase):
    """os.cpu_count() ignores a container's quota and CPU pinning; the helper must not."""

    def _cpu_count(self, machine: int, pinned: int | None, quota: int | None) -> int:
        """Returns cpu_count() for a stubbed machine, CPU pinning and cgroup quota."""
        with (
            mock.patch.object(os, "cpu_count", return_value=machine),
            mock.patch.object(resources, "_pinned_cpu_count", return_value=pinned),
            mock.patch.object(resources, "_cgroup_cpu_quota", return_value=quota),
        ):
            return resources.cpu_count()

    def test_a_container_quota_caps_the_worker_plan(self) -> None:
        """--cpus=2 on a 24-core host must plan 2 workers, not 24.

        Measured, not assumed: os.cpu_count() AND os.process_cpu_count() both
        report the host's 24 inside a 2-CPU container, so the quota has to come
        from the cgroup files.
        """
        self.assertEqual(self._cpu_count(machine=24, pinned=24, quota=2), 2)

    def test_the_quota_is_read_from_cpu_max(self) -> None:
        """cgroup v2 spells it '<quota> <period>'; 200000/100000 is 2 CPUs."""
        with mock.patch.object(Path, "read_text", return_value="200000 100000"):
            self.assertEqual(resources._cgroup_cpu_quota(), 2)

    def test_an_unlimited_quota_is_none(self) -> None:
        with mock.patch.object(Path, "read_text", return_value="max 100000"):
            self.assertEqual(resources._cgroup_cpu_quota(), None)

    def test_a_sub_cpu_quota_never_yields_zero(self) -> None:
        """--cpus=0.5 permits no whole CPU, and 0 workers would be worse."""
        with mock.patch.object(resources, "_cgroup_cpu_quota", return_value=0):
            self.assertEqual(resources.cpu_count(), 1)

    def test_an_unreadable_quota_falls_back_to_the_machine(self) -> None:
        self.assertEqual(self._cpu_count(machine=16, pinned=None, quota=None), 16)

    def test_pinning_and_quota_apply_together(self) -> None:
        """--cpuset-cpus and --cpus can both be set; the smaller one binds."""
        self.assertEqual(self._cpu_count(machine=24, pinned=4, quota=None), 4)
        self.assertEqual(self._cpu_count(machine=24, pinned=4, quota=8), 4)
        self.assertEqual(self._cpu_count(machine=24, pinned=4, quota=2), 2)

    @unittest.skipUnless(sys.platform == "linux", "CPU affinity is read on Linux only")
    def test_a_pinned_process_counts_only_its_cpus(self) -> None:
        """A process really pinned to one CPU (taskset, --cpuset-cpus) counts one."""
        script = (
            "import os\n"
            "from shrinkray.tools.process import cpu_count\n"
            "os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})\n"
            "os.cpu_count = lambda: 24\n"
            "print(cpu_count())\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=True
        )
        self.assertEqual(result.stdout.strip(), "1")

    def test_the_count_is_never_zero(self) -> None:
        """A zero would mean zero workers: a division by it or an empty pool."""
        self.assertEqual(self._cpu_count(machine=0, pinned=None, quota=None), 1)

    def test_the_engine_uses_the_helper_not_os_cpu_count(self) -> None:
        """Every planner must ask the helper, or a quota is silently ignored."""
        for name in ("engine/pipeline.py", "engine/watch.py", "engine/plan.py", "engine/scan.py"):
            source = (REPO / "src" / "shrinkray" / name).read_text()
            self.assertNotIn("os.cpu_count()", source, f"{name} bypasses resources.cpu_count()")


class TestDockerignore(unittest.TestCase):
    """The build context must never carry a secret or user state."""

    def _patterns(self) -> list[str]:
        text = (REPO / ".dockerignore").read_text()
        return [line.strip() for line in text.splitlines() if line.strip() and line[0] != "#"]

    def test_the_context_excludes_credentials(self) -> None:
        patterns = self._patterns()
        self.assertIn(".opencode/", patterns)
        self.assertIn("*.key", patterns)
        self.assertIn(".env", patterns)

    def test_the_context_excludes_the_database(self) -> None:
        patterns = self._patterns()
        self.assertIn("*.db", patterns)

    def test_the_context_excludes_the_environment_and_media(self) -> None:
        patterns = self._patterns()
        for expected in (".venv/", "node_modules/", "test_media/"):
            self.assertIn(expected, patterns)

    def test_no_secret_is_reachable_in_the_context(self) -> None:
        """The key the repo documents lives under a directory that is excluded."""
        patterns = self._patterns()
        excluded = {p.rstrip("/") for p in patterns if p.endswith("/")}
        self.assertIn(".opencode", excluded)

    def test_the_context_excludes_the_maintainers_personal_files(self) -> None:
        """Issue #332: ISSUES.md is a local work file (never committed), and the
        repo root collects scratch JSON (the preset experiment) plus the old
        scan output. A local 'docker build .' must not bake them into /app
        where any contributor's personal notes become part of an image layer.
        The tracked config files must survive: the image seeds from them.
        """
        patterns = self._patterns()
        for expected in ("ISSUES.md", "movies.txt", "/*.json"):
            self.assertIn(expected, patterns)
        # the negations keep the tracked configs in the context
        for kept in ("!config.json", "!container-config.json"):
            self.assertIn(kept, patterns)


class TestDockerfile(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (REPO / "Dockerfile").read_text()

    def test_both_targets_exist(self) -> None:
        self.assertIn("FROM runtime AS dev", self.text)
        self.assertIn("AS runtime", self.text)
        self.assertIn("AS toolchain", self.text)

    def test_the_toolchain_is_pinned_by_digest(self) -> None:
        """A distro package has no libvmaf; an unpinned build mixes scores."""
        self.assertIn("sha256sum -c -", self.text)
        self.assertIn("FFMPEG_SHA256", self.text)
        self.assertIn("HANDBRAKE_SHA256", self.text)

    def test_the_build_fails_when_libvmaf_is_missing(self) -> None:
        self.assertIn("filter=libvmaf", self.text)

    def test_every_command_runs_as_the_operators_user(self) -> None:
        """Issue #248: the container starts as root only to apply PUID/PGID.
        The entrypoint is the wrapper's setup name, and the wrapper is first on
        PATH, so the server, one-shot runs and `docker exec ... shrinkray` all
        drop to the operator's user."""
        runtime = self.text.split("FROM runtime AS dev")[0]
        self.assertIn('ENTRYPOINT ["shrinkray-entrypoint"]', runtime)
        self.assertIn("/app/tools/container-shrinkray.sh /usr/local/bin/shrinkray", runtime)
        self.assertIn("ln -s shrinkray /usr/local/bin/shrinkray-entrypoint", runtime)
        self.assertIn('PATH="/usr/local/bin:/app/.venv/bin:', runtime)
        # the defaults stay the build user, so an existing /data keeps working
        self.assertIn("PUID=${UID}", runtime)
        self.assertIn("PGID=${GID}", runtime)
        self.assertIn("UMASK=022", runtime)
        # an interactive console shell drops from root as well (sh and bash)
        self.assertIn("ENV=/app/tools/container-console.sh", runtime)
        self.assertIn(". /app/tools/container-console.sh' >> /etc/bash.bashrc", runtime)

    def test_the_entrypoint_passes_a_root(self) -> None:
        """`serve` refuses to start without --root (issue #771), so the
        container's default command passes one."""
        self.assertIn("--root", self.text)
        self.assertIn("/media", self.text)

    def test_the_healthcheck_uses_the_status_route(self) -> None:
        self.assertIn("tools/healthcheck.py", self.text)
        self.assertIn("/api/status", (REPO / "tools" / "healthcheck.py").read_text())

    def test_the_cli_is_the_entrypoint_and_serve_the_default_command(self) -> None:
        """The image runs either mode (issue #242): with no arguments the
        resident server starts, any arguments are one CLI command. A `serve`
        baked into ENTRYPOINT appended `encode ...` to the server's argv."""
        runtime = self.text.split("FROM runtime AS dev")[0]
        entrypoints = [ln for ln in runtime.splitlines() if ln.startswith("ENTRYPOINT ")]
        commands = [ln for ln in runtime.splitlines() if ln.startswith("CMD ")]
        self.assertEqual(len(entrypoints), 1)
        self.assertEqual(len(commands), 1)
        # the CLI, through the wrapper that applies PUID/PGID (issue #248)
        self.assertEqual(
            json.loads(entrypoints[0].removeprefix("ENTRYPOINT ")), ["shrinkray-entrypoint"]
        )
        command = json.loads(commands[0].removeprefix("CMD "))
        self.assertEqual(command[0], "serve")
        self.assertIn("--root", command)
        self.assertIn("/data/metadata.db", command)

    def test_the_scratch_dir_is_a_volume(self) -> None:
        """Probe scratch is sized to the film; the container layer is not."""
        self.assertIn("/tmp/shrinkray", self.text)  # noqa: S108 - asserting the Dockerfile text, not opening it


class TestContainerUserScripts(unittest.TestCase):
    """tools/container-shrinkray.sh and tools/container-console.sh (issue #248).

    What they do is verified against a built image by the release smoke test;
    here: they are valid POSIX sh, and the rules a stranger relies on are
    written into them."""

    SCRIPT = REPO / "tools" / "container-shrinkray.sh"
    CONSOLE = REPO / "tools" / "container-console.sh"

    @unittest.skipIf(shutil.which("sh") is None, "needs a POSIX sh")
    def test_the_scripts_are_valid_posix_sh(self) -> None:
        for script in (self.SCRIPT, self.CONSOLE):
            with self.subTest(script=script.name):
                result = subprocess.run(
                    ["sh", "-n", str(script)], capture_output=True, text=True, timeout=10
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_library_is_never_chowned(self) -> None:
        """A mounted /media is the operator's: only /data, the scratch folder
        and /output are claimed (while empty or the image's), and /media only
        when nothing is mounted there."""
        text = self.SCRIPT.read_text(encoding="utf-8")
        claimed = [
            line.split()[1] for line in text.splitlines() if line.strip().startswith("claim_dir /")
        ]
        self.assertEqual(claimed, ["/data", "/tmp/shrinkray", "/output"])  # noqa: S108 - script text, not a path we open
        self.assertNotIn("chown -R", text.replace("chown -R $PUID:$PGID <host folder>", ""))
        self.assertIn("if [ -d /media ] && ! mountpoint -q /media; then", text)

    def test_root_is_refused_and_the_drop_is_unconditional(self) -> None:
        text = self.SCRIPT.read_text(encoding="utf-8")
        self.assertIn('[ "$PUID" != 0 ] || fail', text)
        self.assertIn("exec setpriv --reuid=", text)
        self.assertIn("exec setpriv --reuid=", self.CONSOLE.read_text(encoding="utf-8"))


class TestHealthcheck(unittest.TestCase):
    """tools/healthcheck.py (issue #242): only the server has a status to
    check. A one-shot CLI container must not turn `unhealthy` for the hours an
    encode takes, and must never need a token it was not given."""

    def _cmdline(self, tmp: str, *argv: str) -> Path:
        path = Path(tmp) / "cmdline"
        path.write_bytes(b"\0".join(arg.encode() for arg in argv) + b"\0")
        return path

    def test_the_server_is_recognised(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for command in ("serve", "app"):
                with self.subTest(command=command):
                    cmdline = self._cmdline(
                        tmp, "/app/.venv/bin/python", "/app/.venv/bin/shrinkray", command, "--db"
                    )
                    self.assertTrue(healthcheck.runs_server(cmdline))

    def test_a_one_shot_command_is_healthy_without_a_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmdline = self._cmdline(
                tmp, "/app/.venv/bin/python", "/app/.venv/bin/shrinkray", "encode", "/media/x.mkv"
            )
            with mock.patch.object(healthcheck.urllib.request, "urlopen") as urlopen:
                self.assertEqual(healthcheck.main(cmdline), 0)
            urlopen.assert_not_called()

    def test_a_path_segment_named_app_is_not_the_server(self) -> None:
        """`/app/...` paths are whole argv elements, never the `app` alias."""
        with tempfile.TemporaryDirectory() as tmp:
            cmdline = self._cmdline(tmp, "/app/.venv/bin/shrinkray", "plan", "/media/app")
            self.assertFalse(healthcheck.runs_server(cmdline))

    def _status(self, status: int, payload: dict) -> mock.MagicMock:
        """Returns a urlopen stand-in answering one JSON status payload."""
        response = mock.MagicMock()
        response.status = status
        response.read.return_value = json.dumps(payload).encode("utf-8")
        response.__enter__.return_value = response
        return response

    def test_a_stopped_worker_is_unhealthy_even_when_the_route_answers(self) -> None:
        """Issue #773: the check reads the payload, not just the 200 - a
        worker that gave up keeps /api/status answering."""
        with tempfile.TemporaryDirectory() as tmp:
            cmdline = self._cmdline(tmp, "serve")
            payload = {"worker": "stopped", "worker_error": "gave up", "watcher": "running"}
            with mock.patch.object(
                healthcheck.urllib.request,
                "urlopen",
                return_value=self._status(200, payload),
            ):
                self.assertEqual(healthcheck.main(cmdline), 1)

    def test_a_stopped_watcher_is_unhealthy_even_when_the_route_answers(self) -> None:
        """Issue #773: a crashed watch loop keeps /api/status answering."""
        with tempfile.TemporaryDirectory() as tmp:
            cmdline = self._cmdline(tmp, "serve")
            payload = {"worker": "running", "watcher": "stopped"}
            with mock.patch.object(
                healthcheck.urllib.request,
                "urlopen",
                return_value=self._status(200, payload),
            ):
                self.assertEqual(healthcheck.main(cmdline), 1)

    def test_a_deliberate_pause_is_not_a_failure(self) -> None:
        """Issue #773: the pause flag holds new jobs back while both threads
        keep running - that is not an unhealthy instance."""
        with tempfile.TemporaryDirectory() as tmp:
            cmdline = self._cmdline(tmp, "serve")
            payload = {
                "worker": "running",
                "watcher": "running",
                "paused": "paused by the operator",
            }
            with mock.patch.object(
                healthcheck.urllib.request,
                "urlopen",
                return_value=self._status(200, payload),
            ):
                self.assertEqual(healthcheck.main(cmdline), 0)

    def test_the_boot_window_is_healthy(self) -> None:
        """Issue #773 after #774: while the boot's recovery walk runs, the
        worker and the watcher have not started yet and read stopped; the
        status says "starting", and a long walk must not turn the container
        unhealthy (an auto-restarter would kill it mid-walk)."""
        with tempfile.TemporaryDirectory() as tmp:
            cmdline = self._cmdline(tmp, "serve")
            for starting, expected in ((True, 0), (False, 1)):
                with self.subTest(starting=starting):
                    payload = {"worker": "stopped", "watcher": "stopped", "starting": starting}
                    with mock.patch.object(
                        healthcheck.urllib.request,
                        "urlopen",
                        return_value=self._status(200, payload),
                    ):
                        self.assertEqual(healthcheck.main(cmdline), expected)

    def test_running_threads_are_healthy(self) -> None:
        """Issue #773: the healthy payload passes unchanged."""
        with tempfile.TemporaryDirectory() as tmp:
            cmdline = self._cmdline(tmp, "serve")
            payload = {"worker": "running", "watcher": "running"}
            with mock.patch.object(
                healthcheck.urllib.request,
                "urlopen",
                return_value=self._status(200, payload),
            ):
                self.assertEqual(healthcheck.main(cmdline), 0)


class TestInstallPs1(unittest.TestCase):
    """install.ps1's final quick-start names only commands the CLI has
    (issue #322): a Windows user's first command after install must not be
    'No such command'. Same drift-guard shape as the banner test above."""

    def test_every_quick_start_command_exists(self) -> None:
        """The quick-start names only commands the CLI registers, and the two
        defects #322 found never return: the removed `scan` command and the
        hidden no-op `--quality` flag. The subset check is the real guard (the
        whole script is scanned); the assertNotIn lines pin the two named
        regressions for a reader, not for coverage - the pre-fix file fails
        this test through the subset check alone.
        """
        import re

        from typer.main import get_command

        from shrinkray.__main__ import app

        text = (REPO / "install.ps1").read_text(encoding="utf-8")
        self.assertNotIn("shrinkray scan", text)
        self.assertNotIn("--quality", text)
        commands = set(get_command(app).commands)  # type: ignore[attr-defined]
        named = set(re.findall(r"shrinkray ([a-z]+)", text))
        self.assertTrue(named)
        self.assertLessEqual(named, commands, f"the installer names {named - commands}")

    def test_a_failed_pull_is_reported_and_never_prints_success(self) -> None:
        """Issue #830: the installer swallowed `git pull --ff-only`'s exit code
        and always printed `updated to latest main`, so a dirty tracked file
        (for example a saved `config.json`) left a user on an old checkout while
        the installer reported success. The failure path must show git's output
        and the remedy, exit non-zero, and never print the success line."""
        import re

        text = (REPO / "install.ps1").read_text(encoding="utf-8")
        self.assertNotIn("git pull --ff-only 2>$null | Out-Null", text)
        matched = re.search(
            r"\$pullExit = \$LASTEXITCODE\n(?P<block>.*?)(?P<ok>Write-Ok \"updated to latest main\")",
            text,
            flags=re.S,
        )
        self.assertIsNotNone(matched, "install.ps1 has no checked pull before its success line")
        assert matched is not None
        self.assertIn("Get-Command git", text)
        self.assertIn("$gitExe = $gitCommand.Source", text)
        self.assertIn("& $gitExe pull --ff-only 2>&1", text)
        self.assertIn("& $gitExe clone $repoUrl $installDir 2>&1", text)
        self.assertGreaterEqual(text.count('$ErrorActionPreference = "Continue"'), 2)
        block = matched.group("block")
        self.assertIn("$pullExit -ne 0", block)
        self.assertIn("$pullOutput", block)
        self.assertIn("stash", block.lower())
        self.assertIn("pull --ff-only", block)
        failure = re.search(
            r"if \(\$pullExit -ne 0\) \{\n(?P<fail>.*?)\n    \}\n    Write-Ok \"updated to latest main\"",
            text,
            flags=re.S,
        )
        self.assertIsNotNone(
            failure, "exit 1 must sit inside the failure branch, before the success line"
        )
        assert failure is not None
        self.assertIn("exit 1", failure.group("fail"))
        self.assertIn("$pullOutput", failure.group("fail"))
        self.assertIn("$cloneExit = $LASTEXITCODE", text)
        self.assertIn("$cloneExit -ne 0", text)

    @unittest.skipIf(sys.platform == "win32", "POSIX shell stubs")
    @unittest.skipUnless(
        shutil.which("pwsh") and shutil.which("git") and shutil.which("sh"),
        "needs PowerShell, git and sh",
    )
    def test_the_installer_pull_and_clone_behavior_under_pwsh(self) -> None:
        """Issue #830: execute install.ps1 with fake tools around a real git
        repository. A failed pull over a dirty tracked config.json exits
        non-zero, shows git's real error output and the remedy and never prints
        the success line; a successful pull and clone whose git writes to
        stderr still succeed under Windows PowerShell 5.1's EAP rules (here
        PowerShell 7 on PATH; 5.1's redirect behavior is guarded by the
        Continue/normalize shape checked above)."""
        pwsh = shutil.which("pwsh")
        real_git = shutil.which("git")
        assert pwsh is not None and real_git is not None
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            home = root / "home"
            home.mkdir()
            install_dir = home / ".shrinkray"
            remote = root / "remote.git"
            work = root / "work"
            empty_config = root / "empty.gitconfig"
            empty_config.write_text("", encoding="utf-8")
            base_env = os.environ.copy()
            base_env.update(
                {
                    "HOME": str(home),
                    "XDG_CONFIG_HOME": str(home / ".config"),
                    "GIT_CONFIG_GLOBAL": str(empty_config),
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "LC_ALL": "C",
                    "LANG": "C",
                }
            )

            def git(*args: str, cwd: Path | None = None) -> None:
                subprocess.run(
                    [real_git, *args],
                    cwd=str(cwd) if cwd else str(root),
                    env=base_env,
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )

            def commit(message: str) -> None:
                git("-C", str(work), "add", "config.json")
                git(
                    "-C",
                    str(work),
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "-m",
                    message,
                )

            git("init", "--bare", "--initial-branch=main", str(remote))
            git("init", "--initial-branch=main", str(work))
            git("-C", str(work), "remote", "add", "origin", str(remote))
            (work / "config.json").write_text("{}\n", encoding="utf-8")
            commit("initial")
            git("-C", str(work), "push", "origin", "main")
            git("clone", str(remote), str(install_dir))
            (work / "config.json").write_text('{"changed": true}\n', encoding="utf-8")
            commit("change config")
            git("-C", str(work), "push", "origin", "main")
            (install_dir / "config.json").write_text('{"local": true}\n', encoding="utf-8")
            (install_dir / "ui" / "dist").mkdir(parents=True)
            (install_dir / "ui" / "dist" / "index.html").write_text("", encoding="utf-8")

            def fake(name: str, body: str) -> None:
                script = bin_dir / name
                script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
                script.chmod(0o755)

            fake("winget", "exit 0\n")
            fake("uv", "exit 0\n")
            fake("node", "exit 0\n")
            fake("npm", "exit 0\n")
            fake("ffmpeg", "echo ' cropdetect libvmaf '\n")
            fake("HandBrakeCLI", "echo 'HandBrake 1.7.0'\n")
            fake(
                "git",
                'if [ "$1" = "clone" ]; then\n'
                '  mkdir -p "$3/ui/dist" && : > "$3/ui/dist/index.html"\n'
                "  printf '%s\\n' \"$FAKE_GIT_CLONE_OUT\" >&2\n"
                '  exit "${FAKE_GIT_CLONE_EXIT:-0}"\n'
                "fi\n"
                'exec "$REAL_GIT" "$@"\n',
            )

            env = base_env.copy()
            env.update(
                {
                    "USERPROFILE": str(home),
                    "ProgramFiles": str(root / "pf"),
                    "LOCALAPPDATA": str(root / "lad"),
                    "REAL_GIT": real_git,
                    "PATH": str(bin_dir) + os.pathsep + env.get("PATH", ""),
                }
            )

            def run_installer() -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [pwsh, "-NoProfile", "-File", str(REPO / "install.ps1")],
                    cwd=str(root),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )

            # Failed pull with a dirty tracked config.json.
            failed = run_installer()
            output = failed.stdout + failed.stderr
            self.assertNotEqual(failed.returncode, 0, output)
            self.assertIn("git pull --ff-only failed (exit 1)", output)
            self.assertIn("config.json", output)
            self.assertIn("overwritten", output)
            self.assertIn("stash", output.lower())
            self.assertNotIn("updated to latest main", output)

            # Successful pull real git performs; the remote commit lands.
            git("-C", str(install_dir), "checkout", "--", "config.json")
            pulled = run_installer()
            output = pulled.stdout + pulled.stderr
            self.assertEqual(pulled.returncode, 0, output)
            self.assertIn("updated to latest main", output)
            self.assertNotIn("git pull --ff-only failed", output)
            self.assertEqual(
                (install_dir / "config.json").read_text(encoding="utf-8"),
                '{"changed": true}\n',
            )

            # Failed clone reports the failure and never prints the cloned line.
            shutil.rmtree(install_dir)
            env["FAKE_GIT_CLONE_EXIT"] = "1"
            env["FAKE_GIT_CLONE_OUT"] = "fatal: unable to access the remote"
            clone_failed = run_installer()
            output = clone_failed.stdout + clone_failed.stderr
            self.assertNotEqual(clone_failed.returncode, 0, output)
            self.assertIn("git clone failed (exit 1)", output)
            self.assertIn("fatal: unable to access the remote", output)
            self.assertNotRegex(output, r"(?m)^    cloned$")

            # Successful clone whose git writes to stderr.
            env["FAKE_GIT_CLONE_EXIT"] = "0"
            env["FAKE_GIT_CLONE_OUT"] = "Cloning into '.shrinkray'...\ndone."
            cloned = run_installer()
            output = cloned.stdout + cloned.stderr
            self.assertEqual(cloned.returncode, 0, output)
            self.assertRegex(output, r"(?m)^    cloned$")
            self.assertNotIn("git clone failed", output)


class TestDockerDocsDatabaseGuidance(unittest.TestCase):
    """docs/docker.md (issue #789): the container docs must name the
    instance-database resolution and no longer send the operator through
    --db for the commands that resolve it themselves."""

    def test_the_console_guidance_matches_the_resolution(self) -> None:
        text = (REPO / "docs" / "docker.md").read_text(encoding="utf-8")
        self.assertNotIn(
            "retained list --db",
            text,
            "doctor and retained resolve the instance database; the flag "
            "instruction is stale for them",
        )
        self.assertIn("instance's own database", text)
        self.assertIn("records nothing", text)


class TestConsoleBanner(unittest.TestCase):
    """tools/console_banner.py (issue #251): the console's printed manual must
    be true for the container it runs in, and name only real commands."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.env = mock.patch.dict(
            os.environ,
            {
                "SHRINKRAY_CONFIG": str(self.data / "config.json"),
                "SHRINKRAY_TOKEN_FILE": str(self.data / "token"),
            },
        )
        self.env.start()
        os.environ.pop("SHRINKRAY_TOKEN", None)

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def _cmdline(self, *argv: str) -> Path:
        path = self.data / "cmdline"
        path.write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        return path

    def _server(self) -> str:
        return console_banner.banner(self._cmdline("/app/.venv/bin/shrinkray", "serve"))

    def test_a_running_server_shows_the_dashboard_and_its_token(self) -> None:
        (self.data / "token").write_text("generated-token\n", encoding="utf-8")
        text = self._server()
        self.assertIn("the resident encoder is running", text)
        self.assertIn("token: generated-token", text)
        self.assertIn("shrinkray setup", text)
        self.assertNotIn("Paused now", text)

    def test_a_missing_token_is_said_not_hidden(self) -> None:
        self.assertIn("open to the network", self._server())

    def test_a_paused_server_says_how_to_resume(self) -> None:
        (self.data / "paused").touch()
        self.assertIn(f"resume in shrinkray setup (or rm {self.data / 'paused'})", self._server())

    def test_a_manual_encode_is_shown_as_the_reason_to_wait(self) -> None:
        from shrinkray.engine.pause import manual_encode

        with manual_encode(self.data):
            self.assertIn("a manual encode is running", self._server())

    def test_a_one_shot_container_does_not_claim_a_server(self) -> None:
        text = console_banner.banner(
            self._cmdline("/app/.venv/bin/shrinkray", "encode", "/media/x.mkv")
        )
        self.assertIn("not the resident server", text)
        self.assertNotIn("Dashboard", text)
        self.assertNotIn("Paused now", text)

    def test_every_named_command_exists(self) -> None:
        """A banner line naming a command the CLI lacks sends the operator
        nowhere; this fails the day the two drift apart."""
        import re

        from typer.main import get_command

        from shrinkray.__main__ import app

        commands = set(get_command(app).commands)  # type: ignore[attr-defined]
        named = set(re.findall(r"shrinkray ([a-z]+)", self._server()))
        self.assertTrue(named)
        self.assertLessEqual(named, commands, f"the banner names {named - commands}")


if __name__ == "__main__":
    unittest.main()
