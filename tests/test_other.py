import pytest
from pyrogram.errors import BadRequest
from pyrogram.raw.functions.messages import GetDhConfig

from tests.types import ClientFactory


@pytest.mark.asyncio
async def test_get_dh_config_invalid_random_length(client_with_auth: ClientFactory) -> None:
    client = await client_with_auth(run=True)

    with pytest.raises(BadRequest, match="RANDOM_LENGTH_INVALID"):
        await client.invoke(GetDhConfig(version=0, random_length=-1))


@pytest.mark.asyncio
@pytest.mark.parametrize("random_length", [0, 256])
async def test_get_dh_config_random_length(client_with_auth: ClientFactory, random_length: int) -> None:
    client = await client_with_auth(run=True)
    result = await client.invoke(GetDhConfig(version=0, random_length=random_length))
    assert len(result.random) == random_length


@pytest.mark.asyncio
async def test_get_dh_config_random_length_clamped(client_with_auth: ClientFactory) -> None:
    client = await client_with_auth(run=True)
    result = await client.invoke(GetDhConfig(version=0, random_length=1025))
    assert len(result.random) == 1024
