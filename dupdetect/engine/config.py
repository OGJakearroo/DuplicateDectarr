"""Settings and the app data folder.

Windows: %LOCALAPPDATA%\\DuplicateDectarr. Linux: ~/.local/share/DuplicateDectarr.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field, fields

from .. import APP_DIR_NAME


def app_data_dir() -> str:
    """Folder for settings, cache and logs. Never on a share."""
    override = os.environ.get("DUPDETECT_DATA_DIR")
    if override:
        base = override
    elif sys.platform != "win32":
        xdg = os.environ.get("XDG_DATA_HOME", "")
        base = os.path.join(xdg if os.path.isabs(xdg) else os.path.expanduser("~/.local/share"), APP_DIR_NAME)
    else:
        base = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), APP_DIR_NAME)
    os.makedirs(base, exist_ok=True)
    return base


def logs_dir() -> str:
    d = os.path.join(app_data_dir(), "logs")
    os.makedirs(d, exist_ok=True)
    return d


DEFAULT_IGNORE_KEYWORDS = ["sample", "trailer", "featurette"]
DEFAULT_EXTRAS_FOLDERS = [
    "sample", "samples", "trailer", "trailers", "featurette", "featurettes", "extras",
    "behind the scenes", "deleted scenes", "interviews",
]
DEFAULT_VIDEO_EXTS = [".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".mpg", ".mpeg", ".ts", ".m2ts", ".mts",
                      ".webm", ".flv", ".ogm", ".divx", ".3gp", ".asf", ".rmvb"]
DEFAULT_SKIP_FOLDERS = [
    "$recycle.bin", "system volume information", "#recycle", "@recycle", "@eadir",
    ".@__thumb", "#snapshot", ".snapshot", "~snapshot", ".trash", ".recycle", ".trashes", "lost+found", ".zfs",
    "bdmv", "video_ts", "certificate",
]


def valid_folder_name(name) -> bool:
    """One plain folder name: no path, not '.' or '..', and nothing Windows clients of the share can't show."""
    return (isinstance(name, str) and name != "" and name == name.strip() == name.rstrip(" .")
            and not set(name) & set("\\/:*?\"<>|\0\n"))


@dataclass
class Settings:
    # Scanning
    workers: int = 4
    min_video_mb: int = 100
    runtime_tolerance_min: float = 3.0
    full_hash: bool = False
    partial_hash_chunk_mb: int = 4
    io_timeout_s: float = 30.0          # no progress for this long = timeout
    listing_timeout_s: float = 60.0
    retries: int = 1
    mediainfo_probe_mb: list[int] = field(default_factory=lambda: [1, 16, 64])
    ignore_keywords: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_KEYWORDS))
    extras_folders: list[str] = field(default_factory=lambda: list(DEFAULT_EXTRAS_FOLDERS))
    skip_folders: list[str] = field(default_factory=lambda: list(DEFAULT_SKIP_FOLDERS))
    video_extensions: list[str] = field(default_factory=lambda: list(DEFAULT_VIDEO_EXTS))
    # Ranking
    bitrate_tolerance_pct: float = 10.0
    # Quarantine
    quarantine_folder_name: str = "_DuplicateQuarantine"
    quarantine_override: str = ""        # empty = root of the same share/drive

    @classmethod
    def from_dict(cls, d: dict) -> "Settings":
        known = {f.name for f in fields(cls)}
        s = cls(**{k: v for k, v in (d or {}).items() if k in known})
        s.workers = max(1, min(32, int(s.workers)))
        s.min_video_mb = max(0, int(s.min_video_mb))
        s.partial_hash_chunk_mb = max(1, int(s.partial_hash_chunk_mb))
        exts = [("." + e.strip().lstrip(".")).lower() for e in s.video_extensions if str(e).strip(" .")]
        s.video_extensions = exts or list(DEFAULT_VIDEO_EXTS)
        if not valid_folder_name(s.quarantine_folder_name):
            s.quarantine_folder_name = cls.quarantine_folder_name
        return s

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class AppState:
    """Everything that is remembered between runs."""
    settings: Settings = field(default_factory=Settings)
    roots: list[str] = field(default_factory=list)
    ui: dict = field(default_factory=dict)

    @staticmethod
    def path() -> str:
        return os.path.join(app_data_dir(), "settings.json")

    @classmethod
    def load(cls) -> "AppState":
        try:
            with open(cls.path(), "r", encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            return cls()
        return cls(settings=Settings.from_dict(d.get("settings", {})),
                   roots=[r for r in d.get("roots", []) if isinstance(r, str)],
                   ui=d.get("ui", {}) if isinstance(d.get("ui"), dict) else {})

    def save(self) -> None:
        tmp = self.path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"settings": self.settings.to_dict(), "roots": self.roots, "ui": self.ui}, f, indent=2)
        os.replace(tmp, self.path())
