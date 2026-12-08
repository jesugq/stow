#!/usr/bin/env python3

"""Start the afk panes after the host is known to be compatible.

Wezterm crashes or hangs on the wallpaper graphics. This process refuses
that terminal before it sends a protocol query. Ghostty and Kitty answer
the query. tmux must own the session and must pass APC sequences through.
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
from ctypes import c_char_p, c_int64, c_void_p, cdll
from pathlib import Path

ROOT = Path(__file__).resolve().parent
THINK = ROOT / "think"
MESSAGES = THINK / "actioning.txt"
NAMES = THINK / "teammates.txt"
REASONING = THINK / "reasoning.txt"
PROTIPS = THINK / "protiping.txt"
WALLPAPER = ROOT / "emoji" / "emoji_wallpaper.py"
THINKING = THINK / "thinking_base.py"
GOL = ROOT / "mouse" / "gol.py"
QUERY = b"\033_Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA\033\\"
QUERY_WAIT = 0.5
AUTH_DENIED = 2
AUTH_RESTRICTED = 1
AUTH_AUTHORIZED = 3
AUTH_UNDETERMINED = 0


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


def wezterm_host():
    program = os.environ.get("TERM_PROGRAM", "").lower()
    if program == "wezterm":
        return True
    for key in ("WEZTERM_PANE", "WEZTERM_UNIX_SOCKET", "WEZTERM_EXECUTABLE"):
        if os.environ.get(key):
            return True
    return False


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
        os.write(fd, QUERY)
        deadline = time.monotonic() + QUERY_WAIT
        buf = b""
        while time.monotonic() < deadline:
            chunk = os.read(fd, 256)
            if chunk:
                buf += chunk
                if b"\033\\" in buf:
                    return b";OK" in buf
            else:
                time.sleep(0.02)
        return False
    except OSError:
        return False
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, old)
        os.close(fd)


def require_graphics():
    if wezterm_host():
        fail("Wezterm hangs on kitty graphics; use Ghostty or Kitty")
    if not kitty_graphics():
        fail("terminal does not support the kitty graphics protocol")


def camera_status():
    cdll.LoadLibrary("/System/Library/Frameworks/Foundation.framework/Foundation")
    cdll.LoadLibrary("/System/Library/Frameworks/AVFoundation.framework/AVFoundation")
    objc = cdll.LoadLibrary("/usr/lib/libobjc.A.dylib")
    objc.objc_getClass.restype = c_void_p
    objc.objc_getClass.argtypes = [c_char_p]
    objc.sel_registerName.restype = c_void_p
    objc.sel_registerName.argtypes = [c_char_p]
    send_str = objc.objc_msgSend
    send_str.restype = c_void_p
    send_str.argtypes = [c_void_p, c_void_p, c_char_p]
    ns_string = objc.objc_getClass(b"NSString")
    utf8 = objc.sel_registerName(b"stringWithUTF8String:")
    media = send_str(ns_string, utf8, b"vide")
    send_status = objc.objc_msgSend
    send_status.restype = c_int64
    send_status.argtypes = [c_void_p, c_void_p, c_void_p]
    device = objc.objc_getClass(b"AVCaptureDevice")
    selector = objc.sel_registerName(b"authorizationStatusForMediaType:")
    return int(send_status(device, selector, media))


def require_camera():
    if sys.platform != "darwin":
        return
    try:
        status = camera_status()
    except OSError:
        fail("camera permission could not be read")
    if status == AUTH_AUTHORIZED:
        return
    if status == AUTH_UNDETERMINED:
        fail("grant camera access to the terminal in System Settings, then retry")
    if status in {AUTH_DENIED, AUTH_RESTRICTED}:
        fail("camera access denied")
    fail("camera permission could not be read")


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
