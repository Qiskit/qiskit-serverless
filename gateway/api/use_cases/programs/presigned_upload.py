"""Use cases: upload the tar of a custom Fleets function straight to COS with a presigned URL."""

import logging
import os
import tarfile
from tempfile import TemporaryFile

from django.contrib.auth.models import AbstractUser
from django.core.files import File
from ibm_botocore.exceptions import BotoCoreError, ClientError

from api.access_policies.programs import ProgramAccessPolicies
from api.domain.exceptions.artifact_too_large_error import ArtifactTooLargeError
from api.domain.exceptions.custom_function_not_entitled_exception import CustomFunctionNotEntitledException
from api.domain.exceptions.engine_unavailable_exception import EngineUnavailableException
from api.domain.exceptions.function_configuration_exception import FunctionConfigurationException
from api.use_cases.programs.upload import UploadFunctionUseCase, no_ce_project_message
from api.use_cases.programs.upload_input import UploadFunctionInput
from core.domain.authorization.function_access_result import FunctionAccessResult
from core.models import CodeEngineProject, Program as Function
from core.services.storage.file_storage_fleets import FileStorageFleets

logger = logging.getLogger("api.use_cases.programs.presigned_upload")

UPLOAD_URL_SECONDS = 300
MAX_SIZE_MB = 50


def _fleets_function(user: AbstractUser, accessible_functions: FunctionAccessResult, title: str) -> Function:
    """The user's custom function as Fleets, with its Code Engine project, new and unsaved when it does not exist."""
    if not ProgramAccessPolicies.can_create(user, accessible_functions):
        raise CustomFunctionNotEntitledException(title=title, operation=CustomFunctionNotEntitledException.UPLOAD)
    function = Function.objects.filter(title=title, author=user).first() or Function(title=title, author=user)
    function.runner = Function.FLEETS
    CodeEngineProject.objects.assign_to_program(function)
    if not function.code_engine_project:
        raise FunctionConfigurationException(no_ce_project_message(function))
    return function


def _check_size(size: int) -> None:
    """Raise when the tar is larger than the SDK's limit."""
    if size > MAX_SIZE_MB * 1024**2:
        raise ArtifactTooLargeError(size, MAX_SIZE_MB)


class StartUploadUseCase:
    """Check the user may upload the function, and give it a URL to PUT its tar to."""

    def execute(self, user: AbstractUser, accessible_functions: FunctionAccessResult, *, title: str, size: int) -> str:
        """The PUT URL of the tar, signed for ``size`` bytes. Saves nothing."""
        _check_size(size)
        function = _fleets_function(user, accessible_functions, title)
        url = FileStorageFleets(user.username, function).presigned_upload_tar_put_url(size, UPLOAD_URL_SECONDS)
        logger.info("user_id=%s program=%s size=%s | Upload started", user.id, title, size)
        return url


class FinishUploadUseCase:
    """Save the function, after the client PUT its tar to COS."""

    def execute(
        self,
        user: AbstractUser,
        accessible_functions: FunctionAccessResult,
        data: UploadFunctionInput,
        size: int,
    ) -> Function:
        """The saved function, whose tar is now stored by the gateway like in ``/programs/upload/``.

        Raises when the tar is not in COS with ``size`` bytes, or is not a tar with the entrypoint.
        """
        _check_size(size)
        function = _fleets_function(user, accessible_functions, data.title)
        storage = FileStorageFleets(user.username, function)
        try:
            if storage.uploaded_tar_size() != size:
                raise FunctionConfigurationException("The tar was not uploaded with its size, upload it again.")
            with TemporaryFile() as tar_file:
                storage.download_uploaded_tar(tar_file)
                self._check_tar(tar_file, data.entrypoint)
                tar_file.seek(0)
                data.artifact = File(tar_file, name=f"{data.title}.tar")
                data.runner = Function.FLEETS
                saved = UploadFunctionUseCase().execute(user, accessible_functions, data)
        except (ClientError, BotoCoreError) as ex:
            logger.warning("user_id=%s program=%s | Tar not read from COS: %s", user.id, data.title, ex)
            raise EngineUnavailableException("The upload could not be finished right now, please retry.") from ex

        try:
            storage.remove_uploaded_tar()
        except (ClientError, BotoCoreError) as ex:
            logger.warning("user_id=%s program=%s | Uploaded tar not removed from COS: %s", user.id, data.title, ex)
        return saved

    @staticmethod
    def _check_tar(tar_file, entrypoint: str) -> None:
        """Raise when the file is not a tar, or has no entrypoint."""
        tar_file.seek(0)
        try:
            with tarfile.open(fileobj=tar_file) as tar:
                names = {os.path.normpath(member.name) for member in tar.getmembers() if member.isfile()}
        except tarfile.TarError as ex:
            raise FunctionConfigurationException("The uploaded file is not a tar.") from ex
        if entrypoint not in names:
            raise FunctionConfigurationException(f"Entrypoint file '{entrypoint}' is not in the tar.")
