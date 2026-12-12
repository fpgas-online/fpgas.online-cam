# The camera on a Pi host

**You operate the fleet and want to know how a Pi's camera reaches the board's page, to fix or change a
feed.** From this repository's [`gst-libcam.sh`](../gst-libcam.sh) and [`cam.service`](../cam.service) (main
0c974d5) and the gateway roles `stream_server` and `webrtc` in
[fpgas.online-infra](https://github.com/fpgas-online/fpgas.online-infra) (main, read 2026-10-07).

## On the Pi

`fpgas-cam.service` runs `/usr/local/bin/fpgas-gst-libcam.sh`, which:

1. finds a camera: a CSI camera through libcamera first, else a USB (UVC) capture device, such as the HDMI
   grabbers on the NeTV2 hosts;
2. if it finds neither after a few tries, exits with status 78. The unit does not restart on 78
   (`RestartPreventExitStatus`): a CSI camera can only be connected with the board off. After plugging in a
   USB grabber: `sudo systemctl restart fpgas-cam`;
3. encodes H.264 at 6 frames per second (`FPS`, default 6), with the hardware encoder (`v4l2h264enc`) where
   there is one and `x264enc` where there is not (a Pi 5), with one keyframe per second, and a clock
   (`clockoverlay`) drawn over the picture, with the zone the Pi keeps: `04:33:16 UTC`;
4. publishes to `rtmp://<the Pi's default gateway>/pib/<the Pi's short name>`. The gateway is read from the
   route table (`ip -json route show default`, parsed with `jq`), not from a setting; `RTMP_DEST` in the
   environment replaces the whole URL (`gst-libcam.sh` lines 15 and 66-84, read 2026-10-07).

On a Pi 5 with a CSI camera it first asks whether the camera has a lens motor, with a short capture
([Lens motor](../README.md#lens-motor-autofocus-cameras)). If that capture hangs in the kernel and cannot be
killed, the script exits with status 79 and the unit is not restarted either: power-cycle the Pi.

`active` means that the gateway gets video: the unit is `activating` until the stream server has acknowledged the
first of it, about 20 seconds in all. `systemctl restart fpgas-cam` waits for that too. If it takes more than 180
seconds, or the video stops for a minute, systemd ends the unit and starts it again. If something of the old run
cannot be ended, the new one stops with status 79.

Any other failure (the stream server restarting, say) is retried every second.

## The direct feed, port 4444

TCP port 4444 of the Pi gives the camera's H.264 to whoever connects, over IPv4 or IPv6, with nothing in
between: no RTMP, HLS or WebRTC, and no second encoder. From outside, the gateway forwards a port of its own to
it for each Pi: `<s><pp>44` at Welland (switch 1 port 7: 10744), `<100+N>44` at PS1.

```sh
ffplay -f h264 -framerate 6 -fflags nobuffer -flags low_delay tcp://welland.fpgas.online:10744
mpv --profile=low-latency --demuxer-lavf-format=h264 --container-fps-override=6 tcp://welland.fpgas.online:10744
vlc --demux=h264 --h264-fps=6 tcp://welland.fpgas.online:10744
```

The stream is raw H.264 (Annex B) with no container, so it carries no times; hence the frame rate in the
commands. It starts at the next keyframe, so within a second, and every keyframe has the SPS and PPS before it.

`fpgas-cam-feed.service` serves it, in a process of its own. `gst-libcam.sh` sends it the encoded video over
loopback UDP, which waits for nobody, so a client, or the loss of the whole service, cannot hold up the stream
to the gateway. The service runs only while `fpgas-cam` is `active`: when the gateway gets no video there is no
direct feed either, and with no camera the port is closed.

- A client that falls more than 30 frames behind (5 seconds), beyond what the socket buffers hold, is disconnected.
- There is room for about 25 clients. One too many ends the process and with it every client's connection;
  systemd starts it again after 5 seconds, and that start took some 8 seconds more on an emulated Pi with a busy
  processor. One client can do this again and again, and then nobody has the direct feed; the stream to the gateway
  goes on.
- The service may use a quarter of one processor core at most (`CPUQuota` in its unit). The port is open to the
  internet, and without the limit five clients that sent data to it took so much of that emulated Pi that the
  stream to the gateway lost nearly half of its frames.
- If something else on the Pi has the port, the service tries again every 5 seconds, and
  `journalctl -u fpgas-cam-feed` says `Address already in use`.

## On the gateway

`stream_server` runs nginx-rtmp, which takes the Pi's stream and serves it as HLS under `/live`
(`https://<site>/live/<name>.m3u8`, which a desktop player such as VLC opens). Where `webrtc_additional_hosts`
is set (in `host_vars/fpgas.online.yml`, so on tweed), `webrtc` runs mediamtx, which serves the same streams
over WebRTC (WHEP).

The HLS under `/live` is served with `Cache-Control: no-cache`, because a cached live playlist is stale by
definition (`stream_server`, `live-hls.conf.j2`, infra main, read 2026-10-07). The board pages embed that
playlist, and each also offers the direct URL for a desktop player, `vlc https://<domain>/live/pi<N>.m3u8`
(from the earlier docs page, not re-checked).

On the gateway, `systemctl status nginx mediamtx` and `journalctl -u nginx` show whether a stream arrives; on
the Pi, `journalctl -u fpgas-cam` shows the pipeline's own messages.

## Latency

Latency is a deliberate trade. nginx-rtmp can only cut an HLS fragment at a keyframe, so the GOP length is
the floor on fragment length, and the player starts three fragments behind the newest. A 60-frame GOP at
6 fps meant 10-second fragments and about 40 seconds glass-to-glass (measured 2026-08-30); one keyframe per
second plus a 900 ms server fragment brings that to roughly 5 seconds (header comment of `gst-libcam.sh`,
main 4e75e21, read 2026-10-07). The WebRTC path above is separate.

## Which Pis have a camera

No list is kept per Pi. On a Pi, `systemctl status fpgas-cam` says: active, the gateway gets
video; activating, it does not yet; failed with status 78 where there
is no camera; or failed with status 79 where there is one that a stuck process holds.
