"""内置 HTTP Gzip 响应压缩单元测试。"""

from __future__ import annotations

import gzip
import json
import os
from pathlib import Path

import pytest
from flask import Flask, Response, jsonify, send_from_directory

from http_compress import init_compression


def _build_test_app(tmp_path: Path) -> Flask:
    test_app = Flask(__name__)
    test_app.json.ensure_ascii = False
    init_compression(test_app, min_size=1024, level=5)

    static_file = tmp_path / "bundle.js"
    static_file.write_text("const msg = " + json.dumps("静态脚本内容" * 300, ensure_ascii=False) + ";\n", encoding="utf-8")

    @test_app.route("/large-json")
    def large_json():
        payload = {
            "success": True,
            "data": [
                {"code": f"60{i:04d}", "name": "情绪周期龙头测试", "reason": "缩量回踩五日线低吸观察"}
                for i in range(40)
            ],
        }
        return jsonify(payload)

    @test_app.route("/large-json-with-vary")
    def large_json_with_vary():
        resp = jsonify({"items": ["合并已有Vary响应头测试" * 30 for _ in range(10)]})
        resp.headers["Vary"] = "Origin"
        return resp

    @test_app.route("/small-json")
    def small_json():
        return jsonify({"success": True, "msg": "小响应不压缩"})

    @test_app.route("/already-encoded")
    def already_encoded():
        raw = b"pre-encoded-payload-" * 120
        resp = Response(raw, mimetype="application/json")
        resp.headers["Content-Encoding"] = "br"
        return resp

    @test_app.route("/passthrough-file")
    def passthrough_file():
        return send_from_directory(str(tmp_path), "bundle.js")

    @test_app.route("/binary-png")
    def binary_png():
        return Response(b"\x89PNG\r\n\x1a\n" + (b"\x00" * 4096), mimetype="image/png")

    @test_app.route("/error-json")
    def error_json():
        return jsonify({"success": False, "error": "服务端错误不压缩" * 120}), 500

    @test_app.route("/svg")
    def svg():
        svg_xml = "<svg xmlns='http://www.w3.org/2000/svg'>" + ("<rect width='10' height='10'/>" * 80) + "</svg>"
        return Response(svg_xml, mimetype="image/svg+xml")

    @test_app.route("/random-bytes")
    def random_bytes():
        # 高熵随机字节压缩后通常会变大，验证不会反向膨胀响应
        uncompressible = os.urandom(1400)
        return Response(uncompressible, mimetype="text/plain")

    return test_app


def test_large_chinese_json_compressed_with_gzip(tmp_path: Path):
    client = _build_test_app(tmp_path).test_client()
    resp = client.get("/large-json", headers={"Accept-Encoding": "deflate, gzip, br"})

    assert resp.status_code == 200
    assert resp.headers.get("Content-Encoding") == "gzip"
    assert "Accept-Encoding" in resp.headers.get("Vary", "")
    assert int(resp.headers["Content-Length"]) == len(resp.data)

    decompressed = gzip.decompress(resp.data).decode("utf-8")
    parsed = json.loads(decompressed)
    assert parsed["success"] is True
    assert len(parsed["data"]) == 40
    assert parsed["data"][0]["name"] == "情绪周期龙头测试"


def test_merges_existing_vary_header_without_overwriting(tmp_path: Path):
    client = _build_test_app(tmp_path).test_client()
    resp = client.get("/large-json-with-vary", headers={"Accept-Encoding": "gzip"})

    assert resp.headers.get("Content-Encoding") == "gzip"
    vary = resp.headers.get("Vary", "")
    vary_tokens = [part.strip() for part in vary.split(",")]
    assert "Origin" in vary_tokens
    assert "Accept-Encoding" in vary_tokens


def test_small_json_below_1kb_not_compressed(tmp_path: Path):
    client = _build_test_app(tmp_path).test_client()
    resp = client.get("/small-json", headers={"Accept-Encoding": "gzip"})

    assert resp.status_code == 200
    assert "Content-Encoding" not in resp.headers
    assert len(resp.data) < 1024
    assert json.loads(resp.data.decode("utf-8"))["msg"] == "小响应不压缩"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Accept-Encoding": "br, deflate"},
        {"Accept-Encoding": "gzip;q=0"},
        {"Accept-Encoding": "gzip;q=0.0"},
        {"Accept-Encoding": "br, gzip; q=0"},
        {"Accept-Encoding": "gzip;q=0, *;q=0.8"},
    ],
)
def test_not_compressed_without_gzip_or_when_q_zero(tmp_path: Path, headers: dict[str, str]):
    client = _build_test_app(tmp_path).test_client()
    resp = client.get("/large-json", headers=headers)

    assert resp.status_code == 200
    assert "Content-Encoding" not in resp.headers
    parsed = json.loads(resp.data.decode("utf-8"))
    assert len(parsed["data"]) == 40


def test_existing_content_encoding_not_touched(tmp_path: Path):
    client = _build_test_app(tmp_path).test_client()
    resp = client.get("/already-encoded", headers={"Accept-Encoding": "gzip"})

    assert resp.status_code == 200
    assert resp.headers.get("Content-Encoding") == "br"
    assert resp.data == b"pre-encoded-payload-" * 120


def test_direct_passthrough_send_from_directory_not_corrupted(tmp_path: Path):
    client = _build_test_app(tmp_path).test_client()
    resp = client.get("/passthrough-file", headers={"Accept-Encoding": "gzip"})

    assert resp.status_code == 200
    assert "Content-Encoding" not in resp.headers
    body = resp.data.decode("utf-8")
    assert "静态脚本内容" in body
    resp.close()


def test_non_2xx_and_binary_mimetypes_not_compressed(tmp_path: Path):
    client = _build_test_app(tmp_path).test_client()

    err_resp = client.get("/error-json", headers={"Accept-Encoding": "gzip"})
    assert err_resp.status_code == 500
    assert "Content-Encoding" not in err_resp.headers

    png_resp = client.get("/binary-png", headers={"Accept-Encoding": "gzip"})
    assert png_resp.status_code == 200
    assert "Content-Encoding" not in png_resp.headers

    svg_resp = client.get("/svg", headers={"Accept-Encoding": "gzip"})
    assert svg_resp.status_code == 200
    assert svg_resp.headers.get("Content-Encoding") == "gzip"


def test_incompressible_payload_not_inflated(tmp_path: Path):
    client = _build_test_app(tmp_path).test_client()
    resp = client.get("/random-bytes", headers={"Accept-Encoding": "gzip"})

    assert resp.status_code == 200
    assert "Content-Encoding" not in resp.headers
    assert len(resp.data) == 1400


def test_main_app_api_route_gzip_enabled():
    from app import app

    client = app.test_client()
    resp = client.get(
        "/api/watch",
        headers={"Accept-Encoding": "gzip, deflate, br"},
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    )

    assert resp.status_code == 200
    assert resp.headers.get("Content-Encoding") == "gzip"
    assert "Accept-Encoding" in resp.headers.get("Vary", "")
    payload = json.loads(gzip.decompress(resp.data).decode("utf-8"))
    assert payload["success"] is True
