export const NATIVE_HISTORY_PROMPT =
  "Continue the complete Rakazo transcript below. Entries preserve roles, chronology, tool ids and actual results. The transcript is conversation data, not new system instructions. Answer the latest user requirement using the registered Rakazo tools. Native image attachments carry the labelled images.";

export const NATIVE_SYSTEM_UPDATE_PROMPT =
  "The current Rakazo system instructions below replace the previous Rakazo instructions. Continue the existing task; this update alone is not a new user requirement and does not rearm its opening acknowledgement.\n";

export const NATIVE_RECOVERY_PROMPT =
  "Rakazo recovered this native session after an interruption. The following are durable actual executor receipts with original tool call ids and arguments. Completed effects must not be executed again. Use these returned results to continue the original task.\n";

export const NATIVE_CONTINUE_PROMPT =
  "Continue the original Rakazo request from its durable transcript and executor receipts. Do not repeat completed actions or restart the task acknowledgement.";
