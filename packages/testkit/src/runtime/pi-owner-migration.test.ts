import { mkdtemp, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import type { AgentRunRequest } from "@rakazo/adapter-kit";
import { builtinAgentTools, PiAgentRuntime } from "@rakazo/adapters";
import { expect, it, vi } from "vitest";
import { startModelEmulator } from "../model-emulator.js";

async function collect(input: AgentRunRequest) {
  const events = [];
  for await (const event of new PiAgentRuntime().run(input)) events.push(event);
  return events;
}

it("keeps a routine silent, then requires a real acknowledgement when its owner intervenes", async () => {
  const executions: string[] = [];
  let readyForSteering = false;
  let claimed = false;
  const model = await startModelEmulator({
    steps: [
      {
        expect() {},
        response: {
          type: "tool",
          id: "migration-tool-1",
          name: "read_file",
          arguments: { path: "fixture.txt" },
        },
      },
      {
        expect(request) {
          expect(JSON.stringify(request.messages)).toContain("Owner follow-up");
        },
        response: {
          type: "tool",
          id: "migration-tool-2",
          name: "read_file",
          arguments: { path: "second.txt" },
        },
      },
      {
        expect(request) {
          expect(JSON.stringify(request.messages)).toContain("This action has NOT executed.");
        },
        response: {
          type: "tool",
          id: "migration-tool-3",
          name: "message_user",
          arguments: { message: "I will answer your question while the task continues." },
        },
      },
      {
        expect() {},
        response: {
          type: "tool",
          id: "migration-tool-4",
          name: "read_file",
          arguments: { path: "second.txt" },
        },
      },
      { expect() {}, response: { type: "text", text: "Verified." } },
    ],
  });
  try {
    await collect({
      botId: "fixture",
      threadId: "fixture",
      runId: "owner-steering",
      prompt: "Scan quietly",
      instructions: "Read the fixture",
      history: [],
      allowSilentEmpty: true,
      model: model.model,
      tools: builtinAgentTools.filter((t) => ["read_file", "message_user"].includes(t.name)),
      executeTool: async (name) => {
        executions.push(name);
        readyForSteering = true;
        return name === "message_user" ? { ok: true, posted: true } : { text: "fixture" };
      },
      claimSteering: async () => {
        if (!readyForSteering || claimed) return [];
        claimed = true;
        return [
          { id: "question", messageId: "owner-question", text: "Owner follow-up", origin: "user" },
        ];
      },
    });
    model.assertComplete();
    expect(executions).toEqual(["read_file", "message_user", "read_file"]);
  } finally {
    try {
      model.assertComplete();
    } finally {
      await model.close();
    }
  }
});

it("refreshes profile and shared rules before the next real installed-SDK request", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "runtime-rules-"));
  const file = path.join(dir, "RULES.md");
  await writeFile(file, "shared-rule-one");
  vi.stubEnv("RAKAZO_GLOBAL_RULES_FILE", file);
  let profile = "profile-one";
  const model = await startModelEmulator({
    steps: [
      {
        expect(request) {
          const wire = JSON.stringify(request.messages);
          expect(wire).toContain("profile-one");
          expect(wire).toContain("shared-rule-one");
        },
        response: {
          type: "tool",
          id: "migration-tool-5",
          name: "read_file",
          arguments: { path: "fixture.txt" },
        },
      },
      {
        expect(request) {
          const first = JSON.stringify(request.messages[0]);
          expect(first).toContain("profile-two");
          expect(first).toContain("shared-rule-two");
          expect(first).not.toContain("shared-rule-one");
        },
        response: { type: "text", text: "Verified." },
      },
    ],
  });
  try {
    await collect({
      botId: "fixture",
      threadId: "fixture",
      runId: "live-refresh",
      prompt: "Read fixture",
      instructions: profile,
      refreshInstructions: async () => profile,
      history: [],
      model: model.model,
      tools: builtinAgentTools.filter((t) => t.name === "read_file"),
      executeTool: async () => {
        profile = "profile-two";
        await writeFile(file, "shared-rule-two");
        return { text: "fixture" };
      },
    });
    model.assertComplete();
  } finally {
    vi.unstubAllEnvs();
    await model.close();
  }
});
