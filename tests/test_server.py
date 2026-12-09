import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

from telethon.tl.types import (
    Chat, DialogFilter, DialogFilterDefault, Document, DocumentAttributeFilename, InputPeerChat, Message, MessageMediaDocument,
    DraftMessage, PeerUser, TextWithEntities, UpdateShortSentMessage, User,
)
from telethon.utils import get_peer_id

import tgc.server as server

USER = User(id=1, first_name="Иван")


def doc(i, size):
    media = MessageMediaDocument(document=Document(i, 0, b"", None, "application/pdf", size, 2,
                                                   [DocumentAttributeFilename(f"{i}.pdf")]))
    return Message(i, PeerUser(1), None, "", media=media)


def test_fetch_media_refuses_over_50_mb(tmp_path, monkeypatch):
    """fetch_media needs no confirmation, so it must never download a big file: that is fetch_large_file, behind ask."""
    downloads = []

    class Client:
        async def get_messages(self, entity, ids):
            return [doc(1, 60_000_000), doc(2, 1000)]

        async def download_media(self, msg, file):
            downloads.append(msg.id)
            return file

    @asynccontextmanager
    async def telegram():
        yield Client()

    async def resolve(client, chat):
        return USER

    monkeypatch.setattr(server, "telegram", telegram)
    monkeypatch.setattr(server, "resolve", resolve)
    monkeypatch.setattr(server, "ARCHIVE", tmp_path)
    out = asyncio.run(server.fetch_media("Иван", [1, 2]))
    assert downloads == [2]
    assert "#1: 60.0 МБ, больше 50 МБ, не скачан" in out
    assert f"#2: {tmp_path / 'Иван__1' / 'media' / '2_2.pdf'}" in out  # the original name is kept


def fake_telegram(monkeypatch, client):
    @asynccontextmanager
    async def telegram():
        yield client

    async def resolve(client, chat):
        return USER

    monkeypatch.setattr(server, "telegram", telegram)
    monkeypatch.setattr(server, "resolve", resolve)


def test_forward_reports_skipped_instead_of_failing(monkeypatch):
    """Telethon returns None for a message it could not forward; the others are already sent, so no error and no retry."""
    class Client:
        async def forward_messages(self, dst, ids, from_peer):
            return [Message(10, PeerUser(1), None, ""), None]

    fake_telegram(monkeypatch, Client())
    out = asyncio.run(server.forward_messages("Иван", [1, 2], "me"))
    assert "#10" in out and "Не пересланы" in out and "#2" in out


def test_folder_by_rules_without_explicit_chats(monkeypatch):
    """A folder like «all groups» lists no chats explicitly; membership comes from its flags minus exclude_peers."""
    group, other, bot = Chat(5, "Группа", None, 0, 0, 0), Chat(6, "Другая", None, 0, 0, 0), User(id=7, first_name="Бот", bot=True)
    filt = DialogFilter(1, TextWithEntities("Groups", []), pinned_peers=[], include_peers=[],
                        exclude_peers=[InputPeerChat(6)], groups=True)

    class Client:
        async def __call__(self, request):
            return SimpleNamespace(filters=[DialogFilterDefault(), filt])

        async def get_peer_id(self, peer):
            return get_peer_id(peer)

        async def get_dialogs(self, limit):
            assert limit is None  # a folder looks through every chat, not the 50 most recent
            return [SimpleNamespace(entity=e, unread_count=0) for e in (group, other, bot, USER)]

    fake_telegram(monkeypatch, Client())
    out = asyncio.run(server.list_dialogs(folder="grou"))
    assert "Группа" in out and "Другая" not in out and "Бот" not in out and "Иван" not in out
    assert "не найдена" in asyncio.run(server.list_dialogs(folder="нет такой"))


def test_add_to_chats_goes_on_after_errors_and_stops_on_flood(monkeypatch):
    """One chat's refusal must not stop the rest; a privacy refusal comes as missing_invitees, not an error;
    a basic group gets the last 100 messages; a broadcast channel is skipped; any flood wait stops at once."""
    from telethon.errors import ChatAdminRequiredError, FloodWaitError
    from telethon.tl.functions.messages import AddChatUserRequest
    from telethon.tl.types import Channel, ChatPhotoEmpty, MissingInvitee
    from telethon.tl.types.messages import InvitedUsers

    chats = {n: Channel(i, n, ChatPhotoEmpty(), None, megagroup=True) for i, n in enumerate("ABCDEF", 10)}
    chats["G"] = Chat(20, "G", None, 0, 0, 0)
    chats["K"] = Channel(21, "K", ChatPhotoEmpty(), None, broadcast=True)
    missing = {"C": [MissingInvitee(1)], "D": [MissingInvitee(1, premium_would_allow_invite=True)]}
    calls = []

    class Client:
        flood_sleep_threshold = 30

        async def __call__(self, req):
            if isinstance(req, AddChatUserRequest):
                calls.append(("G", req.fwd_limit))
                return InvitedUsers(updates=None, missing_invitees=[])
            title = req.channel.title
            calls.append(title)
            if title == "B":
                raise ChatAdminRequiredError(req)
            if title == "E":
                raise FloodWaitError(req, capture=120)
            return InvitedUsers(updates=None, missing_invitees=missing.get(title, []))

    client = Client()

    async def resolve(client, chat):
        return USER if chat == "Иван" else chats[chat]

    fake_telegram(monkeypatch, client)
    monkeypatch.setattr(server, "resolve", resolve)
    monkeypatch.setattr(server, "PAUSE_S", 0)
    out = asyncio.run(server.add_to_chats("Иван", list("GKABCDEF")))
    assert client.flood_sleep_threshold == 0  # else Telethon sleeps through a short wait and goes on
    assert calls == [("G", 100), "A", "B", "C", "D", "E"]
    assert "«G»: добавлен" in out and "«K»: не группа" in out and "«A»: добавлен" in out
    assert "«B»: не добавлен: нет права" in out and "«C»: он запретил себя добавлять" in out and "«D»: его настройки пускают" in out
    assert "120 с" in out and "Не обработаны: E, F" in out


def test_add_to_chats_refuses_a_bot_before_any_invite(monkeypatch):
    import pytest
    from mcp.server.mcpserver.exceptions import ToolError

    class Client:
        async def __call__(self, req):
            raise AssertionError("no request may be sent for a bot")

    fake_telegram(monkeypatch, Client())
    monkeypatch.setattr(server, "resolve", lambda client, chat: _ret(User(id=7, first_name="Бот", bot=True)))
    with pytest.raises(ToolError, match="не человек"):
        asyncio.run(server.add_to_chats("@bot", ["A"]))


async def _ret(value):
    return value


def test_send_message_rich_sends_markdown_to_server(monkeypatch):
    """rich=True leaves the markdown unparsed: the server builds tables and headings from it."""
    sent = []

    class Client:
        async def get_input_entity(self, entity):
            return InputPeerChat(5)

        async def __call__(self, request):
            sent.append(request)
            return UpdateShortSentMessage(out=True, id=10, pts=0, pts_count=0, date=None)  # the short reply Telethon's helper can't parse

    fake_telegram(monkeypatch, Client())
    out = asyncio.run(server.send_message("Иван", "| a | b |\n|---|---|\n| 1 | 2 |", reply_to=7, rich=True))
    req = sent[0]
    assert req.message == "" and req.rich_message.markdown.startswith("| a | b |") and req.reply_to.reply_to_msg_id == 7
    assert "#10" in out


def draft_client(draft, saved):
    class Client:
        async def get_input_entity(self, entity):
            return InputPeerChat(5)

        async def _parse_message_text(self, text, mode):
            return text, []

        async def __call__(self, request):
            if type(request).__name__ == "GetPeerDialogsRequest":
                return SimpleNamespace(dialogs=[SimpleNamespace(draft=draft)])
            saved.append(request)
            return True
    return Client()


def test_save_draft_keeps_the_users_own_draft(monkeypatch):
    """A draft the user typed by hand is never replaced silently; with overwrite=True it is."""
    saved = []
    fake_telegram(monkeypatch, draft_client(DraftMessage("мой текст", None), saved))
    try:
        asyncio.run(server.save_draft("Иван", "новый"))
        raise AssertionError("must refuse")
    except server.ToolError as e:
        assert "мой текст" in str(e)
    assert saved == []
    asyncio.run(server.save_draft("Иван", "новый", reply_to=7, overwrite=True))
    assert saved[0].message == "новый" and saved[0].reply_to.reply_to_msg_id == 7


def test_save_draft_in_topic_checks_that_topics_draft(monkeypatch):
    """A forum topic has its own draft: the guard reads it, and the draft goes to that topic."""
    saved = []
    client = draft_client(None, saved)
    calls = []
    plain_call = type(client).__call__

    async def call(self, request):
        calls.append(type(request).__name__)
        if type(request).__name__ == "GetForumTopicsByIDRequest":
            return SimpleNamespace(topics=[SimpleNamespace(draft=DraftMessage("в топике", None))])
        return await plain_call(self, request)

    type(client).__call__ = call
    fake_telegram(monkeypatch, client)

    async def resolve_topic(client, entity, topic):
        return 42, "Релизы"

    monkeypatch.setattr(server, "resolve_topic", resolve_topic)
    try:
        asyncio.run(server.save_draft("Иван", "новый", topic="Релизы"))
        raise AssertionError("must refuse")
    except server.ToolError as e:
        assert "в топике" in str(e)
    asyncio.run(server.save_draft("Иван", "новый", topic="Релизы", overwrite=True))
    assert saved[0].reply_to.top_msg_id == 42 and saved[0].reply_to.reply_to_msg_id == 42
    assert "GetPeerDialogsRequest" not in calls
