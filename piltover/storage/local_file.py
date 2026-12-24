import asyncio
import os
from pathlib import Path
from uuid import UUID

import aiofiles
import aiofiles.os
from loguru import logger

from .base import BaseStorage, BaseStorageComponent, StorageType, StorageBuffer


def _read_part(path: Path, offset: int, length: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read(length)


def _write_part(path: Path, offset: int, data: StorageBuffer, truncate: bool) -> None:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    try:
        file = os.fdopen(fd, "r+b")
    except BaseException:
        os.close(fd)
        raise

    with file:
        file.seek(offset)
        file.write(data)
        if truncate:
            file.truncate(len(data))


class LocalFileStorageComponent(BaseStorageComponent):
    def __init__(self, files_dir: Path, component_name: str) -> None:
        self._dir = files_dir / component_name
        self._dir.mkdir(parents=True, exist_ok=True)

    async def get_part(
            self, file_id: UUID, offset: int, length: int, suffix: str | None = None,
    ) -> bytes | None:
        file_name = str(file_id)
        if suffix is not None:
            file_name += f"-{suffix}"
        file_path = self._dir / file_name

        try:
            return await asyncio.to_thread(_read_part, file_path, offset, length)
        except FileNotFoundError:
            logger.warning(f"Requested file {file_path} does not exist, even tho it should")
            return None

    async def get_location(self, file_id: UUID, suffix: str | None = None) -> str:
        file_name = str(file_id)
        if suffix is not None:
            file_name += f"-{suffix}"

        file_path = self._dir / file_name
        return str(file_path.absolute())


class LocalFileStorageDocuments(LocalFileStorageComponent):
    NAME = "documents"

    def __init__(self, files_dir: Path) -> None:
        super().__init__(files_dir, self.NAME)


class LocalFileStoragePhotos(LocalFileStorageComponent):
    NAME = "photos"

    def __init__(self, files_dir: Path) -> None:
        super().__init__(files_dir, self.NAME)


class LocalFileStorage(BaseStorage):
    def __init__(self, files_dir: Path) -> None:
        self._dir = files_dir
        self._documents = LocalFileStorageDocuments(files_dir)
        self._photos = LocalFileStoragePhotos(files_dir)

        uploading_dir = self._dir / "uploading"
        self._uploading_small_dir = uploading_dir / "small"
        self._uploading_big_dir = uploading_dir / "big"
        self._uploading_small_dir.mkdir(parents=True, exist_ok=True)
        self._uploading_big_dir.mkdir(parents=True, exist_ok=True)

    async def save_big_part(
            self, file_id: UUID, part_id: int, data: StorageBuffer, part_size: int, is_last: bool,
            suffix: str | None = None,
    ) -> None:
        # TODO: create file lock for each part_id?

        file_name = str(file_id)
        if suffix is not None:
            file_name += f"-{suffix}"

        if is_last:
            file_name += ".last"

        file_path = self._uploading_big_dir / file_name
        offset = 0 if is_last else part_id * part_size
        await asyncio.to_thread(_write_part, file_path, offset, data, is_last)

    async def save_small_part(
            self, file_id: UUID, part_id: int, data: StorageBuffer, suffix: str | None = None,
    ) -> None:
        file_name = str(file_id)
        if suffix is not None:
            file_name += f"-{suffix}"

        if part_id > 0:
            file_name += f".part{part_id}"

        file_path = self._uploading_small_dir / file_name
        await asyncio.to_thread(_write_part, file_path, 0, data, True)

    async def finalize_big_upload_as(
            self, file_id: UUID, as_: StorageType, parts_num: int, part_size: int, suffix: str | None = None,
    ) -> None:
        file_name = str(file_id)
        if suffix is not None:
            file_name += f"-{suffix}"

        src_path = self._uploading_big_dir / file_name
        dst_path = self._dir / as_.value / file_name
        logger.trace(f"Finalizing {src_path} as {as_.value}, moving to {dst_path}")

        last_part_path = self._uploading_big_dir / f"{file_name}.last"

        if parts_num == 1:
            await aiofiles.os.rename(last_part_path, dst_path)
            return

        await aiofiles.os.rename(src_path, dst_path)

        truncate_to_size = part_size * parts_num

        async with aiofiles.open(dst_path, "r+b") as f_out:
            await f_out.seek(0, os.SEEK_END)
            size = await f_out.tell()
            if size > truncate_to_size:
                await f_out.truncate(truncate_to_size)
                return
            if size == truncate_to_size:
                return

            try:
                async with aiofiles.open(last_part_path, "rb") as f_in:
                    await f_out.write(await f_in.read())
            except FileNotFoundError:
                pass
            else:
                await aiofiles.os.remove(last_part_path)

    async def finalize_small_upload_as(
            self, file_id: UUID, as_: StorageType, parts_num: int, suffix: str | None = None,
    ) -> None:
        file_name = str(file_id)
        if suffix is not None:
            file_name += f"-{suffix}"

        src_path = self._uploading_small_dir / file_name
        dst_path = self._dir / as_.value / file_name
        logger.trace(f"Finalizing {src_path} as {as_.value}, moving to {dst_path}")

        await aiofiles.os.rename(src_path, dst_path)

        if parts_num <= 1:
            return

        async with aiofiles.open(dst_path, "r+b") as f_out:
            await f_out.seek(0, os.SEEK_END)
            for part_id in range(1, parts_num):
                append_filename = self._uploading_small_dir / f"{file_name}.part{part_id}"
                async with aiofiles.open(append_filename, "rb") as f_in:
                    await f_out.write(await f_in.read())
                await aiofiles.os.remove(append_filename)

    @property
    def documents(self) -> BaseStorageComponent:
        return self._documents

    @property
    def photos(self) -> BaseStorageComponent:
        return self._photos
