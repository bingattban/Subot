"""Experimental noncommercial NLLB conversion from the official pinned revision."""
import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = 'facebook/nllb-200-distilled-600M'
REVISION = 'f8d333a098d19b4fd9a8b18f94170487ad3f821d'
COPY = ['tokenizer.json', 'tokenizer_config.json', 'sentencepiece.bpe.model', 'special_tokens_map.json']
FILES = COPY + ['config.json', 'generation_config.json', 'pytorch_model.bin', 'README.md']


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', required=True, type=Path)
    args = p.parse_args()
    output = args.output.resolve()
    if output.exists():
        p.error('Output already exists')
    # Official revision currently ships pickle-based weights. Force restricted
    # tensor-only loading and never execute remote code. No unpinned fallback.
    os.environ['TORCH_FORCE_WEIGHTS_ONLY_LOAD'] = '1'
    os.environ['HF_HUB_DISABLE_IMPLICIT_TOKEN'] = '1'
    import torch
    from packaging.version import Version
    if Version(torch.__version__.split('+')[0]) < Version('2.6'):
        p.error('PyTorch >= 2.6 is required')
    from huggingface_hub import snapshot_download
    from ctranslate2.converters import TransformersConverter
    snapshot = Path(snapshot_download(REPO, revision=REVISION, allow_patterns=FILES, token=False))
    if not all((snapshot / f).is_file() for f in FILES):
        raise RuntimeError('Official model files incomplete')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.nllb-build-', dir=output.parent) as work:
        stage = Path(work) / 'model'
        TransformersConverter(str(snapshot), copy_files=COPY, trust_remote_code=False).convert(str(stage), quantization='int8')
        shutil.copyfile(snapshot / 'README.md', stage / 'SOURCE_MODEL.md')
        (stage / 'source.json').write_text(json.dumps({'repo': REPO, 'revision': REVISION, 'license': 'cc-by-nc-4.0'}, indent=2))
        sys.path.insert(0, str(ROOT))
        from nllb_engine import NllbEngine
        engine = NllbEngine(stage)
        for lang, source in [('en', 'Good morning.'), ('fr', 'Bonjour.'), ('tr', 'Günaydın.')]:
            result = engine.translate_batch([source], lang)
            if len(result) != 1 or not result[0] or not re.search(r'[\u0621-\u064a]', result[0]):
                raise RuntimeError('NLLB smoke test failed; not published')
        del engine
        stage.rename(output)


if __name__ == '__main__':
    main()
