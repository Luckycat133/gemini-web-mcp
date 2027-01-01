# Live Gemini Web compatibility canary

The live canary is a separate, opt-in GitHub Actions workflow for detecting
Gemini Web transport and parser drift. Pull-request CI, unit tests, package
smokes, and release verification remain offline and never require Gemini
credentials.

## Safety boundary

The workflow runs only when all of these controls are true:

1. the repository variable `GEMINI_LIVE_CANARY_ENABLED` is `true`;
2. the repository variable `GEMINI_LIVE_CANARY_DEDICATED_ACCOUNT` is `true`;
3. a manual run confirms `run_live`, or the opt-in weekly schedule fires;
4. the job enters the `gemini-live-canary` GitHub environment.

Use a dedicated test account. Reverse-engineered Gemini Web access can trigger
account restrictions and must not use a personal or production account. Store
`GEMINI_PSID`, `GEMINI_PSIDTS`, and optionally `GEMINI_PSIDCC` as secrets in the
`gemini-live-canary` environment. Never store Cookie values as repository
variables, workflow inputs, artifacts, logs, or issue text.

The canary executes only the 21 read-only contracts centralized in
`WEB_FEATURE_PROBE_CONTRACTS`. It additionally requires an explicitly supplied
`GEMINI_PSID` in the effective environment. Missing or inconsistent credentials
must never fall back to the currently signed-in account. Install this standalone
process without the optional browser extras: the supported SDK may discover
local browser cookies internally even when core browser autoload is off. The
canary refuses an environment where `browser-cookie3` is available. The workflow
uses `.[dev]`, passes secrets only to the canary step, disables both browser
autoload and refresh, and owns its own temporary SDK cache and transport manager.
It verifies the initialized transport's actual PSID matches the dedicated
account before and after each probe. The SDK may negotiate an anonymous session
during initialization, but a guest or different-account transport cannot reach
the capability probes. Probe calls never request a retry; timeout, authorization
failure, rate limiting, an SDK API exception or a closed transport stops later
probes rather than letting the SDK reopen the connection. It does not create chats, scheduled
actions, Notebooks, media, or other account artifacts; its teardown retires only
its own transport and never resets ordinary sessions or their remote cleanup.

## Diagnostic contract

Every runnable diagnostic writes an atomic, private report validated by
`compatibility/live-canary-report.schema.json` and separately checked against the
official read-only registry. A complete report requires all 21 distinct probes
before it can be healthy or degraded; no/partial, contradictory, or mixed-account
evidence cannot establish recovery. The historical schema also supports bounded
non-canary cohort records; the additional official validation prevents treating
those as dedicated canary evidence. A user-supplied schema adds restrictions and
never replaces the canonical schema; external schema references are rejected.
The allowlisted fields are:

- repository commit and trigger;
- installed Python, project, `gemini-webapi`, `mcp`, and `mcp-types` versions,
  alongside their reviewed supported ranges;
- Gemini Web locale and the observed deployment-label format when the initialized
  client exposes valid bounded values; unknown labels are omitted;
- capability key, RPC id, source path, parser, HTTP status, reject code, body
  count, terminal state, and parser stage;
- stable sanitized error code and allowlisted exception class name (unknown
  exception types and arbitrary package local-version labels are omitted).

The report never includes raw Web responses, exception messages, Cookie values,
session identifiers, chat text, titles, URLs, account identifiers, or generated
content. The workflow's issue publisher builds Markdown from the same explicit
allowlist instead of serializing the whole report.

Probe outcomes have distinct meanings:

| Outcome | Meaning | Workflow result |
|---|---|---|
| `available` / `empty` | RPC envelope and registered parser are compatible | healthy |
| `unavailable` | Gemini returned an RPC rejection, commonly account/region capability gating | degraded, non-failing |
| `envelope_drift` | response envelope is unreadable, oversized, missing, or has ambiguous matching bodies | failing drift |
| `parser_drift` | the registered parser did not explicitly accept the body (changed shape, rejected/unknown status or exception) | failing drift |
| `transport_failed` | initialization, HTTP, timeout, or network path failed | failing operational result |

The envelope classification uses the core parser's decoded evidence: multiple
matching bodies are ambiguous, and an RPC rejection remains distinct from a
transport error. The current core DTO does not expose all raw frame identities
or invalid trailing fragments; the canary does not add another wire parser or
claim to detect every malformed frame the dependency may discard.

Before uploading, the workflow independently reopens the private report,
validates its schema, official identities, counts, status, commit/trigger,
freshness and actual step outcome. Missing or inconsistent evidence is replaced
with a bounded failure receipt where possible; an unverified artifact is never
uploaded. A failing result opens or comments on the single issue titled
`[live-canary] Gemini Web compatibility drift`. Only a later complete healthy or
degraded run with a successful verification and artifact upload may close it.
The issue publisher uses a checked Markdown projection rather than reading
arbitrary JSON from a failed process. The sanitized JSON artifact is retained for
14 days.

## Dependency matrix and evidence

`compatibility/upstream-matrix.json` is the reviewed machine-readable support
matrix. Offline tests ensure its dependency requirements match `pyproject.toml`.
The report records the versions actually installed in each run, so an issue can
identify the exact dependency/Web build/locale/RPC/parser boundary involved.

`fixture_verified` means the code path passed synthetic offline contracts. A
`live_verified` value of `false` means that the repository change itself did not
observe a dedicated account. Do not convert expected routing or fixture results
into a claim of live backend behavior; the workflow artifact is the live
evidence.

## Local checks

This command proves the refusal path and does not access Gemini:

```bash
python scripts/run_live_canary.py --output /tmp/gemini-web-canary.json
```

A maintainer may run the live path only in a separate non-browser environment
(for example, an isolated venv with `pip install -e ".[dev]"`, not `.[all,dev]`),
with a dedicated account and all three controls. Do not use an ordinary shared
MCP runtime environment:

```bash
export GEMINI_LIVE_CANARY_ENABLED=true
export GEMINI_LIVE_CANARY_DEDICATED_ACCOUNT=true
export GEMINI_PSID="<dedicated-account secret>"
python scripts/run_live_canary.py \
  --allow-live-account \
  --output /tmp/gemini-web-canary.json \
  --repository-commit "$(git rev-parse HEAD)"
```

Run the offline canary contracts with:

```bash
python -m pytest -q tests/test_live_canary.py tests/test_canary_evidence_lifecycle.py tests/test_ci_contracts.py
```

The live canary is reported separately from release and PR gates. A disabled
workflow is not evidence of compatibility, and a missing live observation must
remain explicit in release notes.

An explicitly authorized local workflow may record narrower live evidence, but
it is not an official canary unless the account is documented as dedicated and
all canary gates are used. Record such runs as bounded observations, list every
untested workflow, retain generated resource IDs for cleanup, and do not change
the workflow's skipped/not-run status. The 2026-08-08 example is recorded in
[live UI coverage](./live-ui-coverage.md#2026-08-08-targeted-live-mcp-evidence).
