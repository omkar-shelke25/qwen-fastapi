"""Serve Qwen2.5-1.5B-Instruct over HTTP with FastAPI."""

import asyncio
import json
import logging
import os
import re
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Literal

import torch
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from huggingface_hub import get_token
from pydantic import BaseModel, Field
from transformers import (
    AsyncTextIteratorStreamer,
    AutoModelForCausalLM,
    AutoTokenizer,
    StoppingCriteriaList,
)

logger = logging.getLogger("uvicorn.error")

MODEL_NAME = "Qwen/Qwen2.5-1.5B-Instruct"
MODEL_REVISION = os.getenv("MODEL_REVISION", "989aa7980e4cf806f80c7fef2b1adb7bc71aa306")
MAX_INPUT_TOKENS = int(os.getenv("MAX_INPUT_TOKENS", "4096"))
MAX_BODY_BYTES = int(os.getenv("MAX_BODY_BYTES", "262144"))
MAX_PENDING_REQUESTS = int(os.getenv("MAX_PENDING_REQUESTS", "8"))
# Dividing by a temperature close to 0 overflows, so lower values pick the most likely token.
MIN_TEMPERATURE = 0.01


def choose_device(requested: str) -> str:
    """Turn the DEVICE setting into "cpu" or "cuda"; never replace a requested GPU with the CPU."""
    requested = requested.strip().lower() or "auto"
    if requested not in ("auto", "cpu", "cuda", "gpu"):
        raise RuntimeError(f"DEVICE must be auto, cpu or cuda, not {requested!r}.")
    if requested == "cpu":
        return "cpu"
    if torch.cuda.is_available():
        return "cuda"
    if requested == "auto":
        return "cpu"
    if torch.version.cuda is None:
        raise RuntimeError("DEVICE=cuda needs the GPU image; this one has CPU-only PyTorch.")
    raise RuntimeError(
        "DEVICE=cuda, but no usable GPU was found. Check that the container was given a GPU "
        f"and that the NVIDIA driver supports CUDA {torch.version.cuda}."
    )


DEVICE = choose_device(os.getenv("DEVICE", "auto"))

# Generate one reply at a time so parallel requests cannot exhaust memory.
generate_lock = threading.Lock()
# Requests that are running or waiting. Each one holds a slot until its work has really ended.
slots = threading.BoundedSemaphore(MAX_PENDING_REQUESTS)
executor = ThreadPoolExecutor(MAX_PENDING_REQUESTS, thread_name_prefix="generate")


class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1)


class ChatRequest(BaseModel):
    messages: list[Message] = Field(min_length=1)
    max_tokens: int = Field(default=256, ge=1, le=2048)
    temperature: float = Field(default=0.7, ge=0, le=2, allow_inf_nan=False)
    stream: bool = False


class ChatResponse(BaseModel):
    model: str
    reply: str
    finish_reason: Literal["stop", "length"]
    prompt_tokens: int
    completion_tokens: int


@asynccontextmanager
async def lifespan(app: FastAPI):
    # The first start downloads the weights; later starts use the local cache.
    # huggingface_hub reads HF_TOKEN from the environment by itself.
    logger.info(
        "Loading %s (Hugging Face token: %s). The first start downloads about 3 GB; please wait.",
        MODEL_NAME,
        "set" if get_token() else "not set",
    )
    app.state.tokenizer = AutoTokenizer.from_pretrained(MODEL_NAME, revision=MODEL_REVISION)
    app.state.model = (
        AutoModelForCausalLM.from_pretrained(
            MODEL_NAME, revision=MODEL_REVISION, dtype=torch.bfloat16
        )
        .to(DEVICE)
        .eval()
    )
    logger.info("Model loaded on %s", DEVICE)
    yield


class BodySizeLimit:
    """Stop reading a request body once it exceeds MAX_BODY_BYTES."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_BODY_BYTES:
                raise HTTPException(413, f"Request body exceeds {MAX_BODY_BYTES} bytes.")
            return message

        await self.app(scope, limited_receive if scope["type"] == "http" else receive, send)


app = FastAPI(title="Qwen FastAPI", lifespan=lifespan)
app.add_middleware(BodySizeLimit)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    # Leave out the rejected input: values such as NaN cannot be sent back as JSON.
    detail = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
    return JSONResponse({"detail": detail}, status_code=422)


@app.get("/health")
async def health():
    return {"status": "ok", "model": MODEL_NAME, "device": DEVICE}


def summarize(model, new_tokens, prompt_tokens: int) -> dict:
    eos = model.generation_config.eos_token_id
    eos_ids = eos if isinstance(eos, list) else [eos]
    return {
        "model": MODEL_NAME,
        "finish_reason": "stop" if new_tokens[-1].item() in eos_ids else "length",
        "prompt_tokens": prompt_tokens,
        "completion_tokens": len(new_tokens),
    }


def sse(data: dict) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def tokenize(tokenizer, messages: list[Message]):
    # Break control tokens such as <|im_start|> so that text cannot pose as another message.
    control = "|".join(re.escape(t) for t in tokenizer.get_added_vocab() if t.startswith("<|"))
    return tokenizer.apply_chat_template(
        [
            {"role": m.role, "content": re.sub(control, lambda t: "< " + t[0][1:], m.content)}
            for m in messages
        ],
        add_generation_prompt=True,
        return_dict=True,
        return_tensors="pt",
    )


def generate(model, inputs, options: dict, cancelled: threading.Event, streamer=None):
    """Return the new tokens, or None if the client left before generation started."""

    def should_stop(input_ids, scores, **kwargs):
        return torch.full(
            (input_ids.shape[0],), cancelled.is_set(), dtype=torch.bool, device=input_ids.device
        )

    try:
        while not generate_lock.acquire(timeout=0.2):
            if cancelled.is_set():
                return None
        try:
            if cancelled.is_set():
                return None
            with torch.inference_mode():
                output = model.generate(
                    **inputs,
                    **options,
                    streamer=streamer,
                    stopping_criteria=StoppingCriteriaList([should_stop]),
                )
        finally:
            generate_lock.release()
        return output[0][inputs["input_ids"].shape[1] :]
    finally:
        if streamer:
            streamer.end()  # also ends the stream after an error or a cancellation


async def cancel_on_disconnect(request: Request, cancelled: threading.Event):
    while not await request.is_disconnected():
        await asyncio.sleep(0.5)
    cancelled.set()


async def stream_reply(
    request: Request,
    model,
    streamer,
    future: Future,
    cancelled: threading.Event,
    prompt_tokens: int,
):
    """Yield text as server-sent events, then one event with the token counts."""
    watcher = asyncio.create_task(cancel_on_disconnect(request, cancelled))
    try:
        async for text in streamer:
            if text:
                yield sse({"text": text})
        try:
            new_tokens = await asyncio.wrap_future(future)
        except Exception:
            logger.exception("Generation failed")
            yield sse({"error": "Generation failed"})
            return
        if new_tokens is not None:
            yield sse(summarize(model, new_tokens, prompt_tokens))
    finally:
        # Stops the model if the client disconnected before the reply was complete.
        cancelled.set()
        watcher.cancel()


@app.post("/chat", response_model=ChatResponse)
async def chat(body: ChatRequest, request: Request):
    tokenizer = request.app.state.tokenizer
    model = request.app.state.model

    if not slots.acquire(blocking=False):
        raise HTTPException(
            503, "Too many requests are waiting; try again later.", headers={"Retry-After": "10"}
        )
    cancelled = threading.Event()
    streamer = None
    try:
        inputs = await run_in_threadpool(tokenize, tokenizer, body.messages)
        prompt_tokens = inputs["input_ids"].shape[1]
        if prompt_tokens > MAX_INPUT_TOKENS:
            raise HTTPException(
                413, f"Prompt has {prompt_tokens} tokens; the limit is {MAX_INPUT_TOKENS}."
            )

        sample = body.temperature >= MIN_TEMPERATURE
        options = {"max_new_tokens": body.max_tokens, "do_sample": sample}
        if sample:
            options["temperature"] = body.temperature
        if body.stream:
            streamer = AsyncTextIteratorStreamer(
                tokenizer, skip_prompt=True, skip_special_tokens=True
            )
        future = executor.submit(generate, model, inputs.to(DEVICE), options, cancelled, streamer)
    except BaseException:
        slots.release()
        raise
    # From here the slot belongs to the worker, which may outlive this request briefly.
    future.add_done_callback(lambda _: slots.release())

    if body.stream:
        return StreamingResponse(
            stream_reply(request, model, streamer, future, cancelled, prompt_tokens),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    watcher = asyncio.create_task(cancel_on_disconnect(request, cancelled))
    try:
        new_tokens = await asyncio.wrap_future(future)
    finally:
        cancelled.set()
        watcher.cancel()
    if new_tokens is None:
        raise HTTPException(499, "Client disconnected.")
    return ChatResponse(
        reply=tokenizer.decode(new_tokens, skip_special_tokens=True).strip(),
        **summarize(model, new_tokens, prompt_tokens),
    )
