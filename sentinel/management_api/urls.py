from django.http import JsonResponse
from django.urls import include, path, re_path

from .schema import openapi


def not_found(request):
    return JsonResponse({"detail": "接口不存在。"}, status=404)


urlpatterns = [
    path("openapi.json", openapi, name="management-api-openapi"),
    path("", include("sentinel.management_api.tasks")),
    path("", include("sentinel.management_api.resources")),
    path("", include("sentinel.management_api.llm_providers")),
    re_path(r"^.*$", not_found),
]
