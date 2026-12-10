import asyncio
import json
import uuid
import time
from collections.abc import Mapping

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models.schemas import ChatCompletionRequest, ChatCompletionResponse
from app.services.account_pool import pool
from app.services import direct_client
from app.services.request_log import RequestTrace, log_outcome
from app.services.qoder_client import resolve_model_level
from app.services.model_catalog import is_free_model
from app.services.conversation_affinity import derive_conversation_key
from app.services.quota_service import (
    looks_like_quota_error,
    looks_like_model_queue,
    looks_like_rate_limit,
    looks_like_transient_stream_error,
    parse_model_queue,
    queue_retry_delay,
)

router = APIRouter(tags=["chat"])

MAX_SWAP_ATTEMPTS = 3
# In-process retries for a 10605 before handing the backpressure to the client.
MAX_QUEUE_RETRIES = 2


def _queue_busy_message(message: str, queue: dict | None) -> str:
    """Client-facing text for an unresolvable 10605.

    The raw upstream text reads ``upstream status 403: {"code":"10605",...}``.
    Forwarding it verbatim is actively harmful: clients classify failures by
    *substring-matching the message*, not only by HTTP status. DSH's
    ``classifyPiAiError`` tests ``/\\b(?:401|403)\\b/`` **before** its 429 rule,
    so the literal "403" inside the payload made a retryable capacity error look
    like ``AUTH`` — the turn aborted with "API 密钥无效" and no retry.

    So the message is rebuilt without the misleading 403 and states the actual
    condition (transient capacity) plus, when known, the server's own hint.
    """
    parts = ["upstream model capacity unavailable (10605)"]
    if isinstance(queue, dict):
        if queue.get("modelKey"):
            parts.append(f"model={queue['modelKey']}")
        if queue.get("subCode"):
            parts.append(f"reason={queue['subCode']}")
        if queue.get("queueCount") is not None:
            parts.append(f"queued_ahead={queue['queueCount']}")
    parts.append("this is transient backpressure, not an authentication failure")
    return "; ".join(parts)


def _queue_busy_error(message: str, queue: dict | None) -> HTTPException:
    """Build the client-facing error for an unresolvable 10605.

    A model queue is transient upstream backpressure, so it must NOT surface as
    403: the OpenAI SDK maps 403 to PermissionDeniedError, DSH reports that to
    the agent loop as failure code ``AUTH``, and the turn dies as if the
    credentials were bad. 429 keeps it retryable and lets the SDK back off.

    ``Retry-After`` carries the server's own wait. The message is sanitised by
    ``_queue_busy_message`` so a client that classifies on message text cannot
    mistake it for an auth error (see that function).
    """
    delay = queue_retry_delay(queue)
    return HTTPException(
        status_code=429,
        detail=_queue_busy_message(message, queue),
        headers={"Retry-After": str(int(round(delay)))},
    )


def classify_chat_error(message: str, error_scope: str | None = None) -> str:
    """Classify an error by the component whose health it represents."""
    normalized = (message or "").strip().casefold()
    normalized_scope = (error_scope or "").strip().casefold()
    if normalized_scope == "infrastructure" or normalized.startswith("signer unavailable") or normalized.startswith("signer unavailable:"):
        return "infrastructure"
    if looks_like_model_queue(message):
        return "model_queue"
    # Probe-generated queue error from /direct_client: "model queued (10605)"
    if "model queued" in normalized and "10605" in normalized:
        return "model_queue"
    if normalized_scope == "quota" or looks_like_quota_error(message):
        return "quota"
    # Session blocked (416) is a transient server-side throttle, not an
    # account failure — don't penalize the account with mark_failure.
    if "416" in normalized and "session blocked" in normalized:
        return "infrastructure"
    if looks_like_rate_limit(message):
        return "infrastructure"
    return "account"


# Transport failures to the upstream host, as distinct from local infrastructure
# faults (signer errors, decoding errors). The distinction matters because a
# transport fault is worth another account or another attempt while a local fault
# is not. `direct_client` formats these as "upstream request failed: <Type>: ..."
# via `_describe_exception`, so match on the exception type names it can emit.
_UPSTREAM_TRANSPORT_MARKERS = (
    "upstream request failed",
    "writetimeout",
    "readtimeout",
    "connecttimeout",
    "pooltimeout",
    "remoteprotocolerror",
    "connecterror",
    "readerror",
    "writeerror",
    "remotedisconnected",
    "protocolerror",
)


def is_upstream_transport_failure(message: str) -> bool:
    """True when the failure was the hop to the infer host, not our own stack.

    Deliberately narrow: a signer error or a local decode failure is a
    infrastructure fault and must keep surfacing as 503 without burning more
    attempts on a different account.
    """
    normalized = (message or "").strip().casefold()
    if "signer" in normalized or "decode" in normalized or "base64" in normalized:
        return False
    return any(marker in normalized for marker in _UPSTREAM_TRANSPORT_MARKERS)


def _client_session_id(headers: Mapping[str, str]) -> str | None:
    """Read the stable conversation id emitted by OpenCode.

    OpenCode supplies both headers.  Prefer the explicit session header and
    validate it before allowing it into the signed Qoder request.
    """
    for header_name in ("x-session-id", "x-session-affinity"):
        session_id = direct_client.normalize_session_id(headers.get(header_name))
        if session_id:
            return session_id
    return None


def _openai_chunk(chunk_id: str, model: str, created: int, delta: dict, finish_reason: str | None = None, usage: dict | None = None) -> str:
    payload = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage:
        payload["usage"] = usage
    return f"data: {json.dumps(payload)}\n\n"


def _openai_error_chunk(message: str, error_kind: str) -> str:
    """Structured OpenAI error frame — not a fake completion with finish_reason stop."""
    error_type = {
        "quota": "insufficient_quota",
        "model_queue": "server_error",
        "infrastructure": "server_error",
        "account": "api_error",
    }.get(error_kind, "server_error")
    payload = {
        "error": {
            "message": message,
            "type": error_type,
            "code": error_kind,
        }
    }
    return f"data: {json.dumps(payload)}\n\n"


def _resolve_level(requested: str) -> str:
    """Model comes from the request, not the account. Every account can serve
    every model in the Qoder pool."""
    if requested and requested.lower() != "auto":
        resolved = resolve_model_level(requested)
        if resolved != "auto":
            return resolved
    return "auto"


def _merge_tool_call_fragments(
    accumulator: dict[int, dict],
    fragments: list[dict],
) -> None:
    """Assemble OpenAI streaming tool-call deltas for a JSON response."""
    for position, fragment in enumerate(fragments):
        index = fragment.get("index", position)
        if not isinstance(index, int):
            index = position
        current = accumulator.setdefault(
            index,
            {
                "id": "",
                "type": "function",
                "function": {"name": "", "arguments": ""},
            },
        )
        fragment_id = fragment.get("id")
        if isinstance(fragment_id, str) and fragment_id:
            if not current["id"]:
                current["id"] = fragment_id
            elif fragment_id != current["id"]:
                current["id"] += fragment_id
        if fragment.get("type"):
            current["type"] = fragment["type"]
        function = fragment.get("function") or {}
        name = function.get("name")
        if isinstance(name, str) and name:
            if not current["function"]["name"]:
                current["function"]["name"] = name
            elif name != current["function"]["name"]:
                current["function"]["name"] += name
        arguments = function.get("arguments")
        if isinstance(arguments, str) and arguments:
            current["function"]["arguments"] += arguments


def _finalize_tool_calls(accumulator: dict[int, dict]) -> list[dict]:
    calls: list[dict] = []
    for index in sorted(accumulator):
        call = accumulator[index]
        if not call["id"]:
            call["id"] = f"call_{uuid.uuid4().hex[:20]}"
        calls.append(call)
    return calls


@router.post("/v1/chat/completions")
async def chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    messages_dicts = [m.model_dump() for m in body.messages]
    session_id = _client_session_id(request.headers)
    # Account stickiness key: an explicit client session wins, otherwise a hash
    # of the conversation prefix. See conversation_affinity for the caveat.
    conversation_key = derive_conversation_key(session_id, messages_dicts)
    tried_ids: set[int] = set()
    model_level = _resolve_level(body.model)
    trace = RequestTrace("openai", model_level)
    free_model = is_free_model(model_level)

    for _ in range(MAX_SWAP_ATTEMPTS):
        account = await pool.get_next_account(
            db,
            exclude_ids=tried_ids,
            free_model=free_model,
            conversation_key=conversation_key,
        )
        if not account:
            break

        tried_ids.add(account.id)
        account_id = account.id
        pat_token = account.pat_token
        machine_id = account.machine_id
        machine_token = account.machine_token
        machine_type = account.machine_type
        machine_code = account.machine_code
        leased = True
        trace.set_account(account)
        label = getattr(account, "name", None) or f"#{account.id}"
        trace.emit("info", f"started · {label}", phase="start")

        def start_gen():
            return direct_client.run_infer(
                pat_token,
                model_level,
                messages_dicts,
                body.tools,
                body.reasoning_effort,
                body.fast,
                body.context_window,
                body.max_tokens,
                session_id,
                tool_choice=body.tool_choice,
                machine_id=machine_id,
                machine_token=machine_token,
                machine_type=machine_type,
                machine_code=machine_code,
            )

        try:
            if body.stream:
                gen = start_gen()
                queue_attempts = 0
                # Probe the first event before committing the SSE stream so an
                # upstream error (403, etc.) surfaces with its real status instead
                # of a 200 OK with [error] text buried in the body.
                try:
                    first = await gen.__anext__()
                except StopAsyncIteration:
                    first = {"type": "error", "message": "empty upstream response"}

                # Flaky connection drop on the very first event — retry once.
                if first.get("type") == "error" and looks_like_transient_stream_error(first.get("message", "")):
                    trace.emit("info", f"transient stream drop — retrying in 1s: {first.get('message', '')[:120]}", phase="retry")
                    await asyncio.sleep(1)
                    gen = start_gen()
                    try:
                        first = await gen.__anext__()
                    except StopAsyncIteration:
                        first = {"type": "error", "message": "empty upstream response"}

                # 10605 = transient upstream backpressure. Live free-tier traffic
                # always reports isQueued=true (with queueCount=0 and
                # serviceAvailable=false), so gating the retry on isQueued=false
                # made this branch dead for the exact condition users hit. Retry
                # up to MAX_QUEUE_RETRIES times, honouring the server's own
                # retryAfterSeconds, then surface 429 rather than 403.
                if first.get("type") == "error" and classify_chat_error(first.get("message", ""), first.get("error_scope")) == "model_queue":
                    queue = parse_model_queue(first.get("message", ""))
                    # Try another PAT before sleeping on this one. A 10605 with
                    # serviceAvailable=false means this account cannot serve the
                    # model right now — another account in the pool often can, and
                    # a swap costs one request where the in-place retry costs
                    # 30-60s and usually fails again. The last candidate falls
                    # through to the retry below so a genuine pool-wide capacity
                    # dip still gets its backoff before surfacing 429.
                    if len(tried_ids) < MAX_SWAP_ATTEMPTS:
                        trace.emit("warn", "model queued (10605) — swapping account", phase="swap", outcome="queue")
                        continue
                    if queue_attempts < MAX_QUEUE_RETRIES:
                        queue_attempts += 1
                        delay = queue_retry_delay(queue)
                        trace.emit("info", f"model queued (10605) — retrying in {delay:.0f}s (attempt {queue_attempts}/{MAX_QUEUE_RETRIES})", phase="retry")
                        await asyncio.sleep(delay)
                        gen = start_gen()
                        try:
                            first = await gen.__anext__()
                        except StopAsyncIteration:
                            first = {"type": "error", "message": "empty upstream response"}
                    if first.get("type") == "error" and classify_chat_error(first.get("message", ""), first.get("error_scope")) == "model_queue":
                        queue = parse_model_queue(first.get("message", ""))
                        trace.emit("warn", f"model queued: {first.get('message', '')[:200]}", phase="error", outcome="queue")
                        raise _queue_busy_error(first.get("message", "model unavailable"), queue)

                if first.get("type") == "error":
                    msg = first.get("message", "upstream error")
                    error_kind = classify_chat_error(msg, first.get("error_scope"))
                    if error_kind == "infrastructure":
                        # A transport failure on the way to the upstream
                        # (WriteTimeout / RemoteProtocolError / ReadTimeout) is
                        # not a local infrastructure problem: the signer worked,
                        # the request was built, and only the hop to *.qoder.sh
                        # broke. Returning 503 there gives the client no retry
                        # at all, which is how a 2-second hiccup surfaced as a
                        # dead turn. Swap accounts instead while candidates
                        # remain; the last one still surfaces the 503.
                        if is_upstream_transport_failure(msg) and len(tried_ids) < MAX_SWAP_ATTEMPTS:
                            trace.emit("warn", f"upstream transport failure — swapping account: {msg[:120]}", phase="swap", outcome="infra")
                            continue
                        trace.emit("error", f"local infrastructure error: {msg[:200]}", phase="error", outcome=log_outcome(error_kind, msg))
                        raise HTTPException(status_code=first.get("status") or 503, detail=msg)
                    if error_kind == "model_queue":
                        # 10605: model queued upstream — don't fail the account.
                        # Reached only when the bounded retry above is exhausted.
                        trace.emit("warn", f"model queued: {msg[:200]}", phase="error", outcome="queue")
                        raise _queue_busy_error(msg, parse_model_queue(msg))
                    if error_kind == "quota":
                        trace.emit("warn", "quota exceeded, swapping account", phase="swap", outcome="quota")
                        await pool.mark_quota_exceeded(account_id)
                        continue  # auto-swap to the next account
                    trace.emit("error", f"upstream error: {msg[:200]}", phase="error", outcome="account")
                    await pool.mark_failure(account_id, msg)
                    raise HTTPException(status_code=first.get("status") or 502, detail=msg)

                leased = False  # ownership moves to the SSE response
                return _sse_response(
                    trace,
                    body.model or model_level,
                    gen,
                    first,
                )

            queue_attempts = 0
            transient_retried = False
            queue_swap = False
            while True:
                final_text = ""
                final_thinking = ""
                final_reasoning_signature = ""
                final_reasoning_item: dict | None = None
                final_tool_call_fragments: dict[int, dict] = {}
                final_function_call: dict = {}
                tool_call_chunks = 0
                final_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
                final_finish_reason: str | None = None
                error_msg = None
                error_status = None
                error_scope = None

                async for event in start_gen():
                    if event["type"] == "text":
                        trace.mark_first_token()
                        final_text += event["text"]
                    elif event["type"] == "thinking":
                        trace.mark_first_token()
                        final_thinking += event["thinking"]
                    elif event["type"] == "reasoning_signature":
                        final_reasoning_signature += event["signature"]
                    elif event["type"] == "reasoning_item":
                        final_reasoning_item = event["reasoning_item"]
                    elif event["type"] == "tool_calls":
                        tool_call_chunks += 1
                        _merge_tool_call_fragments(
                            final_tool_call_fragments,
                            event["tool_calls"],
                        )
                    elif event["type"] == "function_call":
                        fragment = event["function_call"]
                        if fragment.get("name"):
                            final_function_call["name"] = (
                                final_function_call.get("name", "") + fragment["name"]
                            )
                        if fragment.get("arguments"):
                            final_function_call["arguments"] = (
                                final_function_call.get("arguments", "")
                                + fragment["arguments"]
                            )
                    elif event["type"] == "done":
                        u = event.get("usage") or {}
                        final_finish_reason = event.get("finish_reason")
                        final_usage = {
                            "prompt_tokens": u.get("prompt_tokens", 0),
                            "completion_tokens": u.get("completion_tokens", 0),
                            "total_tokens": u.get("total_tokens", 0),
                            "credits": u.get("credits") or u.get("total_credits") or 0.0,
                        }
                    elif event["type"] == "error":
                        error_msg = event["message"]
                        error_status = event.get("status")
                        error_scope = event.get("error_scope")

                # Flaky mid-stream connection drop — retry once before failing.
                if error_msg is not None and looks_like_transient_stream_error(error_msg) and not transient_retried:
                    transient_retried = True
                    trace.emit("info", f"transient stream drop — retrying in 1s: {error_msg[:120]}", phase="retry")
                    await asyncio.sleep(1)
                    continue

                # 10605 = transient upstream backpressure. Retry in-process up to
                # MAX_QUEUE_RETRIES times, honouring the server's own
                # retryAfterSeconds, then surface 429 rather than 403 (see
                # _queue_busy_error for why 403 breaks the client).
                if error_msg is not None and classify_chat_error(error_msg, error_scope) == "model_queue":
                    queue = parse_model_queue(error_msg)
                    # Same reasoning as the streaming branch: swap to another PAT
                    # rather than burning 30-60s on an account that just said it
                    # cannot serve the model. Only the last candidate retries.
                    if len(tried_ids) < MAX_SWAP_ATTEMPTS:
                        trace.emit("warn", "model queued (10605) — swapping account", phase="swap", outcome="queue")
                        queue_swap = True
                        break
                    if queue_attempts < MAX_QUEUE_RETRIES:
                        queue_attempts += 1
                        delay = queue_retry_delay(queue)
                        trace.emit("info", f"model queued (10605) — retrying in {delay:.0f}s (attempt {queue_attempts}/{MAX_QUEUE_RETRIES})", phase="retry")
                        await asyncio.sleep(delay)
                        continue
                    trace.emit("warn", f"model queued: {error_msg[:200]}", phase="error", outcome="queue")
                    raise _queue_busy_error(error_msg, queue)
                break

            if queue_swap:
                # 10605 on this account: release it and let the outer loop pick
                # another PAT. The lease is returned by the finally block below.
                continue

            if error_msg is not None:
                error_kind = classify_chat_error(error_msg, error_scope)
                if error_kind == "infrastructure":
                    if is_upstream_transport_failure(error_msg) and len(tried_ids) < MAX_SWAP_ATTEMPTS:
                        trace.emit("warn", f"upstream transport failure — swapping account: {error_msg[:120]}", phase="swap", outcome="infra")
                        queue_swap = True
                        break
                    trace.emit("error", f"local infrastructure error: {error_msg[:200]}", phase="error", outcome=log_outcome(error_kind, error_msg))
                    raise HTTPException(status_code=error_status or 503, detail=error_msg)
                if error_kind == "quota":
                    trace.emit("warn", "quota exceeded, swapping account", phase="swap", outcome="quota")
                    await pool.mark_quota_exceeded(account_id)
                    continue  # auto-swap to the next account
                trace.emit("error", f"upstream error: {error_msg[:200]}", phase="error", outcome="account")
                await pool.mark_failure(account_id, error_msg)
                raise HTTPException(status_code=error_status or 502, detail=error_msg)

            await pool.mark_success(
                account_id,
                final_usage.get("completion_tokens", 0),
                final_usage.get("credits") or 0.0,
            )
            final_tool_calls = _finalize_tool_calls(final_tool_call_fragments)
            trace.emit(
                "info", "completion ok",
                phase="done",
                outcome="ok",
                prompt_tokens=final_usage.get("prompt_tokens", 0),
                completion_tokens=final_usage.get("completion_tokens", 0),
                total_tokens=final_usage.get("total_tokens", 0),
                thinking_chars=len(final_thinking),
                tool_calls=len(final_tool_calls),
                finish_reason=final_finish_reason,
                credits=final_usage.get("credits", 0),
            )

            message: dict = {"role": "assistant", "content": final_text}
            if final_thinking:
                message["reasoning_content"] = final_thinking
            if final_reasoning_signature:
                # Keep both spellings: Qoder streams `signature`, while its native
                # history representation calls the same value this longer name.
                message["signature"] = final_reasoning_signature
                message["reasoning_content_signature"] = final_reasoning_signature
            if final_reasoning_item is not None:
                message["reasoning_item"] = final_reasoning_item
            if final_tool_calls:
                message["tool_calls"] = final_tool_calls
            if final_function_call:
                message["function_call"] = final_function_call

            return ChatCompletionResponse(
                id=f"chatcmpl-{uuid.uuid4().hex[:12]}",
                created=int(time.time()),
                model=body.model or model_level,
                choices=[{
                    "index": 0,
                    "message": message,
                    "finish_reason": final_finish_reason
                    or ("tool_calls" if final_tool_calls else "function_call" if final_function_call else "stop"),
                }],
                usage={
                    "prompt_tokens": final_usage.get("prompt_tokens", 0),
                    "completion_tokens": final_usage.get("completion_tokens", 0),
                    "total_tokens": final_usage.get("total_tokens", 0),
                },
            )
        finally:
            if leased:
                await pool.end_request(account_id)

    trace.emit(
        "error",
        "No available accounts. All accounts are exhausted or in cooldown.",
        phase="error",
        outcome="infra",
    )
    raise HTTPException(
        status_code=503,
        detail="No available accounts. All accounts are exhausted or in cooldown.",
    )


def _sse_response(
    trace: RequestTrace,
    model: str,
    gen,
    first_event: dict,
) -> StreamingResponse:
    chunk_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created = int(time.time())
    account_id = trace.account_id

    async def _chain():
        """Yield the pre-pulled first event, then the rest of the generator."""
        yield first_event
        async for e in gen:
            yield e

    async def event_stream():
        errored = False
        saw_done = False
        saw_tool_calls = False
        tool_calls = 0
        thinking_chars = 0
        text_chars = 0
        try:
            yield _openai_chunk(chunk_id, model, created, {"role": "assistant", "content": ""})
            async for event in _chain():
                if event["type"] == "text":
                    trace.mark_first_token()
                    text_chars += len(event["text"])
                    yield _openai_chunk(chunk_id, model, created, {"content": event["text"]})
                elif event["type"] == "thinking":
                    trace.mark_first_token()
                    thinking_chars += len(event["thinking"])
                    yield _openai_chunk(chunk_id, model, created, {"reasoning_content": event["thinking"]})
                elif event["type"] == "reasoning_item":
                    yield _openai_chunk(
                        chunk_id,
                        model,
                        created,
                        {"reasoning_item": event["reasoning_item"]},
                    )
                elif event["type"] == "reasoning_signature":
                    signature = event["signature"]
                    yield _openai_chunk(
                        chunk_id,
                        model,
                        created,
                        {
                            "signature": signature,
                            "reasoning_content_signature": signature,
                        },
                    )
                elif event["type"] == "tool_calls":
                    saw_tool_calls = True
                    tool_calls += len(event["tool_calls"])
                    yield _openai_chunk(chunk_id, model, created, {"tool_calls": event["tool_calls"]})
                elif event["type"] == "function_call":
                    saw_tool_calls = True
                    tool_calls += 1
                    yield _openai_chunk(
                        chunk_id,
                        model,
                        created,
                        {"function_call": event["function_call"]},
                    )
                elif event["type"] == "done":
                    saw_done = True
                    usage = event.get("usage") or {}
                    await pool.mark_success(
                        account_id,
                        usage.get("completion_tokens", 0),
                        usage.get("credits") or usage.get("total_credits") or 0.0,
                    )
                    trace.emit(
                        "info", "stream done",
                        phase="done",
                        outcome="ok",
                        prompt_tokens=usage.get("prompt_tokens", 0),
                        completion_tokens=usage.get("completion_tokens", 0),
                        total_tokens=usage.get("total_tokens", 0),
                        thinking_chars=thinking_chars,
                        text_chars=text_chars,
                        tool_calls=tool_calls,
                        finish_reason=event.get("finish_reason"),
                        credits=usage.get("credits", 0),
                    )
                    yield _openai_chunk(
                        chunk_id,
                        model,
                        created,
                        {},
                        event.get("finish_reason")
                        or ("tool_calls" if saw_tool_calls else "stop"),
                        usage=usage,
                    )
                elif event["type"] == "error":
                    errored = True
                    msg = event["message"]
                    error_kind = classify_chat_error(msg, event.get("error_scope"))
                    if error_kind == "quota":
                        trace.emit("warn", "quota exceeded (stream)", phase="error", outcome="quota")
                        await pool.mark_quota_exceeded(account_id)
                    elif error_kind == "model_queue":
                        trace.emit("warn", f"model queued (stream): {msg[:200]}", phase="error", outcome="queue")
                    elif error_kind == "infrastructure":
                        trace.emit("error", f"local infrastructure error (stream): {msg[:200]}", phase="error", outcome=log_outcome(error_kind, msg))
                    else:
                        if looks_like_transient_stream_error(msg) or looks_like_rate_limit(msg):
                            # flaky network / upstream backpressure — not the
                            # account's fault, don't burn its failure budget
                            trace.emit("warn", f"transient stream error (no account penalty): {msg[:200]}", phase="error", outcome=log_outcome("infrastructure", msg))
                            error_kind = "infrastructure"
                        else:
                            trace.emit("error", f"stream error: {msg[:200]}", phase="error", outcome="account")
                            await pool.mark_failure(account_id, msg)
                    yield _openai_error_chunk(msg, error_kind)
                    break
        except Exception as e:
            errored = True
            trace.emit("error", f"stream exception: {str(e)[:200]}", phase="error", outcome="infra")
            # Exceptions in router/SSE processing are local infrastructure
            # failures. Explicit upstream account errors arrive as events.
            yield _openai_error_chunk(str(e), "infrastructure")
        finally:
            if account_id is not None:
                await pool.end_request(account_id)
            try:
                await gen.aclose()
            except Exception:  # noqa: BLE001
                pass

        if not errored and not saw_done:
            yield _openai_chunk(chunk_id, model, created, {}, "stop")

        yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
