from __future__ import annotations

from pathlib import Path
from time import time
from typing import TYPE_CHECKING, cast
from uuid import UUID

from fastrand import xorshift128plus_bytes
from loguru import logger
from tortoise.expressions import Q, Subquery

from piltover.app.utils.utils import telegram_hash
from piltover.config import APP_CONFIG, SYSTEM_CONFIG
from piltover.db.enums import SystemObjectType, FileType, StickerSetOfficialType, StickerSetType, EmojiGroupCategory, \
    EmojiGroupType
from piltover.exceptions import Unreachable
from piltover.tl import Long, BaseThemeClassic, BaseThemeDay, BaseThemeNight, BaseThemeArctic, BaseThemeTinted
from piltover.db.models import File

if TYPE_CHECKING:
    from piltover.app.app import ArgsNamespace


async def _upload_doc(data_dir: Path, base_dir: Path, idx: int, doc: dict, file_type: FileType) -> File:
    from datetime import datetime, UTC

    from piltover.tl.types import DocumentAttributeImageSize, DocumentAttributeSticker, DocumentAttributeFilename, \
        DocumentAttributeCustomEmoji
    from piltover.db.models import SystemObjectId
    from piltover.app.utils.utils import PHOTOSIZE_TO_INT

    cls_name_to_cls = {
        "types.DocumentAttributeImageSize": DocumentAttributeImageSize,
        "types.DocumentAttributeSticker": DocumentAttributeSticker,
        "types.DocumentAttributeCustomEmoji": DocumentAttributeCustomEmoji,
        "types.DocumentAttributeFilename": DocumentAttributeFilename,
    }

    ext = doc["mime_type"].split("/")[-1]
    base_files_dir = base_dir / "files"

    photo_path = None
    for thumb in doc["thumbs"]:
        if thumb["_"] != "types.PhotoPathSize" or thumb["_"] != "j":
            continue
        with open(base_files_dir / f"{doc['id']}-{idx}-thumb-j.bin", "rb") as f:  # noqa: ASYNC230
            photo_path = f.read()
        break

    checksum = telegram_hash((doc["id"], doc["date"], doc["size"]), 64)

    system_obj, created = await SystemObjectId.get_or_create(
        type=SystemObjectType.FILE,
        original_id=doc["id"],
        defaults={
            "checksum": 0,
        },
    )
    if not created and system_obj.checksum == checksum and system_obj.our_file_id is not None:
        logger.info(f"File \"{doc['id']}\" already exists")
        return await system_obj.our_file

    stickerset = None
    sticker_pos = None
    sticker_alt = None

    for attribute in doc["attributes"]:
        is_sticker = attribute["_"] == "types.DocumentAttributeSticker"
        is_emoji = attribute["_"] == "types.DocumentAttributeCustomEmoji"
        if is_sticker:
            file_type = FileType.DOCUMENT_STICKER
        elif is_emoji:
            file_type = FileType.DOCUMENT_EMOJI
        else:
            continue

        sticker_pos = idx
        sticker_alt = attribute["alt"]

        if attribute["stickerset"]["_"] == "types.InputStickerSetID":
            stickerset_obj = await SystemObjectId.get_or_none(
                type=SystemObjectType.STICKERSET, original_id=attribute["stickerset"]["id"]
            ).select_related("our_stickerset")
            if stickerset_obj is not None:
                stickerset = stickerset_obj.our_stickerset

    file = File(
        created_at=datetime.fromtimestamp(doc["date"], UTC),
        mime_type=doc["mime_type"],
        size=doc["size"],
        type=file_type,
        photo_path=photo_path,
        photo_sizes=[],
        constant_access_hash=Long.read_bytes(xorshift128plus_bytes(8)),
        constant_file_ref=UUID(bytes=xorshift128plus_bytes(16)),
        stickerset=stickerset,
        sticker_pos=sticker_pos,
        sticker_alt=sticker_alt,
    )
    file.parse_attributes_from_tl([
        cls_name_to_cls[attr.pop("_")](**attr)
        for attr in doc["attributes"]
    ])
    await file.save()

    photos_dir = data_dir / "photos"
    docs_dir = data_dir / "documents"

    with (
        open(base_files_dir / f"{doc['id']}-{idx}.{ext}", "rb") as f_in,  # noqa: ASYNC230
        open(docs_dir / f"{file.physical_id}", "wb") as f_out  # noqa: ASYNC230
    ):
        f_out.write(f_in.read())

    for thumb in doc["thumbs"]:
        if thumb["_"] != "types.PhotoSize":
            continue
        width = PHOTOSIZE_TO_INT[thumb["type"]]
        with (
            open(base_files_dir / f"{doc['id']}-{idx}-thumb-{thumb['type']}.{ext}", "rb") as f_in,  # noqa: ASYNC230
            open(photos_dir / f"{file.physical_id}-{width}", "wb") as f_out,  # noqa: ASYNC230
        ):
            f_out.write(f_in.read())

        file.photo_sizes.append({
            "type_": thumb["type"],
            "w": thumb["w"],
            "h": thumb["h"],
            "size": thumb["size"],
        })

    await file.save(update_fields=["photo_sizes"])

    system_obj.our_file = file
    system_obj.checksum = checksum
    await system_obj.save(update_fields=["our_file_id", "checksum"])

    return file


async def _create_reactions(args: ArgsNamespace) -> None:
    reactions_dir = args.reactions_dir
    reactions_files_dir = reactions_dir / "files"
    if not reactions_dir.exists() or not reactions_files_dir.exists():
        return

    from os import listdir
    import json

    from piltover.db.models import Reaction

    logger.info("Creating (or updating) reactions...")
    for reaction_file in listdir(reactions_dir):
        if not reaction_file.endswith(".json") or not reaction_file.split(".")[0].isdigit():
            continue

        try:
            reaction_index = int(reaction_file.split(".")[0])
        except ValueError:
            continue

        with open(reactions_dir / reaction_file) as f:  # noqa: ASYNC230
            reaction_info = json.load(f)

        defaults = {"title": reaction_info["title"], "reaction": reaction_info["reaction"]}

        for doc_name in (
                "static_icon", "appear_animation", "select_animation", "activate_animation", "effect_animation",
                "around_animation", "center_icon",
        ):
            if doc_name not in reaction_info:
                continue
            defaults[doc_name] = await _upload_doc(
                SYSTEM_CONFIG.data_dir, reactions_dir, reaction_index, reaction_info[doc_name],
                FileType.DOCUMENT_STICKER,
            )

        reaction, created = await Reaction.get_or_create(
            reaction_id=Reaction.reaction_to_uuid(reaction_info["reaction"]), defaults=defaults,
        )
        if created:
            logger.info(
                f"Created reaction \"{reaction.title}\" (\"{reaction.reaction}\" / \"{reaction_info['reaction']}\")"
            )
        else:
            logger.info(
                f"Updating reaction \"{reaction.title}\" (\"{reaction.reaction}\" / \"{reaction_info['reaction']}\")"
            )
            await reaction.update_from_dict(defaults).save()


async def _create_chat_themes(args: ArgsNamespace) -> None:
    chat_themes_dir = args.chat_themes_dir
    chat_themes_files_dir = chat_themes_dir / "files"
    if not chat_themes_dir.exists() or not chat_themes_files_dir.exists():
        return

    from os import listdir
    import json

    from piltover.db.models import Theme, ThemeSettings, Wallpaper, WallpaperSettings, BaseTheme

    logger.info("Creating (or updating) chat themes...")
    for chat_theme_file in listdir(chat_themes_dir):
        if not chat_theme_file.endswith(".json") or not chat_theme_file.split(".")[0].isdigit():
            continue

        try:
            theme_index = int(chat_theme_file.split(".")[0])
        except ValueError:
            continue

        with open(chat_themes_dir / chat_theme_file) as f:  # noqa: ASYNC230
            theme_info = json.load(f)

        defaults = {
            "creator": None,
            "title": theme_info["title"],
            "for_chat": theme_info["for_chat"],
            "emoticon": theme_info["emoticon"],
            "document": None,  # TODO: can chat themes have documents?
        }

        theme, created = await Theme.get_or_create(slug=theme_info["slug"], defaults=defaults)

        base_theme_name_to_tl = {
            "types.BaseThemeClassic": BaseThemeClassic(),
            "types.BaseThemeDay": BaseThemeDay(),
            "types.BaseThemeNight": BaseThemeNight(),
            "types.BaseThemeTinted": BaseThemeTinted(),
            "types.BaseThemeArctic": BaseThemeArctic(),
        }

        await ThemeSettings.filter(theme=theme).delete()
        for settings_json in theme_info["settings"]:
            message_colors = settings_json["message_colors"] or []

            wallpaper = None
            if settings_json.get("wallpaper"):
                wp = settings_json["wallpaper"]

                wallpaper_settings = await WallpaperSettings.create(
                    blur=wp["settings"]["blur"],
                    motion=wp["settings"]["motion"],
                    background_color=wp["settings"]["background_color"],
                    second_background_color=wp["settings"]["second_background_color"],
                    third_background_color=wp["settings"]["third_background_color"],
                    fourth_background_color=wp["settings"]["fourth_background_color"],
                    intensity=wp["settings"]["intensity"],
                    rotation=wp["settings"]["rotation"],
                    emoticon=wp["settings"].get("emoticon"),
                )

                wp_defaults = {
                    "creator": None,
                    "pattern": wp["pattern"],
                    "dark": wp["dark"],
                    "document": None,
                    "settings": wallpaper_settings,
                }

                if wp["document"]:
                    wp_defaults["document"] = await _upload_doc(
                        SYSTEM_CONFIG.data_dir, chat_themes_dir, theme_index, wp["document"], FileType.DOCUMENT,
                    )

                wallpaper, wp_created = await Wallpaper.get_or_create(slug=wp["slug"], defaults=wp_defaults)
                if not wp_created:
                    wallpaper.settings = wallpaper_settings
                    await wallpaper.update_from_dict(wp_defaults).save()

            await ThemeSettings.create(
                theme=theme,
                base_theme=BaseTheme.from_tl(base_theme_name_to_tl[settings_json["base_theme"]["_"]]),
                accent_color=settings_json["accent_color"],
                outbox_accent_color=settings_json.get("outbox_accent_color"),
                message_colors_animated=settings_json["message_colors_animated"],
                message_color_1=message_colors[0] if len(message_colors) > 0 else None,
                message_color_2=message_colors[1] if len(message_colors) > 1 else None,
                message_color_3=message_colors[2] if len(message_colors) > 2 else None,
                message_color_4=message_colors[3] if len(message_colors) > 3 else None,
                wallpaper=wallpaper,
            )

        if created:
            logger.info(f"Created theme \"{theme.title}\" ")
        else:
            logger.info(f"Updating reaction \"{theme.title}\"")
            await theme.update_from_dict(defaults).save()


async def _create_or_update_peer_color(
        is_profile: bool,
        color1: int,
        color2: int | None,
        color3: int | None,
        color4: int | None,
        color5: int | None,
        color6: int | None,
        dark_color1: int | None,
        dark_color2: int | None,
        dark_color3: int | None,
        dark_color4: int | None,
        dark_color5: int | None,
        dark_color6: int | None,
        hidden: bool,
        color_id: int,
) -> None:
    from piltover.db.models import PeerColorOption

    peer_color, created = await PeerColorOption.get_or_create(
        is_profile=is_profile,
        color1=color1,
        color2=color2,
        color3=color3,
        color4=color4,
        color5=color5,
        color6=color6,
        dark_color1=dark_color1,
        dark_color2=dark_color2,
        dark_color3=dark_color3,
        dark_color4=dark_color4,
        dark_color5=dark_color5,
        dark_color6=dark_color6,
        defaults={"hidden": hidden}
    )

    if not created:
        peer_color.hidden = hidden
        await peer_color.save(update_fields=["hidden"])

    if created:
        logger.info(f"Created accent color \"{color_id}\" ")
    else:
        logger.info(f"Updated accent color \"{color_id}\" ")


async def _create_peer_colors(colors_dir: Path) -> None:
    accent_dir = colors_dir / "accent"
    profile_dir = colors_dir / "profile"
    if not colors_dir.exists() or not accent_dir.exists() or not profile_dir.exists():
        return

    from os import listdir
    import json

    from piltover.db.models import PeerColorOption

    for color_id in range(6 + 1):
        await PeerColorOption.get_or_create(id=color_id, defaults={"is_profile": False, "color1": 0})

    logger.info("Creating (or updating) peer accent colors...")
    for accent_file in listdir(accent_dir):
        if not accent_file.endswith(".json") or not accent_file.split(".")[0].isdigit():
            continue

        with open(accent_dir / accent_file) as f:  # noqa: ASYNC230
            color_info = json.load(f)

        colors = color_info["colors"]["colors"]
        color1 = colors[0]
        color2 = colors[1] if len(colors) > 1 else None
        color3 = colors[2] if len(colors) > 2 else None
        color4 = color5 = color6 = None

        dark_colors = color_info["dark_colors"]["colors"] if color_info.get("dark_colors") else None
        dark_color1 = dark_colors[0] if dark_colors else None
        dark_color2 = dark_colors[1] if dark_colors and len(dark_colors) > 1 else None
        dark_color3 = dark_colors[2] if dark_colors and len(dark_colors) > 2 else None
        dark_color4 = dark_color5 = dark_color6 = None

        await _create_or_update_peer_color(
            is_profile=False,
            color1=color1,
            color2=color2,
            color3=color3,
            color4=color4,
            color5=color5,
            color6=color6,
            dark_color1=dark_color1,
            dark_color2=dark_color2,
            dark_color3=dark_color3,
            dark_color4=dark_color4,
            dark_color5=dark_color5,
            dark_color6=dark_color6,
            hidden=color_info.get("hidden", False),
            color_id=color_info["color_id"],
        )

    logger.info("Creating (or updating) peer profile colors...")
    for profile_file in listdir(profile_dir):
        if not profile_file.endswith(".json") or not profile_file.split(".")[0].isdigit():
            continue

        with open(profile_dir / profile_file) as f:  # noqa: ASYNC230
            color_info = json.load(f)

        colors = color_info["colors"]
        color1 = colors["palette_colors"][0]
        color2 = colors["palette_colors"][1] if len(colors["palette_colors"]) > 1 else None
        color3 = colors["bg_colors"][0]
        color4 = colors["bg_colors"][1] if len(colors["bg_colors"]) > 1 else None
        color5 = colors["story_colors"][0]
        color6 = colors["story_colors"][1]

        dark_colors = color_info["colors"] if color_info.get("dark_colors") else None
        dark_color1 = dark_colors["palette_colors"][0] if dark_colors else None
        dark_color2 = dark_colors["palette_colors"][1] if dark_colors and len(colors["palette_colors"]) > 1 else None
        dark_color3 = dark_colors["bg_colors"][0] if dark_colors else None
        dark_color4 = dark_colors["bg_colors"][1] if dark_colors and len(colors["bg_colors"]) > 1 else None
        dark_color5 = dark_colors["story_colors"][0] if dark_colors else None
        dark_color6 = dark_colors["story_colors"][1] if dark_colors else None

        await _create_or_update_peer_color(
            is_profile=True,
            color1=color1,
            color2=color2,
            color3=color3,
            color4=color4,
            color5=color5,
            color6=color6,
            dark_color1=dark_color1,
            dark_color2=dark_color2,
            dark_color3=dark_color3,
            dark_color4=dark_color4,
            dark_color5=dark_color5,
            dark_color6=dark_color6,
            hidden=color_info.get("hidden", False),
            color_id=color_info["color_id"],
        )


async def _create_system_user() -> None:
    logger.info("Creating system user...")

    from piltover.db.models import User, Username

    sys_user, _ = await User.update_or_create(id=777000, defaults={
        "phone_number": "42777",
        "first_name": APP_CONFIG.name,
        "system": True,
    })

    username_norm = APP_CONFIG.system_user_username.lower()
    await Username.filter(Q(user=sys_user) | Q(username=username_norm)).delete()
    await Username.create(user=sys_user, username=username_norm, username_display=APP_CONFIG.system_user_username)


async def _create_builtin_bots(bots: list[tuple[str, str]]) -> None:
    logger.info("Creating builtin bots...")

    from piltover.db.models import User, Username

    for bot_username, bot_name in bots:
        logger.debug(f"Creating bot \"{bot_name}\" (@{bot_username})...")
        bot_username_norm = bot_username.lower()

        bot = await User.get_or_none(username__username=bot_username_norm, system=True)
        if bot is None:
            bot = await User.create(phone_number=None, first_name=bot_name, bot=True, system=True)
        else:
            bot.phone_number = None
            bot.first_name = bot_name
            bot.bot = bot.system = True
            await bot.save(update_fields=["phone_number", "first_name", "bot", "system"])

        await Username.filter(Q(user=bot) | Q(username=bot_username_norm)).delete()
        await Username.create(user=bot, username=bot_username_norm, username_display=bot_username)


async def _create_languages(langs_dir: Path) -> None:
    if not langs_dir.exists():
        return

    from os import listdir
    import json

    from piltover.db.models import Language, LanguageString

    for platform in listdir(langs_dir):
        platform_dir = langs_dir / platform
        if not platform_dir.is_dir():
            continue

        to_create = []
        to_update = []
        version = int(time() / 60 / 5)

        logger.info(f"Creating (or updating) languages for platform {platform}...")
        for lang in listdir(platform_dir):
            lang_dir = platform_dir / lang

            with open(lang_dir / "info.json") as f:  # noqa: ASYNC230
                lang_info = json.load(f)

            with open(lang_dir / "strings.json") as f:  # noqa: ASYNC230
                lang_strings = json.load(f)

            language, created = await Language.update_or_create(
                platform=platform,
                lang_code=lang_info["lang_code"],
                defaults={
                    "name": lang_info["name"],
                    "native_name": lang_info["native_name"],
                    "base_lang_code": lang_info.get("base_lang_code"),
                    "plural_lang_code": lang_info["plural_code"],
                    "strings_count": lang_info["strings_count"],
                    "translated_count": lang_info["translated_count"],
                    "version": version,
                    "official": True,
                },
            )

            strings = {} if created else {
                string.key: string
                for string in await LanguageString.filter(language=language)
            }

            for new_string in lang_strings:
                deleted = new_string["_"] == "types.LangPackStringDeleted"
                plural = new_string["_"] == "types.LangPackStringPluralized"

                if plural:
                    value = new_string["other_value"]
                elif deleted:
                    value = None
                else:
                    value = new_string["value"]

                zero_value = new_string.get("zero_value") if plural else None
                one_value = new_string.get("one_value") if plural else None
                two_value = new_string.get("two_value") if plural else None
                few_value = new_string.get("few_value") if plural else None
                many_value = new_string.get("many_value") if plural else None

                if new_string["key"] not in strings:
                    to_create.append(LanguageString(
                        language=language,
                        key=new_string["key"],
                        deleted=deleted,
                        plural=plural,
                        value=value,
                        zero_value=zero_value,
                        one_value=one_value,
                        two_value=two_value,
                        few_value=few_value,
                        many_value=many_value,
                        version=version,
                    ))
                else:
                    existing = strings.pop(new_string["key"])
                    if deleted == existing.deleted \
                            and plural == existing.plural \
                            and value == existing.value \
                            and zero_value == existing.zero_value \
                            and one_value == existing.one_value \
                            and two_value == existing.two_value \
                            and few_value == existing.few_value \
                            and many_value == existing.many_value:
                        continue

                    existing.deleted = deleted
                    existing.plural = plural
                    existing.value = value
                    existing.zero_value = zero_value
                    existing.one_value = one_value
                    existing.two_value = two_value
                    existing.few_value = few_value
                    existing.many_value = many_value
                    existing.version = version
                    to_update.append(existing)

            for to_delete in strings.values():
                to_delete.deleted = True
                to_delete.plural = False
                to_delete.value = None
                to_delete.zero_value = None
                to_delete.one_value = None
                to_delete.two_value = None
                to_delete.few_value = None
                to_delete.many_value = None
                to_delete.version = version
                to_update.append(to_delete)

            logger.info(
                f"Creating {len(to_create)} strings for language \"{language.lang_code}\" for platform {platform}...",
            )
            logger.info(
                f"Updating {len(to_update)} strings for language \"{language.lang_code}\" for platform {platform}...",
            )

        if to_create:
            await LanguageString.bulk_create(to_create, ignore_conflicts=True)
        if to_update:
            await LanguageString.bulk_update(to_update, fields=[
                "deleted", "plural", "value", "zero_value", "one_value", "two_value", "few_value", "many_value",
                "version",
            ])


async def _create_system_stickers(args: ArgsNamespace) -> None:
    sets_dir = args.system_stickersets_dir
    if not sets_dir.exists():
        return

    from os import listdir
    import json

    from piltover.db.models import Stickerset, SystemObjectId

    type_name_to_type = {
        "animated_emoji": StickerSetOfficialType.ANIMATED_EMOJI,
        "dice_basketball": StickerSetOfficialType.DICE_BASKETBALL,
        "dice_die": StickerSetOfficialType.DICE_DIE,
        "dice_target": StickerSetOfficialType.DICE_TARGET,
        "dice_football1": StickerSetOfficialType.DICE_FOOTBALL,
        "dice_football2": StickerSetOfficialType.DICE_FOOTBALL,
        "dice_slotmachine": StickerSetOfficialType.DICE_SLOTMACHINE,
        "dice_bowling": StickerSetOfficialType.DICE_BOWLING,
        "emoji_animations": StickerSetOfficialType.EMOJI_ANIMATIONS,
        "generic_animations": StickerSetOfficialType.GENERIC_ANIMATIONS,
        "user_statuses": StickerSetOfficialType.USER_STATUSES,
        "topic_icons": StickerSetOfficialType.TOPIC_ICONS,
        "emoji_categories": StickerSetOfficialType.EMOJI_CATEGORIES,
        "restricted_emoji": StickerSetOfficialType.RESTRICTED_EMOJI,
    }

    logger.info("Creating (or updating) system stickersets...")
    for set_dir in listdir(sets_dir):
        if set_dir not in type_name_to_type:
            continue

        info_file = sets_dir / set_dir / "set.json"
        if not info_file.exists():
            continue

        with open(info_file) as f:  # noqa: ASYNC230
            sticker_set = json.load(f)
            set_info = sticker_set["set"]

        checksum = set_info["hash"]
        system_obj, created = await SystemObjectId.get_or_create(
            type=SystemObjectType.STICKERSET,
            original_id=set_info["id"],
            defaults={"checksum": 0},
        )
        if not created and system_obj.our_stickerset_id is not None and system_obj.checksum == checksum:
            logger.info(f"Sticker set \"{set_info['title']}\" is probably up-to-date")
            stickerset = await system_obj.our_stickerset
        elif not created and system_obj.our_stickerset_id is not None:
            stickerset = await system_obj.our_stickerset
            stickerset.title = set_info["title"]
            stickerset.short_name = set_info["short_name"]
            stickerset.owner = None
            stickerset.official = True
            stickerset.type = StickerSetType.STATIC
            stickerset.official_type = type_name_to_type[set_dir]
            stickerset.deleted = False
            stickerset.emoji = set_info["emojis"]
            stickerset.masks = set_info["masks"]
            await stickerset.save()
        else:
            stickerset = await Stickerset.create(
                title=set_info["title"],
                short_name=set_info["short_name"],
                owner=None,
                official=True,
                type=StickerSetType.STATIC,
                official_type=type_name_to_type[set_dir],
                deleted=False,
                emoji=set_info["emojis"],
                masks=set_info["masks"],
            )

        system_obj.our_stickerset = stickerset
        system_obj.checksum = checksum
        await system_obj.save(update_fields=["our_stickerset_id", "checksum"])

        created_files = []
        for idx, doc in enumerate(sticker_set["documents"]):
            logger.info(f"Uploading file {doc['id']}")
            created_files.append(await _upload_doc(
                SYSTEM_CONFIG.data_dir, sets_dir / set_dir, idx, doc, FileType.DOCUMENT_STICKER,
            ))

        await File.filter(
            id__in=Subquery(File.filter(
                stickerset=stickerset, id__not_in=[file.id for file in created_files],
            ).values_list("id", flat=True))
        ).update(stickerset_id=None)

        stickerset.hash = telegram_hash(stickerset.gen_for_hash(await stickerset.documents_query()), 32)
        await stickerset.save(update_fields=["hash"])

        if created:
            logger.success(f"Created sticker set \"{stickerset.title}\" ")
        else:
            logger.success(f"Updated sticker set \"{stickerset.title}\"")


async def _create_emoji_groups(groups_dir: Path) -> None:
    if not groups_dir.exists():
        return

    import json

    from piltover.db.models import EmojiGroup, SystemObjectId

    type_name_to_category = {
        "groups": EmojiGroupCategory.REGULAR,
        "profile_photo_groups": EmojiGroupCategory.PROFILE_PHOTO,
        "status_groups": EmojiGroupCategory.STATUS,
        "sticker_groups": EmojiGroupCategory.STICKER,
    }

    logger.info("Creating (or updating) emoji groups...")
    for group_type_name, cat in type_name_to_category.items():
        info_file = groups_dir / f"{group_type_name}.json"
        if not info_file.exists():
            logger.warning(f"Emoji group file for \"{group_type_name}\" does not exist, skipping")
            continue

        with open(info_file) as f:  # noqa: ASYNC230
            groups_info = json.load(f)
            groups = groups_info["groups"]

        created_group_ids = []

        for idx, group in enumerate(groups):
            fake_orig_id = telegram_hash([group_type_name, cat.value, group["_"], group["title"]], 64)
            checksum = telegram_hash([
                group_type_name, idx, group["title"], group.get("icon_emoji_id", 0), *group.get("emoticons", ["NONE"]),
            ], 64)

            icon_emoji = None
            if "icon_emoji_id" in group:
                icon_emoji_obj = await SystemObjectId.get_or_none(
                    type=SystemObjectType.FILE, original_id=group["icon_emoji_id"]
                ).select_related("our_file")
                if icon_emoji_obj is not None:
                    icon_emoji = icon_emoji_obj.our_file

            if group["_"] == "types.EmojiGroup":
                group_type = EmojiGroupType.REGULAR
            elif group["_"] == "types.EmojiGroupPremium":
                group_type = EmojiGroupType.PREMIUM
            elif group["_"] == "types.EmojiGroupGreeting":
                group_type = EmojiGroupType.GREETING
            else:
                raise Unreachable

            system_obj, created = await SystemObjectId.get_or_create(
                type=SystemObjectType.EMOJI_GROUP,
                original_id=fake_orig_id,
                defaults={"checksum": 0},
            )
            if not created and system_obj.our_emoji_group_id is not None and system_obj.checksum == checksum:
                logger.info(f"Emoji group \"{group['title']}\" is up-to-date")
                await system_obj.fetch_related("our_emoji_group")
                emoji_group = cast(EmojiGroup, system_obj.our_emoji_group)
            elif not created and system_obj.our_emoji_group_id is not None:
                await system_obj.fetch_related("our_emoji_group")
                emoji_group = cast(EmojiGroup, system_obj.our_emoji_group)
                emoji_group.name = group["title"]
                emoji_group.icon_emoji = cast(File, icon_emoji)
                emoji_group.category = cat
                emoji_group.type = group_type
                emoji_group.emoticons = EmojiGroup.pack_emoticons(group["emoticons"]) if "emoticons" in group else None
                emoji_group.position = idx
                await emoji_group.save()
            else:
                emoji_group = await EmojiGroup.create(
                    name=group["title"],
                    icon_emoji=icon_emoji,
                    category=cat,
                    type=group_type,
                    emoticons=EmojiGroup.pack_emoticons(group["emoticons"]) if "emoticons" in group else None,
                    position=idx,
                )

            system_obj.our_emoji_group = emoji_group
            system_obj.checksum = checksum
            await system_obj.save(update_fields=["our_emoji_group_id", "checksum"])

            created_group_ids.append(emoji_group.id)

            if created:
                logger.success(f"Created emoji group \"{emoji_group.name}\" (id {fake_orig_id})")
            else:
                logger.success(f"Updated emoji group \"{emoji_group.name}\" (id {fake_orig_id})")

        await EmojiGroup.filter(
            id__in=Subquery(EmojiGroup.filter(
                category=cat, id__not_in=created_group_ids,
            ).values_list("id", flat=True))
        ).delete()

        logger.success(f"Processed all emoji groups in category \"{cat!r}\" ")


async def create_system_data(
        args: ArgsNamespace,
        system_users: bool = True, countries_list: bool = True, reactions: bool = True, chat_themes: bool = True,
        peer_colors: bool = True, languages: bool = True, system_stickersets: bool = True, emoji_groups: bool = True,
) -> None:
    if system_users:
        await _create_system_user()
        await _create_builtin_bots([
            ("test_bot", "Test Bot"),
            ("botfather", "BotFather"),
            ("stickers", "Stickers"),
            ("gif", "Tenor GIF Search"),
            ("system", "System info"),
        ])

    auth_countries_file = cast(Path, args.auth_countries_file)

    if countries_list and auth_countries_file.exists():
        logger.info("Creating auth countries...")

        import json
        from piltover.db.models import AuthCountry, AuthCountryCode

        with open(auth_countries_file) as f:  # noqa: ASYNC230
            countries = json.load(f)

        country_ids: dict[str, int] = dict(await AuthCountry.all().values_list("iso2", "id"))
        countries_to_create = [
            AuthCountry(iso2=country["iso2"], name=country["name"], hidden=country["hidden"])
            for country in countries
            if country["iso2"] not in country_ids
        ]
        if countries_to_create:
            await AuthCountry.bulk_create(countries_to_create)
            country_ids = dict(await AuthCountry.all().values_list("iso2", "id"))

        existing_codes: set[tuple[int, str]] = set(
            await AuthCountryCode.all().values_list("country_id", "code")
        )
        codes_to_create = []
        for country in countries:
            country_id = country_ids[country["iso2"]]
            for code in country["codes"]:
                if (country_id, code["code"]) in existing_codes:
                    continue
                existing_codes.add((country_id, code["code"]))
                codes_to_create.append(AuthCountryCode(
                    country_id=country_id,
                    code=code["code"],
                    prefixes=code["prefixes"],
                    patterns=code["patterns"],
                ))
        if codes_to_create:
            await AuthCountryCode.bulk_create(codes_to_create)

    if reactions:
        await _create_reactions(args)

    if chat_themes:
        await _create_chat_themes(args)

    if peer_colors:
        if args.peer_colors_dir is None:
            raise RuntimeError
        await _create_peer_colors(args.peer_colors_dir)

    if languages:
        if args.languages_dir is None:
            raise RuntimeError
        await _create_languages(args.languages_dir)

    if system_stickersets:
        await _create_system_stickers(args)

    if emoji_groups:
        if args.emoji_groups_dir is None:
            raise RuntimeError
        await _create_emoji_groups(args.emoji_groups_dir)
