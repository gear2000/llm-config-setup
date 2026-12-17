// Run: node --experimental-strip-types tf-implement.test.ts
// Drives /tf:auto against a fake reviewer on the real FIFOs, under a temp HOME.
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

const home = fs.mkdtempSync(path.join(os.tmpdir(), "tf-implement-"));
process.env.HOME = home;
delete process.env.TF_PLAN_PATH;
const { default: register } = await import("./tf-implement.ts");

const commands: Record<string, any> = {};
const events: Record<string, any> = {};
register({
  registerCommand: (name: string, spec: any) => (commands[name] = spec.handler),
  on: (name: string, handler: any) => (events[name] = handler),
} as any);

const ctx = { cwd: home, ui: { notify: () => {} } };
const ready = { toolName: "bash", input: { command: "echo TF_REVIEW_READY" } };
const prompt = async () => (await events.before_agent_start({ systemPrompt: "" }))?.systemPrompt;
const pi = path.join(home, ".pi");

async function review(reply: object): Promise<any> {
  const request = fs.promises.readFile(path.join(pi, "tf-review-request.fifo"), "utf-8");
  const result = events.tool_call(ready, ctx);
  const payload = JSON.parse(await request);
  await fs.promises.writeFile(path.join(pi, "tf-review-response.fifo"), JSON.stringify(reply));
  return { payload, result: await result };
}

try {
  fs.writeFileSync(path.join(home, "main.tf"), "# code\n");
  await commands["tf:auto"]("a private bucket", ctx);
  assert.match(await prompt(), /The user asked for: a private bucket/);

  // No saved plan: the reviewer is not called.
  assert.match((await events.tool_call(ready, ctx)).reason, /save the plan/);

  fs.writeFileSync(path.join(pi, "tf-auto-plan.md"), "one bucket\n");
  const rejected = await review({ status: "issues", escalate: false, items: ["no tags"] });
  assert.equal(rejected.payload.plan, "one bucket\n");
  assert.match(await prompt(), /no tags/);

  const approved = await review({ status: "approved" });
  assert.match(approved.result.reason, /approved/i);
  assert.equal(await prompt(), undefined, "an approved run must not ask for another implementation");
  assert.equal(await events.tool_call(ready, ctx), undefined);

  // A loaded plan is cleared on approval too.
  const planPath = path.join(home, "plan.md");
  fs.writeFileSync(planPath, "two buckets\n");
  await commands["tf:implement"](planPath, ctx);
  assert.equal((await review({ status: "approved" })).payload.plan, "two buckets\n");
  assert.equal(await prompt(), undefined);

  // A new /tf:auto run does not reuse the last run's plan.
  await commands["tf:auto"]("", ctx);
  assert.match((await events.tool_call(ready, ctx)).reason, /save the plan/);
  console.log("tf-implement: ok");
} finally {
  fs.rmSync(home, { recursive: true, force: true });
}
