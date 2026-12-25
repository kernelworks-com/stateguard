"""Optional, pinned instrumentation of vLLM's KV-offload P2P tier."""
from .adapter import instrument
from .trace import TraceWriter

__all__ = ['TraceWriter', 'instrument']
