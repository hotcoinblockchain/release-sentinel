from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from django.forms.models import model_to_dict
from django.shortcuts import get_object_or_404
from django.urls import path
from django.views.decorators.debug import sensitive_variables
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from sentinel.system_settings.admin import LLMProviderForm
from sentinel.system_settings.llm import LLMError, probe_provider, save_provider
from sentinel.system_settings.llm_discovery import discover_provider_models
from sentinel.system_settings.models import LLMProvider, ProxyServer

from .common import APIBase, require_permissions
from .related_config import Resource, ResourceDetailMixin, ResourceListMixin, require_empty_body, resource_identity_filters


class LLMProviderSerializer(serializers.ModelSerializer):
    proxy = serializers.SlugRelatedField(slug_field="alias", read_only=True, allow_null=True)

    class Meta:
        model = LLMProvider
        fields = (
            "id", "name", "alias", "enabled", "base_url", "model", "fallback_model", "proxy", "timeout_seconds", "wait_seconds",
            "max_input_chars", "max_output_tokens", "output_token_parameter",
        )


class LLMProviders(Resource):
    model = LLMProvider
    queryset = LLMProvider.objects.select_related("proxy")
    serializer_class = LLMProviderSerializer
    form_class = LLMProviderForm
    string_fields = ("name", "alias", "base_url", "api_key", "model", "fallback_model", "proxy", "output_token_parameter")
    number_fields = ("timeout_seconds", "wait_seconds", "max_input_chars", "max_output_tokens")
    boolean_fields = ("enabled",)
    nullable_fields = ("proxy",)
    filters = {
        **resource_identity_filters(LLMProvider),
        "enabled": (serializers.BooleanField(), "enabled"),
    }
    linked_error = "LLM 接入仍被监控任务引用，无法删除。"

    @sensitive_variables()
    def make_form(self, obj, data):
        fields = model_to_dict(obj, fields=self.form_class.Meta.fields)
        fields.update(data)
        if data.get("proxy") is not None:
            try:
                fields["proxy"] = ProxyServer.objects.filter(Q(enabled=True) | Q(pk=obj.proxy_id)).get(
                    alias=data["proxy"],
                ).pk
            except ProxyServer.DoesNotExist:
                raise ValidationError({"proxy": ["引用的代理别名不存在或代理已停用。"]}) from None
        return self.form_class(fields, instance=obj, keep_api_key=obj.pk is not None and "api_key" not in data)

    def save_form(self, form):
        provider = form.save(commit=False)
        save_provider(provider)
        return provider


class LLMProviderList(ResourceListMixin, LLMProviders):
    pass


class LLMProviderDetail(ResourceDetailMixin, LLMProviders):
    pass


def llm_error_response(error):
    code = status.HTTP_504_GATEWAY_TIMEOUT if error.category == "timeout" else status.HTTP_502_BAD_GATEWAY
    return Response({
        "ok": False, "category": error.category, "message": str(error), "elapsed_ms": error.elapsed_ms,
    }, status=code)


class LLMProviderTest(APIBase):
    def post(self, request, pk):
        require_permissions(request, "system_settings.change_llmprovider")
        require_empty_body(request)
        provider = get_object_or_404(LLMProvider.objects.select_related("proxy"), pk=pk)
        try:
            result = probe_provider(provider)
        except LLMError as error:
            return llm_error_response(error)
        return Response({"ok": True, "text": result.text, "model": result.model, "elapsed_ms": result.elapsed_ms})


class LLMProviderModels(APIBase):
    @sensitive_variables()
    def post(self, request, pk=None):
        provider = None
        if pk is None:
            require_permissions(request, "system_settings.add_llmprovider")
        else:
            require_permissions(request, "system_settings.change_llmprovider")
            provider = get_object_or_404(LLMProvider.objects.select_related("proxy"), pk=pk)
        try:
            result = discover_provider_models(request.data, provider=provider)
        except DjangoValidationError as error:
            raise ValidationError(error.message_dict) from None
        except LLMError as error:
            return llm_error_response(error)
        return Response({
            "ok": True, "models": [{"id": model_id} for model_id in result.models], "elapsed_ms": result.elapsed_ms,
        })


urlpatterns = [
    path("llm-providers/", LLMProviderList.as_view(), name="llm-provider-list"),
    path("llm-providers/discover-models/", LLMProviderModels.as_view(), name="llm-provider-discover-models"),
    path("llm-providers/<int:pk>/", LLMProviderDetail.as_view(), name="llm-provider-detail"),
    path("llm-providers/<int:pk>/models/", LLMProviderModels.as_view(), name="llm-provider-models"),
    path("llm-providers/<int:pk>/test/", LLMProviderTest.as_view(), name="llm-provider-test"),
]
