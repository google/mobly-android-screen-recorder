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

"""Utils for video recording timestamps on Mobly's AndroidDevice."""

from mobly.controllers import android_device


def generate_video_start_log_with_filename(
    device: android_device.AndroidDevice, filename: str
) -> str:
  """Gets the log when video record start.

  Args:
    device: The Android device which records the video.
    filename: The file name which the video record is saved as.

  Returns:
    The log contains video starting time.
  """

  return 'INFO:%s Start video recording %s, output filename %s' % (
      device.serial,
      str(
          device.adb.shell(
              'echo $(date +%Y-%m-%dT%T)${EPOCHREALTIME:10:4}'
          ).replace(b'\n', b''),
          'UTF-8',
      ),
      filename,
  )
