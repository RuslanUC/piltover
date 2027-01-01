import gzip
import json
from asyncio import sleep
from base64 import b85encode
from time import time
from typing import cast
from uuid import UUID

from fastrand import xorshift128plus_bytes
from loguru import logger
from tortoise.expressions import Q, F
from tortoise.transactions import in_transaction

import piltover.app.utils.updates_manager as upd
from piltover.app.utils.utils import telegram_hash, get_image_dims, resize_photo, extract_video_metadata_for_sticker
from piltover.config import APP_CONFIG
from piltover.context import request_ctx
from piltover.db.enums import FileType, StickerSetType, PeerType
from piltover.db.models import Stickerset, File, InstalledStickerset, StickersetThumb, RecentSticker, FavedSticker, \
    User, Peer
from piltover.enums import ReqHandlerFlags
from piltover.exceptions import ErrorRpc, Unreachable
from piltover.tl import Long, StickerSetCovered, StickerSetNoCovered, InputStickerSetItem, InputDocument, \
    InputStickerSetEmpty, InputStickerSetID, InputStickerSetShortName, MaskCoords, InputDocumentEmpty, \
    Document, TLObjectVector, InputStickerSetPremiumGifts, StickerSet, InputStickerSetItem_133
from piltover.tl.functions.messages import GetMyStickers, GetStickerSet, GetAllStickers, InstallStickerSet, \
    UninstallStickerSet, ReorderStickerSets, GetArchivedStickers, ToggleStickerSets, GetRecentStickers, \
    ClearRecentStickers, SaveRecentSticker, FaveSticker, GetFavedStickers, GetCustomEmojiDocuments, GetEmojiStickers
from piltover.tl.functions.stickers import CreateStickerSet, CheckShortName, ChangeStickerPosition, RenameStickerSet, \
    DeleteStickerSet, ChangeSticker, AddStickerToSet, ReplaceSticker, RemoveStickerFromSet, SetStickerSetThumb
from piltover.tl.types.messages import StickerSet as MessagesStickerSet, MyStickers, StickerSetNotModified, \
    AllStickers, AllStickersNotModified, StickerSetInstallResultSuccess, StickerSetInstallResultArchive, \
    ArchivedStickers, RecentStickers, RecentStickersNotModified, FavedStickers, FavedStickersNotModified
from piltover.utils.emoji import purely_emoji
from piltover.worker import MessageHandler

handler = MessageHandler("messages.stickers")


ord_a = ord("a")
ord_z = ord("z")
ord_0 = ord("0")
ord_9 = ord("9")
allowed_mimes = ["image/png", "image/webp", "video/webm", "application/x-tgsticker"]
set_types_to_mimes = {
    StickerSetType.STATIC: ("image/png", "image/webp"),
    StickerSetType.ANIMATED: ("application/x-tgsticker",),
    StickerSetType.VIDEO: ("video/webm",),
}


@handler.on_request(CheckShortName, ReqHandlerFlags.BOT_NOT_ALLOWED)
async def check_stickerset_short_name(request: CheckShortName, prefix: str = "") -> bool:
    if not request.short_name or len(request.short_name) > 64:
        raise ErrorRpc(error_code=400, error_message=f"{prefix}SHORT_NAME_INVALID")

    short_name = request.short_name.lower()
    if ord(short_name[0]) < ord_a or ord(short_name[0]) > ord_z:
        raise ErrorRpc(error_code=400, error_message=f"{prefix}SHORT_NAME_INVALID")

    if not all(ord_0 <= ord(char) <= ord_9 or ord_a <= ord(char) <= ord_z or char == "_" for char in short_name) \
            or "__" in short_name:
        raise ErrorRpc(error_code=400, error_message=f"{prefix}SHORT_NAME_INVALID")

    if await Stickerset.filter(short_name=short_name).exists():
        raise ErrorRpc(error_code=400, error_message=f"{prefix}SHORT_NAME_OCCUPIED")

    return True


# https://core.telegram.org/stickers

async def validate_png_webp(file: File, is_emoji: bool) -> None:
    if file.size > 512 * 1024:
        raise ErrorRpc(error_code=400, error_message="STICKER_FILE_INVALID")

    if file.width is None or file.height is None:
        storage = request_ctx.get().storage
        dims = await get_image_dims(storage, file.physical_id)
        if dims is None:
            raise ErrorRpc(error_code=400, error_message="STICKER_PNG_NOPNG")

        file.width, file.height = dims
        file.needs_save = True

    dims = (file.width, file.height)

    if is_emoji:
        if dims != (100, 100):
            raise ErrorRpc(error_code=400, error_message="STICKER_PNG_DIMENSIONS")
        return

    if 512 not in dims or any(dim > 512 for dim in dims):
        raise ErrorRpc(error_code=400, error_message="STICKER_PNG_DIMENSIONS")


async def _validate_tgs_layer_items(items: list, shapes: bool = True) -> bool:
    if not items:
        return True

    for item in items:
        await sleep(0)
        if item.get("ty") in ("rp", "sr", "mm", "gs"):
            return False

        if shapes and not await _validate_tgs_layer_items(item.get("id"), False):
            return False

    return True


async def _validate_tgs_layers(layers: list) -> bool:
    if not layers:
        return True

    for layer in layers:
        await sleep(0)
        if bool(layer.get("ddd")) or layer.get("sr") != 1 or layer.get("tm") is not None \
                or layer.get("ty") in (1, 2, 5) or layer.get("hasMask") or layer.get("maskProperties") is not None \
                or layer.get("tt") is not None or layer.get("ao") == 1 or layer.get("ef") is not None:
            return False

        if not await _validate_tgs_layer_items(layer.get("shapes")):
            return False

    return True


async def _validate_tgs(file: File) -> None:
    if file.size > 64 * 1024:
        raise ErrorRpc(error_code=400, error_message="STICKER_FILE_INVALID")

    storage = request_ctx.get().storage
    data = await storage.documents.get_part(file.physical_id, 0, 64 * 1024)
    if data is None:
        raise ErrorRpc(error_code=400, error_message="STICKER_TGS_NOTGS")
    try:
        data = gzip.decompress(data)
        tgs = json.loads(data)
    except (gzip.BadGzipFile, json.JSONDecodeError):
        raise ErrorRpc(error_code=400, error_message="STICKER_TGS_NOTGS")  # noqa: B904

    try:
        # TODO: if stickerset is emojis, does size need to be 100x100 in tgs?
        if tgs["tgs"] != "1" or tgs["fr"] != 60 or tgs["w"] != 512 or tgs["h"] != 512 or (tgs["op"] - tgs["ip"]) > 180\
                or bool(tgs.get("ddd")):
            raise ErrorRpc(error_code=400, error_message="STICKER_TGS_NOTGS")

        assets = tgs.get("assets") or []
        for asset in assets:
            if not await _validate_tgs_layers(asset["layers"]):
                raise ErrorRpc(error_code=400, error_message="STICKER_TGS_NOTGS")

        if not await _validate_tgs_layers(tgs["layers"]):
            raise ErrorRpc(error_code=400, error_message="STICKER_TGS_NOTGS")
    except (TypeError, ValueError, KeyError):
        raise ErrorRpc(error_code=400, error_message="STICKER_TGS_NOTGS")  # noqa: B904

    # https://github.com/TelegramMessenger/bodymovin-extension/commit/2e1dd0517a8d8346afe9fbd88cda235c4afe2c64#diff-dab7e98d55cf2baf67bc546b9d3b17846f2ef57f99eedc32d110f3f620292cbc
    # TODO: validate "Objects must not leave the canvas."
    # TODO: validate "All animations must be looped."


async def validate_webm(file: File, is_emoji: bool) -> None:
    if file.size > 256 * 1024:
        raise ErrorRpc(error_code=400, error_message="STICKER_VIDEO_BIG")

    storage = request_ctx.get().storage
    info = await extract_video_metadata_for_sticker(storage, file.physical_id)
    duration, has_video, has_audio, is_vp9, _, _, framerate = info
    if duration > 3 or has_audio or not has_video or not is_vp9 or framerate > 30:
        raise ErrorRpc(error_code=400, error_message="STICKER_VIDEO_BIG")

    dims = (file.width, file.height)

    if is_emoji:
        if dims != (100, 100):
            raise ErrorRpc(error_code=400, error_message="STICKER_GIF_DIMENSIONS")
        return

    if 512 not in dims or any(dim > 512 for dim in dims):
        raise ErrorRpc(error_code=400, error_message="STICKER_GIF_DIMENSIONS")


async def _get_sticker_files(
        stickers: list[InputStickerSetItem | InputStickerSetItem_133], user_id: int,
        default_type: StickerSetType | None, is_emoji: bool,
) -> tuple[dict[int, File], StickerSetType]:
    if not stickers:
        raise Unreachable

    files_q = Q()
    base_q = Q(type__in=[FileType.DOCUMENT_STICKER, FileType.DOCUMENT], mime_type__in=allowed_mimes, stickerset=None)
    ids = set()

    auth_id = cast(int, request_ctx.get().auth_id)

    for input_sticker in stickers:
        emoji = input_sticker.emoji.strip()
        if not emoji or not purely_emoji(emoji):
            raise ErrorRpc(error_code=400, error_message="STICKER_EMOJI_INVALID")

        input_doc = input_sticker.document
        if not isinstance(input_doc, InputDocument):
            raise ErrorRpc(error_code=400, error_message="STICKER_FILE_INVALID")
        valid, const = File.is_file_ref_valid(input_doc.file_reference, user_id, input_doc.id)
        if not valid:
            raise ErrorRpc(error_code=400, error_message="STICKER_FILE_INVALID")

        if const:
            files_q |= Q(
                id=input_doc.id,
                constant_access_hash=input_doc.access_hash,
                constant_file_ref=UUID(bytes=input_doc.file_reference[12:]),
            )
        else:
            if not File.check_access_hash(user_id, auth_id, input_doc.id, input_doc.access_hash):
                raise ErrorRpc(error_code=400, error_message="STICKER_FILE_INVALID")
            ids.add(input_doc.id)

    if ids:
        files_q |= Q(id__in=ids)

    files = await File.filter(base_q & files_q)
    if not files:
        raise ErrorRpc(error_code=400, error_message="STICKER_FILE_INVALID")

    files_by_id = {file.id: file for file in files}

    if default_type is not None:
        set_type = default_type
    else:
        file = files[0]
        if file.mime_type in ("image/png", "image/webp"):
            set_type = StickerSetType.STATIC
        elif file.mime_type == "video/webm":
            set_type = StickerSetType.VIDEO
        elif file.mime_type == "application/x-tgsticker":
            set_type = StickerSetType.ANIMATED
        else:
            raise ErrorRpc(error_code=400, error_message="STICKER_FILE_INVALID")

    for input_sticker in stickers:
        file = files_by_id.get(input_sticker.document.id)
        if file is None:
            raise ErrorRpc(error_code=400, error_message="STICKER_FILE_INVALID")

        if file.mime_type not in set_types_to_mimes[set_type]:
            raise ErrorRpc(error_code=400, error_message="STICKER_FILE_INVALID")

        if file.mime_type in ("image/png", "image/webp"):
            await validate_png_webp(file, is_emoji)
        elif file.mime_type == "video/webm":
            await validate_webm(file, is_emoji)
        elif file.mime_type == "application/x-tgsticker":
            await _validate_tgs(file)
        else:
            raise ErrorRpc(error_code=400, error_message="STICKER_FILE_INVALID")

    return files_by_id, set_type


async def _get_sticker_thumb(input_doc: InputDocument, user_id: int, set_type: StickerSetType, is_emoji: bool) -> File:
    file = await File.from_input(
        user_id, input_doc.id, input_doc.access_hash, input_doc.file_reference, FileType.DOCUMENT, allowed_mimes,
        Q(stickerset=None),
    )

    if file is None:
        raise ErrorRpc(error_code=400, error_message="STICKER_FILE_INVALID")

    if file.mime_type not in set_types_to_mimes[set_type]:
        raise ErrorRpc(error_code=400, error_message="STICKER_THUMB_PNG_NOPNG")

    if file.mime_type in ("image/png", "image/webp"):
        await validate_png_webp(file, is_emoji)
    elif file.mime_type == "video/webm":
        await validate_webm(file, True)
    elif file.mime_type == "application/x-tgsticker":
        await _validate_tgs(file)
    else:
        raise ErrorRpc(error_code=400, error_message="STICKER_THUMB_PNG_NOPNG")

    return file


async def make_sticker_from_file(
        file: File, stickerset: Stickerset, pos: int, alt: str, mask: bool, mask_coords: MaskCoords | None,
        is_static: bool, is_webm: bool, create: bool = True,
) -> File:
    photo_sizes = file.photo_sizes
    mime_type = file.mime_type
    filename = file.filename
    file_id = file.physical_id
    file_size = file.size
    if is_static:
        mime_type = "image/webp"
        storage = request_ctx.get().storage
        file_id = UUID(bytes=xorshift128plus_bytes(16))
        photo_sizes = await resize_photo(
            storage, file.physical_id, is_document=True, sizes="m", out_format="WEBP",
            force_sizes=(100,) if stickerset.emoji else None, new_file_id=file_id, new_as_document=True,
        )
        file_size = photo_sizes[0]["size"]
        if filename is not None:
            filename += ".webp"
        else:
            filename = "sticker.webp"
    if is_webm:
        if filename is not None:
            filename += ".webm"
        else:
            filename = "sticker.webm"

    # TODO: generate photo_path

    has_coords = mask and not stickerset.emoji and mask_coords
    new_file = File(
        physical_id=file_id,
        created_at=int(time()),
        mime_type=mime_type,
        size=file_size,
        type=FileType.DOCUMENT_STICKER if not stickerset.emoji else FileType.DOCUMENT_EMOJI,
        constant_access_hash=Long.read_bytes(xorshift128plus_bytes(8)),
        constant_file_ref=UUID(bytes=xorshift128plus_bytes(16)),
        filename=filename,
        width=file.width,
        height=file.height,
        duration=file.duration,
        nosound=file.nosound,
        photo_sizes=photo_sizes,
        photo_stripped=None,
        photo_path=file.photo_path,
        stickerset=stickerset,
        sticker_pos=pos,
        sticker_alt=alt.strip(),
        sticker_mask=mask and not stickerset.emoji,
        sticker_mask_coords=b85encode(mask_coords.serialize()).decode("utf8") if has_coords else None,
    )

    if create:
        await new_file.save(force_create=True)

    return new_file


async def _make_stickerset_thumb_from_file(file: File) -> File:
    return await File.create(
        physical_id=file.physical_id,
        created_at=file.created_at,
        mime_type=file.mime_type,
        size=file.size,
        type=FileType.DOCUMENT,
        constant_access_hash=Long.read_bytes(xorshift128plus_bytes(8)),
        constant_file_ref=UUID(bytes=xorshift128plus_bytes(16)),
        filename=file.filename,
        width=file.width,
        height=file.height,
        duration=file.duration,
        nosound=file.nosound,
        photo_sizes=file.photo_sizes,
    )


@handler.on_request(CreateStickerSet, ReqHandlerFlags.DONT_FETCH_USER)
async def create_sticker_set(request: CreateStickerSet, user_id: int) -> MessagesStickerSet:
    if not request.title or len(request.title) > 64:
        raise ErrorRpc(error_code=400, error_message="PACK_TITLE_INVALID")

    short_name = request.short_name.lower()

    owner_id = user_id
    managed_by_bot_id = None

    user = await User.get(id=user_id).select_related("username").only(
        "id", "bot", "username__id", "username__username"
    )
    if user.bot:
        if user.username is None or not short_name.endswith(f"_by_{user.username.username}"):
            raise ErrorRpc(error_code=400, error_message="PACK_SHORT_NAME_INVALID")

        peer_type, peer_target_id = Peer.type_and_id_from_input_raise(user_id, request.user_id)
        if peer_type != PeerType.USER:
            raise ErrorRpc(error_code=400, error_message="USER_ID_INVALID")
        owner_id = peer_target_id
        managed_by_bot_id = user_id

    await check_stickerset_short_name(CheckShortName(short_name=short_name), "PACK_")

    if not request.stickers:
        raise ErrorRpc(error_code=400, error_message="STICKERS_EMPTY")
    if len(request.stickers) > 120:
        raise ErrorRpc(error_code=400, error_message="STICKERS_TOO_MUCH")

    files, set_type = await _get_sticker_files(request.stickers, user_id, None, request.emojis)

    files_to_save = [file for file in files.values() if file.needs_save]
    if files_to_save:
        await File.bulk_update(files_to_save, fields=["width", "height"])

    stickerset = await Stickerset.create(
        title=request.title,
        short_name=short_name,
        type=set_type,
        emoji=request.emojis,
        owner=None,
        managed_by_bot_id=managed_by_bot_id,
    )

    if isinstance(request.thumb, InputDocument):
        try:
            thumb_file = await _get_sticker_thumb(request.thumb, user_id, set_type, request.emojis)
        except Exception:
            await stickerset.delete()
            raise

        thumb_new_file = await _make_stickerset_thumb_from_file(thumb_file)
        stickerset._thumb = await StickersetThumb.create(set=stickerset, file=thumb_new_file)
    else:
        stickerset._thumb = None

    files_to_create = []
    for idx, input_sticker in enumerate(request.stickers):
        file = files[input_sticker.document.id]
        is_static = file.mime_type.startswith("image/")
        is_webm = file.mime_type == "video/webm"
        files_to_create.append(await make_sticker_from_file(
            file, stickerset, idx, input_sticker.emoji, request.masks, input_sticker.mask_coords, is_static, is_webm,
            False,
        ))

    try:
        await File.bulk_create(files_to_create)
    except Exception as e:
        logger.opt(exception=e).error("Failed to create stickerset files")
        await stickerset.delete()
        raise

    all_stickers = await stickerset.documents_query()
    stickerset.owner_id = owner_id
    stickerset.hash = telegram_hash(stickerset.gen_for_hash(all_stickers), 32)
    stickerset.stickers_count = len(all_stickers)
    await stickerset.save(update_fields=["owner_id", "hash", "stickers_count"])

    await InstalledStickerset.create(set=stickerset, user_id=owner_id)
    await upd.new_stickerset(owner_id, stickerset)

    return await stickerset.to_tl_messages(user_id)


async def _get_sticker_with_set(
        sticker: InputDocument | InputDocumentEmpty, user_id: int, select_related: tuple[str, ...] = (),
) -> tuple[File, Stickerset]:
    if not isinstance(sticker, InputDocument):
        raise ErrorRpc(error_code=400, error_message="STICKER_INVALID")

    file = await File.from_input(
        user_id, sticker.id, sticker.access_hash, sticker.file_reference, FileType.DOCUMENT_STICKER,
        add_query=Q(stickerset__owner_id=user_id, stickerset__managed_by_bot_id=user_id, join_type=Q.OR),
        select_related=("stickerset", *select_related),
    )

    if file is None:
        raise ErrorRpc(error_code=400, error_message="STICKER_INVALID")

    return file, cast(Stickerset, file.stickerset)


@handler.on_request(ChangeStickerPosition, ReqHandlerFlags.DONT_FETCH_USER)
async def change_sticker_position(request: ChangeStickerPosition, user_id: int) -> MessagesStickerSet:
    file, stickerset = await _get_sticker_with_set(
        request.sticker, user_id, select_related=("stickerset__thumb", "stickerset__thumb__file"),
    )

    min_pos = 0
    max_pos = await stickerset.documents_query().count() - 1
    new_pos = max(min_pos, min(max_pos, request.position))
    old_pos = cast(int, file.sticker_pos)

    if old_pos == new_pos:
        return await stickerset.to_tl_messages(user_id)

    # if sticker position is, for example, 5, new position is 10 and there is 15 stickers, then we need to:
    #  1) subtract 1 from stickers with positions 6-10 (current_pos + 1, new_pos)
    #  2) change sticker position from 5 to 10
    # if sticker position is, for example, 10, new position is 5 and there is 15 stickers, then we need to:
    #  1) add 1 to stickers with positions 5-9 (new_pos, current_pos - 1)
    #  2) change sticker position from 10 to 5

    file.sticker_pos = new_pos
    if new_pos > old_pos:
        update_query = File.filter(
            stickerset=stickerset, sticker_pos__gt=old_pos, sticker_pos__lte=new_pos,
        ).update(sticker_pos=F("sticker_pos") - 1)
    else:
        update_query = File.filter(
            stickerset=stickerset, sticker_pos__gte=new_pos, sticker_pos__lt=old_pos,
        ).update(sticker_pos=F("sticker_pos") + 1)

    async with in_transaction():
        await update_query
        await file.save(update_fields=["sticker_pos"])

    stickerset.hash = telegram_hash(stickerset.gen_for_hash(await stickerset.documents_query()), 32)
    await stickerset.save(update_fields=["hash"])

    return await stickerset.to_tl_messages(user_id)


@handler.on_request(RenameStickerSet, ReqHandlerFlags.DONT_FETCH_USER)
async def rename_stickerset(request: RenameStickerSet, user_id: int) -> MessagesStickerSet:
    auth_id = cast(int, request_ctx.get().auth_id)
    stickerset = await Stickerset.from_input(user_id, auth_id, request.stickerset, True)
    if stickerset is None or (stickerset.owner_id != user_id and stickerset.managed_by_bot_id != user_id):
        raise ErrorRpc(error_code=400, error_message="STICKERSET_INVALID")

    if not request.title or len(request.title) > 64:
        raise ErrorRpc(error_code=400, error_message="STICKERSET_INVALID")

    stickerset.title = request.title
    stickerset.hash = telegram_hash(stickerset.gen_for_hash(await stickerset.documents_query()), 32)
    await stickerset.save(update_fields=["title", "hash"])

    return await stickerset.to_tl_messages(user_id)


@handler.on_request(DeleteStickerSet, ReqHandlerFlags.DONT_FETCH_USER)
async def delete_stickerset(request: DeleteStickerSet, user_id: int) -> bool:
    auth_id = cast(int, request_ctx.get().auth_id)
    if (q := Stickerset.from_input_q(user_id, auth_id, request.stickerset)) is None:
        raise ErrorRpc(error_code=400, error_message="STICKERSET_INVALID")
    stickerset = await Stickerset.get_or_none(q).only("id", "owner_id")
    if stickerset is None or (stickerset.owner_id != user_id and stickerset.managed_by_bot_id != user_id):
        raise ErrorRpc(error_code=400, error_message="STICKERSET_INVALID")

    async with in_transaction():
        await Stickerset.filter(id=stickerset.id).update(
            deleted=True, owner_id=None, managed_by_bot_id=None, short_name=None,
        )
        await File.filter(stickerset_id=stickerset.id).update(stickerset_id=None)

    return True


async def _make_covered_list(user_id: int, sets: list[Stickerset]) -> list[StickerSetCovered | StickerSetNoCovered]:
    sets_ids = [sset.id for sset in sets]
    covers = {file.stickerset_id: file for file in await File.filter(stickerset_id__in=sets_ids, sticker_pos=0)}

    result = []
    for stickerset in sets:
        if stickerset.id in covers:
            covers[stickerset.id].stickerset = stickerset
            result.append(StickerSetCovered(
                set=await stickerset.to_tl(user_id),
                cover=covers[stickerset.id].to_tl_document(),
            ))
        else:
            result.append(StickerSetNoCovered(
                set=await stickerset.to_tl(user_id),
            ))

    return result


@handler.on_request(GetMyStickers, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def get_my_stickers(request: GetMyStickers, user_id: int) -> MyStickers:
    limit = max(1, min(50, request.limit))
    id_filter = Q(id__lt=request.offset_id) if request.offset_id else Q()
    stickersets = await Stickerset.filter(
        id_filter, owner_id=user_id,
    ).order_by("-id").limit(limit).select_related("thumb", "thumb__file")

    return MyStickers(
        sets=await _make_covered_list(user_id, stickersets),
        count=await Stickerset.filter(owner_id=user_id).count(),
    )


@handler.on_request(ChangeSticker, ReqHandlerFlags.DONT_FETCH_USER)
async def change_sticker(request: ChangeSticker, user_id: int) -> MessagesStickerSet:
    file, stickerset = await _get_sticker_with_set(request.sticker, user_id)

    update_fields = []

    if request.emoji is not None and request.emoji != file.sticker_alt:
        file.sticker_alt = request.emoji
        update_fields.append("sticker_alt")

    if request.mask_coords is not None and request.mask_coords != file.sticker_mask_coords_tl \
            and stickerset.masks and file.sticker_is_mask:
        file.sticker_mask_coords = b85encode(request.mask_coords.serialize()).decode("utf8")
        update_fields.append("sticker_mask_coords")

    # TODO: keywords

    if not update_fields:
        return await stickerset.to_tl_messages(user_id)

    await file.save(update_fields=update_fields)

    stickerset.hash = telegram_hash(stickerset.gen_for_hash(await stickerset.documents_query()), 32)
    await stickerset.save(update_fields=["hash"])

    return await stickerset.to_tl_messages(user_id)


@handler.on_request(GetStickerSet, ReqHandlerFlags.DONT_FETCH_USER)
async def get_stickerset(request: GetStickerSet, user_id: int) -> MessagesStickerSet | StickerSetNotModified:
    if isinstance(request.stickerset, InputStickerSetPremiumGifts):
        return MessagesStickerSet(
            set=StickerSet(
                id=1000000000,
                access_hash=1,
                title="WebZ crashes without this stickerset",
                short_name="__webz_dont_crash__",
                official=True,
                count=0,
                hash=1,
            ),
            packs=[],
            keywords=[],  # TODO: add support for keywords
            documents=[],
        )

    auth_id = cast(int, request_ctx.get().auth_id)
    stickerset = await Stickerset.from_input(user_id, auth_id, request.stickerset, True)
    if stickerset is None:
        raise ErrorRpc(error_code=406, error_message="STICKERSET_INVALID")

    if request.hash != 0 and request.hash == stickerset.hash:
        return StickerSetNotModified()

    return await stickerset.to_tl_messages(user_id)


@handler.on_request(AddStickerToSet, ReqHandlerFlags.DONT_FETCH_USER)
async def add_sticker_to_set(request: AddStickerToSet, user_id: int) -> MessagesStickerSet:
    auth_id = cast(int, request_ctx.get().auth_id)
    stickerset = await Stickerset.from_input(user_id, auth_id, request.stickerset, True)
    if stickerset is None or (stickerset.owner_id != user_id and stickerset.managed_by_bot_id != user_id):
        raise ErrorRpc(error_code=406, error_message="STICKERSET_INVALID")

    files, _ = await _get_sticker_files([request.sticker], user_id, stickerset.type, stickerset.emoji)
    file = files[request.sticker.document.id]

    count = await File.filter(stickerset=stickerset).count()
    if count >= 120:
        raise ErrorRpc(error_code=400, error_message="STICKERS_TOO_MUCH")

    is_static = file.mime_type.startswith("image/")
    is_webm = file.mime_type == "video/webm"
    await make_sticker_from_file(
        file, stickerset, count, request.sticker.emoji, stickerset.masks, request.sticker.mask_coords, is_static,
        is_webm,
    )

    await Stickerset.filter(id=stickerset.id).update(
        hash=telegram_hash(stickerset.gen_for_hash(await stickerset.documents_query()), 32),
        stickers_count=F("stickers_count") + 1,
    )
    await stickerset.refresh_from_db(["hash", "stickers_count"])

    return await stickerset.to_tl_messages(user_id)


@handler.on_request(ReplaceSticker, ReqHandlerFlags.DONT_FETCH_USER)
async def replace_sticker(request: ReplaceSticker, user_id: int) -> MessagesStickerSet:
    old_file, stickerset = await _get_sticker_with_set(request.sticker, user_id)

    files, _ = await _get_sticker_files([request.new_sticker], user_id, stickerset.type, stickerset.emoji)
    file = files[request.new_sticker.document.id]

    old_pos = cast(int, old_file.sticker_pos)

    old_file.stickerset = None
    old_file.sticker_pos = None
    await old_file.save(update_fields=["stickerset_id", "sticker_pos"])

    is_static = file.mime_type.startswith("image/")
    is_webm = file.mime_type == "video/webm"
    await make_sticker_from_file(
        file, stickerset, old_pos, request.new_sticker.emoji, stickerset.masks,
        request.new_sticker.mask_coords, is_static, is_webm,
    )

    stickerset.hash = telegram_hash(stickerset.gen_for_hash(await stickerset.documents_query()), 32)
    await stickerset.save(update_fields=["hash"])

    return await stickerset.to_tl_messages(user_id)


@handler.on_request(RemoveStickerFromSet, ReqHandlerFlags.DONT_FETCH_USER)
async def remove_sticker_from_set(request: RemoveStickerFromSet, user_id: int) -> MessagesStickerSet:
    file, stickerset = await _get_sticker_with_set(request.sticker, user_id)

    async with in_transaction():
        await file.delete()
        await File.filter(
            stickerset=stickerset, sticker_pos__gt=file.sticker_pos,
        ).update(sticker_pos=F("sticker_pos") - 1)

    await Stickerset.filter(id=stickerset.id).update(
        hash=telegram_hash(stickerset.gen_for_hash(await stickerset.documents_query()), 32),
        stickers_count=F("stickers_count") - 1,
    )
    await stickerset.refresh_from_db(["hash", "stickers_count"])

    return await stickerset.to_tl_messages(user_id)


@handler.on_request(GetAllStickers, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def get_all_stickers(request: GetAllStickers, user_id: int) -> AllStickers | AllStickersNotModified:
    sets = await InstalledStickerset.filter(user_id=user_id, archived=False, set__deleted=False, set__emoji=False)\
        .order_by("pos", "-installed_at")\
        .select_related("set", "set__thumb", "set__thumb__file")
    sets_hash = telegram_hash((stickerset.set.id for stickerset in sets), 64)

    if request.hash != 0 and sets_hash == request.hash:
        return AllStickersNotModified()

    return AllStickers(
        hash=sets_hash,
        sets=[
            await stickerset.set.to_tl(user_id)
            for stickerset in sets
        ]
    )


@handler.on_request(InstallStickerSet, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def install_stickerset(
        request: InstallStickerSet, user_id: int,
) -> StickerSetInstallResultSuccess | StickerSetInstallResultArchive:
    auth_id = cast(int, request_ctx.get().auth_id)
    stickerset = await Stickerset.from_input(user_id, auth_id, request.stickerset, True)
    if stickerset is None:
        raise ErrorRpc(error_code=406, error_message="STICKERSET_INVALID")

    installed, created = await InstalledStickerset.get_or_create(set=stickerset, user_id=user_id, defaults={
        "archived": request.archived,
    })
    if not created and installed.archived != request.archived:
        installed.archived = request.archived
        await installed.save(update_fields=["archived"])

    # TODO: archive unused stickersets so maximum number of InstalledStickerset
    #  would be 25 (?, what is the telegram's limit)

    await upd.new_stickerset(user_id, stickerset)

    if installed.archived:
        return StickerSetInstallResultArchive(
            sets=await _make_covered_list(user_id, [stickerset]),
        )

    return StickerSetInstallResultSuccess()


@handler.on_request(UninstallStickerSet, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def uninstall_stickerset(request: UninstallStickerSet, user_id: int) -> bool:
    auth_id = cast(int, request_ctx.get().auth_id)
    if (q := Stickerset.from_input_q(user_id, auth_id, request.stickerset)) is None:
        raise ErrorRpc(error_code=406, error_message="STICKERSET_INVALID")
    stickerset = await Stickerset.get_or_none(q).only("id")
    if stickerset is None:
        raise ErrorRpc(error_code=406, error_message="STICKERSET_INVALID")

    if await InstalledStickerset.filter(set_id=stickerset.id, user_id=user_id).delete():
        await upd.update_stickersets(user_id)

    return True


@handler.on_request(ReorderStickerSets, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def reorder_sticker_sets(request: ReorderStickerSets, user_id: int) -> bool:
    sets = await InstalledStickerset.filter(
        user_id=user_id, archived=False, set__deleted=False,
    ).order_by("pos", "-installed_at")
    by_ids = {
        installed.set_id: installed
        for installed in sets
    }

    new_order = []
    new_order_ids = set()
    for set_id in request.order:
        if (stickerset := by_ids.get(set_id)) is None:
            continue
        new_order_ids.add(stickerset.id)
        stickerset.pos = len(new_order)
        new_order.append(stickerset)

    for left_set in sets:
        if left_set.id in new_order_ids:
            continue
        left_set.pos = len(new_order)
        new_order.append(left_set)

    await InstalledStickerset.bulk_update(new_order, fields=["pos"])

    await upd.update_stickersets_order(user_id, [installed.set.id for installed in new_order])

    return True


@handler.on_request(GetArchivedStickers, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def get_archived_stickers(request: GetArchivedStickers, user_id: int) -> ArchivedStickers:
    limit = max(1, min(50, request.limit))
    id_filter = Q(set_id__lt=request.offset_id) if request.offset_id else Q()
    installed_sets = await InstalledStickerset.filter(id_filter, user_id=user_id, archived=True, set__deleted=False)\
        .select_related("set")\
        .order_by("-set_id")\
        .limit(limit)

    return ArchivedStickers(
        count=await InstalledStickerset.filter(user_id=user_id, archived=True, set__deleted=False).count(),
        sets=await _make_covered_list(user_id, [installed.set for installed in installed_sets])
    )


@handler.on_request(ToggleStickerSets, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def toggle_sticker_sets(request: ToggleStickerSets, user_id: int) -> bool:
    if not request.uninstall and not request.archive and not request.unarchive:
        return True
    if not request.stickersets:
        return True

    sets_q = Q()

    for input_set in request.stickersets:
        if isinstance(input_set, InputStickerSetEmpty):
            continue
        if isinstance(input_set, InputStickerSetID):
            sets_q |= Q(set_id=input_set.id, set__access_hash=input_set.access_hash, set__deleted=False)
        if isinstance(input_set, InputStickerSetShortName):
            sets_q |= Q(set__short_name=input_set.short_name.lower(), set__deleted=False)

        # TODO: support other InputStickerSet* constructors

    sets = await InstalledStickerset.filter(sets_q, user_id=user_id)
    if not sets:
        return True

    changed_sets = []

    if request.uninstall:
        await InstalledStickerset.filter(id__in=[installed.id for installed in sets]).delete()
    elif request.archive:
        for installed in sets:
            if not installed.archived:
                installed.archived = True
                changed_sets.append(installed)
    elif request.unarchive:
        for installed in sets:
            if installed.archived:
                installed.archived = False
                changed_sets.append(installed)

    if changed_sets:
        await InstalledStickerset.bulk_update(changed_sets, fields=["archived"])

    if request.uninstall or changed_sets:
        await upd.update_stickersets(user_id)

    return True


@handler.on_request(SetStickerSetThumb, ReqHandlerFlags.DONT_FETCH_USER)
async def set_stickerset_thumb(request: SetStickerSetThumb, user_id: int) -> MessagesStickerSet:
    auth_id = cast(int, request_ctx.get().auth_id)
    stickerset = await Stickerset.from_input(user_id, auth_id, request.stickerset)
    if stickerset is None or (stickerset.owner_id != user_id and stickerset.managed_by_bot_id != user_id):
        raise ErrorRpc(error_code=406, error_message="STICKERSET_INVALID")

    if request.thumb is None:
        raise ErrorRpc(error_code=406, error_message="STICKER_THUMB_PNG_NOPNG")

    if isinstance(request.thumb, InputDocumentEmpty):
        await StickersetThumb.filter(set=stickerset).delete()
        stickerset._thumb = None
    elif isinstance(request.thumb, InputDocument):
        thumb_file = await _get_sticker_thumb(request.thumb, user_id, stickerset.type, stickerset.emoji)
        thumb_new_file = await _make_stickerset_thumb_from_file(thumb_file)
        thumb, _ = await StickersetThumb.update_or_create(set=stickerset, defaults={"file_id": thumb_new_file.id})
        thumb.file = thumb_new_file
        stickerset._thumb = thumb
    else:
        raise Unreachable

    return await stickerset.to_tl_messages(user_id)


@handler.on_request(GetRecentStickers, ReqHandlerFlags.DONT_FETCH_USER | ReqHandlerFlags.BOT_NOT_ALLOWED)
async def get_recent_stickers(request: GetRecentStickers, user_id: int) -> RecentStickers | RecentStickersNotModified:
    if request.attached:
        return RecentStickers(hash=0, packs=[], stickers=[], dates=[])

    query = RecentSticker.filter(
        user_id=user_id,
    ).order_by("-used_at").limit(APP_CONFIG.recent_stickers_limit)
    ids = await query.values_list("id", flat=True)

    stickers_hash = telegram_hash(ids, 64)
    if stickers_hash and request.hash and stickers_hash == request.hash:
        return RecentStickersNotModified()

    stickers = []
    dates = []

    for recent in await query.select_related("sticker"):
        stickers.append(recent.sticker.to_tl_document())
        dates.append(int(recent.used_at.timestamp()))

    return RecentStickers(
        hash=stickers_hash,
        packs=[],
        stickers=stickers,
        dates=dates,
    )


@handler.on_request(ClearRecentStickers, ReqHandlerFlags.DONT_FETCH_USER | ReqHandlerFlags.BOT_NOT_ALLOWED)
async def clear_recent_stickers(request: ClearRecentStickers, user_id: int) -> bool:
    if request.attached:
        return True

    await RecentSticker.filter(user_id=user_id).delete()
    await upd.update_stickersets(user_id)

    return True


@handler.on_request(SaveRecentSticker, ReqHandlerFlags.DONT_FETCH_USER | ReqHandlerFlags.BOT_NOT_ALLOWED)
async def save_recent_stickers(request: SaveRecentSticker, user_id: int) -> bool:
    if request.attached:
        return True

    doc = request.id
    if not isinstance(doc, InputDocument):
        raise ErrorRpc(error_code=400, error_message="STICKER_ID_INVALID")

    if request.unsave:
        await RecentSticker.filter(user_id=user_id, sticker_id=doc.id).delete()
        await upd.update_recent_stickers(user_id)
        return True

    sticker = await File.from_input(
        user_id, doc.id, doc.access_hash, doc.file_reference, FileType.DOCUMENT_STICKER,
        add_query=Q(stickerset__not=None),
    )

    if sticker is None:
        raise ErrorRpc(error_code=400, error_message="STICKER_ID_INVALID")

    await RecentSticker.update_time_or_create(user_id, sticker)
    await upd.update_recent_stickers(user_id)

    return True


@handler.on_request(FaveSticker, ReqHandlerFlags.DONT_FETCH_USER | ReqHandlerFlags.BOT_NOT_ALLOWED)
async def fave_sticker(request: FaveSticker, user_id: int) -> bool:
    doc = request.id
    if not isinstance(doc, InputDocument):
        raise ErrorRpc(error_code=400, error_message="STICKER_ID_INVALID")

    if request.unfave:
        if await FavedSticker.filter(user_id=user_id, sticker_id=doc.id).delete():
            await upd.update_faved_stickers(user_id)
        return True

    sticker = await File.from_input(
        user_id, doc.id, doc.access_hash, doc.file_reference, FileType.DOCUMENT_STICKER,
        add_query=Q(stickerset__not=None),
    )

    if sticker is None:
        raise ErrorRpc(error_code=400, error_message="STICKER_ID_INVALID")

    await FavedSticker.update_time_or_create(user_id, sticker)
    await upd.update_faved_stickers(user_id)

    return True


@handler.on_request(GetFavedStickers, ReqHandlerFlags.DONT_FETCH_USER | ReqHandlerFlags.BOT_NOT_ALLOWED)
async def get_faved_stickers(request: GetFavedStickers, user_id: int) -> FavedStickers | FavedStickersNotModified:
    query = FavedSticker.filter(
        user_id=user_id,
    ).order_by("-faved_at").limit(APP_CONFIG.faved_stickers_limit)
    ids = await query.values_list("id", flat=True)

    stickers_hash = telegram_hash(ids, 64)
    if stickers_hash and request.hash and stickers_hash == request.hash:
        return FavedStickersNotModified()

    return FavedStickers(
        hash=stickers_hash,
        packs=[],
        stickers=[
            faved.sticker.to_tl_document()
            for faved in await query.select_related("sticker", "sticker__stickerset")
        ],
    )


@handler.on_request(GetCustomEmojiDocuments, ReqHandlerFlags.DONT_FETCH_USER)
async def get_custom_emoji_documents(request: GetCustomEmojiDocuments) -> list[Document]:
    files = await File.filter(id__in=request.document_id[:250], type=FileType.DOCUMENT_EMOJI)
    return TLObjectVector(
        file.to_tl_document()
        for file in files
    )


@handler.on_request(GetEmojiStickers, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def get_emoji_stickers(request: GetEmojiStickers, user_id: int) -> AllStickers | AllStickersNotModified:
    sets = await InstalledStickerset.filter(user_id=user_id, archived=False, set__deleted=False, set__emoji=True)\
        .order_by("pos", "-installed_at")\
        .select_related("set", "set__thumb")
    sets_hash = telegram_hash((stickerset.set.id for stickerset in sets), 64)

    if sets_hash == request.hash:
        return AllStickersNotModified()

    return AllStickers(
        hash=sets_hash,
        sets=[
            await stickerset.set.to_tl(user_id)
            for stickerset in sets
        ]
    )


# working with stickersets:
# TODO: GetStickers
