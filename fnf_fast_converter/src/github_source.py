"""
github_source.py - GitHub Repository Song Source Discovery, Diffing & Streaming Downloader.

Allows using a GitHub repository (defaulting to FEStoRB/FNFestivaltoRB) as the song
source for FNF Fast Converter. When overwrite is disabled, scans the output directory
for existing valid converted songs first, queries only the GitHub repository tree
metadata (without downloading CON files), and downloads/converts strictly the songs
that are present in the repository but missing locally.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from .pipeline import (
    BatchConversionProgress,
    BatchConversionStats,
    STFS_MAGICS,
    convert_con_to_song_folder,
    is_valid_converted_song,
    sanitize_folder_name,
)

DEFAULT_GITHUB_REPO_URL = "https://github.com/FEStoRB/FNFestivaltoRB/tree/main"
MIN_CON_FILE_SIZE = 4096
KNOWN_CON_EXTENSIONS = {".con", ".rb3con", ".live", ".pirs"}
NON_SONG_EXTENSIONS = {
    ".md",
    ".markdown",
    ".rst",
    ".txt",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".bmp",
    ".webp",
    ".svg",
    ".ico",
    ".ini",
    ".json",
    ".yml",
    ".yaml",
    ".xml",
    ".csv",
    ".html",
    ".htm",
    ".css",
    ".js",
    ".ts",
    ".py",
    ".pyc",
    ".pyd",
    ".sh",
    ".bat",
    ".cmd",
    ".exe",
    ".dll",
    ".so",
    ".zip",
    ".7z",
    ".rar",
    ".tar",
    ".gz",
    ".ogg",
    ".mp3",
    ".wav",
    ".flac",
    ".mid",
    ".midi",
    ".log",
    ".pdf",
    ".doc",
    ".docx",
    ".license",
    ".gitignore",
    ".gitattributes",
}
NON_SONG_FILENAMES = {
    "readme",
    "license",
    "copying",
    "notice",
    "changelog",
    "makefile",
    "dockerfile",
}
USER_AGENT = "fnf-fast-converter/2.0.0"

_LIGATURE_TABLE = str.maketrans(
    {
        "æ": "ae",
        "Æ": "AE",
        "œ": "oe",
        "Œ": "OE",
        "ß": "ss",
        "ø": "o",
        "Ø": "O",
        "đ": "d",
        "Đ": "D",
        "ł": "l",
        "Ł": "L",
    }
)


class DownloadCancelledError(RuntimeError):
    """Raised when an in-flight GitHub CON download is cancelled."""


@dataclass(frozen=True)
class GitHubRepoRef:
    """Parsed reference to a GitHub repository, branch, and optional subpath."""

    owner: str
    repo: str
    branch: str = "main"
    subpath: str = ""

    @property
    def web_url(self) -> str:
        base = f"https://github.com/{self.owner}/{self.repo}/tree/{self.branch}"
        if self.subpath:
            return f"{base}/{self.subpath.strip('/')}"
        return base

    @property
    def tree_api_url(self) -> str:
        branch_enc = urllib.parse.quote(self.branch, safe="")
        return f"https://api.github.com/repos/{self.owner}/{self.repo}/git/trees/{branch_enc}?recursive=1"

    def raw_file_url(self, repo_path: str) -> str:
        branch_segments = "/".join(
            urllib.parse.quote(seg, safe="")
            for seg in self.branch.strip("/").split("/")
            if seg
        )
        path_segments = "/".join(
            urllib.parse.quote(seg, safe="")
            for seg in repo_path.strip("/").split("/")
            if seg
        )
        return f"https://raw.githubusercontent.com/{self.owner}/{self.repo}/{branch_segments}/{path_segments}"


@dataclass(frozen=True)
class GitHubSongEntry:
    """Metadata for a single CON song entry discovered in a GitHub repository."""

    repo_path: str
    filename: str
    category: str
    artist: str
    title: str
    size_bytes: int
    sha: str
    download_url: str

    @property
    def display_name(self) -> str:
        if self.artist and self.artist != "Unknown Artist" and self.title:
            return f"{self.artist} - {self.title}"
        return self.filename or self.title


@dataclass
class ExistingSongIndex:
    """Lookup index of valid converted songs currently present in the output directory."""

    output_dir: Path
    song_folders: List[Path]
    key_to_folder: Dict[str, Path]

    def find_match(self, entry_or_name: Union[GitHubSongEntry, str]) -> Optional[Path]:
        """Return matching local converted song folder path, or None if missing."""
        if isinstance(entry_or_name, GitHubSongEntry):
            filename = entry_or_name.filename
            artist = entry_or_name.artist
            title = entry_or_name.title
        else:
            raw_str = str(entry_or_name or "").strip()
            if not raw_str:
                return None
            filename = raw_str.rsplit("/", 1)[-1]
            artist, title = parse_song_artist_title(filename)

        base_name = strip_known_con_extension(filename)
        candidates: List[str] = [
            filename.lower(),
            base_name.lower(),
            sanitize_folder_name(base_name).lower(),
            normalize_song_key(base_name),
        ]

        if artist and artist != "Unknown Artist" and title:
            combined = f"{artist} - {title}"
            candidates.extend(
                [
                    combined.lower(),
                    sanitize_folder_name(combined).lower(),
                    normalize_song_key(combined),
                ]
            )
            if ":" in title:
                prefix = title.split(":", 1)[0].strip()
                if len(normalize_song_key(prefix)) >= 4:
                    candidates.append(normalize_song_key(f"{artist} - {prefix}"))

        for key in candidates:
            if key and key in self.key_to_folder:
                return self.key_to_folder[key]
        return None

    def has_song(self, entry_or_name: Union[GitHubSongEntry, str]) -> bool:
        return self.find_match(entry_or_name) is not None


@dataclass
class GitHubSyncPlan:
    """Result of comparing the local output directory against a GitHub repository."""

    repo_ref: GitHubRepoRef
    output_dir: Path
    overwrite: bool
    total_repo_songs: int
    local_existing_count: int
    matched_existing: List[Tuple[GitHubSongEntry, Path]]
    missing_songs: List[GitHubSongEntry]
    songs_to_convert: List[GitHubSongEntry]


def parse_github_repo_url(url: str) -> GitHubRepoRef:
    """
    Parse a GitHub repository URL or owner/repo shorthand into a GitHubRepoRef.

    Supported formats:
      - https://github.com/owner/repo/tree/branch
      - https://github.com/owner/repo/tree/branch/subpath
      - https://github.com/owner/repo
      - https://github.com/owner/repo.git
      - owner/repo
    """
    raw = (url or "").strip()
    if not raw:
        raise ValueError("GitHub repository URL cannot be empty.")

    # Handle owner/repo shorthand
    if "://" not in raw:
        lower_raw = raw.lower()
        if lower_raw.startswith(("github.com/", "www.github.com/")):
            raw = f"https://{raw}"
        elif raw.count("/") == 1 and not raw.startswith("/") and "." not in raw.split("/", 1)[0]:
            owner, repo = [part.strip() for part in raw.split("/", 1)]
            if repo.endswith(".git"):
                repo = repo[:-4]
            if not owner or not repo or any(c.isspace() for c in owner + repo):
                raise ValueError(f"Invalid GitHub repository shorthand: {url}")
            return GitHubRepoRef(owner=owner, repo=repo, branch="main", subpath="")
        else:
            raise ValueError(f"Invalid GitHub repository URL: {url}")

    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme in GitHub repository URL: {url}")

    host = (parsed.netloc or "").lower()
    if host not in ("github.com", "www.github.com"):
        raise ValueError(f"URL is not a GitHub repository URL: {url}")

    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"GitHub URL must include owner and repository name: {url}")

    owner = urllib.parse.unquote(parts[0]).strip()
    repo = urllib.parse.unquote(parts[1]).strip()
    if repo.endswith(".git"):
        repo = repo[:-4]

    if not owner or not repo:
        raise ValueError(f"Invalid owner or repository name in URL: {url}")

    if len(parts) == 2:
        return GitHubRepoRef(owner=owner, repo=repo, branch="main", subpath="")

    if parts[2] == "tree":
        if len(parts) < 4 or not parts[3].strip():
            raise ValueError(f"GitHub tree URL is missing branch name: {url}")
        branch = urllib.parse.unquote(parts[3]).strip()
        subpath = "/".join(urllib.parse.unquote(p) for p in parts[4:] if p)
        return GitHubRepoRef(owner=owner, repo=repo, branch=branch, subpath=subpath)

    raise ValueError(f"Unsupported GitHub repository URL format: {url}")


def normalize_song_key(text: str) -> str:
    """
    Normalize a song name or 'Artist - Title' string for resilient cross-source matching.

    Translates common ligatures (Æ->ae, ß->ss, ø->o, etc.), decomposes accents,
    casefolds, and removes punctuation/whitespace/underscores while retaining
    non-Latin letters and digits.
    """
    if not text:
        return ""
    translated = text.translate(_LIGATURE_TABLE)
    decomposed = unicodedata.normalize("NFKD", translated)
    no_marks = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    folded = no_marks.casefold()
    return re.sub(r"[^\w]|_", "", folded)


def strip_known_con_extension(filename: str) -> str:
    """
    Strip a known CON archive extension (.con, .rb3con, .live, .pirs) if present,
    while preserving dots that are part of song names (e.g. 'S.O.M.P' or 'ft. Artist').
    """
    if not filename:
        return ""
    lower = filename.lower()
    for ext in KNOWN_CON_EXTENSIONS:
        if lower.endswith(ext) and len(filename) > len(ext):
            return filename[: -len(ext)]
    return filename


def parse_song_artist_title(filename: str) -> Tuple[str, str]:
    """Parse 'Artist - Title' from a repo CON filename without breaking dotted titles."""
    base = strip_known_con_extension(filename.strip())
    if " - " in base:
        artist, title = base.split(" - ", 1)
        artist = artist.strip()
        title = title.strip()
        if artist and title:
            return artist, title
    return "Unknown Artist", (base or filename)


def is_candidate_repo_song(repo_path: str, size_bytes: int) -> bool:
    """Return True if a GitHub tree blob entry appears to be a downloadable CON song."""
    if not repo_path:
        return False

    parts = [p for p in repo_path.split("/") if p]
    if not parts:
        return False

    # Ignore dotfiles and hidden directories (.gitattributes, .github/*, etc.)
    if any(p.startswith(".") for p in parts):
        return False

    if size_bytes < MIN_CON_FILE_SIZE:
        return False

    name = parts[-1].strip()
    if not name:
        return False

    name_lower = name.lower()
    if name_lower in NON_SONG_FILENAMES:
        return False

    match = re.search(r"(\.[a-z0-9]{1,12})$", name_lower)
    if match and match.group(1) in NON_SONG_EXTENSIONS:
        return False

    return True


def _register_song_folder_keys(folder: Path, key_to_folder: Dict[str, Path]) -> None:
    """Index all normalized matching keys for a single valid converted song folder."""
    raw_keys = [
        folder.name.lower(),
        sanitize_folder_name(folder.name).lower(),
        normalize_song_key(folder.name),
    ]

    ini_path = folder / "song.ini"
    song_name = ""
    song_artist = ""
    try:
        content = ini_path.read_text(encoding="utf-8", errors="replace")
        for line in content.splitlines():
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k_clean = k.strip().lower()
            v_clean = v.strip()
            if k_clean == "name" and not song_name:
                song_name = v_clean
            elif k_clean == "artist" and not song_artist:
                song_artist = v_clean
    except Exception:
        pass

    combined = ""
    if song_artist and song_name:
        combined = f"{song_artist} - {song_name}"
    elif song_name:
        combined = song_name
    elif song_artist:
        combined = song_artist

    if combined:
        raw_keys.extend(
            [
                combined.lower(),
                sanitize_folder_name(combined).lower(),
                normalize_song_key(combined),
            ]
        )

    if song_name and ":" in song_name:
        prefix = song_name.split(":", 1)[0].strip()
        if len(normalize_song_key(prefix)) >= 4:
            prefix_combined = f"{song_artist} - {prefix}" if song_artist else prefix
            raw_keys.append(normalize_song_key(prefix_combined))

    for key in raw_keys:
        if key:
            key_to_folder.setdefault(key, folder)


def scan_existing_output_songs(output_dir: Union[str, Path]) -> ExistingSongIndex:
    """
    Scan the output directory for already-converted valid Clone Hero song folders.

    Hidden/staging directories (such as '.tmp_*') are skipped, and only folders
    passing `is_valid_converted_song` are indexed so broken/partial outputs are
    automatically treated as missing and re-converted.
    """
    root = Path(output_dir)
    song_folders: List[Path] = []
    key_to_folder: Dict[str, Path] = {}

    if not root.is_dir():
        return ExistingSongIndex(
            output_dir=root, song_folders=song_folders, key_to_folder=key_to_folder
        )

    for current_root, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__")
        current_path = Path(current_root)
        if current_path != root and any(f.lower() == "song.ini" for f in files):
            # Do not descend inside an individual song folder
            dirs[:] = []
            if is_valid_converted_song(current_path):
                song_folders.append(current_path)
                _register_song_folder_keys(current_path, key_to_folder)

    return ExistingSongIndex(
        output_dir=root,
        song_folders=song_folders,
        key_to_folder=key_to_folder,
    )


def _resolve_github_token(token: Optional[str]) -> Optional[str]:
    if token and token.strip():
        return token.strip()
    for env_key in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    return None


def _github_api_get_json(
    url: str,
    token: Optional[str] = None,
    timeout: float = 30.0,
) -> Any:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    }
    resolved_token = _resolve_github_token(token)
    if resolved_token:
        headers["Authorization"] = f"Bearer {resolved_token}"

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
            err_json = json.loads(err_body)
            detail = err_json.get("message", "")
        except Exception:
            detail = str(exc.reason or "")

        if exc.code == 404:
            raise RuntimeError(
                f"GitHub repository or branch not found (HTTP 404): {url}"
            ) from exc
        if exc.code == 403 and "rate limit" in detail.lower():
            raise RuntimeError(
                "GitHub API rate limit exceeded. Provide a GitHub token (--github-token / GITHUB_TOKEN) or retry later."
            ) from exc
        raise RuntimeError(
            f"GitHub API request failed (HTTP {exc.code}): {detail or exc.reason}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error contacting GitHub API: {exc.reason}") from exc
    except Exception as exc:
        raise RuntimeError(f"Failed reading GitHub API response: {exc}") from exc


def _fetch_tree_via_contents_fallback(
    repo_ref: GitHubRepoRef,
    token: Optional[str] = None,
    timeout: float = 30.0,
) -> List[Dict[str, Any]]:
    """Fallback recursive traversal via GitHub Contents API when Git Tree API truncates."""
    blobs: List[Dict[str, Any]] = []
    start_path = repo_ref.subpath.strip("/")
    stack: List[str] = [start_path]
    branch_q = urllib.parse.quote(repo_ref.branch, safe="")

    while stack:
        current_path = stack.pop()
        if current_path:
            encoded_path = "/".join(
                urllib.parse.quote(seg, safe="")
                for seg in current_path.split("/")
                if seg
            )
            url = f"https://api.github.com/repos/{repo_ref.owner}/{repo_ref.repo}/contents/{encoded_path}?ref={branch_q}"
        else:
            url = f"https://api.github.com/repos/{repo_ref.owner}/{repo_ref.repo}/contents?ref={branch_q}"

        items = _github_api_get_json(url, token=token, timeout=timeout)
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            continue

        for item in items:
            item_type = item.get("type")
            item_path = item.get("path", "")
            if not item_path or item_path.rsplit("/", 1)[-1].startswith("."):
                continue
            if item_type == "dir":
                stack.append(item_path)
            elif item_type == "file":
                blobs.append(
                    {
                        "type": "blob",
                        "path": item_path,
                        "size": int(item.get("size") or 0),
                        "sha": str(item.get("sha") or ""),
                    }
                )
    return blobs


def fetch_github_repo_songs(
    repo_url: str = DEFAULT_GITHUB_REPO_URL,
    token: Optional[str] = None,
    timeout: float = 30.0,
) -> Tuple[GitHubRepoRef, List[GitHubSongEntry]]:
    """
    Query a GitHub repository tree and return all candidate CON song entries
    without downloading any song files.
    """
    repo_ref = parse_github_repo_url(repo_url)
    tree_data = _github_api_get_json(
        repo_ref.tree_api_url, token=token, timeout=timeout
    )

    if isinstance(tree_data, dict) and tree_data.get("truncated"):
        raw_items = _fetch_tree_via_contents_fallback(
            repo_ref, token=token, timeout=timeout
        )
    elif isinstance(tree_data, dict):
        raw_items = tree_data.get("tree", [])
    else:
        raw_items = []

    subpath_prefix = f"{repo_ref.subpath.strip('/')}/" if repo_ref.subpath else ""
    songs: List[GitHubSongEntry] = []

    for item in raw_items:
        if not isinstance(item, dict) or item.get("type") != "blob":
            continue
        repo_path = str(item.get("path") or "")
        size_bytes = int(item.get("size") or 0)
        sha = str(item.get("sha") or "")

        if subpath_prefix and not repo_path.startswith(subpath_prefix):
            continue
        if not is_candidate_repo_song(repo_path, size_bytes):
            continue

        if "/" in repo_path:
            category, filename = repo_path.rsplit("/", 1)
        else:
            category, filename = "", repo_path

        artist, title = parse_song_artist_title(filename)
        songs.append(
            GitHubSongEntry(
                repo_path=repo_path,
                filename=filename,
                category=category,
                artist=artist,
                title=title,
                size_bytes=size_bytes,
                sha=sha,
                download_url=repo_ref.raw_file_url(repo_path),
            )
        )

    songs.sort(key=lambda s: (s.filename.lower(), s.repo_path.lower()))
    return repo_ref, songs


def plan_github_sync(
    output_dir: Union[str, Path],
    repo_url: str = DEFAULT_GITHUB_REPO_URL,
    overwrite: bool = False,
    token: Optional[str] = None,
    timeout: float = 30.0,
    progress_log: Optional[Callable[[str], None]] = None,
) -> GitHubSyncPlan:
    """
    Plan synchronization from a GitHub repository:
    1. Scan output_dir for valid already-converted local songs.
    2. Fetch remote song list via GitHub API (no CON files downloaded).
    3. Diff repo songs against local existing songs.
    4. Select missing songs (when overwrite=False) or all repo songs (when overwrite=True).
    """
    out_path = Path(output_dir)

    if progress_log:
        progress_log(f"Scanning output directory '{out_path}' for existing converted songs...")
    existing_index = scan_existing_output_songs(out_path)
    if progress_log:
        progress_log(
            f"Found {len(existing_index.song_folders)} valid converted song(s) locally."
        )

    if progress_log:
        progress_log(f"Fetching song catalog from GitHub repo '{repo_url}'...")
    repo_ref, repo_songs = fetch_github_repo_songs(
        repo_url=repo_url, token=token, timeout=timeout
    )

    matched_existing: List[Tuple[GitHubSongEntry, Path]] = []
    missing_songs: List[GitHubSongEntry] = []

    for song in repo_songs:
        local_match = existing_index.find_match(song)
        if local_match is not None:
            matched_existing.append((song, local_match))
        else:
            missing_songs.append(song)

    songs_to_convert = list(repo_songs) if overwrite else list(missing_songs)

    if progress_log:
        if overwrite:
            progress_log(
                f"GitHub catalog: {len(repo_songs)} song(s) found; overwrite enabled -> queuing all {len(songs_to_convert)} song(s)."
            )
        else:
            progress_log(
                f"GitHub catalog: {len(repo_songs)} song(s) total, {len(matched_existing)} already converted locally (skipped), {len(missing_songs)} missing song(s) to download & convert."
            )

    return GitHubSyncPlan(
        repo_ref=repo_ref,
        output_dir=out_path,
        overwrite=overwrite,
        total_repo_songs=len(repo_songs),
        local_existing_count=len(existing_index.song_folders),
        matched_existing=matched_existing,
        missing_songs=missing_songs,
        songs_to_convert=songs_to_convert,
    )


def download_github_con_bytes(
    entry_or_url: Union[GitHubSongEntry, str],
    cancel_event: Optional[threading.Event] = None,
    token: Optional[str] = None,
    timeout: float = 60.0,
    max_retries: int = 3,
    chunk_size: int = 262144,
) -> bytes:
    """
    Download a single CON file from GitHub raw URL directly into memory.
    Supports chunked cancellation checks and transient failure retries.
    """
    url = (
        entry_or_url.download_url
        if isinstance(entry_or_url, GitHubSongEntry)
        else str(entry_or_url)
    )
    if not url:
        raise ValueError("Download URL cannot be empty.")

    headers = {"User-Agent": USER_AGENT}
    resolved_token = _resolve_github_token(token)
    if resolved_token:
        headers["Authorization"] = f"Bearer {resolved_token}"

    last_exc: Optional[Exception] = None
    attempts = max(1, max_retries)

    for attempt in range(1, attempts + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("Download cancelled.")

        try:
            req = urllib.request.Request(url, headers=headers)
            buffer = bytearray()
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelledError("Download cancelled.")
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        break
                    buffer.extend(chunk)

            if len(buffer) < MIN_CON_FILE_SIZE or bytes(buffer[:4]) not in STFS_MAGICS:
                raise ValueError(
                    f"Downloaded file from '{url}' is not a valid STFS CON package (size={len(buffer)} bytes)."
                )
            return bytes(buffer)

        except DownloadCancelledError:
            raise
        except urllib.error.HTTPError as exc:
            # Do not retry permanent client errors (except 429 rate-limit)
            if exc.code != 429 and exc.code < 500:
                raise RuntimeError(
                    f"Failed downloading '{url}' (HTTP {exc.code}: {exc.reason})"
                ) from exc
            last_exc = exc
        except ValueError:
            raise
        except Exception as exc:
            last_exc = exc

        if attempt < attempts:
            backoff = min(4.0, 0.5 * (2 ** (attempt - 1)))
            if cancel_event is not None:
                if cancel_event.wait(backoff):
                    raise DownloadCancelledError("Download cancelled.")
            else:
                time.sleep(backoff)

    raise RuntimeError(f"Failed downloading '{url}' after {attempts} attempts: {last_exc}")


def convert_github_song_entry(
    entry: GitHubSongEntry,
    output_dir: Union[str, Path],
    charter: str = "Dansla116",
    overwrite: bool = False,
    audio_threads: int = 4,
    quality: float = 0.5,
    cancel_event: Optional[threading.Event] = None,
    token: Optional[str] = None,
    existing_index: Optional[ExistingSongIndex] = None,
) -> Tuple[bool, str]:
    """
    Download and convert a single GitHubSongEntry directly in memory.
    When overwrite=False and existing_index contains a match, skips without downloading.
    """
    if (
        not overwrite
        and existing_index is not None
        and existing_index.find_match(entry) is not None
    ):
        return True, f"[SKIPPED] {entry.display_name}"

    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelledError("Download cancelled.")

    con_bytes = download_github_con_bytes(
        entry,
        cancel_event=cancel_event,
        token=token,
    )

    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelledError("Download cancelled.")

    return convert_con_to_song_folder(
        con_data_or_path=con_bytes,
        output_dir=output_dir,
        charter=charter,
        overwrite=overwrite,
        audio_threads=audio_threads,
        quality=quality,
    )


class GitHubBatchConverter:
    """
    Multi-threaded batch conversion engine backed by a GitHub repository song source.

    Scans the output directory first, discovers missing songs from GitHub without
    downloading existing ones, and streams/converts only required CON files in memory.
    """

    def __init__(
        self,
        output_dir: Union[str, Path],
        repo_url: str = DEFAULT_GITHUB_REPO_URL,
        num_workers: Optional[int] = None,
        overwrite: bool = False,
        charter: str = "Dansla116",
        quality: float = 0.5,
        dry_run: bool = False,
        token: Optional[str] = None,
        progress_callback: Optional[Callable[[BatchConversionProgress], None]] = None,
        log_callback: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.repo_url = repo_url or DEFAULT_GITHUB_REPO_URL
        self.num_workers = max(
            1, num_workers if num_workers and num_workers > 0 else (os.cpu_count() or 4)
        )
        self.overwrite = overwrite
        self.charter = charter
        self.quality = quality
        self.dry_run = dry_run
        self.token = token
        self.progress_callback = progress_callback
        self.log_callback = log_callback

    def run(self) -> BatchConversionStats:
        """Execute GitHub-backed batch scan, diff, download, and conversion."""
        t_start = time.perf_counter()

        plan = plan_github_sync(
            output_dir=self.output_dir,
            repo_url=self.repo_url,
            overwrite=self.overwrite,
            token=self.token,
            progress_log=self.log_callback,
        )

        stats = BatchConversionStats(
            total_scanned=plan.total_repo_songs,
            total_skipped=0 if self.overwrite else len(plan.matched_existing),
            total_bytes=sum(s.size_bytes for s in plan.songs_to_convert),
            start_time=t_start,
        )

        songs_to_process = plan.songs_to_convert
        total_to_process = len(songs_to_process)

        if self.dry_run:
            stats.total_converted = total_to_process
            if self.progress_callback and total_to_process > 0:
                elapsed = max(0.001, time.perf_counter() - t_start)
                self.progress_callback(
                    BatchConversionProgress(
                        total=total_to_process,
                        processed=total_to_process,
                        converted=total_to_process,
                        skipped=stats.total_skipped,
                        failed=0,
                        current_file=songs_to_process[-1].filename,
                        elapsed_time=elapsed,
                        throughput_sps=total_to_process / elapsed,
                        eta_seconds=0.0,
                    )
                )
            stats.end_time = time.perf_counter()
            return stats

        if total_to_process == 0:
            stats.end_time = time.perf_counter()
            return stats

        existing_index = (
            None if self.overwrite else scan_existing_output_songs(self.output_dir)
        )
        processed_count = 0
        converted_this_run = 0
        max_workers = min(self.num_workers, total_to_process)

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_entry = {
                executor.submit(
                    convert_github_song_entry,
                    entry,
                    self.output_dir,
                    self.charter,
                    self.overwrite,
                    4,
                    self.quality,
                    None,
                    self.token,
                    existing_index,
                ): entry
                for entry in songs_to_process
            }

            for future in as_completed(future_to_entry):
                entry = future_to_entry[future]
                processed_count += 1

                try:
                    ok, msg = future.result()
                    if ok:
                        if "[SKIPPED]" in msg:
                            stats.total_skipped += 1
                        else:
                            stats.total_converted += 1
                            converted_this_run += 1
                        if self.log_callback:
                            self.log_callback(msg)
                    else:
                        stats.total_failed += 1
                        stats.errors.append((entry.filename, msg))
                        if self.log_callback:
                            self.log_callback(msg)
                except Exception as exc:
                    stats.total_failed += 1
                    stats.errors.append((entry.filename, str(exc)))
                    if self.log_callback:
                        self.log_callback(f"[ERROR] {entry.display_name}: {exc}")

                if self.progress_callback:
                    elapsed = time.perf_counter() - t_start
                    sps = processed_count / elapsed if elapsed > 0 else 0.0
                    eta = (
                        (total_to_process - processed_count) / sps if sps > 0 else 0.0
                    )
                    self.progress_callback(
                        BatchConversionProgress(
                            total=total_to_process,
                            processed=processed_count,
                            converted=converted_this_run,
                            skipped=stats.total_skipped,
                            failed=stats.total_failed,
                            current_file=entry.filename,
                            elapsed_time=elapsed,
                            throughput_sps=sps,
                            eta_seconds=eta,
                        )
                    )

        stats.end_time = time.perf_counter()
        return stats
