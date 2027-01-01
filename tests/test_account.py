import asyncio
import re
from contextlib import AsyncExitStack, contextmanager
from datetime import timedelta, datetime, UTC
from io import BytesIO
from typing import cast, Any
from unittest.mock import patch

import pytest
from faker import Faker
from pyrogram.errors import UsernameInvalid, UsernameOccupied, UsernameNotModified, TtlDaysInvalid, AuthKeyUnregistered, \
    TwoFaConfirmWait, PasswordHashInvalid, ChannelInvalid, ChannelPrivate, UserCreator, PeerIdInvalid, \
    UsernameNotOccupied
from pyrogram.raw.all import layer as pyrogram_layer
from pyrogram.raw.core import TLRequest
from pyrogram.raw.functions import InvokeWithLayer
from pyrogram.raw.functions.account import CheckUsername, SetAccountTTL, GetAccountTTL, GetAuthorizations, \
    DeleteAccount, GetPassword, SendConfirmPhoneCode, ConfirmPhone, UploadWallPaper, GetWallPaper, SaveWallPaper, \
    GetWallPapers
from pyrogram.raw.functions.help import GetConfig
from pyrogram.raw.functions.users import GetFullUser
from pyrogram.raw.types import UpdateUserName, UpdateUser, AccountDaysTTL, CodeSettings, UpdateNewMessage, \
    UpdatesTooLong, InputChannelEmpty, WallPaperSettings, WallPaper, InputWallPaper, InputUserSelf
from pyrogram.raw.types.auth import SentCode as TLSentCode
from pyrogram.utils import compute_password_check, get_channel_id

from piltover.config import APP_CONFIG
from piltover.db.models import User, UserPassword, SentCode, PhoneCodePurpose, TaskIqScheduledDeleteUser, \
    ProtectedUsername
from piltover.tl.layer_info import layer as piltover_layer
from piltover.tl.types import UserFull
from tests._account_compat import UpdatePersonalChannelCompat, UsersUserFullCompat
from tests.client import TestClient, InternalPushSession
from tests.types import ClientFactory, ClientFactorySync, ChannelWithClientsFactory


@contextmanager
def add_compat_to_pyrogram():
    from pyrogram.raw.all import objects as pyrogram_objects

    to_add = (
        UpdatePersonalChannelCompat,
        UsersUserFullCompat,
    )

    bak = {}
    for cls in to_add:
        tlid = cls.tlid()
        if tlid in pyrogram_objects:
            bak[tlid] = pyrogram_objects[tlid]
        pyrogram_objects[tlid] = cls

    yield

    pyrogram_objects.update(bak)


@pytest.mark.asyncio
async def test_change_profile(client_with_auth: ClientFactory, exit_stack: AsyncExitStack) -> None:
    client: TestClient = await exit_stack.enter_async_context(await client_with_auth())

    assert client.me

    async with client.expect_updates_m(UpdateUserName, UpdateUserName, UpdateUser):
        assert await client.update_profile(first_name="test 123")
        assert await client.update_profile(last_name="test asd")
        assert await client.update_profile(bio="test bio")

    me = await client.get_me()

    assert me.first_name == "test 123"
    assert me.last_name == "test asd"


@pytest.mark.asyncio
async def test_change_username(client_with_auth: ClientFactory, exit_stack: AsyncExitStack) -> None:
    client: TestClient = await exit_stack.enter_async_context(await client_with_auth())

    async with client.expect_updates_m(UpdateUserName):
        assert await client.set_username("test_username")

    me = await client.get_me()
    assert me.username == "test_username"


@pytest.mark.asyncio
async def test_change_username_to_invalid(client_with_auth: ClientFactory, exit_stack: AsyncExitStack) -> None:
    client: TestClient = await exit_stack.enter_async_context(await client_with_auth())

    for username in ("tes/t_username", "very_long_username"*100, "username.with.dots", ".", ":::"):
        with pytest.raises(UsernameInvalid):
            assert await client.set_username(username)

        me = await client.get_me()
        assert me.username is None


@pytest.mark.asyncio
async def test_change_username_to_occupied(client_with_auth: ClientFactory, exit_stack: AsyncExitStack) -> None:
    client1: TestClient = await exit_stack.enter_async_context(await client_with_auth())
    client2: TestClient = await exit_stack.enter_async_context(await client_with_auth())

    async with client1.expect_updates_m(UpdateUserName):
        assert await client1.set_username("test_username")
    me = await client1.get_me()
    assert me.username == "test_username"

    with pytest.raises(UsernameOccupied):
        assert await client2.set_username("test_username")

        me = await client2.get_me()
        assert me.username is None


@pytest.mark.asyncio
async def test_change_username_to_same(client_with_auth: ClientFactory, exit_stack: AsyncExitStack) -> None:
    client: TestClient = await exit_stack.enter_async_context(await client_with_auth())

    with pytest.raises(UsernameNotModified):
        assert await client.set_username("")

    async with client.expect_updates_m(UpdateUserName):
        assert await client.set_username("test_username")
    me = await client.get_me()
    assert me.username == "test_username"

    with pytest.raises(UsernameNotModified):
        assert await client.set_username("test_username")

    me = await client.get_me()
    assert me.username == "test_username"


@pytest.mark.asyncio
async def test_resolve_username(client_with_auth: ClientFactory, exit_stack: AsyncExitStack) -> None:
    client1: TestClient = await exit_stack.enter_async_context(await client_with_auth())
    client2: TestClient = await exit_stack.enter_async_context(await client_with_auth())

    async with client2.expect_updates_m(UpdateUserName):
        await client2.set_username("test2_username")
    user2 = await client1.get_users("test2_username")
    me2 = await client2.get_me()

    assert user2.id == me2.id


@pytest.mark.asyncio
async def test_check_username_invalid(client_with_auth: ClientFactory, exit_stack: AsyncExitStack) -> None:
    client: TestClient = await exit_stack.enter_async_context(await client_with_auth())

    with pytest.raises(UsernameInvalid):
        await client.invoke(CheckUsername(username="a"))

    with pytest.raises(UsernameInvalid):
        await client.invoke(CheckUsername(username="a" * 100))

    with pytest.raises(UsernameInvalid):
        await client.invoke(CheckUsername(username="---------------"))


@pytest.mark.asyncio
async def test_check_username_occupied(client_with_auth: ClientFactory, exit_stack: AsyncExitStack) -> None:
    client: TestClient = await exit_stack.enter_async_context(await client_with_auth())

    async with client.expect_updates_m(UpdateUserName):
        await client.set_username("test_username")

    with pytest.raises(UsernameOccupied):
        await client.invoke(CheckUsername(username="test_username"))


@pytest.mark.asyncio
async def test_check_username_success(client_with_auth: ClientFactory, exit_stack: AsyncExitStack) -> None:
    client: TestClient = await exit_stack.enter_async_context(await client_with_auth())
    assert await client.invoke(CheckUsername(username="test_username"))


@pytest.mark.asyncio
async def test_change_username_to_another_one(client_with_auth: ClientFactory, exit_stack: AsyncExitStack) -> None:
    APP_CONFIG.username_change_protection_seconds = 0

    client1: TestClient = await exit_stack.enter_async_context(await client_with_auth())
    client2: TestClient = await exit_stack.enter_async_context(await client_with_auth())

    async with client1.expect_updates_m(UpdateUserName):
        await client1.set_username("test_username")

    with pytest.raises(UsernameOccupied):
        await client2.invoke(CheckUsername(username="test_username"))

    async with client1.expect_updates_m(UpdateUserName):
        await client1.set_username("test_username111")

    async with client2.expect_updates_m(UpdateUserName):
        await client2.set_username("test_username")


@pytest.mark.asyncio
async def test_unset_username(client_with_auth: ClientFactory, exit_stack: AsyncExitStack) -> None:
    APP_CONFIG.username_change_protection_seconds = 0

    client1: TestClient = await exit_stack.enter_async_context(await client_with_auth())
    client2: TestClient = await exit_stack.enter_async_context(await client_with_auth())

    async with client1.expect_updates_m(UpdateUserName):
        await client1.set_username("test_username")

    with pytest.raises(UsernameOccupied):
        await client2.invoke(CheckUsername(username="test_username"))

    async with client1.expect_updates_m(UpdateUserName):
        await client1.set_username(None)

    async with client2.expect_updates_m(UpdateUserName):
        await client2.set_username("test_username")


@pytest.mark.asyncio
async def test_get_set_account_ttl_success(client_with_auth: ClientFactory, exit_stack: AsyncExitStack) -> None:
    client: TestClient = await exit_stack.enter_async_context(await client_with_auth())

    for ttl in (30, 60, 180, 365):
        assert await client.invoke(SetAccountTTL(ttl=AccountDaysTTL(days=ttl)))
        current_ttl = await client.invoke(GetAccountTTL())
        assert current_ttl.days == ttl


@pytest.mark.asyncio
async def test_set_account_ttl_invalid(client_with_auth: ClientFactory, exit_stack: AsyncExitStack) -> None:
    client: TestClient = await exit_stack.enter_async_context(await client_with_auth())

    with pytest.raises(TtlDaysInvalid):
        await client.invoke(SetAccountTTL(ttl=AccountDaysTTL(days=1)))

    with pytest.raises(TtlDaysInvalid):
        await client.invoke(SetAccountTTL(ttl=AccountDaysTTL(days=400)))


@pytest.mark.real_auth
@pytest.mark.asyncio
async def test_get_authorizations_one(exit_stack: AsyncExitStack, client_fake: ClientFactorySync) -> None:
    client: TestClient = await exit_stack.enter_async_context(client_fake())

    authorizations = await client.invoke(GetAuthorizations())
    assert authorizations
    assert len(authorizations.authorizations) == 1
    assert authorizations.authorizations[0].current
    assert authorizations.authorizations[0].hash == 0


@pytest.mark.asyncio
async def test_get_authorizations_multiple(exit_stack: AsyncExitStack, client_fake: ClientFactorySync) -> None:
    CLIENTS_COUNT = 10

    client: TestClient = await exit_stack.enter_async_context(client_fake())

    for _ in range(CLIENTS_COUNT):
        await exit_stack.enter_async_context(TestClient(phone_number=client.phone_number))

    authorizations = await client.invoke(GetAuthorizations())
    assert authorizations
    assert len(authorizations.authorizations) == CLIENTS_COUNT + 1

    current = [auth for auth in authorizations.authorizations if auth.current]
    assert len(current) == 1
    assert current[0].hash == 0

    not_current = [auth for auth in authorizations.authorizations if not auth.current]
    assert all(auth.hash != 0 for auth in not_current)


@pytest.mark.real_auth
@pytest.mark.asyncio
async def test_delete_account_without_password(client_fake: ClientFactorySync) -> None:
    client = client_fake()
    async with client:
        await client.invoke(DeleteAccount(reason="testing"))

    user = await User.get_or_none(id=client.me.id)
    assert user is not None
    assert user.deleted

    with pytest.raises(AuthKeyUnregistered):
        async with client:
            await client.get_me()


@pytest.mark.real_auth
@pytest.mark.asyncio
async def test_delete_account_password_modified_right_now(faker: Faker, client_fake: ClientFactorySync) -> None:
    client = client_fake()
    async with client:
        await client.enable_cloud_password(faker.password(12))
        await client.invoke(DeleteAccount(reason="testing"))

    user = await User.get_or_none(id=client.me.id)
    assert user is not None
    assert user.deleted

    with pytest.raises(AuthKeyUnregistered):
        async with client:
            await client.get_me()


@pytest.mark.real_auth
@pytest.mark.asyncio
async def test_delete_account_password_modified_last_year_nopassword(
        faker: Faker, client_fake: ClientFactorySync,
) -> None:
    client = client_fake()
    async with client:
        await client.enable_cloud_password(faker.password(12))
        await UserPassword.filter(user_id=client.me.id).update(modified_at=datetime.now(UTC) - timedelta(days=365))

        with pytest.raises(TwoFaConfirmWait):
            await client.invoke(DeleteAccount(reason="testing"))


@pytest.mark.real_auth
@pytest.mark.asyncio
async def test_delete_account_password_modified_last_year_wrong_password(
        faker: Faker, client_fake: ClientFactorySync,
) -> None:
    client = client_fake()
    password = faker.password(12)
    async with client:
        await client.enable_cloud_password(password)
        await UserPassword.filter(user_id=client.me.id).update(modified_at=datetime.now(UTC) - timedelta(days=365))

        with pytest.raises(PasswordHashInvalid):
            await client.invoke(DeleteAccount(
                reason="testing",
                password=compute_password_check(await client.invoke(GetPassword()), password + "1")
            ))


@pytest.mark.real_auth
@pytest.mark.asyncio
async def test_delete_account_password_modified_last_year_correct_password(
        faker: Faker, client_fake: ClientFactorySync,
) -> None:
    client = client_fake()
    password = faker.password(12)
    async with client:
        await client.enable_cloud_password(password)
        await UserPassword.filter(user_id=client.me.id).update(modified_at=datetime.now(UTC) - timedelta(days=365))

        await client.invoke(DeleteAccount(
            reason="testing",
            password=compute_password_check(await client.invoke(GetPassword()), password)
        ))

    user = await User.get_or_none(id=client.me.id)
    assert user is not None
    assert user.deleted

    with pytest.raises(AuthKeyUnregistered):
        async with client:
            await client.get_me()


CONFIRM_PATTERN = re.compile(r't.me/confirmphone\?phone=\d+&hash=([a-f0-9]+)')


@pytest.mark.real_auth
@pytest.mark.asyncio
async def test_delete_account_password_scheduled_cancel(
        exit_stack: AsyncExitStack, faker: Faker, client_fake: ClientFactorySync,
) -> None:
    client: TestClient = await exit_stack.enter_async_context(client_fake())

    await client.enable_cloud_password(faker.password(12))
    await UserPassword.filter(user_id=client.me.id).update(modified_at=datetime.now(UTC) - timedelta(days=365))

    with pytest.raises(TwoFaConfirmWait):
        await client.invoke(DeleteAccount(reason="testing"))

    await client.expect_update(UpdateNewMessage)

    assert TaskIqScheduledDeleteUser.filter(user_id=client.me.id).exists()

    confirm_message = [m async for m in client.get_chat_history(777000, limit=1)][0]
    confirm_hash = CONFIRM_PATTERN.findall(confirm_message.text)[0]

    sent = cast(TLSentCode, await client.invoke(SendConfirmPhoneCode(
        hash=confirm_hash,
        settings=CodeSettings(),
    )))

    await SentCode.filter(
        user_id=client.me.id, purpose=PhoneCodePurpose.CANCEL_ACCOUNT_DELETION
    ).update(code=123456)

    await client.invoke(ConfirmPhone(
        phone_code_hash=sent.phone_code_hash,
        phone_code="123456",
    ))

    assert TaskIqScheduledDeleteUser.filter(user_id=client.me.id).exists()


class RegisterDevice_70(TLRequest[bool]):
    __slots__ = ("token_type", "token",)

    ID = 0x637ea878
    QUALNAME = "functions.account.RegisterDevice_70"

    def __init__(self, *, token_type: int, token: str):
        self.token_type = token_type
        self.token = token

    @classmethod
    def read(cls, b: BytesIO, *args: Any) -> Any:
        from pyrogram.raw.core import Int, String

        token_type = Int.read(b)
        token = String.read(b)

        return cls(token_type=token_type, token=token)

    def write(self, *args: Any) -> bytes:
        from pyrogram.raw.core import Int, String

        b = BytesIO()
        b.write(Int(self.ID, False))
        b.write(Int(self.token_type, True))
        b.write(String(self.token))
        return b.getvalue()


@pytest.mark.parametrize(
    ("disconnect",),
    [
        (False,),
        (True,),
    ],
    ids=(
        "dont disconnect client",
        "disconnect client",
    )
)
@pytest.mark.real_auth
@pytest.mark.asyncio
async def test_internal_push(client_fake: ClientFactorySync, disconnect: bool) -> None:
    client1 = client_fake()
    client2 = client_fake()
    async with client2:
        await client1.start()

        user1 = await client2.resolve_user(client1)

        push_session = InternalPushSession(
            dc_id=client1.session.dc_id,
            auth_key=client1.session.auth_key,
            test_mode=client1.session.test_mode,
            is_media=client1.session.is_media,
            is_cdn=client1.session.is_cdn,
        )

        await push_session.start()

        assert await client1.invoke(RegisterDevice_70(
            token_type=7,
            token=str(push_session.session_id_int),
        ))

        if disconnect:
            await client1.stop()

        data_waiter = push_session.data_waiter()
        message = await client2.send_message(user1.id, "test message")

        internal_push_obj = await asyncio.wait_for(data_waiter, 3)
        assert isinstance(internal_push_obj, UpdatesTooLong)

        data_waiter = push_session.data_waiter()
        await message.delete(True)

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(data_waiter, 3)

        if not disconnect:
            await client1.stop()


@pytest.mark.asyncio
async def test_update_personal_channel(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(1, clients_run=True, resolve_channel=True)

    assert await client.set_chat_username(channel.id, "test_channel")

    with add_compat_to_pyrogram():
        full_user = await client.invoke(InvokeWithLayer(
            layer=piltover_layer,
            query=GetFullUser(id=await client.resolve_peer("self")),
        ))
    await client.invoke(InvokeWithLayer(layer=pyrogram_layer, query=GetConfig()))

    assert isinstance(full_user, UsersUserFullCompat)
    assert isinstance(full_user.full_user, UserFull)
    assert full_user.full_user.personal_channel_id is None

    async with client.expect_updates_m(UpdateUser):
        await client.invoke(UpdatePersonalChannelCompat(
            channel=await client.resolve_peer(channel.id),
        ))

    with add_compat_to_pyrogram():
        full_user = await client.invoke(InvokeWithLayer(
            layer=piltover_layer,
            query=GetFullUser(id=await client.resolve_peer("self")),
        ))
    await client.invoke(InvokeWithLayer(layer=pyrogram_layer, query=GetConfig()))

    assert isinstance(full_user, UsersUserFullCompat)
    assert isinstance(full_user.full_user, UserFull)
    assert full_user.full_user.personal_channel_id is not None
    assert get_channel_id(full_user.full_user.personal_channel_id) == channel.id

    async with client.expect_updates_m(UpdateUser):
        await client.invoke(UpdatePersonalChannelCompat(
            channel=InputChannelEmpty(),
        ))

    with add_compat_to_pyrogram():
        full_user = await client.invoke(InvokeWithLayer(
            layer=piltover_layer,
            query=GetFullUser(id=await client.resolve_peer("self")),
        ))
    await client.invoke(InvokeWithLayer(layer=pyrogram_layer, query=GetConfig()))

    assert isinstance(full_user, UsersUserFullCompat)
    assert isinstance(full_user.full_user, UserFull)
    assert full_user.full_user.personal_channel_id is None


@pytest.mark.asyncio
async def test_update_personal_channel_private_channel(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(1, clients_run=True, resolve_channel=True)

    with pytest.raises(ChannelInvalid):
        await client.invoke(UpdatePersonalChannelCompat(
            channel=await client.resolve_peer(channel.id),
        ))


@pytest.mark.asyncio
async def test_update_personal_channel_nonexistent_channel(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(1, clients_run=True, resolve_channel=True)

    input_peer = await client.resolve_peer(channel.id)
    input_peer.channel_id += 1
    with pytest.raises(ChannelPrivate):
        await client.invoke(UpdatePersonalChannelCompat(
            channel=input_peer,
        ))


@pytest.mark.asyncio
async def test_update_personal_channel_invalid_access_hash(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(1, clients_run=True, resolve_channel=True)

    input_peer = await client.resolve_peer(channel.id)
    input_peer.access_hash += 1
    with pytest.raises(ChannelPrivate):
        await client.invoke(UpdatePersonalChannelCompat(
            channel=input_peer,
        ))


@pytest.mark.asyncio
async def test_update_personal_channel_not_channel(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (client,) = await channel_with_clients(1, clients_run=True, resolve_channel=True)

    with pytest.raises(PeerIdInvalid):
        await client.invoke(UpdatePersonalChannelCompat(
            channel=await client.resolve_peer("self"),
        ))


@pytest.mark.asyncio
async def test_update_personal_channel_not_creator(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel, (_, client2,) = await channel_with_clients(2, clients_run=True, resolve_channel=True)

    with pytest.raises(UserCreator):
        await client2.invoke(UpdatePersonalChannelCompat(
            channel=await client2.resolve_peer(channel.id),
        ))


@pytest.mark.asyncio
async def test_change_username_to_protected_by_user(client_with_auth: ClientFactory) -> None:
    client1 = await client_with_auth(run=True)
    client2 = await client_with_auth(run=True)

    first_username = "test_username_1"
    second_username = "test_username_2"

    await client1.set_username(first_username)
    with pytest.raises(UsernameOccupied):
        assert await client2.invoke(CheckUsername(username=first_username))

    await client1.set_username(second_username)
    assert await client2.invoke(CheckUsername(username=first_username))

    with pytest.raises(UsernameOccupied):
        await client2.set_username(first_username)


@pytest.mark.asyncio
async def test_change_username_to_protected_by_channel(channel_with_clients: ChannelWithClientsFactory) -> None:
    channel1, (client1, client2) = await channel_with_clients(2, clients_run=True, resolve_channel=True)

    first_username = "test_username_1"
    second_username = "test_username_2"

    await client1.set_chat_username(channel1.id, first_username)
    await client1.set_chat_username(channel1.id, second_username)

    with pytest.raises(UsernameOccupied):
        await client2.set_username(first_username)


@pytest.mark.asyncio
async def test_change_username_to_protected_allow_same_user(client_with_auth: ClientFactory) -> None:
    client1 = await client_with_auth(run=True)

    first_username = "test_username_1"
    second_username = "test_username_2"

    await client1.set_username(first_username)
    await client1.set_username(second_username)
    await client1.set_username(first_username)


@pytest.mark.asyncio
async def test_change_username_to_protected_after_protection_period(client_with_auth: ClientFactory) -> None:
    client1 = await client_with_auth(run=True)
    client2 = await client_with_auth(run=True)

    first_username = "test_username_1"
    second_username = "test_username_2"

    await client1.set_username(first_username)
    with pytest.raises(UsernameOccupied):
        assert await client2.invoke(CheckUsername(username=first_username))

    await client1.set_username(second_username)
    assert await client2.invoke(CheckUsername(username=first_username))

    now = datetime.now(UTC)

    with patch("piltover.app.handlers.account.datetime") as m:
        m.now.return_value = now + timedelta(seconds=APP_CONFIG.username_change_protection_seconds + 5)
        await client2.set_username(first_username)


@pytest.mark.parametrize(
    ("when",),
    [
        ("before",),
        ("after",),
    ],
)
@pytest.mark.asyncio
async def test_change_username_to_protected_after_protection_period(client_with_auth: ClientFactory, when: str) -> None:
    client1 = await client_with_auth(run=True)
    client2 = await client_with_auth(run=True)

    first_username = "test_username_1"
    second_username = "test_username_2"

    await client1.set_username(first_username)
    with pytest.raises(UsernameOccupied):
        assert await client2.invoke(CheckUsername(username=first_username))

    if when == "before":
        APP_CONFIG.username_change_protection_seconds = 0

    await client1.set_username(second_username)
    assert await client2.invoke(CheckUsername(username=first_username))

    if when == "after":
        APP_CONFIG.username_change_protection_seconds = 0

    await client2.set_username(first_username)


@pytest.mark.asyncio
async def test_get_wallpaper_by_access_hash(client_with_auth: ClientFactory) -> None:
    client: TestClient = await client_with_auth(run=True)

    image = await client.save_file(client.make_image(100, (255, 0, 0)))
    uploaded = await client.invoke(UploadWallPaper(
        file=image, mime_type="image/png", settings=WallPaperSettings(),
    ))
    assert isinstance(uploaded, WallPaper)

    wallpaper = await client.invoke(GetWallPaper(
        wallpaper=InputWallPaper(id=uploaded.id, access_hash=uploaded.access_hash),
    ))
    assert wallpaper.id == uploaded.id


@pytest.mark.asyncio
async def test_save_wallpaper(client_with_auth: ClientFactory) -> None:
    client: TestClient = await client_with_auth(run=True)

    image = await client.save_file(client.make_image(100, (255, 0, 0)))
    uploaded = await client.invoke(UploadWallPaper(
        file=image, mime_type="image/png", settings=WallPaperSettings(),
    ))
    assert isinstance(uploaded, WallPaper)

    assert await client.invoke(SaveWallPaper(
        wallpaper=InputWallPaper(id=uploaded.id, access_hash=uploaded.access_hash),
        unsave=False,
        settings=WallPaperSettings(),
    ))

    installed = await client.invoke(GetWallPapers(hash=0))
    assert [wallpaper.id for wallpaper in installed.wallpapers] == [uploaded.id]


@pytest.mark.real_auth
@pytest.mark.asyncio
async def test_delete_account_frees_username(client_fake: ClientFactorySync) -> None:
    APP_CONFIG.username_change_protection_seconds = 60

    client1 = client_fake()
    client2 = client_fake()
    first_username = "deleted_account_username"
    second_username = "deleted_account_username2"

    async with client2:
        async with client1:
            async with client1.expect_updates_m(UpdateUserName):
                await client1.set_username(first_username)
            async with client1.expect_updates_m(UpdateUserName):
                await client1.set_username(second_username)

            await client1.invoke(DeleteAccount(reason="testing"))

        assert await client2.invoke(CheckUsername(username=second_username))
        with pytest.raises(UsernameNotOccupied):
            await client2.get_users(second_username)


@pytest.mark.asyncio
async def test_change_username_mixed_case(client_with_auth: ClientFactory) -> None:
    client1: TestClient = await client_with_auth(run=True)
    client2: TestClient = await client_with_auth(run=True)

    async with client1.expect_updates_m(UpdateUserName):
        assert await client1.set_username("Test_Username")

    me = await client1.get_me()
    assert me.username == "Test_Username"

    user = await client2.get_users("TEST_USERNAME")
    assert user.id == me.id

    with pytest.raises(UsernameOccupied):
        await client2.invoke(CheckUsername(username="tEsT_UsErNaMe"))
