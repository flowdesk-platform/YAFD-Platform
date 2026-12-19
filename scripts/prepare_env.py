"""Create a new private environment for a disposable compose.yaml stack."""

import argparse
import os
import secrets
from pathlib import Path

from yafd_auth.infrastructure.cli import generate_keys


def prepare(directory: Path, port: int) -> None:
    if not 1024 <= port <= 65535:
        raise ValueError("Choose an unprivileged TCP port")
    directory = directory.resolve()
    if any(char in str(directory) for char in "\r\n#$'\" "):
        raise ValueError("Choose a simple absolute path without whitespace or interpolation")
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    keys = directory / "keys"
    generate_keys(keys, "qa-1")
    env = {
        "AUTH_KEYS_DIR": str(keys),
        "AUTH_ACTIVE_KID": "qa-1",
        "GATEWAY_PORT": str(port),
        "RABBITMQ_USER": "qa",
    }
    if (Path(__file__).resolve().parents[2] / "frontend" / "Dockerfile").is_file():
        env["COMPOSE_PROFILES"] = "frontend"
    for key in (
        "AUTH_DB_PASSWORD",
        "TICKETS_DB_PASSWORD",
        "CHAT_DB_PASSWORD",
        "NOTIFICATIONS_DB_PASSWORD",
        "RABBITMQ_PASSWORD",
        "CHAT_SERVICE_SECRET",
    ):
        env[key] = secrets.token_hex(32)
    fd = os.open(directory / "test.env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        for key, value in env.items():
            handle.write(f"{key}={value}\n")
    print(directory / "test.env")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--port", type=int, default=18947)
    args = parser.parse_args()
    prepare(args.directory, args.port)
