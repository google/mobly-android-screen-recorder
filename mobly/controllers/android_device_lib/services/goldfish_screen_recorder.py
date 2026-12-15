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

"""An AndroidDevice service for recording screen with local Goldfish emulator.

This service provides screen recording functionality to Goldfish objects and
can be used by registering the service to it. For example, in a Mobly test,
to initiate screen recording with default values:

  dut = self.register_controller(android_device)[0]
  dut.services.register(
      'goldfish_screen_recorder',
      goldfish_screen_recorder.GoldfishScreenRecorder)

To specify a non-default bit rate or resolution:

  dut = self.register_controller(android_device)[0]
  dut.services.register(
      'goldfish_screen_recorder',
      goldfish_screen_recorder.GoldfishScreenRecorder,
      goldfish_screen_recorder.GoldfishScreenRecorderConfig(video_bit_rate=100000,
      fps = 30))
"""

import dataclasses
import os
import shutil
import subprocess
import time

from mobly import runtime_test_info
from mobly import utils
from mobly.controllers import android_device
from mobly.controllers.android_device_lib import adb
from mobly.controllers.android_device_lib import errors
from mobly.controllers.android_device_lib.services import base_service

from mobly.controllers.android_device_lib.services._screen_recorder_lib import log_utils

# The default video bit rate.
DEFAULT_BIT_RATE = 100000
# The minimum video bit rate.
MIN_BIT_RATE = 50000
# The maximum video bit rate.
MAX_BIT_RATE = 500000
# The default recording time limit in seconds.
DEFAULT_TIME_LIMIT = 1800
# The default video fps.
DEFAULT_FPS = 10
# The default timeout for screenrecord command.
DEFAULT_TIMEOUT = 5
# The default retry times for screenrecord command.
DEFAULT_RETRY_TIMES = 10
# The default retry interval for screenrecord command.
DEFAULT_RETRY_INTERVAL_SEC = 2


class GoldfishScreenRecorderError(errors.ServiceError):
  """Error type for GoldfishScreenRecorder service."""

  SERVICE_TYPE = 'GoldfishScreenRecorder'


@dataclasses.dataclass(frozen=True)
class GoldfishScreenRecorderConfig:
  """A configuration object for configuring the goldfish recording service.

  Attributes:
    output_dir: str, Path to directory to save recordings. Created if it does
      not exist. If not specified then save to path designated by AndroidDevice
      object.
    video_bit_rate: int, Bit rate to save screen recordings.
    fps: int, frames per second to save screen recordings.
    time_limit: int, length of the video in seconds.
  """

  output_dir: str | None = None
  video_bit_rate: int = DEFAULT_BIT_RATE
  fps: int = DEFAULT_FPS
  time_limit: int = DEFAULT_TIME_LIMIT


class GoldfishScreenRecorder(base_service.BaseService):
  """A service for recording screen videos from Android Goldfish emulator."""

  def __init__(
      self,
      device: android_device.AndroidDevice,
      config: GoldfishScreenRecorderConfig | None,
  ) -> None:
    """Creates a new ScreenRecorder service for the given emulator.

    Args:
      device: Android Device, Represents a goldfish emulator.
      config: GoldfishScreenRecorderConfig, Configuration parameters for the
        screen recorder.

    Raises:
      GoldfishScreenRecorderError: if `emulator_telnet_port` is not set.
    """
    config = config or GoldfishScreenRecorderConfig()

    super().__init__(device, config)
    device.log.debug('Initializing screen recorder with %s.', repr(config))
    self._device = device
    if config.output_dir:
      self._output_dir = os.path.abspath(config.output_dir)
      self._should_create_output_dir = True
    else:
      self._output_dir = device.log_path
      self._should_create_output_dir = False
    if config.video_bit_rate is None:
      self._video_bit_rate = DEFAULT_BIT_RATE
    elif MIN_BIT_RATE <= config.video_bit_rate <= MAX_BIT_RATE:
      self._video_bit_rate = config.video_bit_rate
    else:
      device.log.warning(
          'The video bit rate is not in the range of %s to %s. Use the default'
          ' value %s instead.',
          MIN_BIT_RATE,
          MAX_BIT_RATE,
          DEFAULT_BIT_RATE,
      )
      self._video_bit_rate = DEFAULT_BIT_RATE
    self._fps = config.fps or DEFAULT_FPS
    self._time_limit = config.time_limit or DEFAULT_TIME_LIMIT
    self._is_alive = False
    self._local_clip_paths: list[str] = []
    self._telnet_port = getattr(self._device, 'emulator_telnet_port', None)
    if self._telnet_port is None:
      raise GoldfishScreenRecorderError(
          self._device,
          '`emulator_telnet_port` is not set. Cannot start screen recording.',
      )

  def __repr__(self) -> str:
    return (
        'GoldfishScreenRecorder(serial={} dir={} bit_rate={} fps={}'
        ' time_limit={})'.format(
            self._device.serial,
            self._output_dir,
            self._video_bit_rate,
            self._fps,
            self._time_limit,
        )
    )

  @property
  def is_alive(self) -> bool:
    """True if the service is active; False otherwise."""
    return self._is_alive

  def start(self) -> None:
    """Starts recording the screen."""
    if self._is_alive:
      return

    basename = self._device.generate_filename('video', extension_name='webm')
    local_clip_path = os.path.join(self._prepare_output_dir(), basename)
    # Log video start time to align the recording with device logcat.
    self._device.log.info(
        log_utils.generate_video_start_log_with_filename(
            self._device, basename
        )
    )
    self._execute_start_command(local_clip_path)
    self._local_clip_paths.append(local_clip_path)
    self._is_alive = True

  def stop(self) -> None:
    """Stops recording the screen."""
    if not self._is_alive:
      return
    self._execute_stop_command()
    self._is_alive = False

  def pause(self) -> None:
    """Pauses recording the screen."""
    self.stop()

  def _prepare_output_dir(self) -> str:
    """Returns the output directory, creating a configured one if needed."""
    if self._should_create_output_dir:
      try:
        os.makedirs(self._output_dir, exist_ok=True)
      except OSError as e:
        raise GoldfishScreenRecorderError(
            self._device,
            f'Failed to create output directory {self._output_dir!r}: {e}',
        ) from e
      return self._output_dir
    # Read log_path at start time because tests may change it while stopped.
    return self._device.log_path

  def _execute_start_command(self, local_clip_path: str) -> None:
    """Starts screen recording task.

    Args:
      local_clip_path: The clip path from the local host to store the recording.

    Raises:
      GoldfishScreenRecorderError: if the screen recording fails to start.
    """
    command = [adb.ADB]
    command.extend(['-s', f'emulator-{self._telnet_port}'])
    command.extend([
        'emu',
        'screenrecord',
        'start',
        f'--time-limit={self._time_limit}',
        f'--bit-rate={self._video_bit_rate}',
        f'--fps={self._fps}',
    ])
    command.append(local_clip_path)

    self._retry_command(command, 'start')

  def _execute_stop_command(self) -> None:
    """Stops screen recording task.

    Raises:
      GoldfishScreenRecorderError: if the screen recording fails to stop.
    """
    command = [adb.ADB]
    command.extend(['-s', f'emulator-{self._telnet_port}'])
    command.extend(['emu', 'screenrecord', 'stop'])
    self._retry_command(command, 'stop')

  def create_output_excerpts(
      self, test_info: runtime_test_info.RuntimeTestInfo
  ) -> list[str]:
    """Creates excerpts for the videos from the recording session.

    Args:
      test_info: The currently running test to use for determining the excerpt
        storage location.

    Returns:
      A list of the absolute file paths on the host machine where the test video
      excerpts are stored.
    """
    return self.create_excerpts(test_info.output_path)

  def create_excerpts(self, output_path: str) -> list[str]:
    """Moves the videos recorded so far into the given directory.

    Recording is paused while the videos are moved and then resumed.

    Args:
      output_path: The host directory to move the videos into. It is created
        if it does not exist.

    Returns:
      A list of the absolute file paths on the host machine where the video
      excerpts are stored.
    """
    if not self._local_clip_paths:
      return []
    os.makedirs(output_path, exist_ok=True)
    excerpt_paths = []
    self.pause()
    for local_clip_path in self._local_clip_paths:
      new_file_path = os.path.join(
          output_path, os.path.basename(local_clip_path)
      )
      excerpt_paths.append(new_file_path)
      try:
        shutil.move(local_clip_path, new_file_path)
      except OSError as e:
        self._device.log.warning(
            'Failed to move %s to %s with error %s',
            local_clip_path,
            new_file_path,
            e,
        )
    self._local_clip_paths = []
    self.resume()
    return excerpt_paths

  def _retry_command(self, command: list[str], command_type: str) -> None:
    """Retries the command for DEFAULT_RETRY_TIMES times."""
    for attempt in range(DEFAULT_RETRY_TIMES):
      try:
        ret, out, err = utils.run_command(command, timeout=DEFAULT_TIMEOUT)
      except subprocess.TimeoutExpired as e:
        if attempt == DEFAULT_RETRY_TIMES - 1:
          raise GoldfishScreenRecorderError(
              self._device,
              f'Timed out trying to {command_type} screen recording after'
              f' {DEFAULT_RETRY_TIMES} attempts (timeout={DEFAULT_TIMEOUT}s):'
              f' {e}',
          ) from e
        self._device.log.warning(
            'Timed out trying to %s screen recording after %s seconds'
            ' (attempt %d/%d). Retrying after %s seconds.',
            command_type,
            DEFAULT_TIMEOUT,
            attempt + 1,
            DEFAULT_RETRY_TIMES,
            DEFAULT_RETRY_INTERVAL_SEC,
        )
        time.sleep(DEFAULT_RETRY_INTERVAL_SEC)
        continue

      # Function succeeded, directly return.
      if ret == 0:
        return
      # Raise error if it's the last attempt.
      if attempt == DEFAULT_RETRY_TIMES - 1:
        raise GoldfishScreenRecorderError(
            self._device,
            f'Failed to {command_type} screen recording with out: {out} and'
            f' error: {err}.',
        )
      self._device.log.warning(
          'Failed to %s screen recording (attempt %d/%d) with out: %s and'
          ' error: %s. Retrying after %s seconds.',
          command_type,
          attempt + 1,
          DEFAULT_RETRY_TIMES,
          out,
          err,
          DEFAULT_RETRY_INTERVAL_SEC,
      )
      time.sleep(DEFAULT_RETRY_INTERVAL_SEC)
