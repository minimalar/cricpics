"""Tests for GitHub image upload service, filename generation, and error safety."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from services.github_upload import (
    GitHubUploadError,
    GitHubUploader,
    detect_image_extension,
    generate_image_filename,
)


def test_detect_image_extension_and_filename_safety() -> None:
    png_bytes = b"\x89PNG\r\n\x1a\npayload"
    jpg_bytes = b"\xff\xd8\xff\xe0payload"
    webp_bytes = b"RIFF1234WEBPpayload"

    assert detect_image_extension(png_bytes) == ".png"
    assert detect_image_extension(jpg_bytes) == ".jpg"
    assert detect_image_extension(webp_bytes) == ".webp"

    f1 = generate_image_filename("Virat Kohli!", "ODI", png_bytes)
    f2 = generate_image_filename("Virat Kohli!", "ODI", png_bytes)
    assert f1 != f2
    assert f1.startswith("virat_kohli_odi_")
    assert f1.endswith(".png")


@pytest.mark.asyncio
async def test_upload_image_success_and_raw_url(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(201, json={"content": {"sha": "abc123sha"}})

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)

    uploader = GitHubUploader(
        token="secret-ghp-token",
        owner="minimalar",
        repo="cricpics",
        branch="main",
        image_dir="players",
    )
    img_bytes = b"\x89PNG\r\n\x1a\nfakeimage"
    result = await uploader.upload_image(img_bytes, "Virat Kohli", "odi")

    assert captured["method"] == "PUT"
    assert captured["url"].startswith(
        "https://api.github.com/repos/minimalar/cricpics/contents/players/virat_kohli_odi_"
    )
    assert captured["auth"] == "Bearer secret-ghp-token"
    assert base64.b64decode(captured["body"]["content"]) == img_bytes
    assert captured["body"]["branch"] == "main"

    assert result.sha == "abc123sha"
    assert result.raw_url.startswith(
        "https://raw.githubusercontent.com/minimalar/cricpics/main/players/virat_kohli_odi_"
    )


@pytest.mark.asyncio
async def test_upload_errors_never_expose_token(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_token = "ghp_super_secret_token_999"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Bad credentials"})

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)

    uploader = GitHubUploader(
        token=secret_token,
        owner="minimalar",
        repo="cricpics",
        branch="main",
        image_dir="players",
    )

    with pytest.raises(GitHubUploadError) as exc_info:
        await uploader.upload_image(b"\x89PNG\r\n\x1a\n123", "Test", "odi")

    assert secret_token not in str(exc_info.value)
    assert "authentication failed" in str(exc_info.value).casefold()


@pytest.mark.asyncio
async def test_delete_file_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"commit": {"sha": "del123"}})

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)

    uploader = GitHubUploader(
        token="tok", owner="minimalar", repo="cricpics", branch="main", image_dir="players"
    )
    ok = await uploader.delete_file("players/test_odi_123.png", "sha999")
    assert ok is True
    assert captured["method"] == "DELETE"
    assert captured["body"]["sha"] == "sha999"
