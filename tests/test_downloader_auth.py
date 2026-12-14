"""Tests for optional XHS-Downloader 2.9+ Bearer token authentication."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot"))

from app.config import Config  # noqa: E402
from app.xhs import XhsDownloader, build_downloader_token  # noqa: E402


def _verify_xhs_29_token(token: str, secret: bytes) -> bool:
    """Reference verifier matching JoeanAmier/XHS-Downloader 2.9 source/module/auth.py."""
    encoded_payload, encoded_sig = token.split(".", 1)

    def _dec(val: str) -> bytes:
        return base64.urlsafe_b64decode(val + "=" * (-len(val) % 4))

    payload = _dec(encoded_payload)
    sig = _dec(encoded_sig)
    expected = hmac.new(secret, payload, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        return False
    data = json.loads(payload)
    return (
        data["project_id"] == "JoeanAmier/XHS-Downloader"
        and isinstance(data["create_time"], int)
    )


def test_build_downloader_token_matches_xhs_29_verifier():
    secret = b"\x01\x02\x03super-secret-32-byte-key-0123456"
    token = build_downloader_token(secret, now=1765747200)
    assert _verify_xhs_29_token(token, secret)
    assert not _verify_xhs_29_token(token, b"wrong-secret")
    assert "=" not in token


def test_build_downloader_token_rejects_empty_secret():
    with pytest.raises(ValueError):
        build_downloader_token(b"")


def test_config_reads_downloader_auth_env(monkeypatch, tmp_path):
    key_file = tmp_path / "auth_secret.key"
    monkeypatch.setenv("TG_BOT_TOKEN", "bot-token")
    monkeypatch.setenv("XHS_DOWNLOADER_TOKEN", "  static-tok  ")
    monkeypatch.setenv("XHS_DOWNLOADER_AUTH_KEY_FILE", str(key_file))
    cfg = Config.from_env()
    assert cfg.downloader_token == "static-tok"
    assert cfg.downloader_auth_key_file == key_file


async def test_detail_sends_static_bearer_token_only_to_sidecar():
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        return httpx.Response(
            200,
            json={
                "message": "ok",
                "data": {
                    "作品ID": "6789abcdef0123456789abcd",
                    "作品类型": "图文",
                    "作品标题": "t",
                    "作品描述": "d",
                    "下载地址": ["https://cdn.example/1.jpg"],
                },
            },
        )

    downloader = XhsDownloader("http://sidecar", auth_token="secret-bearer-token")
    downloader._api = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        note = await downloader.detail(
            "https://www.xiaohongshu.com/explore/6789abcdef0123456789abcd"
        )
        assert note.note_id == "6789abcdef0123456789abcd"
        assert seen_headers[0]["authorization"] == "Bearer secret-bearer-token"
        assert "authorization" not in {k.lower() for k in downloader._client.headers}
    finally:
        await downloader.aclose()


async def test_detail_derives_valid_bearer_token_from_key_file(tmp_path):
    secret = b"0123456789abcdef0123456789abcdef"
    key_file = tmp_path / "auth_secret.key"
    key_file.write_bytes(secret)
    seen_tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        assert auth.startswith("Bearer ")
        tok = auth.removeprefix("Bearer ")
        assert _verify_xhs_29_token(tok, secret)
        seen_tokens.append(tok)
        return httpx.Response(
            200,
            json={
                "message": "ok",
                "data": {
                    "作品ID": "6789abcdef0123456789abcd",
                    "作品类型": "图文",
                    "作品标题": "t",
                    "作品描述": "d",
                    "下载地址": ["https://cdn.example/1.jpg"],
                },
            },
        )

    downloader = XhsDownloader("http://sidecar", auth_key_file=key_file)
    downloader._api = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await downloader.detail(
            "https://www.xiaohongshu.com/explore/6789abcdef0123456789abcd"
        )
        await downloader.detail(
            "https://www.xiaohongshu.com/explore/6789abcdef0123456789abcd"
        )
        assert len(seen_tokens) == 2
        assert seen_tokens[0] == seen_tokens[1]
    finally:
        await downloader.aclose()


async def test_detail_without_auth_sends_no_authorization_header():
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        return httpx.Response(
            200,
            json={
                "message": "ok",
                "data": {
                    "作品ID": "6789abcdef0123456789abcd",
                    "作品类型": "图文",
                    "作品标题": "t",
                    "作品描述": "d",
                    "下载地址": ["https://cdn.example/1.jpg"],
                },
            },
        )

    downloader = XhsDownloader("http://sidecar")
    downloader._api = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await downloader.detail(
            "https://www.xiaohongshu.com/explore/6789abcdef0123456789abcd"
        )
        assert "authorization" not in {k.lower() for k in seen_headers[0]}
    finally:
        await downloader.aclose()


async def test_missing_auth_key_file_warns_without_leaking_path_and_falls_back(
    tmp_path, caplog
):
    missing = tmp_path / "sensitive-missing-key-path"
    downloader = XhsDownloader("http://sidecar", auth_key_file=missing)
    with caplog.at_level(logging.WARNING):
        headers = downloader._api_headers()
    assert headers == {}
    assert "FileNotFoundError" in caplog.text
    assert "sensitive-missing-key-path" not in caplog.text
    await downloader.aclose()
