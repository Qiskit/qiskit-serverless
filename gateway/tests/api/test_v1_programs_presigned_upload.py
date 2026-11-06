"""API tests of /programs/upload/start and /programs/upload/finish."""

import io
import tarfile
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import User
from rest_framework import status
from rest_framework.test import APIClient

from api.use_cases.programs.presigned_upload import MAX_SIZE_MB
from core.models import Program
from tests.utils import TestUtils

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("default_ce_project")]

_COS = "core.services.storage.file_storage_fleets.get_cos_client"
_KEY = "users/author/custom_functions/my-fn/upload/function.tar"


def _tar_bytes() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("main.py")
        info.size = 3
        tar.addfile(info, io.BytesIO(b"abc"))
    return buf.getvalue()


@pytest.fixture
def cos():
    client = MagicMock()
    tar = _tar_bytes()
    client.get_presigned_put_url.side_effect = lambda **kw: f"https://cos/{kw['key']}"
    client.list_with_metadata.return_value = [{"key": _KEY, "size": len(tar)}]
    client.download_fileobj.side_effect = lambda **kw: kw["fileobj"].write(tar)
    client.tar_size = len(tar)
    with patch(_COS, return_value=client):
        yield client


@pytest.fixture
def user():
    return User.objects.create_user(username="author")


@pytest.fixture
def client(user):
    api = APIClient()
    TestUtils.authorize_client(user=user, client=api)
    return api


def _start(client, title, size):
    return client.post("/api/v1/programs/upload/start/", data={"title": title, "size": size}, format="json")


def _finish(client, size, **fields):
    return client.post(
        "/api/v1/programs/upload/finish/",
        data={"title": "my-fn", "entrypoint": "main.py", "size": size, **fields},
        format="multipart",
    )


def test_start_then_finish_saves_a_fleets_function_with_its_tar(client, cos):
    start = _start(client, "my-fn", cos.tar_size)
    assert start.status_code == status.HTTP_200_OK
    assert start.data == {"url": f"https://cos/{_KEY}"}

    finish = _finish(client, cos.tar_size)

    assert finish.status_code == status.HTTP_200_OK
    function = Program.objects.get(title="my-fn")
    assert function.runner == Program.FLEETS
    assert function.artifact.name.endswith(".tar")


def test_start_answers_413_for_a_tar_over_the_limit(client, cos):
    assert _start(client, "my-fn", MAX_SIZE_MB * 1024**2 + 1).status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE


def test_start_refuses_a_provider_function(client, cos):
    assert _start(client, "acme/pfunc", 10).status_code == status.HTTP_400_BAD_REQUEST
    cos.get_presigned_put_url.assert_not_called()


def test_finish_ignores_an_image(client, cos):
    finish = _finish(client, cos.tar_size, image="icr.io/acme/img:1")

    assert finish.status_code == status.HTTP_200_OK
    assert not Program.objects.get(title="my-fn").image


def test_finish_answers_400_when_the_tar_was_not_uploaded(client, cos):
    cos.list_with_metadata.return_value = []

    assert _finish(client, cos.tar_size).status_code == status.HTTP_400_BAD_REQUEST
