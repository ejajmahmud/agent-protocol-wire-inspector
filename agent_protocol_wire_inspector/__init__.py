"""Agent Protocol Wire Inspector: decodes MCP, A2A, and AG-UI frames into normalized telemetry."""
from .core import (
    ProtocolStats,
    ProtocolWireInspector,
    TelemetrySummary,
    WireAuditRecord,
    WireInspectionError,
)

__version__ = "0.1.0"
__all__ = [
    "ProtocolStats",
    "ProtocolWireInspector",
    "TelemetrySummary",
    "WireAuditRecord",
    "WireInspectionError",
]
