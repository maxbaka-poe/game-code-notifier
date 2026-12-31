#!/usr/bin/env python3
"""Notify Discord when new redemption codes appear."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path


STATE_PATH = Path(__file__).parent / "data" / "seen_codes.json"
USER_AGENT = "Mozilla/5.0 (compatible; GameCodeNotifier/1.0; +https://github.com/)"

HOYO_GAMES = {
    "genshin": {
        "name": "原神",
        "api_game": "genshin",
        "color": 0x4EA4C8,
        "redeem": "https://genshin.hoyoverse.com/ja/gift?code={code}",
    },
    "starrail": {
        "name": "崩壊：スターレイル",
        "api_game": "hkrpg",
        "color": 0x8B78D0,
        "redeem": "https://hsr.hoyoverse.com/gift?code={code}",
    },
    "zenless": {
        "name": "ゼンレスゾーンゼロ",
        "api_game": "nap",
        "color": 0xF2A900,
        "redeem": "https://zenless.hoyoverse.com/redemption?code={code}",
    },
}

ENDFIELD_SOURCE = "https://game8.jp/arknights-endfield/751279"
AZPRO_SOURCE = "https://kibosoku.com/archives/gift-code-ichiran/"
JST = timezone(timedelta(hours=9))


@dataclass(frozen=True)
class Code:
    game: str
    value: str
    rewards: str = ""
    note: str = ""
    source: str = ""


def request_bytes(url: str, *, attempts: int = 3) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read()
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"取得に失敗しました: {url}: {last_error}")


def fetch_hoyo_codes(game: str, api_game: str) -> list[Code]:
    url = "https://hoyo-codes.seria.moe/codes?" + urllib.parse.urlencode({"game": api_game})
    payload = json.loads(request_bytes(url).decode("utf-8"))
    result: list[Code] = []
    for item in payload.get("codes", []):
        value = str(item.get("code", "")).strip().upper()
        if value and item.get("status") == "OK":
            result.append(
                Code(
                    game=game,
                    value=value,
                    rewards=str(item.get("rewards", "")).strip(),
                    source="HoYo Codes API",
                )
            )
    return result


class _EndfieldTableParser(HTMLParser):
    """Read all rows in the active-code heading, not just the first table."""
    def __init__(self) -> None:
        super().__init__()
        self.heading: int | None = None
        self.heading_text: list[str] = []
        self.active_level: int | None = None
        self.found_heading = False
        self.table_depth = 0
        self.in_row = False
        self.row_code = ""
        self.row_text: list[str] = []
        self.rows: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if re.fullmatch(r"h[1-6]", tag):
            level = int(tag[1])
            if self.active_level is not None and level <= self.active_level:
                self.active_level = None
                self.table_depth = 0
                self.in_row = False
            self.heading = level
            self.heading_text = []
        elif self.active_level is not None:
            if tag == "table":
                self.table_depth += 1
            elif self.table_depth and tag == "tr":
                self.in_row = True
                self.row_code = ""
                self.row_text = []
            elif self.in_row and tag == "input":
                classes = (attributes.get("class") or "").split()
                if "a-clipboard__textInput" in classes:
                    self.row_code = (attributes.get("value") or "").strip().upper()

    def handle_data(self, data: str) -> None:
        if self.heading is not None:
            self.heading_text.append(data)
        if self.in_row:
            text = " ".join(data.split())
            if text:
                self.row_text.append(text)

    def handle_endtag(self, tag: str) -> None:
        if self.heading is not None and tag == f"h{self.heading}":
            title = re.sub(r"\s+", "", "".join(self.heading_text))
            if title in ("使用可能なシリアルコード", "使用可能なシリアルコード一覧"):
                self.active_level = self.heading
                self.found_heading = True
            elif any(marker in title for marker in ("期限切れ", "使用不可", "配布終了")):
                self.active_level = None
            self.heading = None
        elif tag == "tr" and self.in_row:
            if self.row_code:
                self.rows.append((self.row_code, " ".join(self.row_text)))
            self.in_row = False
        elif tag == "table" and self.table_depth:
            self.table_depth -= 1


def _explicitly_expired(value: str, now: datetime) -> bool:
    """Only use explicit full dates; never invent a year or an expiry for unknown dates."""
    if any(marker in value for marker in ("期限切れ", "配布終了", "使用不可")):
        return True
    match = re.search(
        r"(?P<year>20\d{2})\s*[年/.-]\s*(?P<month>\d{1,2})\s*[月/.-]\s*(?P<day>\d{1,2})日?"
        r"(?:\s*[（(][^）)]{1,5}[）)])?(?:\s*(?P<hour>\d{1,2})[:：](?P<minute>\d{2}))?",
        value,
    )
    if not match:
        return False
    hour = int(match["hour"]) if match["hour"] is not None else 23
    minute = int(match["minute"]) if match["minute"] is not None else 59
    # These sources are Japanese; use JST for their dates unless an offset is stated.
    zone = JST
    tz = re.search(r"UTC\s*([+-])\s*(\d{1,2})(?::(\d{2}))?", value)
    if tz:
        offset = timedelta(hours=int(tz[2]), minutes=int(tz[3] or 0))
        try:
            zone = timezone(offset if tz[1] == "+" else -offset)
        except ValueError:
            return False
    try:
        end = datetime(int(match["year"]), int(match["month"]), int(match["day"]), hour, minute, 59, tzinfo=zone)
    except ValueError:
        return False
    return now > end


def _fetch_endfield_primary(*, now: datetime | None = None) -> list[Code]:
    page = request_bytes(ENDFIELD_SOURCE).decode("utf-8", "replace")
    parser = _EndfieldTableParser()
    parser.feed(page)
    if not parser.found_heading:
        raise RuntimeError("エンドフィールドの使用可能なコード欄を発見できませんでした")
    now = now or datetime.now(JST)
    result: list[Code] = []
    seen: set[str] = set()
    for value, row_text in parser.rows:
        if not re.fullmatch(r"[A-Z0-9]{6,32}", value) or value in seen:
            continue
        clean_text = html.unescape(row_text).strip()
        # Expired rows can occasionally remain in an active-code table.
        if _explicitly_expired(clean_text, now):
            continue
        seen.add(value)
        result.append(Code(game="endfield", value=value, note=clean_text[:700], source=ENDFIELD_SOURCE))
    if not result:
        raise RuntimeError("エンドフィールドのコードが0件でした。ページ構造を確認してください")
    return result


class _AzProTableParser(HTMLParser):
    """A JP-only, official-announcement-backed table from a public guide."""
    TARGET = "日本版の引き換えコード(公式の告知で確認できたもの)"

    def __init__(self) -> None:
        super().__init__()
        self.in_table = False
        self.caption: list[str] | None = None
        self.is_target = False
        self.found_table = False
        self.row: list[str] | None = None
        self.cell: list[str] | None = None
        self.rows: list[list[str]] = []
        self.link_url = ""
        self.link_text: list[str] = []
        self.official_links: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self.in_table = True
            self.is_target = False
        elif self.in_table and tag == "caption":
            self.caption = []
        elif self.is_target and tag == "tr":
            self.row = []
        elif self.row is not None and tag in ("td", "th"):
            self.cell = []
        if tag == "a":
            href = dict(attrs).get("href") or ""
            if re.fullmatch(r"https://(?:x|twitter)\.com/AzurPromilia_JP/status/[0-9]{10,22}/?", href):
                self.link_url = href
                self.link_text = []

    def handle_data(self, data: str) -> None:
        if self.caption is not None:
            self.caption.append(data)
        if self.cell is not None:
            self.cell.append(data)
        if self.link_url:
            self.link_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "caption" and self.caption is not None:
            caption = re.sub(r"\s+", "", "".join(self.caption)).replace("（", "(").replace("）", ")")
            self.is_target = caption == self.TARGET
            self.found_table |= self.is_target
            self.caption = None
        elif tag in ("td", "th") and self.cell is not None and self.row is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        elif tag == "table":
            self.in_table = False
            self.is_target = False
        if tag == "a" and self.link_url:
            self.official_links.append((" ".join("".join(self.link_text).split()), self.link_url))
            self.link_url = ""
            self.link_text = []


def _fetch_azurpromilia_primary(*, now: datetime | None = None) -> list[Code]:
    page = request_bytes(AZPRO_SOURCE).decode("utf-8", "replace")
    parser = _AzProTableParser()
    parser.feed(page)
    if not parser.found_table:
        raise RuntimeError("アズールプロミリア日本版の公式告知コード表を発見できませんでした")
    now = now or datetime.now(JST)
    result: list[Code] = []
    seen: set[str] = set()
    verified_rows = 0
    for row in parser.rows:
        if len(row) != 4:
            continue
        value, deadline, rewards, authority = row
        # Do not promote cross-region or player-reported codes. Preserve source casing.
        if not re.fullmatch(r"[A-Za-z0-9]{6,32}", value):
            continue
        if not ("公式" in authority and "AzurPromilia_JP" in authority):
            continue
        verified_rows += 1
        if value in seen or _explicitly_expired(deadline, now):
            continue
        seen.add(value)
        source = AZPRO_SOURCE
        for label, url in parser.official_links:
            if re.search(r"(?<![A-Za-z0-9])" + re.escape(value) + r"(?![A-Za-z0-9])", label):
                source += " / 公式告知: " + url
                break
        note = f"日本版 / 使用期限：{deadline or '不明'} / {authority}"
        result.append(Code(game="azurpromilia", value=value, rewards=rewards[:700], note=note[:700], source=source))
    if not verified_rows:
        raise RuntimeError("アズールプロミリア日本版の公式告知コード行が0件でした。ページ構造を確認してください")
    return result


class _GachaFeedParser(HTMLParser):
    """Extract only the public JSON data of the exact game's code panel."""
    def __init__(self, game: str) -> None:
        super().__init__()
        self.game = game
        self.section_depth = 0
        self.script: list[str] | None = None
        self.payloads: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "section":
            if self.section_depth:
                self.section_depth += 1
            elif attributes.get("data-codes") == self.game:
                self.section_depth = 1
        elif self.section_depth and tag == "script" and attributes.get("type") == "application/json":
            self.script = []

    def handle_data(self, data: str) -> None:
        if self.script is not None:
            self.script.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self.script is not None:
            self.payloads.append("".join(self.script))
            self.script = None
        elif tag == "section" and self.section_depth:
            self.section_depth -= 1


def _fetch_gachafeed_codes(game: str, *, now: datetime | None = None) -> list[Code]:
    # This is public data embedded in the source HTML, not a claimed supported API.
    if game not in ("endfield", "azurpromilia"):
        raise ValueError("未対応のゲーム")
    url = f"https://gachafeed.moe/ja/{game}/codes/"
    parser = _GachaFeedParser(game)
    parser.feed(request_bytes(url).decode("utf-8", "replace"))
    if len(parser.payloads) != 1:
        raise RuntimeError("予備情報源のコードデータを発見できませんでした")
    rows = json.loads(parser.payloads[0])
    if not isinstance(rows, list):
        raise RuntimeError("予備情報源のデータ形式が変わりました")
    now = now or datetime.now(JST)
    result: list[Code] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("game") != game or row.get("status") != "active":
            continue
        # Restrict fallback to official-X-derived codes, not arbitrary manual submissions.
        sources = row.get("sources")
        if not isinstance(sources, list) or "x-codes" not in sources:
            continue
        region = row.get("region")
        if game == "azurpromilia" and region != "JP":
            continue
        if game == "endfield" and region not in (None, "JP", "ASIA", "GLOBAL"):
            continue
        value = row.get("code")
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9]{6,32}", value):
            continue
        if value in seen:
            continue
        note = "日本版 / " if game == "azurpromilia" else ""
        expires = row.get("expiresAt")
        if expires:
            try:
                end = datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
                if end.tzinfo is None or now > end:
                    continue
            except ValueError:
                continue
            note += f"使用期限：{end.astimezone(JST):%Y/%m/%d %H:%M} JST（掲載情報）"
        else:
            note += "使用期限：不明"
        note += " / 公式X由来のコード（予備情報源の掲載情報）"
        seen.add(value)
        result.append(Code(
            game=game,
            value=value,
            rewards=str(row.get("rewards", "") or "")[:700],
            note=note,
            source=url,
        ))
    return result


def _warn(message: str) -> None:
    print(f"警告: {message}", file=sys.stderr)
    # Keep one game's failure visible in the workflow even though the others succeeded.
    # Escape runner-command delimiters; never include the webhook secret.
    if os.environ.get("GITHUB_ACTIONS") == "true" and "--dry-run" not in sys.argv:
        escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::warning title=ゲームコード取得::{escaped}")


def _fetch_with_fallback(game: str, primary, *, now: datetime | None) -> list[Code]:
    try:
        return primary(now=now)
    except Exception as primary_error:
        try:
            result = _fetch_gachafeed_codes(game, now=now)
        except Exception as fallback_error:
            raise RuntimeError(f"主情報源: {primary_error}; 予備情報源: {fallback_error}") from fallback_error
        _warn(f"{game}: 主情報源の取得失敗 ({primary_error})。予備情報源を使用: {len(result)}件")
        return result


def fetch_endfield_codes(*, now: datetime | None = None) -> list[Code]:
    return _fetch_with_fallback("endfield", _fetch_endfield_primary, now=now)


def fetch_azurpromilia_codes(*, now: datetime | None = None) -> list[Code]:
    return _fetch_with_fallback("azurpromilia", _fetch_azurpromilia_primary, now=now)


def load_seen() -> dict[str, list[str]]:
    if not STATE_PATH.exists():
        return {}
    return json.loads(STATE_PATH.read_text(encoding="utf-8"))


def save_seen(codes: list[Code], previous: dict[str, list[str]], successful_games: set[str]) -> None:
    # Keep a history of previously observed codes. Temporary omissions or an empty
    # successful game must not cause repeated notifications or suppress its next code.
    accumulated = {game: set(values) for game, values in previous.items()}
    for game in successful_games:
        accumulated.setdefault(game, set())
    for item in codes:
        accumulated.setdefault(item.game, set()).add(item.value)
    grouped = {game: sorted(values) for game, values in sorted(accumulated.items())}
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(grouped, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def game_meta(game: str) -> dict[str, object]:
    if game == "endfield":
        return {
            "name": "アークナイツ：エンドフィールド",
            "color": 0xD35D4B,
            "redeem": "",
        }
    if game == "azurpromilia":
        return {
            "name": "アズールプロミリア",
            "color": 0x69B9D3,
            "redeem": "",
        }
    return HOYO_GAMES[game]


def discord_payload(item: Code) -> dict[str, object]:
    meta = game_meta(item.game)
    fields: list[dict[str, object]] = [
        {"name": "コード", "value": f"```{item.value}```", "inline": False}
    ]
    if item.rewards:
        fields.append({"name": "報酬", "value": item.rewards[:1000], "inline": False})
    if item.note:
        fields.append({"name": "掲載内容", "value": item.note[:1000], "inline": False})

    redeem_template = str(meta.get("redeem", ""))
    description = "新しい交換コードを検出しました。"
    if item.game == "endfield":
        description += "\nゲーム内の設定 → 外部サイトとアカウント → コードの引き換え"
    elif item.game == "azurpromilia":
        description += "\n日本版のゲーム内：設定 → アカウント → 引き換えコード"
    if redeem_template:
        redeem_url = redeem_template.format(code=urllib.parse.quote(item.value))
        description += f"\n[公式交換ページを開く]({redeem_url})"

    return {
        "username": "Columbina",
        "allowed_mentions": {"parse": []},
        "embeds": [
            {
                "title": f"🎁 {meta['name']}：新しい交換コード",
                "description": description,
                "color": int(meta["color"]),
                "fields": fields,
                "footer": {"text": f"情報源: {item.source}"},
            }
        ],
    }


def _post_discord(webhook_url: str, payload: dict[str, object]) -> None:
    # Discord's default wait=false may return success without storing a message.
    # Preserve thread parameters while asking for a message object as confirmation.
    parts = urllib.parse.urlsplit(webhook_url)
    query = [(key, val) for key, val in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if key != "wait"]
    query.append(("wait", "true"))
    url = urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if response.status != 200:
                raise RuntimeError(f"Discord通知の確認に失敗しました: HTTP {response.status}")
            try:
                message = json.loads(response.read().decode("utf-8"))
            except (ValueError, UnicodeError):
                raise RuntimeError("Discord通知の確認応答が不正です") from None
            if not isinstance(message, dict) or not re.fullmatch(r"[0-9]{17,22}", str(message.get("id", ""))):
                raise RuntimeError("Discord通知の確認にメッセージIDがありません")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Discord通知に失敗しました: HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError):
        raise RuntimeError("Discord通知に失敗しました: 通信エラー") from None


def send_discord(webhook_url: str, item: Code) -> None:
    _post_discord(webhook_url, discord_payload(item))


def send_test_discord(webhook_url: str) -> None:
    _post_discord(
        webhook_url,
        {
            "username": "Columbina",
            "content": "✅ 接続テスト成功：ゲーム交換コード通知を受信できます。",
            "allowed_mentions": {"parse": []},
        },
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Discordへ送信せず取得結果を表示")
    parser.add_argument("--notify-all", action="store_true", help="既知を含む現在の全コードを通知")
    parser.add_argument("--test-webhook", action="store_true", help="Discordへ接続テストを1件送信")
    args = parser.parse_args()

    all_codes: list[Code] = []
    failures: list[str] = []
    successful_games: set[str] = set()
    for game, meta in HOYO_GAMES.items():
        try:
            all_codes.extend(fetch_hoyo_codes(game, str(meta["api_game"])))
            successful_games.add(game)
        except Exception as exc:  # Keep the other games working if one source fails.
            failures.append(f"{meta['name']}: {exc}")
    try:
        all_codes.extend(fetch_endfield_codes())
        successful_games.add("endfield")
    except Exception as exc:
        failures.append(f"アークナイツ：エンドフィールド: {exc}")

    try:
        all_codes.extend(fetch_azurpromilia_codes())
        successful_games.add("azurpromilia")
    except Exception as exc:
        failures.append(f"アズールプロミリア: {exc}")

    if not successful_games:
        print("全情報源の取得に失敗しました", file=sys.stderr)
        for failure in failures:
            print(f"- {failure}", file=sys.stderr)
        return 1

    # Preserve the first source's richer row when duplicate code entries occur.
    unique: dict[tuple[str, str], Code] = {}
    for item in all_codes:
        unique.setdefault((item.game, item.value), item)
    all_codes = list(unique.values())
    seen = load_seen()
    first_run = not bool(seen)
    new_codes = [
        item
        for item in all_codes
        if (item.game in seen or (bool(seen) and item.game == 'azurpromilia'))
        and item.value not in set(seen.get(item.game, []))
    ]

    if args.dry_run:
        print(json.dumps([asdict(item) for item in all_codes], ensure_ascii=False, indent=2))
        print(
            f"取得: {len(all_codes)}件 / 新規候補: {len(new_codes)}件 / 初回: {first_run}",
            file=sys.stderr,
        )
        for failure in failures:
            _warn(failure)
        return 0
    else:
        webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
        if not webhook_url:
            print("DISCORD_WEBHOOK_URLが設定されていません", file=sys.stderr)
            return 1
        if args.test_webhook:
            send_test_discord(webhook_url)
            print("Discord接続テストを送信しました")
        targets = all_codes if args.notify_all else new_codes
        for item in targets:
            send_discord(webhook_url, item)
            print(f"通知: {game_meta(item.game)['name']} / {item.value}")

    save_seen(all_codes, seen, successful_games)
    print(f"取得: {len(all_codes)}件 / 新規: {len(new_codes)}件 / 初回: {first_run}")
    for failure in failures:
        _warn(failure)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
