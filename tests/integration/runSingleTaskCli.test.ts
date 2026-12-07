import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import type { TaskRequest } from "../../src/types/task-request.js";
import type { TaskResponse } from "../../src/types/task-response.js";
import { startStaticServer } from "../helpers/staticServer.js";

const __dirname = dirname(fileURLToPath(import.meta.url));
const fixturesDir = join(__dirname, "..", "fixtures");
const cliPath = join(__dirname, "..", "..", "src", "cli", "runSingleTask.ts");

/**
 * Exercises src/cli/runSingleTask.ts the same way an on-demand execution platform (e.g.
 * Modal) invokes it: spawn the script as its own process, write one TaskRequest JSON
 * document to stdin, and read exactly one JSON line back from stdout -- never importing
 * runTask/engine.ts directly, so this test actually proves the real subprocess wiring
 * (stdin parsing, schema validation, browser lifecycle, stdout framing) rather than only
 * the engine behavior tests/integration/local-poc.test.ts already covers in-process.
 */
function runCli(input: unknown): Promise<{ exitCode: number | null; stdout: string; stderr: string }> {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, ["--import", "tsx", cliPath], {
      stdio: ["pipe", "pipe", "pipe"],
      env: { ...process.env, NODE_ENV: "test" },
    });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (chunk) => (stdout += chunk.toString("utf-8")));
    child.stderr.on("data", (chunk) => (stderr += chunk.toString("utf-8")));
    child.on("error", reject);
    child.on("close", (exitCode) => resolve({ exitCode, stdout, stderr }));
    child.stdin.write(JSON.stringify(input));
    child.stdin.end();
  });
}

test("runSingleTask CLI runs a task end-to-end from stdin and prints a schema-shaped result to stdout", async () => {
  const { baseUrl, close } = await startStaticServer(fixturesDir);
  try {
    const task: TaskRequest = {
      schemaVersion: "1.52.0",
      taskId: "cli-local-poc-success",
      objective: "Reach the fixture's success page by following the visible continue control.",
      startUrl: `${baseUrl}/start.html`,
      allowedDomains: ["127.0.0.1"],
      successCriteria: [
        {
          id: "reached_success_page",
          type: "url_pattern",
          description: "The current page URL matches the success fixture.",
          config: { pattern: `${baseUrl}/success.html` },
        },
      ],
      captureModules: ["page_visits"],
      limits: { maxSteps: 5, maxBacktracks: 0, maxRepeatedActions: 3 },
      safety: {
        allowedActions: ["click", "wait", "capture", "stop_success", "stop_blocked", "stop_failure"],
        allowFormSubmission: false,
        allowPaymentOrPurchase: false,
        allowPersonalDataEntry: false,
      },
      outputSchemaVersion: "1.54.0",
    };

    const { exitCode, stdout, stderr } = await runCli(task);
    assert.equal(exitCode, 0, `expected exit code 0, got ${exitCode}. stderr: ${stderr}`);

    // The engine itself may log informational lines to stdout (e.g. journey-memory flag
    // resolution); the CLI's own result is always the *last* line (see writeResultLine
    // in src/cli/runSingleTask.ts, the only place this script writes to stdout).
    const lines = stdout.trim().split("\n");
    const result = JSON.parse(lines[lines.length - 1] ?? "") as TaskResponse;
    assert.equal(result.status, "success");
    assert.equal(result.finalUrl, `${baseUrl}/success.html`);
    assert.equal(result.engineAssessment.objectiveAchieved, true);
  } finally {
    await close();
  }
});

test("runSingleTask CLI reports a clear error (and non-zero exit) for a request that fails schema validation", async () => {
  const { exitCode, stdout } = await runCli({ not: "a valid task request" });
  assert.equal(exitCode, 1);
  const body = JSON.parse(stdout.trim().split("\n")[0] ?? "");
  assert.equal(body.error, "invalid_task_request");
});
