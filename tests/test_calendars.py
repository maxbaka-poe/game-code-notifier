import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import generate_calendars as g

SOURCE = '''
<h2 id="hl_2"><span>開催中の最新イベント</span></h2>
<table><tr><th>イベント</th><th>開催期間/イベント内容/報酬</th></tr>
<tr><td><a><img alt="誤ったラベル画像">メインイベント</a></td>
<td><span>開催期間</span><br><b>2026/12/02(水)13:00 ~ 2026/12/23(水)05:00</b></td></tr>
</table>
<h2>別の情報</h2>
<table><tr><td>対象外</td><td>2026/12/02(水)13:00 ~ 2026/12/23(水)05:00</td></tr></table>
<h2>開催予定のイベント一覧</h2>
<table><tr><th>イベント</th><th>開催期間/イベント内容/報酬</th></tr>
<tr><td><img alt="開始予定画像"><b>開始予定</b></td><td><b>2026/12/16(水)13:00 ～</b><hr>配布イベント</td></tr>
<tr><td>日付未定</td><td>メンテナンス後</td></tr>
</table>
'''.encode()


class CalendarTests(unittest.TestCase):
    def test_current_and_upcoming_tables_without_fabricating_an_end(self):
        with patch.object(g, "request_bytes", return_value=SOURCE):
            events = g.fetch_endfield_events()
        self.assertEqual([e.title for e in events], ["メインイベント", "開始予定"])
        self.assertEqual(events[0].end, datetime(2026, 12, 22, 20, tzinfo=UTC))
        self.assertEqual(events[1].start, datetime(2026, 12, 16, 4, tzinfo=UTC))
        self.assertIsNone(events[1].end)
        feed = g.render_ics("test", events, datetime.now(UTC))
        self.assertEqual(feed.count("DTEND:"), 1)

    def test_endfield_failure_retains_published_feed_and_updates_hoyoverse(self):
        self.check_partial_failure("endfield")

    def test_combined_feed_retains_failed_hoyoverse_title(self):
        self.check_partial_failure("starrail")

    def check_partial_failure(self, failing):
        start = datetime(2026, 12, 16, 4, tzinfo=UTC)
        end = datetime(2026, 12, 17, 4, tzinfo=UTC)
        previous = g.render_ics("old", [g.Event(failing, "old", "old event", start, end)], start)

        def request(url):
            self.assertTrue(url.endswith(f"/{failing}.ics"), url)
            return previous.encode()

        def fresh(game, *_):
            if game == failing:
                raise RuntimeError("injected failure")
            return [g.Event(game, "new", "new event", start, end)]

        with tempfile.TemporaryDirectory() as d, patch.object(g, "OUTPUT_DIR", Path(d)), \
             patch.object(g, "fetch_hoyo_events", side_effect=fresh), \
             patch.object(g, "fetch_endfield_events", side_effect=lambda: fresh("endfield")), \
             patch.object(g, "request_bytes", side_effect=request):
            self.assertEqual(g.main(), 0)
            self.assertEqual((Path(d) / f"{failing}.ics").read_bytes(), previous.encode())
            combined = (Path(d) / "hoyoverse.ics").read_text()
            self.assertIn("UID:genshin-new@", combined)
            self.assertIn(f"UID:starrail-{'old' if failing == 'starrail' else 'new'}@", combined)
            self.assertNotIn("UID:endfield-", combined)
            self.assertIn("前回のデータ", (Path(d) / "index.html").read_text())

    def test_missing_fallback_does_not_overwrite_last_good_output(self):
        with tempfile.TemporaryDirectory() as d, patch.object(g, "OUTPUT_DIR", Path(d)), \
             patch.object(g, "fetch_hoyo_events", return_value=[]), \
             patch.object(g, "fetch_endfield_events", side_effect=RuntimeError("source failed")), \
             patch.object(g, "request_bytes", side_effect=RuntimeError("backup failed")):
            old = Path(d) / "hoyoverse.ics"
            old.write_bytes(b"previous")
            with self.assertRaises(RuntimeError):
                g.main()
            self.assertEqual(old.read_bytes(), b"previous")
