"""Local access policy and log sanitization; no content or task-duration filtering."""
import functools
import ipaddress
import logging
import os
import re
from urllib.parse import urlsplit

_TOKEN = re.compile(r'(?<!\d)\d{5,16}:[A-Za-z0-9_-]{20,}')
_HF = re.compile(r'\bhf_[A-Za-z0-9]{15,}\b')
_AUTH = re.compile(r'(?i)(\bBearer\s+)[^\s,;\"\']+')
_QUERY = re.compile(r'(?i)([?&](?:token|tok|access_token|api_key|signature|sig|password|key|auth)=)[^&\s\"\']+')

class SecretFormatter(logging.Formatter):
    def format(self, record):
        # Format first so traceback messages and %-arguments are covered too.
        message = super().format(record)
        for key in ('BOT_TOKEN', 'SUBOT_HF_TOKEN', 'HF_TOKEN', 'HUGGING_FACE_HUB_TOKEN',
                    'TMDB_API_KEY', 'TMDB_ACCESS_TOKEN', 'SUBDL_API_KEY',
                    'SUBSOURCE_API_KEY', 'WYZIE_API_KEY'):
            value = os.getenv(key, '').strip()
            if value:
                message = message.replace(value, '[REDACTED]')
        message = _TOKEN.sub('[REDACTED]', message)
        message = _HF.sub('[REDACTED]', message)
        message = _AUTH.sub(r'\1[REDACTED]', message)
        return _QUERY.sub(r'\1[REDACTED]', message)


def configure_logging(level):
    logging.basicConfig(level=level)
    for handler in logging.getLogger().handlers:
        handler.setFormatter(SecretFormatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    for name in ('httpx', 'httpcore'):
        logging.getLogger(name).setLevel(logging.WARNING)


def read_env_int(name, default):
    """Use the existing default if an optional integer setting is malformed."""
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        # Do not log the supplied value: it may contain private information.
        logging.getLogger(__name__).warning("Invalid integer setting %s; using default", name)
        return default


def owner_id(value):
    value = (value or '').strip()
    if not value:
        return None
    if not re.fullmatch(r'[1-9][0-9]{0,15}', value) or int(value) >= 2**52:
        raise ValueError('BOT_OWNER_ID must be a positive Telegram user ID')
    return int(value)


def owner_only(callback, owner):
    @functools.wraps(callback)
    async def guarded(update, context):
        if owner is not None:
            user = getattr(update, 'effective_user', None)
            chat = getattr(update, 'effective_chat', None)
            if getattr(user, 'id', None) != owner or getattr(chat, 'type', None) != 'private':
                return None
        return await callback(update, context)
    return guarded


def public_url_syntax(url):
    """Reject obvious local targets. This is not a DNS/redirect/egress firewall."""
    if not isinstance(url, str) or not url or any(ord(c) <= 32 or ord(c) == 127 for c in url) or '\\' in url:
        return False
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if parsed.scheme not in ('http', 'https') or not host or parsed.username is not None or parsed.password is not None:
            return False
        if parsed.port == 0 or '%' in host:
            return False
        host = host.lower().rstrip('.')
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            # Reject legacy IPv4 forms interpreted differently by resolvers.
            if re.fullmatch(r'(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+)){0,3}', host):
                return False
            if '.' not in host or host.endswith(('.localhost', '.local', '.internal', '.home.arpa')):
                return False
            host.encode('idna')
            return True
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return ip.is_global and not ip.is_multicast and not ip.is_reserved
    except (ValueError, UnicodeError):
        return False


def polling_ready(application):
    return bool(application is not None and getattr(application, 'running', False)
                and getattr(getattr(application, 'updater', None), 'running', False))
