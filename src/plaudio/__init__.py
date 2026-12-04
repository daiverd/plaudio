"""plaudio: a plain, screen-reader friendly Audiobookshelf player for the terminal.

No full-screen UI: it prints one line per event and never redraws.
Audio is played by the mpv program, controlled over its JSON IPC socket.
Listening position is synced to Audiobookshelf like the official apps do.
"""

import atexit
import getpass
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import urllib.error
import urllib.request
import uuid

CONFIG_PATH = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "plaudio", "config.json")
SYNC_EVERY = 15  # seconds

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
  q            save position and quit"""


# ---------- small helpers ----------

def say(*parts):
    print(*parts, flush=True)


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

    def api(self, method, path, body=None):
        if not self.access:
            self.refresh()
        for attempt in (1, 2):
            try:
                return self._raw(method, path, body, {"Authorization": f"Bearer {self.access}"})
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
    say(f"Logged in as {u['username']}. Saved to {CONFIG_PATH}")


# ---------- choosing a book ----------

def all_books(abs_):
    books = []
    for lib in abs_.api("GET", "/api/libraries")["libraries"]:
        if lib["mediaType"] != "book":
            continue
        r = abs_.api("GET", f"/api/libraries/{lib['id']}/items?minified=1&limit=0&sort=media.metadata.authorName")
        books += r["results"]
    return books


def describe(item, progress):
    md = item["media"]["metadata"]
    line = md.get("title") or "?"
    if md.get("seriesName"):
        line += f" ({md['seriesName']})"
    if md.get("authorName"):
        line += f", by {md['authorName']}"
    p = progress.get(item["id"])
    if p and p.get("isFinished"):
        line += ". Finished"
    elif p and p.get("currentTime"):
        left = (item["media"].get("duration") or 0) - p["currentTime"]
        line += f". {int(p['progress'] * 100)} percent, {spoken(left)} left"
    return line


def choose(abs_, mode, words):
    me = abs_.api("GET", "/api/me")
    progress = {p["libraryItemId"]: p for p in me.get("mediaProgress", []) if not p.get("episodeId")}
    books = all_books(abs_)
    if mode == "continue":
        started = [b for b in books if b["id"] in progress and not progress[b["id"]].get("isFinished")
                   and progress[b["id"]].get("currentTime")]
        books = sorted(started, key=lambda b: -progress[b["id"]].get("lastUpdate", 0))
        heading = "Continue listening"
        if not books:
            say("Nothing in progress. Try: plaudio search <words>, or plaudio all")
            return None
    elif mode == "search":
        q = " ".join(words).lower()
        hay = lambda b: " ".join(str(b["media"]["metadata"].get(k) or "") for k in
                                 ("title", "authorName", "seriesName", "narratorName")).lower()
        books = [b for b in books if all(w in hay(b) for w in q.split())]
        heading = f"Matches for {q}"
        if not books:
            say("No matches.")
            return None
    else:
        heading = "All books"
    say(f"{heading}: {len(books)}")
    for i, b in enumerate(books, 1):
        say(f"{i}. {describe(b, progress)}")
    if len(books) == 1 and mode == "search":
        return books[0]
    try:
        ans = input("Number to play, or Enter to cancel: ").strip()
    except EOFError:
        return None
    if not ans.isdigit() or not 1 <= int(ans) <= len(books):
        return None
    return books[int(ans) - 1]


# ---------- mpv over JSON IPC ----------

class Mpv:
    def __init__(self, mpv_path="mpv"):
        exe = shutil.which(os.path.expanduser(mpv_path))
        if not exe:
            sys.exit(f"Can't find mpv at {mpv_path!r}. Install it with: sudo apt install mpv. "
                     f"Or set mpv_path in {CONFIG_PATH} to where your mpv is.")
        self.dir = tempfile.mkdtemp(prefix="plaudio-")
        self.path = os.path.join(self.dir, "mpv.sock")
        self.proc = subprocess.Popen(
            [exe, "--idle=yes", "--no-video", "--no-terminal", "--keep-open=yes",
             "--input-default-bindings=no", f"--input-ipc-server={self.path}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                self.sock = socket.socket(socket.AF_UNIX)
                self.sock.connect(self.path)
                break
            except OSError:
                time.sleep(0.05)
        else:
            sys.exit("Could not start mpv.")
        self.buf = b""
        self.rid = 0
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
                if msg.get("request_id") == self.rid:
                    return msg.get("data")

    def get(self, name):
        return self.cmd("get_property", name)

    def set(self, name, value):
        return self.cmd("set_property", name, value)

    def close(self):
        if self.proc.poll() is not None:
            return
        try:
            self.cmd("quit")
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()
        try:
            os.unlink(self.path)
            os.rmdir(self.dir)
        except OSError:
            pass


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
        self.title = s.get("displayTitle") or item["media"]["metadata"].get("title")
        self.duration = s["duration"]
        self.tracks = sorted(s["audioTracks"], key=lambda t: t["startOffset"])
        self.chapters = s.get("chapters") or [
            {"start": t["startOffset"], "end": t["startOffset"] + t["duration"], "title": t.get("title") or f"Track {i + 1}"}
            for i, t in enumerate(self.tracks)]
        self.track = None
        self.pos = s.get("currentTime") or 0
        self.listened = 0.0
        self.last_sync = time.time()
        self.sleep_at = None      # wall clock time, or "chapter"
        self.done = False
        self.item_id = item["id"]
        self.mpv = Mpv(self.cfg.get("mpv_path") or "mpv")

    # --- position helpers ---
    def source(self, t):
        path = (t.get("metadata") or {}).get("path") or ""
        for src, dst in self.cfg.get("path_map", {}).items():
            if path.startswith(src):
                local = dst + path[len(src):]
                if os.path.exists(local):
                    return local
        if path and os.path.exists(path):
            return path
        self.mpv.set("http-header-fields", [f"Authorization: Bearer {self.abs.access}"])
        return self.abs.server + t["contentUrl"]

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
            self.mpv.cmd("loadfile", self.source(self.tracks[i]), "replace", -1, {"start": str(off)})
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
        while not self.done:
            time.sleep(1)
            try:
                nowt = time.time()
                paused = self.mpv.get("pause")
                if not paused:
                    self.listened += nowt - last
                last = nowt
                g = self.now()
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
            except EOFError:
                self.done = True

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
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old_term)
        try:
            return input(prompt).strip()
        except EOFError:
            return ""
        finally:
            tty.setcbreak(self.fd)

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
            say(f"{i}. {b['title']}, at {spoken(b['time'])}, in {self.chapters[self.chapter_at(b['time'])]['title']}")
        ans = self.ask("Number to jump to, d and a number to delete, or Enter to go back: ").lower()
        delete = ans.startswith("d")
        num = ans[1:].strip() if delete else ans
        if not num.isdigit() or not 1 <= int(num) <= len(marks):
            say("Back to the book.")
            return
        b = marks[int(num) - 1]
        if delete:
            self.abs.api("DELETE", f"/api/me/item/{self.item_id}/bookmark/{b['time']}")
            say(f"Deleted bookmark {b['title']}.")
        else:
            self.go(b["time"])
            say(f"Jumped to {b['title']}.")

    def run(self):
        say(f"Playing {self.title}. {spoken(self.duration - self.pos)} left. Press h for help.")
        self.go(self.pos)
        c = self.chapter_at(self.pos)
        say(self.chapters[c]["title"])
        threading.Thread(target=self.ticker, daemon=True).start()
        fd = self.fd = sys.stdin.fileno()
        old = self.old_term = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            while not self.done:
                r, _, _ = select.select([fd], [], [], 0.5)
                if not r:
                    continue
                k = os.read(fd, 1).decode(errors="ignore")
                if k == "\x1b":   # arrow keys arrive as ESC [ A..D
                    seq = b""
                    while select.select([fd], [], [], 0.05)[0]:
                        seq += os.read(fd, 1)
                    k = {b"[A": "UP", b"[B": "DOWN", b"[C": "RIGHT", b"[D": "LEFT",
                         b"OA": "UP", b"OB": "DOWN", b"OC": "RIGHT", b"OD": "LEFT"}.get(seq, "")
                if k:
                    try:
                        self.key(k)
                    except EOFError:
                        self.done = True
        except KeyboardInterrupt:
            pass
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
            self.done = True
            self.sync(close=True)
            self.mpv.close()
            say(f"Saved at {spoken(self.pos)} into {self.title}.")


# ---------- entry point ----------

USAGE = """Usage:
  plaudio                 books in progress, most recent first
  plaudio search WORDS    find books by title, author, series or narrator
  plaudio all             every book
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
    if not args:
        mode, words = "continue", []
    elif args[0] == "search":
        mode, words = "search", args[1:]
    elif args[0] == "all":
        mode, words = "all", []
    else:
        mode, words = "search", args   # plaudio harry potter
    item = choose(abs_, mode, words)
    if item:
        Player(abs_, item).run()


if __name__ == "__main__":
    main()
