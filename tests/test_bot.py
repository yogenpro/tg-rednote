"""Unit tests — no network, no Telegram, no sidecar."""

from __future__ import annotations

import json
import os
import re
import sys
from html import unescape
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot"))

from app.cache import LRU  # noqa: E402
from app.handlers import looks_like_cookie  # noqa: E402
from app.media import (  # noqa: E402
    MediaSender,
    MediaTooLarge,
    build_caption,
    chunk,
    photo_dimensions,
    split_message,
    tg_len,
    tg_truncate,
    with_resize_param,
)
from app.state import State  # noqa: E402
from app.telegram import CAPTION_LIMIT, TelegramError  # noqa: E402
from app.xhs import MediaItem, Note, cache_key, clean_text, find_link, parse_note  # noqa: E402


def visible(html: str) -> str:
    """What Telegram counts against the caption limit: the text after entity parsing."""
    return unescape(re.sub(r"<[^>]+>", "", html))


# ---- link handling ---------------------------------------------------

@pytest.mark.parametrize(
    "text,expected",
    [
        ("58 复制本条信息，打开【小红书】App查看精彩内容！ http://xhslink.com/a/AbC123，", "http://xhslink.com/a/AbC123"),
        ("https://www.xiaohongshu.com/explore/6501?xsec_token=AB_c", "https://www.xiaohongshu.com/explore/6501?xsec_token=AB_c"),
        ("xhslink.com/m/9xyz", "https://xhslink.com/m/9xyz"),
        ("look at this https://www.xiaohongshu.com/discovery/item/abc123?x=1 ok", "https://www.xiaohongshu.com/discovery/item/abc123?x=1"),
        ("no link here", None),
        ("https://example.com/explore/123", None),
        # The mainland app shares xhslink.cn, the international one xhslink.com.
        ("http://xhslink.cn/a/AbC123", "http://xhslink.cn/a/AbC123"),
        ("看看这个 https://xhslink.cn/m/2Xy9Q，很好吃", "https://xhslink.cn/m/2Xy9Q"),
        ("https://xiaohongshu.cn/explore/650a?x=1", "https://xiaohongshu.cn/explore/650a?x=1"),
        # International RedNote short share links (notes /o/... and profiles /m/...).
        ("https://r.rednote.com/o/AbC123", "https://r.rednote.com/o/AbC123"),
        ("http://r.rednote.com/o/AbC123", "http://r.rednote.com/o/AbC123"),
        ("https://r.rednote.com/m/Prof456", "https://r.rednote.com/m/Prof456"),
        ("r.rednote.com/o/AbC123", "https://r.rednote.com/o/AbC123"),
        ("看看这个r.rednote.com/o/AbC123，很好吃", "https://r.rednote.com/o/AbC123"),
        ("58 复制本条信息，打开【小红书】App查看！ https://r.rednote.com/o/AbC123?foo=1&bar=2。", "https://r.rednote.com/o/AbC123?foo=1&bar=2"),
        ("check (https://r.rednote.com/o/AbC123?x=1).", "https://r.rednote.com/o/AbC123?x=1"),
        # Host/path boundary and empty-path guards.
        ("https://other.rednote.com/o/AbC123", None),
        ("https://other.rednote.com/explore/650a", None),
        ("https://a.r.rednote.com/o/AbC123", None),
        ("foo-r.rednote.com/o/AbC123", None),
        ("foo_r.rednote.com/o/AbC123", None),
        ("user@r.rednote.com/o/AbC123", None),
        ("https://example.com/r.rednote.com/o/AbC123", None),
        ("https://r.rednote.com/", None),
        ("https://r.rednote.com", None),
        ("r.rednote.com/", None),
        ("Check https://r.rednote.com/.", None),
    ],
)
def test_find_link(text, expected):
    assert find_link(text) == expected


@pytest.mark.asyncio
async def test_resolve_normalises_without_network():
    """A long note URL must never be followed: the login wall eats the note id."""
    from app.xhs import XhsDownloader

    downloader = XhsDownloader("http://sidecar", timeout=5)
    downloader._client = None  # any network use would blow up here
    assert (
        await downloader.resolve("https://xiaohongshu.cn/explore/650a?x=1")
        == "https://www.xiaohongshu.com/explore/650a?x=1"
    )
    assert (
        await downloader.resolve("https://www.xiaohongshu.com/explore/650a")
        == "https://www.xiaohongshu.com/explore/650a"
    )


@pytest.mark.asyncio
async def test_short_links_are_resolved_here_not_by_the_sidecar():
    """The sidecar's own resolver fails intermittently; ours is the fallback-safe one."""
    import httpx

    from app.xhs import XhsDownloader

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            200, request=request,
            html="<html></html>",
        )

    downloader = XhsDownloader("http://sidecar", timeout=5)
    downloader._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    out = await downloader.resolve("http://xhslink.com/o/9m8PCZf2ef0")
    await downloader._client.aclose()

    assert seen == ["http://xhslink.com/o/9m8PCZf2ef0"], seen
    assert out == "http://xhslink.com/o/9m8PCZf2ef0"


def test_unwrap_login_wall():
    from app.xhs import _unwrap_login_wall

    wall = (
        "https://www.xiaohongshu.com/website-login/error?redirectPath="
        "https%3A%2F%2Fwww.xiaohongshu.com%2Fdiscovery%2Fitem%2F650a%3Fxsec_token%3DAB"
    )
    assert _unwrap_login_wall(wall) == (
        "https://www.xiaohongshu.com/discovery/item/650a?xsec_token=AB"
    )
    plain = "https://www.xiaohongshu.com/explore/650a"
    assert _unwrap_login_wall(plain) == plain


def test_sibling_host_swaps_both_ways():
    from app.xhs import sibling_host

    assert sibling_host("https://www.xiaohongshu.com/explore/1?t=2") == (
        "https://www.rednote.com/explore/1?t=2"
    )
    assert sibling_host("https://www.rednote.com/explore/1") == (
        "https://www.xiaohongshu.com/explore/1"
    )
    assert sibling_host("https://rednote.com/explore/1") == (
        "https://www.xiaohongshu.com/explore/1"
    )
    # r.rednote.com is a short-link host, not a note-page host: never rewrite
    # an unresolved share into a bogus www.xiaohongshu.com/o/... URL.
    assert sibling_host("https://r.rednote.com/o/AbC123") == (
        "https://r.rednote.com/o/AbC123"
    )
    assert sibling_host("https://rednote.com.example/explore/1") == (
        "https://rednote.com.example/explore/1"
    )


def _served_note_page(note_id: str = "650a", comments: int = 2) -> str:
    """A page carrying the state blob the scrapers read."""
    import json

    state = {
        "noteData": {
            "data": {
                "noteData": {"noteId": note_id, "type": "normal", "title": "T", "desc": "d",
                             "imageList": [{"url": "https://cdn/1"}], "user": {}},
                "commentData": {
                    "comments": [
                        {"content": f"c{i}", "user": {"nickname": "n"}} for i in range(comments)
                    ]
                },
            }
        }
    }
    return "<html><script>window.__INITIAL_STATE__=" + json.dumps(state) + "</script></html>"


@pytest.mark.asyncio
async def test_a_walled_domain_falls_back_to_its_sibling():
    """The two domains are one site but not one gate: with a valid token,
    xiaohongshu.com answered the wall 5/5 while rednote.com served 5/5."""
    import httpx

    from app.xhs import Note, XhsDownloader

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host == "www.xiaohongshu.com":
            # A wall: HTTP 200, parseable, and no note behind it.
            return httpx.Response(
                200, request=request,
                html="<html>nope</html>",
                headers={"location": ""},
            )
        return httpx.Response(200, request=request, html=_served_note_page())

    downloader = XhsDownloader("http://sidecar", timeout=5)
    downloader._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    note = Note(note_id="650a", kind="image",
                page_url="https://www.xiaohongshu.com/explore/650a")
    comments = await downloader.enrich(note, 5)
    await downloader._client.aclose()

    assert seen == ["www.xiaohongshu.com", "www.rednote.com"]
    assert len(comments) == 2  # recovered off the sibling


@pytest.mark.asyncio
async def test_a_page_that_works_costs_only_one_request():
    import httpx

    from app.xhs import Note, XhsDownloader

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(200, request=request, html=_served_note_page())

    downloader = XhsDownloader("http://sidecar", timeout=5)
    downloader._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    note = Note(note_id="650a", kind="image",
                page_url="https://www.xiaohongshu.com/explore/650a")
    await downloader.enrich(note, 5)
    await downloader._client.aclose()

    assert seen == ["www.xiaohongshu.com"]  # no speculative second fetch


@pytest.mark.asyncio
async def test_both_domains_walled_gives_up_rather_than_looping():
    import httpx

    from app.xhs import Note, XhsDownloader

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(200, request=request, html="<html>nope</html>")

    downloader = XhsDownloader("http://sidecar", timeout=5)
    downloader._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    note = Note(note_id="650a", kind="image",
                page_url="https://www.xiaohongshu.com/explore/650a")
    assert await downloader.enrich(note, 5) == []
    assert await downloader.from_page("https://www.rednote.com/explore/650a") is None
    await downloader._client.aclose()

    assert seen == [
        "www.xiaohongshu.com", "www.rednote.com",  # enrich
        "www.rednote.com", "www.xiaohongshu.com",  # from_page, starting the other side
    ]


def test_rednote_com_is_the_same_site_and_must_be_recognised():
    """The international domain. It serves the identical note page, but the
    sidecar rejects it outright (提取小红书作品链接失败), so it is normalised for
    that hop only."""
    from app.xhs import _normalise_host, find_link, page_url_for

    link = find_link("see https://www.rednote.com/explore/6a8860eb000000003502388c")
    assert link == "https://www.rednote.com/explore/6a8860eb000000003502388c"
    assert _normalise_host(link) == (
        "https://www.xiaohongshu.com/explore/6a8860eb000000003502388c"
    )
    assert find_link("rednote.com/discovery/item/650a").startswith("https://rednote.com/")


def test_the_page_is_read_from_the_domain_the_link_arrived_on():
    """A session belongs to one domain. The sidecar hop is always
    xiaohongshu.com; the bot's own fetches follow the shared link."""
    from app.xhs import _normalise_host, page_url_for

    shared = "https://www.rednote.com/explore/650a?xsec_token=t"
    sidecar = _normalise_host(shared)
    assert page_url_for(sidecar, shared) == "https://www.rednote.com/explore/650a?xsec_token=t"

    # r.rednote.com short links also belong to rednote.com, so resolved pages
    # are read from www.rednote.com first (with www.xiaohongshu.com as fallback).
    resolved = "https://www.xiaohongshu.com/discovery/item/650a?xsec_token=t"
    assert page_url_for(resolved, "https://r.rednote.com/o/AbC123") == (
        "https://www.rednote.com/discovery/item/650a?xsec_token=t"
    )
    assert page_url_for(resolved, "http://r.rednote.com/o/AbC123") == (
        "https://www.rednote.com/discovery/item/650a?xsec_token=t"
    )
    assert page_url_for("https://r.rednote.com/o/AbC123", "https://r.rednote.com/o/AbC123") == (
        "https://r.rednote.com/o/AbC123"
    )
    assert page_url_for(resolved, "https://other.rednote.com/o/AbC123") == resolved

    plain = "https://www.xiaohongshu.com/explore/650a"
    assert page_url_for(plain, plain) == plain


def test_a_rednote_profile_link_is_still_a_profile():
    from app.xhs import _PROFILE_ONLY_RE

    assert _PROFILE_ONLY_RE.match("https://www.rednote.com/user/profile/5f2b")


def test_unwrap_the_security_wall():
    """XHS's bot check is a second wall shape, and it answers HTTP 200 — so
    nothing downstream notices it unless it is recognised by name."""
    from app.xhs import _unwrap_login_wall, is_wall

    wall = (
        "https://www.xiaohongshu.com/404/sec_kHwJsXEi?source=xhs_sec_server"
        "&originalUrl=http%3A%2F%2Fwww.xiaohongshu.com%2Fdiscovery%2Fitem%2F6a88"
    )
    assert _unwrap_login_wall(wall) == "http://www.xiaohongshu.com/discovery/item/6a88"
    assert is_wall(wall)
    assert is_wall("https://www.xiaohongshu.com/website-login/error?redirectPath=x")
    assert not is_wall("https://www.xiaohongshu.com/explore/6a88")

    # rednote.com serves the same wall with the other parameter name, which is
    # why both are tried rather than pinned to a shape.
    other = (
        "https://www.rednote.com/404?source=/404/sec_byOrsOFI"
        "?redirectPath=http%3A%2F%2Fwww.rednote.com%2Fexplore%2F6a88&error_code=300031"
    )
    assert is_wall(other)
    assert _unwrap_login_wall(other) == "http://www.rednote.com/explore/6a88"


def test_cache_key_prefers_note_id():
    assert cache_key("https://www.xiaohongshu.com/explore/650a?xsec_token=X") == "650a"
    assert cache_key("https://www.xiaohongshu.com/discovery/item/650a?x=1") == "650a"
    assert cache_key("https://www.xiaohongshu.com/user/profile/u1/650a?x=1") == "650a"
    assert cache_key("https://xhslink.com/a/AbC?x=1") == "https://xhslink.com/a/AbC"
    assert cache_key("https://r.rednote.com/o/AbC?x=1") == "https://r.rednote.com/o/AbC"
    assert cache_key("https://r.rednote.com/o/AbC/") == "https://r.rednote.com/o/AbC"


# ---- payload normalisation -------------------------------------------

IMAGE_PAYLOAD = {
    "作品ID": "650a",
    "作品类型": "图文",
    "作品标题": "Title",
    "作品描述": "Body text",
    "作品标签": "#one #two",
    "作者昵称": "Someone",
    "作品链接": "https://www.xiaohongshu.com/explore/650a",
    "发布时间": "2026-08-01_12:00:00",
    "下载地址": ["https://ci.xiaohongshu.com/a?imageView2/format/jpeg", "https://ci.xiaohongshu.com/b?imageView2/format/jpeg"],
    "动图地址": [None, "https://sns-video-bd.xhscdn.com/live2"],
}


def test_parse_image_note():
    note = parse_note(IMAGE_PAYLOAD)
    assert note.kind == "image"
    assert note.note_id == "650a"
    assert len(note.photos) == 2
    assert note.lives == [None, "https://sns-video-bd.xhscdn.com/live2"]


def test_parse_english_locale_type():
    note = parse_note({**IMAGE_PAYLOAD, "作品类型": "image"})
    assert note.kind == "image"
    video = parse_note(
        {**IMAGE_PAYLOAD, "作品类型": "video", "下载地址": ["https://sns-video-bd.xhscdn.com/v"], "动图地址": [None]}
    )
    assert video.kind == "video"
    assert video.video == "https://sns-video-bd.xhscdn.com/v"


def test_parse_unknown_type_falls_back_to_urls():
    note = parse_note(
        {**IMAGE_PAYLOAD, "作品类型": "未知", "下载地址": ["https://sns-video-bd.xhscdn.com/v"], "动图地址": [None]}
    )
    assert note.kind == "video"


def test_parse_space_joined_urls():
    note = parse_note({**IMAGE_PAYLOAD, "下载地址": "https://a/1 https://a/2", "动图地址": "NaN NaN"})
    assert note.photos == ["https://a/1", "https://a/2"]
    assert note.lives == [None, None]


def test_live_photo_modes():
    note = parse_note(IMAGE_PAYLOAD)
    assert [m.kind for m in note.media("still")] == ["photo", "photo"]
    assert [m.kind for m in note.media("video")] == ["photo", "video"]
    assert [m.kind for m in note.media("both")] == ["photo", "photo", "video"]


# ---- text tidying (from a real note) ---------------------------------

def test_topic_tag_markup_becomes_a_real_hashtag():
    assert clean_text("好吃 #湾区美食[话题]# #湾区探店[话题]#") == "好吃 #湾区美食 #湾区探店"


def test_tabs_and_blank_runs_collapse():
    assert clean_text("one\n\t\ntwo") == "one\n\ntwo"
    assert clean_text("a\n\n\n\n\nb") == "a\n\nb"


def test_tag_line_is_dropped_when_already_inline():
    note = parse_note({**IMAGE_PAYLOAD, "作品描述": "text #one[话题]# #two[话题]#", "作品标签": "one two"})
    caption, _ = build_caption(note)
    assert caption.count("#one") == 1
    assert "<i>" not in caption


def test_tag_line_survives_when_not_inline():
    note = parse_note({**IMAGE_PAYLOAD, "作品描述": "no tags here", "作品标签": "one two"})
    caption, _ = build_caption(note)
    assert "<i>one two</i>" in caption


# ---- captions --------------------------------------------------------

def test_tg_len_counts_utf16_units():
    assert tg_len("abc") == 3
    assert tg_len("😀") == 2


def test_caption_fits_and_keeps_footer():
    note = parse_note(IMAGE_PAYLOAD)
    caption, overflow = build_caption(note)
    assert overflow == ""
    assert "<b>Title</b>" in caption
    assert "Someone" in caption and "open on RedNote" in caption
    assert tg_len(visible(caption)) <= CAPTION_LIMIT


def test_caption_truncates_and_overflows():
    note = parse_note({**IMAGE_PAYLOAD, "作品描述": "word " * 600})
    caption, overflow = build_caption(note)
    assert overflow
    assert tg_len(visible(caption)) <= CAPTION_LIMIT
    assert "open on RedNote" in caption  # footer survives truncation
    assert "…" in caption


def test_caption_survives_absurd_title():
    note = parse_note({**IMAGE_PAYLOAD, "作品标题": "T" * 2000, "作品描述": "d" * 100})
    caption, overflow = build_caption(note)
    assert tg_len(visible(caption)) <= CAPTION_LIMIT
    assert "open on RedNote" in caption


def test_caption_escapes_html():
    note = parse_note({**IMAGE_PAYLOAD, "作品标题": "a <b> & c", "作品描述": "<script>"})
    caption, _ = build_caption(note)
    assert "&lt;script&gt;" in caption
    assert "a &lt;b&gt; &amp; c" in caption


def test_caption_drops_duplicated_title_prefix():
    note = parse_note({**IMAGE_PAYLOAD, "作品描述": "Title extra tail"})
    caption, _ = build_caption(note)
    assert caption.count("Title") == 1


def test_split_message_respects_limit():
    pieces = split_message("x " * 5000, limit=100)
    assert all(tg_len(p) <= 100 for p in pieces)
    assert "".join(p.replace(" ", "") for p in pieces) == "x" * 5000


def test_tg_truncate_prefers_boundary():
    head, tail = tg_truncate("hello world foobar", 12)
    assert head == "hello world"
    assert tail == "foobar"


def test_chunking_to_ten():
    items = [MediaItem("photo", f"u{i}") for i in range(18)]
    groups = list(chunk(items))
    assert [len(g) for g in groups] == [10, 8]


# ---- cache -----------------------------------------------------------

def test_lru_evicts_and_counts():
    cache: LRU[int] = LRU(maxsize=2)
    cache.put("a", 1)
    cache.put("b", 2)
    assert cache.get("a") == 1
    cache.put("c", 3)
    assert cache.get("b") is None
    assert len(cache) == 2
    assert cache.hits == 1 and cache.misses == 1


def test_lru_ttl(monkeypatch):
    import app.cache as cache_module

    now = [1000.0]
    monkeypatch.setattr(cache_module.time, "monotonic", lambda: now[0])
    cache: LRU[int] = LRU(maxsize=4, ttl=10)
    cache.put("a", 1)
    now[0] += 5
    assert cache.get("a") == 1
    now[0] += 20
    assert cache.get("a") is None


# ---- state -----------------------------------------------------------

def test_state_roundtrip_and_permissions(tmp_path):
    path = tmp_path / "state.json"
    state = State(path)
    assert state.owner_id is None
    state.claim_owner(42)
    state.set_cookie("a1=x; web_session=y")
    assert state.allow(7) is True
    assert state.allow(7) is False
    assert state.deny(42) is False  # owner is not removable
    assert state.deny(7) is True

    assert oct(os.stat(path).st_mode)[-3:] == "600"
    reloaded = State(path)
    assert reloaded.owner_id == 42
    assert reloaded.cookie == "a1=x; web_session=y"
    assert reloaded.cookie_status == "ok"
    assert json.loads(path.read_text())["pairing_code_used"] is True


def test_cookie_staleness_notifies_once(tmp_path):
    state = State(tmp_path / "s.json")
    state.set_cookie("web_session=abc")
    assert state.mark_cookie_stale() is True
    assert state.mark_cookie_stale() is False
    state.mark_fetch_success()
    assert state.cookie_status == "ok"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("a1=1234567890abcdef; web_session=040069b2abcdef0123456789; gid=xyz", True),
        ("/status", False),
        ("https://xhslink.com/a/abc", False),
        ("a1=short", False),
    ],
)
def test_looks_like_cookie(text, expected):
    assert looks_like_cookie(text) is expected


# ---- the §2.2 fallback ----------------------------------------------

class FakeTelegram:
    def __init__(self, fail_urls: bool, description: str = "Bad Request: failed to get HTTP URL content"):
        self.fail_urls = fail_urls
        self.description = description
        self.calls = []

    async def call(self, method, payload=None, files=None, timeout=None, retries=3):
        self.calls.append((method, payload, sorted((files or {}).keys())))
        sent = [m.get("media") for m in payload.get("media", [])] or [
            payload.get("photo"), payload.get("video")
        ]
        if self.fail_urls and any(str(v).startswith("http") for v in sent):
            raise TelegramError(method, 400, self.description)
        count = len(payload.get("media", [])) if method == "sendMediaGroup" else 1
        self.next_id = getattr(self, "next_id", 0)
        result = []
        for i in range(count):
            self.next_id += 1
            result.append({"message_id": self.next_id, "photo": [{"file_id": f"fid{i}"}]})
        return result


@pytest.mark.asyncio
async def test_sender_uses_urls_when_telegram_accepts_them():
    telegram = FakeTelegram(fail_urls=False)
    sender = MediaSender(telegram, mode="auto")
    items = [MediaItem("photo", f"https://cdn/{i}") for i in range(3)]
    report = await sender.send(1, items, "cap")
    await sender.aclose()

    assert report.sent == 3
    assert report.uploaded is False
    assert telegram.calls[0][0] == "sendMediaGroup"
    assert telegram.calls[0][1]["media"][0]["media"] == "https://cdn/0"
    assert telegram.calls[0][1]["media"][0]["caption"] == "cap"
    assert sender.streaming is False


@pytest.mark.asyncio
async def test_photo_overflow_groups_carry_the_follow_up_text():
    """A group past the first would otherwise wear nothing but its "[2/2]"
    marker — a caption Telegram gives it for free — while the text it belongs
    with goes out as a message right behind it. The overflow rides the photos
    instead, and both groups keep their markers."""
    telegram = FakeTelegram(fail_urls=False)
    sender = MediaSender(telegram, mode="auto")
    items = [MediaItem("photo", f"https://cdn/{i}") for i in range(15)]
    report = await sender.send(1, items, "the caption", followup_captions=["the overflow"])
    await sender.aclose()

    assert report.sent == 15
    assert len(telegram.calls) == 2
    first, second = telegram.calls
    assert first[1]["media"][0]["caption"].startswith("[1/2] the caption")
    assert second[1]["media"][0]["caption"] == "[2/2] the overflow"
    assert report.parts == [(1, "[1/2] the caption"), (11, "[2/2] the overflow")]
    assert report.unused_captions == []


class EvaporatingGroupTelegram:
    """Every item of the second group is rejected by Telegram itself (bad
    bytes, not a bad fetch — streaming can never fix it), so the group
    vanishes item by item and its caption is never sent."""

    def __init__(self):
        self.calls = 0
        self.next_id = 0

    async def call(self, method, payload=None, files=None, timeout=None, retries=3):
        self.calls += 1
        if self.calls > 1:  # the first group went out; this one never will
            raise TelegramError(
                method, 400,
                'Bad Request: failed to send message #1 with the error message '
                '"PHOTO_INVALID_DIMENSIONS"',
            )
        count = len(payload.get("media", []))
        result = []
        for i in range(count):
            self.next_id += 1
            result.append({"message_id": self.next_id, "photo": [{"file_id": f"fid{i}"}]})
        return result


@pytest.mark.asyncio
async def test_a_vanished_group_hands_its_caption_back(monkeypatch):
    """The text a dropped group was to carry must not go down with the
    photos: it comes back in `unused_captions` for the caller to send."""
    telegram = EvaporatingGroupTelegram()
    sender = MediaSender(telegram, mode="auto")

    async def fake_download(url):
        return b"bytes", "image/jpeg", url

    monkeypatch.setattr(sender, "_download", fake_download)
    items = [MediaItem("photo", f"https://cdn/{i}") for i in range(15)]
    report = await sender.send(1, items, "the caption", followup_captions=["the overflow"])
    await sender.aclose()

    assert report.sent == 10  # only the first group made it
    assert [mid for mid, _cap in report.parts] == [1]
    assert report.unused_captions == ["the overflow"]
    assert any("rejected by Telegram" in reason for reason in report.skipped)


@pytest.mark.asyncio
async def test_sender_falls_back_to_streaming(monkeypatch):
    telegram = FakeTelegram(fail_urls=True)
    sender = MediaSender(telegram, mode="auto")

    async def fake_download(url):
        return b"bytes", "image/jpeg", url

    monkeypatch.setattr(sender, "_download", fake_download)
    items = [MediaItem("photo", f"https://cdn/{i}") for i in range(2)]
    report = await sender.send(1, items, "cap")

    assert report.sent == 2
    assert report.uploaded is True
    assert sender.streaming is True  # that CDN family is now known-bad
    assert telegram.calls[0][2] == []          # first attempt: URLs
    assert telegram.calls[1][2] == ["file0", "file1"]  # retry: multipart
    assert telegram.calls[1][1]["media"][0]["media"] == "attach://file0"

    # file_ids are remembered, so a re-send costs no fetch at all
    telegram.calls.clear()
    await sender.send(1, items, "cap")
    assert telegram.calls[0][2] == []
    assert telegram.calls[0][1]["media"][0]["media"] == "fid0"
    await sender.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "description",
    [
        # Observed live against XHS media groups.
        'Bad Request: failed to send message #6 with the error message "WEBPAGE_MEDIA_EMPTY"',
        'Bad Request: failed to send message #3 with the error message "WEBPAGE_CURL_FAILED"',
        # Telegram has many spellings for this; auto mode must not depend on the list.
        "Bad Request: something nobody has seen before",
    ],
)
async def test_auto_mode_falls_back_on_any_400(description, monkeypatch):
    telegram = FakeTelegram(fail_urls=True, description=description)
    sender = MediaSender(telegram, mode="auto")

    async def fake_download(url):
        return b"bytes", "image/jpeg", url

    monkeypatch.setattr(sender, "_download", fake_download)
    report = await sender.send(1, [MediaItem("photo", f"https://cdn/{i}") for i in range(2)], "cap")
    await sender.aclose()
    assert report.sent == 2
    assert sender.streaming is True


class BadDimensionsTelegram:
    """Item 2 fails as a URL, then fails again as an upload — real bad bytes,
    not a fetch problem. Seen live as PHOTO_INVALID_DIMENSIONS on an XHS
    panorama; streaming through never fixes it because the image itself is
    the problem."""

    def __init__(self):
        self.calls = []
        self.next_id = 0

    async def call(self, method, payload=None, files=None, timeout=None, retries=3):
        self.calls.append((method, payload, sorted((files or {}).keys())))
        media = payload.get("media", [])
        second = media[1]["media"] if len(media) > 1 else None
        if second == "https://cdn/1":
            raise TelegramError(
                method, 400, 'Bad Request: failed to send message #2 with the error message "WEBPAGE_CURL_FAILED"'
            )
        if second == "attach://file1":
            raise TelegramError(
                method, 400, 'Bad Request: failed to send message #2 with the error message "PHOTO_INVALID_DIMENSIONS"'
            )
        sent = media or [payload.get("photo") or payload.get("video")]
        result = []
        for i in range(len(sent)):
            self.next_id += 1
            result.append({"message_id": self.next_id, "photo": [{"file_id": f"fid{i}"}]})
        return result if method == "sendMediaGroup" else result[0]


@pytest.mark.asyncio
async def test_auto_mode_drops_item_that_fails_even_after_streaming(monkeypatch):
    telegram = BadDimensionsTelegram()
    sender = MediaSender(telegram, mode="auto")

    async def fake_download(url):
        return b"bytes", "image/jpeg", url

    monkeypatch.setattr(sender, "_download", fake_download)
    items = [MediaItem("photo", f"https://cdn/{i}") for i in range(2)]
    report = await sender.send(1, items, "cap")
    await sender.aclose()

    # Item 0 still goes out; item 1 is dropped instead of sinking the album.
    assert report.sent == 1
    assert len(report.skipped) == 1
    assert "item 2" in report.skipped[0]
    assert "PHOTO_INVALID_DIMENSIONS" in report.skipped[0]


# ---- photo dimension budget -------------------------------------------


def _jpeg(width: int, height: int, *, progressive: bool = False) -> bytes:
    """A minimal JPEG whose SOF segment carries these dimensions."""
    sof_marker = b"\xc2" if progressive else b"\xc0"
    sof = (
        b"\xff" + sof_marker + (17).to_bytes(2, "big")
        + bytes([8]) + height.to_bytes(2, "big") + width.to_bytes(2, "big")
        + bytes([3]) + b"\x00" * 9
    )
    body = b""
    if progressive:
        # DHT tables routinely precede the SOF in progressive files.
        # Length 4 = the two length bytes plus two bytes of table data.
        body = b"\xff\xc4" + (4).to_bytes(2, "big") + b"\x00\x00"
    return b"\xff\xd8" + body + sof + b"\xff\xd9"


def test_photo_dimensions_reads_jpeg_and_png_headers():
    assert photo_dimensions(_jpeg(4672, 7008)) == (4672, 7008)
    # A DHT segment before the SOF must be skipped, not mistaken for it.
    assert photo_dimensions(_jpeg(4657, 6985, progressive=True)) == (4657, 6985)
    png = (
        b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
        + (4672).to_bytes(4, "big") + (7008).to_bytes(4, "big") + b"\x08\x06\x00\x00\x00"
    )
    assert photo_dimensions(png) == (4672, 7008)
    # Unknown shapes read as unknown — the caller delivers them as before.
    assert photo_dimensions(b"GIF89a" + b"\x00" * 20) is None
    assert photo_dimensions(b"") is None
    assert photo_dimensions(b"\xff\xd8\xff" + b"\xda" + b"\x00\x02") is None  # scan, no SOF


def test_with_resize_param_joins_qiniu_style():
    assert (
        with_resize_param("https://ci.xiaohongshu.com/spectrum/abc", 3960)
        == "https://ci.xiaohongshu.com/spectrum/abc?imageView2/2/w/3960"
    )
    assert (
        with_resize_param("https://ci.xiaohongshu.com/spectrum/abc?token=t", 3960)
        == "https://ci.xiaohongshu.com/spectrum/abc?token=t&imageView2/2/w/3960"
    )


@pytest.mark.asyncio
async def test_auto_mode_swaps_in_resized_photo_over_dimension_budget(monkeypatch):
    """Seen live on note 6aa2df2c…: a 12-image album of 4672x7008 photos —
    width + height 11680 against Telegram's documented 10000 — rejected
    PHOTO_INVALID_DIMENSIONS one by one until the note published nothing.
    The spectrum CDN serves a same-ratio rendition on request."""

    class ResizingTelegram:
        """URL-mode sends fail, so the family is learned as refused and the
        photo streams through — the shape the live oversized note took."""

        def __init__(self):
            self.files = {}

        async def call(self, method, payload=None, files=None, timeout=None, retries=3):
            if not files:
                raise TelegramError(method, 400, 'Bad Request: WEBPAGE_CURL_FAILED')
            self.files.update(files)
            return {"message_id": 1, "photo": [{"file_id": "fid"}]}

    telegram = ResizingTelegram()
    sender = MediaSender(telegram, mode="auto")
    fetched = []

    async def fake_download(url):
        fetched.append(url)
        if "imageView2" in url:
            return _jpeg(4000, 6000), "image/jpeg", url
        return _jpeg(4672, 7008), "application/octet-stream", url

    monkeypatch.setattr(sender, "_download", fake_download)
    report = await sender.send(1, [MediaItem("photo", "https://ci.xiaohongshu.com/spectrum/big")], "cap")
    await sender.aclose()

    # The original was fetched, found oversized, and the rendition fetched
    # behind it is what went up: 3960 = floor(10000 * 4672/11680 * 0.99).
    assert report.sent == 1
    assert report.skipped == []
    assert fetched == [
        "https://ci.xiaohongshu.com/spectrum/big",
        "https://ci.xiaohongshu.com/spectrum/big?imageView2/2/w/3960",
    ]
    name, payload, content_type = telegram.files["file0"]
    assert photo_dimensions(payload) == (4000, 6000)
    assert content_type == "image/jpeg"


@pytest.mark.asyncio
async def test_photo_within_budget_is_uploaded_without_a_second_fetch(monkeypatch):
    fetched = []

    async def fake_download(url):
        fetched.append(url)
        return _jpeg(1080, 1440), "image/jpeg", url

    telegram = FakeTelegram(fail_urls=True)
    sender = MediaSender(telegram, mode="auto")
    monkeypatch.setattr(sender, "_download", fake_download)
    report = await sender.send(1, [MediaItem("photo", "https://cdn/small")], "cap")
    await sender.aclose()

    assert report.sent == 1
    assert fetched == ["https://cdn/small"]


@pytest.mark.asyncio
async def test_oversized_photo_whose_resize_fails_is_skipped_with_reason(monkeypatch):
    async def fake_download(url):
        if "imageView2" in url:
            raise httpx.ConnectError("refused")
        return _jpeg(4672, 7008), "image/jpeg", url

    telegram = FakeTelegram(fail_urls=True)
    sender = MediaSender(telegram, mode="auto")
    monkeypatch.setattr(sender, "_download", fake_download)
    report = await sender.send(1, [MediaItem("photo", "https://cdn/big")], "cap")
    await sender.aclose()

    assert report.sent == 0
    assert len(report.skipped) == 1
    assert "photo budget" in report.skipped[0]
    assert "ConnectError" in report.skipped[0]


class LoneItemTelegram:
    """One photo refused as a URL, then refused again as an upload — and the
    upload failure names no "message #N", because a lone sendPhoto has no
    album numbering. The drop-and-continue ladder used to fall through to
    `raise` here, killing the send and every group of the album behind it."""

    async def call(self, method, payload=None, files=None, timeout=None, retries=3):
        if not files:
            raise TelegramError(method, 400, "Bad Request: WEBPAGE_CURL_FAILED")
        raise TelegramError(method, 400, "Bad Request: PHOTO_INVALID_DIMENSIONS")


@pytest.mark.asyncio
async def test_auto_mode_drops_lone_photo_that_names_no_index(monkeypatch):
    telegram = LoneItemTelegram()
    sender = MediaSender(telegram, mode="auto")

    async def fake_download(url):
        return b"bytes", "image/jpeg", url

    monkeypatch.setattr(sender, "_download", fake_download)
    report = await sender.send(1, [MediaItem("photo", "https://cdn/only")], "cap")
    await sender.aclose()

    # Skipped with a reason, not raised: a bad photo costs the photo, not the send.
    assert report.sent == 0
    assert len(report.skipped) == 1
    assert "PHOTO_INVALID_DIMENSIONS" in report.skipped[0]


@pytest.mark.asyncio
async def test_album_of_oversized_photos_delivers_every_item_resized(monkeypatch):
    """The live shape, end to end: note 6aa2df2c… came as 12 photos of
    4672x7008 — every one over Telegram's width+height budget. The old code
    dropped nine, died on the tenth bare sendPhoto, and published nothing;
    with the resize swap every item now delivers at 3960x5940."""

    class AlbumTelegram:
        def __init__(self):
            self.groups = 0

        async def call(self, method, payload=None, files=None, timeout=None, retries=3):
            if not files:
                raise TelegramError(method, 400, 'Bad Request: failed to send message #6 with the error message "WEBPAGE_CURL_FAILED"')
            self.groups += 1
            count = len(payload.get("media", [])) if method == "sendMediaGroup" else 1
            return [{"message_id": self.groups * 100 + i, "photo": [{"file_id": f"fid{i}"}]} for i in range(count)]

    telegram = AlbumTelegram()
    sender = MediaSender(telegram, mode="auto")
    fetched = []

    async def fake_download(url):
        fetched.append(url)
        if "imageView2" in url:
            return _jpeg(3960, 5940), "image/jpeg", url
        return _jpeg(4672, 7008), "application/octet-stream", url

    monkeypatch.setattr(sender, "_download", fake_download)
    items = [MediaItem("photo", f"https://ci.xiaohongshu.com/spectrum/{i}") for i in range(12)]
    report = await sender.send(1, items, "cap")
    await sender.aclose()

    # Two groups (10 + 2), every photo fetched once as the original and once
    # resized, nothing skipped, nothing lost.
    assert report.sent == 12
    assert report.skipped == []
    assert telegram.groups == 2
    assert len(fetched) == 24
    assert sum(1 for url in fetched if "imageView2" in url) == 12


@pytest.mark.asyncio
async def test_pinned_url_mode_does_not_fall_back():
    telegram = FakeTelegram(fail_urls=True)
    sender = MediaSender(telegram, mode="url")
    with pytest.raises(TelegramError):
        await sender.send(1, [MediaItem("photo", f"https://cdn/{i}") for i in range(2)], "cap")
    await sender.aclose()
    assert sender.streaming is False


@pytest.mark.asyncio
async def test_single_item_uses_send_photo():
    telegram = FakeTelegram(fail_urls=False)
    sender = MediaSender(telegram, mode="url")
    report = await sender.send(1, [MediaItem("photo", "https://cdn/only")], "cap")
    await sender.aclose()
    assert report.sent == 1
    assert telegram.calls[0][0] == "sendPhoto"
    assert telegram.calls[0][1]["photo"] == "https://cdn/only"


@pytest.mark.asyncio
async def test_caption_lands_once_across_groups():
    telegram = FakeTelegram(fail_urls=False)
    sender = MediaSender(telegram, mode="url")
    items = [MediaItem("photo", f"https://cdn/{i}") for i in range(18)]
    await sender.send(1, items, "cap")
    await sender.aclose()

    first, second = telegram.calls[0][1]["media"], telegram.calls[1][1]["media"]
    assert first[0]["caption"] == "[1/2] cap"
    assert all("caption" not in m for m in first[1:])
    # The second album still says which part it is, but not the whole caption.
    assert second[0]["caption"] == "[2/2]"
    assert all("caption" not in m for m in second[1:])


@pytest.mark.asyncio
async def test_split_album_parts_reply_to_the_previous_part():
    telegram = FakeTelegram(fail_urls=False)
    sender = MediaSender(telegram, mode="url")
    items = [MediaItem("photo", f"https://cdn/{i}") for i in range(25)]
    await sender.send(1, items, "cap", reply_to=500)
    await sender.aclose()

    assert len(telegram.calls) == 3
    replies = [call[1]["reply_to_message_id"] for call in telegram.calls]
    # Part 1 answers the user; part 2 hangs off part 1's first message, and so on.
    assert replies == [500, 1, 11]
    captions = [call[1]["media"][0].get("caption") for call in telegram.calls]
    assert captions == ["[1/3] cap", "[2/3]", "[3/3]"]


@pytest.mark.asyncio
async def test_single_group_album_is_not_marked():
    telegram = FakeTelegram(fail_urls=False)
    sender = MediaSender(telegram, mode="url")
    await sender.send(1, [MediaItem("photo", f"https://cdn/{i}") for i in range(4)], "cap")
    await sender.aclose()
    assert telegram.calls[0][1]["media"][0]["caption"] == "cap"


@pytest.mark.asyncio
async def test_oversized_item_is_skipped_not_fatal(monkeypatch):
    from app.media import MediaTooLarge

    telegram = FakeTelegram(fail_urls=False)
    sender = MediaSender(telegram, mode="upload")

    async def fake_download(url):
        if url.endswith("1"):
            raise MediaTooLarge("80 MB")
        return b"bytes", "image/jpeg", url

    monkeypatch.setattr(sender, "_download", fake_download)
    items = [MediaItem("photo", f"https://cdn/{i}") for i in range(3)]
    report = await sender.send(1, items, "cap")
    await sender.aclose()

    assert report.sent == 2
    assert report.skipped == ["item 2 too large (80 MB)"]


@pytest.mark.asyncio
async def test_refusal_is_scoped_to_the_cdn_family(monkeypatch):
    """One Ultra-HDR note must not push every later note onto the slow path.

    Telegram fetches ci.xiaohongshu.com/notes_pre_post/… fine but refuses
    /note_pre_post_uhdr/…, so the lesson has to be remembered per family.
    """
    from app.media import media_family

    class PickyTelegram(FakeTelegram):
        async def call(self, method, payload=None, files=None, timeout=None, retries=3):
            self.calls.append((method, payload, sorted((files or {}).keys())))
            sent = [m.get("media") for m in payload.get("media", [])] or [
                payload.get("photo"), payload.get("video")
            ]
            if any("uhdr" in str(v) and str(v).startswith("http") for v in sent):
                raise TelegramError(method, 400, "Bad Request: failed to get HTTP URL content")
            count = len(payload.get("media", [])) if method == "sendMediaGroup" else 1
            return [{"photo": [{"file_id": f"fid{i}"}]} for i in range(count)]

    telegram = PickyTelegram(fail_urls=False)
    sender = MediaSender(telegram, mode="auto")

    async def fake_download(url):
        return b"bytes", "image/jpeg", url

    monkeypatch.setattr(sender, "_download", fake_download)

    hdr = [MediaItem("photo", f"https://ci.xiaohongshu.com/note_pre_post_uhdr/{i}") for i in range(2)]
    report = await sender.send(1, hdr, "cap")
    assert report.uploaded is True

    telegram.calls.clear()
    plain = [MediaItem("photo", f"https://ci.xiaohongshu.com/notes_pre_post/{i}") for i in range(2)]
    report = await sender.send(1, plain, "cap")
    await sender.aclose()

    # The ordinary family stays on the fast path: one call, no multipart, no retry.
    assert report.uploaded is False
    assert len(telegram.calls) == 1
    assert telegram.calls[0][2] == []
    assert telegram.calls[0][1]["media"][0]["media"] == plain[0].url

    assert media_family(hdr[0].url) == "ci.xiaohongshu.com/note_pre_post_uhdr"
    assert media_family(plain[0].url) == "ci.xiaohongshu.com/notes_pre_post"


def test_root_level_tokens_bucket_by_host():
    """Seen live: ci.xiaohongshu.com/<token> with no directory at all.

    Bucketing on the token would make every image its own family, so a refusal
    would teach the sender nothing about the next one.
    """
    from app.media import media_family

    a = "https://ci.xiaohongshu.com/1040g2sg323cdgfcl7a004au8350eslf5anl1nbo?imageView2/format/jpeg"
    b = "https://ci.xiaohongshu.com/1040g2sg323dmrqu20a004au8350eslf5u8brkm0?imageView2/format/jpeg"
    assert media_family(a) == media_family(b) == "ci.xiaohongshu.com"
    # …and it still doesn't swallow the directory-based families.
    assert media_family("https://ci.xiaohongshu.com/notes_uhdr/x") == "ci.xiaohongshu.com/notes_uhdr"
    assert media_family("https://sns-video-bd.xhscdn.com/stream/79/110/a.mp4") == (
        "sns-video-bd.xhscdn.com/stream"
    )


def test_timestamped_buckets_bucket_by_host():
    """The page fallback serves .../<minute>/<hash>/notes_pre_post/… URLs.

    That leading segment changes every minute, so treating it as a family would
    mean re-learning the same lesson forever.
    """
    from app.media import media_family

    a = "http://sns-webpic-qc.xhscdn.com/202608210833/abc/notes_pre_post/1040g3k"
    b = "http://sns-webpic-qc.xhscdn.com/202608210901/def/notes_pre_post/1040g3k"
    assert media_family(a) == media_family(b) == "sns-webpic-qc.xhscdn.com"


@pytest.mark.asyncio
async def test_a_400_that_upload_cannot_fix_surfaces(monkeypatch):
    """Auto mode retries once per family, then lets the error through."""

    class AlwaysRefuses:
        def __init__(self):
            self.calls = []

        async def call(self, method, payload=None, files=None, timeout=None, retries=3):
            self.calls.append(sorted((files or {}).keys()))
            raise TelegramError(method, 400, "Bad Request: chat not found")

    telegram = AlwaysRefuses()
    sender = MediaSender(telegram, mode="auto")

    async def fake_download(url):
        return b"bytes", "image/jpeg", url

    monkeypatch.setattr(sender, "_download", fake_download)
    with pytest.raises(TelegramError):
        await sender.send(1, [MediaItem("photo", "https://cdn/x/1")], "cap")
    await sender.aclose()

    # Exactly two attempts: URL, then upload. No third.
    assert telegram.calls == [[], ["file0"]]


# ---- comments --------------------------------------------------------

def _state_page(comments: list[dict]) -> str:
    payload = {"noteData": {"data": {"commentData": {"comments": comments}}}}
    return "<html><script>window.__INITIAL_STATE__=" + json.dumps(payload) + "</script></html>"


def _raw(content, nickname="someone", likes="10", location="美国", subs=(), pictures=None):
    raw = {
        "content": content,
        "user": {"nickname": nickname},
        "likeViewCount": likes,
        "ipLocation": location,
        "subComments": list(subs),
    }
    if pictures is not None:
        raw["pictures"] = pictures
    return raw


def test_parse_comments_reads_the_embedded_state():
    from app.comments import parse_comments

    page = _state_page([
        _raw("好吃[飞吻R]", nickname="虎牙", subs=[_raw("谢谢[害羞R]", nickname="作者", likes="3")]),
        _raw("在哪家店？", nickname="路人"),
    ])
    comments = parse_comments(page)

    assert [c.author for c in comments] == ["虎牙", "路人"]
    # XHS sticker codes are app-only markup and come out.
    assert comments[0].text == "好吃"
    assert comments[0].replies[0].text == "谢谢"
    assert comments[0].replies[0].author == "作者"
    assert comments[0].likes == "10"
    assert comments[0].location == "美国"


def test_parse_comments_survives_a_page_without_any():
    from app.comments import parse_comments

    assert parse_comments("<html>nothing here</html>") == []
    assert parse_comments("<script>window.__INITIAL_STATE__={oops</script>") == []
    assert parse_comments(_state_page([])) == []


def test_comment_limit_is_respected():
    from app.comments import parse_comments

    page = _state_page([_raw(f"c{i}") for i in range(9)])
    assert len(parse_comments(page, limit=5)) == 5


def test_render_drops_whole_comments_rather_than_cutting_them():
    from app.comments import parse_comments, render_comments

    page = _state_page([_raw("x" * 300, nickname=f"u{i}") for i in range(5)])
    comments = parse_comments(page)
    block = render_comments(comments, limit=700)

    assert tg_len(visible(block)) <= 700
    # Some comments made it, the rest were dropped intact — no "xxx…" mid-comment.
    assert block.count("💬") < 5
    assert "…" not in block


def test_render_truncates_a_single_giant_comment():
    from app.comments import parse_comments, render_comments

    comments = parse_comments(_state_page([_raw("y" * 5000)]))
    block = render_comments(comments, limit=400)

    assert 0 < tg_len(visible(block)) <= 400
    assert block.endswith("…")


def test_render_gives_up_gracefully_when_there_is_no_room():
    from app.comments import parse_comments, render_comments

    comments = parse_comments(_state_page([_raw("hello")]))
    assert render_comments(comments, limit=5) == ""
    assert render_comments([], limit=4000) == ""


def test_rendered_comments_escape_html():
    from app.comments import parse_comments, render_comments

    comments = parse_comments(_state_page([_raw("<b>not bold</b> & co", nickname="<script>")]))
    block = render_comments(comments, limit=4000)

    assert "&lt;b&gt;not bold&lt;/b&gt;" in block
    assert "&lt;script&gt;" in block
    assert "<script>" not in block


def test_parse_comments_reads_pictures():
    """The payload shape seen live on note 6a98fdd1…: each top-level comment
    may carry `pictures` with an `originUrl` (full-size) and a `url` (a 360 px
    webp preview). The original is delivered, over https; the preview is a
    thumbnail and is not.
    """
    from app.comments import parse_comments

    page = _state_page([
        _raw("mine too", nickname="甲", pictures=[
            {"originUrl": "http://sns-img-qc.xhscdn.com/comment/abc",
             "url": "http://sns-na-i8.xhscdn.com/comment/abc?imageView2/2/w/360/format/webp",
             "width": 1440, "height": 1920},
            {"originUrl": "http://sns-img-qc.xhscdn.com/comment/def"},
        ]),
        # An image-only comment (content "", pictures present) is a comment.
        _raw("", nickname="乙", pictures=[
            {"originUrl": "https://sns-img-qc.xhscdn.com/comment/ghi"}
        ]),
        # Neither text nor pictures: nothing to show (its replies go with it).
        _raw("", nickname="丙", subs=[_raw("a reply", nickname="丁")]),
    ])
    comments = parse_comments(page)

    assert [c.author for c in comments] == ["甲", "乙"]
    assert comments[0].images == [
        "https://sns-img-qc.xhscdn.com/comment/abc",
        "https://sns-img-qc.xhscdn.com/comment/def",
    ]
    assert comments[1].images == ["https://sns-img-qc.xhscdn.com/comment/ghi"]
    assert comments[2:] == []


def test_rendering_an_image_only_comment_leaves_no_blank_line():
    from app.comments import parse_comments, render_comments

    comments = parse_comments(_state_page([
        _raw("", nickname="乙", likes="47", location="北京", pictures=[
            {"originUrl": "https://cdn/comment/one"}
        ]),
    ]))
    block = render_comments(comments, limit=4000)

    assert '<a href="https://cdn/comment/one">📷</a>' in block
    assert "北京" in block
    # Header-only: no dangling blank line where the text would have been.
    assert not block.endswith("\n")


def test_comment_albums_group_per_comment_with_a_shared_budget():
    from app.comments import Comment, comment_albums

    a = Comment("甲", "text", images=["https://cdn/a1", "https://cdn/a2"])
    b = Comment("", "", images=["https://cdn/b1"])
    c = Comment("丙", "no pictures")
    d = Comment("丁 <ev&il>", "text", images=["https://cdn/d1"])

    albums = comment_albums([a, b, c, d])
    assert [(caption, urls) for caption, urls in albums] == [
        ("📷 from 甲's comment", ["https://cdn/a1", "https://cdn/a2"]),
        ("📷 from a comment", ["https://cdn/b1"]),
        ("📷 from 丁 &lt;ev&amp;il&gt;'s comment", ["https://cdn/d1"]),
    ]
    # The budget is shared: once ten pictures have gone out, later comments
    # are not delivered and a long set is cut rather than dropped whole.
    many = [Comment(f"u{i}", "t", images=[f"https://cdn/{i}-1", f"https://cdn/{i}-2"])
            for i in range(8)]
    capped = comment_albums(many)
    assert sum(len(urls) for _c, urls in capped) == 10
    assert capped[-1][1] == ["https://cdn/4-1", "https://cdn/4-2"]

    # If the caller has a larger budget, one large comment is split at
    # Telegram's media-group boundary so every marker has one target album.
    split = comment_albums(
        [Comment("甲", "text", images=[f"https://cdn/{i}" for i in range(12)])], limit=12
    )
    assert [len(urls) for _caption, urls in split] == [10, 2]


def test_comment_markers_follow_album_boundaries():
    from app.comments import Comment, render_comments

    urls = [f"https://cdn/{i}" for i in range(12)]
    block = render_comments([Comment("甲", "look", images=urls)], limit=4000)

    # Two pictures still need only one marker; the twelfth starts a second
    # Telegram-sized album and earns the second marker.
    assert block.count("📷") == 2
    assert '<a href="https://cdn/0">📷</a>' in block
    assert '<a href="https://cdn/10">📷</a>' in block
    assert 'href="https://cdn/1"' not in block


def test_relink_images_upgrades_markers_and_leaves_the_rest_alone():
    from app.comments import Comment, relink_images, render_comments

    comment = Comment("甲", "look", images=["https://cdn/a1"])
    block = render_comments([comment], limit=4000)
    other = '<a href="https://cdn/a1-something-else">open on RedNote</a>'

    out = relink_images(
        block + other, {"https://cdn/a1": "https://t.me/c/1/43"}
    )

    assert '<a href="https://t.me/c/1/43">📷</a>' in out
    assert 'href="https://cdn/a1"' not in out
    # A different URL entirely — including one that merely starts with the
    # mapped one — is untouched.
    assert other in out
    unmapped = relink_images(block, {})
    assert unmapped == block


def test_a_truncated_first_comment_keeps_its_markers_within_budget():
    """The shortening path rebuilds the comment; its 📷 markers must survive
    that rebuild *and* be paid for in the budget — a marker costs two units
    and an unbudgeted one overflows the limit Telegram enforces."""
    from app.comments import parse_comments, render_comments

    comments = parse_comments(_state_page([
        _raw("z" * 5000, nickname="u", pictures=[
            {"originUrl": "https://cdn/p1"}, {"originUrl": "https://cdn/p2"},
        ]),
    ]))
    block = render_comments(comments, limit=400)

    assert 0 < tg_len(visible(block)) <= 400
    assert '<a href="https://cdn/p1">📷</a>' in block
    assert 'href="https://cdn/p2"' not in block
    assert block.endswith("…")


# ---- split routing ---------------------------------------------------
#
# PROXY is every fetch the bot makes, not a named site's route. Three
# destinations are exempt and say so themselves, because the failure is silent
# in both directions: a proxied Telegram upload merely takes the scenic route,
# and an unproxied XHS fetch merely gets login-walled.

PROXY = "http://tailscale:1055"


def proxy_of(client) -> str | None:
    """The proxy httpx will actually dial, or None for a direct client.

    Read off the transports rather than the constructor arguments, because that
    is where an explicit `proxy=` and one inherited from the environment end up
    looking the same — which is the question these tests ask. httpx hangs a
    proxied transport off `_mounts` rather than replacing the default one, so
    both places have to be looked at.
    """
    for transport in [*client._mounts.values(), client._transport]:
        url = getattr(getattr(transport, "_pool", None), "_proxy_url", None)
        if url:
            return f"{url.scheme.decode()}://{url.host.decode()}:{url.port}"
    return None


def test_the_proxy_carries_everything_the_bot_fetches():
    from app.acres import Acres
    from app.media import MediaSender
    from app.xhs import XhsDownloader

    # The note page (short links, comments), the forum, and the CDN behind both.
    assert proxy_of(XhsDownloader("http://xhs-downloader:5556", proxy=PROXY)._client) == PROXY
    assert proxy_of(MediaSender(FakeTelegram(fail_urls=False), proxy=PROXY)._client) == PROXY
    assert proxy_of(Acres(proxy=PROXY)._client) == PROXY


def test_telegram_telegraph_and_the_sidecar_go_direct():
    """The three exemptions, argued rather than assumed.

    Telegram moves the largest payloads and wants a reliable link, not a
    residential IP; telegra.ph is the same trade; the sidecar hop never leaves
    the compose network, so a dead proxy must not be able to break it.
    """
    from app.telegraph import Telegraph
    from app.telegram import Telegram
    from app.xhs import XhsDownloader

    assert proxy_of(Telegram("123:abc")._client) is None
    assert proxy_of(Telegraph()._client) is None
    assert proxy_of(XhsDownloader("http://xhs-downloader:5556", proxy=PROXY)._api) is None


def test_the_exemptions_hold_against_the_environment():
    """The invariant worth pinning: not a setting, a property of the client.

    main.export_proxy puts the proxy in os.environ so a client written later is
    proxied without anyone remembering to pass it. That is only safe because
    these three opt out with trust_env=False.
    """
    from app.telegraph import Telegraph
    from app.telegram import Telegram
    from app.xhs import XhsDownloader

    os.environ["HTTPS_PROXY"] = PROXY
    os.environ["ALL_PROXY"] = PROXY

    assert proxy_of(Telegram("123:abc")._client) is None
    assert proxy_of(Telegraph()._client) is None
    assert proxy_of(XhsDownloader("http://xhs-downloader:5556")._api) is None
    # …while a client that says nothing is carried by it, which is the default
    # the whole arrangement exists to invert.
    assert proxy_of(httpx.AsyncClient()) == PROXY


def test_export_proxy_makes_it_the_default():
    from app.config import Config
    from app.main import export_proxy

    export_proxy(Config(bot_token="t", proxy=PROXY, downloader_url="http://xhs-downloader:5556"))

    assert proxy_of(httpx.AsyncClient()) == PROXY
    # Nothing that stays on this machine should go looking for a proxy.
    assert "xhs-downloader" in os.environ["NO_PROXY"]
    assert "127.0.0.1" in os.environ["NO_PROXY"]


def test_export_proxy_does_not_overrule_the_operator():
    from app.config import Config
    from app.main import export_proxy

    os.environ["HTTPS_PROXY"] = "http://mine:3128"
    export_proxy(Config(bot_token="t", proxy=PROXY))
    assert os.environ["HTTPS_PROXY"] == "http://mine:3128"


def test_xhs_proxy_is_still_honoured_as_the_old_name(monkeypatch):
    from app.config import Config

    monkeypatch.setenv("TG_BOT_TOKEN", "t")
    monkeypatch.delenv("PROXY", raising=False)
    monkeypatch.setenv("XHS_PROXY", PROXY)
    assert Config.from_env().proxy == PROXY


def test_no_proxy_configured_changes_nothing():
    from app.config import Config
    from app.main import export_proxy
    from app.xhs import XhsDownloader

    export_proxy(Config(bot_token="t"))
    downloader = XhsDownloader("http://xhs-downloader:5556")
    assert downloader._proxy is None
    assert downloader._client._mounts == {}
    assert proxy_of(httpx.AsyncClient()) is None


@pytest.mark.asyncio
async def test_the_sidecar_is_told_to_use_the_proxy_too():
    """The sidecar fetches XHS itself, so the setting has to reach it."""
    import httpx

    from app.xhs import XhsDownloader

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"message": "ok", "data": None}, request=request)

    downloader = XhsDownloader("http://sidecar", proxy="http://tailscale:1055")
    downloader._api = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    # The page fallback must not reach for the network from a unit test.
    downloader._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(404, request=r))
    )
    with pytest.raises(Exception):
        await downloader.detail("https://www.xiaohongshu.com/explore/650a")
    await downloader._api.aclose()
    await downloader._client.aclose()

    assert seen["proxy"] == "http://tailscale:1055"
    assert seen["url"] == "https://www.xiaohongshu.com/explore/650a"


# ---- reading a note off its page (the sidecar's backstop) -------------

def _note_page(note: dict) -> str:
    state = {"noteData": {"data": {"noteData": note}}}
    return "<html><script>window.__INITIAL_STATE__=" + json.dumps(state) + "</script></html>"


IMAGE_PAGE = {
    "noteId": "650a",
    "type": "normal",
    "title": "Title",
    "desc": "Body #湾区美食[话题]#",
    "time": 1787210508000,
    "user": {"nickName": "Someone", "userId": "u1"},
    "tagList": [{"name": "one"}, {"name": "two"}],
    "imageList": [
        {"url": "http://cdn/1.jpg", "livePhoto": False, "stream": {}},
        {
            "url": "http://cdn/2.jpg",
            "livePhoto": True,
            "stream": {"h264": [{"masterUrl": "http://cdn/2.mp4"}]},
        },
    ],
}

VIDEO_PAGE = {
    "noteId": "650b",
    "type": "video",
    "title": "V",
    "desc": "",
    "time": 1787210508000,
    "user": {"nickName": "Someone", "userId": "u1"},
    "tagList": [],
    "imageList": [{"url": "http://cdn/cover.jpg", "livePhoto": False}],
    "video": {"media": {"stream": {
        "h265": [{"masterUrl": "http://cdn/hevc.mp4"}],
        "h264": [{"masterUrl": "http://cdn/avc.mp4", "backupUrls": ["http://cdn/backup.mp4"]}],
    }}},
}


def test_page_gives_up_an_image_note():
    from app.page import parse_note_page

    note = parse_note_page(_note_page(IMAGE_PAGE), "https://www.xiaohongshu.com/explore/650a?x=1")

    assert note.note_id == "650a" and note.kind == "image"
    assert note.author == "Someone"
    assert note.author_url.endswith("/user/profile/u1")
    assert note.url == "https://www.xiaohongshu.com/explore/650a"  # query stripped
    assert note.tags == "#one #two"
    assert note.desc == "Body #湾区美食"          # same tidying as the sidecar path
    assert note.published == "2026-08-20 07:21:48"  # epoch ms → UTC, sidecar shape
    assert note.photos == ["http://cdn/1.jpg", "http://cdn/2.jpg"]
    assert note.lives == [None, "http://cdn/2.mp4"]
    assert len(note.media("both")) == 3           # two stills plus the live clip


def test_page_gives_up_a_video_note():
    from app.page import parse_note_page

    note = parse_note_page(_note_page(VIDEO_PAGE))

    assert note.kind == "video"
    # h264 is preferred over the h265 listed first: it plays everywhere.
    assert note.video == "http://cdn/avc.mp4"
    assert len(note.media("still")) == 1


def test_page_falls_back_to_a_backup_url():
    from app.page import parse_note_page

    page = json.loads(json.dumps(VIDEO_PAGE))
    page["video"]["media"]["stream"] = {"h264": [{"backupUrls": ["http://cdn/backup.mp4"]}]}
    assert parse_note_page(_note_page(page)).video == "http://cdn/backup.mp4"


@pytest.mark.parametrize(
    "html",
    [
        "<html>no state here</html>",
        "<script>window.__INITIAL_STATE__={broken</script>",
        '<script>window.__INITIAL_STATE__={"noteData":{"data":{}}}</script>',
        '<script>window.__INITIAL_STATE__={"noteData":{"data":{"noteData":{}}}}</script>',
    ],
)
def test_page_returns_nothing_when_it_is_not_a_note(html):
    from app.page import parse_note_page

    assert parse_note_page(html) is None


@pytest.mark.asyncio
async def test_detail_falls_back_to_the_page_when_the_api_refuses():
    """Observed live: the signed API refuses notes the page serves happily."""
    import httpx

    from app.xhs import XhsDownloader

    downloader = XhsDownloader("http://sidecar")
    downloader._api = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, request=r,
                                 json={"message": "获取小红书作品数据失败", "data": None})
    ))
    downloader._client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, request=r, html=_note_page(IMAGE_PAGE))
    ))

    note = await downloader.detail("https://www.xiaohongshu.com/explore/650a")
    await downloader.aclose()

    assert note.note_id == "650a"
    assert len(note.photos) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 400, 401, 403, 404, 429, 500, 502, 503])
@pytest.mark.parametrize("page_works", [True, False])
async def test_detail_tries_mobile_page_after_any_unsuccessful_status(status, page_works, caplog):
    """A live sidecar parser crash returned 500 for a readable mobile note."""
    from app.xhs import XhsDownloader, XhsError

    shared = "https://www.rednote.com/explore/650a?xsec_token=signed"
    pages = []
    cookie = "private-session-cookie"
    downloader = XhsDownloader("http://sidecar", proxy="http://home:8888")

    def api(request):
        payload = json.loads(request.content)
        assert payload["cookie"] == cookie
        assert payload["proxy"] == "http://home:8888"
        assert payload["url"] == shared.replace("rednote.com", "xiaohongshu.com")
        return httpx.Response(status, request=request, text=cookie)

    def page(request):
        pages.append(str(request.url))
        assert "iPhone" in request.headers["User-Agent"]
        return httpx.Response(
            200 if page_works else 404, request=request,
            text=_note_page(IMAGE_PAGE) if page_works else "unavailable",
        )

    await downloader.aclose()
    downloader._api = httpx.AsyncClient(transport=httpx.MockTransport(api))
    from app.xhs import BROWSER_HEADERS
    downloader._client = httpx.AsyncClient(
        transport=httpx.MockTransport(page), headers=BROWSER_HEADERS,
    )
    try:
        if page_works:
            with caplog.at_level("INFO", logger="app.xhs"):
                note = await downloader.detail(shared, cookie=cookie)
            assert note.note_id == "650a"
            assert len(note.photos) == 2
            assert note.from_page
            assert note.page_url == shared
            assert any(
                getattr(r, "fields", {}).get("reason") == f"HTTP {status}"
                for r in caplog.records
            )
        else:
            with pytest.raises(XhsError) as caught:
                await downloader.detail(shared, cookie=cookie)
            assert caught.value.kind == "network"
            assert str(caught.value) == "downloader unreachable: HTTPStatusError"
            assert caught.value.__suppress_context__
        assert pages[0] == shared
        assert cookie not in caplog.text
    finally:
        await downloader.aclose()


@pytest.mark.asyncio
async def test_the_original_error_stands_when_the_page_is_no_help():
    import httpx

    from app.xhs import XhsDownloader, XhsError

    downloader = XhsDownloader("http://sidecar")
    downloader._api = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, request=r,
                                 json={"message": "获取小红书作品数据失败", "data": None})
    ))
    downloader._client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(404, request=r)
    ))

    with pytest.raises(XhsError) as caught:
        await downloader.detail("https://www.xiaohongshu.com/explore/650a")
    await downloader.aclose()
    assert caught.value.kind == "blocked"
    assert "获取小红书作品数据失败" in str(caught.value)


def test_telegram_names_the_failing_item():
    err = TelegramError(
        "sendMediaGroup", 400,
        'Bad Request: failed to send message #3 with the error message "WEBPAGE_CURL_FAILED"',
    )
    assert err.failed_index == 3
    assert TelegramError("sendPhoto", 400, "Bad Request: chat not found").failed_index is None


@pytest.mark.asyncio
async def test_a_mixed_album_only_blames_the_item_that_failed(monkeypatch):
    """Observed live: one Ultra-HDR image in an album blacklisted the good family.

    Telegram says which item it choked on, so only that one's CDN is marked and
    the rest of the album keeps the fast path.
    """
    from app.media import media_family

    class NamesTheItem:
        def __init__(self):
            self.calls = []

        async def call(self, method, payload=None, files=None, timeout=None, retries=3):
            entries = payload.get("media", [])
            self.calls.append([str(m.get("media", ""))[:40] for m in entries])
            for position, entry in enumerate(entries, start=1):
                if "uhdr" in str(entry.get("media")) and str(entry["media"]).startswith("http"):
                    raise TelegramError(
                        method, 400,
                        f'Bad Request: failed to send message #{position} with the error '
                        f'message "WEBPAGE_CURL_FAILED"',
                    )
            return [{"message_id": i, "photo": [{"file_id": f"fid{i}"}]} for i in range(len(entries))]

    telegram = NamesTheItem()
    sender = MediaSender(telegram, mode="auto")

    async def fake_download(url):
        return b"bytes", "image/jpeg", url

    monkeypatch.setattr(sender, "_download", fake_download)

    items = [
        MediaItem("photo", "https://ci.xiaohongshu.com/notes_pre_post/a"),
        MediaItem("photo", "https://ci.xiaohongshu.com/note_pre_post_uhdr/b"),
        MediaItem("photo", "https://ci.xiaohongshu.com/notes_pre_post/c"),
    ]
    report = await sender.send(1, items, "cap")
    await sender.aclose()

    assert report.sent == 3
    # Only the Ultra-HDR family was condemned.
    assert sender._refused == {"ci.xiaohongshu.com/note_pre_post_uhdr"}
    # The retry uploaded that one item and kept URLs for the other two.
    retry = telegram.calls[1]   # the fake records the first 40 chars of each
    assert retry[0].startswith("https://ci.xiaohongshu.com/notes_pre")
    assert retry[1].startswith("attach://")
    assert retry[2].startswith("https://ci.xiaohongshu.com/notes_pre")
    assert media_family(items[0].url) not in sender._refused


# ---- oversized video, smaller rendition ------------------------------

@pytest.mark.asyncio
async def test_an_oversized_video_falls_back_to_a_rendition_that_fits(monkeypatch):
    """Live case: XHS served 88 MB, Telegram's ceiling is 50 MB, and the same
    video existed at 37.9 MB."""
    sizes = {
        "https://cdn/original.mp4": 92_689_815,   # 88.4 MB — what the sidecar gave us
        "https://cdn/h264.mp4": 62_213_884,       # 59.3 MB — still too big
        "https://cdn/h265.mp4": 37_938_283,       # 36.2 MB — this one fits
    }
    fetched = []

    telegram = FakeTelegram(fail_urls=True)
    sender = MediaSender(telegram, mode="auto", max_bytes=50 * 1024 * 1024)

    async def fake_download(url):
        fetched.append(url)
        if sizes[url] > sender._max_bytes:
            raise MediaTooLarge(f"{sizes[url] // 1024 // 1024} MB")
        return b"bytes", "video/mp4", url

    monkeypatch.setattr(sender, "_download", fake_download)

    item = MediaItem(
        "video",
        "https://cdn/original.mp4",
        alternatives=(("https://cdn/h264.mp4", 62_213_884), ("https://cdn/h265.mp4", 37_938_283)),
    )
    payload, content_type, selected = await sender._fetch_within_budget(item)
    await sender.aclose()

    assert payload == b"bytes" and content_type == "video/mp4"
    assert selected == "https://cdn/h265.mp4"
    # Original first, then the largest rendition that fits — not the smallest
    # available, and the one known to be too big is never even attempted.
    assert fetched == ["https://cdn/original.mp4", "https://cdn/h265.mp4"]


@pytest.mark.asyncio
async def test_the_low_level_upload_budget_refuses_a_video_without_a_fitting_rendition(monkeypatch):
    """The video preparation layer handles splitting before this upload budget."""
    telegram = FakeTelegram(fail_urls=True)
    sender = MediaSender(telegram, mode="auto", max_bytes=50 * 1024 * 1024)

    async def fake_download(url):
        raise MediaTooLarge("88 MB")

    monkeypatch.setattr(sender, "_download", fake_download)

    item = MediaItem("video", "https://cdn/a.mp4", alternatives=(("https://cdn/b.mp4", 80_000_000),))
    with pytest.raises(MediaTooLarge):
        await sender._fetch_within_budget(item)
    await sender.aclose()


def test_variants_are_read_off_the_page_with_their_sizes():
    from app.page import video_variants

    video = {"media": {"stream": {
        "h265": [{"masterUrl": "https://cdn/h265.mp4", "size": 37938283}],
        "h264": [{"masterUrl": "https://cdn/h264.mp4", "size": 62213884}],
        "av1": [{"backupUrls": ["https://cdn/av1.mp4"], "size": "12345"}],
        "h266": [{"size": 99}],  # no url at all
    }}}

    assert video_variants(video) == [
        ("https://cdn/h264.mp4", 62213884),   # h264 leads: it plays everywhere
        ("https://cdn/h265.mp4", 37938283),
        ("https://cdn/av1.mp4", 12345),       # string sizes are coerced
    ]


def test_a_video_note_offers_its_other_renditions():
    note = Note(
        note_id="650b",
        kind="video",
        video="https://cdn/h264.mp4",
        video_variants=[("https://cdn/h264.mp4", 62213884), ("https://cdn/h265.mp4", 37938283)],
    )
    item = note.media("still")[0]
    assert item.url == "https://cdn/h264.mp4"
    assert item.alternatives == (("https://cdn/h265.mp4", 37938283),)  # itself excluded


@pytest.mark.asyncio
async def test_a_profile_link_is_named_as_such_without_asking_the_sidecar():
    """Seen live: xhslink.cn/m/… resolves to /user/profile/<id> with no note."""
    import httpx

    from app.xhs import XhsDownloader, XhsError

    downloader = XhsDownloader("http://sidecar")

    def refuse(request):  # the sidecar must not be troubled with this
        raise AssertionError(f"the sidecar was called with {request.url}")

    downloader._api = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    downloader._client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))

    with pytest.raises(XhsError) as caught:
        await downloader.detail("https://www.xiaohongshu.com/user/profile/5a049e6711be1068daa1c076")
    await downloader.aclose()
    assert caught.value.kind == "profile"


@pytest.mark.asyncio
async def test_a_note_under_a_profile_is_still_a_note():
    """/user/profile/<uid>/<note_id> is a real note URL and must not be caught."""
    import httpx

    from app.xhs import XhsDownloader, XhsError

    downloader = XhsDownloader("http://sidecar")
    downloader._api = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, request=r, json={"message": "ok", "data": None})
    ))
    downloader._client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(404, request=r)
    ))

    with pytest.raises(XhsError) as caught:
        await downloader.detail("https://www.xiaohongshu.com/user/profile/u1/650a?x=1")
    await downloader.aclose()
    assert caught.value.kind == "blocked"  # it reached the sidecar, as it should


@pytest.mark.asyncio
async def test_r_rednote_short_link_resolves_two_hops_and_reads_rednote_first():
    """Observed live: r.rednote.com/o/<id> -> 302 www.xiaohongshu.com -> 302 www.rednote.com.

    The sidecar receives the normalised www.xiaohongshu.com URL, while the bot's
    own page fetch (enrich/from_page) starts on www.rednote.com and falls back
    to www.xiaohongshu.com if walled.
    """
    from app.xhs import XhsDownloader

    xhs_url = "https://www.xiaohongshu.com/discovery/item/650a?source=webshare&xsec_token=tok"
    rednote_url = "https://www.rednote.com/discovery/item/650a?source=webshare&xsec_token=tok"
    hops: list[str] = []
    sidecar_urls: list[str] = []
    enrich_hosts: list[str] = []

    def resolve_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        hops.append(url)
        if url == "https://r.rednote.com/o/AbC123":
            return httpx.Response(302, request=request, headers={"Location": xhs_url})
        if url == xhs_url:
            return httpx.Response(302, request=request, headers={"Location": rednote_url})
        assert url == rednote_url
        return httpx.Response(200, request=request, html="<html>ok</html>")

    def api_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        sidecar_urls.append(payload["url"])
        return httpx.Response(200, request=request, json={"message": "ok", "data": IMAGE_PAYLOAD})

    def enrich_handler(request: httpx.Request) -> httpx.Response:
        enrich_hosts.append(request.url.host)
        if request.url.host == "www.rednote.com":
            # Walled on www.rednote.com -> should fall back to www.xiaohongshu.com.
            return httpx.Response(200, request=request, html="<html>walled</html>")
        return httpx.Response(200, request=request, html=_served_note_page("650a", comments=2))

    downloader = XhsDownloader("http://sidecar")
    await downloader.aclose()
    downloader._client = httpx.AsyncClient(
        transport=httpx.MockTransport(resolve_handler), follow_redirects=True
    )
    downloader._api = httpx.AsyncClient(transport=httpx.MockTransport(api_handler))
    try:
        note = await downloader.detail("https://r.rednote.com/o/AbC123")
        assert hops == ["https://r.rednote.com/o/AbC123", xhs_url, rednote_url]
        assert sidecar_urls == [xhs_url]
        assert note.page_url == rednote_url

        await downloader._client.aclose()
        downloader._client = httpx.AsyncClient(
            transport=httpx.MockTransport(enrich_handler), follow_redirects=True
        )
        comments = await downloader.enrich(note, 5)
        assert enrich_hosts == ["www.rednote.com", "www.xiaohongshu.com"]
        assert len(comments) == 2
    finally:
        await downloader.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wall_url",
    [
        (
            "https://www.rednote.com/404?source=/404/sec_byOrsOFI"
            "?redirectPath=https%3A%2F%2Fwww.rednote.com%2Fdiscovery%2Fitem%2F650a"
            "%3Fxsec_token%3Dtok&error_code=300031"
        ),
        (
            "https://www.xiaohongshu.com/website-login/error?redirectPath="
            "https%3A%2F%2Fwww.xiaohongshu.com%2Fdiscovery%2Fitem%2F650a%3Fxsec_token%3Dtok"
        ),
    ],
)
async def test_r_rednote_short_link_unwraps_wall_during_resolve(wall_url):
    from app.xhs import XhsDownloader

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "r.rednote.com":
            return httpx.Response(302, request=request, headers={"Location": wall_url})
        return httpx.Response(200, request=request, html="<html>wall</html>")

    downloader = XhsDownloader("http://sidecar")
    await downloader.aclose()
    downloader._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    try:
        resolved = await downloader.resolve("https://r.rednote.com/o/AbC123")
        assert resolved == "https://www.xiaohongshu.com/discovery/item/650a?xsec_token=tok"
    finally:
        await downloader.aclose()


@pytest.mark.asyncio
async def test_r_rednote_profile_short_link_is_rejected_without_calling_sidecar():
    """Observed live: r.rednote.com/m/<id> -> 302 www.xiaohongshu.com/user/profile/<uid>
    -> 302 www.rednote.com/user/profile/<uid>, rejected before touching the sidecar."""
    from app.xhs import XhsDownloader, XhsError

    xhs_profile = "https://www.xiaohongshu.com/user/profile/5a049e6711be1068daa1c076?xsec_token=tok"
    rednote_profile = "https://www.rednote.com/user/profile/5a049e6711be1068daa1c076?xsec_token=tok"

    def resolve_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://r.rednote.com/m/Prof456":
            return httpx.Response(302, request=request, headers={"Location": xhs_profile})
        if url == xhs_profile:
            return httpx.Response(302, request=request, headers={"Location": rednote_profile})
        return httpx.Response(200, request=request, html="<html>profile</html>")

    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"the sidecar was called with {request.url}")

    downloader = XhsDownloader("http://sidecar")
    await downloader.aclose()
    downloader._client = httpx.AsyncClient(
        transport=httpx.MockTransport(resolve_handler), follow_redirects=True
    )
    downloader._api = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    try:
        with pytest.raises(XhsError) as caught:
            await downloader.detail("https://r.rednote.com/m/Prof456")
        assert caught.value.kind == "profile"
    finally:
        await downloader.aclose()


@pytest.mark.asyncio
async def test_unresolved_r_rednote_does_not_try_bogus_xiaohongshu_sibling():
    """If r.rednote.com fails to resolve, _page() must not rewrite it into
    www.xiaohongshu.com/o/<id> as a sibling fallback."""
    from app.xhs import XhsDownloader, XhsError

    seen_client_urls: list[str] = []

    def client_handler(request: httpx.Request) -> httpx.Response:
        seen_client_urls.append(str(request.url))
        raise httpx.ConnectError("proxy unreachable", request=request)

    downloader = XhsDownloader("http://sidecar")
    await downloader.aclose()
    downloader._client = httpx.AsyncClient(
        transport=httpx.MockTransport(client_handler), follow_redirects=True
    )
    downloader._api = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(500, request=r, text="boom"))
    )
    try:
        with pytest.raises(XhsError) as caught:
            await downloader.detail("https://r.rednote.com/o/AbC123")
        assert caught.value.kind == "network"
        # Once in resolve(), once in from_page() -> never www.xiaohongshu.com/o/AbC123.
        assert seen_client_urls == [
            "https://r.rednote.com/o/AbC123",
            "https://r.rednote.com/o/AbC123",
        ]
    finally:
        await downloader.aclose()


# ---- logs a machine can read -----------------------------------------

def _capture(fmt: str, emit) -> list[str]:
    import io
    import logging as _logging

    from app.logs import ContextFilter, JsonFormatter

    stream = io.StringIO()
    handler = _logging.StreamHandler(stream)
    handler.addFilter(ContextFilter())
    handler.setFormatter(
        JsonFormatter() if fmt == "json"
        else _logging.Formatter("%(levelname)s %(name)s: %(message)s")
    )
    logger = _logging.getLogger("app.test_logs")
    logger.handlers[:] = [handler]
    logger.propagate = False
    logger.setLevel(_logging.INFO)
    try:
        emit(logger)
    finally:
        logger.handlers[:] = []
    return [line for line in stream.getvalue().splitlines() if line]


def test_json_lines_carry_the_event_and_its_fields():
    from app.logs import fields

    line = _capture("json", lambda log: log.info(
        "delivered %d item(s)", 3,
        extra=fields(event="delivery", note="650a", items=3, seconds=9.6, mode="url"),
    ))[0]
    record = json.loads(line)

    assert record["event"] == "delivery"
    assert record["items"] == 3 and record["seconds"] == 9.6
    assert record["mode"] == "url" and record["note"] == "650a"
    assert record["level"] == "info" and record["logger"] == "app.test_logs"
    assert record["msg"] == "delivered 3 item(s)"       # still readable by a human
    assert record["ts"].endswith("Z")


def test_one_submission_shares_a_correlation_id():
    from app.logs import current_rid, fields, new_rid

    def emit(log):
        current_rid.set("abc123")
        log.info("fetched", extra=fields(event="note"))
        log.info("delivered", extra=fields(event="delivery"))

    ids = {json.loads(line)["rid"] for line in _capture("json", emit)}
    assert ids == {"abc123"}
    assert new_rid() != new_rid()


def test_fields_cannot_collide_with_logging_internals():
    """`name`, `message`, `args` are LogRecord attributes; passing them as
    fields must not raise or corrupt the line."""
    from app.logs import fields

    line = _capture("json", lambda log: log.info(
        "hello", extra=fields(event="odd", name="not-the-logger", message="not-the-msg", args=[1]),
    ))[0]
    record = json.loads(line)

    assert record["logger"] == "app.test_logs"   # the real logger name survives
    assert record["msg"] == "hello"
    assert record["name"] == "not-the-logger"    # …and the field is still there
    assert record["args"] == [1]


def test_exceptions_land_in_a_queryable_field():
    def emit(log):
        try:
            raise ValueError("boom")
        except ValueError:
            log.exception("it broke")

    record = json.loads(_capture("json", emit)[0])
    assert "ValueError: boom" in record["error"]
    assert record["level"] == "error"


def test_text_format_stays_human():
    from app.logs import fields

    line = _capture("text", lambda log: log.info("delivered", extra=fields(event="delivery")))[0]
    assert line == "INFO app.test_logs: delivered"
