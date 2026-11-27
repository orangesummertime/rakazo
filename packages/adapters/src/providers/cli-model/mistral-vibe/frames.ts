import { createHash, randomUUID } from "node:crypto";
import type { Api, Model, SimpleStreamOptions, TranscriptContext } from "@earendil-works/pi-ai";
import { clampThinkingLevel, getCurrentSystemPrompt, getCurrentTools } from "@earendil-works/pi-ai";
import { currentModelOperation, currentModelRun } from "../../../runtime/pi/pi-model-run-scope.js";
import {
  NATIVE_CONTINUE_PROMPT,
  NATIVE_HISTORY_PROMPT,
  NATIVE_RECOVERY_PROMPT,
  NATIVE_SYSTEM_UPDATE_PROMPT,
} from "./native.prompt.js";

type Block =
  | { type: "text"; text: string }
  | {
      type: "image";
      attachment: { source: { kind: "inline"; data: string }; alias: string; mimeType: string };
    };
const hash = (value: unknown) => createHash("sha256").update(JSON.stringify(value)).digest("hex");
const text = (value: string): Block => ({ type: "text", text: value });

/** Preserve every supplied entry; image bytes travel as genuine native attachments. */
export function nativeVibeRequest(
  model: Model<Api>,
  context: TranscriptContext,
  options: SimpleStreamOptions,
) {
  const results: Array<{ id: string; output: unknown }> = [];
  const callIds = new Map<string, string>();
  const messages = context.messages.map((message, index) => {
    const images: Block[] = [];
    const entry = { ...message };
    if (message.role === "assistant") {
      for (const block of message.content) {
        if (block.type === "toolCall") {
          callIds.set(
            block.id,
            (block as typeof block & { providerCallId?: string }).providerCallId ?? block.id,
          );
        }
      }
    }
    if (message.role === "toolResult") {
      results.push({
        id: callIds.get(message.toolCallId) ?? message.toolCallId,
        output: { content: message.content, isError: message.isError },
      });
    }
    if ("content" in entry && Array.isArray(entry.content)) {
      // The labelled lossless archive keeps non-image records and original tool arguments.
      entry.content = entry.content.map((part, partIndex) => {
        if (part.type !== "image") return part;
        const alias = `entry-${index}-image-${partIndex}`;
        images.push(text(`Image ${alias} belongs to transcript entry ${index}:`), {
          type: "image",
          attachment: {
            source: { kind: "inline", data: part.data },
            alias,
            mimeType: part.mimeType,
          },
        });
        return { type: "text", text: `[Native image attachment: ${alias}]` };
      }) as typeof entry.content;
    }
    return { identity: hash([index, message]), blocks: [text(JSON.stringify(entry)), ...images] };
  });
  const system = getCurrentSystemPrompt(context.messages);
  const tools = getCurrentTools(context.messages).map((tool) => ({
    name: tool.name,
    description: tool.description,
    parameters: tool.parameters,
  }));
  const operation = currentModelOperation();
  const activeRun = currentModelRun();
  const run =
    !operation || operation === (activeRun?.usageOperationKind ?? "answer") ? activeRun : undefined;
  const sessionKey = run
    ? hash([run.botId, run.threadId, run.runId, model.provider, model.id])
    : randomUUID();
  const stepId = hash([model.id, options.reasoning, system, tools, context.messages]);
  if (messages.length) messages[0]!.blocks.unshift(text(NATIVE_HISTORY_PROMPT));
  return {
    type: "step",
    token: options.apiKey,
    sessionKey,
    stepId,
    model: model.id,
    thinking: (() => {
      const level = clampThinkingLevel(model, options.reasoning ?? "off");
      return model.thinkingLevelMap?.[level] ?? level;
    })(),
    contextWindow: model.contextWindow,
    system,
    tools,
    messages,
    results,
    systemUpdate: [text(NATIVE_SYSTEM_UPDATE_PROMPT + system)],
    recovery: [text(NATIVE_RECOVERY_PROMPT + JSON.stringify(results))],
    continue: [text(NATIVE_CONTINUE_PROMPT)],
  };
}
