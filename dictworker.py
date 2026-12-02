"""Dictation worker: records from the default microphone and turns the speech into text, all on this PC.

Started by the dashboard server the first time the mic button is used:

    uv run --python 3.12 --with faster-whisper==… --with sounddevice==… python dictworker.py <model folder>

Protocol: one JSON line per request on stdin -> {"cmd": "start" | "poll" | "stop" | "send" | "cancel"}; one JSON line back
on stdout: {"ok": true} for start/cancel, {"ok": true, "text": "..."} for poll (the text so far) and stop (the
final text), or {"ok": false, "error": "..."}.
While recording, a background loop keeps turning the newest audio into text, so the page can show the words
about a second after they're said: finished sentences are kept ("committed") and only the audio after them is
listened to again.
The speech model (Whisper "base", ~140 MB, downloaded once into the model folder) loads in the background
while the user is already talking; "stop" waits for it. Nothing is sent anywhere: the audio stays in memory
and is dropped after it's turned into text. The worker exits when the server goes away (stdin closes) or
after 15 idle minutes (the model holds ~300 MB of memory).
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

OUT = sys.stdout
sys.stdout = sys.stderr  # libraries may print: keep the reply channel clean

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

import numpy as np  # noqa: E402
import sounddevice as sd  # noqa: E402

MODEL = "base"
RATE = 16000                 # what the model wants
MAX_SECONDS = 300            # one recording never grows past this
IDLE_EXIT = 15 * 60
# a few words the model should expect, so part talk isn't misheard ("PETG", not "pet G")
HINT = "Notes for a 3D-printed part in Bambu Studio: Skadis pegboard, PETG, PLA, STL, mm."

model = None
model_error = ""
model_ready = threading.Event()
model_lock = threading.Lock()
stream = None
chunks: list = []
samples = 0
rec_id = 0          # goes up on every start/stop/cancel: tells an older live loop to end
live_thread = None
final_text = ""     # sentences that won't change any more
tail_text = ""      # the newest words: may still change as more is said
committed = 0       # samples already turned into final_text
heard = 0           # samples the live loop has listened to (final_text + tail_text cover the audio up to here)
last_used = time.time()


def load_model(folder: str) -> None:
    global model, model_error
    try:
        from faster_whisper import WhisperModel
        model = WhisperModel(MODEL, device="cpu", compute_type="int8", download_root=folder)
    except Exception as e:  # noqa: BLE001 - reported to the user on "stop"
        model_error = str(e)[:300] or type(e).__name__
    model_ready.set()


def on_audio(indata, frames, when, status) -> None:
    global samples
    if samples < RATE * MAX_SECONDS:
        chunks.append(indata[:, 0].copy())
        samples += frames


def close_stream() -> None:
    global stream
    s, stream = stream, None
    if s is not None:
        try:
            s.stop()
            s.close()
        except Exception:  # noqa: BLE001 - the microphone went away mid-recording
            pass


def audio_so_far():
    parts = list(chunks)  # the microphone thread keeps appending
    return np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)


def transcribe(audio, beam: int) -> list:
    """[(start second, end second, text), ...] for each stretch of speech in `audio`."""
    with model_lock:
        # temperature 0 only: no slow second and third tries when the model is unsure of a stretch
        segments, _ = model.transcribe(audio, beam_size=beam, vad_filter=True, condition_on_previous_text=False,
                                       temperature=0.0,
                                       initial_prompt=HINT)
        return [(s.start, s.end, s.text.strip()) for s in segments if s.text.strip()]


def join(*texts) -> str:
    return " ".join(t for t in texts if t).strip()


def live_loop(my_id: int) -> None:
    """While recording: listen again to everything after the last committed sentence, about once a second."""
    global final_text, tail_text, committed
    model_ready.wait()
    while rec_id == my_id and model is not None:
        base = committed
        tail = audio_so_far()[base:]
        seconds = len(tail) / RATE
        if seconds < 0.6:
            time.sleep(0.2)
            continue
        try:
            segs = transcribe(tail, 1)
        except Exception:  # noqa: BLE001 - try again with more audio
            time.sleep(0.5)
            continue
        if rec_id != my_id:
            return
        global heard
        heard = base + len(tail)
        # Keep ("commit") everything up to the last real pause and never listen to it again. Only at a pause:
        # cutting the audio in the middle of a sentence makes the model mishear the rest.
        n, cut = 0, 0.0  # how many stretches to keep, and where the kept audio ends (seconds into the tail)
        for i, (_, end, _) in enumerate(segs):
            gap = (segs[i + 1][0] if i + 1 < len(segs) else seconds) - end
            if gap >= (0.5 if i + 1 < len(segs) else 1.2):
                n, cut = i + 1, end + min(gap / 2, 0.3)
        if seconds > 28 and n == 0 and len(segs) > 1:  # half a minute without a pause: keep all but the newest
            n, cut = len(segs) - 1, segs[-2][1]
        if n:
            final_text = join(final_text, *(t for _, _, t in segs[:n]))
            committed += int(cut * RATE)
        tail_text = join(*(t for _, _, t in segs[n:]))
        time.sleep(0.15)


def end_recording() -> None:
    global rec_id, live_thread
    rec_id += 1
    close_stream()
    t, live_thread = live_thread, None
    if t is not None:
        t.join()


def start() -> dict:
    global stream, samples, final_text, tail_text, committed, live_thread
    end_recording()
    chunks.clear()
    samples, final_text, tail_text, committed = 0, "", "", 0
    global heard
    heard = 0
    try:
        stream = sd.InputStream(samplerate=RATE, channels=1, dtype="float32", callback=on_audio)
        stream.start()
    except Exception as e:  # noqa: BLE001
        stream = None
        return {"ok": False, "error": "No microphone could be opened. Check that one is plugged in and that Windows "
                                      "lets desktop apps use it (Settings > Privacy & security > Microphone). "
                                      f"({str(e)[:120]})"}
    live_thread = threading.Thread(target=live_loop, args=(rec_id,), daemon=True)
    live_thread.start()
    return {"ok": True}


def poll() -> dict:
    return {"ok": True, "text": join(final_text, tail_text), "rec": stream is not None, "ready": model_ready.is_set()}


def stop() -> dict:
    global final_text, tail_text
    if stream is None:
        return {"ok": True, "text": ""}
    end_recording()
    tail = audio_so_far()[committed:]
    chunks.clear()
    model_ready.wait()
    if model is None:
        return {"ok": False, "error": "The speech model couldn't be loaded (the first use downloads it, so check "
                                      f"your internet connection). ({model_error})"}
    if len(tail) >= RATE * 0.3:
        try:  # the last words once more, carefully
            final_text = join(final_text, *(t for _, _, t in transcribe(tail, 5)))
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"Couldn't turn that into text. ({str(e)[:160]})"}
    tail_text = ""
    return {"ok": True, "text": final_text}


def has_speech(audio) -> bool:
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        return bool(get_speech_timestamps(audio, VadOptions()))
    except Exception:  # noqa: BLE001 - can't tell: listen to it properly
        return True


def send() -> dict:
    """Send was pressed while recording: answer at once with what was already heard if nothing was said since the
    live loop's last pass (the usual case: you stop talking, then click Send). Otherwise a quick final listen."""
    global rec_id, live_thread, tail_text, final_text
    if stream is None or model is None or not model_ready.is_set():
        return stop()
    rec_id += 1  # the live loop ends at its next check without touching the text; no waiting for it
    close_stream()
    live_thread = None
    rest = audio_so_far()[heard:]
    text = join(final_text, tail_text)
    if len(rest) < RATE * 0.3 or not has_speech(rest):
        chunks.clear()
        final_text, tail_text = text, ""
        return {"ok": True, "text": text}
    tail = audio_so_far()[committed:]
    chunks.clear()
    try:
        final_text = join(final_text, *(t for _, _, t in transcribe(tail, 1)))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"Couldn't turn that into text. ({str(e)[:160]})"}
    tail_text = ""
    return {"ok": True, "text": final_text}


def cancel() -> dict:
    end_recording()
    chunks.clear()
    return {"ok": True}


def idle_watch() -> None:
    while True:
        time.sleep(30)
        if stream is None and time.time() - last_used > IDLE_EXIT:
            os._exit(0)


def main() -> None:
    global last_used
    folder = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.expanduser("~"), ".cache", "cadparts-speech")
    threading.Thread(target=load_model, args=(folder,), daemon=True).start()
    threading.Thread(target=idle_watch, daemon=True).start()
    for line in sys.stdin:
        last_used = time.time()
        try:
            cmd = json.loads(line).get("cmd")
        except ValueError:
            cmd = None
        reply = start() if cmd == "start" else poll() if cmd == "poll" else stop() if cmd == "stop" else send() if cmd == "send" \
            else cancel() if cmd == "cancel" else {"ok": False, "error": "unknown command"}
        last_used = time.time()
        OUT.write(json.dumps(reply) + "\n")
        OUT.flush()
    close_stream()  # the server is gone


if __name__ == "__main__":
    main()
