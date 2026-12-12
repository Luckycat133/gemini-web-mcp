# HTTP execution modes

Both `/v1/messages` and `/v1/chat/completions` support streaming and ordinary responses with `execution_mode: auto|chat|task`. A request's value overrides `GEMINI_API_EXECUTION_MODE`; the default is `auto`. The chosen model and thinking level remain unchanged.

| Mode | Execution |
| --- | --- |
| `auto` | Chat first. Confirmed terminal generic failures with no images, tools or downstream output retain the 2/5/10-second Chat retries. When exhausted, recover through one same-model Task. A model in Chat retry cooldown can start directly through Task. |
| `chat` | Chat only, retaining its existing retry and cooldown behavior. |
| `task` | Start directly through Task. |

Unknown outcomes, cancellations, policy refusals, rate limits and turns with emitted output do not switch to Task. A Task is never restarted as a transport retry. No mode changes the requested model. The distinct model selector `auto` retains its existing Chat-only model-policy restriction; it is not silently replaced by Hydrogen to obtain Task support. Original MCP Chat, Task, media and research tools remain available.

## Task identity and complete results

Each HTTP Task turn submits one durable operation and observes the same `operation_id` until its complete answer Artifact is verified. A completed goal or a truncated preview is insufficient. Full answers retain virtual-tool XML and JSON beyond the 4,000-character preview limit. Only explicit final virtual-tool output becomes an API tool call; native Task actions and approval cards are not forwarded as caller tool calls.

A subsequent legitimate user/tool-result turn creates a new operation bound to the exact previous CID, RID and candidate, continuing the original Task conversation. It does not replay the old turn or create a replacement conversation. Account, model, thinking-level and identity checks apply to dispatch and result delivery.

Complete history, system instructions, virtual-tool definitions and all attachments are preserved. File bytes travel to the worker through its anonymous input pipe and are materialized in a private temporary directory; prompts and attachment contents do not enter SQLite or an ordinary request spool. A client disconnect does not kill an accepted worker or cause duplicate submission. Unknown work remains protected and recoverable by its original operation handle.

Task execution is **not native Temporary Chat**. HTTP leases own its retention and verified cleanup. Streaming auto requests do not promise a Temporary Chat header, because recovery may use Task. Native Task may use its existing authorized Gemini capabilities; choose explicit `chat` when only Chat execution is wanted.

## Response diagnostics

`/health` advertises `chat_only: false`, `automatic_transport_fallback: true` and `execution_modes: ["auto", "chat", "task"]`. `X-Gemini-Execution-Policy` identifies the requested policy. Non-streaming successful responses also identify the actual `X-Gemini-Execution-Mode`, native Temporary Chat status, and `X-Gemini-Operation-Id` for Task results. Recoverable Task errors retain the original operation ID rather than requesting another generation. Streaming errors retain that handle in their error message.

These modes do not guarantee upstream success. Final failures remain failures, including failed Tasks with a saved answer, incomplete file inventories and changed account evidence.

## Examples

Anthropic Chat only:

```json
{"model":"gemini-4-neon","execution_mode":"chat","max_tokens":1024,"messages":[{"role":"user","content":"Explain this code."}]}
```

OpenAI Task directly:

```json
{"model":"gemini-4-neon","execution_mode":"task","stream":true,"messages":[{"role":"user","content":"Analyze this code."}]}
```

Omit `execution_mode` to retain the default automatic recovery chain.
