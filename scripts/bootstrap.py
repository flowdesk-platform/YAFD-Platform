"""Install the exact sibling checkouts without changing existing Git worktrees."""

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def git(folder, *args):
    return subprocess.check_output(["git", *args], cwd=folder, text=True).strip()


def install(local=None, *, workspace=False, backend_only=False):
    versions = json.loads((ROOT / "services.lock.json").read_text())
    paths = {
        "security": Path("packages/yafd_security"),
        "frontend": Path("frontend"),
    }
    for name in ("auth", "tickets", "chat", "notifications", "gateway", "security", "frontend"):
        if backend_only and name == "frontend":
            continue
        item = versions[name]
        revision = item["commit"]
        if not re.fullmatch("[0-9a-f]{40}", revision):
            raise ValueError(f"Invalid revision for {name}")
        relative = paths.get(name, Path("services") / name)
        dest = ROOT.parent / relative
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            source = str(local.resolve() / relative) if local else item["repository"]
            with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
                checkout = Path(temp) / name
                git(ROOT, "clone", "--no-checkout", "--no-hardlinks", "--", source, str(checkout))
                git(checkout, "checkout", "--detach", revision)
                checkout.rename(dest)
        if dest.is_symlink() or not (dest / ".git").exists():
            sys.exit(f"Expected a Git checkout at {dest}")
        current = git(dest, "rev-parse", "HEAD")
        if current != revision or git(dest, "status", "--porcelain"):
            if workspace:
                print(f"{name}: building local sources at {dest} ({current[:10]})", flush=True)
                continue
            sys.exit(
                f"Unexpected checkout at {dest}. Preserve your work and use a fresh workspace."
            )
        print(name, revision)
    subprocess.run([sys.executable, ROOT / "scripts/check_service_boundaries.py"], check=True)
    if workspace:
        return
    for service in ("auth", "gateway"):
        subprocess.run(
            ["uv", "sync", "--python", "3.13", "--frozen"],
            cwd=ROOT.parent / "services" / service,
            check=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--local", type=Path, help="Clone the pinned commits from this local workspace"
    )
    parser.add_argument("--workspace", action="store_true", help="Use existing local sources")
    parser.add_argument("--backend-only", action="store_true", help="Skip the private client")
    args = parser.parse_args()
    install(args.local, workspace=args.workspace, backend_only=args.backend_only)
