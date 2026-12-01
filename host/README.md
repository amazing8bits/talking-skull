# Host software (Mac mini)

The conversation loop runs on an Apple Silicon Mac (an M4 Mac mini here).

| File | Purpose |
|---|---|
| `skull.py` | Main loop: radar presence → greeting → mic + VAD → Whisper (MLX, on-device) → Claude (streamed) → macOS `say` → speaker, with jaw sync sent to the ESP32 |
| `monitor.html` | The live behind-the-scenes page for the audience, served by `skull.py` (see [Live monitor](#live-monitor)) |
| `skull_british.py` | The same loop with a natural-pitch British voice in skull mode; it imports `skull.py`, so fixes apply to both |
| `setup.sh` | One-time setup: Homebrew Python, PortAudio, a `.venv`, and the Whisper model download |
| `start_skull.command` | Double-click or Login Item launcher; reads `.env` and restarts the skull if it crashes |
| `requirements.txt` | Python dependencies (also installed by `setup.sh`) |
| `.env.example` | Template for your API key, serial port and audio devices |

## Setup

```bash
bash setup.sh
cp .env.example .env        # add your ANTHROPIC_API_KEY, check the device names
source .venv/bin/activate
export ANTHROPIC_API_KEY=sk-ant-...
python skull.py --list-devices
python skull.py --text      # test Claude + voice + jaw without the mic
python skull.py --link serial --port /dev/cu.usbmodem1101 --in-device ReSpeaker --out-device ReSpeaker
```

To start at login, add `start_skull.command` under System Settings → General → Login Items. It reads the key and options from `.env`.

## Modes

Say it to the skull at any point in a conversation:

| Say | Mode | Persona | Voice | Eyes |
|---|---|---|---|---|
| "Switch to presenter mode" | `presenter` | Bob, a friendly teacher who explains what the skull is and how it was built | British (`PRESENTER_VOICES`) | Hazel, white sclera |
| "Switch to skull mode" | `skull` | The Halloween villain | Deep: Piper's Alan, deepened (`SKULL_VOICE`) | Glowing red pupils, black sclera |

"Presentation mode", "Halloween mode" and "go back to skull mode" work too. The command is handled on the Mac and never goes to Claude. The mode stays until it's switched again; to start in presenter mode (at a Maker Faire, say), add `--mode presenter` to `SKULL_ARGS` in `.env`.

Bob's facts come from `PRESENTER_PROMPT` in `skull.py`, a short overview of the hardware, software and how a conversation flows. It's sent with every question, so keep it short: the current one adds about 35 ms before the first word.

## Talking to the ESP32

The ESP32 firmware talks to the Mac over **USB serial** at 115200 baud with one plain-text message per line:

| Direction | Message | Meaning |
|---|---|---|
| ESP32 → Mac | `PRESENCE 1` / `PRESENCE 0` | Someone in range / nobody. Repeated every 2 s |
| Mac → ESP32 | `EYES 1` / `EYES 0` | Eyes on / off |
| Mac → ESP32 | `STATE IDLE\|LISTEN\|THINK\|SPEAK` | Changes how the eyes behave |
| Mac → ESP32 | `LOOK glow` / `LOOK hazel` | Switches the eye artwork (sent when the mode changes) |
| Mac → ESP32 | `JAW n` | 0 = closed … 255 = wide open, about 50 times a second |
| ESP32 → Mac | `TARGETS a:d …` | Angle (°) and distance (mm) of each person in the zone, about 5 times a second |
| ESP32 → Mac | `HEAD deg` | Where the head points now (same angles as `TARGETS`), sent after each `TARGETS` line, for the live monitor |
| ESP32 → Mac | `MOVING 1` / `MOVING 0` | The neck started / stopped turning. The servo is as loud as a voice to the mics, so they're ignored meanwhile |
| Mac → ESP32 | `FOCUS deg` / `FOCUS OFF` | Look at the person at that radar angle (whoever is talking) instead of the closest one. Held for 15 s, or until everyone leaves |
| Mac → ESP32 | `NECK deg` / `TRACK` | Hold the neck at an angle (used during calibration) / back to following people |

`skull.py` also has a `--link udp` mode, but the current firmware only uses USB serial.

## Live monitor

While it runs, `skull.py` serves a live view of what's going on inside the skull, for the people watching. Open **http://localhost:8765** in a browser on the Mac, put it on a TV or monitor next to the skull, and double-click (or press **F**) for full screen. It shows:

- **What it senses:** a top-down radar view with the people the radar sees (and their trails), a cyan wedge with sound waves for the direction a voice is coming from, the person it decided is talking, and a little skull that turns with the real head and opens its jaw with the real jaw.
- **Conversation:** what Whisper heard (and how long that took), and what the skull says, appearing word by word as it speaks, with how long Claude took to start answering.
- **The pipeline:** radar → mic array → Whisper → Claude → voice → servos, with the active stage lit up and live readings (mic level, jaw opening, where the head points).
- **Latency for each reply:** a stacked timeline under every answer: you talking, the pause that tells the skull you've finished (`END_SILENCE`), Whisper, Claude until the first words play, then the voice, headed by the gap from your last word to its first.
- **Today's numbers:** visitors greeted, conversations, the longest chat and the most-asked question, in a strip under the title and on an attract-mode slide.

![The live monitor while the skull answers a visitor](../docs/images/live-monitor.jpg)

*The live monitor during a visit: the radar view from above with the visitor and where the head is pointing; the conversation so far, with how long each step took; and each stage of the pipeline with its live readings.*

It's one self-contained file (`monitor.html`, no internet needed) fed by Server-Sent Events from `/events`. The view is drawn from the audience's side: the skull at the top, facing you. If people move the wrong way on screen, press **M** to mirror it (the browser remembers). To show it on another device (a tablet, or a TV with its own browser), start `skull.py` with `--monitor-lan`; the log prints the address to open. `--monitor-port 0` (or `MONITOR_PORT = 0`) turns it off. The head-direction line needs the current ESP32 firmware, which sends `HEAD`.

Made for a public booth:

- **Filtered for a crowd.** Bad words in what visitors say are replaced with `#@$%!` (the skull's own lines get the same mask, just in case), and Whisper's stock phrases made up from noise ("Thanks for watching!", "Subtitles by…", "[Music]") aren't shown at all. The word list (`BAD`) and phrases (`PHANTOMS`) are near the top of the page's script.
- **Attract mode.** After 30 s with nobody there (`ATTRACT_AFTER_S`), the page cycles through recent exchanges, a "How does a skull talk?" slide and a QR code to this repo. Anyone stepping into the radar zone brings the live view straight back. The QR code is an inline SVG for `https://github.com/amazing8bits/talking-skull`; regenerate it if the repo moves.
- **Today's numbers survive a restart.** The counts (no words) are kept in `monitor_stats.json` (git-ignored) and start over each day; the most-asked questions are only kept in memory.
- **Privacy line.** Always on screen: *the skull saves nothing you say, no recordings are kept, and your words go to Claude only to write the reply.* That's accurate: audio is only held in memory until Whisper transcribes it, nothing is written to disk, and the page only has the last few exchanges from `skull.py`'s memory (gone when it stops). The words themselves are sent to the Claude API, which is why the line doesn't promise more than the skull's side.

## Turning toward whoever is talking

With more than one visitor, the head turns to the one who is speaking. While the skull listens, `skull.py` times the tiny delays between the mic array's four mics (GCC-PHAT on speech frames only, 300–3500 Hz), works out which direction the voice comes from using the board's mic geometry, and matches that to the people the radar sees. The ESP32 then looks at that person (`FOCUS`). If the radar has lost them (it drops people who stand still for a while), the head turns toward the voice anyway. After each question the log says what it decided, e.g. `(who's talking: matched 6x, between two people 2x)`.

It needs three things:

1. **A 6-channel USB firmware on the mic array**, which adds the four individual mics to the USB audio (channels 3–6) next to the processed voice Whisper uses (channels 1–2). The **reSpeaker Flex XVF3800 (Linear-4)** used now ships with one (it shows up as `reSpeaker Flex XVF3800 L16K6Ch`). The round reSpeaker XVF3800 4-mic board needs flashing:
   ```bash
   brew install dfu-util
   # respeaker_xvf3800_usb_dfu_firmware_v2.1.1_16k6ch.bin from github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY (xmos_firmwares/usb)
   dfu-util -R -e -a 1 -D respeaker_xvf3800_usb_dfu_firmware_v2.1.1_16k6ch.bin
   ```
   At every start `skull.py` reads where the board's mics sit over USB (`setup_mic_array()`), so either board works. On the round board it also switches channels 3–6 to the amplified mics: that firmware sends them before the mic gain, too quiet to time (the array forgets it when unpowered). The Flex's raw mics are loud enough as they are.
2. **The array in open air**, on the body rather than the turning head. Inside the plastic ribcage, echoes off the ribs scrambled the timing. Mount the **linear** array with its row of mics running **left to right** across the skull (flat or standing on edge, either works). Four mics in a line can't tell front from back, so the skull assumes voices come from the front; pointed at the audience end-on, it couldn't tell left from right.
3. **A one-time calibration**, redone whenever the array is moved or turned:
   ```bash
   python skull.py --calibrate-doa --port /dev/cu.usbmodem1101
   ```
   Alone in front of the skull, walk slowly from one side to the other and back a couple of times, about 1.5 m out, talking the whole time. The head holds still meanwhile. It fits how the array is turned (and how far the radar lags behind someone walking, about 2 s), checks itself by fitting one half of the walk and testing on the other, and saves `doa_calibration.json` only if it's typically within 15°. The recording is kept in `doa_calibration_raw.wav` / `.json` (git-ignored).

`DOA_GATE_DEG` (how close the voice must be to a person) and `DOA_MARGIN_DEG` (how much closer than anyone else) set how sure it has to be; `SPEAKER_TRACKING = False` turns it off.

## Tuning

The settings at the top of `skull.py` cover the voice (`SKULL_VOICE`, the `KOKORO_*` and `PIPER_*` settings, and `CLARITY`, which cleans the skull voice up for the small speaker), listening (`END_SILENCE`, `SPEECH_OVER_NOISE`), and jaw sync (`JAW_LEAD_MS`, `JAW_SYLLABLE_DB`, `JAW_MIN_OPEN`). The skull's personality is in `SYSTEM_PROMPT`, and Bob's in `PRESENTER_PROMPT` with his voice in `PRESENTER_VOICES`, `PRESENTER_RATE` and `PRESENTER_PITCH`.

**The skull's voice** is one of three, all running on the Mac with no internet, picked with `SKULL_VOICE` or per run with `--skull-voice` (for example `SKULL_ARGS="... --skull-voice onyx"` in `.env`):

| `--skull-voice` | Voice | |
|---|---|---|
| `onyx` | [Kokoro](https://github.com/thewh1teagle/kokoro-onnx)'s deepest voice, American | Slowed (`KOKORO_SPEED = 0.9`) and deepened (`KOKORO_PITCH_DROP = 0.82`) to the old Ralph voice's depth, but much easier to understand. About 0.2–1 s to voice a sentence |
| `alan` (default) | [Piper](https://github.com/OHF-Voice/piper1-gpl)'s Alan, British | Slowed and deepened the same way (`PIPER_*`). About 0.1 s a sentence, so the skull starts answering sooner |
| `ralph` | The macOS voice `SAY_VOICE` | The original: deepest, hardest to understand (`SAY_RATE`, `PITCH_DROP`) |

`setup.sh` installs both engines and downloads the voices (about 350 MB and 60 MB) into `models/` (git-ignored). The next sentence is always prepared while one plays. Laughs aren't dictionary words, so the neural voices would mangle them ("Mwahaha" came out "em-wa-ha-huh"); `skull.py` gives them exact sounds instead, a rolling "mwaaah-haa-haa" for Ha, Haha, Mwahaha, Muahaha and Bwahaha of any length. Piper's macOS release can't find its own pronunciation data, so `skull.py` phonemizes Alan's text with the espeak-ng that comes with Kokoro. If the chosen voice can't load, the skull falls back to Ralph. The jaw's syllable finder is tuned per voice in `SKULL_VOICES` (`jaw_band`, `jaw_floor_db`): the neural voices' crisp consonants and Alan's breathy word endings made the jaw flap on extra "syllables" (Alan opened it 120 times for 94 syllables) until it listened only to vowel frequencies and ignored quiet bumps. Bob uses the macOS voices (better ones: System Settings → Accessibility → Spoken Content or Live Speech → Voice → Manage Voices).
