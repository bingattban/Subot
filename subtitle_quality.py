"""Conservative subtitle validation and context grouping (no content filtering)."""
import re
from typing import Iterable

STAMP = r'(\d{2,}):([0-5]\d):([0-5]\d),(\d{3})'
TIMING = re.compile(rf'^{STAMP}\s*-->\s*{STAMP}$')

def timing_parts(timing):
    match = TIMING.fullmatch(timing.strip())
    if not match:
        raise ValueError(f'Invalid SRT timing: {timing}')
    vals = tuple(map(int, match.groups()))
    def millis(v):
        h, m, s, ms = v
        return ((h*60+m)*60+s)*1000+ms
    start, end = millis(vals[:4]), millis(vals[4:])
    if end <= start:
        raise ValueError(f'Invalid SRT interval: {timing}')
    return start, end

def context_groups(blocks: Iterable, enabled=True):
    """Join adjacent unfinished cues conservatively. No invented sub-cue alignment.
    Preserve outer timestamps and never merge dialogue/speaker changes or overlaps.
    Limits here govern sentence grouping, not video length or processing time.
    """
    current = None
    for timing, lines in blocks:
        start, end = timing_parts(timing)
        text = ' '.join(lines).strip()
        if not text:
            continue
        if current:
            prev_timing, prev_text, prev_start, prev_end, count = current
            continuation = (enabled and count < 3 and 0 <= start-prev_end <= 350
                and end-prev_start <= 6500 and len(prev_text)+len(text) <= 150
                and not re.search(r'[.!?؟…:]["\'”»)]?$', prev_text)
                and not re.match(r'^[-–—\[<(♪♫]', text)
                and not re.match(r'^[-–—\[<(♪♫]', prev_text)
                and not re.match(r'^\w{1,20}:\s', text)
                and not re.search(r'\n|<[^>]+>', prev_text+' '+text)
                and bool(re.match(r'^[a-z]', text)))
            if continuation:
                current = (prev_timing.split('-->')[0].strip()+' --> '+timing.split('-->')[1].strip(),
                           prev_text+' '+text, prev_start, end, count+1)
                continue
            yield prev_timing, prev_text, count
        current = (timing, text, start, end, 1)
    if current:
        yield current[0], current[1], current[4]
