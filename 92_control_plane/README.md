# Gigahistoria Public Control Plane

> Status: reference implementation only. The active deployment is the local console in
> `91_scripts`, reached through Tailscale. No Vercel service or cloud database is currently used.

This service is the Internet-facing control plane. It stores users, roles, approvals, signed jobs,
results, and audit events. It never connects to the local Gigahistoria SQLite database or vault.
The local agent initiates every connection and executes only allowlisted operations.

## Security boundary

```text
Public browser -> HTTPS / identity proxy -> control plane -> PostgreSQL
                                                   ^
                                                   | outbound HTTPS + HMAC
                                                   |
                                        local execution agent -> local vault
```

- Browser sessions use HttpOnly, Secure, SameSite=Strict cookies and CSRF tokens.
- Roles are `contributor`, `viewer`, `reviewer`, `operator`, and `admin`.
- `contributor` has no operational API access in this service. Public corpus upload remains a separate
  quarantined workflow until cloud object storage and malware scanning are configured.
- Read-only jobs are immediately available to the agent after role validation.
- Write jobs require cloud administrator approval and explicit local approval.
- `maintenance.execute` also requires a different cloud administrator from the creator.
- Agent requests use HMAC-SHA256, timestamp validation, and persistent nonce replay protection.
- The agent accepts no arbitrary SQL, shell command, URL, or filesystem path.

Built-in passwords are a second authentication layer, not a replacement for MFA. Before exposing the
service to the Internet, place it behind an identity-aware proxy with MFA, such as Cloudflare Access,
Authelia, or an equivalent OIDC gateway. Do not publish port `8780` directly.

## Local development

```powershell
cd D:\Gigahistoria\92_control_plane
py -3 -m pip install -r requirements-dev.txt

$env:CONTROL_PLANE_ENV = "development"
$env:CONTROL_PLANE_DATABASE_URL = "sqlite:///./control_plane.db"
$env:CONTROL_PLANE_PUBLIC_ORIGIN = "http://127.0.0.1:8780"
$env:CONTROL_PLANE_SECURE_COOKIES = "false"
$env:CONTROL_PLANE_BOOTSTRAP_ADMIN_EMAIL = "admin@example.org"
$env:CONTROL_PLANE_BOOTSTRAP_ADMIN_PASSWORD = "replace-with-a-long-password"
$env:GIGAHISTORIA_AGENT_ID = "agent-local-01"
$env:GIGAHISTORIA_AGENT_SECRET = "replace-with-at-least-32-random-characters"

py -3 -m uvicorn control_plane.main:app --host 127.0.0.1 --port 8780
```

Open `http://127.0.0.1:8780`. Development SQLite files are ignored by Git.

## Production deployment

1. Copy `.env.example` to `.env` on the server. Never commit `.env`.
2. Generate independent random values for PostgreSQL, the bootstrap administrator, and the agent.
3. URL-encode the PostgreSQL password inside `CONTROL_PLANE_DATABASE_URL`.
4. Set `CONTROL_PLANE_PUBLIC_ORIGIN` to the final HTTPS origin.
5. Start PostgreSQL and the application with `docker compose up -d --build`.
6. Put Caddy, Nginx, or a managed HTTPS load balancer in front of `127.0.0.1:8780`.
7. Enable an identity-aware proxy with MFA before opening DNS to public users.
8. Log in once, create at least one additional administrator, then remove the two bootstrap administrator
   variables from `.env` and restart the control plane.
9. Back up the PostgreSQL volume and test restoration before allowing write jobs.

The Compose file binds the application to host loopback and does not expose PostgreSQL. The included
`Caddyfile.example` provides only TLS termination; MFA still needs a separate identity layer.

## Local agent

Configure the same agent ID and secret on this machine. HTTP is rejected unless it is explicitly enabled
for local integration tests.

```powershell
cd D:\Gigahistoria\91_scripts
$env:GIGAHISTORIA_CONTROL_PLANE_URL = "https://control.example.org"
$env:GIGAHISTORIA_AGENT_ID = "agent-local-01"
$env:GIGAHISTORIA_AGENT_SECRET = "the-same-random-agent-secret"

py -3 gigahistoria_agent.py pending
py -3 gigahistoria_agent.py approve JOB_xxx
py -3 gigahistoria_agent.py once
py -3 gigahistoria_agent.py run --interval 10
```

`pending` synchronizes cloud-approved jobs into `.gigahistoria/remote_agent_inbox.json`. Read-only jobs
can be executed by `once` or `run` immediately. Write jobs remain blocked until `approve JOB_xxx` is run
on the local machine. `reject JOB_xxx` cancels a job in both locations.

The agent writes an execution receipt before calling local code. If local execution completes but result
upload fails, the next poll uploads the stored result without executing the job again. If the agent process
stops during local execution, the job enters `blocked_uncertain`; resolve it manually after inspection:

```powershell
py -3 gigahistoria_agent.py resolve JOB_xxx --outcome failed `
  --error "Local process stopped before completion could be verified"
py -3 gigahistoria_agent.py once
```

## Job examples

Read the current local scope:

```json
{"operation":"dashboard.snapshot","payload":{"source":"史记","chapter":"项羽本纪"}}
```

Preview and execute traceability generation as two separate jobs:

```json
{"operation":"generation.preview","payload":{"kind":"traceability","source":"史记","chapter":"项羽本纪"}}
{"operation":"generation.execute","payload":{"kind":"traceability","source":"史记","chapter":"项羽本纪"}}
```

Execute a selected review action:

```json
{
  "operation":"review.action.execute",
  "payload":{"plan_id":"RP_xxx","action":"dispatch","batches":"1,3,5-7","reviewer_id":"ou_xxx"}
}
```

The control plane validates the operation and role. The local agent independently validates every payload
field before invoking existing services.

## Tests

```powershell
cd D:\Gigahistoria\92_control_plane
py -3 -m pytest -q

cd D:\Gigahistoria\91_scripts
py -3 -m pytest -q test_remote_agent.py
```
