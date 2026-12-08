"""A pretend Audiobookshelf server, silent audio files and an mpv that makes no sound, for the tests."""

import json
import os
import re
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TRACK_SECONDS = 200


def book(i, title, author="", author_lf="", series="", sort_title=None, added=0):
    return {"id": f"book{i}", "addedAt": added,
            "media": {"duration": 3 * TRACK_SECONDS,
                      "metadata": {"title": title, "titleIgnorePrefix": sort_title or title,
                                   "authorName": author, "authorNameLF": author_lf, "seriesName": series}}}


def library():
    books = [
        book(1, "The Odessa File", "Frederick Forsyth", "Forsyth, Frederick", sort_title="Odessa File, The", added=5),
        book(2, "A Tale of Two Cities", "Charles Dickens", "Dickens, Charles", sort_title="Tale of Two Cities, A", added=3),
        book(3, "Guards! Guards!", "Terry Pratchett", "Pratchett, Terry", "Discworld #8", added=30),
        book(4, "Eric", "Terry Pratchett", "Pratchett, Terry", "Discworld #9", added=1),
        book(5, "\x1b[31mRed\x1b[0m Alert\nFake line", "Evil‮Author", "Author, Evil", added=2),
    ]
    books += [book(i, f"Filler {i}", "Nobody", "Nobody", added=100 + i) for i in range(6, 26)]
    return books


class FakeABS:
    def __init__(self, tmp):
        self.books = {b["id"]: b for b in library()}
        self.progress = {"book2": {"libraryItemId": "book2", "currentTime": 138, "progress": 0.23, "isFinished": False, "lastUpdate": 50},
                         "book4": {"libraryItemId": "book4", "currentTime": 0, "progress": 1, "isFinished": True, "lastUpdate": 40}}
        self.closed = []
        self.stream = False    # True: the tracks aren't on this computer, so plaudio streams them
        self.missing = set()   # track numbers the server answers 404 for, like a library drive that isn't there
        self.tracks = []
        for n in range(3):
            path = os.path.join(tmp, f"track{n}.wav")
            with wave.open(path, "wb") as w:
                w.setparams((1, 1, 2000, 0, "NONE", None))
                w.writeframes(b"\x80" * 2000 * TRACK_SECONDS)
            self.tracks.append(path)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, obj):
                data = json.dumps(obj).encode() if not isinstance(obj, str) else obj.encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/api/libraries":
                    return self.reply({"libraries": [{"id": "lib", "mediaType": "book", "folders": []}]})
                if self.path.startswith("/api/libraries/lib/items"):
                    return self.reply({"results": list(fake.books.values())})
                if self.path == "/api/me":
                    return self.reply({"mediaProgress": list(fake.progress.values())})
                if self.path.startswith("/api/me/bookmarks/"):
                    return self.reply({"bookmarks": []})
                m = re.match(r"/api/items/\w+/file/(\d+)$", self.path)
                if m and int(m.group(1)) not in fake.missing:
                    with open(fake.tracks[int(m.group(1))], "rb") as f:
                        data = f.read()
                    r = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
                    if r:
                        start = int(r.group(1))
                        end = int(r.group(2)) if r.group(2) else len(data) - 1
                        self.send_response(206)
                        self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                        data = data[start:end + 1]
                    else:
                        self.send_response(200)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_error(404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")
                if self.path == "/auth/refresh":
                    return self.reply({"user": {"accessToken": "access", "refreshToken": "refresh"}})
                m = re.match(r"/api/items/(\w+)/play", self.path)
                if m:
                    b = fake.books[m.group(1)]
                    p = fake.progress.get(b["id"], {})
                    return self.reply({
                        "id": f"session-{b['id']}", "displayTitle": b["media"]["metadata"]["title"],
                        "duration": 3 * TRACK_SECONDS, "currentTime": p.get("currentTime", 0), "chapters": [],
                        "audioTracks": [{"startOffset": n * TRACK_SECONDS, "duration": TRACK_SECONDS,
                                         "contentUrl": f"/api/items/{b['id']}/file/{n}",
                                         "metadata": {"path": "/audiobooks/gone.wav" if fake.stream else path}}
                                        for n, path in enumerate(fake.tracks)]})
                m = re.match(r"/api/session/session-(\w+)/(sync|close)", self.path)
                if m:
                    t = body["currentTime"]
                    fake.progress[m.group(1)] = {"libraryItemId": m.group(1), "currentTime": t, "lastUpdate": time.time(),
                                                 "progress": t / (3 * TRACK_SECONDS), "isFinished": False}
                    if m.group(2) == "close":
                        fake.closed.append(m.group(1))
                    return self.reply("OK")
                self.send_error(404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
