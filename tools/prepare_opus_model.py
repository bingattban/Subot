"""Prepare the official en→ar model from a pinned official safetensors revision."""
import argparse
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = 'Helsinki-NLP/opus-mt-en-ar'
REVISION = 'be6759628ad2192438f2a32c814c35274045d02d'
FILES = ['config.json', 'generation_config.json', 'model.safetensors', 'source.spm',
         'target.spm', 'vocab.json', 'tokenizer_config.json', 'README.md']
COPY = ['source.spm', 'target.spm', 'vocab.json', 'tokenizer_config.json']


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output', type=Path, default=ROOT/'models'/'opus-mt-en-ar')
    p.add_argument('--revision', default=REVISION, help='Immutable Hugging Face commit with safetensors')
    args = p.parse_args()
    output = args.output.resolve()
    if output.exists():
        p.error('Output exists; choose a new directory to avoid overwriting a working model')
    import torch
    from huggingface_hub import HfApi, snapshot_download
    from packaging.version import Version
    from ctranslate2.converters import TransformersConverter
    if Version(torch.__version__.split('+')[0]) < Version('2.6'):
        p.error('PyTorch >=2.6 is required for the supported conversion environment')
    revision = HfApi().model_info(REPO, revision=args.revision, token=False).sha
    if not revision:
        raise RuntimeError('Could not resolve immutable model revision')
    snapshot = snapshot_download(REPO, revision=revision, allow_patterns=FILES, token=False)
    if not (Path(snapshot)/'model.safetensors').is_file():
        raise RuntimeError('Official safetensors weights not found')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.opus-build-', dir=output.parent) as work:
        stage = Path(work)/'model'
        TransformersConverter(snapshot, copy_files=COPY, trust_remote_code=False).convert(str(stage), quantization='int8')
        shutil.copyfile(Path(snapshot)/'README.md', stage/'SOURCE_MODEL.md')
        (stage/'source.json').write_text(json.dumps({'repo': REPO, 'revision': revision, 'license': 'apache-2.0'}, indent=2))
        sys.path.insert(0, str(ROOT))
        from opus_engine import OpusEngine
        engine = OpusEngine(stage)
        results = engine.translate_batch(['Good morning.', 'We are going home.'])
        if len(results) != 2 or not all(isinstance(t, str) and re.search(r"[\u0621-\u064a]", t) for t in results):
            raise RuntimeError('Model smoke test failed; output not published')
        del engine
        stage.rename(output)
    print(f'Model ready: {output}')


if __name__ == '__main__':
    main()
