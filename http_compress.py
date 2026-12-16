"""轻量内置 HTTP Gzip 响应压缩钩子（零第三方依赖）。

为什么不用可选的 flask-compress：
- 在未安装 flask-compress 的 Python 环境（如系统 Python 或最小环境）下，
  原先回退为不压缩会导致 `/api/journal` 等数 MB 的 JSON 原样传输；
- 使用标准库 `gzip` 统一在 `after_request` 中处理，零外部依赖且行为固定可控，
  同时跳过 `direct_passthrough`（如 `send_file` / `send_from_directory`），不破坏文件流与 Range 请求。
"""

from __future__ import annotations

import gzip
from flask import Flask, Response, request

_COMPRESSIBLE_EXACT = frozenset(
    {
        "application/json",
        "application/javascript",
        "application/x-javascript",
        "application/xml",
        "application/xhtml+xml",
        "image/svg+xml",
    }
)


def _accepts_gzip(accept_encoding: str) -> bool:
    """解析 Accept-Encoding，判断客户端是否接受 gzip（考虑 q 权重，gzip;q=0 视为拒绝）。"""
    if not accept_encoding:
        return False

    gzip_q: float | None = None
    star_q: float | None = None

    for raw_item in accept_encoding.split(","):
        item = raw_item.strip()
        if not item:
            continue
        parts = [p.strip() for p in item.split(";")]
        coding = parts[0].lower()
        q = 1.0
        for param in parts[1:]:
            if "=" in param:
                k, v = param.split("=", 1)
                if k.strip().lower() == "q":
                    try:
                        q = float(v.strip())
                    except ValueError:
                        q = 0.0
        if coding in ("gzip", "x-gzip"):
            gzip_q = q
        elif coding == "*":
            star_q = q

    if gzip_q is not None:
        return gzip_q > 0
    if star_q is not None:
        return star_q > 0
    return False


def _is_compressible_mimetype(mimetype: str | None) -> bool:
    """判断响应 MIME 类型是否适合文本/结构化压缩。"""
    if not mimetype:
        return False
    mt = mimetype.lower().strip()
    return (
        mt.startswith("text/")
        or mt in _COMPRESSIBLE_EXACT
        or mt.endswith("+json")
        or mt.endswith("+xml")
    )


def _merge_vary_accept_encoding(response: Response) -> None:
    """在保留原有 Vary 字段的前提下合并追加 Accept-Encoding。"""
    existing_raw = response.headers.getlist("Vary")
    tokens: list[str] = []
    seen_lower: set[str] = set()
    for header_val in existing_raw:
        for part in header_val.split(","):
            token = part.strip()
            if not token:
                continue
            low = token.lower()
            if low not in seen_lower:
                seen_lower.add(low)
                tokens.append(token)
    if "*" in seen_lower:
        return
    if "accept-encoding" not in seen_lower:
        tokens.append("Accept-Encoding")
    response.headers["Vary"] = ", ".join(tokens)


def init_compression(app: Flask, min_size: int = 1024, level: int = 5) -> None:
    """为 Flask 应用挂载内置 Gzip 响应压缩钩子。"""
    if "http_compress" in app.extensions:
        return
    app.extensions["http_compress"] = {"min_size": min_size, "level": level}

    @app.after_request
    def _gzip_after_request(response: Response) -> Response:
        if request.method == "HEAD":
            return response
        if not (200 <= response.status_code < 300) or response.status_code in (204, 205):
            return response
        if response.direct_passthrough or response.is_streamed:
            return response
        if "Content-Encoding" in response.headers:
            return response
        if not _is_compressible_mimetype(response.mimetype):
            return response
        if not _accepts_gzip(request.headers.get("Accept-Encoding", "")):
            return response
        if response.content_length is not None and response.content_length < min_size:
            return response

        raw = response.get_data()
        if len(raw) < min_size:
            return response

        compressed = gzip.compress(raw, compresslevel=level)
        if len(compressed) >= len(raw):
            return response

        response.set_data(compressed)
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Content-Length"] = str(len(compressed))
        _merge_vary_accept_encoding(response)

        etag, is_weak = response.get_etag()
        if etag:
            response.set_etag(f"{etag}:gzip", weak=is_weak)

        return response
