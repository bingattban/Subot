#!/usr/bin/env python3
"""Build a conservative exact-match index from OPUS OpenSubtitles v2018 Moses ZIPs.
No remote Python code execution. Manual CLI and optional automatic private index setup.
"""
import argparse
import io
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import urllib.request
import uuid
import zipfile
from contextlib import closing

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from opensubtitles_memory import SCHEMA, normalize_source

BASE = 'https://object.pouta.csc.fi/OPUS-OpenSubtitles/v2018/moses/'
LANG = re.compile(r'[a-z]{2,3}')
ARABIC = re.compile(r'[\u0621-\u064a\u066e-\u06d3]')
FILM = re.compile(r'^[^/]+/\d+/([0-9]+)/[0-9]+\.xml\.gz$')


def pair_name(lang):
    if not LANG.fullmatch(lang) or lang == 'ar':
        raise ValueError('Use a non-Arabic lowercase language code, e.g. en or fr')
    return '-'.join(sorted((lang, 'ar')))


def download(lang, directory, guard=None):
    name = pair_name(lang) + '.txt.zip'
    path = Path(directory) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return path
    tmp = path.with_suffix('.part')
    try:
        with urllib.request.urlopen(BASE + name, timeout=60) as response, tmp.open('wb') as output:
            while True:
                if guard:
                    guard()
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                output.write(chunk)
        if not zipfile.is_zipfile(tmp):
            raise ValueError('Downloaded file is not a ZIP archive')
        os.replace(tmp, path)
        return path
    finally:
        tmp.unlink(missing_ok=True)


def rows(archive, lang, max_rows):
    pair = pair_name(lang)
    prefix = 'OpenSubtitles.' + pair + '.'
    with zipfile.ZipFile(archive) as z:
        names = z.namelist()
        def member(suffix):
            matches = [n for n in names if n.rsplit('/', 1)[-1] == prefix + suffix]
            if len(matches) != 1:
                raise ValueError('Missing or ambiguous ZIP member: ' + prefix + suffix)
            return io.TextIOWrapper(z.open(matches[0]), encoding='utf-8', errors='strict')
        with member(lang) as src, member('ar') as dst, member('ids') as ids:
            aligned = itertools.zip_longest(src, dst, ids)
            for x, y, identifier in itertools.islice(aligned, max_rows or None):
                if None in (x, y, identifier):
                    raise ValueError('Unaligned corpus files')
                yield x, y, identifier


def candidate(x, y, identifier):
    # Structural validation only; no topic or content moderation.
    source, target = normalize_source(x), y.strip()
    if not (3 <= len(source.split()) and len(source) <= 500 and 1 <= len(target) <= 600):
        return None
    if not ARABIC.search(target) or any(ord(c) < 32 for c in source + target):
        return None
    if '-->' in target or '<' in target or '>' in target:
        return None
    ids = identifier.strip().split('\t')
    if len(ids) != 4:
        return None
    a, b = FILM.fullmatch(ids[0]), FILM.fullmatch(ids[1])
    if not a or not b or a[1] != b[1] or int(a[1]) == 0:
        return None
    return source, target, str(int(a[1]))


def build(inputs, output, max_rows=1_000_000, max_entries=100_000, min_films=3, guard=None):
    if max_rows < 0 or max_entries < 1 or min_films < 2:
        raise ValueError('Invalid import limits')
    if not inputs or len({lang for lang, _ in inputs}) != len(inputs):
        raise ValueError('Provide one archive per unique language')
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    stats = {}
    # Build in sibling directory and publish atomically only on success.
    with tempfile.TemporaryDirectory(dir=output.parent, prefix='.corpus-') as tmp:
        staging, result = Path(tmp)/'votes.sqlite3', Path(tmp)/'index.sqlite3'
        with closing(sqlite3.connect(staging)) as db, closing(sqlite3.connect(result)) as out:
            db.execute('PRAGMA temp_store=FILE')
            db.execute('CREATE TABLE votes(source TEXT,target TEXT,film TEXT,PRIMARY KEY(source,target,film)) WITHOUT ROWID')
            out.execute('CREATE TABLE phrases(source_lang TEXT,source TEXT,target TEXT,films INTEGER,PRIMARY KEY(source_lang,source)) WITHOUT ROWID')
            out.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
            for lang, archive in inputs:
                pair_name(lang)
                scanned = eligible = 0
                batch = []
                with db:
                    db.execute('DELETE FROM votes')
                    for x,y,identifier in rows(archive, lang, max_rows):
                        scanned += 1
                        if guard and scanned % 5000 == 0:
                            guard()
                        value = candidate(x,y,identifier)
                        if value is not None:
                            eligible += 1
                            batch.append(value)
                        if len(batch) >= 5000:
                            db.executemany('INSERT OR IGNORE INTO votes VALUES (?,?,?)', batch)
                            batch.clear()
                    db.executemany('INSERT OR IGNORE INTO votes VALUES (?,?,?)', batch)
                # All structurally valid observations must agree exactly, and
                # duplicates within one film count only once. No fuzzy matching.
                query = '''SELECT source,MIN(target),COUNT(*) AS films FROM votes
                           GROUP BY source HAVING MIN(target)=MAX(target) AND COUNT(*)>=?
                           ORDER BY films DESC,source LIMIT ?'''
                if guard:
                    guard()
                with out:
                    out.executemany('INSERT INTO phrases VALUES (?,?,?,?)',
                                    ((lang,*r) for r in db.execute(query,(min_films,max_entries))))
                count = out.execute('SELECT count(*) FROM phrases WHERE source_lang=?',(lang,)).fetchone()[0]
                stats[lang] = {'scanned':scanned,'eligible':eligible,'indexed':count,'source':BASE+pair_name(lang)+'.txt.zip'}
            total = sum(v['indexed'] for v in stats.values())
            if not total:
                raise ValueError('No sufficiently supported pairs; existing index was not replaced')
            with out:
                out.executemany('INSERT INTO metadata VALUES (?,?)', [('schema',SCHEMA),('revision',uuid.uuid4().hex),('statistics',json.dumps(stats)),('source','Helsinki-NLP/open_subtitles; OPUS v2018; https://www.opensubtitles.org/'),('min_films',str(min_films))])
            if out.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('Index integrity check failed')
        if guard:
            guard()
        os.replace(result, output)
    return stats


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--archive', action='append', default=[], metavar='LANG=ZIP')
    p.add_argument('--download', action='append', default=[], metavar='LANG')
    p.add_argument('--download-dir', default='corpus_downloads')
    p.add_argument('--output', default='models/opensubtitles.sqlite3')
    p.add_argument('--max-rows', type=int, default=1_000_000, help='Per language; 0 scans entire corpus')
    p.add_argument('--max-entries', type=int, default=100_000, help='Per language')
    p.add_argument('--min-films', type=int, default=3)
    a = p.parse_args()
    inputs = [tuple(s.split('=',1)) for s in a.archive]
    inputs += [(lang,download(lang,a.download_dir)) for lang in a.download]
    print(json.dumps(build(inputs,a.output,a.max_rows,a.max_entries,a.min_films),ensure_ascii=False,indent=2))

if __name__ == '__main__':
    main()
