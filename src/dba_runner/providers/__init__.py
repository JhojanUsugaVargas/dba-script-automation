"""Database provider factory."""

from __future__ import annotations

from ..models import TargetEnvConfig
from .aws_rds import AwsRdsProvider
from .base import DatabaseProvider
from .local_sqlserver import LocalSqlServerProvider


def build_provider(env: TargetEnvConfig) -> DatabaseProvider:
    """Instantiate the appropriate provider for a target environment config."""
    if env.provider == "local_sqlserver":
        return LocalSqlServerProvider(env)
    if env.provider == "aws_rds":
        return AwsRdsProvider(env)
    raise ValueError(f"Proveedor no soportado: {env.provider}")
