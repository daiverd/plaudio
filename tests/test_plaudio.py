"""Run with:  uv run python -m unittest discover tests

The end-to-end tests run plaudio in a pretend terminal against a pretend server
(tests/fakes.py). mpv plays silent files with no audio output, so nothing is heard.
"""

import fcntl
import json
import os
import pty
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import fakes  # noqa: E402
import plaudio  # noqa: E402

KEYS = {"PAGEDOWN": "\x1b[6~", "PAGEUP": "\x1b[5~", "HOME": "\x1b[H", "END": "\x1b[F",
        "UP": "\x1b[A", "ESC": "\x1b", "ENTER": "\r", "BACKSPACE": "\x7f"}


class Helpers(unittest.TestCase):
    def test_clean(self):
        self.assertEqual(plaudio.clean("\x1b[31mRed\x1b[0m Alert\nFake line"), "[31mRed [0m Alert Fake line")
        self.assertEqual(plaudio.clean("Evil‮Author​"), "EvilAuthor")
        self.assertEqual(plaudio.clean(None), "")

    def test_say_keeps_layout_but_drops_escapes(self):
        self.assertEqual(plaudio._printable("  space   \x1b[2Jpause"), "  space   [2Jpause")

    def test_title_sort_ignores_the_and_a(self):
        books = plaudio.sort_books(fakes.library(), "t", False)
        titles = [b["media"]["metadata"]["title"] for b in books[:5]]
        self.assertEqual(titles[:2], ["\x1b[31mRed\x1b[0m Alert\nFake line", "Eric"])
        order = [b["id"] for b in books]
        self.assertLess(order.index("book3"), order.index("book1"))   # Guards before Odessa
        self.assertLess(order.index("book1"), order.index("book2"))   # Odessa before Tale

    def test_author_sort_uses_surname_then_series_number(self):
        lib = fakes.library() + [fakes.book(99, "Thud!", "Terry Pratchett", "Pratchett, Terry", "Discworld #34"),
                                 fakes.book(98, "Mort", "Terry Pratchett", "Pratchett, Terry", "Discworld #4")]
        ids = [b["id"] for b in plaudio.sort_books(lib, "a", False)]
        pratchett = [i for i in ids if i in ("book98", "book3", "book4", "book99")]
        self.assertEqual(pratchett, ["book98", "book3", "book4", "book99"])   # 4, 8, 9, 34
        self.assertLess(ids.index("book2"), ids.index("book1"))   # Dickens before Forsyth

    def test_date_sort(self):
        ids = [b["id"] for b in plaudio.sort_books(fakes.library(), "d", True)]
        self.assertEqual(ids[0], "book25")
        self.assertEqual(ids[-1], "book4")

    def test_recently_played_sort(self):
        progress = {"book2": {"lastUpdate": 50, "currentTime": 9}, "book4": {"lastUpdate": 90, "isFinished": True},
                    "book6": {"lastUpdate": 99, "currentTime": 0}}   # opened but never listened to
        ids = [b["id"] for b in plaudio.sort_books(fakes.library(), "c", True, progress)]
        self.assertEqual(ids, ["book4", "book2"])
        ids = [b["id"] for b in plaudio.sort_books(fakes.library(), "c", False, progress)]
        self.assertEqual(ids, ["book2", "book4"])

    def test_series_prefix(self):
        prefix = lambda name: plaudio.series_prefix({"seriesName": name})
        self.assertEqual(prefix("Dirk Pitt #10"), "Dirk Pitt, 10 ")
        self.assertEqual(prefix("Sword of Truth #12, Richard and Kahlan #1"), "Sword of Truth, 12 ")
        self.assertEqual(prefix("Discworld #1.5"), "Discworld, 1.5 ")
        self.assertEqual(prefix("Deep Space Nine"), "Deep Space Nine, ")
        self.assertEqual(prefix("Cookson Catherine, Stories from the Fifteen Streets"),
                         "Cookson Catherine, Stories from the Fifteen Streets, ")
        self.assertEqual(prefix(""), "")

    def test_status(self):
        progress = {"a": {"currentTime": 5, "progress": 0.001}, "b": {"isFinished": True}, "c": {"currentTime": 9, "progress": 0.236}}
        self.assertEqual(plaudio.status({"id": "a"}, progress), "under 1%")
        self.assertEqual(plaudio.status({"id": "b"}, progress), "Finished")
        self.assertEqual(plaudio.status({"id": "c"}, progress), "23%")
        self.assertEqual(plaudio.status({"id": "z"}, progress), "Unread")


class Terminal:
    """plaudio running in a pretend terminal: send keys, wait for lines."""

    def __init__(self, args, env):
        self.master, slave = pty.openpty()
        self.slave = slave
        self.proc = subprocess.Popen([sys.executable, "-c", "import plaudio; plaudio.main()", *args],
                                     stdin=slave, stdout=slave, stderr=slave, env=env,
                                     preexec_fn=self._own_terminal)
        self.out = ""
        self.everything = ""   # all output, for checking nothing went wrong along the way
        self.lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

    @staticmethod
    def _own_terminal():   # like a real terminal: Ctrl-C and Ctrl-Z send signals
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    def _read(self):
        while True:
            try:
                data = os.read(self.master, 4096)
            except OSError:
                return
            if not data:
                return
            with self.lock:
                self.out += data.decode(errors="replace")
                self.everything += data.decode(errors="replace")

    def expect(self, text, timeout=10):
        """Wait for text to appear after the last match; return what came before it."""
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                i = self.out.find(text)
                if i >= 0:
                    seen, self.out = self.out[:i], self.out[i + len(text):]
                    return seen
            time.sleep(0.05)
        raise AssertionError(f"Never saw {text!r}. Output was:\n{self.out}")

    def send(self, *keys):
        for k in keys:
            os.write(self.master, KEYS.get(k, k).encode())
            time.sleep(0.15)

    def echo_on(self):
        return bool(termios.tcgetattr(self.slave)[3] & termios.ECHO)

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        os.close(self.master)
        os.close(self.slave)


@unittest.skipUnless(shutil.which("mpv"), "needs mpv")
class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.abs = fakes.FakeABS(self.tmp)
        quiet = os.path.join(self.tmp, "quiet-mpv")
        with open(quiet, "w") as f:
            f.write(f"#!/bin/sh\nexec {shutil.which('mpv')} --ao=null \"$@\"\n")
        os.chmod(quiet, 0o755)
        os.makedirs(os.path.join(self.tmp, "plaudio"))
        self.config = os.path.join(self.tmp, "plaudio", "config.json")
        with open(self.config, "w") as f:
            json.dump({"server": self.abs.url, "refresh_token": "r", "device_id": "test", "path_map": {},
                       "mpv_path": quiet, "shelf_sort": "t", "shelf_reverse": False}, f)
        self.env = {**os.environ, "XDG_CONFIG_HOME": self.tmp}
        self.terms = []

    def tearDown(self):
        for t in self.terms:
            self.assertNotIn("Traceback", t.everything)
            t.close()
        self.abs.stop()
        shutil.rmtree(self.tmp)

    def run_plaudio(self, *args):
        t = Terminal(args, self.env)
        self.terms.append(t)
        return t

    def test_paging(self):
        t = self.run_plaudio("shelf")
        t.expect("Bookshelf, 25 books, sorted by title, A to Z. Page 1 of 3.")
        page1 = t.expect("10. ")
        self.assertIn("1. [31mRed [0m Alert Fake line by EvilAuthor, Unread", page1)
        self.assertIn("2. Discworld, 9 Eric by Terry Pratchett, Finished", page1)
        t.send("n")
        t.expect("Page 2 of 3.")
        t.send("PAGEDOWN")
        t.expect("Page 3 of 3.")
        t.expect("25. ")
        t.send("n")
        t.expect("Last page.")
        t.send("HOME")
        t.expect("Page 1 of 3.")
        t.send("p")
        t.expect("First page.")
        t.send("END")
        t.expect("Page 3 of 3.")
        t.send("PAGEUP")
        t.expect("Page 2 of 3.")
        t.send("q")
        self.assertEqual(t.proc.wait(5), 0)
        self.assertTrue(t.echo_on())

    def test_sorting_is_announced_and_remembered(self):
        t = self.run_plaudio("shelf")
        t.expect("Page 1 of 3.")
        t.send("a")
        t.expect("Bookshelf, 25 books, sorted by author, A to Z. Page 1 of 3.")
        self.assertIn("2. A Tale of Two Cities by Charles Dickens, 23%", t.expect("10. "))
        t.send("a")
        t.expect("Bookshelf, 25 books, sorted by author, Z to A.")
        t.send("d")
        t.expect("Bookshelf, 25 books, sorted by date added, newest first.")
        self.assertIn("1. Filler 25", t.expect("2. "))
        t.send("q")
        t.proc.wait(5)
        with open(self.config) as f:
            cfg = json.load(f)
        self.assertEqual((cfg["shelf_sort"], cfg["shelf_reverse"]), ("d", True))
        t = self.run_plaudio("all")
        t.expect("sorted by date added, newest first.")

    def use_default_sort(self):
        with open(self.config) as f:
            cfg = json.load(f)
        del cfg["shelf_sort"], cfg["shelf_reverse"]
        with open(self.config, "w") as f:
            json.dump(cfg, f)

    def test_plain_plaudio_opens_recently_played(self):
        self.use_default_sort()
        t = self.run_plaudio()
        t.expect("Recently played, 2 books, most recent first. Page 1 of 1.")
        page = t.expect("2. Discworld, 9 Eric")
        self.assertIn("1. A Tale of Two Cities by Charles Dickens, 23%", page)
        t.send("t")
        t.expect("Bookshelf, 25 books, sorted by title, A to Z. Page 1 of 3.")
        t.send("1", "0", "ENTER")
        t.expect("Playing Filler 13.")
        t.send("UP")
        t.expect("Forward 5 minutes.")
        t.send("q")
        t.expect("sorted by title")
        t.send("c")
        t.expect("Recently played, 3 books, most recent first. Page 1 of 1.")
        self.assertIn("1. Filler 13 by Nobody, 50%", t.expect("3. "))   # just played: now first
        t.send("c")
        t.expect("Recently played, 3 books, least recent first.")
        t.send("q")
        self.assertEqual(t.proc.wait(5), 0)

    def test_nothing_played_yet(self):
        self.use_default_sort()
        self.abs.progress.clear()
        t = self.run_plaudio()
        t.expect("Nothing played yet. Press t, a or d to see every book.")
        t.send("1", "ENTER")
        t.expect("There are no books on this list.")
        t.send("d")
        t.expect("Bookshelf, 25 books, sorted by date added, newest first. Page 1 of 3.")
        t.send("q")
        self.assertEqual(t.proc.wait(5), 0)

    def test_typing_a_number(self):
        t = self.run_plaudio("shelf")
        t.expect("Page 1 of 3.")
        t.send("2", "5", "BACKSPACE", "ESC")
        t.expect("Cancelled.")
        t.send("9", "9", "ENTER")
        t.expect("There is no book 99. The books are numbered 1 to 25.")
        t.send("q")
        self.assertEqual(t.proc.wait(5), 0)

    def test_play_from_shelf_and_come_back(self):
        t = self.run_plaudio("shelf")
        t.expect("Page 1 of 3.")
        t.send("1", "ENTER")
        t.expect("Playing [31mRed [0m Alert Fake line.")
        t.send("UP")
        t.expect("Forward 5 minutes.")
        t.send("q")
        t.expect("Saved at 5 minutes")
        t.expect("Bookshelf, 25 books")
        time.sleep(1.5)   # long enough for the ticker to wake once more
        self.assertIn("1. [31mRed [0m Alert Fake line by EvilAuthor, 50%", t.expect("10. "))   # read fresh
        self.assertEqual(self.abs.closed, ["book5"])
        t.send("q")
        self.assertEqual(t.proc.wait(5), 0)
        self.assertTrue(t.echo_on())
        self.assertNotIn("Traceback", t.everything)

    def test_streaming(self):
        self.abs.stream = True
        t = self.run_plaudio("shelf")
        t.expect("Page 1 of 3.")
        t.send("1", "ENTER")
        t.expect("Playing [31mRed [0m Alert Fake line.")
        t.send("UP")
        t.expect("Forward 5 minutes.")
        t.send("q")
        t.expect("Saved at 5 minutes")
        t.send("q")
        self.assertEqual(t.proc.wait(5), 0)

    def test_server_cannot_send_the_book(self):
        self.abs.stream = True
        self.abs.missing = {0, 1, 2}
        t = self.run_plaudio("shelf")
        t.expect("Page 1 of 3.")
        t.send("1", "ENTER")
        t.expect(f"Could not play [31mRed [0m Alert Fake line. The server answered 404 Not Found for "
                 f"{self.abs.url}/api/items/book5/file/0")
        t.expect("Bookshelf, 25 books")
        self.assertEqual(self.abs.closed, ["book5"])
        self.assertEqual(self.abs.progress["book5"]["currentTime"], 0)
        t.send("q")
        self.assertEqual(t.proc.wait(5), 0)

    def test_server_cannot_send_the_next_track(self):
        self.abs.stream = True
        self.abs.missing = {1}
        self.abs.progress["book5"] = {"libraryItemId": "book5", "currentTime": fakes.TRACK_SECONDS - 1}
        t = self.run_plaudio("shelf")
        t.expect("Page 1 of 3.")
        t.send("1", "ENTER")
        t.expect("Playing")
        t.expect(f"Could not play track 2 of 3. mpv said: loading failed, for "
                 f"{self.abs.url}/api/items/book5/file/1", timeout=15)
        t.expect("Saved at")
        t.expect("Bookshelf, 25 books")
        t.send("q")
        self.assertEqual(t.proc.wait(5), 0)

    def test_no_escape_codes_reach_the_terminal(self):
        t = self.run_plaudio("shelf")
        t.expect("Page 1 of 3.")
        t.send("q")
        t.proc.wait(5)
        time.sleep(0.2)
        self.assertNotIn("\x1b", t.out)
        self.assertNotIn("‮", t.out)

    def test_ctrl_c(self):
        t = self.run_plaudio("shelf")
        t.expect("Page 1 of 3.")
        t.send("\x03")
        t.expect("Interrupted.")
        t.proc.wait(5)
        self.assertTrue(t.echo_on())

    def test_ctrl_z_gives_the_terminal_back(self):
        t = self.run_plaudio("shelf")
        t.expect("Page 1 of 3.")
        self.assertFalse(t.echo_on())
        t.send("\x1a")
        time.sleep(0.5)
        self.assertTrue(t.echo_on())
        os.killpg(t.proc.pid, signal.SIGCONT)   # what fg does
        time.sleep(0.5)
        self.assertFalse(t.echo_on())
        t.send("n")
        t.expect("Page 2 of 3.")
        t.send("q")
        self.assertEqual(t.proc.wait(5), 0)

    def test_killed_while_playing_still_saves(self):
        t = self.run_plaudio("shelf")
        t.expect("Page 1 of 3.")
        t.send("1", "ENTER")
        t.expect("Playing")
        time.sleep(0.5)
        self.assertFalse(t.echo_on())
        t.proc.send_signal(signal.SIGTERM)
        t.expect("Saved at")
        t.proc.wait(5)
        self.assertEqual(self.abs.closed, ["book5"])
        self.assertTrue(t.echo_on())
        for _ in range(20):
            out = subprocess.run(["pgrep", "-af", f"^{shutil.which('mpv')} --ao=null"], capture_output=True, text=True).stdout
            if not out:
                break
            time.sleep(0.25)
        self.assertEqual(out, "", "mpv still running")

    def test_closed_input(self):
        p = subprocess.run([sys.executable, "-c", "import plaudio; plaudio.main()", "shelf"], env=self.env,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0)
        self.assertIn("Page 1 of 3.", p.stdout)


if __name__ == "__main__":
    unittest.main()
