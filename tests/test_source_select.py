"""gst-libcam.sh picks its capture source from what the board really has.

Runs the real script against a fake sysfs / by-id tree, with GST_LAUNCH=echo so
the pipeline it would launch is printed instead of run:

    uv run --no-project --with pytest pytest tests/test_source_select.py
"""

import os
import pathlib
import subprocess
from pathlib import Path

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "gst-libcam.sh"
NO_CAMERA, CAMERA_STUCK = 78, 79  # cam.service: RestartPreventExitStatus=78 79


@pytest.fixture
def board(tmp_path):
    sysfs, byid = tmp_path / "video4linux", tmp_path / "by-id"
    sysfs.mkdir()
    byid.mkdir()

    def node(name, label):
        (sysfs / name).mkdir()
        (sysfs / name / "name").write_text(label + "\n")

    def run(encoder="hw", **env):
        # Which encoder branch the script takes is decided by
        # `gst-inspect-1.0 --exists v4l2h264enc`, so stub that rather than
        # letting the outcome depend on whether the machine running the
        # tests happens to have gstreamer installed. "hw" = Pi 3/4 (bcm2835
        # v4l2h264enc), "sw" = Pi 5 (bcm2712 has no H.264 encoder -> x264enc).
        stub = tmp_path / f"bin-{encoder}"
        stub.mkdir(exist_ok=True)
        inspect = stub / "gst-inspect-1.0"
        inspect.write_text(f"#!/bin/sh\nexit {0 if encoder == 'hw' else 1}\n")
        inspect.chmod(0o755)
        return subprocess.run(
            ["bash", str(SCRIPT)], capture_output=True, text=True, timeout=30,
            env={"PATH": f"{stub}:/usr/bin:/bin", "GST_LAUNCH": "echo",
                 "RTMP_DEST": "rtmp://127.0.0.1/pib/test",
                 "V4L_SYSFS": str(sysfs), "V4L_BYID": str(byid), "CAM_WAIT_SECS": "0",
                 "CAM_LENS": "true",  # no lens motor, unless a test says otherwise
                 **env})

    # Every Pi has the codec/ISP nodes whether or not a camera is attached.
    node("video10", "bcm2835-codec-decode")
    node("video12", "bcm2835-codec-isp")
    run.node, run.byid = node, byid
    return run


def test_csi_sensor_uses_libcamerasrc(board):
    board.node("v4l-subdev0", "ov5647 10-0036")  # Pi 4 (unicam) and Pi 5 (rp1-cfe) name it alike
    board.node("video0", "unicam-image")
    r = board()
    assert r.returncode == 0, r.stderr
    assert r.stdout.split()[0] == "libcamerasrc"


def test_usb_grabber_used_when_no_csi_sensor(board):
    board.node("video0", "UVC Camera (345f:2109): USB Vid")
    grabber = board.byid / "usb-MACROSILICON_2109-video-index0"
    grabber.touch()
    (board.byid / "usb-MACROSILICON_2109-video-index1").touch()  # metadata node, not a capture node
    r = board()
    assert r.returncode == 0, r.stderr
    words = r.stdout.split()
    assert words[:2] == ["v4l2src", f"device={grabber}"]
    # the grabber's raw YUY2, rate-limited and converted to what the encoder is fed
    assert "video/x-raw,format=YUY2,width=1280,height=720" in words
    assert words.index("videorate") < words.index("videoconvert") < words.index("clockoverlay")


def test_the_clock_in_the_picture_names_its_zone(board, tmp_path):
    board.node("v4l-subdev0", "ov5647 10-0036")
    launch = tmp_path / "launch"  # one argument a line: the format has a space and must stay one argument
    launch.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    launch.chmod(0o755)
    arguments = board(GST_LAUNCH=str(launch)).stdout.splitlines()
    assert arguments[arguments.index("clockoverlay") + 1] == "time-format=%H:%M:%S %Z"


def test_csi_sensor_wins_over_usb_grabber(board):
    board.node("v4l-subdev2", "imx708 10-001a")
    (board.byid / "usb-MACROSILICON_2109-video-index0").touch()
    r = board()
    assert r.returncode == 0, r.stderr
    assert r.stdout.split()[0] == "libcamerasrc"


def test_no_camera_gives_up_after_the_tries(board):
    board.node("v4l-subdev0", "csi2")  # Pi 5 receiver without a sensor is not a camera
    r = board(CAM_WAIT_TRIES="3")
    assert r.returncode == NO_CAMERA
    assert r.stdout == ""  # never launched a pipeline
    assert r.stderr.count("no camera found (try") == 3
    assert "giving up" in r.stderr


def test_cam_src_override_skips_detection(board):
    r = board(CAM_SRC="videotestsrc is-live=true")
    assert r.returncode == 0, r.stderr
    assert r.stdout.split()[:2] == ["videotestsrc", "is-live=true"]


FULL_CAPS = "video/x-raw,colorimetry=bt709,format=NV12,interlace-mode=progressive,framerate=6/1"


def sized(w, h):
    return f"video/x-raw,width={w},height={h},colorimetry=bt709,format=NV12,interlace-mode=progressive,framerate=6/1"


def test_csi_software_encode_downscales_and_uses_superfast(board):
    """Pi 5 + CSI: x264enc cost scales with pixels, so halve each dimension."""
    board.node("v4l-subdev0", "ov5647 10-0036")
    r = board(encoder="sw")
    assert r.returncode == 0, r.stderr
    words = r.stdout.split()
    assert sized(640, 540) in words
    assert "speed-preset=superfast" in words


def test_csi_hardware_encode_is_left_at_full_size(board):
    """Pi 3/4 + CSI: the bcm2835 encoder is free, so do not throw away pixels."""
    board.node("v4l-subdev0", "ov5647 10-0036")
    r = board(encoder="hw")
    assert r.returncode == 0, r.stderr
    words = r.stdout.split()
    assert FULL_CAPS in words
    assert not any(w.startswith("video/x-raw,width=") for w in words)


def test_usb_grabber_is_never_downscaled(board):
    """The grabber leg pins YUY2 1280x720 upstream (the MS2109 offers nothing
    else at 10 fps); a second, different capsfilter would fail caps
    negotiation rather than scale, so software encode must not add one."""
    board.node("video0", "UVC Camera (345f:2109): USB Vid")
    (board.byid / "usb-MACROSILICON_2109-video-index0").touch()
    r = board(encoder="sw")
    assert r.returncode == 0, r.stderr
    words = r.stdout.split()
    assert "video/x-raw,format=YUY2,width=1280,height=720" in words
    assert FULL_CAPS in words
    assert not any(w.startswith("video/x-raw,width=") for w in words)


@pytest.mark.parametrize("encoder", ["hw", "sw"])
def test_width_height_override_applies_on_both_encode_paths(board, encoder):
    r = board(CAM_SRC="videotestsrc is-live=true", WIDTH="320", HEIGHT="240", encoder=encoder)
    assert r.returncode == 0, r.stderr
    assert sized(320, 240) in r.stdout.split()


# --- lens motor (fpgas-cam-lens) ---------------------------------------------
# gst-libcam.sh asks ${CAM_LENS} about a CSI camera before it starts the
# pipeline. The helper prints a libcamera tuning file when it has bound a lens
# driver, nothing for a fixed-focus camera, and exits non-zero when a lens
# answered but could not be set up. tests/test_cam_lens.py covers the helper.

def lens_helper(tmp_path, body):
    helper = tmp_path / "fpgas-cam-lens"
    helper.write_text(f"#!/bin/sh\necho called >> {tmp_path}/lens-calls\n{body}\n")
    helper.chmod(0o755)
    return str(helper)


def test_csi_camera_with_a_lens_motor_streams_with_autofocus(board, tmp_path):
    board.node("v4l-subdev0", "ov5647 10-0036")
    tuning = tmp_path / "ov5647_af.json"
    tuning.write_text("{}")
    helper = lens_helper(tmp_path, f"echo {tuning}")
    launch = tmp_path / "gst-launch"  # stands in for gst-launch-1.0: prints the tuning file libcamera would read
    launch.write_text('#!/bin/sh\necho "tuning=${LIBCAMERA_RPI_TUNING_FILE}"\n')
    launch.chmod(0o755)
    r = board(encoder="sw", CAM_LENS=helper, GST_LAUNCH=str(launch))
    assert r.stdout.strip() == f"tuning={tuning}", r.stderr
    r = board(encoder="sw", CAM_LENS=helper)
    assert r.returncode == 0, r.stderr
    words = r.stdout.split()
    assert words[:2] == ["libcamerasrc", "af-mode=continuous"]
    assert sized(640, 540) in words  # still the CSI software-encode size


def test_fixed_focus_csi_camera_streams_as_before(board, tmp_path):
    board.node("v4l-subdev0", "ov5647 10-0036")
    r = board(encoder="sw", CAM_LENS=lens_helper(tmp_path, "exit 0"))
    assert r.returncode == 0, r.stderr
    words = r.stdout.split()
    assert words[0] == "libcamerasrc" and "af-mode=continuous" not in words
    assert sized(640, 540) in words
    assert (tmp_path / "lens-calls").read_text() == "called\n"


def test_lens_that_cannot_be_set_up_is_reported_and_the_stream_still_starts(board, tmp_path):
    board.node("v4l-subdev0", "ov5647 10-0036")
    r = board(CAM_LENS=lens_helper(tmp_path, "echo 'fpgas-cam-lens: FAILED to bind the lens driver' >&2; exit 1"))
    assert r.returncode == 0, r.stderr
    assert r.stdout.split()[0] == "libcamerasrc" and "af-mode=continuous" not in r.stdout.split()
    assert "failed (exit 1, see above): streaming without autofocus" in r.stderr


def test_camera_held_by_a_stuck_probe_fails_the_unit_before_anything_opens_it(board, tmp_path):
    """#26: fpgas-cam stayed "active" for days with no stream: the step after the probe hung on the camera."""
    board.node("v4l-subdev0", "ov5647 10-0036")
    r = board(encoder="hw", CAM_LENS=lens_helper(tmp_path, "exit 3"))  # GST_LAUNCH=echo: a pipeline would be on stdout
    assert r.returncode == CAMERA_STUCK, r.stderr
    assert "gst-inspect" not in r.stderr and r.stdout == ""  # -x: every command the script runs is on stderr
    assert "Power-cycle" in r.stderr


def test_the_unit_is_not_restarted_for_either_exit_code_that_a_restart_cannot_help():
    unit = (SCRIPT.parent / "cam.service").read_text().splitlines()
    assert f"RestartPreventExitStatus={NO_CAMERA} {CAMERA_STUCK}" in unit


def test_usb_grabber_and_cam_src_override_never_ask_about_a_lens(board, tmp_path):
    helper = lens_helper(tmp_path, "exit 0")
    board.node("video0", "UVC Camera (345f:2109): USB Vid")
    (board.byid / "usb-MACROSILICON_2109-video-index0").touch()
    assert board(CAM_LENS=helper).returncode == 0
    assert board(CAM_LENS=helper, CAM_SRC="videotestsrc is-live=true").returncode == 0
    assert not (tmp_path / "lens-calls").exists()


def test_missing_lens_helper_is_reported_and_the_stream_still_starts(board, tmp_path):
    board.node("v4l-subdev0", "ov5647 10-0036")
    r = board(CAM_LENS=str(tmp_path / "not-installed"))
    assert r.returncode == 0, r.stderr
    assert r.stdout.split()[0] == "libcamerasrc" and "af-mode=continuous" not in r.stdout.split()
    assert "failed (exit 127, see above): streaming without autofocus" in r.stderr


def test_tuning_path_that_is_not_a_file_is_not_given_to_libcamera(board, tmp_path):
    board.node("v4l-subdev0", "ov5647 10-0036")
    launch = tmp_path / "gst-launch"
    launch.write_text('#!/bin/sh\necho "tuning=${LIBCAMERA_RPI_TUNING_FILE:-unset}"\n')
    launch.chmod(0o755)
    r = board(CAM_LENS=lens_helper(tmp_path, "echo /run/fpgas-cam/not-there.json"), GST_LAUNCH=str(launch))
    assert r.stdout.strip() == "tuning=unset", r.stderr
    assert "which is not a file" in r.stderr


def test_csi_flag_is_not_inherited_from_the_environment(board):
    board.node("video0", "UVC Camera (345f:2109): USB Vid")
    (board.byid / "usb-MACROSILICON_2109-video-index0").touch()
    r = board(encoder="sw", CSI="1")
    assert r.returncode == 0, r.stderr
    assert not any(w.startswith("video/x-raw,width=") for w in r.stdout.split())


def test_camera_left_unbound_by_a_killed_helper_is_bound_again_before_the_wait(board, tmp_path):
    # No sensor node at the start: the killed helper had unbound the camera. The stub's --recover makes the node
    # appear, as binding the drivers again does, so the script only finds a camera if it asked for recovery first.
    note = tmp_path / "lens-unbound.json"
    note.write_text("{}")
    sensor = tmp_path / "video4linux" / "v4l-subdev0"
    helper = lens_helper(tmp_path, f'echo "args:$*" >> {tmp_path}/lens-args\n'
                         f'if [ "$1" = --recover ]; then rm {note}; mkdir {sensor}; '
                         f'echo "ov5647 10-0036" > {sensor}/name; echo not-a-path; fi')
    r = board(CAM_LENS=helper, CAM_LENS_NOTE=str(note), CAM_WAIT_TRIES="1")
    assert r.returncode == 0, r.stderr
    assert r.stdout.split()[0] == "libcamerasrc"  # and the recovery's stdout went nowhere near the pipeline
    assert (tmp_path / "lens-args").read_text() == "args:--recover\nargs:\n"


def test_no_note_no_recovery_call(board, tmp_path):
    board.node("v4l-subdev0", "ov5647 10-0036")
    helper = lens_helper(tmp_path, f'echo "args:$*" >> {tmp_path}/lens-args')
    r = board(CAM_LENS=helper, CAM_LENS_NOTE=str(tmp_path / "no-note.json"))
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "lens-args").read_text() == "args:\n"


# --- the unit is ready when video leaves the Pi, and is watched from then on (#26) -----------------------------------

@pytest.fixture
def watched(board, tmp_path):
    """Run the script as systemd does (NOTIFY_SOCKET set) for two seconds, with `ss` reporting the given acknowledged
    bytes, one reading a call, the last one repeated; returns what it told systemd, in order."""
    stub = tmp_path / "bin-hw"
    stub.mkdir()

    def run(readings, lost=0, left=(), **env):
        """lost: how many messages to systemd fail. left: pids in the unit's control group besides the script's."""
        group = tmp_path / "cgroup" / Path("/proc/self/cgroup").read_text().splitlines()[0].split(":", 2)[2].lstrip("/")
        group.mkdir(parents=True, exist_ok=True)
        (group / "cgroup.procs").write_text("".join(f"{p}\n" for p in left))
        told, calls = tmp_path / "told", tmp_path / "ss-args"
        told.write_text("")
        queue = tmp_path / "readings"
        queue.write_text("".join(f"{r}\n" for r in readings))
        pid = tmp_path / "pid"
        for name, body in (
                # first a busier connection of another program to the same port, which must not count
                ("ss", f'echo "$*" >> {calls}\n'
                       'echo \'0 0 10.21.2.33:40000 10.21.0.1:1935 users:(("visitor",pid=1,fd=3))\'\n'
                       'echo " cubic bytes_sent:5 bytes_acked:777777777 bytes_received:1"\n'
                       f'[ -e {pid} ] || exit 0\nn=$(head -1 {queue})\n'
                       f'[ "$(wc -l < {queue})" -gt 1 ] && sed -i 1d {queue}\n'
                       f'echo "0 0 10.21.2.33:41000 10.21.0.1:1935 users:((gst,pid=$(cat {pid}),fd=9))"\n'
                       '[ "$n" = none ] || echo " cubic bytes_sent:999999999 bytes_acked:$n bytes_received:3500"\n'),
                ("systemd-notify", f'echo "$*" >> {told}\n'
                                   f'[ "$(wc -l < {told})" -gt {lost} ]\n'),
                ("stream", f"echo $$ > {pid}.new; mv {pid}.new {pid}; exec sleep 2\n")):
            (stub / name).write_text("#!/bin/sh\n" + body)
            (stub / name).chmod(0o755)
        r = board(**{"CAM_SRC": "videotestsrc", "GST_LAUNCH": str(stub / "stream"), "WATCH_SECS": "0.05",
                     "READY_SECS": "0.05", "CGROUP_FS": str(tmp_path / "cgroup"), "NOTIFY_SOCKET": "/run/none", **env})
        if left:
            return r
        assert r.returncode == 0, r.stderr
        return told.read_text().splitlines(), calls.read_text() if calls.exists() else ""
    return run


def test_the_unit_is_ready_only_once_video_is_acknowledged(watched):
    told, asked = watched([0, 3500, 3500, 60000, 70000, 80000])
    assert told[0].startswith("--ready") and told[1:] == ["WATCHDOG=1"] * 2  # 70000, 80000, then nothing more came
    assert "dport = :1935" in asked


@pytest.mark.parametrize("readings", [["none"], [0], [3500]], ids=["no connection", "nothing sent", "handshake only"])
def test_a_pipeline_that_sends_no_video_never_makes_the_unit_ready(watched, readings):
    assert watched(readings)[0] == []


def test_a_ready_that_did_not_get_through_is_said_again(watched):
    told, _ = watched([60000], lost=2)
    assert len(told) == 3 and all(t.startswith("--ready") for t in told)


def test_a_process_of_an_earlier_run_that_systemd_could_not_end_fails_the_unit(watched):
    """#26: a stuck gst-plugin-scanner; a new run would hang behind it and leave one more, every nine minutes."""
    r = watched([60000], left=[os.getpid()])
    assert r.returncode == CAMERA_STUCK and f"({os.getpid()})" in r.stderr and "Power-cycle" in r.stderr
    assert "gst-inspect" not in r.stderr and r.stdout == ""


def test_the_port_watched_is_the_one_published_to(watched):
    assert "dport = :11935" in watched([60000], RTMP_DEST="rtmp://127.0.0.1:11935/pib/test")[1]
    assert "dport = :1935" in watched([60000], RTMP_DEST="rtmp://[fd00::1]/pib/a:99")[1].splitlines()[-1]


def test_nothing_is_watched_when_systemd_did_not_start_the_script(watched):
    told, asked = watched([60000, 70000], NOTIFY_SOCKET="")
    assert told == [] and asked == ""


def test_the_unit_takes_the_scripts_word_for_ready_and_alive():
    unit = (SCRIPT.parent / "cam.service").read_text().splitlines()
    assert {"Type=notify", "NotifyAccess=all", "TimeoutStartSec=180", "WatchdogSec=60"} <= set(unit)


# --- the direct feed on TCP port 4444 (#21); tests/ci/feed.py runs it ------------------------------------------------

@pytest.mark.parametrize("encoder", ["hw", "sw"])
@pytest.mark.parametrize("source", ["csi", "usb", "test"])
def test_every_source_goes_to_the_gateway_and_to_the_direct_feed_from_one_encoder(board, source, encoder):
    if source == "csi":
        board.node("v4l-subdev0", "ov5647 10-0036")
    (board.byid / "usb-MACROSILICON_2109-video-index0").touch()
    r = board(encoder=encoder, **({"CAM_SRC": "videotestsrc"} if source == "test" else {}))
    assert r.returncode == 0, r.stderr
    words = r.stdout.split()
    assert words[0] == {"csi": "libcamerasrc", "usb": "v4l2src", "test": "videotestsrc"}[source]
    assert words.count("x264enc") + words.count("v4l2h264enc") == 1
    pipeline, rtmp, feed = " ".join(words).split(" h264. ! ")
    assert pipeline.endswith("h264parse ! tee name=h264")
    assert rtmp == "queue ! flvmux ! rtmpsink location=rtmp://127.0.0.1/pib/test"
    assert feed.startswith("queue leaky=downstream !") and "udpsink host=127.0.0.1 port=4444" in feed


def test_the_feed_unit_runs_with_the_stream_and_cannot_take_it_along():
    units = {name: (SCRIPT.parent / name).read_text().splitlines() for name in ("cam.service", "cam-feed.service")}
    assert "Wants=fpgas-cam-feed.service" in units["cam.service"]  # and not Requires= or BindsTo=
    assert sum("feed" in line and not line.startswith("#") for line in units["cam.service"]) == 1
    assert {"BindsTo=fpgas-cam.service", "After=fpgas-cam.service", "Restart=always"} <= set(units["cam-feed.service"])
