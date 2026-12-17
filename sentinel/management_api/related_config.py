from uuid import uuid4

from django import forms
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.forms.models import model_to_dict
from django.shortcuts import get_object_or_404
from django.urls import path
from django.views.decorators.debug import sensitive_variables
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response

from sentinel.monitoring.admin import (
    BARK_CONNECTION_FIELDS, BARK_NOTIFICATION_FIELDS, DINGTALK_FIELDS, NEW_CHANNEL_SECRET_FIELDS,
    CredentialReferenceForm, WebhookChannelForm, replace_encrypted_value,
)
from sentinel.monitoring.configuration import (
    clear_default_channels, save_channel_configuration, save_credential_configuration, set_default_channel,
)
from sentinel.monitoring.credentials import MANAGED_FIELDS, decrypt_secret, read_managed_credential
from sentinel.monitoring.delivery import enqueue_test
from sentinel.monitoring.models import CredentialReference, MonitorTask, WebhookChannel
from sentinel.monitoring.notifiers import normalize_telegram_chat_id, normalize_webhook_url
from sentinel.monitoring.proxy_probe import probe_proxy
from sentinel.monitoring.source_errors import SourceError
from sentinel.system_settings.admin import ProxyServerForm
from sentinel.system_settings.models import ProxyServer, validate_proxy_credentials

from .common import APIBase, QueryIDField, require_permissions
from .queue_receipts import delivery_receipt


class Conflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "记录存在冲突，请核对当前配置。"


def require_empty_body(request):
    if request.data != {}:
        raise ValidationError({"body": ["此操作不接受请求字段。"]})


def form_errors(form):
    return {name: [str(message) for message in messages] for name, messages in form.errors.items()}


class ChannelSerializer(serializers.ModelSerializer):
    proxy = serializers.SlugRelatedField(slug_field="alias", read_only=True)

    class Meta:
        model = WebhookChannel
        fields = (
            "id", "name", "alias", "kind", "enabled", "is_default", "chat_id", "message_thread_id", "message_prefix",
            *(field for field in (*DINGTALK_FIELDS, *BARK_CONNECTION_FIELDS, *BARK_NOTIFICATION_FIELDS)
              if field not in NEW_CHANNEL_SECRET_FIELDS),
            "proxy", "created_at", "updated_at",
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.kind in (WebhookChannel.Kind.DINGTALK, WebhookChannel.Kind.BARK):
            inactive = CHANNEL_MATERIAL - CHANNEL_FIELDS[instance.kind]
        else:
            inactive = CHANNEL_FIELDS[WebhookChannel.Kind.DINGTALK] | CHANNEL_FIELDS[WebhookChannel.Kind.BARK]
        return {field: value for field, value in data.items() if field not in inactive}


class CredentialSerializer(serializers.ModelSerializer):
    class Meta:
        model = CredentialReference
        fields = ("id", "name", "alias", "kind", "description")


class ProxySerializer(serializers.ModelSerializer):
    class Meta:
        model = ProxyServer
        fields = ("id", "name", "alias", "scheme", "host", "port", "auth", "enabled", "notes")


CHANNEL_FIELDS = {
    "webhook": {"webhook_url"},
    "lark": {"webhook_url", "signing_secret", "message_prefix"},
    "telegram": {"bot_token", "chat_id", "message_thread_id"},
    "dingtalk": {*DINGTALK_FIELDS, "proxy"},
    "bark": {*BARK_CONNECTION_FIELDS, *BARK_NOTIFICATION_FIELDS, "proxy"},
}
CHANNEL_MATERIAL = set().union(*CHANNEL_FIELDS.values())
CREDENTIAL_MATERIAL = set().union(*MANAGED_FIELDS.values())


class ChannelPatchForm(WebhookChannelForm):
    def __init__(self, *args, supplied, **kwargs):
        super().__init__(*args, **kwargs)
        self.keep_material = self.instance.pk is not None and self.data["kind"] == self.instance.kind
        self.supplied = supplied

    def clean_provider_secret(self, name):
        if self.keep_material and name not in self.supplied and getattr(self.instance, NEW_CHANNEL_SECRET_FIELDS[name]):
            return
        super().clean_provider_secret(name)

    def clean_telegram_material(self):
        if not self.keep_material or "bot_token" in self.supplied:
            super().clean_telegram_material()
            return
        if "chat_id" in self.cleaned_data:
            try:
                self.cleaned_data["chat_id"] = normalize_telegram_chat_id(self.cleaned_data["chat_id"])
            except ValueError as error:
                self.add_error("chat_id", str(error))

    @sensitive_variables()
    def clean_webhook_material(self, kind):
        if not self.keep_material:
            super().clean_webhook_material(kind)
            return
        if self.errors:
            return
        values = self.cleaned_data
        if "webhook_url" in self.supplied:
            try:
                url = str(normalize_webhook_url(values["webhook_url"]))
                self.instance.encrypted_webhook_url = replace_encrypted_value(url, self.instance.encrypted_webhook_url)
                self.instance.url_credential = None
                self.instance.url_env = ""
            except ValueError:
                self.add_error("webhook_url", "请输入有效的 HTTP 或 HTTPS Webhook URL。")
            except SourceError as error:
                self.add_error(None, str(error))
        if kind == WebhookChannel.Kind.LARK and "signing_secret" in self.supplied:
            secret = values["signing_secret"]
            if secret and not secret.strip():
                self.add_error("signing_secret", "签名密钥不能只包含空白字符。")
                return
            try:
                self.instance.encrypted_signing_secret = (
                    replace_encrypted_value(secret, self.instance.encrypted_signing_secret) if secret else ""
                )
                self.instance.signing_credential = None
                self.instance.signing_secret_env = ""
            except SourceError as error:
                self.add_error(None, str(error))


class CredentialPatchForm(CredentialReferenceForm):
    def __init__(self, *args, keep_material, **kwargs):
        super().__init__(*args, **kwargs)
        if keep_material:
            for name in CREDENTIAL_MATERIAL:
                self.fields.pop(name, None)


class ProxyPatchForm(ProxyServerForm):
    def __init__(self, *args, keep_password, validate_password, **kwargs):
        super().__init__(*args, **kwargs)
        self.keep_password = keep_password
        self.validate_password = validate_password

    @sensitive_variables()
    def clean(self):
        if not self.keep_password:
            return super().clean()
        cleaned = forms.ModelForm.clean(self)
        if not self.errors and self.validate_password:
            try:
                validate_proxy_credentials(
                    cleaned["scheme"], cleaned["username"], decrypt_secret(self.instance.encrypted_password),
                )
            except (DjangoValidationError, SourceError) as error:
                self.add_error("password", str(error))
        return cleaned


class Resource(APIBase):
    model = None
    form_class = None
    string_fields = ()
    number_fields = ()
    boolean_fields = ()
    nullable_fields = ()
    filters = {}
    linked_error = "记录仍被引用，无法删除。"

    def permission(self, action):
        return f"{self.model._meta.app_label}.{action}_{self.model._meta.model_name}"

    def get_queryset(self):
        if self.queryset is not None:
            return super().get_queryset()
        return self.model.objects.all()

    def get_record(self, pk):
        return get_object_or_404(self.get_queryset(), pk=pk)

    def get(self, request, pk=None):
        require_permissions(request, self.permission("view"))
        if pk is not None:
            return Response(self.get_serializer(self.get_record(pk)).data)
        queryset = apply_filters(self.get_queryset(), request, self.filters)
        page = self.paginate_queryset(queryset)
        return self.get_paginated_response(self.get_serializer(page, many=True).data)

    @sensitive_variables()
    def validate_body(self, data):
        if not isinstance(data, dict):
            raise ValidationError({"body": ["请提交 JSON 对象。"]})
        allowed = {
            **dict.fromkeys(self.string_fields, str),
            **dict.fromkeys(self.number_fields, int),
            **dict.fromkeys(self.boolean_fields, bool),
        }
        errors = {}
        for name, value in data.items():
            if name not in allowed:
                errors[name] = ["未知或只读字段。"]
            elif type(value) is not allowed[name] and not (value is None and name in self.nullable_fields):
                errors[name] = ["字段类型无效。"]
        if errors:
            raise ValidationError(errors)
        return data

    def check_delete(self, obj):
        pass

    @sensitive_variables()
    def make_form(self, obj, data):
        fields = model_to_dict(obj, fields=self.form_class.Meta.fields)
        fields.update(data)
        return self.form_class(fields, instance=obj)

    @sensitive_variables()
    def save_form(self, form):
        return form.save()

    @sensitive_variables()
    @transaction.atomic
    def write(self, request, pk):
        require_permissions(request, self.permission("add" if pk is None else "change"))
        obj = self.model() if pk is None else self.get_record(pk)
        form = self.make_form(obj, self.validate_body(request.data))
        if not form.is_valid():
            raise ValidationError(form_errors(form))
        try:
            return self.save_form(form)
        except DjangoValidationError as error:
            raise Conflict(" ".join(error.messages)) from None
        except IntegrityError:
            raise Conflict() from None

    @transaction.atomic
    def remove(self, request, pk):
        require_permissions(request, self.permission("delete"))
        require_empty_body(request)
        obj = self.get_record(pk)
        self.check_delete(obj)
        try:
            obj.delete()
        except ProtectedError:
            raise Conflict(self.linked_error) from None


class ResourceListMixin:
    def post(self, request):
        return Response(self.get_serializer(self.write(request, None)).data, status=status.HTTP_201_CREATED)


class ResourceDetailMixin:
    def patch(self, request, pk):
        return Response(self.get_serializer(self.write(request, pk)).data)

    def delete(self, request, pk):
        self.remove(request, pk)
        return Response(status=status.HTTP_204_NO_CONTENT)


def apply_filters(queryset, request, filters):
    errors = {}
    values = {}
    for name, value in request.query_params.items():
        if name in ("page", "page_size"):
            continue
        if name not in filters:
            errors[name] = ["不支持的过滤字段。"]
            continue
        if name in ("id", "alias") and len(request.query_params.getlist(name)) != 1:
            errors[name] = ["此过滤字段只能指定一次。"]
            continue
        field, lookup = filters[name]
        try:
            values[lookup] = field.run_validation(value)
        except ValidationError as error:
            errors[name] = error.detail
    if errors:
        raise ValidationError(errors)
    return queryset.filter(**values)


def resource_identity_filters(model):
    alias = model._meta.get_field("alias")
    return {
        "id": (QueryIDField(), "pk"),
        "alias": (serializers.SlugField(max_length=alias.max_length, allow_unicode=alias.allow_unicode), "alias"),
    }


def check_applicability(data, special_fields, applicable):
    invalid = (data.keys() & special_fields) - applicable
    if invalid:
        raise ValidationError({name: ["此字段不适用于所选类型。"] for name in sorted(invalid)})


class Channels(Resource):
    model = WebhookChannel
    serializer_class = ChannelSerializer
    form_class = ChannelPatchForm
    string_fields = (
        "name", "alias", "kind", "webhook_url", "signing_secret", "bot_token", "chat_id", "message_prefix",
        *DINGTALK_FIELDS, *BARK_CONNECTION_FIELDS, *BARK_NOTIFICATION_FIELDS, "proxy",
    )
    number_fields = ("message_thread_id",)
    boolean_fields = ("enabled",)
    nullable_fields = ("message_thread_id", "proxy")
    filters = {
        **resource_identity_filters(model),
        "name": (serializers.CharField(), "name__icontains"),
        "kind": (serializers.ChoiceField(WebhookChannel.Kind), "kind"),
        "enabled": (serializers.BooleanField(), "enabled"),
        "is_default": (serializers.BooleanField(), "is_default"),
    }
    linked_error = "通知通道仍被投递记录引用，无法删除。"

    def get_queryset(self):
        return super().get_queryset().select_related("proxy")

    @sensitive_variables()
    def make_form(self, obj, data):
        fields = model_to_dict(obj, fields=self.form_class.Meta.fields)
        fields["proxy"] = obj.proxy.alias if obj.proxy_id else None
        fields.update(data)
        kind = fields["kind"]
        if kind not in CHANNEL_FIELDS:
            raise ValidationError({"kind": ["请选择 webhook、lark、telegram、dingtalk 或 bark。"]})
        check_applicability(data, CHANNEL_MATERIAL, CHANNEL_FIELDS[kind])
        return self.form_class(fields, instance=obj, supplied=data.keys())

    @sensitive_variables()
    def save_form(self, form):
        obj = form.save(commit=False)
        save_channel_configuration(obj)
        return obj

    def check_delete(self, obj):
        if MonitorTask.objects.filter(channels=obj).exists():
            raise Conflict("通知通道仍被监控任务引用，无法删除。")


class ChannelList(ResourceListMixin, Channels):
    pass


class ChannelDetail(ResourceDetailMixin, Channels):
    pass


class ChannelTest(APIBase):
    @transaction.atomic
    def post(self, request, pk):
        require_permissions(request, "monitoring.change_webhookchannel")
        require_empty_body(request)
        get_object_or_404(WebhookChannel, pk=pk)
        batch_id = uuid4()
        delivery = enqueue_test(pk, batch_id=batch_id)
        if delivery is None:
            raise Conflict("通知通道已不存在。")
        return Response(delivery_receipt(batch_id, delivery), status=status.HTTP_202_ACCEPTED)


class ChannelDefault(APIBase):
    @transaction.atomic
    def post(self, request, pk):
        require_permissions(request, "monitoring.change_webhookchannel")
        require_empty_body(request)
        get_object_or_404(WebhookChannel, pk=pk)
        try:
            set_default_channel(pk)
        except DjangoValidationError as error:
            raise Conflict(" ".join(error.messages)) from None
        return Response({"id": pk, "is_default": True})

    @transaction.atomic
    def delete(self, request, pk):
        require_permissions(request, "monitoring.change_webhookchannel")
        require_empty_body(request)
        get_object_or_404(WebhookChannel, pk=pk)
        clear_default_channels([pk])
        return Response(status=status.HTTP_204_NO_CONTENT)


class Credentials(Resource):
    model = CredentialReference
    serializer_class = CredentialSerializer
    form_class = CredentialPatchForm
    string_fields = ("name", "kind", "description", "token", "private_key", "username", "password")
    filters = {
        **resource_identity_filters(model),
        "name": (serializers.CharField(), "name__icontains"),
        "kind": (serializers.ChoiceField(CredentialReference.Kind), "kind"),
    }
    linked_error = "凭据仍被监控任务或通知通道引用，无法删除。"

    @sensitive_variables()
    def make_form(self, obj, data):
        fields = model_to_dict(obj, fields=self.form_class.Meta.fields)
        if obj.pk is None and "kind" not in data:
            fields["kind"] = CredentialReference.Kind.TOKEN
        fields.update(data)
        material = MANAGED_FIELDS.get(fields["kind"], set())
        check_applicability(data, CREDENTIAL_MATERIAL, material)
        same_kind = obj.pk is not None and obj.kind == fields["kind"]
        keep_material = same_kind and not CREDENTIAL_MATERIAL.intersection(data)
        keep_blank_name = not fields["name"] and obj.pk is not None and "name" not in data
        if keep_blank_name:
            fields["name"] = obj.alias
        if same_kind and not keep_material and obj.encrypted_data and material - data.keys():
            try:
                original = read_managed_credential(obj)
            except SourceError:
                original = {}
            fields.update({name: original[name] for name in material - data.keys() if name in original})
        form = self.form_class(fields, instance=obj, keep_material=keep_material)
        form.keep_blank_name = keep_blank_name
        return form

    @sensitive_variables()
    def save_form(self, form):
        obj = form.save(commit=False)
        if form.keep_blank_name:
            obj.name = ""
        save_credential_configuration(obj, preserve_material=not form.replaces_material)
        return obj


class CredentialList(ResourceListMixin, Credentials):
    pass


class CredentialDetail(ResourceDetailMixin, Credentials):
    pass


class Proxies(Resource):
    model = ProxyServer
    serializer_class = ProxySerializer
    form_class = ProxyPatchForm
    string_fields = ("name", "alias", "scheme", "host", "auth", "username", "password", "notes")
    number_fields = ("port",)
    boolean_fields = ("enabled",)
    filters = {
        **resource_identity_filters(model),
        "name": (serializers.CharField(), "name__icontains"),
        "scheme": (serializers.ChoiceField(ProxyServer.Scheme), "scheme"),
        "enabled": (serializers.BooleanField(), "enabled"),
    }
    linked_error = "代理仍被监控任务、通知通道或 LLM 接入引用，无法删除。"

    @sensitive_variables()
    def make_form(self, obj, data):
        fields = model_to_dict(obj, fields=self.form_class.Meta.fields)
        fields.update(data)
        uses_password = fields["auth"] == ProxyServer.Auth.PASSWORD
        check_applicability(data, {"username", "password"}, {"username", "password"} if uses_password else set())
        keep_password = obj.pk is not None and obj.auth == ProxyServer.Auth.PASSWORD and uses_password and "password" not in data
        return self.form_class(
            fields, instance=obj, keep_password=keep_password, validate_password=bool({"scheme", "username"} & data.keys()),
        )


class ProxyList(ResourceListMixin, Proxies):
    pass


class ProxyDetail(ResourceDetailMixin, Proxies):
    pass


class ProxyTest(APIBase):
    def post(self, request, pk):
        require_permissions(request, "system_settings.change_proxyserver")
        require_empty_body(request)
        proxy = get_object_or_404(ProxyServer, pk=pk)
        try:
            elapsed = probe_proxy(proxy)
        except SourceError as error:
            return Response({"ok": False, "category": error.category, "message": str(error)})
        return Response({"ok": True, "status_code": 204, "elapsed_ms": elapsed})


urlpatterns = [
    path("channels/", ChannelList.as_view(), name="channel-list"),
    path("channels/<int:pk>/", ChannelDetail.as_view(), name="channel-detail"),
    path("channels/<int:pk>/test/", ChannelTest.as_view(), name="channel-test"),
    path("channels/<int:pk>/default/", ChannelDefault.as_view(), name="channel-default"),
    path("credentials/", CredentialList.as_view(), name="credential-list"),
    path("credentials/<int:pk>/", CredentialDetail.as_view(), name="credential-detail"),
    path("proxies/", ProxyList.as_view(), name="proxy-list"),
    path("proxies/<int:pk>/", ProxyDetail.as_view(), name="proxy-detail"),
    path("proxies/<int:pk>/test/", ProxyTest.as_view(), name="proxy-test"),
]
