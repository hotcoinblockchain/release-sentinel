import re

from django.conf import settings
from django.views.decorators.debug import sensitive_variables
from rest_framework.exceptions import ParseError, PermissionDenied, ValidationError
from rest_framework.generics import GenericAPIView
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.serializers import Field

from sentinel.monitoring.task_config_io import TaskConfigError, decode_json

from .authentication import APIKeyAuthentication


class QueryIDField(Field):
    def to_internal_value(self, data):
        if isinstance(data, str) and re.fullmatch(r"[1-9][0-9]{0,18}", data):
            value = int(data)
            if value < 2**63:
                return value
        raise ValidationError("ID 必须为有效的十进制正整数。")


class APIPagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 100


class StrictJSONParser(JSONParser):
    @sensitive_variables()
    def parse(self, stream, media_type=None, parser_context=None):
        limit = settings.DATA_UPLOAD_MAX_MEMORY_SIZE
        raw = stream.read() if limit is None else stream.read(limit + 1)
        if limit is not None and len(raw) > limit:
            raise ParseError("请求正文超过允许大小。")
        try:
            return decode_json(raw)
        except TaskConfigError as error:
            raise ParseError(str(error)) from None


class APIBase(GenericAPIView):
    authentication_classes = (APIKeyAuthentication,)
    permission_classes = (IsAuthenticated,)
    renderer_classes = (JSONRenderer,)
    parser_classes = (StrictJSONParser,)
    pagination_class = APIPagination


def require_permissions(request, *permissions):
    if not request.user.has_perms(permissions):
        raise PermissionDenied("当前用户无权执行此操作。")


def batch_limit():
    return settings.API_BATCH_LIMIT
