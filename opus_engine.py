"""Optional local Marian/OPUS-MT inference with CTranslate2. No post-editing."""
import hashlib
import logging
from pathlib import Path
from threading import RLock

logger = logging.getLogger(__name__)


class OpusEngine:
    """Trusted local English→Arabic CT2 model plus its original tokenizer.

    If a configured engine fails, disable it for this process. The caller
    handles fallback without caching fallback results as OPUS translations.
    """
    def __init__(self, directory=None, threads=2, beam=4):
        self.directory = Path(directory).resolve() if directory else None
        self.threads = threads
        self.beam = beam
        self.revision = 'off'
        self.failed = False
        self._lock = RLock()
        self._translator = None
        self._tokenizer = None
        if not self.directory or not self.directory.exists():
            return
        try:
            required = ('model.bin', 'config.json', 'tokenizer_config.json',
                        'source.spm', 'target.spm', 'vocab.json')
            if not all((self.directory / name).is_file() for name in required):
                raise ValueError('incomplete model directory')
            # Hash model and tokenizer contents, not just the directory name.
            digest = hashlib.sha256(f'ct2-marian-v2:ara:{beam}'.encode())
            for path in sorted(self.directory.iterdir()):
                if not path.is_file():
                    continue
                digest.update(path.name.encode() + b'\0')
                with path.open('rb') as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                        digest.update(chunk)
            self.revision = digest.hexdigest()
        except (OSError, ValueError):
            logger.warning('OPUS-MT files unavailable; using Argos')

    def supports(self, source):
        return source == 'en' and self.revision != 'off' and not self.failed

    def _load(self):
        import ctranslate2
        from transformers import MarianTokenizer
        self._tokenizer = MarianTokenizer.from_pretrained(str(self.directory), local_files_only=True)
        if '>>ara<<' not in self._tokenizer.get_vocab():
            raise ValueError('missing Arabic target language token')
        self._translator = ctranslate2.Translator(str(self.directory), device='cpu',
                                                 compute_type='int8', intra_threads=self.threads,
                                                 inter_threads=1)

    def translate_batch(self, texts):
        """Return one output or None (fallback) per input; never truncate input."""
        with self._lock:
            if not self.supports('en'):
                return [None] * len(texts)
            try:
                if self._translator is None:
                    self._load()
                tokenizer = self._tokenizer
                encoded = [tokenizer.convert_ids_to_tokens(tokenizer.encode(">>ara<< " + t, truncation=False)) for t in texts]
                # Marian has a finite positional window; send longer cues to Argos.
                limit = min(512, int(tokenizer.model_max_length))
                eligible = [(i, tokens) for i, tokens in enumerate(encoded) if 0 < len(tokens) <= limit]
                output = [None] * len(texts)
                if not eligible:
                    return output
                results = self._translator.translate_batch([tokens for _, tokens in eligible],
                    beam_size=self.beam, max_input_length=0, max_decoding_length=512,
                    return_end_token=True)
                if len(results) != len(eligible):
                    raise RuntimeError('OPUS-MT batch length mismatch')
                for (i, _), result in zip(eligible, results):
                    tokens = result.hypotheses[0]
                    # A missing EOS can indicate a length-limited incomplete result.
                    if not tokens or tokens[-1] != tokenizer.eos_token or len(tokens) >= 512:
                        continue
                    translated = tokenizer.decode(tokenizer.convert_tokens_to_ids(tokens), skip_special_tokens=True)
                    if isinstance(translated, str) and translated.strip():
                        output[i] = translated.strip()
                return output
            except Exception:
                self.failed = True
                self._translator = self._tokenizer = None
                logger.warning('OPUS-MT inference failed; using Argos for this process')
                return [None] * len(texts)
