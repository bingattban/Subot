"""Fail-closed admission contract for future additive media adapters.

This is not a sandbox and does not replace existing production paths.
Current candidates are qualification-only. A caller cannot enable them
using configuration flags or by supplying its own success evidence.
"""
from enum import Enum
from types import MappingProxyType


class Adapter(str, Enum):
    HTTPS_METADATA = "https_metadata"
    SYSTEM_DNS = "system_dns"
    LOCAL_PCM = "local_pcm"
    HLS_REFERENCES = "hls_references"
    HTML5_DECLARATIONS = "html5_declarations"
    STRUCTURED_DECLARATIONS = "structured_declarations"
    HLS_SUBTITLE_DECLARATIONS = "hls_subtitle_declarations"
    DASH_SUBTITLE_DECLARATIONS = "dash_subtitle_declarations"
    CAPTION_ARCHIVE = "caption_archive"
    OWNED_WORKSPACE = "owned_workspace"


class MissingControl(str, Enum):
    CONTROLLED_EGRESS = "controlled_egress"
    RESOLVER_EGRESS = "resolver_egress"
    PROCESS_ISOLATION = "process_isolation"
    PROVIDER_AUTHORIZATION = "provider_authorization"
    ARTIFACT_VALIDATION = "artifact_validation"
    STORAGE_ISOLATION = "storage_isolation"


class QualificationFailure(RuntimeError):
    def __init__(self):
        super().__init__("adapter_unqualified")


# Only source-reviewed, fixed diagnostic codes. No URLs, paths, user data,
# credentials or externally supplied claims of qualification.
_MISSING = MappingProxyType({
    Adapter.HTTPS_METADATA: (MissingControl.CONTROLLED_EGRESS,
                             MissingControl.RESOLVER_EGRESS,
                             MissingControl.PROVIDER_AUTHORIZATION),
    Adapter.SYSTEM_DNS: (MissingControl.RESOLVER_EGRESS,
                         MissingControl.PROCESS_ISOLATION),
    Adapter.LOCAL_PCM: (MissingControl.PROCESS_ISOLATION,
                        MissingControl.STORAGE_ISOLATION),
    Adapter.HLS_REFERENCES: (MissingControl.CONTROLLED_EGRESS,
                             MissingControl.PROVIDER_AUTHORIZATION),
    Adapter.HTML5_DECLARATIONS: (MissingControl.CONTROLLED_EGRESS,
                                 MissingControl.RESOLVER_EGRESS,
                                 MissingControl.PROVIDER_AUTHORIZATION,
                                 MissingControl.ARTIFACT_VALIDATION),
    Adapter.STRUCTURED_DECLARATIONS: (MissingControl.CONTROLLED_EGRESS,
                                     MissingControl.RESOLVER_EGRESS,
                                     MissingControl.PROVIDER_AUTHORIZATION,
                                     MissingControl.ARTIFACT_VALIDATION),
    Adapter.HLS_SUBTITLE_DECLARATIONS: (MissingControl.CONTROLLED_EGRESS,
                                      MissingControl.RESOLVER_EGRESS,
                                      MissingControl.PROVIDER_AUTHORIZATION,
                                      MissingControl.ARTIFACT_VALIDATION),
    Adapter.DASH_SUBTITLE_DECLARATIONS: (MissingControl.CONTROLLED_EGRESS,
                                       MissingControl.RESOLVER_EGRESS,
                                       MissingControl.PROVIDER_AUTHORIZATION,
                                       MissingControl.ARTIFACT_VALIDATION),
    Adapter.CAPTION_ARCHIVE: (MissingControl.ARTIFACT_VALIDATION,),
    Adapter.OWNED_WORKSPACE: (MissingControl.STORAGE_ISOLATION,),
})


def qualification_status(adapter):
    """Return safe fixed diagnostics for a known candidate, never a permit."""
    if type(adapter) is not Adapter or adapter not in _MISSING:
        raise QualificationFailure()
    return {"adapter": adapter.value, "qualified": False,
            "missing_controls": tuple(item.value for item in _MISSING[adapter])}


def require_qualified_adapter(adapter):
    """Gate for future additive dispatch; deny every current/unknown adapter.

    Future enablement requires reviewed code and actual qualification evidence.
    Direct calls to offline fixture helpers are not controlled by this gate.
    """
    qualification_status(adapter)
    raise QualificationFailure()
