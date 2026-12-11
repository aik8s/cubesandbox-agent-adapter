import assert from "node:assert/strict";
import { apply } from "./index.js";

const tools = [];
const prompts = [];
const calls = [];
const originalFetch = globalThis.fetch;

globalThis.fetch = async (url, options) => {
  const body = JSON.parse(options.body);
  calls.push({ url, body, authorization: options.headers.authorization });
  if (url.endsWith("/v1/leases/acquire")) {
    return { ok: true, json: async () => ({ lease_ref: "lease_test", sandbox_ref: "12345678" }) };
  }
  return {
    ok: true,
    json: async () => ({ executor: "cubesandbox-microvm", sandbox_ref: "12345678", stdout: "remote-ok\n", exit_code: 0 }),
  };
};

try {
  const dispose = apply(
    {
      systemPrompt: { section: (value) => prompts.push(value) },
      tools: {
        register: (definition) => {
          tools.push(definition);
          return () => {};
        },
      },
    },
    { adapterUrl: "http://adapter.test", tokenEnv: "TEST_CUBE_TOKEN", profile: "offline-code" },
  );
  process.env.TEST_CUBE_TOKEN = "redacted-test-token";

  assert.deepEqual(tools.map((value) => value.name), [
    "cube_exec",
    "cube_status",
    "cube_read",
    "cube_write",
    "cube_list",
    "cube_job_start",
    "cube_job_status",
    "cube_job_output",
    "cube_job_cancel",
    "cube_checkpoint",
    "cube_rollback",
    "cube_fork",
    "cube_volume_attach",
    "cube_release",
    "cube_task_plan",
    "cube_task_submit",
    "cube_task_status",
    "cube_task_result",
    "cube_task_cancel",
    "cube_task_receipt",
    "cube_mcp_list", "cube_mcp_call", "cube_renew", "cube_profiles", "cube_doctor", "cube_recover", "cube_job_resume",
    "cube_checkpoint_list", "cube_checkpoint_delete",
  ]);
  assert.equal(prompts.length, 1);
  const result = await tools[0].execute(
    { command: "printf remote-ok" },
    { agent: { id: "session-42" }, rootCallId: "call-1", signal: new AbortController().signal },
  );
  assert.equal(result.executor, "cubesandbox-microvm");
  assert.equal(calls[0].body.session_key, "session-42");
  assert.equal(calls[0].body.runtime, "dsh");
  assert.equal(calls[1].body.command, "printf remote-ok");
  assert.equal(calls[0].authorization, "Bearer redacted-test-token");
  await tools.find(value => value.name === "cube_task_plan").execute(
    { template: "clean-csv", parameters: { max_rows: 100 } },
    { agent: { id: "session-42" }, rootCallId: "call-2", signal: new AbortController().signal },
  );
  assert.ok(calls[2].url.endsWith("/v1/tasks/plan"));
  assert.equal(calls[2].body.template, "clean-csv");
  await tools.find(value => value.name === "cube_doctor").execute({},
    { agent: { id: "session-42" }, rootCallId: "call-3", signal: new AbortController().signal });
  assert.ok(calls[3].url.endsWith("/v1/doctor"));
  assert.equal(calls.length, 4);
  const execution = { agent: { id: "session-42" }, rootCallId: "extra", signal: new AbortController().signal };
  await tools.find(value => value.name === "cube_checkpoint").execute({ mode: "fs-only", ttl_seconds: 600 }, execution);
  assert.equal(calls[5].body.mode, "fs-only");
  assert.equal(calls[5].body.ttl_seconds, 600);
  await tools.find(value => value.name === "cube_volume_attach").execute({ volume: "datasets-ro", read_only: true }, execution);
  assert.ok(calls[7].url.endsWith("/volumes/attach"));
  assert.equal(calls[7].body.volume, "datasets-ro");
  await tools.find(value => value.name === "cube_checkpoint_list").execute({}, execution);
  assert.ok(calls[9].url.endsWith("/checkpoints/list"));
  await tools.find(value => value.name === "cube_checkpoint_delete").execute({ checkpoint_ref: "checkpoint_test" }, execution);
  assert.ok(calls[11].url.endsWith("/checkpoints/checkpoint_test/delete"));
  dispose();
  console.log("DSH Cube Adapter plugin test: OK");
} finally {
  globalThis.fetch = originalFetch;
  delete process.env.TEST_CUBE_TOKEN;
}
