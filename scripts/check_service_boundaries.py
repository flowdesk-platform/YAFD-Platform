"""Check ordinary Python imports, local wheel hashes and build contexts without starting apps."""

import ast
import hashlib
import tomllib
import zipfile
from pathlib import Path

SERVICES = Path(__file__).resolve().parents[2] / "services"
PACKAGES = {
    "tickets": "yafd_tickets",
    "chat": "yafd_chat",
    "auth": "yafd_auth",
    "notifications": "backend",
    "gateway": "backend",
}


def imports(file: Path):
    for node in ast.walk(ast.parse(file.read_text(), filename=str(file))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        if isinstance(node, ast.ImportFrom) and not node.level and node.module:
            yield node.module


def check() -> None:
    hashes = set()
    for service, own in PACKAGES.items():
        root = SERVICES / service
        forbidden = {"services", "flowdesk", "packages", *PACKAGES.values()} - {own}
        files = [
            file
            for subdir in ("backend", "src", "tests", "migrations")
            for file in (root / subdir).rglob("*.py")
        ]
        for file in files:
            for name in imports(file):
                if name.split(".")[0] in forbidden:
                    raise ValueError(f"{file}: foreign import {name}")
        config = tomllib.loads((root / "pyproject.toml").read_text())
        source = config["tool"]["uv"]["sources"]["yafd-security"]["path"]
        wheel = (root / source).resolve(strict=True)
        if wheel.parent != root / "vendor" or wheel.suffix != ".whl":
            raise ValueError(f"{service}: expected a service-local wheel")
        actual = hashlib.sha256(wheel.read_bytes()).hexdigest()
        manifest = (root / "vendor/SHA256SUMS").read_text().split()
        if manifest != [actual, wheel.name]:
            raise ValueError(f"{service}: wheel digest mismatch")
        lock = tomllib.loads((root / "uv.lock").read_text())
        locked = next(p for p in lock["package"] if p["name"] == "yafd-security")
        shared = SERVICES.parent / "packages/yafd_security"
        version = tomllib.loads((shared / "pyproject.toml").read_text())["project"]["version"]
        if (
            locked["version"] != version
            or locked["source"]["path"] != source
            or locked["wheels"][0]["hash"] != "sha256:" + actual
            or f"yafd-security=={version}" not in config["project"]["dependencies"]
        ):
            raise ValueError(f"{service}: stale security dependency")
        with zipfile.ZipFile(wheel) as archive:
            expected = {
                f.relative_to(shared / "src").as_posix(): f.read_bytes()
                for f in (shared / "src/yafd_security").rglob("*")
                if f.is_file() and "__pycache__" not in f.parts
            }
            contents = {n: archive.read(n) for n in archive.namelist() if ".dist-info/" not in n}
            if contents != expected or archive.testzip():
                raise ValueError(f"{service}: wheel content differs from pinned source")
        hashes.add(actual)
        for name in ("Dockerfile", "pyproject.toml", "uv.lock"):
            if "../" in (root / name).read_text():
                raise ValueError(f"{root / name}: check parent path dependency")
        print(f"PASS {service}: {len(files)} Python files, wheel {actual}")
    if len(hashes) != 1:
        raise ValueError("Unexpected divergence in deployed security wheels")


if __name__ == "__main__":
    check()
