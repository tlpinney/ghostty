#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pillow", "numpy"]
# ///
"""Automated smooth scroll checks against a real Ghostty Smooth window (macOS).

Usage: smooth-scroll/test-scroll.py [--app builds/current] [--out DIR]

Launches a temporary copy of the app and checks that it is the one reached
before sending anything, so other running Ghostty windows are left alone. Scrolls are sent with Ghostty's AppleScript
`send mouse scroll`, which enters just after macOS delivers trackpad events.
Keep the pointer off the test window while it runs.

Needs Automation permission, plus Screen Recording for the pixel checks.
Exit status: 0 all passed, 1 a check failed, 2 pixel checks were skipped.
"""
import argparse, json, os, re, select, socket, subprocess, sys, tempfile, time
from pathlib import Path

COLS, ROWS = 60, 20

if len(sys.argv) == 3 and sys.argv[1] == "--bridge":
    # Runs inside the test window: relay bytes between the tty and the test.
    import tty

    tty.setraw(0)
    s = socket.socket(socket.AF_UNIX)
    s.connect(sys.argv[2])
    s.sendall(os.ttyname(0).encode() + b"\n")
    while True:
        for f in select.select([0, s], [], [])[0]:
            data = os.read(0, 65536) if f == 0 else s.recv(65536)
            if not data:
                sys.exit()
            if f == 0:
                s.sendall(data)
            else:
                while data:
                    data = data[os.write(1, data):]

import numpy as np
from PIL import Image

LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/"
              "LaunchServices.framework/Support/lsregister")
JXA = """function run(a) {
  const g = Application(Number(a[0])), t = g.terminals[0];
  if (t.tty() !== a[2]) throw new Error("reached another Ghostty: " + t.tty());
  for (const [kind, x, y] of JSON.parse(a[1])) {
    if (kind === "pos") g.sendMousePosition({x: x, y: y, to: t});
    else g.sendMouseScroll({x: x, y: y, precision: true, to: t});
  }
}"""
WINDOW = """import CoreGraphics
let pid = Int(CommandLine.arguments[1])!
let all = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as! [[String: Any]]
for w in all where w[kCGWindowOwnerPID as String] as? Int == pid && w[kCGWindowLayer as String] as? Int == 0 {
  let b = w[kCGWindowBounds as String] as! [String: Any]
  print(w[kCGWindowNumber as String]!, b["Width"]!, CGPreflightScreenCaptureAccess())
  break
}"""


class Term:
    def __init__(self, app, tmp, out):
        self.tmp, self.out, self.buf = tmp, out, b""
        path = str(tmp / "s")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(path)
        srv.listen(1)
        srv.settimeout(20)
        # Apple events meant for a process id go to whichever instance of the
        # same bundle macOS finds first, so run from a path of our own.
        self.app = tmp / "Ghostty Smooth Test.app"
        subprocess.run(["cp", "-cR", app, self.app], check=True)
        self.log = open(out / "ghostty.log", "w")
        self.proc = subprocess.Popen(
            [self.app / "Contents/MacOS/ghostty", "--config-default-files=false",
             "--window-save-state=never", "--confirm-close-surface=false",
             "--quit-after-last-window-closed=true", "--auto-update=off",
             "--window-padding-x=0", "--window-padding-y=0",
             f"--window-width={COLS}", f"--window-height={ROWS}",
             "-e", sys.executable, os.path.abspath(__file__), "--bridge", path],
            stdout=self.log, stderr=self.log)
        try:
            self.sock = srv.accept()[0]
            self.sock.settimeout(10)
            self.tty = self.sock.recv(1024).decode().strip()
            # The window opens at a default size and is then resized.
            for _ in range(50):
                size = self.ask("\x1b[16t\x1b[18t",
                                rb"\x1b\[6;(\d+);(\d+)t\x1b\[8;(\d+);(\d+)t")
                self.ch, self.cw, rows, cols = map(int, size.groups())
                if (rows, cols) == (ROWS, COLS):
                    break
                time.sleep(0.1)
            assert (rows, cols) == (ROWS, COLS), f"unexpected grid {cols}x{rows}"
            info = subprocess.run(["swift", "-", str(self.proc.pid)], input=WINDOW,
                                  capture_output=True, text=True, check=True).stdout.split()
            self.window, self.can_capture = info[0], info[2] == "true"
            self.scale = COLS * self.cw / float(info[1])
        except BaseException:
            self.close()
            raise

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.log.close()
        # Don't leave the deleted copy registered as an app.
        subprocess.run([LSREGISTER, "-u", self.app], capture_output=True)

    def ask(self, text, pattern):
        """Write to the terminal and wait for a reply; earlier input is dropped."""
        self.buf = b""
        self.sock.sendall(text.encode())
        while not (m := re.search(pattern, self.buf)):
            self.buf += self.sock.recv(65536)
        return m

    def write(self, text):
        """Write and wait until the terminal has processed it. Returns input seen."""
        self.ask(text + "\x1b[5n", rb"\x1b\[0n")
        return self.buf

    def act(self, *actions):
        """Send pointer actions and return the SGR mouse reports they caused."""
        self.write("")
        subprocess.run(["osascript", "-l", "JavaScript", "-e", JXA, str(self.proc.pid),
                        json.dumps(actions), self.tty], check=True, capture_output=True, timeout=30)
        time.sleep(0.05)
        seen = self.write("")
        return [tuple(map(int, m)) for m in re.findall(rb"\x1b\[<(\d+);(\d+);(\d+)[Mm]", seen)]

    def scroll(self, *ys):
        return self.act(*[("scroll", 0, y) for y in ys])

    def at(self, col, row, frac=0.5):
        """A pointer move to `frac` of the way down a 0-based cell."""
        return ("pos", (col + 0.5) * self.cw / self.scale, (row + frac) * self.ch / self.scale)

    def shot(self, name):
        """Pixels of the terminal grid, once two captures in a row agree."""
        last = None
        for _ in range(20):
            time.sleep(0.1)
            p = self.out / f"{name}.png"
            subprocess.run(["screencapture", "-x", "-o", "-l", self.window, p], check=True)
            img = np.asarray(Image.open(p).convert("RGB")).astype(int)
            if last is not None and np.array_equal(img, last):
                h, w = ROWS * self.ch, COLS * self.cw
                assert img.shape[1] == w, f"capture is {img.shape[1]}px wide, expected {w}"
                return img[-h:]  # drop the title bar
            last = img
        raise AssertionError("window never stopped changing")


def same(a, b, what):
    """Equal apart from antialiasing noise."""
    assert a.shape == b.shape and a.size, f"{what}: bad comparison {a.shape} {b.shape}"
    bad = float((np.abs(a - b).max(axis=2) > 12).mean())
    assert bad < 0.002, f"{what}: {bad:.1%} of pixels differ"


def pattern(row):
    """A line whose colors and text differ from its neighbours'."""
    cells = "".join(f"\x1b[48;2;{(row * 67 + c * 29) % 200};{(row * 101 + c * 13) % 200};"
                    f"{(row * 43 + c * 59) % 200}m{(row * 7 + c) % 10}" for c in range(COLS))
    return cells + "\x1b[0m"


RESET = "\x1b_smooth;off\x1b\\\x1b[?1000l\x1b[?1003l\x1b[?1049l\x1bc\x1b[?25l\x1b[?7l"
TOP, BOTTOM, LEFT, RIGHT = 4, 12, 10, 40


def reset(t):
    """Back to a blank primary screen with no part of a row left over."""
    # Scrolling a region is what makes Ghostty drop its own remainder.
    t.write(RESET + f"\x1b[?1000h\x1b[?1006h\x1b_smooth;0;{ROWS - 1};5;9\x1b\\")
    t.act(t.at(20, 6), ("scroll", 0, -1))
    t.write(RESET)


def region(pos=10, max=100, shift="", id=1, left=LEFT, right=RIGHT):
    return f"\x1b_smooth;{id};{TOP};{BOTTOM};{left};{right};{pos};{max}{shift}\x1b\\"


def fullscreen(t, extra="", mouse="1000"):
    """Alternate screen filled with the pattern, mouse reporting on."""
    rows = "".join(f"\x1b[{r + 1}H{pattern(r)}" for r in range(ROWS))
    reset(t)
    t.write(f"\x1b[?1049h\x1b[?{mouse}h\x1b[?1006h" + rows + extra)


def buttons(reports):
    return [r[0] for r in reports]


# --- Checks that read what the app receives -------------------------------

def test_query(t):
    t.ask("\x1b_smooth;?\x1b\\", rb"\x1b_smooth;ok;3\x1b\\")


def test_region_one_wheel_event_per_row(t):
    fullscreen(t, region())
    t.act(t.at(20, 6))
    got = [len(t.scroll(-t.ch * 0.3)) for _ in range(5)]
    assert got == [0, 0, 0, 1, 0], f"events per 0.3 row step: {got}"
    # 1.5 rows so far, 4.7 after this.
    got = buttons(t.scroll(-t.ch * 3.2))
    assert got == [65] * 3, f"several rows at once: {got}"


def test_region_scrolls_up(t):
    fullscreen(t, region())
    got = buttons(t.act(t.at(20, 6), ("scroll", 0, t.ch * 2.5)))
    assert got == [64] * 3, got


def test_region_stops_at_ends(t):
    fullscreen(t, region(pos=2, max=5))
    got = buttons(t.act(t.at(20, 6), ("scroll", 0, -t.ch * 50)))
    assert got == [65] * 3, f"down: {got}"
    fullscreen(t, region(pos=2, max=5))
    got = buttons(t.act(t.at(20, 6), ("scroll", 0, t.ch * 50)))
    assert got == [64] * 2, f"up: {got}"


def test_outside_region_is_ordinary(t):
    fullscreen(t, region(pos=0, max=1))
    # Not held to the region's range, so these are not the region's events.
    got = buttons(t.act(t.at(50, 16), ("scroll", 0, -t.ch * 4.5)))
    assert got == [65] * 4, got


def test_shift_only_region_passes_scrolls(t):
    fullscreen(t, region(pos=0, max=0, shift=";0;500"))
    got = buttons(t.act(t.at(20, 6), ("scroll", 0, -t.ch * 4.5)))
    assert got == [65] * 4, got


def test_regions_are_independent(t):
    fullscreen(t, region(id=1, left=0, right=20, pos=0, max=1)
               + region(id=2, left=30, right=50, pos=0, max=9))
    got = buttons(t.act(t.at(5, 6), ("scroll", 0, -t.ch * 20)))
    assert got == [65], f"left: {got}"
    got = buttons(t.act(t.at(40, 6), ("scroll", 0, -t.ch * 20)))
    assert got == [65] * 9, f"right: {got}"


def pointed_row(t, col, frac):
    """The 0-based row reported for a pointer on row 6."""
    t.act(t.at(2, 1))  # Ghostty only reports moves to another cell
    got = t.act(t.at(col, 6, frac))
    assert got and got[-1][1] == col + 1, f"col {col} at {frac}: {got}"
    return got[-1][2] - 1


def test_pointer_follows_scroll(t):
    fullscreen(t, region(), mouse="1003")
    t.act(t.at(20, 6), ("scroll", 0, -t.ch * 0.5))
    # Shifted up half a row: the lower part of a cell shows the next row.
    got = [pointed_row(t, 20, 0.2), pointed_row(t, 20, 0.8), pointed_row(t, 50, 0.8)]
    assert got == [6, 7, 6], f"upper half, lower half, outside: {got}"


def test_pointer_ignores_app_shift(t):
    # The app set this shift, so it accounts for it itself.
    fullscreen(t, region(max=0, pos=0, shift=";0;500"), mouse="1003")
    got = [pointed_row(t, 20, 0.2), pointed_row(t, 20, 0.8)]
    assert got == [6, 6], got


# --- Checks that read pixels ----------------------------------------------

def px_scrollback(t):
    reset(t)
    t.write("\r\n".join(pattern(r) for r in range(100)))
    t.act(t.at(20, 6))
    base, total = t.shot("scrollback-0"), 0
    # Crosses a row boundary; every step must move by exactly its pixels.
    for i in range(1, 7):
        t.scroll(10)
        total += 10
        img = t.shot(f"scrollback-{total}")
        # The strip above the grid's first row is empty while shifted.
        skip = total % t.ch
        same(img[max(total, skip):], base[:-max(total, skip)], f"scrolled {total}px")
    t.scroll(-total)
    same(t.shot("scrollback-back"), base, "scrolled back")


def px_scrollback_ends(t):
    reset(t)
    t.write("\r\n".join(pattern(r) for r in range(100)))
    t.act(t.at(20, 6))
    base = t.shot("end-bottom")
    t.scroll(-10)
    same(t.shot("end-bottom-past"), base, "past the bottom")
    t.scroll(t.ch * 500)
    top = t.shot("end-top")
    t.scroll(10)
    same(t.shot("end-top-past"), top, "past the top")
    assert not np.array_equal(top, base), "never left the bottom"


def region_moved(t, img, plain, dy, dx=0):
    """The region shows `plain` shifted by (dx, dy); all else is untouched."""
    y0, y1, x0 = TOP * t.ch, BOTTOM * t.ch, LEFT * t.cw
    x1 = (RIGHT if dx else RIGHT + 1) * t.cw
    same(img[y0:y1, x0:x1], plain[y0 + dy:y1 + dy, x0 + dx:x1 + dx], f"region moved {dx},{dy}")
    outer = (RIGHT + 1) * t.cw
    for part, sl in {"above": np.s_[:y0], "below": np.s_[y1 + t.ch:],
                     "left": np.s_[:, :x0], "right": np.s_[:, outer:]}.items():
        same(img[sl], plain[sl], f"{part} the region")


def px_region_scroll(t):
    fullscreen(t)
    plain = t.shot("region-plain")
    t.write(region())
    region_moved(t, t.shot("region-0"), plain, 0)
    t.act(t.at(20, 6))
    for total in (10, 20, 30):
        t.scroll(-10)
        region_moved(t, t.shot(f"region-{total}"), plain, total)


def px_region_ack(t):
    fullscreen(t)
    plain = t.shot("ack-plain")
    t.write(region(pos=10))
    got = buttons(t.act(t.at(20, 6), ("scroll", 0, -(t.ch + 10))))
    assert got == [65], got
    # The app reports the move but its cells here stay put, so only the
    # part of a row left over should show.
    t.write(region(pos=11))
    region_moved(t, t.shot("ack-after"), plain, 10)


def px_region_shift(t):
    fullscreen(t)
    plain = t.shot("shift-plain")
    t.write(region(max=0, pos=0, shift=";500;500"))
    region_moved(t, t.shot("shift-half"), plain, t.ch // 2, t.cw // 2)


def main():
    here = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser()
    ap.add_argument("--app", type=Path, default=here / "builds/current")
    ap.add_argument("--out", type=Path, help="keep screenshots and the log here")
    args = ap.parse_args()
    failed = skipped = 0
    with tempfile.TemporaryDirectory(prefix="smooth-", dir="/tmp") as tmp:
        out = args.out or Path(tmp)
        out.mkdir(parents=True, exist_ok=True)
        t = Term(args.app.resolve(), Path(tmp), out)
        try:
            print(f"{args.app.resolve().name}: cell {t.cw}x{t.ch}px")
            for name, fn in list(globals().items()):
                if not name.startswith(("test_", "px_")):
                    continue
                if name.startswith("px_") and not t.can_capture:
                    print(f"SKIP {name}: no Screen Recording permission")
                    skipped += 1
                    continue
                try:
                    fn(t)
                    print(f"ok   {name}")
                except subprocess.CalledProcessError as e:
                    print(f"FAIL {name}: {(e.stderr or b'').decode().strip() or e}")
                    failed += 1
                except (AssertionError, TimeoutError, subprocess.SubprocessError) as e:
                    print(f"FAIL {name}: {e or type(e).__name__}")
                    failed += 1
        finally:
            t.close()
    print(f"{failed} failed, {skipped} skipped")
    sys.exit(1 if failed else 2 if skipped else 0)


if __name__ == "__main__":
    main()
