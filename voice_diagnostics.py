"""Bounded, local event history for voice switching. Audio threads never write files."""
import collections
import datetime
import logging
import threading
import time


logger = logging.getLogger(__name__)


class VoiceDiagnostics:
    def __init__(self):
        self.lock = threading.Lock()
        self.entries = collections.deque(maxlen=120)
        self.sequence = 0
        self.last_written = 0
        self.last_console_event = 0
        self.last_report = {}
        self.file_error = ""

    def record(self, stage, message, *, throttle=None):
        with self.lock:
            if throttle:
                now = time.monotonic_ns()
                previous = self.last_report.get(throttle)
                if previous is not None and now - previous < 5_000_000_000:
                    return
                self.last_report[throttle] = now
            self.sequence += 1
            self.entries.append({"id": self.sequence, "time": time.time(),
                                 "stage": stage, "message": " ".join(message.split())[:350]})

    def snapshot(self):
        with self.lock:
            return {"entries": list(self.entries), "file_error": self.file_error}

    def flush(self, path):
        # One writer per service. Copy the records before doing filesystem I/O.
        with self.lock:
            batch = [e for e in self.entries if e["id"] > self.last_written]
        if not batch:
            return
        try:
            lines = []
            if batch[0]["id"] > self.last_written + 1:
                lines.append("[Log] Earlier events exceeded the in-memory buffer.\n")
            for entry in batch:
                stamp = datetime.datetime.fromtimestamp(entry["time"]).astimezone().isoformat(timespec="milliseconds")
                line = f'{stamp} [{entry["stage"]}] {entry["message"]}'
                lines.append(line + "\n")
                if entry["id"] > self.last_console_event:
                    logger.info("%s", line)
                    self.last_console_event = entry["id"]
            content = "".join(lines).encode("utf-8", errors="replace")
            if path.exists() and path.stat().st_size + len(content) > 256 * 1024:
                path.replace(path.with_suffix(".log.1"))
            with path.open("ab") as log:
                log.write(content)
            self.last_written = batch[-1]["id"]
            error = ""
        except OSError:
            error = "Could not write voice-debug.log. The recent events are still available here."
        with self.lock:
            self.file_error = error

    def run(self, path, stop_event):
        while not stop_event.wait(0.5):
            self.flush(path)
        self.flush(path)
