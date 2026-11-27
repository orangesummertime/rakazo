import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import type { AgentTool } from "@earendil-works/pi-agent-core";
import { deferred } from "@rakazo/core/test-async";
import { describe, expect, it, vi } from "vitest";
import { createApprovedEffectReplayQueue } from "../../approvals/approval-effect.js";
import { resolveToolRequest } from "../../runs/tools/run-tool-request.js";
import { restoreTurnCheckpoint, serializeTurnCheckpoint } from "../../runs/turn/turn-checkpoint.js";
import { buildTurnCheckpoint } from "../pi/pi-runtime-checkpoint.js";
import { acknowledgementFirst } from "./acknowledgement-first.js";
import { loadGlobalRules } from "./global-rules.js";

function tool(
  name: string,
  execute = vi.fn(async () => ({ content: [], details: { ok: true, posted: true } })),
) {
  return { name, execute } as unknown as AgentTool;
}
const invoke = (t: AgentTool, args = {}) => t.execute("id", args, undefined, undefined);

describe("owner acknowledgement migration", () => {
  it("blocks a business action until a real publication receipt, then preserves the actual tool result", async () => {
    const state = acknowledgementFirst("", true);
    const execute = vi.fn(async () => ({ content: [], details: { value: 42 } }));
    const business = state.wrap(tool("shell", execute as never));
    expect(await invoke(business)).toMatchObject({ details: { executed: false } });
    expect(execute).not.toHaveBeenCalled();
    await invoke(state.wrap(tool("message_user")));
    expect(await invoke(business)).toMatchObject({ details: { value: 42 } });
    expect(execute).toHaveBeenCalledTimes(1);
  });
  it.each([
    { ok: true },
    { ok: true, posted: false },
    { ok: false, posted: true },
    { posted: true, error: "failed" },
  ])("does not unlock after an absent or failed publication receipt %j", async (details) => {
    const state = acknowledgementFirst("", true);
    await invoke(
      state.wrap(tool("message_user", vi.fn(async () => ({ content: [], details })) as never)),
    );
    expect(state.snapshot().pending).toBe(true);
  });
  it("accepts deferred message_user but not a deferred business action", async () => {
    const state = acknowledgementFirst("", true);
    expect(await invoke(state.wrap(tool("use_tool")), { name: "shell" })).toMatchObject({
      details: { executed: false },
    });
    await invoke(state.wrap(tool("use_tool")), { name: "message_user" });
    expect(state.snapshot().pending).toBe(false);
  });
  it("does not let an in-flight old acknowledgement consume a newer user message", async () => {
    const state = acknowledgementFirst("", true);
    const delivery = deferred<{ content: never[]; details: { posted: true } }>();
    const running = invoke(
      state.wrap(tool("message_user", vi.fn(() => delivery.promise) as never)),
    );
    state.newUserMessage();
    delivery.resolve({ content: [], details: { posted: true } });
    await running;
    expect(state.snapshot().pending).toBe(true);
  });
  it("persists acknowledgement state through a real checkpoint roundtrip without changing approved tool arguments", () => {
    const checkpoint = {
      version: 1 as const,
      provider: "fixture",
      model: "fixture",
      pendingToolCallId: "approved",
      systemPrompt: "system",
      messages: [],
      acknowledgementState: { version: 1 as const, pending: false },
      effectOccurrences: [
        { executionId: "approved", fingerprint: "exact-arguments", occurrence: 0 },
      ],
    };
    const built = buildTurnCheckpoint({
      stateMessages: [],
      restoringCalls: false,
      tools: [],
      pendingToolCallId: checkpoint.pendingToolCallId,
      toolCallCount: 0,
      mainModelConfig: { provider: "fixture", id: "fixture" },
      provider: "fixture",
      modelId: "fixture",
      systemPrompt: "system",
      representedHistoryIds: new Set(),
      acknowledgementState: checkpoint.acknowledgementState,
    });
    expect(built.acknowledgementState).toEqual(checkpoint.acknowledgementState);
    const restored = restoreTurnCheckpoint(serializeTurnCheckpoint({ ...checkpoint, ...built }), {
      provider: "fixture",
      id: "fixture",
    });
    expect(acknowledgementFirst("", true, restored.acknowledgementState).snapshot().pending).toBe(
      false,
    );
    expect(restored.effectOccurrences).toEqual(checkpoint.effectOccurrences);
  });
  it("leaves a helper without a public message tool operational", async () => {
    const state = acknowledgementFirst("", false);
    expect(await invoke(state.wrap(tool("shell")))).toMatchObject({ details: { ok: true } });
  });
});

describe("shared owner rules", () => {
  it("reloads current rules on every call, treats absent and empty files distinctly from an IO failure", async () => {
    const dir = await mkdtemp(path.join(tmpdir(), "owner-rules-"));
    try {
      const file = path.join(dir, "RULES.md");
      expect(await loadGlobalRules(file)).toBe("");
      await writeFile(file, "revision-one");
      expect(await loadGlobalRules(file)).toContain("revision-one");
      await writeFile(file, "revision-two");
      const updated = await loadGlobalRules(file);
      expect(updated).toContain("revision-two");
      expect(updated).not.toContain("revision-one");
      await writeFile(file, "   ");
      expect(await loadGlobalRules(file)).toBe("");
      await expect(loadGlobalRules(dir)).rejects.toThrow();
    } finally {
      await rm(dir, { recursive: true });
    }
  });
});

it("publishes acknowledgement ahead of a real business approval FIFO without consuming or changing its saved arguments", async () => {
  const approved = { command: "approved command", cwd: "/fixture" };
  const queue = createApprovedEffectReplayQueue([
    { kind: "shell", request: approved, idempotencyKey: "saved-effect" },
  ]);
  const ctx = {
    deps: {},
    context: {},
    tools: { connector: new Map(), approvedReplays: queue },
  } as unknown as Parameters<typeof resolveToolRequest>[0];
  const acknowledgement = await resolveToolRequest(
    ctx,
    "message_user",
    { message: "task understanding" },
    "ack",
  );
  expect(acknowledgement).not.toHaveProperty("error");
  expect(queue.nextToolName()).toBe("shell");
  expect(queue.nextRequest()).toEqual(approved);
  const business = await resolveToolRequest(
    ctx,
    "shell",
    { command: "model reconstructed something else" },
    "business",
  );
  expect(business).toMatchObject({ args: approved, approvedEffectKey: "saved-effect" });
  expect(queue.nextToolName()).toBeUndefined();
});
