import base64
import hmac
import time


def decode(secret):
    if (
        not isinstance(secret, str)
        or not secret.startswith("whsec_")
        or len(secret) > 94
    ):
        raise ValueError("Invalid key")
    key = base64.b64decode(secret[6:], validate=True)
    if not 24 <= len(key) <= 64 or base64.b64encode(key).decode() != secret[6:]:
        raise ValueError("Invalid key")
    return key


def headers(subscription, message_id, body, now):
    timestamp = str(int(time.time()))
    signed = f"{message_id}.{timestamp}.".encode("ascii") + body
    secrets = [subscription["secret"]]
    if (
        subscription.get("previous_secret")
        and subscription["previous_expires_at"] > now
    ):
        secrets.append(subscription["previous_secret"])
    signatures = [
        "v1," + base64.b64encode(hmac.digest(decode(key), signed, "sha256")).decode()
        for key in secrets
    ]
    return {
        "Content-Type": "application/json",
        "webhook-id": message_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": " ".join(signatures),
        "X-MCP-Subscription-Id": subscription["id"],
    }
