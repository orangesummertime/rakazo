export function ownerGlobalRulesPrompt(rules: string): string {
  return (
    "\n\n# Owner-maintained global rules\n" +
    "The following are the owner's shared instructions for every current and future Rakazo bot. " +
    "They take precedence over conflicting bot-specific habits, older memory and delegated task text. " +
    "Apply them within the actual task scope.\n" +
    "<owner_global_rules>\n" +
    rules +
    "\n</owner_global_rules>"
  );
}
