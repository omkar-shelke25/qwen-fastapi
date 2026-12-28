"""Serve Qwen2.5-1.5B-Instruct over HTTP with FastAPI."""

import json
import logging
import os
import threading
from contextlib import asynccontextmanager
from typing import Literal

import torch
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from huggingface_hub import get_token
from pydantic import BaseModel, Field
from transformers import (
    AutoModelForCausalLM,
    AutoTokenizer,
    StoppingCriteriaList,
    TextIteratorStreamer,
)

logger = logging.getLogger("uvicorn.error")

MODEL_NAME = "Qwen/Qwen2.5-1.5B-Instruct"
MODEL_REVISION = os.getenv("MODEL_REVISION", "989aa7980e4cf806f80c7fef2b1adb7bc71aa306")
MAX_INPUT_TOKENS = int(os.getenv("MAX_INPUT_TOKENS", "4096"))
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"

# Generate one reply at a time so parallel requests cannot exhaust memory.
generate_lock = threading.Lock()


class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1)


class ChatRequest(BaseModel):
    messages: list[Message] = Field(min_length=1)
    max_tokens: int = Field(default=256, ge=1, le=2048)
    temperature: float = Field(default=0.7, ge=0, le=2)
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


app = FastAPI(title="Qwen FastAPI", lifespan=lifespan)


@app.get("/health")
def health():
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


async def stream_reply(
    request: Request, model, tokenizer, inputs, options: dict, prompt_tokens: int
):
    """Yield text as server-sent events, then one event with the token counts."""
    streamer = TextIteratorStreamer(tokenizer, skip_prompt=True, skip_special_tokens=True)
    cancelled = threading.Event()
    result = {}

    def should_stop(input_ids, scores, **kwargs):
        return torch.full(
            (input_ids.shape[0],), cancelled.is_set(), dtype=torch.bool, device=input_ids.device
        )

    def run():
        try:
            with generate_lock, torch.inference_mode():
                if cancelled.is_set():
                    return
                output = model.generate(
                    **inputs,
                    **options,
                    streamer=streamer,
                    stopping_criteria=StoppingCriteriaList([should_stop]),
                )
            result.update(summarize(model, output[0][prompt_tokens:], prompt_tokens))
        except Exception:
            logger.exception("Generation failed")
            result["error"] = "Generation failed"
            streamer.end()

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    try:
        while (text := await run_in_threadpool(next, streamer, None)) is not None:
            if await request.is_disconnected():
                return
            if text:
                yield sse({"text": text})
        await run_in_threadpool(worker.join)  # the result is stored just after the last text arrives
        yield sse(result)
    finally:
        # Stops the model if the client disconnected before the reply was complete.
        cancelled.set()


@app.post("/chat", response_model=ChatResponse)
def chat(body: ChatRequest, request: Request):
    tokenizer = request.app.state.tokenizer
    model = request.app.state.model

    inputs = tokenizer.apply_chat_template(
        [m.model_dump() for m in body.messages],
        add_generation_prompt=True,
        return_dict=True,
        return_tensors="pt",
    )
    prompt_tokens = inputs["input_ids"].shape[1]
    if prompt_tokens > MAX_INPUT_TOKENS:
        raise HTTPException(
            413, f"Prompt has {prompt_tokens} tokens; the limit is {MAX_INPUT_TOKENS}."
        )

    options = {"max_new_tokens": body.max_tokens, "do_sample": body.temperature > 0}
    if body.temperature > 0:
        options["temperature"] = body.temperature

    inputs = inputs.to(DEVICE)

    if body.stream:
        return StreamingResponse(
            stream_reply(request, model, tokenizer, inputs, options, prompt_tokens),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    with generate_lock, torch.inference_mode():
        output = model.generate(**inputs, **options)

    new_tokens = output[0][prompt_tokens:]
    return ChatResponse(
        reply=tokenizer.decode(new_tokens, skip_special_tokens=True).strip(),
        **summarize(model, new_tokens, prompt_tokens),
    )
