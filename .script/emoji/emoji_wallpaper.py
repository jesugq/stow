#!/usr/bin/env python3

"""Bouncing Slack emoji for the afk main pane.

Replaces drift. Thirty images, each with its name and author drawn into
the bitmap, move on the same 120 Hz clock as the thinking pane. Still
images are one PNG. A GIF is uploaded as graphics-protocol frames.
The wallpaper loop picks the frame. The pointer watch lives in gol.py.
"""

import base64
import io
import os
import random
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import tty
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "share"))

from afk_sync import SYNC_OFF, SYNC_ON, TARGET_FPS, FrameClock
from PIL import Image, ImageDraw, ImageFont, ImageSequence

ORIGIN = "https://emoji.slack-edge.com/"
ROOT = Path(__file__).resolve().parent
COUNT = 30
SPRITE = 100
LABEL_SIZE = 24
LABEL_LINE = 32
LABEL_GAP = 8
LABEL_MAX_W = 440
# One card for every emoji. The JS wrap is this wide once the pane can hold it.
CARD_W = LABEL_MAX_W
CARD_H = SPRITE + LABEL_GAP + LABEL_LINE * 2
MAX_GIF_FRAMES = 48
# Above the green fill. Emoji cards use higher ids, so they stay in front.
BG_Z = 1
CANVAS = (9, 53, 53, 255)
CHIP = (9, 51, 90, int(0.72 * 255))
NAME_COLOR = (255, 247, 234, 255)
AUTHOR_COLOR = (255, 233, 174, 255)
# p5 adds this velocity once per draw. Its default rate is 60. This loop
# paints at TARGET_FPS, so each tick moves that fraction of a sketch step.
SKETCH_FPS = 60
STEP = SKETCH_FPS / TARGET_FPS
# Same row the thinking pane uses. The counter stays at the right.
HUD_ROWS = 1
HUD_RGB = (178, 178, 182)

_stop = False
_resize = False


def _handle_stop(_signum, _frame):
    global _stop
    _stop = True


def _handle_resize(_signum, _frame):
    global _resize
    _resize = True


class QuitKey:
    """cbreak read on this pane, same idea as the thinking pane's q."""

    def __init__(self):
        self.fd = None
        self.settings = None
        try:
            self.fd = os.open("/dev/tty", os.O_RDONLY | os.O_NONBLOCK)
            self.settings = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        except (OSError, termios.error):
            self.close()

    def pressed(self):
        if self.fd is None:
            return False
        try:
            data = os.read(self.fd, 64)
        except (BlockingIOError, OSError):
            return False
        return b"q" in data.lower()

    def close(self):
        if self.fd is None:
            return
        if self.settings is not None:
            try:
                termios.tcsetattr(self.fd, termios.TCSADRAIN, self.settings)
            except termios.error:
                pass
        os.close(self.fd)
        self.fd = None
        self.settings = None


def load_catalog(path):
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line.startswith('["'):
            continue
        parts = []
        index = 0
        while index < len(line):
            if line[index] != '"':
                index += 1
                continue
            end = line.find('"', index + 1)
            if end < 0:
                break
            parts.append(line[index + 1 : end])
            index = end + 1
        if len(parts) >= 3:
            rows.append((parts[0], parts[1], parts[2]))
    return rows


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "emoji-wallpaper"})
    with urllib.request.urlopen(request, timeout=3) as response:
        return response.read()


def contain(image):
    """Fit the glyph in the 100 box. Pillow thumbnail will not grow it.

    `resize` does. The long side becomes 100. The short side keeps its
    ratio. A source that is already 100 on its long side stays put.
    """
    image = image.convert("RGBA")
    if image.width < 1 or image.height < 1:
        return Image.new("RGBA", (SPRITE, SPRITE), (0, 0, 0, 0))
    scale = min(SPRITE / image.width, SPRITE / image.height)
    if scale != 1:
        width = max(1, int(round(image.width * scale)))
        height = max(1, int(round(image.height * scale)))
        image = image.resize((width, height), Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (SPRITE, SPRITE), (0, 0, 0, 0))
    canvas.paste(image, ((SPRITE - image.width) // 2, (SPRITE - image.height) // 2), image)
    return canvas


def _blank(image):
    """True when the sprite has no visible pixel.

    A trailing GIF frame is often empty. Uploading it clears the card
    for that gap. The emoji underneath then shows in the same cells.
    """
    alpha = image.getextrema()[3]
    return alpha[1] == 0


def decode(data):
    image = Image.open(io.BytesIO(data))
    image.load()
    total = getattr(image, "n_frames", 1) or 1
    if total <= 1:
        return [(contain(image), 0)]
    # Pillow already pastes each frame onto the GIF canvas, at the
    # frame's own offset, and applies the previous frame's disposal.
    # Compositing that result onto a second canvas keeps the older
    # pose visible through transparent pixels.
    frames = []
    for frame in ImageSequence.Iterator(image):
        if len(frames) >= MAX_GIF_FRAMES:
            break
        duration = int(frame.info.get("duration") or 40)
        if duration < 1:
            duration = 40
        shown = contain(frame.copy())
        if _blank(shown):
            if frames:
                prev, delay = frames[-1]
                frames[-1] = (prev, delay + duration)
            continue
        frames.append((shown, duration))
    return frames or [(contain(image), 0)]


def load_font(bold):
    name = "MapleMono-NF-SemiBold.ttf" if bold else "MapleMono-NF-Regular.ttf"
    path = Path.home() / "Library" / "Fonts" / name
    if path.exists():
        return ImageFont.truetype(str(path), LABEL_SIZE)
    return ImageFont.load_default()


def ellipsize(draw, font, text, limit):
    if not text or draw.textlength(text, font=font) <= limit:
        return text
    mark = "…"
    while text and draw.textlength(text + mark, font=font) > limit:
        text = text[:-1]
    return text + mark if text else ""


def chip(draw, width, text, font, top, color):
    if not text:
        return
    text_w = draw.textlength(text, font=font)
    box_w = min(width, text_w + 20)
    left = (width - box_w) / 2
    draw.rounded_rectangle(
        (left, top, left + box_w, top + LABEL_LINE),
        radius=10,
        fill=CHIP,
    )
    draw.text((width / 2, top + LABEL_LINE / 2), text, font=font, fill=color, anchor="mm")


def compose(frames, name, author, name_font, author_font):
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    limit = LABEL_MAX_W - 20
    name = ellipsize(probe, name_font, name, limit)
    author = ellipsize(probe, author_font, author, limit)
    width = CARD_W
    height = CARD_H
    cards = []
    for frame, duration in frames:
        card = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        card.paste(frame, ((width - SPRITE) // 2, 0), frame)
        draw = ImageDraw.Draw(card)
        chip(draw, width, name, name_font, SPRITE + LABEL_GAP, NAME_COLOR)
        chip(draw, width, author, author_font, SPRITE + LABEL_GAP + LABEL_LINE, AUTHOR_COLOR)
        cards.append((png_bytes(card), duration, width, height))
    return cards


def png_bytes(image):
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def plausible_cell(cell_w, cell_h):
    return cell_w is not None and cell_h is not None and 4 <= cell_w <= 128 and 4 <= cell_h <= 128


def geometry():
    """Pane size in cells, and one cell in pixels.

    The pty pixel fields sometimes repeat the column count. Dividing those
    by the columns yields a 1px cell, the bounce box collapses, and every
    sprite pins to the first cell. tmux's cell size is the one Ghostty
    uses. Ask for this pane, not whichever pane has focus.
    """
    cols = rows = None
    cell_w = cell_h = None
    try:
        import fcntl

        packed = fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, struct.pack("HHHH", 0, 0, 0, 0))
        irows, icols, xpix, ypix = struct.unpack("HHHH", packed)
        if icols and irows:
            cols, rows = icols, irows
        if icols and irows and xpix and ypix:
            guess_w = xpix / icols
            guess_h = ypix / irows
            if plausible_cell(guess_w, guess_h):
                cell_w, cell_h = guess_w, guess_h
    except (OSError, ImportError):
        pass
    pane = os.environ.get("TMUX_PANE")
    if pane:
        try:
            text = subprocess.check_output(
                [
                    "tmux",
                    "display-message",
                    "-t",
                    pane,
                    "-p",
                    "#{pane_width} #{pane_height} #{window_cell_width} #{window_cell_height}",
                ],
                text=True,
            )
            tcols, trows, tcw, tch = (int(float(part)) for part in text.split())
            if tcols and trows:
                cols, rows = tcols, trows
            if plausible_cell(tcw, tch):
                cell_w, cell_h = float(tcw), float(tch)
        except (OSError, ValueError, subprocess.CalledProcessError):
            pass
    if not cols or not rows:
        size = shutil.get_terminal_size((80, 24))
        cols, rows = size.columns, size.lines
    if not plausible_cell(cell_w, cell_h):
        cell_w, cell_h = 9.0, 20.0
    return cols, rows, cell_w, cell_h


def pane_origin():
    """Terminal cell of this pane's top-left, 0-based.

    A graphics passthrough is drawn at the outer terminal cursor. tmux does
    not apply the pane offset to that cursor. The status line, when it sits
    on top, is also outside the window grid.
    """
    pane = os.environ.get("TMUX_PANE")
    if not pane:
        return 0, 0
    try:
        text = subprocess.check_output(
            [
                "tmux",
                "display-message",
                "-t",
                pane,
                "-p",
                "#{pane_left} #{pane_top} #{window_height} #{client_height} #{status-position}",
            ],
            text=True,
        ).split()
        left, top, win_h, client_h = (int(float(part)) for part in text[:4])
        position = text[4] if len(text) > 4 else "bottom"
    except (OSError, ValueError, subprocess.CalledProcessError, IndexError):
        return 0, 0
    extra = client_h - win_h
    if position != "top" or extra < 0 or extra > 6:
        extra = 0
    return left, top + extra


def cell_of(px, py, cell_w, cell_h, cols, rows):
    if px < 0:
        px = 0
    if py < 0:
        py = 0
    col = int(px // cell_w)
    row = int(py // cell_h)
    origin_x = int(px - col * cell_w)
    origin_y = int(py - row * cell_h)
    # The protocol ignores an offset that is not smaller than the cell.
    max_x = max(0, int(cell_w) - 1)
    max_y = max(0, int(cell_h) - 1)
    if origin_x > max_x:
        origin_x = max_x
    if origin_y > max_y:
        origin_y = max_y
    if col < 0:
        col = 0
    if row < 0:
        row = 0
    if col >= cols:
        col = cols - 1
    if row >= rows:
        row = rows - 1
    return col + 1, row + 1, origin_x, origin_y


class Terminal:
    def __init__(self, out):
        self.out = out
        self.tmux = bool(os.environ.get("TMUX"))
        self.origin_col = 0
        self.origin_row = 0

    def set_origin(self, origin):
        self.origin_col, self.origin_row = origin

    def raw(self, data):
        self.out.write(data)

    def graphics(self, control, payload=None):
        chunks = []
        if payload is None:
            chunks.append(f"\033_G{control},q=2\033\\".encode())
        else:
            encoded = base64.b64encode(payload)
            offset = 0
            first = True
            while True:
                piece = encoded[offset : offset + 4096]
                offset += 4096
                more = 1 if offset < len(encoded) else 0
                if first:
                    ctrl = f"{control},q=2,m={more}"
                    first = False
                elif control.startswith("a=f"):
                    ctrl = f"a=f,q=2,m={more}"
                else:
                    ctrl = f"q=2,m={more}"
                chunks.append(f"\033_G{ctrl};".encode() + piece + b"\033\\")
                if more == 0:
                    break
        blob = b"".join(chunks)
        if self.tmux:
            blob = b"\033Ptmux;" + blob.replace(b"\033", b"\033\033") + b"\033\\"
        self.out.write(blob)

    def upload(self, frames, image_id):
        png, duration, width, height = frames[0]
        self.graphics(f"a=t,f=100,i={image_id}", png)
        if len(frames) == 1:
            return width, height
        for png, gap, _width, _height in frames[1:]:
            self.graphics(f"a=f,f=100,i={image_id},z={gap}", png)
        root = frames[0][1] or frames[1][1]
        # Stay stopped. The wallpaper loop sets `c`. A running loop
        # would advance on the terminal clock, between paints.
        self.graphics(f"a=a,i={image_id},r=1,z={root}")
        self.graphics(f"a=a,i={image_id},s=1")
        return width, height

    def control_bytes(self, control):
        return f"\033_G{control},q=2\033\\".encode()

    def place_bytes(self, image_id, col, row, x, y, z, cols=None, rows=None, placement=1):
        extra = ""
        if cols:
            extra += f",c={cols}"
        if rows:
            extra += f",r={rows}"
        # Cursor and placement share one passthrough. A bare cursor move
        # stays inside tmux, and every image then lands on the first cell.
        abs_row = self.origin_row + row
        abs_col = self.origin_col + col
        cup = f"\033[{abs_row};{abs_col}H".encode()
        apc = (
            f"\033_Ga=p,i={image_id},p={placement},X={x},Y={y},z={z},C=1{extra},q=2\033\\"
        ).encode()
        return cup + apc

    def place(self, image_id, col, row, x, y, z, cols=None, rows=None):
        self.write_passthrough(self.place_bytes(image_id, col, row, x, y, z, cols, rows))

    def write_passthrough(self, blob):
        if blob and self.tmux:
            blob = b"\033Ptmux;" + blob.replace(b"\033", b"\033\033") + b"\033\\"
        if blob:
            self.out.write(blob)

    def present(self, commands, extra=b""):
        """One terminal frame for every wallpaper tick.

        Mode 2026 has to reach Ghostty. A CSI written to tmux starts
        tmux sync and does not hold the passthrough. Ghostty then paints
        each placement as it arrives. Each emoji keeps its own placement id.
        """
        blob = SYNC_ON.encode() + b"".join(commands) + SYNC_OFF.encode()
        self.write_passthrough(blob)
        if extra:
            self.out.write(extra)

    def delete_all(self):
        self.graphics("a=d")

    def conceal(self):
        # Drop placements. Keep the image bytes for the next show.
        self.graphics("a=d,d=a")


def prepare(rows, quit_key):
    name_font = load_font(True)
    author_font = load_font(False)
    picked = random.sample(rows, k=min(COUNT, len(rows)))

    def one(row):
        path, name, author = row
        data = fetch(ORIGIN + path)
        return compose(decode(data), name, author, name_font, author_font)

    ready = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(one, row) for row in picked]
        for future in as_completed(futures):
            if quit_key.pressed():
                global _stop
                _stop = True
                break
            try:
                ready.append(future.result())
            except Exception:
                continue
    return ready


def bounds(sprite, pane_w, pane_h):
    half_x = sprite["w"] / 2
    top = SPRITE / 2
    bottom = pane_h - SPRITE / 2 - (sprite["h"] - SPRITE)
    right = pane_w - half_x
    if bottom < top:
        bottom = top
    if right < half_x:
        right = half_x
    return half_x, right, top, bottom


def arm_anim(sprite, frames):
    """Frame gaps for one emoji. The wallpaper loop advances them.

    A still image has one gap of 0. The terminal does not play the GIF.
    """
    durations = [max(0, int(gap)) for _png, gap, _w, _h in frames]
    sprite["durations"] = durations
    sprite["anim_total"] = sum(durations)
    sprite["anim_ms"] = 0.0
    sprite["anim_frame"] = 1


def advance_anim(sprite, step_ms):
    """1-based frame to show, or None when the current frame stays.

    The index never leaves this emoji's frames. The cycle returns to
    frame 1 instead of borrowing the next image.
    """
    durations = sprite.get("durations") or ()
    total = sprite.get("anim_total") or 0
    if len(durations) < 2 or total <= 0:
        return None
    sprite["anim_ms"] = (sprite["anim_ms"] + step_ms) % total
    acc = 0.0
    index = 1
    for number, gap in enumerate(durations, start=1):
        acc += gap
        if sprite["anim_ms"] < acc:
            index = number
            break
    if index == sprite["anim_frame"]:
        return None
    sprite["anim_frame"] = index
    return index


def spawn(width, height, pane_w, pane_h):
    sprite = {
        "x": 0.0,
        "y": 0.0,
        "vx": random.uniform(-3, 3),
        "vy": random.uniform(-3, 3),
        "w": width,
        "h": height,
    }
    half_x, right, top, bottom = bounds(sprite, pane_w, pane_h)
    sprite["x"] = random.uniform(half_x, right)
    sprite["y"] = random.uniform(top, bottom)
    return sprite


def step(sprite, pane_w, pane_h):
    # Fixed sketch step. A late frame must not fling the sprite.
    sprite["x"] += sprite["vx"] * STEP
    sprite["y"] += sprite["vy"] * STEP
    half_x, right, top, bottom = bounds(sprite, pane_w, pane_h)
    if sprite["x"] < half_x:
        sprite["x"] = half_x
        sprite["vx"] = abs(sprite["vx"])
    elif sprite["x"] > right:
        sprite["x"] = right
        sprite["vx"] = -abs(sprite["vx"])
    if sprite["y"] < top:
        sprite["y"] = top
        sprite["vy"] = abs(sprite["vy"])
    elif sprite["y"] > bottom:
        sprite["y"] = bottom
        sprite["vy"] = -abs(sprite["vy"])


def pane_pixels(cols, rows, cell_w, cell_h):
    return max(1, int(round(cols * cell_w))), max(1, int(round(rows * cell_h)))


def pane_state():
    """Whether this pane's tmux window is on screen.

    `shown` means the window is current. `hidden` means another window is
    current. `gone` means the pane id no longer exists. None means tmux
    did not answer in time. The caller keeps the previous answer.
    """
    pane = os.environ.get("TMUX_PANE")
    if not pane:
        return "shown"
    try:
        text = subprocess.check_output(
            ["tmux", "display-message", "-t", pane, "-p", "#{window_active}"],
            text=True,
            timeout=0.05,
        ).strip()
    except subprocess.TimeoutExpired:
        return None
    except (OSError, subprocess.CalledProcessError):
        return "gone"
    if text == "1":
        return "shown"
    return "hidden"


class WindowWatch:
    """tmux window check off the animation clock.

    `display-message` is a process spawn. Calling it from the frame loop
    stalls every sprite, the way a slow spinner used to stall the thinking
    pane. This thread stores the latest answer. The frame loop only reads it.
    """

    def __init__(self):
        self.state = "shown"
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="emoji-window", daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop:
            state = pane_state()
            if state is not None:
                self.state = state
            time.sleep(0.5)

    def close(self):
        self._stop = True


def wipe_client():
    """Delete images on the visible terminal.

    A hidden pane's bytes stay in that pane. The stuck images are already
    on the client tty. The delete goes there.
    """
    try:
        tty = subprocess.check_output(
            ["tmux", "display-message", "-p", "#{client_tty}"],
            text=True,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return
    if not tty.startswith("/dev/tty"):
        return
    try:
        fd = os.open(tty, os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        return
    try:
        os.write(fd, b"\033_Ga=d,d=a,q=2\033\\")
    except OSError:
        pass
    finally:
        os.close(fd)


def protocol_box(cols, rows, cell_w, cell_h):
    """Pixel box Kitty will accept inside this pane.

    Row 1 is the FPS counter. Kitty hides a placement that runs past the
    pane. One free cell on the right and the bottom keeps that check true.
    The image then stays visible while the other pane is open.
    """
    fit_cols = cols if cols < 2 else cols - 1
    body = rows - HUD_ROWS
    if body < 1:
        body = 1
    fit_rows = body if body < 2 else body - 1
    width, height = pane_pixels(fit_cols, fit_rows, cell_w, cell_h)
    return width, height, fit_cols, fit_rows


def shared_card(pane_w, pane_h):
    """One pixel size for every emoji, matching the JS wrap."""
    width, height = CARD_W, CARD_H
    if width <= pane_w and height <= pane_h:
        return width, height
    scale = min(pane_w / width, pane_h / height)
    return max(1, int(round(width * scale))), max(1, int(round(height * scale)))


def fit_frames(frames, width, height):
    fitted = []
    for png, duration, cur_w, cur_h in frames:
        if cur_w == width and cur_h == height:
            fitted.append((png, duration, width, height))
            continue
        image = Image.open(io.BytesIO(png)).convert("RGBA")
        image = image.resize((width, height), Image.Resampling.LANCZOS)
        fitted.append((png_bytes(image), duration, width, height))
    return fitted


def pane_cells():
    """Columns and rows of this pane, the same read the thinking pane uses."""
    size = shutil.get_terminal_size((80, 24))
    return size.columns, size.lines


def fill_pane(out):
    """Paint the dark green across the whole pane.

    A resize leaves new cells on the default background. Erase fills
    only the cells that exist now, and only after this color is set.
    """
    red, green, blue, _alpha = CANVAS
    out.write(f"\033[48;2;{red};{green};{blue}m\033[2J\033[H".encode())


def paint_background(image, pane_w, pane_h):
    """Fit the cropped file inside the pane.

    The terminal green fills the rest. The caller pins this bitmap to the
    bottom-right, above that fill.
    """
    iw, ih = image.size
    scale = min(pane_w / iw, pane_h / ih)
    width = max(1, min(pane_w, int(round(iw * scale))))
    height = max(1, min(pane_h, int(round(ih * scale))))
    return image.resize((width, height), Image.Resampling.LANCZOS)


def show_background(term, image_id, source, cols, rows, cell_w, cell_h):
    pane_w, pane_h, fit_cols, fit_rows = protocol_box(cols, rows, cell_w, cell_h)
    plate = paint_background(source, pane_w, pane_h)
    # Drop the previous placement. A resize must not keep a wider image.
    term.graphics(f"a=d,d=i,i={image_id}")
    term.upload([(png_bytes(plate), 0, plate.width, plate.height)], image_id)
    img_cols = max(1, min(fit_cols, int(round(plate.width / cell_w))))
    img_rows = max(1, min(fit_rows, int(round(plate.height / cell_h))))
    # Right and bottom of the free-cell box. Row 1 is the counter.
    # The last cell stays empty.
    col = max(1, cols - img_cols)
    row = max(1 + HUD_ROWS, rows - img_rows)
    term.place(image_id, col, row, 0, 0, BG_Z, img_cols, img_rows)


def paint_fps(cols, fps, shown_label, shown_cols):
    """Dim frame rate on row 1, at the right, on the pane green.

    The thinking pane uses the same smoothing and the same gray. The
    bytes are empty when the rounded number and the width are unchanged.
    A reset before the erase paints the row in the default black.
    """
    label = f"{max(0, int(fps + 0.5))} fps"
    if label == shown_label and cols == shown_cols:
        return b"", shown_label, shown_cols
    if cols < 1:
        return b"", shown_label, shown_cols
    if len(label) >= cols:
        text = label[:cols]
    else:
        text = (" " * (cols - len(label))) + label
    red, green, blue = HUD_RGB
    bg_r, bg_g, bg_b, _alpha = CANVAS
    payload = (
        f"\033[1;1H\033[48;2;{bg_r};{bg_g};{bg_b}m"
        f"\033[38;2;{red};{green};{blue}m\033[2K{text}\033[0m"
    ).encode()
    return payload, label, cols


def queue_move(term, commands, sprite, image_id, col, row, origin_x, origin_y, force):
    """Move this emoji in the placement that belongs to it.

    The placement id is the image id. Every emoji has a different id.
    A move replaces that slot. The id does not toggle. A second emoji
    cannot write it.
    """
    placed = (col, row, origin_x, origin_y)
    if sprite.get("placed") == placed and not force:
        return
    slot = sprite.get("id", image_id)
    commands.append(
        term.place_bytes(slot, col, row, origin_x, origin_y, slot, placement=slot)
    )
    sprite["pin"] = slot
    sprite["placed"] = placed


def release_pins(term, sprites):
    """Drop this emoji's placement. The image id stays.

    The next show places that same id again. A missing pin is a no-op.
    """
    for image_id, sprite, _frames in sprites:
        if sprite.pop("pin", None):
            term.graphics(f"a=d,d=i,i={image_id},p={image_id}")
        sprite.pop("placed", None)


def main():
    global _stop
    catalog = ROOT / "emojis.js"
    if not catalog.is_file():
        sys.stderr.write(f"emoji wallpaper: {catalog}: No such file or directory\n")
        return 1
    rows = load_catalog(catalog)
    if len(rows) < 1:
        sys.stderr.write(f"emoji wallpaper: {catalog}: no emoji rows\n")
        return 1
    if not sys.stdout.isatty():
        sys.stderr.write("emoji wallpaper: stdout is not a terminal\n")
        return 1

    out = sys.stdout.buffer
    term = Terminal(out)
    quit_key = QuitKey()
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGWINCH, _handle_resize)
    # Dark green pane. The cropped file is drawn on top of this fill.
    out.write(b"\033[?1049h\033[?25l")
    fill_pane(out)
    out.flush()
    try:
        cards = prepare(rows, quit_key)
        if _stop:
            return 0
        if not cards:
            sys.stderr.write("emoji wallpaper: no images loaded\n")
            return 1
        background = ROOT / "sp-green-background.png"
        background_id = None
        background_image = None
        if background.is_file():
            background_id = 1
            with Image.open(background) as image:
                background_image = image.convert("RGBA")
        sprites = []
        next_id = 2
        cols, rows_n, cell_w, cell_h = geometry()
        term.set_origin(pane_origin())
        # Same box the background can occupy. The last cell is outside it.
        play_w, play_h, play_cols, play_rows = protocol_box(cols, rows_n, cell_w, cell_h)
        card_w, card_h = shared_card(play_w, play_h)
        for frames in cards:
            if _stop or quit_key.pressed():
                return 0
            image_id = next_id
            next_id += 1
            fitted = fit_frames(frames, card_w, card_h)
            width, height = term.upload(fitted, image_id)
            sprite = spawn(width, height, play_w, play_h)
            sprite["id"] = image_id
            arm_anim(sprite, fitted)
            sprites.append((image_id, sprite, frames))
        if background_image is not None:
            show_background(term, background_id, background_image, cols, rows_n, cell_w, cell_h)
        out.flush()

        clock = FrameClock()
        window = WindowWatch()
        shown = True
        fps = 0.0
        frame_at = time.monotonic()
        hud_label = None
        hud_cols = None
        seen_w, seen_h = cols, rows_n
        while not _stop:
            now = time.monotonic()
            dt = now - frame_at
            frame_at = now
            if dt > 0.001:
                inst = 1.0 / dt
                fps = inst if fps <= 0.0 else fps * 0.85 + inst * 0.15
            if quit_key.pressed():
                break
            # This number is the wallpaper loop, including the 120 Hz sleep.
            # GIF gaps stay in the terminal animation. They do not sleep this loop.
            state = window.state
            if state == "gone":
                term.conceal()
                wipe_client()
                out.flush()
                break
            if state == "hidden" and shown:
                term.conceal()
                wipe_client()
                out.flush()
                shown = False
            elif state == "shown" and not shown:
                shown = True
                release_pins(term, sprites)
                if background_image is not None:
                    show_background(
                        term, background_id, background_image, cols, rows_n, cell_w, cell_h
                    )
            if not shown:
                clock.wait()
                continue
            global _resize
            width, height = pane_cells()
            # The thinking pane reads the size every frame. SIGWINCH alone
            # can run before the pane size changes, and the green fill
            # then stays the old rectangle.
            if _resize or (width, height) != (seen_w, seen_h):
                new_cols, new_rows, new_cw, new_ch = geometry()
                changed = (new_cols, new_rows, new_cw, new_ch) != (
                    cols,
                    rows_n,
                    cell_w,
                    cell_h,
                )
                lagged = (width, height) != (seen_w, seen_h) and not changed
                if lagged:
                    _resize = True
                else:
                    _resize = False
                    seen_w, seen_h = width, height
                if changed:
                    cols, rows_n, cell_w, cell_h = new_cols, new_rows, new_cw, new_ch
                    term.set_origin(pane_origin())
                    play_w, play_h, play_cols, play_rows = protocol_box(
                        cols, rows_n, cell_w, cell_h
                    )
                    fill_pane(out)
                    hud_label = None
                    hud_cols = None
                    next_w, next_h = shared_card(play_w, play_h)
                    if (next_w, next_h) != (card_w, card_h):
                        card_w, card_h = next_w, next_h
                        for image_id, sprite, frames in sprites:
                            term.graphics(f"a=d,d=i,i={image_id}")
                            fitted = fit_frames(frames, card_w, card_h)
                            width, height = term.upload(fitted, image_id)
                            sprite["w"] = width
                            sprite["h"] = height
                            arm_anim(sprite, fitted)
                    release_pins(term, sprites)
                    if background_image is not None:
                        show_background(
                            term, background_id, background_image, cols, rows_n, cell_w, cell_h
                        )
            commands = []
            anim_ms = 1000.0 / TARGET_FPS
            for image_id, sprite, _frames in sprites:
                step(sprite, play_w, play_h)
                shown_frame = advance_anim(sprite, anim_ms)
                if shown_frame is not None:
                    # Set the frame before the new placement. The placement
                    # then shows this frame, not the one it replaced.
                    commands.append(term.control_bytes(f"a=a,i={image_id},c={shown_frame}"))
                left = sprite["x"] - sprite["w"] / 2
                top = sprite["y"] - SPRITE / 2
                col, row, origin_x, origin_y = cell_of(
                    left, top, cell_w, cell_h, play_cols, play_rows
                )
                row += HUD_ROWS
                queue_move(
                    term,
                    commands,
                    sprite,
                    image_id,
                    col,
                    row,
                    origin_x,
                    origin_y,
                    shown_frame is not None,
                )
            hud, hud_label, hud_cols = paint_fps(cols, fps, hud_label, hud_cols)
            if commands or hud:
                term.present(commands, hud)
                out.flush()
            clock.wait()
    finally:
        if "window" in locals():
            window.close()
        quit_key.close()
        term.conceal()
        wipe_client()
        term.delete_all()
        out.write(b"\033[0m" + SYNC_OFF.encode() + b"\033[?25h\033[?1049l")
        out.flush()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(0)
