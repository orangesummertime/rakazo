import { AsyncLocalStorage } from "node:async_hooks";
import type { AgentRunRequest } from "@rakazo/adapter-kit";

type ModelRunScope = Pick<AgentRunRequest, "botId" | "threadId" | "runId" | "usageOperationKind">;
type ModelRunControl = (action: "cancel" | "suspend") => Promise<void>;
const scope = new AsyncLocalStorage<ModelRunScope>();
const operation = new AsyncLocalStorage<string>();
const controls = new Map<string, Map<string, ModelRunControl>>();

export function currentModelRun(): ModelRunScope | undefined {
  return scope.getStore();
}

/** Stable across worker checkpoint resumes; helpers without a run keep independent sessions. */
export function withModelRun<T>(run: ModelRunScope, work: () => T): T {
  return scope.run(run, work);
}

/** Provider-neutral lifecycle: stream handoff is neither cancellation nor worker suspension. */
export function registerModelRunControl(key: string, control: ModelRunControl): void {
  const run = currentModelRun();
  if (!run) return;
  let registered = controls.get(run.runId);
  if (!registered) {
    registered = new Map();
    controls.set(run.runId, registered);
  }
  registered.set(key, control);
}

export async function cancelModelRun(runId: string): Promise<void> {
  await Promise.all([...(controls.get(runId)?.values() ?? [])].map((control) => control("cancel")));
}

export async function releaseModelRun(runId: string): Promise<void> {
  const registered = controls.get(runId);
  controls.delete(runId);
  await Promise.all([...(registered?.values() ?? [])].map((control) => control("suspend")));
}

export function currentModelOperation(): string | undefined {
  return operation.getStore();
}
export function withModelOperation<T>(kind: string, work: () => T): T {
  return operation.run(kind, work);
}
