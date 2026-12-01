#!/bin/bash
# One-time setup for the talking skull on an Apple Silicon Mac.
# Run from the folder that holds skull.py:   bash setup.sh
set -e

if ! command -v brew >/dev/null; then
  echo "Homebrew not found. Install it from https://brew.sh then re-run this script."; exit 1
fi

brew install python@3.12 portaudio
PY="$(brew --prefix)/bin/python3.12"

"$PY" -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install numpy sounddevice webrtcvad-wheels mlx-whisper anthropic pyserial scipy pyusb libusb-package kokoro-onnx piper-tts

echo "Downloading the Whisper model (about 1.6 GB, one time)..."
python -c "import mlx_whisper, numpy as np; mlx_whisper.transcribe(np.zeros(16000, dtype=np.float32), path_or_hf_repo='mlx-community/whisper-large-v3-turbo')"

echo "Downloading the skull's voices: Kokoro Onyx (about 350 MB) and Piper Alan (about 60 MB), one time..."
mkdir -p models/kokoro models/piper
for f in kokoro-v1.0.onnx voices-v1.0.bin; do
  [ -s "models/kokoro/$f" ] || curl -fL -o "models/kokoro/$f" "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/$f"
done
for f in en_GB-alan-medium.onnx en_GB-alan-medium.onnx.json; do
  [ -s "models/piper/$f" ] || curl -fL -o "models/piper/$f" "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_GB/alan/medium/$f"
done

echo
echo "Done. Next:"
echo "  source .venv/bin/activate"
echo "  export ANTHROPIC_API_KEY=sk-ant-...     # from console.anthropic.com"
echo "  python skull.py --list-devices"
echo "  python skull.py --text                  # test Claude + voice without the mic"
