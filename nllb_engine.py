"""Experimental noncommercial NLLB inference, local CT2 model only."""
import hashlib
import logging
from pathlib import Path
from threading import RLock

logger = logging.getLogger(__name__)
# Only explicitly mapped, unambiguous source codes. Chinese and other ambiguous
# scripts are left to the existing route rather than guessed.
LANGS = dict(en='eng_Latn', fr='fra_Latn', es='spa_Latn', de='deu_Latn',
             it='ita_Latn', pt='por_Latn', ru='rus_Cyrl', tr='tur_Latn',
             ja='jpn_Jpan', ko='kor_Hang', hi='hin_Deva', ur='urd_Arab',
             fa='pes_Arab', id='ind_Latn', vi='vie_Latn', th='tha_Thai',
             nl='nld_Latn', pl='pol_Latn', uk='ukr_Cyrl', sv='swe_Latn',
             el='ell_Grek', he='heb_Hebr', bn='ben_Beng', ro='ron_Latn',
             cs='ces_Latn', hu='hun_Latn', da='dan_Latn', fi='fin_Latn',
             ta='tam_Taml', te='tel_Telu', sw='swh_Latn', bg='bul_Cyrl')
TARGET = 'arb_Arab'


class NllbEngine:
    def __init__(self, directory=None, threads=2, beam=4):
        self.directory = Path(directory).resolve() if directory else None
        self.threads, self.beam = threads, beam
        self.revision, self.failed = 'off', False
        self._lock = RLock()
        self._translator = self._tokenizer = None
        if not self.directory or not self.directory.is_dir():
            return
        try:
            required = ('model.bin', 'config.json', 'tokenizer_config.json', 'tokenizer.json', 'sentencepiece.bpe.model')
            if not all((self.directory / f).is_file() for f in required):
                return
            digest = hashlib.sha256(repr(('nllb-v1', TARGET, beam, sorted(LANGS.items()))).encode())
            for p in sorted(self.directory.iterdir()):
                if p.is_file():
                    digest.update(p.name.encode() + b'\0')
                    with p.open('rb') as stream:
                        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                            digest.update(chunk)
            self.revision = digest.hexdigest()
        except OSError:
            logger.warning('NLLB files unavailable')

    def supports(self, source):
        return source in LANGS and self.revision != 'off' and not self.failed

    def _load(self):
        import ctranslate2
        from transformers import AutoTokenizer
        self._tokenizer = AutoTokenizer.from_pretrained(str(self.directory), local_files_only=True,
                                                         trust_remote_code=False, src_lang=LANGS['en'])
        self._translator = ctranslate2.Translator(str(self.directory), device='cpu', compute_type='int8',
                                                  intra_threads=self.threads, inter_threads=1)

    def translate_batch(self, texts, source):
        output = [None] * len(texts)
        with self._lock:
            if not texts or not self.supports(source):
                return output
            try:
                if self._translator is None:
                    self._load()
                tok = self._tokenizer
                tok.src_lang = LANGS[source]
                vocab = tok.get_vocab()
                if TARGET not in vocab or LANGS[source] not in vocab:
                    return output
                eligible = []
                for i, text in enumerate(texts):
                    tokens = tok.convert_ids_to_tokens(tok.encode(text, truncation=False))
                    if 0 < len(tokens) <= min(512, int(tok.model_max_length)):
                        eligible.append((i, tokens))
                if not eligible:
                    return output
                results = self._translator.translate_batch([t for _, t in eligible],
                    target_prefix=[[TARGET] for _ in eligible], beam_size=self.beam,
                    max_input_length=0, max_decoding_length=512, return_end_token=True)
                if len(results) != len(eligible):
                    raise RuntimeError('NLLB batch length mismatch')
                for (i, _), result in zip(eligible, results):
                    tokens = result.hypotheses[0]
                    if len(tokens) < 3 or tokens[0] != TARGET or tokens[-1] != tok.eos_token or len(tokens) >= 512:
                        continue
                    text = tok.decode(tok.convert_tokens_to_ids(tokens[1:]), skip_special_tokens=True)
                    if isinstance(text, str) and text.strip():
                        output[i] = text.strip()
                return output
            except Exception:
                self.failed = True
                self._translator = self._tokenizer = None
                logger.warning('NLLB inference failed; falling back to existing engine')
                return [None] * len(texts)
