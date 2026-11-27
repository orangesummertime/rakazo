import type {
  Api,
  Model,
  MutableModels,
  Provider,
  SimpleStreamOptions,
  TranscriptContext,
} from "@earendil-works/pi-ai";
import { createProvider, lazyStream } from "@earendil-works/pi-ai";

import { MISTRAL_VIBE_MODEL_ID, MISTRAL_VIBE_PROVIDER_ID } from "./provider-id.js";

export { MISTRAL_VIBE_PROVIDER_ID } from "./provider-id.js";
export interface NativeVibeConnection {
  modelId: string;
  baseUrl: string;
}

export function nativeVibeModel(connection: NativeVibeConnection): Model<Api> {
  return {
    id: connection.modelId,
    name: `${connection.modelId} (official Vibe CLI)`,
    provider: MISTRAL_VIBE_PROVIDER_ID,
    api: "mistral-vibe-cli",
    baseUrl: connection.baseUrl,
    reasoning: true,
    thinkingLevelMap: {
      off: "none",
      minimal: null,
      low: "low",
      medium: null,
      high: "high",
      xhigh: "xhigh",
      max: "max",
    },
    input: ["text", "image"],
    contextWindow: 1_048_576,
    maxTokens: 65_536,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
  };
}

export function nativeVibeProvider(connection: NativeVibeConnection): Provider {
  const stream = (model: Model<Api>, context: TranscriptContext, options?: SimpleStreamOptions) =>
    lazyStream(model, async () => {
      const { streamNativeVibe } = await import("./stream.js");
      return streamNativeVibe(model, context, {
        ...options,
        apiKey: options?.apiKey ?? process.env.MODEL_CLI_API_KEY,
      });
    });
  return createProvider({
    id: MISTRAL_VIBE_PROVIDER_ID,
    name: "Mistral Vibe CLI",
    auth: {
      apiKey: {
        name: "Private CLI transport credential",
        resolve: async () => ({
          auth: { apiKey: process.env.MODEL_CLI_API_KEY },
          source: "private CLI transport",
        }),
      },
    },
    models: [nativeVibeModel(connection)],
    api: { stream, streamSimple: stream },
  });
}

export function registerNativeVibeProvider(
  models: MutableModels,
  connection: NativeVibeConnection,
) {
  models.setProvider(nativeVibeProvider(connection));
  return models;
}

/** Generic CLI transport settings configure all API/worker/catalog entry points equally. */
export function registerNativeVibeCatalog(
  models: MutableModels,
  env: NodeJS.ProcessEnv = process.env,
  includeUnconfigured = false,
) {
  const baseUrl = env.MODEL_CLI_BASE_URL?.trim();
  if (!baseUrl && !includeUnconfigured) return models;
  return registerNativeVibeProvider(models, {
    modelId:
      env.PI_DEFAULT_PROVIDER === MISTRAL_VIBE_PROVIDER_ID
        ? env.PI_DEFAULT_MODEL?.trim() || MISTRAL_VIBE_MODEL_ID
        : MISTRAL_VIBE_MODEL_ID,
    baseUrl: baseUrl ?? "",
  });
}
