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

"""An AndroidDevice service for recording videos.

This service operates as an adapter for other video service implementations,
which results in a convenient service for recording videos.
"""

import dataclasses
import enum
import functools
import pathlib
import subprocess
import time
import typing
from typing import Any

from mobly import utils
from mobly.controllers.android_device_lib import adb
from mobly.controllers.android_device_lib import errors
from mobly.controllers.android_device_lib.services import base_service

from mobly.controllers.android_device_lib.services import goldfish_screen_recorder
from mobly.controllers.android_device_lib.services import screen_recorder
from mobly.controllers.android_device_lib.services import screen_recorder_v2

if typing.TYPE_CHECKING:
  from mobly.controllers import android_device
  from mobly import runtime_test_info

  # pylint: disable=invalid-name
  ANY_CONFIGS_TYPE = (
      screen_recorder.Configs
      | screen_recorder_v2.Configs
      | goldfish_screen_recorder.GoldfishScreenRecorderConfig
  )

  ANY_SERVICE_TYPE = (
      screen_recorder.ScreenRecorder
      | screen_recorder_v2.ScreenRecorderV2
      | goldfish_screen_recorder.GoldfishScreenRecorder
  )
  # pylint: enable=invalid-name

DEFAULT_RETRY_TIMES = 10
DEFAULT_RETRY_INTERVAL_SEC = 2
DEFAULT_TIMEOUT = 5


@enum.unique
class VideoServiceType(enum.Enum):
  """An enum class for managing the adapted video service implementations."""

  SCREEN_RECORDER_SERVICE = 'screen_recorder'
  SCREEN_RECORDER_SERVICE_V2 = 'screen_recorder_v2'
  GOLDFISH_SCREEN_RECORDER = 'goldfish_screen_recorder'


class Error(errors.ServiceError):
  """Root error type for the VideoService."""
  SERVICE_TYPE = 'VideoService'


@dataclasses.dataclass
class Configs:
  """A configuration object for configuring the VideoService service.

  Attributes:
    output_dir: An override path to save the recordings.
    video_bit_rate: the bit rate to save the recording. Only applies to the
      on-device and emulator recorders; ScreenRecorderV2 ignores it.
    video_size: The resolution to save the recording. (screen_recorder only)
    max_fps: Maximum frames per second. (screen_recorder_v2, and as `fps` for
      goldfish_screen_recorder)
    max_video_size: Maximum video height. (screen_recorder_v2 only)
    raise_when_no_frames: Whether to raise exception when no frame recorded.
      (screen_recorder_v2 only)
    time_limit: Time limit time length for the video recording in seconds.
      (goldfish_screen_recorder only)
    display_id: The display id to record. (screen_recorder_v2 only)
    capture_orientation: The orientation to capture. (screen_recorder_v2 only)
    video_codec: Video codec for screen_recorder_v2: 'vp9' (default) or 'av1'.
    video_hw_accel: Whether to try GPU encoding first in screen_recorder_v2.
    restart_after_create_excerpts: Whether recording continues after
      `create_output_excerpts()` for the next test. Defaults to True. When
      False, recording stops after `create_output_excerpts()` and the test must
      call `start()` again to record the next video. (screen_recorder_v2 only)
    enable_audio: Whether to enable audio recording. (screen_recorder_v2 only)
    audio_source: Audio source to record from, e.g.
      `screen_recorder_v2.AudioSourceType.OUTPUT` or `MIC`. Defaults to
      `OUTPUT`. (screen_recorder_v2 only)
  """

  output_dir: str | None = None
  video_bit_rate: int | None = None
  video_size: tuple[int, int] | None = None
  max_fps: int | None = None
  max_video_size: int | None = None
  raise_when_no_frames: bool = True
  time_limit: int | None = None
  display_id: int | None = None
  capture_orientation: screen_recorder_v2.CaptureOrientationType | None = None
  video_codec: str = 'vp9'
  video_hw_accel: bool = False
  restart_after_create_excerpts: bool = True
  enable_audio: bool = False
  audio_source: screen_recorder_v2.AudioSourceType | str = (
      screen_recorder_v2.AudioSourceType.OUTPUT
  )


def _adapt_video_error(service_func):
  """Decorates a service class function to return an error of type Error.

  Args:
    service_func: func, the service instance bound function to adapt the service
      implementation error for.

  Returns:
    The decorated service instance bound function with logic to return the
    correct error type.
  """

  @functools.wraps(service_func)
  def wrapper(service_instance: 'VideoService', *args: Any, **kwds: Any):
    """A wrapped function that automically adapts video service errors.

    Args:
      service_instance: The instance of VideoService that the function is bound
        to.
      *args: The additional positional arguments for the function.
      **kwds: The additional keyword arguments for the function.

    Returns:
      The return result of the wrapped service function.

    Raises:
      Error: The adapted error from the underlying service implementation.
    """
    try:
      return service_func(service_instance, *args, **kwds)
    except service_instance.error_impl_type as e:
      raise Error(service_instance.device, str(e)) from e

  return wrapper


class VideoService(base_service.BaseService):
  """A service for recording videos that adapts other video services."""

  def __init__(
      self,
      device: 'android_device.AndroidDevice',
      configs: Configs | None = None,
  ) -> None:
    if configs is None:
      configs = Configs()
    self._device = device
    self._configs: Configs = configs
    self._lease_info = getattr(self._device, 'lease_info', None)

    # Create config and service implementations only after being able to
    # determine the service type.
    self._service_type = self.video_service_type
    self._configs_impl = self._adapt_configs_impl()
    self._service_impl = self._as_service_impl(self._configs_impl)

  @property
  def device(self) -> 'android_device.AndroidDevice':
    """Gets the device that this service instance is bound to."""
    return self._device

  @functools.cached_property
  def video_service_type(self) -> VideoServiceType:
    """The type of the service implementation to use, determined once.

    Returns:
      The type of the service implementation to use.
    """
    # For real device, we use screen_recorder_v2.
    if not self.device.is_emulator:
      return VideoServiceType.SCREEN_RECORDER_SERVICE_V2
    # For local emulator, we use goldfish_screen_recorder.
    if self._support_emu_screen_recorder:
      return VideoServiceType.GOLDFISH_SCREEN_RECORDER
    self.device.log.warning(
        'Emulator does not support `adb emu screenrecord`; falling back to'
        ' an alternate screen recorder.'
    )
    if self._supports_screenrecord:
      return VideoServiceType.SCREEN_RECORDER_SERVICE
    return VideoServiceType.SCREEN_RECORDER_SERVICE_V2

  @property
  def error_impl_type(
      self,
  ) -> type[
      goldfish_screen_recorder.GoldfishScreenRecorderError
      | screen_recorder_v2.Error
      | Error
  ]:
    """Gets the error class type for the adapted video service."""
    if self._service_type is VideoServiceType.GOLDFISH_SCREEN_RECORDER:
      return goldfish_screen_recorder.GoldfishScreenRecorderError
    elif self._service_type is VideoServiceType.SCREEN_RECORDER_SERVICE_V2:
      return screen_recorder_v2.Error
    else:
      # The ScreenRecorder services doesn't implement a custom error type.
      return Error

  @property
  def _support_emu_screen_recorder(self) -> bool:
    """Checks if the device supports emualator's screenrecord."""
    telnet_port = getattr(self._device, 'emulator_telnet_port', None)
    if telnet_port is None:
      return False

    probe_filename = self._device.generate_filename(
        'screenrecord_probe', extension_name='webm'
    )
    probe_path = pathlib.Path(self._device.log_path, probe_filename)
    video_path = str(probe_path)
    base_command = [
        adb.ADB,
        '-s',
        f'emulator-{telnet_port}',
        'emu',
        'screenrecord',
    ]
    start_command = base_command + ['start', video_path]
    stop_command = base_command + ['stop']
    try:
      return self._run_emu_screenrecord_probe(start_command, stop_command)
    finally:
      try:
        probe_path.unlink(missing_ok=True)
      except OSError as e:
        self.device.log.debug(
            'Failed to remove probe video %s: %s', video_path, e
        )

  def _run_emu_command_with_retry(self, command: list[str]) -> bool:
    """Runs an emulator screenrecord command with retries, catching timeouts."""
    for attempt in range(DEFAULT_RETRY_TIMES):
      try:
        ret, out, err = utils.run_command(command, timeout=DEFAULT_TIMEOUT)
      except subprocess.TimeoutExpired as e:
        if attempt == DEFAULT_RETRY_TIMES - 1:
          self.device.log.warning(
              'Emulator screen recording timed out after %d attempts'
              ' (timeout=%ss): %s',
              DEFAULT_RETRY_TIMES,
              DEFAULT_TIMEOUT,
              e,
          )
          return False
        self.device.log.warning(
            'Emulator screen recording command %s timed out after %s seconds'
            ' (attempt %d/%d). Retrying after %s seconds.',
            command,
            DEFAULT_TIMEOUT,
            attempt + 1,
            DEFAULT_RETRY_TIMES,
            DEFAULT_RETRY_INTERVAL_SEC,
        )
        time.sleep(DEFAULT_RETRY_INTERVAL_SEC)
        continue

      if ret == 0:
        return True
      if attempt == DEFAULT_RETRY_TIMES - 1:
        self.device.log.warning(
            'Emulator screen recording failed with out: %s and error: %s.',
            out,
            err,
        )
        return False
      time.sleep(DEFAULT_RETRY_INTERVAL_SEC)
    return False

  def _run_emu_screenrecord_probe(
      self, start_command: list[str], stop_command: list[str]
  ) -> bool:
    """Runs start/stop probe commands and returns whether both succeeded."""
    if not self._run_emu_command_with_retry(start_command):
      return False
    return self._run_emu_command_with_retry(stop_command)

  @property
  def _supports_screenrecord(self) -> bool:
    """Checks if the device supports screenrecord."""
    try:
      # Some ADB wrappers return an empty string instead of a non-zero exit
      # code when screenrecord is not found.
      return bool(self._device.adb.shell(['command', '-v', 'screenrecord']))
    except adb.AdbError:
      # if using adb bin `command` will return error code if screenrecord is not
      # found and adb.AdbError will be raised.
      return False

  def _adapt_configs_impl(self) -> 'ANY_CONFIGS_TYPE':
    """Adapts the configs into a valid service implementation configs.

    Returns:
      A configs object of the correct type for the implemented service.
    """
    if self._service_type is VideoServiceType.GOLDFISH_SCREEN_RECORDER:
      # GoldfishScreenRecorderConfig declares int fields, though
      # GoldfishScreenRecorder accepts None at runtime and falls back to its
      # defaults (video_service_test verifies None is forwarded as-is).
      return goldfish_screen_recorder.GoldfishScreenRecorderConfig(
          output_dir=self._configs.output_dir,
          video_bit_rate=self._configs.video_bit_rate,
          fps=self._configs.max_fps,
          time_limit=self._configs.time_limit,
      )
    elif self._service_type is VideoServiceType.SCREEN_RECORDER_SERVICE_V2:
      return screen_recorder_v2.Configs(
          output_dir=self._configs.output_dir,
          max_video_size=self._configs.max_video_size,
          max_fps=self._configs.max_fps,
          raise_when_no_frames=self._configs.raise_when_no_frames,
          display_id=self._configs.display_id,
          capture_orientation=self._configs.capture_orientation,
          video_codec=self._configs.video_codec,
          video_hw_accel=self._configs.video_hw_accel,
          restart_after_create_excerpts=self._configs.restart_after_create_excerpts,
          enable_audio=self._configs.enable_audio,
          audio_source=self._configs.audio_source,
      )
    else:
      return screen_recorder.Configs(
          output_dir=self._configs.output_dir,
          video_bit_rate=self._configs.video_bit_rate,
          video_size=self._configs.video_size,
      )

  @_adapt_video_error
  def _as_service_impl(self,
                       configs_impl: 'ANY_CONFIGS_TYPE') -> 'ANY_SERVICE_TYPE':
    """Converts the current service to the actual video service implementation.

    Args:
      configs_impl: The service implementation valid config to use.

    Returns:
      The actual video service to use underneath for video recording operations.

    Raises:
      Error: The underlying service could not be created, for example because
        ffmpeg is not usable on this host.
    """
    if self._service_type is VideoServiceType.GOLDFISH_SCREEN_RECORDER:
      return goldfish_screen_recorder.GoldfishScreenRecorder(
          self.device, config=configs_impl
      )
    elif self._service_type is VideoServiceType.SCREEN_RECORDER_SERVICE_V2:
      return screen_recorder_v2.ScreenRecorderV2(
          self.device, configs=configs_impl)
    else:
      return screen_recorder.ScreenRecorder(self.device, configs=configs_impl)

  @property
  @_adapt_video_error
  def is_alive(self) -> bool:
    """Overrides base class."""
    return self._service_impl.is_alive

  @_adapt_video_error
  def start(self) -> None:
    """Overrides base class, starts recording using the underlying service."""
    self._service_impl.start()

  @_adapt_video_error
  def stop(self) -> None:
    """Overrides base class, stops recording using the underlying service."""
    self._service_impl.stop()

  @_adapt_video_error
  def pause(self) -> None:
    """Overrides base class, pauses recording using the underlying service."""
    self._service_impl.pause()

  @_adapt_video_error
  def resume(self) -> None:
    """Overrides base class, resumes recording using the underlying service."""
    self._service_impl.resume()

  @_adapt_video_error
  def create_output_excerpts(
      self, test_info: 'runtime_test_info.RuntimeTestInfo'
  ) -> list[str]:
    """Creates a per-test excerpt of the recorded video.

    Args:
      test_info: The test info associated with the scope of the excerpts.

    Returns:
      A list of strings which may have an arbitrary number of values, each of
      which is the absolute host machine path of a video file that was recorded
      from the device.
    """
    return self._service_impl.create_output_excerpts(test_info)
