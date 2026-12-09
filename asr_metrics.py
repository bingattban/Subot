"""Bounded process-local ASR counters; no media identity or user content."""
from threading import Lock
import math

EVENTS = ("gpu_ok","gpu_failed","gpu_cooldown","cpu_ok","cpu_failed",
          "gpu_cache","cpu_cache","batched_ok","batched_failed","batched_memory_skip","normalized_retry")


class ASRMetrics:
    def __init__(self):
        self.lock=Lock()
        self.values={event:[0,0.0,0.0] for event in EVENTS}

    def record(self,event,seconds=0,elapsed=0):
        if event not in EVENTS or any(type(v) not in (int,float) or not math.isfinite(v)
                                      or not 0<=v<=86400 for v in (seconds,elapsed)):
            return
        with self.lock:
            row=self.values[event]
            row[0]+=1
            row[1]+=seconds
            row[2]+=elapsed

    def snapshot(self):
        with self.lock:
            return {event:tuple(values) for event,values in self.values.items()}

    def render(self):
        rows=self.snapshot()
        lines=["ASR منذ بدء التشغيل (مسار التفريغ المجزأ فقط):"]
        for event,label in (("gpu_ok","GPU ناجح"),("cpu_ok","CPU ناجح"),
                            ("batched_ok","CPU دفعي ناجح")):
            count,audio,elapsed=rows[event]
            lines.append(f"{label}: {count} | صوت {audio:.1f}s | معالجة {elapsed:.1f}s"
                         +(f" | RTF {elapsed/audio:.3f}" if audio>0 else ""))
        lines.append(f"GPU فشل: {rows['gpu_failed'][0]} | CPU أثناء تهدئة GPU: {rows['gpu_cooldown'][0]}")
        lines.append(f"CPU فشل: {rows['cpu_failed'][0]} | دفعي فشل: {rows['batched_failed'][0]}")
        lines.append(f"تجاوز الدفعي بعد نفاد الذاكرة: {rows['batched_memory_skip'][0]}")
        lines.append(f"استرجاع نقاط الحفظ GPU: {rows['gpu_cache'][0]} | CPU: {rows['cpu_cache'][0]}")
        lines.append(f"إعادة تجهيز PCM: {rows['normalized_retry'][0]}")
        return lines


asr_metrics=ASRMetrics()
