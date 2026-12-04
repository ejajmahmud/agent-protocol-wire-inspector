"""CLI for Agent Protocol Wire Inspector."""
import argparse
import json
from typing import List, Optional
from .core import ProtocolWireInspector, WireInspectionError


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect mixed MCP, A2A, and AG-UI wire frames")
    parser.add_argument("--frames-file", help="Path to file containing one JSON/SSE wire frame per line")
    args = parser.parse_args(argv)

    if args.frames_file:
        with open(args.frames_file, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh.read().splitlines() if ln.strip()]
    else:
        lines = [
            '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"search"}}',
            '{"jsonrpc":"2.0","id":1,"result":{"ok":true}}',
            '{"jsonrpc":"2.0","id":2,"method":"tasks/send","params":{"id":"task-9"}}',
            'data: {"type":"RUN_STARTED","threadId":"t1","runId":"r1"}',
        ]

    inspector = ProtocolWireInspector()
    try:
        for idx, line in enumerate(lines):
            inspector.ingest_frame(line, timestamp_ms=1000.0 + idx * 25.0)
        summary = inspector.summary()
        print(json.dumps({
            "totalFrames": summary.total_frames,
            "totalBytes": summary.total_bytes,
            "protocolCounts": summary.protocol_counts,
            "p95LatencyMs": {p: s.p95_latency_ms for p, s in summary.by_protocol.items()},
        }, indent=2))
        return 0
    except WireInspectionError as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
