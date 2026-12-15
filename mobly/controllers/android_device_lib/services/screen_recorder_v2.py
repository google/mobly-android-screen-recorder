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

"""An AndroidDevice service for recording screen."""

from collections.abc import Callable, Sequence
from concurrent import futures
import dataclasses
import datetime
import enum
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any, Optional
import wave

from mobly import runtime_test_info
from mobly.controllers import android_device
from mobly.controllers.android_device_lib import adb
from mobly.controllers.android_device_lib import errors
from mobly.controllers.android_device_lib.services import base_service

from mobly.controllers.android_device_lib.services._screen_recorder_lib import retry_util as retry
from mobly.controllers.android_device_lib.services._screen_recorder_lib import log_utils

from mobly.controllers.android_device_lib.services._screen_recorder_lib import video_encoder


# pylint: disable=g-import-not-at-top
try:
  if platform.system() != 'Darwin':
    from mobly.controllers.android_device_lib.services._screen_recorder_lib import ipaddress_util
except ImportError:
  ipaddress_util = None
# pylint: enable=g-import-not-at-top

# Pin the version reported by the bundled scrcpy server jar; the server
# refuses to start if the client version does not match.
_SCRCPY_SERVER_VERSION = '4.0'
_APK_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'data/scrcpy-server-v4.jar'
)
_TARGET_PATH_TEMPLATE = '/data/local/tmp/mobly-scrcpy-server-{scid}.jar'

_LAUNCHING_SERVER_CMD_TEMPLATE = (
    'app_process',
    '/',
    'com.genymobile.scrcpy.Server',
    _SCRCPY_SERVER_VERSION,
    'log_level=DEBUG',
    'tunnel_forward=true',
    'stay_awake=true',
    'video=true',
    'video_codec=raw',
    'control=false',
)

_LAUNCHING_SERVER_CMD_WITH_AUDIO = _LAUNCHING_SERVER_CMD_TEMPLATE + (
    'audio=true',
    'audio_codec=raw',
)


_LAUNCHING_SERVER_CMD_WITHOUT_AUDIO = _LAUNCHING_SERVER_CMD_TEMPLATE + (
    'audio=false',
)

_ADB_TIMEOUT_SEC = 10
_DEVICE_META_DATA_SIZE = 64
_VIDEO_META_DATA_SIZE = 12
_FRAME_HEADER_SIZE = 28
_AUDIO_HEADER_SIZE = 12
_MAX_RECV_BYTES = 30000000

_MAX_CONNECTION_ATTEMPTS = 100
_CONNECTION_WAIT_TIME_SEC = 0.1
_RETRY_TIMES = 10
_RETRY_INTERVAL_SEC = 3.0
_MAX_FPS = 30
_MAX_VIDEO_SIZE = 1080
_PUSH_MAX_ATTEMPTS = 3
_PUSH_RETRY_INTERVAL_SEC = 0.5
_FORWARD_PORT_RETRY_TIMES = 3
_FORWARD_PORT_RETRY_INTERVAL_SEC = 0.5
_MAX_WEAR_FPS = 10
_MAX_WEAR_FRAME_SIZE = 400

_SCRCPY_DEFAULT_AUDIO_SAMPLE_RATE = 48000
_SCRCPY_DEFAULT_AUDIO_CHANNEL_COUNT = 2
_SCRCPY_DEFAULT_AUDIO_SAMPLE_WIDTH = 2

# prevent potential race condition in port allocation and forwarding
ADB_PORT_LOCK = threading.Lock()

# Color format in the scrcpy raw frame header (bytes 8..12). The server is
# launched to stream JPEG raw frames; any other format is a protocol mismatch.
_COLOR_FORMAT_JPEG = 1
# Frame pacing thresholds in `_add_frame()`, in output frame intervals since
# the last written frame. A gap of at least `_PACING_STATIC_GAP_FRAMES` means
# the screen was static for longer than the 3-buffer ImageReader queue can hide,
# so the gap is filled with copies of the previous frame. A gap of at least
# `_PACING_MIN_STEP_FRAMES` writes exactly one frame, which absorbs socket and
# encode burst jitter without duplicating the previous frame and dropping the
# next one.
_PACING_STATIC_GAP_FRAMES = 2.75
_PACING_MIN_STEP_FRAMES = 0.25
# Ask scrcpy 4.0 for even frame dimensions: the VP9/AV1 encoders use 4:2:0
# chroma subsampling, so odd sizes would otherwise need a host-side crop.
_MIN_SIZE_ALIGNMENT = 2
# Extracts the device timestamp and filename from the video start log line.
_VIDEO_START_LOG_RE = re.compile(
    r'INFO:.*? Start video recording (?P<device_time>.*?), output filename '
    r'(?P<filename>.*)',
    re.DOTALL,
)
# Naive ISO-8601 device timestamp layout for video start logs.
_DEVICE_TIMESTAMP_RE = re.compile(
    r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?', re.ASCII
)


@enum.unique
class AudioSourceType(enum.StrEnum):
  """An enum for the scrcpy audio source."""
  MIC = 'mic'
  PLAYBACK = 'playback'
  MIC_VOICE_COMMUNICATION = 'mic-voice-communication'
  VOICE_CALL_DOWN_LINK = 'voice-call-downlink'
  OUTPUT = 'output'


@enum.unique
class CaptureOrientationType(enum.StrEnum):
  """An enum class to indicate the capture orientation type (clockwise)."""

  INITIAL_ORIENTATION = '0'  # Use the initial orientation from the device.
  ZERO_DEGREE = '@0'  # Lock the recording orientation to 0 degree.
  NINETY_DEGREE = '@90'  # Lock the recording orientation to 90 degree.
  ONE_EIGHTY_DEGREE = '@180'  # Lock the recording orientation to 180 degree.
  TWO_SEVENTY_DEGREE = '@270'  # Lock the recording orientation to 270 degree.


@enum.unique
class _RecordingMode(enum.StrEnum):
  """How recording continues after `create_output_excerpts` saves a video."""

  # The scrcpy server keeps running and a new video file is opened.
  WRITER_RESET = 'writer_reset'
  # The scrcpy server is stopped and started again.
  RESTART = 'restart'
  # Recording stops.
  STOP = 'stop'


def _elapsed_seconds(start_time: float) -> float:
  """Returns the seconds since `start_time`, rounded to 0.01 second."""
  return round(time.monotonic() - start_time, 2)


def _wav_has_samples(path: str) -> bool:
  """Returns whether the WAV file at `path` holds any audio."""
  with wave.open(path, 'rb') as wav_file:
    return wav_file.getnframes() > 0


def _concat_wav_files(input_paths: Sequence[str], output_path: str) -> None:
  """Concatenates PCM WAV files into `output_path` using `wave`."""
  if not input_paths:
    raise ValueError('No input WAV files to concatenate.')
  if len(input_paths) == 1:
    if os.path.realpath(input_paths[0]) != os.path.realpath(output_path):
      shutil.copyfile(input_paths[0], output_path)
    return
  output_dir = os.path.dirname(os.path.abspath(output_path))
  tmp_out: str | None = None
  try:
    with tempfile.NamedTemporaryFile(
        prefix='.concat_wav_',
        suffix='.wav',
        dir=output_dir,
        delete=False,
    ) as tmp_file:
      tmp_out = tmp_file.name
    with wave.open(input_paths[0], 'rb') as first_wav:
      params = first_wav.getparams()
    with wave.open(tmp_out, 'wb') as out_wav:
      out_wav.setnchannels(params.nchannels)
      out_wav.setsampwidth(params.sampwidth)
      out_wav.setframerate(params.framerate)
      for path in input_paths:
        with wave.open(path, 'rb') as in_wav:
          in_params = in_wav.getparams()
          expected = (params.nchannels, params.sampwidth, params.framerate)
          actual = (
              in_params.nchannels,
              in_params.sampwidth,
              in_params.framerate,
          )
          if actual != expected:
            raise wave.Error(
                f'WAV format mismatch in {path}: expected {expected},'
                f' got {actual}'
            )
          while True:
            chunk = in_wav.readframes(65536)
            if not chunk:
              break
            out_wav.writeframesraw(chunk)
    os.replace(tmp_out, output_path)
    tmp_out = None
  finally:
    if tmp_out is not None:
      try:
        os.remove(tmp_out)
      except OSError:
        pass  # Best-effort cleanup of the temporary WAV file.


def _host_now() -> datetime.datetime:
  """Returns the naive local host time matching Mobly's log-line prefix."""
  return datetime.datetime.now()


def _parse_device_timestamp(raw_timestamp: str) -> datetime.datetime:
  """Parses a naive `YYYY-MM-DDTHH:MM:SS[.ffffff]` device timestamp."""
  if not raw_timestamp:
    raise ValueError('Empty device timestamp')
  if _DEVICE_TIMESTAMP_RE.fullmatch(raw_timestamp) is None:
    raise ValueError(
        'Expected naive ISO timestamp YYYY-MM-DDTHH:MM:SS[.fff]:'
        f' {raw_timestamp!r}'
    )
  return datetime.datetime.fromisoformat(raw_timestamp)


@dataclasses.dataclass
class Configs:
  """A configuration object for configuring the video record service.

  Attributes:
    output_dir: Path to directory to save recordings
    max_fps: Maximum frame per second
    max_video_size: Maximum video height
    raise_when_no_frames: whether to raise exception when no frame recorded
    display_id: Display identifier in case of multiple displays
    capture_orientation: The capture orientation type
    enable_audio: Whether to enable audio recording
    audio_source: The audio source to record. Defaults to
      `AudioSourceType.OUTPUT`, the device's audio output; while it is recorded,
      the device itself does not play it. Use `AudioSourceType.MIC` to record
      the microphone instead.
    save_audio_file: Whether to save audio file
    restart_after_create_excerpts: Whether to restart screen recording after
      creating excerpts.
    video_codec: Video codec: 'vp9' (default) or 'av1'.
    video_hw_accel: Try a GPU encoder (NVENC/QuickSync/AMF) before the software
      encoder. Falls back to software when none is usable on the host.
  """

  output_dir: Optional[str] = None
  max_fps: Optional[int] = _MAX_FPS
  max_video_size: Optional[int] = _MAX_VIDEO_SIZE
  raise_when_no_frames: Optional[bool] = True
  display_id: Optional[int] = None
  capture_orientation: Optional[CaptureOrientationType] = (
      CaptureOrientationType.INITIAL_ORIENTATION
  )
  enable_audio: bool = False
  audio_source: str = AudioSourceType.OUTPUT
  save_audio_file: bool = False
  restart_after_create_excerpts: bool = True
  video_codec: video_encoder.Codec | str = video_encoder.Codec.VP9
  video_hw_accel: bool = False

  def __repr__(self) -> str:
    return (
        f'Configs: output_dir={self.output_dir}'
        f' max_fps={self.max_fps}'
        f' max_video_size={self.max_video_size}'
        f' raise_when_no_frames={self.raise_when_no_frames}'
        f' display_id={self.display_id}'
        f' capture_orientation={self.capture_orientation}'
        f' enable_audio={self.enable_audio}'
        f' audio_source={self.audio_source}'
        f' save_audio_file={self.save_audio_file}'
        f' restart_after_create_excerpts={self.restart_after_create_excerpts}'
        f' video_codec={self.video_codec}'
        f' video_hw_accel={self.video_hw_accel}'
    )


@dataclasses.dataclass
class VideoMetadata:
  """A dataclass of metadata of the recorded video.

  Attributes:
    max_height: Configured maximum video resolution at height dimension
    width: Actual video resolution (width)
    height: Actual video resolution (height)
    fps: Frame per second
    display_id: Display identifier
    orientation: The rotation of the video
  """

  max_height: Optional[int] = None
  width: int = 0
  height: int = 0
  fps: Optional[int] = _MAX_FPS
  display_id: Optional[int] = None
  orientation: CaptureOrientationType = (
      CaptureOrientationType.INITIAL_ORIENTATION
  )


@dataclasses.dataclass
class ServiceTimeStamps:
  """A dataclass of timestamps of the screen record service.

  Attributes:
    time_norm: The number to divide to normalize scrcpy
      timestamp to time in seconds
    start_time: Host time when receives the first frame
    last_time: Host time when receives last frame
    end_time: Host time when the service stops
    first_frame_time: Device timestamp of the first video frame
    last_frame_time: Device timestamp of last video frame
    use_frame_time: Whether to use device frame timestamp for video encoding,
        if False, then use host time and re-align the device timestamp
  """

  time_norm: Optional[float] = 1e9
  start_time: float = 0
  last_time: float = 0
  end_time: float = 0
  first_frame_time: float = 0
  last_frame_time: float = 0
  use_frame_time: Optional[bool] = True


@dataclasses.dataclass(frozen=True)
class _ClosedFiles:
  """Temporary files and metadata of a closed video segment.

  Attributes:
    temp_audio_file: The audio WAV, if one was recorded.
    published_filename: Destination filename for the excerpt.
    duration_seconds: Duration of the segment in seconds.
    frame_write_failures: Failed frame write count for the segment.
  """

  temp_audio_file: str | None = None
  published_filename: str | None = None
  duration_seconds: float = 0.0
  frame_write_failures: int = 0


@dataclasses.dataclass(frozen=True)
class _VideoStartSample:
  """Last measured device-minus-host clock offset and start-log parts.

  Attributes:
    clock_offset: `device_time - host_now` from the last real sample.
    line_prefix: Substring of the start log before the device timestamp.
    line_infix: Substring between the device timestamp and the filename.
  """

  clock_offset: datetime.timedelta
  line_prefix: str
  line_infix: str

  def format_estimated_line(
      self, host_now: datetime.datetime, filename: str
  ) -> str:
    """Builds a video start log line using the estimated device timestamp."""
    estimated_time = (host_now + self.clock_offset).isoformat(
        timespec='milliseconds'
    )
    return f'{self.line_prefix}{estimated_time}{self.line_infix}{filename}'


class Error(errors.ServiceError):
  """Error type for ScreenRecorderV2 service."""

  SERVICE_TYPE = 'ScreenRecorderV2'


class ScreenRecorderV2(base_service.BaseService):
  """A service for recording screen videos from an Android device.

  This service is implemented with `scrcpy` dependency.
  To start the screen record service, we push the `scrcpy-server` apk and run
  the server on the device. The host acts as a client and connect to the
  `scrcpy` server with sockets. Then the host receives video frames from the
  `scrcpy` server and write to a video file.
  """

  def __init__(
      self,
      device: android_device.AndroidDevice,
      configs: Optional[Configs] = None,
  ) -> None:
    if configs is None:
      configs = Configs()
    super().__init__(device, configs)
    device.log.debug('Initializing screen recorder with %s.', repr(configs))
    self._device = device
    # Per-instance session id that keeps this recorder's device-side jar,
    # abstract socket, and server process separate from other scrcpy sessions on
    # the device. scrcpy parses `scid` as a non-negative signed 32-bit hex
    # integer (31 bits) and names its socket `scrcpy_%08x`.
    self._scid = f'{secrets.randbits(31):08x}'
    self._target_path = _TARGET_PATH_TEMPLATE.format(scid=self._scid)
    self._server_proc = None
    # `_prepared` is set to true when `_setup()` is called, where the scrcpy
    # server starts and socket connection is built. It means the service is
    # ready for recording the video
    self._prepared = False
    self._is_alive = False
    self.port = None
    self._port_forwarded = False
    self._video_socket = None
    self._audio_socket = None
    self.output_dir = configs.output_dir or device.log_path
    # Output filename for the published video file.
    self._final_output_filename = None
    # Temporary WAV audio filename when audio is also written to WAV.
    self._temp_audio_file = None

    self._raise_when_no_frames = configs.raise_when_no_frames
    self._video_meta = VideoMetadata(
        max_height=configs.max_video_size or _MAX_VIDEO_SIZE,
        width=0,
        height=0,
        fps=configs.max_fps or _MAX_FPS,
        display_id=configs.display_id,
        orientation=configs.capture_orientation
        or CaptureOrientationType.INITIAL_ORIENTATION,
    )
    self._timestamps = ServiceTimeStamps()
    self._last_frame = None
    # The most recent non-blank frame from the device. `_last_frame` becomes
    # b'' once a disconnect inserts a blank frame.
    self._last_device_frame: bytes | None = None
    # Size of the latest frame from the device. In continuous mode the next
    # file opens at this size, e.g. after the device rotated during a test.
    self._last_frame_size: tuple[int, int] | None = None
    # Active video_encoder.VideoEncoder instance.
    self._video_writer: video_encoder.VideoEncoder | None = None
    self._audio_writer: wave.Wave_write | None = None
    # Guards `_audio_writer` and `_temp_audio_file`. The audio thread writes
    # the WAV under this lock instead of `_video_writer_lock`, so that it
    # doesn't wait for video frames being encoded. Lock order:
    # `_video_writer_lock` -> `_audio_writer_lock`.
    self._audio_writer_lock = threading.RLock()
    # True when it's the first time to call `start()` and `stop()`
    self._first_run = True
    self._video_files = []  # released video files, will be merged at last
    # The temporary files of each entry of `_video_files`.
    self._closed_files: list[_ClosedFiles] = []
    self._video_executor = futures.ThreadPoolExecutor(max_workers=1)
    self._video_job = None
    self._audio_executor = futures.ThreadPoolExecutor(max_workers=1)
    self._audio_job = None
    ffmpeg_audio = configs.enable_audio and video_encoder.audio_supported()
    if not video_encoder.is_available(
        codec=configs.video_codec, audio=ffmpeg_audio
    ):
      if video_encoder.ffmpeg_path() is None:
        reason = ' (ffmpeg binary not found)'
      elif missing := video_encoder.missing_encoders(
          codec=configs.video_codec, audio=ffmpeg_audio
      ):
        reason = f' (missing encoder(s): {", ".join(missing)})'
      else:
        reason = ''
      raise Error(
          self._device,
          f'ffmpeg is not usable on this host{reason}. Install ffmpeg'
          ' with the needed encoders on PATH or set'
          ' MOBLY_FFMPEG_BINARY.',
      )
    self._video_codec = video_encoder.Codec(configs.video_codec)
    self._video_hw_accel = configs.video_hw_accel
    self._enable_audio = (
        configs.enable_audio and video_encoder.audio_supported()
    )
    if configs.enable_audio and not self._enable_audio:
      self._device.log.warning(
          'Audio recording was requested, but the ffmpeg encoder does not'
          ' support audio on this platform; continuing with video-only'
          ' recording.'
      )
    self._audio_source = configs.audio_source or AudioSourceType.OUTPUT
    self._save_audio_file = configs.save_audio_file or False
    self._restart_after_create_excerpts = configs.restart_after_create_excerpts
    self._continuous_recording = self._restart_after_create_excerpts
    self._video_writer_lock = threading.RLock()
    # Serializes every (re)start and teardown of the scrcpy server and its
    # sockets. The video and audio reader threads each trigger a restart when
    # their socket drops; since the server dying drops both sockets at once,
    # both threads race into `_restart()` together. A reader passes the socket
    # instance that failed to `_restart()`, which becomes a no-op if a new
    # socket has already been established since. This guarantees at most one
    # restart per server death without a separate epoch counter.
    # Lock order: `_lifecycle_lock` -> `_video_writer_lock` (`_setup()` takes
    # the video writer lock to pad frames); never the reverse.
    self._lifecycle_lock = threading.Lock()
    # Frames written to, and failed to be written to, the current video file.
    self._segment_frames_written = 0
    self._segment_frame_write_failures = 0
    # Tracks FFMPEG segments closed in `stop()` before `create_output_excerpts`.
    self._had_stopped_writer = False
    self._pending_audio_files: list[str] = []
    self._deferred_close_error: Exception | None = None
    # Dimensions of the active FFMPEG encoder (`_current_writer_size`) and the
    # first closed segment (`_pending_video_size`) so resumed segments match.
    self._current_writer_size: tuple[int, int] | None = None
    self._pending_video_size: tuple[int, int] | None = None
    # Preserves the initial logged filename across frameless stopped segments.
    self._session_published_filename: str | None = None
    # Whether an encoder error was logged at ERROR level for the current
    # segment; later errors in the same segment are logged at DEBUG level.
    self._segment_encoder_error_logged = False
    # Whether a frame with an unsupported color format was already logged.
    self._unsupported_color_format_logged = False
    # Last real `Start video recording` sample for estimating device timestamps
    # when adb is unreadable; accessed only on the caller's thread.
    self._last_video_start_sample: _VideoStartSample | None = None
    # Push attempts per `_setup()` call; `start()` temporarily raises this to
    # `_PUSH_MAX_ATTEMPTS` so only `start()` retries push timeouts in place.
    self._setup_push_attempts = 1
    self._track_usage('__init__')

  def __repr__(self) -> str:
    return (
        f'ScreenRecorderV2(serial={self._device.serial}'
        f' dir={self.output_dir}'
        f' max_height={self._video_meta.max_height})'
    )

  def _track_usage(self, api_method: str, **fields: Any) -> None:
    """No-op hook."""
    del api_method, fields

  @property
  def is_alive(self) -> bool:
    """True if the service is recording video; False otherwise."""
    return self._is_alive

  @property
  def _records_wav(self) -> bool:
    """True if the audio of each video is also written to a WAV file."""
    return self._enable_audio and self._save_audio_file

  def _push_scrcpy_server(self, max_attempts: int) -> None:
    """Pushes the scrcpy server jar to the device.

    Args:
      max_attempts: Maximum number of push attempts before re-raising a timeout.

    Raises:
      adb.AdbTimeoutError: If all push attempts time out.
      adb.AdbError: If pushing fails with a non-timeout adb error (not retried).
    """
    for attempt in range(1, max_attempts + 1):
      try:
        self._device.adb.push(
            [_APK_PATH, self._target_path], timeout=_ADB_TIMEOUT_SEC
        )
        return
      except adb.AdbTimeoutError as e:
        if attempt == max_attempts:
          raise
        self._device.log.warning(
            'Timed out pushing scrcpy server (attempt %d/%d, retrying in'
            ' %.1fs): %s',
            attempt,
            max_attempts,
            _PUSH_RETRY_INTERVAL_SEC,
            e,
        )
        time.sleep(_PUSH_RETRY_INTERVAL_SEC)

  def _setup(self) -> None:
    """Prepares the service for recording.

    1. Uploads the `scrcpy-server` jar to the device.
    2. Forwards the `scrcpy` server port to the localhost port in config
       for later socket connection.
    3. Starts the `scrcpy` server on the device.
    """
    # `_restart()` holds `_lifecycle_lock` (which `stop()` waits on) and already
    # retries `AdbTimeoutError`, so only `start()` retries the push in place.
    self._push_scrcpy_server(self._setup_push_attempts)
    self._forward_port()
    self._start_server()
    self._start_video_connection()
    if self._enable_audio:
      self._start_audio_connection()
    if not self._read_metadata():
      # `cleanup()` closed the socket while we were setting it up; do not
      # create writers (or pad frames) from a half-initialised state. The
      # caller (`_restart()`) returns and `cleanup()` finishes the teardown.
      return
    with self._video_writer_lock:
      prev_session_published = self._session_published_filename
      resumed_writer = self._video_writer is not None
      resumed_session = resumed_writer or (
          bool(self._video_files) or self._had_stopped_writer
      )
      if not resumed_writer:
        self._set_video_writer(resumed_session=resumed_session)
    try:
      with self._audio_writer_lock:
        if self._audio_writer is None and self._records_wav:
          self._set_audio_writer()
    except Exception:
      if not resumed_writer:
        with self._video_writer_lock:
          self._rollback_video_writer()
          self._session_published_filename = prev_session_published
      raise

    if not self._first_run:
      # Pad blank frames for the duration when the service is stopped.
      with self._video_writer_lock:
        stop_time = self._timestamps.end_time
        if (
            resumed_session
            and self._timestamps.first_frame_time == 0
            and stop_time > 0
        ):
          # Anchor stop time when resuming after a frameless stop().
          self._timestamps.start_time = stop_time
          self._timestamps.first_frame_time = stop_time
          self._timestamps.last_frame_time = stop_time
        self._timestamps.end_time = 0
        host_time = time.monotonic()
        timestamp = self._get_fake_timestamp(host_time)
        self._add_frame(timestamp, host_time, b'')
    self._prepared = True

  def start(self) -> None:
    """Starts the screen recording service."""
    if self._is_alive:
      return
    self._is_alive = True
    # The `_video_writer` and `_audio_writer` will be set in `_setup()`
    # get the state before the function is called
    log_start_flag = (
        self._video_writer is None
        and self._audio_writer is None
        and not self._video_files
        and not self._had_stopped_writer
    )
    if not self._prepared:
      # Pass via an attribute so subclasses overriding `_setup(self)` without
      # parameters keep working.
      self._setup_push_attempts = _PUSH_MAX_ATTEMPTS
      try:
        self._setup()
      except adb.AdbTimeoutError:
        # Push is the only `_setup()` step with an adb timeout and runs first,
        # so nothing was started yet and adb is not responding.
        raise
      except Exception:
        self._rollback_failed_start()
        raise
      finally:
        self._setup_push_attempts = 1
    # when stop() is called, the executors will be shutdown
    # we need to reset the executors
    self._video_executor = futures.ThreadPoolExecutor(max_workers=1)
    self._audio_executor = futures.ThreadPoolExecutor(max_workers=1)
    # when start() and stop() are called multiple times during each test, only
    # log first start time.
    if log_start_flag and self._final_output_filename:
      self._log_video_start(self._final_output_filename)
    self._video_job = self._video_executor.submit(self._video_stream_loop)
    if self._enable_audio:
      self._audio_job = self._audio_executor.submit(self._audio_stream_loop)

  def _remove_server_file(self) -> None:
    """Deletes this instance's scrcpy server jar from the device."""
    self._device.adb.shell(
        ['rm', '-f', self._target_path], timeout=_ADB_TIMEOUT_SEC
    )

  def _rollback_failed_start(self) -> None:
    """Releases device and host resources created by a failed `start()`."""
    steps: list[Callable[[], None]] = []
    if self._server_proc is not None:
      steps.append(self._kill_scrcpy_server)
    steps.extend((
        self._close_sockets,
        self._cancel_port_forwarding,
        self._remove_server_file,
    ))
    for step in steps:
      try:
        step()
      # Best-effort rollback must run every step and must not replace the error
      # raised by `start()`.
      except Exception as e:  # pylint: disable=broad-exception-caught
        self._device.log.debug(
            'Start rollback step %s failed: %s',
            getattr(step, '__name__', step),
            e,
        )

  def cleanup(self) -> None:
    """Cleanup the screen recording service.

    1. Cancels port forwarding.
    2. Deletes this instance's scrcpy server jar from the device.
    3. Kills the `scrcpy` server.
    4. Closes the sockets.

    Raises:
      Exception: Any exception raised by a cleanup step or stream reader
        thread.
    """

    cleanup_error: Exception | None = None

    def run_cleanup_step(step: Callable[[], Any]) -> None:
      nonlocal cleanup_error
      try:
        step()
      except Exception as e:  # pylint: disable=broad-exception-caught
        self._device.log.debug(
            'Cleanup step %s failed: %s', getattr(step, '__name__', step), e
        )
        if cleanup_error is None:
          cleanup_error = e

    # Cancel port forwarding, kill the server, and close open sockets before
    # acquiring `_lifecycle_lock` so that an in-flight `_setup()` blocked on
    # connection attempts, server startup, or socket I/O inside `_restart()` is
    # unblocked immediately instead of deadlocking `stop()`. Then re-run
    # teardown under `_lifecycle_lock` (not held across the thread joins below)
    # to clean up anything an in-flight restart created before observing
    # `_is_alive == False`.
    run_cleanup_step(self._cancel_port_forwarding)
    run_cleanup_step(self._kill_scrcpy_server)
    run_cleanup_step(self._close_sockets)
    try:
      with self._lifecycle_lock:
        self._prepared = False
        run_cleanup_step(self._cancel_port_forwarding)
        try:
          self._remove_server_file()
        except adb.Error:
          # happens when device reboots or adb times out, can be ignored
          self._device.log.debug('Failed to delete server jar.')
        except Exception as e:  # pylint: disable=broad-exception-caught
          self._device.log.debug('Failed to delete server jar: %s', e)
          if cleanup_error is None:
            cleanup_error = e
        if self._server_proc is not None:
          run_cleanup_step(self._kill_scrcpy_server)
        run_cleanup_step(self._close_sockets)
    finally:
      video_exception, audio_exception = self._shutdown_stream_loops()

    if video_exception:
      raise video_exception
    if audio_exception:
      raise audio_exception
    if cleanup_error:
      raise cleanup_error

  def _shutdown_stream_loops(
      self,
  ) -> tuple[BaseException | None, BaseException | None]:
    """Shuts down stream executors and collects any stream-reader exceptions."""
    self._video_executor.shutdown(wait=False)
    self._audio_executor.shutdown(wait=False)

    video_exception = None
    video_result = None
    if self._video_job:
      video_exception = self._video_job.exception()
      if not video_exception:
        video_result = self._video_job.result()
    self._device.log.debug(
        'Screen record service video loop thread returns'
        f' with result={video_result}'
    )
    self._video_job = None

    audio_exception = None
    if self._enable_audio:
      audio_result = None
      if self._audio_job:
        audio_exception = self._audio_job.exception()
        if not audio_exception:
          audio_result = self._audio_job.result()
      self._device.log.debug(
          'Screen record service audio loop thread returns'
          f' with result={audio_result}'
      )
      self._audio_job = None

    return video_exception, audio_exception

  def stop(self) -> None:
    """Stops the screen recording service and do clean up."""
    # `stop()` closes active writers immediately and queues populated segments
    # so `create_output_excerpts()` can publish a single video or concatenate
    # segments across `stop()`/`start()` cycles.
    if not self._is_alive:
      return
    self._is_alive = False
    try:
      self.cleanup()
    finally:
      # set end timestamp and add blank frame
      self._timestamps.end_time = time.monotonic()
      timestamp = self._get_fake_timestamp(self._timestamps.end_time)
      padding_nums = self._add_frame(timestamp, self._timestamps.end_time, b'')
      self._device.log.debug(f'Padding {padding_nums} frames at stop time.')
      self._timestamps.use_frame_time = False
      self._first_run = False
      self._close_stopped_ffmpeg_writers()

  def _align_time(self, timestamp: float, curtime: float) -> None:
    """Align host time and device timestamp."""
    self._device.log.debug(f'Aligning time: host={curtime} device={timestamp}')
    if self._timestamps.first_frame_time == 0:
      return

    # (Host) curtime - starttime ~= (Device) timestamp - first_frame_time
    # (Host) curtime - lasttime ~= (Device) timestamp - last_frame_time
    timediff = timestamp - curtime
    self._timestamps.first_frame_time = timediff + self._timestamps.start_time
    self._timestamps.last_frame_time = timediff + self._timestamps.last_time

  def _get_fake_timestamp(self, host_time: float) -> float:
    """Get a fake device timestamp."""
    # Use host time and previous device timestamp
    # to generate a fake device timestamp.
    # T_device_1 ~= T_device_0 + (T_host_1 - T_host_0)
    timestamp = host_time - self._timestamps.last_time
    timestamp = timestamp + self._timestamps.last_frame_time
    return timestamp

  # Two lifecycles coexist in this service:
  #  - Daemon lifecycle: start()/stop(); in continuous mode, once per test
  #    class.
  #  - Segment lifecycle: the writer + output filename + frame counters for
  #    one output file; in continuous mode, once per test via
  #    create_output_excerpts() (close + reopen without touching the daemon).
  # Invariant: all writer/timestamp/_last_frame state is guarded by
  # _video_writer_lock, and a segment close+reopen is atomic under it.
  def _open_segment(self) -> None:
    """Opens the next video (and audio) file for continuous recording."""
    frame_size = self._last_frame_size
    if frame_size is not None and frame_size != (
        self._video_meta.width,
        self._video_meta.height,
    ):
      self._device.log.debug(
          'continuous: screen size changed from %dx%d to %dx%d',
          self._video_meta.width,
          self._video_meta.height,
          *frame_size,
      )
      self._video_meta.width, self._video_meta.height = frame_size
    self._set_video_writer(continuous_segment=True)
    if self._records_wav:
      try:
        self._set_audio_writer()
      except Exception:
        self._rollback_video_writer()
        raise
    self._device.log.debug(
        'continuous: opened segment for %s', self._final_output_filename
    )

  def _rollback_video_writer(self) -> None:
    """Closes and removes an unrecorded video writer after partial setup."""
    writer, self._video_writer = self._video_writer, None
    if writer is not None:
      try:
        writer.close()
      except video_encoder.Error:
        pass
    if self._final_output_filename is not None:
      try:
        os.remove(os.path.join(self.output_dir, self._final_output_filename))
      except OSError:
        pass
    self._final_output_filename = None
    self._current_writer_size = None

  def _log_video_start(self, filename: str | None) -> None:
    """Logs the video recording start timestamp.

    Queries the device clock via `log_utils` and remembers the
    device-minus-host clock offset on every valid sample. When the device clock
    cannot be read (e.g. adb is offline during test teardown), logs a warning
    and emits an estimated device timestamp from the last measured offset, or
    skips the start line if no offset has been measured yet.

    Called only from `start()` and `_create_output_excerpts()` on the caller's
    thread (never on the stream-reader threads), outside `_video_writer_lock`
    and `_audio_writer_lock`, so `_last_video_start_sample` needs no lock.
    Never raises; may block for as long as `log_utils`'s untimed
    `adb.shell` call blocks.

    Args:
      filename: Output video filename for the starting segment, or None.
    """
    if not filename:
      return
    try:
      sample_error: Exception | None = None
      line: str | None = None
      try:
        line = log_utils.generate_video_start_log_with_filename(
            self._device, filename
        )
      except Exception as e:  # pylint: disable=broad-exception-caught
        sample_error = e

      if line is not None:
        match = _VIDEO_START_LOG_RE.fullmatch(line)
        if match is None:
          self._device.log.info('%s', line)
          return
        try:
          device_time = _parse_device_timestamp(match.group('device_time'))
        except ValueError as e:
          sample_error = e
        else:
          self._device.log.info('%s', line)
          host_now = _host_now()
          self._last_video_start_sample = _VideoStartSample(
              clock_offset=device_time - host_now,
              line_prefix=line[: match.start('device_time')],
              line_infix=line[
                  match.end('device_time') : match.start('filename')
              ],
          )
          return

      last_sample = self._last_video_start_sample
      if last_sample is None:
        self._device.log.warning(
            'Failed to read device clock for %s (%s); skipping video start'
            ' log because no previous clock offset is available.',
            filename,
            sample_error,
        )
        return
      self._device.log.warning(
          'Failed to read device clock for %s (%s); estimating video start'
          ' time from last measured clock offset.',
          filename,
          sample_error,
      )
      estimated_line = last_sample.format_estimated_line(_host_now(), filename)
      self._device.log.info('%s', estimated_line)
    except Exception as e:  # pylint: disable=broad-exception-caught
      self._device.log.warning(
          'Failed to log video start timestamp for %s: %s',
          filename,
          e,
          exc_info=True,
      )

  def _close_segment(self) -> None:
    """Closes the active video segment for continuous recording."""
    if self._last_frame is not None:
      now = time.monotonic()
      timestamp = self._get_fake_timestamp(now)
      padding_nums = self._add_frame(
          timestamp, now, self._last_frame, settle=True
      )
      self._device.log.debug(
          'continuous: closing segment (settled %d frames)', padding_nums
      )
    self._close_writer_and_queue()

  def _pad_tail(self) -> None:
    """Pads tail blank frames when closing an open writer on excerpt release.

    Skipped when the writer was already closed in `stop()`.
    """
    if self._last_frame is None or self._video_writer is None:
      return
    self._timestamps.end_time = time.monotonic()
    timestamp = self._get_fake_timestamp(self._timestamps.end_time)
    padding_nums = self._add_frame(timestamp, self._timestamps.end_time, b'')
    self._device.log.debug(f'Padding {padding_nums} frames at release time.')

  def _remove_file_quietly(self, path: str | None) -> None:
    """Removes `path` if it exists, logging OS errors at DEBUG."""
    if not path:
      return
    try:
      os.remove(path)
    except FileNotFoundError:
      pass  # File was never created or was already moved/removed.
    except OSError as e:
      self._device.log.debug('Error removing %s: %s', path, e)

  def _remove_stale_writer_file(
      self, filename: str | None, *, keep_populated_wav: bool = False
  ) -> None:
    """Removes `filename` in `output_dir` if set, optionally keeping WAVs."""
    if not (filename and self.output_dir):
      return
    stale_path = os.path.join(self.output_dir, filename)
    if keep_populated_wav:
      try:
        if _wav_has_samples(stale_path):
          return
      except (OSError, wave.Error, EOFError):
        # Missing, truncated, or unreadable WAV has no playable samples.
        pass
    self._remove_file_quietly(stale_path)

  def _record_deferred_close_error(self, err: Error) -> None:
    """Stores the first `stop()` close error and logs any later ones."""
    if self._deferred_close_error is None:
      self._deferred_close_error = err
    else:
      self._device.log.error(
          'Additional error closing writer during stop(): %s', err
      )

  def _should_keep_frameless_audio(self) -> bool:
    """Returns whether populated WAV files survive a frameless segment."""
    return self._save_audio_file and (
        not self._raise_when_no_frames or bool(self._video_files)
    )

  def _finalize_frameless_audio(
      self,
      audio_filename: str | None,
      *,
      keep_audio: bool,
      record_pending: bool = True,
  ) -> None:
    """Removes a frameless WAV unless `keep_audio` keeps a populated one.

    Always removes empty WAV files and removes populated ones when `keep_audio`
    is False; appends a kept WAV to `_pending_audio_files` when `record_pending`
    is True.

    Args:
      audio_filename: WAV filename inside `self.output_dir`, or None.
      keep_audio: Whether to keep a populated WAV file instead of removing it.
      record_pending: Whether to append a kept WAV to `_pending_audio_files`.
    """
    if not audio_filename:
      return
    self._remove_stale_writer_file(
        audio_filename, keep_populated_wav=keep_audio
    )
    if (
        record_pending
        and keep_audio
        and self.output_dir
        and os.path.exists(os.path.join(self.output_dir, audio_filename))
    ):
      self._pending_audio_files.append(audio_filename)

  def _has_recorded_frame(self) -> bool:
    """Returns whether the active segment has any recorded or fallback frame."""
    return bool(
        self._last_frame
        or self._last_device_frame
        or self._segment_frames_written > 0
    )

  def _close_stopped_ffmpeg_writers(self) -> None:
    """Closes active FFMPEG writers on `stop()`, deferring any errors."""
    with self._video_writer_lock, self._audio_writer_lock:
      if self._video_writer is None and self._audio_writer is None:
        return
      self._had_stopped_writer = True
      has_frames = self._has_recorded_frame()
      video_writer_present = self._video_writer is not None
    if not has_frames:
      try:
        self._discard_empty_writer()
      except Error as e:
        self._record_deferred_close_error(e)
      return
    if not video_writer_present:
      dangling_audio, audio_close_error = self._close_audio_writer_safely()
      if audio_close_error is not None:
        self._remove_stale_writer_file(dangling_audio)
        self._record_deferred_close_error(
            Error(
                self._device,
                f'Failed to close audio file: {audio_close_error}',
            )
        )
      else:
        self._finalize_frameless_audio(
            dangling_audio, keep_audio=self._should_keep_frameless_audio()
        )
      return
    try:
      self._close_writer_and_queue()
    except Error as e:
      self._record_deferred_close_error(e)

  def _discard_empty_writer(self) -> None:
    """Closes active writers for a frameless segment and cleans up its files.

    Removes any empty video file and empty WAV; keeps and queues a populated WAV
    when `_should_keep_frameless_audio()` is True and closing succeeds.
    """
    keep_audio = self._should_keep_frameless_audio()
    with self._video_writer_lock:
      writer, self._video_writer = self._video_writer, None
      self._current_writer_size = None
      empty_audio, audio_close_error = self._close_audio_writer_safely()
      if audio_close_error is not None:
        keep_audio = False
      empty_video = self._final_output_filename if writer is not None else None
    try:
      if writer is not None:
        writer.close()
      if audio_close_error is not None:
        raise Error(
            self._device, f'Failed to close audio file: {audio_close_error}'
        ) from audio_close_error
    except video_encoder.Error as e:
      keep_audio = False
      if audio_close_error is not None:
        self._device.log.error(
            'Additional error closing audio file: %s', audio_close_error
        )
      raise Error(self._device, f'Video encoding failed: {e}') from e
    finally:
      self._remove_stale_writer_file(empty_video)
      self._finalize_frameless_audio(
          empty_audio,
          keep_audio=keep_audio,
          record_pending=True,
      )

  def _close_writer_and_queue(self) -> None:
    """Closes active video/audio writers and appends the file to _video_files.

    Raises:
      Error: If no frame was recorded (without prior queued segments) while
        `raise_when_no_frames` is set, or if closing the video or audio writer
        fails.
    """
    if not self._has_recorded_frame():
      self._device.log.debug('No frame found in screenrecord service.')
      self._discard_empty_writer()
      if self._raise_when_no_frames and not self._video_files:
        raise Error(self._device, 'No frame found in screenrecord service.')
      return

    with self._video_writer_lock:
      if self._video_writer is None:
        return
      writer = self._video_writer
      self._video_writer = None
      filename = self._final_output_filename
      writer_size = self._current_writer_size
      self._current_writer_size = None
      temp_audio_file, audio_close_error = self._close_audio_writer_safely()
      if writer.stats.frames_queued == 0:
        # The segment closed before any frame was due (e.g. the socket
        # closed within one frame interval of the first frame, replacing
        # it with a blank). Emit the last device frame once so the output
        # file is created.
        frame = self._last_frame or self._last_device_frame
        try:
          if frame:
            writer.add_frame(frame)
        except video_encoder.Error as e:
          self._device.log.error('Failed to queue the last video frame: %s', e)
      # Closing is short: the encoder keeps up with real-time capture, so
      # only the last few frames are still being encoded here.
      try:
        writer.close()
      except video_encoder.Error as e:
        self._remove_stale_writer_file(filename)
        self._remove_stale_writer_file(temp_audio_file)
        if audio_close_error is not None:
          self._device.log.error(
              'Additional error closing audio file: %s', audio_close_error
          )
        raise Error(self._device, f'Video encoding failed: {e}') from e
      finally:
        # Frames the encoder thread could not decode never raise from
        # `add_frame()`; count them toward segment frame write failures.
        self._segment_frame_write_failures += writer.stats.frames_failed
      if audio_close_error is not None:
        self._remove_stale_writer_file(filename)
        self._remove_stale_writer_file(temp_audio_file)
        raise Error(
            self._device, f'Failed to close audio file: {audio_close_error}'
        ) from audio_close_error
      self._device.log.debug('Video encoder stats: %s', writer.stats)
      closed_files = _ClosedFiles(
          temp_audio_file=temp_audio_file,
          published_filename=self._session_published_filename or filename,
          duration_seconds=self._segment_duration_sec(),
          frame_write_failures=self._segment_frame_write_failures,
      )
    self._queue_closed_file(filename, closed_files, writer_size)

  def _close_audio_writer_safely(self) -> tuple[str | None, Exception | None]:
    """Closes the WAV writer, returning any close error.

    Returns:
      A `(filename, error)` tuple where `filename` is the temp WAV filename (or
      None if no audio writer was open) and `error` is the `OSError` or
      `wave.Error` caught while closing (or None when closing succeeds).
    """
    try:
      return self._close_audio_writer(), None
    except (OSError, wave.Error) as e:
      return self._temp_audio_file, e

  def _close_audio_writer(self) -> str | None:
    """Closes the WAV of the current video, if any, and returns its name."""
    with self._audio_writer_lock:
      audio_writer, self._audio_writer = self._audio_writer, None
      if audio_writer is None:
        return None
      audio_writer.close()
      return self._temp_audio_file

  def _queue_closed_file(
      self,
      filename: str | None,
      closed_files: _ClosedFiles,
      writer_size: tuple[int, int] | None = None,
  ) -> None:
    """Appends a closed video to `_video_files`."""
    self._video_files.append(os.path.join(self.output_dir, filename))
    self._closed_files.append(closed_files)
    if closed_files.temp_audio_file is not None:
      self._pending_audio_files.append(closed_files.temp_audio_file)
    if (
        self._pending_video_size is None
        and writer_size is not None
        and writer_size[0] > 0
        and writer_size[1] > 0
    ):
      self._pending_video_size = writer_size

  def _release_final_output_video_file(self) -> None:
    """Processes frames for both video and audio and writes final output video file.

    Raises:
      Error: Raise if no frame recorded.
    """
    self._pad_tail()
    self._close_writer_and_queue()

  def _add_frame(
      self,
      timestamp: float,
      host_time: float,
      frame_bytes: bytes,
      settle: bool = False,
  ) -> int:
    """Adds a frame and write the previous frame to the video file.

    Args:
      timestamp: float, the device timestamp in seconds of this frame.
      host_time: float, the host timestamp in seconds of this frame.
      frame_bytes: bytes, an image to be decoded. Indicates blank frame if set
        to b''.
      settle: bool, True when closing a segment to flush remaining frames up to
        `timestamp`.

    Returns:
      frame_num: int, the number of frames written in this call.
    When we add a frame, we duplicate the previous frame and write it to the
    video file.
    """
    with self._video_writer_lock:
      if self._last_frame and self._last_device_frame is None:
        self._last_device_frame = self._last_frame
      if (
          not frame_bytes
          and self._timestamps.first_frame_time == 0
          and self._last_device_frame is None
      ):
        self._last_frame = frame_bytes
        self._timestamps.last_time = host_time
        return 0
      if self._timestamps.start_time == 0:
        self._timestamps.start_time = host_time

      fps = self._video_meta.fps or _MAX_FPS
      frame_num = 0
      if self._timestamps.first_frame_time == 0:
        self._timestamps.first_frame_time = timestamp
        self._timestamps.last_frame_time = timestamp
      else:
        elapsed = (timestamp - self._timestamps.last_frame_time) * fps
        is_padding = settle or not frame_bytes or not self._last_frame
        if is_padding:
          frame_num = max(0, round(elapsed))
        elif elapsed >= _PACING_STATIC_GAP_FRAMES:
          frame_num = round(elapsed)
        elif elapsed >= _PACING_MIN_STEP_FRAMES:
          frame_num = 1
        else:
          frame_num = 0

        if self._video_writer is None:
          # No padding frames at release time or when writer is absent.
          frame_num = 0
          self._timestamps.last_frame_time = timestamp
        elif is_padding:
          if frame_num:
            self._write_frame_to_file(self._last_frame, frame_num)
          self._timestamps.last_frame_time = timestamp
        elif frame_num:
          self._write_frame_to_file(self._last_frame, frame_num)
          self._timestamps.last_frame_time += frame_num / fps

      self._last_frame = frame_bytes
      if frame_bytes:
        self._last_device_frame = frame_bytes
      self._timestamps.last_time = host_time
      return frame_num

  def _close_sockets(self) -> None:
    """Closes any open video or audio sockets."""
    video_sock, self._video_socket = self._video_socket, None
    audio_sock, self._audio_socket = self._audio_socket, None
    first_error: OSError | None = None
    for sock in (video_sock, audio_sock):
      if sock is None:
        continue
      try:
        sock.close()
      except OSError as e:
        if first_error is None:
          first_error = e
        else:
          self._device.log.debug('Additional error closing socket: %s', e)
    if first_error is not None:
      raise first_error

  def _cancel_port_forwarding(self) -> None:
    """Cancels adb port forwarding if active."""
    if not self._port_forwarded or self.port is None:
      return
    self._port_forwarded = False
    try:
      self._device.adb.forward(['--remove', f'tcp:{str(self.port)}'])
    except adb.Error:
      # happens when device reboots or adb times out, can be ignored
      self._device.log.debug(
          'Failed to cancel port forwarding or delete apk file.'
      )

  @retry.retry_on_exception(
      retry_intervals=(_RETRY_INTERVAL_SEC,) * _RETRY_TIMES,
      retry_value=(adb.AdbError, adb.AdbTimeoutError, ConnectionError),
  )
  def _restart(self, failed_socket: socket.socket | None = None) -> None:
    """Restarts the server unless it has already been restarted.

    Called by a reader thread when its socket is disconnected.

    Args:
      failed_socket: The socket object the caller was reading from when the
        disconnection occurred. If the connection is already prepared and
        `failed_socket` is `None` or is no longer the active video or audio
        socket, another thread already handled this disconnection and this call
        is a no-op.
    """
    with self._lifecycle_lock:
      # Stop trying to restart server when we are stopping the service.
      if not self._is_alive:
        return
      if self._prepared and (
          failed_socket is None
          or (
              failed_socket is not self._video_socket
              and failed_socket is not self._audio_socket
          )
      ):
        self._device.log.debug(
            'Server already restarted since socket failed; skipping restart.'
        )
        return
      self._device.log.debug('Restarting screen record service.')
      self._prepared = False
      # Kill the server first so that a reader blocked in `recv()` on the old
      # socket gets EOF, then close the sockets.
      self._kill_scrcpy_server()
      self._close_sockets()
      self._cancel_port_forwarding()
      try:
        self._setup()
      except Exception:  # pylint: disable=broad-exception-caught
        if not self._is_alive:
          return
        raise

  def _recv_bytes(
      self, stream_socket: socket.socket | None, k_bytes: int
  ) -> bytes:
    """Wrap `recv` function to read k bytes from socket.

    Args:
      stream_socket: socket, a socket object.
      k_bytes: int, the number of bytes to read.

    Returns:
      ret_data: bytes, empty when the socket is closed.
    """
    if stream_socket is None:
      self._device.log.debug(
          'Stream socket is None when receiving bytes, return empty bytes.'
      )
      return bytes()
    chunks: list[bytes] = []
    bytes_read = 0
    while bytes_read < k_bytes:
      try:
        data = stream_socket.recv(k_bytes - bytes_read)
        if not data:
          return bytes()
      except OSError as e:
        # `socket.timeout` when the server went silent, or EBADF/ECONNRESET
        # when the socket was closed under us by a restart or teardown on
        # another thread. Either way the caller treats empty bytes as a
        # disconnection and goes through `_restart()`, which is guarded by
        # `_lifecycle_lock`.
        self._device.log.debug(
            'Socket recv failed (%s: %s), return empty bytes.',
            type(e).__name__,
            e,
        )
        return bytes()
      if not chunks and len(data) == k_bytes:
        return data
      chunks.append(data)
      bytes_read += len(data)
    return b''.join(chunks)

  def _handle_socket_disconnection(
      self, failed_socket: socket.socket | None = None
  ) -> None:
    """Handles socket disconnection when reading frames.

    1. Inserts a blank frame.
    2. Sets `use_frame_time` to False, which indicates that we should re-align
       the stored frame timestamps after we connect to a restarted server.
    3. Restarts the server, unless another reader already did (see `_restart`).

    Args:
      failed_socket: The socket object the caller was reading from.
    """
    # do not insert blank frame if there is no previous frame
    if self._timestamps.last_frame_time != 0:
      host_time = time.monotonic()
      timestamp = self._get_fake_timestamp(host_time)
      self._add_frame(timestamp, host_time, b'')
    self._timestamps.use_frame_time = False
    if self._is_alive:
      self._restart(failed_socket)

  def _video_stream_loop(self) -> None:
    """Receive video frames through video socket."""
    while self._is_alive:
      sock = self._video_socket
      if not self._prepared:
        self._restart(None)
        continue
      header = self._recv_bytes(sock, _FRAME_HEADER_SIZE)
      if not header:
        # This is expected to happen when socket connection is closed.
        # It happens when the server is killed unexpectedly or the adb
        #    is disconnected, which should be rare.
        self._device.log.debug(
            'No video frame header received, '
            'restarting device-side server and reconnect'
        )
        self._handle_socket_disconnection(sock)
        continue
      width = int.from_bytes(header[0:4], 'big', signed=False)
      height = int.from_bytes(header[4:8], 'big', signed=False)
      color_format = int.from_bytes(header[8:12], 'big', signed=False)
      timestamp = int.from_bytes(header[12:20], 'big', signed=True)
      framesize = int.from_bytes(header[20:24], 'big', signed=False)
      # header[24:28] carries the row stride of raw (non-JPEG) frames.
      host_frame_time = time.monotonic()

      if framesize > _MAX_RECV_BYTES:
        raise Error(self._device, f'Frame size {framesize} is too large.')

      data = self._recv_bytes(sock, framesize)
      if not data:
        self._device.log.debug((
            'LOOP: Not receiving video frame data.'
            ' Restart server and reconnect.'
        ))
        self._handle_socket_disconnection(sock)
        continue
      if color_format != _COLOR_FORMAT_JPEG:
        if not self._unsupported_color_format_logged:
          self._unsupported_color_format_logged = True
          self._device.log.warning(
              'Dropping frames with unsupported color format %d (%dx%d, %d'
              ' bytes); expected JPEG (%d).',
              color_format,
              width,
              height,
              len(data),
              _COLOR_FORMAT_JPEG,
          )
        continue
      self._last_frame_size = (width, height)
      # timestamps between different server run is not reliable
      # we should reset the frame timestamp of the previous run
      frame_timestamp = timestamp / self._timestamps.time_norm
      if not self._timestamps.use_frame_time:
        self._align_time(frame_timestamp, host_frame_time)
        self._timestamps.use_frame_time = True
      self._add_frame(frame_timestamp, host_frame_time, data)

  def _audio_stream_loop(self) -> None:
    """Receive audio data through audio sockets."""
    while self._is_alive:
      sock = self._audio_socket
      if not self._prepared:
        self._restart(None)
        continue
      header = self._recv_bytes(sock, _AUDIO_HEADER_SIZE)
      if not header:
        # This is expected to happen when socket connection is closed.
        # It happens when the server is killed unexpectedly or the adb
        #    is disconnected, which should be rare.
        self._device.log.debug(
            'No audio frame header received, '
            'restarting device-side server and reconnect'
        )
        self._handle_socket_disconnection(sock)
        continue

      framesize = int.from_bytes(header[8:12], 'big', signed=False)
      if framesize > _MAX_RECV_BYTES:
        raise Error(self._device, f'Frame size {framesize} is too large.')

      data = self._recv_bytes(sock, framesize)
      if not data:
        self._device.log.debug((
            'LOOP: Not receiving audio frame data.'
            ' Restart server and reconnect.'
        ))
        self._handle_socket_disconnection(sock)
        continue
      self._write_audio_data_to_file(data)

  def _start_video_connection(self) -> None:
    """Starts the video connection to the server and sets sockets."""
    self._device.log.debug('Starting new scrcpy video socket connection')
    for attempts in range(_MAX_CONNECTION_ATTEMPTS):
      try:
        self._video_socket = self._create_socket_connection(attempts)

        dummy_byte = self._recv_bytes(self._video_socket, 1)
        if dummy_byte:
          break
        else:
          raise ConnectionRefusedError
      except (socket.error, ConnectionAbortedError, ConnectionResetError,
              ConnectionRefusedError):
        if self._video_socket:
          self._video_socket.close()
          self._video_socket = None
        time.sleep(_CONNECTION_WAIT_TIME_SEC)
    else:
      self._device.log.debug('Video connection failed.')
      raise ConnectionError(
          'Failed to build video socket connection with scrcpy server.'
      )

  def _start_audio_connection(self) -> None:
    """Starts the audio connection to the server and sets sockets."""
    self._device.log.debug('Starting new scrcpy audio socket connection')
    for attempts in range(_MAX_CONNECTION_ATTEMPTS):
      try:
        self._audio_socket = self._create_socket_connection(attempts)

        dummy_byte = self._audio_socket.recv(4)
        if dummy_byte:
          self._device.log.debug(
              f'Audio socket connected with codec id: {dummy_byte}'
          )
          break
        else:
          raise ConnectionRefusedError
      except (socket.error, ConnectionAbortedError, ConnectionResetError,
              ConnectionRefusedError):
        if self._audio_socket:
          self._audio_socket.close()
          self._audio_socket = None
        time.sleep(_CONNECTION_WAIT_TIME_SEC)
    else:
      self._device.log.debug('Audio connection failed.')
      raise ConnectionError(
          'Failed to build audio socket connection with scrcpy server.'
      )

  def _create_socket_connection(self, attempts: int) -> socket.socket:
    """Creates a socket connection to the server."""
    if platform.system() == 'Darwin':
      socket_type = socket.AF_INET if attempts % 2 == 0 else socket.AF_INET6
    else:
      socket_type = self._get_socket_connection_type()

    create_socket = socket.socket(socket_type, socket.SOCK_STREAM)
    create_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    create_socket.connect_ex(('localhost', self.port))
    return create_socket

  def _get_socket_connection_type(self) -> int:
    """Gets the socket type associated with the supporting address."""
    if (
        ipaddress_util is not None
        and ipaddress_util.ipv4_address_family_supported()
    ):
      self._device.log.debug('IPv4 address family is supported')
      return socket.AF_INET
    if (
        ipaddress_util is not None
        and ipaddress_util.ipv6_address_family_supported()
    ):
      self._device.log.debug('IPv6 address family is supported')
      return socket.AF_INET6
    raise ConnectionError(
        'IPv4 and IPv6 are both unsupported, cannot connect to scrcpy server.'
    )

  def _read_metadata(self) -> bool:
    """Reads device name and screen size through socket.

    Returns:
      True if metadata was read; False if the service is stopping and the
      socket was closed under us, in which case the previous metadata is left
      untouched.

    Raises:
      ValueError: If `_video_socket` is None while the service is alive.
      ConnectionError: If device or video metadata is not received while the
        service is alive.
    """
    if self._video_socket is None and self._is_alive:
      raise ValueError('_start_connection() not call, _video_socket is None.')

    device_metadata = self._recv_bytes(
        self._video_socket, _DEVICE_META_DATA_SIZE
    )
    self._device.log.debug(f'Socket recv device metadata: {device_metadata}')
    if not device_metadata:
      if self._is_alive:
        raise ConnectionError('Did not receive device MetaData!')
      # The socket was closed under us by `cleanup()`; leave the previous
      # metadata untouched rather than parsing an empty payload as 0x0.
      self._device.log.debug('Service stopping; skipping metadata read.')
      return False
    device_name = device_metadata[0:64].decode('utf-8')
    self._device.log.debug(f'Device name: {device_name}')

    video_metadata = self._recv_bytes(self._video_socket, _VIDEO_META_DATA_SIZE)
    self._device.log.debug(f'Socket recv video metadata: {video_metadata}')
    if not video_metadata:
      if self._is_alive:
        raise ConnectionError('Did not receive video MetaData!')
      self._device.log.debug('Service stopping; skipping metadata read.')
      return False
    self._video_meta.width = int.from_bytes(
        video_metadata[4:8], 'big', signed=False
    )
    self._video_meta.height = int.from_bytes(
        video_metadata[8:12], 'big', signed=False
    )
    self._device.log.debug(
        f'WxH: {self._video_meta.width}x{self._video_meta.height}',
    )
    # For wearable form factor, we need to set the fps to 10 to save resource.
    if (
        self._video_meta.width < _MAX_WEAR_FRAME_SIZE
        and self._video_meta.height < _MAX_WEAR_FRAME_SIZE
        and self._video_meta.fps == _MAX_FPS
    ):
      self._video_meta.fps = _MAX_WEAR_FPS
    return True

  def _has_pending_session_files(self) -> bool:
    """Returns True if prior closed segments are pending publication."""
    return bool(
        self._video_files or self._closed_files or self._pending_audio_files
    )

  def _unique_segment_filename(self, filename: str) -> str:
    """Returns a segment filename that does not collide with pending files."""
    if not self._has_pending_session_files():
      return filename
    taken_names: set[str] = set()
    for path in self._video_files:
      taken_names.add(os.path.basename(path))
    for closed in self._closed_files:
      if closed.temp_audio_file:
        taken_names.add(closed.temp_audio_file)
    taken_names.update(self._pending_audio_files)
    base, ext = os.path.splitext(filename)
    candidate = filename
    suffix = 1
    while candidate in taken_names or (
        self.output_dir
        and os.path.exists(os.path.join(self.output_dir, candidate))
    ):
      candidate = f'{base}_seg{suffix}{ext}'
      suffix += 1
    return candidate

  def _set_video_writer(
      self,
      *,
      continuous_segment: bool = False,
      resumed_session: bool = False,
  ) -> None:
    """Initializes and opens the video writer for a recording segment.

    Args:
      continuous_segment: Whether this writer rotates an active continuous
        recording segment rather than starting a fresh recording session.
      resumed_session: Whether this writer resumes an un-excerpted session after
        `stop()` (preserving gap timestamps and pinning dimensions).
    """
    with self._video_writer_lock:
      if not continuous_segment:
        self._last_device_frame = self._last_frame if self._last_frame else None
        if not resumed_session:
          self._timestamps.end_time = 0
          if not self._last_frame:
            self._timestamps.start_time = 0
            self._timestamps.first_frame_time = 0
            self._timestamps.last_frame_time = 0
            self._timestamps.use_frame_time = True
      self._segment_frames_written = 0
      self._segment_frame_write_failures = 0
      self._segment_encoder_error_logged = False
      filename = self._device.generate_filename('video', extension_name='mp4')
      filename = self._unique_segment_filename(filename)
      if (
          continuous_segment
          or not resumed_session
          or self._session_published_filename is None
      ):
        self._session_published_filename = filename
      self._final_output_filename = filename
      writer_width = self._video_meta.width
      writer_height = self._video_meta.height
      if (
          not continuous_segment
          and self._video_files
          and self._pending_video_size is not None
      ):
        writer_width, writer_height = self._pending_video_size
      self._current_writer_size = (writer_width, writer_height)
      # Video and audio are written straight into the final file.
      audio = None
      if self._enable_audio:
        audio = video_encoder.AudioConfig(
            sample_rate=_SCRCPY_DEFAULT_AUDIO_SAMPLE_RATE,
            channels=_SCRCPY_DEFAULT_AUDIO_CHANNEL_COUNT,
            sample_width=_SCRCPY_DEFAULT_AUDIO_SAMPLE_WIDTH,
        )
      self._video_writer = video_encoder.VideoEncoder(
          os.path.join(self.output_dir, filename),
          fps=self._video_meta.fps or _MAX_FPS,
          codec=self._video_codec,
          width=writer_width,
          height=writer_height,
          audio=audio,
          hw_accel=self._video_hw_accel,
          log=self._device.log,
      )

  def _set_audio_writer(self) -> None:
    # Audio writer with wave package
    with self._audio_writer_lock:
      filename = self._unique_segment_filename(
          self._device.generate_filename('only_audio', extension_name='wav')
      )
      audio_writer = wave.open(os.path.join(self.output_dir, filename), 'wb')
      audio_writer.setnchannels(_SCRCPY_DEFAULT_AUDIO_CHANNEL_COUNT)
      audio_writer.setsampwidth(_SCRCPY_DEFAULT_AUDIO_SAMPLE_WIDTH)
      audio_writer.setframerate(_SCRCPY_DEFAULT_AUDIO_SAMPLE_RATE)
      self._temp_audio_file = filename
      self._audio_writer = audio_writer

  def _start_server(self) -> None:
    server_cmd = [
        adb.ADB,
        '-s',
        str(self._device.serial),
        'shell',
        f'CLASSPATH={self._target_path}',
    ]
    if self._enable_audio:
      server_cmd += list(_LAUNCHING_SERVER_CMD_WITH_AUDIO)
      server_cmd.append(f'audio_source={self._audio_source}')
    else:
      server_cmd += list(_LAUNCHING_SERVER_CMD_WITHOUT_AUDIO)
    server_cmd.append(f'scid={self._scid}')

    if self._video_meta.fps:
      # Device-side cap at the host rate. The checked-in scrcpy-server holds a
      # frame that arrives within 1 / max_fps seconds of the previous one until
      # that gap has passed and then sends the newest image, rather than
      # dropping it. On a Pixel 8 UI scroll this gives ~99% of output frames a
      # new picture, the same as no cap, while 2x the host rate or no cap costs
      # about a third more scrcpy-server CPU. `_add_frame()` paces the output
      # to the host rate.
      server_cmd.append(f'max_fps={self._video_meta.fps}')
    if self._video_meta.max_height:
      server_cmd.append(f'max_size={self._video_meta.max_height}')
    if self._video_meta.display_id is not None:
      server_cmd.append(f'display_id={self._video_meta.display_id}')
    server_cmd.append(f'capture_orientation={self._video_meta.orientation}')
    server_cmd.append(f'min_size_alignment={_MIN_SIZE_ALIGNMENT}')
    cmd_str = ' '.join(server_cmd)
    self._device.log.debug(f'Starting server with Popen command: {cmd_str}')
    self._server_proc = subprocess.Popen(
        server_cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE)
    assert self._server_proc.stdout is not None
    stdout_line = b''
    for output_line in iter(self._server_proc.stdout.readline, ''):
      if isinstance(output_line, bytes):
        stdout_line = output_line.decode('utf-8').strip()
      else:
        stdout_line = str(output_line).strip()
      if stdout_line.find('[server] INFO: Device: ') == 0:
        break
      else:
        # First line wasn't the device info line (most likely aborted)
        self._device.log.debug(
            'Server output line has no device info: Server stdout:'
            f' {stdout_line}'
        )
        if not self._is_alive:
          self._device.log.debug('The service is stopped, skip raising error.')
          return
        raise Error(self._device, 'Start server failed.')
    self._device.log.debug(f'Server started: {stdout_line}.')

  def _kill_scrcpy_server(self) -> None:
    proc, self._server_proc = self._server_proc, None
    if proc is not None:
      self._device.log.debug('Killing server process.')
      proc.kill()
    try:
      # Bracket the leading character so `pkill -f` does not match the device
      # shell command itself, and single-quote it to prevent shell globbing.
      self._device.adb.shell(
          ['pkill', '-f', f"'[s]cid={self._scid}'"],
          timeout=_ADB_TIMEOUT_SEC,
      )
    except adb.Error:
      # Expected if no matching scrcpy process is running or adb times out.
      pass

  def _log_encoder_error(self, msg: str, *args: Any) -> None:
    """Logs an encoder error at ERROR once per segment, then at DEBUG."""
    if self._segment_encoder_error_logged:
      self._device.log.debug(msg, *args)
      return
    self._segment_encoder_error_logged = True
    self._device.log.error(
        msg + ' Further encoder errors in this video are logged at DEBUG.',
        *args,
    )

  def _write_frame_to_file(self, frame: bytes, count: int = 1) -> None:
    """Writes `frame` to the video `count` times; b'' means a blank frame."""
    with self._video_writer_lock:
      if self._video_writer is None:
        return
      try:
        if frame:
          self._video_writer.add_frame(frame, count=count)
        else:
          self._video_writer.add_blank_frame(count=count)
      except video_encoder.Error as e:
        self._segment_frame_write_failures += count
        self._log_encoder_error('Failed to queue video frame: %s', e)
        return
      self._segment_frames_written += count

  def _segment_duration_sec(self) -> float:
    """Returns the duration of the current video file in seconds.

    The writer encodes at a constant frame rate, so the duration is the number
    of frames written divided by the frame rate.
    """
    return self._segment_frames_written / (self._video_meta.fps or _MAX_FPS)

  def _write_audio_data_to_file(self, frame: bytes) -> None:
    with self._video_writer_lock:
      if self._video_writer is not None:
        try:
          self._video_writer.add_audio(frame)
        except video_encoder.Error as e:
          self._log_encoder_error('Failed to queue audio data: %s', e)
    with self._audio_writer_lock:
      # No WAV between a video closing and the next one opening, e.g. after
      # the last excerpt with `restart_after_create_excerpts=False`.
      if self._audio_writer is None:
        return
      try:
        self._audio_writer.writeframes(frame)
      except wave.Error:
        self._device.log.exception('Failed to write audio data to wav.')

  def create_output_excerpts(
      self, test_info: runtime_test_info.RuntimeTestInfo) -> list[Any]:
    """Creates excerpts for the videos from the recording session.

    In continuous recording, each call closes the current segment, even when it
    captured no video frames, and opens a fresh segment for the following test
    without restarting the server.

    Args:
      test_info: The currently running test to use for determining the excerpt
        storage location.

    Returns:
      Paths to the saved video and optional audio excerpts, or an empty or
      audio-only list when a segment captured no video frames while
      `raise_when_no_frames` is False.

    Raises:
      Error: If neither an active writer nor a closed-in-`stop()` segment was
        present, no video frame was recorded while `raise_when_no_frames` is
        True, or closing or concatenating segments fails.
    """
    usage_fields: dict[str, Any] = {}
    start_time = time.monotonic()
    try:
      output_excerpts = self._create_output_excerpts(test_info, usage_fields)
    except Exception:
      self._track_usage(
          'create_output_excerpts',
          failed=True,
          excerpt_overhead_seconds=_elapsed_seconds(start_time),
          **usage_fields,
      )
      raise
    self._track_usage(
        'create_output_excerpts',
        excerpt_overhead_seconds=_elapsed_seconds(start_time),
        **usage_fields,
    )
    return output_excerpts

  def _recording_mode_after_excerpt(self) -> _RecordingMode:
    """Returns how recording continues after the next excerpt is saved."""
    if not self._restart_after_create_excerpts:
      return _RecordingMode.STOP
    if self._can_reset_writers():
      return _RecordingMode.WRITER_RESET
    return _RecordingMode.RESTART

  def _can_reset_writers(self) -> bool:
    """True if the next excerpt can just swap writers, with the server up."""
    return (
        self._continuous_recording
        and self._is_alive
        and not self._reader_thread_died()
    )

  def _reader_thread_died(self) -> bool:
    """Checks whether a stream reader thread exited while recording.

    The readers only exit on an error then, e.g. when reconnecting to the
    server failed. Swapping writers would then save frozen videos for the rest
    of the test class, so the next excerpt restarts the server instead, which
    surfaces the error like in restart mode. The readers are also missing if
    `start()` failed to set up the server, e.g. while the device was offline;
    restarting then retries the setup.

    Returns:
      True if the video reader, or the audio reader when audio is enabled, has
      exited or isn't running.
    """
    jobs = [self._video_job]
    if self._enable_audio:
      jobs.append(self._audio_job)
    return any(job is None or job.done() for job in jobs)

  def _publish_audio_excerpts(
      self,
      audio_names: Sequence[str],
      output_dir: str,
      *,
      ignore_missing: bool = False,
  ) -> tuple[str | None, Error | None]:
    """Moves or concatenates recorded WAV files into `output_dir`.

    Args:
      audio_names: Ordered candidate WAV filenames inside `self.output_dir`.
      output_dir: Destination excerpt directory for the published WAV file.
      ignore_missing: Whether to treat a disappearing single WAV file as a no-op
        instead of an error.

    Returns:
      `(published_path, error)` where `published_path` is the output WAV path
      on success or `None` if no WAV existed or publishing failed.
    """
    if not self.output_dir:
      return None, None
    existing_wavs = [
        os.path.join(self.output_dir, name)
        for name in audio_names
        if os.path.exists(os.path.join(self.output_dir, name))
    ]
    if not existing_wavs:
      return None, None
    audio_target = os.path.join(output_dir, os.path.basename(existing_wavs[0]))
    try:
      if len(existing_wavs) == 1:
        if os.path.realpath(existing_wavs[0]) != os.path.realpath(audio_target):
          shutil.move(existing_wavs[0], audio_target)
      else:
        _concat_wav_files(existing_wavs, audio_target)
    except FileNotFoundError as e:
      if ignore_missing and len(existing_wavs) == 1:
        return None, None
      return None, Error(self._device, f'Failed to save audio file: {e}')
    except (OSError, wave.Error, EOFError) as e:
      return None, Error(self._device, f'Failed to save audio file: {e}')
    return audio_target, None

  def _preserve_files_in_output_dir(
      self, source_paths: Sequence[str], output_dir: str
  ) -> list[str]:
    """Moves existing segment or WAV files into `output_dir` safely."""
    preserved: list[str] = []
    for src in source_paths:
      if not os.path.exists(src):
        continue
      dest = os.path.join(output_dir, os.path.basename(src))
      if os.path.realpath(src) == os.path.realpath(dest):
        preserved.append(src)
        continue
      if os.path.exists(dest):
        self._device.log.warning(
            'Keeping preserved file %s in place; destination %s already'
            ' exists.',
            src,
            dest,
        )
        preserved.append(src)
        continue
      try:
        shutil.move(src, dest)
      except OSError as move_err:
        self._device.log.warning(
            'Failed to move preserved file %s to %s: %s', src, dest, move_err
        )
        preserved.append(src)
      else:
        preserved.append(dest)
    return preserved

  def _create_output_excerpts(
      self,
      test_info: runtime_test_info.RuntimeTestInfo,
      usage_fields: dict[str, Any],
  ) -> list[Any]:
    """Implements `create_output_excerpts`.

    Args:
      test_info: The currently running test.
      usage_fields: Output dictionary that may be populated with summary
        metadata about the saved video (e.g. size and duration).

    Returns:
      See `create_output_excerpts`.

    Raises:
      Error: See `create_output_excerpts`.
      Exception: Any exception raised by a stream reader thread when stopping.
    """
    continuous = self._can_reset_writers()
    if self._continuous_recording and self._is_alive and not continuous:
      self._device.log.warning(
          'ScreenRecorderV2: a stream reader stopped; restarting the server'
          ' for the next video instead of only starting a new file.'
      )
    was_alive = False
    had_open_writer = False
    closed_frameless_continuous = False
    saved_audio_files: list[str] = []
    close_error = None
    open_error = None
    stop_error = None
    concat_error = None
    deferred_close_error = None
    if continuous:
      next_filename = None
      # Hold `_audio_writer_lock` too, so that audio arriving during the swap
      # waits for the next WAV instead of being dropped.
      with self._video_writer_lock, self._audio_writer_lock:
        had_video_writer = self._video_writer is not None
        try:
          self._close_segment()
        except Exception as e:  # pylint: disable=broad-exception-caught
          close_error = e
        deferred_close_error, self._deferred_close_error = (
            self._deferred_close_error,
            None,
        )
        # Capture whether an open writer was closed with no video frames before
        # `_open_segment()` replaces `_video_writer` and `_audio_writer`.
        closed_frameless_continuous = (
            had_video_writer
            and self._video_writer is None
            and self._audio_writer is None
            and not self._video_files
            and close_error is None
            and deferred_close_error is None
        )
        self._had_stopped_writer = False
        self._pending_video_size = None
        # Snapshot the closed segment and open the next one even if closing
        # failed or the segment had no frames, so the daemon keeps recording a
        # fresh segment for the following tests.
        published_filename = (
            self._session_published_filename or self._final_output_filename
        )
        segment_duration = self._segment_duration_sec()
        frame_write_failures = self._segment_frame_write_failures
        if self._video_writer is None:
          self._session_published_filename = None
          try:
            self._open_segment()
            next_filename = self._final_output_filename
          except Exception as e:  # pylint: disable=broad-exception-caught
            open_error = e
        else:
          self._session_published_filename = self._final_output_filename
        if open_error is not None:
          # Exclude `open_error` too so a failing excerpt never publishes
          # pending audio before raising.
          closed_frameless_continuous = False
        if (
            closed_frameless_continuous
            and self._pending_audio_files
            and self._save_audio_file
        ):
          saved_audio_files.extend(self._pending_audio_files)
      if next_filename is not None:
        self._log_video_start(next_filename)
    else:
      was_alive = self._is_alive
      if was_alive:
        try:
          self.stop()
        except Exception as e:  # pylint: disable=broad-exception-caught
          stop_error = e
      with self._video_writer_lock, self._audio_writer_lock:
        had_open_writer = (
            self._video_writer is not None
            or self._audio_writer is not None
            or self._had_stopped_writer
        )
        if self._audio_writer is not None and self._save_audio_file:
          if self._temp_audio_file is not None:
            saved_audio_files.append(self._temp_audio_file)
        elif self._pending_audio_files and self._save_audio_file:
          saved_audio_files.extend(self._pending_audio_files)
      try:
        if self._video_writer is not None or self._audio_writer is not None:
          self._release_final_output_video_file()
        elif not self._video_files:
          if self._deferred_close_error is not None:
            raise self._deferred_close_error
          if self._raise_when_no_frames:
            raise Error(self._device, 'No frame found in screenrecord service.')
      except Exception as e:
        for pending_audio in self._pending_audio_files:
          if self.output_dir:
            self._remove_file_quietly(
                os.path.join(self.output_dir, pending_audio)
            )
        self._pending_audio_files = []
        self._had_stopped_writer = False
        self._pending_video_size = None
        self._deferred_close_error = None
        self._session_published_filename = None
        if was_alive and self._restart_after_create_excerpts:
          self.start()
        if stop_error is not None:
          raise stop_error from e
        raise
      deferred_close_error, self._deferred_close_error = (
          self._deferred_close_error,
          None,
      )
      published_filename = (
          self._session_published_filename or self._final_output_filename
      )
      segment_duration = self._segment_duration_sec()
      frame_write_failures = self._segment_frame_write_failures
    video_files = self._video_files
    closed_files_list = self._closed_files
    pending_audio_files = self._pending_audio_files
    self._video_files = []
    self._closed_files = []
    self._pending_audio_files = []
    self._had_stopped_writer = False
    self._pending_video_size = None
    if not continuous:
      self._session_published_filename = None
    if video_files:
      output_excerpts: list[str] = []
      if closed_files_list and closed_files_list[0].published_filename:
        published_filename = closed_files_list[0].published_filename
      if any(cf.published_filename for cf in closed_files_list):
        total_duration = sum(cf.duration_seconds for cf in closed_files_list)
        total_failures = sum(
            cf.frame_write_failures for cf in closed_files_list
        )
      else:
        total_duration = segment_duration
        total_failures = frame_write_failures
      target_location = os.path.join(
          test_info.output_path, published_filename
      )
      if len(video_files) == 1:
        self._device.log.debug(f'Save video file to {target_location}')
        if os.path.realpath(video_files[0]) != os.path.realpath(
            target_location
        ):
          shutil.move(video_files[0], target_location)
        output_excerpts.append(target_location)
      else:
        self._device.log.debug(
            'Concatenating %d video segments to %s',
            len(video_files),
            target_location,
        )
        try:
          video_encoder.concat_videos(video_files, target_location)
        except (video_encoder.Error, OSError) as e:
          preserved_videos = self._preserve_files_in_output_dir(
              video_files,
              test_info.output_path,
          )
          self._device.log.error(
              'Failed to concatenate %d video segments (%s); preserved %d'
              ' segment file(s): %s',
              len(video_files),
              e,
              len(preserved_videos),
              preserved_videos,
          )
          concat_error = Error(
              self._device,
              f'Failed to concatenate videos: {e}. Preserved segments:'
              f' {preserved_videos}',
          )
        else:
          output_excerpts.append(target_location)
          target_realpath = os.path.realpath(target_location)
          for segment_path in video_files:
            if os.path.realpath(segment_path) != target_realpath:
              self._remove_file_quietly(segment_path)
      if self._enable_audio or pending_audio_files:
        preserved_audio_realpaths: set[str] = set()
        if self._save_audio_file and pending_audio_files:
          if concat_error is None:
            audio_target, audio_error = self._publish_audio_excerpts(
                pending_audio_files, test_info.output_path
            )
            if audio_error is not None:
              concat_error = audio_error
              if self.output_dir:
                preserved_wavs = self._preserve_files_in_output_dir(
                    [
                        os.path.join(self.output_dir, name)
                        for name in pending_audio_files
                    ],
                    test_info.output_path,
                )
                preserved_audio_realpaths.update(
                    os.path.realpath(path) for path in preserved_wavs
                )
            elif audio_target is not None:
              preserved_audio_realpaths.add(os.path.realpath(audio_target))
              output_excerpts.append(audio_target)
          elif self.output_dir:
            preserved_wavs = self._preserve_files_in_output_dir(
                [
                    os.path.join(self.output_dir, name)
                    for name in pending_audio_files
                ],
                test_info.output_path,
            )
            preserved_audio_realpaths.update(
                os.path.realpath(path) for path in preserved_wavs
            )
        self._device.log.debug('Removing temporary files.')
        try:
          seen_temp_files: set[str] = set()
          temp_candidates: list[str] = []
          for closed_files in closed_files_list:
            if closed_files.temp_audio_file is not None:
              temp_candidates.append(closed_files.temp_audio_file)
          temp_candidates.extend(pending_audio_files)
          for file in temp_candidates:
            if file in seen_temp_files:
              continue
            seen_temp_files.add(file)
            file_path = os.path.join(self.output_dir, file)
            if os.path.realpath(file_path) in preserved_audio_realpaths:
              continue
            if os.path.exists(file_path):
              os.remove(file_path)
        except OSError as e:
          self._device.log.debug(f'Error removing temporary files: {e}')
      has_error = any(
          err is not None
          for err in (
              deferred_close_error,
              close_error,
              open_error,
              stop_error,
              concat_error,
          )
      )
      if (
          self._restart_after_create_excerpts
          and not continuous
          and (not has_error or was_alive)
      ):
        self.start()
      self._raise_if_errors(
          deferred_close_error,
          close_error,
          open_error,
          stop_error,
          concat_error,
      )
      return output_excerpts
    else:
      closed_frameless_stopped = (
          had_open_writer
          and self._video_writer is None
          and self._audio_writer is None
      )
      no_frame_excerpt = not self._raise_when_no_frames and (
          closed_frameless_continuous or closed_frameless_stopped
      )
      output_excerpts: list[str] = []
      saved_audio_realpath: str | None = None
      if no_frame_excerpt and saved_audio_files:
        audio_target, audio_error = self._publish_audio_excerpts(
            saved_audio_files, test_info.output_path, ignore_missing=True
        )
        if audio_error is not None:
          concat_error = audio_error
        elif audio_target is not None:
          saved_audio_realpath = os.path.realpath(audio_target)
          output_excerpts.append(audio_target)
      for pending_audio in pending_audio_files:
        if self.output_dir:
          pending_path = os.path.join(self.output_dir, pending_audio)
          if (
              saved_audio_realpath is None
              or os.path.realpath(pending_path) != saved_audio_realpath
          ):
            self._remove_file_quietly(pending_path)
      if was_alive and self._restart_after_create_excerpts:
        self.start()
      self._raise_if_errors(
          deferred_close_error,
          close_error,
          open_error,
          stop_error,
          concat_error,
      )
      if no_frame_excerpt:
        return output_excerpts
      self._device.log.info('Service writes none or more than one videos.')
      raise Error(self._device, 'Service writes none or more than one videos.')

  def _raise_if_errors(self, *caught_errors: Exception | None) -> None:
    """Raises the first non-None error after logging any subsequent errors."""
    active_errors = [err for err in caught_errors if err is not None]
    if not active_errors:
      return
    for secondary_err in active_errors[1:]:
      self._device.log.error(
          'Additional error during create_output_excerpts: %s', secondary_err
      )
    raise active_errors[0]

  @retry.retry_on_exception(
      retry_intervals=(_FORWARD_PORT_RETRY_INTERVAL_SEC,)
      * _FORWARD_PORT_RETRY_TIMES,
      retry_value=(adb.AdbError),
  )
  def _forward_port(self) -> None:
    with ADB_PORT_LOCK:  # lock when allocating and forwarding port
      port = self._device.adb.forward(
          ['tcp:0', f'localabstract:scrcpy_{self._scid}']
      )
      self.port = int(port.split(b'\n')[0])
      self._port_forwarded = True
