from collections import defaultdict
from datetime import datetime, UTC, timedelta
from typing import cast

from httpx import URL
from loguru import logger
from pylinkify import find_urls
from tortoise.transactions import in_transaction

import piltover.app.utils.updates_manager as upd
from piltover.app.bot_handlers import bots
from piltover.app.handlers.messages.sending import send_created_messages_internal, _resolve_noforwards
from piltover.app.utils.utils import extract_url_metadata
from piltover.config import SYSTEM_CONFIG, APP_CONFIG
from piltover.db.enums import PeerType, MediaType
from piltover.db.models import Peer, MessageRef, MessageContent, User, Presence, MessageDraft, Channel, \
    TaskIqScheduledMessage, TelegramUser, WebpageMetadata, State, MessageMedia
from piltover.db.models.peer import peer_is_owned_min, peer_is_channel
from piltover.enums import ReqHandlerFlags
from piltover.exceptions import Unreachable
from piltover.session import SessionManager
from piltover.tl import TLObject, UpdateWebPage, MessageMediaWebPage
from piltover.tl.functions.internal import SendScheduledMessage, DeleteScheduledMessage, CreateDiscussionThread, \
    ProcessMessageToBuiltinBot, UpdateStatusForPeers, ClearDraft, SendTelegramMessage, ExtractUrlMetadata, \
    AddMessageWebpagePreview
from piltover.tl.types.internal import TaggedBool, UserAndSessionId
from piltover.worker import MessageHandler

try:
    from aiogram import Bot as AioGramBot
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode
    from aiogram.exceptions import TelegramAPIError
except ImportError:
    AioGramBot = DefaultBotProperties = ParseMode = TelegramAPIError = None

handler = MessageHandler("internal")


@handler.on_request(SendScheduledMessage, ReqHandlerFlags.INTERNAL)
async def send_scheduled_message(request: SendScheduledMessage) -> TLObject:
    logger.trace("Processing scheduled message {message_id}", message_id=request.message_id)

    async with in_transaction():
        scheduled = await MessageRef.select_for_update(
            skip_locked=True, no_key=True,
        ).get_or_none(
            id=request.message_id,
        ).select_related(
            "taskiqscheduledmessages", "peer", "peer__user", "content", "content__author",
            "content__media", "reply_to", "content__fwd_header", "content__post_info", "content__send_as_channel",
        )
        if scheduled is None:
            logger.warning(f"Scheduled message {request.message_id} does not exist?")
            return TaggedBool(value=False)

        task = cast(TaskIqScheduledMessage, scheduled.taskiqscheduledmessages)

        messages = await scheduled.send_scheduled(task.opposite)
        await scheduled.delete()

    scheduled_by_user_id = cast(int, scheduled.scheduled_by_user_id)

    await send_created_messages_internal(
        messages, task.opposite, scheduled.peer, scheduled_by_user_id, False, False, task.mentioned_users_set,
        task.no_webpage,
    )

    peer = scheduled.peer
    new_message = messages[0]

    await upd.delete_scheduled_messages(scheduled_by_user_id, peer, [scheduled.id], [new_message.id])

    return TaggedBool(value=True)


@handler.on_request(DeleteScheduledMessage, ReqHandlerFlags.INTERNAL)
async def delete_scheduled_message(request: DeleteScheduledMessage) -> TLObject:
    logger.trace("Deleting scheduled-for-deletion message {message_id}", message_id=request.message_id)

    async with in_transaction():
        to_delete = await MessageRef.select_for_update(
            skip_locked=True, no_key=True,
        ).filter(content_id=request.message_id).select_related("peer", "peer__channel")

        all_ids = []
        regular_messages: dict[int, list[int]] = defaultdict(list)
        channel_messages: dict[Channel, list[int]] = defaultdict(list)

        for message in to_delete:
            all_ids.append(message.id)
            if peer_is_channel(message.peer):
                channel_messages[message.peer.channel].append(message.id)
            elif peer_is_owned_min(message.peer):
                regular_messages[message.peer.owner_id].append(message.id)
            else:
                raise Unreachable

        await MessageContent.filter(id=request.message_id).delete()

        if regular_messages:
            await upd.delete_messages(None, regular_messages)
        for channel, message_ids in channel_messages.items():
            await upd.delete_messages_channel(channel, message_ids)

    return TaggedBool(value=True)


@handler.on_request(CreateDiscussionThread, ReqHandlerFlags.INTERNAL)
async def create_discussion_thread(request: CreateDiscussionThread) -> TLObject:
    logger.trace("Creating discussion thread for channel message {message_id}", message_id=request.message_id)

    # TODO: forward media groups correctly: forward all grouped messages, create discussion only for the first one

    async with in_transaction():
        logger.info(f"Creating discussion thread for message {request.message_id}")
        message = await MessageRef.select_for_update().get_or_none(id=request.message_id).select_related(
            *MessageRef.PREFETCH_FIELDS, "peer__channel", "content__author", "content__send_as_channel",
        )
        if message is None or not (discussion_channel_id := message.peer.channel.discussion_id):
            return TaggedBool(value=False)

        discussion_peer = await Peer.get_or_none(
            channel_id=discussion_channel_id,
        ).select_related("channel")
        if discussion_peer is None:
            logger.warning(f"Internal channel ({discussion_channel_id}) peer does not exist")
            return TaggedBool(value=False)

        discussion_message, = await message.forward_for_peers(
            to_peer=discussion_peer,
            peers=[discussion_peer],
            fwd_header=await message.create_fwd_header(False),
            no_forwards=_resolve_noforwards(discussion_peer, None, False),
            is_forward=True,
            pinned=True,
            is_discussion=True,
        )

        logger.debug(f"Created discussion message {discussion_message.id} for message {message.id}")

        message.discussion = discussion_message
        message.content.edit_date = datetime.now(UTC)
        message.content.edit_hide = True
        message.content.version += 1
        message.content.replies_version += 1
        await message.save(update_fields=["discussion_id"])
        await message.content.save(update_fields=["edit_date", "edit_hide", "version", "replies_version"])

    await upd.send_messages_channel([discussion_message], discussion_peer.channel)
    await upd.edit_message_channel(message.peer.channel, message)

    return TaggedBool(value=True)


@handler.on_request(ProcessMessageToBuiltinBot, ReqHandlerFlags.INTERNAL)
async def process_message_to_builtin_bot(request: ProcessMessageToBuiltinBot) -> TLObject:
    logger.info(f"Processing message to bot {request.messageref_id}")
    message = await MessageRef.select_for_update().get_or_none(id=request.messageref_id).select_related(
        "peer", "peer__owner", "peer__user", "content", "content__media", "content__media__file",
    )
    if message is None:
        return TaggedBool(value=False)

    peer = message.peer

    bot_message = await bots.process_message_to_bot(peer, message)
    if bot_message is not None:
        await upd.send_message(None, [bot_message])

    return TaggedBool(value=True)


@handler.on_request(UpdateStatusForPeers, ReqHandlerFlags.INTERNAL)
async def update_status_for_peers(request: UpdateStatusForPeers) -> TLObject:
    user = await User.get(id=request.peer_owner)
    presence = await Presence.update_to_now(user)

    peer_type = PeerType(request.peer_type)

    peer_users: list[User]
    if peer_type is PeerType.USER:
        if request.peer_user == 777000:
            return TaggedBool(value=True)
        if await Peer.filter(
                owner_id=request.peer_user, user_id=request.peer_owner, blocked_at__not_isnull=True
        ).exists():
            return TaggedBool(value=True)
        peer_users = [await User.get(id=request.peer_user).only("id")]
    elif peer_type is PeerType.CHAT:
        peer_users = await User.filter(
            chatparticipants__chat_id=request.peer_chat, id__not=request.peer_owner
        ).only("id")
    else:
        return TaggedBool(value=False)

    await upd.update_status(user, presence, peer_users)
    return TaggedBool(value=True)


@handler.on_request(ClearDraft, ReqHandlerFlags.INTERNAL)
async def clear_draft(request: ClearDraft) -> TLObject:
    if await MessageDraft.filter(user_id=request.user_id, peer_id=request.peer_id).delete():
        peer: Peer = await Peer.get(id=request.peer_id)
        await upd.update_draft(request.user_id, peer, None)
        return TaggedBool(value=True)

    return TaggedBool(value=False)


@handler.on_request(SendTelegramMessage, ReqHandlerFlags.INTERNAL)
async def send_telegram_message(request: SendTelegramMessage) -> TLObject:
    if AioGramBot is None:
        logger.error("aiogram is not installed, not sending message.")
        return TaggedBool(value=False)

    if not SYSTEM_CONFIG.telegram_integration.enabled \
            or (tg_user := await TelegramUser.get_or_none(user_id=request.user_id)) is None:
        return TaggedBool(value=False)

    logger.info(f"Sending auth code to telegram user {tg_user.telegram_id}")

    async with AioGramBot(
        token=SYSTEM_CONFIG.telegram_integration.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    ) as bot:
        try:
            await bot.send_message(
                chat_id=tg_user.telegram_id,
                text=request.text,
            )
        except TelegramAPIError as e:
            logger.opt(exception=e).error("Failed to send telegram message")

    return TaggedBool(value=True)


async def _send_webpage_update_maybe(user_and_session_id: UserAndSessionId | None, webpage: WebpageMetadata) -> None:
    if not user_and_session_id:
        return

    await SessionManager.send(
        upd.UpdatesWithDefaults(
            updates=[
                UpdateWebPage(
                    webpage=webpage.to_tl(),
                    pts=await State.add_pts(user_and_session_id.user_id, 0),
                    pts_count=0,
                ),
            ],
        ),
        auth_id=user_and_session_id.session_id,
    )


async def _fetch_webpage_metadata(webpage_id: int) -> WebpageMetadata:
    async with in_transaction():
        webpage = await WebpageMetadata.select_for_update().get(id=webpage_id)
        if not webpage.pending:
            return webpage

        logger.trace("Getting metadata for webpage {webpage_id}", webpage_id=webpage_id)

        meta = await extract_url_metadata(webpage.url)
        if "title" not in meta:
            update_fields = {"title": None, "pending": False}
            await WebpageMetadata.filter(id=webpage.id).update(**update_fields)
            # make PyCharm not complain about "Coroutine update_from_dict is not awaited "
            _ = webpage.update_from_dict(update_fields)
            return webpage

        final_url = meta.get("final_url", URL(webpage.url))
        description = meta.get("description")

        # TODO: download image

        update_fields = {
            "pending": False,
            "title": meta["title"][:128],
            "site_name": meta.get("site_name", final_url.host)[:64],
            "description": description[:512] if description else None,
        }

        await WebpageMetadata.filter(id=webpage.id).update(**update_fields)
        _ = webpage.update_from_dict(update_fields)
        return webpage


@handler.on_request(ExtractUrlMetadata, ReqHandlerFlags.INTERNAL)
async def extract_url_metadata_handler(request: ExtractUrlMetadata) -> TLObject:
    if not APP_CONFIG.url_previews.enabled:
        return TaggedBool(value=True)

    webpage = await _fetch_webpage_metadata(request.webpage_id)
    await _send_webpage_update_maybe(request.notify_session, webpage)
    return TaggedBool(value=True)


@handler.on_request(AddMessageWebpagePreview, ReqHandlerFlags.INTERNAL)
async def add_message_webpage_preview(request: AddMessageWebpagePreview) -> TLObject:
    if not APP_CONFIG.url_previews.enabled:
        return TaggedBool(value=True)

    proto_prefixes = ("https://", "http://") if APP_CONFIG.url_previews.allow_http else "https://"

    async with in_transaction():
        content = await MessageContent.select_for_update().get(id=request.message_content_id)
        text = cast(str, content.message)

        # TODO: ignore text inside entities, support url entity
        for start, end in find_urls(text, require_scheme=True):
            if not text.startswith(proto_prefixes, start, end) or (end - start) > 512:
                continue
            url = text[start:end]
            break
        else:
            return TaggedBool(value=True)

        now = datetime.now(UTC)
        webpage, created = await WebpageMetadata.get_or_create(url=url, created_at__gt=now - timedelta(days=7))
        if created or webpage.pending:
            webpage = await _fetch_webpage_metadata(webpage.id)

        if webpage.title is None:
            return TaggedBool(value=True)

        content.media = await MessageMedia.create(type=MediaType.WEBPAGE, static_data=MessageMediaWebPage(
            webpage=webpage.to_tl(),
        ).write())
        content.version += 1
        await content.save(update_fields=["media_id", "version"])

        # TODO: updates

    messages = await MessageRef.filter(content_id=content.id).select_related(
        *MessageRef.PREFETCH_FIELDS, "peer__channel",
    )
    if not messages:
        return TaggedBool(value=False)

    if messages[0].peer.channel_id is not None:
        await upd.edit_message_channel(messages[0].peer.channel, messages[0])
    else:
        await upd.edit_message(0, {message.peer: message for message in messages})

    return TaggedBool(value=True)
