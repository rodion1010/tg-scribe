import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

from telethon.tl.types import (
    Chat, DialogFilter, DialogFilterDefault, Document, DocumentAttributeFilename, InputPeerChat, Message, MessageMediaDocument,
    PeerUser, TextWithEntities, User,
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


def test_add_to_chats_links_where_possible_adds_elsewhere_stops_on_flood(monkeypatch):
    """A link where the user may make one, a direct add elsewhere; one refusal does not stop the rest;
    a flood limit stops at once; the links made so far still reach the person."""
    from telethon.errors import ChatAdminRequiredError, FloodWaitError
    from telethon.tl.functions.messages import ExportChatInviteRequest
    from telethon.tl.types import Channel, ChatInviteExported, ChatPhotoEmpty
    from telethon.tl.types.messages import InvitedUsers

    chans = {n: Channel(i, n, ChatPhotoEmpty(), None, megagroup=True) for i, n in enumerate("ABCDE", 10)}
    calls, sent = [], []

    class Client:
        async def __call__(self, req):
            title = req.peer.title if isinstance(req, ExportChatInviteRequest) else req.channel.title
            calls.append(("link" if isinstance(req, ExportChatInviteRequest) else "add", title))
            if isinstance(req, ExportChatInviteRequest):
                if title == "A":
                    return ChatInviteExported("https://t.me/+a", 1, None, usage_limit=1)
                raise ChatAdminRequiredError(req)
            if title == "B":
                raise ChatAdminRequiredError(req)
            if title == "D":
                raise FloodWaitError(req, capture=120)
            return InvitedUsers(updates=None, missing_invitees=[])

        async def send_message(self, who, text, link_preview):
            sent.append((who, text))

    fake_telegram(monkeypatch, Client())
    monkeypatch.setattr(server, "resolve", lambda client, chat: _ret(USER if chat == "Иван" else chans[chat]))
    monkeypatch.setattr(server, "PAUSE_S", 0)
    out = asyncio.run(server.add_to_chats("Иван", list("ABCDE")))
    assert ("link", "E") not in calls and ("add", "A") not in calls
    assert "«A»: ссылка" in out and "«B»: не добавлен: нет права" in out and "«C»: добавлен" in out
    assert "120 с" in out and "Не обработаны: D, E" in out
    assert sent == [(USER, "Приглашения в чаты:\nA — https://t.me/+a")]


async def _ret(value):
    return value


def test_chunks_respect_message_limit():
    parts = server.chunks(["x" * 3000, "y" * 3000, "z"], limit=4096)
    assert parts == ["x" * 3000, "y" * 3000 + "\nz"]
