import sys

from faster_whisper import WhisperModel

if __name__ == "__main__":
    wav = sys.argv[1]
    model_dir = sys.argv[2]
    model = WhisperModel(model_dir, device="cpu", compute_type="int8", local_files_only=True)
    segments, _ = model.transcribe(
        wav,
        language="zh",
        beam_size=2,
        vad_filter=True,
        condition_on_previous_text=False,
    )
    print("".join(seg.text for seg in segments), end="")
