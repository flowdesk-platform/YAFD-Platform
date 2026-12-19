"""Exercise an isolated Compose deployment. Requires a dedicated test env and signing key."""

import argparse
import asyncio
import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect
from yafd_security.jwt import decode

ROOT = Path(__file__).resolve().parents[1]


def wait(check, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if result := check():
                return result
        except (httpx.TransportError, subprocess.CalledProcessError):
            pass
        time.sleep(0.5)
    raise TimeoutError(f"Condition not reached: {check}")


class Compose:
    def __init__(self, project, env):
        if not re.fullmatch(r"yafd-qa-[a-z0-9-]{5,40}", project):
            raise ValueError("Use a unique yafd-qa-* test project")
        self.cmd = [
            "docker",
            "compose",
            "-p",
            project,
            "--env-file",
            str(env.resolve()),
            "-f",
            str(ROOT / "compose.yaml"),
        ]
        settings = dict(
            line.split("=", 1)
            for line in env.read_text().splitlines()
            if "=" in line and not line.startswith("#")
        )
        if settings.get("AUTH_ACTIVE_KID") != "qa-1":
            raise ValueError("Use the disposable qa-1 key")
        self.key = (Path(settings["AUTH_KEYS_DIR"]) / "qa-1.pem").read_bytes()
        self.issuer = settings.get("AUTH_ISSUER", "http://localhost:8002")
        self.accounts = env.resolve().parent / (project + ".accounts")
        self.address = "127.0.0.1:" + settings["GATEWAY_PORT"]
        if self.address != self.invoke("port", "gateway", "8000").strip():
            raise ValueError("Wrong QA project or gateway port")

    def invoke(self, *args):
        async def execute():
            proc = await asyncio.create_subprocess_exec(
                *self.cmd, *args, stdout=asyncio.subprocess.PIPE
            )
            try:
                stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=100)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                raise
            if proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode, args)
            return stdout.decode()

        return asyncio.run(execute())

    def cli(self, uid, *args):
        self.invoke(
            "exec",
            "-T",
            "auth",
            "uv",
            "run",
            "--no-sync",
            "python",
            "-m",
            "yafd_auth.infrastructure.cli",
            "update-user",
            uid,
            *args,
        )

    def db(self, service, sql):
        return self.invoke(
            "exec",
            "-T",
            service + "-postgres",
            "psql",
            "-At",
            "-U",
            service,
            "-d",
            service,
            "-c",
            sql,
        ).strip()

    def control(self, action, *services):
        self.invoke(action, *services)

    def redeliver(self, ticket):
        self.invoke("exec", "-T", "tickets-outbox", "python", "-c", REDELIVER, ticket)


REDELIVER = """
import sys,asyncio,os,json,asyncpg
from faststream.rabbit import RabbitBroker, RabbitQueue, Channel
from pamqp.commands import Basic
async def run():
    db=await asyncpg.connect(os.environ['TICKETS_DATABASE_URL'].replace('+asyncpg',''))
    body=await db.fetchval(
        "SELECT payload FROM outbox_events WHERE payload->>'ticket_id'=$1",sys.argv[1])
    await db.close()
    data=json.loads(body)
    async with RabbitBroker(os.environ['TICKETS_RABBITMQ_URL'],default_channel=Channel(
            publisher_confirms=True,on_return_raises=True)) as broker:
        ack=await broker.publish(data,queue=RabbitQueue('notifications.create',durable=True),
              persist=True,mandatory=True,message_id=data['event_id'],timeout=10)
        assert isinstance(ack,Basic.Ack)
asyncio.run(run())
"""


def run(stack, *, legacy=False):
    http = httpx.Client(base_url="http://" + stack.address, timeout=12, trust_env=False)

    def request(method, path, token=None, body=None):
        headers = {"Authorization": "Bearer " + token} if token else {}
        return http.request(method, path, headers=headers, json=body)

    def success(method, path, token=None, body=None, status=200):
        response = request(method, path, token, body)
        assert response.status_code == status, (method, path, response.status_code)
        return response.json() if status != 204 else None

    def ready():
        return http.get("/ready").status_code == 200

    def login(data):
        return success("POST", "/auth/login", body=data)["access_token"]

    def register():
        account = {"email": uuid4().hex + "@example.org", "password": secrets.token_urlsafe(20)}
        info = success(
            "POST", "/auth/register", body={**account, "fname": "Flow", "lname": "Test"}, status=201
        )
        return info["id"], account

    def socket(tid, token):
        return connect(
            "ws://" + stack.address + "/tickets/" + tid + "/ws",
            additional_headers={"Authorization": "Bearer " + token},
            open_timeout=10,
            close_timeout=2,
            origin="http://localhost:3000",
        )

    def blocked(tid, token):
        try:
            with socket(tid, token):
                raise AssertionError("Unexpected WebSocket access")
        except InvalidStatus as e:
            assert e.response.status_code in {401, 403, 404, 409, 503}, e.response.status_code

    def closed(ws, codes):
        try:
            ws.recv(timeout=16)
        except ConnectionClosed as e:
            assert e.rcvd and e.rcvd.code in codes, str(e)
        else:
            raise AssertionError("Unexpected delivery after revocation")

    def notification(tid, token):
        notifications = success("GET", "/notifications/", token)
        found = [
            n for n in notifications if n["ticket_id"] == tid and n["type"] == "ticket_created"
        ]
        assert len(found) <= 1
        return len(found) == 1

    wait(ready)
    if stack.accounts.exists():
        (admin_id, ad), (owner_id, ow), (other_id, other) = json.loads(stack.accounts.read_text())
        stack.cli(owner_id, "--enable", "--role", "user")
        stack.cli(other_id, "--enable", "--role", "user")
        print("RESUME existing disposable accounts")
    else:
        actors = [register() for _ in range(3)]
        (admin_id, ad), (owner_id, ow), (other_id, other) = actors
        fd = os.open(stack.accounts, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(actors, file)
        print("PASS registration of three disposable accounts")
    stack.cli(admin_id, "--role", "admin")
    admin = login(ad)
    owner = login(ow)
    stranger = login(other)
    for token in (admin, owner, stranger):
        wait(lambda token=token: request("GET", "/tickets", token).status_code == 200)
    print("PASS 1 login and identity propagation", flush=True)
    assert success("GET", "/users/" + owner_id, owner)["id"] == owner_id
    assert request("GET", "/users/" + owner_id, stranger).status_code == 403
    lookup = "/users/email/" + ow["email"]
    assert request("GET", lookup, owner).status_code == 403
    assert success("GET", lookup, admin)["id"] == owner_id
    name = uuid4().hex
    assert request("POST", "/ticket-categories", owner, {"name": name}).status_code == 403
    category = success("POST", "/ticket-categories", admin, {"name": name}, 201)
    data = {
        "title": "Access",
        "description": "Example",
        "priority": "medium",
        "ticket_category_id": category["id"],
    }
    if legacy:
        data["status"] = "open"
    hidden = 403 if legacy else 404
    tid = success("POST", "/tickets", owner, data, 201)["id"]
    path = "/tickets/" + tid
    history = path + "/messages"
    assert success("GET", path, owner)["id"] == tid
    assert request("GET", path, stranger).status_code == hidden
    assert request("PATCH", path + "/status", owner, {"status": "closed"}).status_code == 403
    success("PATCH", path + "/status", admin, {"status": "in_progress"})
    assert len(success("GET", path + "/status-history", owner)) == 1
    assert http.get(path, headers={"X-User-Id": owner_id}).status_code == 401
    assert (
        request(
            "POST", "/internal/v1" + path + "/chat-access", owner, {"action": "read"}
        ).status_code
        == 404
    )
    wait(lambda: notification(tid, owner))
    assert not notification(tid, stranger)
    assert category in success("GET", "/ticket-categories", owner)
    print("PASS 2-4 category RBAC, owner boundaries and ticket notification", flush=True)
    with socket(tid, owner) as ws, socket(tid, admin) as second:
        ws.send("invalid")
        assert json.loads(ws.recv(timeout=8))["event"] == "error"
        ws.send(json.dumps({"content": "  hello  ", "author_id": other_id}))
        msg = json.loads(ws.recv(timeout=8))
        assert msg == json.loads(second.recv(timeout=8))
        assert msg["author_id"] == owner_id and msg["content"] == "hello"
    assert success("GET", history + "?limit=1", owner)[0]["id"] == msg["id"]
    assert request("GET", history, stranger).status_code == hidden
    blocked(tid, stranger)
    missing = str(uuid4())
    assert request("GET", "/tickets/" + missing + "/messages", owner).status_code == 404
    blocked(missing, owner)
    print("PASS 5-7 real WebSockets, fan-out, history and denied access", flush=True)

    def short_token(delta, **changes):
        public = serialization.load_pem_private_key(stack.key, password=None).public_key()
        claims = decode(owner, public, stack.issuer, "yafd-chat")
        claims.update(iat=int(time.time()) - 10, exp=int(time.time()) + delta, **changes)
        return jwt.encode(
            claims, stack.key, algorithm="RS256", headers={"kid": "qa-1", "typ": "at+jwt"}
        )

    old_token = short_token(60, aud=["yafd-auth", "yafd-notifications"])
    assert request("GET", path, old_token).status_code == 401
    assert request("GET", "/auth/me", old_token).status_code == 200
    read_only = short_token(60, scope="chat:read")
    assert request("GET", history, read_only).status_code == 200
    blocked(tid, read_only)
    assert request("GET", path, read_only).status_code == 403
    print("PASS audience isolation and scoped chat access", flush=True)
    for token in ("bad-token", short_token(-1), old_token):
        assert request("GET", history, token).status_code == 401
        blocked(tid, token)
    with socket(tid, short_token(4)) as ws:
        closed(ws, {1008})
    with socket(tid, owner) as ws:
        stack.cli(owner_id, "--role", "support")
        closed(ws, {1008})
    assert request("GET", history, owner).status_code == 401
    try:
        stack.control("stop", "tickets-identity-worker")
        stack.cli(owner_id, "--role", "user")
        owner = login(ow)
        assert request("GET", history, owner).status_code == 503
        blocked(tid, owner)
    finally:
        stack.control("start", "tickets-identity-worker")
    wait(lambda: request("GET", history, owner).status_code == 200)
    with socket(tid, owner) as ws:
        stack.cli(owner_id, "--disable")
        closed(ws, {1008})
    assert request("GET", history, owner).status_code == 401
    stack.cli(owner_id, "--enable")
    owner = login(ow)
    wait(lambda: request("GET", history, owner).status_code == 200)
    with socket(tid, owner) as ws:
        success("POST", "/auth/logout-all", owner, status=204)
        closed(ws, {1008})
    owner = login(ow)
    print("PASS 8 invalid, expired, role change, disable and session revocation", flush=True)

    for service in ("tickets", "auth"):
        try:
            with socket(tid, owner) as ws:
                stack.control("stop", service)
                direct = path if service == "tickets" else "/auth/me"
                assert request("GET", direct, owner).status_code == 502
                assert request("GET", history, owner).status_code == 503
                blocked(tid, owner)
                closed(ws, {1013})
        finally:
            stack.control("start", service)
        wait(ready)
    print("PASS 9 denied on Tickets and Auth outage", flush=True)
    try:
        stack.control("stop", "rabbitmq")
        another = success("POST", "/tickets", owner, data, 201)["id"]
        assert (
            int(
                stack.db("tickets", "SELECT count(*) FROM outbox_events WHERE published_at IS NULL")
            )
            >= 1
        )
    finally:
        stack.control("start", "rabbitmq")
    wait(lambda: notification(another, owner), timeout=100)
    stack.redeliver(tid)
    wait(
        lambda: (
            stack.db("tickets", "SELECT count(*) FROM outbox_events WHERE published_at IS NULL")
            == "0"
        )
    )
    time.sleep(2)
    assert notification(tid, owner) and notification(another, owner)
    print("PASS 10 broker restart and repeated confirmed publication", flush=True)
    for service, url in (("chat-postgres", history), ("tickets-postgres", path)):
        try:
            stack.control("stop", service)
            assert not ready()
            assert request("GET", url, owner).status_code == 503
        finally:
            stack.control("start", service)
        wait(ready)
        assert success("GET", history, owner)[0]["id"] == msg["id"]
    print("PASS PostgreSQL outage and recovery for both services", flush=True)
    with socket(tid, owner) as ws:
        stack.control("restart", "chat", "tickets", "tickets-outbox", "tickets-identity-worker")
        closed(ws, {1001, 1012, 1013})
    wait(ready)
    assert success("GET", history, owner)[0]["id"] == msg["id"]
    assert success("GET", path, owner)["status"] == "in_progress"
    with socket(tid, owner) as ws:
        success("DELETE", path, admin, status=204)
        closed(ws, {1008})
    blocked(tid, owner)
    assert len(success("GET", history, owner)) == 1
    print("PASS 11 restart persistence, shutdown with open socket, archive semantics", flush=True)
    if not legacy:
        employee_path = "/users/" + other_id
        profile = success("GET", employee_path, admin)

        def change(**fields):
            nonlocal profile
            profile = success(
                "PATCH", employee_path, admin, {"version": profile["version"], **fields}
            )

        try:
            change(role="support", support_level="L1")
            agent = login(other)
            wait(lambda: request("GET", "/tickets/queue", agent).status_code == 200)
            case = success("POST", "/tickets", owner, data, 201)
            case_path = "/tickets/" + case["id"]
            assert case["support_level"] == "L1" and case["assigned_to_id"] is None
            assert success("POST", case_path + "/take", agent)["status"] == "in_progress"
            for target in ("L2", "L3"):
                moved = success(
                    "POST",
                    case_path + "/escalate",
                    agent,
                    {
                        "reason": "Diagnostics",
                        "support_level": target,
                    },
                )
                assert moved["assigned_to_id"] is None and moved["support_level"] == target
                assert request("GET", case_path, agent).status_code == 404
                change(support_level=target)
                agent = login(other)
                wait(lambda: request("GET", case_path, agent).status_code == 200)
                success("POST", case_path + "/take", agent)
            last_version = profile["version"]
            change(is_active=False)
            stale = request(
                "PATCH",
                employee_path,
                admin,
                {
                    "version": last_version,
                    "is_active": True,
                },
            )
            assert stale.status_code == 409
            wait(lambda: success("GET", case_path, admin)["assigned_to_id"] is None)
            changes = success("GET", case_path + "/assignment-history", admin)
            assert [row["action"] for row in changes] == [
                "created",
                "taken",
                "escalated",
                "taken",
                "escalated",
                "taken",
                "unassigned",
            ]
            assert changes[2]["reason"] == "Diagnostics"
        finally:
            change(role="user", is_active=True)
        print("PASS 12 L1-L3 escalation, identity updates and automatic release", flush=True)
    http.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--legacy", action="store_true", help="Test the pre-L1 pinned release")
    args = parser.parse_args()
    run(Compose(args.project, args.env_file), legacy=args.legacy)
