"""One explicit HTTPS request for a public feed. No redirects, credentials or proxy."""
from contextlib import closing
from http.client import HTTPSConnection, HTTPException
from ipaddress import ip_address, ip_network
import re
import socket
import ssl
from urllib.parse import urlsplit


MAX_BYTES = 1024 * 1024
TIMEOUT_SECONDS = 5


def _target(url):
    # Only direct origin requests. Do not inherit environment proxies, authentication
    # or cookies. Avoid query strings and fragments, which may contain credentials.
    if (not isinstance(url, str) or not 1 <= len(url) <= 2048
            or not re.fullmatch(r"[!-~]+", url) or any(c in url for c in r"\?#@")):
        raise ValueError("쿼리와 인증 정보가 없는 공개 HTTPS 주소가 필요합니다.")
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (parts.scheme != "https" or parts.netloc.lower() not in (host, host + ":443")
            or len(host) > 253 or "." not in host or not host.split(".")[-1].isalpha()
            or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                   for label in host.split("."))):
        raise ValueError("공개 도메인과 기본 HTTPS 포트만 사용할 수 있습니다.")
    return host, parts.path or "/"


def _public(host):
    # Resolve once and connect to an already checked address. Refuse mixed answers.
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses:
        raise ValueError("피드 주소를 확인할 수 없습니다.")
    for family, _, _, _, address in addresses:
        ip = ip_address(address[0])
        if (family not in (socket.AF_INET, socket.AF_INET6)
                or not ip.is_global or ip.is_multicast or ip.is_reserved
                or (ip.version == 6 and (ip not in ip_network("2000::/3")
                                          or ip.sixtofour or ip.teredo or ip.is_site_local))):
            raise ValueError("공개 주소에서만 피드를 수집할 수 있습니다.")
    return addresses[0]


class _Connection(HTTPSConnection):
    def connect(self):
        family, kind, proto, _, address = _public(self.host)
        with socket.socket(family, kind, proto) as sock:
            sock.settimeout(self.timeout)
            sock.connect(address)
            self.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)


def fetch(url, *, rss=False):
    """Return bounded raw bytes. Never follow redirects or retry a failed request."""
    try:
        host, path = _target(url)
        with closing(_Connection(host, timeout=TIMEOUT_SECONDS)) as conn:
            headers = {"Connection": "close", "Accept-Encoding": "identity"}
            if rss:
                headers.update({"Accept": "application/rss+xml,application/xml,text/xml",
                                "User-Agent": "ARGOS/1.0 (RSS reader)"})
            conn.request("GET", path, headers=headers)
            with conn.getresponse() as response:
                length = response.getheader("Content-Length")
                expected = None if length is None else int(length)
                if (response.status != 200 or response.getheader("Content-Encoding", "identity") != "identity"
                        or (expected is not None and not 0 < expected <= MAX_BYTES)):
                    raise ValueError
                body = response.read(MAX_BYTES + 1)
                if not 0 < len(body) <= MAX_BYTES or (expected is not None and expected != len(body)):
                    raise ValueError
                return body
    except (HTTPException, OSError, ValueError):
        raise ValueError("공개 피드를 수집할 수 없습니다. 주소와 응답 형식을 확인하세요.") from None
