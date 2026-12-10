"""Abstract base class for database environment providers."""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from pathlib import Path

from ..models import BackupResult, ScriptExecResult, TargetEnvConfig


class DatabaseProvider(ABC):
    """Defines lifecycle, backup, and script execution operations for an environment."""

    def __init__(self, env: TargetEnvConfig) -> None:
        self.env = env

    def get_credentials(self) -> tuple[str, str]:
        """Resolve SQL user and password from environment variables."""
        user = os.getenv(self.env.user_env, "").strip()
        password = os.getenv(self.env.password_env, "")
        if not user or not password:
            raise RuntimeError(
                f"Faltan credenciales en variables de entorno: "
                f"{self.env.user_env} / {self.env.password_env}"
            )
        return user, password

    @abstractmethod
    def get_instance_status(self) -> str:
        """Return current instance status (e.g. 'available', 'stopped')."""

    @abstractmethod
    def start_instance_if_needed(self) -> tuple[str, bool]:
        """Ensure instance is running. Returns (initial_status, did_start)."""

    @abstractmethod
    def run_backup(self, ticket_id: str, run_id: str) -> BackupResult:
        """Create a pre-execution backup and return BackupResult."""

    @abstractmethod
    def execute_script(self, script_path: Path) -> ScriptExecResult:
        """Execute the target SQL script and return ScriptExecResult."""

    @abstractmethod
    def stop_instance_if_needed(self, was_started: bool) -> tuple[bool, str]:
        """Stop instance if it was started by this run. Returns (did_stop, final_status)."""
