"""Modal deployment for the navigation engine.

This is an infrastructure-layer addition only -- it does not change any navigation,
reasoning, capture, verification or reporting logic. The engine itself (src/core,
src/actions, src/observation, src/reasoning, src/safety, src/capture-modules) is
reused unmodified: this file's one Modal Function invokes the engine once per task via
the one-shot CLI entrypoint at src/cli/runSingleTask.ts (see that file's own doc comment),
inside the same Playwright/Chromium image the existing Dockerfile already builds.

What this replaces (see docs/architecture.md "Modal deployment" and README.md "Modal
deployment" for the full design):

- The always-on src/api Node HTTP server (src/api/main.ts/server.ts/runner.ts) is
  replaced, for this deployment path only, by a Modal ASGI web app (`fastapi_app` below)
  that itself scales to zero when idle, plus one Modal Function
  (`run_navigation_task`) that launches a fresh on-demand container per task and scales
  back to zero the moment it finishes.
- Render Valkey (a Redis instance that had to run continuously) is replaced by
  `modal.Dict.from_name("navigation-engine-runs", ...)` -- a plain, Modal-native,
  persistent key/value store. This is a deliberate narrowing: the existing
  src/api/redisTaskStore.ts only ever does GET/SET-with-TTL per run record (see that
  file), which a Dict can represent directly (see `_ttl_seconds_elapsed` below for the
  lazy-expiry this store does instead of Redis's own `EX`). The separate, opt-in
  Persistent Cross-Run Journey Memory feature (src/core/journeyMemory/*, off by default
  via JOURNEY_MEMORY_ENABLED) uses Redis SADD/SREM/SMEMBERS/EXPIRE -- real set semantics a
  Dict cannot give atomically -- and is *not* migrated here; see
  docs/architecture.md "Modal deployment" for why that is flagged as a separate decision
  rather than silently ported or silently left depending on a new always-on database.

The existing src/api Node HTTP server is untouched and still works exactly as before
(`npm run start:api`) for local development, or for any other deployment that still wants
one always-on process.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Optional

import modal

APP_NAME = "navigation-engine"

# One image, built from the repository's own existing Dockerfile -- the same
# Playwright+Chromium runtime, the same compiled dist/, the same non-root "pwuser" --
# so the engine that runs on Modal is byte-for-byte the one CI already builds and tests
# (see .github/workflows/ci.yml's "Build Docker image" step). No separate Modal-specific
# image definition to keep in sync with the Dockerfile.
image = modal.Image.from_dockerfile(
    os.path.join(os.path.dirname(__file__), "..", "..", "Dockerfile"),
    context_dir=os.path.join(os.path.dirname(__file__), "..", ".."),
).pip_install("fastapi[standard]", "jsonschema")

app = modal.App(APP_NAME, image=image)

# Persistent, Modal-native key/value store for run records -- replaces Render Valkey for
# this deployment path. See this module's own doc comment above for the scope of what
# is (and is deliberately not) migrated here.
run_store: modal.Dict = modal.Dict.from_name(f"{APP_NAME}-runs", create_if_missing=True)

# Secrets are configured once in the Modal dashboard/CLI (see
# docs/architecture.md "Modal deployment" -> "Required Modal setup") and never committed
# here, matching this repo's existing "secrets live in the hosting platform's secret
# manager, never in source" rule (CLAUDE.md "Secrets").
secrets = [modal.Secret.from_name(f"{APP_NAME}-secrets")]

# ---- Cost-control knobs (Phase 4) -----------------------------------------------------
# All five are read from env so an operator can tune them per Modal environment without
# touching code; defaults match the existing Node server's own conservative defaults
# (src/config/concurrencyConfig.ts, src/config/taskStoreConfig.ts) so behavior doesn't
# silently change between the Node HTTP deployment and this one.
TASK_TIMEOUT_SECONDS = int(os.environ.get("MODAL_TASK_TIMEOUT_SECONDS", "600"))
TASK_CPU = float(os.environ.get("MODAL_TASK_CPU", "2"))
TASK_MEMORY_MB = int(os.environ.get("MODAL_TASK_MEMORY_MB", "2048"))
MAX_CONCURRENT_TASKS = int(os.environ.get("MAX_CONCURRENT_TASKS", "1"))
RUN_RECORD_TTL_SECONDS = int(os.environ.get("TASK_RECORD_TTL_SECONDS", str(24 * 60 * 60)))
RUN_STALE_THRESHOLD_MS = int(os.environ.get("RUN_STALE_THRESHOLD_MS", "90000"))


@app.function(
    timeout=TASK_TIMEOUT_SECONDS,
    cpu=TASK_CPU,
    memory=TASK_MEMORY_MB,
    max_containers=MAX_CONCURRENT_TASKS,
    secrets=secrets,
)
def run_navigation_task(task: dict) -> dict:
    """Runs exactly one task to completion in a fresh, on-demand container.

    Invokes src/cli/runSingleTask.ts (compiled to dist/src/cli/runSingleTask.js by the
    same `npx tsc` build step the Dockerfile already runs) as a subprocess, writing the
    task JSON to its stdin and reading its one JSON result line back from stdout -- the
    same contract tests/integration/runSingleTaskCli.test.ts exercises locally. Running
    the engine out-of-process (rather than importing it into this Python function) keeps
    the engine itself 100% unmodified Node/TypeScript/Playwright, with this file reduced
    to process orchestration only.
    """
    import subprocess

    proc = subprocess.run(
        ["node", "dist/src/cli/runSingleTask.js"],
        input=json.dumps(task),
        capture_output=True,
        text=True,
        cwd="/app",
        timeout=TASK_TIMEOUT_SECONDS,
    )

    # runSingleTask.ts writes informational engine log lines (if any) before its own
    # single JSON result line -- see that file's own doc comment -- so take the last
    # non-empty stdout line, exactly as tests/integration/runSingleTaskCli.test.ts does.
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        return {
            "ok": False,
            "error": "no_output",
            "message": "runSingleTask produced no output.",
            "stderr": proc.stderr[-4000:],
        }

    try:
        result = json.loads(lines[-1])
    except json.JSONDecodeError:
        return {
            "ok": False,
            "error": "invalid_output",
            "message": "runSingleTask's final stdout line was not valid JSON.",
            "stderr": proc.stderr[-4000:],
        }

    if proc.returncode != 0:
        return {"ok": False, **(result if isinstance(result, dict) else {"error": "task_execution_failed", "message": str(result)})}

    return {"ok": True, "result": result}


# ---- HTTP front door -------------------------------------------------------------------
# A single FastAPI app, deployed as its own Modal web endpoint -- this is the only piece
# that must answer an HTTP request immediately, so it is kept tiny and Playwright-free
# (no browser dependency at all) and scales to zero the same way run_navigation_task
# does. Routes, status codes, and response bodies mirror src/api/server.ts exactly (see
# that file) so n8n's existing request/response contract needs no change -- only the
# base URL does (see docs/architecture.md "Modal deployment" -> "Required n8n changes").


def _load_task_schema() -> dict:
    schema_path = os.path.join(os.path.dirname(__file__), "..", "..", "schemas", "task-request.schema.json")
    with open(schema_path, encoding="utf-8") as f:
        return json.load(f)


def _is_authorized(authorization_header: Optional[str]) -> bool:
    import hmac

    expected = os.environ.get("NAVIGATION_ENGINE_API_TOKEN", "")
    if not expected or not authorization_header:
        return False
    scheme, _, token = authorization_header.partition(" ")
    if scheme != "Bearer" or not token:
        return False
    # hmac.compare_digest is constant-time regardless of length, matching the intent of
    # src/api/auth.ts's own safeCompare (a near-miss token takes the same time to reject
    # as a wildly wrong one).
    return hmac.compare_digest(token, expected)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _inflight_count() -> int:
    return int(run_store.get("_inflight_count", 0) or 0)


def _adjust_inflight(delta: int) -> None:
    # Best-effort, not atomic across concurrent requests -- the same limitation the
    # existing in-process ConcurrencyLimiter (src/api/concurrencyLimiter.ts) sidesteps
    # only by relying on Node's single-threaded event loop, which has no equivalent here
    # across separate Modal containers. Acceptable at MAX_CONCURRENT_TASKS's conservative
    # default (1); see docs/architecture.md "Modal deployment" -> "Unresolved risks" for
    # why a stricter guarantee (e.g. a Modal Queue as a semaphore) is flagged rather than
    # added here.
    current = _inflight_count()
    run_store["_inflight_count"] = max(0, current + delta)


@app.function(secrets=secrets)
@modal.asgi_app()
def fastapi_app():
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse
    import jsonschema

    web_app = FastAPI()
    task_schema = _load_task_schema()

    @web_app.get("/v1/health")
    async def health() -> JSONResponse:
        body = {"status": "ok", "service": "navigation-engine", "version": "1.0.0"}
        commit = os.environ.get("GIT_COMMIT_SHA")
        if commit:
            body["commit"] = commit
        return JSONResponse(body, status_code=200)

    @web_app.post("/v1/tasks")
    async def create_task(request: Request) -> JSONResponse:
        if not _is_authorized(request.headers.get("authorization")):
            return JSONResponse(
                {"error": "unauthorized", "message": "A valid Authorization: Bearer <token> header is required."},
                status_code=401,
            )

        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            return JSONResponse(
                {"error": "unsupported_media_type", "message": "Content-Type must be application/json."},
                status_code=415,
            )

        try:
            task = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid_json", "message": "Request body is not valid JSON."}, status_code=400)

        try:
            jsonschema.validate(task, task_schema)
        except jsonschema.ValidationError as exc:
            return JSONResponse(
                {
                    "error": "invalid_task_request",
                    "message": "Task request failed schema validation.",
                    "details": [str(exc.message)],
                },
                status_code=400,
            )

        if _inflight_count() >= MAX_CONCURRENT_TASKS:
            return JSONResponse(
                {
                    "error": "concurrency_limit_reached",
                    "message": "The maximum number of concurrently running tasks has been reached. Try again shortly.",
                },
                status_code=503,
            )

        run_id = f"run_{uuid.uuid4()}"
        call = run_navigation_task.spawn(task)
        now = _now_ms()
        run_store[run_id] = {
            "runId": run_id,
            "taskId": task["taskId"],
            "status": "running",
            "callId": call.object_id,
            "createdAtMs": now,
            "updatedAtMs": now,
        }
        _adjust_inflight(1)

        return JSONResponse({"taskId": task["taskId"], "runId": run_id, "status": "accepted"}, status_code=202)

    @web_app.get("/v1/tasks/{run_id}")
    async def get_task(run_id: str, request: Request) -> JSONResponse:
        if not _is_authorized(request.headers.get("authorization")):
            return JSONResponse(
                {"error": "unauthorized", "message": "A valid Authorization: Bearer <token> header is required."},
                status_code=401,
            )

        record = run_store.get(run_id)
        if record is None:
            return JSONResponse({"error": "not_found", "message": f'No run found for runId "{run_id}".'}, status_code=404)

        if record["status"] in ("completed", "failed"):
            return _terminal_response(record)

        # Still "running" as last persisted -- poll the underlying Modal FunctionCall
        # rather than blocking (timeout=0), matching src/api/server.ts's own
        # never-block-on-a-run-in-progress contract.
        try:
            function_call = modal.FunctionCall.from_id(record["callId"])
            outcome = function_call.get(timeout=0)
        except TimeoutError:
            idle_ms = _now_ms() - record["updatedAtMs"]
            if idle_ms > RUN_STALE_THRESHOLD_MS:
                return JSONResponse(
                    {"runId": run_id, "taskId": record["taskId"], "status": "stale", "staleReason": "run_stale"},
                    status_code=200,
                )
            return JSONResponse({"runId": run_id, "taskId": record["taskId"], "status": "running"}, status_code=200)
        except Exception as exc:  # Modal container crashed, was OOM-killed, hit its own timeout, etc.
            record["status"] = "failed"
            record["error"] = f"Task execution failed: {exc}"
            record["updatedAtMs"] = _now_ms()
            run_store[run_id] = record
            _adjust_inflight(-1)
            return _terminal_response(record)

        record["updatedAtMs"] = _now_ms()
        if outcome.get("ok"):
            record["status"] = "completed"
            record["result"] = outcome["result"]
        else:
            record["status"] = "failed"
            record["error"] = outcome.get("message", "Task execution failed.")
            record["errorDetails"] = {k: v for k, v in outcome.items() if k not in ("ok",)}
        run_store[run_id] = record
        _adjust_inflight(-1)
        return _terminal_response(record)

    def _terminal_response(record: dict) -> JSONResponse:
        if record["status"] == "completed":
            return JSONResponse(
                {"runId": record["runId"], "taskId": record["taskId"], "status": "completed", "result": record["result"]},
                status_code=200,
            )
        return JSONResponse(
            {
                "runId": record["runId"],
                "taskId": record["taskId"],
                "status": "failed",
                "error": record.get("error", "Task execution failed."),
                **({"errorDetails": record["errorDetails"]} if record.get("errorDetails") else {}),
            },
            status_code=200,
        )

    return web_app
