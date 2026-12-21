#!/bin/sh
# Inspect a locally available official image without loading the live configuration.
set -eu
image=${1:-ghcr.io/music-assistant/server:2.11.1}
cd "$(dirname "$0")"
target=$(docker run --rm --network none --entrypoint /app/venv/bin/python "$image" \
  -c 'import pathlib,music_assistant; p=pathlib.Path(music_assistant.__file__).parent/"providers"/"smart_fades"; assert (p/"manifest.json").is_file(); print(p)')
printf 'Plugin mount target: %s\n' "$target"
docker run --rm --network none --entrypoint /app/venv/bin/python \
  -v "$PWD/smart_fades:$target:ro" "$image" -c '
from music_assistant.mass import MusicAssistant
from music_assistant.providers.smart_fades.remote import RemoteSmartFades
from music_assistant.controllers.streams.audio_analysis import AudioAnalysisController
import inspect
assert not inspect.isabstract(RemoteSmartFades)
for method in ("_find_candidates_missing_analysis", "get_audio_analysis_version", "set_audio_analysis"):
    assert hasattr(AudioAnalysisController, method), method
print("Plugin imports and analysis interfaces OK. No playback test.")
'
