import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codex_reset_monitor as monitor


class MonitorTests(unittest.TestCase):
    def payload(self, forecast=10):
        url = "https://x.com/thsottiaux/status/1"
        return {
            "timeline": {"events": [{"id": "t1", "group": "reset",
                "announcement_state": "announced", "observation_result": "reset_observed",
                "url": url, "summary": "global Plus reset"}]},
            "whenreset": {"events": [{"platform": "codex", "type": "usage reset",
                "landedAt": "2026-12-27T00:00:00Z", "sources": [{"url": url}],
                "scope": "all users"}]},
            "forecast": {"probabilities": {"rounded_24h": forecast, "rounded_48h": 20},
                "confidence": "medium", "official_signal": {"tweet_id": "1"}},
            "status": {"current": {"status": "operational"}},
        }

    def test_confirmation_requires_landed_second_source(self):
        data = self.payload()
        self.assertEqual(len(monitor.confirmed_events(data)), 1)
        data["whenreset"]["events"][0]["landedAt"] = None
        self.assertEqual(monitor.confirmed_events(data), [])

    def test_cycle_deduplicates_and_sends_daily_and_reset(self):
        with tempfile.TemporaryDirectory() as folder:
            state_path = Path(folder) / "state.json"
            state = monitor.load_state(state_path)
            sent = []
            now = lambda: datetime(2026, 12, 26, 23, 0, tzinfo=timezone.utc)
            fetch = lambda: (self.payload(), {})
            with patch.object(monitor, "send", lambda text, token, chat: sent.append(text)):
                monitor.cycle(state, "token", "chat", fetch=fetch, now=now)
                monitor.save_state(state, state_path)
                monitor.cycle(state, "token", "chat", fetch=fetch, now=now)
            self.assertEqual(len(sent), 1)
            self.assertIn("Ежедневная сводка", sent[0])

    def test_forecast_change_notifies_once(self):
        with tempfile.TemporaryDirectory() as folder:
            state = monitor.load_state(Path(folder) / "state.json")
            state["initialized"] = True
            state["forecast_key"] = monitor.forecast_key(self.payload(10))
            state["snapshot"] = self.payload(10)
            state["last_check"] = "2026-12-27T00:00:00+00:00"
            state["daily"] = "2026-12-27"
            state["seen"] = ["t1"]
            sent = []
            with patch.object(monitor, "send", lambda text, token, chat: sent.append(text)):
                monitor.cycle(state, "token", "chat", fetch=lambda: (self.payload(90), {}),
                              now=lambda: datetime(2026, 12, 27, 0, 0, tzinfo=timezone.utc))
            self.assertEqual(len(sent), 1)
            self.assertIn("Прогноз сброса изменился", sent[0])


if __name__ == "__main__":
    unittest.main()
