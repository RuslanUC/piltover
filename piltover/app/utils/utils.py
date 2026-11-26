import asyncio
import bisect
import ctypes
import ipaddress
import os
import re
import socket
from asyncio import get_event_loop, gather, sleep
from concurrent.futures.thread import ThreadPoolExecutor
from contextlib import ExitStack
from hashlib import md5
from io import BytesIO
from typing import Literal, cast
from collections.abc import Iterable
from urllib.parse import urlparse
from uuid import UUID

import av
import gmpy2
import lxml.etree
from PIL.Image import Image, open as img_open
from av import VideoFrame
from httpx import AsyncClient, RequestError
from loguru import logger
from pylinkify import find_urls

from piltover.app.utils.lxml_metadata_target import WebpageMetaTarget, UrlMetadataDict
from piltover.context import request_ctx
from piltover.db.enums import PrivacyRuleKeyType, FileType, PeerType
from piltover.db.models import UserPassword, User, Peer, PrivacyRule, File, Chat, Channel
from piltover.db.models.peer import InputPeers
from piltover.exceptions import ErrorRpc, Unreachable
from piltover.storage.base import BaseStorage, StorageType
from piltover.config.app import APP_CONFIG
from piltover.tl import MessageEntityHashtag, MessageEntityMention, \
    MessageEntityBotCommand, MessageEntityUrl, MessageEntityEmail, MessageEntityBold, \
    MessageEntityItalic, MessageEntityCode, MessageEntityPre, MessageEntityTextUrl, MessageEntityMentionName, \
    MessageEntityPhone, MessageEntityCashtag, MessageEntityUnderline, MessageEntityStrike, MessageEntitySpoiler, \
    MessageEntityBankCard, MessageEntityBlockquote, Long, InputMessageEntityMentionName, InputUserSelf, InputUser, \
    InputUserFromMessage, ReplyKeyboardHide, ReplyKeyboardForceReply, ReplyKeyboardMarkup, ReplyInlineMarkup, \
    KeyboardButtonUrl, KeyboardButtonCallback, InputKeyboardButtonUserProfile, KeyboardButtonCopy, \
    KeyboardButtonRequestPhone, KeyboardButtonRequestPoll, InputKeyboardButtonRequestPeer, KeyboardButton, \
    KeyboardButtonUserProfile, KeyboardButtonRow, KeyboardButtonRequestPeer, MessageEntityCustomEmoji, \
    InputCheckPasswordSRP
from piltover.tl.base import InputCheckPasswordSRP as InputCheckPasswordSRPBase, InputUser as InputUserBase, \
    MessageEntity as TLMessageEntityBase, ReplyMarkup
from piltover.tl.types.storage import FileJpeg, FileGif, FilePng, FilePdf, FileMp3, FileMov, FileMp4, FileWebp
from piltover.utils import gen_safe_prime
from piltover.utils.srp import sha256d, itob, btoi
from piltover.utils.utils import xor

USERNAME_MENTION_REGEX = re.compile(r'@[a-z0-9_]{5,32}')
USERNAME_REGEX = re.compile(r'^[a-z0-9_]{5,32}$')
BOT_COMMAND_NAME_REGEX = re.compile(r'[a-zA-Z0-9_]{1,64}')
BOT_COMMAND_REGEX = re.compile(r'/[a-zA-Z0-9_]{1,64}\b')
HASHTAG_REGEX = re.compile(r'#[a-zA-Z0-9_]{1,64}\b')
CASHTAG_REGEX = re.compile(r'\$[a-zA-Z0-9_]{3,4}\b')
EMAIL_REGEX = re.compile(r'\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b')
B64URL_STR_RE = re.compile(r'^[A-Za-z0-9\-_]*={0,2}$')

MIME_TO_TL = {
    "image/jpeg": FileJpeg(),
    "image/gif": FileGif(),
    "image/png": FilePng(),
    "application/pdf": FilePdf(),
    "audio/mpeg": FileMp3(),
    "video/quicktime": FileMov(),
    "video/mp4": FileMp4(),
    "image/webp": FileWebp(),
}

PHOTOSIZE_TO_INT = {
    "a": 160,
    "b": 320,
    "c": 640,
    "d": 1280,

    "s": 100,
    "m": 320,
    "x": 800,
    "y": 1280,
    "w": 2560,
}

TELEGRAM_QUANTIZATION_TABLES = {
    0: [
        40, 28, 25, 40, 60, 100, 128, 153,
        30, 30, 35, 48, 65, 145, 150, 138,
        35, 33, 40, 60, 100, 143, 173, 140,
        35, 43, 55, 73, 128, 218, 200, 155,
        45, 55, 93, 140, 170, 255, 255, 193,
        60, 88, 138, 160, 203, 255, 255, 230,
        123, 160, 195, 218, 255, 255, 255, 253,
        180, 230, 238, 245, 255, 250, 255, 248
    ],
    1: [
        43, 45, 60, 118, 248, 248, 248, 248,
        45, 53, 65, 165, 248, 248, 248, 248,
        60, 65, 140, 248, 248, 248, 248, 248,
        118, 165, 248, 248, 248, 248, 248, 248,
        248, 248, 248, 248, 248, 248, 248, 248,
        248, 248, 248, 248, 248, 248, 248, 248,
        248, 248, 248, 248, 248, 248, 248, 248,
        248, 248, 248, 248, 248, 248, 248, 248
    ]
}

image_executor = ThreadPoolExecutor(thread_name_prefix="ImageResizeWorker")
video_executor = ThreadPoolExecutor(thread_name_prefix="VideoMetadataWorker")
url_metadata_executor = ThreadPoolExecutor(thread_name_prefix="UrlMetadataWorker")


def _resize_image_internal(
        location: str, to_size: int, out_format: str | None, force_resize: bool,
) -> tuple[BytesIO | None, int, int]:
    img = img_open(location)
    img.load()

    width, height = img.size
    factor = to_size / max(width, height)
    if factor > 1 and not force_resize:
        return None, 0, 0

    if width >= height:
        height = int(height * factor)
        width = to_size
    else:
        width = int(width * factor)
        height = to_size

    if out_format is None:
        out_format = "PNG" if img.mode == "RGBA" else "JPEG"

    out = BytesIO()
    img.resize((width, height)).save(out, format=out_format)
    return out, width, height


async def resize_photo(
        storage: BaseStorage, file_id: UUID, sizes: str = "abc", suffix: str | None = None, is_document: bool = False,
        out_format: str | None = None, force_sizes: tuple[int] | None = None, new_file_id: UUID | None = None,
        new_as_document: bool = False, force_resize_all: bool = False,
) -> list[dict[str, int | str]]:
    if is_document:
        location = await storage.documents.get_location(file_id, suffix)
    else:
        location = await storage.photos.get_location(file_id, suffix)

    tasks = [
        get_event_loop().run_in_executor(
            image_executor, _resize_image_internal,
            location, PHOTOSIZE_TO_INT[size] if force_sizes is None else force_sizes[idx], out_format,
            (force_resize_all or (idx == 0)),
        )
        for idx, size in enumerate(sizes)
    ]
    res: list[tuple[BytesIO | None, int, int]] = await gather(*tasks)

    result = []

    for idx, (resized, width, height) in enumerate(res):
        if resized is None:
            continue

        await sleep(0)

        resized.seek(0, os.SEEK_END)
        file_size = resized.tell()
        resized.seek(0)

        save_file_id = file_id if new_file_id is None else new_file_id
        if new_file_id is not None and new_as_document:
            await storage.save_big_part(new_file_id, 0, resized.getbuffer(), file_size, True)
            await storage.finalize_big_upload_as(new_file_id, StorageType.DOCUMENT, 1, file_size)

        await storage.save_big_part(save_file_id, 0, resized.getbuffer(), file_size, True, str(width))
        await storage.finalize_big_upload_as(save_file_id, StorageType.PHOTO, 1, file_size, str(width))

        result.append({
            "type_": sizes[idx],
            "w": width,
            "h": height,
            "size": file_size,
        })

    return result


def _get_image_dims(location: str) -> tuple[int, int] | None:
    try:
        img = img_open(location)
        img.load()
    except Exception as e:  # noqa: BLE001
        logger.opt(exception=e).error("Failed to load image!")
        return None

    return img.size


async def get_image_dims(storage: BaseStorage, file_id: UUID) -> tuple[int, int] | None:
    return await get_event_loop().run_in_executor(
        image_executor, _get_image_dims,
        await storage.documents.get_location(file_id),
    )


def _generate_stripped(location: str, size: int) -> bytes:
    img = img_open(location)
    img_file = BytesIO()

    img = img.convert("RGB").resize((size, size))
    img.save(img_file, "JPEG", qtables=TELEGRAM_QUANTIZATION_TABLES)

    header_offset = 623  # 619 + 4, 619 is header size, 4 is width and height
    img_file.seek(header_offset)

    return img_file.read()


async def generate_stripped(
        storage: BaseStorage, file_id: UUID, size: int = 8, suffix: str | None = None, is_document: bool = False,
) -> bytes:
    if is_document:
        location = await storage.documents.get_location(file_id, suffix)
    else:
        location = await storage.photos.get_location(file_id, suffix)

    return await get_event_loop().run_in_executor(
        image_executor, _generate_stripped,
        location, size,
    )


def _extract_video_metadata(location: str) -> tuple[int, bool, bool, Image | None]:
    with ExitStack() as exit_stack:
        # TODO: might be url (e.g. s3) in the future
        file = exit_stack.enter_context(open(location, "rb"))
        container = exit_stack.enter_context(av.open(file, options={"probesize": "16k", "analyzeduration": "200000"}))

        has_audio = any(s.type == "audio" for s in container.streams)
        has_video = any(s.type == "video" for s in container.streams)
        duration = container.duration // av.time_base if container.duration else None
        for stream in container.streams.video:
            for packet in container.demux(stream):
                frame: VideoFrame
                for frame in packet.decode():
                    return duration, has_video, has_audio, frame.to_image()

        return duration, has_video, has_audio, None


async def extract_video_metadata(location: str) -> tuple[int, bool, bool, Image | None]:
    return await get_event_loop().run_in_executor(video_executor, _extract_video_metadata, location)


def _extract_video_metadata_for_sticker(location: str) -> tuple[int, bool, bool, bool, int, int, int]:
    with ExitStack() as exit_stack:
        # TODO: might be url (e.g. s3) in the future
        file = exit_stack.enter_context(open(location, "rb"))
        container = exit_stack.enter_context(av.open(file, options={"probesize": "16k", "analyzeduration": "200000"}))

        has_audio = any(s.type == "audio" for s in container.streams)
        has_video = any(s.type == "video" for s in container.streams)
        duration = container.duration // av.time_base if container.duration else None
        for stream in container.streams.video:
            is_vp9 = stream.codec.name == "vp9"
            return duration, has_video, has_audio, is_vp9, stream.width, stream.height, int(stream.average_rate)

        return duration, has_video, has_audio, False, -1, -1, -1


async def extract_video_metadata_for_sticker(
        storage: BaseStorage, file_id: UUID
) -> tuple[int, bool, bool, bool, int, int, int]:
    return await get_event_loop().run_in_executor(
        video_executor, _extract_video_metadata_for_sticker, await storage.documents.get_location(file_id)
    )


async def check_password_internal(password: UserPassword, check: InputCheckPasswordSRPBase | None) -> None:
    if password.password is None:
        return

    if check is None or not isinstance(check, InputCheckPasswordSRP):
        raise ErrorRpc(error_code=400, error_message="PASSWORD_HASH_INVALID")

    if (sess := await password.get_session()).id != check.srp_id:
        raise ErrorRpc(error_code=400, error_message="SRP_ID_INVALID")

    p, g = gen_safe_prime()

    u = sha256d(check.A + sess.pub_B())
    s_b = gmpy2.powmod(btoi(check.A) * gmpy2.powmod(btoi(password.password), btoi(u), p), btoi(sess.priv_b), p)
    k_b = sha256d(itob(s_b))

    M2 = sha256d(
        xor(sha256d(itob(p)), sha256d(itob(g)))
        + sha256d(password.salt1)
        + sha256d(password.salt2)
        + check.A
        + sess.pub_B()
        + k_b
    )

    if check.M1 != M2:
        raise ErrorRpc(error_code=400, error_message="PASSWORD_HASH_INVALID")


MANUAL_ENTITIES = (
    MessageEntityBold, MessageEntityItalic, MessageEntityCode, MessageEntityPre, MessageEntityTextUrl,
    MessageEntityUnderline, MessageEntityStrike, MessageEntityBankCard, MessageEntitySpoiler, MessageEntityBlockquote
)
BOUNDS_ERROR = ErrorRpc(error_code=400, error_message="ENTITY_BOUNDS_INVALID")


async def _validate_message_entities(
        text: str, entities: list[TLMessageEntityBase], user_id: int, u16_to_py: dict[int, int],
) -> list[dict]:
    if not entities:
        return []
    # NOTE: telegram stops processing entities completely after 100 entities
    entities = entities[:100]

    fetch_users: list[tuple[InputUserBase, int]] = []
    check_emojis: list[tuple[int, int]] = []

    result = []
    for idx, entity in enumerate(entities):
        if (idx % 64) == 0:
            await asyncio.sleep(0)

        start = u16_to_py.get(entity.offset)
        end = u16_to_py.get(entity.offset + entity.length)
        if start is None or end is None:
            raise BOUNDS_ERROR

        if isinstance(entity, MessageEntityPhone):
            if text[start] != "+":
                raise BOUNDS_ERROR
        elif isinstance(entity, InputMessageEntityMentionName):
            # TODO: make mentions limit configurable
            if len(fetch_users) > 50:
                continue
            fetch_users.append((entity.user_id, len(result)))
            entity = MessageEntityMentionName(offset=entity.offset, length=entity.length, user_id=0)
        elif isinstance(entity, MessageEntityCustomEmoji):
            check_emojis.append((entity.document_id, len(result)))
        elif not isinstance(entity, MANUAL_ENTITIES):
            continue

        result.append(entity.to_dict() | {"_": entity.tlid()})

    if fetch_users:
        auth_id = cast(int, request_ctx.get().auth_id)
        got_users = {user_id}
        users_ids = []
        for input_user, _ in fetch_users:
            if isinstance(input_user, InputUser):
                if not User.check_access_hash(user_id, auth_id, input_user.user_id, input_user.access_hash):
                    continue
                users_ids.append(input_user.user_id)
            # TODO: InputUserFromMessage

        if users_ids:
            got_users.update(await User.filter(id__in=users_ids, deleted=False).values_list("user_id", flat=True))

        for input_user, idx in reversed(fetch_users):
            # entity = cast(MessageEntityMentionName, result[idx])
            entity = result[idx]
            if isinstance(input_user, InputUserSelf):
                entity["user_id"] = user_id
            elif isinstance(input_user, (InputUser, InputUserFromMessage)):
                if input_user.user_id in got_users:
                    entity["user_id"] = input_user.user_id
                else:
                    del result[idx]

    if check_emojis:
        ids = {check_id for check_id, _ in check_emojis}
        files = {
            file.id: file
            for file in await File.filter(
                id__in=ids, type=FileType.DOCUMENT_EMOJI
            ).only("id", "stickerset_id", "sticker_alt")
        }

        for check_id, idx in reversed(check_emojis):
            off = result[idx]["offset"]
            ln = result[idx]["length"]

            if check_id not in files \
                    or files[check_id].stickerset_id is None \
                    or files[check_id].sticker_alt != text[u16_to_py[off]:u16_to_py[off+ln]]:
                del result[idx]
                continue

    return result


def _make_entity_u16_maps(text: str) -> tuple[list[int], dict[int, int]]:
    n = len(text)
    py_to_u16 = [0] * (n + 1)
    u16_to_py = {}

    u16 = 0
    for idx, char in enumerate(text):
        py_to_u16[idx] = u16
        u16_to_py[u16] = idx
        u16 += 2 if ord(char) > 0xFFFF else 1

    py_to_u16[n] = u16
    u16_to_py[u16] = n

    return py_to_u16, u16_to_py


def _span_to_offset_length(span: tuple[int, int], u8u16: list[int]) -> tuple[int, int, int]:
    start, end = span
    u16start = u8u16[start]
    u16end = u8u16[end]
    length = u16end - u16start
    return u16start, u16end, length


def _check_entity_inside_entity(entities: list[dict], u16start: int, u16end: int) -> bool:
    last = bisect.bisect_right(entities, u16start, key=lambda e: e["offset"])
    if last > 0:
        last_entity = entities[last - 1]
        if last_entity["offset"] + last_entity["length"] > u16start:
            return True

    next_ = bisect.bisect_left(entities, u16start, key=lambda e: e["offset"])
    if next_ < len(entities) - 1:
        next_entity = entities[next_ + 1]
        if u16end > next_entity["offset"]:
            return True

    return False


def _insert_entity_maybe(
        tlid: int, entities: list[dict], span: tuple[int, int], u8_to_u16: list[int],
) -> None:
    u16start, u16end, length = _span_to_offset_length(span, u8_to_u16)
    if _check_entity_inside_entity(entities, u16start, u16end):
        return

    entity = {
        "_": tlid,
        "offset": u16start,
        "length": length,
    }
    bisect.insort(entities, entity, key=lambda e: e["offset"])


async def process_message_entities(
        text: str | None, entities_to_check: list[TLMessageEntityBase] | None, user_id: int,
) -> list[dict] | None:
    if not text:
        return None

    py_to_u16, u16_to_py = _make_entity_u16_maps(text)

    if entities_to_check:
        entities = await _validate_message_entities(text, entities_to_check, user_id, u16_to_py)
    else:
        entities = []

    entities.sort(key=lambda e: e["offset"])

    for span in find_urls(text, require_scheme=False):
        await sleep(0)
        _insert_entity_maybe(MessageEntityUrl.tlid(), entities, span, py_to_u16)

    for pattern, tlid in (
            (EMAIL_REGEX, MessageEntityEmail.tlid()),
            (USERNAME_MENTION_REGEX, MessageEntityMention.tlid()),
            (BOT_COMMAND_REGEX, MessageEntityBotCommand.tlid()),
            (HASHTAG_REGEX, MessageEntityHashtag.tlid()),
            (CASHTAG_REGEX, MessageEntityCashtag.tlid()),
    ):
        for entity in pattern.finditer(text):
            await sleep(0)
            _insert_entity_maybe(tlid, entities, entity.span(), py_to_u16)

    return entities


def is_username_valid(username: str) -> bool:
    return 5 <= len(username) <= 32 and USERNAME_REGEX.match(username) is not None


def validate_username(username: str) -> None:
    if not is_username_valid(username):
        raise ErrorRpc(error_code=400, error_message="USERNAME_INVALID")


def telegram_hash(ids: Iterable[int | str], bits: Literal[32, 64]) -> int:
    result_hash = 0
    for id_to_hash in ids:
        result_hash ^= result_hash >> 21
        result_hash ^= result_hash << 35
        result_hash ^= result_hash >> 4
        if isinstance(id_to_hash, int):
            result_hash += id_to_hash
        elif isinstance(id_to_hash, str):
            result_hash += Long.read_bytes(md5(id_to_hash.encode("utf8")).digest()[:8])

    result_hash &= ((2 << bits - 1) - 1)

    if bits == 32:
        return ctypes.c_int32(result_hash).value
    elif bits == 64:
        return ctypes.c_int64(result_hash).value
    else:
        raise Unreachable


async def process_reply_markup(reply_markup: ReplyMarkup | None, user: User) -> ReplyMarkup | None:
    if reply_markup is None:
        return None
    if not user.bot:
        raise ErrorRpc(error_code=400, error_message="REPLY_MARKUP_INVALID")

    if isinstance(reply_markup, ReplyKeyboardHide):
        return reply_markup
    if isinstance(reply_markup, ReplyKeyboardForceReply):
        if reply_markup.placeholder is not None and len(reply_markup.placeholder) > 64:
            reply_markup.placeholder = reply_markup.placeholder[:64]
        return reply_markup

    if isinstance(reply_markup, ReplyKeyboardMarkup):
        is_inline = False
        if reply_markup.placeholder is not None and len(reply_markup.placeholder) > 64:
            reply_markup.placeholder = reply_markup.placeholder[:64]
    elif isinstance(reply_markup, ReplyInlineMarkup):
        is_inline = True
    else:
        raise Unreachable

    if not reply_markup.rows:
        # TODO: or raise error?
        return None

    # TODO: keyboardButtonSwitchInline (only inline)
    # TODO: keyboardButtonGame (only inline)
    # TODO: keyboardButtonBuy (only inline)
    # TODO: inputKeyboardButtonUrlAuth (only inline)
    # TODO: keyboardButtonWebView
    # TODO: keyboardButtonSimpleWebView
    # TODO: KeyboardButtonRequestGeoLocation (only not-inline)

    processed_rows = []
    total_buttons = 0
    max_row_idx = (100 if is_inline else 300) - 1
    max_col_idx = (8 if is_inline else 12) - 1

    for row_idx, row_to_process in enumerate(reply_markup.rows):
        if total_buttons % 10 == 0:
            await sleep(0)
        processed_rows.append(row := KeyboardButtonRow(buttons=[]))
        for col_idx, button in enumerate(row_to_process.buttons):
            if len(button.text) > 32:
                button.text = button.text[:32]

            if isinstance(button, KeyboardButtonUrl):
                if not is_inline:
                    raise ErrorRpc(error_code=400, error_message="BUTTON_TYPE_INVALID")
                parsed = urlparse(button.url)
                if parsed.scheme not in ("tg", "http", "https") or not parsed.netloc:
                    raise ErrorRpc(error_code=400, error_message="BUTTON_URL_INVALID")
            elif isinstance(button, KeyboardButtonCallback):
                if not is_inline:
                    raise ErrorRpc(error_code=400, error_message="BUTTON_TYPE_INVALID")
                if not button.data or len(button.data) > 64:
                    raise ErrorRpc(error_code=400, error_message="BUTTON_DATA_INVALID")
            elif isinstance(button, InputKeyboardButtonUserProfile):
                if not is_inline:
                    raise ErrorRpc(error_code=400, error_message="BUTTON_TYPE_INVALID")
                peer_type, peer_target_id = Peer.type_and_id_from_input_raise(
                    user.id, button.user_id, "BUTTON_USER_INVALID"
                )
                if peer_type is not PeerType.USER:
                    raise ErrorRpc(error_code=400, error_message="BUTTON_USER_INVALID")
                # TODO: use has_access_to_bulk?
                if not await PrivacyRule.has_access_to(user, peer_target_id, PrivacyRuleKeyType.FORWARDS):
                    raise ErrorRpc(error_code=400, error_message="BUTTON_USER_PRIVACY_RESTRICTED")
                button = KeyboardButtonUserProfile(text=button.text, user_id=peer_target_id)
            elif isinstance(button, KeyboardButtonCopy):
                if not is_inline:
                    raise ErrorRpc(error_code=400, error_message="BUTTON_TYPE_INVALID")
                if not button.copy_text or len(button.copy_text) > 256:
                    raise ErrorRpc(error_code=400, error_message="BUTTON_COPY_TEXT_INVALID")
            elif isinstance(button, (KeyboardButton, KeyboardButtonRequestPhone, KeyboardButtonRequestPoll)) \
                    and is_inline:
                raise ErrorRpc(error_code=400, error_message="BUTTON_TYPE_INVALID")
            elif isinstance(button, InputKeyboardButtonRequestPeer):
                if is_inline:
                    raise ErrorRpc(error_code=400, error_message="BUTTON_TYPE_INVALID")
                button = KeyboardButtonRequestPeer(
                    text=button.text,
                    button_id=button.button_id,
                    peer_type=button.peer_type,
                    max_quantity=button.max_quantity,
                )
            else:
                raise ErrorRpc(error_code=400, error_message="BUTTON_TYPE_INVALID")

            row.buttons.append(button)
            total_buttons += 1
            if col_idx >= max_col_idx or total_buttons >= 300:
                break

        if row_idx >= max_row_idx or total_buttons >= 300:
            break

    reply_markup.rows = processed_rows
    return reply_markup


async def get_chat_or_channel_from_peer(
        user_id: int, peer: InputPeers, allow_migrated_chat: bool = False,
) -> Chat | Channel:
    peer_type, peer_target_id = Peer.type_and_id_from_input_raise(user_id, peer)
    if peer_type is PeerType.CHAT:
        query = Chat.filter(id=peer_target_id, deleted=False)
        if not allow_migrated_chat:
            query = query.filter(migrated=False)
        chat_or_channel = await query.get_or_none()
    elif peer_type is PeerType.CHANNEL:
        chat_or_channel = await Channel.get_or_none(id=peer_target_id, deleted=False)
    else:
        raise ErrorRpc(error_code=400, error_message="PEER_ID_INVALID")
    if chat_or_channel is None:
        raise ErrorRpc(error_code=400, error_message="PEER_ID_INVALID")
    return chat_or_channel


IP_REGEX = re.compile(r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}")


async def is_url_disallowed(url: str) -> bool:
    parsed = urlparse(url)

    loop = asyncio.get_running_loop()
    result = await loop.getaddrinfo(parsed.netloc.split(":")[0], None, family=socket.AF_UNSPEC)
    addresses_to_check = {addr[4][0] for addr in result}
    for address in addresses_to_check:
        if not APP_CONFIG.url_previews.is_ip_allowed(address):
            return True

    return False


async def extract_url_metadata(url: str) -> UrlMetadataDict:
    if await is_url_disallowed(url):
        return {}

    target = WebpageMetaTarget()
    parser = lxml.etree.HTMLPullParser(target=target)
    loop = asyncio.get_running_loop()

    try:
        # TODO: check redirects for local addresses
        async with (
            AsyncClient(headers={"User-Agent": "PiltoverBot"}, follow_redirects=True, timeout=15) as client,
            client.stream("GET", url) as resp
        ):
            if resp.status_code >= 400 or "text/html" not in resp.headers.get("Content-Type", ""):
                return {}

            final_url = resp.url

            num = 1
            async for chunk in resp.aiter_bytes(32 * 1024):
                await loop.run_in_executor(url_metadata_executor, parser.feed, chunk)
                if target.should_stop() or num >= 4:
                    break
                num += 1
    except RequestError:
        return {}

    meta = target.get_parsed_meta()
    meta["final_url"] = final_url
    return meta

