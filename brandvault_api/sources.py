"""按 URL 拉取素材（对接 sparkrise：它的素材在 MinIO，给我们预签名 GET URL）。

防 SSRF：只允许 BRANDVAULT_URL_SOURCE_HOSTS 白名单里的 host[:port]，未配置 = 关闭 URL 来源；
不跟随重定向（预签名 URL 不需要重定向，跟随会绕过白名单）；限制大小与超时。
"""

from __future__ import annotations

import http.client
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from . import errors

DEFAULT_MAX_BYTES = 1024 * 1024 * 1024  # 1 GiB


def allowed_hosts(env: dict | None = None) -> frozenset[str]:
    raw = (env if env is not None else os.environ).get("BRANDVAULT_URL_SOURCE_HOSTS", "")
    return frozenset(h.strip().lower() for h in raw.split(",") if h.strip())


def max_bytes(env: dict | None = None) -> int:
    raw = (env if env is not None else os.environ).get("BRANDVAULT_URL_SOURCE_MAX_MB", "")
    return int(raw) * 1024 * 1024 if raw.strip() else DEFAULT_MAX_BYTES


def check_url(url: str, hosts: frozenset[str]) -> str:
    """提交时同步校验，返回 netloc。不合规抛 400 E5001（调用方参数问题）。"""
    if not hosts:
        raise errors.bad_request("未开启 URL 来源：服务端需配置 BRANDVAULT_URL_SOURCE_HOSTS 白名单")
    try:
        u = urllib.parse.urlsplit(url)
        port = u.port  # 非法端口（如 99999）在这里抛 ValueError
    except ValueError:
        raise errors.bad_request("source_url 不是合法 URL") from None
    if u.scheme not in ("http", "https") or not u.hostname:
        raise errors.bad_request("source_url 只支持 http / https")
    if u.username or u.password:
        raise errors.bad_request("source_url 不能内嵌账号口令")
    netloc = u.hostname.lower() + (f":{port}" if port else "")
    if netloc not in hosts and u.hostname.lower() not in hosts:
        raise errors.bad_request(f"source_url 的主机 {netloc} 不在白名单 BRANDVAULT_URL_SOURCE_HOSTS 内")
    return netloc


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):  # noqa: ANN002, ANN003
        return None


def download(url: str, hosts: frozenset[str], limit: int, suffix: str = "", timeout: float = 120.0,
             total_timeout: float = 1800.0) -> str:
    """下载到临时文件，返回路径（调用方负责删除）。

    失败分类：白名单 / 参数 → E5001；403/404 → E5004（预签名过期或对象不存在，不可重试）；
    网络错误 / 5xx → E5006（可重试）。
    """
    check_url(url, hosts)
    opener = urllib.request.build_opener(_NoRedirect)
    fd, path = tempfile.mkstemp(prefix="src-", suffix=suffix[:16])
    ok = False
    try:
        try:
            with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout) as resp, \
                    os.fdopen(fd, "wb") as out:
                fd = -1
                total = 0
                deadline = time.monotonic() + total_timeout  # timeout 只管单次读，慢速源靠总截止时间兜住
                while True:
                    block = resp.read(1 << 20)
                    if not block:
                        break
                    if time.monotonic() > deadline:
                        raise errors.ApiError(503, "E5006", f"源文件下载超过 {total_timeout:.0f}s", True)
                    total += len(block)
                    if total > limit:
                        raise errors.ApiError(422, "E5004", f"源文件超过上限 {limit // (1024 * 1024)} MiB", False)
                    out.write(block)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404, 410) or 300 <= e.code < 400:
                raise errors.ApiError(422, "E5004", f"源文件不可读（HTTP {e.code}，预签名可能已过期）", False) from None
            raise errors.ApiError(503, "E5006", f"源文件下载失败（HTTP {e.code}）", True) from None
        except errors.ApiError:
            raise
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:  # 含 SSLError / IncompleteRead
            raise errors.ApiError(503, "E5006", f"源文件下载失败（{type(e).__name__}）", True) from None
        ok = True
        return path
    finally:
        if fd != -1:
            os.close(fd)
        if not ok and os.path.exists(path):
            os.unlink(path)
