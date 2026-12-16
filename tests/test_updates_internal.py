import pytest
from pyrogram import utils

from piltover.db.enums import UpdateType
from piltover.db.models import Chat, Channel, Peer, Update
from piltover.tl import UpdateChat, UpdateChannel, UpdateReadChannelInbox, UpdateReadChannelOutbox, \
    UpdateChatParticipants
from piltover.utils.users_chats_channels import UsersChatsChannels
from tests.conftest import ClientFactory, ChannelWithClientsFactory


@pytest.mark.asyncio
async def test_update_chat_create_to_tl_uses_client_chat_id(client_with_auth: ClientFactory) -> None:
    client = await client_with_auth(run=True)
    user_id = client.me.id
    ucc = UsersChatsChannels()

    group = await client.create_group("test chat", [])
    chat = await Chat.get(id=Chat.norm_id(-group.id))

    update = await Update.create(
        user_id=user_id, update_type=UpdateType.CHAT_CREATE, pts=1, related_id=chat.id,
    )
    result = await (await Update.get(id=update.id)).to_tl(user_id, {}, None, ucc)
    assert isinstance(result, UpdateChatParticipants)
    assert result.participants.chat_id == chat.make_id()


@pytest.mark.asyncio
async def test_update_chat_update_to_tl_uses_client_chat_id(client_with_auth: ClientFactory) -> None:
    client = await client_with_auth(run=True)
    user_id = client.me.id
    ucc = UsersChatsChannels()

    group = await client.create_group("test chat", [])
    chat = await Chat.get(id=Chat.norm_id(-group.id))

    update = await Update.create(
        user_id=user_id, update_type=UpdateType.UPDATE_CHAT, pts=2, related_id=chat.id,
    )
    result = await (await Update.get(id=update.id)).to_tl(user_id, {}, None, ucc)
    assert isinstance(result, UpdateChat)
    assert result.chat_id == chat.make_id()


@pytest.mark.asyncio
async def test_update_channel_inbox_read_to_tl_uses_client_channel_id(
        channel_with_clients: ChannelWithClientsFactory,
) -> None:
    channel_pyro, (client,) = await channel_with_clients(1, clients_run=True, resolve_channel=True)
    user_id = client.me.id
    ucc = UsersChatsChannels()

    channel = await Channel.get(id=Channel.norm_id(utils.get_channel_id(channel_pyro.id)))
    channel_peer = await Peer.get(owner_id__isnull=True, channel_id=channel.id)

    update = await Update.create(
        user_id=user_id, update_type=UpdateType.READ_INBOX, pts=3, related_id=channel_peer.id,
        additional_data=[1, 0], peer_id=channel_peer.id,
    )
    result = await (await Update.get(id=update.id).select_related("peer")).to_tl(user_id, {}, None, ucc)
    assert isinstance(result, UpdateReadChannelInbox)
    assert result.channel_id == channel.make_id()


@pytest.mark.asyncio
async def test_update_channel_outbox_read_to_tl_uses_client_channel_id(
        channel_with_clients: ChannelWithClientsFactory,
) -> None:
    channel_pyro, (client,) = await channel_with_clients(1, clients_run=True, resolve_channel=True)
    user_id = client.me.id
    ucc = UsersChatsChannels()

    channel = await Channel.get(id=Channel.norm_id(utils.get_channel_id(channel_pyro.id)))

    update = await Update.create(
        user_id=user_id, update_type=UpdateType.READ_OUTBOX_CHANNEL, pts=5, related_id=channel.id,
        additional_data=[1],
    )
    result = await (await Update.get(id=update.id)).to_tl(user_id, {}, None, ucc)
    assert isinstance(result, UpdateReadChannelOutbox)
    assert result.channel_id == channel.make_id()


@pytest.mark.asyncio
async def test_update_channel_update_to_tl_uses_client_channel_id(
        channel_with_clients: ChannelWithClientsFactory,
) -> None:
    channel_pyro, (client,) = await channel_with_clients(1, clients_run=True, resolve_channel=True)
    user_id = client.me.id
    ucc = UsersChatsChannels()

    channel = await Channel.get(id=Channel.norm_id(utils.get_channel_id(channel_pyro.id)))

    update = await Update.create(
        user_id=user_id, update_type=UpdateType.UPDATE_CHANNEL, pts=6, related_id=channel.id,
    )
    result = await (await Update.get(id=update.id)).to_tl(user_id, {}, None, ucc)
    assert isinstance(result, UpdateChannel)
    assert result.channel_id == channel.make_id()
