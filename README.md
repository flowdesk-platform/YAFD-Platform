# YetAnotherFlowDesk

A help desk with a React client and five FastAPI services. A customer opens a request, receives an in-app notification and discusses the issue with support in real time. Support staff claim tickets from their line and escalate them with a reason. Administrators manage assignments, support lines and archiving. The status history records who made each change.

This repository runs five independent FastAPI applications and their workers together. It contains the integration environment, pinned Git revisions and an end-to-end test. The services each have their own repository, dependency lock, Docker build and CI.

[Quick start](#quick-start) · [Architecture](#architecture) · [Walkthrough](#walkthrough) · [Tests](#tests) · [Limitations](#limitations)

## Quick start

From the Platform checkout, start the entire stack with one command.

```sh
./flowdesk up
```

Open [FlowDesk](http://localhost:3000). The launcher waits for the UI and the [gateway](http://127.0.0.1:18947/ready) to respond, including requests through the nginx proxy.

For a new installation, use a fresh parent directory without spaces and run the following line. You need Git with read access to both private repositories, uv, a POSIX shell and a running Docker daemon with Compose v2 and BuildKit. Allow outbound downloads for GitHub, Python, npm and container images.

```sh
git clone https://github.com/flowdesk-platform/YAFD-Platform.git platform && ./platform/flowdesk up
```

The launcher clones missing [pinned revisions](services.lock.json) beside this directory into `services/`, `packages/yafd_security/` and `frontend/`. Existing Git checkouts use their local code, including uncommitted changes. The launcher reports differences from the pinned versions and checks the shared library against the service wheels. Use a fresh workspace for an exact release.

On the first run, the launcher creates credentials and signing keys in `.demo/`. Keep this directory private and reuse it with the same Docker volumes. Compose builds the images, applies migrations and starts the services. Run `./flowdesk up` again after code changes. From inside Platform:

```sh
./flowdesk ps
./flowdesk logs -f gateway
./flowdesk stop
```

The default Compose project is `flowdesk`. For an existing installation set `COMPOSE_PROJECT_NAME` to the original project name for every command. To use different ports, export `FRONTEND_PORT` and `GATEWAY_PORT` before starting. The launcher derives the allowed localhost origin from the frontend port. The [environment template](.env.example) lists inputs for separate deployments.

Before upgrading existing databases, back up Auth and Tickets and stop old workers and APIs. Use the same project and volumes throughout the upgrade. The four migration jobs should exit successfully in `./flowdesk ps -a`.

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
| [frontend](https://github.com/flowdesk-platform/YAFD-Frontend) | React client for customers, support staff and administrators |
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
2. Run `docker compose -p flowdesk --env-file .demo/test.env exec -T auth uv run --no-sync python -m yafd_auth.infrastructure.cli update-user "$OPERATOR_UUID" --role admin` after setting that shell variable. Log in both users with `POST /auth/login` using email and password. Send `Authorization: Bearer <access_token>` on protected calls.
3. As admin, create a category with `POST /ticket-categories` and `{"name":"Access"}`. As customer, send the following to `POST /tickets` using the category ID from the previous call.

```json
{"title":"Sign-in problem","description":"Unable to open the dashboard","priority":"medium","ticket_category_id":1}
```

4. Poll `GET /notifications/` as the customer. As admin, send `{"status":"in_progress"}` to `PATCH /tickets/{id}/status`. Read `GET /tickets/{id}/status-history`.
5. Connect both accounts to `ws://127.0.0.1:18947/tickets/{id}/ws` using a client that supports the Authorization header. Send `{"content":"I can help."}`. Check both clients receive the same message ID and read `GET /tickets/{id}/messages?skip=0&limit=30`.
6. A different customer should receive 404 for this ticket. An admin can archive it with `DELETE /tickets/{id}`. Authorized users can still read the history.

## Tests

Each linked component documents its own pytest and migration setup. Use disposable databases. Auth tests recreate tables. The service workflows run Ruff, mypy, pre-commit, branch coverage and independent builds. The integration workflow checks all five services. To include the private client in Platform CI, configure the Actions secret `FRONTEND_READ_TOKEN` with read access to the contents of YAFD-Frontend. Without the secret the job explicitly reports backend-only coverage. The frontend repository runs its own lint, tests and build.

Run the following from a fresh Platform checkout with Python 3.13. The strict bootstrap rejects mismatched or modified checkouts and installs the Auth and Gateway tools. Use a fresh project name and free ports. **This test writes data, changes user roles and stops and restarts dependencies.** Never point it at a shared installation.

```sh
python3 scripts/bootstrap.py
export FRONTEND_PORT=3001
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
