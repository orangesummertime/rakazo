import { ACK_FIRST_INSTRUCTION } from "./acknowledgement-first.prompt.js";

export { ACK_FIRST_INSTRUCTION } from "./acknowledgement-first.prompt.js";

import type { AgentTool } from "@earendil-works/pi-agent-core";

export const ACK_FIRST_MARKER = "[rakazo:acknowledge-before-action]";
export type AcknowledgementState = { version: 1; pending: boolean };

export function acknowledgementFirst(
  initialInstructions: string,
  userMessagingAvailable = false,
  saved?: AcknowledgementState,
  runSignal?: AbortSignal,
  initiallyRequired = true,
) {
  let enabled = userMessagingAvailable || initialInstructions.includes(ACK_FIRST_MARKER);
  let pending = enabled && (saved?.version === 1 ? saved.pending : initiallyRequired);
  let generation = 0;
  return {
    refresh(instructions: string) {
      const next = userMessagingAvailable || instructions.includes(ACK_FIRST_MARKER);
      if (next && !enabled) {
        pending = true;
        generation++;
      }
      enabled = next;
    },
    newUserMessage() {
      if (enabled) {
        pending = true;
        generation++;
      }
    },
    snapshot(): AcknowledgementState {
      return { version: 1, pending };
    },
    instruction() {
      return enabled && pending ? ACK_FIRST_INSTRUCTION : "";
    },
    wrap(tool: AgentTool): AgentTool {
      return {
        ...tool,
        execute: async (id, args, signal, onUpdate) => {
          runSignal?.throwIfAborted();
          signal?.throwIfAborted();
          const acknowledgement =
            tool.name === "message_user" ||
            (tool.name === "use_tool" &&
              (args as Record<string, unknown>)?.name === "message_user");
          if (enabled && pending && !acknowledgement) {
            return {
              content: [
                {
                  type: "text" as const,
                  text: "This action has NOT executed. First call message_user with your understanding of this user request and your approach, then retry this action. No additional user approval is required.",
                },
              ],
              details: { acknowledgementRequired: true, executed: false },
            };
          }
          const started = generation;
          const result = await tool.execute(id, args, signal, onUpdate);
          const outcome = result as {
            isError?: boolean;
            details?: {
              error?: unknown;
              isError?: boolean;
              ok?: boolean;
              posted?: boolean;
              note?: string;
            };
          };
          if (
            acknowledgement &&
            started === generation &&
            !outcome.isError &&
            outcome.details?.error == null &&
            !outcome.details?.isError &&
            outcome.details?.ok !== false &&
            outcome.details?.posted === true &&
            !/not posted/i.test(outcome.details?.note ?? "")
          )
            pending = false;
          return result;
        },
      };
    },
  };
}
