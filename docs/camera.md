# The camera on a Pi host

**You operate the fleet and want to know how a Pi's camera reaches the board's page, to fix or change a
feed.** From fpgas.online-cam's [`gst-libcam.sh`](../gst-libcam.sh) and [`cam.service`](../cam.service) (main
7f23b8c) and the gateway roles `stream_server` and `webrtc` in
[fpgas.online-infra](https://github.com/fpgas-online/fpgas.online-infra) (main, read 2026-10-07).

## On the Pi

`fpgas-cam.service` runs `/usr/local/bin/fpgas-gst-libcam.sh`, which:

1. finds a camera: a CSI camera through libcamera first, else a USB (UVC) capture device, such as the HDMI
   grabbers on the NeTV2 hosts;
2. if it finds neither after a few tries, exits with status 78. The unit does not restart on 78
   (`RestartPreventExitStatus=78`): a CSI camera can only be connected with the board off. After plugging in a
   USB grabber: `sudo systemctl restart fpgas-cam`;
3. encodes H.264 at 6 frames per second (`FPS`, default 6), with the hardware encoder (`v4l2h264enc`) where
   there is one and `x264enc` where there is not (a Pi 5), with one keyframe per second, and a clock
   (`clockoverlay`) drawn over the picture, with the zone the Pi keeps: `04:33:16 UTC`;
4. publishes to `rtmp://<the Pi's default gateway>/pib/<the Pi's short name>`. The gateway is read from the
   route table (`ip -json route show default`, parsed with `jq`), not from a setting; `RTMP_DEST` in the
   environment replaces the whole URL (`gst-libcam.sh` at be6db4f, lines 15 and 106-124).

Any other failure (the stream server restarting, say) is retried every second.

## On the gateway

`stream_server` runs nginx-rtmp, which takes the Pi's stream and serves it as HLS under `/live`
(`https://<site>/live/<name>.m3u8`, which a desktop player such as VLC opens). Where `webrtc_additional_hosts`
is set (in `host_vars/fpgas.online.yml`, so on tweed), `webrtc` runs mediamtx, which serves the same streams
over WebRTC (WHEP).

The HLS under `/live` is served with `Cache-Control: no-cache`, because a cached live playlist is stale by
definition (`stream_server`, `live-hls.conf.j2`, infra main, read 2026-10-07). The board pages embed that
playlist, and each also offers the direct URL for a desktop player,
`vlc https://<domain>/live/<the Pi's host name>.m3u8` (from the earlier docs page, not re-checked). The address
form is the site's: `stream_url` in `pibfpgas/src/pibfpgas/pis.py`, printed by
`pibfpgas/src/pibfpgas/templates/fpga.html` and `ttsite/src/ttsite/templates/ttsite/board.html`
(fpgas.online-site main b819a34). On 31 Dec 2026, one request as a visitor for one board's playlist at that
address was answered with a playlist (status 200, first line `#EXTM3U`).

On the gateway, `systemctl status nginx-rtmp mediamtx` and `sudo journalctl -u nginx-rtmp` show whether a stream
arrives; without `sudo`, journalctl prints "No entries"
([run on the welland gateway](https://github.com/fpgas-online/fpgas.online-docs/issues/254#issuecomment-8142521076)).
On the Pi, `journalctl -u fpgas-cam` shows the pipeline's own messages.

## Latency

Latency is a deliberate trade. nginx-rtmp can only cut an HLS fragment at a keyframe, so the GOP length is
the floor on fragment length, and the player starts three fragments behind the newest. A 60-frame GOP at
6 fps meant 10-second fragments and about 40 seconds glass-to-glass (measured 2026-08-30). One keyframe per
second and a 900 ms server fragment bring that to about 4 seconds. The board page shows this HLS player as
its slower view, behind **rewind**; its fast view is WebRTC. At welland on 2026-12-24 (UTC), 8 Chrome
readings of the slower view ran 3.8 to 4.5 s over ten minutes
([the record](https://github.com/fpgas-online/fpgas.online-docs/issues/254#issuecomment-8142349282)). The
[CI latency job](https://github.com/fpgas-online/fpgas.online-cam/blob/main/.github/workflows/ci.yml) of
fpgas.online-cam read 3.51 to 4.55 s in two runs on 2026-12-25 (UTC), with medians of 4.02 and 3.98 s
([run 51845422814](https://github.com/fpgas-online/fpgas.online-cam/actions/runs/51845422814), [run 51846385554](https://github.com/fpgas-online/fpgas.online-cam/actions/runs/51846385554)), in a container. Both read the clock in the picture,
which shows whole seconds, so each reading is the delay plus up to one second. Together they fit a steady
delay of about 4 s. The WebRTC path above is separate.

## Which Pis have a camera

No list is kept per Pi. On a Pi, `systemctl status fpgas-cam` says: running, or stopped with status 78 where
there is no camera.
