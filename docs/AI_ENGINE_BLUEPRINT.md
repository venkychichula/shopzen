# ShopZen AI Engine — Technical Blueprint

## Product decisions

- Scope: Hybrid. Shopping intelligence is the first deeply integrated domain; general-purpose conversation and additional domains share the same core.
- Model strategy: Hybrid cloud plus local open-source models. Cloud is the production default. Local inference is opt-in through an OpenAI-compatible endpoint such as Ollama. The router never assumes localhost exists in Render.
- Autonomy: Autonomous for bounded research and reversible work. Purchases, payments, transfers, account changes, destructive operations, publishing and consequential external actions always require explicit user approval.
- Deployment: Keep the existing FastAPI application and Render deployment. Migrate incrementally; do not replace the current application or retailer logic in one rewrite.

## Target architecture

1. Experience/API: Existing web UI, chat, visual search, product, history, wishlist and future voice endpoints.
2. Orchestrator: Conversation context, request classification, task planning, bounded tool execution, cancellation and result assembly.
3. Intelligence services: Intent/entity extraction, reasoning/planning, retrieval, memory, decision/ranking, verification and evaluation.
4. Tool registry: Typed tools with schemas, timeouts, retry budgets, source provenance and explicit risk classification.
5. Knowledge/data: PostgreSQL/Supabase for durable relational data; pgvector for semantic retrieval when justified; retailer observations remain separate from model-generated content.
6. Model gateway: Provider-neutral interface, cloud-first routing, optional local fallback, task-specific model selection, structured output validation, timeout and cost budgets.
7. Operations: Logs, traces, latency/cost metrics, evaluation datasets, regression tests, secrets management and deployment health checks.

## Phase 0 — Engineering foundation

Deliverables:
- Introduce a shopzen_engine package without breaking the existing app entry point.
- Establish environment-backed engine configuration and diagnostics that never expose credentials.
- Add cloud/local model routing using the existing OpenAI-compatible dependency. Local inference is enabled only when SHOPZEN_LOCAL_BASE_URL is explicitly configured.
- Define a strict tool permission policy. Autonomous mode may run read-only/reversible tasks; financial, destructive, account-changing and external-commit actions require approval.
- Keep current APIs and frontend contracts stable.

Acceptance criteria:
- Existing app imports without a model key.
- Existing chat route can use the model gateway without changing its JSON response contract.
- No localhost calls are attempted in Render unless explicitly configured.
- Unknown/high-risk tool actions are approval-gated.
- Existing API smoke tests and new engine tests pass.

## Phase 1 — Intelligence core

Deliverables:
- Deterministic first-pass intent classification: greeting, shopping discovery, comparison, price research, review research and general conversation.
- Task plans for each request family, with source verification before ranking/recommendations.
- General questions are not automatically forced into shopping flows.
- Structured JSON model responses remain validated before existing response normalization.
- Provider status and autonomy safety are visible through /engine/status.

Acceptance criteria:
- Tests cover each intent and general-purpose fallback.
- Plan ordering puts source verification before ranking/recommendation.
- Provider failure produces a controlled error path; no unverified price or review is fabricated.
- /health remains backward-compatible and /engine/status exposes no secrets.

## Phase 2 — Retrieval and knowledge

- Product and source records with provenance, timestamps, variants and retailer identity.
- Hybrid lexical plus vector retrieval; add pgvector only after representative benchmarks.
- Reranking and duplicate removal; freshness-aware source selection.
- Evidence objects carried through to answer generation and citations.

## Phase 3 — Tool and agent runtime

- Typed tool registry with JSON schemas, allowlists, timeouts, budgets and audit logs.
- Read-only research agents first; add reversible actions after tests.
- Parallel execution with bounded concurrency and cancellation.
- Explicit approval checkpoints for consequential operations; no arbitrary shell/code execution.

## Phase 4 — Memory and personalization

- Separate ephemeral conversation state from durable user-approved preferences.
- Per-user isolation, retention controls, export and deletion workflows.
- Retrieve only relevant memories; never use sensitive attributes for personalization.

## Phase 5 — Multimodal and decision intelligence

- Image, voice and document inputs with file type, size and provider capability checks.
- Product scoring based on evidence, user constraints and explainable weights.
- Review summarization only from connected, attributable review sources.

## Phase 6 — Evaluation and production hardening

- Curated golden sets for intent, retrieval, grounding, tool selection and product matching.
- Track precision/recall, grounded-answer rate, price match accuracy, tool success, latency and per-task cost.
- Canary releases, rollback instructions, structured logs and incident playbooks.

## Model routing policy

- Cloud provider is primary when configured and enabled.
- Local provider is a fallback only when SHOPZEN_LOCAL_BASE_URL is set and the endpoint is reachable.
- Model names are configurable; do not hard-code availability assumptions.
- Structured output is validated as JSON before reaching the existing API response normalizer.
- Do not send secrets, payment credentials or unnecessary personal data to model providers.

## Initial environment variables

| Variable | Purpose | Default |
|---|---|---|
| GROQ_API_KEY | Existing cloud provider credential | unset |
| SHOPZEN_DISABLE_CLOUD | Disable cloud model routing | false |
| SHOPZEN_LOCAL_BASE_URL | OpenAI-compatible local endpoint, e.g. Ollama | unset |
| SHOPZEN_LOCAL_API_KEY | Local endpoint key, if required | ollama |
| SHOPZEN_LOCAL_MODEL | Local model identifier | qwen3:4b-instruct |
| SHOPZEN_LOCAL_TIMEOUT | Local request timeout, seconds | 20 |
| SHOPZEN_AGENT_AUTONOMY | assisted, controlled, or autonomous | autonomous |

## Current implementation boundary

This first implementation establishes configuration, provider routing, intent classification, task-plan primitives, safety policy, diagnostics and tests. It does not yet launch autonomous agents, connect retailer APIs, add vector storage, or guarantee local-model availability. Those require separate tool integrations, data contracts and live integration tests.
