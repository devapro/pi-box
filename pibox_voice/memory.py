"""What was changed by voice and must survive a restart: the volume and the Bluetooth speaker."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)


class Memory:
    def __init__(self, path: Path) -> None:
        self._path = path
        try:
            values = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            values = {}
        except (OSError, ValueError) as exc:
            log.warning("%s is ignored: %s", path, exc)
            values = {}
        self._values: dict = values if isinstance(values, dict) else {}

    def get(self, name: str, default=None):
        """A value set by voice wins until `default`, the value from .env, is edited."""
        saved = self._values.get(name)
        return saved[0] if isinstance(saved, list) and len(saved) == 2 and saved[1] == default else default

    def set(self, name: str, value, default=None) -> None:
        self._values[name] = [value, default]
        temp = self._path.with_suffix(".tmp")
        try:
            temp.write_text(json.dumps(self._values), encoding="utf-8")
            os.replace(temp, self._path)
        except OSError as exc:  # it still works until the restart
            log.warning("cannot save %s: %s", name, exc)
