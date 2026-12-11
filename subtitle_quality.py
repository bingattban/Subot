"""Conservative subtitle validation and context grouping (no content filtering)."""
import re
import unicodedata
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

def context_groups(blocks: Iterable, enabled=True, protected=None):
    """Join adjacent unfinished cues conservatively. No invented sub-cue alignment.
    Preserve outer timestamps; stop at explicit dialogue boundaries, protected
    phrases and overlaps.
    Limits here govern sentence grouping, not video length or processing time.
    """
    current = None
    for timing, lines in blocks:
        start, end = timing_parts(timing)
        text = ' '.join(lines).strip()
        if not text:
            continue
        # A speaker change can be on the second line of a cue; flattening
        # before checking would conceal it. Do not absorb approved phrases.
        boundary = enabled and (any(re.match(r'^[-–—\[<(♪♫]|\w{1,20}:\s', line.strip())
                                    for line in lines)
                                or (protected is not None and protected(text)))
        if current:
            prev_timing, prev_text, prev_start, prev_end, count, prev_boundary = current
            continuation = (enabled and not boundary and not prev_boundary and count < 3 and 0 <= start-prev_end <= 350
                and end-prev_start <= 6500 and len(prev_text)+len(text) <= 150
                and not re.search(r'[.!?؟…:]["\'”’»)}\]]*
                and not re.search(r'\n|<[^>]+>', prev_text+' '+text)
                and bool(re.match(r'^[a-z]', text)))
            if continuation:
                combined = prev_text+' '+text
                # A phrase can become an exact glossary entry only after two
                # unfinished cues have joined. Freeze it before another cue
                # can erase that exact match. Individual protected cues still
                # retain their original timings.
                combined_boundary = protected is not None and bool(protected(combined))
                current = (prev_timing.split('-->')[0].strip()+' --> '+timing.split('-->')[1].strip(),
                           combined, prev_start, end, count+1, combined_boundary)
                continue
            yield prev_timing, prev_text, count
        current = (timing, text, start, end, 1, boundary)
    if current:
        yield current[0], current[1], current[4]


# Invalidate older translated outputs and batch checkpoints, not raw ASR.
TRANSLATION_VALIDATION_REVISION = "arabic-output-guard-v2-context-glossary"


def usable_translation(source_text, translated, source_lang):
    """Reject empty/invalid output and unmistakable long non-Arabic echoes.

    This is a fallback gate, not language identification or linguistic editing.
    Keep names, acronyms, numbers, short interjections, and mixed Arabic text.
    Approved user glossaries remain authoritative in the caller.
    """
    if not isinstance(translated, str) or not translated.strip():
        return False
    if not isinstance(source_text, str) or not source_text.strip() or source_lang == "ar":
        return True
    if any(unicodedata.category(c) in {"Cc", "Cs"} and c not in "\t\r\n" for c in translated):
        return False
    def words(value):
        # Ignore cosmetic punctuation/case/spacing, but retain word boundaries.
        value = unicodedata.normalize("NFKC", value).casefold()
        return "".join(c if c.isalnum() else " " for c in value).split()
    original = words(source_text)
    target = words(translated)
    if not target:
        # Punctuation-only cues are legitimate when the input is also nonverbal.
        return not original
    if original != target:
        return True
    letters = [c for word in target for c in word if c.isalpha()]
    if any("ARABIC" in unicodedata.name(c, "") for c in letters):
        return True
    cjk = sum(any(script in unicodedata.name(c, "") for script in
                  ("CJK", "HIRAGANA", "KATAKANA", "HANGUL")) for c in letters)
    if cjk >= 8 or (len(target) >= 4 and len(letters) >= 16):
        return False
    return True
, prev_text)
                and not re.search(r'\n|<[^>]+>', prev_text+' '+text)
                and bool(re.match(r'^[a-z]', text)))
            if continuation:
                current = (prev_timing.split('-->')[0].strip()+' --> '+timing.split('-->')[1].strip(),
                           prev_text+' '+text, prev_start, end, count+1, False)
                continue
            yield prev_timing, prev_text, count
        current = (timing, text, start, end, 1, boundary)
    if current:
        yield current[0], current[1], current[4]


# Invalidate older translated outputs and batch checkpoints, not raw ASR.
TRANSLATION_VALIDATION_REVISION = "arabic-output-guard-v1"


def usable_translation(source_text, translated, source_lang):
    """Reject empty/invalid output and unmistakable long non-Arabic echoes.

    This is a fallback gate, not language identification or linguistic editing.
    Keep names, acronyms, numbers, short interjections, and mixed Arabic text.
    Approved user glossaries remain authoritative in the caller.
    """
    if not isinstance(translated, str) or not translated.strip():
        return False
    if not isinstance(source_text, str) or not source_text.strip() or source_lang == "ar":
        return True
    if any(unicodedata.category(c) in {"Cc", "Cs"} and c not in "\t\r\n" for c in translated):
        return False
    def words(value):
        # Ignore cosmetic punctuation/case/spacing, but retain word boundaries.
        value = unicodedata.normalize("NFKC", value).casefold()
        return "".join(c if c.isalnum() else " " for c in value).split()
    original = words(source_text)
    target = words(translated)
    if not target:
        # Punctuation-only cues are legitimate when the input is also nonverbal.
        return not original
    if original != target:
        return True
    letters = [c for word in target for c in word if c.isalpha()]
    if any("ARABIC" in unicodedata.name(c, "") for c in letters):
        return True
    cjk = sum(any(script in unicodedata.name(c, "") for script in
                  ("CJK", "HIRAGANA", "KATAKANA", "HANGUL")) for c in letters)
    if cjk >= 8 or (len(target) >= 4 and len(letters) >= 16):
        return False
    return True
