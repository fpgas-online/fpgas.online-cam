#!/usr/bin/env python3
"""The direct H.264 feed on TCP port 4444 (cam-feed.service), and that nothing done to it reaches the RTMP stream.

Runs the real gst-libcam.sh into a local nginx-rtmp, as tests/ci/e2e.py does, and beside it the command of
cam-feed.service. A subscriber to the RTMP stream notes when each frame arrives; its rate and its longest wait are
what the feed's clients must not change. Inside the tests/ci/Dockerfile image (see tests/README.md):

    uv run tests/ci/feed.py
"""
from __future__ import annotations

import re
import resource
import select
import shlex
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from e2e import REPO, RTMP, start_cam, start_nginx, stop, wait_for

FPS = 6
WIDTH, HEIGHT = 1280, 720
MAX_WAIT = 1.0  # between two frames at the RTMP subscriber; 1/6 s is normal


def check(ok: bool, what: str) -> None:
    print(f"[feed] {'ok' if ok else 'FAILED'}: {what}", flush=True)
    if not ok:
        raise SystemExit(1)


def start_feed(prefix: Path, setting: str = "ExecStart") -> subprocess.Popen:
    """A command of the unit, under the unit's limit on open files."""
    unit = (REPO / "cam-feed.service").read_text().replace("\\\n", "")
    files = int(re.search(r"^LimitNOFILE=(\d+)$", unit, re.M)[1])
    return subprocess.Popen(shlex.split(re.search(rf"^{setting}=(.*)$", unit, re.M)[1]),
                            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (files, files)),
                            stdout=(prefix / "feed.out").open("a"), stderr=subprocess.STDOUT)


def connect(host: str = "127.0.0.1", rcvbuf: int | None = None) -> socket.socket:
    s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    if rcvbuf:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
    s.settimeout(5)
    s.connect((host, 4444))
    return s


def answers() -> bool:
    connect().close()
    return True


def receive(s: socket.socket, secs: float) -> tuple[float, bytes]:
    """What arrives in secs from the first byte on, and how long that byte took."""
    t0 = time.monotonic()
    data = s.recv(65536)
    first = time.monotonic()
    while data and time.monotonic() - first < secs:
        more = s.recv(65536)
        if not more:
            raise SystemExit("[feed] FAILED: the server closed the connection")
        data += more
    return first - t0, data


def decode(path: Path, data: bytes) -> list[bytes]:
    """The pictures in a raw H.264 file, as RGB."""
    path.write_bytes(data)
    rgb = path.with_suffix(".rgb")
    subprocess.run(["gst-launch-1.0", "-q", "filesrc", f"location={path}", "!", "h264parse", "!", "openh264dec", "!",
                    "videoconvert", "!", "video/x-raw,format=RGB", "!", "filesink", f"location={rgb}"], check=True)
    raw, size = rgb.read_bytes(), WIDTH * HEIGHT * 3
    return [raw[i:i + size] for i in range(0, len(raw), size)]


def bars(picture: bytes) -> str:
    """The seven colours across the middle of videotestsrc's smpte picture: r, g and b, each on or off."""
    out = []
    for n in range(7):
        at = (HEIGHT // 2 * WIDTH + WIDTH * (2 * n + 1) // 14) * 3
        out.append("".join(c if v > 96 else "-" for c, v in zip("rgb", picture[at:at + 3])))
    return " ".join(out)


class Rtmp:
    """A subscriber to the RTMP stream: when each video frame arrived."""

    def __init__(self) -> None:
        self.frames: list[float] = []
        self.proc = subprocess.Popen(["gst-launch-1.0", "-q", "rtmpsrc", f"location={RTMP} live=1", "!", "fdsink"],
                                     stdout=subprocess.PIPE)
        threading.Thread(target=self.read, daemon=True).start()

    def read(self) -> None:
        flv = self.proc.stdout
        flv.read(13)  # the FLV header and the first back pointer
        while len(tag := flv.read(11)) == 11:
            body = flv.read(int.from_bytes(tag[1:4], "big") + 4)
            if tag[0] == 9 and body[1] == 1:  # video, and not the decoder configuration
                self.frames.append(time.monotonic())

    def check(self, since: float, what: str) -> None:
        now = time.monotonic()
        seen = [t for t in self.frames if t >= since]
        rate = len(seen) / (now - since)
        wait = max(b - a for a, b in zip([since, *seen], [*seen, now]))
        check(abs(rate - FPS) < 0.5 and wait < MAX_WAIT,
              f"RTMP {what}: {rate:.2f} frames/s over {now - since:.0f} s, longest wait {wait:.2f} s")


def held(feed: subprocess.Popen, port: int) -> bool:
    """Whether the feed still has the connection of the client on that port."""
    return f"pid={feed.pid}," in subprocess.run(["ss", "-tnpH", f"sport = :4444 and dport = :{port}"],
                                                capture_output=True, text=True, check=True).stdout


def main() -> int:
    prefix = Path(tempfile.mkdtemp(prefix="cam-feed-"))
    procs = [start_nginx(prefix)]
    try:
        wait_for("nginx rtmp", lambda: not socket.create_connection(("127.0.0.1", 11935), 1).close(), 15)
        cam, told = start_cam(prefix, "smpte", FPS, FPS)
        procs.append(cam)
        wait_for("READY=1 to systemd", lambda: "READY=1" in told, 60)
        check(start_feed(prefix, "ExecStartPre").wait(30) == 0, "the feed can have its port")
        feed = start_feed(prefix)
        procs.append(feed)
        wait_for("port 4444", answers, 15)
        video = subprocess.run(["ss", "-Hlun", "sport = :4444"], capture_output=True, text=True, check=True).stdout
        check([line.split()[3] for line in video.splitlines()] == ["127.0.0.1:4444"],
              "only this machine can send the feed its video")
        rtmp = Rtmp()
        procs.append(rtmp.proc)
        wait_for("RTMP subscriber", lambda: rtmp.frames, 15)

        for host in ("127.0.0.1", "::1"):
            with connect(host) as s:
                wait, data = receive(s, 3)
            pictures = decode(prefix / "feed.h264", data)
            check(wait < 1.5, f"{host}: the first bytes came after {wait:.2f} s (keyframes are 1 s apart)")
            check(len(pictures) >= 3 * FPS - 2, f"{host}: {len(pictures)} pictures decoded from 3 s")
            colours = bars(pictures[0])
            check(colours == "rgb rg- -gb -g- r-b r-- --b", f"{host}: the first one is the test picture ({colours})")

        since = time.monotonic()
        time.sleep(10)
        rtmp.check(since, "with nobody on the feed")

        # One that never reads, beside some that come and go, politely or not, and one that just watches.
        since, dogs = time.monotonic(), told.count("WATCHDOG=1")
        stuck, watcher = connect(rcvbuf=4096), connect()
        port, came, seen = stuck.getsockname()[1], 0, 0
        while held(feed, port) and time.monotonic() - since < 120 or time.monotonic() - since < 20:
            with connect() as s:
                if came % 3 == 1:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # close with a reset
                elif came % 10 == 0:
                    s.recv(1000)
            came += 1
            while select.select([watcher], [], [], 0.05)[0]:
                got = len(watcher.recv(65536))
                if not got:
                    check(False, "the client that watches is still served")
                seen += got
        took = time.monotonic() - since
        check(not held(feed, port), f"the client that never reads was disconnected within {took:.0f} s")
        check(seen > 0, f"the client that watches got {seen * 8 / took / 1000:.0f} kbit/s meanwhile")
        rtmp.check(since, f"with one client that never reads and {came} that came and went")
        check(told.count("WATCHDOG=1") > dogs + took / 4, "the script went on telling systemd that the stream is alive")
        stuck.close()
        watcher.close()

        since = time.monotonic()
        feed.send_signal(signal.SIGSTOP)
        time.sleep(10)
        feed.send_signal(signal.SIGCONT)
        rtmp.check(since, "with the feed's process stopped")

        since = time.monotonic()
        crowd = []
        while feed.poll() is None and len(crowd) < 100:
            crowd.append(connect())
            time.sleep(0.05)
        check(feed.poll() is not None, f"client {len(crowd)} at once ended the feed's process")
        check("Could not accept client" in (prefix / "feed.out").read_text(), "and its log says so")
        time.sleep(5)
        rtmp.check(since, "without the feed")

        # as systemd does; the connections of the last one are still closing
        check(start_feed(prefix, "ExecStartPre").wait(30) == 0, "the port is free again at once")
        feed = start_feed(prefix)
        procs.append(feed)
        wait_for("port 4444 again", answers, 15)
        for s in crowd:
            s.close()
        wait, data = receive(connect(), 1)
        check(len(decode(prefix / "feed.h264", data)) >= FPS - 2, "the feed is back")

        second = start_feed(prefix, "ExecStartPre").wait(30)
        check(second != 0 and "Address already in use" in (prefix / "feed.out").read_text(),
              "a feed that cannot have the port fails, and its log says so")
        check(cam.poll() is None, "the camera script ran all the time")
        print("[feed] PASSED", flush=True)
        return 0
    except BaseException:
        for f in ("cam.out", "feed.out", "nginx.out", "error.log"):
            if (prefix / f).exists():
                print(f"----- {f} (tail)\n" + "\n".join((prefix / f).read_text().splitlines()[-30:]), flush=True)
        raise
    finally:
        stop(procs)


if __name__ == "__main__":
    sys.exit(main())
