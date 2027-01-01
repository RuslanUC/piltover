import base64

from tortoise.expressions import Q
from tortoise.transactions import in_transaction

import piltover.app.utils.updates_manager as upd
from piltover.db.enums import PeerType
from piltover.db.models import User, Peer, PollAnswer, PollVote, MessageRef
from piltover.db.models.message_ref import append_channel_min_message_id_to_query_maybe
from piltover.enums import ReqHandlerFlags
from piltover.exceptions import ErrorRpc
from piltover.tl import Long, PeerUser, MessagePeerVoteInputOption, MessagePeerVote, Updates
from piltover.tl.functions.messages import GetPollResults, SendVote, GetPollVotes
from piltover.tl.types.messages import VotesList
from piltover.tl.base import MessagePeerVote as TLMessagePeerVoteBase
from piltover.worker import MessageHandler

handler = MessageHandler("messages.polls")


@handler.on_request(GetPollResults, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def get_poll_results(request: GetPollResults, user_id: int) -> Updates:
    peer = await Peer.from_input_peer_raise(user_id, request.peer, allow_migrated_chat=True)
    query = Q(peer=peer)
    if peer.type is PeerType.CHANNEL:
        query = append_channel_min_message_id_to_query_maybe(peer, query)

    message = await MessageRef.get_or_none(query, id=request.msg_id).select_related(
        "content__media", "content__media__poll"
    ).prefetch_related("content__media__poll__pollanswers")
    if message is None or message.content.media is None or message.content.media.poll is None:
        raise ErrorRpc(error_code=400, error_message="MESSAGE_ID_INVALID")

    return await upd.update_message_poll(message.content.media.poll, user_id)


@handler.on_request(GetPollVotes, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def get_poll_votes(request: GetPollVotes, user_id: int) -> VotesList:
    peer = await Peer.from_input_peer_raise(user_id, request.peer, allow_migrated_chat=True)
    if peer.type is PeerType.CHANNEL:
        raise ErrorRpc(error_code=403, error_message="BROADCAST_FORBIDDEN")

    message = await MessageRef.get_or_none(
        peer=peer, id=request.id,
    ).select_related("content__media", "content__media__poll")
    if message is None or message.content.media is None or message.content.media.poll is None:
        raise ErrorRpc(error_code=400, error_message="MSG_ID_INVALID")
    if not message.content.media.poll.public_voters:
        raise ErrorRpc(error_code=403, error_message="BROADCAST_FORBIDDEN")
    if not await PollVote.filter(answer__poll=message.content.media.poll, user_id=user_id).exists():
        raise ErrorRpc(error_code=403, error_message="POLL_VOTE_REQUIRED")

    sel_related = ["user"]
    query = Q(answer__poll=message.content.media.poll, hidden=False)
    if request.option is not None:
        if (option := await PollAnswer.get_or_none(poll=message.content.media.poll, option=request.option)) is None:
            raise ErrorRpc(error_code=403, error_message="MSG_ID_INVALID")
        query &= Q(answer=option)
    else:
        sel_related.append("answer")

    total_count = await PollVote.filter(query).count()

    if request.offset:
        offset_id = Long.read_bytes(base64.b64decode(request.offset))
        query &= Q(id__lt=offset_id)

    limit = max(min(request.limit, 100), 1)
    votes = await PollVote.filter(query).limit(limit).order_by("-id").select_related(*sel_related)
    if not votes:
        return VotesList(count=total_count, votes=[], chats=[], users=[], next_offset="")

    users_to_tl = {}
    votes_tl: list[TLMessagePeerVoteBase] = []

    for vote in votes:
        vote_peer = PeerUser(user_id=vote.user.id)
        vote_date = int(vote.voted_at.timestamp())

        users_to_tl[vote.user.id] = vote.user

        if request.option:
            votes_tl.append(MessagePeerVoteInputOption(peer=vote_peer, date=vote_date))
        else:
            votes_tl.append(MessagePeerVote(peer=vote_peer, date=vote_date, option=vote.answer.option))

    has_more = await PollVote.filter(query & Q(id__lt=votes[-1].id)).exists()

    return VotesList(
        count=total_count,
        votes=votes_tl,
        chats=[],
        users=await User.to_tl_bulk(users_to_tl.values()),
        next_offset=base64.b64encode(Long.write(votes[-1].id)).decode("utf8") if has_more else "",
    )


@handler.on_request(SendVote, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.BOT_NOT_ALLOWED)
async def send_vote(request: SendVote, user_id: int) -> Updates:
    peer = await Peer.from_input_peer_raise(user_id, request.peer)
    query = Q(peer=peer)
    if peer.type is PeerType.CHANNEL:
        query = append_channel_min_message_id_to_query_maybe(peer, query)

    message = await MessageRef.get_or_none(query, id=request.msg_id).select_related(
        "content__media", "content__media__poll",
    ).prefetch_related("content__media__poll__pollanswers")
    if message is None or message.content.media is None or message.content.media.poll is None:
        raise ErrorRpc(error_code=400, error_message="MSG_ID_INVALID")
    if message.content.media.poll.is_closed_fr:
        raise ErrorRpc(error_code=400, error_message="MESSAGE_POLL_CLOSED")
    if not request.options:
        vote_ids = await PollVote.filter(
            answer__poll=message.content.media.poll, user_id=user_id,
        ).values_list("id", flat=True)
        if not vote_ids:
            raise ErrorRpc(error_code=400, error_message="OPTION_INVALID")
        await PollVote.filter(id__in=vote_ids).delete()
        # TODO: increment atomically
        message.content.media.poll.version += 1
        await message.content.media.poll.save(update_fields=["version"])
        return await upd.update_message_poll(message.content.media.poll, user_id)
    if len(request.options) > 1 and not message.content.media.poll.multiple_choices:
        raise ErrorRpc(error_code=400, error_message="OPTIONS_TOO_MUCH")

    options = {answer.option: answer async for answer in PollAnswer.filter(poll=message.content.media.poll)}

    selected: dict[bytes, PollAnswer] = {}
    for option in request.options:
        if option not in options:
            raise ErrorRpc(error_code=400, error_message="OPTION_INVALID")
        selected[option] = options[option]

    async with in_transaction():
        all_ids = {answer.id for answer in options.values()}
        selected_ids = {answer.id for answer in selected.values()}
        not_selected = all_ids - selected_ids
        if not_selected:
            await PollVote.filter(user_id=user_id, answer_id__in=not_selected).delete()
        if selected_ids:
            await PollVote.bulk_create([
                PollVote(user_id=user_id, answer_id=answer_id, hidden=peer.type is PeerType.CHANNEL)
                for answer_id in selected_ids
            ], ignore_conflicts=True)
        # TODO: increment atomically
        message.content.media.poll.version += 1
        await message.content.media.poll.save(update_fields=["version"])

    return await upd.update_message_poll(message.content.media.poll, user_id)
