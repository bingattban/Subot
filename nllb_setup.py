"""Opt-in NLLB setup for noncommercial research; reuses atomic preparation."""
import os
from pathlib import Path
from opus_setup import OpusSetup, ROOT
from nllb_engine import NllbEngine


def default_nllb_path():
    local = ROOT / 'models' / 'nllb-200-distilled-600M'
    if local.exists():
        return local
    data = Path("/data")
    return data / "subot" / local.name if data.is_dir() and os.path.ismount(data) and os.access(data, os.W_OK) else local


class NllbSetup(OpusSetup):
    scratch_prefix = '.nllb-auto-'

    def __init__(self, path, **kwargs):
        kwargs.setdefault('reserve_bytes', 6 * 1024**3)
        super().__init__(path, **kwargs)

    def _engine(self, path):
        return NllbEngine(path, threads=self.threads)

    def _script(self):
        return ROOT / 'tools' / 'prepare_nllb_model.py'
