"""Schedule helper for deferred execution windows (e.g. 22:00)."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)


def parse_target_time(run_at: str) -> datetime:
    """Parse 'HH:MM' (today or tomorrow if passed) or 'YYYY-MM-DD HH:MM'."""
    now = datetime.now().astimezone()
    text = run_at.strip()

    if len(text) == 5 and ":" in text:
        hour, minute = (int(part) for part in text.split(":", 1))
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target = target + timedelta(days=1)
        return target

    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M"):
        try:
            naive = datetime.strptime(text, fmt)
            return naive.replace(tzinfo=now.tzinfo)
        except ValueError:
            continue

    raise ValueError(
        f"Formato inválido para --run-at: '{run_at}'. Use 'HH:MM' o 'YYYY-MM-DD HH:MM'."
    )


def wait_until(run_at: str) -> datetime:
    """Sleep in intervals until the target local timestamp is reached."""
    target = parse_target_time(run_at)
    while True:
        now = datetime.now().astimezone()
        remaining = (target - now).total_seconds()
        if remaining <= 0:
            logger.info("Ventana programada alcanzada (%s). Iniciando ejecución.", target.isoformat())
            return target
        mins = int(remaining // 60)
        secs = int(remaining % 60)
        logger.info(
            "Esperando ventana programada %s (faltan %dm %ds)...",
            target.strftime("%Y-%m-%d %H:%M:%S"),
            mins,
            secs,
        )
        time.sleep(min(60.0, max(1.0, remaining)))
