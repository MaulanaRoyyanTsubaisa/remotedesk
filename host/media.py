"""Pipeline GStreamer: tangkap layar -> encode H.264 di GPU, tangkap audio -> Opus.

Semua berat (capture, scaling, encode) jalan di GPU/C; Python hanya meneruskan paket.
"""
import os
import shutil
import subprocess
import threading

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GstVideo  # noqa: E402

Gst.init(None)


def _has(el):
    return Gst.ElementFactory.find(el) is not None


def pick_encoder():
    """Urutan: VA-API (AMD/Intel) -> NVENC -> x264 (CPU, cadangan)."""
    if _has("vah264enc") and _has("vapostproc"):
        return "va"
    if _has("nvh264enc"):
        return "nv"
    return "x264"


class VideoPipeline:
    def __init__(self, fd, node_id, width, height, fps, bitrate_kbps, on_frame, on_error):
        self.on_frame = on_frame
        self.on_error = on_error
        self.kind = pick_encoder()
        fd = os.dup(fd)  # pipewiresrc menutup fd-nya sendiri saat berhenti
        src = (f"pipewiresrc fd={fd} path={node_id} do-timestamp=true keepalive-time=250 "
               f"! queue max-size-buffers=1 max-size-time=0 max-size-bytes=0 leaky=downstream "
               f"! videorate drop-only=true max-rate={fps} ")
        gop = fps * 10
        if self.kind == "va":
            enc = (f"! vapostproc ! video/x-raw(memory:VAMemory),format=NV12,width={width},height={height} "
                   f"! vah264enc name=enc b-frames=0 ref-frames=1 key-int-max={gop} rate-control=cbr "
                   f"bitrate={bitrate_kbps} cpb-size={bitrate_kbps // 2} target-usage=6 ")
        elif self.kind == "nv":
            enc = (f"! cudaupload ! cudaconvertscale ! video/x-raw(memory:CUDAMemory),format=NV12,width={width},height={height} "
                   f"! nvh264enc name=enc preset=low-latency-hq rc-mode=cbr zerolatency=true bframes=0 "
                   f"gop-size={gop} bitrate={bitrate_kbps} ")
        else:
            enc = (f"! videoconvert ! videoscale ! video/x-raw,format=I420,width={width},height={height} "
                   f"! x264enc name=enc tune=zerolatency speed-preset=ultrafast key-int-max={gop} "
                   f"bitrate={bitrate_kbps} threads=4 ")
        sink = ("! h264parse config-interval=-1 ! video/x-h264,stream-format=byte-stream,alignment=au "
                "! appsink name=sink emit-signals=true sync=false max-buffers=4 drop=false")
        self.desc = src + enc + sink
        self.pipeline = Gst.parse_launch(self.desc)
        self.sink = self.pipeline.get_by_name("sink")
        self.sink.connect("new-sample", self._on_sample)
        self._bus_thread_stop = False
        self._bus_thread = threading.Thread(target=self._bus_loop, daemon=True)

    def _bus_loop(self):
        bus = self.pipeline.get_bus()
        while not self._bus_thread_stop:
            msg = bus.timed_pop_filtered(200 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if msg is None:
                continue
            if msg.type == Gst.MessageType.ERROR:
                err, dbg = msg.parse_error()
                self.on_error(f"{err.message} ({dbg})")
            else:
                self.on_error("stream video selesai (EOS)")
            return

    def _on_sample(self, sink):
        sample = sink.emit("pull-sample")
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if ok:
            key = not buf.has_flags(Gst.BufferFlags.DELTA_UNIT)
            self.on_frame(bytes(info.data), key)
            buf.unmap(info)
        return Gst.FlowReturn.OK

    def request_keyframe(self):
        ev = GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0)
        self.sink.send_event(ev)

    def start(self):
        self.pipeline.set_state(Gst.State.PLAYING)
        self._bus_thread.start()

    def stop(self):
        self._bus_thread_stop = True
        self.pipeline.set_state(Gst.State.NULL)


def default_monitor_source():
    """Nama sumber 'monitor' dari output audio default (suara yang sedang diputar)."""
    if shutil.which("pactl"):
        try:
            sink = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True,
                                  timeout=3).stdout.strip()
            if sink:
                return sink + ".monitor"
        except Exception:
            pass
    return None


class AudioPipeline:
    def __init__(self, bitrate, on_packet, on_error):
        self.on_packet = on_packet
        self.on_error = on_error
        dev = default_monitor_source()
        dev_prop = f'device="{dev}" ' if dev else ""
        desc = (f"pulsesrc {dev_prop}buffer-time=20000 latency-time=5000 do-timestamp=true "
                f"! queue max-size-time=40000000 leaky=downstream "
                f"! audioconvert ! audioresample ! audio/x-raw,rate=48000,channels=2 "
                f"! opusenc bitrate={bitrate} frame-size=10 audio-type=restricted-lowdelay "
                f"! appsink name=sink emit-signals=true sync=false max-buffers=8 drop=true")
        self.pipeline = Gst.parse_launch(desc)
        self.pipeline.get_by_name("sink").connect("new-sample", self._on_sample)

    def _on_sample(self, sink):
        buf = sink.emit("pull-sample").get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if ok:
            self.on_packet(bytes(info.data))
            buf.unmap(info)
        return Gst.FlowReturn.OK

    def start(self):
        self.pipeline.set_state(Gst.State.PLAYING)

    def stop(self):
        self.pipeline.set_state(Gst.State.NULL)
