"""Tests files api."""

import os
import shutil
from unittest.mock import MagicMock
from urllib.parse import urlencode

import pytest
from django.core.management import call_command
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient
from django.contrib.auth import models
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.conf import settings as dj_settings

from core.config_key import ConfigKey
from core.domain.authorization.function_access_result import FunctionAccessResult
from core.models import Config


class TestFilesApi:
    """TestProgramApi."""

    _fake_media_path = os.path.normpath(
        os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "..",
            "resources",
            "fake_media",
        )
    )

    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path, settings, db):
        call_command("loaddata", "tests/fixtures/files_fixtures.json")
        settings.MEDIA_ROOT = str(tmp_path)
        cache.clear()
        Config.add_defaults()
        self.client = APIClient()

    def _authenticate(self, user):
        token = MagicMock()
        token.accessible_functions = FunctionAccessResult(use_legacy_authorization=True)
        self.client.force_authenticate(user=user, token=token)

    def test_files_list_non_authorized(self):
        """Tests files list non-authorized."""
        url = reverse("v1:files-list")
        response = self.client.get(url, format="json")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_files_list_with_empty_params(self):
        """Tests files list using empty params"""
        user = models.User.objects.get(username="test_user")
        self._authenticate(user)
        url = reverse("v1:files-list")
        response = self.client.get(url, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_files_list_from_user_working_dir(self):
        """Tests files list with working dir as user"""
        function = "personal-program"

        shutil.copytree(self._fake_media_path, dj_settings.MEDIA_ROOT, dirs_exist_ok=True)

        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-list")
        response = self.client.get(
            url,
            {
                "function": function,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert sorted(response.data["results"]) == ["artifact_2.tar", "default/"]

    def test_files_list_from_user_without_access_to_function(self):
        """Tests files list with working dir as user where the user has no access to the function"""
        provider = "default"
        function = "Program"

        user = models.User.objects.get(username="test_user")
        self._authenticate(user)
        url = reverse("v1:files-list")
        response = self.client.get(
            url,
            {
                "provider": provider,
                "function": function,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_files_list_from_user_with_access_to_function(self):
        """Tests files list with working dir as user where the user has access to the function"""
        provider = "default"
        function = "Program"

        shutil.copytree(self._fake_media_path, dj_settings.MEDIA_ROOT, dirs_exist_ok=True)

        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-list")
        response = self.client.get(
            url,
            {
                "provider": provider,
                "function": function,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data == {"results": ["user_program_artifact.tar"]}

    def test_files_list_from_a_provider_that_not_exist(self):
        """Tests files list with a provider that it doesn't exist"""
        provider = "noexist"
        function = "Program"

        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-list")
        response = self.client.get(
            url,
            {
                "provider": provider,
                "function": function,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_files_provider_list_using_provider_working_dir(self):
        """Tests files provider list with working dir as provider"""
        provider = "default"
        function = "Program"

        shutil.copytree(self._fake_media_path, dj_settings.MEDIA_ROOT, dirs_exist_ok=True)

        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-provider-list")
        response = self.client.get(
            url,
            {
                "provider": provider,
                "function": function,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data == {"results": ["provider_program_artifact.tar"]}

    def test_files_provider_list_with_a_user_that_has_no_access_to_provider(self):
        """Tests files provider list with working dir as provider"""
        provider = "default"
        function = "Program"

        user = models.User.objects.get(username="test_user")
        self._authenticate(user)
        url = reverse("v1:files-provider-list")
        response = self.client.get(
            url,
            {
                "provider": provider,
                "function": function,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_non_existing_file_download(self):
        """Tests downloading non-existing file."""
        file = "non_existing_file.tar"
        function = "personal-program"

        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-download")
        response = self.client.get(
            url,
            {
                "file": file,
                "function": function,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_file_download(self):
        """Tests downloading an existing file."""
        shutil.copytree(self._fake_media_path, dj_settings.MEDIA_ROOT, dirs_exist_ok=True)

        file = "artifact_2.tar"
        function = "personal-program"

        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-download")
        response = self.client.get(
            url,
            {
                "file": file,
                "function": function,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.streaming

    def test_non_existing_provider_file_download(self):
        """Tests downloading a non-existing file from a provider storage."""
        file = "non-existing_artifact.tar"
        provider = "default"
        function = "Program"

        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-provider-download")
        response = self.client.get(
            url,
            {
                "file": file,
                "provider": provider,
                "function": function,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_provider_file_download(self):
        """Tests downloading a file from a provider storage."""
        shutil.copytree(self._fake_media_path, dj_settings.MEDIA_ROOT, dirs_exist_ok=True)

        file = "provider_program_artifact.tar"
        provider = "default"
        function = "Program"

        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-provider-download")
        response = self.client.get(
            url,
            {
                "file": file,
                "provider": provider,
                "function": function,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.streaming

    def test_file_download_with_sub_path(self, settings):
        """Downloading a file uploaded under sub_path finds it there, not at the root.

        Regression: file_download had no sub_path parameter at all, unlike list/upload/delete,
        so a file nested under a sub-directory (e.g. a job-id folder) could be listed but not
        downloaded.
        """
        settings.UPLOAD_FILE_VALID_MIME_TYPES = ["text/plain"]
        function = "personal-program"
        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)

        upload = SimpleUploadedFile("samples.npz", b"nested job output")
        upload_url = reverse("v1:files-upload")
        response = self.client.post(
            f"{upload_url}?{urlencode({'function': function, 'sub_path': 'moo_qaoa/job123'})}",
            {"file": upload},
            format="multipart",
        )
        assert response.status_code == status.HTTP_200_OK

        download_url = reverse("v1:files-download")
        query_params = {"function": function, "file": "samples.npz", "sub_path": "moo_qaoa/job123"}
        response = self.client.get(f"{download_url}?{urlencode(query_params)}", format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.streaming
        assert b"".join(response.streaming_content) == b"nested job output"

        # Without the matching sub_path, the file isn't visible at the root.
        query_params = {"function": function, "file": "samples.npz"}
        response = self.client.get(f"{download_url}?{urlencode(query_params)}", format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_file_delete(self):
        """Tests delete file."""
        function = "personal-program"
        file = "artifact_delete.tar"
        username = "test_user_2"
        function_path = os.path.join(dj_settings.MEDIA_ROOT, username)

        os.makedirs(function_path, exist_ok=True)

        with open(os.path.join(function_path, file), "w+") as fp:
            fp.write("This is first line")

        query_params = {"function": function, "file": file}
        user = models.User.objects.get(username=username)
        self._authenticate(user)
        url = reverse("v1:files-delete")
        response = self.client.delete(f"{url}?{urlencode(query_params)}")
        assert response.status_code == status.HTTP_200_OK

    def test_provider_file_delete(self):
        """Tests delete file."""
        provider = "default"
        function = "Program"
        file = "artifact_delete.tar"
        username = "test_user_2"
        function_path = os.path.join(dj_settings.MEDIA_ROOT, provider, function)

        os.makedirs(function_path, exist_ok=True)

        with open(os.path.join(function_path, file), "w+") as fp:
            fp.write("This is first line")

        query_params = {"function": function, "provider": provider, "file": file}
        user = models.User.objects.get(username=username)
        self._authenticate(user)
        url = reverse("v1:files-provider-delete")
        response = self.client.delete(f"{url}?{urlencode(query_params)}")
        assert response.status_code == status.HTTP_200_OK

    def test_non_existing_file_delete(self):
        """Tests delete file."""
        function = "personal-program"
        file = "non-existing-artifact_delete.tar"
        username = "test_user_2"

        query_params = {"function": function, "file": file}
        user = models.User.objects.get(username=username)
        self._authenticate(user)
        url = reverse("v1:files-delete")
        response = self.client.delete(f"{url}?{urlencode(query_params)}")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_non_existing_provider_file_delete(self):
        """Tests delete file."""
        provider = "default"
        function = "Program"
        file = "non-existing-artifact_delete.tar"
        username = "test_user_2"

        query_params = {"function": function, "provider": provider, "file": file}
        user = models.User.objects.get(username=username)
        self._authenticate(user)
        url = reverse("v1:files-provider-delete")
        response = self.client.delete(f"{url}?{urlencode(query_params)}")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_file_upload(self, settings):
        """Tests uploading existing file."""
        settings.UPLOAD_FILE_VALID_MIME_TYPES = ["text/plain"]
        function = "personal-program"
        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-upload")

        with open("README.md") as f:
            query_params = {"function": function}
            response = self.client.post(
                f"{url}?{urlencode(query_params)}",
                {"file": f},
                format="multipart",
            )

            assert response.status_code == status.HTTP_200_OK
            assert os.path.exists(os.path.join(dj_settings.MEDIA_ROOT, "test_user_2", "README.md"))

    def test_upload_then_delete_file_with_plus_in_name(self, settings):
        """A name with a "+" (e.g. a CUDA wheel) uploads and then deletes by the same name.

        Regression: upload stored the file under the sanitize_file_path form ("+" -> "_"), but
        delete sanitized the name differently (stripping "+" entirely), so the two keys never
        matched and the file could be uploaded but never removed. Both paths now agree.
        """
        settings.UPLOAD_FILE_VALID_MIME_TYPES = ["text/plain"]
        function = "personal-program"
        username = "test_user_2"
        user = models.User.objects.get(username=username)
        self._authenticate(user)

        # Content sniffs as text/plain; the "+" lives only in the name.
        upload = SimpleUploadedFile("torch-2.1+cu121.whl", b"not a real wheel, just text\n")
        upload_url = reverse("v1:files-upload")
        response = self.client.post(
            f"{upload_url}?{urlencode({'function': function})}",
            {"file": upload},
            format="multipart",
        )
        assert response.status_code == status.HTTP_200_OK

        # Stored under the sanitized ("+"-as-"_") name, not the raw name.
        stored = os.path.join(dj_settings.MEDIA_ROOT, username, "torch-2.1_cu121.whl")
        assert os.path.exists(stored)
        assert not os.path.exists(os.path.join(dj_settings.MEDIA_ROOT, username, "torch-2.1+cu121.whl"))

        # Deleting by the original "+" name must remove the stored file, not silently no-op.
        delete_url = reverse("v1:files-delete")
        query_params = {"function": function, "file": "torch-2.1+cu121.whl"}
        response = self.client.delete(f"{delete_url}?{urlencode(query_params)}")
        assert response.status_code == status.HTTP_200_OK
        assert not os.path.exists(stored)

    def test_provider_file_upload(self, settings):
        """Tests uploading existing file."""
        settings.UPLOAD_FILE_VALID_MIME_TYPES = ["text/plain"]
        provider = "default"
        function = "Program"
        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-provider-upload")

        with open("README.md") as f:
            query_params = {"function": function, "provider": provider}
            response = self.client.post(
                f"{url}?{urlencode(query_params)}",
                {"file": f},
                format="multipart",
            )

            assert response.status_code == status.HTTP_200_OK
            assert os.path.exists(os.path.join(dj_settings.MEDIA_ROOT, "default", "Program", "README.md"))

    def test_provider_file_upload_default_values(self):
        """Tests uploading existing file."""
        provider = "default"
        function = "Program"
        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-provider-upload")

        path_to_resource_artifact = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "..",
            "resources",
            "artifact.tar",
        )

        with open(path_to_resource_artifact, "rb") as f:
            query_params = {"function": function, "provider": provider}
            response = self.client.post(
                f"{url}?{urlencode(query_params)}",
                {"file": f},
                format="multipart",
            )

            assert response.status_code == status.HTTP_200_OK
            assert os.path.exists(os.path.join(dj_settings.MEDIA_ROOT, "default", "Program", "artifact.tar"))

    def test_file_upload_wrong_type(self):
        """Tests uploading existing file."""
        Config.set(ConfigKey.UPLOAD_FILE_VALID_MIME_TYPES, '["image/jpeg"]')
        function = "personal-program"
        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-upload")

        with open("README.md") as f:
            query_params = {"function": function}
            response = self.client.post(
                f"{url}?{urlencode(query_params)}",
                {"file": f},
                format="multipart",
            )

            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert not os.path.exists(os.path.join(dj_settings.MEDIA_ROOT, "test_user_2", "README.md"))

    def test_file_upload_wrong_type_default_values(self):
        """Tests uploading existing file."""
        function = "personal-program"
        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-upload")

        path_to_resource_artifact = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "..",
            "resources",
            "test-img.png",
        )

        with open(path_to_resource_artifact, "rb") as f:
            query_params = {"function": function}
            response = self.client.post(
                f"{url}?{urlencode(query_params)}",
                {"file": f},
                format="multipart",
            )

            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert not os.path.exists(os.path.join(dj_settings.MEDIA_ROOT, "test_user_2", "test-png.png"))

    def test_provider_file_upload_no_file(self):
        """Tests uploading existing file."""
        provider = "default"
        function = "Program"
        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-provider-upload")

        query_params = {"function": function, "provider": provider}
        response = self.client.post(
            f"{url}?{urlencode(query_params)}",
            format="multipart",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_file_upload_no_file(self):
        """Tests uploading existing file."""
        function = "personal-program"
        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-upload")

        query_params = {"function": function}
        response = self.client.post(
            f"{url}?{urlencode(query_params)}",
            format="multipart",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_escape_directory(self):
        """Tests directory escape / injection."""
        function = "personal-program"
        user = models.User.objects.get(username="test_user_2")
        self._authenticate(user)
        url = reverse("v1:files-download")

        response = self.client.get(
            url,
            {
                "file": "../test_user/artifact.tar",
                "function": function,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

        response = self.client.get(
            url,
            {
                "file": "../test_user/artifact.tar/",
                "function": function,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
