# Latency tests

The camera path is `libcamerasrc -> H.264 -> RTMP -> nginx-rtmp (HLS) ->
video.js`. Its latency is set by the HLS fragment length (nginx-rtmp only cuts
fragments at keyframes, so the GOP is the floor) and by video.js, which starts
3 x `TARGETDURATION` behind the newest listed fragment. Every frame carries the
Pi's wall clock (`clockoverlay`), which is what these tests read back.

## In CI (no hardware)

`.github/workflows/ci.yml` builds `tests/ci/Dockerfile` and runs
`tests/ci/e2e.py`, which starts an unprivileged nginx-rtmp (`tests/ci/nginx.conf`
follows the infra repo's `pib.conf.j2` / `live-hls.conf.j2` -- keep them in
step -- except the playlist length: `hls_playlist_length 60s` here (line 40), `600s` in `pib.conf.j2`
(line 45)), runs the real `gst-libcam.sh` with `CAM_SRC=videotestsrc` and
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
nginx listens on 127.0.0.1:18080 (http) and 127.0.0.1:11935 (rtmp) (`tests/ci/nginx.conf`); mediamtx on
127.0.0.1:18889 (WHEP) and 127.0.0.1:19997 (its API), and its WebRTC media on :18189, UDP and TCP, on
every address of the container (`tests/ci/mediamtx.yml`).

The image installs Google Chrome stable (Google's deb, amd64 and arm64) and
the tool logs its version. Do not substitute a Chromium build: Playwright's
own has no H.264 and cannot play this stream at all (video.js:
`MEDIA_ERR_SRC_NOT_SUPPORTED`), and a distro chromium is not what viewers
run.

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
time since the newest fragment in the playlist closed (`hls_fragment_naming system`
puts the open time in the name, and the tool takes off the fragment's duration). The difference between the two is the
camera->server leg (well under 1 s on both Pi 4 and Pi 5, measured
2026-08-30).

To check the Pi -> server leg alone, decode the first frame of the newest
segment on a Pi and compare its clock with the segment name (`<gateway>` is the gateway's address on the
Pi network):

    curl --resolve tinytapeout.fpgas.online:443:<gateway> -O https://tinytapeout.fpgas.online/live/<newest>.ts
    gst-launch-1.0 filesrc location=<newest>.ts ! tsdemux ! h264parse ! openh264dec \
        ! videoconvert ! video/x-raw,format=RGB ! pngenc snapshot=true ! filesink location=frame0.png


## WHEP (WebRTC) leg

`tests/ci/e2e.py` also runs mediamtx (same version as the infra
`webrtc` role; `tests/ci/mediamtx.yml` mirrors its config). The camera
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
