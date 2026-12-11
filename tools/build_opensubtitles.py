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
import unicodedata
import zipfile
from contextlib import closing

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from opensubtitles_memory import SCHEMA, normalize_source, canonical_source, CANONICAL_POLICY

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


def candidate(x, y, identifier, min_words=3):
    # Structural validation only; no topic or content moderation.
    source, target = normalize_source(x), y.strip()
    if not (min_words <= len(source.split()) and len(source) <= 500 and 1 <= len(target) <= 600):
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


def target_vote_key(target):
    # Only canonical Unicode and whitespace equivalence. Preserve the original
    # target text separately; no stemming, synonym matching or diacritic removal.
    return ' '.join(unicodedata.normalize('NFC', target).split())


def build(inputs, output, max_rows=1_000_000, max_entries=100_000, min_films=3, guard=None, min_agreement=100, min_indexed=1, progress=None, expanded=False, phase=None):
    if max_rows < 0 or max_entries < 1 or min_films < 2 or not 80 <= min_agreement <= 100 or min_indexed < 1:
        raise ValueError('Invalid import limits')
    if not inputs or len({lang for lang, _ in inputs}) != len(inputs):
        raise ValueError('Provide one archive per unique language')
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    stats = {}
    def stage(name):
        if phase is not None:
            phase(name)
    # Build in sibling directory and publish atomically only on success.
    with tempfile.TemporaryDirectory(dir=output.parent, prefix='.corpus-') as tmp:
        staging, result = Path(tmp)/'votes.sqlite3', Path(tmp)/'index.sqlite3'
        with closing(sqlite3.connect(staging)) as db, closing(sqlite3.connect(result)) as out:
            db.execute('PRAGMA temp_store=FILE')
            db.execute('CREATE TABLE votes(source TEXT,target_key TEXT,film TEXT,target TEXT,words INTEGER,PRIMARY KEY(source,target_key,film)) WITHOUT ROWID')
            out.execute('CREATE TABLE phrases(source_lang TEXT,source TEXT,target TEXT,films INTEGER,PRIMARY KEY(source_lang,source)) WITHOUT ROWID')
            out.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
            for lang, archive in inputs:
                pair_name(lang)
                stage('scan')
                scanned = eligible = 0
                batch = []
                if progress:
                    progress(lang, scanned, eligible)
                with db:
                    db.execute('DELETE FROM votes')
                    for x,y,identifier in rows(archive, lang, max_rows):
                        scanned += 1
                        if guard and scanned % 5000 == 0:
                            guard()
                        value = candidate(x,y,identifier,min_words=2 if expanded else 3)
                        if value is not None:
                            eligible += 1
                            source, target, film = value
                            if expanded:
                                source = canonical_source(source)
                            key = target_vote_key(target) if expanded else target
                            batch.append((source,key,film,target,len(source.split())))
                        if progress and scanned % 50000 == 0:
                            progress(lang, scanned, eligible)
                        if len(batch) >= 5000:
                            db.executemany('INSERT OR IGNORE INTO votes VALUES (?,?,?,?,?)', batch)
                            batch.clear()
                    db.executemany('INSERT OR IGNORE INTO votes VALUES (?,?,?,?,?)', batch)
                if progress:
                    progress(lang, scanned, eligible)
                # One unambiguous vote per film; ambiguity stays in the denominator.
                # The representative is an observed original target, not rewritten text.
                # Prioritize the previous 5-film/90% threshold. Two-word phrases
                # never qualify at the broader threshold.
                # Materialize only one summary per distinct source. This gives
                # mutually exclusive rejection counts without repeating the
                # expensive grouping of the raw vote table.
                query = '''CREATE TEMP TABLE consensus AS
                WITH film_votes AS (
                    SELECT source,film,MIN(target_key) AS target_key,
                           MIN(target) AS target,MAX(words) AS words,COUNT(*) AS variants
                    FROM votes GROUP BY source,film
                ), totals AS (
                    SELECT source,COUNT(*) AS total,MAX(words) AS words,
                           SUM(variants>1) AS ambiguous FROM film_votes GROUP BY source
                ), support AS (
                    SELECT source,target_key,MIN(target) AS target,COUNT(*) AS films
                    FROM film_votes WHERE variants=1 GROUP BY source,target_key
                ), best AS (
                    SELECT source,target,films,
                           ROW_NUMBER() OVER (PARTITION BY source ORDER BY films DESC,target_key) AS rank
                    FROM support
                )
                SELECT totals.source,best.target,COALESCE(best.films,0) AS films,
                       total,ambiguous,
                       CASE WHEN total<CASE WHEN words=2 THEN MAX(5,?) ELSE ? END THEN 'few_films'
                            WHEN COALESCE(best.films,0)<CASE WHEN words=2 THEN MAX(5,?) ELSE ? END THEN 'few_votes'
                            WHEN best.films*100<total*CASE WHEN words=2 THEN MAX(90,?) ELSE ? END THEN 'agreement'
                            ELSE 'qualified' END AS decision
                FROM totals LEFT JOIN best ON totals.source=best.source AND best.rank=1'''
                selected = '''SELECT source,target,films FROM consensus WHERE decision='qualified'
                              ORDER BY (films>=5 AND films*100>=total*90) DESC,films DESC,source LIMIT ?'''
                if guard:
                    guard()
                # Long SQLite aggregation must be interruptible too. The
                # callback records only the exception, never data. SQLite
                # aborts the statement; the old index stays untouched.
                guard_error = []
                def check_query():
                    try:
                        guard()
                    except Exception as exc:
                        guard_error.append(exc)
                        return 1
                    return 0
                if guard:
                    db.set_progress_handler(check_query, 250000)
                try:
                    db.execute('DROP TABLE IF EXISTS temp.consensus')
                    stage('consensus')
                    db.execute(query,(min_films,min_films,min_films,min_films,min_agreement,min_agreement))
                    stage('count')
                    counts = dict(db.execute('SELECT decision,COUNT(*) FROM consensus GROUP BY decision'))
                    ambiguous = db.execute('SELECT COUNT(*) FROM consensus WHERE ambiguous>0').fetchone()[0]
                    stage('select')
                    with out:
                        out.executemany('INSERT INTO phrases VALUES (?,?,?,?)',
                                        ((lang,*r) for r in db.execute(selected,(max_entries,))))
                    db.execute('DROP TABLE temp.consensus')
                except sqlite3.Error:
                    if guard_error:
                        raise guard_error[0] from None
                    raise
                finally:
                    if guard:
                        db.set_progress_handler(None, 0)
                count = out.execute('SELECT count(*) FROM phrases WHERE source_lang=?',(lang,)).fetchone()[0]
                qualified = counts.get('qualified',0)
                voting = {'unique_sources':sum(counts.values()),
                          'few_films':counts.get('few_films',0),
                          'few_votes':counts.get('few_votes',0),
                          'agreement':counts.get('agreement',0),
                          'qualified':qualified, 'capacity_excluded':qualified-count,
                          'ambiguous_sources':ambiguous}
                stats[lang] = {'scanned':scanned,'eligible':eligible,'indexed':count,
                               'voting':voting,'source':BASE+pair_name(lang)+'.txt.zip'}
            stage('verify')
            total = sum(v['indexed'] for v in stats.values())
            if total < min_indexed:
                raise ValueError('Insufficient supported pairs; existing index was not replaced')
            with out:
                out.executemany('INSERT INTO metadata VALUES (?,?)', [('schema',SCHEMA),('revision',uuid.uuid4().hex),('statistics',json.dumps(stats)),('source','Helsinki-NLP/open_subtitles; OPUS v2018; https://www.opensubtitles.org/'),('min_films',str(min_films)),('min_agreement',str(min_agreement)),('policy',CANONICAL_POLICY if expanded else 'strict')])
            if out.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('Index integrity check failed')
        if guard:
            guard()
        stage('publish')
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
    p.add_argument('--min-agreement', type=int, default=100, help='Cross-film agreement percentage, 80–100')
    p.add_argument('--expanded', action='store_true', help='Canonical target voting and strongly supported two-word phrases')
    a = p.parse_args()
    inputs = [tuple(s.split('=',1)) for s in a.archive]
    inputs += [(lang,download(lang,a.download_dir)) for lang in a.download]
    print(json.dumps(build(inputs,a.output,a.max_rows,a.max_entries,a.min_films,min_agreement=a.min_agreement,expanded=a.expanded),ensure_ascii=False,indent=2))

if __name__ == '__main__':
    main()
