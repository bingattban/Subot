"""Offline qualification of actual library APIs, not a provider availability test."""
from importlib.metadata import version
from unittest.mock import Mock, patch
from babelfish import Language
from guessit import guessit
import pysubs2
from opensubtitlescom import OpenSubtitles
from subliminal.providers.subtis import SubtisProvider
from subliminal.video import Movie

def main():
    expected = {"subliminal":"2.8.0","babelfish":"0.6.1","guessit":"4.5.2",
                "pysubs2":"1.8.1","opensubtitlescom":"0.1.5"}
    for name, pinned in expected.items():
        assert version(name) == pinned, name
    assert Language.fromalpha2("ar").alpha3 == "ara"
    assert Language("spa").alpha2 == "es"
    parsed = guessit("Example.Movie.2010.1080p.BluRay.x264-GROUP.mkv")
    assert parsed.get("type") == "movie"
    assert parsed.get("year") == 2010
    assert parsed.get("title") == "Example Movie"
    subs = pysubs2.SSAFile.from_string("WEBVTT\n\n00:00:01.000 --> 00:00:02.500\nمرحبا\n",format_="vtt")
    assert len(subs) == 1 and subs[0].start == 1000 and subs[0].end == 2500
    assert subs[0].plaintext == "مرحبا"
    assert callable(OpenSubtitles)
    # Exercise the real library's parser with synthetic data only. No actual
    # network/session, no file hashes, no credentials, no duplicate sources.
    provider = SubtisProvider()
    assert Movie in provider.video_types
    assert Language("spa") in provider.languages
    fixture = {"title":{"title_name":"Example Movie","year":2010,"imdb_id":"tt1234567"},
               "subtitle":{"subtitle_link":"https://example.com/fixture.srt"}}
    assert provider._parse_response(fixture) == ("https://example.com/fixture.srt","Example Movie")
    assert provider._parse_response({"subtitle":None}) is None
    # The parser alone discards year and IMDb ID. It cannot establish the
    # application's canonical identity. Do not register it in production
    # until a bounded transport and independently verified identity exist.
    assert provider.session is None
    print("Offline subtitle library qualification PASS; no live source tested")

if __name__ == "__main__":
    main()
