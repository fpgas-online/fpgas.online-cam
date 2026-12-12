#!/usr/bin/env python3
"""End-to-end latency test: gst-libcam.sh -> nginx-rtmp (HLS) -> video.js in Chrome.

Runs the repo's real publisher script (gst-libcam.sh, with CAM_SRC pointed at
videotestsrc and RTMP_DEST at a local nginx-rtmp), waits for the HLS playlist,
then runs tests/measure-latency.mjs against tests/ci/player.html and fails if
the median glass-to-glass latency exceeds --max-latency.

Then the WebRTC leg: mediamtx (tests/ci/mediamtx.yml) pulls the same stream
from nginx-rtmp on demand when tests/ci/whep.html asks for it over WHEP; the
same measurement must stay under --whep-max-latency. --no-whep skips it.

Everything runs unprivileged from a scratch prefix; nothing is installed.
Intended to run inside the tests/ci/Dockerfile image (see tests/README.md):

    uv run tests/ci/e2e.py [--max-latency 8] [--samples 5] [--keep]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CI = REPO / "tests" / "ci"
HTTP = "http://127.0.0.1:18080"
RTMP = "rtmp://127.0.0.1:11935/pib/test"
WHEP = "http://127.0.0.1:18889/cam/test/whep"
MEDIAMTX_API = "http://127.0.0.1:19997"
# fetched at image build time (tests/ci/Dockerfile), same mediamtx version
READER_JS = os.environ.get("MEDIAMTX_READER", "/opt/mediamtx-reader.js")


def wait_for(what: str, fn, timeout: float, interval: float = 0.5):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        try:
            if fn():
                print(f"[e2e] {what}: ok after {time.monotonic() - t0:.1f}s", flush=True)
                return
        except Exception:  # noqa: BLE001 - polling; any failure just means "not yet"
            pass
        time.sleep(interval)
    raise SystemExit(f"[e2e] timed out after {timeout}s waiting for {what}")


def http_get(path: str) -> str:
    with urllib.request.urlopen(HTTP + path, timeout=5) as r:
        return r.read().decode()


def systemd_stand_in(path: Path) -> list[str]:
    """A NOTIFY_SOCKET: returns the list that everything the script tells systemd is added to."""
    told: list[str] = []
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.bind(str(path))

    def listen():
        while True:
            # recv() drops systemd-notify's barrier descriptor, which is what it waits for
            told.extend(sock.recv(4096).decode().splitlines())

    threading.Thread(target=listen, daemon=True).start()
    return told


def start_nginx(prefix: Path) -> subprocess.Popen:
    """nginx-rtmp in a scratch prefix, as the stream server runs it."""
    # When run as root (docker/CI) nginx's workers drop to www-data, which
    # must read www/ and write HLS files into hls/; mkdtemp gives 0700.
    prefix.chmod(0o755)
    for d in ("hls", "www", "tmp"):
        (prefix / d).mkdir()
        (prefix / d).chmod(0o777)  # mkdir(mode=) is masked by umask
    shutil.copy(CI / "player.html", prefix / "www" / "player.html")
    shutil.copy(CI / "whep.html", prefix / "www" / "whep.html")
    if Path(READER_JS).exists():
        shutil.copy(READER_JS, prefix / "www" / "mediamtx-reader.js")
    conf = prefix / "nginx.conf"
    conf.write_text((CI / "nginx.conf").read_text().replace("@PREFIX@", str(prefix)))
    return subprocess.Popen(["nginx", "-p", str(prefix), "-c", str(conf)],
                            stdout=(prefix / "nginx.out").open("w"), stderr=subprocess.STDOUT)


def start_cam(prefix: Path, pattern: str, fps: int, gop: int) -> tuple[subprocess.Popen, list[str]]:
    """The real gst-libcam.sh with a test picture for a camera, and what it tells systemd."""
    env = dict(os.environ,
               # capsfilter as an element: gst-launch grammar does not allow
               # "caps ! caps" and the script adds its own caps after CAM_SRC.
               CAM_SRC=f"videotestsrc is-live=true pattern={pattern} ! capsfilter caps=video/x-raw,width=1280,height=720",
               RTMP_DEST=RTMP, FPS=str(fps), GOP=str(gop),
               NOTIFY_SOCKET=str(prefix / "notify"), READY_SECS="1", WATCH_SECS="1",
               # no control group of its own here, as a systemd unit has: an empty one
               CGROUP_FS=str(prefix / "cgroup"))
    group = Path("/proc/self/cgroup").read_text().splitlines()[0].split(":", 2)[2]
    (prefix / "cgroup" / group.lstrip("/")).mkdir(parents=True)
    (prefix / "cgroup" / group.lstrip("/") / "cgroup.procs").touch()
    told = systemd_stand_in(prefix / "notify")
    cam = subprocess.Popen(["bash", "-x", str(REPO / "gst-libcam.sh")], env=env,  # -x as the shebang has
                           stdout=(prefix / "cam.out").open("w"), stderr=subprocess.STDOUT)
    return cam, told


def stop(procs: list[subprocess.Popen]) -> None:
    for p in reversed(procs):
        if p.poll() is None:
            p.send_signal(signal.SIGTERM)
    for p in procs:
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()


def url_get(url: str) -> str:
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.read().decode()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--max-latency", type=float, default=8.0, help="fail if median latency (s) exceeds this")
    ap.add_argument("--samples", type=int, default=5)
    ap.add_argument("--keep", action="store_true", help="keep the scratch prefix (logs, HLS files)")
    ap.add_argument("--fps", type=int, default=6, help="FPS passed to gst-libcam.sh")
    ap.add_argument("--gop", type=int, default=None, help="GOP passed to gst-libcam.sh (default: FPS, i.e. 1 s)")
    ap.add_argument("--whep-max-latency", type=float, default=2.0,
                    help="fail if median WHEP latency (s) exceeds this")
    ap.add_argument("--no-whep", action="store_true",
                    help="skip mediamtx and the WHEP leg (HLS only)")
    args = ap.parse_args()

    prefix = Path(tempfile.mkdtemp(prefix="cam-e2e-"))
    print(f"[e2e] prefix {prefix}", flush=True)

    procs: list[subprocess.Popen] = []
    try:
        nginx = start_nginx(prefix)
        procs.append(nginx)
        wait_for("nginx http", lambda: http_get("/player.html").startswith("<!DOCTYPE"), 15)

        if not args.no_whep:
            # The camera script knows nothing about mediamtx: it publishes
            # RTMP to nginx only, and mediamtx pulls pib/test from there when
            # (and only while) the WHEP page below is watching cam/test.
            mm = subprocess.Popen(["mediamtx", str(CI / "mediamtx.yml")],
                                  stdout=(prefix / "mediamtx.out").open("w"), stderr=subprocess.STDOUT)
            procs.append(mm)
            wait_for("mediamtx api", lambda: "itemCount" in url_get(MEDIAMTX_API + "/v3/paths/list"), 15)

        cam, told = start_cam(prefix, "ball", args.fps, args.gop or args.fps)
        procs.append(cam)
        # Playlist appears once the first fragment closes; needs >= 3 entries for VHS to play live.
        wait_for("HLS playlist with 3 fragments",
                 lambda: cam.poll() is None and http_get("/live/test.m3u8").count("#EXTINF") >= 3, 60)
        # cam.service is Type=notify with a watchdog: the script has to see its own stream arrive (ss on the real
        # connection) and go on seeing it
        wait_for("READY=1 to systemd", lambda: "READY=1" in told, 30)
        wait_for("three WATCHDOG=1 to systemd", lambda: told.count("WATCHDOG=1") >= 3, 30)
        m3u8 = http_get("/live/test.m3u8")
        print("[e2e] playlist:\n" + m3u8, flush=True)
        with urllib.request.urlopen(HTTP + "/live/test.m3u8", timeout=5) as r:
            cc = r.headers.get("Cache-Control")
        print(f"[e2e] playlist Cache-Control: {cc}", flush=True)
        if cc != "no-cache":
            raise SystemExit("[e2e] playlist is not served Cache-Control: no-cache")

        report = prefix / "latency.json"
        cmd = ["node", str(REPO / "tests" / "measure-latency.mjs"),
               f"{HTTP}/player.html?src=/live/test.m3u8",
               "--samples", str(args.samples), "--max-latency", str(args.max_latency),
               "--json", str(report), "--video", "#tt-video"]
        print("[e2e] " + " ".join(cmd), flush=True)
        rc = subprocess.call(cmd)

        if rc == 0 and not args.no_whep:
            # On demand means exactly that: the camera has been publishing to
            # nginx for the whole HLS measurement, and mediamtx must not have
            # touched it yet.
            idle = json.loads(url_get(MEDIAMTX_API + "/v3/paths/list"))
            if idle["itemCount"] != 0:
                print(f"[e2e] FAILED: mediamtx is pulling with no viewer: {idle['items']}", flush=True)
                return 1
            report_whep = prefix / "latency-whep.json"
            cmd = ["node", str(REPO / "tests" / "measure-latency.mjs"),
                   f"{HTTP}/whep.html?whep={WHEP}",
                   "--samples", str(args.samples), "--max-latency", str(args.whep_max_latency),
                   "--json", str(report_whep), "--video", "#live"]
            print("[e2e] " + " ".join(cmd), flush=True)
            rc = subprocess.call(cmd)
            mmlog = (prefix / "mediamtx.out").read_text()
            if rc == 0 and "[RTMP source] started on demand" not in mmlog:
                print("[e2e] FAILED: WHEP played but mediamtx never started an on-demand pull", flush=True)
                rc = 1

        if rc != 0:
            print(f"[e2e] FAILED (measure-latency exit {rc})", flush=True)
            for f in ("cam.out", "nginx.out", "error.log", "mediamtx.out"):
                p = prefix / f
                if p.exists():
                    print(f"----- {f} (tail)\n" + "\n".join(p.read_text().splitlines()[-40:]), flush=True)
        else:
            print("[e2e] PASSED", flush=True)
        return rc
    finally:
        stop(procs)
        if args.keep:
            print(f"[e2e] kept {prefix}", flush=True)
        else:
            shutil.rmtree(prefix, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
