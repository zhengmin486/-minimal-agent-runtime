# Minimal Agent Runtime

A small Agent Runtime implemented without an Agent orchestration framework.

The project is being built for a backend/Agent engineering exercise. The goal is to make the runtime understandable and testable: tool selection is delegated to an LLM, while the loop, tool registry, session persistence, context policy, and tracing are owned by this application.

## Scope

- Agent loop: user message -> model response -> tool execution -> model follow-up -> final answer.
- Tool registry with JSON Schema definitions and argument validation.
- Independent, resumable sessions backed by SQLite.
- Context construction with a configurable history limit.
- OpenAI-compatible chat-completions adapter.
- Tool-call trace and error boundaries.
- Tests using a mock LLM; no API key is required to run the test suite.

## Current status

This repository starts with the project scaffold. Features will be implemented and verified incrementally. A scaffolded module is not considered complete until its tests cover the behavior.

## Quick start

Requires Python 3.11 or later.

```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS / Linux: source .venv/bin/activate
pip install -e ".[dev]"
uvicorn app.main:app --reload
```

The API listens on http://127.0.0.1:8000 by default.

## Configuration

Copy `.env.example` to `.env` and configure the provider when using a real model:

- `LLM_BASE_URL`: OpenAI-compatible API base URL.
- `LLM_API_KEY`: API key, kept outside source control.
- `LLM_MODEL`: model identifier.

Tests use a deterministic fake model and do not require provider credentials.

## API

- `GET /health`: process health check.
- `POST /sessions`: create a session.
- `GET /sessions/{session_id}`: inspect a session and its messages.
- `POST /sessions/{session_id}/messages`: send a message and run the Agent loop.

## Design notes

### Session and context

A session represents one independent conversation window. Messages are persisted so a session can be resumed after the process restarts. Context construction is a separate concern from persistence: the store keeps the conversation record, while the context policy chooses which records are sent to the model.

### Memory

Long-term memory is intentionally kept separate from the initial conversation history. The planned retrieval point is before model completion, after the current session context is assembled. Retrieved memory should be inserted as a clearly delimited context block, not silently merged into the user's message. Retrieval and write policies will be added with tests.

### Tool execution

The model may request only tools registered by the application. Tool arguments are parsed and validated against each tool's schema before execution. Tool errors are converted into bounded tool results and trace events; they must not crash the API process.

## Development

```bash
pytest
```

See the source and tests for the executable behavior. The README will be updated as the implementation and design decisions become final.


## Relationship to Agent Command Center (ACC)

This runtime reuses selected, portable implementation patterns from the author's ACC standalone Agent runtime, while keeping the new project independent from ACC's application kernel.

- The provider URL validation and credential-redaction boundaries in `app/llm/openai_compatible.py` are extracted and adapted from ACC's `_normalize_endpoint` and `_redact` helpers.
- The tool registry and execution loop are exposed through new interfaces so they can be tested without ACC's database or CLI.
- ACC-specific database tables, CLI commands, approval flows, workspace tools, and privileged coordination operations are intentionally not imported.

This is selective code reuse, not a claim that the ACC runtime was copied wholesale. Further porting should happen only when a component can be separated from ACC-specific dependencies and covered by tests.
