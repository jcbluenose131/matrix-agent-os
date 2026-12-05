from __future__ import annotations


class MemoryHubError(Exception):
    """Base exception for all Matrix Memory Hub contract and domain errors."""


class RerankerTimeoutError(MemoryHubError):
    """Raised when CPU Cross-Encoder reranking exceeds the configured timeout budget."""


class VramViolationError(MemoryHubError, ValueError):
    """Raised immediately if Embedding or Reranker occupies > 0 MiB VRAM."""


class CorpusSchemaError(MemoryHubError):
    """Raised when canonical corpus configuration or schema is malformed."""


class MasterMapAnchorError(MemoryHubError, ValueError):
    """Raised when Matrix_系統總整理.md is missing anchors, has duplicate headings, or module count != 27."""


class DependencyDriftError(MemoryHubError):
    """Raised when downstream dependent module specs or contracts drift out of sync."""


class NasSyncStormGuardError(MemoryHubError, ValueError):
    """Raised when an operation attempts to write > 6 topic mirror files or bypasses debounce guards."""


class HygieneSweepError(MemoryHubError):
    """Raised when memory hygiene sweep encounters an unrecoverable storage or index error."""
