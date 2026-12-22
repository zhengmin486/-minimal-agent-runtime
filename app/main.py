from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.agent.approvals import (
    ApprovalNotFoundError,
    ApprovalStateError,
    ApprovalStore,
)
from app.agent.context import ContextBuilder
from app.agent.memory import SQLiteMemoryStore
from app.agent.runtime import (
    AgentRuntime,
    MaxToolRoundsExceeded,
    NoPendingApprovalError,
    PendingApprovalError,
)
from app.agent.session_store import SQLiteSessionStore, SessionNotFoundError
from app.core.config import Settings
from app.llm.base import LLMConfigurationError, LLMRequestError
from app.llm.openai_compatible import OpenAICompatibleClient
from app.observability.trace import CompositeTrace, LoggingTrace, SQLiteTraceStore
from app.tools.builtin import create_default_registry


class CreateSessionRequest(BaseModel):
    user_id: str = Field(default="default", min_length=1, max_length=128)


class CreateSessionResponse(BaseModel):
    session_id: str
    user_id: str
    created_at: str
    updated_at: str


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=20_000)


class ChatResponse(BaseModel):
    session_id: str
    reply: str
    stop_reason: str
    tool_rounds: int
    trace_id: str
    approval_id: str | None = None


class MemoryCreateRequest(BaseModel):
    content: str = Field(min_length=1, max_length=4000)


class ApprovalDecisionRequest(BaseModel):
    approved: bool
    approver: str = Field(default="user", min_length=1, max_length=128)


class ApprovalDecisionResponse(BaseModel):
    approval_id: str
    status: str
    decided_by: str | None = None
    decided_at: str | None = None


def create_app(
    llm_client=None,
    database_path: str | None = None,
    workspace_root: str | None = None,
) -> FastAPI:
    settings = Settings.from_env()
    db_path = database_path or settings.database_path
    sessions = SQLiteSessionStore(db_path)
    memory = SQLiteMemoryStore(db_path)
    approvals = ApprovalStore(db_path)
    trace_store = SQLiteTraceStore(db_path)
    trace = CompositeTrace(LoggingTrace(), trace_store)
    llm = llm_client or OpenAICompatibleClient(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        model=settings.llm_model,
        timeout=settings.llm_timeout,
        max_retries=settings.llm_max_retries,
    )
    runtime = AgentRuntime(
        llm=llm,
        sessions=sessions,
        tools=create_default_registry(
            database_path=db_path,
            memory_store=memory,
            workspace_root=workspace_root or settings.workspace_root,
        ),
        context_builder=ContextBuilder(
            max_messages=settings.max_context_messages,
            max_tokens=settings.max_context_tokens,
        ),
        trace=trace,
        memory=memory,
        memory_top_k=settings.memory_top_k,
        max_tool_rounds=settings.max_tool_rounds,
        approvals=approvals,
        approval_ttl_seconds=settings.approval_ttl_seconds,
    )

    app = FastAPI(
        title="Minimal Agent Runtime",
        version="0.3.0",
        description=(
            "A small Agent Runtime with explicit tool, session, memory, "
            "context, approval and trace boundaries."
        ),
    )
    app.state.sessions = sessions
    app.state.memory = memory
    app.state.approvals = approvals
    app.state.trace_store = trace_store
    app.state.runtime = runtime

    def chat_response(session_id: str, result) -> ChatResponse:
        return ChatResponse(
            session_id=session_id,
            reply=result.reply,
            stop_reason=result.stop_reason,
            tool_rounds=result.tool_rounds,
            trace_id=result.trace_id,
            approval_id=result.approval_id,
        )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/sessions", response_model=CreateSessionResponse, status_code=201)
    def create_session(
        request: CreateSessionRequest | None = None,
    ) -> CreateSessionResponse:
        user_id = request.user_id if request is not None else "default"
        session = sessions.create_session(user_id=user_id)
        return CreateSessionResponse(
            session_id=session["id"],
            user_id=session["user_id"],
            created_at=session["created_at"],
            updated_at=session["updated_at"],
        )

    @app.get("/sessions")
    def list_sessions(user_id: str | None = None) -> dict:
        items = sessions.list_sessions(user_id=user_id)
        return {
            "sessions": [
                {
                    "session_id": item["id"],
                    "user_id": item["user_id"],
                    "created_at": item["created_at"],
                    "updated_at": item["updated_at"],
                }
                for item in items
            ]
        }

    @app.get("/sessions/{session_id}")
    def get_session(session_id: str) -> dict:
        session = sessions.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        return {
            "session_id": session["id"],
            "user_id": session["user_id"],
            "created_at": session["created_at"],
            "updated_at": session["updated_at"],
            "pending": session.get("pending_state"),
            "messages": sessions.get_messages(session_id),
        }

    @app.delete("/sessions/{session_id}", status_code=204)
    def delete_session(session_id: str) -> Response:
        if not sessions.delete_session(session_id):
            raise HTTPException(status_code=404, detail="Session not found")
        return Response(status_code=204)

    @app.post("/sessions/{session_id}/messages", response_model=ChatResponse)
    def send_message(session_id: str, request: ChatRequest) -> ChatResponse:
        if sessions.get_session(session_id) is None:
            raise HTTPException(status_code=404, detail="Session not found")
        try:
            result = runtime.run(session_id, request.message)
        except PendingApprovalError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LLMConfigurationError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except LLMRequestError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except MaxToolRoundsExceeded as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except SessionNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Session not found") from exc
        return chat_response(session_id, result)

    @app.post("/sessions/{session_id}/resume", response_model=ChatResponse)
    def resume_session(session_id: str) -> ChatResponse:
        if sessions.get_session(session_id) is None:
            raise HTTPException(status_code=404, detail="Session not found")
        try:
            result = runtime.resume(session_id)
        except NoPendingApprovalError as exc:
            raise HTTPException(
                status_code=409,
                detail="Session has no pending approval to resume",
            ) from exc
        except ApprovalNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Approval not found") from exc
        except ApprovalStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LLMConfigurationError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except LLMRequestError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except SessionNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Session not found") from exc
        return chat_response(session_id, result)

    @app.get("/sessions/{session_id}/approvals")
    def list_session_approvals(session_id: str) -> dict:
        if sessions.get_session(session_id) is None:
            raise HTTPException(status_code=404, detail="Session not found")
        return {
            "session_id": session_id,
            "approvals": [
                record.to_dict()
                for record in approvals.list_for_session(session_id)
            ],
        }

    @app.post(
        "/approvals/{approval_id}/decision",
        response_model=ApprovalDecisionResponse,
    )
    def decide_approval(
        approval_id: str,
        request: ApprovalDecisionRequest,
    ) -> ApprovalDecisionResponse:
        try:
            record = approvals.decide(
                approval_id,
                approved=request.approved,
                approver=request.approver,
            )
        except ApprovalNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Approval not found") from exc
        except ApprovalStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        trace.emit(
            "approval.decided",
            trace_id=record.trace_id,
            session_id=record.session_id,
            approval_id=record.id,
            approved=request.approved,
            approver=request.approver,
        )
        return ApprovalDecisionResponse(
            approval_id=record.id,
            status=record.status,
            decided_by=record.decided_by,
            decided_at=record.decided_at,
        )

    @app.get("/sessions/{session_id}/traces")
    def list_session_traces(
        session_id: str,
        trace_id: str | None = None,
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict:
        if sessions.get_session(session_id) is None:
            raise HTTPException(status_code=404, detail="Session not found")
        events = trace_store.list_events(
            session_id=session_id,
            trace_id=trace_id,
            limit=limit,
        )
        return {"session_id": session_id, "events": events}

    @app.get("/users/{user_id}/memories")
    def list_memories(user_id: str) -> dict:
        items = memory.list(user_id=user_id)
        return {
            "user_id": user_id,
            "memories": [
                {"id": item.id, "content": item.content, "metadata": item.metadata}
                for item in items
            ],
        }

    @app.post("/users/{user_id}/memories", status_code=201)
    def create_memory(user_id: str, request: MemoryCreateRequest) -> dict:
        memory_id = memory.save(request.content, user_id=user_id)
        return {"id": memory_id, "user_id": user_id, "content": request.content}

    # Minimal debug console: a single self-contained HTML file, no build step.
    # Mounted last so it never shadows the API routes above.
    static_dir = Path(__file__).resolve().parent.parent / "static"
    if static_dir.is_dir():
        app.mount(
            "/static",
            StaticFiles(directory=str(static_dir)),
            name="static",
        )

        @app.get("/", include_in_schema=False)
        def console() -> FileResponse:
            return FileResponse(static_dir / "index.html")

    return app


app = create_app()
