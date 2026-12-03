"""Ephemeral, owner-scoped status. No URLs or subtitle content retained."""
from dataclasses import dataclass, field
import math
import time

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
    def __post_init__(self):
        self.created = self.clock()
    def activate(self):
        self.started = self.clock()
        self.note('validate')
    def note(self, stage, percent=None, engines=()):
        self.stage = stage if stage in STAGES else 'validate'
        n = number(percent)
        self.percent = min(100, int(n)) if n is not None else None
        self.engines.update(e for e in engines if isinstance(e, str) and e in ENGINES)
    def event(self, payload):
        self.note(payload.get('stage'), payload.get('percent'), payload.get('engines') or ())
    def elapsed(self):
        return self.clock() - (self.started if self.started is not None else self.created)
    def render(self):
        lines = [f'الحالة: {STAGES[self.stage]}']
        if self.percent is not None:
            lines.append(f'تقدم المرحلة: {self.percent}%')
        lines.append(('وقت الانتظار: ' if self.started is None else 'وقت المعالجة المنقضي: ') + duration(self.elapsed()))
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
        self.jobs = [j for j in self.jobs if j is not item]
    def render(self, owner):
        jobs = [j for j in self.jobs if owner is not None and j.owner == owner]
        active = next((j for j in jobs if j.started is not None), None)
        waiting = sum(j.started is None for j in jobs)
        lines = ['📊 حالة طلباتك', active.render() if active else 'لا توجد مهمة قيد المعالجة تخصك.', f'طلباتك المنتظرة: {waiting}']
        if not active and waiting:
            lines.append('أقدم طلب: ' + duration(jobs[0].elapsed()) + ' في الانتظار')
        return '\n'.join(lines)
