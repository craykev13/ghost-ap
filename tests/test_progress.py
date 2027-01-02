#!/usr/bin/env python3
"""Progress lines: how they look, and above all that they can never hurt the work they
describe. These use a real pseudo-terminal, not a fake one.

    python3 -m unittest discover -s tests
"""
import importlib.util
import io
import logging
import os
import pathlib
import pty
import re
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


prog = _load("ghostap_progress_test", ROOT / "ghostap" / "progress.py")
ctl = _load("ghostap_controller_progress", ROOT / "ghostap" / "controller.py")
inst = _load("ghostap_installer_progress", ROOT / "ghostap" / "installer.py")
inst._controller = lambda: ctl


class SweepTests(unittest.TestCase):
    def test_one_capital_walks_through_the_letters(self):
        self.assertEqual([prog.sweep("go on", t) for t in range(5)],
                         ["Go on", "gO on", "go On", "go oN", "Go on"])

    def test_names_keep_their_own_capitals(self):
        self.assertEqual(prog.sweep("Up 'ZeroFi'", 1), "uP 'ZeroFi'")

    def test_nothing_to_capitalise(self):
        for text in ("", "123 ...", "ß"):
            self.assertEqual(prog.sweep(text, 3), text)


class Terminal(unittest.TestCase):
    def setUp(self):
        self.master, slave = pty.openpty()
        self.stream = os.fdopen(slave, "w")
        termios.tcsetwinsize(slave, (24, 60))
        self.ui = prog.Console(self.stream, env={"NO_COLOR": "1"})
        self.addCleanup(self._close)

    def _close(self):
        self.ui.close()
        self.stream.close()
        if self.master is not None:
            os.close(self.master)

    def output(self):
        os.set_blocking(self.master, False)
        out = b""
        try:
            while chunk := os.read(self.master, 65536):
                out += chunk
        except OSError:
            pass
        return out.decode()


class ConsoleTests(Terminal):
    def test_a_step_animates_then_leaves_one_finished_line(self):
        with self.ui.step("Doing it"):
            time.sleep(0.35)
        out = self.output()
        self.assertIn("[*] Doing it...", out)
        self.assertIn("[*] dOing it...", out)
        self.assertTrue(out.endswith("\r\x1b[K[+] Doing it... complete\r\n"), repr(out[-60:]))

    def test_results(self):
        with self.ui.step("Looking") as s:
            s.fail("none in range")
        with self.assertRaises(ValueError):
            with self.ui.step("Breaking"):
                raise ValueError("x")
        with self.assertRaises(KeyboardInterrupt):
            with self.ui.step("Stopping"):
                raise KeyboardInterrupt
        out = self.output()
        for want in ("[-] Looking... none in range", "[-] Breaking... failed",
                     "[-] Stopping... interrupted"):
            self.assertIn(want, out)

    def test_live_line_never_wraps_on_a_narrow_phone_terminal(self):
        termios.tcsetwinsize(self.stream.fileno(), (24, 34))
        with self.ui.step("Install the admin page service /etc/systemd/system/x.service"):
            time.sleep(0.25)
        frames = [f for f in re.split(r"\r\x1b\[K", self.output()) if f.startswith("[*]")]
        self.assertGreater(len(frames), 1)
        self.assertLess(max(map(len, frames)), 34)

    def test_control_characters_in_a_name_cannot_drive_the_terminal(self):
        with self.ui.step("Bringing up 'a\x1b[2Jb\n'"):
            pass
        self.assertNotIn("\x1b[2J", self.output())

    def test_no_threads_left_behind(self):
        before = threading.active_count()
        with self.ui.step("x"):
            self.assertEqual(threading.active_count(), before + 1)
        self.assertEqual(threading.active_count(), before)

    def test_the_shells_own_terminal_handle_stays_blocking(self):
        self.assertTrue(os.get_blocking(self.stream.fileno()))

    def test_terminal_disappearing_mid_step_is_harmless(self):
        """What a live test does to the SSH session watching it."""
        with self.ui.step("Bringing up the network"):
            os.close(self.master)
            self.master = None
            time.sleep(0.25)
        self.ui.line("+", "32", "still here")
        with self.ui.step("Another"):
            pass
        self.assertIsNone(self.ui.fd)

    def test_terminal_nobody_reads_never_stalls_the_work(self):
        t0 = time.monotonic()
        for _ in range(400):
            self.ui.line("*", "34", "x" * 200)
        self.assertEqual(self.ui.patience, 0, "the terminal never filled; test proves nothing")
        with self.ui.step("Bringing up the network"):
            time.sleep(0.25)
        self.assertLess(time.monotonic() - t0, 2.5)
        self.output()                               # someone reads again ...
        self.ui.line("+", "32", "back")
        self.assertIn("[+] back", self.output())    # ... and output resumes

    def test_signals_stay_held_back_during_cleanup_while_drawing(self):
        """The drawing thread must not receive a Ctrl-C the main thread is holding back."""
        got = []
        old = signal.signal(signal.SIGTERM, lambda *a: got.append(1))
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        # Step first, hold-back second: the thread can't have inherited the mask by luck.
        with self.ui.step("Cleaning up"):
            with ctl._signals_blocked():
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.3)
                during = list(got)
        self.assertEqual(during, [], "a held-back signal got through during cleanup")
        self.assertEqual(got, [1])

    def test_signal_mask_is_put_back(self):
        before = signal.pthread_sigmask(signal.SIG_BLOCK, [])
        with self.ui.step("x"):
            self.assertEqual(signal.pthread_sigmask(signal.SIG_BLOCK, []), before)


class LogHandlerTests(Terminal):
    def setUp(self):
        super().setUp()
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.NOTSET)     # other test files switch logging off
        self.log = logging.Logger("t")
        self.log.addHandler(prog.LogHandler(self.ui))

    def test_what_shows(self):
        self.log.info("$ nmcli device")
        self.log.info("between %s", "steps")
        with self.ui.step("Working"):
            self.log.info("routine detail")
            self.log.warning("odd")
            self.log.error("bad")
        out = self.output()
        self.assertNotIn("nmcli", out)
        self.assertNotIn("routine detail", out)
        for want in ("[*] between steps", "[!] odd", "[-] bad"):
            self.assertIn(want, out)


class WhenItIsUsedTests(unittest.TestCase):
    def test_only_a_capable_terminal(self):
        tty = mock.Mock(isatty=lambda: True)
        self.assertTrue(prog.wanted(tty, {"TERM": "xterm"}))
        self.assertFalse(prog.wanted(tty, {"TERM": "dumb"}))
        self.assertFalse(prog.wanted(tty, {}))
        self.assertFalse(prog.wanted(io.StringIO(), {"TERM": "xterm"}))

    def test_a_broken_or_missing_progress_module_changes_nothing(self):
        tty = mock.Mock(isatty=lambda: True)
        with mock.patch.object(ctl.importlib.util, "spec_from_file_location",
                               side_effect=OSError("gone")):
            self.assertIsNone(ctl._start_ui(tty))

    def run_status(self, *flags, tty):
        with tempfile.TemporaryDirectory() as d:
            conf = pathlib.Path(d) / "g.toml"
            conf.write_text(ctl.render_example_config())
            argv = [sys.executable, str(ROOT / "ghostap" / "controller.py"), "status",
                    "-c", str(conf), *flags]
            env = {**os.environ, "TERM": "xterm"}
            if not tty:
                return subprocess.run(argv, capture_output=True, text=True, env=env).stderr
            master, slave = pty.openpty()
            subprocess.run(argv, stdout=subprocess.DEVNULL, stderr=slave, env=env)
            os.set_blocking(master, False)
            try:
                out = os.read(master, 65536).decode()
            except OSError:
                out = ""
            os.close(slave)
            os.close(master)
            return out

    def test_redirected_output_is_the_plain_log(self):
        out = self.run_status(tty=False)
        self.assertIn("INFO $ systemctl", out)
        self.assertNotIn("\x1b", out)

    def test_terminal_hides_commands_and_verbose_brings_them_back(self):
        self.assertNotIn("systemctl is-active", self.run_status(tty=True))
        self.assertIn("INFO $ systemctl", self.run_status("--verbose", tty=True))

    def test_the_boot_and_background_commands_are_never_decorated(self):
        for cmd in ("event", "gui", "apply-request"):
            self.assertNotIn(cmd, ctl.WATCHED)


class WordmarkTests(Terminal):
    def test_fits_a_standard_terminal_and_is_plain_ascii(self):
        self.assertEqual(len(prog.WORDMARK), 6)
        self.assertLessEqual(prog.WORDMARK_WIDTH, 80)
        self.assertTrue("".join(prog.WORDMARK).isascii())

    def test_blue_starts_on_the_left_edge_of_the_a(self):
        for row in prog.wordmark(80).split("\n"):
            before, after = row.split("\x1b[94m")
            self.assertTrue(before.endswith(" "), row)
            self.assertTrue(after.startswith("/"), row)

    def test_color_never_changes_the_art(self):
        plain = re.sub(r"\x1b\[\d+m", "", prog.wordmark(80))
        self.assertEqual(plain, "\n".join(prog.WORDMARK))
        self.assertEqual(prog.wordmark(80, color=False), plain)

    def test_a_narrow_terminal_gets_the_name(self):
        self.assertEqual(prog.wordmark(prog.WORDMARK_WIDTH - 1, color=False), "GhostAP")
        self.assertEqual(prog.wordmark(40), "Ghost\x1b[94mAP\x1b[0m")
        self.ui.banner()        # this terminal is 60 columns wide
        self.assertEqual(self.output().split(), ["GhostAP"])

    def ghostap(self, *args, tty=True):
        argv = [sys.executable, str(ROOT / "ghostap" / "controller.py"), *args]
        env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "COLUMNS")}
        env["TERM"] = "xterm"
        if not tty:
            r = subprocess.run(argv, capture_output=True, text=True, env=env)
            return r.returncode, r.stdout + r.stderr
        master, slave = pty.openpty()
        termios.tcsetwinsize(slave, (50, 80))
        code = subprocess.run(argv, stdout=slave, stderr=slave, env=env).returncode
        os.set_blocking(master, False)
        out = os.read(master, 65536).decode().replace("\r\n", "\n")
        os.close(slave)
        os.close(master)
        return code, out

    def test_it_sits_above_the_command_list_and_the_full_help(self):
        for args, want, below in (((), 2, ctl.render_guide(80)), (("--help",), 0, "usage: ghostap")):
            code, out = self.ghostap(*args)
            self.assertEqual(code, want)
            self.assertIn(prog.wordmark(80), out)
            self.assertLess(out.index("@@@@"), out.index(below))

    def test_the_command_list_is_real_commands_and_fits(self):
        names = [name for _, rows in ctl.GUIDE for name, _ in rows]
        self.assertLessEqual(set(names), set(ctl.COMMANDS))
        for internal in ("event", "failover", "apply-request"):
            self.assertNotIn(internal, names)
        for columns in (40, 60, 80):
            self.assertLessEqual(max(map(len, ctl.render_guide(columns).split("\n"))), columns)

    def test_commands_listed_as_not_needing_sudo_really_only_look(self):
        for name, _ in ctl.GUIDE[0][1]:
            self.assertIn(name, ctl.READ_ONLY)

    def test_scripts_see_no_difference(self):
        code, out = self.ghostap(tty=False)
        self.assertEqual(code, 2)
        self.assertIn("required: command", out)
        self.assertNotIn("@@", out)
        self.assertNotIn("@@", self.ghostap("--help", tty=False)[1])

    def test_everyday_commands_stay_quiet(self):
        self.assertNotIn("@@", self.ghostap("example-config")[1])


class InstallerTests(Terminal):
    def install(self, runner, steps):
        with tempfile.TemporaryDirectory() as d:
            inst.apply_plan(inst.Host(d, runner), inst.Plan(steps=steps), inst.Choices(),
                            progress=self.ui.step)
        return self.output()

    def test_each_step_reports_how_it_went(self):
        S = inst.Step
        out = self.install(lambda cmd, env=None: (1, "no") if "bad" in cmd else (0, ""), [
            S("file", "/etc/a", "Write a", data=b"a"),
            S("file", "/etc/b", "Write b", status="same"),
            S("cmd", "x", "Try x", cmd=("bad",), check=False)])
        for want in ("[+] Write a... complete", "[+] Write b... already in place",
                     "[-] Try x... returned 1, continuing without it"):
            self.assertIn(want, out)

    def test_a_failing_step_is_marked_and_still_stops_the_install(self):
        with self.assertRaises(inst.InstallError):
            self.install(lambda cmd, env=None: (1, "no"),
                         [inst.Step("cmd", "x", "Try x", cmd=("bad",))])
        self.assertIn("[-] Try x... failed", self.output())


if __name__ == "__main__":
    unittest.main()
