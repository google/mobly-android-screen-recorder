# Mobly Android Screen Recorder

Screen recording services for Android devices in
[Mobly](https://github.com/google/mobly) tests. Register one service on a
device, and each test gets its own video in its output folder.

**Upgrading from 1.0.x?** In 2.0.0, `screen_recorder.ScreenRecorder` is a
different recorder from the one in 1.0.x. Read
[Upgrading from 1.0.x](https://github.com/google/mobly-android-screen-recorder#upgrading-from-10x)
before you install.

## Responsible Use

This tool is designed for legitimate testing and debugging purposes within the
context of Mobly. It should only be used in situations where you have:

* **Explicit consent:** Obtain clear and informed consent from any individuals
  whose screens might be recorded.
* **Legitimate purpose:** Use the tool for legitimate testing, debugging,
  or development activities related to Mobly.
* **Data security:** Handle recorded screen data responsibly. Store it
  securely and delete it when it's no longer needed.
* **Transparency:** Be transparent about how the tool is being used and what
  data is being collected.

**Misuse of this tool for unauthorized surveillance or any other malicious
activity is strictly prohibited.**

**Remember:** Recording someone's screen without their knowledge or consent
is a serious breach of privacy and may have legal consequences.

## What is in the package

All four modules are in `mobly.controllers.android_device_lib.services`.

| Module | Service class | How it records | Output |
| :--- | :--- | :--- | :--- |
| `video_service` | `VideoService` | Picks one of the three recorders below for the device. **Start here.** | Depends on the recorder |
| `screen_recorder_v2` | `ScreenRecorderV2` | Streams the screen, and optionally audio, from a bundled [scrcpy](https://github.com/Genymobile/scrcpy) server and encodes it on the host with FFmpeg. | MP4 |
| `screen_recorder` | `ScreenRecorder` | Runs `screenrecord` on the device and copies the clips to the host. | MP4 |
| `goldfish_screen_recorder` | `GoldfishScreenRecorder` | Uses the Android Emulator's own recorder (`adb emu screenrecord`). | WebM |

## Requirements

-   Python 3.11 or newer.
-   Mobly 1.12.2 or newer. `pip` installs it together with this package.
-   For `ScreenRecorderV2`, and therefore for `VideoService` on physical
    devices: `ffmpeg` on the host, built with the `libvpx-vp9` encoder.
    Recording audio also needs the `libopus` encoder. To check:

    ```shell
    ffmpeg -hide_banner -encoders | grep -E "libvpx-vp9|libopus"
    ```

    Both encoders should be listed. If `ffmpeg` is not on your `PATH`, set the
    environment variable `MOBLY_FFMPEG_BINARY` to the path of the binary.

OpenCV and NumPy are no longer needed.

Version 2.0.0 was tested on a Linux host with FFmpeg 9.0. The package installed
from PyPI was run on real devices with API levels 24 to 37: Pixel phones, phones
from Samsung, Xiaomi, OnePlus, Oppo, Sony and Motorola, tablets, foldables,
Wear OS watches, an Android Automotive head unit and an Android TV. An Android
Emulator (API 35) was tested before the release. macOS hosts are expected to
work but are not part of release testing. On Windows hosts, audio recording is
not available and video recording has not been tested.

## Installation

```shell
pip install mobly-android-screen-recorder
```

Install the package into the same Python environment as Mobly. Its modules are
installed inside Mobly's own package,
`mobly.controllers.android_device_lib.services`, and Python looks for them only
in the folder where Mobly itself is installed. If Mobly and this package end up
in different folders, for example when one of them is installed with
`pip install --target`, the imports fail (see "Troubleshooting" below).

## Quick start

Connect a device, unlock it, and create these two files.

**sample_config.yml**

```yaml
TestBeds:
  - Name: SampleTestBed
    Controllers:
      AndroidDevice: '*'
```

**hello_video_test.py**

```python
import time

from mobly import base_test
from mobly import test_runner
from mobly.controllers import android_device
from mobly.controllers.android_device_lib.services import video_service


class HelloVideoTest(base_test.BaseTestClass):

  def setup_class(self):
    self.dut = self.register_controller(android_device)[0]
    # Nothing is recorded while the screen is off, so wake the device first.
    self.dut.adb.shell(['input', 'keyevent', 'KEYCODE_WAKEUP'])
    # Creates the recorder and starts recording.
    self.dut.services.register('video', video_service.VideoService)

  def test_open_settings(self):
    self.dut.adb.shell(['am', 'start', '-a', 'android.settings.SETTINGS'])
    time.sleep(3)

  def teardown_test(self):
    # Saves this test's video and keeps recording for the next test.
    self.dut.services.create_output_excerpts_all(self.current_test_info)


if __name__ == '__main__':
  test_runner.main()
```

Run it:

```shell
python hello_video_test.py -c sample_config.yml
```

The test opens the Settings app for three seconds. Its video is saved in the
test's output folder, next to Mobly's other files for that test:

```
/tmp/logs/mobly/SampleTestBed/<run time>/HelloVideoTest/test_open_settings-<start time>/video,<serial>,<model>,<time>.mp4
```

Two calls do the work:

-   `services.register(...)` creates the recorder and starts recording.
-   `services.create_output_excerpts_all(self.current_test_info)` calls
    `create_output_excerpts` on every registered service. The recorder then
    saves what it recorded since the previous call as the video of the current
    test, and keeps recording for the next test.

If a test class never calls `create_output_excerpts_all`, one video for the
whole class is left in the device's log folder when the class ends.

`ScreenRecorderV2` and `GoldfishScreenRecorder` keep recording after the last
test until the class ends, so a short extra clip is left in the device's log
folder, `<run time>/HelloVideoTest/AndroidDevice<serial>/`.

## Which recorder `VideoService` uses

| Device | Recorder |
| :--- | :--- |
| Physical device | `ScreenRecorderV2` |
| Emulator with `emulator_telnet_port` in its testbed entry (see below), if the emulator accepts `adb emu screenrecord` | `GoldfishScreenRecorder` |
| Any other emulator | `ScreenRecorder` if the system image has `screenrecord`, otherwise `ScreenRecorderV2` |

`self.dut.services.video.video_service_type` tells you which recorder was
chosen. Errors raised by `ScreenRecorderV2` and `GoldfishScreenRecorder` reach
the test as `video_service.Error`.

## Recording an emulator

To record with the emulator's own recorder, add the emulator's console port to
its testbed entry. The port is the number in the serial: `emulator-5554` uses
port 5554.

```yaml
TestBeds:
  - Name: EmulatorTestBed
    Controllers:
      AndroidDevice:
        - serial: emulator-5554
          emulator_telnet_port: 5554
```

The quick start test then produces
`video,emulator-5554,<model>,<time>.webm`.

Without `emulator_telnet_port`, `VideoService` logs the warning below and
records with `ScreenRecorder` instead, or with `ScreenRecorderV2` if the
emulator image has no `screenrecord`.

```
Emulator does not support `adb emu screenrecord`; falling back to an alternate screen recorder.
```

`VideoService` checks the emulator once, when the service is created, by
starting and stopping a short test recording. Create only one `VideoService` per
emulator: creating a second one stops a recording that is already running on
that emulator.

## Recording audio

On a physical device, turn audio on in the configs of either service. With
`VideoService`:

```python
from mobly.controllers.android_device_lib.services import video_service

self.dut.services.register(
    'video',
    video_service.VideoService,
    video_service.Configs(enable_audio=True),
)
```

`VideoService` records audio only when it uses `ScreenRecorderV2`. On an
emulator that it records with another recorder (see "Recording an emulator"
above), `enable_audio` has no effect.

To also save the audio as a separate file, register `ScreenRecorderV2`
yourself. `save_audio_file` is an option of `screen_recorder_v2.Configs` only:

```python
from mobly.controllers.android_device_lib.services import screen_recorder_v2

configs = screen_recorder_v2.Configs(
    enable_audio=True,
    audio_source=screen_recorder_v2.AudioSourceType.OUTPUT,
    save_audio_file=True,
)
self.dut.services.register(
    'video', screen_recorder_v2.ScreenRecorderV2, configs)
```

-   `audio_source` selects what is recorded, in both config classes. The
    default, `AudioSourceType.OUTPUT`, is the sound the device plays; scrcpy's
    documentation says that this source also turns off playback on the device
    itself. `AudioSourceType.MIC` is the device's microphone, and was the
    default in 1.0.x. The members (`MIC`, `PLAYBACK`,
    `MIC_VOICE_COMMUNICATION`, `VOICE_CALL_DOWN_LINK`, `OUTPUT`) are scrcpy
    audio sources; see
    [scrcpy's audio documentation](https://github.com/Genymobile/scrcpy/blob/master/doc/audio.md)
    for what each one captures and which Android versions support audio.
-   With `enable_audio=True`, `save_audio_file=True` also saves the audio of
    each test as a separate WAV file,
    `only_audio,<serial>,<model>,<time>.wav`, next to the video.
-   scrcpy can capture audio only on devices with Android 11 or later, and the
    `PLAYBACK` source needs Android 13 or later. Recording audio from older
    devices has not been tested.
-   On Windows hosts audio is not recorded: the recorder logs a warning and
    continues without audio. Video recording on Windows hosts has not been
    tested.

## Using a recorder directly

Each recorder is a Mobly service of its own. Register one of them instead of
`VideoService` when you want to choose the recorder yourself.

```python
from mobly.controllers.android_device_lib.services import goldfish_screen_recorder
from mobly.controllers.android_device_lib.services import screen_recorder
from mobly.controllers.android_device_lib.services import screen_recorder_v2

# Either: the scrcpy recorder, at no more than 15 frames per second.
self.dut.services.register(
    'video',
    screen_recorder_v2.ScreenRecorderV2,
    screen_recorder_v2.Configs(max_fps=15),
)

# Or: the on-device recorder, with a 720x1280 video.
self.dut.services.register(
    'video',
    screen_recorder.ScreenRecorder,
    screen_recorder.Configs(video_size=(720, 1280)),
)

# Or: the emulator recorder, at 15 frames per second.
self.dut.services.register(
    'video',
    goldfish_screen_recorder.GoldfishScreenRecorder,
    goldfish_screen_recorder.GoldfishScreenRecorderConfig(fps=15),
)
```

`GoldfishScreenRecorder` needs `emulator_telnet_port` in the testbed entry (see
"Recording an emulator" above) and raises `GoldfishScreenRecorderError` without
it.

## Options

`video_service.Configs` passes each option to the recorders that support it.

| Option | Default | Used by | Meaning |
| :--- | :--- | :--- | :--- |
| `output_dir` | The device's Mobly log folder | All | Folder the recorder writes to while it records. `create_output_excerpts` moves each test's files from there to the test's output folder. |
| `max_fps` | 30 (scrcpy), 10 (emulator) | scrcpy, emulator | Maximum frames per second. |
| `max_video_size` | 1080 | scrcpy | Maximum size of the video's longer side, in pixels. A 1080x2400 screen is recorded as 486x1080. |
| `raise_when_no_frames` | `True` | scrcpy | Raise an error when a test's recording has no frames, for example because the screen was off. |
| `display_id` | `None` | scrcpy | The display to record on a device with several displays. |
| `capture_orientation` | `INITIAL_ORIENTATION` | scrcpy | A member of `screen_recorder_v2.CaptureOrientationType`. `INITIAL_ORIENTATION` uses the orientation the device has when recording starts. `ZERO_DEGREE`, `NINETY_DEGREE`, `ONE_EIGHTY_DEGREE` and `TWO_SEVENTY_DEGREE` lock the recording to that angle. |
| `video_codec` | `'vp9'` | scrcpy | `'vp9'` or `'av1'`. AV1 needs the `libaom-av1` encoder in `ffmpeg`. |
| `video_hw_accel` | `False` | scrcpy | Try a GPU encoder first. The recorder falls back to the software encoder when the host has none. |
| `restart_after_create_excerpts` | `True` | scrcpy | Keep recording after `create_output_excerpts`. With `False`, recording stops there, and the test calls the service's `start()` to record again. |
| `enable_audio` | `False` | scrcpy | Record audio as well. See "Recording audio" above. |
| `audio_source` | `OUTPUT` | scrcpy | A member of `screen_recorder_v2.AudioSourceType`: what to record when `enable_audio` is `True`. |
| `video_bit_rate` | 4,000,000 (on-device), 100,000 (emulator) | on-device, emulator | Bit rate in bits per second. The emulator recorder accepts 50,000 to 500,000 and uses its default for other values. |
| `video_size` | The device's default | on-device | `(width, height)` of the video. |
| `time_limit` | 1800 | emulator | Maximum length of one recording, in seconds. |

"scrcpy" is `ScreenRecorderV2`, "on-device" is `ScreenRecorder`, and "emulator"
is `GoldfishScreenRecorder`.

The recorders' own config classes take these options:

-   `screen_recorder_v2.Configs`: the scrcpy options above, plus
    `save_audio_file`.
-   `screen_recorder.Configs`: `output_dir`, `video_bit_rate` and `video_size`.
-   `goldfish_screen_recorder.GoldfishScreenRecorderConfig`: `output_dir`,
    `video_bit_rate`, `fps` and `time_limit`.

## Output files

| Recorder | Files per test | Format |
| :--- | :--- | :--- |
| `ScreenRecorderV2` | `video,<serial>,<model>,<time>.mp4`, and `only_audio,<serial>,<model>,<time>.wav` with `enable_audio=True` and `save_audio_file=True` | MP4 with VP9 video (AV1 with `video_codec='av1'`) and, when audio is enabled, Opus audio. The WAV file is 48 kHz stereo. |
| `ScreenRecorder` | One or more `video,<serial>,<model>,<time>.mp4` clips | MP4 as written by the device's `screenrecord`. The device ends a clip when `screenrecord` reaches its time limit, and the recorder starts the next clip. |
| `GoldfishScreenRecorder` | `video,<serial>,<model>,<time>.webm` | WebM as written by the emulator. |

## Upgrading from 1.0.x

In 1.0.x the package had one module, `screen_recorder`, and its `ScreenRecorder`
class was the scrcpy recorder. In 2.0.0 every module has the name it has in
Mobly's internal source, so the scrcpy recorder is now `screen_recorder_v2`, and
`screen_recorder` is the on-device recorder.

| | 1.0.x | 2.0.0 |
| :--- | :--- | :--- |
| scrcpy recorder | `screen_recorder.ScreenRecorder` | `screen_recorder_v2.ScreenRecorderV2` |
| On-device recorder | Not included | `screen_recorder.ScreenRecorder` |
| Recorder chosen for you | Not included | `video_service.VideoService` |
| Emulator recorder | Not included | `goldfish_screen_recorder.GoldfishScreenRecorder` |

To keep using the scrcpy recorder:

1.  Change the module and class names. `Configs`, `AudioSourceType`,
    `CaptureOrientationType` and `Error` moved to `screen_recorder_v2` as well.

    ```python
    # 1.0.x
    from mobly.controllers.android_device_lib.services import screen_recorder

    configs = screen_recorder.Configs(enable_audio=True)
    self.dut.services.register(
        'screen_recorder', screen_recorder.ScreenRecorder, configs=configs)

    # 2.0.0
    from mobly.controllers.android_device_lib.services import screen_recorder_v2

    configs = screen_recorder_v2.Configs(enable_audio=True)
    self.dut.services.register(
        'screen_recorder', screen_recorder_v2.ScreenRecorderV2, configs=configs)
    ```

2.  Remove `video_bit_rate` from `Configs(...)`. The scrcpy recorder no longer
    has this option.
3.  Install `ffmpeg` with the `libvpx-vp9` encoder, and `libopus` for audio (see
    "Requirements" above). OpenCV is no longer used.
4.  Expect VP9 video with Opus audio in the MP4 files instead of H.264 with AAC.
    Check that the tools you use to view or process the videos support VP9.
5.  If you record audio without setting `audio_source`, note that the default
    changed from `MIC` (the microphone) to `OUTPUT` (the sound the device
    plays). Pass `audio_source=screen_recorder_v2.AudioSourceType.MIC` to keep
    recording the microphone.

If you install 2.0.0 without changing your code:

-   Code that passes scrcpy options, such as
    `screen_recorder.Configs(enable_audio=True)`, fails with a `TypeError`.
    The on-device recorder's `Configs` only accepts `output_dir`,
    `video_bit_rate` and `video_size`.
-   Code that refers to `screen_recorder.AudioSourceType`,
    `screen_recorder.CaptureOrientationType` or `screen_recorder.Error` fails
    with an `AttributeError`.
-   Code that does neither keeps running, but records with the on-device
    recorder: no audio, and one or more clips per test.

To stay on the old version for now:

```shell
pip install "mobly-android-screen-recorder<2"
```

## Troubleshooting

-   `ffmpeg is not usable on this host (ffmpeg binary not found). Install ffmpeg with the needed encoders on PATH or set MOBLY_FFMPEG_BINARY.`

    Raised when `ScreenRecorderV2` or `VideoService` is registered. Install
    `ffmpeg`, or set `MOBLY_FFMPEG_BINARY`. If the message names missing
    encoders instead, your `ffmpeg` build lacks them (see "Requirements"
    above).

-   `No frame found in screenrecord service.`

    The scrcpy recorder received no frame during the test, usually because the
    screen was off. Wake the device before the test, or set
    `raise_when_no_frames=False` to get no video for such a test instead of an
    error.

-   `TypeError: Configs.__init__() got an unexpected keyword argument 'enable_audio'`

    The code was written for 1.0.x. See "Upgrading from 1.0.x" above.

-   `ImportError: cannot import name 'video_service' from 'mobly.controllers.android_device_lib.services'`,
    or
    `ModuleNotFoundError: No module named 'mobly.controllers.android_device_lib.services.video_service'`

    Mobly and this package are installed in different folders, so Python does
    not find the recorder modules. Install both into the same Python
    environment (see "Installation" above). The same error can name
    `screen_recorder_v2`, `screen_recorder` or `goldfish_screen_recorder`.

## Known limitations

-   `VideoService` records audio only when it uses `ScreenRecorderV2`, and it
    cannot save a separate audio file. Register `ScreenRecorderV2` for
    `save_audio_file`.
-   If another tool stops every scrcpy server on the device while
    `ScreenRecorderV2` records, the recorder's server stops too. The recorder
    normally reconnects by itself, and the video has a gap of a few seconds. If
    this happens while the recorder is starting, the start can fail with an
    error. Other scrcpy sessions on the device, such as scrcpy screen mirroring
    or a second `ScreenRecorderV2`, are not affected by the recorder.
-   Create only one `VideoService` per emulator (see "Recording an emulator"
    above).
-   With `save_audio_file=True`, the WAV file gets no silence for the time the
    recorder was stopped or reconnecting in the middle of a test, so it can be
    shorter than the video. The audio track inside the MP4 file is padded and
    stays aligned with the video.
-   `ScreenRecorder` depends on the `screenrecord` program of the device and
    does not report a failure: if no video can be produced, it raises no error
    and returns no files. In testing this happened on an Oppo and a OnePlus
    phone with Android 14 and on an Android Automotive head unit, where the
    device's own `screenrecord` fails, and on a phone with Android 7.0.
    `ScreenRecorderV2` and `VideoService` recorded on all of these devices;
    `VideoService` uses `ScreenRecorderV2` on physical devices.
-   `ScreenRecorder` writes video frames only when the screen changes, so the
    video of a screen that does not change can be much shorter than the time
    recorded.

## What the scrcpy recorder does on the device

`ScreenRecorderV2` pushes the bundled scrcpy server (version 4.0) to
`/data/local/tmp/mobly-scrcpy-server-<id>.jar`, where `<id>` is a random id of
that recorder, starts it over `adb` as its own scrcpy session, and reads the
screen and audio through a forwarded port. When the service stops, it stops
only its own server and removes its own file and port forward. The server keeps
the device awake while it runs.

## Contributing

Bug reports and feature requests are welcome in
[GitHub issues](https://github.com/google/mobly-android-screen-recorder/issues).

The Python sources and `pyproject.toml` in this repository are generated from
Google's internal repository, so pull requests that change them cannot be
merged directly. Please open an issue first. See
[docs/contributing.md](https://github.com/google/mobly-android-screen-recorder/blob/main/docs/contributing.md)
for the Contributor License Agreement.

## Disclaimer

This tool, owned by Google and its developers, provides screen recording functionality for Android devices within the context of Mobly testing. It is essential to use this tool responsibly and ethically.

**Privacy Warning:** Screen recording can capture sensitive information. **Always obtain explicit consent before recording anyone's screen.** Unauthorized screen recording may violate privacy laws and ethical guidelines. Neither Google nor the developers of this tool are responsible for any misuse or illegal activity conducted with this software.

Users of this tool are solely responsible for ensuring compliance with all applicable laws and regulations regarding privacy and data protection.

## Licensing

This project is licensed under the [Apache License 2.0](https://github.com/google/mobly-android-screen-recorder/blob/main/LICENSE).

This project uses [scrcpy](https://github.com/Genymobile/scrcpy), which is licensed under the Apache License 2.0. See the [NOTICE](https://github.com/google/mobly-android-screen-recorder/blob/main/NOTICE) file for details.
