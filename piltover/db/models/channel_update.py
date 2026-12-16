from __future__ import annotations

from datetime import datetime

from tortoise import fields, Model

from piltover.db import models
from piltover.db.enums import ChannelUpdateType
from piltover.exceptions import Unreachable
from piltover.tl import UpdateChannel, UpdateDeleteChannelMessages, UpdateEditChannelMessage, Long, \
    UpdateChannelAvailableMessages, UpdatePinnedChannelMessages
from piltover.tl.base import Message as TLMessageBase
from piltover.utils.users_chats_channels import UsersChatsChannels

UpdateTypes = UpdateChannel | UpdateDeleteChannelMessages | UpdateEditChannelMessage | UpdateChannelAvailableMessages \
              | UpdatePinnedChannelMessages


class ChannelUpdate(Model):
    id: int = fields.BigIntField(primary_key=True)
    type: ChannelUpdateType = fields.IntEnumField(ChannelUpdateType, description="")
    pts: int = fields.BigIntField(db_index=True)
    pts_count: int = fields.IntField(default=0)
    date: datetime = fields.DatetimeField(auto_now_add=True)
    extra_data: bytes | None = fields.BinaryField(null=True, default=None)
    channel: models.Channel = fields.ForeignKeyField("models.Channel")
    message: models.MessageRef | None = fields.ForeignKeyField("models.MessageRef", null=True, default=None)

    channel_id: int
    message_id: int | None

    # TODO: remove "message__peer__channel"?
    MESSAGE_PREFETCH_MAYBECACHED = ("message__peer", "message__content", "message__peer__channel")

    class Meta:
        indexes = (
            ("channel_id", "pts",),
        )

    async def to_tl(
            self, ucc: UsersChatsChannels, edited_messages: dict[int, TLMessageBase],
    ) -> UpdateTypes | None:
        ucc.add_channel(self.channel_id)

        match self.type:
            case ChannelUpdateType.UPDATE_CHANNEL:
                return UpdateChannel(
                    channel_id=models.Channel.make_id_from(self.channel_id),
                )
            case ChannelUpdateType.NEW_MESSAGE:
                return None
            case ChannelUpdateType.EDIT_MESSAGE:
                if self.message_id is None or self.message_id not in edited_messages:
                    return None

                return UpdateEditChannelMessage(
                    message=edited_messages[self.message_id],
                    pts=self.pts,
                    pts_count=1,
                )
            case ChannelUpdateType.DELETE_MESSAGES:
                message_ids = [Long.read_bytes(self.extra_data[i * 8:(i + 1) * 8]) for i in range(self.pts_count)]

                return UpdateDeleteChannelMessages(
                    channel_id=models.Channel.make_id_from(self.channel_id),
                    messages=message_ids,
                    pts=self.pts,
                    pts_count=1,
                )
            case ChannelUpdateType.UPDATE_MIN_AVAILABLE_ID:
                return UpdateChannelAvailableMessages(
                    channel_id=models.Channel.make_id_from(self.channel_id),
                    available_min_id=Long.read_bytes(self.extra_data),
                )
            case ChannelUpdateType.PIN_MESSAGES | ChannelUpdateType.UNPIN_MESSAGES:
                message_ids = [Long.read_bytes(self.extra_data[i * 8:(i + 1) * 8]) for i in range(self.pts_count)]

                return UpdatePinnedChannelMessages(
                    pinned=self.type is ChannelUpdateType.PIN_MESSAGES,
                    channel_id=models.Channel.make_id_from(self.channel_id),
                    messages=message_ids,
                    pts=self.pts,
                    pts_count=self.pts_count,
                )
            case _:
                raise Unreachable
