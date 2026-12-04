"""Core auto-detector and decoder for mixed MCP, A2A, and AG-UI wire frames."""
import json
import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, List, Optional, Tuple


_AGUI_EVENT_TYPES: FrozenSet[str] = frozenset({
    "RUN_STARTED",
    "RUN_FINISHED",
    "RUN_ERROR",
    "STEP_STARTED",
    "STEP_FINISHED",
    "TEXT_MESSAGE_START",
    "TEXT_MESSAGE_CONTENT",
    "TEXT_MESSAGE_END",
    "TOOL_CALL_START",
    "TOOL_CALL_ARGS",
    "TOOL_CALL_END",
    "TOOL_CALL_RESULT",
    "STATE_SNAPSHOT",
    "STATE_DELTA",
    "MESSAGES_SNAPSHOT",
    "RAW",
    "CUSTOM",
})

_A2A_METHODS: FrozenSet[str] = frozenset({
    "tasks/send",
    "tasks/sendSubscribe",
    "tasks/get",
    "tasks/cancel",
    "tasks/resubscribe",
    "tasks/pushNotification/set",
    "tasks/pushNotification/get",
    "message/send",
    "message/stream",
    "agent/authenticatedExtendedCard",
})

_MCP_PREFIXES: Tuple[str, ...] = (
    "initialize",
    "notifications/",
    "tools/",
    "resources/",
    "prompts/",
    "sampling/",
    "elicitation/",
    "roots/",
    "logging/",
    "completion/",
    "ping",
)


class WireInspectionError(ValueError):
    """Raised when a wire frame cannot be decoded."""


@dataclass
class WireAuditRecord:
    protocol: str  # mcp | a2a | agui | unknown
    transport: str  # sse | jsonrpc | json
    frame_kind: str  # request | response | notification | event | card | unknown
    operation: str
    correlation_id: Optional[str]
    payload_bytes: int
    timestamp_ms: float
    latency_ms: Optional[float] = None
    is_error: bool = False


@dataclass
class ProtocolStats:
    frame_count: int = 0
    total_bytes: int = 0
    error_count: int = 0
    latencies_ms: List[float] = field(default_factory=list)

    @property
    def p50_latency_ms(self) -> Optional[float]:
        return _percentile(self.latencies_ms, 50.0)

    @property
    def p95_latency_ms(self) -> Optional[float]:
        return _percentile(self.latencies_ms, 95.0)


@dataclass
class TelemetrySummary:
    total_frames: int
    total_bytes: int
    protocol_counts: Dict[str, int]
    by_protocol: Dict[str, ProtocolStats]


def _percentile(values: List[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 3)


def _classify_method(method: str) -> str:
    if method in _A2A_METHODS or method.startswith("tasks/") or method.startswith("message/"):
        return "a2a"
    if method.startswith(_MCP_PREFIXES):
        return "mcp"
    return "unknown"


class ProtocolWireInspector:
    """Auto-detects and decodes MCP, A2A, and AG-UI frames into normalized telemetry."""

    def __init__(self) -> None:
        self._records: List[WireAuditRecord] = []
        self._pending_rpc: Dict[str, Tuple[str, str, float]] = {}  # rpc_id -> (protocol, method, ts_ms)
        self._active_agui_runs: Dict[str, float] = {}
        self._active_agui_spans: Dict[str, float] = {}

    def _inspect_object(self, obj: Dict[str, Any], transport: str, payload_bytes: int, ts_ms: float) -> WireAuditRecord:
        # 1. AG-UI Event
        ev_type = obj.get("type")
        if isinstance(ev_type, str) and ev_type in _AGUI_EVENT_TYPES:
            corr_id: Optional[str] = None
            latency: Optional[float] = None
            is_error = ev_type == "RUN_ERROR"

            if ev_type == "RUN_STARTED" and isinstance(obj.get("runId"), str):
                corr_id = obj["runId"]
                self._active_agui_runs[corr_id] = ts_ms
            elif ev_type in ("RUN_FINISHED", "RUN_ERROR") and isinstance(obj.get("runId"), str):
                corr_id = obj["runId"]
                start = self._active_agui_runs.pop(corr_id, None)
                if start is not None:
                    latency = max(0.0, ts_ms - start)
            elif ev_type == "TEXT_MESSAGE_START" and isinstance(obj.get("messageId"), str):
                corr_id = obj["messageId"]
                self._active_agui_spans[f"msg:{corr_id}"] = ts_ms
            elif ev_type == "TEXT_MESSAGE_END" and isinstance(obj.get("messageId"), str):
                corr_id = obj["messageId"]
                start = self._active_agui_spans.pop(f"msg:{corr_id}", None)
                if start is not None:
                    latency = max(0.0, ts_ms - start)
            elif ev_type == "TOOL_CALL_START" and isinstance(obj.get("toolCallId"), str):
                corr_id = obj["toolCallId"]
                self._active_agui_spans[f"tool:{corr_id}"] = ts_ms
            elif ev_type == "TOOL_CALL_END" and isinstance(obj.get("toolCallId"), str):
                corr_id = obj["toolCallId"]
                start = self._active_agui_spans.pop(f"tool:{corr_id}", None)
                if start is not None:
                    latency = max(0.0, ts_ms - start)
            else:
                corr_id = obj.get("runId") or obj.get("messageId") or obj.get("toolCallId") or obj.get("stepName")

            rec = WireAuditRecord(
                protocol="agui",
                transport=transport,
                frame_kind="event",
                operation=ev_type,
                correlation_id=str(corr_id) if corr_id is not None else None,
                payload_bytes=payload_bytes,
                timestamp_ms=ts_ms,
                latency_ms=latency,
                is_error=is_error,
            )
            self._records.append(rec)
            return rec

        # 2. JSON-RPC 2.0 (MCP or A2A)
        if obj.get("jsonrpc") == "2.0":
            has_id = "id" in obj and obj["id"] is not None
            rpc_id_str = f"{type(obj['id']).__name__}:{obj['id']}" if has_id else None

            if isinstance(obj.get("method"), str):
                method = obj["method"]
                proto = _classify_method(method)
                kind = "request" if has_id else "notification"
                if has_id and rpc_id_str is not None:
                    self._pending_rpc[rpc_id_str] = (proto, method, ts_ms)
                rec = WireAuditRecord(
                    protocol=proto,
                    transport=transport if transport == "sse" else "jsonrpc",
                    frame_kind=kind,
                    operation=method,
                    correlation_id=str(obj["id"]) if has_id else None,
                    payload_bytes=payload_bytes,
                    timestamp_ms=ts_ms,
                )
                self._records.append(rec)
                return rec

            if "result" in obj or "error" in obj:
                proto = "unknown"
                op = "response"
                latency = None
                if rpc_id_str is not None and rpc_id_str in self._pending_rpc:
                    proto, op, start_ms = self._pending_rpc.pop(rpc_id_str)
                    latency = max(0.0, ts_ms - start_ms)
                elif isinstance(obj.get("result"), dict):
                    res = obj["result"]
                    if "tools" in res or "resources" in res or "prompts" in res or "protocolVersion" in res:
                        proto = "mcp"
                    elif "status" in res and "id" in res and "artifacts" in res:
                        proto = "a2a"
                rec = WireAuditRecord(
                    protocol=proto,
                    transport=transport if transport == "sse" else "jsonrpc",
                    frame_kind="response",
                    operation=op,
                    correlation_id=str(obj["id"]) if has_id else None,
                    payload_bytes=payload_bytes,
                    timestamp_ms=ts_ms,
                    latency_ms=latency,
                    is_error="error" in obj,
                )
                self._records.append(rec)
                return rec

        # 3. A2A AgentCard JSON
        if "skills" in obj and "url" in obj and ("capabilities" in obj or "defaultInputModes" in obj):
            rec = WireAuditRecord(
                protocol="a2a",
                transport="json",
                frame_kind="card",
                operation=str(obj.get("name", "agent_card")),
                correlation_id=None,
                payload_bytes=payload_bytes,
                timestamp_ms=ts_ms,
            )
            self._records.append(rec)
            return rec

        rec = WireAuditRecord(
            protocol="unknown",
            transport=transport,
            frame_kind="unknown",
            operation="unknown",
            correlation_id=None,
            payload_bytes=payload_bytes,
            timestamp_ms=ts_ms,
        )
        self._records.append(rec)
        return rec

    def ingest_line(self, raw_frame: str, timestamp_ms: Optional[float] = None) -> WireAuditRecord:
        records = self.ingest_frame(raw_frame, timestamp_ms=timestamp_ms)
        return records[0]

    def ingest_frame(self, raw_frame: str, timestamp_ms: Optional[float] = None) -> List[WireAuditRecord]:
        if not isinstance(raw_frame, str) or not raw_frame.strip():
            raise WireInspectionError("Wire frame cannot be empty")
        ts_ms = (time.monotonic() * 1000.0) if timestamp_ms is None else float(timestamp_ms)
        raw_bytes = len(raw_frame.encode("utf-8"))

        text = raw_frame.strip()
        transport = "json"
        if text.startswith("data:") or "\ndata:" in text or text.startswith("event:"):
            transport = "sse"
            data_lines = [
                ln[5:].lstrip()
                for ln in text.splitlines()
                if ln.startswith("data:")
            ]
            if not data_lines:
                raise WireInspectionError("SSE frame missing data: payload")
            text = "\n".join(data_lines).strip()

        try:
            decoded = json.loads(text)
        except json.JSONDecodeError as exc:
            raise WireInspectionError(f"Malformed JSON wire frame: {exc}") from exc

        if isinstance(decoded, list):
            if not decoded:
                raise WireInspectionError("Empty JSON array wire frame")
            out: List[WireAuditRecord] = []
            for item in decoded:
                if not isinstance(item, dict):
                    raise WireInspectionError("JSON-RPC batch item must be an object")
                item_bytes = len(json.dumps(item, separators=(",", ":")).encode("utf-8"))
                out.append(self._inspect_object(item, transport, item_bytes, ts_ms))
            return out

        if not isinstance(decoded, dict):
            raise WireInspectionError("Wire frame JSON must be an object or array")
        return [self._inspect_object(decoded, transport, raw_bytes, ts_ms)]

    def summary(self) -> TelemetrySummary:
        by_proto: Dict[str, ProtocolStats] = {}
        proto_counts: Dict[str, int] = {}
        total_bytes = 0

        for rec in self._records:
            total_bytes += rec.payload_bytes
            proto_counts[rec.protocol] = proto_counts.get(rec.protocol, 0) + 1
            stats = by_proto.setdefault(rec.protocol, ProtocolStats())
            stats.frame_count += 1
            stats.total_bytes += rec.payload_bytes
            if rec.is_error:
                stats.error_count += 1
            if rec.latency_ms is not None:
                stats.latencies_ms.append(rec.latency_ms)

        return TelemetrySummary(
            total_frames=len(self._records),
            total_bytes=total_bytes,
            protocol_counts=proto_counts,
            by_protocol=by_proto,
        )

    def export_jsonl(self) -> str:
        return "\n".join(
            json.dumps({
                "protocol": r.protocol,
                "transport": r.transport,
                "frameKind": r.frame_kind,
                "operation": r.operation,
                "correlationId": r.correlation_id,
                "payloadBytes": r.payload_bytes,
                "timestampMs": r.timestamp_ms,
                "latencyMs": r.latency_ms,
                "isError": r.is_error,
            })
            for r in self._records
        )
