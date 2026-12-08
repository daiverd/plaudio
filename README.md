# plaudio

A plain terminal player for [Audiobookshelf](https://www.audiobookshelf.org/), built to work well with screen readers.

There is no full-screen interface. plaudio prints one line each time something happens, such as a key press, a new chapter or a sleep timer going off. It never redraws the screen, so a screen reader reads each line once. Each key press does exactly one thing.

Your listening position syncs with your Audiobookshelf server the same way the official apps do, so you can switch between plaudio, the web player and your phone.

## Requirements

- Linux
- Python 3.12 or newer, run through [uv](https://docs.astral.sh/uv/)
- the `mpv` program, which plays the audio
- an Audiobookshelf server and an account on it

## Install

1. Install mpv:

   ```
   sudo apt install mpv
   ```

   Only the `mpv` program is needed, not the libmpv library. If you can't use sudo, or your mpv lives somewhere else, see "Using a different mpv" below.

2. Install plaudio as a command, from this folder:

   ```
   uv tool install -e .
   ```

   This puts `plaudio` in `~/.local/bin`. The `-e` flag means changes to the code take effect without reinstalling.

3. Log in:

   ```
   plaudio login
   ```

   It asks for:

   - the server address, such as `http://127.0.0.1:13378`
   - your username and password
   - for each library folder on the server (for example `/audiobooks`), where that folder is on this computer. If the library is stored on this machine, answer with its path, for example `/mnt/first/media`, and plaudio will play the files directly. Press Enter to stream from the server instead.

   Your password is not saved. plaudio saves a login token in `~/.config/plaudio/config.json`, readable only by you. That file is outside this folder and is never committed.

## Use

```
plaudio                  the bookshelf: every book, 10 at a time
plaudio search WORDS     find books by title, author, series or narrator
plaudio WORDS            the same as search
plaudio login            log in again
plaudio help             show commands and keys
```

A search lists matching books as a numbered list. Type a number and press Enter to play that book. If a search finds only one book, it starts playing straight away.

## The bookshelf

`plaudio` on its own opens the bookshelf. At first it shows only the books you have played, most recent first:

```
Recently played, 2 books, most recent first. Page 1 of 1.
1. Millennium, 1 The Girl with the Dragon Tattoo by Stieg Larsson, 23%
2. The First Law, 1 The Blade Itself by Joe Abercrombie, Finished
```

Press `t`, `a` or `d` to see every book, 10 at a time:

```
Bookshelf, 323 books, sorted by title, A to Z. Page 1 of 33.
1. The 7 Habits of Highly Effective People by Stephen R. Covey, Unread
2. 9th Judgment by James Patterson, Maxine Paetro, Unread
3. 1984 by George Orwell, Finished
```

| Key | Action |
|---|---|
| c | only the books you have played, most recent first |
| a | sort by author (surname, then series in order, then title) |
| t | sort by title, ignoring "The" and "A" at the start |
| d | sort by date added, newest first |
| n or Page Down | next page |
| p or Page Up | previous page |
| Home, End | first or last page |
| a number, then Enter | play that book; Escape cancels the number, Backspace fixes it |
| h | help |
| q | quit |

Pressing the same sort key again reverses the order. The sort you chose is remembered for next time.

Books are numbered through the whole shelf, so a number always means the same book whichever page you are on. When you stop listening with `q`, you are back on the shelf with your progress up to date.

Which words a title sort ignores is set in Audiobookshelf (Settings, "Ignore prefixes when sorting").

## Keys while playing

| Key | Action |
|---|---|
| space | pause or resume |
| left, right | back or forward 30 seconds |
| down, up | back or forward 5 minutes |
| p, n | previous or next chapter |
| t | where am I: chapter, time into the chapter, time left in the chapter and the book |
| b | add a bookmark here; type a note, or press Enter to name it after the chapter |
| l | list bookmarks, then type a number to jump there, d and a number (such as d 2) to delete one, or Enter to go back |
| [ and ] | slower or faster |
| - and + | volume down or up |
| s | sleep timer: each press steps through 15, 30 or 60 minutes, end of chapter, then off |
| h | help |
| q | save position and stop playing |

Times are spoken style ("2 hours 13 minutes") rather than "02:13:00". Each new chapter is announced as it starts.

## Bookmarks

Bookmarks are saved in Audiobookshelf, not on this computer, so the same bookmarks show up in the web player and the phone apps.

## When a book won't play

If the server can't send a book's audio, plaudio says so and why, then goes back to the shelf. It doesn't sit there in silence. Before streaming, it asks the server for the first track and reports exactly what came back, with the address it asked:

```
Could not play The Blade Itself. The server answered 404 Not Found for https://abs.example.com/api/items/…/file/…
Could not play The Blade Itself. Could not reach https://abs.example.com/api/items/…/file/…: Connection refused
```

If a later track fails partway through the book, plaudio says which track failed and what mpv reported, then saves your place:

```
Could not play track 2 of 14. mpv said: loading failed, for https://abs.example.com/api/items/…/file/…
```

A 404 for a book the shelf still lists usually means the server has lost sight of its files. For example, the library drive wasn't mounted when Audiobookshelf started. Restarting Audiobookshelf after the drive is mounted fixes that.

## Using a different mpv

By default plaudio runs the `mpv` found on your PATH. To use another one, for example one installed without sudo, add `mpv_path` to `~/.config/plaudio/config.json`:

```
"mpv_path": "~/apps/mpv/mpv"
```

The path can start with `~`. If plaudio can't find mpv, it says where it looked.

## Keys typed ahead, Ctrl-Z, Ctrl-C

Keys pressed while a book is loading, or while the shelf is being read out after a book, are thrown away, so an extra press doesn't do something on the next screen.

Ctrl-Z, Ctrl-C, closing the terminal and `kill` all put the terminal back to normal, and while playing your position is still saved.

Titles and names from the server are cleaned before they are printed, so odd characters in a tag can't send escape codes to your terminal or make a line read as something else.

## How it works

- **Starting a book:** plaudio asks Audiobookshelf to start a listening session, the same as the web player. The server replies with the book's tracks, chapters and your saved position.
- **Playing:** plaudio runs `mpv` in the background, with no terminal output and no keys of its own, and controls it over mpv's JSON IPC socket. It plays one track at a time and moves on to the next one when a track ends. Before streaming, plaudio checks that the server will send the first track, and if mpv can't open a track it says so and stops.
- **Saving your place:** your position is sent to the server every 15 seconds while playing, whenever you pause, and when you quit. When you finish the last track, the book is marked finished.

## Not yet

- Playback speed is not remembered between runs. Audiobookshelf does not store speed, so plaudio would have to keep it locally.
- No Windows support yet. It needs a different way to talk to mpv and to read keys. It may work under WSL.

## Tests

```
uv run python -m unittest discover tests
```

They take about 20 seconds. They run plaudio in a pretend terminal against a pretend Audiobookshelf server, and mpv plays silent files with no sound output, so your server and your listening position are never touched.
