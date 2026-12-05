import { once } from "node:events";
import type { AddressInfo } from "node:net";
import { normalizeContext } from "@earendil-works/pi-ai";
import { afterEach, describe, expect, it } from "vitest";
import { WebSocketServer } from "ws";
import { withModelOperation, withModelRun } from "../../../runtime/pi/pi-model-run-scope.js";
import { createRuntimeModels, resolveRuntimeModel } from "../../../runtime/pi/pi-runtime-models.js";
import { nativeVibeRequest } from "./frames.js";
import { nativeVibeModel, registerNativeVibeCatalog } from "./provider.js";
import { streamNativeVibe } from "./stream.js";

const connection = { modelId: "deepseek-v4-1-flash-1017", baseUrl: "ws://127.0.0.1:1" };
const model = nativeVibeModel(connection);
const run = { botId: "bot-one", threadId: "thread-one", runId: "run-one" };
const context = normalizeContext({
  systemPrompt: "Initial rules",
  tools: [],
  messages: [{ role: "user", content: "marker-early", timestamp: 1 }],
});
const servers: WebSocketServer[] = [];
afterEach(async () => {
  for (const server of servers.splice(0)) {
    for (const client of server.clients) client.terminate();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

describe("official native Vibe adapter", () => {
  it("retains every supplied entry and real image bytes without a recent-N window", () => {
    const data = "aGVsbG8=";
    const history = normalizeContext({
      systemPrompt: "Rules",
      messages: [
        ...Array.from({ length: 130 }, (_, i) => ({
          role: "user" as const,
          content: `marker-${i}`,
          timestamp: i,
        })),
        { role: "user", content: [{ type: "image", data, mimeType: "image/png" }], timestamp: 140 },
      ],
    });
    const request = withModelRun(run, () => nativeVibeRequest(model, history, {}));
    expect(request.messages).toHaveLength(132);
    expect(JSON.stringify(request.messages)).toContain("marker-0");
    const image = request.messages.at(-1)!.blocks.find((b) => b.type === "image");
    expect(image?.type === "image" && image.attachment.source.data).toBe(data);
  });
  it("uses supported native effort values and rounds old medium upward without reducing effort", () => {
    expect(nativeVibeRequest(model, context, { reasoning: "medium" }).thinking).toBe("high");
    expect(nativeVibeRequest(model, context, { reasoning: "minimal" }).thinking).toBe("low");
    expect(nativeVibeRequest(model, context, { reasoning: "xhigh" }).thinking).toBe("xhigh");
    expect(nativeVibeRequest(model, context, {}).thinking).toBe("none");
  });
  it("has stable resume keys, isolated bots and independent measured side calls", () => {
    const key = () => nativeVibeRequest(model, context, {}).sessionKey;
    expect(withModelRun(run, key)).toBe(withModelRun(run, key));
    expect(withModelRun({ ...run, botId: "other" }, key)).not.toBe(withModelRun(run, key));
    expect(withModelRun(run, () => withModelOperation("compaction", key))).not.toBe(
      withModelRun(run, key),
    );
    expect(withModelRun(run, () => withModelOperation("compaction", key))).not.toBe(
      withModelRun(run, () => withModelOperation("compaction", key)),
    );
  });
  it("registers via shared catalog and explicit generic connection, not main-runtime-only wiring", () => {
    const catalog = registerNativeVibeCatalog(createRuntimeModels(), {
      MODEL_CLI_BASE_URL: connection.baseUrl,
    });
    expect(catalog.getModel("mistral-vibe", connection.modelId)?.input).toEqual(["text", "image"]);
    const resolved = resolveRuntimeModel({
      provider: "mistral-vibe",
      id: connection.modelId,
      baseUrl: connection.baseUrl,
      apiKey: "transport-test",
    });
    expect(resolved.model?.api).toBe("mistral-vibe-cli");
    expect(resolved.apiKey).toBe("transport-test");
  });
  it("streams typed text prefixes then delivers a real tool call without issuing cancel", async () => {
    const server = new WebSocketServer({ port: 0 });
    servers.push(server);
    await once(server, "listening");
    const requests: unknown[] = [];
    server.on("connection", (socket) =>
      socket.on("message", (raw) => {
        requests.push(JSON.parse(raw.toString()));
        socket.send(JSON.stringify({ type: "activity" }));
        socket.send(JSON.stringify({ type: "thinking", thinking: "Plan internally" }));
        socket.send(JSON.stringify({ type: "text", text: "Working" }));
        socket.send(JSON.stringify({ type: "text", text: "Working now." }));
        socket.send(
          JSON.stringify({
            type: "handoff",
            thinking: "Plan internally",
            text: "Working now.",
            calls: [
              {
                callId: "native-call-17",
                name: "rakazo.read_probe",
                input: { path: "report.txt" },
              },
            ],
            usage: { inputTokens: 12, cachedInputTokens: 7, outputTokens: 3 },
          }),
        );
      }),
    );
    const stream = streamNativeVibe(
      { ...model, baseUrl: `ws://127.0.0.1:${(server.address() as AddressInfo).port}` },
      context,
      { apiKey: "private-transport-test" },
    );
    const events = [];
    for await (const event of stream) events.push(event);
    const reply = await stream.result();
    expect(events.filter((e) => e.type === "text_delta").map((e) => e.delta)).toEqual([
      "Working",
      " now.",
    ]);
    expect(reply.content).toEqual([
      { type: "thinking", thinking: "Plan internally" },
      { type: "text", text: "Working now." },
      {
        type: "toolCall",
        id: "native-call-17",
        name: "read_probe",
        arguments: { path: "report.txt" },
      },
    ]);
    expect(events.find((e) => e.type === "text_end")?.contentIndex).toBe(1);
    expect(reply.stopReason).toBe("toolUse");
    expect(reply.usage).toMatchObject({ input: 5, cacheRead: 7, output: 3, totalTokens: 15 });
    expect(requests).toHaveLength(1);
  });
});
