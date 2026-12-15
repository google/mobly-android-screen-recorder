# Copyright 2024 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Host-side video (and audio) encoder for Mobly recording services.

Mobly's host-side recorders receive *frames* (JPEG/PNG bytes or HxWx3 BGR
arrays), optionally alongside raw PCM audio, and encode them into a single
video file. This module provides one shared encoder for them that:

* Encodes with modern codecs: VP9 (libvpx) or AV1 (libaom) video and Opus
  audio. The container follows the output file extension (``.mp4``, ``.webm``
  or ``.mkv``); all carry VP9/AV1/Opus. The video is written as limited-range
  ("tv") video whatever the input's range, because Chrome's hardware decoders
  do not play full-range VP9.
* Runs FFmpeg as a *subprocess* instead of linking it into the Python process.
  Nothing here depends on numpy, OpenCV or PyAV. Decoding, scaling and encoding
  all happen in the child process, off the Python interpreter entirely.
* Decouples capture from encoding. ``add_frame()`` never blocks on the
  encoder: frames are handed to a dedicated encoder thread through a queue
  whose in-memory footprint is bounded; when the encoder falls behind, frames
  are spilled to a spool file on disk instead of being dropped or stalling the
  capture loop (which, for Android, would back-pressure the device).
* Optionally (``hw_accel=True``) uses a GPU encoder (NVENC, QuickSync, AMF,
  Media Foundation) when the FFmpeg build and the host have one, and falls
  back to the software encoder otherwise. The software path is the baseline
  that is guaranteed to work; hardware is a speed-up where it exists.

The encoder is intentionally device-agnostic: nothing is executed on the
device under test.

Typical use::

  encoder = video_encoder.VideoEncoder(
      '/tmp/video.mp4', fps=30, codec=video_encoder.Codec.VP9,
      audio=video_encoder.AudioConfig())
  encoder.add_frame(jpeg_bytes)             # one frame at 1/fps
  encoder.add_frame(jpeg_bytes, count=3)    # hold the frame for 3 ticks
  encoder.add_blank_frame()                 # black frame (e.g. disconnect)
  encoder.add_audio(pcm_s16le_bytes)
  encoder.close()
"""

from __future__ import annotations

import atexit
from collections.abc import Callable, Sequence
import dataclasses
import enum
import fractions
import functools
import json
import logging
import os
import queue
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from typing import Any, IO, Literal

_LOG = logging.getLogger(__name__)

# Bound at import time: recorder unit tests mock ``subprocess.Popen`` to fake
# the device-side process, which must not swallow the ffmpeg child.
_Popen = subprocess.Popen

# Environment variable to override the ffmpeg binary path.
_FFMPEG_RESOURCE = ''
_FFPROBE_RESOURCE = ''
FFMPEG_ENV_VAR = 'MOBLY_FFMPEG_BINARY'

# Bytes of frame data allowed to sit in the in-memory queue before new frames
# are spilled to disk. ~1080p JPEG frames are 100-300KB, so this is a few
# hundred frames.
_DEFAULT_MAX_BUFFER_BYTES = 64 * 1024 * 1024
# Largest frame dimension accepted.
_MAX_FRAME_DIMENSION = 8192
# If the audio track falls further behind the video track than this, silence
# is inserted to keep the tracks aligned. Normal capture jitter is well below
# this; stop()/start() gaps and reconnects are seconds. This also bounds how
# far FFmpeg's muxer has to buffer video while waiting for audio.
_AUDIO_RESYNC_SEC = 0.5
# Requested size of the pipes feeding FFmpeg (Linux only; best effort).
_PIPE_BYTES = 1024 * 1024
# How long close() waits for FFmpeg to drain its queues and finalize the file.
_FINISH_TIMEOUT_SEC = 600
_SUBPROCESS_TIMEOUT_SEC = 60

_JPEG_MAGIC = b'\xff\xd8'
# EBML size of the Matroska segment, which is streamed and never finalized.
_MKV_UNKNOWN_SIZE = b'\x01\xff\xff\xff\xff\xff\xff\xff'
_PNG_MAGIC = b'\x89PNG\r\n\x1a\n'

# JPEG/PNG bytes or an HxWx3 uint8 BGR array (numpy-like, duck-typed).
FrameData = Any


class Error(Exception):
  """Raised when the encoder fails."""


@enum.unique
class Codec(enum.StrEnum):
  """Video codecs supported by the encoder."""

  # AV1 via libaom. Best compression; realtime speed is capped at cpu-used=8
  # which may not sustain 30fps at 1080p on a busy host.
  AV1 = 'av1'
  # VP9 via libvpx. Universally decodable (incl. OpenCV/cv2) and fast enough
  # for realtime 1080p on typical lab hosts. Default.
  VP9 = 'vp9'


# Software encoder name and options per codec. Constant-quality (crf) mode:
# static screens cost nothing, busy screens stay legible. A caller-set bit
# rate caps the crf encode (constrained quality) rather than replacing it.
_CODEC_SETTINGS = {
    Codec.AV1: (
        'libaom-av1',
        {
            'usage': 'realtime',
            'cpu-used': '8',
            'tune-content': 'screen',
            'row-mt': '1',
            'tile-columns': '2',
            'lag-in-frames': '0',
            'crf': '35',
        },
    ),
    Codec.VP9: (
        'libvpx-vp9',
        {
            'deadline': 'realtime',
            'cpu-used': '8',
            # Screen-content rate control: 26% smaller on a UI scroll and 8%
            # smaller on natural video at the same PSNR/SSIM (Pixel 8 frames).
            'tune-content': 'screen',
            'row-mt': '1',
            'tile-columns': '2',
            'lag-in-frames': '0',
            # Tuned from 33 -> 42 to cut file size ~41-45% (eliminating the
            # fleet storage regression vs. legacy H.264) while keeping UI text
            # ~3.5 dB sharper than legacy (39.7 vs. 36.2 dB PSNR).
            'crf': '42',
        },
    ),
}
_AUDIO_ENCODER = 'libopus'

# Hardware encoders tried, in order, when ``hw_accel=True``. Only encoders
# that accept frames from system memory are listed (NVIDIA NVENC, Intel
# QuickSync, AMD AMF, Windows Media Foundation); VAAPI needs an explicit
# hw-frames upload path and is left out. Each is validated by actually
# encoding a couple of frames, so a build that links e.g. NVENC but runs on a
# host without an NVIDIA GPU falls back to software.
_HW_ENCODERS = {
    Codec.AV1: ('av1_nvenc', 'av1_qsv', 'av1_amf', 'av1_mf'),
    Codec.VP9: ('vp9_qsv',),
}
_HW_PIX_FMT = 'nv12'
# Hardware encoders have no constant-quality mode in common, so when the
# caller does not set a bit rate pick one from the pixel rate (~0.1 bit/pixel
# per frame: ~6 Mbps for 1080p30, plenty for screen content).
_HW_BITS_PER_PIXEL = 0.1
# Output color range. JPEG frames (scrcpy's screen stream) decode as full-range
# ("pc") YUV. FFmpeg 6.1 converted them to limited range implicitly on the way
# to `yuv420p`, but FFmpeg 8.1 keeps
# them full range, and Chrome's hardware decoders do not play full-range VP9:
# Linux VA-API fails as soon as playback starts, and so does macOS Apple
# Silicon when the file is served by HTTP range requests (it plays from a
# Blob). Software decoding plays it, and so does the same bitstream flagged
# limited range. So the filter graph converts the pixels explicitly and the
# encoder tags the stream (VP9/AV1 headers, MP4 `vpcC`) the same way, which
# gives the same output with either FFmpeg version.
_COLOR_RANGE = 'tv'
# Output color space, declared rather than left to swscale's defaults so every
# input produces the same, fully tagged stream. The pixels are what the
# pipeline always produced: BT.601 (SMPTE 170M) luma/chroma coefficients from
# both JPEG frames (scrcpy decodes them that way) and RGB frames (swscale's
# default RGB->YUV matrix), with sRGB/BT.709 primaries and transfer. Only the
# tags were incomplete: FFmpeg 8.1 tagged the JPEG path's matrix and nothing
# else, PNG/BGR input (Windows recorder, webcams) and FFmpeg 6.1 left all three
# unspecified. Players then fall back to a platform default (Chrome: BT.601 in
# software decode on Linux, BT.709 on macOS), so the same file could render
# with a visible hue shift on a Mac. Keeping BT.601 instead of converting to
# BT.709 avoids a lossy YUV->RGB->YUV pass in swscale (about one code value of
# bias on neutral colours) and leaves existing output byte-identical.
_COLOR_MATRIX = 'smpte170m'
_COLOR_PRIMARIES = 'bt709'
_COLOR_TRC = 'bt709'
_COLOR_TAG_ARGS = (
    '-colorspace',
    _COLOR_MATRIX,
    '-color_primaries',
    _COLOR_PRIMARIES,
    '-color_trc',
    _COLOR_TRC,
)


@dataclasses.dataclass(frozen=True)
class AudioConfig:
  """PCM input format for ``add_audio``; output is always Opus.

  Attributes:
    sample_rate: Input sample rate in Hz.
    channels: Number of interleaved channels.
    sample_width: Bytes per sample (only 2, i.e. s16le, is supported).
  """

  sample_rate: int = 48000
  channels: int = 2
  sample_width: int = 2

  @property
  def layout(self) -> str:
    """Returns the FFmpeg channel layout name ('mono' or 'stereo')."""
    return {1: 'mono', 2: 'stereo'}[self.channels]


@dataclasses.dataclass
class Stats:
  """Counters for diagnostics and benchmarks."""

  frames_queued: int = 0
  frames_encoded: int = 0
  frames_failed: int = 0
  frames_spilled: int = 0
  # Per-channel samples of silence inserted to keep audio aligned with video.
  audio_silence_samples: int = 0
  # FFmpeg encoder actually used (e.g. 'libvpx-vp9', 'av1_nvenc'); set when
  # the output is opened on the first frame.
  encoder_name: str | None = None


class _Format(enum.Enum):
  """Wire format of frames fed to FFmpeg's stdin."""

  MJPEG = 'mjpeg'
  PNG = 'png'
  BGR24 = 'bgr24'  # Packed raw.


@dataclasses.dataclass(frozen=True)
class _Frame:
  """A parsed input frame."""

  fmt: _Format
  width: int
  height: int
  data: bytes


class _Spilled:
  """A frame spilled to the spool file."""

  __slots__ = ('offset', 'size', 'fmt', 'width', 'height')

  def __init__(
      self,
      offset: int,
      size: int,
      fmt: _Format | None = None,
      width: int = 0,
      height: int = 0,
  ):
    self.offset = offset
    self.size = size
    self.fmt = fmt
    self.width = width
    self.height = height


class _Item:
  """One unit of work for the encoder thread."""

  __slots__ = ('kind', 'data', 'count')

  def __init__(
      self, kind: Literal['frame', 'blank', 'audio'], data: Any, count: int = 1
  ):
    self.kind = kind
    self.data = data
    self.count = count


class _PipeWriter:
  """Feeds one FFmpeg input pipe from its own thread.

  FFmpeg only consumes an input as fast as the muxer can interleave it with
  the other inputs, so writing video and audio from one thread could deadlock
  (video write blocked while FFmpeg waits for audio). Each pipe therefore has
  its own writer; the encoder thread only enqueues.
  """

  def __init__(
      self,
      fd: int,
      name: str,
      on_written: Callable[[int], None] | None = None,
  ):
    self._fd = fd
    self._on_written = on_written
    self._queue: queue.SimpleQueue[tuple[bytes, int] | None] = (
        queue.SimpleQueue()
    )
    self.error: OSError | None = None
    self._thread = threading.Thread(target=self._run, name=name, daemon=True)
    self._thread.start()

  def write(self, data: bytes, accounted_bytes: int = 0) -> None:
    """Queues ``data`` for the pipe; a no-op once the pipe has failed."""
    if self.error is None:
      self._queue.put((data, accounted_bytes))
    elif accounted_bytes and self._on_written is not None:
      self._on_written(accounted_bytes)

  def finish(self) -> None:
    """Asks the writer to close the pipe once the queued data is written."""
    self._queue.put(None)

  def join(self, timeout: float | None = None) -> bool:
    """Waits for the writer thread; returns True if it has exited."""
    self._thread.join(timeout)
    return not self._thread.is_alive()

  def close(self) -> None:
    """Flushes queued data, closes the pipe and joins the thread."""
    self.finish()
    self.join()

  def _run(self) -> None:
    """Writer thread body: drains the queue into the pipe until the sentinel."""
    try:
      while True:
        item = self._queue.get()
        if item is None:
          break
        data, accounted_bytes = item
        try:
          if self.error is not None:
            continue  # Drain so the encoder thread never blocks.
          view = memoryview(data)
          while view:
            try:
              n = os.write(self._fd, view)
              view = view[n:]
            except OSError as e:
              self.error = e
              break
        finally:
          if accounted_bytes and self._on_written is not None:
            self._on_written(accounted_bytes)
    finally:
      try:
        os.close(self._fd)
      except OSError:
        pass


class _Sink:
  """Running FFmpeg process and its input pipes (encoder-thread only)."""

  def __init__(
      self,
      process: subprocess.Popen[bytes],
      video: _PipeWriter,
      audio: _PipeWriter | None,
      stderr: IO[bytes],
      fmt: _Format,
      width: int,
      height: int,
      in_width: int,
      in_height: int,
  ):
    self.process = process
    self.video = video
    self.audio = audio
    self.stderr = stderr
    self.fmt = fmt
    # Output size.
    self.width = width
    self.height = height
    # Native size of the first frame; what the BGR24 raw demuxer expects.
    self.in_width = in_width
    self.in_height = in_height
    self.video_pts = 0  # Frames written.
    self.audio_pts = 0  # Per-channel samples written.
    self.last_frame: bytes | None = None
    self.blank_frame: bytes | None = None
    # MJPEG only: frames are sent once with timestamps (see _mkv_header).
    self.vfr = fmt == _Format.MJPEG
    # Timestamp of the last frame sent in VFR mode.
    self.last_sent_pts = -1


class VideoEncoder:
  """Encodes frames pushed from a capture loop into an MP4/WebM file.

  All public methods are thread-safe. ``add_*`` methods return immediately;
  encoding happens on a background thread. ``close()`` drains the queue,
  finalizes the file and re-raises any fatal encoder error.
  """

  def __init__(
      self,
      output_path: str,
      fps: float,
      *,
      codec: Codec | str = Codec.VP9,
      width: int | None = None,
      height: int | None = None,
      audio: AudioConfig | None = None,
      bit_rate: int | None = None,
      threads: int | None = None,
      hw_accel: bool = False,
      max_buffer_bytes: int = _DEFAULT_MAX_BUFFER_BYTES,
      spool_dir: str | None = None,
      log: logging.Logger | logging.LoggerAdapter[Any] | None = None,
  ) -> None:
    """Initializes the encoder and starts the encoder thread.

    Args:
      output_path: Destination file. The container is chosen from the
        extension: ``.mp4`` (default for unknown extensions), ``.webm`` or
          ``.mkv``.
      fps: Output frame rate. Every frame added advances time by 1/fps.
      codec: Video codec, see ``Codec``.
      width: Output width. Defaults to the first frame's width.
      height: Output height. Defaults to the first frame's height.
      audio: If set, enables an Opus audio track fed by ``add_audio``.
      bit_rate: Optional video bit rate in bits/s. The software encoders always
        run in constant-quality (crf) mode, which is what screen recordings want
        (static screens cost nothing, busy screens stay legible); a bit rate
        caps that encode (constrained quality). Hardware encoders use it as
        their target bit rate.
      threads: Encoder threads. Defaults to min(4, cpu_count).
      hw_accel: Try GPU encoders (NVENC/QuickSync/AMF/MediaFoundation) for the
        chosen codec before falling back to the software encoder. Off by
        default: lab hosts rarely have a usable GPU and the software path is the
          one that is guaranteed to work. ``stats.encoder_name`` tells which
          encoder was used.
      max_buffer_bytes: Bound on queued frame bytes held in memory; beyond this
        frames are spilled to a spool file.
      spool_dir: Directory for the spool file. Defaults to the output's dir.
      log: Logger to use.

    Raises:
      Error: If FFmpeg or its software encoder for ``codec`` is not available,
        or audio is requested on a platform that cannot pass a second pipe to
        FFmpeg (Windows).
      ValueError: On invalid arguments.
    """
    if fps <= 0:
      raise ValueError(f'fps must be positive, got {fps}')
    if audio is not None and audio.sample_width != 2:
      raise ValueError('Only 16-bit PCM audio input is supported.')
    if audio is not None and not audio_supported():
      raise Error('Audio recording is not supported on this platform.')
    binary = ffmpeg_path()
    if binary is None:
      raise Error('ffmpeg binary not found.')
    self._ffmpeg: str = binary
    self._output_path = output_path
    self._rate = fractions.Fraction(fps).limit_denominator(1000)
    self._codec = Codec(codec)
    # The software encoder is the guaranteed fallback for hw_accel too.
    software_encoder = _CODEC_SETTINGS[self._codec][0]
    if software_encoder not in _encoders():
      raise Error(f'ffmpeg has no {software_encoder} encoder.')
    self._width = width
    self._height = height
    self._audio_config = audio
    self._bit_rate = bit_rate
    self._threads = threads or min(4, os.cpu_count() or 1)
    self._hw_accel = hw_accel
    self._max_buffer_bytes = max_buffer_bytes
    self._spool_dir = spool_dir or os.path.dirname(output_path) or None
    self._log = log or _LOG
    self.stats = Stats()

    self._queue: queue.SimpleQueue[_Item | None] = queue.SimpleQueue()
    self._buffered_bytes = 0
    self._lock = threading.Lock()
    self._closed = False
    self._error: BaseException | None = None
    self._spool_file: IO[bytes] | None = None
    self._spool_fd: int | None = None
    self._spool_offset = 0

    # Encoder-thread-only state.
    self._sink: _Sink | None = None
    self._pending_blanks = 0
    self._pre_sink_audio: list[tuple[bytes, int]] = []

    self._thread = threading.Thread(
        target=self._run,
        name=f'VideoEncoder({os.path.basename(output_path)})',
        daemon=True,
    )
    self._thread.start()
    atexit.register(self._close_at_exit)

  # ---------------------------------------------------------------- producers

  def add_frame(self, image: FrameData, count: int = 1) -> None:
    """Queues a frame to be encoded ``count`` times (1/fps each).

    Args:
      image: JPEG or PNG bytes, or an HxWx3 uint8 BGR array (numpy-like).
      count: How many output frames this image covers. Use >1 to hold a frame
        when the source only emits frames on change (e.g. scrcpy).
    """
    if count <= 0:
      return
    if isinstance(image, (bytes, bytearray, memoryview)):
      image = bytes(image)
      if not image:
        raise ValueError('Empty frame bytes; use add_blank_frame().')
      item = _Item('frame', image, count)
      size = len(image)
    elif hasattr(image, 'shape') and hasattr(image, 'tobytes'):
      shape = tuple(image.shape)
      if len(shape) != 3 or shape[2] != 3 or str(image.dtype) != 'uint8':
        raise ValueError('ndarray frames must be HxWx3 uint8 (BGR).')
      # tobytes() always yields a packed C-order copy.
      frame = _Frame(_Format.BGR24, shape[1], shape[0], image.tobytes())
      item = _Item('frame', frame, count)
      size = len(frame.data)
    else:
      raise TypeError(f'Unsupported frame type {type(image)!r}')
    self._put(item, size)

  def add_blank_frame(self, count: int = 1) -> None:
    """Queues ``count`` black frames (e.g. while the device is disconnected)."""
    if count > 0:
      self._put(_Item('blank', None, count), 0)

  def add_audio(self, pcm: bytes) -> None:
    """Queues interleaved s16le PCM samples matching ``AudioConfig``."""
    if self._audio_config is None:
      raise Error('Audio was not enabled for this encoder.')
    if pcm:
      self._put(_Item('audio', bytes(pcm)), len(pcm))

  def close(self) -> str:
    """Flushes pending frames, finalizes the file and returns its path.

    Returns:
      The output file path.

    Raises:
      Error: If the encoder thread failed.
    """
    with self._lock:
      first = not self._closed
      if first:
        self._closed = True
        self._queue.put(None)
    if first:
      atexit.unregister(self._close_at_exit)
    # Every caller (not just the first) waits for the file to be finalized
    # and sees the encoder's error.
    self._thread.join()
    with self._lock:
      spool, self._spool_file = self._spool_file, None
    if spool is not None:
      try:
        spool.close()
      except OSError:
        pass
    if self._error:
      raise Error(
          f'Encoding {self._output_path} failed: {self._error}'
      ) from self._error
    return self._output_path

  def _close_at_exit(self) -> None:
    """Finalizes an encoder that was never closed (best effort)."""
    try:
      self.close()
    except Exception:  # pylint: disable=broad-exception-caught
      # The interpreter is exiting, so nobody can handle the error; the
      # encoder thread has already logged it.
      pass

  def _put(self, item: _Item, size: int) -> None:
    """Enqueues ``item``; spills frame bytes to disk when the buffer is full."""
    with self._lock:
      if self._closed:
        raise Error('Encoder is closed.')
      if self._error:
        raise Error(f'Encoder failed: {self._error}') from self._error
      if (
          size
          and item.kind == 'frame'
          and self._buffered_bytes + size > self._max_buffer_bytes
      ):
        if isinstance(item.data, _Frame):
          f = item.data
          item.data = self._spill(f.data, f.fmt, f.width, f.height)
        else:
          item.data = self._spill(item.data)
        self.stats.frames_spilled += 1
      else:
        self._buffered_bytes += size
      if item.kind != 'audio':
        self.stats.frames_queued += item.count
      self._queue.put(item)

  def _spill(
      self,
      data: bytes,
      fmt: _Format | None = None,
      width: int = 0,
      height: int = 0,
  ) -> _Spilled:
    """Appends frame bytes to the spool file (caller holds the lock)."""
    try:
      if self._spool_file is None:
        self._spool_file = tempfile.TemporaryFile(
            prefix='video_encoder_spool_', dir=self._spool_dir
        )
        self._spool_fd = self._spool_file.fileno()
        self._log.warning(
            'VideoEncoder is behind; spilling frames to %s',
            self._spool_dir or tempfile.gettempdir(),
        )
      offset = self._spool_offset
      self._spool_file.seek(offset)
      self._spool_file.write(data)
      self._spool_file.flush()
      self._spool_offset += len(data)
    except OSError as e:
      raise Error(f'Failed to spill frame to disk: {e}') from e
    return _Spilled(offset, len(data), fmt, width, height)

  def _read_spilled(self, spilled: _Spilled) -> bytes | _Frame:
    """Reads a spilled frame back (encoder thread)."""
    try:
      if hasattr(os, 'pread'):
        # Positional read: no seek, so producers keep appending under the lock.
        assert self._spool_fd is not None
        raw = os.pread(self._spool_fd, spilled.size, spilled.offset)
      else:
        with self._lock:
          spool = self._spool_file
          assert spool is not None
          spool.seek(spilled.offset)
          raw = spool.read(spilled.size)
    except OSError as e:
      raise Error(f'Failed to read spilled frame: {e}') from e
    if spilled.fmt is not None:
      return _Frame(spilled.fmt, spilled.width, spilled.height, raw)
    return raw

  def _release_buffered_bytes(self, n: int) -> None:
    if n:
      with self._lock:
        self._buffered_bytes -= n

  # ----------------------------------------------------------- encoder thread

  def _run(self) -> None:
    """Consumes queued items on the encoder thread until the stop sentinel."""
    try:
      while True:
        item = self._queue.get()
        if item is None:
          break
        self._process(item)
      self._finish()
    except BaseException as e:  # pylint: disable=broad-exception-caught
      self._log.exception('VideoEncoder thread failed.')
      self._error = e
      self._abort()

  def _process(self, item: _Item) -> None:
    """Dispatches one queued item to the video or audio pipe."""
    if item.kind == 'audio':
      self._encode_audio(item.data, accounted_bytes=len(item.data))
      return
    if item.kind == 'blank':
      if self._sink is not None:
        self._write_blank(self._sink, item.count)
      elif self._width is not None and self._height is not None:
        # Emitted once the first real frame fixes the input format.
        self._pending_blanks += item.count
      else:
        self._log.debug('Dropping blank frame before frame size is known.')
      return
    data = item.data
    if isinstance(data, _Spilled):
      accounted_bytes = 0
      data = self._read_spilled(data)
    else:
      accounted_bytes = (
          len(data.data) if isinstance(data, _Frame) else len(data)
      )
    try:
      frame = data if isinstance(data, _Frame) else _parse_image(data)
    except Exception as e:  # pylint: disable=broad-exception-caught
      self._handle_corrupt_frame(item.count, accounted_bytes, e)
      return
    try:
      sink = self._open_sink(frame.fmt, frame.width, frame.height)
    except BaseException:
      self._release_buffered_bytes(accounted_bytes)
      raise
    try:
      payload = self._adapt(sink, frame)
    except Exception as e:  # pylint: disable=broad-exception-caught
      self._handle_corrupt_frame(item.count, accounted_bytes, e)
      return
    self._write_video(
        sink, payload, item.count, accounted_bytes=accounted_bytes
    )

  def _handle_corrupt_frame(
      self, count: int, accounted_bytes: int, err: Exception
  ) -> None:
    """Records a corrupt frame and repeats the last frame if there is one."""
    self.stats.frames_failed += count
    self._log.warning('Failed to decode frame, repeating previous: %s', err)
    if self._sink is not None and self._sink.last_frame is not None:
      self._write_video(
          self._sink,
          self._sink.last_frame,
          count,
          accounted_bytes=accounted_bytes,
      )
    else:
      self._release_buffered_bytes(accounted_bytes)

  def _write_blank(self, sink: _Sink, count: int) -> None:
    if sink.blank_frame is None:
      sink.blank_frame = self._blank_frame_bytes(sink)
    self._write_video(sink, sink.blank_frame, count)

  def _open_sink(self, fmt: _Format, width: int, height: int) -> _Sink:
    """Starts FFmpeg on the first frame; input format follows that frame."""
    if self._sink is not None:
      return self._sink
    in_width, in_height = width, height
    if self._width is not None and self._height is not None:
      width, height = self._width, self._height
    # yuv420p needs even dimensions.
    width -= width % 2
    height -= height % 2
    if not (
        0 < width <= _MAX_FRAME_DIMENSION and 0 < height <= _MAX_FRAME_DIMENSION
    ):
      raise Error(f'Invalid frame size {width}x{height}')
    encoder_name, options, pix_fmt, bit_rate = self._select_encoder(
        width, height
    )
    rate = f'{self._rate.numerator}/{self._rate.denominator}'
    cmd = [self._ffmpeg, *_GLOBAL_ARGS]
    cmd += ['-thread_queue_size', '1024', '-analyzeduration', '0']
    if fmt == _Format.MJPEG:
      # Keep one filter graph when the frame size changes (e.g. the device
      # rotates; the scale and pad filters adapt): rebuilding it drops the
      # frame that the fps filter is holding.
      cmd += ['-reinit_filter', '0', '-f', 'matroska', '-i', 'pipe:0']
    else:
      cmd += _input_args(fmt, in_width, in_height) + ['-framerate', rate]
      cmd += ['-i', 'pipe:0']
    audio_fds: tuple[int, int] | None = None
    cfg = self._audio_config
    if cfg is not None:
      audio_fds = os.pipe()
      cmd += ['-thread_queue_size', '1024', '-analyzeduration', '0']
      cmd += ['-probesize', '32', '-f', 's16le', '-ar', str(cfg.sample_rate)]
      cmd += ['-ac', str(cfg.channels), '-i', f'pipe:{audio_fds[0]}']
      cmd += ['-map', '0:v', '-map', '1:a', '-c:a', _AUDIO_ENCODER]
    # `out_range` converts the pixels to the output range (`_COLOR_RANGE`);
    # `out_color_matrix` pins the matrix (`_COLOR_MATRIX`) that swscale would
    # pick by default anyway, so no YUV->YUV conversion happens for JPEG input
    # and RGB input is converted exactly as before. `setparams` then tags the
    # frame with `colorspace`, `color_primaries`, and `color_trc` (in
    # libavfilter's `scale`, `out_color_matrix=smpte170m` is an alias for
    # `bt470bg`, which would otherwise not match `-colorspace smpte170m` on
    # FFmpeg 8.1 and trigger an extra `auto_scale_0` filter per frame). Set
    # here as well as on the encoder (the `-color_*` options below) on purpose:
    # together they give limited-range pixels and matching tags with FFmpeg 6.1
    # and 8.1 alike, and the explicit `out_range` also makes `pad` draw
    # limited-range black.
    color_args = f'out_range={_COLOR_RANGE}:out_color_matrix={_COLOR_MATRIX}'
    # `setparams` updates frame metadata only (no pixel math); FFmpeg 8
    # encoders read color properties from the frames rather than from the
    # `-color_*` options.
    color_tags = (
        f'setparams=colorspace={_COLOR_MATRIX}'
        f':color_primaries={_COLOR_PRIMARIES}:color_trc={_COLOR_TRC}'
    )
    video_filter = (
        f'scale={width}:{height}:{color_args},format={pix_fmt},{color_tags}'
    )
    if fmt == _Format.MJPEG:
      # Fit a frame of another shape (the device rotated) inside the output
      # size and pad the rest with black, instead of stretching it. Both sizes
      # are re-evaluated for every frame (`eval=frame`) because the graph is
      # kept across size changes.
      video_filter = (
          f'scale={width}:{height}:force_original_aspect_ratio=decrease'
          f':force_divisible_by=2:eval=frame:{color_args},'
          f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:eval=frame,setsar=1,'
          f'format={pix_fmt},{color_tags}'
      )
      # Repeat each decoded, scaled picture until the next timestamp.
      # Unlike `-fps_mode cfr`, the fps filter ends the last frame at
      # its own duration instead of guessing from the previous gap.
      video_filter += f',fps={rate}'
    cmd += ['-vf', video_filter]
    cmd += ['-fps_mode', 'passthrough', '-c:v', encoder_name]
    # Tag the stream with the range and color space the filter graph produces
    # (generic codec options, so they also cover the hardware encoders). Keep
    # them together with `out_range`/`out_color_matrix` above: see the comment
    # there.
    cmd += ['-color_range', _COLOR_RANGE, *_COLOR_TAG_ARGS]
    for key, value in options.items():
      cmd += [f'-{key}', value]
    cmd += ['-threads', str(self._threads), '-b:v', str(bit_rate)]
    # Do not pass `-movflags +faststart`: it re-opens `_output_path` by name
    # at close, which fails if the output directory was moved.
    cmd += ['-f', _container_format(self._output_path), self._output_path]
    stderr = tempfile.TemporaryFile()
    try:
      process = _Popen(
          cmd,
          stdin=subprocess.PIPE,
          stdout=subprocess.DEVNULL,
          stderr=stderr,
          pass_fds=audio_fds[:1] if audio_fds else (),
      )
    except BaseException:
      if audio_fds:
        os.close(audio_fds[1])
      stderr.close()
      raise
    finally:
      if audio_fds:
        os.close(audio_fds[0])
    assert process.stdin is not None
    video_fd = os.dup(process.stdin.fileno())
    process.stdin.close()
    _grow_pipe(video_fd)
    video = _PipeWriter(
        video_fd, 'VideoEncoder-video', on_written=self._release_buffered_bytes
    )
    audio = None
    if audio_fds:
      _grow_pipe(audio_fds[1])
      audio = _PipeWriter(
          audio_fds[1],
          'VideoEncoder-audio',
          on_written=self._release_buffered_bytes,
      )
    self._sink = _Sink(
        process, video, audio, stderr, fmt, width, height, in_width, in_height
    )
    if self._sink.vfr:
      tick_ns = round(1e9 * self._rate.denominator / self._rate.numerator)
      video.write(_mkv_header(width, height, tick_ns))
    self._width, self._height = width, height
    self.stats.encoder_name = encoder_name
    if self._pending_blanks:
      self._write_blank(self._sink, self._pending_blanks)
      self._pending_blanks = 0
    if self._pre_sink_audio:
      pending_audio = self._pre_sink_audio
      self._pre_sink_audio = []
      for pcm, accounted in pending_audio:
        self._encode_audio(pcm, accounted)
    self._log.debug(
        'VideoEncoder opened %s: %s %dx%d@%s threads=%d audio=%s input=%s',
        self._output_path,
        encoder_name,
        width,
        height,
        rate,
        self._threads,
        cfg is not None,
        fmt.value,
    )
    return self._sink

  def _select_encoder(
      self, width: int, height: int
  ) -> tuple[str, dict[str, str], str, int]:
    """Returns (encoder_name, options, pix_fmt, bit_rate) for the stream."""
    if self._hw_accel:
      for name in _HW_ENCODERS[self._codec]:
        if _hw_encoder_usable(name, width, height, self._rate):
          bit_rate = self._bit_rate or int(
              width * height * float(self._rate) * _HW_BITS_PER_PIXEL
          )
          return name, {}, _HW_PIX_FMT, bit_rate
      self._log.debug(
          'No usable hardware %s encoder; using software encoder.', self._codec
      )
    encoder_name, options = _CODEC_SETTINGS[self._codec]
    # With crf set, bit_rate=0 is pure constant quality in libvpx/libaom and
    # a non-zero bit rate caps it (constrained quality).
    return encoder_name, dict(options), 'yuv420p', self._bit_rate or 0

  def _adapt(self, sink: _Sink, frame: _Frame) -> bytes:
    """Returns frame bytes in the format FFmpeg's stdin expects.

    The input format is fixed when FFmpeg starts (that of the first frame).
    Compressed streams (MJPEG/PNG) may change resolution mid-stream: FFmpeg
    fits MJPEG frames inside the output size (padding the rest black) and
    rescales PNG frames. Anything else (a PNG in a JPEG stream, a raw frame of
    another size) is converted with a one-off FFmpeg run; this is rare in
    practice since every recorder produces a single frame type.

    Args:
      sink: Open sink.
      frame: Parsed input frame.
    """
    if sink.fmt == _Format.BGR24:
      # The raw demuxer reads fixed-size frames of the first frame's size.
      width, height = sink.in_width, sink.in_height
    else:
      width, height = sink.width, sink.height
    if frame.fmt == sink.fmt and (
        frame.fmt != _Format.BGR24
        or (frame.width, frame.height) == (width, height)
    ):
      return frame.data
    return self._run_ffmpeg(
        _input_args(frame.fmt, frame.width, frame.height)
        + ['-i', 'pipe:0', '-vf', f'scale={width}:{height}']
        + _output_args(sink.fmt),
        frame.data,
    )

  def _blank_frame_bytes(self, sink: _Sink) -> bytes:
    """Returns one black frame in the sink's input format."""
    if sink.fmt == _Format.BGR24:
      return bytes(sink.in_width * sink.in_height * 3)
    return self._run_ffmpeg(
        ['-f', 'lavfi', '-i', f'color=black:s={sink.width}x{sink.height}']
        + ['-frames:v', '1']
        + _output_args(sink.fmt)
    )

  def _run_ffmpeg(self, args: list[str], stdin: bytes = b'') -> bytes:
    """Runs a short one-off FFmpeg command and returns its stdout."""
    result = _run([self._ffmpeg, *_GLOBAL_ARGS, *args, 'pipe:1'], stdin)
    if result.returncode != 0 or not result.stdout:
      raise Error(
          f'ffmpeg failed ({result.returncode}): {_tail(result.stderr)}'
      )
    return result.stdout

  def _write_video(
      self, sink: _Sink, data: bytes, count: int, accounted_bytes: int = 0
  ) -> None:
    """Queues `count` copies of `data` on the video pipe and updates stats."""
    try:
      self._check_alive(sink)
    except BaseException:
      self._release_buffered_bytes(accounted_bytes)
      raise
    assert count > 0
    if sink.vfr:
      sink.video.write(_mkv_frame(sink.video_pts, data), accounted_bytes)
      sink.last_sent_pts = sink.video_pts
    else:
      for i in range(count):
        sink.video.write(data, accounted_bytes if i == 0 else 0)
    sink.video_pts += count
    sink.last_frame = data
    self.stats.frames_encoded += count
    if sink.audio is not None:
      # Keep audio within tolerance of video even when no audio arrives: the
      # muxer only consumes video as far as audio has reached.
      self._catch_audio_up_to_video(sink, _AUDIO_RESYNC_SEC)

  def _encode_audio(self, pcm: bytes, accounted_bytes: int = 0) -> None:
    """Resyncs and writes a chunk of interleaved s16le PCM audio."""
    cfg = self._audio_config
    assert cfg is not None
    # Hold audio that arrives while the first video frame is still being held
    # by the caller (e.g. `screen_recorder_v2._add_frame()` before the second
    # frame arrives), and flush it as soon as `_open_sink()` opens the muxer.
    sink = self._sink
    if sink is None:
      while (
          self._pre_sink_audio and self._buffered_bytes > self._max_buffer_bytes
      ):
        _, dropped_bytes = self._pre_sink_audio.pop(0)
        self._release_buffered_bytes(dropped_bytes)
      self._pre_sink_audio.append((pcm, accounted_bytes))
      return
    if sink.audio is None:
      self._release_buffered_bytes(accounted_bytes)
      return
    frame_bytes = cfg.channels * cfg.sample_width
    usable = len(pcm) - len(pcm) % frame_bytes
    if usable <= 0:
      self._release_buffered_bytes(accounted_bytes)
      return
    try:
      self._catch_audio_up_to_video(sink, _AUDIO_RESYNC_SEC)
      self._check_alive(sink)
    except BaseException:
      self._release_buffered_bytes(accounted_bytes)
      raise
    sink.audio.write(pcm[:usable], accounted_bytes)
    sink.audio_pts += usable // frame_bytes

  def _catch_audio_up_to_video(self, sink: _Sink, tolerance_sec: float) -> None:
    """Inserts silence if the audio track lags the video track.

    Video time advances with every (padded) frame, e.g. across a recorder
    stop()/start() gap or a device reconnect, while no audio arrives. Without
    this the next audio would be placed right after the previous audio and
    play against the wrong frames.

    Args:
      sink: Open output sink.
      tolerance_sec: Maximum allowed lag in seconds before silence is inserted.
    """
    cfg = self._audio_config
    assert cfg is not None and sink.audio is not None
    video_sec = sink.video_pts / float(self._rate)
    audio_sec = sink.audio_pts / cfg.sample_rate
    lag = video_sec - audio_sec
    if lag <= tolerance_sec:
      return
    samples = int(lag * cfg.sample_rate)
    if samples <= 0:
      return
    self.stats.audio_silence_samples += samples
    self._log.debug('Audio lags video by %.2fs; inserting silence.', lag)
    frame_bytes = cfg.channels * cfg.sample_width
    # 1s chunks keep memory flat for long silences.
    chunk = cfg.sample_rate
    for start in range(0, samples, chunk):
      n = min(chunk, samples - start)
      sink.audio.write(bytes(n * frame_bytes))
    sink.audio_pts += samples

  def _check_alive(self, sink: _Sink) -> None:
    """Raises if FFmpeg died or a pipe broke."""
    writer_error = sink.video.error or (sink.audio and sink.audio.error)
    if writer_error is not None or sink.process.poll() is not None:
      sink.video.close()
      if sink.audio is not None:
        sink.audio.close()
      code = sink.process.wait(timeout=_SUBPROCESS_TIMEOUT_SEC)
      raise Error(f'ffmpeg exited early ({code}): {self._read_stderr(sink)}')

  def _finish(self) -> None:
    """Closes the pipes, waits for FFmpeg and checks its exit status."""
    if self._sink is None and self._pending_blanks:
      if not os.path.isdir(os.path.dirname(self._output_path) or '.'):
        # Output directory was already removed or moved before any frame opened
        # the sink; abort cleanly without trying to create the output file.
        self._log.warning(
            'Output directory of %s is gone; discarding the recording.',
            self._output_path,
        )
        self._abort()
        return
      # Only blank frames were recorded (e.g. the device never came back).
      self._open_sink(_Format.MJPEG, self._width or 0, self._height or 0)
    sink = self._sink
    if sink is None:
      self._clear_pre_sink_audio()
      return  # Nothing was recorded: leave no file behind.
    if (
        sink.vfr
        and sink.last_frame is not None
        and sink.last_sent_pts < sink.video_pts - 1
    ):
      # The last frame is held: mark its final tick so the output covers it.
      sink.video.write(_mkv_frame(sink.video_pts - 1, sink.last_frame))
    if sink.audio is not None:
      # Pad the tail so both tracks end together.
      self._catch_audio_up_to_video(sink, 0.0)
    sink.video.finish()
    if sink.audio is not None:
      sink.audio.finish()
    try:
      code = sink.process.wait(timeout=_FINISH_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
      # Killing FFmpeg breaks the pipes, which unblocks the writers.
      sink.process.kill()
      sink.process.wait()
      raise Error('ffmpeg did not finish in time.') from None
    finally:
      sink.video.join()
      if sink.audio is not None:
        sink.audio.join()
    stderr = self._read_stderr(sink)
    self._sink = None
    if code != 0:
      raise Error(f'ffmpeg exited with {code}: {stderr}')
    if stderr:
      self._log.debug('ffmpeg stderr: %s', stderr)
    self._log.debug('VideoEncoder closed %s: %s', self._output_path, self.stats)

  def _read_stderr(self, sink: _Sink) -> str:
    try:
      sink.stderr.seek(0)
      return _tail(sink.stderr.read())
    except (OSError, ValueError):
      return ''
    finally:
      try:
        sink.stderr.close()
      except OSError:
        pass

  def _clear_pre_sink_audio(self) -> None:
    """Releases any buffered pre-sink audio chunks."""
    while self._pre_sink_audio:
      _, accounted = self._pre_sink_audio.pop()
      self._release_buffered_bytes(accounted)

  def _abort(self) -> None:
    """Drains the queue and kills FFmpeg after a fatal error."""
    self._clear_pre_sink_audio()
    # Drain so producers never block.
    try:
      while True:
        self._queue.get_nowait()
    except queue.Empty:
      pass
    sink = self._sink
    self._sink = None
    if sink is None:
      return
    try:
      sink.process.kill()
      sink.process.wait(timeout=_SUBPROCESS_TIMEOUT_SEC)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    sink.video.close()
    if sink.audio is not None:
      sink.audio.close()
    try:
      sink.stderr.close()
    except OSError:
      pass


# ------------------------------------------------------------------ helpers


def _ebml_size(n: int) -> bytes:
  """Encodes an EBML element size as a variable-length integer."""
  for length in range(1, 9):
    if n < (1 << (7 * length)) - 1:
      return (n | (1 << (7 * length))).to_bytes(length, 'big')
  raise ValueError(f'EBML size too large: {n}')


def _ebml(element_id: int, payload: bytes) -> bytes:
  id_bytes = element_id.to_bytes((element_id.bit_length() + 7) // 8, 'big')
  return id_bytes + _ebml_size(len(payload)) + payload


def _ebml_uint(element_id: int, value: int) -> bytes:
  return _ebml(
      element_id, value.to_bytes(max(1, (value.bit_length() + 7) // 8), 'big')
  )


# Cluster timestamps use 1/1000 of a frame tick (`_MKV_SUBTICKS`) so the
# Matroska track timebase is sub-millisecond; a coarse 1/fps timebase triggers
# FFmpeg 8.1's `duration_unreliable` heuristic across multi-tick holds.
_MKV_SUBTICKS = 1000


def _mkv_header(width: int, height: int, tick_ns: int) -> bytes:
  """Returns a Matroska header for an MJPEG track timestamped in frames.

  Every frame gets a timestamp in units of 1/fps (``tick_ns``), so a frame
  held for N ticks is sent and decoded once; FFmpeg's fps filter repeats the
  decoded picture instead.

  Args:
    width: Frame width.
    height: Frame height.
    tick_ns: Duration of one output frame in nanoseconds.

  Returns:
    The EBML header, the start of an unknown-size segment, and its Info and
    Tracks elements.
  """
  subtick_ns = max(1, round(tick_ns / _MKV_SUBTICKS))
  frame_ns = subtick_ns * _MKV_SUBTICKS
  ebml = _ebml(
      0x1A45DFA3,
      b''.join([
          _ebml_uint(0x4286, 1),
          _ebml_uint(0x42F7, 1),
          _ebml_uint(0x42F2, 4),
          _ebml_uint(0x42F3, 8),
          _ebml(0x4282, b'matroska'),
          _ebml_uint(0x4287, 4),
          _ebml_uint(0x4285, 2),
      ]),
  )
  info = _ebml(
      0x1549A966,
      _ebml_uint(0x2AD7B1, subtick_ns)
      + _ebml(0x4D80, b'mobly')
      + _ebml(0x5741, b'mobly'),
  )
  video = _ebml(0xE0, _ebml_uint(0xB0, width) + _ebml_uint(0xBA, height))
  track = _ebml(
      0xAE,
      b''.join([
          _ebml_uint(0xD7, 1),
          _ebml_uint(0x73C5, 1),
          _ebml_uint(0x83, 1),
          _ebml(0x86, b'V_MJPEG'),
          _ebml_uint(0x9C, 0),
          # Each frame lasts one tick unless a later timestamp says otherwise;
          # without it FFmpeg guesses the last frame's duration from the gap
          # before it and pads the end of the video.
          _ebml_uint(0x23E383, frame_ns),
          video,
      ]),
  )
  segment_start = (0x18538067).to_bytes(4, 'big') + _MKV_UNKNOWN_SIZE
  return ebml + segment_start + info + _ebml(0x1654AE6B, track)


def _mkv_frame(pts: int, data: bytes) -> bytes:
  """One Matroska cluster holding a single keyframe at ``pts`` ticks."""
  block = b'\x81\x00\x00\x80' + data  # Track 1, offset 0, keyframe.
  return _ebml(
      0x1F43B675,
      _ebml_uint(0xE7, pts * _MKV_SUBTICKS) + _ebml(0xA3, block),
  )


_GLOBAL_ARGS = (
    '-hide_banner',
    '-nostats',
    '-nostdin',
    '-loglevel',
    'error',
    '-y',
)


def _input_args(fmt: _Format, width: int, height: int) -> list[str]:
  """FFmpeg demuxer arguments for frames of ``fmt`` on a pipe."""
  if fmt == _Format.MJPEG:
    return ['-f', 'mjpeg']
  if fmt == _Format.PNG:
    return ['-f', 'image2pipe', '-c:v', 'png']
  return ['-f', 'rawvideo', '-pix_fmt', fmt.value, '-s', f'{width}x{height}']


def _output_args(fmt: _Format) -> list[str]:
  """FFmpeg muxer arguments producing a single frame of ``fmt``."""
  if fmt == _Format.MJPEG:
    return ['-f', 'mjpeg', '-q:v', '2']
  if fmt == _Format.PNG:
    return ['-f', 'image2pipe', '-c:v', 'png']
  return ['-f', 'rawvideo', '-pix_fmt', fmt.value]


def _parse_image(data: bytes) -> _Frame:
  """Returns the format and dimensions of JPEG/PNG bytes without decoding."""
  if data.startswith(_JPEG_MAGIC):
    width, height = _jpeg_size(data)
    return _Frame(_Format.MJPEG, width, height, data)
  if data.startswith(_PNG_MAGIC):
    if len(data) < 24 or data[12:16] != b'IHDR':
      raise Error('Truncated PNG header.')
    width, height = struct.unpack('>II', data[16:24])
    return _Frame(_Format.PNG, width, height, data)
  raise Error('Unrecognized image format (expected JPEG or PNG).')


def _jpeg_size(data: bytes) -> tuple[int, int]:
  """Returns (width, height) from the first SOF segment of a JPEG."""
  pos = 2
  n = len(data)
  while pos + 4 <= n:
    if data[pos] != 0xFF:
      break
    marker = data[pos + 1]
    if marker == 0xFF:  # Fill byte.
      pos += 1
      continue
    if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:  # Standalone.
      pos += 2
      continue
    length = struct.unpack('>H', data[pos + 2 : pos + 4])[0]
    if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
      if pos + 9 > n:
        break
      height, width = struct.unpack('>HH', data[pos + 5 : pos + 9])
      if width and height:
        return width, height
      break
    if marker == 0xDA:  # Start of scan: no SOF seen.
      break
    pos += 2 + length
  raise Error('Invalid JPEG: no frame header.')


def _container_format(path: str) -> str:
  ext = os.path.splitext(path)[1].lower()
  return {'.webm': 'webm', '.mkv': 'matroska'}.get(ext, 'mp4')


def _grow_pipe(fd: int) -> None:
  """Enlarges a pipe buffer so bursts do not stall the writer (Linux)."""
  try:
    import fcntl  # pylint: disable=g-import-not-at-top

    fcntl.fcntl(fd, fcntl.F_SETPIPE_SZ, _PIPE_BYTES)
  except (ImportError, AttributeError, OSError):
    pass


def _tail(data: bytes, limit: int = 2000) -> str:
  return data[-limit:].decode('utf-8', errors='replace').strip()


def _resource(path: str) -> str | None:
  del path
  return None


@functools.cache
def ffmpeg_path() -> str | None:
  """Returns the ffmpeg executable path, or None if there is none."""
  override = os.environ.get(FFMPEG_ENV_VAR)
  if override:
    return override if os.path.exists(override) else shutil.which(override)
  return _resource(_FFMPEG_RESOURCE) or shutil.which('ffmpeg')


@functools.cache
def ffprobe_path() -> str | None:
  """Returns the ffprobe executable path, or None if there is none."""
  override = os.environ.get(FFMPEG_ENV_VAR)
  if override:
    sibling = os.path.join(os.path.dirname(override), 'ffprobe')
    if os.path.exists(sibling):
      return sibling
  return _resource(_FFPROBE_RESOURCE) or shutil.which('ffprobe')


def _run(
    cmd: list[str],
    stdin: bytes = b'',
    timeout: float | None = _SUBPROCESS_TIMEOUT_SEC,
) -> subprocess.CompletedProcess[bytes]:
  """Runs ``cmd`` to completion with captured output.

  Args:
    cmd: Command line.
    stdin: Bytes to feed to the process's stdin.
    timeout: Seconds to wait before killing the process, or None for no limit.

  Returns:
    The completed process with its stdout and stderr.

  Raises:
    subprocess.TimeoutExpired: If the process did not finish in time.
  """
  process = _Popen(
      cmd,
      stdin=subprocess.PIPE,
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
  )
  try:
    out, err = process.communicate(stdin, timeout=timeout)
  except subprocess.TimeoutExpired:
    process.kill()
    process.communicate()
    raise
  return subprocess.CompletedProcess(cmd, process.returncode, out, err)


@functools.cache
def _encoders() -> frozenset[str]:
  """Names of the encoders the ffmpeg binary was built with."""
  binary = ffmpeg_path()
  if binary is None:
    return frozenset()
  try:
    result = _run([binary, '-hide_banner', '-encoders'])
  except (OSError, subprocess.SubprocessError):
    return frozenset()
  names = set()
  for line in result.stdout.decode('utf-8', errors='replace').splitlines():
    parts = line.split()
    if len(parts) >= 2 and len(parts[0]) == 6 and parts[0][0] in 'VAS':
      names.add(parts[1])
  return frozenset(names)


def _required_encoders(
    codec: Codec | str = Codec.VP9,
    audio: bool = True,
) -> tuple[str, ...]:
  """Returns the FFmpeg encoder names required for ``codec`` and ``audio``."""
  required = [_CODEC_SETTINGS[Codec(codec)][0]]
  if audio:
    required.append(_AUDIO_ENCODER)
  return tuple(required)


def missing_encoders(
    *,
    codec: Codec | str = Codec.VP9,
    audio: bool = True,
) -> Sequence[str]:
  """Returns required FFmpeg encoder names that are not available.

  Args:
    codec: Video codec to check (see ``Codec``). Defaults to ``Codec.VP9``.
      Hardware acceleration falls back to the software encoder, so the software
      encoder for ``codec`` is always required.
    audio: Whether Opus audio encoding is required. Defaults to True.

  Returns:
    Missing FFmpeg encoder names in deterministic order (all required names if
    no FFmpeg binary can be run), or an empty sequence if usable.

  Raises:
    ValueError: If ``codec`` is not a valid ``Codec``.
  """
  required = _required_encoders(codec, audio)
  available = _encoders()
  return tuple(name for name in required if name not in available)


def is_available(
    *,
    codec: Codec | str = Codec.VP9,
    audio: bool = True,
) -> bool:
  """Returns True if ffmpeg can encode ``codec`` (and Opus if ``audio``).

  With no arguments, requires both VP9 (``libvpx-vp9``) and Opus
  (``libopus``).

  Args:
    codec: Video codec to check (see ``Codec``). Defaults to ``Codec.VP9``.
    audio: Whether Opus audio encoding is required. Defaults to True.

  Returns:
    True if the FFmpeg binary has all required encoders; False otherwise.

  Raises:
    ValueError: If ``codec`` is not a valid ``Codec``.
  """
  return not missing_encoders(codec=codec, audio=audio)


def audio_supported() -> bool:
  """Returns True if audio can be fed to ffmpeg on this platform.

  Audio uses a second pipe passed to the child process, which Windows'
  ``subprocess`` cannot do.
  """
  return os.name == 'posix'


def concat_videos(input_paths: Sequence[str], output_path: str) -> None:
  """Concatenates video segments into ``output_path`` without re-encoding.

  All inputs must share the same codec, stream layout, dimensions, and frame
  rate (for example, mixing audio-bearing and video-only segments is not
  supported). When ``input_paths`` has a single entry, copies it to
  ``output_path`` directly without invoking FFmpeg.

  Args:
    input_paths: Non-empty ordered sequence of segment file paths.
    output_path: Destination path for the concatenated video file.

  Raises:
    Error: If ``input_paths`` is empty or contains invalid paths, FFmpeg is
      missing, writing or replacing ``output_path`` fails, or concatenation
      fails or times out.
  """
  if not input_paths:
    raise Error('No input videos to concatenate.')
  for path in input_paths:
    if '\n' in path or '\r' in path:
      raise Error(f'ffmpeg concat failed: invalid newline in path: {path!r}')
  if len(input_paths) == 1:
    if os.path.realpath(input_paths[0]) != os.path.realpath(output_path):
      try:
        shutil.copyfile(input_paths[0], output_path)
      except OSError as e:
        raise Error(f'Failed to copy {input_paths[0]}: {e}') from e
    elif not os.path.exists(output_path):
      raise Error(f'Input video does not exist: {output_path}')
    return
  binary = ffmpeg_path()
  if binary is None:
    raise Error('ffmpeg binary not found.')
  for path in input_paths:
    if not os.path.isfile(path):
      raise Error(f'ffmpeg concat failed: input video not found: {path}')
  start_time = time.monotonic()
  output_dir = os.path.dirname(os.path.abspath(output_path))
  ext = os.path.splitext(output_path)[1] or '.mp4'
  list_path: str | None = None
  tmp_out: str | None = None
  try:
    try:
      with tempfile.NamedTemporaryFile(
          mode='w',
          encoding='utf-8',
          prefix='.concat_list_',
          suffix='.txt',
          dir=output_dir,
          delete=False,
      ) as list_file:
        list_path = list_file.name
        for path in input_paths:
          escaped = os.path.abspath(path).replace("'", "'\\''")
          list_file.write(f"file '{escaped}'\n")
      with tempfile.NamedTemporaryFile(
          prefix='.concat_tmp_',
          suffix=ext,
          dir=output_dir,
          delete=False,
      ) as tmp_file:
        tmp_out = tmp_file.name
      # Do not pass `-xerror`: Opus priming/padding at segment boundaries often
      # yields `last_mux_dts == next_dts`, which FFmpeg nudges harmlessly at
      # DEBUG level unless `-xerror` turns it into EINVAL. Instead check
      # `stderr` below because `_GLOBAL_ARGS` uses `-loglevel error`, so demux
      # failures on later segments still surface even when FFmpeg exits 0.
      cmd = [
          binary,
          *_GLOBAL_ARGS,
          '-f',
          'concat',
          '-safe',
          '0',
          '-i',
          list_path,
          '-c',
          'copy',
          '-f',
          _container_format(output_path),
          tmp_out,
      ]
      try:
        result = _run(cmd, timeout=_FINISH_TIMEOUT_SEC)
      except subprocess.TimeoutExpired as e:
        raise Error(
            f'ffmpeg concat timed out after {_FINISH_TIMEOUT_SEC}s.'
        ) from e
      if result.returncode != 0 or result.stderr.strip():
        raise Error(
            f'ffmpeg concat failed ({result.returncode}):'
            f' {_tail(result.stderr)}'
        )
      os.replace(tmp_out, output_path)
      tmp_out = None
    except OSError as e:
      raise Error(f'ffmpeg concat failed: {e}') from e
  finally:
    for path in (list_path, tmp_out):
      if path is not None:
        try:
          os.remove(path)
        except OSError:
          pass  # Best-effort cleanup of temporary concat artifacts.
  _LOG.debug(
      'Concatenated %d video segments into %s in %.1fms',
      len(input_paths),
      output_path,
      (time.monotonic() - start_time) * 1000,
  )


@dataclasses.dataclass(frozen=True)
class ProbeResult:
  """Summary of an encoded file, see ``probe``.

  Attributes:
    video_codec: FFmpeg codec name of the first video stream (e.g. 'vp9').
    width: Video width in pixels.
    height: Video height in pixels.
    audio_codec: FFmpeg codec name of the first audio stream, or None if there
      is no audio.
    frame_count: Number of decoded video frames, or None unless counted.
    duration_sec: Container (or else video stream) duration in seconds, or None
      if unknown.
  """

  video_codec: str
  width: int
  height: int
  audio_codec: str | None
  frame_count: int | None
  duration_sec: float | None = None


def probe(path: str, count_frames: bool = False) -> ProbeResult:
  """Returns codec/size information about a video file (for tests/tools).

  Args:
    path: Video file to inspect.
    count_frames: Decode the whole video stream to count its frames (slow).

  Returns:
    A ProbeResult for the first video (and audio) stream.

  Raises:
    Error: If ffprobe is missing or fails, or the file has no video stream.
  """
  binary = ffprobe_path()
  if binary is None:
    raise Error('ffprobe binary not found.')
  cmd = [binary, '-v', 'error', '-show_streams', '-show_format', '-of', 'json']
  if count_frames:
    cmd.append('-count_frames')
  result = _run(cmd + [path])
  if result.returncode != 0:
    raise Error(f'ffprobe failed: {_tail(result.stderr)}')
  info = json.loads(result.stdout)
  streams = info.get('streams', [])
  video = next((s for s in streams if s.get('codec_type') == 'video'), None)
  if video is None:
    raise Error(f'No video stream in {path}')
  audio = next((s for s in streams if s.get('codec_type') == 'audio'), None)
  frame_count = None
  if count_frames and video.get('nb_read_frames') is not None:
    frame_count = int(video['nb_read_frames'])
  duration = info.get('format', {}).get('duration') or video.get('duration')
  return ProbeResult(
      video_codec=video['codec_name'],
      width=int(video['width']),
      height=int(video['height']),
      audio_codec=audio['codec_name'] if audio else None,
      frame_count=frame_count,
      duration_sec=float(duration) if duration is not None else None,
  )


@functools.cache
def _hw_encoder_usable(
    name: str, width: int, height: int, rate: fractions.Fraction
) -> bool:
  """Returns True if ``name`` is built in *and* works on this host.

  The encoder list only tells whether FFmpeg was built with the encoder;
  encoding a couple of frames is what talks to the driver and fails when
  there is no GPU/session available. Cached: recorders open a new encoder per
  video, and each probe starts an FFmpeg process.

  Args:
    name: FFmpeg encoder name to probe.
    width: Frame width in pixels.
    height: Frame height in pixels.
    rate: Target frame rate.
  """
  binary = ffmpeg_path()
  if binary is None or name not in _encoders():
    return False
  try:
    result = _run([
        binary,
        *_GLOBAL_ARGS,
        '-f',
        'lavfi',
        '-i',
        f'color=black:s={width}x{height}:r={float(rate)}',
        '-frames:v',
        '2',
        '-pix_fmt',
        _HW_PIX_FMT,
        '-c:v',
        name,
        '-f',
        'null',
        '-',
    ])
  except (OSError, subprocess.SubprocessError):
    return False
  return result.returncode == 0
