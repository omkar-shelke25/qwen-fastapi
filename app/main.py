"""Serve Qwen2.5-1.5B-Instruct over HTTP with FastAPI."""

import os
import threading
from contextlib import asynccontextmanager
from typing import Literal

import torch
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field
from transformers import AutoModelForCausalLM, AutoTokenizer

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


class ChatResponse(BaseModel):
    model: str
    reply: str
    finish_reason: Literal["stop", "length"]
    prompt_tokens: int
    completion_tokens: int


@asynccontextmanager
async def lifespan(app: FastAPI):
    # The first start downloads the weights; later starts use the local cache.
    app.state.tokenizer = AutoTokenizer.from_pretrained(MODEL_NAME, revision=MODEL_REVISION)
    app.state.model = (
        AutoModelForCausalLM.from_pretrained(
            MODEL_NAME, revision=MODEL_REVISION, dtype=torch.bfloat16
        )
        .to(DEVICE)
        .eval()
    )
    yield


app = FastAPI(title="Qwen FastAPI", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok", "model": MODEL_NAME, "device": DEVICE}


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

    with generate_lock, torch.inference_mode():
        output = model.generate(**inputs.to(DEVICE), **options)

    new_tokens = output[0][prompt_tokens:]
    eos = model.generation_config.eos_token_id
    eos_ids = eos if isinstance(eos, list) else [eos]
    return ChatResponse(
        model=MODEL_NAME,
        reply=tokenizer.decode(new_tokens, skip_special_tokens=True).strip(),
        finish_reason="stop" if new_tokens[-1].item() in eos_ids else "length",
        prompt_tokens=prompt_tokens,
        completion_tokens=len(new_tokens),
    )
