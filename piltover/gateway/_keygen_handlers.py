from __future__ import annotations

import hashlib
import os
import secrets
from concurrent.futures.thread import ThreadPoolExecutor
from io import BytesIO
from time import time
from typing import TYPE_CHECKING, cast

import gmpy2
import tgcrypto
from loguru import logger

from piltover.auth_data import GenAuthData
from piltover.config import APP_CONFIG
from piltover.db.models import TempAuthKey, AuthKey
from piltover.exceptions import Disconnection
from piltover.tl import MsgsAck, ReqPqMulti, ReqPq, ReqDHParams, SetClientDHParams, ResPQ, PQInnerData, PQInnerDataDc, \
    PQInnerDataTemp, PQInnerDataTempDc, ServerDHInnerData, ServerDHParamsOk, ClientDHInnerData, DhGenOk, Int256, Long, \
    Int128, TLObject
from piltover.utils import gen_safe_prime
from piltover.utils.rsa_utils import rsa_decrypt, rsa_pad_inverse

if TYPE_CHECKING:
    from piltover.gateway import Client

prime_bits = 31
last_prime = gmpy2.prev_prime(2 ** prime_bits - 1)
sys_rng = secrets.SystemRandom()
executor = ThreadPoolExecutor(max_workers=max(2, (os.cpu_count() or 0) // 2), thread_name_prefix="KeyGen")


def _req_pq_sync() -> GenAuthData:
    p: int = gmpy2.next_prime(sys_rng.randrange(2 ** (prime_bits - 1), last_prime - 1))
    q: int = gmpy2.next_prime(sys_rng.randrange(2 ** (prime_bits - 1), last_prime - 1))

    if p == -1 or q == -1 or q == p:
        raise Disconnection(404)

    if p > q:
        p, q = q, p

    return GenAuthData(p, q, Int128.read_bytes(sys_rng.randbytes(128 // 8)))


async def req_pq(client: Client, req_pq_multi: ReqPqMulti | ReqPq) -> None:
    data = await client.loop.run_in_executor(executor, _req_pq_sync)

    client.gen_auth_data = data
    pq = data.p * data.q

    await client.send_unencrypted(ResPQ(
        nonce=req_pq_multi.nonce,
        server_nonce=data.server_nonce,
        pq=pq.to_bytes(64 // 8, "big"),
        server_public_key_fingerprints=[client.server.fingerprint_signed],
    ))


def _req_dh_params_sync(client: Client, req_dh_params: ReqDHParams) -> tuple[int, int, bytes]:
    if not isinstance(client.gen_auth_data, GenAuthData):
        raise Disconnection(404)

    auth_data = client.gen_auth_data

    if len(req_dh_params.p) != 4 or len(req_dh_params.q) != 4:
        raise Disconnection(404)
    client_p = int.from_bytes(req_dh_params.p, "big", signed=False)
    client_q = int.from_bytes(req_dh_params.q, "big", signed=False)
    if client_p != auth_data.p or client_q != auth_data.q:
        raise Disconnection(404)

    if auth_data.server_nonce != req_dh_params.server_nonce:
        raise Disconnection(404)

    encrypted_data: bytes = req_dh_params.encrypted_data
    if len(encrypted_data) != 256:
        raise Disconnection(404)

    old = False
    key_aes_encrypted = rsa_decrypt(encrypted_data, client.server.public_key, client.server.private_key)
    try:
        key_aes_encrypted = rsa_pad_inverse(key_aes_encrypted)
    except RuntimeError as e:
        logger.debug(f"rsa_pad_inverse raised error: {e}. Using old pre-RSA_PAD encryption.")
        old = True
    key_aes_encrypted = key_aes_encrypted.lstrip(b"\0")

    # TODO: assert key_aes_encrypted < public.n, "key_aes_encrypted greater than RSA modulus, aborting..."

    if old:
        p_q_inner_data = TLObject.read(BytesIO(key_aes_encrypted[20:]))

        digest = key_aes_encrypted[:20]
        if hashlib.sha1(p_q_inner_data.write()).digest() != digest:
            logger.debug("sha1 of data doesn't match")
            raise Disconnection(404)
    else:
        p_q_inner_data = TLObject.read(BytesIO(key_aes_encrypted))

    logger.debug(f"p_q_inner_data: {p_q_inner_data}")

    if not isinstance(p_q_inner_data, (PQInnerData, PQInnerDataDc, PQInnerDataTemp, PQInnerDataTempDc)):
        logger.debug(f"Expected p_q_inner_data_*, got instead {type(p_q_inner_data)}")
        raise Disconnection(404)

    if auth_data.server_nonce != p_q_inner_data.server_nonce:
        raise Disconnection(404)

    auth_data.is_temp = isinstance(p_q_inner_data, (PQInnerDataTemp, PQInnerDataTempDc))
    if auth_data.is_temp:
        expires_in_seconds = cast(PQInnerDataTemp, p_q_inner_data).expires_in
        auth_data.expires_in = max(60 * 5, min(expires_in_seconds, APP_CONFIG.temp_auth_key_max_expire_seconds))

    auth_data.new_nonce = new_nonce = Int256.write(p_q_inner_data.new_nonce)
    # TODO: set server_nonce to server salt somehow

    logger.info("Generating safe prime...")
    dh_prime, g = gen_safe_prime(2048)

    logger.info("Prime successfully generated")

    auth_data.a = int.from_bytes(sys_rng.randbytes(256), "big")
    g_a: int = gmpy2.powmod(g, auth_data.a, dh_prime)

    if g <= 1 or g >= dh_prime - 1 \
            or g_a <= 1 or g_a >= dh_prime - 1 \
            or g_a <= 2 ** (2048 - 64) or g_a >= dh_prime - 2 ** (2048 - 64):
        raise Disconnection(404)

    answer = ServerDHInnerData(
        nonce=p_q_inner_data.nonce,
        server_nonce=auth_data.server_nonce,
        g=g,
        dh_prime=dh_prime.to_bytes(2048 // 8, "big", signed=False),
        g_a=g_a.to_bytes(256, "big"),
        server_time=int(time()),
    ).write()

    auth_data.server_nonce_bytes = server_nonce_bytes = Int128.write(auth_data.server_nonce)

    answer_with_hash = hashlib.sha1(answer).digest() + answer
    answer_with_hash += sys_rng.randbytes(-len(answer_with_hash) % 16)
    auth_data.tmp_aes_key = tmp_aes_key = (
            hashlib.sha1(new_nonce + server_nonce_bytes).digest()
            + hashlib.sha1(server_nonce_bytes + new_nonce).digest()[:12]
    )
    auth_data.tmp_aes_iv = tmp_aes_iv = (
            hashlib.sha1(server_nonce_bytes + new_nonce).digest()[12:]
            + hashlib.sha1(new_nonce + new_nonce).digest()
            + new_nonce[:4]
    )
    encrypted_answer = tgcrypto.ige256_encrypt(answer_with_hash, tmp_aes_key, tmp_aes_iv)

    return p_q_inner_data.nonce, auth_data.server_nonce, encrypted_answer


async def req_dh_params_handler(client: Client, req_dh_params: ReqDHParams):
    nonce, server_nonce, encrypted_answer = await client.loop.run_in_executor(
        executor, _req_dh_params_sync, client, req_dh_params,
    )

    await client.send_unencrypted(ServerDHParamsOk(
        nonce=nonce,
        server_nonce=server_nonce,
        encrypted_answer=encrypted_answer,
    ))


def _set_client_dh_params_sync(
        auth_data: GenAuthData, set_client_DH_params: SetClientDHParams,
) -> tuple[ClientDHInnerData, bytes]:
    if not isinstance(auth_data, GenAuthData) \
            or auth_data.tmp_aes_key is None \
            or auth_data.tmp_aes_iv is None:
        raise Disconnection(404)

    decrypted_params = tgcrypto.ige256_decrypt(
        set_client_DH_params.encrypted_data,
        auth_data.tmp_aes_key,
        auth_data.tmp_aes_iv,
    )
    client_DH_inner_data = ClientDHInnerData.read(BytesIO(decrypted_params[20:]))
    if hashlib.sha1(client_DH_inner_data.write()).digest() != decrypted_params[:20]:
        logger.debug("sha1 hash mismatch for client_DH_inner_data")
        raise Disconnection(404)

    if auth_data.server_nonce != client_DH_inner_data.server_nonce:
        raise Disconnection(404)

    dh_prime, _ = gen_safe_prime(2048)

    auth_data.auth_key = auth_key = gmpy2.powmod(
        int.from_bytes(client_DH_inner_data.g_b, "big"),
        auth_data.a,
        dh_prime,
    ).to_bytes(256, "big")

    auth_key_digest = hashlib.sha1(auth_key).digest()
    return client_DH_inner_data, auth_key_digest


async def set_client_dh_params(client: Client, set_client_DH_params: SetClientDHParams):
    auth_data = client.gen_auth_data
    if not isinstance(auth_data, GenAuthData) \
            or auth_data.tmp_aes_key is None \
            or auth_data.new_nonce is None:
        raise Disconnection(404)

    client_DH_inner_data, auth_key_digest = await client.loop.run_in_executor(
        executor, _set_client_dh_params_sync, auth_data, set_client_DH_params,
    )

    auth_key_hash = auth_key_digest[-8:]
    auth_key_aux_hash = auth_key_digest[:8]

    await client.send_unencrypted(DhGenOk(
        nonce=client_DH_inner_data.nonce,
        server_nonce=auth_data.server_nonce,
        new_nonce_hash1=Int128.read_bytes(
            hashlib.sha1(auth_data.new_nonce + b"\x01" + auth_key_aux_hash).digest()[-16:]
        )
    ))

    auth_data.auth_key_id = auth_key_id = Long.read_bytes(auth_key_hash)

    auth_key = auth_data.auth_key
    expires_in = auth_data.expires_in
    if expires_in:
        await TempAuthKey.create(id=auth_key_id, auth_key=auth_key, expires_at=int(time() + expires_in))
    else:
        await AuthKey.create(id=auth_key_id, auth_key=auth_key)

    logger.info("Auth key generation successfully completed!")


async def msgs_ack(_1: Client, _2: MsgsAck):
    return


KEYGEN_HANDLERS = {
    ReqPqMulti.tlid(): req_pq,
    ReqPq.tlid(): req_pq,
    ReqDHParams.tlid(): req_dh_params_handler,
    SetClientDHParams.tlid(): set_client_dh_params,
    MsgsAck.tlid(): msgs_ack,
}
