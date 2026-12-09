"""
API V1: Download file end-point.
"""

# pylint: disable=duplicate-code
import logging
from typing import Iterator, Tuple, cast
from django.http import StreamingHttpResponse
from django.contrib.auth.models import AbstractUser
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import permissions, status
from rest_framework.decorators import permission_classes
from rest_framework.request import Request
from rest_framework import serializers


from api.use_cases.files.download import FilesDownloadUseCase
from api.v1.exception_handler import endpoint_handle_exceptions
from api.v1.endpoint_decorator import endpoint
from api.utils import sanitize_file_name, sanitize_name
from core.domain.authorization.function_access_result import FunctionAccessResult
from core.utils import sanitize_sub_path

logger = logging.getLogger("api.api.v1.views.files.download")

# pylint: disable=abstract-method


class InputSerializer(serializers.Serializer):
    """
    Validate and sanitize the input
    """

    function = serializers.CharField(required=True)
    provider = serializers.CharField(required=False, default=None)
    file = serializers.CharField(required=True)
    sub_path = serializers.CharField(required=False, default="")

    class Meta:
        """Meta class to define input serializer name"""

        ref_name = "FilesDownloadInputSerializer"

    def validate_function(self, value: str):
        """
        Validates the function title
        """
        return sanitize_name(value)

    def validate_provider(self, value: str):
        """
        Validates the proivider name
        """
        return sanitize_name(value)

    def validate_file(self, value: str):
        """
        Validates the file name
        """
        return sanitize_file_name(value)

    def validate_sub_path(self, value: str):
        """
        Sanitize the optional sub-directory into a safe relative path.
        """
        return sanitize_sub_path(value)


@swagger_auto_schema(
    method="get",
    operation_description="Download a specific file in the user storage",
    manual_parameters=[
        openapi.Parameter(
            "file",
            openapi.IN_QUERY,
            description="File name",
            type=openapi.TYPE_STRING,
            required=True,
        ),
        openapi.Parameter(
            "function",
            openapi.IN_QUERY,
            description="Qiskit Function title",
            type=openapi.TYPE_STRING,
            required=True,
        ),
        openapi.Parameter(
            "provider",
            openapi.IN_QUERY,
            description="Provider name",
            type=openapi.TYPE_STRING,
            required=False,
        ),
        openapi.Parameter(
            "sub_path",
            openapi.IN_QUERY,
            description="Optional sub-directory to download the file from",
            type=openapi.TYPE_STRING,
            required=False,
        ),
    ],
    responses={
        status.HTTP_200_OK: openapi.Response(
            description="Requested file",
            content_type="application/octet-stream",
            schema=openapi.Schema(type=openapi.TYPE_FILE),
        ),
        status.HTTP_404_NOT_FOUND: openapi.Response(
            description="File not found.",
        ),
        status.HTTP_401_UNAUTHORIZED: openapi.Response(
            description="Authentication credentials were not provided or are invalid."
        ),
    },
)
@endpoint("files/download", method="GET")
@permission_classes([permissions.IsAuthenticated])
@endpoint_handle_exceptions
def files_download(request: Request) -> StreamingHttpResponse:
    """
    Download a file from the user storage
    """
    serializer = InputSerializer(data=request.query_params)
    serializer.is_valid(raise_exception=True)

    function = serializer.validated_data.get("function")
    provider = serializer.validated_data.get("provider")
    file = serializer.validated_data.get("file")
    sub_path = serializer.validated_data.get("sub_path", "")

    user = cast(AbstractUser, request.user)
    accessible_functions = cast(FunctionAccessResult, request.auth.accessible_functions)
    logger.info(
        "[files-download] user_id=%s function=%s provider=%s file=%s sub_path=%s accessible_functions=%s",
        user.id,
        function,
        provider,
        file,
        sub_path,
        accessible_functions,
    )

    result: Tuple[Iterator[bytes], str, int] = FilesDownloadUseCase().execute(
        user, provider, function, file, sub_path=sub_path, accessible_functions=accessible_functions
    )
    logger.info(
        "[files-download] user_id=%s function=%s provider=%s file=%s sub_path=%s | File downloaded ok",
        user.id,
        function,
        provider,
        file,
        sub_path,
    )
    generator, file_type, file_size = result
    response = StreamingHttpResponse(generator, content_type=file_type)
    response["Content-Length"] = file_size
    response["Content-Disposition"] = f"attachment; filename={file}"
    return response
