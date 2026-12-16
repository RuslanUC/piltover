from contextlib import AsyncExitStack
from io import BytesIO
from typing import cast

import pytest
from PIL import Image
from pyrogram.errors import PeerIdInvalid, ChatAdminRequired, Forbidden, UsersTooMuch, RPCError
from pyrogram.raw.functions.messages import EditChatAdmin, GetDialogs, MigrateChat
from pyrogram.raw.functions.updates import GetDifference
from pyrogram.raw.types import UpdateUserName, UpdateNewMessage, MessageService, MessageActionChatMigrateTo, \
    UpdateNewChannelMessage, InputPrivacyKeyChatInvite, InputPrivacyValueAllowUsers, InputPrivacyValueAllowAll, \
    UpdateChatDefaultBannedRights, ChatBannedRights as RawChatBannedRights
from pyrogram.raw.types.messages import Dialogs
from pyrogram.raw.types.updates import Difference
from pyrogram.types import ChatPermissions
from pyrogram.utils import get_channel_id

from piltover.config import APP_CONFIG
from piltover.tl import InputPeerEmpty
from tests.client import TestClient
from tests.conftest import ClientFactory
from tests.utils import color_is_near

PHOTO_COLOR = (0x00, 0xff, 0x00)


@pytest.mark.asyncio
async def test_change_chat_title() -> None:
    async with TestClient(phone_number="123456789") as client:
        group = await client.create_group("idk", [])
        assert group.title == "idk"

        await client.set_chat_title(group.id, "test 123")
        group = await client.get_chat(group.id)
        assert group.title == "test 123"


@pytest.mark.asyncio
async def test_change_chat_description() -> None:
    async with TestClient(phone_number="123456789") as client:
        group = await client.create_group("idk", [])
        assert group.description is None

        await client.set_chat_description(group.id, "test description")
        group = await client.get_chat(group.id)
        assert group.description == "test description"


@pytest.mark.asyncio
async def test_change_chat_photo() -> None:
    async with TestClient(phone_number="123456789") as client:
        group = await client.create_group("idk", [])
        assert group.photo is None

        photo = Image.new(mode="RGB", size=(256, 256), color=PHOTO_COLOR)
        photo_file = BytesIO()
        setattr(photo_file, "name", "photo.png")
        photo.save(photo_file, format="PNG")

        await client.set_chat_photo(group.id, photo=photo_file)
        group = await client.get_chat(group.id)
        assert group.photo is not None

        downloaded_photo_file = await client.download_media(group.photo.big_file_id, in_memory=True)
        downloaded_photo_file.seek(0)
        downloaded_photo = Image.open(downloaded_photo_file)
        assert color_is_near(PHOTO_COLOR, cast(tuple[int, int, int], downloaded_photo.getpixel((0, 0))))


@pytest.mark.asyncio
async def test_create_group_chat_with_another_user() -> None:
    async with TestClient(phone_number="123456789") as client1, TestClient(phone_number="1234567890") as client2:
        await client1.set_username("test1_username")
        await client2.set_username("test2_username")

        await client2.set_privacy(
            InputPrivacyKeyChatInvite(),
            InputPrivacyValueAllowUsers(users=[await client2.resolve_peer("test1_username")]),
        )

        user1 = await client2.get_users("test1_username")
        user2 = await client1.get_users("test2_username")

        assert len([dialog async for dialog in client1.get_dialogs()]) == 0
        assert len([dialog async for dialog in client2.get_dialogs()]) == 0

        group = await client1.create_group("idk 1", [])
        assert len([dialog async for dialog in client1.get_dialogs()]) == 1
        assert len([dialog async for dialog in client2.get_dialogs()]) == 0

        group2 = await client1.create_group("idk 2", [user2.id])
        assert len([dialog async for dialog in client1.get_dialogs()]) == 2
        assert len([dialog async for dialog in client2.get_dialogs()]) == 1


@pytest.mark.asyncio
async def test_add_delete_user_in_group_chat() -> None:
    async with TestClient(phone_number="123456789") as client1, TestClient(phone_number="1234567890") as client2:
        await client1.set_username("test1_username")
        await client2.set_username("test2_username")

        await client2.set_privacy(
            InputPrivacyKeyChatInvite(),
            InputPrivacyValueAllowUsers(users=[await client2.resolve_peer("test1_username")]),
        )

        user1 = await client2.get_users("test1_username")
        user2 = await client1.get_users("test2_username")

        assert len([dialog async for dialog in client1.get_dialogs()]) == 0
        assert len([dialog async for dialog in client2.get_dialogs()]) == 0

        group = await client1.create_group("idk 1", [])
        assert len([dialog async for dialog in client1.get_dialogs()]) == 1
        assert len([dialog async for dialog in client2.get_dialogs()]) == 0
        assert await client1.get_chat_members_count(group.id) == 1
        with pytest.raises(PeerIdInvalid):
            await client2.send_message(group.id, "test1")

        await client1.add_chat_members(group.id, [user2.id])
        assert len([dialog async for dialog in client1.get_dialogs()]) == 1
        assert len([dialog async for dialog in client2.get_dialogs()]) == 1
        assert await client1.get_chat_members_count(group.id) == 2
        await client2.send_message(group.id, "test2")

        await client1.ban_chat_member(group.id, user2.id)
        assert len([dialog async for dialog in client1.get_dialogs()]) == 1
        assert len([dialog async for dialog in client2.get_dialogs()]) == 1
        assert await client1.get_chat_members_count(group.id) == 1
        with pytest.raises(Forbidden):
            await client2.send_message(group.id, "test3")


@pytest.mark.asyncio
async def test_promote_user_to_admin() -> None:
    async with TestClient(phone_number="123456789") as client1, TestClient(phone_number="1234567890") as client2:
        await client1.set_username("test1_username")
        await client2.set_username("test2_username")

        await client2.set_privacy(
            InputPrivacyKeyChatInvite(),
            InputPrivacyValueAllowUsers(users=[await client2.resolve_peer("test1_username")]),
        )

        user1 = await client2.get_users("test1_username")
        user2 = await client1.get_users("test2_username")

        group = await client1.create_group("idk", [user2.id])
        with pytest.raises(ChatAdminRequired):
            await client2.set_chat_title(group.id, "test 123")

        assert await client1.invoke(EditChatAdmin(
            chat_id=abs(group.id),
            user_id=await client1.resolve_peer(user2.id),
            is_admin=True,
        ))

        assert await client2.set_chat_title(group.id, "test 123")

        assert await client1.invoke(EditChatAdmin(
            chat_id=abs(group.id),
            user_id=await client1.resolve_peer(user2.id),
            is_admin=False,
        ))

        with pytest.raises(ChatAdminRequired):
            await client2.set_chat_title(group.id, "test 123")


@pytest.mark.asyncio
async def test_archive_unarchive_dialog() -> None:
    async with TestClient(phone_number="123456789") as client:
        group = await client.create_group("idk", [])
        assert group.photo is None

        dialogs: Dialogs = await client.invoke(
            GetDialogs(offset_date=0, offset_id=0, offset_peer=InputPeerEmpty(), limit=10, hash=0, folder_id=0),
        )
        assert len(dialogs.dialogs) == 1
        dialogs: Dialogs = await client.invoke(
            GetDialogs(offset_date=0, offset_id=0, offset_peer=InputPeerEmpty(), limit=10, hash=0, folder_id=1),
        )
        assert len(dialogs.dialogs) == 0

        await group.archive()

        dialogs: Dialogs = await client.invoke(
            GetDialogs(offset_date=0, offset_id=0, offset_peer=InputPeerEmpty(), limit=10, hash=0, folder_id=0),
        )
        assert len(dialogs.dialogs) == 0
        dialogs: Dialogs = await client.invoke(
            GetDialogs(offset_date=0, offset_id=0, offset_peer=InputPeerEmpty(), limit=10, hash=0, folder_id=1),
        )
        assert len(dialogs.dialogs) == 1

        await group.unarchive()

        dialogs: Dialogs = await client.invoke(
            GetDialogs(offset_date=0, offset_id=0, offset_peer=InputPeerEmpty(), limit=10, hash=0, folder_id=0),
        )
        assert len(dialogs.dialogs) == 1
        dialogs: Dialogs = await client.invoke(
            GetDialogs(offset_date=0, offset_id=0, offset_peer=InputPeerEmpty(), limit=10, hash=0, folder_id=1),
        )
        assert len(dialogs.dialogs) == 0


@pytest.mark.asyncio
async def test_migrate_basic_chat_to_supergroup(exit_stack: AsyncExitStack) -> None:
    client1: TestClient = await exit_stack.enter_async_context(TestClient(phone_number="123456789"))
    client2: TestClient = await exit_stack.enter_async_context(TestClient(phone_number="123456780"))

    await client1.set_username("test1_username")
    await client1.expect_update(UpdateUserName)
    await client2.set_username("test2_username")
    await client2.expect_update(UpdateUserName)

    await client2.set_privacy(
        InputPrivacyKeyChatInvite(),
        InputPrivacyValueAllowUsers(users=[await client2.resolve_peer("test1_username")]),
    )

    async with client1.expect_updates_m(UpdateNewMessage), client2.expect_updates_m(UpdateNewMessage):
        group = await client1.create_group("idk basic group", ["test2_username"])
    assert group

    async with client1.expect_updates_m(UpdateNewMessage), client2.expect_updates_m(UpdateNewMessage):
        assert await client1.send_message(group.id, "test message 1")
    async with client1.expect_updates_m(UpdateNewMessage), client2.expect_updates_m(UpdateNewMessage):
        assert await client2.send_message(group.id, "test message 2")

    assert await client1.invoke(MigrateChat(chat_id=-group.id))
    upd1 = await client1.expect_update(UpdateNewMessage)
    upd2 = await client2.expect_update(UpdateNewMessage)
    assert isinstance(upd1.message, MessageService)
    assert isinstance(upd2.message, MessageService)
    assert isinstance(upd1.message.action, MessageActionChatMigrateTo)
    channel_id = upd1.message.action.channel_id

    channel1 = await client1.get_chat(get_channel_id(channel_id))
    channel2 = await client2.get_chat(get_channel_id(channel_id))
    assert channel1
    assert channel2

    with pytest.raises(PeerIdInvalid):
        await client1.send_message(group.id, "test message 3")
    with pytest.raises(PeerIdInvalid):
        await client2.send_message(group.id, "test message 4")

    async with client1.expect_updates_m(UpdateNewChannelMessage), client2.expect_updates_m(UpdateNewChannelMessage):
        assert await client1.send_message(channel1.id, "test message 5")
    async with client1.expect_updates_m(UpdateNewChannelMessage), client2.expect_updates_m(UpdateNewChannelMessage):
        assert await client2.send_message(channel1.id, "test message 6")

    dialogs1 = [dialog async for dialog in client1.get_dialogs()]
    dialogs2 = [dialog async for dialog in client2.get_dialogs()]

    assert len(dialogs1) == 1
    assert len(dialogs2) == 1


@pytest.mark.asyncio
async def test_get_common_chats(exit_stack: AsyncExitStack) -> None:
    client1: TestClient = await exit_stack.enter_async_context(TestClient(phone_number="123456789"))
    client2: TestClient = await exit_stack.enter_async_context(TestClient(phone_number="123456780"))

    await client1.set_username("test1_username")
    await client2.set_username("test2_username")

    await client1.set_privacy(
        InputPrivacyKeyChatInvite(),
        InputPrivacyValueAllowUsers(users=[await client1.resolve_peer("test2_username")]),
    )
    await client2.set_privacy(
        InputPrivacyKeyChatInvite(),
        InputPrivacyValueAllowUsers(users=[await client2.resolve_peer("test1_username")]),
    )

    common_chats = await client1.get_common_chats("test2_username")
    assert len(common_chats) == 0

    group1 = await client1.create_group("idk 1", ["test2_username"])

    common_chats = await client1.get_common_chats("test2_username")
    assert len(common_chats) == 1
    assert common_chats[0].id == group1.id
    common_chats = await client2.get_common_chats("test1_username")
    assert len(common_chats) == 1
    assert common_chats[0].id == group1.id


@pytest.mark.asyncio
async def test_promote_user_to_admin_exceed_admin_limit_fail(client_with_auth: ClientFactory) -> None:
    APP_CONFIG.basic_group_admin_limit = 1

    client1 = await client_with_auth(run=True)
    client2 = await client_with_auth(run=True)

    user2 = await client1.resolve_user(client2)
    user1 = await client2.resolve_user(client1)

    await client2.set_privacy(
        InputPrivacyKeyChatInvite(),
        InputPrivacyValueAllowUsers(users=[await client2.resolve_peer(user1.id)]),
    )

    group = await client1.create_group("idk", [user2.id])

    with pytest.raises(UsersTooMuch):
        await client1.invoke(EditChatAdmin(
            chat_id=abs(group.id),
            user_id=await client1.resolve_peer(user2.id),
            is_admin=True,
        ))


@pytest.mark.asyncio
async def test_demote_user_to_admin_exceed_admin_limit_success(client_with_auth: ClientFactory) -> None:
    APP_CONFIG.basic_group_admin_limit = 2

    client1 = await client_with_auth(run=True)
    client2 = await client_with_auth(run=True)

    user2 = await client1.resolve_user(client2)
    user1 = await client2.resolve_user(client1)

    await client2.set_privacy(
        InputPrivacyKeyChatInvite(),
        InputPrivacyValueAllowUsers(users=[await client2.resolve_peer(user1.id)]),
    )

    group = await client1.create_group("idk", [user2.id])

    assert await client1.invoke(EditChatAdmin(
        chat_id=abs(group.id),
        user_id=await client1.resolve_peer(user2.id),
        is_admin=True,
    ))

    APP_CONFIG.basic_group_admin_limit = 1

    assert await client1.invoke(EditChatAdmin(
        chat_id=abs(group.id),
        user_id=await client1.resolve_peer(user2.id),
        is_admin=False,
    ))


@pytest.mark.asyncio
async def test_delete_creator_in_group_chat(client_with_auth: ClientFactory) -> None:
    client1 = await client_with_auth(run=True)
    client2 = await client_with_auth(run=True)

    user1 = await client2.resolve_user(client1)
    user2 = await client1.resolve_user(client2)

    await client2.set_privacy(InputPrivacyKeyChatInvite(), InputPrivacyValueAllowAll())

    group = await client1.create_group("idk", [user2.id])
    await client1.invoke(EditChatAdmin(
        chat_id=abs(group.id),
        user_id=await client1.resolve_peer(user2.id),
        is_admin=True,
    ))

    with pytest.raises(RPCError):
        await client2.ban_chat_member(group.id, user1.id)


@pytest.mark.asyncio
async def test_set_new_chat_creator_when_creator_left(client_with_auth: ClientFactory) -> None:
    client1 = await client_with_auth(run=True)
    client2 = await client_with_auth(run=True)

    user1 = await client2.resolve_user(client1)
    user2 = await client1.resolve_user(client2)

    await client2.set_privacy(InputPrivacyKeyChatInvite(), InputPrivacyValueAllowAll())

    group = await client1.create_group("idk", [user2.id])
    await client1.ban_chat_member(group.id, user1.id)

    group2 = await client2.get_chat(group.id)
    assert group2.is_creator


@pytest.mark.asyncio
async def test_edit_chat_default_banned_rights_in_difference(client_with_auth: ClientFactory) -> None:
    client: TestClient = await client_with_auth(run=True)
    group = await client.create_group("idk", [])

    difference = await client.invoke(GetDifference(pts=0, date=0, qts=0))
    assert isinstance(difference, Difference)
    state_pts = difference.state.pts
    assert not any(isinstance(update, UpdateChatDefaultBannedRights) for update in difference.other_updates)

    async with client.expect_updates_m(UpdateChatDefaultBannedRights):
        await client.set_chat_permissions(group.id, ChatPermissions(can_send_messages=False))

    difference = await client.invoke(GetDifference(pts=state_pts, date=0, qts=0))
    assert isinstance(difference, Difference)
    banned_rights_updates = [
        update for update in difference.other_updates if isinstance(update, UpdateChatDefaultBannedRights)
    ]
    assert len(banned_rights_updates) == 1
    update = banned_rights_updates[0]
    assert update.peer.chat_id == abs(group.id)
    assert update.default_banned_rights.write() == RawChatBannedRights(
        until_date=0,
        send_messages=True,
        send_media=True,
        send_stickers=True,
        send_gifs=True,
        send_games=True,
        send_inline=True,
        embed_links=True,
        send_polls=True,
        change_info=True,
        invite_users=True,
        pin_messages=True,
    ).write()
    assert difference.state.pts > state_pts
