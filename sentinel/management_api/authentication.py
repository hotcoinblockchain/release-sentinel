import hashlib
import re
import secrets

from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.debug import sensitive_variables
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed

from .models import APIKey


TOKEN_FORMAT = re.compile(rb"(rs_[a-f0-9]{16})\.[A-Za-z0-9_-]{43}\Z")


def generate_key(key):
    key.prefix = "rs_" + secrets.token_hex(8)
    token = f"{key.prefix}.{secrets.token_urlsafe(32)}"
    key.token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
    return token


def issue_key(**fields):
    key = APIKey(**fields)
    token = generate_key(key)
    key.save()
    return key, token


class APIKeyAuthentication(BaseAuthentication):
    def authenticate_header(self, request):
        return "Bearer"

    @sensitive_variables("header", "token")
    def authenticate(self, request):
        header = get_authorization_header(request).split()
        if not header:
            return None
        if len(header) != 2 or header[0].lower() != b"bearer":
            raise AuthenticationFailed("请使用 Authorization: Bearer <API_KEY>。")
        token = header[1]
        match = TOKEN_FORMAT.fullmatch(token)
        if not match:
            raise AuthenticationFailed("API Key 无效。")
        now = timezone.now()
        active = APIKey.objects.filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=now),
            enabled=True, user__is_active=True,
        )
        key = active.select_related("user").filter(prefix=match[1].decode("ascii")).first()
        if key is None or not constant_time_compare(key.token_hash, hashlib.sha256(token).hexdigest()):
            raise AuthenticationFailed("API Key 无效。")
        if not active.filter(pk=key.pk, token_hash=key.token_hash).update(last_used_at=now):
            raise AuthenticationFailed("API Key 无效。")
        return key.user, key
