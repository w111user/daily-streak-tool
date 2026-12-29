"""Atomic configuration and runtime state backup manager for Telegram Controller v2."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
import os
from pathlib import Path
import shutil
import tarfile
import tempfile
from typing import Any, Mapping

from daily_streak.paths import get_data_dir


logger = logging.getLogger(__name__)


class BackupManager:
    """Manages atomic backups of application configuration, state, and session context."""

    def __init__(
        self,
        config: Mapping[str, Any],
        config_path: Path | str,
        *,
        backup_dir: Path | str | None = None,
        account_name: str | None = None,
    ) -> None:
        self.config = config
        self.config_path = Path(config_path)
        self.account_name = account_name

        if backup_dir:
            self.backup_dir = Path(backup_dir)
        else:
            base_dir = self.config_path.parent
            self.backup_dir = base_dir / "backups"

    def create_backup(self, *, retention_count: int = 5) -> dict[str, Any]:
        """Create an atomic timestamped tar.gz backup with SHA-256 integrity verification."""
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        # Enforce restrictive directory permissions
        os.chmod(self.backup_dir, 0o700)

        now = datetime.now(timezone.utc)
        timestamp_str = now.strftime("%Y%m%d_%H%M%S_%f")
        account_prefix = f"{self.account_name}_" if self.account_name else ""
        archive_name = f"backup_{account_prefix}{timestamp_str}.tar.gz"
        target_path = self.backup_dir / archive_name

        data_dir = get_data_dir(self.config, account_name=self.account_name)
        session_dir = self.config_path.parent / "session"

        # Create archive atomically in a secure temporary file
        descriptor, temp_path_str = tempfile.mkstemp(
            dir=self.backup_dir,
            prefix=".tmp_backup_",
            suffix=".tar.gz",
        )
        os.close(descriptor)
        temp_path = Path(temp_path_str)
        os.chmod(temp_path, 0o600)

        try:
            with tarfile.open(temp_path, "w:gz") as tar:
                # 1. Config file
                if self.config_path.is_file():
                    tar.add(self.config_path, arcname="config.json")

                # 2. Data directory
                if data_dir.is_dir():
                    tar.add(data_dir, arcname="data")

                # 3. Session directory (if present)
                if session_dir.is_dir():
                    tar.add(session_dir, arcname="session")

            # Compute SHA-256
            hasher = hashlib.sha256()
            with temp_path.open("rb") as f:
                while chunk := f.read(65536):
                    hasher.update(chunk)
            sha256_digest = hasher.hexdigest()
            size_bytes = temp_path.stat().st_size

            # Atomic replace
            os.replace(temp_path, target_path)
            os.chmod(target_path, 0o600)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise

        # Retention pruning
        self.prune_backups(keep=retention_count)

        return {
            "path": str(target_path),
            "filename": archive_name,
            "sha256": sha256_digest,
            "size_bytes": size_bytes,
            "created_at": now.isoformat(),
        }

    def prune_backups(self, keep: int = 5) -> int:
        """Prune oldest backups exceeding retention count, preserving at least 1."""
        if not self.backup_dir.is_dir():
            return 0

        # Enforce minimum retention of 1 so the latest backup is never destroyed
        safe_keep = max(1, keep)

        backups = sorted(
            [f for f in self.backup_dir.glob("backup_*.tar.gz") if f.is_file()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )

        pruned = 0
        if len(backups) > safe_keep:
            for old in backups[safe_keep:]:
                try:
                    old.unlink()
                    pruned += 1
                except Exception as exc:
                    logger.warning("Failed to prune old backup %s: %s", old, exc)
        return pruned

    def list_backups(self) -> list[dict[str, Any]]:
        """List available backups ordered from newest to oldest."""
        if not self.backup_dir.is_dir():
            return []

        backups = sorted(
            [f for f in self.backup_dir.glob("backup_*.tar.gz") if f.is_file()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )

        results: list[dict[str, Any]] = []
        for b in backups:
            st = b.stat()
            results.append({
                "filename": b.name,
                "size_bytes": st.st_size,
                "modified_at": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(),
            })
        return results
