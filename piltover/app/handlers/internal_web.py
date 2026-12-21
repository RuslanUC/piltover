from os import urandom
from time import time

import piltover.app.utils.updates_manager as upd
from piltover.config import APP_CONFIG
from piltover.context import request_ctx
from piltover.db.enums import PeerType
from piltover.db.models import Peer, ApiApplication, User, WebAuthorization, MessageRef
from piltover.enums import ReqHandlerFlags
from piltover.exceptions import ErrorRpc, InvalidConstructorException
from piltover.tl import Long
from piltover.tl.functions.internal import SendCode, SignIn, GetUserApp, EditUserApp, GetAvailableServers
from piltover.tl.types.internal import SentCode, Authorization, AppNotFound, AppInfo, AvailableServers, \
    AvailableServer, PublicKey
from piltover.worker import MessageHandler

handler = MessageHandler("internal_web")

LOGIN_MESSAGE_FMT = (
    "Web login code. Dear {name}, we received a request from your account to log in on my.<todo: domain>. "
    "This is your login code:\n"
    "{code}\n\n"
    f"Do not give this code to anyone, even if they say they're from {APP_CONFIG.name}! "
    f"This code can be used to delete your {APP_CONFIG.name} account. We never ask to send it anywhere.\n"
    "If you didn't request this code by trying to log in on my.<todo: domain>, simply ignore this message.\n"
)


@handler.on_request(SendCode, ReqHandlerFlags.DONT_FETCH_USER)
async def send_code(request: SendCode, user_id: int) -> SentCode:
    if user_id != 777000:
        raise InvalidConstructorException(SentCode.tlid())

    try:
        if int(request.phone_number) < 100000:
            raise ValueError
    except ValueError:
        raise ErrorRpc(error_code=406, error_message="PHONE_NUMBER_INVALID")  # noqa: B904

    random_hash = urandom(16)
    resp = SentCode(random_hash=random_hash)

    target_user = await User.get_or_none(phone_number=request.phone_number)
    if target_user is None:
        return resp

    webauth = await WebAuthorization.create(phone_number=request.phone_number, hash=random_hash.hex())

    if APP_CONFIG.dangerous_print_auth_codes:
        print(f"Password: {webauth.password}")

    peer_system, _ = await Peer.get_or_create(owner=target_user, user_id=user_id, defaults={"type": PeerType.USER})
    message, = await MessageRef.create_for_peer(
        [peer_system], user_id, unhide_dialog=True,
        message=LOGIN_MESSAGE_FMT.format(code=webauth.password, name=target_user.first_name),
    )

    await upd.send_message(target_user, [message], False)
    return resp


@handler.on_request(SignIn, ReqHandlerFlags.DONT_FETCH_USER)
async def sign_in(request: SignIn, user_id: int) -> Authorization:
    if user_id != 777000:
        raise InvalidConstructorException(SignIn.tlid())

    try:
        if int(request.phone_number) < 100000:
            raise ValueError
    except ValueError:
        raise ErrorRpc(error_code=10400, error_message="PHONE_NUMBER_INVALID")  # noqa: B904

    webauth = await WebAuthorization.get_or_none(
        phone_number=request.phone_number, random_hash=request.random_hash.hex(), expires_at__gt=int(time()),
        user=None, password=request.password
    )
    if webauth is None:
        raise ErrorRpc(error_code=10400, error_message="PASSWORD_INVALID")

    target_user = await User.get_or_none(phone_number=request.phone_number)
    if target_user is None:
        raise ErrorRpc(error_code=10400, error_message="PASSWORD_INVALID")

    webauth.user = target_user
    webauth.expires_at = int(time() + 60 * 60)
    auth_bytes = urandom(16)
    webauth.random_hash = auth_bytes.hex()
    await webauth.save(update_fields=["user_id", "expires_at", "random_hash"])

    return Authorization(auth=Long.write(webauth.id) + auth_bytes)


async def _auth_user(auth_bytes: bytes) -> User:
    if len(auth_bytes) < 16:
        raise ErrorRpc(error_code=10401, error_message="USER_AUTH_INVALID")

    webauth_id = Long.read_bytes(auth_bytes[:8])
    webauth = await WebAuthorization.get_or_none(
        id=webauth_id, random_hash=auth_bytes[8:].hex(), expires_at__gt=int(time()),
    ).select_related("user")
    if webauth is None or webauth.user is None:
        raise ErrorRpc(error_code=10401, error_message="USER_AUTH_INVALID")

    return webauth.user


@handler.on_request(GetUserApp, ReqHandlerFlags.DONT_FETCH_USER)
async def get_user_app(request: GetUserApp, user_id: int) -> AppInfo | AppNotFound:
    if user_id != 777000:
        raise InvalidConstructorException(GetUserApp.tlid())

    target_user = await _auth_user(request.auth)
    if (app := await ApiApplication.get_or_none(owner=target_user)) is None:
        return AppNotFound()

    return AppInfo(
        api_id=app.id,
        api_hash=app.hash,
        title=app.name,
        short_name=app.short_name,
    )


@handler.on_request(EditUserApp, ReqHandlerFlags.DONT_FETCH_USER)
async def edit_user_app(request: EditUserApp, user_id: int) -> bool:
    if user_id != 777000:
        raise InvalidConstructorException(EditUserApp.tlid())

    target_user = await _auth_user(request.auth)

    await ApiApplication.update_or_create(owner=target_user, defaults={
        "name": request.title,
        "short_name": request.short_name,
    })

    return True


@handler.on_request(GetAvailableServers)
async def get_available_servers(user: User) -> AvailableServers:
    if user.id != 777000:
        raise InvalidConstructorException(GetAvailableServers.tlid())

    worker = request_ctx.get().worker
    return AvailableServers(
        servers=[
            AvailableServer(
                address=dc_option.addresses[0].ip,
                port=dc_option.addresses[0].port,
                dc_id=dc_option.id,
                name="Production" if dc_option.id == APP_CONFIG.this_dc else "Test",
                public_keys=[
                    PublicKey(
                        key=worker.public_key,
                        fingerprint=worker.fingerprint,
                    )
                ],
            )
            for dc_option in APP_CONFIG.dc_list
        ]
    )
