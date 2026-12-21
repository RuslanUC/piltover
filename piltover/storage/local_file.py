import os
from pathlib import Path
from uuid import UUID

import aiofiles
import aiofiles.os
from loguru import logger

from .base import BaseStorage, BaseStorageComponent, StorageType, StorageBuffer


async def async_touch(path: Path) -> None:
    async with aiofiles.open(path, "a"):
        ...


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
            async with aiofiles.open(file_path, "rb") as f:
                await f.seek(offset)
                return await f.read(length)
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
        await async_touch(file_path)

        async with aiofiles.open(file_path, "r+b") as f:
            if not is_last:
                await f.seek(part_id * part_size)
            await f.write(data)
            if is_last:
                await f.truncate(len(data))

    async def save_small_part(
            self, file_id: UUID, part_id: int, data: StorageBuffer, suffix: str | None = None,
    ) -> None:
        file_name = str(file_id)
        if suffix is not None:
            file_name += f"-{suffix}"

        if part_id > 0:
            file_name += f".part{part_id}"

        file_path = self._uploading_small_dir / file_name
        await async_touch(file_path)

        async with aiofiles.open(file_path, "r+b") as f:
            await f.write(data)
            await f.truncate(len(data))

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

            if last_part_path.exists():
                async with aiofiles.open(last_part_path, "rb") as f_in:
                    await f_out.write(await f_in.read())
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
