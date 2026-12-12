"""Ephemeral, owner-scoped status. No URLs or subtitle content retained."""
from dataclasses import dataclass, field
import math
import time
import logging
import secrets
from runtime_safety import runtime_events

logger = logging.getLogger(__name__)

STAGES = {
    'queued': 'في الانتظار', 'validate': 'التحقق من الرابط',
    'metadata': 'استخراج معلومات الفيديو', 'arabic': 'البحث عن ترجمة عربية',
    'foreign': 'البحث عن ترجمة أجنبية', 'download': 'تحميل الصوت',
    'model': 'تجهيز Whisper', 'transcribe': 'التفريغ الصوتي',
    'prepare_translation': 'تجهيز التعريب', 'translate': 'التعريب',
    'output': 'إنشاء الملفات', 'cache': 'استرجاع الكاش',
    'send': 'إرسال الملفات', 'done': 'اكتملت المهمة',
    'failed': 'لم تكتمل المهمة',
}
ENGINES = {'CPU / Faster-Whisper', 'ZeroGPU / Whisper', 'OPUS-MT', 'NLLB-200', 'Argos',
           'القاموس الشخصي', 'القاموس العام', 'OpenSubtitles', 'ذاكرة الترجمة',
           'دفعات محفوظة', 'ترجمة عربية جاهزة', 'كاش الملفات', 'تفريغ محفوظ'}

def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) and n >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None

def duration(seconds):
    n = int(number(seconds) or 0)
    h, r = divmod(n, 3600)
    m, s = divmod(r, 60)
    return f'{h}:{m:02d}:{s:02d}'

@dataclass
class JobStatus:
    owner: str | None
    clock: object = time.monotonic
    created: float = field(init=False)
    started: float | None = None
    stage: str = 'queued'
    percent: int | None = None
    engines: set = field(default_factory=set)
    trace: str = field(default_factory=lambda: secrets.token_hex(6), init=False, repr=False)
    _stage_started: float = field(init=False, repr=False)
    _logged_bucket: int = field(default=-1, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)
    _stage_times: dict = field(default_factory=dict, init=False, repr=False)
    _failed_from: str | None = field(default=None, init=False, repr=False)

    def __post_init__(self):
        self.created = self.clock()
        self._stage_started = self.created
        logger.info("Video job %s stage=queued", self.trace)

    def activate(self):
        if self._closed or self.started is not None:
            return
        self.started = self.clock()
        self.note('validate')

    def _accumulate_stage(self, now):
        # Terminal UI/cleanup time is not processing or delivery time.
        if self.stage in ("done", "failed"):
            return
        elapsed = now - self._stage_started
        if math.isfinite(elapsed) and elapsed >= 0:
            self._stage_times[self.stage] = self._stage_times.get(self.stage, 0.0) + elapsed

    def note(self, stage, percent=None, engines=()):
        if self._closed:
            return
        # Only log known stage identifiers, finite progress and elapsed time.
        # The random trace is unrelated to the URL, title or Telegram identity.
        stage = stage if isinstance(stage, str) and stage in STAGES else 'validate'
        now = self.clock()
        if stage != self.stage:
            if stage == "failed":
                self._failed_from = self.stage if self.stage not in ("done", "failed") else None
            self._accumulate_stage(now)
            logger.info("Video job %s stage=%s ended elapsed=%.2fs next=%s",
                        self.trace, self.stage, max(0, now-self._stage_started), stage)
            self._stage_started = now
            self._logged_bucket = -1
            logger.info("Video job %s stage=%s started", self.trace, stage)
        self.stage = stage
        n = number(percent)
        self.percent = min(100, int(n)) if n is not None else None
        self.engines.update(e for e in engines if isinstance(e, str) and e in ENGINES)
        if self.percent is not None:
            bucket = self.percent // 10
            if bucket > self._logged_bucket:
                self._logged_bucket = bucket
                logger.info("Video job %s stage=%s progress=%d%% elapsed=%.2fs",
                            self.trace, self.stage, self.percent, max(0, now-self._stage_started))

    def finish(self):
        if self._closed:
            return
        self._closed = True
        self._accumulate_stage(self.clock())
        outcome = self.stage if self.stage in ("done", "failed") else "ended_without_completion"
        state = {"done": "ok", "failed": "failed"}.get(outcome, "partial")
        # Aggregate repeated stage visits once per finished job, not per
        # progress callback. Outcome describes the job, not each stage.
        for stage, elapsed in self._stage_times.items():
            runtime_events.record("video", "job_stage_timing", state,
                                  detail="job_stage_" + stage, elapsed=elapsed)
        # Report the stage observed immediately before an incomplete job was
        # marked failed. This is not a root cause or proof of an exception.
        if outcome == "failed" and self._failed_from is not None:
            runtime_events.record("video", "job_failure_stage", "failed",
                                  detail="job_stage_" + self._failed_from)
        logger.info("Video job %s outcome=%s final_stage=%s elapsed=%.2fs stage_elapsed=%.2fs",
                    self.trace, outcome, self.stage, max(0,self.elapsed()),
                    max(0,self.clock()-self._stage_started))
    def event(self, payload):
        self.note(payload.get('stage'), payload.get('percent'), payload.get('engines') or ())
    def elapsed(self):
        return self.clock() - (self.started if self.started is not None else self.created)
    def queued_elapsed(self):
        end = self.started if self.started is not None else self.clock()
        return max(0, end - self.created)

    def render(self):
        lines = [f'الحالة: {STAGES[self.stage]}']
        if self.percent is not None:
            lines.append(f'تقدم المرحلة: {self.percent}%')
        lines.append(('وقت الانتظار: ' if self.started is None else 'وقت المعالجة المنقضي: ') + duration(self.elapsed()))
        if self.started is not None:
            lines.append('وقت الانتظار قبل المعالجة: ' + duration(self.queued_elapsed()))
        if self.engines:
            lines.append('المسارات المستخدمة: ' + '، '.join(sorted(self.engines)))
        return '\n'.join(lines)

class JobRegistry:
    def __init__(self):
        self.jobs = []
    def add(self, owner):
        item = JobStatus(owner)
        self.jobs.append(item)
        return item
    def remove(self, item):
        item.finish()
        self.jobs = [j for j in self.jobs if j is not item]
    def render(self, owner):
        jobs = [j for j in self.jobs if owner is not None and j.owner == owner]
        active = next((j for j in jobs if j.started is not None), None)
        waiting = [j for j in jobs if j.started is None]
        lines = ['📊 حالة طلباتك', active.render() if active else 'لا توجد مهمة قيد المعالجة تخصك.', f'طلباتك المنتظرة: {len(waiting)}']
        if waiting:
            lines.append('أقدم طلب: ' + duration(max(j.queued_elapsed() for j in waiting)) + ' في الانتظار')
        return '\n'.join(lines)
