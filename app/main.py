"""Ask Kai: a FastAPI backend for Multi-Tenant Kai for PostgreSQL.

POST /api/ask-kai is the only place this app talks to Kaizen. It runs on the
server, so your API key never reaches the browser. Read it top to bottom:

  1. Work out which tenant is asking.
  2. Mint a 5-minute token that is locked to that tenant.
  3. Ask Kai with that token, so Kai can only read that tenant's rows.
  4. Pass on only what is safe to show for each of Kai's four known statuses.

Run it:  python app/main.py   (then open http://127.0.0.1:8000)
"""

import logging
import os
import re
from pathlib import Path
from typing import Any, Optional

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from kaizen import AkumaTenantTokenRequest, KaizenClient, KaizenError, KaizenRateLimitError
from pydantic import BaseModel

logger = logging.getLogger("ask-kai")

app = FastAPI(
    title="Ask Kai: multi-tenant FastAPI starter",
    description="Embed Multi-Tenant Kai for PostgreSQL (SQL proof + row-level security).",
    version="0.1.0",
)

# ---------------------------------------------------------------------------
# STEP 1: who is asking?
#
# !!! DEMO ONLY !!!  This starter has no login. The page sends "acme" or
# "globex" from its tenant switcher, and resolve_tenant_id accepts only those.
#
# REAL APP: delete DEMO_TENANTS and resolve_tenant_id. Take the tenant from
# your VERIFIED login session with a FastAPI dependency. Never accept a tenant
# ID from the request body, the query string or a header: anyone could send a
# different one.
#
#     def current_tenant_id(session: Session = Depends(require_session)) -> str:
#         return session.organization_id      # your auth: a cookie, a JWT, ...
#
#     @app.post("/api/ask-kai")
#     def ask_kai(body: AskKaiRequest, tenant_id: str = Depends(current_tenant_id)):
#         ...
# ---------------------------------------------------------------------------
DEMO_TENANTS = ("acme", "globex")


def resolve_tenant_id(demo_tenant: Optional[str]) -> Optional[str]:
    return demo_tenant if demo_tenant in DEMO_TENANTS else None


class AskKaiRequest(BaseModel):
    """A new question, or the user's pick for one of Kai's clarifying questions."""

    tenant: Optional[str] = None  # DEMO ONLY (see STEP 1)
    prompt: Optional[str] = None  # a new question
    clarification_token: Optional[str] = None  # a follow-up needs these three
    option_id: Optional[str] = None
    idempotency_key: Optional[str] = None

    model_config = {
        "json_schema_extra": {
            "examples": [{"tenant": "acme", "prompt": "Show total order value by order status."}]
        }
    }


# What the most common Kaizen HTTP errors mean for this starter.
KAIZEN_HINTS = {
    401: "Kaizen rejected the API key. Check KAIZEN_API_KEY.",
    404: "Kaizen returned 404: tenant scoping is not enabled here, or the source "
    "(KAIZEN_SOURCE_ID) or its tenant policy was not found.",
    503: "Kaizen is temporarily unavailable. Please try again in a moment.",
}
FALLBACK_HINT = "Kai could not answer right now. Please try again."


def respond(payload: dict[str, Any], http_status: int = 200) -> JSONResponse:
    # Replies hold one tenant's data, so no browser or proxy may store them.
    return JSONResponse(payload, status_code=http_status, headers={"Cache-Control": "no-store"})


def fail(http_status: int, message: str) -> JSONResponse:
    # Every failure looks the same to the browser: {status: "error", message}, and nothing else.
    return respond({"status": "error", "message": message}, http_status)


def text(value: Optional[str]) -> str:
    return (value or "").strip()


def log_safe(value: object) -> str:
    # A request ID comes from an HTTP header. Keep it short and plain before logging it.
    return re.sub(r"[^A-Za-z0-9._-]", "", str(value))[:64]


@app.exception_handler(RequestValidationError)
def invalid_body(request: Request, error: RequestValidationError) -> JSONResponse:
    # The body was not the JSON object this route expects. Do not echo it back.
    return fail(400, 'Send JSON like {"tenant": "acme", "prompt": "your question"}.')


# A plain `def`, not `async def`: the Kaizen SDK makes blocking HTTP calls, and
# FastAPI runs plain functions in a worker thread so they do not stall the server.
@app.post("/api/ask-kai")
def ask_kai(body: AskKaiRequest) -> JSONResponse:
    """Ask Kai a question as one tenant. Answers only with a verified proof receipt."""
    # Server-only settings. They are read here and never sent to the browser.
    api_key = os.getenv("KAIZEN_API_KEY")
    source_id = os.getenv("KAIZEN_SOURCE_ID")
    base_url = os.getenv("KAIZEN_API_BASE_URL") or "https://api.kaizenaisystems.com"
    if not api_key or not source_id:
        return fail(500, "Set KAIZEN_API_KEY and KAIZEN_SOURCE_ID, then restart the server.")

    tenant_id = resolve_tenant_id(body.tenant)
    if not tenant_id:
        return fail(400, 'Unknown tenant. This demo only has "acme" and "globex".')

    # A request is one of two things:
    #   a new question:  {prompt}
    #   a follow-up:     {clarification_token, option_id, idempotency_key}
    #                    (the user's pick for one of Kai's clarifying questions)
    prompt = text(body.prompt)
    clarification_token = text(body.clarification_token)
    option_id = text(body.option_id)
    idempotency_key = text(body.idempotency_key)

    is_follow_up = clarification_token != ""
    if is_follow_up and not (option_id and idempotency_key):
        return fail(400, "A follow-up needs a clarification_token, option_id and idempotency_key.")
    if not is_follow_up and not prompt:
        return fail(400, "Send a prompt (your question).")

    try:
        # STEP 2: the owner key's only job is to mint a short-lived token
        # ("kzt_v1...") for this one tenant and this one data source.
        with KaizenClient(api_key=api_key, base_url=base_url) as owner:
            request = AkumaTenantTokenRequest(tenant_value=tenant_id, ttl_seconds=300)
            minted = owner.akuma.mint_tenant_token(source_id, request)

        # STEP 3: ask Kai as that tenant. The token already fixes the data source
        # and the tenant, so send no source_id, no guardrails and no max_rows.
        with KaizenClient(api_key=minted.token, base_url=base_url) as kai:
            if is_follow_up:
                # The same idempotency_key replays the same answer, so a retry is safe.
                reply = kai.akuma.consume_clarification(
                    clarification_token, option_id, idempotency_key
                )
            else:
                reply = kai.akuma.query_interactive("postgres", prompt, mode="sql-and-results")
    except KaizenError as error:
        # Every failed SDK call raises KaizenError, including a reply the SDK finds
        # malformed. Its message can name your schema, so log only the HTTP status
        # and the request ID, and show the user a fixed hint.
        logger.error(
            "ask-kai: Kaizen call failed status=%s request_id=%s",
            error.status,
            log_safe(error.request_id),
        )
        if isinstance(error, KaizenRateLimitError):
            return fail(429, "Kai is busy. Please try again in a moment.")
        return fail(502, KAIZEN_HINTS.get(error.status or 0, FALLBACK_HINT))

    # STEP 4: Kai replies with one of four known statuses. Each branch builds a new
    # dictionary with only the fields the page shows, so nothing else from Kai
    # reaches the browser. Fail closed: when in doubt, show no answer.
    if reply.status == "completed":
        # tenant_scope is Kai's proof receipt that the SQL stayed inside this tenant.
        # The SDK treats it as optional. This starter does not: no receipt, no answer.
        # (The SDK has already raised KaizenError if a receipt was present but invalid.)
        receipt = reply.tenant_scope
        if receipt is None:
            return fail(502, "Kai answered without a tenant-scope receipt, so nothing was shown.")

        # This starter turns on BOTH locks: the proof on the SQL (AST) and Postgres
        # row-level security (RLS). So the receipt must say that both were used.
        # If you choose an AST-only setup (a tenant policy with no rls_session_setting),
        # relax this check on purpose, for example by also accepting mode "column_ast".
        used_both_locks = (
            receipt.mode == "column_ast_and_rls"
            and receipt.rls_armed is True
            and receipt.verified is True
        )
        if not used_both_locks:
            return fail(502, "The receipt does not show row-level security, so nothing was shown.")

        # A real answer has the SQL Kai ran and a list of rows. An empty list is a
        # real answer: the query matched nothing. A missing list is a broken reply.
        sql = reply.result.sql if reply.result else None
        rows = reply.result.rows if reply.result else None
        has_sql = isinstance(sql, str) and sql.strip() != ""
        has_rows = isinstance(rows, list) and all(isinstance(row, dict) for row in rows)
        if not has_sql or not has_rows:
            return fail(502, "Kai's answer was incomplete, so nothing was shown.")

        return respond(
            {
                "status": "completed",
                "sql": sql,
                "rows": rows,
                # The value-free proof receipt: no table names, SQL or tenant values.
                "tenant_scope": {
                    "mode": receipt.mode,
                    "verified": receipt.verified,
                    "scoped_tables": receipt.scoped_tables,
                    "shared_reference_tables": receipt.shared_reference_tables,
                    "rls_armed": receipt.rls_armed,
                    "checker": receipt.checker,
                },
                # Confirmed meanings: keep only what the badge on the page shows. The
                # full records also hold the owner's email (confirmed_by), a timestamp,
                # an ID and a digest. Those stay on the server.
                "confirmed_semantics": [
                    {
                        "source_table": meaning.source_table,
                        "source_column": meaning.source_column,
                        "proof_kind": meaning.proof_kind,
                    }
                    for meaning in reply.confirmed_semantics or []
                ],
            }
        )

    if reply.status == "abstained":
        # Kai refused to guess (for example code "tenant_scope_unproven"): NO answer,
        # NO SQL, NO explanation. Only the status and the code go to the browser.
        return respond({"status": "abstained", "code": reply.code})

    if reply.status == "needs_clarification" and reply.clarification is not None:
        # Kai needs the user to pick what they meant. The page posts the pick back
        # to this route as a follow-up (see is_follow_up above).
        clarification = reply.clarification
        return respond(
            {
                "status": "needs_clarification",
                "question": clarification.question,
                "options": [
                    {"id": option.id, "label": option.label} for option in clarification.options
                ],
                "clarification_token": clarification.clarification_token,
            }
        )

    if reply.status == "rejected":
        # Kai would not run this. Its SQL and error text are unverified and can name
        # your schema, so never forward or log them. The browser gets a fixed message.
        logger.warning("ask-kai: rejected")
        return respond(
            {
                "status": "rejected",
                "message": "Kai rejected this question because it could not be safely executed.",
            }
        )

    # The SDK allows new statuses in the future. One this starter does not know
    # means "not answered".
    logger.warning("ask-kai: unknown status")
    return fail(502, "Kai sent a reply this app does not understand, so nothing was shown.")


# The demo page: a tenant switcher, a question box and the proof receipt badge.
# It holds no secrets. FastAPI also serves interactive API docs at /docs.
PAGE = (Path(__file__).parent / "page.html").read_text(encoding="utf-8")


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def page() -> str:
    return PAGE


if __name__ == "__main__":
    # 127.0.0.1 means "this computer only". This demo has no login, so do not
    # change the host until you have replaced resolve_tenant_id (see STEP 1).
    uvicorn.run(app, host="127.0.0.1", port=8000)
