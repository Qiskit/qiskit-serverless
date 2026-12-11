"""
API V1: List files end-point.
"""

# pylint: disable=duplicate-code
import logging
from typing import cast
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from django.contrib.auth.models import AbstractUser
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.decorators import permission_classes
from rest_framework.request import Request
from rest_framework import serializers


from api.use_cases.files.list import FilesListUseCase
from api.v1.exception_handler import endpoint_handle_exceptions
from api.v1.endpoint_decorator import endpoint
from api.utils import sanitize_name
from core.utils import sanitize_sub_path
from core.domain.authorization.function_access_result import FunctionAccessResult

logger = logging.getLogger("api.api.v1.views.files.list")

# pylint: disable=abstract-method


class InputSerializer(serializers.Serializer):
    """
    Validate and sanitize the input
    """

    function = serializers.CharField(required=True)
    provider = serializers.CharField(required=False, default=None)
    sub_path = serializers.CharField(required=False, default="")

    class Meta:
        """Meta class to define input serializer name"""

        ref_name = "FilesListInputSerializer"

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

    def validate_sub_path(self, value: str):
        """
        Sanitize the optional sub-directory into a safe relative path.
        """
        return sanitize_sub_path(value)


@swagger_auto_schema(
    method="get",
    operation_description=(
        "List of entries directly under the user directory (or sub_path), one level deep. "
        "A sub-directory name is suffixed with '/' and is not expanded; list again with that "
        "name (minus the trailing '/') as sub_path to see its contents."
    ),
    manual_parameters=[
        openapi.Parameter(
            "provider",
            openapi.IN_QUERY,
            description="the provider name",
            type=openapi.TYPE_STRING,
            required=False,
        ),
        openapi.Parameter(
            "function",
            openapi.IN_QUERY,
            description="the function title",
            type=openapi.TYPE_STRING,
            required=True,
        ),
        openapi.Parameter(
            "sub_path",
            openapi.IN_QUERY,
            description="Optional sub-directory to list files from",
            type=openapi.TYPE_STRING,
            required=False,
        ),
    ],
    responses={
        status.HTTP_200_OK: openapi.Response(
            description="List of file and directory names. A directory name ends with '/'.",
            schema=openapi.Schema(type=openapi.TYPE_ARRAY, items=openapi.Items(type=openapi.TYPE_STRING)),
            examples={
                "application/json": [
                    "file.txt",
                    "wheels/",
                ]
            },
        ),
        status.HTTP_401_UNAUTHORIZED: openapi.Response(
            description="Authentication credentials were not provided or are invalid."
        ),
    },
)
@endpoint("files", method="GET")
@permission_classes([permissions.IsAuthenticated])
@endpoint_handle_exceptions
def files_list(request: Request) -> Response:
    """
    List user files end-point
    """
    serializer = InputSerializer(data=request.query_params)
    serializer.is_valid(raise_exception=True)

    function = serializer.validated_data.get("function")
    provider = serializer.validated_data.get("provider")
    sub_path = serializer.validated_data.get("sub_path", "")

    user = cast(AbstractUser, request.user)
    accessible_functions = cast(FunctionAccessResult, request.auth.accessible_functions)
    logger.info(
        "[files-list] user_id=%s function=%s provider=%s sub_path=%s accessible_functions=%s",
        user.id,
        function,
        provider,
        sub_path,
        accessible_functions,
    )

    files = FilesListUseCase().execute(
        user, provider, function, sub_path=sub_path, accessible_functions=accessible_functions
    )
    logger.info(
        "[files-list] user_id=%s function=%s provider=%s sub_path=%s | Files listed ok",
        user.id,
        function,
        provider,
        sub_path,
    )
    return Response({"results": files})
