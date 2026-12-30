# Audio Driver

`jumpstarter-driver-audio` defines two audio interfaces for a device under test
(DUT). Their names give the direction of the audio from the side of the DUT:

- **Input**: audio that goes into the device. The test sends audio to an input
  of the device, and the device hears it. A microphone, a line in and a digital
  audio input are inputs.
- **Output**: audio that comes out of the device. The test records audio from
  an output of the device. A speaker, a line out and an HDMI audio output are
  outputs.

The exporter configuration gives each input and output a name that says what
it is, for example `driver_mic`, `line_in` or `hdmi_out`.

All audio backends use the same calls. For example, a backend can connect to
the virtual sound card of an Android Cuttlefish device, to an iOS Simulator, or
to a QEMU machine that runs [ALSA][alsa] and [PulseAudio][pulseaudio]. A
backend can also use a sound card that is wired to a physical board. Each
backend changes the calls into the format of its device.

This package contains:

- The two interfaces and their data model.
- The clients and their command-line interface (CLI).
- `InputDriver` and `OutputDriver`, the base classes of backends.
- `MockInput` and `MockOutput`, backends without a device, for tests.

The backends for real targets are in the driver packages of those targets.

## Audio format

All audio is uncompressed [PCM][pcm]. An `AudioFormat` has four fields:

| Field | Description | Default |
| --- | --- | --- |
| `sample_rate` | Frames per second, in hertz. For example, `16000` or `48000` | |
| `channels` | Number of samples in one frame | `1` |
| `sample_format` | The encoding of one sample. Refer to [Sample formats](#sample-formats) | `s16le` |
| `layout` | The position of each channel. Refer to [Channel layouts](#channel-layouts) | none |

A frame contains one sample for each channel. The samples of a frame are
interleaved, and all samples are little-endian.

### Sample formats

| Name | Description |
| --- | --- |
| `u8` | Unsigned 8 bit |
| `s16le` | Signed 16 bit. Most speech systems use this format |
| `s24le` | Signed 24 bit, packed in three bytes |
| `s24_32le` | Signed 24 bit in the low three bytes of four bytes |
| `s32le` | Signed 32 bit |
| `f32le` | 32-bit floating point. Full scale is 1.0 |
| `alaw` | [G.711][g711] A-law, 8 bit. Telephone systems in Europe use it |
| `mulaw` | G.711 mu-law, 8 bit. Telephone systems in North America and Japan use it |

The names are the names that [FFmpeg][ffmpeg] uses.

### Channel layouts

A layout gives the position of each channel, in the sequence of the channels in
a frame. You can write a layout in three ways:

- A name: `mono`, `stereo`, `2.1`, `3.0`, `quad`, `5.0`, `5.1`, `5.1(side)`,
  `7.1`, `5.1.2`, `5.1.4`, `7.1.2` or `7.1.4`.
- Positions with `+` between them: `FL+FR+FC`.
- A list of positions: `[FL, FR, FC]`.

The positions are `FL`, `FR`, `FC`, `LFE`, `BL`, `BR`, `FLC`, `FRC`, `BC`,
`SL`, `SR`, `TC`, `TFL`, `TFC`, `TFR`, `TBL`, `TBC`, `TBR`, `LFE2`, `FLW`,
`FRW`, `TSL` and `TSR`. `F` is front, `B` is back, `S` is side, `T` is top and
`W` is wide. The names are the names of ALSA channel maps.

The named layouts have the channels in the sequence of [WAVE][wave] files. For
example, `5.1` is `FL+FR+FC+LFE+BL+BR`. Android, PulseAudio and PipeWire use the
same sequence.

A layout is optional. A format without a layout does not give the positions of
its channels, and a backend accepts it without a check. Do not use a layout for
channels that have no position, for example a microphone array. Channel
*n* is then microphone *n*.

If a format has a layout, and the backend knows the layouts of its device, the
backend refuses a layout that the device does not have. Thus, a test cannot
play the center channel through the wrong loudspeaker.

### Supported formats

Each backend reports the formats that it supports. Use `capabilities()` to read
them:

- `sample_rates`, `channels` and `sample_formats`: A format is supported if
  each of these three fields is in the related list.
- `layouts`: The layouts of the device, if the backend knows them.
- `default`: The format of the device.

A backend for a device with one fixed format reports one value in each list. A
backend for a device that converts audio, for example a sound server, reports
more values.

The lists are independent. Thus, a device can support each value of a format
and reject the combination. For example, a sound card can support eight
channels at 48 kHz but only two channels at 96 kHz. For such a device,
`supports()` returns `True` for eight channels at 96 kHz, and `closest()` can
select that format. Use `supports()` as a first check and `closest()` to
select a candidate. The device makes the final check when the stream opens. If
the device rejects the combination, `feeder`, `play`, `capture` and `record`
raise `ValueError` with the rate, the channel count and the sample format that
the device rejected.

### Conversion

The client converts audio that is not in a supported format:

- `play` and `play_file` convert a clip to the nearest format that the
  input accepts.
- `record` and `record_file` record in the nearest format that the output
  supplies. Then they convert the recording to the format that you requested.

The nearest format keeps each field that is supported. For a field that is not
supported, it uses the next larger value that is supported, or the largest
value. To refuse audio in a format that is not supported, use `convert=False`.

`AudioClip.convert(format)` does the conversion. You can also call it directly:

- **Sample rate**: A low-pass filter removes the frequencies that the new rate
  cannot contain. The result is accurate up to 0.44 of the lower sample rate.
  For example, a conversion between 16 kHz and 48 kHz is accurate up to 7 kHz.
- **One channel to many**: Each channel gets a copy. An `LFE` channel gets
  silence.
- **Many channels to one**: The result is the average of the channels. An
  `LFE` channel is not included if the source format has a layout. Without a
  layout, all channels are averaged.
- **Between two layouts**: Each channel moves to its position. A position that
  the source does not have gets silence.

A conversion fails if it removes a channel. For example, a conversion from
`5.1` to `stereo` fails, because there is more than one method to mix six
channels into two. Mix the channels before the test. A conversion between
different numbers of channels also fails if neither format has one channel and
a format has no layout.

The live streams, `feeder` and `capture`, do not convert audio. They refuse a
format that is not supported.

### Linux audio systems

A backend for a Linux device, or for a Linux host with a sound card, sends the
audio to [ALSA][alsa], [PulseAudio][pulseaudio] or PipeWire. The sample formats
of this package are the formats that those systems accept on a little-endian
computer:

| This package | ALSA | PulseAudio |
| --- | --- | --- |
| `u8` | `U8` | `u8` |
| `s16le` | `S16_LE` | `s16le` |
| `s24le` | `S24_3LE` | `s24le` |
| `s24_32le` | `S24_LE` | `s24-32le` |
| `s32le` | `S32_LE` | `s32le` |
| `f32le` | `FLOAT_LE` | `float32le` |
| `alaw` | `A_LAW` | `alaw` |
| `mulaw` | `MU_LAW` | `ulaw` |

```{caution}
The ALSA name `S24_LE` is not the packed format. It is 24 bits in four bytes,
and many sound cards use it. Use `s24_32le` for it. The packed format `s24le`
is `S24_3LE` in ALSA.
```

PipeWire accepts the same formats through its ALSA and PulseAudio interfaces.

These systems also accept formats that this package does not contain:
big-endian samples, signed 8-bit, 18-bit and 20-bit samples, 64-bit floating
point, ADPCM and GSM, DSD, and IEC 958 (S/PDIF) frames that contain compressed
audio such as AC-3. A backend for a device that needs one of them converts the
audio.

PulseAudio and PipeWire have channels without a position (`aux0`, `aux1`). Use
a format without a layout for those channels.

## Devices with more than one input or output

Each input and each output is a separate driver. Thus, a device can have
as many as it needs. Give each driver a name in the exporter configuration.

- A smart speaker can export `microphone` and `speaker`.
- A voice assistant in a vehicle can export `microphone-driver`,
  `microphone-passenger` and `speaker`.
- A surround-sound system can export one `speakers` output with the layout
  `5.1`, or one output for each loudspeaker.
- An audio interface can export `line_in`, `line_out` and `hdmi_out`.

Use one driver with more than one channel if the device records or plays the
channels together. Use separate drivers if the device uses them independently.

## Installation

```{code-block} console
:substitutions:
$ pip3 install --extra-index-url {{index_url}} jumpstarter-driver-audio
```

## Configuration

```yaml
export:
  audio:
    type: jumpstarter_driver_composite.driver.Composite
    children:
      microphone-driver:
        type: jumpstarter_driver_audio.driver.MockInput
        config:
          sample_rates: [16000, 48000]
          channels: [1]
      microphone-passenger:
        type: jumpstarter_driver_audio.driver.MockInput
        config:
          sample_rates: [16000, 48000]
          channels: [1]
      speaker:
        type: jumpstarter_driver_audio.driver.MockOutput
        config:
          sample_rates: [48000, 16000]
          channels: [2]
          frequency: 440
```

### `MockInput`

`MockInput` accepts audio and keeps it in memory.

| Option | Description | Default |
| --- | --- | --- |
| `sample_rates` | Accepted sample rates in hertz. The first is the default | `[48000, 44100, 16000, 8000]` |
| `channels` | Accepted channel counts. The first is the default | `[1, 2]` |
| `sample_formats` | Accepted sample formats. The first is the default | All formats, `s16le` first |
| `layouts` | Layouts of the device, for example `["5.1"]` | None: all layouts are accepted |
| `realtime` | Accept audio at the rate of a real device | `false` |
| `keep` | Seconds of the last feed to keep in memory | `60.0` |

### `MockOutput`

`MockOutput` plays a sine wave on all channels.

| Option | Description | Default |
| --- | --- | --- |
| `sample_rates`, `channels`, `sample_formats`, `layouts` | The same as for `MockInput` | |
| `frequency` | Frequency of the tone in hertz | `440.0` |
| `level` | Peak level of the tone in dBFS | `-6.0` |
| `realtime` | Send audio at the rate of a real device | `true` |

## Usage

### CLI

Use these commands in a `jmp shell`. The examples use the configuration above:

```console
$ j audio microphone-driver info                     # Show the supported formats
$ j audio microphone-driver play speech.wav          # Make the device hear a WAVE file
$ j audio microphone-driver tone 1000 --duration 2   # Make the device hear a 1 kHz tone
$ j audio microphone-driver stop                     # Stop the audio immediately
$ j audio speaker record out.wav --duration 5        # Record 5 seconds
$ j audio speaker record out.wav --rate 16000        # Record until you press Ctrl+C
```

The `play` and `record` commands can also use raw PCM, and `-` for standard
input or standard output. Thus, you can connect them to other tools:

```console
$ ffmpeg -i speech.mp3 -f s16le -ar 16000 -ac 1 - | j audio microphone-driver play --raw --rate 16000 -
$ j audio speaker record --raw --duration 5 - | ffmpeg -f s16le -ar 48000 -ac 2 -i - out.mp3
```

Use `--rate`, `--channels`, `--format` and `--layout` to select a format. The
default is the format of the device.

`play` and `record` convert a WAVE file that is not in a supported format.
Refer to [Conversion](#conversion). `play --no-convert` refuses such a file.
Raw PCM is not converted.

### Python

```python
from jumpstarter_driver_audio.common import AudioClip, AudioFormat

microphone = client.audio.children["microphone-driver"]
speaker = client.audio.speaker

# Make the device hear a file. The call returns when the device has heard all of it.
# If the input does not accept the format of the file, the file is converted.
microphone.play_file("hey_assistant.wav")

# Record the answer of the device.
answer = speaker.record(3.0)
answer.to_wav("answer.wav")
assert answer.rms_dbfs() > -40  # The device played something
```

To record while the device hears audio, open the capture first:

```python
speech = AudioFormat(sample_rate=16000)

with speaker.capture(speech) as capture:
    microphone.play(AudioClip.sine(speech, 1000, duration=1.0))
    heard = capture.record(1.5)

assert heard.tone_dbfs(1000) > -20  # The device played the tone back
```

To send audio that a program makes during the test, open a feed. The block
starts when the device is open. The block ends when the device has heard all
the audio:

```python
with microphone.feeder(speech) as feed:
    for chunk in text_to_speech("navigate home"):  # PCM in the format of the feed
        feed.write(chunk)
```

`write` returns when the audio is sent, not when the device has heard it. The
exporter accepts audio at the rate of the device, but the connection between
the client and the exporter also keeps audio, and that quantity has no limit in
seconds. Thus, a program that makes audio faster than real time can be some
seconds ahead of the device. If the audio must stay near real time, for example
in an interactive test, send it at the rate of a clock.

A recording counts audio, not time. If a device can stop giving audio while
the capture stays open, give a time limit. The limit starts when `record` is
called, and thus includes the time that the device uses to open. After the
limit, `record` closes the capture and raises `TimeoutError`:

```python
heard = speaker.record(5, timeout=10)
```

### Audio clips

An `AudioClip` contains PCM audio and its format. Use it to make, read, write
and measure audio:

| Method | Description |
| --- | --- |
| `AudioClip.from_wav(path)`, `clip.to_wav(path)` | Read and write WAVE files (PCM, 32-bit float and G.711) |
| `clip.convert(format)` | Change the sample rate, the sample format or the channels |
| `AudioClip.sine(format, frequency, duration=...)` | Make a sine wave |
| `AudioClip.silence(format, duration)` | Make silence |
| `clip.frames`, `clip.duration` | The length in frames and in seconds |
| `clip.samples(channel)` | The samples as numbers from -1 to 1 |
| `clip.rms_dbfs(channel)` | The RMS level |
| `clip.peak_dbfs(channel)` | The level of the largest sample |
| `clip.tone_dbfs(frequency, channel)` | The level of one frequency |

Levels are in dBFS (decibels relative to full scale). A sample with the value
1.0 is 0 dBFS. Silence is `-inf`. A sine wave with a peak of 0 dBFS has an RMS
level of -3 dBFS.

## Behavior

### Input

- The device hears silence when no feed is open.
- The exporter accepts audio at the rate that the device uses it, and keeps
  only a short buffer. Thus, a slow network does not change the timing of the
  audio that is already in the exporter.
- A feed starts only after the exporter opens the device. If the device is
  busy or fails to open, `feeder` and `play` raise an `AudioStreamError`
  before they send audio.
- When the client closes a feed, the exporter plays the remaining audio. Then
  `play` and `feeder` return.
- If a feed is open but the client sends nothing, the device hears silence
  until more audio arrives. This is not an error, and the feed stays open.
- `get_status().estimated_underruns` is an estimate of how many times the
  audio of the current feed, or of the last feed, ran out before more audio
  arrived. The exporter makes the estimate with its own clock when the next
  audio arrives, with a grace period of 20 ms. It does not know the buffer of
  the device. A count that is more than `0` shows that the test or the network
  was late. A count of `0` does not prove that the device heard no gap. A feed
  that sends nothing and then closes is not counted.
- A new feed replaces an open feed, but only after the exporter accepts the
  first line of the new feed. A feed that the exporter refuses does not
  interrupt the open feed. The new feed waits until the device is released by
  the replaced feed. The client of the replaced feed gets an
  `AudioStreamError` when it closes the feed.
- `stop` ends the open feed immediately. The remaining audio is not played.

### Errors

The input and the output raise the same exceptions:

- `ValueError`: The request is not valid, or the backend or the device does
  not support the format.
- `AudioStreamError`: The device did not open, the device failed, or the feed
  was stopped or replaced. Its `code` gives the cause: `device`, `stopped` or
  `replaced`.
- `TimeoutError`: A capture, a read or a recording with a `timeout` was not
  complete in time. A timeout ends the capture. After a `capture.read()` that
  timed out, each subsequent read returns `b""`. To get more audio, open a new
  capture.

### Output

- A capture starts when it opens. It does not contain audio that the device
  played earlier.
- A capture contains silence when the device plays nothing. Thus, the duration
  of a recording is the time that passed.
- Each open capture gets the audio. Captures do not have an effect on each
  other.
- If the device does not open, `capture` and `record` raise an
  `AudioStreamError`.
- If a capture ends before a recording is complete, `record` raises an
  `AudioStreamError`. The `record` command keeps the audio that it has, and
  exits with an error. This is also true for a recording without
  `--duration`, which only an interrupt (Ctrl+C) ends correctly.

## Stream format

`feed` and `capture` are byte streams. Other clients, for example a web page,
can use them directly.

The first line that the client sends is JSON, and ends with a newline:

```json
{"format": {"sample_rate": 16000, "channels": 1, "sample_format": "s16le"}}
```

A format can also contain a `layout`, as a list of positions:
`"layout": ["FL", "FR"]`.

**`feed` (input)**: The `format` is necessary. The exporter opens the device,
and then sends one line of JSON with the format of the feed:

```json
{"format": {"sample_rate": 16000, "channels": 1, "sample_format": "s16le", "layout": ["FC"]}}
```

A client waits for this line before it sends PCM. A frame can be divided
between two messages. When the client ends its side of the stream, the
exporter plays the remaining audio. Then the exporter sends a second line of
JSON and ends its side:

```json
{"frames": 16000}
```

If the exporter did not accept the stream or did not open the device, the
first line contains an `error` and a `code`, and the stream ends:

```json
{"error": "the input failed: the device is busy", "code": "device"}
```

If the feed did not complete, the second line contains the `error` and the
`code`.

The values of `code` are:

- `request`: The first line is not valid, or the format is not supported.
- `device`: The device did not open, or the device failed.
- `stopped`: `stop` ended the feed.
- `replaced`: A new feed replaced this feed.

**`capture` (output)**: The `format` is optional. If the client sends `{}`,
the exporter uses the default format. The exporter sends one line of JSON,
followed by PCM:

```json
{"format": {"sample_rate": 48000, "channels": 2, "sample_format": "s16le", "layout": ["FL", "FR"]}}
```

The line contains a `layout` if the client sent one, or if the device has one
layout for that number of channels.

If the exporter does not support the format or does not open the device, the
line contains an `error` and a `code`, and the stream ends. To stop the capture, the client ends its side of the stream.

## Write a backend

An input backend subclasses `InputDriver` and implements two methods:

1. `describe()`: Return the `AudioCapabilities` of the device. Include
   `layouts` if the positions of the channels are known.
2. `sink(format)`: An asynchronous context manager that opens the input of the
   device. It gives a function that accepts PCM. The function gets complete
   frames only. The function must return only when the device has space for
   more audio. The client is told that the feed is open when the context is
   entered. Thus, open the device before the `yield`.

   When a feed completes, the context exits normally. It must return when the
   device has heard all the audio. When a feed is stopped or replaced, the
   context is cancelled, and it must discard the audio in its buffer.

An output backend subclasses `OutputDriver` and implements two methods:

1. `describe()`: Return the `AudioCapabilities` of the device.
2. `source(format)`: An asynchronous context manager that opens the output of
   the device. It gives an asynchronous iterator of PCM. The iterator must give
   silence when the device plays nothing. The context is cancelled when the
   client closes the capture.

If the device rejects a combination of rate, channel count and sample format
that `describe()` reports, `sink` and `source` raise `ValueError` with the
rejected values in the message. The client then gets a `ValueError`. All other
exceptions tell the client that the device failed.

The base classes do the other work. They read the stream, refuse formats that
`describe()` does not report, replace an old feed with a new feed, and send the
answers to the client.

```python
from contextlib import asynccontextmanager
from dataclasses import dataclass

from jumpstarter_driver_audio.common import AudioCapabilities, AudioFormat
from jumpstarter_driver_audio.driver import InputDriver


@dataclass(kw_only=True)
class MyInput(InputDriver):
    device: str

    def describe(self) -> AudioCapabilities:
        return AudioCapabilities.only(AudioFormat(sample_rate=48000, channels=2))

    @asynccontextmanager
    async def sink(self, format: AudioFormat):
        async with open_device(self.device, format) as device:
            yield device.write
            await device.drain()
```

A backend that does not fit this model implements `InputInterface` or
`OutputInterface` directly. All methods of the interfaces are abstract.

## References

- [PCM][pcm]: the representation of all audio in these interfaces.
- [WAVE][wave]: the file format of `AudioClip`, and the sequence of channels.
- [FFmpeg][ffmpeg]: the names of the sample formats.
- [ALSA][alsa] and [PulseAudio][pulseaudio]: the audio systems of Linux, and the
  names of the channel positions.
- [ITU-T G.711][g711]: A-law and mu-law.
- [JSON Lines][jsonlines]: the format of the first line of each stream.

[pcm]: https://en.wikipedia.org/wiki/Pulse-code_modulation
[wave]: https://learn.microsoft.com/en-us/windows-hardware/drivers/audio/extensible-wave-format-descriptors
[alsa]: https://www.alsa-project.org/
[pulseaudio]: https://www.freedesktop.org/wiki/Software/PulseAudio/
[ffmpeg]: https://ffmpeg.org/ffmpeg-formats.html
[jsonlines]: https://jsonlines.org/
[g711]: https://www.itu.int/rec/T-REC-G.711

## API Reference

```{eval-rst}
.. autoclass:: jumpstarter_driver_audio.client.InputClient()
    :members:

.. autoclass:: jumpstarter_driver_audio.client.OutputClient()
    :members:

.. autoclass:: jumpstarter_driver_audio.client.InputFeed()
    :members: write

.. autoclass:: jumpstarter_driver_audio.client.OutputCapture()
    :members: read, record

.. autoclass:: jumpstarter_driver_audio.driver.InputInterface()
    :members:

.. autoclass:: jumpstarter_driver_audio.driver.OutputInterface()
    :members:

.. autoclass:: jumpstarter_driver_audio.driver.InputDriver()
    :members: describe, sink

.. autoclass:: jumpstarter_driver_audio.driver.OutputDriver()
    :members: describe, source

.. autoclass:: jumpstarter_driver_audio.driver.MockInput()

.. autoclass:: jumpstarter_driver_audio.driver.MockOutput()

.. autoclass:: jumpstarter_driver_audio.common.AudioFormat()
    :members:

.. autoclass:: jumpstarter_driver_audio.common.SampleFormat()
    :members:

.. autoclass:: jumpstarter_driver_audio.common.ChannelPosition()
    :members:

.. autoclass:: jumpstarter_driver_audio.common.AudioCapabilities()
    :members: only, supports, check, resolve, closest

.. autoclass:: jumpstarter_driver_audio.common.AudioClip()
    :members:

.. autoclass:: jumpstarter_driver_audio.common.AudioStreamError()

.. autoclass:: jumpstarter_driver_audio.common.StreamErrorCode()
    :members:
```
