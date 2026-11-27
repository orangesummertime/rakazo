# Rakazo — production-custom flavor

This branch builds on upstream Rakazo **v0.14.0**. It contains the full production-tested custom runtime, not a separate reimplementation. The upstream `main` branch is left intact; this flavor lives on `production-custom`.

## What's different

- **Task acknowledgement follows real delivery.** A new task gets an opening understanding; subsequent model/tool continuations no longer repeatedly request the same opening after it has actually been published.
- **Responsive ongoing work.** User follow-ups, long-running shell work, progress delivery and steering remain connected to the original task rather than restarting it.
- **Durable tools and approvals.** Preserve original arguments, execution IDs, approvals and real effect receipts across pauses and recovery.
- **Live owner instructions and evidence.** Global rules refresh during a run; runtime-derived evidence helps distinguish an intended action, a tool result and a verified outcome.
- **Append-only model history and typed Mistral output.** Preserve supplied history/tool attribution, text and reasoning separately, including compatible-provider stream normalization.
- **Persistent browser extensions.** Per-profile `rakazo-extension install/list/uninstall` registration survives ordinary browser restarts; the browser launcher restores the registered extensions.
- **Official Mistral Vibe CLI provider.** Provider `mistral-vibe` uses the genuine, unmodified `vibe-app-server` from `mistral-vibe==3.1.4`. Pi remains the Rakazo tool executor and product runtime. No Magpie process or direct-completions shim is needed for this provider.

## Official Vibe CLI setup

Build the private native service from the repository root:

```sh
docker build -t rakazo-vibe-cli \
  packages/adapters/src/providers/cli-model/mistral-vibe
```

Run it on the application's private Docker network, with a persistent volume mounted at `/var/lib/model-cli`. Its internal WebSocket port is `3431`. Supply these environment variables **to the native service only**:

```dotenv
MISTRAL_API_KEY=YOUR_MISTRAL_KEY
MODEL_CLI_TRANSPORT_KEY=YOUR_PRIVATE_TRANSPORT_KEY
```

Supply the following to **both API and worker**. `vibe-cli` must resolve to that service on their shared private network; the transport key must match the native service's key:

```dotenv
MODEL_CLI_BASE_URL=ws://vibe-cli:3431
MODEL_CLI_API_KEY=YOUR_PRIVATE_TRANSPORT_KEY
PI_DEFAULT_PROVIDER=mistral-vibe
PI_DEFAULT_MODEL=deepseek-v4-1-flash-1017
```

The packaged catalog entry targets the model above; its availability depends on the connected Mistral account. Existing explicitly saved model-role/connection choices take precedence over deployment defaults: change the desired roles to `mistral-vibe` as well. Do not attach an old compatible-provider connection ID to the new native role. Future default-inheriting bots then use the deployment's new provider.

The native service persists sessions, original tool callbacks and executor receipts. A normal tool handoff is **not cancellation**. After a native-process interruption, recovery opens a new turn in the same native session with durable actual receipts; it does not claim to reattach a lost in-flight callback or re-execute a completed action. Preserve this state together with Rakazo's run/checkpoint/effect records during upgrades.

The target model supports native effort values `none`, `low`, `high`, `xhigh`, `max`. The catalog advertises those supported levels; Pi's normal upward clamp maps an existing `medium` request to `high`, and `minimal` to `low`, without reducing requested effort. `off` maps to native `none`.

Use upstream deployment documentation for the main application. This repository contains code and reusable instructions, not a hosted installation's credentials, chat history, browser profiles, or private deployment configuration.

## Acceptance for the initial flavor release

- 2,211 runtime/provider/model/owner regression tests passed; 28 skipped.
- Seven project type checks passed, with the final adapter changes rechecked separately.
- Five provider and eight durable-backend tests passed.
- Real Rakazo/native tests covered text, user images and tool screenshots, original tool execution and receipts, early-history recall, live instructions, cancellation, owner steering during a long shell task, approval pauses, process failure recovery and main/computer/main mode changes.
- Separate application containers exercised approval checkpoint recovery: zero effects before approval, one actual effect after resume, unchanged execution ID and correct history/result continuation. Production service health and shared routing were checked separately.

These are engineering results for the published runtime tree, not a substitute for each installation's client acceptance or a promise about upstream billing.

## Maintenance

`main` follows upstream. `production-custom` contains the reviewed flavor and release tags. Keep the upstream license and attribution. Small generally useful improvements can later be split into individual upstream PRs; this branch is not submitted upstream automatically.
