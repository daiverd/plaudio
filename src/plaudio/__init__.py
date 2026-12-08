"""plaudio: a plain, screen-reader friendly Audiobookshelf player for the terminal.

No full-screen UI: it prints one line per event and never redraws.
Audio is played by the mpv program, controlled over its JSON IPC socket.
Listening position is synced to Audiobookshelf like the official apps do.
"""

import atexit
import getpass
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import termios
import threading
import time
import tty
import unicodedata
import urllib.error
import urllib.request
import uuid

CONFIG_PATH = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "plaudio", "config.json")
SYNC_EVERY = 15  # seconds
PAGE = 10        # books per page on the bookshelf

HELP = """Keys:
  space        pause or resume
  left, right  back or forward 30 seconds
  down, up     back or forward 5 minutes
  p, n         previous or next chapter
  t            tell me where I am
  b            add a bookmark here
  l            list bookmarks, then jump to or delete one
  [ ]          slower or faster
  - +          volume down or up
  s            sleep timer: 15, 30, 60 minutes, end of chapter, off
  h            this help
  q            save position and stop playing"""

SHELF_HELP = """Bookshelf keys:
  c                    only the books you have played, most recent first
  a, t, d              sort by author, title or date added; press again to reverse
  n or Page Down       next page
  p or Page Up         previous page
  Home, End            first or last page
  a number, then Enter play that book; Escape cancels the number
  h                    this help
  q                    quit"""


# ---------- small helpers ----------

def say(*parts):
    text = " ".join(str(p) for p in parts)
    print("\n".join(_printable(line) for line in text.split("\n")), flush=True)


def _printable(line):
    """Drop control and invisible formatting characters, so nothing can send escape codes to the terminal."""
    return "".join(ch for ch in line if unicodedata.category(ch) not in ("Cc", "Cf"))


def clean(text):
    """Text from the server, made safe to print as part of one line.

    Titles come from tags, Audible and Google. Escape codes could change the terminal,
    bidi overrides could make a line read as something else, zero-width characters hide,
    and a newline would start a fake line in a numbered list.
    """
    text = "".join(" " if unicodedata.category(ch) in ("Cc", "Zl", "Zp") else ch
                   for ch in str(text or "") if unicodedata.category(ch) != "Cf")
    return " ".join(text.split())


def spoken(seconds):
    """2 hours 5 minutes, or 4 minutes 10 seconds; easier to listen to than 02:05:00."""
    s = int(max(seconds, 0))
    h, m, s = s // 3600, s % 3600 // 60, s % 60
    unit = lambda n, w: f"{n} {w}{'' if n == 1 else 's'}"
    if h:
        return unit(h, "hour") + (f" {unit(m, 'minute')}" if m else "")
    if m:
        return unit(m, "minute") + (f" {unit(s, 'second')}" if s else "")
    return unit(s, "second")


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f, indent=2)


# ---------- the terminal ----------
# Single-key mode: each key press arrives at once, without Enter and without echo.
# Ctrl-Z, a closed terminal and kill all give the terminal back in normal line mode.

_term = {"saved": None, "keys": False, "resume_keys": False}

KEY_NAMES = {b"[A": "UP", b"[B": "DOWN", b"[C": "RIGHT", b"[D": "LEFT",
             b"OA": "UP", b"OB": "DOWN", b"OC": "RIGHT", b"OD": "LEFT",
             b"[5~": "PAGEUP", b"[6~": "PAGEDOWN",
             b"[H": "HOME", b"OH": "HOME", b"[1~": "HOME", b"[7~": "HOME",
             b"[F": "END", b"OF": "END", b"[4~": "END", b"[8~": "END"}


def keys_mode():
    if not sys.stdin.isatty():
        return
    fd = sys.stdin.fileno()
    if _term["saved"] is None:
        _term["saved"] = termios.tcgetattr(fd)
        atexit.register(line_mode)
        signal.signal(signal.SIGTSTP, _on_stop)
        signal.signal(signal.SIGCONT, _on_continue)
        signal.signal(signal.SIGTERM, _on_end)
        signal.signal(signal.SIGHUP, _on_end)
    tty.setcbreak(fd)
    _term["keys"] = True


def line_mode():
    _term["keys"] = False
    if _term["saved"] is not None:
        try:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, _term["saved"])
        except (termios.error, OSError):
            pass   # the terminal is already gone


def _on_stop(*_):        # Ctrl-Z: give the terminal back, then stop
    _term["resume_keys"] = _term["keys"]
    line_mode()
    signal.signal(signal.SIGTSTP, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGTSTP)


def _on_continue(*_):    # fg: back to single keys if that's where we were
    signal.signal(signal.SIGTSTP, _on_stop)
    if _term["resume_keys"]:
        keys_mode()


def _on_end(*_):         # killed, or the terminal closed: still save and clean up
    line_mode()
    raise SystemExit(0)


def drop_typed_ahead():
    """Forget keys pressed before now, so extra presses don't carry over to the next screen."""
    if sys.stdin.isatty():
        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)


def read_key(timeout=None):
    """One key press: a character, or UP, PAGEDOWN, HOME, ENTER, ESC, BACKSPACE and so on.

    None if nothing arrives within timeout, "" for keys we don't know. EOFError when input closes.
    """
    fd = sys.stdin.fileno()
    if not select.select([fd], [], [], timeout)[0]:
        return None
    b = os.read(fd, 1)
    if not b:
        raise EOFError
    if b == b"\x1b":
        seq = b""
        while select.select([fd], [], [], 0.05)[0]:
            seq += os.read(fd, 1)
            if len(seq) >= 2 and (seq[-1:].isalpha() or seq.endswith(b"~")):
                break
        return KEY_NAMES.get(seq, "") if seq else "ESC"
    if b in (b"\r", b"\n"):
        return "ENTER"
    if b in (b"\x7f", b"\x08"):
        return "BACKSPACE"
    return b.decode(errors="ignore")


# ---------- Audiobookshelf API ----------

class ABS:
    def __init__(self, cfg):
        self.cfg = cfg
        self.server = cfg["server"].rstrip("/")
        self.access = None
        self.lock = threading.Lock()

    def _raw(self, method, path, body=None, headers=None):
        h = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(self.server + path, method=method, headers=h,
                                     data=json.dumps(body).encode() if body is not None else None)
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read()
            try:
                return json.loads(data) if data else None
            except ValueError:
                return data.decode(errors="replace")   # some endpoints just answer "OK"

    def refresh(self):
        with self.lock:
            r = self._raw("POST", "/auth/refresh", headers={"x-refresh-token": self.cfg["refresh_token"]})
            self.access = r["user"]["accessToken"]
            if r["user"].get("refreshToken"):
                self.cfg["refresh_token"] = r["user"]["refreshToken"]
                save_config(self.cfg)

    def api(self, method, path, body=None, headers=None):
        if not self.access:
            self.refresh()
        for attempt in (1, 2):
            try:
                return self._raw(method, path, body, {"Authorization": f"Bearer {self.access}", **(headers or {})})
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 1:
                    self.refresh()
                    continue
                raise


def login():
    cfg = load_config()
    server = input(f"Server [{cfg.get('server', 'http://127.0.0.1:13378')}]: ").strip() or cfg.get("server", "http://127.0.0.1:13378")
    user = input("Username: ").strip()
    pw = getpass.getpass("Password: ")
    req = urllib.request.Request(server.rstrip("/") + "/login", method="POST",
                                 headers={"Content-Type": "application/json", "x-return-tokens": "true"},
                                 data=json.dumps({"username": user, "password": pw}).encode())
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            u = json.load(r)["user"]
    except urllib.error.HTTPError as e:
        sys.exit(f"Login failed: {e.code} {e.reason}")
    cfg.update(server=server, refresh_token=u["refreshToken"])
    cfg.setdefault("device_id", str(uuid.uuid4()))
    cfg.setdefault("path_map", {})
    # Playing local files is faster than streaming; ask where the server's library folders are here.
    a = ABS(cfg)
    a.access = u["accessToken"]
    for lib in a.api("GET", "/api/libraries")["libraries"]:
        for f in lib.get("folders", []):
            src = f["fullPath"]
            if src in cfg["path_map"] or os.path.isdir(src):
                continue
            dst = input(f"Library folder {src} on the server: where is it on this computer? (Enter to stream instead): ").strip()
            if dst and os.path.isdir(dst):
                cfg["path_map"][src] = dst
    save_config(cfg)
    say(f"Logged in as {clean(u['username'])}. Saved to {CONFIG_PATH}")


# ---------- choosing a book ----------

def all_books(abs_):
    books = []
    for lib in abs_.api("GET", "/api/libraries")["libraries"]:
        if lib["mediaType"] != "book":
            continue
        r = abs_.api("GET", f"/api/libraries/{lib['id']}/items?minified=1&limit=0&sort=media.metadata.authorName")
        books += r["results"]
    return books


def get_progress(abs_):
    me = abs_.api("GET", "/api/me")
    return {p["libraryItemId"]: p for p in me.get("mediaProgress", []) if not p.get("episodeId")}


def percent(p):
    """How far through: rounded down, so 99.6% is still 99%, and a few seconds in is "under 1%"."""
    n = int((p.get("progress") or 0) * 100)
    return f"{n}%" if n else "under 1%"


def describe(item, progress):
    md = item["media"]["metadata"]
    line = clean(md.get("title")) or "?"
    if md.get("seriesName"):
        line += f" ({clean(md['seriesName'])})"
    if md.get("authorName"):
        line += f", by {clean(md['authorName'])}"
    p = progress.get(item["id"])
    if p and p.get("isFinished"):
        line += ". Finished"
    elif p and p.get("currentTime"):
        left = (item["media"].get("duration") or 0) - p["currentTime"]
        line += f". {percent(p)}, {spoken(left)} left"
    return line


def search(abs_, words):
    progress = get_progress(abs_)
    q = " ".join(words).lower()
    hay = lambda b: " ".join(str(b["media"]["metadata"].get(k) or "") for k in
                             ("title", "authorName", "seriesName", "narratorName")).lower()
    books = [b for b in all_books(abs_) if all(w in hay(b) for w in q.split())]
    if not books:
        say("No matches.")
        return None
    say(f"Matches for {q}: {len(books)}")
    for i, b in enumerate(books, 1):
        say(f"{i}. {describe(b, progress)}")
    if len(books) == 1:
        return books[0]
    try:
        ans = input("Number to play, or Enter to cancel: ").strip()
    except EOFError:
        return None
    if not ans.isdigit() or not 1 <= int(ans) <= len(books):
        return None
    return books[int(ans) - 1]


# ---------- the bookshelf ----------

SORTS = {"c": "recently played", "a": "author", "t": "title", "d": "date added"}


def natural(text):
    """Sort key where numbers sort as numbers, so book 10 comes after book 2."""
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", text or "", flags=re.ASCII)]


def sort_books(books, kind, reverse, progress=None):
    md = lambda b: b["media"]["metadata"]
    title = lambda b: natural(md(b).get("titleIgnorePrefix") or md(b).get("title"))   # "Odessa File, The"
    if kind == "c":   # only books you've actually listened to, latest first
        progress = progress or {}
        p = lambda b: progress.get(b["id"]) or {}
        played = [b for b in books if p(b).get("currentTime") or p(b).get("isFinished")]
        return sorted(played, key=lambda b: p(b).get("lastUpdate") or 0, reverse=reverse)
    if kind == "a":
        key = lambda b: (not md(b).get("authorNameLF"), natural(md(b).get("authorNameLF")),   # "McKinty, Adrian"
                         natural(md(b).get("seriesName")), title(b))
    elif kind == "d":
        key = lambda b: b.get("addedAt") or 0
    else:
        key = title
    return sorted(books, key=key, reverse=reverse)


def order_name(kind, reverse):
    if kind == "c":
        return "most recent first" if reverse else "least recent first"
    if kind == "d":
        return "newest first" if reverse else "oldest first"
    return "Z to A" if reverse else "A to Z"


def status(item, progress):
    p = progress.get(item["id"]) or {}
    if p.get("isFinished"):
        return "Finished"
    if p.get("currentTime"):
        return percent(p)
    return "Unread"


def series_prefix(md):
    """ "Dirk Pitt, 10 " for a book in a series, "" otherwise. A book in two series uses the first."""
    name = clean(md.get("seriesName"))
    if not name:
        return ""
    m = re.match(r"(.*?) #(\S+?)(?:, |$)", name)
    return f"{m.group(1)}, {m.group(2)} " if m else f"{name}, "


def shelf_line(n, item, progress):
    md = item["media"]["metadata"]
    line = f"{n}. {series_prefix(md)}{clean(md.get('title')) or '?'}"
    if md.get("authorName"):
        line += f" by {clean(md['authorName'])}"
    return f"{line}, {status(item, progress)}"


def read_number(first):
    """A book number typed one key at a time and echoed as typed. Enter finishes; Escape cancels."""
    digits = first
    sys.stdout.write("Book number: " + first)
    sys.stdout.flush()
    while True:
        k = read_key()
        if k and len(k) == 1 and k.isdigit():
            digits += k
            sys.stdout.write(k)
        elif k == "BACKSPACE" and digits:
            digits = digits[:-1]
            sys.stdout.write("\b \b")
        elif k in ("ENTER", "ESC"):
            sys.stdout.write("\n")
            sys.stdout.flush()
            return int(digits) if k == "ENTER" and digits else None
        sys.stdout.flush()


def shelf(abs_):
    cfg = abs_.cfg
    kind, rev = cfg.get("shelf_sort", "c"), cfg.get("shelf_reverse", True)
    if kind not in SORTS:
        kind, rev = "c", True
    page = 0
    while True:
        # Read fresh every time, so percentages are current after listening.
        progress = get_progress(abs_)
        everything = all_books(abs_)
        if not everything:
            say("No books.")
            return

        def arrange():
            nonlocal books, last
            books = sort_books(everything, kind, rev, progress)
            last = max(len(books) - 1, 0) // PAGE

        def heading():
            count = f"{len(books)} book{'' if len(books) == 1 else 's'}"
            if kind != "c":
                return f"Bookshelf, {count}, sorted by {SORTS[kind]}, {order_name(kind, rev)}. "
            if not books:
                return "Nothing played yet. Press t, a or d to see every book. "
            return f"Recently played, {count}, {order_name(kind, rev)}. "

        def show(head=""):
            if not books:
                say(head.strip())
                return
            say(f"{head}Page {page + 1} of {last + 1}.")
            for i in range(page * PAGE, min(len(books), (page + 1) * PAGE)):
                say(shelf_line(i + 1, books[i], progress))

        books, last = [], 0
        arrange()
        page = min(page, last)
        show(heading())
        keys_mode()
        drop_typed_ahead()
        item = None
        try:
            while item is None:
                k = read_key()
                if k in SORTS:
                    if k == kind:
                        rev = not rev
                    else:
                        kind, rev = k, k in ("c", "d")    # these start newest first, the others A to Z
                    cfg.update(shelf_sort=kind, shelf_reverse=rev)
                    save_config(cfg)
                    arrange()
                    page = 0
                    show(heading())
                elif k in ("n", "PAGEDOWN"):
                    if page == last:
                        say("Last page.")
                    else:
                        page += 1
                        show()
                elif k in ("p", "PAGEUP"):
                    if page == 0:
                        say("First page.")
                    else:
                        page -= 1
                        show()
                elif k in ("HOME", "END"):
                    page = 0 if k == "HOME" else last
                    show()
                elif k in ("h", "?"):
                    say(SHELF_HELP)
                elif k == "q":
                    return
                elif k and len(k) == 1 and k.isdigit():
                    n = read_number(k)
                    if n is None:
                        say("Cancelled.")
                    elif not books:
                        say("There are no books on this list.")
                    elif not 1 <= n <= len(books):
                        say(f"There is no book {n}. The books are numbered 1 to {len(books)}.")
                    else:
                        item = books[n - 1]
        except EOFError:
            return
        finally:
            line_mode()
        try:
            player = Player(abs_, item)
        except urllib.error.URLError as e:
            say(f"Could not start that book: {e}")
            continue
        player.run()


# ---------- mpv over JSON IPC ----------

class Mpv:
    def __init__(self, mpv_path="mpv"):
        exe = shutil.which(os.path.expanduser(mpv_path))
        if not exe:
            sys.exit(f"Can't find mpv at {mpv_path!r}. Install it with: sudo apt install mpv. "
                     f"Or set mpv_path in {CONFIG_PATH} to where your mpv is.")
        self.sock, theirs = socket.socketpair()
        self.proc = subprocess.Popen(
            [exe, "--idle=yes", "--no-video", "--no-terminal", "--keep-open=yes",
             "--input-default-bindings=no", f"--input-ipc-client=fd://{theirs.fileno()}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=[theirs.fileno()])
        theirs.close()
        self.buf = b""
        self.rid = 0
        self.errors = []   # why files failed to play, from mpv's end-file events
        self.lock = threading.Lock()
        atexit.register(self.close)

    def cmd(self, *args):
        with self.lock:
            self.rid += 1
            self.sock.sendall(json.dumps({"command": list(args), "request_id": self.rid}).encode() + b"\n")
            while True:
                while b"\n" not in self.buf:
                    chunk = self.sock.recv(65536)
                    if not chunk:
                        raise EOFError("mpv exited")
                    self.buf += chunk
                line, self.buf = self.buf.split(b"\n", 1)
                msg = json.loads(line)
                if msg.get("event") == "end-file" and msg.get("reason") == "error":
                    self.errors.append(msg.get("file_error") or "unknown error")
                if msg.get("request_id") == self.rid:
                    return msg.get("data")

    def get(self, name):
        return self.cmd("get_property", name)

    def set(self, name, value):
        return self.cmd("set_property", name, value)

    def close(self):
        if self.proc.poll() is None:
            try:
                self.cmd("quit")
                self.proc.wait(timeout=5)
            except Exception:
                self.proc.kill()


# ---------- the player ----------

class Player:
    def __init__(self, abs_, item):
        self.abs = abs_
        self.cfg = abs_.cfg
        body = {"deviceInfo": {"clientName": "plaudio", "clientVersion": "0.1.0", "deviceId": self.cfg["device_id"]},
                "forceDirectPlay": True, "mediaPlayer": "mpv",
                "supportedMimeTypes": ["audio/mpeg", "audio/mp4", "audio/ogg", "audio/flac", "audio/x-ms-wma",
                                       "audio/aac", "audio/webm", "audio/wav", "audio/opus"]}
        s = abs_.api("POST", f"/api/items/{item['id']}/play", body)
        self.session = s["id"]
        self.title = clean(s.get("displayTitle") or item["media"]["metadata"].get("title"))
        self.duration = s["duration"]
        self.tracks = sorted(s["audioTracks"], key=lambda t: t["startOffset"])
        self.chapters = s.get("chapters") or [
            {"start": t["startOffset"], "end": t["startOffset"] + t["duration"], "title": t.get("title") or f"Track {i + 1}"}
            for i, t in enumerate(self.tracks)]
        for c in self.chapters:
            c["title"] = clean(c.get("title")) or "Untitled chapter"
        self.track = None
        self.loaded = None        # what mpv was last asked to play: a file or a URL
        self.pos = s.get("currentTime") or 0
        self.listened = 0.0
        self.last_sync = time.time()
        self.sleep_at = None      # wall clock time, or "chapter"
        self.done = False
        self.item_id = item["id"]
        self.mpv = Mpv(self.cfg.get("mpv_path") or "mpv")

    # --- position helpers ---
    def local(self, t):
        """The track's file on this computer, or None to stream it."""
        path = (t.get("metadata") or {}).get("path") or ""
        for src, dst in self.cfg.get("path_map", {}).items():
            if path.startswith(src):
                local = dst + path[len(src):]
                if os.path.exists(local):
                    return local
        if path and os.path.exists(path):
            return path
        return None

    def source(self, t):
        local = self.local(t)
        if local:
            return local
        self.mpv.set("http-header-fields", [f"Authorization: Bearer {self.abs.access}"])
        return self.abs.server + t["contentUrl"]

    def stream_problem(self, t):
        """Ask the server for the first byte of a streamed track; say what went wrong, or None if it's fine."""
        if self.local(t):
            return None
        url = clean(self.abs.server + t["contentUrl"])
        try:
            self.abs.api("GET", t["contentUrl"], headers={"Range": "bytes=0-0"})
        except urllib.error.HTTPError as e:
            return f"The server answered {e.code} {clean(e.reason)} for {url}"
        except urllib.error.URLError as e:
            return f"Could not reach {url}: {clean(e.reason)}"
        except OSError as e:
            return f"Could not reach {url}: {clean(e)}"
        return None

    def track_at(self, g):
        idx = 0
        for i, t in enumerate(self.tracks):
            if g >= t["startOffset"]:
                idx = i
        return idx

    def now(self):
        if self.track is None:
            return self.pos
        tp = self.mpv.get("time-pos")
        if tp is None:
            return self.pos
        self.pos = self.tracks[self.track]["startOffset"] + tp
        return self.pos

    def chapter_at(self, g):
        idx = 0
        for i, c in enumerate(self.chapters):
            if g >= c["start"] - 0.5:
                idx = i
        return idx

    def go(self, g):
        """Jump to a global position in the book."""
        g = min(max(g, 0), max(self.duration - 1, 0))
        i = self.track_at(g)
        off = g - self.tracks[i]["startOffset"]
        if i == self.track:
            self.mpv.cmd("seek", off, "absolute")
        else:
            self.track = i
            self.loaded = self.source(self.tracks[i])
            self.mpv.cmd("loadfile", self.loaded, "replace", -1, {"start": str(off)})
        self.pos = g

    # --- speech ---
    def where(self):
        g = self.now()
        c = self.chapter_at(g)
        ch = self.chapters[c]
        say(f"{ch['title']}, chapter {c + 1} of {len(self.chapters)}. "
            f"{spoken(g - ch['start'])} in, {spoken(ch['end'] - g)} left in chapter. "
            f"{spoken(self.duration - g)} left in book.")

    # --- sync ---
    def sync(self, close=False):
        body = {"currentTime": self.now(), "timeListened": round(self.listened), "duration": self.duration}
        self.listened = 0.0
        self.last_sync = time.time()
        try:
            self.abs.api("POST", f"/api/session/{self.session}/{'close' if close else 'sync'}", body)
        except Exception as e:
            say(f"Could not save position: {e}")

    # --- main loop ---
    def ticker(self):
        last_ch = self.chapter_at(self.pos)
        last = time.time()
        while not self.stopping.wait(1):
            try:
                nowt = time.time()
                paused = self.mpv.get("pause")
                if not paused:
                    self.listened += nowt - last
                last = nowt
                g = self.now()
                if self.mpv.errors:
                    say(f"Could not play track {self.track + 1} of {len(self.tracks)}. "
                        f"mpv said: {clean(self.mpv.errors[-1])}, for {clean(self.loaded)}")
                    self.done = True
                    break
                if self.mpv.get("eof-reached"):
                    if self.track + 1 < len(self.tracks):
                        self.go(self.tracks[self.track + 1]["startOffset"])
                    else:
                        self.pos = self.duration
                        say("End of book.")
                        self.done = True
                        break
                c = self.chapter_at(g)
                if c != last_ch:
                    if self.sleep_at == "chapter":
                        self.mpv.set("pause", True)
                        self.sleep_at = None
                        say("Sleep timer: paused at end of chapter.")
                    say(f"{self.chapters[c]['title']}")
                    last_ch = c
                if isinstance(self.sleep_at, float) and nowt >= self.sleep_at:
                    self.mpv.set("pause", True)
                    self.sleep_at = None
                    say("Sleep timer: paused.")
                    self.sync()
                if nowt - self.last_sync >= SYNC_EVERY and not paused:
                    self.sync()
            except (EOFError, OSError):   # mpv went away
                self.done = True
                break

    def key(self, k):
        m = self.mpv
        if k == " ":
            p = not m.get("pause")
            m.set("pause", p)
            say("Paused" if p else "Playing")
            if p:
                self.sync()
        elif k in ("LEFT", "RIGHT", "DOWN", "UP"):
            step = {"LEFT": -30, "RIGHT": 30, "DOWN": -300, "UP": 300}[k]
            self.go(self.now() + step)
            say(f"{'Back' if step < 0 else 'Forward'} {spoken(abs(step))}. {spoken(self.duration - self.pos)} left.")
        elif k in ("n", "p"):
            g = self.now()
            c = self.chapter_at(g)
            if k == "n":
                c = min(c + 1, len(self.chapters) - 1)
            elif g - self.chapters[c]["start"] < 5:   # near the start: go to the previous one
                c = max(c - 1, 0)
            self.go(self.chapters[c]["start"])
            say(self.chapters[c]["title"])
        elif k == "b":
            self.add_bookmark()
        elif k == "l":
            self.list_bookmarks()
        elif k == "t":
            self.where()
        elif k in ("[", "]"):
            sp = round(min(max((m.get("speed") or 1) + (0.1 if k == "]" else -0.1), 0.5), 3.0), 1)
            m.set("speed", sp)
            say(f"Speed {sp}")
        elif k in ("-", "+", "="):
            v = min(max((m.get("volume") or 100) + (5 if k != "-" else -5), 0), 130)
            m.set("volume", v)
            say(f"Volume {int(v)}")
        elif k == "s":
            opts = [15, 30, 60, "chapter", None]
            cur = self.sleep_opt if hasattr(self, "sleep_opt") else None
            nxt = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else opts[0]
            self.sleep_opt = nxt
            if nxt is None:
                self.sleep_at = None
                say("Sleep timer off")
            elif nxt == "chapter":
                self.sleep_at = "chapter"
                say("Sleep at end of chapter")
            else:
                self.sleep_at = time.time() + nxt * 60
                say(f"Sleep in {nxt} minutes")
        elif k in ("h", "?"):
            say(HELP)
        elif k == "q":
            self.done = True

    # --- bookmarks (stored in Audiobookshelf, so the web and phone apps see them too) ---
    def ask(self, prompt):
        """Read a whole line: leave single-key mode while typing, then go back to it."""
        line_mode()
        try:
            return input(prompt).strip()
        except EOFError:
            return ""
        finally:
            keys_mode()

    def add_bookmark(self):
        g = int(self.now())
        ch = self.chapters[self.chapter_at(g)]["title"]
        note = self.ask(f"Bookmark note, or Enter to call it {ch}: ") or ch
        try:
            self.abs.api("POST", f"/api/me/item/{self.item_id}/bookmark", {"time": g, "title": note})
            say(f"Bookmarked {note}, at {spoken(g)}.")
        except urllib.error.HTTPError as e:
            say(f"Could not add bookmark: {e.code} {e.reason}")

    def list_bookmarks(self):
        r = self.abs.api("GET", f"/api/me/bookmarks/{self.item_id}") or {}
        marks = sorted(r.get("bookmarks", []), key=lambda b: b["time"])
        if not marks:
            say("No bookmarks in this book. Press b to add one.")
            return
        say(f"Bookmarks: {len(marks)}")
        for i, b in enumerate(marks, 1):
            say(f"{i}. {clean(b['title'])}, at {spoken(b['time'])}, in {self.chapters[self.chapter_at(b['time'])]['title']}")
        ans = self.ask("Number to jump to, d and a number to delete, or Enter to go back: ").lower()
        delete = ans.startswith("d")
        num = ans[1:].strip() if delete else ans
        if not num.isdigit() or not 1 <= int(num) <= len(marks):
            say("Back to the book.")
            return
        b = marks[int(num) - 1]
        if delete:
            self.abs.api("DELETE", f"/api/me/item/{self.item_id}/bookmark/{b['time']}")
            say(f"Deleted bookmark {clean(b['title'])}.")
        else:
            self.go(b["time"])
            say(f"Jumped to {clean(b['title'])}.")

    def run(self):
        problem = self.stream_problem(self.tracks[self.track_at(self.pos)])
        if problem:
            say(f"Could not play {self.title}. {problem}")
            self.sync(close=True)
            self.mpv.close()
            return
        say(f"Playing {self.title}. {spoken(self.duration - self.pos)} left. Press h for help.")
        self.go(self.pos)
        c = self.chapter_at(self.pos)
        say(self.chapters[c]["title"])
        self.stopping = threading.Event()
        ticker = threading.Thread(target=self.ticker, daemon=True)
        ticker.start()
        keys_mode()
        drop_typed_ahead()
        try:
            while not self.done:
                try:
                    k = read_key(0.5)
                except EOFError:
                    break
                if k:
                    try:
                        self.key(k)
                    except (EOFError, OSError):   # mpv went away
                        self.done = True
        finally:
            line_mode()
            self.done = True
            self.stopping.set()       # stop the ticker before mpv goes
            ticker.join(5)
            self.sync(close=True)
            self.mpv.close()
            say(f"Saved at {spoken(self.pos)} into {self.title}.")


# ---------- entry point ----------

USAGE = """Usage:
  plaudio                 the bookshelf: every book, 10 at a time
  plaudio search WORDS    find books by title, author, series or narrator
  plaudio login           log in to Audiobookshelf"""


def main():
    args = sys.argv[1:]
    if args[:1] in (["-h"], ["--help"], ["help"]):
        say(USAGE + "\n\n" + HELP)
        return
    if args[:1] == ["login"]:
        login()
        return
    cfg = load_config()
    if "refresh_token" not in cfg:
        say("Not logged in yet.")
        login()
        cfg = load_config()
    abs_ = ABS(cfg)
    try:
        abs_.refresh()
    except urllib.error.HTTPError:
        say("Your login has expired.")
        login()
        abs_ = ABS(load_config())
    try:
        if not args or args[:1] in (["shelf"], ["all"]):
            shelf(abs_)
            return
        words = args[1:] if args[0] == "search" else args   # plaudio harry potter
        item = search(abs_, words)
        if item:
            Player(abs_, item).run()
    except KeyboardInterrupt:
        line_mode()
        say("\nInterrupted.")


if __name__ == "__main__":
    main()
