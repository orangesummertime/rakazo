import type {
  Api,
  AssistantMessage,
  JsonObject,
  Model,
  SimpleStreamOptions,
  TranscriptContext,
} from "@earendil-works/pi-ai";
import { createAssistantMessageEventStream } from "@earendil-works/pi-ai";
import WebSocket from "ws";
import { registerModelRunControl } from "../../../runtime/pi/pi-model-run-scope.js";
import { reportModelStreamActivity } from "../../../runtime/pi/stream/pi-runtime-stream.js";
import { nativeVibeRequest } from "./frames.js";

interface NativeResponse {
  type: "handoff" | "complete" | "error" | "text" | "thinking" | "activity";
  error?: string;
  text?: string;
  thinking?: string;
  nativeSessionId?: string;
  usage?: Record<string, number>;
  calls?: Array<{ callId: string; name: string; input: JsonObject }>;
}

export function streamNativeVibe(
  model: Model<Api>,
  context: TranscriptContext,
  options: SimpleStreamOptions = {},
) {
  const stream = createAssistantMessageEventStream();
  const output: AssistantMessage = {
    role: "assistant",
    api: model.api,
    provider: model.provider,
    model: model.id,
    content: [],
    timestamp: Date.now(),
    stopReason: "stop",
    usage: {
      input: 0,
      output: 0,
      cacheRead: 0,
      cacheWrite: 0,
      totalTokens: 0,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
    },
  };
  void (async () => {
    let socket: WebSocket | undefined;
    try {
      options.signal?.throwIfAborted();
      const request = nativeVibeRequest(model, context, options);
      registerModelRunControl(request.sessionKey, (action) =>
        nativeVibeControl(model.baseUrl, {
          type: action,
          token: request.token,
          sessionKey: request.sessionKey,
        }),
      );
      stream.push({ type: "start", partial: output });
      let textSoFar = "";
      let textIndex: number | undefined;
      let thinkingSoFar = "";
      let thinkingIndex: number | undefined;
      const appendThinking = (thinking: string) => {
        if (!thinking.startsWith(thinkingSoFar))
          throw new Error("Native reasoning changed after delivery");
        const delta = thinking.slice(thinkingSoFar.length);
        if (!delta) return;
        if (thinkingIndex === undefined) {
          thinkingIndex = output.content.length;
          output.content.push({ type: "thinking", thinking: "" });
          stream.push({ type: "thinking_start", contentIndex: thinkingIndex, partial: output });
        }
        const block = output.content[thinkingIndex]!;
        if (block.type !== "thinking") throw new Error("Invalid native reasoning block");
        block.thinking = thinking;
        thinkingSoFar = thinking;
        stream.push({
          type: "thinking_delta",
          contentIndex: thinkingIndex,
          delta,
          partial: output,
        });
      };
      const appendText = (text: string) => {
        if (!text.startsWith(textSoFar)) throw new Error("Native CLI text changed after delivery");
        const delta = text.slice(textSoFar.length);
        if (!delta) return;
        if (textIndex === undefined) {
          textIndex = output.content.length;
          output.content.push({ type: "text", text: "" });
          stream.push({ type: "text_start", contentIndex: textIndex, partial: output });
        }
        const block = output.content[textIndex]!;
        if (block.type !== "text") throw new Error("Native text must precede its tool handoff");
        block.text = text;
        textSoFar = text;
        stream.push({ type: "text_delta", contentIndex: textIndex, delta, partial: output });
      };
      const response = await new Promise<NativeResponse>((resolve, reject) => {
        socket = new WebSocket(model.baseUrl, { maxPayload: 0 });
        let settled = false;
        const stop = () => {
          socket?.close();
          reject(options.signal?.reason ?? new Error("Model request aborted"));
        };
        options.signal?.addEventListener("abort", stop, { once: true });
        const cleanup = () => options.signal?.removeEventListener("abort", stop);
        socket.once("open", () => socket!.send(JSON.stringify(request)));
        socket.once("error", (error) => {
          cleanup();
          reject(error);
        });
        socket.once("close", () => {
          cleanup();
          if (!settled)
            reject(new Error("Native CLI bridge disconnected before its durable response"));
        });
        socket.on("message", (raw) => {
          try {
            const value = JSON.parse(raw.toString()) as NativeResponse;
            if (value.type === "activity") {
              reportModelStreamActivity(options.signal);
              return;
            }
            if (value.type === "thinking") {
              appendThinking(value.thinking ?? "");
              return;
            }
            if (value.type === "text") {
              appendText(value.text ?? "");
              return;
            }
            settled = true;
            cleanup();
            resolve(value);
          } catch (error) {
            cleanup();
            reject(error);
          }
        });
      });
      if (response.type === "error") throw new Error(response.error);
      appendThinking(response.thinking ?? "");
      if (thinkingIndex !== undefined)
        stream.push({
          type: "thinking_end",
          contentIndex: thinkingIndex,
          content: thinkingSoFar,
          partial: output,
        });
      appendText(response.text ?? "");
      if (textSoFar)
        stream.push({
          type: "text_end",
          contentIndex: textIndex!,
          content: textSoFar,
          partial: output,
        });
      for (const call of response.calls ?? []) {
        const contentIndex = output.content.length;
        const toolCall = {
          type: "toolCall" as const,
          id: call.callId,
          name: call.name.replace(/^rakazo\./, ""),
          arguments: call.input,
        };
        output.content.push(toolCall);
        stream.push({ type: "toolcall_start", contentIndex, partial: output });
        stream.push({ type: "toolcall_end", contentIndex, toolCall, partial: output });
      }
      const usage = response.usage ?? {};
      output.usage.input = Math.max(0, (usage.inputTokens ?? 0) - (usage.cachedInputTokens ?? 0));
      output.usage.cacheRead = usage.cachedInputTokens ?? 0;
      output.usage.output = usage.outputTokens ?? 0;
      output.usage.totalTokens = output.usage.input + output.usage.cacheRead + output.usage.output;
      output.stopReason = response.type === "handoff" ? "toolUse" : "stop";
      stream.push({ type: "done", reason: output.stopReason, message: output });
    } catch (error) {
      output.stopReason = options.signal?.aborted ? "aborted" : "error";
      output.errorMessage = error instanceof Error ? error.message : String(error);
      stream.push({ type: "error", reason: output.stopReason, error: output });
    } finally {
      // A model-stream handoff is NOT a native-turn cancellation. The bridge retains it.
      socket?.close();
      stream.end();
    }
  })();
  return stream;
}

/** A separate control connection can interrupt a native turn while its model stream waits. */
function nativeVibeControl(url: string, message: object): Promise<void> {
  return new Promise((resolve, reject) => {
    const socket = new WebSocket(url);
    let settled = false;
    socket.once("open", () => socket.send(JSON.stringify(message)));
    socket.once("error", reject);
    socket.once("close", () => {
      if (!settled) reject(new Error("Native CLI control disconnected"));
    });
    socket.once("message", (raw) => {
      settled = true;
      const value = JSON.parse(raw.toString()) as NativeResponse;
      socket.close();
      if (value.type === "error") reject(new Error(value.error));
      else resolve();
    });
  });
}
