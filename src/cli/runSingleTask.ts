import { chromium } from "playwright";
import { runTask } from "../core/engine.js";
import { createReasoningProvider } from "../reasoning/providerFactory.js";
import { readClaudeReasoningConfig } from "../reasoning/config.js";
import { ClaudeSemanticCriterionVerifier } from "../reasoning/semanticCriterionVerifier.js";
import type { SemanticCriterionVerifier } from "../reasoning/semanticCriterionVerifier.js";
import { ClaudeSurfaceRelevanceAmbiguityResolver } from "../reasoning/claudeSurfaceRelevanceAmbiguityResolver.js";
import type { SurfaceRelevanceAmbiguityResolver } from "../core/surfaceRelevance.js";
import { validateTaskRequest } from "../api/validation.js";
import { readInitialNavigationTimeoutMs } from "../config/initialNavigationConfig.js";
import { readActionNavigationTimeoutMs } from "../config/actionNavigationConfig.js";

/**
 * One-shot task runner for on-demand execution platforms (e.g. Modal) that invoke a fresh
 * process per task instead of the long-lived src/api HTTP server (src/api/main.ts,
 * server.ts, runner.ts -- all unchanged, and still the path for local dev or any other
 * always-on deployment). Reads exactly one TaskRequest JSON document from stdin, runs it
 * to completion with its own Chromium instance, and writes exactly one JSON line to
 * stdout: either the schema-shaped TaskResponse the engine produced, or
 * { error, message[, details] } when no result could be produced at all. Exit code 0
 * whenever a result (success or engine-reported failure) was produced; 1 only when the
 * input was unusable or the run itself threw before engine.ts could return anything --
 * mirroring src/api/server.ts's own invalid-request vs. src/api/runner.ts's own
 * failRun-vs-nothing distinction, so a caller (e.g. the Modal function wrapping this
 * script) can tell the two apart the same way the existing HTTP API already does.
 */

// Same flags as src/api/runner.ts's MEMORY_SAFE_LAUNCH_ARGS -- kept separate rather than
// imported, since runner.ts is exercised by a large, heavily fixture-pinned test suite
// (tests/unit/runnerLaunchArgs.test.ts, tests/integration/runnerCleanup.test.ts, etc.) that
// this infra-only addition must not risk touching.
const MEMORY_SAFE_LAUNCH_ARGS = [
  "--disable-dev-shm-usage",
  "--disable-gpu",
  "--disable-extensions",
  "--disable-background-networking",
  "--disable-default-apps",
  "--disable-sync",
  "--metrics-recording-only",
  "--mute-audio",
  "--no-first-run",
];

async function readStdin(): Promise<string> {
  const chunks: Buffer[] = [];
  for await (const chunk of process.stdin) {
    chunks.push(chunk as Buffer);
  }
  return Buffer.concat(chunks).toString("utf-8");
}

function createSemanticVerifier(env: NodeJS.ProcessEnv): SemanticCriterionVerifier | undefined {
  if (env.REASONING_PROVIDER?.trim() !== "claude") {
    return undefined;
  }
  return new ClaudeSemanticCriterionVerifier({ config: readClaudeReasoningConfig(env) });
}

function createRelevanceAmbiguityResolver(env: NodeJS.ProcessEnv): SurfaceRelevanceAmbiguityResolver | undefined {
  if (env.REASONING_PROVIDER?.trim() !== "claude") {
    return undefined;
  }
  return new ClaudeSurfaceRelevanceAmbiguityResolver({ config: readClaudeReasoningConfig(env) });
}

function writeResultLine(body: unknown): void {
  process.stdout.write(`${JSON.stringify(body)}\n`);
}

export async function main(): Promise<void> {
  const raw = await readStdin();

  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    writeResultLine({ error: "invalid_json", message: "stdin is not valid JSON." });
    process.exitCode = 1;
    return;
  }

  const validation = validateTaskRequest(parsed);
  if (!validation.valid || !validation.value) {
    writeResultLine({
      error: "invalid_task_request",
      message: "Task request failed schema validation.",
      details: validation.errors,
    });
    process.exitCode = 1;
    return;
  }

  const task = validation.value;
  const browser = await chromium.launch({ args: MEMORY_SAFE_LAUNCH_ARGS });
  try {
    const page = await browser.newPage();
    try {
      const result = await runTask({
        page,
        task,
        reasoning: createReasoningProvider(),
        initialNavigationTimeoutMs: readInitialNavigationTimeoutMs(process.env),
        actionNavigationTimeoutMs: readActionNavigationTimeoutMs(process.env),
        semanticVerifier: createSemanticVerifier(process.env),
        relevanceAmbiguityResolver: createRelevanceAmbiguityResolver(process.env),
      });
      writeResultLine(result);
    } finally {
      await page.close().catch(() => {});
    }
  } catch (err) {
    console.error(`[runSingleTask] task "${task.taskId}" failed before a result could be produced:`, err);
    writeResultLine({
      error: "task_execution_failed",
      message:
        err instanceof Error && err.message ? err.message : "Task execution failed before a result could be produced.",
    });
    process.exitCode = 1;
  } finally {
    await browser.close().catch(() => {});
  }
}

const isMain = process.argv[1] ? import.meta.url === `file://${process.argv[1]}` : false;
if (isMain) {
  main().catch((err) => {
    console.error("[runSingleTask] fatal error:", err);
    process.exitCode = 1;
  });
}
