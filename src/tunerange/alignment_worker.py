"""Standalone offline forced alignment of user-supplied reference text."""
import json
import sys
from pathlib import Path

def main():
    audio, request, output, model_path = map(Path, sys.argv[1:])
    import stable_whisper
    import torch
    torch.set_num_threads(3)
    model = stable_whisper.load_faster_whisper(str(model_path), device="cpu",
        compute_type="int8", cpu_threads=3, num_workers=1, local_files_only=True)
    payload = json.loads(request.read_text(encoding="utf-8"))
    language = payload["language"]
    if language == "auto":
        from stable_whisper.audio.utils import load_audio
        sample_rate = model.feature_extractor.sampling_rate
        waveform = load_audio(str(audio), sr=sample_rate, verbose=None)
        language, probability, _ = model.detect_language(
            audio=waveform[:sample_rate * 30], language_detection_segments=1)
        if probability < 0.4:
            raise ValueError("Could not confidently detect the lyrics language.")
    result = model.align(str(audio), payload["text"], language=language,
        original_split=True, failure_threshold=None, verbose=None)
    if result is None: return 1
    words = [{"word":w.word.strip(),"start":w.start,"end":w.end,"probability":w.probability}
             for seg in result.segments for w in seg.words]
    output.write_text(json.dumps(words),encoding="utf-8")
    return 0
if __name__ == "__main__":
    sys.exit(main())
