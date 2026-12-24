"""Names, limits and errors shared by the health store and its readers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


HOBAT_DATABASE_FILENAME = "hobat_v1.db"
MAX_OBSERVATIONS = 2000


class HealthStoreError(RuntimeError):
    """Base error for health observation storage."""


class HealthStoreFutureSchemaError(HealthStoreError):
    """Raised when the database schema is newer than this application."""


class HealthStoreMigrationError(HealthStoreError):
    """Raised when the health-store schema cannot be inspected or upgraded."""

    def __init__(
        self,
        category: str,
        message: str,
        *,
        recovery_backup_path: str | None = None,
    ):
        super().__init__(message)
        self.category = category
        self.recovery_backup_path = recovery_backup_path


@dataclass(frozen=True)
class PurgeResult:
    cutoff: str | None
    deleted: Mapping[str, int]
    dry_run: bool
