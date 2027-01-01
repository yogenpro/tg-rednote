"""Handler tests: bootstrap, allowlist, cookie custody, and the note flow."""

from __future__ import annotations

import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot"))

from app.config import Config  # noqa: E402
from app.handlers import Bot, message_candidates  # noqa: E402
from app.media import MEDIA_GROUP_LIMIT, SendReport, delivery_groups  # noqa: E402
from app.state import State  # noqa: E402
from app.telegram import TelegramError  # noqa: E402
from app.xhs import Note, XhsError  # noqa: E402


class FakeTelegram:
    def __init__(self):
        self.sent: list[tuple[int, str]] = []
        self.deleted: list[tuple[int, int]] = []
        self.edits: list[tuple[int, int, str]] = []

    async def send_message(self, chat_id, text, *, reply_to=None, preview=False):
        self.sent.append((chat_id, text))
        return {"message_id": 900 + len(self.sent)}

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        return True

    async def edit_message_caption(self, chat_id, message_id, caption):
        self.edits.append((chat_id, message_id, caption))
        return {"message_id": message_id}

    async def edit_message_text(self, chat_id, message_id, text):
        self.edits.append((chat_id, message_id, text))
        return {"message_id": message_id}

    async def send_chat_action(self, chat_id, action):
        return None

    @property
    def texts(self):
        return " || ".join(t for _, t in self.sent)


class FakeDownloader:
    def __init__(self, note=None, error=None, comments=()):
        self.cookie = None
        self.note = note
        self.error = error
        self.comment_list = comments
        self.calls: list[tuple[str, str | None]] = []

    async def detail(self, url, cookie):
        self.calls.append((url, cookie))
        if self.error:
            raise self.error
        return self.note

    async def enrich(self, note, limit=5):
        return list(self.comment_list)

    def set_cookie(self, cookie):
        self.cookie = cookie

    async def healthy(self):
        return True


class FakeSender:
    @asynccontextmanager
    async def prepare(self, items):
        yield items

    def __init__(self):
        self.sends = []
        self.streaming = False
        self.next_message_id = 1

    async def send(
        self, chat_id, items, caption, *, reply_to=None, part_from=1, part_total=None,
        followup_captions=None,
    ):
        self.sends.append((chat_id, list(items), caption, reply_to, part_from, list(followup_captions or [])))
        return SendReport(
            sent=len(items),
            first_message_id=self.next_message_id,
            parts=[(self.next_message_id, caption)],
        )

    def set_headers(self, **headers):
        self.headers = dict(headers)

    async def aclose(self):
        return None


class TickingSender(FakeSender):
    """Distinct message ids per send, as Telegram hands out."""

    async def send(
        self, chat_id, items, caption, *, reply_to=None, part_from=1, part_total=None,
        followup_captions=None,
    ):
        self.sends.append((chat_id, list(items), caption, reply_to, part_from, list(followup_captions or [])))
        mid = self.next_message_id
        self.next_message_id += 1
        return SendReport(
            sent=len(items), first_message_id=mid, parts=[(mid, caption)]
        )


class ChunkingSender(FakeSender):
    """Splits past ten items the way the real sender does, so a multi-group
    album can be observed from the handler: markers, per-group captions, and
    the group anchors the continuation chain is built from."""

    def __init__(self):
        super().__init__()
        self.reports = []

    async def send(
        self, chat_id, items, caption, *, reply_to=None, part_from=1, part_total=None,
        followup_captions=None,
    ):
        self.sends.append((chat_id, list(items), caption, reply_to, part_from, list(followup_captions or [])))
        followup = list(followup_captions or [])
        groups = delivery_groups(items)
        total = part_total if part_total is not None else len(groups)
        parts = []
        first = None
        for offset, group in enumerate(groups):
            head = caption if offset == 0 else (followup.pop(0) if followup else "")
            if total > 1:
                head = f"[{part_from + offset}/{total}] {head}".rstrip()
            mid = self.next_message_id
            self.next_message_id += max(1, len(group))
            if first is None:
                first = mid
            parts.append((mid, head))
        report = SendReport(
            sent=len(items), first_message_id=first, parts=parts, unused_captions=followup
        )
        self.reports.append(report)
        return report


def make_bot(tmp_path, *, downloader=None, owner=None, **config_kwargs) -> tuple[Bot, FakeTelegram, State]:
    config = Config(bot_token="t", state_path=tmp_path / "state.json", **config_kwargs)
    state = State(config.state_path)
    if owner:
        state.claim_owner(owner)
    telegram = FakeTelegram()
    bot = Bot(config, state, telegram, downloader or FakeDownloader())
    bot.sender = FakeSender()
    bot.bootstrap()
    return bot, telegram, state


def message(text, *, user=1, chat=None, message_id=99):
    return {
        "update_id": 1,
        "message": {
            "message_id": message_id,
            "from": {"id": user, "username": "u"},
            "chat": {"id": chat if chat is not None else user, "type": "private"},
            "text": text,
        },
    }


NOTE = Note(
    note_id="650a",
    kind="image",
    title="Title",
    desc="Desc",
    author="Someone",
    url="https://www.xiaohongshu.com/explore/650a",
    photos=["https://cdn/1", "https://cdn/2"],
    lives=[None, None],
)


# ---- bootstrap (PLAN §7) --------------------------------------------

@pytest.mark.asyncio
async def test_pairing_code_is_required_to_claim_ownership(tmp_path):
    bot, telegram, state = make_bot(tmp_path)
    assert bot.pairing_code

    await bot.handle_update(message("/start", user=666))
    assert state.owner_id is None
    await bot.handle_update(message("/start WRONG1", user=666))
    assert state.owner_id is None
    assert "unclaimed" in telegram.texts

    await bot.handle_update(message(f"/start {bot.pairing_code}", user=7))
    assert state.owner_id == 7
    assert state.allowlist == [7]
    assert bot.pairing_code is None


@pytest.mark.asyncio
async def test_pairing_code_is_case_and_dash_insensitive(tmp_path):
    bot, _telegram, state = make_bot(tmp_path)
    code = bot.pairing_code.replace("-", "").lower()
    await bot.handle_update(message(f"/start {code}", user=7))
    assert state.owner_id == 7


@pytest.mark.asyncio
async def test_owner_id_env_skips_pairing(tmp_path):
    bot, _telegram, state = make_bot(tmp_path, owner_id=555)
    assert bot.pairing_code is None
    assert state.owner_id == 555


@pytest.mark.asyncio
async def test_non_allowlisted_user_is_refused_once(tmp_path):
    bot, telegram, _state = make_bot(tmp_path, owner=7)
    for _ in range(3):
        await bot.handle_update(message("https://xhslink.com/a/x", user=999))
    assert telegram.texts == "Not authorised."
    assert bot.sender.sends == []


# ---- link extraction from real message shapes ------------------------

def test_candidates_cover_text_caption_and_entity_urls():
    msg = {
        "text": "看看这家店",
        "entities": [
            {"type": "bold", "offset": 0, "length": 2},
            {"type": "text_link", "offset": 0, "length": 5, "url": "http://xhslink.cn/o/9m8PCZf2ef0"},
        ],
    }
    assert message_candidates(msg) == ["看看这家店", "http://xhslink.cn/o/9m8PCZf2ef0"]


@pytest.mark.asyncio
async def test_forwarded_message_with_link_only_in_an_entity(tmp_path):
    """A forward often carries the URL in a text_link, not in the visible text."""
    downloader = FakeDownloader(note=NOTE)
    bot, _telegram, _state = make_bot(tmp_path, downloader=downloader, owner=7)
    update = message("这家AYCE真香", user=7)
    update["message"]["entities"] = [
        {"type": "text_link", "offset": 0, "length": 6, "url": "http://xhslink.cn/o/9m8PCZf2ef0"}
    ]
    await bot.handle_update(update)
    assert downloader.calls[0][0] == "http://xhslink.cn/o/9m8PCZf2ef0"
    assert len(bot.sender.sends) == 1


@pytest.mark.asyncio
async def test_unparseable_rednote_share_says_so_instead_of_going_silent(tmp_path):
    bot, telegram, _state = make_bot(tmp_path, owner=7)
    await bot.handle_update(message("打开【小红书】App查看 xiaohongshu 精彩内容", user=7))
    assert "couldn't parse a link" in telegram.texts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "看看这个 https://r.rednote.com/",
        "check r.rednote.com",
        "https://other.rednote.com/o/AbC123",
    ],
)
async def test_unparseable_rednote_com_share_says_so(tmp_path, text):
    bot, telegram, _state = make_bot(tmp_path, owner=7)
    await bot.handle_update(message(text, user=7))
    assert "couldn't parse a link" in telegram.texts


@pytest.mark.asyncio
async def test_r_rednote_short_link_works_in_dm(tmp_path):
    downloader = FakeDownloader(note=NOTE)
    bot, _telegram, _state = make_bot(tmp_path, downloader=downloader, owner=7)
    await bot.handle_update(message("看看这个r.rednote.com/o/AbC123，很不错", user=7))
    assert downloader.calls == [("https://r.rednote.com/o/AbC123", None)]
    assert len(bot.sender.sends) == 1


@pytest.mark.asyncio
async def test_ordinary_chatter_is_still_ignored(tmp_path):
    bot, telegram, _state = make_bot(tmp_path, owner=7)
    await bot.handle_update(message("hey how are you", user=7))
    await bot.handle_update(message("I saw a recipe on RedNote today", user=7))
    assert telegram.sent == []


# ---- cookie custody (PLAN §7) ---------------------------------------

COOKIE = "a1=1234567890abcdef; webId=abc123; web_session=040069b2aaaabbbbccccdddd"


@pytest.mark.asyncio
async def test_cookie_paste_is_deleted_stored_and_never_echoed(tmp_path):
    bot, telegram, state = make_bot(tmp_path, owner=7)
    await bot.handle_update(message(COOKIE, user=7, message_id=1234))

    assert telegram.deleted == [(7, 1234)]
    assert state.cookie == COOKIE
    assert state.cookie_status == "ok"
    assert COOKIE not in telegram.texts
    assert "web_session" not in telegram.texts


@pytest.mark.asyncio
async def test_cookie_command_form(tmp_path):
    bot, telegram, state = make_bot(tmp_path, owner=7)
    await bot.handle_update(message(f"/cookie {COOKIE}", user=7))
    assert state.cookie == COOKIE
    assert telegram.deleted


@pytest.mark.asyncio
async def test_non_owner_cannot_set_cookie_but_message_is_still_deleted(tmp_path):
    bot, telegram, state = make_bot(tmp_path, owner=7)
    state.allow(8)
    await bot.handle_update(message(COOKIE, user=8, message_id=55))
    assert telegram.deleted == [(8, 55)]
    assert state.cookie is None
    assert "Only the owner" in telegram.texts


def test_the_bots_own_fetches_get_the_session_too(tmp_path):
    """The cookie used to reach only the sidecar, which left the page fallback
    and the comment/rendition scrape anonymous — the requests that actually
    hit XHS's walls."""
    downloader = FakeDownloader(note=NOTE)
    bot, _telegram, state = make_bot(tmp_path, downloader=downloader, owner=1)
    assert downloader.cookie is None
    state.set_cookie("a1=x; web_session=abc")
    bot2, _t2, _s2 = make_bot(tmp_path, downloader=downloader, owner=1)
    assert downloader.cookie == "a1=x; web_session=abc"  # picked up at startup


@pytest.mark.asyncio
async def test_a_cookie_without_web_session_is_stored_but_called_out(tmp_path):
    downloader = FakeDownloader(note=NOTE)
    bot, telegram, state = make_bot(tmp_path, downloader=downloader, owner=1)
    await bot.handle_update(message("/cookie a1=abcdefghij; webId=klmnopqrst; acw_tc=uvwxyz012345"))
    assert state.cookie  # stored, not refused
    assert "not a logged-in session" in telegram.texts
    assert "web_session" in telegram.texts


@pytest.mark.asyncio
async def test_a_real_login_is_not_nagged_about(tmp_path):
    downloader = FakeDownloader(note=NOTE)
    bot, telegram, state = make_bot(tmp_path, downloader=downloader, owner=1)
    await bot.handle_update(message("/cookie a1=abcdefghij; web_session=0400698xyz; webId=kl"))
    assert "not a logged-in session" not in telegram.texts
    assert downloader.cookie == "a1=abcdefghij; web_session=0400698xyz; webId=kl"


@pytest.mark.asyncio
async def test_forget_cookie(tmp_path):
    bot, _telegram, state = make_bot(tmp_path, owner=7)
    state.set_cookie(COOKIE)
    await bot.handle_update(message("/forgetcookie", user=7))
    assert state.cookie is None
    assert state.cookie_status == "unset"


# ---- expiry loop (PLAN §7) ------------------------------------------

@pytest.mark.asyncio
async def test_blocked_fetch_marks_cookie_stale_and_notifies_owner_once(tmp_path):
    downloader = FakeDownloader(error=XhsError("blocked", "获取小红书作品数据失败"))
    bot, telegram, state = make_bot(tmp_path, downloader=downloader, owner=7)
    state.set_cookie(COOKIE)

    await bot.handle_update(message("https://xhslink.com/a/x", user=7))
    assert state.cookie_status == "stale"
    assert telegram.texts.count("marked the stored cookie") == 1

    await bot.handle_update(message("https://xhslink.com/a/y", user=7))
    assert telegram.texts.count("marked the stored cookie") == 1  # notified once


@pytest.mark.asyncio
async def test_cookieless_refusal_tells_the_owner_how_to_add_one(tmp_path):
    """With no cookie stored there is nothing to mark stale — say what would fix it."""
    downloader = FakeDownloader(error=XhsError("blocked", "获取小红书作品数据失败"))
    bot, telegram, state = make_bot(tmp_path, downloader=downloader, owner=7)
    assert state.cookie is None

    await bot.handle_update(message("https://xhslink.com/a/x", user=7))

    assert "without a cookie" in telegram.texts
    assert "DevTools" in telegram.texts  # the actual how-to, not just a hint
    assert "/cookie" in telegram.texts
    assert state.cookie_status == "unset"  # nothing to go stale


@pytest.mark.asyncio
async def test_cookieless_refusal_points_a_guest_at_the_owner(tmp_path):
    downloader = FakeDownloader(error=XhsError("blocked", "获取小红书作品数据失败"))
    bot, telegram, state = make_bot(tmp_path, downloader=downloader, owner=7)
    state.allow(9)

    await bot.handle_update(message("https://xhslink.com/a/x", user=9))
    guest = " || ".join(text for chat, text in telegram.sent if chat == 9)
    owner = " || ".join(text for chat, text in telegram.sent if chat == 7)

    # A guest can't set the cookie, so don't hand them the recipe.
    assert "Ask the bot's owner" in guest
    assert "DevTools" not in guest
    # The owner hears about it once, with instructions.
    assert "no cookie" in owner and "DevTools" in owner

    await bot.handle_update(message("https://xhslink.com/a/y", user=9))
    owner_again = " || ".join(text for chat, text in telegram.sent if chat == 7)
    assert owner_again.count("no cookie") == 1


@pytest.mark.asyncio
async def test_bad_link_does_not_blame_the_cookie(tmp_path):
    downloader = FakeDownloader(error=XhsError("bad_link", "提取小红书作品链接失败"))
    bot, telegram, state = make_bot(tmp_path, downloader=downloader, owner=7)
    state.set_cookie(COOKIE)
    await bot.handle_update(message("https://xhslink.com/a/x", user=7))
    assert state.cookie_status == "ok"
    assert "couldn't read a note link" in telegram.texts


# ---- the note flow (PLAN §4, §6) ------------------------------------

@pytest.mark.asyncio
async def test_link_is_fetched_sent_and_then_served_from_cache(tmp_path):
    downloader = FakeDownloader(note=NOTE)
    bot, _telegram, state = make_bot(tmp_path, downloader=downloader, owner=7)

    url = "https://www.xiaohongshu.com/explore/650a?xsec_token=AB"
    await bot.handle_update(message(url, user=7))
    await bot.handle_update(message(url, user=7))

    assert len(downloader.calls) == 1  # second share hit the LRU
    assert len(bot.sender.sends) == 2
    chat, items, caption = bot.sender.sends[0][:3]
    assert chat == 7
    assert [i.url for i in items] == ["https://cdn/1", "https://cdn/2"]
    assert "<b>Title</b>" in caption
    assert state.data["last_successful_fetch"]


@pytest.mark.asyncio
async def test_stored_cookie_is_passed_to_the_downloader(tmp_path):
    downloader = FakeDownloader(note=NOTE)
    bot, _telegram, state = make_bot(tmp_path, downloader=downloader, owner=7)
    state.set_cookie(COOKIE)
    await bot.handle_update(message("https://xhslink.com/a/x", user=7))
    assert downloader.calls[0][1] == COOKIE


@pytest.mark.asyncio
async def test_long_description_overflows_into_follow_up_messages(tmp_path):
    long_note = Note(**{**NOTE.__dict__, "desc": "word " * 800})
    bot, telegram, _state = make_bot(tmp_path, downloader=FakeDownloader(note=long_note), owner=7)
    await bot.handle_update(message("https://xhslink.com/a/x", user=7))
    assert telegram.sent  # the remainder arrived as its own message


@pytest.mark.asyncio
async def test_status_reports_without_leaking_the_cookie(tmp_path):
    bot, telegram, state = make_bot(tmp_path, owner=7)
    state.set_cookie(COOKIE)
    await bot.handle_update(message("/status", user=7))
    assert "cookie: ok" in telegram.texts
    assert COOKIE not in telegram.texts


@pytest.mark.asyncio
async def test_owner_manages_the_allowlist(tmp_path):
    bot, telegram, state = make_bot(tmp_path, owner=7)
    await bot.handle_update(message("/allow 42", user=7))
    assert state.is_allowed(42)
    await bot.handle_update(message("/deny 42", user=7))
    assert not state.is_allowed(42)

    state.allow(8)
    await bot.handle_update(message("/allow 99", user=8))
    assert not state.is_allowed(99)
    assert "Owner only." in telegram.texts


# ---- progress feedback ----------------------------------------------

@pytest.mark.asyncio
async def test_chat_action_is_refreshed_during_a_long_job(tmp_path, monkeypatch):
    """A chat action expires after ~5s; a video note can take a minute."""
    import asyncio

    class SlowDownloader(FakeDownloader):
        async def detail(self, url, cookie):
            await asyncio.sleep(0.3)
            return await super().detail(url, cookie)

    class CountingTelegram(FakeTelegram):
        def __init__(self):
            super().__init__()
            self.actions = []

        async def send_chat_action(self, chat_id, action):
            self.actions.append(action)

    bot, telegram, _ = make_bot(tmp_path, downloader=SlowDownloader(NOTE), owner=1)
    counting = CountingTelegram()
    bot.tg = counting
    # Beat far faster than the real 4s so the test stays quick.
    monkeypatch.setattr(bot, "_beat_interval", 0.05, raising=False)

    await bot.handle_update(message("http://xhslink.com/o/9m8PCZf2ef0"))

    assert len(counting.actions) >= 3, counting.actions


@pytest.mark.asyncio
async def test_chat_action_stops_when_the_job_does(tmp_path, monkeypatch):
    import asyncio

    class CountingTelegram(FakeTelegram):
        def __init__(self):
            super().__init__()
            self.actions = []

        async def send_chat_action(self, chat_id, action):
            self.actions.append(action)

    bot, telegram, _ = make_bot(tmp_path, downloader=FakeDownloader(NOTE), owner=1)
    counting = CountingTelegram()
    bot.tg = counting
    monkeypatch.setattr(bot, "_beat_interval", 0.02, raising=False)

    await bot.handle_update(message("http://xhslink.com/o/9m8PCZf2ef0"))
    settled = len(counting.actions)
    await asyncio.sleep(0.15)
    assert len(counting.actions) == settled


@pytest.mark.asyncio
async def test_video_note_uses_the_video_action(tmp_path):
    class CountingTelegram(FakeTelegram):
        def __init__(self):
            super().__init__()
            self.actions = []

        async def send_chat_action(self, chat_id, action):
            self.actions.append(action)

    video = Note(
        note_id="650b",
        kind="video",
        title="V",
        author="Someone",
        url="https://www.xiaohongshu.com/explore/650b",
        video="https://cdn/v.mp4",
    )
    bot, telegram, _ = make_bot(tmp_path, downloader=FakeDownloader(video), owner=1)
    counting = CountingTelegram()
    bot.tg = counting

    await bot.handle_update(message("http://xhslink.com/o/9m8PCZf2ef0"))
    assert "upload_video" in counting.actions


# ---- comments in the caption ----------------------------------------

@pytest.mark.asyncio
async def test_comments_ride_in_the_album_caption(tmp_path):
    """One message, so forwarding the album carries the comments with it."""
    from app.comments import Comment

    comments = [
        Comment("虎牙", "好吃", likes="10", location="美国", replies=[Comment("作者", "谢谢")]),
        Comment("路人", "在哪家店？", likes="5"),
    ]
    bot, telegram, _ = make_bot(
        tmp_path, downloader=FakeDownloader(NOTE, comments=comments), owner=1
    )
    await bot.handle_update(message("http://xhslink.com/o/x"))

    caption = bot.sender.sends[0][2]
    assert "top comments" in caption
    assert "好吃" in caption and "谢谢" in caption and "在哪家店？" in caption
    assert "Title" in caption  # the note text is still there
    # Nothing was posted as a separate follow-up message.
    assert telegram.sent == []


@pytest.mark.asyncio
async def test_comment_pictures_go_out_as_one_album_per_comment(tmp_path):
    """Each author's set under their own name, after everything else — never
    mixed into the note's album, whose caption is the note author's."""
    from app.comments import Comment

    comments = [
        Comment("虎牙", "好吃", likes="10", images=["https://cdn/c1", "https://cdn/c2"]),
        Comment("路人", "no pictures here"),
        Comment("", "", images=["https://cdn/c3"]),
    ]
    bot, telegram, _ = make_bot(
        tmp_path, downloader=FakeDownloader(NOTE, comments=comments), owner=1
    )
    bot.sender = TickingSender()
    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert len(bot.sender.sends) == 3  # the note, then one album per comment
    chat, items, caption, reply_to, _part, _follow = bot.sender.sends[0]
    assert [i.url for i in items] == ["https://cdn/1", "https://cdn/2"]

    first, second = bot.sender.sends[1], bot.sender.sends[2]
    assert [i.url for i in first[1]] == ["https://cdn/c1", "https://cdn/c2"]
    assert first[2] == "📷 from 虎牙's comment"
    assert [i.url for i in second[1]] == ["https://cdn/c3"]
    assert second[2] == "📷 from a comment"
    # Both albums answer the same note, rather than chaining off one another.
    assert first[3] == second[3] == 1
    # One marker represents the whole first album. In a DM it keeps the lead
    # image URL because there is no channel permalink to upgrade it to.
    assert '<a href="https://cdn/c1">📷</a>' in caption
    assert 'href="https://cdn/c2"' not in caption
    assert telegram.edits == []


@pytest.mark.asyncio
async def test_channel_markers_are_relinked_to_the_comment_albums(tmp_path):
    """Send first, edit after: the one 📷 marker points at its album, while
    the album's reply parent makes a `continues ↓` link unnecessary."""
    from app.comments import Comment

    comments = [Comment("虎牙", "好吃", images=["https://cdn/c1"])]
    bot, telegram, _ = channel_bot(
        tmp_path, downloader=FakeDownloader(NOTE, comments=comments)
    )
    bot.sender = TickingSender()
    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert len(bot.sender.sends) == 2
    assert bot.sender.sends[1][3] == 1  # the album replies to the post
    # One edit upgrades the marker; comment-image albums do not join the
    # normal continuation chain.
    assert len(telegram.edits) == 1
    chat_id, message_id, body = telegram.edits[0]
    assert (chat_id, message_id) == (-1001234567890, 1)
    assert '<a href="https://t.me/mychannel/2">📷</a>' in body
    assert 'href="https://cdn/c1"' not in body
    assert "continues ↓" not in body


@pytest.mark.asyncio
async def test_comment_picture_albums_reply_to_comment_overflow(tmp_path):
    """When comments move out of a full caption, every picture album hangs
    from that one comment message rather than from the preceding album."""
    from app.comments import Comment

    note = Note(
        note_id="650a",
        kind="image",
        title="T" * 300,
        desc="D" * 700,
        author="Someone",
        url="https://www.xiaohongshu.com/explore/650a",
        photos=["https://cdn/1", "https://cdn/2"],
        lives=[None, None],
    )
    comments = [
        Comment("虎牙", "好吃", images=["https://cdn/c1"]),
        Comment("路人", "我也是", images=["https://cdn/c2"]),
    ]
    bot, telegram, _ = make_bot(
        tmp_path, downloader=FakeDownloader(note, comments=comments), owner=1
    )
    bot.sender = TickingSender()
    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert telegram.sent and "top comments" in telegram.sent[0][1]
    galleries = bot.sender.sends[1:]
    assert len(galleries) == 2
    assert [gallery[3] for gallery in galleries] == [901, 901]


@pytest.mark.asyncio
async def test_a_refused_comment_album_costs_its_pictures_not_the_note(tmp_path):
    from app.comments import Comment

    comments = [Comment("虎牙", "好吃", images=["https://cdn/c1"])]
    bot, telegram, _ = make_bot(
        tmp_path, downloader=FakeDownloader(NOTE, comments=comments), owner=1
    )

    class RefusesTheSecondAlbum(TickingSender):
        async def send(
            self, chat_id, items, caption, *, reply_to=None, part_from=1, part_total=None,
            followup_captions=None,
        ):
            if len(self.sends) >= 1:  # the note album went out already
                raise TelegramError("sendMediaGroup", 400, "Bad Request: WEBPAGE_CURL_FAILED")
            return await super().send(
                chat_id, items, caption, reply_to=reply_to, part_from=part_from,
                followup_captions=followup_captions,
            )

    bot.sender = RefusesTheSecondAlbum()
    await bot.handle_update(message("http://xhslink.com/o/x"))

    # The note was delivered with its comments intact; the album's failure
    # said so and moved on.
    assert len(bot.sender.sends) == 1
    assert "好吃" in bot.sender.sends[0][2]


@pytest.mark.asyncio
async def test_a_long_note_keeps_the_caption_and_moves_comments_down(tmp_path):
    """The note's own text has first claim on the caption (§4.7).

    If it spills into a follow-up message anyway, the comments go with it
    rather than eating caption room the description needed.
    """
    from app.comments import Comment
    from app.media import tg_len
    from app.telegram import CAPTION_LIMIT

    note = Note(
        note_id="650a",
        kind="image",
        title="T" * 60,
        desc="描述" * 900,  # far past the caption limit
        author="Someone",
        url="https://www.xiaohongshu.com/explore/650a",
        photos=[f"https://cdn/{i}" for i in range(3)],
        lives=[None] * 3,
    )
    comments = [Comment(f"u{i}", "评论" * 20, likes="3") for i in range(5)]
    bot, telegram, _ = make_bot(
        tmp_path, downloader=FakeDownloader(note, comments=comments), owner=1
    )
    await bot.handle_update(message("http://xhslink.com/o/x"))

    caption = bot.sender.sends[0][2]
    assert tg_len(_visible(caption)) <= CAPTION_LIMIT
    # The caption is the note, all of it it could hold — and no comments.
    assert "top comments" not in caption
    assert "描述" in caption
    # The comments rode along in the follow-up, not in a message of their own.
    follow_ups = [text for _chat, text in telegram.sent]
    assert follow_ups and "top comments" in follow_ups[-1]
    assert "描述" in follow_ups[-1]


@pytest.mark.asyncio
async def test_a_short_note_keeps_everything_in_one_message(tmp_path):
    from app.comments import Comment

    comments = [Comment("u1", "好吃", likes="3")]
    bot, telegram, _ = make_bot(
        tmp_path, downloader=FakeDownloader(NOTE, comments=comments), owner=1
    )
    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert "top comments" in bot.sender.sends[0][2]
    assert telegram.sent == []  # nothing followed


@pytest.mark.asyncio
async def test_comments_get_their_own_message_when_the_caption_is_full(tmp_path):
    """A caption with no room left must not silently swallow the comments."""
    from app.comments import Comment

    note = Note(
        note_id="650a",
        kind="image",
        title="T" * 300,
        desc="D" * 700,  # fills the caption exactly enough to leave no room
        author="Someone",
        url="https://www.xiaohongshu.com/explore/650a",
        photos=["https://cdn/1", "https://cdn/2"],
        lives=[None, None],
    )
    comments = [Comment("u1", "好吃", likes="3")]
    bot, telegram, _ = make_bot(
        tmp_path, downloader=FakeDownloader(note, comments=comments), owner=1
    )
    await bot.handle_update(message("http://xhslink.com/o/x"))

    caption = bot.sender.sends[0][2]
    follow_ups = " || ".join(text for _chat, text in telegram.sent)
    assert "top comments" not in caption
    assert "top comments" in follow_ups  # dropped from the caption, not lost


@pytest.mark.asyncio
async def test_a_comment_too_long_for_the_caption_is_not_cut_and_dropped(tmp_path):
    """The caption had *some* room, which used to be worse than none.

    With no room at all the comments were moved to a follow-up. With a little,
    the first one was truncated into the caption with an ellipsis and the rest
    thrown away — and the caller could not tell that apart from "they all
    fitted", so nothing followed. The reader saw a sentence stop mid-word with
    no second message behind it. Seen live on /gradient_canopy/173.
    """
    from app.comments import Comment

    note = Note(
        note_id="650a",
        kind="image",
        title="T" * 40,
        desc="D" * 860,  # fits the caption, leaving ~90 units — room for part of a comment
        author="Someone",
        url="https://www.xiaohongshu.com/explore/650a",
        photos=["https://cdn/1"],
        lives=[None],
    )
    body = ("本 " * 130).strip()  # far more than the caption's leftover room
    comments = [Comment("u1", body, likes="3"), Comment("u2", "second", likes="1")]
    bot, telegram, _ = make_bot(
        tmp_path, downloader=FakeDownloader(note, comments=comments), owner=1
    )
    await bot.handle_update(message("http://xhslink.com/o/x"))

    caption = bot.sender.sends[0][2]
    follow_ups = " || ".join(text for _chat, text in telegram.sent)
    # The note's own text still has the caption, whole.
    assert "D" * 860 in _visible(caption)
    # Nothing of the thread was cut into it…
    assert "top comments" not in caption
    assert "…" not in _visible(caption)
    # …and all of it, both comments, arrived behind the album.
    assert "top comments" in follow_ups
    assert body in _visible(follow_ups)
    assert "second" in follow_ups


# ---- overflow text riding the photo overflow -------------------------


def big_note(photos: int, desc: str) -> Note:
    return Note(
        note_id="6a8a",
        kind="image",
        title="标题",
        desc=desc,
        author="Someone",
        url="https://www.xiaohongshu.com/explore/6a8a",
        photos=[f"https://cdn/{i}" for i in range(photos)],
        lives=[None] * photos,
    )


@pytest.mark.asyncio
async def test_photo_overflow_carries_the_text_overflow(tmp_path):
    """A split album with a long description used to cost three messages:
    [1/2] with the caption head, [2/2] wearing nothing but its marker, and a
    text message for the overflow right behind it — the middle message spent
    on nothing. The overflow belongs on the photos that were already going
    out. Seen live on /gradient_canopy/1137: 15 photos, [2/2] caption 18
    units long, and a third message that would have fitted inside it."""
    from app.comments import Comment

    note = big_note(15, "尾" * 1800)  # overflows the caption, fits one carry budget
    comments = [Comment("u1", "好吃", likes="3")]
    bot, telegram, _ = make_bot(
        tmp_path, downloader=FakeDownloader(note, comments=comments), owner=1
    )
    bot.sender = ChunkingSender()
    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert len(bot.sender.sends) == 1  # the note album — no message after it
    carry = bot.sender.sends[0][5]
    assert len(carry) == 1
    assert "尾" in carry[0]
    assert "top comments" in carry[0]  # the comments rode the same caption
    second = bot.sender.reports[0].parts[1][1]
    assert second.startswith("[2/2] ")
    assert "尾" in second and "top comments" in second
    assert telegram.sent == []  # two messages, not three


@pytest.mark.asyncio
async def test_overflow_past_the_carry_budget_still_gets_its_message(tmp_path):
    """A description too long for the carry caption is not lost: what the
    photo-overflow group could not hold goes out as a message, as before."""
    from app.comments import Comment

    note = big_note(15, "尾" * 5000)
    comments = [Comment("u1", "好吃", likes="3")]
    bot, telegram, _ = make_bot(
        tmp_path, downloader=FakeDownloader(note, comments=comments), owner=1
    )
    bot.sender = ChunkingSender()
    await bot.handle_update(message("http://xhslink.com/o/x"))

    second = bot.sender.reports[0].parts[1][1]
    assert second.startswith("[2/2] ")
    assert "尾" in second
    assert len(telegram.sent) == 1  # only the remainder, not the whole overflow
    assert "尾" in telegram.sent[0][1]
    assert "top comments" in telegram.sent[0][1]  # comments ride the last piece


@pytest.mark.asyncio
async def test_a_split_album_with_no_overflow_carries_nothing(tmp_path):
    """The [2/2] group only carries text when there is text to carry."""
    bot, telegram, _ = make_bot(
        tmp_path, downloader=FakeDownloader(big_note(15, "短描述")), owner=1
    )
    bot.sender = ChunkingSender()
    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert bot.sender.sends[0][5] == []
    assert bot.sender.reports[0].parts[1][1] == "[2/2]"
    assert telegram.sent == []


@pytest.mark.asyncio
async def test_the_channel_links_across_a_carried_caption(tmp_path):
    """In a channel the continues-link has to span the carried caption too:
    [1/2] points at [2/2], which carries the text and points nowhere."""
    note = big_note(15, "尾" * 1800)
    bot, telegram, _ = channel_bot(tmp_path, downloader=FakeDownloader(note))
    bot.sender = ChunkingSender()
    bot.sender.next_message_id = 42
    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert all(
        chat != -1001234567890 for chat, _t in telegram.sent
    )  # everything travelled on the two album groups
    assert len(telegram.edits) == 1  # the first part; the last points nowhere
    _chat, edited_id, body = telegram.edits[0]
    assert edited_id == 42
    assert "https://t.me/mychannel/52" in body  # [2/2]'s own permalink
    assert "continues ↓" in body


@pytest.mark.asyncio
async def test_a_failed_comment_scrape_still_delivers_the_note(tmp_path):
    class Exploding(FakeDownloader):
        async def enrich(self, note, limit=5):
            raise RuntimeError("XHS changed its markup again")

    bot, telegram, _ = make_bot(tmp_path, downloader=Exploding(NOTE), owner=1)
    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert bot.sender.sends  # the album went out anyway
    assert "top comments" not in bot.sender.sends[0][2]


def _visible(html):
    import re
    from html import unescape

    return unescape(re.sub(r"<[^>]+>", "", html))


# ---- channel mode ----------------------------------------------------

def channel_bot(tmp_path, *, downloader=None, username="mychannel", **kw):
    bot, telegram, state = make_bot(
        tmp_path, downloader=downloader or FakeDownloader(NOTE), owner=1,
        channel_id="@mychannel", **kw
    )
    bot.channel = {"id": -1001234567890, "username": username, "title": "My Channel"}
    return bot, telegram, state


@pytest.mark.asyncio
async def test_submission_posts_to_the_channel_and_links_back(tmp_path):
    bot, telegram, state = channel_bot(tmp_path)
    bot.sender.next_message_id = 42

    await bot.handle_update(message("http://xhslink.com/o/x"))

    # The album went to the channel, not back to the submitter.
    assert bot.sender.sends[0][0] == -1001234567890
    reply = telegram.texts
    assert "Published to <b>My Channel</b>" in reply
    assert "https://t.me/mychannel/42" in reply


@pytest.mark.asyncio
async def test_publishing_is_logged_with_the_permalink(tmp_path, caplog):
    """Where a submission landed must be readable from the log alone."""
    import logging

    bot, _telegram, _state = channel_bot(tmp_path)
    bot.sender.next_message_id = 42
    with caplog.at_level(logging.INFO, logger="app.handlers"):
        await bot.handle_update(message("http://xhslink.com/o/x"))

    assert any("https://t.me/mychannel/42" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_private_channel_uses_the_c_style_permalink(tmp_path):
    bot, telegram, _ = channel_bot(tmp_path, username=None)
    bot.sender.next_message_id = 7
    await bot.handle_update(message("http://xhslink.com/o/x"))
    assert "https://t.me/c/1234567890/7" in telegram.texts


@pytest.mark.asyncio
async def test_resubmitting_points_at_the_existing_post(tmp_path):
    bot, telegram, state = channel_bot(tmp_path)
    bot.sender.next_message_id = 42

    await bot.handle_update(message("http://xhslink.com/o/x"))
    assert len(bot.sender.sends) == 1
    assert state.published("650a")["message_id"] == 42

    await bot.handle_update(message("http://xhslink.com/o/x"))

    # No second post; the submitter gets the original link.
    assert len(bot.sender.sends) == 1
    assert "Already on the channel" in telegram.texts
    assert telegram.texts.count("https://t.me/mychannel/42") == 2


@pytest.mark.asyncio
async def test_published_index_survives_a_restart(tmp_path):
    bot, telegram, state = channel_bot(tmp_path)
    bot.sender.next_message_id = 42
    await bot.handle_update(message("http://xhslink.com/o/x"))

    reborn = State(state.path)
    assert reborn.published("650a")["message_id"] == 42
    assert reborn.published("nope") is None


@pytest.mark.asyncio
async def test_a_channel_refusal_tells_the_submitter_and_the_owner(tmp_path):
    bot, telegram, state = channel_bot(tmp_path)

    class Refusing(FakeSender):
        sends = []

        async def send(
            self, chat_id, items, caption, *, reply_to=None, part_from=1, part_total=None,
            followup_captions=None,
        ):
            raise TelegramError("sendMediaGroup", 400, "Bad Request: not enough rights")

        async def aclose(self):
            return None

    bot.sender = Refusing()
    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert "channel refused the post" in telegram.texts
    assert "not enough rights" in telegram.texts
    assert state.published("650a") is None  # nothing recorded


@pytest.mark.asyncio
async def test_without_a_channel_nothing_changes(tmp_path):
    bot, telegram, state = make_bot(tmp_path, downloader=FakeDownloader(NOTE), owner=1)
    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert bot.sender.sends[0][0] == 1  # straight back to the user
    assert "Published to" not in telegram.texts
    assert state.published("650a") is None


# ---- whose channel is it: the per-user DM setting ---------------------

@pytest.mark.asyncio
async def test_private_mode_answers_the_dm_and_publishes_nothing(tmp_path):
    bot, telegram, state = channel_bot(tmp_path)
    await bot.handle_update(message("/mode private"))

    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert bot.sender.sends[0][0] == 1  # the submitter's own chat
    assert "Published to" not in telegram.texts
    assert state.published("650a") is None


@pytest.mark.asyncio
async def test_switching_back_to_channel_publishes_again(tmp_path):
    bot, telegram, state = channel_bot(tmp_path)
    await bot.handle_update(message("/mode private"))
    await bot.handle_update(message("/mode channel"))
    bot.sender.next_message_id = 42

    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert bot.sender.sends[0][0] == -1001234567890
    assert "https://t.me/mychannel/42" in telegram.texts


@pytest.mark.asyncio
async def test_the_choice_survives_a_restart(tmp_path):
    _bot, _telegram, state = channel_bot(tmp_path)
    state.set_dm_mode(1, "private")
    assert State(state.path).dm_mode(1) == "private"
    assert State(state.path).dm_mode(2) == "channel"  # everyone else is untouched


@pytest.mark.asyncio
async def test_private_mode_is_per_user(tmp_path):
    bot, telegram, state = channel_bot(tmp_path)
    state.allow(2)
    await bot.handle_update(message("/mode private", user=2))
    bot.sender.next_message_id = 42

    await bot.handle_update(message("http://xhslink.com/o/x", user=1))
    assert bot.sender.sends[0][0] == -1001234567890


@pytest.mark.asyncio
async def test_a_private_user_still_feeds_the_channel_from_a_group(tmp_path):
    """The setting is about DMs. A watched group is a submission by definition,
    and one member's preference must not silence it for everyone."""
    bot, telegram, state = channel_bot(tmp_path)
    state.allow_group(-100, "g", 1)
    await bot.handle_update(message("/mode private"))

    await bot.handle_update(
        {
            "update_id": 2,
            "message": {
                "message_id": 5,
                "from": {"id": 1},
                "chat": {"id": -100, "type": "supergroup"},
                "text": "http://xhslink.com/o/x",
            },
        }
    )
    assert bot.sender.sends[0][0] == -1001234567890


@pytest.mark.asyncio
async def test_private_mode_does_not_consult_the_published_index(tmp_path):
    """A note already on the channel is still fetchable privately — "someone
    else published it" is no reason to refuse the sender their own copy."""
    bot, telegram, state = channel_bot(tmp_path)
    state.record_published("650a", -1001234567890, 42)
    await bot.handle_update(message("/mode private"))

    await bot.handle_update(message("http://xhslink.com/o/x"))
    assert len(bot.sender.sends) == 1
    assert "Already on the channel" not in telegram.texts


@pytest.mark.asyncio
async def test_bare_mode_reports_where_links_go(tmp_path):
    bot, telegram, _state = channel_bot(tmp_path)
    await bot.handle_update(message("/mode"))
    assert "submissions" in telegram.texts and "/mode private" in telegram.texts

    await bot.handle_update(message("/mode dm"))
    telegram.sent.clear()
    await bot.handle_update(message("/mode"))
    assert "private" in telegram.texts and "/mode channel" in telegram.texts


@pytest.mark.asyncio
async def test_an_unknown_mode_word_changes_nothing(tmp_path):
    bot, telegram, state = channel_bot(tmp_path)
    await bot.handle_update(message("/mode sideways"))
    assert "Usage" in telegram.texts
    assert state.dm_mode(1) == "channel"


@pytest.mark.asyncio
async def test_without_a_channel_there_is_nothing_to_switch(tmp_path):
    bot, telegram, state = make_bot(tmp_path, downloader=FakeDownloader(NOTE), owner=1)
    await bot.handle_update(message("/mode private"))
    assert "no channel configured" in telegram.texts
    assert state.dm_mode(1) == "channel"  # nothing stored, nothing to undo


@pytest.mark.asyncio
async def test_dm_mode_env_sets_the_default_and_a_user_can_override_it(tmp_path):
    bot, telegram, state = channel_bot(tmp_path, dm_mode="private")
    await bot.handle_update(message("http://xhslink.com/o/x"))
    assert bot.sender.sends[0][0] == 1  # nobody chose, so the default holds

    await bot.handle_update(message("/mode channel"))
    await bot.handle_update(message("http://xhslink.com/o/x"))
    assert bot.sender.sends[1][0] == -1001234567890


@pytest.mark.asyncio
async def test_status_and_help_say_where_a_users_links_go(tmp_path):
    bot, telegram, _state = channel_bot(tmp_path)
    await bot.handle_update(message("/mode private"))
    telegram.sent.clear()
    await bot.handle_update(message("/status"))
    await bot.handle_update(message("/help"))
    assert "your DMs: answered here only" in telegram.texts
    assert "here only — nothing you send goes to" in telegram.texts
    assert "/mode" in telegram.texts


# ---- the discussion group is not ours to talk in ----------------------

GROUP_ID = -1009999999999


@pytest.mark.asyncio
async def test_chatter_in_the_discussion_group_is_ignored(tmp_path):
    """Without this the bot answers 'Not authorised.' to everyone commenting."""
    bot, telegram, _ = channel_bot(tmp_path)

    await bot.handle_update({
        "update_id": 3,
        "message": {
            "message_id": 501,
            "from": {"id": 99999, "username": "stranger"},
            "chat": {"id": GROUP_ID, "type": "supergroup"},
            "text": "nice post! http://xhslink.com/o/y",
        },
    })

    assert telegram.sent == []
    assert bot.sender.sends == []




# ---- continuation links ----------------------------------------------

@pytest.mark.asyncio
async def test_video_segments_use_album_caption_budgets_and_continuation_links(tmp_path):
    from app.xhs import MediaItem
    from app.media import tg_len
    from html import unescape
    import re

    note = Note(note_id="video-note", kind="video", title="Video", desc="word " * 400,
                video="https://cdn/video", url="https://www.xiaohongshu.com/explore/video-note")
    bot, telegram, state = channel_bot(tmp_path, downloader=FakeDownloader(note))

    class SegmentedSender(ChunkingSender):
        cleaned = False

        @asynccontextmanager
        async def prepare(self, items):
            try:
                yield [MediaItem("video", f"segment-{i}", continuation=True) for i in range(3)]
            finally:
                self.cleaned = True

    sender = SegmentedSender()
    sender.next_message_id = 42
    bot.sender = sender
    await bot.handle_update(message("http://xhslink.com/o/video"))
    assert sender.cleaned
    assert len(sender.reports[0].parts) == 3
    assert len(sender.sends[0][5]) == 2  # overflow rides follow-up video captions
    assert [mid for _, mid, _ in telegram.edits] == [42, 43]
    assert "https://t.me/mychannel/43" in telegram.edits[0][2]
    assert "https://t.me/mychannel/44" in telegram.edits[1][2]
    for _, _, caption in telegram.edits:
        assert tg_len(unescape(re.sub(r"<[^>]+>", "", caption))) <= 1024
    assert state.published(note.note_id)["message_id"] == 42


@pytest.mark.asyncio
async def test_video_preparation_failure_preserves_retry_without_marking_published(tmp_path):
    from app.video import VideoPreparationError
    bot, telegram, state = channel_bot(tmp_path)

    class BrokenPreparation(FakeSender):
        @asynccontextmanager
        async def prepare(self, items):
            raise VideoPreparationError("The video could not be processed safely.")
            yield items

    bot.sender = BrokenPreparation()
    outcome = await bot._handle_link(None, None, "http://xhslink.com/o/video", 1, announce_to=(-55, 9))
    assert outcome == "refused" and not bot.sender.sends
    assert len(state.failures()) == 1
    assert state.published(NOTE.note_id) is None
    assert "could not be processed safely" in telegram.texts

@pytest.mark.asyncio
async def test_a_post_with_overflow_links_to_its_continuation(tmp_path):
    """A forwarded post loses its reply chain, so the pointer lives in the text."""
    note = Note(
        note_id="650a", kind="image", title="T", desc="D" * 2000,
        author="Someone", url="https://www.xiaohongshu.com/explore/650a",
        photos=[f"https://cdn/{i}" for i in range(3)], lives=[None] * 3,
    )
    bot, telegram, _ = channel_bot(tmp_path, downloader=FakeDownloader(note))
    bot.sender.next_message_id = 42

    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert telegram.edits, "the album caption was never given a link"
    _chat, edited_id, body = telegram.edits[0]
    assert edited_id == 42
    assert "continues ↓" in body
    assert "https://t.me/mychannel/901" in body  # the follow-up's own permalink


@pytest.mark.asyncio
async def test_a_self_contained_post_gets_no_link(tmp_path):
    bot, telegram, _ = channel_bot(tmp_path, downloader=FakeDownloader(NOTE))
    bot.sender.next_message_id = 42

    await bot.handle_update(message("http://xhslink.com/o/x"))
    assert telegram.edits == []


@pytest.mark.asyncio
async def test_every_message_but_the_last_points_onward(tmp_path):
    """Three messages means two links, each aimed at the next one."""
    note = Note(
        note_id="650a", kind="image", title="T", desc="D" * 9000,
        author="Someone", url="https://www.xiaohongshu.com/explore/650a",
        photos=[f"https://cdn/{i}" for i in range(3)], lives=[None] * 3,
    )
    bot, telegram, _ = channel_bot(tmp_path, downloader=FakeDownloader(note))
    bot.sender.next_message_id = 42

    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert len(telegram.sent) >= 2  # the description needed more than one message
    targets = [body.rsplit('href="', 1)[1].split('"')[0] for _c, _m, body in telegram.edits]
    edited = [mid for _c, mid, _b in telegram.edits]
    assert edited[0] == 42
    assert targets[0].endswith("/901")   # album  → first follow-up
    assert targets[1].endswith("/902")   # first  → second follow-up
    in_channel = [t for c, t in telegram.sent if c == -1001234567890]
    assert len(telegram.edits) == len(in_channel)  # the last message points nowhere


# ---- listening in groups ---------------------------------------------

WATCHED = -1005555555555


def group_message(text, *, user=55, chat=WATCHED, title="Some Group"):
    return {
        "update_id": 5,
        "message": {
            "message_id": 77,
            "from": {"id": user, "username": "member"},
            "chat": {"id": chat, "type": "supergroup", "title": title},
            "text": text,
        },
    }


def added_to_group(by_user, *, chat=WATCHED, status="member", title="Some Group"):
    return {
        "update_id": 6,
        "my_chat_member": {
            "chat": {"id": chat, "type": "supergroup", "title": title},
            "from": {"id": by_user, "username": "inviter"},
            "date": 1,
            "old_chat_member": {"user": {"id": 1, "is_bot": True}, "status": "left"},
            "new_chat_member": {"user": {"id": 1, "is_bot": True}, "status": status},
        },
    }


@pytest.mark.asyncio
async def test_a_published_link_is_reported_back_to_the_group(tmp_path):
    """The finished post is the one thing the bot says in a group."""
    bot, telegram, state = channel_bot(tmp_path)
    state.allow_group(WATCHED, "Some Group", 1)
    bot.sender.next_message_id = 42

    await bot.handle_update(group_message("look at this http://xhslink.com/o/x"))

    assert bot.sender.sends[0][0] == -1001234567890
    assert state.published("650a")["message_id"] == 42

    said = [(chat, text) for chat, text in telegram.sent if chat == WATCHED]
    assert len(said) == 1, said
    assert "https://t.me/mychannel/42" in said[0][1]


@pytest.mark.asyncio
async def test_the_report_replies_to_the_message_that_carried_the_link(tmp_path):
    replies = []

    class RecordingTelegram(FakeTelegram):
        async def send_message(self, chat_id, text, *, reply_to=None, preview=False):
            replies.append((chat_id, reply_to))
            return await super().send_message(chat_id, text, reply_to=reply_to)

    bot, _telegram, state = channel_bot(tmp_path)
    bot.tg = RecordingTelegram()
    state.allow_group(WATCHED, "Some Group", 1)
    bot.sender.next_message_id = 42

    await bot.handle_update(group_message("http://xhslink.com/o/x"))  # message_id 77

    assert (WATCHED, 77) in replies


@pytest.mark.asyncio
async def test_a_resubmission_in_a_group_points_at_the_existing_post(tmp_path):
    bot, telegram, state = channel_bot(tmp_path)
    state.allow_group(WATCHED, "Some Group", 1)
    bot.sender.next_message_id = 42

    await bot.handle_update(group_message("http://xhslink.com/o/x"))
    await bot.handle_update(group_message("http://xhslink.com/o/x", user=56))

    assert len(bot.sender.sends) == 1  # posted once
    said = [text for chat, text in telegram.sent if chat == WATCHED]
    assert "Already on the channel" in said[-1]
    assert "https://t.me/mychannel/42" in said[-1]


@pytest.mark.asyncio
async def test_nothing_is_said_in_a_group_when_the_fetch_fails(tmp_path):
    """Only a finished post is worth saying. Failures stay in the log."""
    downloader = FakeDownloader(error=XhsError("blocked", "获取小红书作品数据失败"))
    bot, telegram, state = channel_bot(tmp_path, downloader=downloader)
    state.allow_group(WATCHED, "Some Group", 1)

    await bot.handle_update(group_message("http://xhslink.com/o/x"))

    assert all(chat != WATCHED for chat, _text in telegram.sent), telegram.sent


@pytest.mark.asyncio
async def test_chatter_and_commands_in_groups_are_ignored(tmp_path):
    bot, telegram, state = channel_bot(tmp_path)
    state.allow_group(WATCHED, "Some Group", 1)

    for text in ("hello everyone", "/status", "/help", "/allow 5"):
        await bot.handle_update(group_message(text))

    assert telegram.sent == []
    assert bot.sender.sends == []


@pytest.mark.asyncio
async def test_an_unwatched_group_is_ignored_entirely(tmp_path):
    bot, telegram, _ = channel_bot(tmp_path)
    await bot.handle_update(group_message("http://xhslink.com/o/x", chat=-1009999))
    assert bot.sender.sends == []
    assert telegram.sent == []


@pytest.mark.asyncio
async def test_being_added_by_an_allowlisted_user_starts_the_watch(tmp_path):
    bot, telegram, state = channel_bot(tmp_path)
    await bot.handle_update(added_to_group(1))  # user 1 is the owner

    assert state.listens_in(WATCHED)
    assert "Now watching" in telegram.texts


@pytest.mark.asyncio
async def test_being_added_by_a_stranger_does_not(tmp_path):
    """Anyone can drag a bot into a group; that must not feed the channel."""
    bot, telegram, state = channel_bot(tmp_path)
    await bot.handle_update(added_to_group(999))

    assert not state.listens_in(WATCHED)
    assert "/allowgroup" in telegram.texts  # the owner is told how to opt in
    await bot.handle_update(group_message("http://xhslink.com/o/x"))
    assert bot.sender.sends == []


@pytest.mark.asyncio
async def test_being_removed_stops_the_watch(tmp_path):
    bot, _telegram, state = channel_bot(tmp_path)
    state.allow_group(WATCHED, "Some Group", 1)
    await bot.handle_update(added_to_group(1, status="kicked"))
    assert not state.listens_in(WATCHED)


@pytest.mark.asyncio
async def test_owner_can_list_and_drop_watched_groups(tmp_path):
    bot, telegram, state = channel_bot(tmp_path)
    state.allow_group(WATCHED, "Some Group", 1)

    await bot.handle_update(message("/groups"))
    assert "Some Group" in telegram.texts

    await bot.handle_update(message(f"/denygroup {WATCHED}"))
    assert not state.listens_in(WATCHED)


@pytest.mark.asyncio
async def test_group_admin_commands_are_owner_only(tmp_path):
    bot, telegram, state = channel_bot(tmp_path)
    state.allow(9)
    await bot.handle_update(message("/groups", user=9))
    assert "Owner only" in telegram.texts


# ---- the retry queue --------------------------------------------------

class ReplyRecorder(FakeTelegram):
    """Keeps the reply_to the base fake throws away, so a test can ask what
    an announcement was anchored to."""

    def __init__(self):
        super().__init__()
        self.replies: list[tuple[int, int | None]] = []

    async def send_message(self, chat_id, text, *, reply_to=None, preview=False):
        self.replies.append((chat_id, reply_to))
        return await super().send_message(chat_id, text, reply_to=reply_to, preview=preview)


class PickyDownloader(FakeDownloader):
    """Serves every link except the bad ones, so one /retry can watch a
    resolved entry and a re-failed one side by side."""

    def __init__(self, note, bad_links):
        super().__init__(note)
        self.bad_links = bad_links

    async def detail(self, url, cookie):
        if url in self.bad_links:
            raise XhsError("network", "downloader unreachable")
        return await super().detail(url, cookie)


def group_share(link, *, user=55, message_id=77, chat=WATCHED):
    update = group_message(link, user=user, chat=chat)
    update["message"]["message_id"] = message_id
    return update


@pytest.mark.asyncio
async def test_a_transient_group_failure_is_queued_with_its_message_id(tmp_path):
    """The queue exists to close the gap between "silent in the group" and
    "replayable later": the message id is the one thing a hand-rolled replay
    could not recover, so it is the one thing this test insists on."""
    downloader = FakeDownloader(error=XhsError("network", "downloader unreachable"))
    bot, telegram, state = channel_bot(tmp_path, downloader=downloader)
    state.allow_group(WATCHED, "Some Group", 1)

    await bot.handle_update(group_share("http://xhslink.com/o/x", message_id=77))

    assert all(chat != WATCHED for chat, _ in telegram.sent)  # still silent
    entries = state.failures()
    assert len(entries) == 1
    assert entries[0]["link"] == "http://xhslink.com/o/x"
    assert entries[0]["chat"] == WATCHED
    assert entries[0]["message_id"] == 77
    assert entries[0]["why"] == "network"
    assert entries[0]["tries"] == 1


@pytest.mark.asyncio
async def test_a_permanent_failure_is_not_queued(tmp_path):
    downloader = FakeDownloader(error=XhsError("bad_link", "not a note"))
    bot, _telegram, state = channel_bot(tmp_path, downloader=downloader)
    state.allow_group(WATCHED, "Some Group", 1)

    await bot.handle_update(group_share("http://xhslink.com/o/x"))

    assert state.failures() == []


@pytest.mark.asyncio
async def test_a_dm_failure_is_not_queued(tmp_path):
    """A DM already told its sender; the queue is for the audience that
    cannot be told."""
    downloader = FakeDownloader(error=XhsError("network", "downloader unreachable"))
    bot, telegram, state = channel_bot(tmp_path, downloader=downloader)

    await bot.handle_update(message("http://xhslink.com/o/x", user=1))

    assert "downloader sidecar" in telegram.texts
    assert state.failures() == []


@pytest.mark.asyncio
async def test_the_same_share_failing_twice_is_one_entry_with_two_tries(tmp_path):
    downloader = FakeDownloader(error=XhsError("network", "downloader unreachable"))
    bot, _telegram, state = channel_bot(tmp_path, downloader=downloader)
    state.allow_group(WATCHED, "Some Group", 1)

    await bot.handle_update(group_share("http://xhslink.com/o/x", message_id=77))
    await bot.handle_update(group_share("http://xhslink.com/o/x", message_id=77))

    entries = state.failures()
    assert len(entries) == 1
    assert entries[0]["tries"] == 2


@pytest.mark.asyncio
async def test_retry_replays_through_the_live_path_and_replies_to_the_original_share(tmp_path):
    """The whole point of keeping the message id: the catch-up announcement
    lands as a reply to the message that carried the link, indistinguishable
    from a submission that worked the first time."""
    downloader = FakeDownloader(NOTE, error=XhsError("network", "downloader unreachable"))
    bot, _telegram, state = channel_bot(tmp_path, downloader=downloader)
    state.allow_group(WATCHED, "Some Group", 1)
    recording = ReplyRecorder()
    bot.tg = recording

    await bot.handle_update(group_share("http://xhslink.com/o/x", message_id=77))
    downloader.error = None  # the outage is over
    await bot.handle_update(message("/retry", user=1))

    assert len(bot.sender.sends) == 1  # the album went to the channel
    assert state.published("650a")["message_id"] == 1
    announce = [t for c, t in recording.sent if c == WATCHED]
    assert len(announce) == 1
    assert "https://t.me/mychannel/1" in announce[0]
    assert (WATCHED, 77) in recording.replies  # anchored to the original share
    assert state.failures() == []  # resolved, so no retry is owed
    assert "Retry done: 1 published" in recording.texts


@pytest.mark.asyncio
async def test_a_replayed_link_already_published_points_both_shares_at_the_post(tmp_path):
    """Two messages shared the same link and both failed. The replay
    publishes once and answers each share where it stands."""
    downloader = FakeDownloader(NOTE, error=XhsError("network", "downloader unreachable"))
    bot, _telegram, state = channel_bot(tmp_path, downloader=downloader)
    state.allow_group(WATCHED, "Some Group", 1)
    recording = ReplyRecorder()
    bot.tg = recording

    await bot.handle_update(group_share("http://xhslink.com/o/x", message_id=77, user=55))
    await bot.handle_update(group_share("http://xhslink.com/o/x", message_id=78, user=56))
    downloader.error = None
    await bot.handle_update(message("/retry", user=1))

    assert len(bot.sender.sends) == 1  # posted once, not twice
    announced = [text for chat, text in recording.sent if chat == WATCHED]
    assert "see the post" in announced[0]
    assert "Already on the channel" in announced[1]
    assert (WATCHED, 77) in recording.replies
    assert (WATCHED, 78) in recording.replies
    assert state.failures() == []


@pytest.mark.asyncio
async def test_retry_keeps_what_fails_again_and_counts_the_attempt(tmp_path):
    downloader = PickyDownloader(NOTE, bad_links={"http://xhslink.com/o/bad", "http://xhslink.com/o/good"})
    bot, _telegram, state = channel_bot(tmp_path, downloader=downloader)
    state.allow_group(WATCHED, "Some Group", 1)

    await bot.handle_update(group_share("http://xhslink.com/o/bad", message_id=77))
    await bot.handle_update(group_share("http://xhslink.com/o/good", message_id=78))
    downloader.bad_links.discard("http://xhslink.com/o/good")  # the outage half-recovers
    await bot.handle_update(message("/retry", user=1))

    remaining = state.failures()
    assert len(remaining) == 1
    assert remaining[0]["link"] == "http://xhslink.com/o/bad"
    assert remaining[0]["tries"] == 2
    assert "1 published" in bot.tg.texts
    assert "1 failed again" in bot.tg.texts


@pytest.mark.asyncio
async def test_retry_takes_only_the_n_oldest(tmp_path):
    downloader = FakeDownloader(NOTE, error=XhsError("network", "downloader unreachable"))
    bot, _telegram, state = channel_bot(tmp_path, downloader=downloader)
    state.allow_group(WATCHED, "Some Group", 1)

    await bot.handle_update(group_share("http://xhslink.com/o/first", message_id=77))
    await bot.handle_update(group_share("http://xhslink.com/o/second", message_id=78))
    downloader.error = None
    await bot.handle_update(message("/retry 1", user=1))

    remaining = state.failures()
    assert len(remaining) == 1
    assert remaining[0]["link"] == "http://xhslink.com/o/second"


@pytest.mark.asyncio
async def test_retry_on_an_empty_queue_says_so(tmp_path):
    bot, telegram, _state = channel_bot(tmp_path)
    await bot.handle_update(message("/retry", user=1))
    assert "Nothing to retry" in telegram.texts


@pytest.mark.asyncio
async def test_retry_is_owner_only(tmp_path):
    bot, telegram, state = channel_bot(tmp_path)
    state.allow(9)
    await bot.handle_update(message("/retry", user=9))
    assert "Owner only" in telegram.texts


# ---- when nothing actually gets sent ---------------------------------

class SkippingSender(FakeSender):
    """Everything was too large or unreachable: nothing left to post."""

    async def send(
        self, chat_id, items, caption, *, reply_to=None, part_from=1, part_total=None,
        followup_captions=None,
    ):
        self.sends.append((chat_id, list(items), caption, reply_to, part_from, list(followup_captions or [])))
        return SendReport(sent=0, skipped=["item 1 too large (88 MB)"], first_message_id=None)


@pytest.mark.asyncio
async def test_an_undeliverable_note_is_not_announced_as_published(tmp_path):
    """Observed live: an 88 MB video was skipped and the group was told
    "Published" with no link, for a post that did not exist."""
    bot, telegram, state = channel_bot(tmp_path)
    bot.sender = SkippingSender()
    state.allow_group(WATCHED, "Some Group", 1)

    await bot.handle_update(group_message("http://xhslink.com/o/x"))

    assert all("Published" not in text for _chat, text in telegram.sent), telegram.sent
    assert state.published("650a") is None  # nothing to point at, nothing remembered


@pytest.mark.asyncio
async def test_a_dm_submitter_is_told_why_nothing_arrived(tmp_path):
    bot, telegram, _ = channel_bot(tmp_path)
    bot.sender = SkippingSender()

    await bot.handle_update(message("http://xhslink.com/o/x"))

    assert "couldn't send any of that note's media" in telegram.texts
    assert "too large (88 MB)" in telegram.texts


@pytest.mark.asyncio
async def test_video_renditions_reach_the_sender(tmp_path):
    """The page fetch happens after the album is first assembled, so the album
    has to be rebuilt — otherwise the renditions are found and then ignored."""
    video = Note(
        note_id="650b",
        kind="video",
        title="V",
        author="Someone",
        url="https://www.xiaohongshu.com/explore/650b",
        video="https://cdn/original.mp4",
    )

    class FindsRenditions(FakeDownloader):
        async def enrich(self, note, limit=5):
            note.video_variants = [
                ("https://cdn/original.mp4", 92_689_815),
                ("https://cdn/h265.mp4", 37_938_283),
            ]
            return []

    bot, _telegram, _state = make_bot(tmp_path, downloader=FindsRenditions(video), owner=1)
    await bot.handle_update(message("http://xhslink.com/o/x"))

    sent_items = bot.sender.sends[0][1]
    assert sent_items[0].alternatives == (("https://cdn/h265.mp4", 37_938_283),)


@pytest.mark.asyncio
async def test_a_profile_link_gets_a_useful_answer(tmp_path):
    downloader = FakeDownloader(error=XhsError("profile", "that link points at a profile"))
    bot, telegram, _ = make_bot(tmp_path, downloader=downloader, owner=1)

    await bot.handle_update(message("https://xhslink.cn/m/58soZQrmwkW"))

    assert "profile, not a note" in telegram.texts
    assert "couldn't read a note link" not in telegram.texts


@pytest.mark.asyncio
async def test_a_profile_link_in_a_group_is_still_silent(tmp_path):
    downloader = FakeDownloader(error=XhsError("profile", "that link points at a profile"))
    bot, telegram, state = channel_bot(tmp_path, downloader=downloader)
    state.allow_group(WATCHED, "Some Group", 1)

    await bot.handle_update(group_message("https://xhslink.cn/m/58soZQrmwkW"))

    assert all(chat != WATCHED for chat, _text in telegram.sent), telegram.sent


@pytest.mark.asyncio
async def test_r_rednote_short_link_publishes_from_watched_group(tmp_path):
    downloader = FakeDownloader(note=NOTE)
    bot, telegram, state = channel_bot(tmp_path, downloader=downloader)
    state.allow_group(WATCHED, "Some Group", 1)

    await bot.handle_update(group_message("看看这个 https://r.rednote.com/o/AbC123，"))

    assert downloader.calls == [("https://r.rednote.com/o/AbC123", None)]
    assert len(bot.sender.sends) == 1
    assert any(chat == WATCHED and "https://t.me/mychannel/" in text for chat, text in telegram.sent)


@pytest.mark.asyncio
async def test_unparseable_r_rednote_in_watched_group_stays_silent(tmp_path):
    downloader = FakeDownloader(note=NOTE)
    bot, telegram, state = channel_bot(tmp_path, downloader=downloader)
    state.allow_group(WATCHED, "Some Group", 1)

    await bot.handle_update(group_message("check https://r.rednote.com/"))

    assert downloader.calls == []
    assert telegram.sent == []
