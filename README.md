# YetAnotherFlowDesk

A help desk with a React client and five FastAPI services. A customer opens a request, receives an in-app notification and discusses the issue with support in real time. Support staff claim tickets from their line and escalate them with a reason. Administrators manage assignments, support lines and archiving. The status history records who made each change.

This repository runs five independent FastAPI applications and their workers together. It contains the integration environment, pinned Git revisions and an end-to-end test. The services each have their own repository, dependency lock, Docker build and CI.

[Quick start](#quick-start) · [Architecture](#architecture) · [Walkthrough](#walkthrough) · [Tests](#tests) · [Limitations](#limitations)

## Quick start

Use a fresh directory, a POSIX shell, Git, Python 3.13, uv, Docker with BuildKit and Compose v2 with `--wait`. Allow outbound downloads for GitHub, Python packages and images. Start in a shell without application environment overrides. Choose a path without spaces and leave ports 18947 and 3000 free.

```sh
mkdir yafd-demo && cd yafd-demo
git clone https://github.com/flowdesk-platform/YAFD-Platform.git platform
cd platform
python3 scripts/bootstrap.py
../services/auth/.venv/bin/python scripts/prepare_env.py .demo --port 18947
demo() { docker compose -p yafd-demo --env-file .demo/test.env "$@"; }
demo config --quiet
demo up --build -d --wait --wait-timeout 240
curl -fsS http://127.0.0.1:18947/ready
```

Expect `{"status":"ok"}`. The gateway listens on loopback at `http://127.0.0.1:18947`.

Open the UI at `http://localhost:3000`. The bootstrap script checks out the pinned commit from this repository's independent `frontend` branch into `../frontend`. Keep `platform` on `master`. The environment generator enables the Compose `frontend` profile when it finds the sibling Dockerfile.

For an existing environment, use `demo --profile frontend up --build -d --wait` with the original project name and environment file. Set `FRONTEND_PORT` and `FRONTEND_ORIGIN` together if port 3000 is taken.

To upgrade an existing installation, back up Auth and Tickets first. Stop old workers and APIs before applying migrations. Start the new Tickets consumer before Auth publishes its identity snapshots. Use the same Compose project and volumes throughout the upgrade. The four successful one-shot migrations should appear as exited in `demo ps -a`.

The bootstrap script clones the exact [service revisions](services.lock.json) into sibling directories, verifies imports and wheel contents, and installs the Auth and Gateway tools. It stops on a dirty or mismatched checkout. Use a fresh workspace for another release. On subsequent starts reuse the same environment file and project name. Run `demo stop` to preserve your containers and data. Recreate the shell function when opening another terminal.

The generator creates a new private directory with random credentials and disposable signing keys. It refuses to overwrite an existing directory. Keep the environment file and keys private. The [environment template](.env.example) lists inputs for a separately configured deployment.

## Architecture

```mermaid
flowchart TD
  Client[HTTP / WebSocket client] --> Gateway
  Gateway --> Auth
  Gateway --> Tickets
  Gateway --> Chat
  Gateway --> Notifications
  Gateway --> Redis
  Auth --> Redis
  Chat -->|chat-access| Tickets
  Tickets -->|session check| Auth
  Chat --> CDB[(Chat DB)]
  Auth --> ADB[(Auth DB)]
  Tickets --> TDB[(Tickets DB)]
  Notifications --> NDB[(Notifications DB)]
  ADB --> AO[Auth outbox worker]
  AO -->|identity.events| MQ[RabbitMQ]
  TDB --> TO[Ticket outbox worker]
  TO -->|notifications.create| MQ
  MQ --> TI[Tickets identity worker] --> TDB
  MQ --> NI[Notifications identity worker] --> NDB
  MQ --> NW[Notification worker] --> NDB
```

| Checkout | Responsibility |
| --- | --- |
| [platform](https://github.com/flowdesk-platform/YAFD-Platform) | Compose, version manifest, bootstrap and E2E |
| [frontend](https://github.com/flowdesk-platform/YAFD-Platform/tree/frontend) | React client for customers, support staff and administrators |
| [services/auth](https://github.com/flowdesk-platform/YAFD-Auth) | Argon2id passwords, JWT issuance, rotating refresh tokens, revocation and identity events |
| [services/tickets](https://github.com/flowdesk-platform/YAFD-Tickets) | Categories, assignment, status transitions, history, access decisions and outbox |
| [services/chat](https://github.com/flowdesk-platform/YAFD-Chat) | WebSocket rooms, persisted messages and paginated HTTP history |
| [services/notifications](https://github.com/flowdesk-platform/YetAnotherFlowDesk-Notifications) | Idempotent event consumption, recipient inbox and read state |
| [services/gateway](https://github.com/flowdesk-platform/YAFD-Gateway) | HTTP and WS routing, token validation, Redis rate limiting and origin checks |
| [packages/yafd_security](https://github.com/flowdesk-platform/YAFD-Security) | Shared RS256 verification, claim checks and JWKS caching |

Each data-owning application uses PostgreSQL, async SQLAlchemy and Alembic. Chat stores ticket and author UUIDs and asks Tickets for permission. This keeps ticket policy in one service. It also makes new chat operations depend on both Tickets and Auth.

### Why there are two event paths

**Identity.** Auth commits a versioned identity event with a user change. Its publisher sends the event to the RabbitMQ topic `identity.events`. Tickets and Notifications consume separate queues. The workers record processed events and apply increasing versions. Tickets also checks the session with `GET /auth/me`. A missing or lagging Tickets projection returns 503 with a retry hint.

**Delivery.** Creating a ticket commits the ticket and `ticket.created` outbox row together. A separate publisher locks pending rows, publishes to `notifications.create` and marks them sent after broker confirmation. A crash before that mark commits can cause a repeat. Notifications commits the record before acknowledging processing and deduplicates by event ID, recipient and type. This provides at-least-once delivery with an idempotent database effect.

### How access works

Gateway and backends verify issuer, target audience and expiry against Auth keys. Resource permissions are enforced in the owning service. A chat request needs a token valid for Chat, Tickets and Auth. Chat sends the original bearer token, a service secret and an action to `POST /internal/v1/tickets/{id}/chat-access`. The gateway does not expose that endpoint. Chat checks the ticket, user and identity version in the response before using the decision.

## Walkthrough

For an automated walkthrough including failures use the separate QA project below. For manual exploration use an API client against the gateway. The walkthrough uses the L1–L3 API.

1. Register a customer and an operator with `POST /auth/register` using email, password, fname and lname. Copy the operator UUID from the response.
2. Run `demo exec -T auth uv run --no-sync python -m yafd_auth.infrastructure.cli update-user "$OPERATOR_UUID" --role admin` after setting that shell variable. Log in both users with `POST /auth/login` using email and password. Send `Authorization: Bearer <access_token>` on protected calls.
3. As admin, create a category with `POST /ticket-categories` and `{"name":"Access"}`. As customer, send the following to `POST /tickets` using the category ID from the previous call.

```json
{"title":"Sign-in problem","description":"Unable to open the dashboard","priority":"medium","ticket_category_id":1}
```

4. Poll `GET /notifications/` as the customer. As admin, send `{"status":"in_progress"}` to `PATCH /tickets/{id}/status`. Read `GET /tickets/{id}/status-history`.
5. Connect both accounts to `ws://127.0.0.1:18947/tickets/{id}/ws` using a client that supports the Authorization header. Send `{"content":"I can help."}`. Check both clients receive the same message ID and read `GET /tickets/{id}/messages?skip=0&limit=30`.
6. A different customer should receive 404 for this ticket. An admin can archive it with `DELETE /tickets/{id}`. Authorized users can still read the history.

## Tests

Each linked component documents its own pytest and migration setup. Use disposable databases. Auth tests recreate tables. The service workflows run Ruff, mypy, pre-commit, branch coverage and independent builds. The integration workflow exercises the pinned combination.

Run the following from platform after bootstrap. Use a fresh project name and free port. **This test writes data, changes user roles and stops and restarts dependencies.** Never point it at a shared installation.

```sh
python3 scripts/check_service_boundaries.py
project="yafd-qa-$(python3 -c 'import secrets; print(secrets.token_hex(6))')"
qa_dir=".qa/$project"
../services/auth/.venv/bin/python scripts/prepare_env.py "$qa_dir" --port 18948
qa() { docker compose -p "$project" --env-file "$qa_dir/test.env" "$@"; }
qa up --build -d --wait --wait-timeout 240
../services/gateway/.venv/bin/python -u scripts/e2e.py --project "$project" --env-file "$qa_dir/test.env"
qa stop
```

Use `--legacy` with `scripts/e2e.py` only for deployments from before support lines were introduced. The default test additionally exercises L1 → L2 → L3, profile version conflicts and automatic release after deactivation. The test registers three users, exercises role and ownership boundaries, checks delivery and live chat, revokes sessions, interrupts upstreams and PostgreSQL, restarts RabbitMQ and republishes an event. It also verifies that archived conversations become read-only.

## Limitations

- Use **one Chat process and one replica**. Live rooms are process-local. Clients can fetch missed messages from PostgreSQL, in chronological pages of up to 100. There is no automatic replay.
- Live authorization adds network requests per participant. Permission checks and subsequent writes span separate databases. Open sockets are rechecked every five seconds and on delivery.
- Notifications relies on asynchronous identity updates. A revoked access token can remain usable there until expiry. Browser WebSocket login needs a separate design.
- Identity workers have retry queues and dead-letter queues. The ticket notification consumer lacks bounded poison-message handling. HTTP readiness does not measure delivery lag.
- This is a local demonstration. Production operation requires additional transport security, credential rotation, broker permissions, observability and load testing.
