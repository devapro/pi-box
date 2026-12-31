"""Entry point: python -m pibox_voice {run,say,ask,test-audio,test-leds,doctor}. Texts for the user are in Russian."""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from . import app, cli, doctor
from .config import ConfigError, load
from .errors import VoiceError


def main() -> int:
    parser = argparse.ArgumentParser(prog="pibox")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run")
    commands.add_parser("say").add_argument("text")
    commands.add_parser("ask").add_argument("text")
    commands.add_parser("test-audio")
    commands.add_parser("test-leds")
    commands.add_parser("doctor").add_argument("--no-audio", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.command == "run" else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    try:
        config = load()
        config.check()
        match args.command:
            case "run":
                return asyncio.run(app.run(config))
            case "say":
                return asyncio.run(cli.say(config, args.text))
            case "ask":
                return asyncio.run(cli.ask(config, args.text))
            case "test-audio":
                return asyncio.run(cli.test_audio(config))
            case "test-leds":
                return asyncio.run(cli.test_leds(config))
            case "doctor":
                return asyncio.run(doctor.doctor(config, not args.no_audio))
    except (ConfigError, VoiceError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 2


if __name__ == "__main__":
    sys.exit(main())
