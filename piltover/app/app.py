from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import os
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from collections.abc import AsyncIterator, Awaitable
from typing import TYPE_CHECKING

import uvloop
from loguru import logger
from taskiq import TaskiqScheduler, InMemoryBroker
from tortoise import Tortoise, connections

from piltover.app.handlers import register_handlers
from piltover.app.utils.app_create_system_data import create_system_data
from piltover.app.utils.config_helper import make_broker_from_config, make_message_broker_from_config
from piltover.cache import Cache
from piltover.config import TORTOISE_ORM, GATEWAY_CONFIG, SYSTEM_CONFIG
from piltover.gateway import Gateway
from piltover.scheduler import OrmDatabaseScheduleSource
from piltover.session import SessionManager
from piltover.utils import gen_keys, get_public_key_fingerprint, Keys
from piltover.utils.debug.measure_queryset_times import patch_queryset_for_measurement
from piltover.utils.debug.tracing import Tracing
from piltover.worker import Worker

if TYPE_CHECKING:
    from aiomonitor import Monitor


class ArgsNamespace(SimpleNamespace):
    create_system_user: bool
    create_auth_countries: bool
    auth_countries_file: Path | None
    create_reactions: bool
    reactions_dir: Path | None
    create_chat_themes: bool
    chat_themes_dir: Path | None
    create_peer_colors: bool
    peer_colors_dir: Path | None
    create_languages: bool
    languages_dir: Path | None
    create_system_stickersets: bool
    system_stickersets_dir: Path | None
    create_emoji_groups: bool
    emoji_groups_dir: Path | None

    def fill_defaults(self) -> None:
        if self.auth_countries_file is None:
            self.auth_countries_file = SYSTEM_CONFIG.data_dir / "auth_countries_list.json"
        if self.reactions_dir is None:
            self.reactions_dir = SYSTEM_CONFIG.data_dir / "reactions"
        if self.chat_themes_dir is None:
            self.chat_themes_dir = SYSTEM_CONFIG.data_dir / "chat_themes"
        if self.peer_colors_dir is None:
            self.peer_colors_dir = SYSTEM_CONFIG.data_dir / "peer_colors"
        if self.languages_dir is None:
            self.languages_dir = SYSTEM_CONFIG.data_dir / "languages"
        if self.system_stickersets_dir is None:
            self.system_stickersets_dir = SYSTEM_CONFIG.data_dir / "stickersets"
        if self.emoji_groups_dir is None:
            self.emoji_groups_dir = SYSTEM_CONFIG.data_dir / "emoji_groups"


class PiltoverApp:
    def __init__(
            self, data_dir: Path, privkey: str | Path, pubkey: str | Path, host: str = "0.0.0.0", port: int = 4430,
            salt_key: bytes | None = None,
    ):
        self._host = host
        self._port = port

        privkey = Path(privkey)
        pubkey = Path(pubkey)
        if not (pubkey.exists() and privkey.exists()):
            pubkey.parent.mkdir(parents=True, exist_ok=True)
            privkey.parent.mkdir(parents=True, exist_ok=True)
            with privkey.open("w+") as priv, pubkey.open("w+") as pub:
                keys = gen_keys()
                priv.write(keys.private_key)
                pub.write(keys.public_key)

        self._private_key = privkey.read_text()
        self._public_key = pubkey.read_text()

        if salt_key is None:
            salt_key = os.urandom(32)
            logger.info(f"Salt key is None, generating new one: {base64.b64encode(salt_key).decode('latin1')}")

        broker = make_broker_from_config()
        message_broker = make_message_broker_from_config(broker)

        self._gateway = Gateway(
            data_dir=data_dir,
            broker=broker,
            message_broker=message_broker,
            host=host,
            port=port,
            server_keys=Keys(
                private_key=self._private_key,
                public_key=self._public_key,
            ),
            salt_key=salt_key,
        )

        self._worker: Worker | None = None
        self._scheduler: TaskiqScheduler | None = None

        if isinstance(broker, InMemoryBroker):
            logger.info(
                "Running worker and scheduler in the same process as gateway "
                "because InMemoryBroker is being used"
            )
            self._worker = worker = Worker(
                data_dir=data_dir,
                public_key=self._public_key,
                broker=broker,
                message_broker=message_broker,
            )
            register_handlers(worker)
            self._scheduler = TaskiqScheduler(broker, sources=[OrmDatabaseScheduleSource()])

    def _run_in_memory_scheduler(
            self, update_interval: timedelta | None = None, loop_interval: timedelta | None = None,
    ) -> asyncio.Task | None:
        if self._scheduler is None:
            return None

        from taskiq.cli.scheduler.run import run_scheduler
        from taskiq.cli.scheduler.args import SchedulerArgs

        return asyncio.create_task(run_scheduler(
            SchedulerArgs(
                scheduler=self._scheduler,
                modules=[],
                update_interval=update_interval,
                loop_interval=loop_interval,
            )
        ))

    @staticmethod
    def _run_telegram_integration() -> asyncio.Task | None:
        tg_integration = SYSTEM_CONFIG.telegram_integration
        if not tg_integration.enabled:
            return None

        try:
            from aiogram import Bot as AioGramBot
            from aiogram.client.default import DefaultBotProperties
            from aiogram.enums import ParseMode
        except ImportError:
            return None

        from .telegram_integration_bot import dp as _dispatcher
        bot = AioGramBot(token=tg_integration.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        return asyncio.create_task(_dispatcher.start_polling(bot))

    @staticmethod
    async def _await_ignore_cancellation(coro: Awaitable) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            await coro

    async def run(self, host: str | None = None, port: int | None = None):
        if SYSTEM_CONFIG.debug_tracing:
            Tracing.init(SYSTEM_CONFIG.debug_tracing.backend, zipkin_address=SYSTEM_CONFIG.debug_tracing.zipkin_address)

        self._host = host or self._host
        self._port = port or self._port

        fp = get_public_key_fingerprint(self._public_key, signed=True)
        logger.info(
            "Pubkey fingerprint: {fp:x} ({no_sign})",
            fp=fp,
            no_sign=fp.to_bytes(8, "big", signed=True).hex(),
        )

        tortoise_ctx = await Tortoise.init(config=TORTOISE_ORM)

        await create_system_data(
            args, args.create_system_user, args.create_auth_countries, args.create_reactions, args.create_chat_themes,
            args.create_peer_colors, args.create_languages, args.create_system_stickersets, args.create_emoji_groups,
        )

        scheduler_task = self._run_in_memory_scheduler()
        telegram_integration_task = self._run_telegram_integration()

        logger.success(f"Running on {self._host}:{self._port}")

        monitor: Monitor | None = None
        if SYSTEM_CONFIG.debug_enable_aiomonitor:
            import aiomonitor
            loop = asyncio.get_running_loop()
            monitor = aiomonitor.start_monitor(loop)

        await self._await_ignore_cancellation(self._gateway.serve())

        if scheduler_task is not None:
            scheduler_task.cancel()
            await self._await_ignore_cancellation(scheduler_task)
        if telegram_integration_task is not None:
            telegram_integration_task.cancel()
            await self._await_ignore_cancellation(telegram_integration_task)

        await tortoise_ctx.close_connections()

        if monitor is not None:
            monitor.close()

    @asynccontextmanager
    async def run_test(
            self, create_sys_user: bool = True, create_countries: bool = False, create_reactions: bool = False,
            create_chat_themes: bool = False, create_peer_colors: bool = False, create_languages: bool = False,
            create_system_stickersets: bool = False, create_emoji_groups: bool = False, run_scheduler: bool = False,
            run_actual_server: bool = False, scheduler_update_interval: timedelta | None = None,
            scheduler_loop_interval: timedelta | None = None,
    ) -> AsyncIterator[Gateway]:
        if self._worker is None:
            raise RuntimeError("PiltoverApp._worker must be set when testing")

        if SYSTEM_CONFIG.debug_tracing:
            Tracing.init(SYSTEM_CONFIG.debug_tracing.backend, zipkin_address=SYSTEM_CONFIG.debug_tracing.zipkin_address)

        await Tortoise.init(
            db_url="sqlite://:memory:",
            modules={"models": ["piltover.db.models"]},
            _create_db=True,
        )
        await Tortoise.generate_schemas()
        await create_system_data(
            args,
            create_sys_user, create_countries, create_reactions, create_chat_themes, create_peer_colors,
            create_languages, create_system_stickersets, create_emoji_groups,
        )

        from piltover.app.handlers import testing
        if not testing.handler.registered:
            self._worker.register_handler(testing.handler)

        await self._gateway.broker.startup()

        scheduler_task = None
        if run_scheduler:
            scheduler_task = self._run_in_memory_scheduler(scheduler_update_interval, scheduler_loop_interval)

        if run_actual_server:
            server = await asyncio.start_server(self._gateway.accept_client, "127.0.0.1", 0)
            async with server:
                self._gateway.host, self._gateway.port = server.sockets[0].getsockname()
                yield self._gateway
        else:
            self._gateway.host = "0.0.0.0"
            self._gateway.port = -1
            yield self._gateway

        if scheduler_task is not None:
            scheduler_task.cancel()
            await scheduler_task

        await self._gateway.broker.shutdown()
        await connections.close_all(True)
        await Cache.obj.clear()
        SessionManager.sessions.clear()


args: ArgsNamespace

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--create-system-user", action="store_true", help="Create system user with id 777000")
    parser.add_argument("--create-auth-countries", action="store_true", help="Insert auth countries to database")
    parser.add_argument("--auth-countries-file", type=Path, default=None, help=(
        "Path to json file with auth countries (for --create-auth-countries option). "
        "By default, <data-dir>/auth_countries_list.json will be used."
    ))
    parser.add_argument("--create-reactions", action="store_true", help="Insert reactions to database")
    parser.add_argument("--reactions-dir", type=Path, default=None, help=(
        "Path to directory containing reactions files (for --create-reactions option). "
        "By default, <data-dir>/reactions will be used."
    ))
    parser.add_argument("--create-chat-themes", action="store_true", help="Insert chat themes to database")
    parser.add_argument("--chat-themes-dir", type=Path, default=None, help=(
        "Path to directory containing chat theme files (for --create-chat-themes option). "
        "By default, <data-dir>/chat_themes will be used."
    ))
    parser.add_argument("--create-peer-colors", action="store_true", help="Insert peer colors to database")
    parser.add_argument("--peer-colors-dir", type=Path, default=None, help=(
        "Path to directory containing peer colors files (for --create-peer-colors option). "
        "By default, <data-dir>/peer_colors will be used."
    ))
    parser.add_argument("--create-languages", action="store_true", help="Insert languages to database")
    parser.add_argument("--languages-dir", type=Path, default=None, help=(
        "Path to directory containing language files (for --create-languages option). "
        "By default, <data-dir>/languages will be used."
    ))
    parser.add_argument("--create-system-stickersets", action="store_true", help="Insert system stickersets into database")
    parser.add_argument("--system-stickersets-dir", type=Path, default=None, help=(
        "Path to directory containing stickerset files (for --create-system-stickersets option). "
        "By default, <data-dir>/stickersets will be used."
    ))
    parser.add_argument("--create-emoji-groups", action="store_true", help="Insert emoji groups into database")
    parser.add_argument("--emoji-groups-dir", type=Path, default=None, help=(
        "Path to directory containing emoji group files (for --create-emoji-groups option). "
        "By default, <data-dir>/emoji_groups will be used."
    ))
    args = parser.parse_args(namespace=ArgsNamespace())
else:
    args = ArgsNamespace(
        create_system_user=True,
        create_auth_countries=True,
        auth_countries_file=Path("./data/auth_countries_list.json"),
        create_reactions=True,
        reactions_dir=Path("./data/reactions"),
        create_chat_themes=True,
        chat_themes_dir=Path("./data/chat_themes"),
        create_peer_colors=True,
        peer_colors_dir=Path("./data/peer_colors"),
        create_languages=True,
        languages_dir=Path("./data/testing/languages"),
        create_system_stickersets=True,
        system_stickersets_dir=Path("./data/stickersets"),
        create_emoji_groups=True,
        emoji_groups_dir=Path("./data/emoji_groups"),
    )

args.fill_defaults()


Cache.init(
    SYSTEM_CONFIG.cache.backend,
    endpoint=SYSTEM_CONFIG.cache.endpoint,
    port=SYSTEM_CONFIG.cache.port,
    db=SYSTEM_CONFIG.cache.db,
)
app = PiltoverApp(
    data_dir=SYSTEM_CONFIG.data_dir,
    privkey=GATEWAY_CONFIG.privkey_file,
    pubkey=GATEWAY_CONFIG.pubkey_file,
    host=GATEWAY_CONFIG.host,
    port=GATEWAY_CONFIG.port,
    salt_key=GATEWAY_CONFIG.salt_key,
)


if __name__ == "__main__":
    if os.environ.get("DEBUG_MEASURE_TORTOISE_QUERYSET_TIMES", "").lower() in ("true", "1"):
        patch_queryset_for_measurement()

    with contextlib.suppress(KeyboardInterrupt):
        uvloop.run(app.run(), debug=True)
