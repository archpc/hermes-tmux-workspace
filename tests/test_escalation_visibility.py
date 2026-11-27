"""Tests for semantic escalation visibility in hermes-tmux."""

import json
import tempfile
import time
import unittest
from pathlib import Path

from hermes_tmux import render, state, transcript


class EscalationVisibilityTests(unittest.TestCase):
    def test_load_escalations_and_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            esc_dir = home / "cache" / "escalation"
            t_dir = esc_dir / "transcripts"
            t_dir.mkdir(parents=True)
            t_path = t_dir / "esc-abc12345.log"
            t_path.write_text(
                "==== Hermes escalation live transcript ====\n"
                "escalation: esc-abc12345\n"
                "model: nous/google/gemini-4-neon\n"
                "reason: architectural_uncertainty\n\n"
                "12:00:00  goal | Verify routing | context: Which model?\n"
                "12:00:02  assistant | Diagnosis: Use Neon\n"
                "12:00:02  final | status=completed duration=2.1s tokens=1281 cost=$0.0105 outcome=advised\n",
                encoding="utf-8",
            )
            now = time.time()
            events = [
                {
                    "escalation_id": "esc-abc12345",
                    "session_id": "sess-1",
                    "status": "running",
                    "reason": "architectural_uncertainty",
                    "model": "google/gemini-4-neon",
                    "question_preview": "Which model?",
                    "started_at": now - 2,
                    "updated_at": now - 2,
                    "transcript_path": str(t_path),
                },
                {
                    "escalation_id": "esc-abc12345",
                    "session_id": "sess-1",
                    "status": "completed",
                    "reason": "architectural_uncertainty",
                    "model": "google/gemini-4-neon",
                    "duration_s": 2.1,
                    "total_tokens": 1281,
                    "cost_usd": 0.0105,
                    "outcome": "advised",
                    "question_preview": "Which model?",
                    "started_at": now - 2,
                    "updated_at": now,
                    "transcript_path": str(t_path),
                },
            ]
            (esc_dir / "events.jsonl").write_text(
                "\n".join(json.dumps(e) for e in events) + "\n",
                encoding="utf-8",
            )

            workers = state.load_workers(home=home)
            self.assertEqual(len(workers), 1)
            w = workers[0]
            self.assertEqual(w.key, "esc-abc12345")
            self.assertEqual(w.state, "completed")
            self.assertEqual(w.model, "google/gemini-4-neon")
            self.assertEqual(w.log_path, str(t_path))
            self.assertIsNotNone(w.summary)
            assert w.summary is not None
            self.assertIn("advised", w.summary)
            self.assertIn("1281 tok", w.summary)
            self.assertIn("$0.0105", w.summary)

            rendered = render.render(workers, width=120, colour=False, ascii_mode=True)
            self.assertIn("architectural_uncertainty", rendered)
            self.assertIn("gemini-4-neon", rendered)
            self.assertIn("advised", rendered)

            # Existing transcript Formatter parses the escalation transcript cleanly.
            fmt = transcript.Formatter(width=100, colour=False, ascii_mode=True)
            lines = []
            for ln in t_path.read_text(encoding="utf-8").splitlines():
                lines.extend(fmt.feed(ln))
            lines.extend(fmt.flush())
            joined = "\n".join(lines)
            self.assertIn("Diagnosis: Use Neon", joined)
            self.assertIn("completed", joined)


if __name__ == "__main__":
    unittest.main()
