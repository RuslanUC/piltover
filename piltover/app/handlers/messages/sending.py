from array import array
from collections import defaultdict
from datetime import datetime, UTC, timedelta
from time import time
from typing import cast
from collections.abc import Sequence
from uuid import UUID

from fastrand import xorshift128plusrandint
from loguru import logger
from tortoise.expressions import Q, F, Subquery
from tortoise.transactions import in_transaction

import piltover.app.utils.updates_manager as upd
from piltover.app.utils.utils import process_message_entities, process_reply_markup, B64URL_STR_RE
from piltover.config import APP_CONFIG, DICE_CONFIG
from piltover.context import request_ctx
from piltover.db.enums import MediaType, MessageType, PeerType, ChatBannedRights, FileType, ChatAdminRights
from piltover.db.models import User, Dialog, MessageDraft, State, Peer, MessageMedia, File, Presence, \
    SavedDialog, ChatParticipant, ChannelPostInfo, Poll, PollAnswer, MessageMention, \
    TaskIqScheduledMessage, TaskIqScheduledDeleteMessage, Contact, RecentSticker, InlineQueryResultItem, Channel, \
    SlowmodeLastMessage, MessageRef, MessageContent, Username, MessageFwdHeader, UploadingFileBase
from piltover.db.models.message_ref import append_channel_min_message_id_to_query_maybe
from piltover.db.models.peer import peer_is_owned_min, peer_is_user, peer_is_channel, peer_is_chat
from piltover.enums import ReqHandlerFlags
from piltover.exceptions import ErrorRpc, Unreachable
from piltover.tl import Updates, InputMediaUploadedDocument, InputMediaUploadedPhoto, InputMediaPhoto, \
    InputMediaDocument, InputPeerEmpty, MessageActionPinMessage, InputMediaPoll, InputMediaUploadedDocument_133, \
    InputMediaDocument_133, TextWithEntities, InputMediaEmpty, MessageEntityMention, MessageEntityMentionName, \
    LongVector, DocumentAttributeFilename, InputMediaContact, MessageMediaContact, InputMediaGeoPoint, MessageMediaGeo, \
    GeoPoint, InputGeoPoint, InputMediaDice, MessageMediaDice, DocumentAttributeAnimated, DocumentAttributeVideo, \
    DocumentAttributeAudio, DocumentAttributeSticker, DocumentAttributeImageSize, InputPeerChannel, InputChannel, \
    InputReplyToMessage, UpdateNewChannelMessage, UpdateMessageID, UpdateNewMessage, \
    InputDocument, InputPhoto, InputFile, InputFileBig, InputReplyToMessage_166, MessageEntityBotCommand
from piltover.tl.base import InputPeer as TLInputPeerBase, InputMedia as TLInputMediaBase
from piltover.tl.functions.internal import CreateDiscussionThread, ProcessMessageToBuiltinBot, UpdateStatusForPeers, \
    ClearDraft, AddMessageWebpagePreview
from piltover.tl.functions.messages import SendMessage, DeleteMessages, EditMessage, SendMedia, SaveDraft, \
    SendMessage_148, SendMedia_148, EditMessage_133, UpdatePinnedMessage, ForwardMessages, ForwardMessages_148, \
    UploadMedia, UploadMedia_133, SendMultiMedia, SendMultiMedia_148, DeleteHistory, SendMessage_176, SendMedia_176, \
    ForwardMessages_176, SaveDraft_166, ClearAllDrafts, SaveDraft_148, SaveDraft_133, SendInlineBotResult_133, \
    SendInlineBotResult_135, SendInlineBotResult_148, SendInlineBotResult_160, SendInlineBotResult_176, \
    SendInlineBotResult, SendMultiMedia_176, UnpinAllMessages, StartBot, SendMedia_160, SendMultiMedia_133, \
    SendMultiMedia_135, SendMultiMedia_160, SendMultiMedia_181, SendMedia_181, SendMessage_133, SendMessage_135, \
    SendMessage_160, SendMessage_181
from piltover.tl.types.messages import AffectedMessages, AffectedHistory
from piltover.utils import SingleElementList
from piltover.utils.debug import measure_time
from piltover.utils.snowflake import Snowflake
from piltover.worker import MessageHandler

handler = MessageHandler("messages.sending")

DocOrPhotoMedia = (
    InputMediaUploadedDocument, InputMediaUploadedDocument_133, InputMediaUploadedPhoto, InputMediaPhoto,
    InputMediaDocument, InputMediaDocument_133,
)


async def _extract_mentions_from_message(entities: list[dict], text: str, author_id: int) -> set[int]:
    mentioned_user_ids = set()
    mentioned_usernames = set()

    for entity in entities:
        tl_id = entity["_"]
        if tl_id == MessageEntityMention.tlid():
            offset = entity["offset"]
            length = entity["length"]
            mentioned_usernames.add(text[offset + 1:offset + length])
        elif tl_id == MessageEntityMentionName.tlid():
            mentioned_user_ids.add(entity["user_id"])

    if not mentioned_usernames and not mentioned_user_ids:
        return set()

    query = Q()
    if mentioned_usernames:
        query |= Q(username__username__in=list(mentioned_usernames))
    if mentioned_user_ids:
        query |= Q(id__in=list(mentioned_user_ids))

    return set(
        cast(list[int], await User.filter(id__not=author_id).filter(query).values_list("id", flat=True))
    )


async def send_created_messages_internal(
        messages: list[MessageRef], opposite: bool, peer: Peer, user_id: int, user_is_bot: bool,
        clear_draft: bool, mentioned_user_ids: set[int], no_webpage: bool,
) -> Updates:
    ctx = request_ctx.get(None)

    peer_ = peer
    if opposite and peer_is_owned_min(peer_) and not user_is_bot and ctx is not None:
        await ctx.worker.call_internal(UpdateStatusForPeers(
            peer_type=peer.type.value,
            peer_owner=peer_.owner_id,
            peer_user=peer_.user_id or 0,
            peer_chat=peer_.chat_id or 0,
        ))

    if opposite and peer.type is PeerType.CHAT and mentioned_user_ids:
        message_content = messages[0].content
        mentioned_users = await User.filter(owner__chat_id=peer.chat_id, id__in=mentioned_user_ids).only("id")
        unread_mentions_to_create = []
        for mentioned_user in mentioned_users:
            unread_mentions_to_create.append(MessageMention(
                user=mentioned_user,
                chat=peer.chat,
                message=message_content,
                unread_target_id=peer.chat.make_id(),
            ))

        if unread_mentions_to_create:
            await MessageMention.bulk_create(unread_mentions_to_create)

    if clear_draft and ctx is not None:
        await ctx.worker.call_internal(ClearDraft(user_id=user_id, peer_id=peer.id))

    ttl_tasks = []
    for message_ref in messages:
        if message_ref.content.ttl_period_days:
            ttl_tasks.append(TaskIqScheduledDeleteMessage(
                message=message_ref.content,
                scheduled_for=(
                        int(message_ref.content.date.timestamp())
                        + message_ref.content.ttl_period_days * MessageContent.TTL_MULT
                ),
            ))

    if ttl_tasks:
        await TaskIqScheduledDeleteMessage.bulk_create(ttl_tasks)

    if peer.type is PeerType.CHANNEL:
        if len(messages) != 1:
            logger.warning(f"Got {len(messages)} messages after creating message with channel peer!")
            return Updates(updates=[], users=[], chats=[], date=int(time()), seq=0)

        message_ref = messages[0]

        if mentioned_user_ids:
            mentioned_users = await User.filter(
                id__in=mentioned_user_ids, chatparticipants__channel_id=peer.channel_id,
            ).only("id")
            unread_mentions_to_create = []
            for mentioned_user in mentioned_users:
                unread_mentions_to_create.append(MessageMention(
                    user=mentioned_user,
                    channel=peer.channel,
                    message=message_ref.content,
                    unread_target_id=peer.channel.make_id(),
                ))

            if unread_mentions_to_create:
                await MessageMention.bulk_create(unread_mentions_to_create)

        if message_ref.content.type is MessageType.REGULAR \
                and message_ref.peer.owner_id is None \
                and peer.channel.discussion_id \
                and ctx is not None:
            logger.debug(f"Creating task create_discussion({message_ref.id})...")
            await ctx.worker.call_internal(CreateDiscussionThread(message_id=message_ref.id))

        return await upd.send_message_channel(user_id, peer.channel, message_ref)

    if (update := await upd.send_message(user_id, messages)) is None:
        raise Unreachable

    message_ref = messages[0]

    if peer.user and peer.user.system and peer.user.bot and ctx is not None:
        await ctx.worker.call_internal(ProcessMessageToBuiltinBot(messageref_id=message_ref.id))

    text = cast(str, messages[0].content.message)
    if APP_CONFIG.url_previews.enabled \
            and not no_webpage \
            and message_ref.content.type is MessageType.REGULAR \
            and message_ref.content.media_id is None \
            and message_ref.content.message \
            and ("https://" in text or (APP_CONFIG.url_previews.allow_http and "http://" in text)):
        await ctx.worker.call_internal(AddMessageWebpagePreview(message_content_id=message_ref.content_id))

    return update


# TODO: make `send_message_internal` accept lists of random_id/media/text/entities/post_info
async def send_message_internal(
        user: User, peer: Peer, random_id: int | None, reply_to_message_id: int | None, clear_draft: bool,
        author: User | int, opposite: bool = True, scheduled_date: int | None = None, unhide_dialog: bool = True, *,
        text: str | None = None, entities: list[dict[str, int | str]] | None = None, quote_text: str | None = None,
        quote_offset: int | None = None, no_webpage: bool = False,
        **message_kwargs
) -> Updates:
    """
    NOTE (probably only to myself):
     `user` MUST have at least `id` and `bot` fetched;
    """
    peer_ = peer

    if opposite and peer_is_user(peer_) and peer_.user.system:
        opposite = False

    if opposite and reply_to_message_id and peer_is_channel(peer_):
        participant = await peer_.channel.get_participant(user.id)
        if (channel_min_id := peer_.channel.min_id(participant)) is not None and channel_min_id >= reply_to_message_id:
            reply_to_message_id = None

    reply_to = None
    reply_to_top = None
    reply_quote_text = None
    reply_quote_offset = None
    if reply_to_message_id:
        reply_to = await MessageRef.get_or_none(
            peer=peer, id=reply_to_message_id,
        ).select_related("content", "reply_to", "top_message")
        if reply_to is None:
            raise ErrorRpc(error_code=400, error_message="REPLY_TO_INVALID")
        if opposite and peer_is_channel(peer_) and peer_.channel.supergroup:
            if reply_to.is_discussion:
                reply_to_top = reply_to
            elif reply_to.top_message is not None:
                reply_to_top = reply_to.top_message
            elif reply_to.reply_to is not None:
                reply_to_top = reply_to.reply_to
        if quote_text is not None:
            quote_offset = quote_offset or 0
            if quote_text not in reply_to.content.message or len(quote_text) > 1024 or quote_offset > 4096:
                raise ErrorRpc(error_code=400, error_message="QUOTE_TEXT_INVALID")
            reply_quote_text = quote_text
            reply_quote_offset = quote_offset

    mentioned_user_ids = set()

    if opposite and (peer_is_chat(peer_) or (peer_is_channel(peer_) and peer_.channel.supergroup)):
        if entities and text:
            mentioned_user_ids = await _extract_mentions_from_message(
                entities, text, author.id if isinstance(author, User) else author,
            )

        if reply_to:
            mentioned_user_ids.add(reply_to.content.author_id)

    schedule = False
    real_opposite = opposite
    # TODO: handle scheduled_date=0x7FFFFFFE
    #  https://core.telegram.org/api/scheduled-messages
    if scheduled_date is not None and (scheduled_date - APP_CONFIG.scheduled_instant_send_threshold) > time():
        schedule = True
        opposite = False
        message_kwargs["scheduled_date"] = datetime.fromtimestamp(scheduled_date, UTC)
        message_kwargs["type"] = MessageType.SCHEDULED
        message_kwargs["scheduled_by_user_id"] = author.id if isinstance(author, User) else author

    ttl_not_in_kwargs = "ttl_period_days" not in message_kwargs
    if ttl_not_in_kwargs and peer.type is PeerType.USER and peer.user_ttl_period_days:
        message_kwargs["ttl_period_days"] = peer.user_ttl_period_days
    elif ttl_not_in_kwargs and peer.type in (PeerType.CHAT, PeerType.CHANNEL) and peer.chat_or_channel.ttl_period_days:
        message_kwargs["ttl_period_days"] = peer.chat_or_channel.ttl_period_days

    if entities and (peer.type is PeerType.SELF or (peer.type is PeerType.USER and not peer.user.bot)):
        command_tlid = MessageEntityBotCommand.tlid()
        entities = [entity for entity in entities if entity["_"] != command_tlid]
        entities = entities or None

    peers = [peer]
    if opposite and peer.type is not PeerType.CHANNEL:
        peers.extend(await peer.get_opposite())

    messages = await MessageRef.create_for_peer(
        peers, author,
        random_id=random_id,
        random_user_id=user.id,
        opposite=opposite,
        unhide_dialog=unhide_dialog,
        message=text,
        entities=entities,
        reply_to=reply_to,
        top_message=reply_to_top,
        # TODO: quote entities
        reply_quote_text=reply_quote_text,
        reply_quote_offset=reply_quote_offset,
        **message_kwargs,
    )

    if reply_to_top is not None and reply_to_top.is_discussion:
        await MessageContent.filter(
            id__in=Subquery(MessageContent.filter(
                messagerefs__discussion_id=reply_to_top.id,
            ).values("id"))
        ).update(replies_version=F("replies_version") + 1)

    if schedule:
        message = messages[0]

        mentioned_users = None
        if mentioned_user_ids:
            ids = array("q", mentioned_user_ids)
            mentioned_users = LongVector.write(ids)[8:]

        await TaskIqScheduledMessage.create(
            scheduled_time=scheduled_date,
            state_updated_at=int(time()),
            message=message,
            mentioned_users=mentioned_users,
            opposite=real_opposite,
            no_webpage=no_webpage,
        )

        return await upd.new_scheduled_message(user.id, message)

    updates = await send_created_messages_internal(
        messages, opposite, peer, user.id, user.bot, clear_draft, mentioned_user_ids, no_webpage,
    )

    # TODO: select count if messages between last read and new message instead of this
    _, _, unread_count, _, _ = await Dialog.get_in_out_ids_and_unread(user.id, peer, True, True)
    if unread_count <= 1:
        message = messages[0]

        logger.debug(f"No unread messages, setting last read id for user {user.id} peer {peer!r} to {message.id}")

        await Dialog.filter(owner_id=user.id, peer_id=peer.id).update(last_read_message_id=message.id)

        if peer.type is PeerType.CHANNEL:
            readstate_updates = await upd.update_read_history_inbox_channel(user.id, peer.channel_id, message.id, 0)
        else:
            _, readstate_updates = await upd.update_read_history_inbox(peer, message.id, 0)

        updates.updates.extend(readstate_updates.updates)
    else:
        logger.debug(f"User {user.id} has {unread_count} unread messages in peer {peer!r}")

    return updates


async def get_updates_for_random_id(user_id: int, peer: Peer, random_id: int) -> Updates | None:
    if (message := await MessageRef.get_from_random_id(user_id, peer, random_id)) is None:
        return None

    updates = upd.UpdatesWithDefaults(
        updates=[
            UpdateMessageID(
                id=message.id,
                random_id=random_id,
            ),
        ]
    )

    message_tl = await message.to_tl_maybecached(user_id)

    if peer.type is PeerType.CHANNEL:
        updates.updates.append(UpdateNewChannelMessage(
            message=message_tl,
            pts=peer.channel.pts,
            pts_count=0,
        ))
    else:
        updates.updates.append(UpdateNewMessage(
            message=message_tl,
            pts=await State.add_pts(user_id, 0),
            pts_count=0,
        ))

    return updates


SendMessageTypes = SendMessage_148 | SendMessage_176 | SendMessage | SendMedia_148 | SendMedia_176 | SendMedia \
                   | SendMultiMedia_148 | SendMultiMedia | SaveDraft | SaveDraft_133 | SaveDraft_148 | SaveDraft_166 \
                   | SendInlineBotResult_133 | SendInlineBotResult_135 | SendInlineBotResult_148 \
                   | SendInlineBotResult_160 | SendInlineBotResult_176 | SendInlineBotResult | SendMultiMedia_176
NEW_REPLY_TYPES = (
    SendMessage, SendMedia, SendMultiMedia, SendMultiMedia_176, SendMessage_176, SendMedia_176, SaveDraft,
    SaveDraft_166, SendInlineBotResult, SendInlineBotResult_176, SendInlineBotResult_160,
)
OLD_REPLY_TYPES = (
    SendMessage_148, SendMedia_148, SendMultiMedia_148, SaveDraft_148, SaveDraft_133, SendInlineBotResult_148,
    SendInlineBotResult_135, SendInlineBotResult_133,
)
INPUT_REPLY_QUOTE = InputReplyToMessage, InputReplyToMessage_166


def _resolve_reply_id(
        request: SendMessageTypes,
) -> int | None:
    if isinstance(request, NEW_REPLY_TYPES) and isinstance(request.reply_to, InputReplyToMessage):
        return request.reply_to.reply_to_msg_id
    elif isinstance(request, OLD_REPLY_TYPES) and request.reply_to_msg_id is not None:
        return request.reply_to_msg_id
    return None


async def _make_channel_post_info_many(
        peer: Peer, user: User, participant: ChatParticipant | None, count: int,
) -> tuple[bool, list[ChannelPostInfo] | list[None], str | None]:
    if peer.type is not PeerType.CHANNEL or not peer.channel.channel:
        return False, [None] * count, None

    post_signature = None
    is_channel_post = True

    if count <= 3:
        post_infos = [await ChannelPostInfo.create() for _ in range(count)]
    else:
        async with in_transaction():
            bulk_id = Snowflake.make_id()
            await ChannelPostInfo.bulk_create([
                ChannelPostInfo(bulk_id=bulk_id)
                for _ in range(count)
            ])
            post_infos = await ChannelPostInfo.filter(bulk_id=bulk_id)
            await ChannelPostInfo.filter(id__in=[post_info.id for post_info in post_infos]).update(bulk_id=None)

    if participant is not None and participant.admin_rank:
        post_signature = participant.admin_rank
    elif peer.channel.signatures:
        post_signature = user.first_name

    return is_channel_post, post_infos, post_signature


async def _make_channel_post_info_maybe(
        peer: Peer, user: User, participant: ChatParticipant | None,
) -> tuple[bool, ChannelPostInfo | None, str | None]:
    is_channel_post, post_infos, post_signature = await _make_channel_post_info_many(peer, user, participant, 1)
    return is_channel_post, post_infos[0], post_signature


def _make_supergroup_anonymous_maybe(peer: Peer, participant: ChatParticipant | None) -> tuple[bool, str | None]:
    if peer.type is not PeerType.CHANNEL \
            or not peer.channel.supergroup \
            or participant is None \
            or not (participant.admin_rights & ChatAdminRights.ANONYMOUS):
        return False, None

    return True, participant.admin_rank or None


def _resolve_noforwards(peer: Peer, user: User | None, request_noforwards: bool = False) -> bool:
    return (
            (peer.type in (PeerType.CHAT, PeerType.CHANNEL) and peer.chat_or_channel.no_forwards)
            or (user is not None and user.bot and request_noforwards)
    )


async def _check_bot_blocked(user: User, peer: Peer) -> None:
    if user.bot and peer.type is PeerType.USER \
            and await Peer.filter(owner=peer.user, user_id=user.id, blocked_at__not_isnull=True).exists():
        raise ErrorRpc(error_code=400, error_message="USER_IS_BLOCKED")


def _check_we_blocked_user(peer: Peer) -> None:
    if peer.type is PeerType.USER and peer.blocked_at is not None:
        raise ErrorRpc(error_code=400, error_message="YOU_BLOCKED_USER")


def _check_disallow_send_to_bot(user: User, peer: Peer) -> None:
    if user.bot and (peer.type is PeerType.SELF or (peer.type is PeerType.USER and peer.user.bot)):
        raise ErrorRpc(error_code=400, error_message="USER_IS_BOT")


async def _check_channel_slowmode(channel: Channel, participant: ChatParticipant | None, user_id: int) -> None:
    if not channel.slowmode_seconds:
        return
    if participant is not None and not participant.left and participant.is_admin:
        return
    last_date = cast(datetime | None, await SlowmodeLastMessage.get_or_none(
        channel=channel, user_id=user_id,
    ).values_list("last_message", flat=True))
    if last_date is None:
        return
    now = datetime.now(UTC)
    next_time = last_date + timedelta(seconds=channel.slowmode_seconds - 1)
    if next_time > now:
        wait = (next_time - now).total_seconds()
        raise ErrorRpc(error_code=420, error_message=f"SLOWMODE_WAIT_{wait}")


async def _update_channel_slowmode_maybe(channel: Channel, user_id: int) -> None:
    if not channel.slowmode_seconds:
        return
    await SlowmodeLastMessage.update_or_create(channel=channel, user_id=user_id, defaults={
        "last_message": datetime.now(UTC),
    })


async def process_send_as(send_as: TLInputPeerBase | None, user: User | int) -> int | None:
    if send_as is None or not isinstance(send_as, (InputPeerChannel, InputChannel)):
        return None

    user_id = user.id if isinstance(user, User) else user

    auth_id = cast(int, request_ctx.get().auth_id)
    channel_id = Channel.norm_id(send_as.channel_id)
    if not Channel.check_access_hash(user_id, auth_id, channel_id, send_as.access_hash):
        raise ErrorRpc(error_code=400, error_message="SEND_AS_PEER_INVALID", reason="invalid access hash")

    if not await Channel.filter(
        creator_id=user_id, channel=True, deleted=False, id=channel_id, username__isnull=False
    ).exists():
        raise ErrorRpc(error_code=400, error_message="SEND_AS_PEER_INVALID", reason="invalid channel")

    return channel_id


@handler.on_request(SendMessage_133, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMessage_135, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMessage_148, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMessage_160, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMessage_176, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMessage_181, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMessage, ReqHandlerFlags.DONT_FETCH_USER)
async def send_message(
        request: SendMessage_133 | SendMessage_135 | SendMessage_148 | SendMessage_160 | SendMessage_176
                 | SendMessage_181 | SendMessage,
        user_id: int
):
    user = await User.get(id=user_id).only("id", "bot", "first_name")

    if request.schedule_date and user.bot:
        raise ErrorRpc(error_code=400, error_message="SCHEDULE_BOT_NOT_ALLOWED")
    if not request.random_id:
        raise ErrorRpc(error_code=400, error_message="RANDOM_ID_EMPTY")

    peer = await Peer.from_input_peer_raise(user_id, request.peer)
    if (updates := await get_updates_for_random_id(user_id, peer, request.random_id)) is not None:
        return updates

    participant = None
    if peer.type in (PeerType.CHAT, PeerType.CHANNEL):
        chat_or_channel = peer.chat_or_channel
        participant = await chat_or_channel.get_participant(user_id)
        if not chat_or_channel.can_send_plain(participant):
            raise ErrorRpc(error_code=403, error_message="CHAT_SEND_PLAIN_FORBIDDEN")
        if peer.type is PeerType.CHANNEL:
            await _check_channel_slowmode(peer.channel, participant, user_id)

    _check_disallow_send_to_bot(user, peer)
    _check_we_blocked_user(peer)
    await _check_bot_blocked(user, peer)

    if not request.message:
        raise ErrorRpc(error_code=400, error_message="MESSAGE_EMPTY")
    if len(request.message) > APP_CONFIG.max_message_length:
        raise ErrorRpc(error_code=400, error_message="MESSAGE_TOO_LONG")

    reply_to_message_id = _resolve_reply_id(request)
    is_channel_post, post_info, post_signature = await _make_channel_post_info_maybe(peer, user, participant)
    if not is_channel_post:
        is_anonymous, post_signature = _make_supergroup_anonymous_maybe(peer, participant)
    else:
        is_anonymous = False
    reply_markup = await process_reply_markup(request.reply_markup, user)
    send_as_channel_id = await process_send_as(request.send_as, user_id)

    if peer.type is PeerType.CHANNEL:
        await _update_channel_slowmode_maybe(peer.channel, user_id)

    quote_text = None
    quote_offset = None
    if isinstance(request, (SendMessage_160, SendMessage_176, SendMessage_181, SendMessage)):
        quote_text = request.reply_to.quote_text if isinstance(request.reply_to, INPUT_REPLY_QUOTE) else None
        quote_offset = request.reply_to.quote_offset if isinstance(request.reply_to, InputReplyToMessage) else None

    # TODO: invert_media

    return await send_message_internal(
        user, peer, request.random_id, reply_to_message_id, request.clear_draft,
        author=user,
        text=request.message,
        scheduled_date=request.schedule_date,
        entities=await process_message_entities(request.message, request.entities, user_id),
        channel_post=is_channel_post,
        post_info=post_info,
        post_author=post_signature,
        anonymous=is_anonymous,
        reply_markup=reply_markup.write() if reply_markup else None,
        no_forwards=_resolve_noforwards(peer, user, request.noforwards),
        send_as_channel_id=send_as_channel_id,
        quote_text=quote_text,
        quote_offset=quote_offset,
        no_webpage=request.no_webpage,
    )


@handler.on_request(UpdatePinnedMessage, ReqHandlerFlags.DONT_FETCH_USER)
async def update_pinned_message(request: UpdatePinnedMessage, user_id: int):
    user = await User.get(id=user_id).only("id", "bot")

    if user.bot and request.pm_oneside:
        raise ErrorRpc(error_code=400, error_message="BOT_ONESIDE_NOT_AVAIL")

    peer = await Peer.from_input_peer_raise(user_id, request.peer)
    if peer.type in (PeerType.CHAT, PeerType.CHANNEL):
        chat_or_channel = peer.chat_or_channel
        participant = await chat_or_channel.get_participant_raise(user_id, message="PIN_RESTRICTED")
        if not chat_or_channel.can_pin_messages(participant):
            raise ErrorRpc(error_code=403, error_message="PIN_RESTRICTED")

    await _check_bot_blocked(user, peer)

    message_query = Q(id=request.id, peer=peer, content__type=MessageType.REGULAR)
    message_query = append_channel_min_message_id_to_query_maybe(peer, message_query)
    message = await MessageRef.get_or_none(message_query).only("id", "content_id", "pinned")
    if message is None:
        raise ErrorRpc(error_code=400, error_message="MESSAGE_ID_INVALID")

    if peer.type is PeerType.CHANNEL:
        await MessageRef.filter(id=message.id).update(pinned=not request.unpin, version=F("version") + 1)
        await message.refresh_from_db(["pinned"])
        _, _, result = await upd.pin_channel_messages(peer.channel, [message])
        request.pm_oneside = False
    else:
        if peer.type is PeerType.SELF or (peer.type is PeerType.USER and request.pm_oneside):
            peer_query = Q(peer=peer)
        elif peer.type is PeerType.USER:
            peer_query = Q(peer__owner_id=peer.user_id, peer__user_id=peer.owner_id, peer__blocked_at__isnull=True)
            peer_query = peer_query | Q(peer=peer)
        elif peer.type is PeerType.CHAT:
            peer_query = Q(peer__chat_id=peer.chat_id)
        else:
            raise Unreachable

        ids = await MessageRef.filter(peer_query, content_id=message.content_id).values_list("id", flat=True)
        await MessageRef.filter(id__in=ids).update(pinned=not request.unpin, version=F("version") + 1)

        messages = {
            message.peer: [message]
            for message in await MessageRef.filter(id__in=ids).select_related("peer").only(
                "id", "pinned", "peer__id", "peer__type", "peer__owner_id", "peer__user_id", "peer__chat_id",
                "peer__channel_id",
            )
        }

        _, _, result = await upd.pin_messages(user_id, messages)

    if not request.unpin and not request.silent and not request.pm_oneside:
        updates = await send_message_internal(
            user, peer, None, message.id, False, author=user_id, type=MessageType.SERVICE_PIN_MESSAGE,
            extra_info=MessageActionPinMessage().write(),
        )
        result.updates.extend(updates.updates)

    return result


@handler.on_request(DeleteMessages, ReqHandlerFlags.DONT_FETCH_USER)
async def delete_messages(request: DeleteMessages, user_id: int) -> AffectedMessages:
    ids = request.id[:100]
    messages: dict[int, list[int]] = defaultdict(list)

    if not request.revoke:
        messages = {
            user_id: cast(
                list[int], await MessageRef.filter(id__in=ids, peer__owner_id=user_id).values_list("id", flat=True)
            ),
        }
    else:
        all_messages = await MessageRef.filter(content_id__in=Subquery(
            MessageRef.filter(id__in=ids, peer__owner_id=user_id).values("content_id"),
        )).select_related("peer")
        if not all_messages:
            return AffectedMessages(
                pts=await State.add_pts(user_id, 0),
                pts_count=0,
            )

        for message in all_messages:
            messages[message.peer.owner_id].append(message.id)

    all_ids = [i for ids in messages.values() for i in ids]
    if not all_ids:
        return AffectedMessages(
            pts=await State.add_pts(user_id, 0),
            pts_count=0,
        )

    peer_ids = cast(list[int], await MessageRef.filter(id__in=all_ids).values_list("peer_id", flat=True))
    async with in_transaction():
        await MessageRef.filter(id__in=all_ids).delete()
        await Peer.sync_last_message_bulk(peer_ids)
    pts = await upd.delete_messages(user_id, messages)

    return AffectedMessages(pts=pts, pts_count=len(all_ids))


@handler.on_request(EditMessage_133)
@handler.on_request(EditMessage)
async def edit_message(request: EditMessage | EditMessage_133, user: User):
    peer = await Peer.from_input_peer_raise(user, request.peer)
    if peer.type in (PeerType.CHAT, PeerType.CHANNEL):
        chat_or_channel = peer.chat_or_channel
        participant = await chat_or_channel.get_participant_raise(user)
        if not chat_or_channel.can_edit_messages(participant):
            raise ErrorRpc(error_code=403, error_message="CHAT_WRITE_FORBIDDEN")

    await _check_bot_blocked(user, peer)
    _check_we_blocked_user(peer)

    if peer.type is PeerType.CHANNEL:
        query = Q(id=request.id, peer=peer) & (
            Q(content__type=MessageType.REGULAR)
            | Q(scheduled_by_user_id=user.id, content__type=MessageType.SCHEDULED)
        )
        query = append_channel_min_message_id_to_query_maybe(peer, query)
        message = await MessageRef.get_or_none(query).select_related(*MessageRef.PREFETCH_FIELDS)
    else:
        message = await MessageRef.get_(
            request.id, peer, (MessageType.REGULAR, MessageType.SCHEDULED), prefetch_all=True,
        )
    if message is None:
        raise ErrorRpc(error_code=400, error_message="MESSAGE_ID_INVALID")

    content = message.content

    new_has_media = request.media is not None and not isinstance(request.media, InputMediaEmpty)
    if content.media_id is None and not request.message and not request.schedule_date:
        raise ErrorRpc(error_code=400, error_message="MESSAGE_EMPTY")
    elif content.media_id is None and new_has_media:
        raise ErrorRpc(error_code=400, error_message="MEDIA_PREV_INVALID")
    elif content.media_id is not None and new_has_media and not isinstance(request.media, DocOrPhotoMedia): # noqa: SIM114
        raise ErrorRpc(error_code=400, error_message="MEDIA_NEW_INVALID")
    elif content.media_id is not None and request.media \
            and content.media is not None and content.media.type not in (MediaType.DOCUMENT, MediaType.PHOTO):
        raise ErrorRpc(error_code=400, error_message="MEDIA_NEW_INVALID")

    media: MessageMedia | None = None
    if new_has_media:
        new_media = media = await _process_media(user, cast(TLInputMediaBase, request.media))
        if new_media.id == content.media_id or new_media.file_id == cast(MessageMedia, content.media).file_id:
            raise ErrorRpc(error_code=400, error_message="MEDIA_NEW_INVALID")

    # For some reason PyCharm keeps complaining about request.message "Expected type 'Sized', got 'Message' instead"
    message_text = cast(str | None, request.message)

    if message_text is not None \
            and len(message_text) > APP_CONFIG.max_message_length \
            and not content.media_id:
        raise ErrorRpc(error_code=400, error_message="MESSAGE_TOO_LONG")
    elif message_text is not None and len(message_text) > APP_CONFIG.max_caption_length and content.media_id:
        raise ErrorRpc(error_code=400, error_message="MEDIA_CAPTION_TOO_LONG")
    if content.author_id != user.id:
        raise ErrorRpc(error_code=403, error_message="MESSAGE_AUTHOR_REQUIRED")
    if content.message == message_text:
        raise ErrorRpc(error_code=400, error_message="MESSAGE_NOT_MODIFIED")

    entities = None
    if message_text is not None:
        entities = await process_message_entities(message_text, request.entities, user.id)

    reply_markup = content.reply_markup
    if user.bot and request.reply_markup is not None:
        new_reply_markup = await process_reply_markup(request.reply_markup, user)
        if new_reply_markup is not None:
            reply_markup = new_reply_markup.write()

    if message_text is not None:
        content.message = message_text
        if entities is not None:
            content.entities = entities
    if media is not None:
        content.media = media
    content.edit_date = datetime.now(UTC) if content.scheduled_date is None else None
    content.edit_hide = False
    content.reply_markup = reply_markup
    content.version += 1

    # TODO: process mentioned users

    editing_schedule_date = content.scheduled_date is not None and request.schedule_date is not None

    if editing_schedule_date:
        if cast(int, request.schedule_date) < int(time() - 30):
            raise ErrorRpc(error_code=400, error_message="SCHEDULE_DATE_INVALID")
        content.scheduled_date = datetime.fromtimestamp(cast(int, request.schedule_date), UTC)

    await content.save(update_fields=[
        "message", "entities", "media_id", "edit_date", "edit_hide", "reply_markup", "scheduled_date", "version",
    ])
    if editing_schedule_date:
        await TaskIqScheduledMessage.filter(message=message).update(scheduled_time=request.schedule_date)

    if peer.type is PeerType.SELF:
        peers_q = Q(peer_id=peer.id)
    elif peer.type is PeerType.USER:
        peers_q = Q(peer__owner_id=peer.user_id, peer__user_id=peer.owner_id) | Q(peer_id=peer.id)
    elif peer.type is PeerType.CHAT:
        peers_q = Q(peer__chat_id=peer.chat_id)
    elif peer.type is PeerType.CHANNEL:
        peers_q = Q(peer=peer)
    else:
        raise Unreachable

    refs = await MessageRef.filter(peers_q, content_id=content.id).select_related(*MessageRef.PREFETCH_FIELDS)
    messages = {
        ref.peer: ref
        for ref in refs
    }

    if content.scheduled_date is not None:
        if len(messages) != 1:
            raise Unreachable(f"After editing scheduled message: expected 1 ref, got {len(messages)}")
        if peer not in messages:
            got_peer = next(iter(messages.keys()))
            raise Unreachable(f"After editing scheduled message: expected ref peer to be {peer}, got {got_peer}")
        return await upd.edit_message(user.id, messages)

    if peer.type is PeerType.CHANNEL:
        if len(messages) != 1:
            raise Unreachable(f"After editing channel message: expected 1 ref, got {len(messages)}")
        got_peer = next(iter(messages.keys()))
        if got_peer.owner_id is not None or got_peer.channel_id != peer.channel_id:
            raise Unreachable(
                f"After editing channel message: "
                f"expected ref peer owner to be None, got {peer.owner_id}, "
                f"ref peer channel to be {peer.channel_id}, got {got_peer.channel_id}"
            )
        return await upd.edit_message_channel(peer.channel, messages[got_peer])

    if not user.bot:
        peers = [message_peer for message_peer in messages if message_peer != peer]
        presence = await Presence.update_to_now(user)
        await upd.update_status(user, presence, peers)

    return await upd.edit_message(user.id, messages)


async def _get_media_thumb(
        user_id: int, media: InputMediaUploadedDocument | InputMediaUploadedDocument_133,
) -> bytes | None:
    if not isinstance(media.thumb, (InputFile, InputFileBig)):
        return None

    uploaded_thumb = await UploadingFileBase.get_from_input(user_id, media.thumb)
    if uploaded_thumb is None \
            or uploaded_thumb.mime is None \
            or not uploaded_thumb.mime.startswith("image/"):
        return None

    storage = request_ctx.get().storage
    try:
        thumb_file = await uploaded_thumb.finalize_upload(
            storage, "application/vnd.thumbnail", [], FileType.DOCUMENT, force_fallback_mime=True,
        )
    except ErrorRpc as e:
        logger.opt(exception=e).warning("Failed to process thumbnail!")
        return None

    if thumb_file.size > 1024 * 1024 * 2:
        return None

    return await storage.documents.get_part(thumb_file.physical_id, 0, 1024 * 1024 * 2)


async def _get_input_media_file(
        user_id: int, media: InputMediaPhoto | InputMediaDocument | InputMediaDocument_133,
) -> File | None:
    media_id = media.id
    if not isinstance(media_id, (InputPhoto, InputDocument)):
        return None
    file_type = FileType.PHOTO if isinstance(media, InputMediaPhoto) else None
    if isinstance(media, InputMediaPhoto):
        add_query = Q(mime_type__startswith="image/")
    else:
        add_query = Q(type__not=FileType.PHOTO)
    return await File.from_input(
        user_id, media_id.id, media_id.access_hash, media_id.file_reference, file_type, add_query=add_query,
    )


async def _process_media(user: User, media: TLInputMediaBase) -> MessageMedia:
    if not isinstance(media, (*DocOrPhotoMedia, InputMediaPoll, InputMediaContact, InputMediaGeoPoint, InputMediaDice)):
        raise ErrorRpc(error_code=400, error_message="MEDIA_INVALID")

    file: File | None = None
    poll: Poll | None = None
    static_data: bytes | None = None
    mime: str | None = None
    media_type: MediaType | None = None
    attributes = []

    if isinstance(media, (InputMediaUploadedDocument, InputMediaUploadedDocument_133)):
        mime = media.mime_type
        media_type = MediaType.DOCUMENT
        attributes = media.attributes
    elif isinstance(media, InputMediaUploadedPhoto):
        mime = "image/jpeg"
        media_type = MediaType.PHOTO
    elif isinstance(media, InputMediaPoll):
        media_type = MediaType.POLL
    elif isinstance(media, InputMediaContact):
        media_type = MediaType.CONTACT
    elif isinstance(media, InputMediaGeoPoint):
        media_type = MediaType.GEOPOINT
    elif isinstance(media, InputMediaDice):
        media_type = MediaType.DICE

    if isinstance(media, (InputMediaUploadedDocument, InputMediaUploadedDocument_133, InputMediaUploadedPhoto)):
        if not isinstance(media.file, (InputFile, InputFileBig)):
            raise ErrorRpc(error_code=400, error_message="INPUT_FILE_INVALID")
        uploaded_file = await UploadingFileBase.get_from_input(user.id, media.file)
        if uploaded_file is None:
            raise ErrorRpc(error_code=400, error_message="INPUT_FILE_INVALID")

        storage = request_ctx.get().storage
        thumb_bytes = None

        if isinstance(media, InputMediaUploadedPhoto):
            file_type = FileType.PHOTO
        else:
            file_type = FileType.DOCUMENT
            thumb_bytes = await _get_media_thumb(user.id, media)

        if isinstance(media.file, (InputFile, InputFileBig)) and media.file.name:
            attributes.insert(0, DocumentAttributeFilename(file_name=media.file.name))
        with measure_time("finalize_upload"):
            file = await uploaded_file.finalize_upload(
                storage, mime or "application/octet-stream", attributes, file_type, thumb_bytes=thumb_bytes
            )
    elif isinstance(media, (InputMediaPhoto, InputMediaDocument, InputMediaDocument_133)):
        file = await _get_input_media_file(user.id, media)
        if file is None:
            raise ErrorRpc(error_code=400, error_message="MEDIA_INVALID", reason="file_reference is invalid")
        if file is None or (file.photo_sizes is None and isinstance(media, InputMediaPhoto)):
            raise ErrorRpc(
                error_code=400, error_message="MEDIA_INVALID", reason="file is None, or invalid mime, or no photo sizes"
            )

        media_type = MediaType.PHOTO if isinstance(media, InputMediaPhoto) else MediaType.DOCUMENT
    elif isinstance(media, InputMediaPoll):
        if isinstance(media.poll.question, TextWithEntities):
            poll_question_text = media.poll.question.text
        else:
            poll_question_text = media.poll.question

        if media.poll.quiz and media.poll.multiple_choice:
            raise ErrorRpc(error_code=400, error_message="QUIZ_MULTIPLE_INVALID")
        if media.poll.quiz and not media.correct_answers:
            raise ErrorRpc(error_code=400, error_message="QUIZ_CORRECT_ANSWERS_EMPTY")
        if media.poll.quiz and len(cast(list[bytes], media.correct_answers)) > 1:
            raise ErrorRpc(error_code=400, error_message="QUIZ_CORRECT_ANSWERS_TOO_MUCH")
        if not poll_question_text or len(poll_question_text) > 255:
            raise ErrorRpc(error_code=400, error_message="POLL_QUESTION_INVALID")
        if len(media.poll.answers) < 2 or len(media.poll.answers) > 10:
            raise ErrorRpc(error_code=400, error_message="POLL_ANSWERS_INVALID")
        if media.poll.quiz and media.solution is not None \
                and (len(media.solution) > 200 or media.solution.count("\n") > 2):
            raise ErrorRpc(error_code=400, error_message="POLL_ANSWERS_INVALID")
        answers: set[bytes] = set()
        for answer in media.poll.answers:
            if answer.option in answers:
                raise ErrorRpc(error_code=400, error_message="POLL_OPTION_DUPLICATE")
            # TODO: support poll answers entities
            if isinstance(answer.text, TextWithEntities):
                answer_text = answer.text.text
            else:
                answer_text = answer.text
            if not answer.option or len(answer.option) > 100 or not answer_text or len(answer_text) > 100:
                raise ErrorRpc(error_code=400, error_message="POLL_ANSWER_INVALID")

        correct_option: bytes | None = None
        if media.poll.quiz:
            correct_answers = cast(list[bytes], media.correct_answers)
            if correct_answers[0] not in answers:
                raise ErrorRpc(error_code=400, error_message="QUIZ_CORRECT_ANSWER_INVALID")
            correct_option = correct_answers[0]

        ends_at = None
        if media.poll.close_period and 5 < media.poll.close_period <= 600:
            ends_at = datetime.now(UTC) + timedelta(seconds=media.poll.close_period)
        elif media.poll.close_date:
            close_datetime = datetime.fromtimestamp(media.poll.close_date, UTC)
            if 5 < (close_datetime - datetime.now(UTC)).seconds <= 600:
                ends_at = datetime.fromtimestamp(media.poll.close_date, UTC)

        # TODO: process question entities
        if isinstance(media.poll.question, TextWithEntities):
            question_text = media.poll.question.text
        else:
            question_text = media.poll.question

        solution_text = None
        if media.poll.quiz:
            # TODO: process solution entities
            if isinstance(media.solution, TextWithEntities):
                solution_text = media.solution.text
            else:
                solution_text = media.solution

        async with in_transaction():
            poll = await Poll.create(
                quiz=media.poll.quiz,
                public_voters=media.poll.public_voters,
                multiple_choices=media.poll.multiple_choice,
                question=question_text,
                question_entities=[],
                solution=solution_text,
                solution_entities=[],
                ends_at=ends_at,
            )
            await PollAnswer.bulk_create([
                PollAnswer(
                    poll=poll,
                    text=answer.text.text if isinstance(answer.text, TextWithEntities) else answer.text,
                    entities=[],  # TODO: process answer entities
                    option=answer.option,
                    correct=answer.option == correct_option,
                )
                for answer in media.poll.answers
            ])
    elif isinstance(media, InputMediaContact):
        contact_user_id = 0
        contact_query = Contact.filter(
            Q(target__phone_number=media.phone_number) | Q(phone_number=media.phone_number), owner=user,
        ).first().values_list("target_id", flat=True)

        if media.phone_number == user.phone_number:
            contact_user_id = user.id
        elif (contact_id := cast(int | None, cast(object, await contact_query))) is not None:
            contact_user_id = contact_id

        static_data = MessageMediaContact(
            phone_number=media.phone_number,
            first_name=media.first_name,
            last_name=media.last_name,
            vcard=media.vcard,
            user_id=contact_user_id,
        ).write()
    elif isinstance(media, InputMediaGeoPoint):
        if not isinstance(media.geo_point, InputGeoPoint):
            raise ErrorRpc(error_code=400, error_message="MEDIA_INVALID")
        static_data = MessageMediaGeo(
            geo=GeoPoint(
                long=media.geo_point.long,
                lat=media.geo_point.lat,
                access_hash=0,  # ??
                accuracy_radius=media.geo_point.accuracy_radius,
            ),
        ).write()
    elif isinstance(media, InputMediaDice):
        if media.emoticon not in DICE_CONFIG:
            raise ErrorRpc(error_code=400, error_message="EMOTICON_INVALID")
        static_data = MessageMediaDice(
            value=xorshift128plusrandint(1, DICE_CONFIG[media.emoticon][0]),
            emoticon=media.emoticon,
        ).write()

    return await MessageMedia.create(
        file=file,
        spoiler=getattr(media, "spoiler", False),
        type=media_type,
        poll=poll,
        static_data=static_data,
    )


async def _get_input_media_banned_rights(user_id: int, media: TLInputMediaBase) -> ChatBannedRights:
    if isinstance(media, (InputMediaPhoto, InputMediaUploadedPhoto)):
        return ChatBannedRights.SEND_PHOTOS
    if isinstance(media, InputMediaPoll):
        return ChatBannedRights.SEND_POLLS
    if isinstance(media, InputMediaDice):
        return ChatBannedRights.SEND_PLAIN
    if isinstance(media, InputMediaUploadedDocument):
        for attr in media.attributes:
            if isinstance(attr, DocumentAttributeAnimated):
                return ChatBannedRights.SEND_GIFS
            if isinstance(attr, DocumentAttributeVideo):
                if attr.round_message:
                    return ChatBannedRights.SEND_ROUNDVIDEOS
                return ChatBannedRights.SEND_VIDEOS
            if isinstance(attr, DocumentAttributeAudio):
                if attr.voice:
                    return ChatBannedRights.SEND_VOICES
                return ChatBannedRights.SEND_AUDIOS
            if isinstance(attr, DocumentAttributeSticker):
                return ChatBannedRights.SEND_STICKERS
            if isinstance(attr, DocumentAttributeImageSize):
                return ChatBannedRights.SEND_PHOTOS

        if media.mime_type.startswith("video/"):
            return ChatBannedRights.SEND_VIDEOS
        if media.mime_type.startswith("audio/"):
            return ChatBannedRights.SEND_AUDIOS
        if media.mime_type == "image/gif":
            return ChatBannedRights.SEND_GIFS
        if media.mime_type.startswith("image/"):
            return ChatBannedRights.SEND_PHOTOS

        return ChatBannedRights.SEND_DOCS
    if isinstance(media, (InputMediaPhoto, InputMediaDocument, InputMediaDocument_133)):
        file = await _get_input_media_file(user_id, media)
        if file is None:
            return ChatBannedRights.SEND_DOCS
        if (rights := file.to_chat_banned_right()) is not None:
            return rights

    return ChatBannedRights.NONE


@handler.on_request(SendMedia_148, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMedia_160, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMedia_176, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMedia_181, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMedia, ReqHandlerFlags.DONT_FETCH_USER)
async def send_media(
        request: SendMedia | SendMedia_148 | SendMedia_160 | SendMedia_176 | SendMedia_181, user_id: int,
):
    user = await User.get(id=user_id).only("id", "bot", "first_name", "phone_number")

    if request.schedule_date and user.bot:
        raise ErrorRpc(error_code=400, error_message="SCHEDULE_BOT_NOT_ALLOWED")
    if not request.random_id:
        raise ErrorRpc(error_code=400, error_message="RANDOM_ID_EMPTY")

    peer = await Peer.from_input_peer_raise(user, request.peer)
    if (updates := await get_updates_for_random_id(user_id, peer, request.random_id)) is not None:
        return updates

    participant = None
    if peer.type in (PeerType.CHAT, PeerType.CHANNEL):
        chat_or_channel = peer.chat_or_channel
        participant = await chat_or_channel.get_participant(user)
        if not chat_or_channel.can_send_media(participant, await _get_input_media_banned_rights(user.id, request.media)):
            # TODO: send correct error
            raise ErrorRpc(error_code=403, error_message="CHAT_WRITE_FORBIDDEN")
        if peer.type is PeerType.CHANNEL:
            await _check_channel_slowmode(peer.channel, participant, user_id)

    _check_disallow_send_to_bot(user, peer)
    _check_we_blocked_user(peer)
    await _check_bot_blocked(user, peer)

    if len(request.message) > APP_CONFIG.max_caption_length:
        raise ErrorRpc(error_code=400, error_message="MEDIA_CAPTION_TOO_LONG")

    media = await _process_media(user, request.media)
    reply_to_message_id = _resolve_reply_id(request)
    is_channel_post, post_info, post_signature = await _make_channel_post_info_maybe(peer, user, participant)
    if not is_channel_post:
        is_anonymous, post_signature = _make_supergroup_anonymous_maybe(peer, participant)
    else:
        is_anonymous = False
    reply_markup = await process_reply_markup(request.reply_markup, user)
    send_as_channel_id = await process_send_as(request.send_as, user_id)

    if request.update_stickersets_order and media.file and media.file.type is FileType.DOCUMENT_STICKER:
        await RecentSticker.update_time_or_create(user_id, media.file)
        await upd.update_recent_stickers(user_id)

    if peer.type is PeerType.CHANNEL:
        await _update_channel_slowmode_maybe(peer.channel, user_id)

    quote_text = None
    quote_offset = None
    if isinstance(request, (SendMedia, SendMedia_181, SendMedia_176, SendMedia_160)):
        quote_text = request.reply_to.quote_text if isinstance(request.reply_to, INPUT_REPLY_QUOTE) else None
        quote_offset = request.reply_to.quote_offset if isinstance(request.reply_to, InputReplyToMessage) else None

    return await send_message_internal(
        user, peer, request.random_id, reply_to_message_id, request.clear_draft,
        scheduled_date=request.schedule_date,
        author=user,
        text=request.message,
        media=media,
        entities=await process_message_entities(request.message, request.entities, user_id),
        channel_post=is_channel_post,
        post_info=post_info,
        post_author=post_signature,
        anonymous=is_anonymous,
        reply_markup=reply_markup.write() if reply_markup else None,
        no_forwards=_resolve_noforwards(peer, user, request.noforwards),
        send_as_channel_id=send_as_channel_id,
        quote_text=quote_text,
        quote_offset=quote_offset,
    )


@handler.on_request(SaveDraft_133, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SaveDraft_148, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SaveDraft_166, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SaveDraft, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def save_draft(request: SaveDraft, user_id: int) -> bool:
    peer = await Peer.from_input_peer_raise(user_id, request.peer)
    if peer.type in (PeerType.CHAT, PeerType.CHANNEL):
        await peer.chat_or_channel.get_participant_raise(user_id)

    reply_to_message_id = _resolve_reply_id(request)
    reply_to = None
    if reply_to_message_id:
        reply_to = await MessageRef.get_or_none(peer=peer, id=reply_to_message_id)

    if not request.message and reply_to is None:
        if await MessageDraft.filter(user_id=user_id, peer=peer).delete():
            await upd.update_draft(user_id, peer, None)
        return True

    entities = await process_message_entities(request.message, request.entities, user_id)

    # TODO: media

    await Dialog.create_or_unhide(user_id, peer)
    draft, _ = await MessageDraft.update_or_create(
        user_id=user_id,
        peer=peer,
        defaults={
            "message": request.message,
            "date": datetime.now(UTC),
            "reply_to": reply_to,
            "no_webpage": request.no_webpage,
            "invert_media": request.invert_media if isinstance(request, (SaveDraft, SaveDraft_166)) else False,
            "entities": entities,
        }
    )

    await upd.update_draft(user_id, peer, draft)
    return True


@handler.on_request(ForwardMessages_148)
@handler.on_request(ForwardMessages_176)
@handler.on_request(ForwardMessages)
async def forward_messages(
        request: ForwardMessages | ForwardMessages_148 | ForwardMessages_176, user: User,
) -> Updates:
    from_peer = None

    if isinstance(request.from_peer, InputPeerEmpty):
        first_msg = await MessageRef.get_or_none(peer__owner=user, id=request.id[-1]).select_related(
            "peer", "peer__chat", "peer__channel",
        )
        if not first_msg:
            raise ErrorRpc(error_code=400, error_message="MESSAGE_IDS_EMPTY")
        from_peer = first_msg.peer

    if from_peer is None:
        from_peer = await Peer.from_input_peer_raise(user, request.from_peer)

    from_participant = None
    if from_peer.type in (PeerType.CHAT, PeerType.CHANNEL):
        from_participant = await from_peer.chat_or_channel.get_participant(user)
        if not from_peer.chat_or_channel.can_view_messages(from_participant):
            raise ErrorRpc(error_code=406, error_message="CHAT_RESTRICTED")
    if from_peer.type in (PeerType.CHAT, PeerType.CHANNEL) and from_peer.chat_or_channel.no_forwards:
        raise ErrorRpc(error_code=406, error_message="CHAT_FORWARDS_RESTRICTED")

    to_peer = await Peer.from_input_peer_raise(user, request.to_peer, message="PEER_ID_INVALID")
    to_participant: ChatParticipant | None = None
    if to_peer.type in (PeerType.CHAT, PeerType.CHANNEL):
        chat_or_channel = to_peer.chat_or_channel
        to_participant = await chat_or_channel.get_participant(user)
        if not chat_or_channel.can_send_messages(to_participant):
            raise ErrorRpc(error_code=403, error_message="CHAT_WRITE_FORBIDDEN")
    if to_peer.type is PeerType.CHANNEL:
        await _check_channel_slowmode(to_peer.channel, to_participant, user.id)
        if to_peer.channel.slowmode_seconds is not None \
                and (to_participant is None or not to_participant.is_admin) \
                and len(request.id) > 1:
            raise ErrorRpc(error_code=400, error_message="SLOWMODE_MULTI_MSGS_DISABLED")

    _check_disallow_send_to_bot(user, to_peer)
    _check_we_blocked_user(to_peer)
    await _check_bot_blocked(user, to_peer)

    if not request.id:
        raise ErrorRpc(error_code=400, error_message="MESSAGE_IDS_EMPTY")
    if len(request.id) != len(request.random_id):
        raise ErrorRpc(error_code=400, error_message="RANDOM_ID_INVALID")
    random_id = request.random_id[:100]
    if 0 in random_id:
        raise ErrorRpc(error_code=400, error_message="RANDOM_ID_EMPTY")
    if len(set(random_id)) != len(random_id):
        raise ErrorRpc(error_code=500, error_message="RANDOM_ID_DUPLICATE")

    ids = request.id[:100]
    random_ids = dict(zip(ids, random_id, strict=True))
    id_by_random_id = dict(zip(random_id, ids, strict=True))
    existing_by_random_id = await MessageRef.filter(
        peer=to_peer, random_user=user, random_id__in=random_id,
    ).select_related(*MessageRef.PREFETCH_MAYBECACHED)
    
    for existing_message in existing_by_random_id:
        src_id = id_by_random_id.pop(cast(int, existing_message.random_id))
        del random_ids[src_id]

    src_messages_query = Q(peer=from_peer, id__in=list(random_ids), content__type=MessageType.REGULAR)
    src_messages_query = append_channel_min_message_id_to_query_maybe(from_peer, src_messages_query, from_participant)

    messages = await MessageRef.filter(src_messages_query).order_by("id").select_related(
        *MessageRef.PREFETCH_FIELDS, "reply_to", "peer__channel", "content__author", "content__send_as_channel",
        "content__fwd_header__from_user", "content__fwd_header__from_chat", "content__fwd_header__from_channel",
    )
    media_group_ids: defaultdict[int | None, int | None] = defaultdict(Snowflake.make_id)
    media_group_ids[None] = None

    if not messages:
        if existing_by_random_id:
            if to_peer.type is PeerType.CHANNEL:
                return await upd.send_messages_channel([], to_peer.channel, existing_by_random_id, user.id)
            if (update := await upd.send_messages({}, user, existing_by_random_id)) is None:
                raise Unreachable
            return update
        raise ErrorRpc(error_code=400, error_message="MESSAGE_IDS_EMPTY")

    check_can_send_plain = False
    check_can_send_media = ChatBannedRights.NONE
    for message in messages:
        if message.content.no_forwards:
            raise ErrorRpc(error_code=406, error_message="CHAT_FORWARDS_RESTRICTED")
        if message.content.media_id is None or message.content.media is None:
            check_can_send_plain = True
        else:
            if (banned_rights := message.content.media.to_chat_banned_right()) is not None:
                check_can_send_media |= banned_rights
            else:
                check_can_send_plain = True

    if to_peer.type in (PeerType.CHAT, PeerType.CHANNEL):
        if check_can_send_plain and not to_peer.chat_or_channel.can_send_plain(to_participant):
            raise ErrorRpc(error_code=403, error_message="CHAT_WRITE_FORBIDDEN")
        if check_can_send_media and not to_peer.chat_or_channel.can_send_media(to_participant, check_can_send_media):
            # TODO: send correct error message
            raise ErrorRpc(error_code=403, error_message="CHAT_WRITE_FORBIDDEN")

    peers: list[Peer] = [to_peer]
    if to_peer.type is not PeerType.CHANNEL:
        peers.extend(await to_peer.get_opposite())
    result: defaultdict[Peer, list[MessageRef]] = defaultdict(list)

    is_channel_post, post_infos, post_signature = await _make_channel_post_info_many(
        to_peer, user, to_participant, len(messages)
    )
    if not is_channel_post:
        is_anonymous, post_signature = _make_supergroup_anonymous_maybe(to_peer, to_participant)
    else:
        is_anonymous = False
    send_as_channel_id = await process_send_as(request.send_as, user)

    fwd_headers: Sequence[MessageFwdHeader | None]
    if request.drop_author:
        fwd_headers = SingleElementList(None, len(messages))
    else:
        fwd_headers = await MessageContent.create_fwd_header_bulk(messages, user.id, to_peer.type is PeerType.SELF)

    # TODO: schedule_date

    forwarded_contents = await MessageContent.clone_forward_bulk(
        contents=[ref.content for ref in messages],
        fwd_headers=fwd_headers,
        post_infos=post_infos,
        media_group_ids=[media_group_ids[ref.content.media_group_id] for ref in messages],
        new_author=user,
        drop_captions=request.drop_media_captions,
        drop_author=request.drop_author,
        is_forward=True,
        no_forwards=_resolve_noforwards(to_peer, user, request.noforwards),
        new_channel_author_id=send_as_channel_id,
        channel_post=is_channel_post,
        post_author=post_signature,
        anonymous=is_anonymous,
        can_see_reactions_list=to_peer.can_see_reactions_list(),
    )

    old_ids_to_new_ids = {old.content_id: new.id for old, new in zip(messages, forwarded_contents, strict=True)}
    reply_to_content_ids = [
        old_ids_to_new_ids.get(old.reply_to.content_id) if old.reply_to is not None else None
        for old in messages

    ]

    forwarded = await MessageRef.forward_for_peers_bulk(
        new_contents=forwarded_contents,
        to_peer=to_peer,
        peers=peers,
        random_ids=[random_ids[ref.id] for ref in messages],
        random_user_id=user.id,
        reply_to_content_ids=reply_to_content_ids,
        pinned=SingleElementList(False, len(forwarded_contents)),
        is_discussion=SingleElementList(False, len(forwarded_contents)),
    )

    for forwarded_ref in forwarded:
        result[forwarded_ref.peer].append(forwarded_ref)

    await Dialog.create_or_unhide_bulk(peers)

    if to_peer.type is PeerType.SELF:
        await SavedDialog.get_or_create(owner_id=to_peer.owner_id, peer=from_peer)

    if to_peer.type is PeerType.CHANNEL:
        if len(result) != 1:
            raise RuntimeError("`result` contains multiple peers, but should contain only one - channel peer")
        return await upd.send_messages_channel(
            next(iter(result.values())), to_peer.channel, existing_by_random_id, user.id,
        )

    if not user.bot:
        presence = await Presence.update_to_now(user)
        await upd.update_status(user, presence, peers[1:])

    if (update := await upd.send_messages(result, user, existing_by_random_id)) is None:
        raise Unreachable

    if to_peer.type is PeerType.CHANNEL:
        await _update_channel_slowmode_maybe(to_peer.channel, user.id)

    return update


@handler.on_request(UploadMedia_133, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(UploadMedia, ReqHandlerFlags.DONT_FETCH_USER)
async def upload_media(request: UploadMedia | UploadMedia_133, user_id: int):
    if not isinstance(request.media, (
            InputMediaPhoto, InputMediaDocument, InputMediaDocument_133, InputMediaUploadedDocument,
            InputMediaUploadedDocument_133, InputMediaUploadedPhoto,
    )):
        raise ErrorRpc(error_code=400, error_message="MEDIA_INVALID")

    peer = await Peer.from_input_peer_raise(user_id, request.peer)
    if peer.type in (PeerType.CHAT, PeerType.CHANNEL):
        chat_or_channel = peer.chat_or_channel
        participant = await chat_or_channel.get_participant_raise(user_id)
        if not chat_or_channel.can_send_media(participant):
            raise ErrorRpc(error_code=403, error_message="CHAT_WRITE_FORBIDDEN")

    _check_we_blocked_user(peer)

    user = await User.get(id=user_id).only("id")
    media = await _process_media(user, request.media)
    return await media.to_tl()


@handler.on_request(SendMultiMedia_133, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMultiMedia_135, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMultiMedia_148, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMultiMedia_160, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMultiMedia_176, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMultiMedia_181, ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendMultiMedia, ReqHandlerFlags.DONT_FETCH_USER)
async def send_multi_media(
        request: SendMultiMedia_133 | SendMultiMedia_135 | SendMultiMedia_148 | SendMultiMedia_160
                 | SendMultiMedia_176 | SendMultiMedia_181,
        user_id: int
):
    user = await User.get(id=user_id).only("id", "bot", "first_name")

    # TODO: return existing messages by random_id

    if request.schedule_date and user.bot:
        raise ErrorRpc(error_code=400, error_message="SCHEDULE_BOT_NOT_ALLOWED")

    peer = await Peer.from_input_peer_raise(user_id, request.peer)
    participant = None
    if peer.type in (PeerType.CHAT, PeerType.CHANNEL):
        chat_or_channel = peer.chat_or_channel
        participant = await chat_or_channel.get_participant(user_id)
        # TODO: check specific media type
        if not chat_or_channel.can_send_media(participant):
            raise ErrorRpc(error_code=403, error_message="CHAT_WRITE_FORBIDDEN")
        if peer.type is PeerType.CHANNEL:
            await _check_channel_slowmode(peer.channel, participant, user_id)

    _check_disallow_send_to_bot(user, peer)
    _check_we_blocked_user(peer)
    await _check_bot_blocked(user, peer)

    if not request.multi_media:
        raise ErrorRpc(error_code=400, error_message="MEDIA_EMPTY")
    if len(request.multi_media) > 10:
        raise ErrorRpc(error_code=400, error_message="MULTI_MEDIA_TOO_LONG")

    reply_to_message_id = _resolve_reply_id(request)
    if reply_to_message_id and not await MessageRef.filter(id=reply_to_message_id, peer=peer).exists():
        raise ErrorRpc(error_code=400, error_message="REPLY_TO_INVALID")

    file_ids_to_fetch = []
    for single_media in request.multi_media:
        if len(single_media.message) > APP_CONFIG.max_caption_length:
            raise ErrorRpc(error_code=400, error_message="MEDIA_CAPTION_TOO_LONG")
        if not single_media.random_id:
            raise ErrorRpc(error_code=400, error_message="RANDOM_ID_EMPTY")

        if not isinstance(single_media.media, (InputMediaPhoto, InputMediaDocument, InputMediaDocument_133)):
            raise ErrorRpc(error_code=400, error_message="MEDIA_INVALID")

        media_id = single_media.media.id
        if not isinstance(media_id, (InputDocument, InputPhoto)):
            raise ErrorRpc(error_code=400, error_message="MEDIA_INVALID")

        valid, const = File.is_file_ref_valid(media_id.file_reference, user_id, media_id.id)
        if not valid:
            raise ErrorRpc(error_code=400, error_message="MEDIA_INVALID")
        if not const:
            auth_id = cast(int, request_ctx.get().auth_id)
            if not File.check_access_hash(user_id, auth_id, media_id.id, media_id.access_hash):
                raise ErrorRpc(error_code=400, error_message="MEDIA_INVALID")

        file_ids_to_fetch.append(media_id.id)

    medias_by_file_id = {
        media.file_id: media
        for media in await MessageMedia.filter(file_id__in=file_ids_to_fetch).select_related("file")
    }

    random_ids = []
    messages: list[tuple[str, int, MessageMedia, list[dict] | None]] = []
    for single_media in request.multi_media:
        if not isinstance(single_media.media, (InputMediaPhoto, InputMediaDocument, InputMediaDocument_133)):
            raise Unreachable

        media_id = single_media.media.id
        if not isinstance(media_id, (InputDocument, InputPhoto)):
            raise Unreachable

        if media_id.id not in medias_by_file_id:
            raise ErrorRpc(error_code=400, error_message="MEDIA_INVALID")

        media = medias_by_file_id[media_id.id]
        file = cast(File, media.file)
        _, const = File.is_file_ref_valid(media_id.file_reference, user_id, media_id.id)
        if const and (
                media_id.access_hash != file.constant_access_hash
                or UUID(bytes=media_id.file_reference[12:]) != file.constant_file_ref
        ):
            raise ErrorRpc(error_code=400, error_message="MEDIA_INVALID")

        random_ids.append(single_media.random_id)
        messages.append((
            single_media.message,
            single_media.random_id,
            media,
            await process_message_entities(single_media.message, single_media.entities, user_id),
        ))

    if await MessageRef.filter(peer=peer, random_user_id=user_id, random_id__in=random_ids).exists():
        raise ErrorRpc(error_code=500, error_message="RANDOM_ID_DUPLICATE")

    group_id = Snowflake.make_id()

    send_as_channel_id = await process_send_as(request.send_as, user_id)

    is_channel_post, post_infos, post_signature = await _make_channel_post_info_many(
        peer, user, participant, len(messages),
    )
    if not is_channel_post:
        is_anonymous, post_signature = _make_supergroup_anonymous_maybe(peer, participant)
    else:
        is_anonymous = False

    quote_text = None
    quote_offset = None
    if isinstance(request, (SendMultiMedia, SendMultiMedia_181, SendMultiMedia_176, SendMultiMedia_160)):
        quote_text = request.reply_to.quote_text if isinstance(request.reply_to, INPUT_REPLY_QUOTE) else None
        quote_offset = request.reply_to.quote_offset if isinstance(request.reply_to, InputReplyToMessage) else None

    updates = None
    # TODO: send messages in bulk, not in a loop
    for (message, random_id, media, entities), post_info in zip(messages, post_infos, strict=True):
        new_updates = await send_message_internal(
            user, peer, random_id, reply_to_message_id, request.clear_draft,
            scheduled_date=request.schedule_date,
            author=user,
            text=message,
            media=media,
            entities=entities,
            media_group_id=group_id,
            channel_post=is_channel_post,
            post_info=post_info,
            post_author=post_signature,
            anonymous=is_anonymous,
            no_forwards=_resolve_noforwards(peer, user, request.noforwards),
            send_as_channel_id=send_as_channel_id,
            quote_text=quote_text,
            quote_offset=quote_offset,
        )
        if updates is None:
            updates = new_updates
            continue

        updates.updates.extend(new_updates.updates)

    if peer.type is PeerType.CHANNEL:
        await _update_channel_slowmode_maybe(peer.channel, user_id)

    return updates


@handler.on_request(DeleteHistory, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def delete_history(request: DeleteHistory, user_id: int) -> AffectedHistory:
    peer = await Peer.from_input_peer_raise(user_id, request.peer)
    if peer.type is PeerType.CHANNEL:
        raise ErrorRpc(error_code=400, error_message="PEER_ID_INVALID")

    query = Q(peer=peer)
    if request.max_id:
        query &= Q(id__lte=request.max_id)
    if request.min_date:
        query &= Q(content__date__gte=datetime.fromtimestamp(request.min_date, UTC))
    if request.max_date:
        query &= Q(content__date__lte=datetime.fromtimestamp(request.max_date, UTC))

    content_ids: list[int] = []
    messages: dict[int, list[int]] = defaultdict(list)
    offset_id = 0

    messages_to_delete = await MessageRef.filter(
        query
    ).select_related("content").order_by("-id").limit(1001).values_list("id", "content_id")
    for message_id, content_id in messages_to_delete:
        if len(messages[user_id]) == 1000:
            offset_id = message_id
            break

        messages[user_id].append(message_id)
        content_ids.append(content_id)

    if not content_ids:
        return AffectedHistory(pts=await State.add_pts(user_id, 0), pts_count=0, offset=0)

    if request.revoke and peer.type is not PeerType.SELF:
        peers_q = None
        if peer.type is PeerType.USER:
            peers_q = Q(peer__owner_id=peer.user_id, peer__user_id=peer.owner_id)
        elif peer.type is PeerType.CHAT:
            peers_q = Q(peer__owner_id__not=peer.owner_id, peer__chat_id=peer.chat_id)

        if peers_q is not None:
            # TODO: delete history for each user separately if request.revoke
            #  (so messages that current user already deleted without revoke will be deleted too)
            #  (maybe just call delete_history for each user (opposite_peer)?)
            refs = await MessageRef.filter(
                peers_q, content_id__in=content_ids,
            ).select_related("peer").values_list("id", "peer__owner_id")
            for ref_id, peer_user_id in refs:
                messages[peer_user_id].append(ref_id)

    await MessageContent.filter(id__in=content_ids).delete()
    await Peer.sync_last_message_bulk([peer, *await peer.get_opposite(True)])
    pts = await upd.delete_messages(user_id, messages)

    if not offset_id:
        # TODO: delete for other users if request.revoke
        await Dialog.filter(owner_id=user_id, peer=peer).update(visible=False)
        if peer.type == PeerType.CHAT:
            await ChatParticipant.filter(chat=peer.chat, user_id=user_id).delete()
            await peer.delete()
            await upd.update_chat(peer.chat)

    return AffectedHistory(pts=pts, pts_count=len(messages[user_id]), offset=offset_id)


@handler.on_request(ClearAllDrafts, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def clear_all_drafts(user_id: int) -> bool:
    drafts = await MessageDraft.filter(user_id=user_id).limit(500).select_related("peer")
    draft_ids = [draft.id for draft in drafts]
    peers = [draft.peer for draft in drafts]
    await MessageDraft.filter(id__in=draft_ids).delete()
    await upd.update_drafts(user_id, peers, SingleElementList(None, len(peers)))

    return True


@handler.on_request(SendInlineBotResult_133, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendInlineBotResult_135, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendInlineBotResult_148, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendInlineBotResult_160, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendInlineBotResult_176, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
@handler.on_request(SendInlineBotResult, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def send_inline_bot_result(
        request: SendInlineBotResult_133 | SendInlineBotResult_135 | SendInlineBotResult_148 | SendInlineBotResult_160
                 | SendInlineBotResult_176 | SendInlineBotResult,
        user_id: int,
) -> Updates:
    if not request.random_id:
        raise ErrorRpc(error_code=400, error_message="RANDOM_ID_EMPTY")

    peer = await Peer.from_input_peer_raise(user_id, request.peer)
    if (updates := await get_updates_for_random_id(user_id, peer, request.random_id)) is not None:
        return updates

    participant = None
    if peer.type in (PeerType.CHAT, PeerType.CHANNEL):
        chat_or_channel = peer.chat_or_channel
        participant = await chat_or_channel.get_participant(user_id)
        # TODO: check specific message and/or media type
        if not chat_or_channel.can_send_messages(participant):
            raise ErrorRpc(error_code=403, error_message="CHAT_WRITE_FORBIDDEN")
        if peer.type is PeerType.CHANNEL:
            await _check_channel_slowmode(peer.channel, participant, user_id)

    user = await User.get(id=user_id).only("id", "first_name", "bot")

    _check_disallow_send_to_bot(user, peer)
    _check_we_blocked_user(peer)
    await _check_bot_blocked(user, peer)

    item = await InlineQueryResultItem.get_or_none(
        Q(result__private=True, result__query__user_id=user_id) | Q(result__private=False),
        result__query_id=request.query_id, item_id=request.id,
    ).select_related(
        "photo", "document", "result", "result__query", "result__query__bot"
    )
    if item is None:
        raise ErrorRpc(error_code=400, error_message="RESULT_ID_INVALID")

    reply_to_message_id = _resolve_reply_id(request)
    is_channel_post, post_info, post_signature = await _make_channel_post_info_maybe(peer, user, participant)
    if not is_channel_post:
        is_anonymous, post_signature = _make_supergroup_anonymous_maybe(peer, participant)
    else:
        is_anonymous = False
    send_as_channel_id = await process_send_as(request.send_as, user_id)

    media = None
    if item.photo_id or item.document_id:
        file: File | None = None
        media_type: MediaType | None = None
        if item.photo_id is not None:
            file = item.photo
            media_type = MediaType.PHOTO
        elif item.document_id is not None:
            file = item.document
            media_type = MediaType.DOCUMENT

        if file is not None:
            media = await MessageMedia.create(type=media_type, file=file)

    if not item.send_message_text and not media:
        raise ErrorRpc(error_code=400, error_message="MEDIA_EMPTY")

    via_bot: User | None = item.result.query.bot
    if request.hide_via and cast(User, via_bot).system:
        via_bot = None

    quote_text = None
    quote_offset = None
    if isinstance(request, (SendInlineBotResult_160, SendInlineBotResult_176, SendInlineBotResult)):
        quote_text = request.reply_to.quote_text if isinstance(request.reply_to, INPUT_REPLY_QUOTE) else None
        quote_offset = request.reply_to.quote_offset if isinstance(request.reply_to, InputReplyToMessage) else None

    return await send_message_internal(
        user, peer, request.random_id, reply_to_message_id, request.clear_draft,
        scheduled_date=request.schedule_date,
        author=user,
        text=item.send_message_text or "",
        media=media,
        entities=item.send_message_entities,
        channel_post=is_channel_post,
        post_info=post_info,
        post_author=post_signature,
        anonymous=is_anonymous,
        #reply_markup=reply_markup.write() if reply_markup else None,
        no_forwards=_resolve_noforwards(peer, user),
        via_bot=via_bot,
        send_as_channel_id=send_as_channel_id,
        quote_text=quote_text,
        quote_offset=quote_offset,
    )


@handler.on_request(UnpinAllMessages, ReqHandlerFlags.DONT_FETCH_USER)
async def unpin_all_messages(request: UnpinAllMessages, user_id: int) -> AffectedHistory:
    peer = await Peer.from_input_peer_raise(user_id, request.peer)
    participant = None
    if peer.type in (PeerType.CHAT, PeerType.CHANNEL):
        chat_or_channel = peer.chat_or_channel
        participant = await chat_or_channel.get_participant_raise(user_id)
        if not chat_or_channel.can_pin_messages(participant):
            raise ErrorRpc(error_code=403, error_message="CHAT_WRITE_FORBIDDEN")

    user = await User.get(id=user_id).only("id", "bot")
    await _check_bot_blocked(user, peer)

    if peer.type is PeerType.SELF:
        peer_query = Q(peer=peer)
    elif peer.type is PeerType.USER:
        peer_query = Q(peer__owner_id=peer.user_id, peer__user_id=peer.owner_id) | Q(peer=peer)
    elif peer.type is PeerType.CHAT:
        peer_query = Q(peer__chat_id=peer.chat_id)
    elif peer.type is PeerType.CHANNEL:
        peer_query = Q(peer=peer)
        peer_query = append_channel_min_message_id_to_query_maybe(peer, peer_query, participant)
    else:
        raise Unreachable

    message_ids = await MessageRef.filter(
        peer_query & Q(pinned=True, content__type=MessageType.REGULAR),
    ).values_list("id", flat=True)

    if not message_ids:
        if peer.type is PeerType.CHANNEL:
            pts = peer.channel.pts
        else:
            pts = await State.add_pts(user_id, 0)

        return AffectedHistory(
            pts=pts,
            pts_count=0,
            offset=0,
        )

    await MessageRef.filter(id__in=message_ids).update(pinned=False, version=F("version") + 1)
    messages = await MessageRef.filter(id__in=message_ids).select_related("peer")

    by_peer = defaultdict(list)
    for message in messages:
        by_peer[message.peer].append(message)

    if peer.type is PeerType.CHANNEL:
        if len(by_peer) != 1:
            raise Unreachable
        pts, pts_count, _ = await upd.pin_channel_messages(peer.channel, messages)
    else:
        pts, pts_count, _ = await upd.pin_messages(user_id, by_peer)

    return AffectedHistory(
        pts=pts,
        pts_count=pts_count,
        offset=0,
    )


@handler.on_request(StartBot, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def start_bot(request: StartBot, user_id: int):
    if not request.start_param:
        raise ErrorRpc(error_code=400, error_message="START_PARAM_EMPTY")
    if len(request.start_param) > 64:
        raise ErrorRpc(error_code=400, error_message="START_PARAM_TOO_LONG")
    if not B64URL_STR_RE.match(request.start_param):
        raise ErrorRpc(error_code=400, error_message="START_PARAM_INVALID")
    if not request.random_id:
        raise ErrorRpc(error_code=400, error_message="RANDOM_ID_EMPTY")

    user = await User.get(id=user_id).only("id", "bot", "first_name")

    bot_peer = await Peer.query_from_input_user_or_raise(
        user_id, request.bot, error_message="BOT_INVALID"
    ).select_related("user")
    if isinstance(request.peer, InputPeerEmpty):
        chat_peer = bot_peer
    else:
        chat_peer = await Peer.from_input_peer_raise(user_id, request.peer)
        if chat_peer.type is PeerType.SELF \
                or (chat_peer.type is PeerType.USER and chat_peer.user_id != bot_peer.user_id) \
                or (chat_peer.type is PeerType.CHANNEL and not chat_peer.channel.supergroup):
            raise ErrorRpc(error_code=400, error_message="PEER_ID_INVALID")

    if (updates := await get_updates_for_random_id(user_id, chat_peer, request.random_id)) is not None:
        return updates

    participant = None
    if chat_peer.type in (PeerType.CHAT, PeerType.CHANNEL):
        chat_or_channel = chat_peer.chat_or_channel
        participant = await chat_or_channel.get_participant(user_id)
        if not chat_or_channel.can_send_plain(participant):
            raise ErrorRpc(error_code=403, error_message="CHAT_SEND_PLAIN_FORBIDDEN")
        if chat_peer.type is PeerType.CHANNEL:
            await _check_channel_slowmode(chat_peer.channel, participant, user_id)

    _check_we_blocked_user(chat_peer)

    message_text = "/start"
    if chat_peer.type in (PeerType.CHAT, PeerType.CHANNEL):
        username = await Username.get(user_id=bot_peer.user_id).only("username")
        message_text += f"@{username.username}"
    message_text += f" {request.start_param}"

    is_anonymous, post_signature = _make_supergroup_anonymous_maybe(chat_peer, participant)

    if chat_peer.type is PeerType.CHANNEL:
        await _update_channel_slowmode_maybe(chat_peer.channel, user_id)

    return await send_message_internal(
        user, chat_peer, request.random_id, None, False,
        author=user,
        text=message_text,
        entities=await process_message_entities(message_text, [], user_id),
        post_author=post_signature,
        anonymous=is_anonymous,
        no_forwards=_resolve_noforwards(chat_peer, user),
    )
