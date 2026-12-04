import contextlib
import io
import json
import os
import tempfile
import unittest
from agent_protocol_wire_inspector import ProtocolWireInspector, WireInspectionError
from agent_protocol_wire_inspector.cli import main


class TestAgentProtocolWireInspector(unittest.TestCase):
    def test_auto_detects_mcp_a2a_and_agui_with_latency(self):
        ins = ProtocolWireInspector()
        r1 = ins.ingest_line('{"jsonrpc":"2.0","id":1,"method":"tools/list"}', timestamp_ms=100.0)
        r2 = ins.ingest_line('{"jsonrpc":"2.0","id":1,"result":{"tools":[]}}', timestamp_ms=135.0)
        r3 = ins.ingest_line('{"jsonrpc":"2.0","id":"t1","method":"tasks/send"}', timestamp_ms=200.0)
        r4 = ins.ingest_line('data: {"type":"RUN_STARTED","threadId":"th1","runId":"run1"}', timestamp_ms=300.0)
        r5 = ins.ingest_line('data: {"type":"RUN_FINISHED","threadId":"th1","runId":"run1"}', timestamp_ms=380.0)

        self.assertEqual(r1.protocol, "mcp")
        self.assertEqual(r2.protocol, "mcp")
        self.assertAlmostEqual(r2.latency_ms, 35.0)
        self.assertEqual(r3.protocol, "a2a")
        self.assertEqual(r4.protocol, "agui")
        self.assertAlmostEqual(r5.latency_ms, 80.0)

        summary = ins.summary()
        self.assertEqual(summary.protocol_counts, {"mcp": 2, "a2a": 1, "agui": 2})
        self.assertEqual(summary.by_protocol["mcp"].p95_latency_ms, 35.0)

    def test_decodes_jsonrpc_batch_and_agent_card(self):
        ins = ProtocolWireInspector()
        batch_records = ins.ingest_frame(json.dumps([
            {"jsonrpc": "2.0", "id": 10, "method": "resources/list"},
            {"jsonrpc": "2.0", "id": 11, "method": "message/send"},
        ]), timestamp_ms=10.0)
        self.assertEqual([r.protocol for r in batch_records], ["mcp", "a2a"])

        card = ins.ingest_line(json.dumps({
            "name": "DocAgent",
            "url": "https://doc.example.com/a2a",
            "capabilities": {"streaming": True},
            "skills": [{"id": "s1", "name": "S1"}],
        }), timestamp_ms=20.0)
        self.assertEqual(card.protocol, "a2a")
        self.assertEqual(card.frame_kind, "card")

    def test_tracks_errors_and_exports_jsonl(self):
        ins = ProtocolWireInspector()
        ins.ingest_line('{"jsonrpc":"2.0","id":9,"method":"tools/call"}', timestamp_ms=10.0)
        err = ins.ingest_line('{"jsonrpc":"2.0","id":9,"error":{"code":-32000,"message":"boom"}}', timestamp_ms=22.0)
        self.assertTrue(err.is_error)
        self.assertEqual(ins.summary().by_protocol["mcp"].error_count, 1)

        exported = [json.loads(line) for line in ins.export_jsonl().splitlines()]
        self.assertEqual(len(exported), 2)
        self.assertTrue(exported[1]["isError"])

    def test_rejects_malformed_frames(self):
        ins = ProtocolWireInspector()
        with self.assertRaises(WireInspectionError):
            ins.ingest_frame("   ")
        with self.assertRaises(WireInspectionError):
            ins.ingest_frame("{not valid json")
        with self.assertRaises(WireInspectionError):
            ins.ingest_frame("event: ping")

    def test_cli_main_default_and_file_input(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main([])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["totalFrames"], 4)

        fd, path = tempfile.mkstemp(suffix=".txt")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("{bad json\n")
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = main(["--frames-file", path])
            self.assertEqual(rc2, 1)
            self.assertIn("error", json.loads(buf2.getvalue()))
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
