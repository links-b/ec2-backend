"""Parse certificate identity that the ALB verify-mode listener forwarded."""

from hashlib import sha256
import re
import ssl
from urllib.parse import unquote

LEAF_HEADER = "X-Amzn-Mtls-Clientcert-Leaf"


def leaf_fingerprint(values):
    if len(values) != 1 or not isinstance(values[0], str) or len(values[0]) > 12_000:
        raise ValueError("client_identity_required")
    try:
        pem = unquote(values[0], errors="strict")
        match = re.fullmatch(r"-----BEGIN CERTIFICATE-----\s+([A-Za-z0-9+/=\s]+)-----END CERTIFICATE-----\s*", pem)
        if not match:
            raise ValueError
        der = ssl.PEM_cert_to_DER_cert(pem.strip())
        if not der:
            raise ValueError
    except ValueError as exc:
        raise ValueError("invalid_client_identity") from exc
    return sha256(der).digest()
