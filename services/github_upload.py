"""GitHub REST API integration for hosting player images."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import uuid
from dataclasses import dataclass

import httpx

from config import Settings, settings

logger = logging.getLogger(__name__)

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_MAX_IMAGE_BYTES = 20 * 1024 * 1024


class GitHubUploadError(RuntimeError):
    """Raised when uploading or managing player images on GitHub fails."""


@dataclass(frozen=True)
class UploadResult:
    """Metadata returned from a successful GitHub image upload."""

    raw_url: str
    remote_path: str
    sha: str


def detect_image_extension(image_bytes: bytes) -> str:
    """Infer a safe file extension from image magic bytes."""
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return ".webp"
    return ".png"


def generate_image_filename(
    player_name: str,
    fmt: str,
    image_bytes: bytes | None = None,
    *,
    ext: str | None = None,
) -> str:
    """Generate a collision-free, URL-safe image filename from player name, format, and UUID."""
    slug = _SLUG_CLEAN_RE.sub("_", player_name.strip().lower()).strip("_")
    if not slug:
        slug = "player"
    slug = slug[:40].rstrip("_") or "player"

    fmt_slug = _SLUG_CLEAN_RE.sub("", fmt.strip().lower()) or "format"
    unique_id = uuid.uuid4().hex[:10]

    if ext:
        clean_ext = ext if ext.startswith(".") else f".{ext}"
        clean_ext = clean_ext.lower()
        if clean_ext not in {".png", ".jpg", ".jpeg", ".webp"}:
            clean_ext = ".png"
    elif image_bytes:
        clean_ext = detect_image_extension(image_bytes)
    else:
        clean_ext = ".png"

    return f"{slug}_{fmt_slug}_{unique_id}{clean_ext}"


class GitHubUploader:
    """Uploads player images to a configured GitHub repository using the Contents API."""

    def __init__(
        self,
        *,
        token: str | None = None,
        owner: str | None = None,
        repo: str | None = None,
        branch: str | None = None,
        image_dir: str | None = None,
        app_settings: Settings | None = None,
        timeout: float = 30.0,
    ) -> None:
        cfg = app_settings or settings
        self.token = (cfg.github_token if token is None else token).strip()
        self.owner = (cfg.github_owner if owner is None else owner).strip()
        self.repo = (cfg.github_repo if repo is None else repo).strip()
        self.branch = (cfg.github_branch if branch is None else branch).strip()
        raw_dir = cfg.github_image_dir if image_dir is None else image_dir
        self.image_dir = raw_dir.strip().strip("/")
        self.timeout = timeout

    def build_remote_path(self, filename: str) -> str:
        """Return repository path for an uploaded image filename."""
        clean_name = filename.lstrip("/")
        return f"{self.image_dir}/{clean_name}" if self.image_dir else clean_name

    def build_raw_url(self, remote_path: str) -> str:
        """Return the direct `raw.githubusercontent.com` URL for a committed image."""
        clean_path = remote_path.lstrip("/")
        return f"https://raw.githubusercontent.com/{self.owner}/{self.repo}/{self.branch}/{clean_path}"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": f"cricbot/{self.repo}",
        }

    async def upload_image(
        self,
        image_bytes: bytes,
        player_name: str,
        fmt: str,
        *,
        ext: str | None = None,
    ) -> UploadResult:
        """Upload raw image bytes to GitHub and return its raw URL and commit SHA."""
        if not self.token:
            raise GitHubUploadError(
                "GitHub upload is not configured (missing GITHUB_TOKEN)."
            )
        if not image_bytes:
            raise GitHubUploadError("Cannot upload an empty image file.")
        if len(image_bytes) > _MAX_IMAGE_BYTES:
            raise GitHubUploadError("Image exceeds the 20 MB upload limit.")

        filename = generate_image_filename(player_name, fmt, image_bytes, ext=ext)
        remote_path = self.build_remote_path(filename)
        api_url = (
            f"https://api.github.com/repos/{self.owner}/{self.repo}/contents/{remote_path}"
        )

        payload = {
            "message": f"Add player image for {player_name} ({fmt.upper()})",
            "content": base64.b64encode(image_bytes).decode("ascii"),
            "branch": self.branch,
        }

        last_exc: Exception | None = None
        response: httpx.Response | None = None
        for attempt in range(2):
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.put(api_url, json=payload, headers=self._headers())
                break
            except httpx.TimeoutException as exc:
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                raise GitHubUploadError("GitHub image upload timed out. Please try again.") from exc
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                raise GitHubUploadError(f"Network error during GitHub upload: {exc}") from exc

        if response is None:  # pragma: no cover
            raise GitHubUploadError(f"Network error during GitHub upload: {last_exc}")

        if response.status_code in (200, 201):
            try:
                body = response.json()
                sha = str(body.get("content", {}).get("sha", ""))
            except ValueError:
                sha = ""
            raw_url = self.build_raw_url(remote_path)
            logger.info("Uploaded image to GitHub path '%s'", remote_path)
            return UploadResult(raw_url=raw_url, remote_path=remote_path, sha=sha)

        error_detail = self._extract_api_error(response)
        if response.status_code == 401:
            raise GitHubUploadError("GitHub authentication failed. Verify GITHUB_TOKEN.")
        if response.status_code == 403:
            if "resource not accessible by personal access token" in error_detail.casefold():
                raise GitHubUploadError(
                    "GitHub token lacks write access. Grant 'Contents: Read and write' "
                    f"permission on '{self.owner}/{self.repo}'."
                )
            raise GitHubUploadError(
                f"GitHub upload forbidden or rate-limited ({error_detail})."
            )
        if response.status_code == 404:
            raise GitHubUploadError(
                f"GitHub repository '{self.owner}/{self.repo}' or branch '{self.branch}' not found."
            )
        if response.status_code == 422:
            raise GitHubUploadError(f"GitHub rejected image upload: {error_detail}.")
        raise GitHubUploadError(
            f"GitHub upload failed with HTTP {response.status_code}: {error_detail}"
        )

    async def delete_file(
        self,
        remote_path: str,
        sha: str,
        *,
        message: str = "Rollback player image after dataset write failure",
    ) -> bool:
        """Best-effort rollback deleting an uploaded image if JSON persistence fails."""
        if not self.token or not remote_path or not sha:
            return False

        api_url = (
            f"https://api.github.com/repos/{self.owner}/{self.repo}/contents/{remote_path.lstrip('/')}"
        )
        payload = {
            "message": message,
            "sha": sha,
            "branch": self.branch,
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.request(
                    "DELETE", api_url, json=payload, headers=self._headers()
                )
            if response.status_code in (200, 204):
                logger.info("Rolled back GitHub file '%s'", remote_path)
                return True
            logger.warning(
                "GitHub rollback failed for '%s' (HTTP %d)",
                remote_path,
                response.status_code,
            )
            return False
        except httpx.HTTPError as exc:
            logger.warning("GitHub rollback request failed for '%s': %s", remote_path, exc)
            return False

    async def delete_file_by_raw_url(self, raw_url: str) -> bool:
        """Best-effort cleanup of an image hosted in this repo given its raw URL."""
        prefix = f"https://raw.githubusercontent.com/{self.owner}/{self.repo}/{self.branch}/"
        if not self.token or not raw_url.startswith(prefix):
            return False

        remote_path = raw_url[len(prefix) :].lstrip("/")
        if not remote_path:
            return False

        api_url = (
            f"https://api.github.com/repos/{self.owner}/{self.repo}/contents/{remote_path}"
        )
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.get(
                    api_url,
                    params={"ref": self.branch},
                    headers=self._headers(),
                )
            if resp.status_code != 200:
                return False
            sha = str(resp.json().get("sha", ""))
            if not sha:
                return False
            return await self.delete_file(
                remote_path,
                sha,
                message="Remove replaced player image",
            )
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Failed looking up old GitHub file '%s': %s", remote_path, exc)
            return False

    @staticmethod
    def _extract_api_error(response: httpx.Response) -> str:
        try:
            data = response.json()
            if isinstance(data, dict) and data.get("message"):
                return str(data["message"])
        except ValueError:
            pass
        return response.reason_phrase or "Unknown error"
