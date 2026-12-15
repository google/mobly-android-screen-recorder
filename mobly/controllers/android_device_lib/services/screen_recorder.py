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

"""An AndroidDevice service for recording screen.

This service provides screen recording functionality to AndroidDevice
objects and can be used by registering the service to it. For example, in
a Mobly test, to initiate screen recording with default values:

  dut = self.register_controller(android_device)[0]
  dut.services.register(
      'screen_recorder', screen_recorder.ScreenRecorder,
      screen_recorder.Configs())

To specify a non-default bit rate or resolution:

  dut = self.register_controller(android_device)[0]
  dut.services.register(
      'screen_recorder', screen_recorder.ScreenRecorder,
      screen_recorder.Configs(video_bit_rate=100000, video_size=(768, 1024)))
"""

from concurrent import futures
import os
import pathlib
import platform
import shutil
import subprocess
import threading
import time
from typing import Optional

from mobly import runtime_test_info
from mobly import utils
from mobly.controllers import android_device
from mobly.controllers.android_device_lib import adb
from mobly.controllers.android_device_lib.services import base_service

from mobly.controllers.android_device_lib.services._screen_recorder_lib import log_utils

# The default video bit rate.
DEFAULT_BIT_RATE = 4000000
# The minimum video bit rate.
MIN_BIT_RATE = 100000
# The maximum video bit rate.
MAX_BIT_RATE = 100000000
# The maximum recording time in seconds.
MAX_RECORD_TIME_SEC = 1800

# The relative working directory.
RELATIVE_WORKING_DIR = 'tmp/video'

# lsof polling interval.
LSOF_POLLING_INTERVAL_SEC = 1

# Timeout when calling short commands over ADB.
ADB_TIMEOUT_SEC = 5
LSOF_TIMEOUT_SEC = 10
PULL_TIMEOUT_SEC = 120


class Configs:
  """A configuration object for configuring the screen recorder service.

  Attributes:
    output_dir: str, Path to directory to save recordings. If not specified then
      save to path designated by AndroidDevice object.
    video_bit_rate: int, Bit rate to save screen recordings.
    video_size: tuple, Resolution to save screen recordings.
  """

  def __init__(self,
               output_dir: Optional[str] = None,
               video_bit_rate: Optional[int] = None,
               video_size: Optional[tuple[int, int]] = None) -> None:
    if video_bit_rate is None:
      video_bit_rate = DEFAULT_BIT_RATE
    self.output_dir = output_dir
    self.video_bit_rate = video_bit_rate
    self.video_size = video_size

  def __repr__(self):
    return 'Configs(dir={} bit_rate={} size={})'.format(self.output_dir,
                                                        self.video_bit_rate,
                                                        self.video_size)


class ScreenRecorder(base_service.BaseService):
  """A service for recording screen videos from Android devices."""

  _MEDIASERV_TIMEOUT_SEC = 5.0

  def __init__(self,
               device: android_device.AndroidDevice,
               configs: Optional[Configs] = None) -> None:
    """Creates a new ScreenRecorder service for the given device.

    Args:
      device: Android Device, Represents a real android device.
      configs: Configs, Configuration parameters for the screen recorder.
    """
    if configs is None:
      configs = Configs()

    super().__init__(device, configs)
    device.log.debug('Initializing screen recorder with %s.', repr(configs))
    self._device = device
    self._output_dir = configs.output_dir or device.log_path
    self._video_bit_rate = max(
        min(configs.video_bit_rate, MAX_BIT_RATE), MIN_BIT_RATE)
    self._video_size = configs.video_size
    self._proc = None
    self._proc_mutex = threading.Lock()
    self._stopped = threading.Event()
    self._executor = futures.ThreadPoolExecutor(max_workers=1)
    self._job = None
    self._output_filename = None

  def __repr__(self) -> str:
    return 'ScreenRecorder(serial={} dir={} bit_rate={} size={})'.format(
        self._device.serial, self._output_dir, self._video_bit_rate,
        self._video_size)

  @property
  def is_alive(self) -> bool:
    """True if the service is active; False otherwise."""
    return self._job is not None

  def start(self) -> None:
    """Starts recording the screen."""
    if not self.is_alive:
      with self._proc_mutex:
        self._stopped.clear()
      self._job = self._executor.submit(self._run,
                                        self._query_device_recording_dir())

  def stop(self) -> Optional[list[str]]:
    """Stops recording the screen.

    Calling this method causes all videos to be pulled off the device into
    the output directory.

    Returns:
      The list of absolute paths on the host machine for the video clips from
      the screen recording session.

    Raises:
      RuntimeError: if self._job is None.
    """
    if self.is_alive:
      with self._proc_mutex:
        self._stopped.set()
        if self._proc is not None:
          try:
            self._proc.terminate()
          except ProcessLookupError:
            # if process already does not exist due to being killed earlier, we
            # can just ignore it.
            pass
          self._proc = None
      old_job = self._job
      if old_job is None:
        raise RuntimeError('old_job is None, stop() is not need to called.')
      self._job = None
      exception = old_job.exception()
      # At this point, no screenrecord processes should be running.
      try:
        if self._device.adb.has_shell_command('killall'):
          self._device.adb.shell(['killall', 'screenrecord'],
                                 timeout=ADB_TIMEOUT_SEC)
        elif self._device.adb.has_shell_command('pkill'):
          self._device.adb.shell(['pkill', 'screenrecord'],
                                 timeout=ADB_TIMEOUT_SEC)
        else:
          self._device.log.debug('Unable to speculatively kill dangling'
                                 ' `screenrecorder` processes.')
      except adb.AdbError:
        # Expected if no screenrecord processes are running.
        pass

      if exception:
        raise exception  # pylint: disable=raising-bad-type, this is never None.
      return old_job.result()

  def pause(self) -> Optional[list[str]]:
    """Overrides base class.

    Returns:
      The list of absolute paths on the host machine for the video clips from
      the screen recording session.
    """
    return self.stop()

  def _run(self, recording_dir: str) -> list[str]:
    """Main screen recording task.

    Args:
      recording_dir: string, the absolute directory on the device to store the
        screen recordings.

    Returns:
      The clips from the device copied to the host machine.
    """
    host_paths = []
    clips = []

    # Create a working directory on device.
    self._device.adb.shell(['mkdir', '-p', recording_dir],
                           timeout=ADB_TIMEOUT_SEC)

    # Create a video capture process, restarting as necessary.
    # All video clips that were successfully created are stored in 'clips'.
    # Note: The last video clip may not be finished writing, the next block
    # handles that clip in particular.
    latest_device_clip_path = None
    while not self._stopped.is_set():
      if latest_device_clip_path:
        clips.append(latest_device_clip_path)
      current_device_clip_path = self._generate_device_clip_path(recording_dir)
      self._device.log.info(
          log_utils.generate_video_start_log_with_filename(
              self._device, self._output_filename
          )
      )
      proc = self._create_screenrecorder_process(current_device_clip_path)
      if not proc:
        self._device.log.debug('`screenrecorder` processes failed to start')
        continue

      returncode = proc.wait()

      # For POSIX-based systems:
      #   0 - Process exited successfully
      #   -15 - process group interrutped (we're shutting down)
      # For Windows systems:
      #   0 - Operation failed
      #   Non-zero - Operation succeeded
      # TODO: The check for Windows return codes is a fix for while
      # screen_recorder_v2 is unsupported on Windows machines.
      process_exit_msg = (
          f'`screenrecorder` processes exited with code {returncode}'
      )
      if platform.system() == 'Windows':
        if returncode == 0:
          self._device.log.debug(process_exit_msg)
          continue
      else:
        if returncode not in [0, -15]:
          self._device.log.debug(process_exit_msg)
          continue
      latest_device_clip_path = current_device_clip_path

    # screenrecord does not directly handle writing the file but rather
    # notifies mediaserv to do so. This creates a race condition where
    # the file could be pulled before mediaserv finishes writing the file.
    # Polling on lsof on the last file prevents this race condition.
    if latest_device_clip_path:
      mediaserv_timeout = time.monotonic() + self._MEDIASERV_TIMEOUT_SEC
      try:
        while (time.monotonic() < mediaserv_timeout and
               self._device.adb.shell(['lsof', latest_device_clip_path],
                                      timeout=LSOF_TIMEOUT_SEC)):
          time.sleep(LSOF_POLLING_INTERVAL_SEC)
      except (adb.AdbError, adb.AdbTimeoutError):
        # This error happens during basically all empty controller "clean_up"
        # stages when excepts are being taken, so it's relatively safe to ignore
        # usually.
        self._device.log.debug(
            'Error while taking video, file may not have been written'
            ' (this is expected behaviour during "clean_up").')
      else:
        clips.append(latest_device_clip_path)

    # Pull files from device to host and remove files from device.
    for device_path in clips:
      host_path = os.path.join(self._output_dir, os.path.basename(device_path))
      self._device.adb.pull([device_path, host_path], timeout=PULL_TIMEOUT_SEC)
      host_paths.append(host_path)
    self._device.adb.shell(['rm', '-rf', recording_dir],
                           timeout=ADB_TIMEOUT_SEC)
    return host_paths

  def _query_device_recording_dir(self) -> str:
    """Queries the directory on the device for storing the screen recordings.

    Returns:
      The absolute directory on the device to store the screen recordings.
    """
    ext_storage_dir = self._device.adb.shell(
        ['echo', '$EXTERNAL_STORAGE'],
        timeout=ADB_TIMEOUT_SEC).strip().decode('utf-8')
    return str(pathlib.PurePosixPath(ext_storage_dir, RELATIVE_WORKING_DIR))

  def _generate_device_clip_path(self, recording_dir: str) -> str:
    """Returns the path on the device to store the clip.

    Args:
      recording_dir: The absolute directory on the device to store the screen
        recordings.

    Returns:
      The path on the device to store the clip.
    """
    basename = self._device.generate_filename('video', extension_name='mp4')
    self._output_filename = basename
    return str(pathlib.PurePosixPath(recording_dir, basename))

  def create_output_excerpts(
      self, test_info: runtime_test_info.RuntimeTestInfo) -> list[str]:
    """Creates excerpts for the videos from the recording session.

    Args:
      test_info: The currently running test to use for determining the excerpt
        storage location.

    Returns:
      A list of the absolute file paths on the host machine where the test video
      excerpts are stored.
    """
    excerpt_paths = []
    if self.is_alive:
      host_paths = self.pause()
      if host_paths:
        for host_path in host_paths:
          new_file_path = os.path.join(test_info.output_path,
                                       os.path.basename(host_path))
          excerpt_paths.append(new_file_path)
          try:
            shutil.move(host_path, new_file_path)
          except OSError as e:
            self._device.log.warning(
                'Failed to move %s to %s with error %s',
                host_path,
                new_file_path,
                e,
            )
      self.resume()
    return excerpt_paths

  def _create_screenrecorder_process(
      self, device_clip_path: str) -> Optional[subprocess.Popen]:
    """Creates a screen recorder process on the device.

    Args:
      device_clip_path: The path on the device to store the clip.

    Returns:
      The newly created screen recorder process if the service has not been
      stopped otherwise None.
    """
    command = [adb.ADB]
    if self._device.serial:
      command.extend(['-s', self._device.serial])
    command.extend([
        'shell', 'screenrecord', '--bit-rate={:d}'.format(self._video_bit_rate)
    ])
    if self._video_size:
      command.append('--size={:d}x{:d}'.format(*self._video_size))
    command.append(device_clip_path)
    command_string = utils.cli_cmd_to_string(command)
    self._device.log.debug('Popen command: %s', command_string)
    with self._proc_mutex:
      if self._stopped.is_set():
        self._proc = None
      else:
        self._proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE)
      return self._proc
