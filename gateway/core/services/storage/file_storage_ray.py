"""
This module handle the access to the files store
"""

import glob
import logging
import mimetypes
import os
from typing import Iterator, Optional, Tuple
from wsgiref.util import FileWrapper

from django.core.files import File

from core.models import Program
from core.services.storage.enums.working_dir import WorkingDir
from core.services.storage.file_storage import FileStorage
from core.services.storage.path_builder import PathBuilder
from core.utils import sanitize_file_path, sanitize_sub_path

logger = logging.getLogger("core.FileStorage")


class FileStorageRay(FileStorage):
    """
    The main objective of this class is to manage the access of the users to their storage.
    """

    def __init__(
        self,
        username: str,
        function: Program,
    ) -> None:
        """
        Initialize FileStorage with a function instance.

        Args:
            username: User's username
            working_dir: Working directory type (USER_STORAGE or PROVIDER_STORAGE)
            function: Program model instance containing title and provider
        """
        function_title = function.title
        provider_name = function.provider.name if function.provider else None

        self.public_path = PathBuilder.absolute_path(
            working_dir=WorkingDir.USER_STORAGE,
            username=username,
            function_title=function_title,
            provider_name=provider_name,
            extra_sub_path=None,
        )
        self.public_sub_path = PathBuilder.sub_path(
            working_dir=WorkingDir.USER_STORAGE,
            username=username,
            function_title=function_title,
            provider_name=provider_name,
            extra_sub_path=None,
        )
        if provider_name:
            self.private_path = PathBuilder.absolute_path(
                working_dir=WorkingDir.PROVIDER_STORAGE,
                username=username,
                function_title=function_title,
                provider_name=provider_name,
                extra_sub_path=None,
            )
            self.private_sub_path = PathBuilder.sub_path(
                working_dir=WorkingDir.PROVIDER_STORAGE,
                username=username,
                function_title=function_title,
                provider_name=provider_name,
                extra_sub_path=None,
            )
        else:
            self.private_path = None
            self.private_sub_path = None

    def get_public_files(self, sub_path: str = "") -> list[str]:
        """
        This method returns the entries directly under ``sub_path``, one level deep:
            - It returns only entries from a user or a provider file storage
            - A sub-directory name is suffixed with ``"/"`` so it can be told apart from a file;
                its own contents are not listed (never recursive).

        Args:
            sub_path (str): optional, already-sanitized relative directory under the public
                folder to list (e.g. ``"wheels"``). Empty lists the folder root.

        Returns:
            list[str]: file names and directory names (the latter suffixed with ``"/"``)
        """

        return self._get_entries_in_path(self.public_path, sub_path)

    def get_private_files(self) -> list[str]:
        """
        This method returns a list of file names following the next rules:
            - It returns only files from a user or a provider file storage
            - Directories are excluded

        Returns:
            list[str]: list of file names
        """

        return self._get_files_in_path(self.private_path)

    def _get_files_in_path(self, folder_path: str, sub_path: str = "") -> list[str]:
        """Auxiliary method for getting files only, optionally within a sanitized sub-directory."""
        safe_sub_path = sanitize_sub_path(sub_path)
        target = os.path.join(folder_path, safe_sub_path) if safe_sub_path else folder_path
        logger.info("[get_files] Listing files in: %s", target)
        return [os.path.basename(path) for path in glob.glob(f"{target}/*") if os.path.isfile(path)]

    def _get_entries_in_path(self, folder_path: str, sub_path: str = "") -> list[str]:
        """Auxiliary method for getting files and one level of sub-directories (never recursive),
        optionally within a sanitized sub-directory. A directory name is suffixed with "/"."""
        safe_sub_path = sanitize_sub_path(sub_path)
        target = os.path.join(folder_path, safe_sub_path) if safe_sub_path else folder_path
        entries = []
        for path in glob.glob(f"{target}/*"):
            name = os.path.basename(path)
            entries.append(f"{name}/" if os.path.isdir(path) else name)
        return entries

    def get_public_file(self, file_name: str) -> Optional[Tuple[FileWrapper, str, int]]:
        """
        This method returns a file from file_name:
            - Only files with supported extensions are available to download
            - It returns only a file from a user or a provider file storage
            - FileWrapper is iterable only from the file system. From mounted COS volumes, use get_file_stream instead

        Args:
            file_name (str): the name of the file to download

        Returns:
            FileWrapper: the file itself
            str: with the type of the file
            int: with the size of the file
        """

        return self._get_file_in_folder(self.public_path, file_name)

    def get_private_file(self, file_name: str) -> Optional[Tuple[FileWrapper, str, int]]:
        """
        This method returns a file from file_name:
            - Only files with supported extensions are available to download
            - It returns only a file from a user or a provider file storage
            - FileWrapper is iterable only from the file system. From mounted COS volumes, use get_file_stream instead

        Args:
            file_name (str): the name of the file to download

        Returns:
            FileWrapper: the file itself
            str: with the type of the file
            int: with the size of the file
        """

        return self._get_file_in_folder(self.private_path, file_name)

    def _get_file_in_folder(self, folder_path: str, file_name: str) -> Optional[Tuple[FileWrapper, str, int]]:
        """
        Auxiliary method for getting one file
        """

        file_name_path = os.path.basename(file_name)
        path_to_file = sanitize_file_path(os.path.join(folder_path, file_name_path))

        if not os.path.exists(path_to_file):
            logger.warning("[get_file] File not found: %s", path_to_file)
            return None

        # We can not use context manager here. Django close the file automatically:
        # https://docs.djangoproject.com/en/5.1/ref/request-response/#fileresponse-objects
        file_wrapper = FileWrapper(open(path_to_file, "rb"))  # pylint: disable=consider-using-with

        file_type = mimetypes.guess_type(path_to_file)[0]
        file_size = os.path.getsize(path_to_file)

        logger.info("[get_file] Reading file: %s", path_to_file)

        return file_wrapper, file_type, file_size

    def get_public_file_stream(
        self, file_name: str, chunk_size: int = 65536, sub_path: str = ""
    ) -> Optional[Tuple[Iterator[bytes], str, int]]:
        """
        This method returns a streaming generator for a file that we can use for large files

        Args:
            file_name (str): the name of the file to download
            chunk_size (int): bytes per chunk (default 64 KB)
            sub_path (str): optional, already-sanitized relative directory under the public
                folder the file lives in (e.g. ``"wheels"``). Empty means the folder root.

        Returns:
            Iterator[bytes]: generator that yields file chunks
            str: with the type of the file
            int: with the size of the file
        """

        return self._get_file_stream_in_folder(self.public_path, file_name, chunk_size, sub_path)

    def get_private_file_stream(
        self, file_name: str, chunk_size: int = 65536
    ) -> Optional[Tuple[Iterator[bytes], str, int]]:
        """
        This method returns a streaming generator for a file that we can use for large files

        Args:
            file_name (str): the name of the file to download
            chunk_size (int): bytes per chunk (default 64 KB)

        Returns:
            Iterator[bytes]: generator that yields file chunks
            str: with the type of the file
            int: with the size of the file
        """

        return self._get_file_stream_in_folder(self.private_path, file_name, chunk_size)

    def _get_file_stream_in_folder(
        self, folder_path: str, file_name: str, chunk_size: int = 65536, sub_path: str = ""
    ) -> Optional[Tuple[Iterator[bytes], str, int]]:
        """
        This method returns a streaming generator for a file that we can use for large files

        Args:
            file_name (str): the name of the file to download
            chunk_size (int): bytes per chunk (default 64 KB)
            sub_path (str): optional, already-sanitized relative directory under ``folder_path``.

        Returns:
            Iterator[bytes]: generator that yields file chunks
            str: with the type of the file
            int: with the size of the file
        """

        file_name_path = os.path.basename(file_name)
        safe_sub_path = sanitize_sub_path(sub_path)
        folder = os.path.join(folder_path, safe_sub_path) if safe_sub_path else folder_path
        path_to_file = sanitize_file_path(os.path.join(folder, file_name_path))

        if not os.path.exists(path_to_file):
            logger.warning("[get_file_stream] File not found: %s", path_to_file)
            return None

        def _stream_chunks():
            with open(path_to_file, "rb") as file_handle:
                while chunk := file_handle.read(chunk_size):
                    yield chunk

        file_type = mimetypes.guess_type(path_to_file)[0]
        file_size = os.path.getsize(path_to_file)

        logger.info("[get_file_stream] Streaming file: %s", path_to_file)

        return _stream_chunks(), file_type, file_size

    def upload_public_file(self, file: File, sub_path: str = "") -> str:
        """
        This method uploads a file to the specific path:
            - Only files with supported extensions are available to download
            - It returns only a file from a user or a provider file storage

        Args:
            file (django.File): the file to store in the specific path
            sub_path (str): optional, already-sanitized relative directory under the public
                folder (e.g. ``"wheels"``). Empty means the folder root.

        Returns:
            str: the path where the file was stored
        """
        return self._upload_file_to_folder(self.public_path, file, sub_path)

    def upload_private_file(self, file: File) -> str:
        """
        This method uploads a file to the specific path:
            - Only files with supported extensions are available to download
            - It returns only a file from a user or a provider file storage

        Args:
            file (django.File): the file to store in the specific path

        Returns:
            str: the path where the file was stored
        """
        return self._upload_file_to_folder(self.private_path, file)

    def _upload_file_to_folder(self, folder_path: str, file: File, sub_path: str = "") -> str:
        """
        This method uploads a file to the specific path:
            - Only files with supported extensions are available to download
            - It returns only a file from a user or a provider file storage

        Args:
            file (django.File): the file to store in the specific path
            sub_path (str): optional, already-sanitized relative directory under ``folder_path``.

        Returns:
            str: the path where the file was stored
        """

        file_name = sanitize_file_path(file.name)
        basename = os.path.basename(file_name)
        # sub_path is sanitized at the API boundary; re-sanitize here for defense in depth.
        safe_sub_path = sanitize_sub_path(sub_path)
        destination_folder = os.path.join(folder_path, safe_sub_path) if safe_sub_path else folder_path
        os.makedirs(destination_folder, exist_ok=True)
        path_to_file = sanitize_file_path(os.path.join(destination_folder, basename))

        with open(path_to_file, "wb+") as destination:
            for chunk in file.chunks():
                destination.write(chunk)

        logger.info("[upload_file] File written: %s", path_to_file)
        return path_to_file

    def remove_public_file(self, file_name: str, sub_path: str = "") -> bool:
        """
        This method removes a file in the path of file_name

        Args:
            file_name (str): the name of the file to remove
            sub_path (str): optional, already-sanitized relative directory under the public
                folder the file lives in (e.g. ``"wheels"``). Empty means the folder root.

        Returns:
            - True if it was deleted
            - False otherwise
        """
        return self._remove_file_from_folder(self.public_path, file_name, sub_path)

    def remove_private_file(self, file_name: str) -> bool:
        """
        This method removes a file in the path of file_name

        Args:
            file_name (str): the name of the file to remove

        Returns:
            - True if it was deleted
            - False otherwise
        """
        return self._remove_file_from_folder(self.private_path, file_name)

    def _remove_file_from_folder(self, folder_path: str, file_name: str, sub_path: str = "") -> bool:
        """
        This method removes a file in the path of file_name

        Args:
            file_name (str): the name of the file to remove
            sub_path (str): optional, already-sanitized relative directory under ``folder_path``.

        Returns:
            - True if it was deleted
            - False otherwise
        """

        file_name_path = os.path.basename(file_name)
        safe_sub_path = sanitize_sub_path(sub_path)
        folder = os.path.join(folder_path, safe_sub_path) if safe_sub_path else folder_path
        path_to_file = sanitize_file_path(os.path.join(folder, file_name_path))

        try:
            os.remove(path_to_file)
        except FileNotFoundError:
            logger.warning("[remove_file] File not found: %s", path_to_file)
            return False
        except OSError as ex:
            logger.warning("[remove_file] Error deleting %s | OSError: %s", path_to_file, ex.strerror)
            return False

        logger.info("[remove_file] File removed: %s", path_to_file)
        return True
