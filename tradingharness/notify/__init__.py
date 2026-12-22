"""Optional webhook notifier: off by default, dry-run by default once enabled, never raises into the engine.

Importing this package pulls in no network module (the HTTP client is imported lazily inside ``UrllibClient.post``)."""

from tradingharness.notify.secret import Secret, WebhookError, read_webhook
from tradingharness.notify.settings import NotifyConfig, NotifyConfigError

__all__ = ["Secret", "WebhookError", "read_webhook", "NotifyConfig", "NotifyConfigError"]
