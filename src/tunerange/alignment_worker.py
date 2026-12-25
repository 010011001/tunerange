"""Standalone offline local aligner for user-supplied reference text.

The local Whisper model transcribes word timestamps from the recording. The
parent process maps the supplied lyrics onto those observed words and only
chords supplied words with reliable onsets; the model never replaces lyrics.
"""
import json
import sys
from pathlib import Path


def main():
    audio, request, output, model_path = map(Path, sys.argv[1:])
    from faster_whisper import WhisperModel
    model = WhisperModel(
        str(model_path), device="cpu", compute_type="int8",
        cpu_threads=3, num_workers=1, local_files_only=True,
    )
    payload = json.loads(request.read_text(encoding="utf-8"))
    language = payload["language"]
    # Automatic detection is intentionally not gated on a high confidence
    # score: Whisper's language probability is often modest on music even when
    # the transcription is usable, and validate_timings fails honestly when
    # the supplied words do not match what was heard.
    detected = None if language == "auto" else language
    segments, _info = model.transcribe(
        str(audio), language=detected, beam_size=5,
        vad_filter=False, word_timestamps=True,
    )
    words = []
    for segment in segments:
        for word in segment.words or []:
            words.append({
                "word": word.word.strip(),
                "start": float(word.start),
                "end": float(word.end),
                "probability": float(word.probability),
            })
    output.write_text(json.dumps(words), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
