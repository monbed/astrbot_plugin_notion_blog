"""Image loading for uploads: type sniffing, size limits and URL checks."""

import asyncio
import ipaddress
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from .errors import BlogError

# Notion's limit for a single-part upload. Workspaces have their own per-file
# limit as well; the caller passes the smaller of the two when it is known.
SINGLE_PART_LIMIT = 20 * 1024 * 1024

_MAX_REDIRECTS = 4
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
# Proxies in "fake-ip" mode answer every DNS query from this benchmarking
# range. It is not a real internal network, so it must not be blocked.
_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


def sniff_image(data: bytes) -> tuple[str, str] | None:
    """Return ``(content_type, extension)`` from the file's magic bytes.

    Only formats that both Notion accepts for image blocks and browsers can
    render are recognised.
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif", ".avif"
    if data.startswith(b"BM"):
        return "image/bmp", ".bmp"
    if data[:4] == b"\x00\x00\x01\x00":
        return "image/x-icon", ".ico"
    head = data[:2048].lstrip().lower()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head):
        return "image/svg+xml", ".svg"
    return None


def _size_error(limit: int) -> BlogError:
    return BlogError(f"图片超过了 {limit / 1024 / 1024:.0f} MB 的上传上限。")


async def check_public_url(url: str) -> None:
    """Reject URLs that are not plain http(s) or point into a private network.

    The check stops a chat message from making the bot fetch internal
    addresses. Names that cannot be resolved locally are let through: the
    request then fails on its own or goes through the configured proxy.
    """
    parts = urlsplit(url)
    host = parts.hostname
    if parts.scheme not in ("http", "https") or not host:
        raise BlogError("图片地址必须是 http:// 或 https:// 开头的链接。")
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, None, type=socket.SOCK_STREAM
            )
        except OSError:
            return
        addresses = []
        for info in infos:
            try:
                addresses.append(ipaddress.ip_address(info[4][0]))
            except ValueError:
                continue
    for address in addresses:
        if address in _FAKE_IP_NET:
            continue
        if not address.is_global:
            raise BlogError("图片地址指向内网或本机，出于安全考虑不会访问。")


async def download_image(http: Any, url: str, max_bytes: int) -> bytes:
    """Download an image with a size cap, following redirects by hand.

    Redirects are followed manually so that every hop is checked against
    ``check_public_url``.
    """
    current = url.strip()
    try:
        for _ in range(_MAX_REDIRECTS + 1):
            await check_public_url(current)
            async with http.stream(
                "GET",
                current,
                follow_redirects=False,
                timeout=30.0,
                headers={"User-Agent": _BROWSER_UA},
            ) as response:
                status = response.status_code
                if status in _REDIRECT_STATUSES:
                    location = response.headers.get("Location")
                    if not location:
                        raise BlogError("图片地址返回了无效的重定向。")
                    current = urljoin(current, location)
                    continue
                if status != 200:
                    raise BlogError(f"下载图片失败（HTTP {status}）。")
                declared = response.headers.get("Content-Length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    raise _size_error(max_bytes)
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise _size_error(max_bytes)
                    chunks.append(chunk)
                return b"".join(chunks)
    except httpx.HTTPError as exc:
        raise BlogError(f"下载图片失败（{type(exc).__name__}）。") from exc
    raise BlogError("图片地址重定向次数过多。")


def read_file_limited(path: str, max_bytes: int) -> bytes:
    """Read a local file, refusing anything above ``max_bytes``. Blocking."""
    file_path = Path(path)
    if file_path.stat().st_size > max_bytes:
        raise _size_error(max_bytes)
    return file_path.read_bytes()
