# Latency tests

The camera path is `libcamerasrc -> H.264 -> RTMP -> nginx-rtmp (HLS) ->
video.js`. Its latency is set by the HLS fragment length (nginx-rtmp only cuts
fragments at keyframes, so the GOP is the floor) and by video.js, which starts
3 x `TARGETDURATION` behind the newest listed fragment. Every frame carries the
Pi's wall clock (`clockoverlay`), which is what these tests read back.

## In CI (no hardware)

`.github/workflows/ci.yml` builds `tests/ci/Dockerfile` and runs
`tests/ci/e2e.py`, which starts an unprivileged nginx-rtmp (`tests/ci/nginx.conf`
mirrors the infra repo's `pib.conf.j2` / `live-hls.conf.j2` -- keep them in
step), runs the real `gst-libcam.sh` with `CAM_SRC=videotestsrc` and
`RTMP_DEST=rtmp://127.0.0.1:11935/pib/test`, opens `tests/ci/player.html`
(the site's video.js 8.4.0) in real Google Chrome and fails if the median
measured latency exceeds `--max-latency` (8 s; it measures ~4.5 s, and 32 s
with the old 60-frame GOP via `--gop 60`).

CI exercises the `x264enc` branch of the script; the Pi 4's `v4l2h264enc`
branch (keyframe interval via `h264_i_frame_period`) can only be checked on
hardware.

Locally, with docker:

    docker build -t fpgas-cam-e2e -f tests/ci/Dockerfile tests/ci
    docker run --rm -v "$PWD:/src:ro" fpgas-cam-e2e uv run --no-project tests/ci/e2e.py

(Add `--network host` to both if containers on your machine have no DNS.)
Everything binds 127.0.0.1:18080 (http) and :11935 (rtmp).

The image installs Google Chrome stable (Google's deb, amd64 and arm64) and
the tool logs its version. Do not substitute a Chromium build: Playwright's
own has no H.264 and cannot play this stream at all (video.js:
`MEDIA_ERR_SRC_NOT_SUPPORTED`), and a distro chromium is not what viewers
run.

## The direct feed (port 4444)

`tests/ci/feed.py`, in the same image, runs `gst-libcam.sh` into nginx-rtmp again and beside it the command of
`cam-feed.service`. It decodes what a client gets over IPv4 and over IPv6 and checks that it is the test picture.
Then it watches the RTMP stream from a subscriber, frame by frame, while one client never reads and others come
and go, while the feed's process is stopped, and after a crowd of clients has ended it: the frame rate must stay
and no frame may be a second late.

    docker run --rm -v "$PWD:/src:ro" fpgas-cam-e2e uv run --no-project tests/ci/feed.py

Port 4444 is opened on every address of the container. How the two units start and stop together is systemd's
work and is not tested here.

## On real hardware

Point the same measurement tool at a live board page from any machine with
Google Chrome and tesseract (`CHROME=/path/to/chrome` if it is not
`/usr/bin/google-chrome`), or from the docker image:

    node tests/measure-latency.mjs https://tinytapeout.fpgas.online/board/tt04/ \
        --samples 5 --source-tz UTC

(41.9 s measured this way on 2026-08-30 before the fix.) `--source-tz` is the zone of the clock in the picture, which the picture
names (UTC on the fleet); the Pis and the viewer must both be NTP-synced.
Besides the OCR'd glass-to-glass figure it prints
`newest_listed_fragment_age_s`, the structural part video.js can see: the
age of the newest fragment in the playlist (`hls_fragment_naming system`
puts the open time in the name). The difference between the two is the
camera->server leg (well under 1 s on both Pi 4 and Pi 5, measured
2026-08-30).

To check the Pi -> server leg alone, decode the first frame of the newest
segment on a Pi and compare its clock with the segment name:

    curl --resolve tinytapeout.fpgas.online:443:10.21.0.1 -O https://tinytapeout.fpgas.online/live/<newest>.ts
    gst-launch-1.0 filesrc location=<newest>.ts ! tsdemux ! h264parse ! openh264dec \
        ! videoconvert ! video/x-raw,format=RGB ! pngenc snapshot=true ! filesink location=frame0.png


## WHEP (WebRTC) leg

`tests/ci/e2e.py` also runs mediamtx (same version as the infra
`cam/webrtc` role; `tests/ci/mediamtx.yml` mirrors its config). The camera
script is untouched: mediamtx pulls `rtmp://.../pib/test` from nginx-rtmp
**on demand**, only while a WHEP viewer is watching `cam/test`. The test
asserts mediamtx holds no path while only the HLS leg runs, then measures
the WHEP path with the same clockoverlay OCR through `tests/ci/whep.html`
(a bare `<video>` fed by mediamtx's `reader.js`, fetched into the docker
image at build time) and checks the log shows the on-demand pull starting.
The median must stay under `--whep-max-latency` (default 2 s). `--no-whep`
skips all of it, e.g. for the `--gop 60` regression demonstration.

The pull only works because the nginx-rtmp application does **not** set
`wait_video on;` (see the comment in `tests/ci/nginx.conf`): put it back
and mediamtx logs `[RTMP source] not enough bytes` and the WHEP leg times
out. That is the regression this leg guards.

On a live board page the equivalent measurement is the WHEP view on the
page itself (fpgas.online-site `whep-live.js`); pass `--video video` (the
bare element) instead of the default video.js selector.
