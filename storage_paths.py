"""Private storage defaults; never purchase or mount storage automatically."""
import os
from pathlib import Path


def default_memory_path(temp_dir, data_dir='/data'):
    data = Path(data_dir)
    if data.is_dir() and os.path.ismount(data) and os.access(data, os.W_OK):
        return data / 'subot' / 'translation_memory.sqlite3'
    return Path(temp_dir) / 'translation_memory.sqlite3'
