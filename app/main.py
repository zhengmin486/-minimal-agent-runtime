from __future__ import annotations

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from app.agent.context import ContextBuilder
from app.agent.runtime import AgentRuntime, MaxToolRoundsExceeded
from app.agent.session_store import SQLiteSessionStore, SessionNotFoundError
from app.core.config import Settings
from app.llm.openai_compatible import (
    LLMConfigurationError,
    LLMRequestError,
    OpenAICompatibleClient,
)
from app.observability.trace import LoggingTrace
from app.tools.builtin import create_default_registry


class CreateSessionResponse(BaseModel):
    session_id: str
    created_at: str


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=20_000)


class ChatResponse(BaseModel):
    session_id: str
    reply: str


def create_app(
    llm_client=None,
    database_path: str | None = None,
) -> FastAPI:
    settings = Settings.from_env()
    sessions = SQLiteSessionStore(database_path or settings.database_path)
    llm = llm_client or OpenAICompatibleClient(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        model=settings.llm_model,
    )
    runtime = AgentRuntime(
        llm=llm,
        sessions=sessions,
        tools=create_default_registry(),
        context_builder=ContextBuilder(settings.max_context_messages),
        trace=LoggingTrace(),
        max_tool_rounds=settings.max_tool_rounds,
    )

    app = FastAPI(
        title="Minimal Agent Runtime",
        version="0.1.0",
        description="A small Agent Runtime with explicit tool, session and context boundaries.",
    )
    app.state.sessions = sessions
    app.state.runtime = runtime

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/sessions", response_model=CreateSessionResponse, status_code=201)
    def create_session() -> CreateSessionResponse:
        session = sessions.create_session()
        return CreateSessionResponse(
            session_id=session["id"],
            created_at=session["created_at"],
        )

    @app.get("/sessions/{session_id}")
    def get_session(session_id: str) -> dict:
        session = sessions.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        return {
            "session_id": session["id"],
            "created_at": session["created_at"],
            "messages": sessions.get_messages(session_id),
        }

    @app.post("/sessions/{session_id}/messages", response_model=ChatResponse)
    def send_message(session_id: str, request: ChatRequest) -> ChatResponse:
        if sessions.get_session(session_id) is None:
            raise HTTPException(status_code=404, detail="Session not found")
        try:
            reply = runtime.run(session_id, request.message)
        except LLMConfigurationError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except LLMRequestError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except MaxToolRoundsExceeded as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except SessionNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Session not found") from exc
        return ChatResponse(session_id=session_id, reply=reply)


    return app


app = create_app()
