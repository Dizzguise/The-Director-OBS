"""Find timed scene cues in overlapping windows of local microphone audio."""
from collections import deque
from dataclasses import dataclass
from queue import Queue
import re
import unicodedata


def normalize(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(re.findall(r"[^\W_]+(?:['’][^\W_]+)?", text))


def segments_confident(segments, config):
    return bool(segments) and all(s.avg_logprob >= config["min_avg_logprob"] and
                                  s.no_speech_prob <= config["max_no_speech_prob"] for s in segments)


def cue_matches(words, mappings, *, final):
    """Scan in speech order, preferring the longest cue at the same word."""
    phrases = [(normalize(m["phrase"]).split(), m) for m in mappings]
    phrases.sort(key=lambda pair: len(pair[0]), reverse=True)
    index = 0
    while index < len(words):
        for phrase, mapping in phrases:
            end = index + len(phrase)
            if not phrase or phrase[0] != words[index]:
                continue
            if not final and end >= len(words):
                # The last word can still change. Also hold a shorter cue
                # while these words could become a longer configured cue.
                stable_tail = words[index:-1]
                if phrase[:len(stable_tail)] == stable_tail:
                    return
            if words[index:end] == phrase:
                yield mapping, end
                index = end
                break
        else:
            index += 1


@dataclass
class CueWindow:
    audio: object
    generation: int
    utterance: object
    first_sample: int
    captured_at: float
    final: bool


class RecognitionQueue(Queue):
    """One pending recognition. New audio can supersede its own earlier preview."""
    def __init__(self):
        super().__init__(maxsize=1)

    def offer_window(self, window):
        with self.not_empty:
            if self.queue:
                old = self.queue[0]
                old_generation = old.generation if isinstance(old, CueWindow) else old[1]
                if old_generation == window.generation and (
                        not isinstance(old, CueWindow) or old.utterance is not window.utterance):
                    return False
                self.queue[0] = window
            else:
                self._put(window)
                self.unfinished_tasks += 1
                self.not_empty.notify()
            return True


class CueBuffer:
    """Capture continues while the worker decodes a snapshot of recent frames."""
    def __init__(self, engine, np):
        self.engine, self.np = engine, np
        self.frames = deque(maxlen=engine.MAX_UTTERANCE_SAMPLES // engine.FRAME)
        self.reset()

    def reset(self):
        self.frames.clear()
        self.utterance = None
        self.samples = self.voiced = self.silence = self.since_check = 0

    def feed(self, samples, loud, generation, now):
        self.frames.append(samples)
        count = len(samples)
        if self.utterance is None:
            if not loud:
                if len(self.frames) > 10:
                    self.frames.popleft()
                return
            self.utterance = object()
            self.samples = (len(self.frames) - 1) * count
            self.engine.controller.diagnostics.record("Input", "Speech crossed the voice threshold.", throttle="speech-start")
        self.samples += count
        self.since_check += count
        if loud:
            self.voiced += count
            self.silence = 0
        else:
            self.silence += count
        final = self.silence >= self.engine.SILENCE_SAMPLES
        if self.voiced >= self.engine.MIN_VOICED_SAMPLES and (final or self.since_check >= self.engine.RATE * 0.36):
            audio = self.np.concatenate(self.frames)
            window = CueWindow(audio, generation, self.utterance, self.samples - len(audio), now, final)
            if self.engine.jobs.offer_window(window):
                self.engine.controller.diagnostics.record("Speech", "Checking ongoing speech for scene cues.", throttle="cue-window")
            elif final:
                self.engine.controller.diagnostics.record("Speech", "Recognition busy. Dropped the final cue window.")
            self.since_check = 0
        if final:
            if self.voiced < self.engine.MIN_VOICED_SAMPLES:
                self.engine.controller.diagnostics.record(
                    "Input", f"Too little voiced audio ({self.voiced / self.engine.RATE:.2f} s).", throttle="too-short")
            self.reset()


class CueRecognizer:
    def __init__(self, controller, model, rate):
        self.controller, self.model, self.rate = controller, model, rate
        self.utterance = None
        self.consumed = 0

    def recognize(self, window, config):
        if self.utterance is not window.utterance:
            self.utterance, self.consumed = window.utterance, 0
        # Never feed a previously matched phrase back into the recognizer, even
        # with cooldown zero or when Whisper revises timestamps in later windows.
        first = max(window.first_sample, self.consumed)
        audio = window.audio[first - window.first_sample:]
        if len(audio) < self.rate * 0.3:
            return
        segments, _ = self.model.transcribe(audio, language="en", beam_size=1, temperature=0,
                                           word_timestamps=True, condition_on_previous_text=False)
        segments = list(segments)
        transcript = " ".join(s.text.strip() for s in segments)
        confident = segments_confident(segments, config)
        if segments and not confident:
            self.controller.diagnostics.record(
                "Speech", f'Cue window below confidence limits. Lowest log probability {min(s.avg_logprob for s in segments):.2f} '
                f'(minimum {config["min_avg_logprob"]:g}). Highest no-speech probability {max(s.no_speech_prob for s in segments):.2f} '
                f'(maximum {config["max_no_speech_prob"]:g}).', throttle="cue-confidence")
        tokens, ends = [], []
        for segment in segments:
            for word in segment.words or ():
                parts = normalize(word.word).split()
                tokens.extend(parts)
                ends.extend([word.end] * len(parts))
        matched = False
        if confident:
            for mapping, end in cue_matches(tokens, config["mappings"], final=window.final):
                offset = round(ends[end - 1] * self.rate)
                if not 0 < offset <= len(audio):
                    continue
                self.consumed = first + offset
                ended = window.captured_at - (len(audio) - offset) / self.rate
                self.controller.process(mapping["phrase"], window.generation, ended, heard=transcript)
                matched = True
        if not matched:
            self.controller.process("", window.generation, window.captured_at, confident, heard=transcript)
