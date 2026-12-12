#!/bin/bash -x

# Camera -> H.264 -> RTMP publisher for fpgas.online Pis (fpgas-cam.service).
#
# Latency budget: nginx-rtmp can only cut an HLS fragment at a keyframe, so
# the GOP length is the floor on fragment length, and video.js (VHS) starts
# playback 3 x TARGETDURATION behind the newest listed fragment. With the old
# 60-frame GOP at 6 fps that was 10 s fragments and ~40 s glass-to-glass
# (measured 2026-08-30). One keyframe per second + hls_fragment 900ms on the
# server (fpgas.online-infra roles/cam/stream-server) brings it to ~5 s.
#
# Overridable from the environment so tests/ci can run this exact script
# against a synthetic source and a local nginx-rtmp:
#   CAM_SRC    GStreamer source element/bin (default: detected, see below)
#   RTMP_DEST  rtmp:// URL to publish to (default: rtmp://<gateway>/pib/<host>)
#   FPS        capture frame rate (default: 6)
#   GOP        keyframe interval in frames (default: FPS, i.e. 1 s)
#   WIDTH      capture width   (default: the source's own choice; 640x540
#   HEIGHT     capture height   on the CSI software-encode path, see below)
FPS=${FPS:-6}
GOP=${GOP:-${FPS}}
GST_LAUNCH=${GST_LAUNCH:-/usr/bin/gst-launch-1.0}

# Capture source, when CAM_SRC is not given:
#   1. a CSI camera: the firmware found a sensor at boot and the kernel bound
#      it, e.g. v4l-subdev "ov5647 10-0036" (<driver> <i2c bus>-<addr>), on
#      Pi 3/4 (unicam) and Pi 5 (rp1-cfe) alike;
#   2. else a USB (UVC) capture device, e.g. the HDMI grabbers on the NeTV2
#      boards, as raw YUY2 1280x720 (10 fps on the MS2109): no MJPEG decode;
#   3. else no camera. CSI cameras can only be connected with the board off,
#      and USB ones are enumerated long before this runs, so after
#      CAM_WAIT_TRIES checks exit 78, which cam.service does not restart:
#      a board without a camera stops here instead of looping for ever.
V4L_SYSFS=${V4L_SYSFS:-/sys/class/video4linux}
V4L_BYID=${V4L_BYID:-/dev/v4l/by-id}
CAM_WAIT_TRIES=${CAM_WAIT_TRIES:-10}
CAM_WAIT_SECS=${CAM_WAIT_SECS:-3}
CAM_LENS=${CAM_LENS:-/usr/local/bin/fpgas-cam-lens}
# fpgas-cam-lens's note of camera drivers it has unbound and not yet bound again.
CAM_LENS_NOTE=${CAM_LENS_NOTE:-/run/fpgas-cam/lens-unbound.json}
# Set when the source is a CSI camera through libcamera (detected below, or
# given as exactly CAM_SRC=libcamerasrc); never inherited from the environment.
CSI=
if [ "${CAM_SRC:-}" = "libcamerasrc" ]; then CSI=1; fi

# Under systemd, a process of an earlier run that is still in this unit's
# control group could not be killed: systemd sends SIGKILL and waits before it
# starts the unit again. It is stuck in the kernel, most likely on the camera,
# and this run would get stuck behind it and leave one more (#26). Fail, where
# "Restart" cannot repeat it. Read with builtins: a child would be in the list.
CGROUP_FS=${CGROUP_FS:-/sys/fs/cgroup}
if [ -n "${NOTIFY_SOCKET:-}" ]; then
    IFS=: read -r _ _ cgroup < /proc/self/cgroup
    mapfile -t procs < "${CGROUP_FS}${cgroup}/cgroup.procs"
    stuck=
    for pid in "${procs[@]}"; do
        [ "${pid}" = "$$" ] && continue
        # one that ended since the list was read is not stuck
        [ -e "/proc/${pid}/comm" ] || continue
        read -r name < "/proc/${pid}/comm"
        stuck="${stuck} ${name}(${pid})"
    done
    if [ -n "${stuck}" ]; then
        echo "processes of an earlier run cannot be killed:${stuck}. Giving up (exit 79, not restarted)." >&2
        echo "Power-cycle this Pi to free the camera" >&2
        exit 79
    fi
fi

find_camera() {
    if grep -qsE ' [0-9]+-00[0-9a-f]{2}$' "${V4L_SYSFS}"/v4l-subdev*/name; then
        CAM_SRC=libcamerasrc
        return 0
    fi
    for dev in "${V4L_BYID}"/usb-*-video-index0; do
        [ -e "${dev}" ] || continue
        CAM_SRC="v4l2src device=${dev} ! video/x-raw,format=YUY2,width=1280,height=720 ! videorate ! videoconvert"
        return 0
    done
    return 1
}

if [ -z "${CAM_SRC:-}" ]; then
    # A fpgas-cam-lens that was killed between unbinding and binding the camera
    # drivers left no sensor for find_camera to see, and a note. Have it bind
    # them again first, or this start would end in "no camera" (exit 78).
    if [ -e "${CAM_LENS_NOTE}" ]; then
        "${CAM_LENS}" --recover >&2 ||
            echo "${CAM_LENS} --recover failed (exit $?, see above)" >&2
    fi

    try=1
    until find_camera; do
        echo "no camera found (try ${try}/${CAM_WAIT_TRIES})" >&2
        if [ "${try}" -ge "${CAM_WAIT_TRIES}" ]; then
            echo "no CSI sensor or USB capture device: giving up (exit 78, not restarted)." >&2
            echo "A CSI camera needs a power cycle; after plugging in USB: systemctl restart fpgas-cam" >&2
            exit 78
        fi
        try=$((try + 1))
        sleep "${CAM_WAIT_SECS}"
    done

    # A CSI camera may have a lens motor (the autofocus OV5647 modules over
    # the Acorns). Every Pi boots the same config.txt, so nothing has bound
    # the lens driver; fpgas-cam-lens asks the camera itself, binds the
    # driver if a lens chip answers, and prints the libcamera tuning file to
    # use. libcamera then finds the sharpest lens position from the picture
    # each time the stream starts (continuous: it scans at start and only
    # again if the picture goes soft), so focus survives a power cycle
    # without any stored per-board position. A fixed-focus camera prints
    # nothing and streams as before.
    if [ "${CAM_SRC}" = "libcamerasrc" ]; then
        CSI=1
        if tuning=$("${CAM_LENS}"); then
            # Only a file that exists: a wrong path would stop libcamera
            # starting the camera at all.
            if [ -n "${tuning}" ] && [ -f "${tuning}" ]; then
                export LIBCAMERA_RPI_TUNING_FILE="${tuning}"
                CAM_SRC="libcamerasrc af-mode=continuous"
            elif [ -n "${tuning}" ]; then
                echo "${CAM_LENS} printed '${tuning}', which is not a file: streaming with the stock tuning, unfocused" >&2
            fi
        else
            lens_status=$?
            # 3: its capture is stuck in the kernel and holds the camera. The
            # next step (gst-inspect) would hang there too, and the unit would
            # stay "active" with no stream (#26): fail it here instead.
            if [ "${lens_status}" -eq 3 ]; then
                echo "the camera is held by a process that cannot be killed: giving up (exit 79, not restarted)." >&2
                echo "Power-cycle this Pi to free the camera" >&2
                exit 79
            fi
            echo "${CAM_LENS} failed (exit ${lens_status}, see above): streaming without autofocus" >&2
        fi
    fi
fi

if [ -z "${RTMP_DEST:-}" ]; then
    # hostname
    hn=$(/usr/bin/hostname --short)

    # find the upstream IP and nic dev
    # this is clever, but should probably be an os var managed by ansible.
    ip=$(ip -json route show default | jq ".[0].gateway" --raw-output)

    # while [ "${hn}" = "localhost" ]
    # do
    #     echo ${hn} "is still localhost"
    #     # this should really be in its own systemd script.
    #     # it works around some bug in
    #     # https://github.com/isc-projects/dhcp/blob/master/client/scripts/linux#L121
    #     /usr/sbin/dhclient -v ${dev}
    #     hn=$(/usr/bin/hostname --short)
    # done

    RTMP_DEST=rtmp://${ip}/pib/${hn}
fi

# figure out if we can use v4l2 hardware encoding (pi 5 says No.)
if (gst-inspect-1.0 --exists v4l2h264enc); then
    # h264_i_frame_period: the bcm2835 codec defaults to 60 frames.
    venc="v4l2h264enc extra-controls=controls,video_bitrate_mode=0,video_bitrate=1000000,repeat_sequence_header=1,h264_i_frame_period=${GOP}"
else
    # speed-preset: gst's default is "medium", measured at ~1.3 cores for
    # 6 fps of 1280x1080 on a Pi 5 (which has no hardware H.264 encoder).
    # superfast is several times cheaper; the bitrate cost is irrelevant
    # for our static scenes (blinking LEDs).
    venc="x264enc bitrate=2000 byte-stream=false key-int-max=${GOP} bframes=0 aud=true tune=zerolatency speed-preset=superfast"
    # x264 cost scales with pixel count. Half of each dimension of the
    # 1280x1080 the camera negotiates by default is a ~4x saving with the
    # same field of view and aspect (the libcamera ISP scales before the
    # encoder). CSI only: every other source pins its own size upstream and
    # a second, different capsfilter would fail caps negotiation rather than
    # scale - the USB grabber leg built by find_camera() pins YUY2 1280x720
    # (the MS2109 offers nothing else at 10 fps), and a test CAM_SRC
    # (tests/ci) pins whatever the test asked for.
    if [ -n "${CSI:-}" ]; then
        WIDTH=${WIDTH:-640}
        HEIGHT=${HEIGHT:-540}
    fi
fi

# Optional size constraint (see WIDTH/HEIGHT above).
SIZE_CAPS=""
if [ -n "${WIDTH:-}" ]; then
    SIZE_CAPS="width=${WIDTH},height=${HEIGHT},"
fi

# "active" has to mean that the gateway gets video (#26: the unit was green
# for days with no stream). cam.service is Type=notify: tell systemd the unit
# is ready once the stream server has acknowledged more than the RTMP
# handshake, and after that keep its watchdog quiet only while the count
# grows. No stream in TimeoutStartSec, or none for WatchdogSec: systemd ends
# the unit and starts it again.
READY_SECS=${READY_SECS:-5}   # between looks until the unit is ready
WATCH_SECS=${WATCH_SECS:-20}  # and after: three looks in WatchdogSec
STREAM_BYTES=${STREAM_BYTES:-20000}

# The bytes the stream server has acknowledged on the connection of a child of
# this script, the pipeline: not on one that anything else on the Pi has to the
# same port. ss prints a connection on one line, its counters on the next.
stream_bytes() {
    local pids
    pids=$(pgrep -d '|' -P $$)
    ss -tinpH state established "dport = :$1" | awk -v own="pid=(${pids})," '
        /^[^ \t]/ { mine = ($0 ~ own) }
        mine && match($0, /bytes_acked:[0-9]+/) { print substr($0, RSTART + 12, RLENGTH - 12); exit }'
}

watch_stream() {
    set +x  # or every look would fill the journal
    local hostport=${RTMP_DEST#*://} port acked last=0 ready='' pause=${READY_SECS}
    hostport=${hostport%%/*}
    port=${hostport##*:}
    case "${port}" in
        "${hostport}" | *[!0-9]*) port=1935 ;;  # no port given (an IPv6 address ends in "]")
    esac
    while sleep "${pause}"; do
        acked=$(stream_bytes "${port}")
        acked=${acked:-0}
        if [ -z "${ready}" ]; then
            # said again at the next look if it did not get through
            if [ "${acked}" -ge "${STREAM_BYTES}" ] &&
                systemd-notify --ready --status="streaming to ${RTMP_DEST}"; then
                ready=1
                pause=${WATCH_SECS}
            fi
        elif [ "${acked}" -gt "${last}" ]; then
            systemd-notify WATCHDOG=1
        fi
        last=${acked}
    done
}

if [ -n "${NOTIFY_SOCKET:-}" ]; then
    watch_stream &
    watcher=$!
    trap 'kill "${watcher}"' EXIT  # it ends with this script, never after it
fi

# example of using encode bin to select encoder
# gst-launch-1.0 videotestsrc ! video/x-raw,width=640,height=480 ! queue ! \
#   encodebin ! h264parse ! qtmux ! filesink location=output.mp4

# clockoverlay shading subtracts shading-value from the luma under the clock,
# so the default 80 leaves a light box on bright scenes (white bench, magenta
# PCB) and OCR fails; 200 keeps the white digits at >= 11.9:1 even on white (#9).
# %Z names the zone the Pi keeps (UTC on the fleet), so that a viewer anywhere
# can tell what the time means (#20).
# The second leg is the direct feed on TCP port 4444 (#21), which cam-feed.service
# serves in a process of its own. Nothing there can hold up or end this pipeline:
# UDP to loopback waits for no receiver, and the queue drops rather than fills.
# ${CAM_SRC} and ${venc} are deliberately unquoted: they are pipeline fragments.
# shellcheck disable=SC2086
${GST_LAUNCH} ${CAM_SRC} ! \
    video/x-raw,${SIZE_CAPS}colorimetry=bt709,format=NV12,interlace-mode=progressive,framerate=${FPS}/1 ! \
    clockoverlay time-format="%H:%M:%S %Z" shaded-background=true shading-value=200 !\
    ${venc} !\
    video/x-h264,profile=high,level=\(string\)4.2 ! \
    h264parse ! tee name=h264 \
    h264. ! queue ! flvmux ! \
    rtmpsink location="${RTMP_DEST}" \
    h264. ! queue leaky=downstream ! rtph264pay config-interval=-1 mtu=60000 ! \
    udpsink host=127.0.0.1 port=4444 sync=false async=false
