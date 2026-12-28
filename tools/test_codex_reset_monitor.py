import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codex_reset_monitor as monitor


class MonitorTests(unittest.TestCase):
    at_11 = datetime(2026, 12, 26, 23, 0, tzinfo=timezone.utc)

    def payload(self, forecast=10, event_id='t1', post_id='1'):
        url = f'https://x.com/thsottiaux/status/{post_id}'
        checked = (self.at_11 - timedelta(minutes=5)).isoformat()
        return {
            'timeline': {'events': [{'id': event_id, 'group': 'reset', 'scope': 'global',
                'announcement_state': 'announced', 'observation_result': 'reset_observed',
                'url': url, 'summary': 'global Plus reset'}]},
            'whenreset': {'events': [{'platform': 'codex', 'type': 'usage reset',
                'landedAt': '2026-12-26T20:00:00Z', 'sources': [{'url': url}], 'scope': 'all users'}]},
            'forecast': {'probabilities': {'rounded_24h': forecast},
                         'time_window': {'start_hour': 20, 'end_hour': 23, 'timezone': 'UTC'}},
            'status': {}, '_source_fetched_at': {name: checked for name in monitor.URLS},
        }

    def personal(self):
        return monitor.normalize_personal_limits({'rateLimitsByLimitId': {'codex': {
            'primary': {'windowDurationMins': 300, 'usedPercent': 57,
                        'resetsAt': int((self.at_11 + timedelta(hours=2)).timestamp())},
            'secondary': {'windowDurationMins': 10080, 'usedPercent': 12,
                          'resetsAt': int((self.at_11 + timedelta(days=2, hours=3)).timestamp())},
        }}}, (self.at_11 - timedelta(minutes=5)).isoformat())

    def cycle(self, state, path, data, errors=None, now=None):
        monitor.cycle(state, 'token', 'chat', fetch=lambda: (data, errors or {}),
                      now=lambda: now or self.at_11, personal_fetch=self.personal, state_path=path)

    def test_confirmation_requires_both_landed_and_global_scope(self):
        data = self.payload()
        self.assertEqual(len(monitor.confirmed_events(data)), 1)
        data['whenreset']['events'][0]['landedAt'] = None
        self.assertEqual(monitor.confirmed_events(data), [])
        data = self.payload()
        data['timeline']['events'][0]['scope'] = 'individual'
        data['whenreset']['events'][0]['scope'] = 'individual'
        self.assertEqual(monitor.confirmed_events(data), [])

    def test_daily_exact_time_and_persisted_dedup(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            state = monitor.load_state(path)
            sent = []
            with patch.object(monitor, 'send', lambda text, *args: sent.append(text)):
                self.cycle(state, path, self.payload())
                monitor.maybe_send_daily(state, 't', 'c', self.at_11 - timedelta(minutes=1), path)
                self.assertEqual(sent, [])
                monitor.maybe_send_daily(state, 't', 'c', self.at_11, path)
                reloaded = monitor.load_state(path)
                monitor.maybe_send_daily(reloaded, 't', 'c', self.at_11 + timedelta(seconds=30), path)
                monitor.maybe_send_daily(reloaded, 't', 'c', self.at_11 + timedelta(hours=1), path)
                self.assertEqual(len(sent), 1)
                self.assertIn('ЕЖЕДНЕВНАЯ СВОДКА', sent[0])
                self.assertIn('Осталось: 43%', sent[0])
                self.assertIn('Восстановление через: 2 ч 00 мин', sent[0])
                self.assertIn('Осталось: 88%', sent[0])
                self.assertIn('2 д 3 ч 00 мин', sent[0])
                monitor.maybe_send_daily(reloaded, 't', 'c', self.at_11 + timedelta(days=1, minutes=1), path)
                self.assertEqual(len(sent), 1)
                monitor.maybe_send_daily(reloaded, 't', 'c', self.at_11 + timedelta(days=2), path)
                self.assertEqual(len(sent), 2)

    def test_no_hourly_or_forecast_notification(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            state = monitor.load_state(path)
            sent = []
            with patch.object(monitor, 'send', lambda text, *args: sent.append(text)):
                self.cycle(state, path, self.payload(10))
                for hour in range(1, 12):
                    self.cycle(state, path, self.payload(90 if hour % 2 else 10),
                               now=self.at_11 + timedelta(hours=hour))
            self.assertEqual(sent, [])

    def test_new_reset_only_fresh_two_sources_and_post_dedup(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            state = monitor.load_state(path)
            sent = []
            with patch.object(monitor, 'send', lambda text, *args: sent.append(text)):
                self.cycle(state, path, self.payload())
                self.cycle(state, path, self.payload(event_id='t2', post_id='2'), {'timeline': 'timeout'})
                self.assertEqual(sent, [])
                self.cycle(state, path, self.payload(event_id='t2', post_id='2'))
                state = monitor.load_state(path)
                self.cycle(state, path, self.payload(event_id='changed', post_id='2'))
                self.assertEqual(len(sent), 1)
                self.assertIn('Подтверждён глобальный сброс', sent[0])

    def test_failed_send_reserved_before_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            state = monitor.load_state(path)
            with patch.object(monitor, 'send', side_effect=OSError('ambiguous delivery')):
                with self.assertRaises(OSError):
                    monitor.maybe_send_daily(state, 't', 'c', self.at_11, path)
            with patch.object(monitor, 'send') as send:
                monitor.maybe_send_daily(monitor.load_state(path), 't', 'c', self.at_11, path)
                send.assert_not_called()

    def test_timezone_and_forecast_freshness(self):
        data = self.payload()
        msg = monitor.report(data, {}, self.at_11.isoformat(), {}, self.at_11)
        self.assertIn('27.12.2026, 11:00 Камчатка', msg)
        self.assertIn('28.12.2026 08:00 – 28.12.2026 11:00', msg)
        self.assertIn('Осталось: недоступно', msg)
        self.assertIn('прогноз', msg)
        self.assertNotIn('официальный анонс', msg)
        stale = monitor.report(data, {'forecast': 'timeout'}, self.at_11.isoformat(), self.personal(), self.at_11)
        self.assertNotIn('ориентировочное окно', stale)
        self.assertIn('сохранённые данные', stale)
        self.assertEqual(monitor.seconds_to_next_check(self.at_11 - timedelta(seconds=12)), 12)

    def test_overnight_forecast_window(self):
        data = {'time_window': {'start_hour': 22, 'end_hour': 2, 'timezone': 'UTC'}}
        now = datetime(2026, 12, 27, 1, tzinfo=timezone.utc)
        start, end = monitor.forecast_window(data, now)
        self.assertLess(start, now)
        self.assertGreater(end, now)

    def test_expired_personal_data_not_presented_as_current(self):
        msg = monitor.report({}, {}, None, self.personal(), self.at_11 + timedelta(hours=1))
        self.assertNotIn('43%', msg)
        self.assertIn('Данные аккаунта: недоступны', msg)

    def test_personal_missing_fields_and_wrong_bucket(self):
        payload = {'rateLimitsByLimitId': {'other': {'primary': {'usedPercent': 0, 'windowDurationMins': 300}}}}
        self.assertEqual(monitor.normalize_personal_limits(payload, self.at_11.isoformat())['windows'], {})
        payload = {'rateLimits': {'primary': {'usedPercent': None, 'windowDurationMins': 300}}}
        self.assertEqual(monitor.normalize_personal_limits(payload, self.at_11.isoformat())['windows'], {})

    def test_monitor_only_never_uses_telegram_or_personal_limits(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            with patch.object(monitor, 'STATE', path), patch.object(sys, 'argv', ['monitor', '--monitor-only']), \
                    patch.object(monitor, 'fetch_sources', return_value=(self.payload(), {})), \
                    patch.object(monitor, 'read_credentials') as credentials, \
                    patch.object(monitor, 'read_personal_limits') as personal, \
                    patch.object(monitor, 'send') as send:
                monitor.main()
                credentials.assert_not_called()
                personal.assert_not_called()
                send.assert_not_called()
            self.assertNotIn('personal', monitor.load_state(path))

    def test_commands_preserved(self):
        state = {'snapshot': self.payload(), 'last_check': self.at_11.isoformat()}
        self.assertIn('ЕЖЕДНЕВНАЯ СВОДКА', monitor.command_text('/reset', state))
        self.assertIn('Источники', monitor.command_text('/sources', state))
        self.assertIn('Статус монитора', monitor.command_text('/status', state))


if __name__ == '__main__':
    unittest.main()
