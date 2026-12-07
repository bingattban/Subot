"""Bounded long-job delivery; split only between complete global-timed cues."""
import hashlib
import math
import os
from pathlib import Path
import re

from subtitle_quality import timing_parts
from video_duration import MAX_VIDEO_SECONDS
from long_video import MAX_TOTAL_SECONDS

PART_BYTES = 8 * 1024 * 1024
MAX_PARTS = 64
MAX_SOURCE_BYTES = 48 * 1024 * 1024
KINDS = ("srt", "vtt", "txt")


def enabled(env=None):
    return (os.environ if env is None else env).get("SUBOT_LONG_VIDEO_ENABLED","0") == "1"


def valid_consent(identity, seconds):
    return (isinstance(identity,str) and re.fullmatch(r"[0-9a-f]{64}",identity) is not None
            and type(seconds) in (int,float) and math.isfinite(seconds)
            and MAX_VIDEO_SECONDS < seconds <= MAX_TOTAL_SECONDS)


def build_parts(srt_path, *, limit=PART_BYTES):
    """Return ordered (part, kind, bytes) tuples; never reset cue times."""
    if type(limit) is not int or not 128 <= limit <= PART_BYTES:
        raise ValueError("Invalid delivery byte limit")
    path=Path(srt_path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_SOURCE_BYTES:
        raise ValueError("Invalid long subtitle source")
    with path.open("rb") as stream:
        raw=stream.read(MAX_SOURCE_BYTES+1)
    if len(raw)>MAX_SOURCE_BYTES:
        raise ValueError("Long subtitle source too large")
    content=raw.decode("utf-8").replace("\r\n","\n").replace("\r","\n").strip()
    if not content:
        raise ValueError("Empty subtitle")
    result=[]
    buffers=[[],[],[]]
    sizes=[0,8,0] # WEBVTT header
    previous=-1
    index=0
    part=1

    def flush():
        nonlocal part,buffers,sizes
        if not buffers[0]:
            return
        if part>MAX_PARTS:
            raise ValueError("Too many delivery parts")
        for kind,items in zip(KINDS,buffers):
            data=(b"WEBVTT\n\n" if kind=="vtt" else b"")+b"".join(items)
            if not data or len(data)>limit:
                raise ValueError("Delivery part exceeds size")
            result.append((part,kind,data))
        part+=1
        buffers=[[],[],[]]
        sizes=[0,8,0]

    for block in re.split(r"\n[ \t]*\n+",content):
        lines=block.split("\n")
        if len(lines)<3 or not re.fullmatch(r"[0-9]+",lines[0].strip()):
            raise ValueError("Invalid subtitle block")
        timing=lines[1].strip()
        start,end=timing_parts(timing)
        text="\n".join(lines[2:])
        if start<previous or end>MAX_TOTAL_SECONDS*1000 or not text.strip():
            raise ValueError("Invalid global subtitle timeline")
        previous=start
        index+=1
        payloads=[f"{index}\n{timing}\n{text}\n\n".encode("utf-8"),
                  f"{timing.replace(',','.')}\n{text}\n\n".encode("utf-8"),
                  f"{timing}\n{text}\n\n".encode("utf-8")]
        if any(size+len(data)>limit for size,data in zip(sizes,payloads)):
            flush()
        if any(size+len(data)>limit for size,data in zip(sizes,payloads)):
            raise ValueError("Single cue exceeds delivery limit")
        for i,data in enumerate(payloads):
            buffers[i].append(data)
            sizes[i]+=len(data)
    flush()
    return tuple(result)


def part_checksum(data):
    return hashlib.sha256(data).hexdigest()
