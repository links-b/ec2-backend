"""Read the client address appended by the private API's ALB."""

from ipaddress import IPv4Address


CLIENT_IP_HEADER = "X-Forwarded-For"


def forwarded_client(values):
    if len(values) != 1 or not isinstance(values[0], str) or len(values[0]) > 8192:
        raise ValueError("client_identity_required")
    # The target accepts traffic on this port only from the ALB security group.
    # Append mode adds the peer's address last, after any caller-supplied values.
    try:
        return IPv4Address(values[0].rsplit(",", 1)[-1].strip()).packed
    except ValueError as exc:
        raise ValueError("invalid_client_identity") from exc
