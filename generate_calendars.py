#!/usr/bin/env python3
"""Generate subscribable iCalendar feeds for four live-service games."""

from __future__ import annotations

import hashlib
import html
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo


OUTPUT_DIR = Path(__file__).parent / "public"
USER_AGENT = "Mozilla/5.0 (compatible; GameEventCalendar/1.0; +https://github.com/)"
JST = ZoneInfo("Asia/Tokyo")
PUBLISHED_ROOT = "https://maxbaka-poe.github.io/game-code-notifier/"
HOYO_GAMES = ("genshin", "starrail", "zenless")
ENDFIELD_SOURCE = "https://game8.jp/arknights-endfield/758288"

GAMES = {
    "genshin": {"name": "原神", "api": "genshin", "color": "#4ea4c8"},
    "starrail": {"name": "崩壊：スターレイル", "api": "starrail", "color": "#8b78d0"},
    "zenless": {"name": "ゼンレスゾーンゼロ", "api": "zenless", "color": "#f2a900"},
    "endfield": {"name": "アークナイツ：エンドフィールド", "color": "#d35d4b"},
}


@dataclass(frozen=True)
class Event:
    game: str
    event_id: str
    title: str
    start: datetime
    end: datetime | None
    category: str = "イベント"
    description: str = ""
    url: str = ""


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
                time.sleep(2**attempt)
    raise RuntimeError(f"取得に失敗しました: {url}: {last_error}")


def timestamp(value: object) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(int(value), UTC)
    except (TypeError, ValueError, OSError):
        return None


def fetch_hoyo_events(game: str, api_game: str) -> list[Event]:
    url = f"https://api.ennead.cc/mihoyo/{api_game}/calendar?lang=ja-jp"
    payload = json.loads(request_bytes(url).decode("utf-8"))
    result: list[Event] = []
    sections = (("events", "イベント"), ("banners", "跳躍・変調・祈願"), ("challenges", "定期コンテンツ"))
    for section, category in sections:
        for index, item in enumerate(payload.get(section, [])):
            start = timestamp(item.get("start_time"))
            end = timestamp(item.get("end_time"))
            if not start or not end or end <= start:
                continue
            title = str(item.get("name") or item.get("title") or "").strip()
            if not title:
                if item.get("agents"):
                    title = " / ".join(str(x.get("name", "")) for x in item["agents"] if x.get("name"))
                elif item.get("characters"):
                    title = " / ".join(str(x.get("name", "")) for x in item["characters"] if x.get("name"))
            if not title:
                title = f"{category} {index + 1}"
            raw_id = item.get("id") or item.get("banner_type") or index
            result.append(
                Event(
                    game=game,
                    event_id=f"{section}-{raw_id}-{int(start.timestamp())}",
                    title=title,
                    start=start,
                    end=end,
                    category=category,
                    description=str(item.get("description") or "").strip(),
                    url=url,
                )
            )
    if not result:
        raise RuntimeError("期間付きイベントが0件でした")
    return result


class TableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_row = False
        self.in_cell = False
        self.cell_text: list[str] = []
        self.cell_images: list[str] = []
        self.row: list[str] = []
        self.rows: list[list[str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.in_row = True
            self.row = []
        elif self.in_row and tag in {"td", "th"}:
            self.in_cell = True
            self.cell_text = []
            self.cell_images = []
        elif self.in_cell and tag == "img":
            alt = dict(attrs).get("alt") or ""
            if alt:
                self.cell_images.append(alt)

    def handle_data(self, data: str) -> None:
        if self.in_cell:
            text = " ".join(data.split())
            if text:
                self.cell_text.append(text)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self.in_cell:
            self.row.append(" ".join(self.cell_text or self.cell_images).strip())
            self.in_cell = False
        elif tag == "tr" and self.in_row:
            if self.row:
                self.rows.append(self.row)
            self.in_row = False


DATE_RANGE = re.compile(
    r"(?P<sy>20\d{2})/(?P<sm>\d{1,2})/(?P<sd>\d{1,2})"
    r"(?:[（(][^）)]*[）)])?\s*(?P<sh>\d{1,2}):(?P<smin>\d{2})\s*[~〜～]\s*"
    r"(?:(?P<ey>20\d{2})/(?P<em>\d{1,2})/(?P<ed>\d{1,2})"
    r"(?:[（(][^）)]*[）)])?\s*(?P<eh>\d{1,2}):(?P<emin>\d{2}))?"
)
EVENT_HEADINGS = {"期間限定イベント一覧", "開催中の最新イベント", "開催予定のイベント一覧"}
H2 = re.compile(r"<h2\b[^>]*>(.*?)</h2\s*>", re.IGNORECASE | re.DOTALL)
TABLE = re.compile(r"<table\b[^>]*>.*?</table\s*>", re.IGNORECASE | re.DOTALL)


def fetch_endfield_events() -> list[Event]:
    page = request_bytes(ENDFIELD_SOURCE).decode("utf-8", "replace")
    headings = list(H2.finditer(page))
    events: dict[tuple[str, datetime], Event] = {}
    found_table = False
    for index, heading in enumerate(headings):
        label = html.unescape(re.sub(r"<[^>]*>", "", heading[1])).strip()
        if label not in EVENT_HEADINGS:
            continue
        section_end = headings[index + 1].start() if index + 1 < len(headings) else len(page)
        for table in TABLE.finditer(page, heading.end(), section_end):
            parser = TableParser()
            parser.feed(table[0])
            if not parser.rows or parser.rows[0][0] not in {"イベント", "イベント名"}:
                continue
            found_table = True
            for row in parser.rows[1:]:
                if len(row) < 2:
                    continue
                title = row[0].removesuffix("画像").strip()
                details = " ".join(row[1:])
                match = DATE_RANGE.search(details)
                if not title or not match:
                    continue

                def date(prefix: str) -> datetime:
                    return datetime(*(int(match[prefix + part]) for part in ("y", "m", "d", "h", "min")),
                                    tzinfo=JST).astimezone(UTC)

                try:
                    start = date("s")
                    end = date("e") if match["ey"] else None
                except ValueError:
                    continue
                if end is not None and end <= start:
                    continue
                key = (title, start)
                if key in events and (events[key].end is not None or end is None):
                    continue
                # A scheduled start and the same event once its end is announced share a UID.
                event_id = hashlib.sha256(f"{title}|{start.isoformat()}".encode()).hexdigest()[:20]
                if end is None:
                    details += " 終了日時は未掲載"
                events[key] = Event("endfield", event_id, title, start, end,
                                    description=details[:800], url=ENDFIELD_SOURCE)
    if not found_table:
        raise RuntimeError("エンドフィールドのイベント表を発見できませんでした")
    if not events:
        raise RuntimeError("エンドフィールドの期間付きイベントが0件でした")
    return list(events.values())


def ics_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace(",", "\\,").replace(";", "\\;")


def fold(line: str) -> list[str]:
    # iCalendar recommends 75 octets. Folding by characters is safe for UTF-8 readers
    # and avoids splitting a multibyte character.
    chunks: list[str] = []
    current = ""
    current_bytes = 0
    for char in line:
        size = len(char.encode("utf-8"))
        if current and current_bytes + size > 70:
            chunks.append(current)
            current = " " + char
            current_bytes = 1 + size
        else:
            current += char
            current_bytes += size
    chunks.append(current)
    return chunks


def format_utc(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def calendar_header(name: str) -> list[str]:
    return [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Game Event Calendar//JA//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{ics_escape(name)}",
        "X-WR-TIMEZONE:Asia/Tokyo",
        "REFRESH-INTERVAL;VALUE=DURATION:PT6H",
        "X-PUBLISHED-TTL:PT6H",
    ]


def render_ics(name: str, events: list[Event], generated_at: datetime) -> str:
    lines = calendar_header(name)
    for event in sorted(events, key=lambda item: (item.start, item.end or item.start, item.title)):
        game_name = str(GAMES[event.game]["name"])
        description = f"種別: {event.category}"
        if event.description:
            description += f"\n{event.description}"
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{event.game}-{event.event_id}@game-event-calendar",
                f"DTSTAMP:{format_utc(generated_at)}",
                f"DTSTART:{format_utc(event.start)}",
                *([f"DTEND:{format_utc(event.end)}"] if event.end is not None else []),
                f"SUMMARY:{ics_escape(f'【{game_name}】{event.title}')}",
                f"DESCRIPTION:{ics_escape(description)}",
                f"CATEGORIES:{ics_escape(game_name)},{ics_escape(event.category)}",
                f"URL:{ics_escape(event.url)}",
                "STATUS:CONFIRMED",
                "TRANSP:TRANSPARENT",
                "END:VEVENT",
            ]
        )
    lines.append("END:VCALENDAR")
    folded = [part for line in lines for part in fold(line)]
    return "\r\n".join(folded) + "\r\n"


def render_index(counts: dict[str, int], updated: datetime, stale: set[str]) -> str:
    cards = []
    for game, meta in GAMES.items():
        status = '（前回のデータ）' if game in stale else ''
        cards.append(
            f'<li style="border-left:6px solid {meta["color"]}"><b>{html.escape(str(meta["name"]))}</b>'
            f'<span>{counts.get(game, 0)}件{status}</span><a href="{game}.ics">ICS URL</a></li>'
        )
    hoyo_status = "（一部は前回のデータ）" if stale.intersection(HOYO_GAMES) else ""
    endfield_status = "（前回のデータ）" if "endfield" in stale else ""
    return f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ゲームイベントカレンダー</title><style>
body{{font-family:system-ui,sans-serif;max-width:760px;margin:40px auto;padding:0 18px;color:#222}}
ul{{list-style:none;padding:0}}li{{display:grid;grid-template-columns:1fr auto auto;gap:18px;padding:16px;margin:12px 0;background:#f5f5f5}}
a{{color:#0969da}}code{{background:#eee;padding:2px 5px}}small{{color:#666}}
</style></head><body><h1>ゲームイベントカレンダー</h1>
<p>Googleカレンダーの「他のカレンダー」→「URLで追加」に、リンク先URLを登録してください。</p>
<h2>まとめカレンダー</h2>
<ul>
<li style="border-left:6px solid #7857c8"><b>HoYoverse 3作品</b><span>{sum(counts.get(game, 0) for game in HOYO_GAMES)}件{hoyo_status}</span><a href="hoyoverse.ics">ICS URL</a></li>
<li style="border-left:6px solid {GAMES['endfield']['color']}"><b>アークナイツ：エンドフィールド</b><span>{counts.get('endfield', 0)}件{endfield_status}</span><a href="endfield.ics">ICS URL</a></li>
</ul>
<h2>作品別カレンダー</h2><ul>{''.join(cards)}</ul>
<p><small>最終生成: {updated.astimezone(JST).strftime('%Y-%m-%d %H:%M JST')}</small></p>
<p><small>ファン作成の非公式カレンダーです。日時は情報源の更新やメンテナンスで変更される場合があります。</small></p>
</body></html>"""


def event_blocks(feed: str, game: str) -> list[str]:
    lines = feed.splitlines()
    if not lines or lines[0] != "BEGIN:VCALENDAR" or lines[-1] != "END:VCALENDAR":
        raise ValueError("無効なiCalendarです")
    body = "\n".join(lines)
    blocks = re.findall(r"^BEGIN:VEVENT\n.*?^END:VEVENT$", body, re.MULTILINE | re.DOTALL)
    if any(not re.search(rf"^UID:{re.escape(game)}-", block, re.MULTILINE)
           or not re.search(r"^DTSTART:\d{8}T\d{6}Z$", block, re.MULTILINE)
           for block in blocks):
        raise ValueError("予期しないイベント形式です")
    return blocks


def main() -> int:
    generated_at = datetime.now(UTC)
    feeds: dict[str, str] = {}
    blocks: dict[str, list[str]] = {}
    failures: dict[str, Exception] = {}
    for game, meta in GAMES.items():
        try:
            events = fetch_endfield_events() if game == "endfield" else fetch_hoyo_events(game, str(meta["api"]))
            feeds[game] = render_ics(f"ゲームイベント：{meta['name']}", events, generated_at)
            blocks[game] = event_blocks(feeds[game], game)
        except Exception as exc:
            failures[game] = exc
    if len(failures) == len(GAMES):
        raise RuntimeError(f"全作品のイベント取得に失敗しました: {failures}")

    for game, exc in failures.items():
        print(f"警告: {GAMES[game]['name']}: {exc}（公開済みのデータを維持）")
        try:
            previous = request_bytes(f"{PUBLISHED_ROOT}{game}.ics").decode("utf-8")
            blocks[game] = event_blocks(previous, game)
            if not blocks[game]:
                raise ValueError("公開済みイベントが0件です")
            feeds[game] = previous
        except Exception as fallback_error:
            raise RuntimeError(f"{game}: 前回データも取得できないため、既存の配信を維持します") from fallback_error

    combined = [event for game in HOYO_GAMES for event in blocks[game]]

    def start_time(event: str) -> str:
        return next(line for line in event.splitlines() if line.startswith("DTSTART:"))

    header = [part for line in calendar_header("ゲームイベント：HoYoverse 3作品") for part in fold(line)]
    body = [block.replace("\n", "\r\n") for block in sorted(combined, key=start_time)]
    feeds["hoyoverse"] = "\r\n".join(header + body + ["END:VCALENDAR", ""])

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    # The former four-game feed is intentionally removed; the other URLs stay stable.
    (OUTPUT_DIR / "all.ics").unlink(missing_ok=True)
    for game, feed in feeds.items():
        (OUTPUT_DIR / f"{game}.ics").write_bytes(feed.encode("utf-8"))
    counts = {game: len(blocks[game]) for game in GAMES}
    (OUTPUT_DIR / "index.html").write_text(render_index(counts, generated_at, set(failures)), encoding="utf-8")
    print(f"Generated {sum(counts.values())} events: " + ", ".join(f"{game}={n}" for game, n in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
