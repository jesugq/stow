#!/usr/bin/env python3

"""Start the afk panes after the host is known to be compatible.

The kitty graphics query must return OK, except on hosts that never
reply. Inside tmux the query is wrapped so the outer terminal can see
it. tmux must own the session and must pass APC sequences through.
macOS also needs camera access, because a pointer exit records video.
"""

import os
import random
import shlex
import subprocess
import sys
import termios
import time
import tty
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "share"))

from afk_sync import kitty_graphics_query_ok

ROOT = Path(__file__).resolve().parent
THINK = ROOT / "think"
MESSAGES = THINK / "actioning.txt"
NAMES = THINK / "teammates.txt"
REASONING = THINK / "reasoning.txt"
PROTIPS = THINK / "protiping.txt"
WALLPAPER = ROOT / "emoji" / "emoji_wallpaper.py"
THINKING = THINK / "thinking_base.py"
GOL = ROOT / "mouse" / "gol.py"
CAM = ROOT / "mouse" / "cam.py"
# a=q is the probe. q=0 asks for a reply. DA follows so a silent host
# still ends the wait. Kitty documents this pair.
QUERY = b"\033_Gi=31,s=1,v=1,a=q,q=0,t=d,f=24;AAAA\033\\"
DA = b"\033[c"
QUERY_WAIT = 1.0


def fail(message):
    sys.stderr.write(f"afk: {message}\n")
    raise SystemExit(1)


def require_files():
    for path in (MESSAGES, NAMES, REASONING, PROTIPS):
        if not path.is_file():
            fail(f"{path}: No such file or directory")
        if path.stat().st_size == 0:
            fail(f"{path}: file is empty")


def require_tmux():
    if not os.environ.get("TMUX"):
        fail("start afk inside a tmux session")
    try:
        text = subprocess.check_output(
            ["tmux", "show-options", "-gv", "allow-passthrough"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        fail("tmux allow-passthrough is off")
    if text not in {"on", "all"}:
        fail("tmux allow-passthrough is off")


def passthrough(blob):
    if not os.environ.get("TMUX"):
        return blob
    return b"\033Ptmux;" + blob.replace(b"\033", b"\033\033") + b"\033\\"


def kitty_graphics():
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        return False
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd, when=termios.TCSANOW)
        attrs = termios.tcgetattr(fd)
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        os.write(fd, passthrough(QUERY + DA))
        deadline = time.monotonic() + QUERY_WAIT
        buf = b""
        while time.monotonic() < deadline:
            chunk = os.read(fd, 256)
            if chunk:
                buf += chunk
                if b";OK" in buf:
                    return True
                if b"ERROR" in buf and b"\033_G" in buf:
                    return False
                if b"\033[?" in buf and buf.rstrip().endswith(b"c"):
                    return False
            else:
                time.sleep(0.02)
        return False
    except OSError:
        return False
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, old)
        os.close(fd)


def require_graphics():
    if not kitty_graphics_query_ok():
        return
    if not kitty_graphics():
        fail("terminal does not support the kitty graphics protocol")


def require_camera():
    if sys.platform != "darwin":
        return
    result = subprocess.run([sys.executable, str(CAM), "authorize"])
    if result.returncode != 0:
        fail("camera access denied")


def pane_tmux_side(side, argv):
    if side == "left":
        flags = ["-h", "-b", "-l", "33%", "-P", "-F", "#{pane_id}"]
    elif side == "right":
        flags = ["-h", "-l", "33%", "-P", "-F", "#{pane_id}"]
    else:
        raise SystemExit(2)
    command = " ".join(shlex.quote(str(part)) for part in argv)
    pane = subprocess.check_output(
        ["tmux", "split-window", *flags, command],
        text=True,
    ).strip()
    subprocess.run(["tmux", "select-pane", "-t", pane], check=False)
    return pane


def run_linux(argv):
    raise SystemExit(subprocess.call(argv))


def run_macos(wallpaper, pane):
    wall = subprocess.Popen(wallpaper)
    poll = subprocess.Popen(
        [sys.executable, str(GOL), str(wall.pid), pane],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    wall.wait()
    poll.terminate()
    try:
        poll.wait(timeout=0.4)
    except subprocess.TimeoutExpired:
        poll.kill()
        poll.wait()


def main():
    require_tmux()
    require_graphics()
    require_camera()
    require_files()
    side = random.choice(("left", "right"))
    pane = pane_tmux_side(
        side,
        [THINKING, MESSAGES, NAMES, REASONING, PROTIPS],
    )
    wallpaper = [sys.executable, str(WALLPAPER)]
    if not sys.platform.startswith("darwin"):
        run_linux(wallpaper)
        return
    run_macos(wallpaper, pane)


if __name__ == "__main__":
    main()
