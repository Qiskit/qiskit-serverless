"""Unit tests for the upload of a tar straight to COS: StartUploadUseCase and FinishUploadUseCase."""

import io
import tarfile
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import User
from ibm_botocore.exceptions import ClientError

from api.domain.exceptions.artifact_too_large_error import ArtifactTooLargeError
from api.domain.exceptions.engine_unavailable_exception import EngineUnavailableException
from api.domain.exceptions.function_configuration_exception import FunctionConfigurationException
from api.use_cases.programs.presigned_upload import MAX_SIZE_MB, FinishUploadUseCase, StartUploadUseCase
from api.use_cases.programs.upload_input import UploadFunctionInput
from core.domain.authorization.function_access_result import FunctionAccessResult
from core.models import Program

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("default_ce_project")]

_COS = "core.services.storage.file_storage_fleets.get_cos_client"
_KEY = "users/author/custom_functions/my-fn/upload/function.tar"
ACCESSIBLE = FunctionAccessResult(use_legacy_authorization=True, functions=[])


def _tar_bytes(names=("main.py",)) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 3
            tar.addfile(info, io.BytesIO(b"abc"))
    return buf.getvalue()


@pytest.fixture
def user():
    return User.objects.create_user(username="author")


@pytest.fixture
def cos():
    client = MagicMock()
    tar = _tar_bytes()
    client.get_presigned_put_url.side_effect = lambda **kw: f"https://cos/{kw['key']}?size={kw['size']}"
    client.list_with_metadata.return_value = [{"key": _KEY, "size": len(tar)}]
    client.download_fileobj.side_effect = lambda **kw: kw["fileobj"].write(tar)
    client.tar_size = len(tar)
    with patch(_COS, return_value=client):
        yield client


def _finish(user, size, entrypoint="main.py"):
    return FinishUploadUseCase().execute(
        user, ACCESSIBLE, UploadFunctionInput(title="my-fn", entrypoint=entrypoint), size
    )


def test_start_gives_a_put_url_outside_the_data_folder_and_saves_nothing(user, cos):
    url = StartUploadUseCase().execute(user, ACCESSIBLE, title="my-fn", size=10)

    assert url == f"https://cos/{_KEY}?size=10"
    assert not Program.objects.filter(title="my-fn").exists()


def test_start_refuses_a_tar_over_the_limit(user, cos):
    with pytest.raises(ArtifactTooLargeError):
        StartUploadUseCase().execute(user, ACCESSIBLE, title="my-fn", size=MAX_SIZE_MB * 1024**2 + 1)
    cos.get_presigned_put_url.assert_not_called()


def test_start_refuses_when_there_is_no_active_project(user, cos, default_ce_project):
    default_ce_project.active = False
    default_ce_project.save(update_fields=["active", "updated"])

    with pytest.raises(FunctionConfigurationException, match="Code Engine project"):
        StartUploadUseCase().execute(user, ACCESSIBLE, title="my-fn", size=10)


def test_finish_stores_the_tar_in_the_gateway_like_the_old_upload_and_removes_the_copy_in_cos(user, cos):
    function = _finish(user, cos.tar_size)

    assert function.runner == Program.FLEETS
    assert function.artifact.name.endswith(".tar")
    with function.artifact.open("rb") as stored:
        assert stored.read() == _tar_bytes()
    assert cos.delete_object.call_args.kwargs["key"] == _KEY


@pytest.mark.parametrize("listing", [[], [{"key": _KEY, "size": 1}]])
def test_finish_refuses_a_tar_that_is_missing_or_has_another_size(user, cos, listing):
    cos.list_with_metadata.return_value = listing

    with pytest.raises(FunctionConfigurationException, match="not uploaded"):
        _finish(user, cos.tar_size)
    assert not Program.objects.filter(title="my-fn").exists()


def test_finish_refuses_a_tar_without_the_entrypoint(user, cos):
    with pytest.raises(FunctionConfigurationException, match="Entrypoint"):
        _finish(user, cos.tar_size, entrypoint="other.py")
    cos.delete_object.assert_not_called()


def test_finish_refuses_a_file_that_is_not_a_tar(user, cos):
    cos.download_fileobj.side_effect = lambda **kw: kw["fileobj"].write(b"not a tar")

    with pytest.raises(FunctionConfigurationException, match="not a tar"):
        _finish(user, cos.tar_size)


def test_finish_answers_unavailable_when_cos_fails(user, cos):
    cos.list_with_metadata.side_effect = ClientError({"Error": {"Code": "503", "Message": ""}}, "ListObjectsV2")

    with pytest.raises(EngineUnavailableException):
        _finish(user, cos.tar_size)


def test_upload_moves_a_ray_function_to_fleets(user, cos):
    Program.objects.create(title="my-fn", author=user, runner=Program.RAY)

    assert _finish(user, cos.tar_size).runner == Program.FLEETS
