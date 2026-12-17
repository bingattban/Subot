"""Publish only reviewed source paths to the existing private Space."""
import argparse
import hashlib
import os
from pathlib import Path
import sys

REPO = "bingattban/Subot"
ROOT = Path(__file__).resolve().parents[1]
PRIVATE = ("personal_glossary.json", "translation_glossary.json")
NEW_SEARCH_FILES = (
    "providers.py", "movie_metadata.py", "subtitle_providers.py", "subtitle_download.py",
    "movie_search_cache.py", "movie_search_service.py", "movie_telegram.py", "language_policy.py", "media_archive.py", "media_local.py", "media_manifest.py", "media_html5.py", "media_structured.py", "media_hls.py", "media_dash.py", "subtitle_discovery.py", "media_budget.py", "media_contracts.py", "translation_capability.py", "strict_glossary.py", "caption_workflow.py", "media_security.py", "media_dns.py", "media_qualification.py", "media_resolver.py", "media_transport.py", "media_workspace.py",
)
LEGACY_MANAGED = (
    ".dockerignore", ".gitattributes", "Dockerfile", "README.md", "app.py",
    "config.py", "corpus_setup.py", "handlers.py", "job_status.py", "long_audio.py",
    "nllb_engine.py", "nllb_setup.py", "opensubtitles_memory.py", "opus_engine.py",
    "opus_setup.py", "packages.txt", "persistent_memory.py", "personal_glossary.py",
    "requirements-opus.txt", "requirements.txt", "resume_store.py",
    "runtime_diagnostics.py", "runtime_safety.py", "space_app.py", "storage_paths.py",
    "subtitle_quality.py", "subtitle_service.py", "tools/build_opensubtitles.py",
    "tools/prepare_nllb_model.py", "tools/prepare_opus_model.py",
    "translation_memory.py", "video_duration.py", "zero_gpu.py",
)
MANAGED = LEGACY_MANAGED + NEW_SEARCH_FILES + ("cloudflare_core.py", "video_selection.py", "browser_client.py", "smart_audio.py", "long_video.py", "long_video_decode.py", "long_video_acquisition.py", "long_video_delivery.py", "asr_metrics.py", "tools/relay_preflight.py")

def blob_id(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()

def load_sources(root=ROOT):
    sources = {}
    for name in MANAGED:
        path = root / name
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("Managed source missing or invalid")
        sources[name] = path.read_bytes()
    return sources

def plan_changes(sources, remote):
    if set(sources) != set(MANAGED):
        raise ValueError("Unexpected source paths")
    if not set(PRIVATE).issubset(remote):
        raise ValueError("Private files not found; refusing to publish")
    if not set(LEGACY_MANAGED).issubset(remote):
        raise ValueError("Managed remote files missing; review required")
    if any(not remote[name] for name in PRIVATE + MANAGED if name in remote):
        raise ValueError("Remote blob identity missing")
    return [name for name in MANAGED if blob_id(sources[name]) != remote.get(name)]

def run(api, operation_add, sources, apply=False):
    info = api.repo_info(REPO, repo_type="space", revision="main", files_metadata=True)
    if info.private is not True or not info.sha:
        raise ValueError("Expected existing private Space")
    remote = {item.rfilename: item.blob_id for item in info.siblings}
    changes = plan_changes(sources, remote)
    if not apply:
        return "VERIFY_OK", len(changes)
    if not changes:
        return "NO_CHANGES", 0
    operations = [operation_add(path_in_repo=name, path_or_fileobj=sources[name]) for name in changes]
    result = api.create_commit(repo_id=REPO, repo_type="space", revision="main",
                               parent_commit=info.sha, operations=operations,
                               commit_message="Publish tested Subot source")
    after = api.repo_info(REPO, repo_type="space", revision=result.oid, files_metadata=True)
    current = {item.rfilename: item.blob_id for item in after.siblings}
    if after.private is not True or any(current.get(name) != remote[name] for name in remote if name not in changes):
        raise ValueError("Post-commit preservation check failed")
    if any(current.get(name) != blob_id(sources[name]) for name in changes):
        raise ValueError("Post-commit source verification failed")
    return "PUBLISH_OK", len(changes)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        from huggingface_hub import HfApi, CommitOperationAdd
        token = os.environ.get("HF_TOKEN")
        if not token:
            raise RuntimeError("Missing temporary credential")
        status, count = run(HfApi(token=token), CommitOperationAdd, load_sources(), args.apply)
        print(f"{status}: {count} managed file differences")
        return 0
    except Exception as exc:
        # Public Actions logs must not expose private repository content, credentials, or URLs.
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        print(f"SPACE_SYNC_FAILED: {type(exc).__name__}" + (f" HTTP {status}" if isinstance(status, int) else ""), file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
