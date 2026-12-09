from collections import defaultdict, deque
from contextlib import contextmanager
from math import ceil
from threading import Lock
from time import perf_counter


@contextmanager
def measure(timings, name):
    started = perf_counter()
    try:
        yield
    finally:
        if timings is not None:
            timings[name] = (perf_counter() - started) * 1000


class CameraLoadMetrics:
    def __init__(self, window=30):
        self.window = window
        self._inputs = deque(maxlen=4096)
        self._outputs = deque(maxlen=4096)
        self._started = None
        self._lock = Lock()

    def received(self, when, *, dropped):
        with self._lock:
            if self._started is None:
                self._started = when
            self._inputs.append((when, dropped))

    def finished(self, when, timings, *, fresh, people):
        # Only the analysis thread writes outputs and publishes snapshots.
        self._outputs.append((when, timings, fresh, people))

    def snapshot(self, now):
        cutoff = now - self.window
        with self._lock:
            while self._inputs and self._inputs[0][0] <= cutoff:
                self._inputs.popleft()
            received = len(self._inputs)
            dropped = sum(dropped for _, dropped in self._inputs)
            seconds = min(self.window, now - self._started) if self._started is not None else 0
        while self._outputs and self._outputs[0][0] <= cutoff:
            self._outputs.popleft()
        processed = len(self._outputs)
        fresh_frames = sum(fresh for _, _, fresh, _ in self._outputs)
        stages = defaultdict(list)
        people_total = 0
        for _, timings, _, people in self._outputs:
            people_total += people
            for name, duration in timings.items():
                stages[name].append(duration)
        stage_metrics = {}
        for name, durations in stages.items():
            durations.sort()
            stage_metrics[name] = {"samples": len(durations),
                                   "p95_ms": round(durations[ceil(.95 * len(durations)) - 1], 2),
                                   "ms_per_frame": round(sum(durations) / processed, 2)}
        return {"window_seconds": round(seconds, 2), "received_frames": received,
                "processed_frames": processed, "fresh_frames": fresh_frames, "dropped_frames": dropped,
                "received_fps": round(received / seconds, 2) if seconds else 0,
                "processed_fps": round(processed / seconds, 2) if seconds else 0,
                "fresh_fps": round(fresh_frames / seconds, 2) if seconds else 0,
                "drop_percent": round(100 * dropped / received, 1) if received else 0,
                "mean_people": round(people_total / processed, 2) if processed else 0,
                "stages": stage_metrics}
