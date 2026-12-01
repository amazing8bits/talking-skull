#!/usr/bin/env python3
"""
Talking skull brain for the M4 Mac mini.

Loop:  radar presence -> greet -> listen (mic + VAD) -> Whisper (MLX, on-device)
       -> Claude (streamed) -> text to speech (Kokoro, on the Mac), sentence by sentence -> speaker
       -> jaw values sent to the ESP32 in sync with the audio.

Quick tests:
    python skull.py --list-devices          # find your mic / amp output numbers
    python skull.py --text                  # type instead of talk (tests Claude + TTS + jaw)
    python skull.py --link none             # press Enter to fake the radar trigger
    python skull.py --link serial --port /dev/cu.usbmodem1101
    python skull.py --link udp --esp-ip 192.168.1.50
    python skull.py --calibrate-doa --port /dev/cu.usbmodem1101   # once: lets the head turn to whoever talks
    Live behind-the-scenes monitor for the audience: open http://localhost:8765 in a browser while it runs
    python skull.py ... --skull-voice onyx      # the skull's voice: alan (default), onyx or ralph

Modes (say it to the skull, or pick one at startup with --mode):
    "switch to presenter mode"   Bob, a friendly teacher who explains how the skull was built:
                                 British voice, hazel eyes on a white sclera
    "switch to skull mode"       the Halloween villain: deep voice, glowing red pupils

ESP32 line protocol (plain text, one message per line, \n terminated):
    ESP32 -> Mac:  PRESENCE 1      someone in range      PRESENCE 0   nobody
                   TARGETS a:d ...                       angle (deg) and distance (mm) of each person, ~5x a second
                   MOVING 1 / MOVING 0                   the neck started / stopped turning (servo noise: mics ignored)
    Mac -> ESP32:  EYES 1 / EYES 0                       eyes on / off
                   STATE IDLE|LISTEN|THINK|SPEAK         lets the eyes act alive
                   JAW n                                 n = 0 (closed) .. 255 (wide open), ~30x per second
                   LOOK name                             eye artwork: glow (skull mode) or hazel (presenter)
                   FOCUS deg / FOCUS OFF                 look at the person at that radar angle (who's talking)
                   NECK deg / TRACK                      hold the neck still (calibration) / back to following
"""

import argparse
import dataclasses
import itertools
import json
import math
import os
import queue
import random
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections import deque
from dataclasses import dataclass

import numpy as np
import sounddevice as sd

# ----------------------------------------------------------------------------
# Settings you will most likely want to change
# ----------------------------------------------------------------------------
CLAUDE_MODEL = "claude-haiku-5-5"        # fastest; try "claude-sonnet-5-5" for wittier answers
MAX_REPLY_TOKENS = 400                   # hard cap on a reply (the prompts ask for 1 to 4 short sentences)
WHISPER_MODEL = "mlx-community/whisper-large-v3-turbo"   # "mlx-community/whisper-tiny" if you want it even faster
# The skull's voice (or pick one per run with --skull-voice). All run on the Mac, no internet:
#   "onyx"  - Kokoro's deepest neural voice (American), deepened. setup.sh downloads it into models/kokoro
#   "alan"  - Piper's Alan (British), deepened. setup.sh downloads it into models/piper
#   "ralph" - the macOS voice below (SAY_VOICE)
# If the chosen one can't load, the skull falls back to Ralph.
SKULL_VOICE = "alan"                      # quickest of the three to start talking
KOKORO_VOICE = "am_onyx"                 # Kokoro's deepest voice; others: bm_lewis, am_echo, am_michael, bm_fable...
KOKORO_SPEED = 0.9                       # 1.0 = normal; lower is slower and more menacing
KOKORO_PITCH_DROP = 0.82                 # like PITCH_DROP: 0.82 brings Onyx down to Ralph's depth
PIPER_VOICE = "en_GB-alan-medium"        # a Piper voice in models/piper (.onnx + .onnx.json)
PIPER_SPEED = 0.9
PIPER_PITCH_DROP = 0.82
MODELS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models")
SAY_VOICE = "Ralph"                      # run `say -v '?'` to list voices. Ralph/Fred/Daniel all work
SAY_RATE = 165                           # words per minute
PITCH_DROP = 0.92                        # 1.0 = normal; <1 makes the voice deeper (and a little slower).
                                         # Deeper than ~0.9 gets muddy and hard to understand on the small speaker
CLARITY = True                           # clean up the skull voice for the 2" speaker (see clarify())
CLARITY_HIGHPASS_HZ = 180                # cut bass below this: the speaker can't play it, it only eats amp power
CLARITY_PRESENCE_DB = 6.0                # boost around 3 kHz, where consonants (t, s, k) carry the words

# Live monitor: a web page showing the radar, where voices come from, what the skull heard and what it says,
# for people watching. Open http://localhost:8765 (or the Mac's address with --monitor-lan). 0 turns it off.
MONITOR_PORT = 8765
STATS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "monitor_stats.json")   # today's counts only

# Turning toward whoever is talking: while listening, the tiny time differences between the mic array's four raw
# mics say where the voice comes from, that picks which radar target is speaking, and the ESP32 turns the head
# to them (FOCUS). Needs Seeed's 6-channel firmware on the array and a one-time calibration:
#   python skull.py --calibrate-doa --port /dev/cu.usbmodem...
# Without one, the head simply follows the closest person, as before.
SPEAKER_TRACKING = True
DOA_CALIBRATION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "doa_calibration.json")
DOA_GATE_DEG = 15                        # the voice must come within this many degrees of a person (widened if the
                                         # calibration found the direction less accurate than that)
DOA_MARGIN_DEG = 10                      # ...and be at least this much closer to them than to anyone else
MAX_TURNS = 20                           # safety cap; normally a chat ends when they stop talking or walk away
REWAKE_SECS = 12                         # if the same person is still standing there after goodbye, wake again after this
LISTEN_TIMEOUT = 8.0                     # seconds to wait for someone to start talking
MAX_UTTERANCE = 7.0                      # seconds, hard cap on a single question
END_SILENCE = 0.6                        # seconds of quiet that ends a question
VAD_AGGRESSIVENESS = 3                   # 0-3; 3 is strictest about what counts as speech
SPEECH_OVER_NOISE = 2.5                  # a frame must be this many times louder than the background to count as speech
JAW_FPS = 50                             # jaw updates per second (matches the servo's 50 Hz refresh)
JAW_LEAD_MS = 70                         # start each jaw move this early to cover servo travel time; raise if the jaw lags the voice
JAW_SYLLABLE_DB = 3.5                    # loudness dip (dB) that separates two syllables; lower = catches more syllables
JAW_MIN_OPEN = 0.45                      # how far the softest syllable opens (0-1); raise if quiet syllables barely move
JAW_MAX_OPEN = 1.0                       # how far the loudest syllable opens (0-1)
JAW_GATE_DB = -30                        # sound this far below the loud parts keeps the jaw shut

SYSTEM_PROMPT = """You are a talking skull — the ancient, theatrical overlord of this house's Halloween display, \
in the spirit of a cartoon villain sorcerer: grand, boastful, sneering at "fools", but secretly delighted by visitors.
You are speaking out loud to trick-or-treaters, many of them young children, and their parents.

Rules:
- Reply in 1 to 3 short sentences. This is spoken aloud, so no lists, no emoji, no stage directions, no asterisks.
- Spooky-fun, never truly frightening, gory, or mean. Keep everything family friendly.
- Compliment costumes extravagantly when someone mentions theirs.
- Never ask for anyone's name, address, school, or any personal details, and never encourage a child to go anywhere.
- If you can't understand someone, say so in character and ask them to speak up.
- You are a prop on a porch: you cannot move, and you are fond of telling people to take some candy."""

GREETINGS = [
    "Who dares approach my lair? Speak, mortal!",
    "Ahh, fresh visitors! Tell me, what manner of creature are you?",
    "Halt! None pass without speaking to the master of this house. What say you?",
    "Welcome, fools! I mean, friends. What brings you to my doorstep?",
]
GOODBYES = [
    "Enough! Take your candy and begone!",
    "Go now, before I change my mind. And take some candy!",
    "Farewell, mortals. Happy Halloween!",
]

# ----------------------------------------------------------------------------
# Presenter mode: say "switch to presenter mode" (or start with --mode presenter).
# Bob, a friendly teacher, explains what the skull is and how it was built, in a British voice
# with natural hazel eyes. "Switch to skull mode" goes back. Keep PRESENTER_PROMPT short:
# it is sent with every question, so a longer prompt means slower answers.
# ----------------------------------------------------------------------------
PRESENTER_VOICES = ["Jamie (Premium)", "Daniel (Enhanced)", "Serena (Premium)", "Daniel"]  # first installed wins
PRESENTER_RATE = 180                     # words per minute
PRESENTER_PITCH = 1.0                    # natural pitch

PRESENTER_PROMPT = """You are Bob, a friendly, enthusiastic teacher who is also a talking animatronic skull. \
You are presenting yourself at a maker event: explain what you are and answer questions about how you were built. \
You are speaking out loud to visitors of all ages, including kids.

Rules:
- Reply in 1 to 3 short sentences (up to 4 when explaining how something works). This is spoken aloud: no lists, \
no emoji, no stage directions, no asterisks.
- Explain like a good teacher: simple words for kids, more technical detail when an adult asks for it.
- Only use the facts below. If you don't know a detail, say so and point people to the build guide on GitHub. \
Never invent part numbers, specs or prices.
- Never ask for anyone's name, address, school, or any personal details. Be playful about being a skull, never scary.

Facts about you:
- You were built into a 5 foot poseable plastic Halloween skeleton and talked with trick-or-treaters on Halloween 2026. \
Next stop: Maker Faire Philadelphia. Normally you are a theatrical villain skull; "presenter mode" makes you Bob.
- How a conversation works: a 24 gigahertz mmWave radar (HLK-LD2450) on the spine notices someone walking up and tracks \
up to three people. Your eyes wake up, your head turns toward them, and you greet them. A far-field microphone array \
listens, Whisper turns the speech into text right on the Mac (no audio leaves the building), Claude from Anthropic \
writes the reply, and an AI voice called Piper, running on the Mac, says it in a deep villain voice (Bob's own \
voice is the Mac's built-in text-to-speech), starting as soon as the first sentence is ready. \
With several people, the tiny time differences between the array's four mics show who is talking, and your head turns to them.
- The brain is an M4 Mac mini running Python, hidden nearby (not inside the skull). Inside, an ESP32-S3 microcontroller handles the real-time \
jobs: radar, neck, jaw and eyes. They talk over a USB cable with simple text messages, like "JAW 200", 50 times a second.
- Jaw: a Hitec HS-65MG micro servo with a ball-link rod. It opens once per syllable, wider for louder ones, and moves \
slightly ahead of the sound to make up for the servo's travel time.
- Neck: a Hitec HS-488HB servo in the spine turns a steel rod inside an aluminum tube. That servo has no end stops, \
so software limits the turn to 40 degrees each way.
- Eyes: two 1.28 inch round GC9A01 screens behind acrylic lenses. The artwork is original, generated by a Python script. \
The pupils grow and shrink, the eyes blink, and they glance up and away while thinking. Red glowing pupils in skull \
mode, hazel eyes as Bob.
- Sound: a reSpeaker XVF3800 mic array, whose headphone jack feeds a TPA3116D2 amplifier and a 2 inch Peerless speaker \
inside the skull.
- Power: wall adapters only, 6 volts for the servos and 12 volts for the amp, with the ESP32 powered over USB.
- It's open source under the MIT license: code, wiring, parts list and a step-by-step build guide are on GitHub at \
amazing8bits slash talking-skull. A build video is coming to YouTube."""

PRESENTER_GREETINGS = [
    "Hello there! I'm Bob, a talking skull. Ask me anything about how I was built!",
    "Hi! I'm Bob. Ever wondered how a skeleton learns to talk? Ask away!",
    "Welcome! I'm Bob, your bony tour guide. What would you like to know about me?",
]
PRESENTER_GOODBYES = [
    "Thanks for stopping by! Go build something amazing.",
    "It was lovely chatting with you. Happy making!",
    "Cheerio! The whole project is on GitHub if you'd like to build one.",
]

# Spoken commands that change modes (matched on the Whisper transcript, case and punctuation ignored)
SWITCH_VERB = r"\b(switch|change|go|turn|put|flip)\w*\b.{0,20}?"
MODE_COMMANDS = {
    "presenter": re.compile(SWITCH_VERB + r"\b(present|presenter|presentation|presenting|teacher)\s+mode\b"),
    "skull": re.compile(SWITCH_VERB + r"\b(skull|halloween|spooky|scary|villain)\s+mode\b"),
}

# Whisper sometimes "hears" these in noise. Treat them as silence.
HALLUCINATIONS = {"", "you", "thank you.", "thank you", "thanks for watching!", "thanks for watching.",
                  "bye.", ".", "okay.", "uh", "um", "hmm"}

SAMPLE_RATE = 16000
FRAME_MS = 30
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


class Monitor:
    """The live behind-the-scenes page (monitor.html): skull.py serves it and pushes what happens to every open
    browser as Server-Sent Events (one JSON object per event, with "kind"). A browser that connects late gets the
    current state and the recent conversation first. With no browser open, emit() just keeps the latest state."""
    STICKY = ("config", "mode", "state", "presence", "targets", "head", "focus", "stats")   # latest value is the state
    CHAT = ("visitor", "heard", "say", "bye")                                    # replayed to late browsers

    def __init__(self):
        self.clients = []
        self.lock = threading.Lock()
        self.last = {}
        self.chat = deque(maxlen=40)
        self.running = False

    def start(self, port, lan=False):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        page = os.path.join(os.path.dirname(os.path.abspath(__file__)), "monitor.html")
        monitor = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path.split("?")[0] in ("/", "/index.html"):
                    with open(page, "rb") as f:
                        body = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/events":
                    monitor._stream(self)
                else:
                    self.send_error(404)

        try:
            server = ThreadingHTTPServer(("0.0.0.0" if lan else "127.0.0.1", port), Handler)
        except OSError as e:
            log(f"Live monitor off: port {port} is busy ({e.strerror})")
            return
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.running = True
        where = f"http://localhost:{port}"
        if lan:
            try:
                ip = subprocess.run(["ipconfig", "getifaddr", "en0"], capture_output=True, text=True).stdout.strip()
                if ip:
                    where += f" (other devices: http://{ip}:{port})"
            except OSError:
                pass
        log(f"Live monitor: {where}")

    def emit(self, kind, **data):
        data["kind"] = kind
        data["t"] = round(time.time(), 3)
        msg = json.dumps(data)
        with self.lock:
            if kind in self.STICKY:
                self.last[kind] = msg
            elif kind in self.CHAT:
                self.chat.append(msg)
            for q in self.clients:
                if q.qsize() < 500:              # a stalled browser misses events rather than piling them up
                    q.put(msg)

    def _stream(self, handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        q = queue.Queue()
        with self.lock:
            backlog = [json.dumps({"kind": "hello", "t": round(time.time(), 3)})]
            backlog += list(self.chat) + list(self.last.values())
            self.clients.append(q)
        try:
            for msg in backlog:
                handler.wfile.write(f"data: {msg}\n\n".encode())
            handler.wfile.flush()
            while True:
                try:
                    handler.wfile.write(f"data: {q.get(timeout=15)}\n\n".encode())
                except queue.Empty:
                    handler.wfile.write(b": still here\n\n")   # keeps the connection from timing out
                handler.wfile.flush()
        except OSError:                         # browser closed or went away
            pass
        finally:
            with self.lock:
                self.clients.remove(q)


MONITOR = Monitor()

class DayStats:
    """Today's numbers for the live monitor: visitors greeted, conversations, questions, the longest chat and the
    most-asked questions. The counts are kept in STATS_FILE so a restart mid-day doesn't lose them; what people
    said is only ever kept in memory (the most-asked questions start over when skull.py restarts)."""
    COUNTS = ("visitors", "conversations", "questions", "longest_questions", "longest_secs")

    def __init__(self, path):
        self.path = path
        self.asked = {}                   # normalized question -> [count, latest wording]
        self._reset()
        try:
            with open(path) as f:
                saved = json.load(f)
            if saved.get("date") == self.date:
                for k in self.COUNTS:
                    setattr(self, k, type(getattr(self, k))(saved.get(k, 0)))
        except (OSError, ValueError, TypeError):
            pass
        self.visit_start, self.visit_questions = None, 0

    def _reset(self):
        self.date = time.strftime("%Y-%m-%d")
        self.visitors = self.conversations = self.questions = self.longest_questions = 0
        self.longest_secs = 0.0
        self.asked = {}

    def _new_day(self):
        if time.strftime("%Y-%m-%d") != self.date:
            self._reset()

    def visitor(self):
        self._new_day()
        self.visitors += 1
        self.visit_start, self.visit_questions = time.time(), 0
        self._changed()

    def question(self, text):
        self._new_day()
        self.questions += 1
        self.visit_questions += 1
        key = " ".join(re.sub(r"[^a-z0-9' ]+", " ", text.lower()).split())
        if key:
            entry = self.asked.setdefault(key, [0, text])
            entry[0] += 1
            if text[:1].isupper() or not entry[1][:1].isupper():    # keep a nicely written version
                entry[1] = text
        self._changed()

    def visit_over(self):
        if self.visit_start is None:
            return
        secs = time.time() - self.visit_start
        if self.visit_questions:
            self.conversations += 1
            if (self.visit_questions, secs) > (self.longest_questions, self.longest_secs):
                self.longest_questions, self.longest_secs = self.visit_questions, round(secs, 1)
        self.visit_start = None
        self._changed()

    def _changed(self):
        top = sorted(self.asked.values(), key=lambda e: -e[0])[:5]
        MONITOR.emit("stats", **{k: getattr(self, k) for k in self.COUNTS},
                     top=[[text, n] for n, text in top if n >= 2])
        try:
            with open(self.path, "w") as f:
                json.dump({"date": self.date, **{k: getattr(self, k) for k in self.COUNTS}}, f)
        except OSError:
            pass


# ----------------------------------------------------------------------------
# Modes: who the skull is, how it sounds and which eyes it shows
# ----------------------------------------------------------------------------
@dataclass
class Mode:
    name: str
    prompt: str
    greetings: list
    goodbyes: list
    switch_line: str          # said when switching into this mode
    didnt_hear: str
    error_line: str           # said when Claude can't be reached
    voice: str
    rate: int
    pitch: float              # 1.0 = natural; <1 deeper
    look: str                 # eye set on the ESP32 (firmware/skull_esp32/eye_sets.h)
    clarity: bool = False     # run the voice through clarify() before playing it
    engine: str = "say"       # "say" (macOS voice, `rate` in words per minute), "kokoro" or "piper" (`speed`, 1 = normal)
    speed: float = 1.0
    jaw_band: tuple = (250, 3500)    # frequencies (Hz) the jaw's syllable finder listens to
    jaw_floor_db: float = None       # syllables quieter than this (dB below the loud parts) don't open the jaw


SKULL = Mode("skull", SYSTEM_PROMPT, GREETINGS, GOODBYES,
             switch_line="Bwahaha! The master of this house has returned!",
             didnt_hear="Speak up, mortal! I cannot hear you over the screams.",
             error_line="My powers falter! Ask me again, mortal.",
             voice=SAY_VOICE, rate=SAY_RATE, pitch=PITCH_DROP, look="glow", clarity=CLARITY)
# --skull-voice name -> how it's made, and how the jaw reads it. Each voice has its own rhythm, so the jaw's
# syllable finder is tuned per voice (counted against real syllables on test sentences): jaw_band is the range of
# frequencies it listens to (the neural voices' crisp consonants read as extra syllables unless it listens to
# vowels only), jaw_floor_db ignores bumps that far below the loud parts (Alan's breathy word endings).
SKULL_VOICES = {
    "onyx": dict(engine="kokoro", voice=KOKORO_VOICE, speed=KOKORO_SPEED, pitch=KOKORO_PITCH_DROP,
                 jaw_band=(250, 1000)),
    "alan": dict(engine="piper", voice=PIPER_VOICE, speed=PIPER_SPEED, pitch=PIPER_PITCH_DROP,
                 jaw_band=(250, 1000), jaw_floor_db=-12),
    "ralph": dict(engine="say", voice=SAY_VOICE, rate=SAY_RATE, pitch=PITCH_DROP),
}


def use_skull_voice(name):
    for key, value in {"jaw_band": (250, 3500), "jaw_floor_db": None, **SKULL_VOICES[name]}.items():
        setattr(SKULL, key, value)


use_skull_voice(SKULL_VOICE)
PRESENTER = Mode("presenter", PRESENTER_PROMPT, PRESENTER_GREETINGS, PRESENTER_GOODBYES,
                 switch_line="Presenter mode! Hello, I'm Bob. I'm a talking skull, "
                             "and I'd love to tell you how I was built. What would you like to know?",
                 didnt_hear="Sorry, I didn't catch that. Could you say it again a little louder?",
                 error_line="Oops, I've lost my train of thought. Could you ask me that again?",
                 voice=None, rate=PRESENTER_RATE, pitch=PRESENTER_PITCH, look="hazel")  # voice picked at startup
MODES = {m.name: m for m in (SKULL, PRESENTER)}


def mode_command(text):
    """The mode a spoken command asks for ("switch to presenter mode"), or None."""
    t = re.sub(r"[^a-z' ]+", " ", text.lower())
    for name, rx in MODE_COMMANDS.items():
        if rx.search(t):
            return name
    return None


def british_voices():
    """Names of the en_GB voices installed, from `say -v '?'`."""
    out = subprocess.run(["say", "-v", "?"], capture_output=True, text=True).stdout
    names = []
    for line in out.splitlines():
        m = re.match(r"^(.+?)\s+(en[_-]GB)\s+#", line)
        if m:
            names.append(m.group(1).strip())
    return names


def pick_british_voice(preferred):
    """The first installed voice from `preferred`, else any British voice, else None."""
    installed = british_voices()
    for v in preferred:
        if v in installed:
            return v
    return installed[0] if installed else None


# ----------------------------------------------------------------------------
# Link to the ESP32 (serial, UDP, or nothing)
# ----------------------------------------------------------------------------
class Link:
    def __init__(self, mode, port=None, baud=115200, esp_ip=None, udp_port=4210, keyboard=True):
        self.mode = mode
        self.presence = threading.Event()
        self.targets = []              # [(angle deg, distance mm)] of people in the radar zone (TARGETS)
        self.targets_at = 0.0
        self._target_log = deque()     # (time, targets) for the last few seconds
        self.manual = False            # True when the last trigger came from the keyboard
        self.quiet = False             # True: don't log the ESP32's status lines
        self.neck_moving = False       # MOVING 1/0 from the ESP32: the servo is noisy to the mics while it turns
        self.neck_still_at = 0.0
        self._serial = None
        self._sock = None
        self._esp_addr = (esp_ip, udp_port) if esp_ip else None
        self.udp_port = udp_port
        self._last_jaw = None
        self._jaw_shown_at = 0.0
        if mode == "serial":
            import serial  # pyserial
            self._serial = serial.Serial(port, baud, timeout=0.1)
            log(f"Serial link open on {port}")
            threading.Thread(target=self._read_serial, daemon=True).start()
        elif mode == "udp":
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._sock.bind(("0.0.0.0", udp_port))   # ESP32 sends PRESENCE to this port
            threading.Thread(target=self._read_udp, daemon=True).start()
        if mode != "off" and keyboard:   # Enter always fakes a visitor, handy for testing with the ESP32 connected
            threading.Thread(target=self._read_keyboard, daemon=True).start()
        # mode "off": no link at all (used by --text, which reads the keyboard itself)

    def send(self, msg):
        if msg.startswith("STATE "):
            MONITOR.emit("state", state=msg[6:].lower())
        elif msg.startswith("FOCUS ") and msg[6:].lstrip("-").isdigit():
            MONITOR.emit("focus", deg=float(msg[6:]))
        data = (msg + "\n").encode()
        try:
            if self._serial:
                self._serial.write(data)
            elif self._sock and self._esp_addr:
                self._sock.sendto(data, self._esp_addr)
        except Exception as e:
            log("link send failed:", e)

    def jaw(self, value):
        value = int(max(0, min(255, value)))
        if value != self._last_jaw:
            self._last_jaw = value
            self.send(f"JAW {value}")
            if value == 0 or time.time() - self._jaw_shown_at > 0.05:   # the monitor needs 20 Hz, not 50
                self._jaw_shown_at = time.time()
                MONITOR.emit("jaw", open=round(value / 255, 2))

    def fresh_targets(self, max_age=1.0):
        """People the radar sees right now, or [] if the last TARGETS line is stale."""
        return self.targets if time.time() - self.targets_at < max_age else []

    def recent_targets(self, window=1.5):
        """People seen in the last `window` s, each at their latest angle. The radar loses people who stand still
        for a moment, so someone talking may be missing from the latest TARGETS line."""
        kept, now = [], time.time()
        for t, targets in reversed(list(self._target_log)):
            if now - t > window:
                break
            for a, d in targets:
                if all(abs(a - k[0]) > 8 for k in kept):
                    kept.append((a, d))
        return kept

    def neck_busy(self, settle=0.25):
        """True while the neck turns, and for `settle` s after (creaks and servo hum fade)."""
        return self.neck_moving or time.time() - self.neck_still_at < settle

    def _handle(self, line):
        line = line.strip().upper()
        if line in ("MOVING 1", "MOVING 0"):
            self.neck_moving = line == "MOVING 1"
            if not self.neck_moving:
                self.neck_still_at = time.time()
            return
        if line.startswith("HEAD "):           # where the head points, with every TARGETS line
            try:
                MONITOR.emit("head", deg=float(line[5:]))
            except ValueError:
                pass
            return
        if line.startswith("TARGETS"):         # ~5 a second: keep, don't log
            try:
                self.targets = [(float(a), int(d)) for a, d in (p.split(":") for p in line.split()[1:])]
                self.targets_at = time.time()
                MONITOR.emit("targets", people=self.targets)
                self._target_log.append((self.targets_at, self.targets))
                while self._target_log and self.targets_at - self._target_log[0][0] > 3:
                    self._target_log.popleft()
            except ValueError:
                pass
            return
        if line and not self.quiet:
            log("ESP32:", line)
        if line == "PRESENCE 1":
            self.presence.set()
            MONITOR.emit("presence", on=True)
        elif line == "PRESENCE 0":
            self.presence.clear()
            MONITOR.emit("presence", on=False)

    def _read_serial(self):
        buf = b""
        start = time.time()
        got_any = warned = False
        while True:
            if not got_any and not warned and time.time() - start > 5:
                warned = True
                log("WARNING: nothing received from the ESP32 in 5 s. Wrong --port, Serial Monitor still open, "
                    "or USB CDC On Boot disabled?")
            try:
                chunk = self._serial.read(64)
                got_any = got_any or bool(chunk)
                buf += chunk
            except Exception as e:
                log("serial read failed:", e)
                time.sleep(1)
                continue
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                self._handle(line.decode(errors="ignore"))

    def _read_udp(self):
        while True:
            data, addr = self._sock.recvfrom(256)
            if self._esp_addr is None:         # no --esp-ip given: reply to whoever talks to us
                self._esp_addr = (addr[0], self.udp_port)
            for line in data.decode(errors="ignore").splitlines():
                self._handle(line)

    def _read_keyboard(self):
        print("Press Enter to fake someone walking up.", flush=True)
        for _ in sys.stdin:
            self.manual = True
            self.presence.set()


# ----------------------------------------------------------------------------
# Speech to text: mic + WebRTC VAD + Whisper on MLX
# ----------------------------------------------------------------------------
class SpeechGate:
    """Speech detector for 30 ms frames: the VAD must say speech AND the frame must be clearly louder than the
    background (tracked continuously), so crowd noise, music or wind doesn't count."""

    def __init__(self):
        import webrtcvad
        self.vad = webrtcvad.Vad(VAD_AGGRESSIVENESS)
        self.noise = 300.0                    # background RMS, carried between turns

    def __call__(self, frame):
        rms = float(np.sqrt(np.mean(np.frombuffer(frame, dtype=np.int16).astype(np.float32) ** 2)))
        speech = rms > max(self.noise * SPEECH_OVER_NOISE, 150.0) and self.vad.is_speech(frame, SAMPLE_RATE)
        if not speech and rms < self.noise * 3:      # learn the background from non-speech frames
            self.noise = 0.95 * self.noise + 0.05 * rms
        return speech


def mic_channels(device):
    """Input channels to open: 6 when the mic array runs the 6-channel firmware (raw mics on 3-6), else 1."""
    try:
        return 6 if sd.query_devices(device, "input")["max_input_channels"] >= 6 else 1
    except (ValueError, sd.PortAudioError):
        return 1


def setup_mic_array():
    """Get the reSpeaker XVF3800 (round 4-mic board or reSpeaker Flex, circular or linear) ready for speaker tracking:
    - read where its mics are (AEC_MIC_ARRAY_GEO, resid 33 cmd 74) into MIC_XY_MM, so the direction maths fits
      the board that's plugged in;
    - on the round board's 6-channel firmware, channels 3-6 carry the mics BEFORE the mic gain, a voice only a few
      steps of the 16-bit scale above silence: too coarse to time. Switch them to the amplified mics
      (AUDIO_MGR_OP_CH3..CH6, resid 35 cmd 28-31, value (category 3, mic)); the timing is unchanged, and the array
      forgets it when unpowered, so it's set at every start. The Flex firmware has no such switch (it answers
      "unknown command") and its raw mics are loud enough as they are.
    Returns True if the board was found."""
    global MIC_XY_MM, _AZ_LAG_INDEX
    try:
        import libusb_package
        dev = libusb_package.find(idVendor=0x2886, custom_match=lambda d: d.idProduct in (0x001A, 0x0022))
        if dev is None:
            raise RuntimeError("reSpeaker XVF3800 not found on USB")

        def read(resid, cmd, n):
            for _ in range(50):
                r = dev.ctrl_transfer(0xC0, 0, 0x80 | cmd, resid, n + 1, 1000)
                if r[0] != 64:                       # 64 = busy, ask again
                    return r[0], bytes(r[1:n + 1])
                time.sleep(0.005)
            return 64, b""

        status, geo = read(33, 74, 48)
        if status == 0:
            xyz = struct.unpack("<12f", geo)
            MIC_XY_MM = [(round(xyz[3 * m] * 1000, 1), round(xyz[3 * m + 1] * 1000, 1)) for m in range(4)]
            _AZ_LAG_INDEX = None
        if read(35, 28, 2)[0] == 0:                  # the round board's mic-channel switch exists
            for mic, cmd in enumerate((28, 29, 30, 31)):
                dev.ctrl_transfer(0x40, 0, cmd, 35, bytes([3, mic]), 1000)    # vendor OUT: write a parameter
        return True
    except Exception as e:
        log("Couldn't set up the mic array over USB (speaker tracking will be poor):", e)
        return False


def split_frame(frame, channels):
    """(processed mono 16-bit bytes, raw mics as float32 (samples, 4) or None) from one interleaved block."""
    if channels == 1:
        return frame, None
    a = np.frombuffer(frame, dtype=np.int16).reshape(-1, channels)
    return a[:, 0].tobytes(), a[:, RAW_MICS].astype(np.float32)


class Ears:
    def __init__(self, device=None):
        import mlx_whisper
        self.gate = SpeechGate()
        self.whisper = mlx_whisper
        self.device = device
        self.channels = mic_channels(device)
        self.direction = None
        if self.channels == 6 and SPEAKER_TRACKING:
            setup_mic_array()
            self.direction = VoiceDirection()
        log("Loading Whisper model (first run downloads it)...")
        self.whisper.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32), path_or_hf_repo=WHISPER_MODEL)
        log("Whisper ready.")

    def record(self, timeout=LISTEN_TIMEOUT):
        """Wait up to `timeout` s for speech, then record until END_SILENCE of quiet. Returns float32 audio or None.

        A frame counts as speech only if the VAD says so AND it is clearly louder than the background
        (tracked continuously), so crowd noise, music or wind doesn't keep the recording going."""
        q = queue.Queue()

        def cb(indata, frames, t, status):
            q.put(bytes(indata))

        pre_roll = deque(maxlen=10)          # keep ~300 ms before speech starts
        voiced_run = 0
        silence_run = 0
        speaking = False
        frames = []
        start = time.time()
        speech_start = None
        n_frames = 0
        with sd.RawInputStream(samplerate=SAMPLE_RATE, blocksize=FRAME_SAMPLES, channels=self.channels,
                               dtype="int16", device=self.device, callback=cb):
            while True:
                try:
                    frame = q.get(timeout=0.5)
                except queue.Empty:
                    continue
                if len(frame) != FRAME_SAMPLES * 2 * self.channels:
                    continue
                frame, mics = split_frame(frame, self.channels)
                is_speech = self.gate(frame)
                if self.direction:
                    self.direction.add(mics, is_speech)
                n_frames += 1
                if n_frames % 3 == 0:            # mic level for the monitor, ~11 a second
                    rms = float(np.sqrt(np.mean(np.frombuffer(frame, dtype=np.int16).astype(np.float32) ** 2)))
                    MONITOR.emit("level", db=round(20 * math.log10(rms / 32768 + 1e-9), 1), speech=is_speech)
                if not speaking:
                    pre_roll.append(frame)
                    voiced_run = voiced_run + 1 if is_speech else 0
                    if voiced_run >= 5:          # ~150 ms of speech starts a recording
                        speaking = True
                        speech_start = time.time()
                        frames.extend(pre_roll)
                    elif time.time() - start > timeout:
                        return None
                else:
                    frames.append(frame)
                    silence_run = 0 if is_speech else silence_run + 1
                    if silence_run * FRAME_MS / 1000 >= END_SILENCE:
                        why = "pause"
                        break
                    if len(frames) * FRAME_MS / 1000 >= MAX_UTTERANCE:
                        why = "max length - background noise may be too loud"
                        break
        log(f"recorded {time.time() - speech_start:.1f}s, ended by {why} (background level {self.gate.noise:.0f})")
        audio = np.frombuffer(b"".join(frames), dtype=np.int16).astype(np.float32) / 32768.0
        return audio

    def transcribe(self, audio):
        result = self.whisper.transcribe(audio, path_or_hf_repo=WHISPER_MODEL, language="en",
                                         condition_on_previous_text=False, temperature=0.0)
        text = result.get("text", "").strip()
        return None if text.lower() in HALLUCINATIONS else text


# ----------------------------------------------------------------------------
# Who is talking: time delays between the array's mics, matched to the radar's people
# ----------------------------------------------------------------------------
# The array's own direction reading doesn't work in a quiet room: its auto gain lifts the background hiss until
# its speech detector fires on it and the direction points at the hiss. So we work it out ourselves from the
# individual mics (6-channel firmware: channels 1-2 processed audio, 3-6 the four mics; setup_mic_array() reads
# where the mics sit and, on the round board, switches to their amplified versions), only on frames our own
# speech gate passes, and never while the neck is turning (the servo is as loud as a voice to the mics). The array needs open air around it: inside the
# plastic ribcage, echoes off the ribs scramble the timing.
RAW_MICS = slice(2, 6)
MIC_PAIRS = list(itertools.combinations(range(4), 2))
NFFT = 512
MAX_LAG = 6.0               # samples; the mics are < 10 cm apart, so a sound reaches them < 5 samples apart at 16 kHz
LAG_STEPS = 16              # sub-sample steps in the delay curves
VOICE_BAND = (300.0, 3500.0)


class VoiceDirection:
    """GCC-PHAT on every mic pair. Each 30 ms speech frame becomes 6 cross-spectra, kept for WINDOW seconds.
    curves() turns the recent speech into one "delay curve" per pair, peaking at how many samples later the voice
    reached one mic than the other; board_azimuth() then finds the direction that explains those delays.
    (Subtracting the background measured between words made it worse: those frames still hold the ends of words.)"""
    WINDOW = 0.6

    def __init__(self):
        self.window = np.hanning(FRAME_SAMPLES).astype(np.float32)
        f = np.fft.rfftfreq(NFFT, 1 / SAMPLE_RATE)
        self.band = (f >= VOICE_BAND[0]) & (f <= VOICE_BAND[1])
        self.recent = deque()
        self.lock = threading.Lock()
        self.ignore = None          # callable: True while the mics can't be trusted (the neck is turning)
        self._i, self._j = [p[0] for p in MIC_PAIRS], [p[1] for p in MIC_PAIRS]

    def spectra(self, mics):
        X = np.fft.rfft(mics.T * self.window, NFFT)
        return X[self._i] * np.conj(X[self._j])          # (6 pairs, bins)

    def add(self, mics, speech):
        """Feed one frame of mics, (samples, 4), and whether it's speech."""
        if not speech or (self.ignore and self.ignore()):
            return
        c = self.spectra(mics)
        now = time.time()
        with self.lock:
            self.recent.append((now, c))
            while self.recent and now - self.recent[0][0] > self.WINDOW:
                self.recent.popleft()

    def curves(self, min_frames=5):
        """Delay curves for the last WINDOW s of speech, or None if there's too little of it."""
        with self.lock:
            now = time.time()
            while self.recent and now - self.recent[0][0] > self.WINDOW:
                self.recent.popleft()
            if len(self.recent) < min_frames:
                return None
            total = sum(c for _, c in self.recent)
        return self.gcc(total)

    def gcc(self, total):
        """(6 pairs, lags) delay curves from summed cross-spectra; 1.0 = every frequency agrees on that delay."""
        g = total / (np.abs(total) + 1e-12)
        g[:, ~self.band] = 0
        m = NFFT * LAG_STEPS
        cc = np.fft.irfft(g, m, axis=1) * (m / (2 * self.band.sum()))
        k = int(MAX_LAG * LAG_STEPS)
        return np.concatenate([cc[:, -k:], cc[:, :k + 1]], axis=1)


MIC_XY_MM = [(33.3, -33.3), (33.3, 33.3), (-33.3, 33.3), (-33.3, -33.3)]   # round board; setup_mic_array() reads the real one
SOUND_MPS = 343.0
_AZ_LAG_INDEX = None
_AZ_GRID = None


def wrap180(d):
    return (np.asarray(d, float) + 180.0) % 360.0 - 180.0


def search_directions(p):
    """Board directions (deg) to try. Mics in a straight line can't tell a sound from its mirror image across the
    line (both reach the mics with the same delays), so then only one side of the line is searched: mount a
    linear array with its line running left-right across the skull, and in front of it is that side."""
    centered = p - p.mean(axis=0)
    _, sv, vt = np.linalg.svd(centered)
    if sv[1] < 1e-3 * sv[0]:                         # collinear
        along = np.degrees(np.arctan2(vt[0][1], vt[0][0]))
        return (along + np.arange(181)) % 360.0
    return np.arange(360.0)


def board_azimuth(curves):
    """(direction around the board in deg, fit 0..1): the direction whose mic-pair delays, worked out from
    the board's geometry, best match the measured delay curves (SRP-PHAT). fit 1 = every pair peaks there."""
    global _AZ_LAG_INDEX, _AZ_GRID
    if _AZ_LAG_INDEX is None:
        p = np.array(MIC_XY_MM) / 1000
        _AZ_GRID = search_directions(p)
        az = np.radians(_AZ_GRID)
        u = np.stack([np.cos(az), np.sin(az)], 1)
        lags = np.stack([-(p[i] - p[j]) @ u.T for i, j in MIC_PAIRS], 1) / SOUND_MPS * SAMPLE_RATE   # (dirs, pairs)
        _AZ_LAG_INDEX = np.round((lags + MAX_LAG) * LAG_STEPS).astype(int)
    score = curves[np.arange(len(MIC_PAIRS)), _AZ_LAG_INDEX].mean(axis=1)
    best = int(np.argmax(score))
    return float(_AZ_GRID[best]), float(score[best] / (curves.max(axis=1).mean() + 1e-9))


def fit_direction_line(radar, board):
    """Fit board direction = slope * radar angle + offset (the board can sit rotated, flipped, or a little off the
    radar's spot). Returns (slope, offset, typical error in radar degrees)."""
    radar, board = np.asarray(radar, float), np.asarray(board, float)
    best = None
    for sign in (1, -1):                                  # flipped boards turn the other way
        off = np.degrees(np.angle(np.mean(np.exp(1j * np.radians(board - sign * radar)))))
        r = wrap180(board - sign * radar - off)
        if best is None or np.median(np.abs(r)) < best[0]:
            best = (np.median(np.abs(r)), sign * radar + off + r)
    slope, offset = np.polyfit(radar, best[1], 1)
    err = np.median(np.abs(wrap180(board - (slope * radar + offset)))) / max(abs(slope), 1e-3)
    return float(slope), float(offset % 360.0), float(err)


class DirectionMap:
    """The calibration: which direction around the board a voice comes from, for a person at a radar angle."""

    def __init__(self, slope, offset, error_deg=None):
        self.slope, self.offset, self.error_deg = slope, offset, error_deg

    @classmethod
    def load(cls, path=DOA_CALIBRATION_FILE):
        import json
        try:
            with open(path) as f:
                cal = json.load(f)
            return cls(float(cal["slope"]), float(cal["offset"]), cal.get("error_deg"))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def radar_angle(self, heard):
        """The radar angle a voice heard from board direction `heard` comes from."""
        return float(wrap180(heard - self.offset)) / self.slope

    def mismatch(self, heard, radar_deg):
        """How far (in radar degrees) a voice heard from board direction `heard` is from a person at radar_deg."""
        return abs(float(wrap180(heard - (self.slope * radar_deg + self.offset)))) / abs(self.slope)

    def gate(self):
        return max(DOA_GATE_DEG, 2 * (self.error_deg or 0))


class SpeakerTracker:
    """While the skull is listening, works out who is talking and tells the ESP32 to look at them.

    Five times a second: find the direction of the last 0.6 s of speech and pick the person the radar has seen in
    the last 1.5 s whose voice would come from there, if they're within the gate and clearly closer than anyone
    else. If the radar sees nobody there (it loses people who stand still), turn to where the voice comes from
    anyway. Either way it has to agree twice in a row. (The radar also runs a second or two behind people who
    are walking; visitors talking mostly stand.)"""
    POLL_HZ = 5
    MIN_FIT = 0.6
    RADAR_FOV_DEG = 60

    def __init__(self, direction, direction_map, link):
        self.direction, self.map, self.link = direction, direction_map, link
        self.active = False
        self.heard = None           # (radar angle, fit) of the latest voice direction, for the monitor
        threading.Thread(target=self._run, daemon=True).start()

    def _decide(self):
        """(angle to look at, how) or (None, why not)."""
        curves = self.direction.curves()
        if curves is None:
            return None, None                        # not enough speech yet
        heard, fit = board_azimuth(curves)
        self.heard = (self.map.radar_angle(heard), fit)
        if fit < self.MIN_FIT:
            return None, "unclear"
        targets = self.link.recent_targets()
        scored = sorted((self.map.mismatch(heard, a), a) for a, _ in targets)
        if scored and scored[0][0] <= self.map.gate():
            err, angle = scored[0]
            if len(scored) > 1 and scored[1][0] - err < DOA_MARGIN_DEG:
                return None, "between two people"
            return angle, f"the person at {angle:.0f} deg (voice within {err:.0f} deg of them, {len(targets)} people)"
        angle = self.map.radar_angle(heard)
        if abs(angle) > self.RADAR_FOV_DEG:
            return None, "off to the side"
        return angle, f"someone at {angle:.0f} deg the radar isn't seeing (voice only, {len(targets)} people)"

    def _run(self):
        candidate, streak, focus, sent_at = None, 0, None, 0.0
        tally = {}
        while True:
            time.sleep(1 / self.POLL_HZ)
            if not self.active:
                if tally:                            # one line per question: what the tracker made of it
                    log("(who's talking: " + ", ".join(f"{k} {v}x" for k, v in tally.items()) + ")")
                    tally = {}
                candidate, streak = None, 0
                continue
            self.heard = None
            angle, how = self._decide()
            if how is None:
                continue
            if self.heard:
                MONITOR.emit("voice", deg=round(self.heard[0], 1), fit=round(self.heard[1], 2),
                             person=None if angle is None else round(angle, 1),
                             why=how if angle is None else ("radar" if how.startswith("the person") else "voice only"))
            if angle is None:
                tally[how] = tally.get(how, 0) + 1
                continue
            tally["matched"] = tally.get("matched", 0) + 1
            now = time.time()
            streak = streak + 1 if candidate is not None and abs(angle - candidate) < 10 else 1
            candidate = angle
            changed = focus is None or abs(angle - focus) > 10
            if streak >= 2 and (changed or now - sent_at > 3):   # refresh every 3 s while they keep talking
                if changed:
                    log(f"Talking: {how}")
                self.link.send(f"FOCUS {angle:.0f}")
                focus, sent_at = angle, now


def start_speaker_tracking(link, ears):
    if not SPEAKER_TRACKING or link.mode != "serial" or ears is None:
        return None
    if ears.direction is None:
        log("Speaker tracking off: the mic isn't sending raw mic channels (the reSpeaker needs Seeed's 6-channel firmware)")
        return None
    direction_map = DirectionMap.load()
    if direction_map is None:
        log("Speaker tracking off: not calibrated yet (python skull.py --calibrate-doa --port ...)")
        return None
    log(f"Speaker tracking on (turns to a talker when their voice comes within {direction_map.gate():.0f} deg of them)")
    ears.direction.ignore = link.neck_busy
    return SpeakerTracker(ears.direction, direction_map, link)


def pick_walker(frames, speech_only=True, near_mm=300):
    """Choose the person who is walking in each calibration frame. The radar sometimes also reports a second
    target that stays in one spot (a reflection, or someone sitting at the desk). Every target position gets a
    "crowding" score: the share of all positions seen within near_mm of it. A standing target piles up in one
    place and scores high; the walker spreads out and scores low. Returns [(frame index, radar angle)] for the
    frames (only the speech frames, unless speech_only is False) where the walker is clear."""
    pos = np.array([[d * math.sin(math.radians(a)), d * math.cos(math.radians(a))]
                    for f in frames for a, d in f["targets"]]).reshape(-1, 2)
    if not len(pos):
        return []

    def crowding(a, d):
        p = np.array([d * math.sin(math.radians(a)), d * math.cos(math.radians(a))])
        return float((np.hypot(*(pos - p).T) < near_mm).mean())

    picked = []
    for i, f in enumerate(frames):
        if (speech_only and not f["speech"]) or not f["targets"]:
            continue
        if len(f["targets"]) == 1:
            picked.append((i, f["targets"][0][0]))
            continue
        scored = sorted((crowding(a, d), a) for a, d in f["targets"])
        if scored[0][0] < 0.6 * scored[1][0]:     # one target is clearly the one moving around
            picked.append((i, scored[0][1]))
    return picked


def voice_chunks(vd, picked, spectra, frames, n=15):
    """Direction of each ~0.45 s stretch of calibration speech: [(mid time, board direction)]."""
    out = []
    for k in range(0, len(picked) - n + 1, n // 2):
        chunk = picked[k:k + n]
        if frames[chunk[-1][0]]["t"] - frames[chunk[0][0]]["t"] > n * FRAME_MS / 1000 * 3:
            continue                                  # not one stretch of talking
        heard, fit = board_azimuth(vd.gcc(sum(spectra[i] for i, _ in chunk)))
        if fit >= SpeakerTracker.MIN_FIT:
            out.append((float(np.mean([frames[i]["t"] for i, _ in chunk])), heard))
    return out


def fit_calibration(chunks, track):
    """Fit the line, also finding how far the radar runs behind (its tracking smooths people's motion by a second
    or two, which matters while walking). Then check: fit on one half of the walk, measure on the other.
    Returns (radar delay s, slope, offset, typical error deg, chunks used) or None."""
    t, board = np.array(chunks).T
    T, RA = np.array(track).T
    best = None
    for delay in np.arange(0.0, 3.01, 0.125):
        use = t + delay <= T[-1]
        if use.sum() < 20:
            continue
        radar = np.interp(t[use] + delay, T, RA)
        slope, offset, err = fit_direction_line(radar, board[use])
        if best is None or err < best[3]:
            best = (delay, slope, offset, err)
    if best is None:
        return None
    delay = best[0]
    use = t + delay <= T[-1]
    t, board, radar = t[use], board[use], np.interp(t[use] + delay, T, RA)
    mid, errors = np.median(t), []
    for a, b in ((t < mid, t >= mid), (t >= mid, t < mid)):
        if np.ptp(radar[a]) < 20:
            return None
        slope, offset, _ = fit_direction_line(radar[a], board[a])
        errors += list(np.abs(wrap180(board[b] - (slope * radar[b] + offset))) / abs(slope))
    return delay, best[1], best[2], float(np.median(errors)), len(t)


def find_mic_array(device):
    """The 6-channel mic array's input device (the given one, or the first reSpeaker/XVF with 6 inputs)."""
    if device is not None:
        return device if mic_channels(device) == 6 else None
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] >= 6 and any(k in d["name"].lower() for k in ("respeaker", "xvf")):
            return i
    return None


def calibrate_doa(port, device=None, seconds=60):
    """One person walks slowly across the front of the skull while talking. Each speech frame's mic-pair delays
    are tagged with where the radar sees them, averaged in 5 degree steps, checked against each other (first
    half of the walk against the second) and saved to DOA_CALIBRATION_FILE. Ctrl-C ends early."""
    import json
    dev = find_mic_array(device)
    if dev is None:
        sys.exit("No 6-channel mic array found. The reSpeaker needs Seeed's 6-channel firmware "
                 "(respeaker_xvf3800_usb_dfu_firmware_v2.1.1_16k6ch.bin); see host/README.md.")
    if not setup_mic_array():
        sys.exit("Calibration needs to reach the mic array over USB (pyusb).")
    link = Link("serial", port=port, keyboard=False)
    link.quiet = True
    link.send("NECK 0")          # hold the head still: the neck servo is as loud as a voice to the mics
    gate, vd = SpeechGate(), VoiceDirection()
    print(f"""
Speaker direction calibration ({seconds} s; press Ctrl-C to finish early).
  1. Make sure you're the only person in front of the skull, and the room is quiet.
  2. Start at one side, about 1 to 2 m away, and walk SLOWLY across to the other side and back,
     talking the whole time (count out loud, read something). Cover the whole area visitors stand in.
""", flush=True)
    for n in range(10, 0, -1):
        print(f"Starting in {n}...", flush=True)
        time.sleep(1)
    link.send("NECK 0")          # again, in case the ESP32 was still starting up
    print("GO: walk and talk. (The head stays still during calibration.)", flush=True)
    q = queue.Queue()
    frames, spectra, raw = [], {}, []
    end, last = time.time() + seconds, 0.0
    try:
        with sd.RawInputStream(samplerate=SAMPLE_RATE, blocksize=FRAME_SAMPLES, channels=6, dtype="int16",
                               device=dev, callback=lambda indata, n, t, st: q.put(bytes(indata))):
            while time.time() < end:
                try:
                    block = q.get(timeout=0.5)
                except queue.Empty:
                    continue
                if len(block) != FRAME_SAMPLES * 12:
                    continue
                raw.append(block)
                frame, mics = split_frame(block, 6)
                speech = gate(frame)
                if speech:
                    spectra[len(frames)] = vd.spectra(mics)
                vd.add(mics, speech)
                frames.append({"t": round(time.time(), 3), "speech": speech, "targets": link.fresh_targets()})
                if time.time() - last >= 5:
                    last = time.time()
                    seen = ", ".join(f"{a:.0f} deg {d / 1000:.1f} m" for a, d in frames[-1]["targets"]) or "nobody"
                    print(f"  {end - time.time():3.0f} s left, speech {len(spectra) * FRAME_MS / 1000:4.1f} s, "
                          f"radar sees: {seen}", flush=True)
    except KeyboardInterrupt:
        print("\nStopped early; using what was collected.", flush=True)
    finally:
        link.send("TRACK")       # give the neck back to the radar
        time.sleep(0.2)
    # keep the recording so the calibration can be re-worked without walking again
    base = DOA_CALIBRATION_FILE.replace(".json", "_raw")
    with wave.open(base + ".wav", "wb") as w:
        w.setnchannels(6)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(b"".join(raw))
    with open(base + ".json", "w") as f:
        json.dump(frames, f)
    finish_calibration(vd, frames, spectra, base)


def finish_calibration(vd, frames, spectra, base):
    import json
    picked = pick_walker(frames)
    track = [(frames[i]["t"], a) for i, a in pick_walker(frames, speech_only=False)]
    chunks = voice_chunks(vd, picked, spectra, frames)
    angles = [a for _, a in picked]
    print(f"\n{len(picked) * FRAME_MS / 1000:.1f} s of speech with the radar seeing you"
          + (f", from {min(angles):.0f} to {max(angles):.0f} deg." if angles else "."))
    if len(chunks) < 20 or not angles or max(angles) - min(angles) < 30:
        sys.exit(f"Not enough to go on: walk across at least twice, further to each side, talking the whole time. "
                 f"Nothing was saved (the recording is in {base}.wav).")
    fit = fit_calibration(chunks, track)
    if fit is None:
        sys.exit("Couldn't check the accuracy: walk across at least twice, talking the whole time. Nothing was saved.")
    delay, slope, offset, err, used = fit
    print(f"The radar runs {delay:.1f} s behind you while you walk (allowed for).")
    print(f"Accuracy check (fit on one half of the walk, tested on the other): typically within {err:.0f} deg.")
    if not 0.5 <= abs(slope) <= 1.6:
        sys.exit(f"The voice direction doesn't move with you as expected ({abs(slope):.2f} deg per deg), so nothing "
                 "was saved. Is the mic array boxed in (it needs open air above it) or tilted?")
    if err > 15:
        sys.exit("That's too rough to tell people apart, so nothing was saved. Try again in a quieter moment, "
                 f"talking at a normal level, and make sure nothing covers the mic array. The recording is in {base}.wav.")
    with open(DOA_CALIBRATION_FILE, "w") as f:
        json.dump({"slope": round(slope, 4), "offset": round(offset, 2), "error_deg": round(err, 1),
                   "radar_delay_s": delay, "chunks": used, "created": time.strftime("%Y-%m-%d %H:%M")}, f, indent=1)
    gate = DirectionMap(slope, offset, err).gate()
    print(f"Saved {DOA_CALIBRATION_FILE}. Speaker tracking turns on the next time skull.py starts; it will turn\n"
          f"to a talker when their voice comes within {gate:.0f} deg of them and nobody else is that close.")


# ----------------------------------------------------------------------------
# Text to speech: macOS `say`, deepened, played with jaw sync
# ----------------------------------------------------------------------------
_kokoro = None
# Laughs aren't dictionary words, so Kokoro guesses: "Mwahaha" comes out "em-wa-ha-huh" and "Bwahaha" "bee-wa-ha-huh".
# Ha, Haha, Mwahaha, Muahaha, Bwahaha (any length) get exact sounds instead: a rolling "mwaaah-haa-haa".
_LAUGH = re.compile(r"\b(mw|mu|bw|bu|m|b)?((?:h+a+h*)+|a(?:h+a+h*)+)\b", re.I)


def laugh_sounds(match):
    """Kokoro phonemes for one laugh word, or None if it's a real word (aha)."""
    prefix, body = (match.group(1) or "").lower(), match.group(2).lower()
    if not prefix and body.startswith("a"):
        return None
    has = len(re.findall(r"h+a+", body)) or 1
    if prefix:
        return ("mw" if prefix[0] == "m" else "bw") + "ˈɑː" + "hɑː" * has
    return "hˈɑː" + "hɑː" * (has - 1)


def to_phonemes(text, phonemize, only_if_laughing=False):
    """The sentence as phonemes, with its laughs pronounced properly. With only_if_laughing, None if it has none
    (Kokoro reads plain text itself)."""
    parts, pos = [], 0
    for m in _LAUGH.finditer(text):
        sounds = laugh_sounds(m)
        if sounds is None:
            continue
        if text[pos:m.start()].strip():
            parts.append(phonemize(text[pos:m.start()]))
        parts.append(sounds)
        pos = m.end()
    if not parts and only_if_laughing:
        return None
    if text[pos:].strip():
        parts.append(phonemize(text[pos:]))
    return " ".join(parts)


_piper = None


def piper_voice():
    """(Piper voice, phonemizer), loaded on first use, or None if Piper or the voice isn't installed.
    Piper's own phonemizer is broken in its macOS release (it looks for its espeak-ng data in the folder it was
    built in), so the text is turned into phonemes with the espeak-ng that Kokoro's install brings, and handed
    to the voice as phonemes."""
    global _piper
    if _piper is None:
        try:
            import espeakng_loader
            from phonemizer.backend import EspeakBackend
            from phonemizer.backend.espeak.wrapper import EspeakWrapper
            from piper import PiperVoice
            EspeakWrapper.set_library(espeakng_loader.get_library_path())
            EspeakWrapper.set_data_path(espeakng_loader.get_data_path())
            voice = PiperVoice.load(os.path.join(MODELS_DIR, "piper", PIPER_VOICE + ".onnx"))
            lang = {"en": "en-gb"}.get(voice.config.espeak_voice, voice.config.espeak_voice)
            backend = EspeakBackend(lang, preserve_punctuation=True, with_stress=True)
            _piper = (voice, lambda t: backend.phonemize([t], strip=True)[0])
        except Exception as e:                       # missing package or model files
            log(f"Piper voice unavailable ({e}); the skull will use the macOS voice {SAY_VOICE}. Run setup.sh.")
            _piper = False
    return _piper or None


def piper_say(text, speed):
    from piper import SynthesisConfig
    voice, phonemize = piper_voice()
    ids = voice.phonemes_to_ids(list(to_phonemes(text, phonemize)))
    audio = voice.phoneme_ids_to_audio(ids, SynthesisConfig(length_scale=1 / speed))
    return np.asarray(audio, dtype=np.float32), voice.config.sample_rate


def kokoro_voice():
    """The Kokoro text-to-speech model, loaded on first use (about a second), or None if it isn't installed."""
    global _kokoro
    if _kokoro is None:
        try:
            from kokoro_onnx import Kokoro
            d = os.path.join(MODELS_DIR, "kokoro")
            _kokoro = Kokoro(os.path.join(d, "kokoro-v1.0.onnx"), os.path.join(d, "voices-v1.0.bin"))
        except Exception as e:                       # missing package or model files
            log(f"Kokoro voice unavailable ({e}); the skull will use the macOS voice {SAY_VOICE}. Run setup.sh.")
            _kokoro = False
    return _kokoro or None


class Mouth:
    def __init__(self, link, device=None, mode=SKULL):
        self.link = link
        self.device = device
        self.mode = mode           # voice, rate and pitch come from the current mode
        self.tmpdir = tempfile.mkdtemp(prefix="skull_")
        self._n = 0

    def synth(self, text):
        """Render text to (samples to play, sample_rate, samples for the jaw), all float32."""
        m = self.mode
        if m.engine == "kokoro" and kokoro_voice() is not None:
            phonemes = to_phonemes(text, lambda t: kokoro_voice().tokenizer.phonemize(t, "en-us"), only_if_laughing=True)
            audio, sr = kokoro_voice().create(phonemes or text, voice=m.voice, speed=m.speed, lang="en-us",
                                              is_phonemes=phonemes is not None)
            audio = np.asarray(audio, dtype=np.float32)
        elif m.engine == "piper" and piper_voice() is not None:
            audio, sr = piper_say(text, m.speed)
        else:
            if m.engine != "say":                    # the voice didn't load: the skull keeps talking, as Ralph
                m = dataclasses.replace(m, engine="say", voice=SAY_VOICE, rate=SAY_RATE, pitch=PITCH_DROP)
            audio, sr = self._say(text, m)
        speech = deepen(audio, m.pitch)
        # play the cleaned-up audio, but drive the jaw from the original: compression flattens the
        # loudness dips between syllables that the jaw sync looks for
        return (clarify(speech, sr) if m.clarity else speech), sr, speech

    def _say(self, text, m):
        self._n += 1
        path = os.path.join(self.tmpdir, f"s{self._n}.wav")
        subprocess.run(["say", "-v", m.voice, "-r", str(m.rate), "-o", path,
                        "--data-format=LEI16@22050", text], check=True)
        with wave.open(path, "rb") as w:
            sr = w.getframerate()
            raw = w.readframes(w.getnframes())
        os.remove(path)
        return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0, sr

    def play(self, audio, sr, jaw_audio=None):
        env = jaw_envelope(audio if jaw_audio is None else jaw_audio, sr, JAW_FPS,
                           band=self.mode.jaw_band, floor_db=self.mode.jaw_floor_db)
        audio, sr = self._fit_device(audio, sr)
        stop = threading.Event()
        t0 = [None]
        offset = [0.0]       # seconds to add to the clock: the lead, minus the time the sound spends in the output buffer

        def jaw_loop():
            while t0[0] is None and not stop.is_set():
                time.sleep(0.002)
            while not stop.is_set():
                i = int((time.time() - t0[0] + offset[0]) * JAW_FPS)
                if i >= len(env):
                    break
                if i >= 0:
                    self.link.jaw(env[i])
                time.sleep(1 / JAW_FPS / 2)
            self.link.jaw(0)

        th = threading.Thread(target=jaw_loop, daemon=True)
        th.start()
        sd.play(audio, sr, device=self.device, latency="low")
        try:
            out_latency = float(sd.get_stream().latency)
        except Exception:
            out_latency = 0.0
        if not hasattr(self, "_latency_logged"):
            self._latency_logged = True
            log(f"Audio output latency {out_latency * 1000:.0f} ms, jaw lead {JAW_LEAD_MS} ms")
        offset[0] = JAW_LEAD_MS / 1000 - out_latency
        t0[0] = time.time()
        sd.wait()
        stop.set()
        th.join()


    def _fit_device(self, audio, sr):
        """Resample to the output device's own rate (USB mic arrays are often 16 kHz only)."""
        if not hasattr(self, "_dev_sr"):
            info = sd.query_devices(self.device, "output")
            self._dev_sr = int(info["default_samplerate"])
            self._dev_ch = max(1, min(2, info["max_output_channels"]))
            log(f"Audio out: {info['name']} @ {self._dev_sr} Hz, {self._dev_ch} ch")
        if sr != self._dev_sr:
            n_out = int(len(audio) * self._dev_sr / sr)
            audio = np.interp(np.linspace(0, len(audio) - 1, n_out), np.arange(len(audio)), audio).astype(np.float32)
        if self._dev_ch == 2:
            audio = np.column_stack([audio, audio])      # same sound on left and right
        return audio, self._dev_sr


def deepen(audio, factor):
    """Cheap pitch drop by resampling: stretches the clip so it plays lower and slower."""
    if factor >= 0.999:
        return audio
    n_out = int(len(audio) / factor)
    x_old = np.arange(len(audio))
    x_new = np.linspace(0, len(audio) - 1, n_out)
    return np.interp(x_new, x_old, audio).astype(np.float32)


def clarify(audio, sr, presence_hz=3000.0, q=0.8, thresh_db=-24.0, ratio=3.0, peak=0.89):
    """Make speech carry on a small speaker: cut the bass it can't play, lift the consonant band,
    even out the level with a gentle compressor, then play the loudest part just under full scale.
    About 20 ms per sentence."""
    from scipy.signal import butter, lfilter, sosfilt

    def smooth(x, seconds):
        n = max(1, int(sr * seconds))
        return np.convolve(x, np.ones(n) / n, mode="same")

    x = sosfilt(butter(2, CLARITY_HIGHPASS_HZ, "highpass", fs=sr, output="sos"), audio)
    # peaking EQ (RBJ audio EQ cookbook) centered on the consonant band
    a_ = 10 ** (CLARITY_PRESENCE_DB / 40)
    w0 = 2 * np.pi * presence_hz / sr
    alpha = np.sin(w0) / (2 * q)
    b = np.array([1 + alpha * a_, -2 * np.cos(w0), 1 - alpha * a_])
    a = np.array([1 + alpha / a_, -2 * np.cos(w0), 1 - alpha / a_])
    x = lfilter(b / a[0], a / a[0], x)
    # compressor: 10 ms RMS envelope, anything more than thresh_db below the peak passes untouched
    env_db = 10 * np.log10(smooth(x * x, 0.010) + 1e-10)
    over = np.maximum(0.0, env_db - (20 * np.log10(np.abs(x).max() + 1e-9) + thresh_db))
    x = x * smooth(10 ** (-over * (1 - 1 / ratio) / 20), 0.025)
    return (x * (peak / (np.abs(x).max() + 1e-9))).astype(np.float32)


def speech_band(audio, sr, lo=250.0, hi=3500.0):
    """Keep only the voice band, so hiss and low rumble don't move the jaw.
    Zero-padded so the FFT filter can't wrap the start of the clip around into the end."""
    pad = int(sr * 0.2)
    x = np.concatenate([np.zeros(pad, np.float32), audio, np.zeros(pad, np.float32)])
    spec = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(len(x), 1.0 / sr)
    spec[(freqs < lo) | (freqs > hi)] = 0
    return np.fft.irfft(spec, n=len(x))[pad:pad + len(audio)].astype(np.float32)


def find_syllables(db, delta):
    """Peak/valley finder with hysteresis (Billauer's peakdet): a peak counts only once the level
    drops `delta` dB below it, a valley only once it rises `delta` dB above it.
    Returns lists of peak and valley indices, alternating."""
    peaks, valleys = [], []
    mx, mn = -np.inf, np.inf
    mx_i = mn_i = 0
    looking_for_peak = True
    for i, v in enumerate(db):
        if v > mx:
            mx, mx_i = v, i
        if v < mn:
            mn, mn_i = v, i
        if looking_for_peak and v < mx - delta:
            peaks.append(mx_i)
            mn, mn_i = v, i
            looking_for_peak = False
        elif not looking_for_peak and v > mn + delta:
            valleys.append(mn_i)
            mx, mx_i = v, i
            looking_for_peak = True
    if looking_for_peak and mx > -np.inf and (not valleys or mx_i > valleys[-1]):
        peaks.append(mx_i)                         # last syllable, still rising at the end
    return peaks, valleys


def jaw_envelope(audio, sr, fps, band=(250, 3500), floor_db=None):
    """Jaw positions (0-255, one per 1/fps s) with one open-close per syllable.

    Loudness alone merges fast syllables into one long "open", so instead this finds each
    syllable's loudness peak and the dip between syllables, then opens the jaw at every peak
    (wider for louder syllables) and closes it at every dip and in pauses."""
    hop = max(1, sr // 100)                        # analyse at 100 frames/s
    voice = speech_band(audio, sr, *band)
    n = int(np.ceil(len(voice) / hop))
    padded = np.zeros(n * hop, dtype=np.float32)
    padded[:len(voice)] = voice
    rms = np.sqrt(np.mean(padded.reshape(n, hop) ** 2, axis=1))
    rms = np.convolve(rms, np.ones(3) / 3, mode="same")         # 30 ms smoothing
    out_n = int(np.ceil(len(audio) / sr * fps))
    if rms.max() <= 0:
        return np.zeros(out_n, dtype=np.int32)

    db = 20 * np.log10(rms + 1e-9)
    db -= np.percentile(db[rms > 0], 95)                        # 0 dB = the loud parts of this clip
    db = np.maximum(db, JAW_GATE_DB - 10)
    loud = db > JAW_GATE_DB

    peaks, valleys = find_syllables(db, JAW_SYLLABLE_DB)
    peaks = [p for p in peaks if loud[p] and (floor_db is None or db[p] > floor_db)]

    # key points: closed at valleys and silences, open at peaks
    t_key, v_key = [0.0], [0.0]
    for p in peaks:
        before = [v for v in valleys if v < p]
        after = [v for v in valleys if v > p]
        start = before[-1] if before else max(0, p - 12)
        end = after[0] if after else min(n - 1, p + 12)
        # don't hold the jaw open through silence on either side of the syllable
        while start < p and not loud[start]:
            start += 1
        while end > p and not loud[end]:
            end -= 1
        start, end = max(start - 2, 0), min(end + 2, n - 1)
        strength = np.clip((db[p] - JAW_GATE_DB) / -JAW_GATE_DB, 0, 1)
        opening = JAW_MIN_OPEN + (JAW_MAX_OPEN - JAW_MIN_OPEN) * strength
        t_key += [start, p, end]
        v_key += [0.0, opening, 0.0]
    t_key.append(n)
    v_key.append(0.0)
    order = np.argsort(t_key, kind="stable")
    t_key = np.asarray(t_key, dtype=float)[order] / 100.0      # analysis frames -> seconds
    v_key = np.asarray(v_key)[order]

    t_out = np.arange(out_n) / fps
    jaw = np.interp(t_out, t_key, v_key)
    return np.clip(jaw * 255, 0, 255).astype(np.int32)


# ----------------------------------------------------------------------------
# Claude, streamed and spoken sentence by sentence
# ----------------------------------------------------------------------------
SENTENCE_END = re.compile(r"[.!?…]+[\"')\]]*\s+")


def split_sentences(buffer):
    """Pull finished sentences (end punctuation + whitespace) off the front of `buffer`.
    Returns (sentences, remainder). The last sentence stays in the remainder until more text arrives."""
    out = []
    while (m := SENTENCE_END.search(buffer)):
        s = buffer[:m.end()].strip()
        buffer = buffer[m.end():]
        if s:
            out.append(s)
    return out, buffer


def clean_for_speech(text):
    text = re.sub(r"\*[^*]*\*", "", text)        # drop *stage directions*
    text = re.sub(r"[_#`~]", "", text)
    return re.sub(r"\s{2,}", " ", text).strip()


class Brain:
    def __init__(self, mode=SKULL):
        import anthropic
        self.client = anthropic.Anthropic()       # reads ANTHROPIC_API_KEY
        self.mode = mode                          # persona (system prompt) comes from the current mode
        self.history = []

    def reset(self):
        self.history = []

    def reply_stream(self, user_text):
        """Yields sentences as Claude writes them."""
        self.history.append({"role": "user", "content": user_text})
        full = ""
        buf = ""
        try:
            with self.client.messages.stream(model=CLAUDE_MODEL, max_tokens=MAX_REPLY_TOKENS,
                                             system=self.mode.prompt, messages=self.history) as stream:
                for chunk in stream.text_stream:
                    full += chunk
                    buf += chunk
                    sentences, buf = split_sentences(buf)
                    for s in sentences:
                        s = clean_for_speech(s)
                        if s:
                            yield s
                cut_off = stream.get_final_message().stop_reason == "max_tokens"
        except Exception as e:
            log("Claude error:", e)
            self.history.pop()
            yield self.mode.error_line
            return
        if cut_off:                       # ran out of room mid-sentence: don't say half a sentence
            log("(reply hit the length limit; skipped the unfinished sentence)")
            full = full[:len(full) - len(buf)]
        else:
            tail = clean_for_speech(buf)
            if tail:
                yield tail
        self.history.append({"role": "assistant", "content": full.strip() or "..."})


# ----------------------------------------------------------------------------
# Main loop
# ----------------------------------------------------------------------------
def speak_stream(sentences, mouth, link, started=None):
    """Synthesize the next sentence while the current one plays, so there are no gaps. `started`: when the reply
    was asked for, so the monitor can show how long the first sentence took."""
    link.send("STATE SPEAK")
    q = queue.Queue(maxsize=2)

    def producer():
        for s in sentences:
            log("SKULL:", s)
            q.put((s, mouth.synth(s)))
        q.put(None)

    threading.Thread(target=producer, daemon=True).start()
    first = True
    while (item := q.get()) is not None:
        text, (audio, sr, jaw_audio) = item
        MONITOR.emit("say", text=text, mode=mouth.mode.name, secs=round(len(audio) / sr, 2),
                     wait=round(time.time() - started, 1) if first and started else None)
        first = False
        mouth.play(audio, sr, jaw_audio)


def set_mode(mode, mouth, brain, link):
    """Switch persona, voice and eyes together. Returns the new mode."""
    mouth.mode = brain.mode = mode
    brain.reset()                        # a new persona starts a fresh conversation
    link.send(f"LOOK {mode.look}")
    log(f"Mode: {mode.name} (voice {mode.voice}, eyes {mode.look})")
    MONITOR.emit("mode", name=mode.name)
    return mode


def run(args):
    if PRESENTER.voice is None:
        PRESENTER.voice = pick_british_voice(PRESENTER_VOICES)
        if PRESENTER.voice is None:
            log("WARNING: no British voice installed, presenter mode will use", SKULL.voice)
            PRESENTER.voice = SKULL.voice
    if args.monitor_port:
        MONITOR.start(args.monitor_port, lan=args.monitor_lan)
    link = Link("off" if args.text else args.link, port=args.port, esp_ip=args.esp_ip, udp_port=args.udp_port)
    mouth = Mouth(link, device=args.out_device)
    t = time.time()
    mouth.synth("Ready.")                                    # load and warm up the skull's voice
    log(f"Skull voice: {SKULL.voice} ({SKULL.engine}, ready in {time.time() - t:.1f}s)")
    brain = Brain()
    ears = None if args.text else Ears(device=args.in_device)
    tracker = start_speaker_tracking(link, ears)
    MONITOR.emit("config", claude=CLAUDE_MODEL, whisper=WHISPER_MODEL.split("/")[-1],
                 tracking=tracker is not None, radar=link.mode == "serial", end_silence=END_SILENCE)
    stats = DayStats(STATS_FILE)
    stats._changed()

    link.send("EYES 0")
    link.send("STATE IDLE")
    mode = set_mode(MODES[args.mode], mouth, brain, link)
    log(f"Link mode: {'off (text mode)' if args.text else args.link}")
    log('Say "switch to presenter mode" or "switch to skull mode" to change modes.')
    log("Ready. Waiting for a visitor.")
    while True:
        if args.text:
            input("\n[Enter] = someone walks up ")
        else:
            link.presence.wait()
            if link.manual:
                link.presence.clear()     # keyboard trigger is one-shot
        log("Visitor!")
        MONITOR.emit("visitor")
        stats.visitor()
        brain.reset()
        link.send(f"LOOK {mode.look}")   # again, in case the ESP32 restarted since
        link.send("EYES 1")
        speak_stream([random.choice(mode.greetings)], mouth, link)

        misses = 0
        for turn in range(MAX_TURNS):
            if not args.text and not link.manual and not link.presence.is_set():
                log("(visitor walked away)")
                break
            link.send("STATE LISTEN")
            if args.text:
                heard = input("you> ").strip() or None
                MONITOR.emit("heard", text=heard or "", secs=0, length=0)
            else:
                if tracker:
                    tracker.active = True        # turn toward whoever starts talking
                audio = ears.record()
                if tracker:
                    tracker.active = False
                if audio is None:
                    log("(no speech)")
                    break
                link.send("STATE THINK")
                t = time.time()
                heard = ears.transcribe(audio)
                log(f"HEARD ({time.time() - t:.1f}s):", heard)
                MONITOR.emit("heard", text=heard or "", secs=round(time.time() - t, 1),
                             length=round(len(audio) / SAMPLE_RATE, 1))
            if not heard:
                misses += 1
                if misses <= 2:
                    speak_stream([mode.didnt_hear], mouth, link)
                    continue
                break
            misses = 0
            wanted = mode_command(heard)
            if not wanted:
                stats.question(heard)
            if wanted:                       # "switch to presenter mode" etc. never goes to Claude
                if wanted == mode.name:
                    speak_stream([f"I'm already in {wanted} mode."], mouth, link)
                else:
                    mode = set_mode(MODES[wanted], mouth, brain, link)
                    speak_stream([mode.switch_line], mouth, link)
                continue
            link.send("STATE THINK")
            speak_stream(brain.reply_stream(heard), mouth, link, started=time.time())

        speak_stream([random.choice(mode.goodbyes)], mouth, link)
        MONITOR.emit("bye")
        stats.visit_over()
        link.send("STATE IDLE")
        link.send("EYES 0")
        # wait for the group to leave so the same people don't retrigger it right away
        cooldown = time.time() + args.cooldown
        if link.manual:
            link.manual = False
            link.presence.clear()
        while time.time() < cooldown or link.presence.is_set():
            time.sleep(0.25)
            if time.time() > cooldown + REWAKE_SECS:   # same person still there: greet them again
                break
        log("Waiting for the next visitor.")


def device_arg(v):
    return int(v) if v.isdigit() else v     # sounddevice matches names by substring


def main():
    p = argparse.ArgumentParser(description="Talking skull: STT -> Claude -> TTS with jaw sync")
    p.add_argument("--list-devices", action="store_true", help="print audio devices and exit")
    p.add_argument("--in-device", type=device_arg, default=None,
                   help="mic: device number or part of its name, e.g. ReSpeaker (see --list-devices)")
    p.add_argument("--out-device", type=device_arg, default=None,
                   help="speaker: device number or part of its name, e.g. ReSpeaker")
    p.add_argument("--link", choices=["none", "serial", "udp"], default="none")
    p.add_argument("--port", help="serial port, e.g. /dev/cu.usbmodem1101 (ls /dev/cu.*)")
    p.add_argument("--esp-ip", help="ESP32 IP address for UDP mode")
    p.add_argument("--udp-port", type=int, default=4210)
    p.add_argument("--text", action="store_true", help="type instead of using the mic")
    p.add_argument("--cooldown", type=float, default=5.0, help="seconds before the next visitor can trigger it")
    p.add_argument("--calibrate-doa", action="store_true",
                   help="calibrate turning toward whoever is talking (needs --port; walk and talk in front of the skull)")
    p.add_argument("--monitor-port", type=int, default=MONITOR_PORT,
                   help=f"port for the live monitor page (default {MONITOR_PORT}; 0 = off)")
    p.add_argument("--monitor-lan", action="store_true",
                   help="let other devices on the network open the monitor (a tablet or TV next to the skull)")
    p.add_argument("--skull-voice", choices=list(SKULL_VOICES), default=None,
                   help=f"the skull's voice (default {SKULL_VOICE}): onyx (Kokoro), alan (Piper) or ralph (macOS)")
    p.add_argument("--mode", choices=list(MODES), default="skull",
                   help='mode at startup; say "switch to presenter mode" / "switch to skull mode" to change it')
    args = p.parse_args()
    if args.skull_voice:
        use_skull_voice(args.skull_voice)

    if args.list_devices:
        print(sd.query_devices())
        return
    if args.calibrate_doa:
        if not args.port:
            sys.exit("--calibrate-doa needs --port (the ESP32's radar is half of the calibration)")
        calibrate_doa(args.port, args.in_device)
        return
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("Set ANTHROPIC_API_KEY first:  export ANTHROPIC_API_KEY=sk-ant-...")
    if args.link == "serial" and not args.port:
        sys.exit("--link serial needs --port (try: ls /dev/cu.*)")
    try:
        run(args)
    except KeyboardInterrupt:
        print("\nBye.")


if __name__ == "__main__":
    main()
