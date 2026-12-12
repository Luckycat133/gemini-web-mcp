# HTTP execution modes

Both `/v1/messages` and `/v1/chat/completions` support streaming and ordinary responses with `execution_mode: auto|chat|task`. A request's value overrides `GEMINI_API_EXECUTION_MODE`; the default is `auto`. The gateway preserves the selected model. Choose `execution_mode=chat` if you need a specific thinking level. For Task, the gateway records the requested effort for compatibility and session matching. It cannot verify or guarantee the level Gemini uses.

| Mode | Execution |
| --- | --- |
| `auto` | Chat first. With Task available, retry a confirmed generic Chat failure once after 2 seconds, then try one Task with the same model. Without Task, use the Chat-only retry schedule. |
| `chat` | Chat only. Eligible failures retry after 2, 5 and 10 seconds. During cooldown a new request gets one attempt. |
| `task` | Start directly through Task. |

Unknown outcomes, cancellations, policy refusals, rate limits and turns with emitted output do not switch to Task. A Task is never restarted as a transport retry. No mode changes the requested model. The distinct model selector `auto` retains its existing Chat-only model-policy restriction; it is not silently replaced by Hydrogen to obtain Task support. Original MCP Chat, Task, media and research tools remain available.

## Returning to Chat

After the retry budget is exhausted, auto uses Task for that model for 120 seconds. A successful native Chat clears the cooldown early. During cooldown, a matching Task checkpoint can continue the original Task. On the next auto turn after cooldown, the gateway starts Chat from the full client-provided history and attachments, without sending a Task continuation token to Chat. Use explicit `task` for continued access to Task-only state, or `chat` when native Temporary Chat is required.

For native Chat, a verified failure marker is checked before sending text or tool events. The marker alone never authorizes a replay. In addition to the known English generation errors, known exact Chinese notices are eligible only with a marked terminal reply. A separate completion token must match the marked final candidate’s conversation, reply, candidate and text. Intervening status frames must preserve that identity. Unknown diagnostics and unmarked canned refusals surface as errors. HTTP 200 for a streaming response can still contain an error event.

## Task identity and complete results

Each HTTP Task turn submits one durable operation and observes the same `operation_id` until its complete answer Artifact is verified. A completed goal or a truncated preview is insufficient. Full answers retain virtual-tool XML and JSON beyond the 4,000-character preview limit. Only explicit final virtual-tool output becomes an API tool call; native Task actions and approval cards are not forwarded as caller tool calls.

A subsequent legitimate user/tool-result turn creates a new operation bound to the exact previous CID, RID and candidate, continuing the original Task conversation. It does not replay the old turn or create a replacement conversation. The gateway checks the account, model, requested effort and operation identity at dispatch and delivery. These checks compare local request records.

Complete history, system instructions, virtual-tool definitions and all attachments are preserved. File bytes travel to the worker through its anonymous input pipe and are materialized in a private temporary directory; prompts and attachment contents do not enter SQLite or an ordinary request spool. A client disconnect does not kill an accepted worker or cause duplicate submission. Unknown work remains protected and recoverable by its original operation handle.

Task execution is **not native Temporary Chat**. HTTP leases own its retention and verified cleanup. Streaming auto requests do not promise a Temporary Chat header, because recovery may use Task. Native Task may use its existing authorized Gemini capabilities; choose explicit `chat` when only Chat execution is wanted.

## Shared cleanup database

On opening the cleanup store, version 0.25.29 installs the SQLite trigger `preserve_http_task_cleanup_v1`. If a legacy MCP process tries to replace a pending or retained HTTP schedule with an immediate `gemini_run_task:repaired` cleanup, the database ignores that update. Normal expiration, HTTP cleanup retries and explicit cleanup continue to work. Existing deletion claims and completed deletions remain unchanged.

If an older process already claimed the conversation, the gateway can return HTTP 502 with `The Chat conversation could not be protected from cleanup.` The gateway stops before dispatching that continuation. Check the last tool result before resuming so a completed action is never repeated.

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
