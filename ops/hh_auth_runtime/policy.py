"""DNS-aware HH-only egress policy."""

import ipaddress


class EgressPolicy:
    """Allow configured HH hostnames only when every resolved address is public."""

    def __init__(self, allowed_hosts):
        normalized = []
        for value in allowed_hosts:
            if not isinstance(value, str) or not value.strip():
                raise ValueError("egress allowlist entries must be hostnames")
            entry = value.strip().lower().rstrip(".")
            if entry.startswith("*."):
                entry = entry[1:]
            normalized.append(entry)
        self._allowed_hosts = tuple(normalized)

    def host_allowed(self, hostname):
        if not isinstance(hostname, str):
            return False
        host = hostname.lower().rstrip(".")
        return any(
            host == allowed
            if not allowed.startswith(".")
            else host.endswith(allowed) and host != allowed[1:]
            for allowed in self._allowed_hosts
        )

    def allows(self, hostname, address):
        try:
            parsed = (
                address
                if isinstance(address, (ipaddress.IPv4Address, ipaddress.IPv6Address))
                else ipaddress.ip_address(address)
            )
        except ValueError:
            return False
        return self.host_allowed(hostname) and bool(
            parsed.is_global
            and not parsed.is_private
            and not parsed.is_loopback
            and not parsed.is_link_local
            and not parsed.is_reserved
            and not parsed.is_multicast
            and not parsed.is_unspecified
        )
