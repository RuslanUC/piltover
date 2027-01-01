from contextlib import AsyncExitStack
from datetime import datetime, UTC, timedelta
from io import BytesIO
from os import urandom
from typing import cast
from unittest.mock import patch

import pytest
from PIL import Image
from faker import Faker
from pyrogram.errors import UsernameOccupied, PasswordMissing, PasswordHashInvalid, \
    ChatAdminRequired, UserIdInvalid, PeerIdInvalid, ChannelPrivate, Forbidden, InviteHashExpired, UsernameNotModified, \
    ChatTitleEmpty, ChatAboutTooLong, RightForbidden, UsersTooMuch, NotAcceptable
from pyrogram.raw.functions.account import GetPassword
from pyrogram.raw.functions.channels import EditCreator, DeleteHistory, CheckUsername
from pyrogram.raw.functions.messages import SendMessage, ForwardMessages
from pyrogram.raw.functions.updates import GetChannelDifference
from pyrogram.raw.types import UpdateChannel, UpdateUserName, UpdateNewChannelMessage, InputUser, \
    InputPrivacyKeyChatInvite, InputPrivacyValueAllowUsers, InputPeerChannel, ChannelMessagesFilterEmpty, \
    MessageService, Updates, UpdateMessageID
from pyrogram.raw.types.updates import ChannelDifference, ChannelDifferenceEmpty
from pyrogram.types import ChatMember, ChatPrivileges
from pyrogram.utils import compute_password_check

from piltover.config import APP_CONFIG
from piltover.db.models import User, Channel, ChatParticipant
from piltover.tl import InputCheckPasswordEmpty, ChannelAdminLogEventActionChangeTitle
from tests.client import TestClient
from tests.types import ClientFactory, ChannelWithClientsFactory
from tests.utils import color_is_near

PHOTO_COLOR = (0x00, 0xff, 0x80)


@pytest.mark.asyncio
async def test_create_channel(client_with_auth: ClientFactory) -> None:
    client = await client_with_auth(run=True)

    async with client.expect_updates_m(UpdateChannel, UpdateNewChannelMessage):
        channel = await client.create_channel("idk")

    assert channel.title == "idk"


@pytest.mark.asyncio
async def test_create_channel_empty_name(client_with_auth: ClientFactory) -> None:
    client = await client_with_auth(run=True)
    with pytest.raises(ChatTitleEmpty):
        await client.create_channel("")


@pytest.mark.asyncio
async def test_create_channel_name_too_long(client_with_auth: ClientFactory) -> None:
    client = await client_with_auth(run=True)
    with pytest.raises(ChatTitleEmpty):
        await client.create_channel("1234" * 16 + "1")


@pytest.mark.asyncio
async def test_create_channel_description_too_long(client_with_auth: ClientFactory) -> None:
    client = await client_with_auth(run=True)
    with pytest.raises(ChatAboutTooLong):
        await client.create_channel("test name", description="1234" * 64)


@pytest.mark.asyncio
async def test_edit_channel_title(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(name="idk", clients_run=True, resolve_channel=True)

    assert channel.title == "idk"

    async with client.expect_updates_m(UpdateChannel):
        assert await channel.set_title("new title")
    channel2 = await client.get_chat(channel.id)
    assert channel2.title == "new title"

    admin_log = await client.get_admin_log(channel.id)
    assert len(admin_log.events) == 1
    assert isinstance(admin_log.events[0].action, ChannelAdminLogEventActionChangeTitle)
    assert admin_log.events[0].user_id == client.me.id
    event = cast(ChannelAdminLogEventActionChangeTitle, admin_log.events[0].action)
    assert event.prev_value == "idk"
    assert event.new_value == "new title"


@pytest.mark.asyncio
async def test_change_channel_photo(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(clients_run=True, resolve_channel=True)

    assert channel.photo is None

    await client.set_chat_photo(channel.id, photo=client.make_image(256, PHOTO_COLOR, "photo.png"))
    await client.expect_update(UpdateChannel)
    channel = await client.get_chat(channel.id)
    assert channel.photo is not None

    downloaded_photo_file = await client.download_media(channel.photo.big_file_id, in_memory=True)
    downloaded_photo_file.seek(0)
    downloaded_photo = Image.open(downloaded_photo_file)
    assert color_is_near(PHOTO_COLOR, cast(tuple[int, int, int], downloaded_photo.getpixel((0, 0))))


@pytest.mark.asyncio
async def test_get_channel_participants_only_owner(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(clients_run=True, resolve_channel=True)

    participants: list[ChatMember] = [participant async for participant in client.get_chat_members(channel.id)]
    assert len(participants) == 1
    assert participants[0].user.id == client.me.id


@pytest.mark.asyncio
async def test_channel_and_promote_user(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client1, client2,) = await channel_with_clients(2, clients_run=True, resolve_channel=True)

    user2 = await client1.resolve_user(client2)

    assert await client1.send_message(channel.id, "test message")
    await client1.expect_update(UpdateNewChannelMessage)
    await client2.expect_update(UpdateNewChannelMessage)

    with pytest.raises(Forbidden):
        assert await client2.send_message(channel.id, "test message 2")

    await client1.promote_chat_member(channel.id, user2.id, ChatPrivileges(can_post_messages=True))

    assert await client2.send_message(channel.id, "test message 2")
    await client1.expect_update(UpdateNewChannelMessage)
    await client2.expect_update(UpdateNewChannelMessage)


@pytest.mark.asyncio
async def test_channel_add_user(
        channel_with_clients: ChannelWithClientsFactory, client_with_auth: ClientFactory,
) -> None:
    channel, (client1,) = await channel_with_clients(clients_run=True, resolve_channel=True)
    client2 = await client_with_auth(run=True)

    user2 = await client1.resolve_user(client2)
    user1 = await client2.resolve_user(client1)

    await client2.set_privacy(
        InputPrivacyKeyChatInvite(),
        InputPrivacyValueAllowUsers(users=[await client2.resolve_peer(user1.id)]),
    )

    assert await client1.get_chat_members_count(channel.id) == 1

    assert await client1.add_chat_members(channel.id, user2.id)
    await client2.expect_update(UpdateChannel)
    channel2 = await client2.get_chat(channel.id)
    assert channel2.id == channel.id

    assert await client1.get_chat_members_count(channel.id) == 2


@pytest.mark.asyncio
async def test_change_channel_username(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(clients_run=True, resolve_channel=True)

    assert channel.username is None

    assert await client.set_chat_username(channel.id, "test_channel")
    await client.expect_update(UpdateChannel)
    channel = await client.get_chat(channel.id)
    assert channel.username == "test_channel"


@pytest.mark.asyncio
async def test_change_channel_username_to_occupied_by_user(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(clients_run=True, resolve_channel=True)

    assert channel.username is None

    async with client.expect_updates_m(UpdateUserName):
        await client.set_username("test_username")
    with pytest.raises(UsernameOccupied):
        await client.set_chat_username(channel.id, "test_username")


@pytest.mark.parametrize(
    ("password_set", "password_check", "before", "after", "expect_updates_after", "expected_exception"),
    [
        ("test_passw0rd", "test_passw0rd", (True, False), (False, True), True, None),
        (None, "test_passw0rd", (True, False), (True, False), False, PasswordMissing),
        ("test_passw0rd", "test_passw0rd-wrong", (True, False), (True, False), False, PasswordHashInvalid),
    ],
    ids=("success", "fail-no-password", "fail-wrong-password"),
)
@pytest.mark.asyncio
async def test_edit_channel_owner(
        channel_with_clients: ChannelWithClientsFactory, password_set: str | None, password_check: str,
        before: tuple[bool, bool], after: tuple[bool, bool], expect_updates_after: bool,
        expected_exception: type[Exception] | None,
) -> None:
    channel1, (client1, client2,) = await channel_with_clients(2, clients_run=True, resolve_channel=True)

    user2 = await client1.resolve_user(client2)

    channel2 = await client2.get_chat(channel1.id)
    assert channel2.is_creator is before[1]

    input_password = InputCheckPasswordEmpty()
    if password_set is not None:
        await client1.enable_cloud_password(password=password_set)
        input_password = compute_password_check(await client1.invoke(GetPassword()), password_check)

    request = EditCreator(
        channel=await client1.resolve_peer(channel1.id),
        user_id=await client1.resolve_peer(user2.id),
        password=input_password,
    )

    if expected_exception is None:
        assert await client1.invoke(request)
    else:
        with pytest.raises(expected_exception):
            await client1.invoke(request)

    if expect_updates_after:
        await client1.expect_update(UpdateChannel)
        await client2.expect_update(UpdateChannel)

    channel1 = await client1.get_chat(channel1.id)
    assert channel1.is_creator is after[0]

    channel2 = await client2.get_chat(channel1.id)
    assert channel2.is_creator is after[1]


@pytest.mark.asyncio
async def test_edit_channel_owner_fail_not_owner(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client1, client2, client3,) = await channel_with_clients(3, clients_run=True, resolve_channel=True)

    channel1 = await client1.get_chat(channel.id)
    assert channel1.is_creator
    channel2 = await client2.get_chat(channel.id)
    assert not channel2.is_creator
    channel3 = await client3.get_chat(channel.id)
    assert not channel3.is_creator

    await client2.enable_cloud_password(password="test_passw0rd")

    user23 = await client2.resolve_user(client3)

    with pytest.raises(ChatAdminRequired):
        await client2.invoke(EditCreator(
            channel=await client2.resolve_peer(channel.id),
            user_id=await client2.resolve_peer(user23.id),
            password=compute_password_check(await client2.invoke(GetPassword()), "test_passw0rd"),
        ))

    channel1 = await client1.get_chat(channel.id)
    assert channel1.is_creator
    channel2 = await client2.get_chat(channel.id)
    assert not channel2.is_creator
    channel3 = await client3.get_chat(channel.id)
    assert not channel3.is_creator


@pytest.mark.asyncio
async def test_edit_channel_owner_fail_invalid_user(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(clients_run=True, resolve_channel=True)

    assert channel.is_creator

    await client.enable_cloud_password(password="test_passw0rd")

    with pytest.raises(PeerIdInvalid):
        await client.invoke(EditCreator(
            channel=await client.resolve_peer(channel.id),
            user_id=InputUser(user_id=client.me.id + 1, access_hash=123456789),
            password=compute_password_check(await client.invoke(GetPassword()), "test_passw0rd"),
        ))

    channel1 = await client.get_chat(channel.id)
    assert channel1.is_creator


@pytest.mark.asyncio
async def test_edit_channel_owner_fail_user_not_participant(
        channel_with_clients: ChannelWithClientsFactory, client_with_auth: ClientFactory,
) -> None:
    channel1, (client1,) = await channel_with_clients(clients_run=True, resolve_channel=True)
    client2 = await client_with_auth(run=True)

    user2 = await client1.resolve_user(client2)

    assert channel1.is_creator

    await client1.enable_cloud_password(password="test_passw0rd")

    with pytest.raises(UserIdInvalid):
        await client1.invoke(EditCreator(
            channel=await client1.resolve_peer(channel1.id),
            user_id=await client1.resolve_peer(user2.id),
            password=compute_password_check(await client1.invoke(GetPassword()), "test_passw0rd"),
        ))

    channel1 = await client1.get_chat(channel1.id)
    assert channel1.is_creator


@pytest.mark.asyncio
async def test_edit_channel_owner_fail_not_user(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(clients_run=True, resolve_channel=True)

    assert channel.is_creator

    await client.enable_cloud_password(password="test_passw0rd")

    with pytest.raises(UserIdInvalid):
        await client.invoke(EditCreator(
            channel=await client.resolve_peer(channel.id),
            user_id=await client.resolve_peer(channel.id),
            password=compute_password_check(await client.invoke(GetPassword()), "test_passw0rd"),
        ))

    channel1 = await client.get_chat(channel.id)
    assert channel1.is_creator


@pytest.mark.asyncio
async def test_delete_channel_success(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client1, client2,) = await channel_with_clients(2, clients_run=True, resolve_channel=True)

    assert await client1.delete_channel(channel.id)
    await client1.expect_update(UpdateChannel)
    await client2.expect_update(UpdateChannel)

    with pytest.raises(ChannelPrivate):
        await client1.get_chat(channel.id)

    with pytest.raises(ChannelPrivate):
        await client2.get_chat(channel.id)


@pytest.mark.asyncio
async def test_delete_channel_fail_not_owner(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client1, client2,) = await channel_with_clients(2, clients_run=True, resolve_channel=True)

    assert await client1.get_chat(channel.id)
    assert await client2.get_chat(channel.id)

    with pytest.raises(ChatAdminRequired):
        await client2.delete_channel(channel.id)

    assert await client1.get_chat(channel.id)
    assert await client2.get_chat(channel.id)


@pytest.mark.asyncio
async def test_channel_join(
        channel_with_clients: ChannelWithClientsFactory, client_with_auth: ClientFactory, faker: Faker,
) -> None:
    channel, (client1,) = await channel_with_clients(clients_run=True, resolve_channel=True)
    client2 = await client_with_auth(run=True)

    await client1.send_message(channel.id, "test")

    channel_username = faker.user_name()

    async with client1.expect_updates_m(UpdateChannel):
        await client1.set_chat_username(channel.id, channel_username)

    assert await client1.get_chat_members_count(channel.id) == 1
    assert len([dialog async for dialog in client2.get_dialogs()]) == 0

    async with client2.expect_updates_m(UpdateChannel):
        channel2 = await client2.join_chat(channel_username)
    assert channel2

    assert channel.id == channel2.id

    assert await client1.get_chat_members_count(channel.id) == 2
    assert len([dialog async for dialog in client2.get_dialogs()]) == 1


@pytest.mark.asyncio
async def test_get_public_channel_messages_without_join(
        channel_with_clients: ChannelWithClientsFactory, client_with_auth: ClientFactory, faker: Faker,
) -> None:
    channel, (client1,) = await channel_with_clients(
        create_service_message=True, clients_run=True, resolve_channel=True,
    )
    client2 = await client_with_auth(run=True)

    channel_username = faker.user_name()

    async with client1.expect_updates_m(UpdateChannel):
        await client1.set_chat_username(channel.id, channel_username)

    messages = [m async for m in client2.get_chat_history(channel_username)]
    assert len(messages) == 1
    assert messages[0].service
    assert await client2.get_chat_history_count(channel_username) == 1

    message = await client1.send_message(channel_username, "test 123")

    messages = [m async for m in client2.get_chat_history(channel_username)]
    assert len(messages) == 2
    messages.sort(key=lambda msg: msg.id)
    assert messages[1].id == message.id
    assert messages[1].text == message.text
    assert messages[1].service is None


@pytest.mark.asyncio
async def test_channel_join_leave(
        channel_with_clients: ChannelWithClientsFactory, client_with_auth: ClientFactory, faker: Faker,
) -> None:
    channel, (client1,) = await channel_with_clients(
        create_service_message=True, clients_run=True, resolve_channel=True,
    )
    client2 = await client_with_auth(run=True)
    channel_username = faker.user_name()

    async with client1.expect_updates_m(UpdateChannel):
        await client1.set_chat_username(channel.id, channel_username)

    assert await client1.get_chat_members_count(channel.id) == 1
    assert len([dialog async for dialog in client2.get_dialogs()]) == 0

    async with client2.expect_updates_m(UpdateChannel):
        await client2.join_chat(channel_username)

    assert await client1.get_chat_members_count(channel.id) == 2
    assert len([dialog async for dialog in client2.get_dialogs()]) == 1

    async with client2.expect_updates_m(UpdateChannel):
        await client2.leave_chat(channel_username)

    assert await client1.get_chat_members_count(channel.id) == 1
    assert len([dialog async for dialog in client2.get_dialogs()]) == 0


@pytest.mark.asyncio
async def test_channel_supergroup_ban_user(
        channel_with_clients: ChannelWithClientsFactory, client_with_auth: ClientFactory,
) -> None:
    channel, (client1,) = await channel_with_clients(
        supergroup=True, create_service_message=True, clients_run=True, resolve_channel=True,
    )
    client2 = await client_with_auth(run=True)

    user2 = await client1.resolve_user(client2)

    invite_link = await channel.export_invite_link()
    await client2.join_chat(invite_link)
    await client2.expect_update(UpdateChannel)

    await client1.ban_chat_member(channel.id, user2.id)
    await client2.expect_update(UpdateChannel)

    with pytest.raises(ChannelPrivate):
        await client2.get_chat(channel.id)

    with pytest.raises(InviteHashExpired):
        await client2.join_chat(invite_link)


@pytest.mark.asyncio
async def test_channel_supergroup_ban_user_before_join(
        channel_with_clients: ChannelWithClientsFactory, client_with_auth: ClientFactory,
) -> None:
    channel, (client1,) = await channel_with_clients(
        supergroup=True, create_service_message=True, clients_run=True, resolve_channel=True,
    )
    client2 = await client_with_auth(run=True)

    user2 = await client1.resolve_user(client2)

    await client1.ban_chat_member(channel.id, user2.id)

    invite_link = await channel.export_invite_link()

    with pytest.raises(InviteHashExpired):
        await client2.join_chat(invite_link)


@pytest.mark.asyncio
async def test_channel_supergroup_unban_user(
        channel_with_clients: ChannelWithClientsFactory, client_with_auth: ClientFactory,
) -> None:
    channel, (client1,) = await channel_with_clients(
        supergroup=True, create_service_message=True, clients_run=True, resolve_channel=True,
    )
    client2 = await client_with_auth(run=True)

    user2 = await client1.resolve_user(client2)

    invite_link = await channel.export_invite_link()
    await client2.join_chat(invite_link)
    await client2.expect_update(UpdateChannel)

    await client1.ban_chat_member(channel.id, user2.id)
    await client2.expect_update(UpdateChannel)

    with pytest.raises(InviteHashExpired):
        await client2.join_chat(invite_link)

    await client1.unban_chat_member(channel.id, user2.id)

    await client2.join_chat(invite_link)


@pytest.mark.asyncio
async def test_change_channel_username_to_same(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(clients_run=True, resolve_channel=True)

    assert channel.username is None

    assert await client.set_chat_username(channel.id, "test_channel")
    await client.expect_update(UpdateChannel)
    channel = await client.get_chat(channel.id)
    assert channel.username == "test_channel"

    with pytest.raises(UsernameNotModified):
        assert await client.set_chat_username(channel.id, "test_channel")


@pytest.mark.asyncio
async def test_change_channel_username_to_empty(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(clients_run=True, resolve_channel=True)

    assert channel.username is None

    assert await client.set_chat_username(channel.id, "test_channel")
    await client.expect_update(UpdateChannel)
    channel = await client.get_chat(channel.id)
    assert channel.username == "test_channel"

    assert await client.set_chat_username(channel.id, None)
    await client.expect_update(UpdateChannel)
    channel = await client.get_chat(channel.id)
    assert channel.username is None


@pytest.mark.asyncio
async def test_change_channel_username_to_empty_from_empty(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(clients_run=True, resolve_channel=True)

    assert channel.username is None

    with pytest.raises(UsernameNotModified):
        assert await client.set_chat_username(channel.id, None)


@pytest.mark.asyncio
async def test_change_channel_username_to_different_one(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(clients_run=True, resolve_channel=True)

    assert channel.username is None

    for username in ("test_channel", "test_channel1"):
        assert await client.set_chat_username(channel.id, username)
        await client.expect_update(UpdateChannel)
        channel = await client.get_chat(channel.id)
        assert channel.username == username


@pytest.mark.asyncio
async def test_channel_trigger_pyrogram_getchannels(
        channel_with_clients: ChannelWithClientsFactory, exit_stack: AsyncExitStack,
) -> None:
    channel, (client,) = await channel_with_clients(clients_run=True, resolve_channel=True)

    another_client: TestClient = await exit_stack.enter_async_context(TestClient(phone_number=client.phone_number))
    peer = await another_client.resolve_peer(channel.id)
    assert isinstance(peer, InputPeerChannel)


@pytest.mark.parametrize(
    ("for_me", "after_start_idx_me", "after_start_idx_other", "channel_delete_history_min_id_threshold"),
    [
        (True, 5, 0, 1000,),
        (False, 5, 5, 1000,),
        (True, 5, 0, 0,),
        (False, 5, 5, 0,),
    ],
    ids=(
            "for me, (not) actually delete",
            "for everyone, actually delete",
            "for me, set min id",
            "for everyone, set min id",
    ),
)
@pytest.mark.asyncio
async def test_supergroup_delete_history(
        channel_with_clients: ChannelWithClientsFactory, for_me: bool, after_start_idx_me: int,
        after_start_idx_other: int, channel_delete_history_min_id_threshold: int,
) -> None:
    APP_CONFIG.channel_delete_history_min_id_threshold = channel_delete_history_min_id_threshold

    group, (client1, client2,) = await channel_with_clients(
        2, supergroup=True, clients_run=True, resolve_channel=True
    )

    messages = [
        await client1.send_message(group.id, f"test {num}")
        for num in range(10)
    ]
    message_ids = [message.id for message in messages]

    await client1.invoke(DeleteHistory(
        for_everyone=not for_me,
        channel=await client1.resolve_peer(group.id),
        max_id=message_ids[5],
    ))

    after_message_ids_1 = [message.id async for message in client1.get_chat_history(group.id, 10)][::-1]
    after_message_ids_2 = [message.id async for message in client2.get_chat_history(group.id, 10)][::-1]

    assert after_message_ids_1 == message_ids[after_start_idx_me:]
    assert after_message_ids_2 == message_ids[after_start_idx_other:]


@pytest.mark.asyncio
async def test_supergroup_delete_participant_history(channel_with_clients: ChannelWithClientsFactory) -> None:
    group, (client1, client2,) = await channel_with_clients(
        2, supergroup=True, clients_run=True, resolve_channel=True
    )

    user2 = await client1.resolve_user(client2)

    for i in range(20):
        if i % 2:
            await client1.send_message(group.id, f"test {i}")
        else:
            await client2.send_message(group.id, f"test {i}")

    await client1.delete_user_history(group.id, user2.id)

    after_messages = [
        (message.from_user.id, message.id)
        async for message in client1.get_chat_history(group.id, 10)
    ]

    assert all(author_id == client1.me.id for author_id, _ in after_messages)
    assert len(after_messages) == 10


@pytest.mark.asyncio
async def test_channel_change_owner_rights(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(clients_run=True, resolve_channel=True)

    for privileges in (ChatPrivileges(), ChatPrivileges(can_manage_chat=False)):
        assert await client.promote_chat_member(channel.id, "self", privileges)
        member = await client.get_chat_member(channel.id, "self")
        assert member.privileges.can_manage_chat
        assert member.privileges.can_delete_messages
        assert member.privileges.can_manage_video_chats
        assert member.privileges.can_restrict_members
        assert member.privileges.can_promote_members
        assert member.privileges.can_change_info
        assert member.privileges.can_post_messages
        assert member.privileges.can_edit_messages
        assert member.privileges.can_invite_users
        assert member.privileges.can_pin_messages
        assert not member.privileges.is_anonymous


@pytest.mark.asyncio
async def test_channel_change_owner_rights_anon(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(clients_run=True, resolve_channel=True)

    privileges = ChatPrivileges(
        can_manage_chat=True,
        can_delete_messages=True,
        can_manage_video_chats=True,
        can_restrict_members=True,
        can_promote_members=True,
        can_change_info=True,
        can_post_messages=True,
        can_edit_messages=True,
        can_invite_users=True,
        can_pin_messages=True,
    )

    for anon in (False, True, False):
        privileges.is_anonymous = anon
        assert await client.promote_chat_member(channel.id, "self", privileges)
        member = await client.get_chat_member(channel.id, "self")
        assert member.privileges.can_manage_chat
        assert member.privileges.can_delete_messages
        assert member.privileges.can_manage_video_chats
        assert member.privileges.can_restrict_members
        assert member.privileges.can_promote_members
        assert member.privileges.can_change_info
        assert member.privileges.can_post_messages
        assert member.privileges.can_edit_messages
        assert member.privileges.can_invite_users
        assert member.privileges.can_pin_messages
        assert member.privileges.is_anonymous is anon


@pytest.mark.asyncio
async def test_channel_non_admin_promote_user(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client1, client2, client3,) = await channel_with_clients(3, clients_run=True, resolve_channel=True)

    user3 = await client2.resolve_user(client3)

    with pytest.raises(RightForbidden):
        await client2.promote_chat_member(channel.id, user3.id, ChatPrivileges())


@pytest.mark.asyncio
async def test_channel_non_creator_promote_user_no_right(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client1, client2, client3,) = await channel_with_clients(3, clients_run=True, resolve_channel=True)

    user2 = await client1.resolve_user(client2)
    user3 = await client2.resolve_user(client3)

    await client1.promote_chat_member(channel.id, user2.id, ChatPrivileges())

    with pytest.raises(RightForbidden):
        await client2.promote_chat_member(channel.id, user3.id, ChatPrivileges())


@pytest.mark.asyncio
async def test_channel_non_creator_promote_user(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client1, client2, client3,) = await channel_with_clients(3, clients_run=True, resolve_channel=True)

    user2 = await client1.resolve_user(client2)
    user3 = await client2.resolve_user(client3)

    await client1.promote_chat_member(channel.id, user2.id, ChatPrivileges(can_promote_members=True))
    await client2.promote_chat_member(channel.id, user3.id, ChatPrivileges())


@pytest.mark.asyncio
async def test_channel_non_creator_promote_user_more_rights(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client1, client2, client3,) = await channel_with_clients(3, clients_run=True, resolve_channel=True)

    user2 = await client1.resolve_user(client2)
    user3 = await client2.resolve_user(client3)

    await client1.promote_chat_member(channel.id, user2.id, ChatPrivileges(can_promote_members=True))

    with pytest.raises(RightForbidden):
        await client2.promote_chat_member(channel.id, user3.id, ChatPrivileges(can_post_messages=True))


@pytest.mark.asyncio
async def test_channel_get_difference(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client1, client2,) = await channel_with_clients(2, clients_run=True, resolve_channel=True, name="test")

    message1 = await client1.send_message(channel.id, "test message 1")
    message2 = await client1.send_message(channel.id, "test message 2")
    await channel.set_title("idk test")

    difference = await client2.invoke(GetChannelDifference(
        channel=await client2.resolve_peer(channel.id),
        filter=ChannelMessagesFilterEmpty(),
        pts=0,
        limit=10,
        force=True,
    ))
    assert isinstance(difference, ChannelDifference)
    assert len(difference.new_messages) == 3
    assert difference.new_messages[0].id == message1.id
    assert difference.new_messages[1].id == message2.id
    assert isinstance(difference.new_messages[2], MessageService)
    assert len(difference.other_updates) == 1
    assert isinstance(difference.other_updates[0], UpdateChannel)
    assert difference.final

    empty_difference = await client2.invoke(GetChannelDifference(
        channel=await client2.resolve_peer(channel.id),
        filter=ChannelMessagesFilterEmpty(),
        pts=difference.pts,
        limit=10,
        force=True,
    ))
    assert isinstance(empty_difference, ChannelDifferenceEmpty)
    assert empty_difference.pts == difference.pts


@pytest.mark.asyncio
async def test_channel_promote_user_exceed_admins_limit_fail(channel_with_clients: ChannelWithClientsFactory) -> None:
    APP_CONFIG.channel_admin_limit = 1

    channel, (client1, client2,) = await channel_with_clients(2, clients_run=True, resolve_channel=True)
    user2 = await client1.resolve_user(client2)

    with pytest.raises(UsersTooMuch):
        await client1.promote_chat_member(channel.id, user2.id, ChatPrivileges(can_manage_chat=True))


@pytest.mark.asyncio
async def test_channel_demote_user_exceed_admins_limit_success(channel_with_clients: ChannelWithClientsFactory) -> None:
    APP_CONFIG.channel_admin_limit = 2

    channel, (client1, client2,) = await channel_with_clients(2, clients_run=True, resolve_channel=True)
    user2 = await client1.resolve_user(client2)

    assert await client1.promote_chat_member(channel.id, user2.id, ChatPrivileges(can_manage_chat=True))

    APP_CONFIG.channel_admin_limit = 1

    assert await client1.promote_chat_member(channel.id, user2.id, ChatPrivileges())


@pytest.mark.asyncio
async def test_change_channel_username_to_protected_by_user(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client1, client2,) = await channel_with_clients(2, clients_run=True, resolve_channel=True)

    first_username = "test_username_1"
    second_username = "test_username_2"

    channel_peer = await client1.resolve_peer(channel.id)

    await client2.set_username(first_username)
    with pytest.raises(UsernameOccupied):
        assert await client1.invoke(CheckUsername(channel=channel_peer, username=first_username))

    await client2.set_username(second_username)
    assert await client1.invoke(CheckUsername(channel=channel_peer, username=first_username))

    with pytest.raises(UsernameOccupied):
        await client1.set_chat_username(channel.id, first_username)


@pytest.mark.asyncio
async def test_change_channel_username_to_protected_by_channel(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel1, (client1,) = await channel_with_clients(1, clients_run=True, resolve_channel=True)
    channel2, (client2,) = await channel_with_clients(1, clients_run=True, resolve_channel=True)

    first_username = "test_username_1"
    second_username = "test_username_2"

    await client1.set_chat_username(channel1.id, first_username)
    await client1.set_chat_username(channel1.id, second_username)

    with pytest.raises(UsernameOccupied):
        await client2.set_chat_username(channel2.id, first_username)


@pytest.mark.asyncio
async def test_change_channel_username_to_protected_allow_same_channel(
        channel_with_clients: ChannelWithClientsFactory,
) -> None:
    channel, (client1,) = await channel_with_clients(1, clients_run=True, resolve_channel=True)

    first_username = "test_username_1"
    second_username = "test_username_2"

    await client1.set_chat_username(channel.id, first_username)
    await client1.set_chat_username(channel.id, second_username)
    await client1.set_chat_username(channel.id, first_username)


@pytest.mark.asyncio
async def test_change_channel_username_to_protected_allow_same_user(
        channel_with_clients: ChannelWithClientsFactory,
) -> None:
    channel, (client1,) = await channel_with_clients(1, clients_run=True, resolve_channel=True)

    first_username = "test_username_1"
    second_username = "test_username_2"

    await client1.set_username(first_username)
    await client1.set_username(second_username)
    await client1.set_chat_username(channel.id, first_username)


@pytest.mark.asyncio
async def test_change_channel_username_to_protected_after_protection_period(
        channel_with_clients: ChannelWithClientsFactory
) -> None:
    channel, (client1, client2,) = await channel_with_clients(2, clients_run=True, resolve_channel=True)

    first_username = "test_username_1"
    second_username = "test_username_2"

    await client2.set_username(first_username)
    await client2.set_username(second_username)

    now = datetime.now(UTC)

    with patch("piltover.app.handlers.account.datetime") as m:
        m.now.return_value = now + timedelta(seconds=APP_CONFIG.username_change_protection_seconds + 5)
        await client1.set_chat_username(channel.id, first_username)


@pytest.mark.parametrize(
    ("when",),
    [
        ("before",),
        ("after",),
    ],
)
@pytest.mark.asyncio
async def test_change_channel_username_to_protected_after_protection_period(
        channel_with_clients: ChannelWithClientsFactory, when: str,
) -> None:
    channel, (client1, client2,) = await channel_with_clients(2, clients_run=True, resolve_channel=True)

    first_username = "test_username_1"
    second_username = "test_username_2"

    await client2.set_username(first_username)

    if when == "before":
        APP_CONFIG.username_change_protection_seconds = 0

    await client2.set_username(second_username)

    if when == "after":
        APP_CONFIG.username_change_protection_seconds = 0

    await client1.set_chat_username(channel.id, first_username)


@pytest.mark.asyncio
async def test_channel_get_difference_after_leave(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client1, client2,) = await channel_with_clients(2, clients_run=True, resolve_channel=True, name="test")

    await client1.send_message(channel.id, "test message")
    peer = await client2.resolve_peer(channel.id)

    difference = await client2.invoke(GetChannelDifference(
        channel=peer,
        filter=ChannelMessagesFilterEmpty(),
        pts=0,
        limit=10,
        force=True,
    ))
    assert isinstance(difference, ChannelDifference)

    await client2.leave_chat(channel.id)

    with pytest.raises(ChannelPrivate):
        await client2.invoke(GetChannelDifference(
            channel=peer,
            filter=ChannelMessagesFilterEmpty(),
            pts=0,
            limit=10,
            force=True,
        ))


@pytest.mark.asyncio
async def test_search_channel_participants(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client1, client2,) = await channel_with_clients(2, clients_run=True, resolve_channel=True)

    await client2.update_profile(first_name="searchable_name")
    await client2.set_username("searchable_username")

    by_first_name = [
        participant async for participant in client1.get_chat_members(channel.id, query="searchable_name")
    ]
    assert [participant.user.id for participant in by_first_name] == [client2.me.id]

    by_username = [
        participant async for participant in client1.get_chat_members(channel.id, query="searchable_username")
    ]
    assert [participant.user.id for participant in by_username] == [client2.me.id]

    not_matching = [participant async for participant in client1.get_chat_members(channel.id, query="no_such_user")]
    assert not_matching == []


@pytest.mark.asyncio
async def test_forward_messages_all_random_ids_duplicate_in_channel(
        channel_with_clients: ChannelWithClientsFactory,
) -> None:
    channel, (client,) = await channel_with_clients(1, clients_run=True, resolve_channel=True)
    to_peer = await client.resolve_peer(channel.id)

    random_id = int.from_bytes(urandom(4), "little", signed=False)

    updates = await client.invoke(SendMessage(
        peer=to_peer,
        message="test 123456",
        random_id=random_id,
    ))
    assert isinstance(updates, Updates)
    assert isinstance(updates.updates[0], UpdateMessageID)
    new_message_update = updates.updates[1]
    assert isinstance(new_message_update, UpdateNewChannelMessage)
    message_id = new_message_update.message.id

    fwd_updates = await client.invoke(ForwardMessages(
        from_peer=to_peer,
        id=[message_id],
        random_id=[random_id],
        to_peer=to_peer,
    ))
    assert isinstance(fwd_updates, Updates)
    assert isinstance(fwd_updates.updates[0], UpdateMessageID)
    assert fwd_updates.updates[0].id == message_id
    assert isinstance(fwd_updates.updates[1], UpdateNewChannelMessage)
    assert fwd_updates.updates[1].pts_count == 0
    assert fwd_updates.updates[1].message.id == message_id

    messages_count = await client.get_chat_history_count(channel.id)
    assert messages_count == 1


@pytest.mark.asyncio
async def test_channel_supergroup_unban_non_participant(
        channel_with_clients: ChannelWithClientsFactory, client_with_auth: ClientFactory,
) -> None:
    channel, (client1,) = await channel_with_clients(supergroup=True, clients_run=True, resolve_channel=True)
    client2 = await client_with_auth(run=True)

    user2 = await client1.resolve_user(client2)
    channel_db = await Channel.get(creator_id=client1.me.id)
    user2_db = await User.get(id=client2.me.id)

    assert not await ChatParticipant.filter(channel=channel_db, user=user2_db).exists()

    await client1.unban_chat_member(channel.id, user2.id)

    assert not await ChatParticipant.filter(channel=channel_db, user=user2_db).exists()


@pytest.mark.asyncio
async def test_forward_from_public_channel_without_join(
        channel_with_clients: ChannelWithClientsFactory, client_with_auth: ClientFactory, faker: Faker,
) -> None:
    channel, (client1,) = await channel_with_clients(clients_run=True, resolve_channel=True)
    client2 = await client_with_auth(run=True)

    channel_username = faker.user_name()
    async with client1.expect_updates_m(UpdateChannel):
        await client1.set_chat_username(channel.id, channel_username)

    message = await client1.send_message(channel.id, "test forward")

    messages = [m async for m in client2.get_chat_history(channel_username)]
    assert len(messages) == 1
    assert messages[0].id == message.id

    await client2.forward_messages("me", channel_username, messages[0].id)

    forwarded = [m async for m in client2.get_chat_history("me")]
    assert len(forwarded) == 1
    assert forwarded[0].text == "test forward"


@pytest.mark.asyncio
async def test_forward_from_channel_after_username_removed(
        channel_with_clients: ChannelWithClientsFactory, client_with_auth: ClientFactory, faker: Faker,
) -> None:
    channel, (client1,) = await channel_with_clients(clients_run=True, resolve_channel=True)
    client2 = await client_with_auth(run=True)

    channel_username = faker.user_name()
    async with client1.expect_updates_m(UpdateChannel):
        await client1.set_chat_username(channel.id, channel_username)

    message = await client1.send_message(channel.id, "test forward")

    messages = [m async for m in client2.get_chat_history(channel_username)]
    assert len(messages) == 1

    await client2.forward_messages("me", channel_username, message.id)

    async with client1.expect_updates_m(UpdateChannel):
        await client1.set_chat_username(channel.id, None)

    with pytest.raises(NotAcceptable, match="CHAT_RESTRICTED"):
        await client2.forward_messages("me", channel.id, message.id)

    async with client1.expect_updates_m(UpdateChannel):
        await client1.set_chat_username(channel.id, channel_username)

    await client2.forward_messages("me", channel.id, message.id)


@pytest.mark.asyncio
async def test_change_channel_username_mixed_case(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(clients_run=True, resolve_channel=True)

    assert await client.set_chat_username(channel.id, "Test_Channel")
    await client.expect_update(UpdateChannel)
    channel = await client.get_chat(channel.id)
    assert channel.username == "Test_Channel"


# TODO: add tests for restricting chat members (including restricting before join)
