# Modal deployment

On-demand deployment of the navigation engine on [Modal](https://modal.com), as an
alternative to the always-on `src/api` Node HTTP server (which still works unchanged for
local dev -- `npm run start:api` -- or any other always-on deployment).

See `docs/architecture.md`'s "Modal deployment" section for the full design, what is and
isn't migrated (the opt-in Persistent Cross-Run Journey Memory feature's Redis
dependency is **not** touched by this), cost model, and known risks. This file is only
the how-to-run-it quick reference.

## One-time setup

1. `pip install modal` and `modal setup` (authenticates the Modal CLI to your account).
2. Create the secret this app reads at runtime:
   ```
   modal secret create navigation-engine-secrets \
     NAVIGATION_ENGINE_API_TOKEN=<a long random token> \
     ANTHROPIC_API_KEY=<only if REASONING_PROVIDER=claude> \
     REASONING_PROVIDER=mock \
     MAX_CONCURRENT_TASKS=1
   ```
   Add any other `src/api` environment variable from the README's "Required environment
   variables" table the same way (e.g. `TASK_RECORD_TTL_SECONDS`, `RUN_STALE_THRESHOLD_MS`,
   `JOURNEY_MEMORY_ENABLED` + `REDIS_URL` if that opt-in feature is wanted -- see the
   caveat in `docs/architecture.md`).
3. Set a workspace spend limit at <https://modal.com/settings/usage> (Phase 4 cost
   control -- see `docs/architecture.md`) before deploying anything. This is a hard cap:
   Modal stops new workloads that would exceed it.

## Deploy (only after explicit approval -- do not run this unattended)

```
modal deploy deploy/modal/modal_app.py
```

This prints the deployed web endpoint's URL (`https://<workspace>--navigation-engine-fastapi-app.modal.run`).
That URL, plus the bearer token from the secret above, is everything n8n needs to call
`POST /v1/tasks` and `GET /v1/tasks/:runId` exactly as it already does against the Node
server -- see docs/architecture.md "Required n8n changes".

## Local check before deploying

```
modal serve deploy/modal/modal_app.py
```

Runs the same app against a temporary, non-persistent URL for manual `curl` testing,
without creating or changing the deployed version. Still incurs Modal compute charges
for however long it runs, so is itself a "paid cloud" step -- get explicit approval
before running it, same as a real deploy.
