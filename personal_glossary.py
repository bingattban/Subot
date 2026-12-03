"""Owner-reviewed, case-sensitive exact sentences; never replace substrings."""
import hashlib
import json
import re
from pathlib import Path

class PersonalGlossary:
    def __init__(self, path):
        self.entries = {}
        path = Path(path)
        raw = path.read_bytes() if path.exists() else b'{"languages":{}}'
        self.revision = hashlib.sha256(raw).hexdigest()
        data = json.loads(raw.decode('utf-8-sig'))
        languages = data['languages']
        if not isinstance(languages, dict):
            raise ValueError('languages must be a JSON object')
        for lang, phrases in languages.items():
            if not re.fullmatch(r'[a-z]{2,3}', lang) or lang == 'ar' or not isinstance(phrases, dict):
                raise ValueError(f'Invalid glossary language: {lang}')
            for source, target in phrases.items():
                if not isinstance(target, str) or not source.strip() or not target.strip():
                    raise ValueError(f'Empty/invalid glossary entry: {lang}')
                key = (lang, self.normalize(source))
                normalized = self.normalize(target)
                if key in self.entries and self.entries[key] != normalized:
                    raise ValueError(f'Conflicting glossary entry: {lang}')
                self.entries[key] = normalized
    @staticmethod
    def normalize(text):
        return ' '.join(text.split())
    def lookup(self, text, lang):
        return self.entries.get((lang, self.normalize(text)))
