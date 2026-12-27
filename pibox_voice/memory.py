"""What was changed by voice and must survive a restart: the volume, the Bluetooth speaker, favourite and unwanted stations."""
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

    def set(self, name: str, value, default=None) -> bool:
        """False if it could not be written: then it is lost at the restart."""
        self._values[name] = [value, default]
        temp = self._path.with_suffix(".tmp")
        try:
            with temp.open("w", encoding="utf-8") as output:
                json.dump(self._values, output)
                output.flush()
                os.fsync(output.fileno())  # the owner may simply pull the plug
            os.replace(temp, self._path)
        except OSError as exc:
            log.warning("cannot save %s: %s", name, exc)
            return False
        return True
