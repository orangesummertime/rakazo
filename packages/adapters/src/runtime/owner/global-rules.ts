import { readFile } from "node:fs/promises";
import { ownerGlobalRulesPrompt } from "./global-rules.prompt.js";

export const GLOBAL_RULES_PATH = "/data/global-rules/RULES.md";

export async function loadGlobalRules(
  path = process.env.RAKAZO_GLOBAL_RULES_FILE || GLOBAL_RULES_PATH,
): Promise<string> {
  let rules: string;
  try {
    rules = await readFile(path, "utf8");
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return "";
    throw error;
  }
  if (!rules.trim()) return "";
  return ownerGlobalRulesPrompt(rules);
}
