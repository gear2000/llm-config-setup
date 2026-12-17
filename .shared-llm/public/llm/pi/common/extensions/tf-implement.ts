/**
 * tf-implement — Terraform implementation loop for Pi
 *
 * Implements Terraform code in two modes:
 *
 * 1. Standalone  /tf:implement <plan-path>
 *    Load a plan from a file, inject it into Pi's system prompt, guide Pi through
 *    writing .tf files. When Pi signals ready (echo TF_REVIEW_READY), bundle the
 *    files and route them to an external reviewer via FIFOs.
 *
 * 2. Auto       /tf:auto [description]
 *    Plans first, then implements: Pi works out the plan with the user in the
 *    terminal, saves the agreed plan to ~/.pi/tf-auto-plan.md, writes the .tf
 *    files, and enters the same reviewer loop with that plan.
 *
 * Reviewer protocol (shared by both modes):
 *   Extension → tf-review-request.fifo  — JSON: { type: "code_review", files: Record<filename, content>, plan: string }
 *   Reviewer  → tf-review-response.fifo — JSON: { status: "approved" }
 *                                        |        { status: "issues", escalate: boolean, items: { file, line?, severity, message }[] }
 *
 * FIFOs:
 *   ~/.pi/tf-review-request.fifo   — extension writes, reviewer reads
 *   ~/.pi/tf-review-response.fifo  — reviewer writes, extension reads
 */

import type { ExtensionAPI } from "@mariozechner/pi-coding-agent";
import * as fs from "node:fs";
import * as path from "node:path";
import * as os from "node:os";
import { spawnSync } from "node:child_process";

// ─── Config ───────────────────────────────────────────────────────────────────

const PI_DIR = path.join(os.homedir(), ".pi");
const REQUEST_FIFO = path.join(PI_DIR, "tf-review-request.fifo");
const RESPONSE_FIFO = path.join(PI_DIR, "tf-review-response.fifo");
const AUTO_PLAN_FILE = path.join(PI_DIR, "tf-auto-plan.md");

// ─── FIFO helpers ─────────────────────────────────────────────────────────────

const REVIEWER_TIMEOUT_MS = 30_000;

function withTimeout<T>(promise: Promise<T>, ms: number): Promise<T> {
  return Promise.race([
    promise,
    new Promise<never>((_, reject) =>
      setTimeout(() => reject(new Error(`reviewer timed out after ${ms}ms — is tf-reviewer running?`)), ms)
    ),
  ]);
}

function ensureFifo(fifoPath: string): void {
  if (!fs.existsSync(fifoPath)) {
    const result = spawnSync("mkfifo", [fifoPath]);
    if (result.status !== 0) {
      const stderr = (result.stderr as Buffer | null)?.toString() ?? "";
      throw new Error(`mkfifo failed for ${fifoPath}: ${stderr}`);
    }
  }
}

function writeFifo(fifoPath: string, data: string): Promise<void> {
  return new Promise((resolve, reject) => {
    const stream = fs.createWriteStream(fifoPath);
    stream.once("error", reject);
    stream.write(data + "\n", (err) => {
      if (err) return reject(err);
      stream.end(() => resolve());
    });
  });
}

function readFifo(fifoPath: string): Promise<string> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    const stream = fs.createReadStream(fifoPath);
    stream.on("data", (chunk) =>
      chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk as string))
    );
    stream.on("end", () =>
      resolve(Buffer.concat(chunks).toString("utf-8").trim())
    );
    stream.on("error", reject);
  });
}

// ─── Response types ───────────────────────────────────────────────────────────

interface ReviewApproved {
  status: "approved";
}

// The shape agents/tf-reviewer.md documents.
interface ReviewIssue {
  file: string;
  line?: number;
  severity: string;
  message: string;
}

interface ReviewIssues {
  status: "issues";
  escalate: boolean;
  items: ReviewIssue[];
}

type ReviewResponse = ReviewApproved | ReviewIssues;

function formatIssue(issue: ReviewIssue): string {
  const where = issue.line ? `${issue.file}:${issue.line}` : issue.file;
  return `${where} [${issue.severity}] ${issue.message}`;
}

// ─── Extension entry ──────────────────────────────────────────────────────────

export default function (pi: ExtensionAPI) {
  // State persists across turns (closure-level, not event-level).
  let planContent = "";           // the plan the reviewer compares the code with
  let autoSubject = "";           // what the user typed after /tf:auto
  let pendingIssues: string[] = [];
  let directMode = false;          // /tf:auto planning directly in the terminal; clears on completion

  function finishRun(): void {
    planContent = "";
    autoSubject = "";
    pendingIssues = [];
    directMode = false;
  }

  function setupFifos(ctx: any): boolean {
    fs.mkdirSync(PI_DIR, { recursive: true });
    try {
      ensureFifo(REQUEST_FIFO);
      ensureFifo(RESPONSE_FIFO);
      return true;
    } catch (err) {
      ctx.ui.notify(
        `tf: failed to create FIFOs — ${err instanceof Error ? err.message : String(err)}`,
        "error"
      );
      return false;
    }
  }

  // ── /tf:implement <plan-path> — standalone mode ───────────────────────────
  (pi as any).registerCommand("tf:implement", {
    description: "Load a Terraform plan and start the implement loop: /tf:implement <plan-path>",
    handler: async (args: string, ctx: any) => {
      const planPath = args.trim();
      if (!planPath) {
        ctx.ui.notify("Usage: /tf:implement <path-to-plan-file>", "error");
        return;
      }
      if (!setupFifos(ctx)) return;
      try {
        planContent = fs.readFileSync(planPath, "utf-8");
        pendingIssues = [];
        directMode = false;
        ctx.ui.notify(`tf:implement: plan loaded from ${planPath} — ask Pi to write .tf files`, "info");
      } catch (err) {
        ctx.ui.notify(
          `tf:implement: failed to read plan at ${planPath} — ${err instanceof Error ? err.message : String(err)}`,
          "error"
        );
      }
    },
  });

  // ── /tf:auto [description] — plan in the terminal, then implement ─────────
  (pi as any).registerCommand("tf:auto", {
    description: "Plan in the terminal, then implement: /tf:auto [optional description]",
    handler: async (args: string, ctx: any) => {
      if (!setupFifos(ctx)) return;
      planContent = "";
      pendingIssues = [];
      directMode = true;
      autoSubject = args.trim();
      fs.rmSync(AUTO_PLAN_FILE, { force: true });
      const subject = autoSubject ? `"${autoSubject}"` : "the Terraform infrastructure you describe";
      ctx.ui.notify(
        `tf:auto: Pi will work out the plan for ${subject} with you here, then implement the .tf files and route them to the reviewer. Send your next message to start.`,
        "info"
      );
    },
  });

  // ── session_start: load plan from TF_PLAN_PATH env var (CLI / just tf-implement) ─

  pi.on("session_start", async (_event, ctx) => {
    fs.mkdirSync(PI_DIR, { recursive: true });
    try {
      ensureFifo(REQUEST_FIFO);
      ensureFifo(RESPONSE_FIFO);
    } catch (err) {
      ctx.ui.notify(
        `tf-implement: failed to create FIFOs — ${err instanceof Error ? err.message : String(err)}`,
        "error"
      );
      return;
    }
    const planPath = process.env.TF_PLAN_PATH;
    if (!planPath) return;
    try {
      planContent = fs.readFileSync(planPath, "utf-8");
      directMode = false;
      ctx.ui.notify(`tf-implement: plan loaded from ${planPath}`, "info");
    } catch (err) {
      ctx.ui.notify(
        `tf-implement: failed to read plan at ${planPath} — ${err instanceof Error ? err.message : String(err)}`,
        "error"
      );
    }
  });

  // ── before_agent_start: inject instructions for the active mode ───────────

  pi.on("before_agent_start", async (event) => {
    const issuesBlock =
      pendingIssues.length > 0
        ? `The reviewer found these issues with your previous iteration. Fix them before signalling ready:\n\n${pendingIssues.join("\n")}\n\n`
        : "";

    if (directMode) {
      return {
        systemPrompt:
          event.systemPrompt +
          `\n\n${issuesBlock}You are a Terraform infrastructure engineer.\n\n` +
          (pendingIssues.length > 0
            ? "Fix the issues above in your .tf files. When all issues are resolved, run:\n  echo TF_REVIEW_READY\n\nDo NOT reopen the planning phase."
            : (autoSubject ? `The user asked for: ${autoSubject}\n\n` : "") +
              "STEP 1 — PLAN: Work out the plan with the user directly in this conversation. Ask your clarifying questions, state the resources you intend to create (type, name, key parameters), the file/module structure, and ordering. Get explicit agreement before writing any code.\n\n" +
              `STEP 2 — IMPLEMENT: Once the user agrees, save the agreed plan to ${AUTO_PLAN_FILE}. The reviewer compares your code with that file. Then write all .tf files to implement the plan exactly.\n\n` +
              "STEP 3 — SIGNAL: When all .tf files are written and ready for review, run:\n  echo TF_REVIEW_READY\n\nDo NOT run terraform init, plan, apply, or destroy — only write .tf files."),
      };
    }

    if (!planContent) return;

    // Standalone mode: inject plan content and optional issues.
    return {
      systemPrompt:
        event.systemPrompt +
        `\n\n${issuesBlock}You are a Terraform code writer. Your task is described in this plan:\n\n<plan>\n${planContent}\n</plan>\n\nWrite or update .tf files to implement this plan exactly.\nWhen you have written all files and are ready for review, run:\n  echo TF_REVIEW_READY\nDo NOT run terraform init, plan, apply, or destroy — only write .tf files.`,
    };
  });

  // ── tool_call: intercept "echo TF_REVIEW_READY" ───────────────────────────

  pi.on("tool_call" as any, async (event: any, ctx: any) => {
    if (event?.toolName !== "bash") return;
    const command: string = event?.input?.command ?? "";
    if (!command.trim()) return;

    const trimmed = command.trim();
    if (
      trimmed !== "echo TF_REVIEW_READY" &&
      !trimmed.startsWith("echo TF_REVIEW_READY")
    ) {
      return;
    }

    if (!planContent && !directMode) return; // no active session

    if (directMode) {
      planContent = fs.existsSync(AUTO_PLAN_FILE) ? fs.readFileSync(AUTO_PLAN_FILE, "utf-8") : "";
      if (!planContent.trim()) {
        return {
          block: true,
          reason: `tf:auto: save the plan the user agreed to in ${AUTO_PLAN_FILE}, then run echo TF_REVIEW_READY again.`,
        };
      }
    }

    // Collect all .tf files in cwd.
    const cwd: string = ctx?.cwd ?? process.cwd();
    const tfFiles: Record<string, string> = {};
    try {
      for (const f of fs.readdirSync(cwd)) {
        if (f.endsWith(".tf")) {
          tfFiles[f] = fs.readFileSync(path.join(cwd, f), "utf-8");
        }
      }
    } catch (err) {
      return {
        block: true,
        reason: `tf-implement: failed to read .tf files from ${cwd} — ${err instanceof Error ? err.message : String(err)}`,
      };
    }

    // Send files to reviewer and wait for response.
    let response: ReviewResponse;
    try {
      const payload = JSON.stringify({ type: "code_review", files: tfFiles, plan: planContent });
      await withTimeout(writeFifo(REQUEST_FIFO, payload), REVIEWER_TIMEOUT_MS);
      const raw = await withTimeout(readFifo(RESPONSE_FIFO), REVIEWER_TIMEOUT_MS);
      if (!raw) throw new Error("reviewer returned empty response");
      response = JSON.parse(raw) as ReviewResponse;
    } catch (err) {
      return {
        block: true,
        reason: `tf-implement: FIFO error during review — ${err instanceof Error ? err.message : String(err)}`,
      };
    }

    // Branch on reviewer verdict.
    if (response.status === "approved") {
      finishRun();
      return {
        block: true,
        reason: "Code approved by reviewer. tf:implement complete.",
      };
    }

    if (response.status === "issues") {
      const issues = response.items.map(formatIssue);
      if (!response.escalate) {
        pendingIssues = issues;
        const issueList = issues.map((i) => `  - ${i}`).join("\n");
        return {
          block: true,
          reason: `Reviewer found ${response.items.length} issue(s). Fix them and run echo TF_REVIEW_READY again:\n\n${issueList}`,
        };
      }

      const issueList = issues.map((i) => `  - ${i}`).join("\n");
      const confirmUI = ctx?.ui?.confirm;
      if (typeof confirmUI !== "function") {
        pendingIssues = issues;
        return {
          block: true,
          reason: `Reviewer escalated ${response.items.length} issue(s) for human review. No UI available — fix before proceeding:\n\n${issueList}`,
        };
      }

      let humanApproved: boolean;
      try {
        humanApproved = await ctx.ui.confirm(
          "Reviewer escalated issues — approve or send back for fixes?",
          `The reviewer found these issue(s):\n\n${issueList}\n\nApprove to accept as-is, or cancel to have Pi fix them.`,
          { timeout: 120_000 }
        );
      } catch {
        humanApproved = false;
      }

      if (humanApproved) {
        finishRun();
        return { block: true, reason: "Approved by human override." };
      }

      pendingIssues = issues;
      return {
        block: true,
        reason: `Human review rejected. Fix the following before signalling ready again:\n\n${issueList}`,
      };
    }

    return {
      block: true,
      reason: `tf-implement: unexpected reviewer response: ${JSON.stringify(response)}`,
    };
  });
}
