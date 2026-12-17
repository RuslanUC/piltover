from __future__ import annotations

from typing import Protocol, TYPE_CHECKING, overload, Literal, NoReturn

if TYPE_CHECKING:
    from tests.client import TestClient
    from piltover.db.models import Chat


class ClientFactory(Protocol):
    async def __call__(self, phone_number: str | None = None, run: bool = False) -> TestClient:
        ...


class ClientFactorySync(Protocol):
    def __call__(self, phone_number: str | None = None) -> TestClient:
        ...


class ChannelFactory(Protocol):
    async def __call__(
            self, client: TestClient, supergroup: bool = False, name: str | None = None,
            create_service_message: bool = False,
    ) -> int:
        ...


class ChannelWithClientsFactory(Protocol):
    @overload
    async def __call__(
            self, num_clients: int = 1, owner_phone: str | None = None, supergroup: bool = False,
            name: str | None = None, create_service_message: bool = False, clients_run: bool = False,
            resolve_channel: Literal[False] = False,
    ) -> tuple[int, tuple[TestClient, ...]]:
        ...

    @overload
    async def __call__(
            self, num_clients: int = 1, owner_phone: str | None = None, supergroup: bool = False,
            name: str | None = None, create_service_message: bool = False, clients_run: Literal[False] = False,
            resolve_channel: Literal[True] = False,
    ) -> NoReturn:
        ...

    @overload
    async def __call__(
            self, num_clients: int = 1, owner_phone: str | None = None, supergroup: bool = False,
            name: str | None = None, create_service_message: bool = False, clients_run: Literal[True] = False,
            resolve_channel: Literal[True] = False,
    ) -> tuple[Chat, tuple[TestClient, ...]]:
        ...

    async def __call__(
            self, num_clients: int = 1, owner_phone: str | None = None, supergroup: bool = False,
            name: str | None = None, create_service_message: bool = False, clients_run: bool = False,
            resolve_channel: bool = False,
    ) -> tuple[int, tuple[TestClient, ...]] | tuple[Chat, tuple[TestClient, ...]]:
        ...