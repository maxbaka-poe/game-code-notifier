import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch, MagicMock

import check_codes as c

END_FIELD = """
<nav>使用可能なシリアルコード</nav>
<table><tr><td><input class="a-clipboard__textInput" value="OUTSIDE1"></td></tr></table>
<h3><span>使用可能な</span>シリアルコード</h3>
<table><tr><td>※コード横のボタンを押すとコピーできます。</td></tr></table>
<table><tr><th>コード</th><th>入手アイテム</th></tr>
<tr><td>期限：不明<input class="a-clipboard__textInput" value="ENDFIELDV2"></td><td>折金券×107,000</td></tr>
<tr><td>期限：なし<input class="a-clipboard__textInput" value="ENDFIELDGIFT"></td><td>報酬</td></tr>
</table>
<table><tr><td><input class="a-clipboard__textInput" value="ENDFIELDV2"></td></tr>
<tr><td>期限：なし<input class="a-clipboard__textInput" value="ENDFIELD4PC"></td><td>PC限定</td></tr></table>
<h3>期限切れのシリアルコード</h3>
<table><tr><td><input class="a-clipboard__textInput" value="OLDCODE"></td></tr></table>
<h2>入力方法</h2>
<table><tr><td><input class="a-clipboard__textInput" value="OUTSIDE2"></td></tr></table>
""".encode()
AZUR = """
<table><caption>日本版の引き換えコード(公式の告知で確認できたもの)</caption>
<tr><th>コード</th><th>使用期限</th><th>受け取れるもの</th><th>告知元</th></tr>
<tr><td><code>AZPR1126</code></td><td>2027年11月26日(金)23:59まで</td><td>秘虹晶×300</td><td>公式X(@AzurPromilia_JP)2026年11月26日</td></tr>
<tr><td>AZPR1126</td><td>2027年11月26日23:59</td><td>再掲</td><td>公式X(@AzurPromilia_JP)</td></tr>
<tr><td>AZPReXp</td><td>2026年12月30日23:59まで</td><td>旧報酬</td><td>公式X(@AzurPromilia_JP)</td></tr>
<tr><td>CNONLY900</td><td>2027年12月31日まで</td><td>報酬</td><td>中国本土公式</td></tr>
<tr><td>UNVERIFIED</td><td>不明</td><td>報酬</td><td>プレイヤー報告</td></tr>
<tr><td>NewCode12</td><td>不明</td><td>報酬</td><td>公式X(@AzurPromilia_JP)</td></tr>
</table>
<a href="https://x.com/AzurPromilia_JP/status/2125892182511083828">公式告知 AZPR1126</a>
<table><caption>海外版の引き換えコード</caption>
<tr><td>OVERSEAS99</td><td>期限なし</td><td>報酬</td><td>公式</td></tr></table>
""".encode()
NOW = datetime(2026, 12, 31, 18, 0, tzinfo=timezone(timedelta(hours=9)))


class CodeTests(unittest.TestCase):
    def test_endfield_skips_notice_table_and_ignores_expired_and_duplicate(self):
        with patch.object(c, "request_bytes", return_value=END_FIELD):
            result = c.fetch_endfield_codes()
        self.assertEqual([item.value for item in result], ["ENDFIELDV2", "ENDFIELDGIFT", "ENDFIELD4PC"])
        self.assertIn("期限：不明", result[0].note)
        self.assertIn("PC限定", result[2].note)

    def test_endfield_refuses_missing_active_section_or_empty_page(self):
        for page in (b"<html>error</html>", "<h3>使用可能なシリアルコード</h3><table><tr><td>notice</td></tr></table>".encode()):
            with patch.object(c, "request_bytes", return_value=page), self.assertRaises(RuntimeError):
                c.fetch_endfield_codes()

    def test_azur_jp_only_expiry_dedup_and_case_preservation(self):
        with patch.object(c, "request_bytes", return_value=AZUR):
            result = c.fetch_azurpromilia_codes(now=NOW)
        self.assertEqual([item.value for item in result], ["AZPR1126", "NewCode12"])
        self.assertIn("2027年11月26日", result[0].note)
        self.assertEqual(result[0].game, "azurpromilia")
        self.assertEqual(result[0].rewards, "秘虹晶×300")
        self.assertIn("https://x.com/AzurPromilia_JP/status/2125892182511083828", result[0].source)
        payload = c.discord_payload(result[0])
        self.assertIn("アズールプロミリア", payload["embeds"][0]["title"])
        self.assertNotIn("公式交換ページ", payload["embeds"][0]["description"])
        self.assertIn("設定", payload["embeds"][0]["description"])

    def test_azur_does_not_extract_other_tables_or_erase_state_on_bad_page(self):
        with patch.object(c, "request_bytes", return_value=b"<html>error</html>"), self.assertRaises(RuntimeError):
            c.fetch_azurpromilia_codes(now=NOW)

    def test_secondary_source_is_exact_game_active_official_and_region(self):
        def fixture(game, rows):
            return ('<script type="application/json">["outside"]</script>'
                    f'<section data-codes="{game}"><script type="application/json">'
                    + json.dumps(rows) + '</script></section>').encode()
        rows = [
            {"game":"azurpromilia","code":"AZPR1126","region":"JP","status":"active","sources":["x-codes"],"expiresAt":"2027-11-26T14:59:00.000Z"},
            {"game":"azurpromilia","code":"CNONLY900","region":"CN","status":"active","sources":["x-codes"]},
            {"game":"azurpromilia","code":"MANUAL123","region":"JP","status":"active","sources":["manual"]},
            {"game":"azurpromilia","code":"UNKNOWN999","status":"active","sources":["x-codes"]},
            {"game":"azurpromilia","code":"PASTCODE1","region":"JP","status":"active","sources":["x-codes"],"expiresAt":"2026-12-30T14:59:00Z"},
            {"game":"azurpromilia","code":"OLDSTATUS","region":"JP","status":"expired","sources":["x-codes"]},
            {"game":"azurpromilia","code":"BADDATE12","region":"JP","status":"active","sources":["x-codes"],"expiresAt":"broken"},
            {"game":"endfield","code":"ENDONLY11","region":"JP","status":"active","sources":["x-codes"]},
        ]
        with patch.object(c, "request_bytes", side_effect=[b"<html>bad source</html>", fixture("azurpromilia", rows)]) as get:
            got = c.fetch_azurpromilia_codes(now=NOW)
        self.assertEqual([item.value for item in got], ["AZPR1126"])
        self.assertEqual(get.call_args_list[0].args[0], c.AZPRO_SOURCE)
        self.assertEqual(get.call_args_list[1].args[0], "https://gachafeed.moe/ja/azurpromilia/codes/")
        erows = [{"game":"endfield","code":"ENDFIELDV2","status":"active","sources":["x-codes"]},
                 {"game":"endfield","code":"ENDFIELDSTEAM","status":"expired","sources":["x-codes"]}]
        with patch.object(c, "request_bytes", side_effect=[RuntimeError("primary failed"), fixture("endfield", erows)]):
            self.assertEqual([item.value for item in c.fetch_endfield_codes(now=NOW)], ["ENDFIELDV2"])

    def test_seen_history_preserved_when_active_list_temporarily_drops_code(self):
        with tempfile.TemporaryDirectory() as d, patch.object(c, "STATE_PATH", Path(d) / "seen.json"):
            c.save_seen([c.Code("endfield", "NEW123")], {"endfield":["OLD123"]}, {"endfield", "azurpromilia"})
            self.assertEqual(c.load_seen(), {"endfield":["NEW123", "OLD123"], "azurpromilia":[]})
            c.save_seen([], c.load_seen(), {"endfield"})
            self.assertEqual(c.load_seen()["endfield"], ["NEW123", "OLD123"])

    def test_webhook_wait_true_requires_a_message_id(self):
        def response(status, body):
            r = MagicMock()
            r.__enter__.return_value = r
            r.status = status
            r.read.return_value = body
            return r

        fake_url = "https://discord.com/api/webhooks/123/fake-secret?thread_id=456&wait=false"
        with patch.object(c.urllib.request, "urlopen", return_value=response(200, b'{"id":"123456789012345678"}')) as request:
            c.send_discord(fake_url, c.Code("endfield", "NEW123"))
            url = request.call_args.args[0].full_url
            self.assertIn("thread_id=456", url)
            self.assertIn("wait=true", url)
            self.assertNotIn("wait=false", url)
        for status, body in [(204, b""), (200, b"{}")]:
            with patch.object(c.urllib.request, "urlopen", return_value=response(status, body)), self.assertRaises(RuntimeError):
                c.send_discord(fake_url, c.Code("endfield", "NEW123"))

    def test_first_azur_poll_notifies_once_and_failed_source_keeps_state(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "seen.json"
            state.write_text('{"endfield":["ENDFIELD4PC","ENDFIELDGIFT"],"azurpromilia":["FIRSTOLD"]}', encoding="utf-8")
            with patch.object(c, "STATE_PATH", state), patch.object(c, "fetch_hoyo_codes", return_value=[]), \
                 patch.object(c, "fetch_endfield_codes", return_value=[c.Code("endfield","ENDFIELDV2"), c.Code("endfield","ENDFIELDGIFT")]), \
                 patch.object(c, "fetch_azurpromilia_codes", side_effect=RuntimeError("source failed")), \
                 patch.object(c, "send_discord") as send, patch.dict("os.environ", {"DISCORD_WEBHOOK_URL":"test"}), \
                 patch("sys.argv", ["check_codes.py"]), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(c.main(), 0)
                self.assertEqual([call.args[1].value for call in send.call_args_list], ["ENDFIELDV2"])
                self.assertEqual(c.load_seen()["azurpromilia"], ["FIRSTOLD"])
            state.write_text('{"endfield":["ENDFIELDV2"]}', encoding="utf-8")
            with patch.object(c, "STATE_PATH", state), patch.object(c, "fetch_hoyo_codes", return_value=[]), \
                 patch.object(c, "fetch_endfield_codes", return_value=[c.Code("endfield","ENDFIELDV2")]), \
                 patch.object(c, "fetch_azurpromilia_codes", return_value=[c.Code("azurpromilia","AZPR1126")]), \
                 patch.object(c, "send_discord") as send, patch.dict("os.environ", {"DISCORD_WEBHOOK_URL":"test"}), \
                 patch("sys.argv", ["check_codes.py"]), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(c.main(), 0)
                self.assertEqual([call.args[1].value for call in send.call_args_list], ["AZPR1126"])
                self.assertEqual(c.load_seen()["azurpromilia"], ["AZPR1126"])
                send.reset_mock()
                self.assertEqual(c.main(), 0)
                send.assert_not_called()

if __name__ == "__main__":
    unittest.main()
