from tortoise.expressions import Subquery
from tortoise.transactions import in_transaction

import piltover.app.utils.updates_manager as upd
from piltover.app.handlers.messages.sending import send_message_internal
from piltover.context import request_ctx
from piltover.db.enums import PrivacyRuleKeyType, FileType, PeerType, MessageType
from piltover.db.models import User, UserPhoto, Peer, PrivacyRule, Bot, Contact, File, UploadingFileBase
from piltover.enums import ReqHandlerFlags
from piltover.exceptions import ErrorRpc
from piltover.tl import InputPhoto, InputPhotoEmpty, PhotoEmpty, LongVector, InputFile, InputFileBig, \
    MessageActionSuggestProfilePhoto
from piltover.tl.base import InputUser as TLInputUserBase, Photo as TLPhotoBase
from piltover.tl.functions.photos import GetUserPhotos, UploadProfilePhoto, DeletePhotos, UpdateProfilePhoto, \
    UploadContactProfilePhoto
from piltover.tl.types.photos import Photos, Photo as PhotosPhoto, PhotosSlice
from piltover.worker import MessageHandler

handler = MessageHandler("photos")


@handler.on_request(GetUserPhotos, ReqHandlerFlags.DONT_FETCH_USER)
async def get_user_photos(request: GetUserPhotos, user_id: int) -> Photos | PhotosSlice:
    peer = await Peer.query_from_input_user_or_raise(user_id, request.user_id).select_related("user__username")

    if not await PrivacyRule.has_access_to(user_id, peer.user, PrivacyRuleKeyType.PROFILE_PHOTO):
        return Photos(photos=[], users=[])

    limit = min(100, max(request.limit, 1))
    photos_query = UserPhoto.filter(user=peer.user, fallback=False).select_related("file").only(*UserPhoto.ONLY_FIELDS)

    photos: list[UserPhoto] = []
    if request.offset < 0:
        photos_query_neg = photos_query
        if request.max_id:
            photos_query_neg = photos_query.filter(id__gte=request.max_id)
        photos.extend(reversed(await photos_query_neg.limit(limit).order_by("id")))
        limit -= len(photos)
    elif request.offset > 0:
        photos_query = photos_query.offset(request.offset)

    if request.max_id:
        photos_query = photos_query.filter(id__lt=request.max_id)

    if limit:
        photos.extend(await photos_query.limit(limit).order_by("-id"))

    photos_total = await UserPhoto.filter(user=peer.user, fallback=False).count()
    photos_tl: list[TLPhotoBase] = [photo.to_tl() for photo in photos]
    users_tl = [await peer.user.to_tl()]

    if photos_total >= len(photos):
        return PhotosSlice(
            count=photos_total,
            photos=photos_tl,
            users=users_tl,
        )

    return Photos(
        photos=photos_tl,
        users=users_tl,
    )


async def _current_user_or_bot(input_bot: TLInputUserBase | None, user: User) -> User:
    if input_bot is None:
        return user

    peer = await Peer.query_from_input_user_or_raise(user.id, input_bot, error_message="BOT_INVALID")
    if peer.type is not PeerType.USER or not peer.user.bot:
        raise ErrorRpc(error_code=400, error_message="BOT_INVALID")
    if not await Bot.filter(owner=user, bot=peer.user).exists():
        raise ErrorRpc(error_code=400, error_message="BOT_INVALID")
    return peer.user


@handler.on_request(UploadProfilePhoto)
async def upload_profile_photo(request: UploadProfilePhoto, user: User):
    if not isinstance(request.file, (InputFile, InputFileBig)):
        raise ErrorRpc(error_code=400, error_message="PHOTO_FILE_MISSING")

    target_user = await _current_user_or_bot(request.bot, user)

    uploaded_file = await UploadingFileBase.get_from_input(user.id, request.file)
    if uploaded_file is None:
        raise ErrorRpc(error_code=400, error_message="INPUT_FILE_INVALID")
    if uploaded_file.mime is None or not uploaded_file.mime.startswith("image/"):
        raise ErrorRpc(error_code=400, error_message="INPUT_FILE_INVALID")

    storage = request_ctx.get().storage
    file = await uploaded_file.finalize_upload(storage, "image/png", file_type=FileType.PHOTO, profile_photo=True)
    async with in_transaction():
        if target_user.bot:
            await UserPhoto.filter(user=target_user).delete()
            request.fallback = False
        elif not request.fallback:
            await UserPhoto.filter(user=target_user).update(current=False)
        elif request.fallback:
            await UserPhoto.filter(user=target_user, fallback=True).delete()

        photo = await UserPhoto.create(
            current=not request.fallback,
            fallback=request.fallback,
            file=file,
            user=target_user,
        )

        user.version += 1
        await user.save(update_fields=["version"])

    await upd.update_user(target_user)

    return PhotosPhoto(
        photo=photo.to_tl(),
        users=[],
    )


@handler.on_request(DeletePhotos, ReqHandlerFlags.BOT_NOT_ALLOWED)
async def delete_photos(request: DeletePhotos, user: User) -> list[int]:
    deleted = LongVector()

    ids = [photo.id for photo in request.id if isinstance(photo, InputPhoto)]
    if not ids:
        return deleted

    async with in_transaction():
        photos = await UserPhoto.select_for_update().filter(
            user=user, file_id__in=ids,
        ).values_list("id", "file_id", "current")
        if not photos:
            return deleted

        actual_ids = []
        deleted_file_ids = []
        need_new_current = False
        for photo_id, file_id, current in photos:
            actual_ids.append(photo_id)
            deleted_file_ids.append(file_id)
            need_new_current = need_new_current or current

        await UserPhoto.filter(id__in=actual_ids).delete()

        if need_new_current:
            await UserPhoto.filter(id=Subquery(
                UserPhoto.filter(user=user).order_by("-id").first().values_list("id", flat=True)
            )).update(current=True)
            user.version += 1
            await user.save(update_fields=["version"])

    deleted.extend(deleted_file_ids)
    await upd.update_user(user)

    return deleted


@handler.on_request(UpdateProfilePhoto)
async def update_profile_photo(request: UpdateProfilePhoto, user: User) -> PhotosPhoto:
    target_user = await _current_user_or_bot(request.bot, user)
    if request.fallback and target_user.bot:
        raise ErrorRpc(error_code=400, error_message="BOT_FALLBACK_UNSUPPORTED")

    photo = None
    async with in_transaction():
        if isinstance(request.id, InputPhotoEmpty):
            await UserPhoto.filter(user=target_user, fallback=request.fallback).delete()
        else:
            file = await File.from_input(
                user.id, request.id.id, request.id.access_hash, request.id.file_reference, FileType.PHOTO,
            )
            if file is None:
                raise ErrorRpc(error_code=404, error_message="PHOTO_ID_INVALID")
            if request.fallback:
                await UserPhoto.filter(user=target_user, fallback=True).delete()
                await UserPhoto.create(user=target_user, fallback=True, current=False, file=file)
            elif (photo := await UserPhoto.get_or_none(file_id=file.id, user_id=target_user.id)) is not None:
                await UserPhoto.filter(user=target_user).update(current=False)
                photo.current = True
                photo.fallback = False
                await photo.save(update_fields=["current", "fallback"])
            else:
                await UserPhoto.filter(user=target_user).update(current=False)
                photo = await UserPhoto.create(user_id=target_user.id, file=file, current=True)

            target_user.version += 1
            await target_user.save(update_fields=["version"])

    await upd.update_user(target_user)

    return PhotosPhoto(
        photo=photo.to_tl() if photo else PhotoEmpty(id=0),
        users=[],
    )


@handler.on_request(UploadContactProfilePhoto, ReqHandlerFlags.BOT_NOT_ALLOWED | ReqHandlerFlags.DONT_FETCH_USER)
async def upload_contact_profile_photo(request: UploadContactProfilePhoto, user_id: int) -> PhotosPhoto:
    if not request.save and not request.suggest:
        raise ErrorRpc(error_code=400, error_message="NEED_ACTION_MISSING")

    peer_type, peer_user_id = Peer.type_and_id_from_input_raise(user_id, request.user_id)
    if peer_type is not PeerType.USER:
        raise ErrorRpc(error_code=400, error_message="USER_ID_INVALID")

    contact = await Contact.get_or_none(owner_id=user_id, target_id=peer_user_id).select_related("target")
    if contact is None:
        raise ErrorRpc(error_code=400, error_message="CONTACT_MISSING")

    if contact.target.bot:
        request.suggest = False
    if not request.save and not request.suggest:
        raise ErrorRpc(error_code=400, error_message="NEED_ACTION_MISSING")

    photo = None
    if request.file is not None:
        if not isinstance(request.file, (InputFile, InputFileBig)):
            raise ErrorRpc(error_code=400, error_message="INPUT_FILE_INVALID")

        uploaded_file = await UploadingFileBase.get_from_input(user_id, request.file)
        if uploaded_file is None:
            raise ErrorRpc(error_code=400, error_message="INPUT_FILE_INVALID")
        if uploaded_file.mime is None or not uploaded_file.mime.startswith("image/"):
            raise ErrorRpc(error_code=400, error_message="INPUT_FILE_INVALID")

        storage = request_ctx.get().storage
        photo = await uploaded_file.finalize_upload(storage, "image/png", file_type=FileType.PHOTO, profile_photo=True)

        if request.save:
            contact.personal_photo = photo
            await contact.save(update_fields=["personal_photo_id"])
        if request.suggest:
            user = await User.get(id=user_id).only("id", "bot")
            peer, _ = await Peer.get_or_create(owner_id=user_id, user=contact.target, defaults={"type": PeerType.USER})
            peer.owner = user
            peer.user = contact.target
            await send_message_internal(
                user, peer, None, None, False, author=user_id, type=MessageType.SERVICE_SUGGEST_PHOTO,
                extra_info=MessageActionSuggestProfilePhoto(photo=photo.to_tl_photo()).write(),
            )
    else:
        if request.suggest:
            raise ErrorRpc(error_code=400, error_message="NEED_ACTION_MISSING")

        contact.personal_photo = None
        await contact.save(update_fields=["personal_photo_id"])

    # TODO: send update(s)?

    return PhotosPhoto(
        photo=photo.to_tl_photo() if photo is not None else PhotoEmpty(id=0),
        users=[],
    )
