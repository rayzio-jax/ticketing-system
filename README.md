# Tickzy

> An event ticketing backend that stays correct when everyone clicks "buy" at the same time.

Tickzy is a REST API for selling event tickets, built with **FastAPI**, **PostgreSQL**, **async SQLAlchemy 2.0** and **Alembic**. Admins publish events with ticket tiers. Customers reserve tickets, pay through **Xendit**, and never end up with a ticket that was already sold to someone else.

**Live API docs:** https://&lt;your-domain&gt;/docs

---

## Highlights

- **No overselling.** Concurrent bookings are serialized with row locks and verified by a concurrency test where many users compete for a limited quota.
- **Idempotent bookings.** A retried or double-clicked request returns the original booking instead of creating a second one.
- **Reservations that expire.** Unpaid bookings are released by a background job and the stock goes back.
- **Safe state changes.** Cancel, expiry, and payment cannot fight over the same booking: guarded updates make sure only one of them wins and stock is returned exactly once.
- **Rules enforced by the database**, with constraints and unique indexes, not only by application code.
- **Payments with Xendit**, using a verified and idempotent webhook.
- JWT authentication with roles, cursor pagination, and one consistent error format.

## Tech Stack

| Layer      | Choice                                          |
| ---------- | ----------------------------------------------- |
| Framework  | FastAPI                                         |
| Database   | PostgreSQL                                      |
| ORM        | SQLAlchemy 2.0 (async, `asyncpg`)               |
| Migrations | Alembic                                         |
| Config     | Pydantic Settings                               |
| Auth       | JWT (access + refresh), Argon2 password hashing |
| Payments   | Xendit Payments API                             |
| Scheduling | APScheduler                                     |
| Testing    | Pytest, pytest-asyncio, httpx                   |
| Tooling    | uv, Ruff, Docker Compose                        |

## Architecture

Layered, with one responsibility per folder:

```
app/
├── main.py          # app creation, lifespan (scheduler, engine)
├── api/             # HTTP layer: routers and dependencies
├── core/            # config, security, exceptions, pagination
├── db/              # engine and session
├── models/          # SQLAlchemy models (tables)
├── schemas/         # Pydantic request/response models
├── services/        # business logic, locking, transactions
└── tasks/           # background jobs (booking expiry)
alembic/             # database migrations
tests/               # pytest suite
```

| Layer       | Responsibility                               | Must not                              |
| ----------- | -------------------------------------------- | ------------------------------------- |
| `api/`      | Parse request, call service, return response | Contain business logic or raw queries |
| `services/` | Business rules, locking, transactions        | Know about HTTP                       |
| `models/`   | Table definitions                            | Contain business logic                |
| `schemas/`  | Shape of data in and out                     | Touch the database                    |

The Xendit client sits behind a small adapter, so the payment service never talks to the provider directly and tests can replace it.

### Booking lifecycle

```
pending ── payment succeeded ───────▶ paid
   ├────── hold time elapsed ───────▶ expired     (tickets released)
   └────── cancelled by owner/admin ▶ cancelled   (tickets released)
```

### Event lifecycle

| From        | Allowed next status           |
| ----------- | ----------------------------- |
| `draft`     | `published`, `cancelled`      |
| `published` | `ended`, `cancelled`          |
| `ended`     | none (final, event is locked) |
| `cancelled` | none (final, event is locked) |

Only `published` events are visible to the public. `draft` events (and any other status) are visible to admins only.

## Database Design

![ERD](docs/erd.png)

Core tables: `users`, `events`, `ticket_tiers`, `bookings`, `payments`.

Key design decisions:

- **UUIDs for public and sensitive IDs** (`users`, `events`, `bookings`, `payments`) to prevent enumeration. Integer IDs for internal tables such as ticket tiers.
- **`CHECK (sold >= 0 AND sold <= quota)` on ticket tiers** is the last line of defense against overselling.
- **`UNIQUE (user_id, idem_key)` on bookings** makes idempotency a database guarantee, scoped per user.
- **One `pending` booking per user per tier**, enforced by a partial unique index.
- **Unique tier name per event** and **unique event identity** (name, venue, start time) to stop accidental duplicates.
- **`timestamptz` everywhere**, stored in UTC.
- **Money stored as integers** in the smallest currency unit. Never floats.
- **Naming convention on constraints** so Alembic migrations stay predictable.

## How It Stays Correct Under Load

### Preventing overselling

A naive booking reads the remaining stock, checks it, then writes `sold += qty`. Two requests can read the same value at the same time, and one update overwrites the other (a lost update), so more tickets are booked than exist.

Tickzy serializes bookings per ticket tier:

- The booking transaction locks the tier row (`SELECT ... FOR UPDATE`) before checking and updating stock.
- A row lock is used instead of a single atomic `UPDATE` because a booking has to check several things before it writes (event state, per-user limit, existing pending booking), and the lock keeps all of them consistent.
- `CHECK (sold <= quota)` stays in the database as a safety net.

**Lock order.** Every code path that takes more than one lock follows the same order, so two transactions can never wait on each other in a cycle:

```
Tier → Booking → Event → User        (create booking)
Tier → Booking                       (cancel booking, expiry job)
Booking → Payment                    (payment, webhook)
```

### Idempotent bookings

`POST /bookings` requires an `Idempotency-Key` header generated by the client.

- Same key and same body: the original booking is returned, and stock is not reserved twice.
- Same key but a different body: `409 Conflict`.
- Two identical requests at the same instant are resolved by the unique constraint: the loser re-reads the winner's booking.

### Reservations, expiry, and guarded transitions

A pending booking holds its tickets until `expires_at`. Every status change is a guarded update (`UPDATE ... WHERE status = 'pending'`), and stock is released only by the transaction that actually performed the transition. That keeps cancel, expiry, and payment from releasing stock twice or overwriting each other.

A background job runs periodically, expires overdue pending bookings, and returns their tickets in the same transaction.

### Abuse limits

- A user can hold at most **10 tickets per event** (configurable). The check is serialized per user, so parallel requests cannot slip past it.
- A user can have only **one pending booking per tier**.
- `qty` per request is capped by validation.

### Payments

1. `POST /bookings/{booking_id}/pay` creates a pending payment for a pending, unexpired booking and requests a payment from Xendit. The amount always comes from the booking, never from the client.
2. The customer completes the payment with Xendit.
3. Xendit calls `POST /webhooks/xendit`. The callback token is verified in constant time, the amount is matched against the stored payment, and updates are idempotent, so duplicate or out-of-order callbacks are safe.
4. A successful payment moves the booking to `paid`. A payment that arrives after the booking expired or was cancelled does not revive it and is flagged for a manual refund.

### Concurrency tests

`tests/test_booking_concurrency.py` fires many bookings at the same time at a tier with a small quota, both through the service layer and through the HTTP API. It compares the total quantity actually booked with the quota (the `sold` counter alone can look right even when bookings overflow) and expects only `201` and `409` responses.

```bash
uv run pytest tests/test_booking_concurrency.py -v
```

<!--
Optional evidence: paste the failing output of the naive implementation
("OVERSOLD: N tickets booked for a quota of 10") and the passing run here.
-->

## API Overview

Base URL: `http://localhost:8000/api/v1` (the health check lives at `/health`, outside the versioned prefix). Interactive documentation: `http://localhost:8000/docs`.

| Method | Endpoint                             | Description                                        | Auth                            |
| ------ | ------------------------------------ | -------------------------------------------------- | ------------------------------- |
| GET    | `/health`                            | Service and database health check                  | Public                          |
| POST   | `/auth/register`                     | Register a new customer account                    | Public                          |
| POST   | `/auth/login`                        | Exchange credentials for tokens                    | Public                          |
| POST   | `/auth/refresh`                      | Exchange a refresh token for a new access token    | Public (refresh token in body)  |
| GET    | `/auth/me`                           | Get the current user                               | Bearer                          |
| POST   | `/events`                            | Create an event (always starts as `draft`)         | Admin                           |
| GET    | `/events`                            | List published events, cursor-paginated            | Public                          |
| GET    | `/events/{event_id}`                 | Get one event with its tiers                       | Public (admins can see `draft`) |
| PATCH  | `/events/{event_id}`                 | Partially update an event                          | Admin                           |
| POST   | `/events/{event_id}/tiers`           | Create a ticket tier                               | Admin                           |
| GET    | `/events/{event_id}/tiers/{tier_id}` | Get one ticket tier                                | Public (admins can see `draft`) |
| PATCH  | `/events/{event_id}/tiers/{tier_id}` | Partially update a ticket tier                     | Admin                           |
| POST   | `/bookings`                          | Reserve tickets (starts as `pending`)              | Bearer                          |
| GET    | `/bookings/me`                       | List the current user's bookings, cursor-paginated | Bearer                          |
| PATCH  | `/bookings/{booking_id}/cancel`      | Cancel a pending booking and release its tickets   | Owner / Admin                   |
| POST   | `/bookings/{booking_id}/pay`         | Start a payment for a pending booking              | Owner                           |
| POST   | `/webhooks/xendit`                   | Payment callback from Xendit                       | Callback token                  |

## Conventions

### Authentication

Protected endpoints expect an access token in the `Authorization` header:

```
Authorization: Bearer <access_token>
```

- **Access token:** short-lived, sent on every protected request.
- **Refresh token:** long-lived, only used on `POST /auth/refresh`. It is rejected on every other endpoint.
- In Swagger, log in first, click **Authorize**, and paste the `access_token` (without the `Bearer` prefix).

Token lifetimes are configurable through environment variables.

### Roles

| Role       | How it is assigned                                          |
| ---------- | ----------------------------------------------------------- |
| `customer` | Default for every registration                              |
| `admin`    | Set directly in the database (registration never grants it) |

### Date and time

All timestamps use ISO 8601 and must include a timezone offset, for example `2026-12-31T19:00:00+07:00` or `2026-12-31T12:00:00Z`. Values without a timezone are rejected. Times are stored and returned in UTC.

### Pagination

List endpoints use **cursor pagination**. Each response contains `items` and a `next_cursor`. Pass `next_cursor` back as `cursor` to get the next page; `null` means there are no more pages.

```bash
curl "http://localhost:8000/api/v1/events?limit=10"
curl "http://localhost:8000/api/v1/events?limit=10&cursor=<next_cursor>"
```

- `limit` is 1 to 100 (default 20) and `order` is `asc` or `desc`.
- Treat the cursor as an opaque string, and keep the same `order` (and filters) across pages.
- Results stay stable when rows are added or removed between requests, but you cannot jump to an arbitrary page number.

### Idempotency

Creating a booking requires an `Idempotency-Key` header. Generate one unique value (for example a UUID) per booking attempt and reuse it when retrying the same request.

```bash
curl -X POST http://localhost:8000/api/v1/bookings \
  -H "Authorization: Bearer <access_token>" \
  -H "Idempotency-Key: 6f1c3a52-9d7e-4b8a-8c21-0a4e5d7b9f10" \
  -H "Content-Type: application/json" \
  -d '{"tier_id": 1, "qty": 2}'
```

### Error format

Every error uses the same shape:

```json
{
  "error": {
    "code": "conflict",
    "message": "Event already exists"
  }
}
```

Validation errors (`422`) can also carry per-field details:

```json
{
  "error": {
    "code": "validation_error",
    "message": "Request validation failed",
    "details": {
      "name": "String should have at least 3 characters",
      "start_at": "Field required"
    }
  }
}
```

| HTTP status | `code`                                 | Meaning                                                                       |
| ----------- | -------------------------------------- | ----------------------------------------------------------------------------- |
| 401         | `unauthorized` / `invalid_credentials` | Missing, invalid, or expired token; wrong email or password                   |
| 403         | `forbidden`                            | Authenticated, but not allowed                                                |
| 404         | `not_found`                            | Resource does not exist, or is not visible to the caller                      |
| 409         | `conflict`                             | Conflicts with the current state (duplicate, not enough tickets, locked, ...) |
| 422         | `validation_error`                     | Invalid input                                                                 |

## Getting Started

### Prerequisites

- Python 3.13+
- [uv](https://docs.astral.sh/uv/)
- Docker and Docker Compose

### Setup

```bash
# 1. Clone
git clone https://github.com/<your-username>/tickzy.git
cd tickzy

# 2. Environment variables
cp .env.example .env

# 3. Install dependencies
uv sync

# 4. Start PostgreSQL
docker compose up -d db

# 5. Create the tables
uv run alembic upgrade head

# 6. Run the app
uv run uvicorn app.main:app --reload
```

On Windows PowerShell, use `copy .env.example .env` instead of `cp`.

The API is now at `http://localhost:8000`, and the interactive docs are at `http://localhost:8000/docs`.

```bash
curl http://localhost:8000/health
# {"status":"ok","db":"connected"}
```

### Environment variables

| Variable                          | Description                                                      | Example                                                    |
| --------------------------------- | ---------------------------------------------------------------- | ---------------------------------------------------------- |
| `APP_NAME`                        | Application title                                                | `Tickzy`                                                   |
| `DATABASE_URL`                    | Async Postgres URL                                               | `postgresql+asyncpg://USER:PASSWORD@HOST:PORT/DATABASE`    |
| `TEST_DATABASE_URL`               | Database used by the test suite (its name must end with `_test`) | `postgresql+asyncpg://USER:PASSWORD@HOST:PORT/tickzy_test` |
| `JWT_SECRET`                      | Secret used to sign tokens                                       | a long random string                                       |
| `JWT_ALGORITHM`                   | Signing algorithm                                                | `HS256`                                                    |
| `ACCESS_TOKEN_EXPIRATION_MINUTES` | Access token lifetime                                            | `30`                                                       |
| `REFRESH_TOKEN_EXPIRATION_DAYS`   | Refresh token lifetime                                           | `7`                                                        |
| `BOOKING_EXPIRE_MINUTES`          | How long a pending booking holds its tickets                     | `15`                                                       |
| `MAX_BOOKING_PER_USER`            | Maximum tickets one user can hold per event                      | `10`                                                       |
| `XENDIT_SECRET_KEY`               | Xendit API secret key (use a test key outside production)        | `xnd_development_...`                                      |
| `XENDIT_CALLBACK_TOKEN`           | Verification token for Xendit webhooks                           | from the Xendit dashboard                                  |

Generate a secret with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. See `.env.example` for the full list.

### Create an admin

Registration always creates a `customer`. Promote a user directly in the database:

```bash
docker compose exec db psql -U ticketing -d ticketing \
  -c "UPDATE users SET role = 'admin' WHERE email = 'you@example.com';"
```

### Try payments locally

1. Create a Xendit test account and put the test secret key and callback token in `.env`.
2. Set the webhook URL in the Xendit dashboard to your public URL plus `/api/v1/webhooks/xendit`. Locally, expose the app with a tunnel such as ngrok or cloudflared.
3. Create a booking, call `POST /bookings/{booking_id}/pay`, and complete the payment in test mode.

## Testing

The tests run against a separate database and never touch your development data. Create it once:

```bash
docker compose exec db psql -U ticketing -c "CREATE DATABASE tickzy_test;"
```

Then set `TEST_DATABASE_URL` in `.env` and run:

```bash
uv run pytest                 # whole suite
uv run pytest --cov=app       # with coverage
```

- Regular tests run inside a transaction that is rolled back after every test.
- Concurrency tests use real commits and separate connections, and truncate the tables afterwards.
- The test suite does not call the real Xendit API.

## Known Limitations

- Refresh tokens are stateless and cannot be revoked before they expire. Logging out only discards the token on the client.
- The ticket limit is per account, so it does not stop one person from using many accounts.
- Refunds are manual. A payment that arrives after its booking expired or was cancelled is flagged, not refunded automatically.
- There is no rate limiting on login and booking endpoints.
- The expiry job runs inside the app process. With several workers it runs once per worker, which is safe because the job is idempotent, but redundant.
- Registration answers `409` for an email that already exists, which reveals that the email is registered. This is a deliberate UX trade-off.

## Development

```bash
# Lint and format
uv run ruff check --fix .
uv run ruff format .
```

## License

[MIT](./LICENSE)
