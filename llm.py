"""One place that decides which LLM the pipeline calls, and makes structured-output calls.

Provider selection priority:
    OPENAI_API_KEY               Official OpenAI API
    LLM_BASE_URL + LLM_API_KEY   Other OpenAI-compatible API
    GEMINI_API_KEY               Google Gemini
Override the model with LLM_MODEL.

parse(system, user, schema) sends one Chat Completions request whose answer must match
a Pydantic schema (JSON-schema structured output), and returns (parsed object, model).
Rate-limit (429) and server errors are retried with waits, which free tiers need.

Check the setup:  python llm.py
"""

import base64
import os
from pathlib import Path
import random
import sys
import threading
import time

import openai
from dotenv import load_dotenv
from run_metrics import record_metrics

load_dotenv(Path(__file__).resolve().parent / ".env")

PROVIDERS = {
    # Free-tier Flash models are often "high demand" (503); Flash-Lite is the fallback.
    "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
               "key_env": "GEMINI_API_KEY", "model": "gemini-3.8-flash",
               "fallbacks": ["gemini-3.5-flash-lite"], "workers": 2},
    "openai": {"base_url": None, "key_env": "OPENAI_API_KEY", "model": "gpt-6.1-terra",
               "fallbacks": [], "workers": 8},
}
OPENAI_TIER_MODELS = {"A": "gpt-6.1-terra", "B": "gpt-6.1-sol"}

MAX_RETRIES = 6
BUSY_SKIP_SECONDS = 15 * 60          # how long to skip a model after it reports overload
_busy_until = {}                      # model -> time it may be tried again
MIN_SECONDS_BETWEEN_CALLS = float(os.environ.get("LLM_MIN_INTERVAL", "0"))


def _config(environ=None):
    environ = os.environ if environ is None else environ
    openai_key = environ.get("OPENAI_API_KEY")
    if openai_key:
        provider = PROVIDERS["openai"]
        models = {
            tier: environ.get(f"TIER_{tier}_LLM_MODEL")
            or environ.get("LLM_MODEL")
            or OPENAI_TIER_MODELS[tier]
            for tier in ("A", "B")
        }
        return {"name": "openai", "base_url": None, "api_key": openai_key,
                "model": models["A"], "tier_models": models,
                "fallbacks": [], "workers": int(environ.get("LLM_WORKERS", provider["workers"]))}
    if environ.get("LLM_BASE_URL"):
        shared_model = environ.get("LLM_MODEL", "")
        models = {tier: environ.get(f"TIER_{tier}_LLM_MODEL") or shared_model
                  for tier in ("A", "B")}
        return {"name": "custom", "base_url": environ["LLM_BASE_URL"],
                "api_key": environ.get("LLM_API_KEY", ""),
                "model": models["A"], "tier_models": models, "fallbacks": [],
                "workers": int(environ.get("LLM_WORKERS", 2))}
    for name, p in PROVIDERS.items():
        if name == "openai":
            continue
        key = environ.get(p["key_env"])
        if key:
            shared_model = environ.get("LLM_MODEL", p["model"])
            models = {
                tier: environ.get(f"TIER_{tier}_LLM_MODEL") or shared_model
                for tier in ("A", "B")
            }
            return {"name": name, "base_url": p["base_url"], "api_key": key,
                    "model": models["A"], "tier_models": models,
                    "fallbacks": [m for m in p["fallbacks"] if m != models["A"]],
                    "workers": int(environ.get("LLM_WORKERS", p["workers"]))}
    return None


CONFIG = _config()
MODEL = CONFIG["model"] if CONFIG else None
WORKERS = CONFIG["workers"] if CONFIG else 1
_client = None
_lock = threading.Lock()
_last_call = [0.0]


def model_for(tier="A"):
    if not CONFIG:
        return None
    tier = tier.upper()
    if tier not in ("A", "B"):
        raise ValueError("LLM tier must be A or B.")
    return CONFIG.get("tier_models", {}).get(tier, CONFIG["model"])


def require(tier="A"):
    """Exit with setup instructions if no provider is configured."""
    if not CONFIG or not model_for(tier):
        sys.exit("No LLM configured. Set GEMINI_API_KEY (free: aistudio.google.com) or "
                 "OPENAI_API_KEY in your shell, e.g.  export GEMINI_API_KEY=...")


def describe(tier="A"):
    return f"{CONFIG['name']} / {model_for(tier)}" if CONFIG else "no LLM configured"


def client(tier="A"):
    global _client
    require(tier)
    if _client is None:
        _client = openai.OpenAI(base_url=CONFIG["base_url"], api_key=CONFIG["api_key"],
                                max_retries=0, timeout=300)
    return _client


def _pace():
    """Optional spacing between calls (LLM_MIN_INTERVAL seconds) for strict per-minute limits."""
    if MIN_SECONDS_BETWEEN_CALLS <= 0:
        return
    with _lock:
        wait = _last_call[0] + MIN_SECONDS_BETWEEN_CALLS - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()


def _call(model, system, user, schema, max_tokens, metrics_path=None,
          phase="structured_output", tier="A"):
    _pace()
    try:
        completion = client(tier).chat.completions.parse(
            model=model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format=schema,
            max_completion_tokens=max_tokens,
        )
    except Exception:
        record_metrics(log_path=metrics_path, llm_calls=1, llm_failures=1, input_tokens=0,
                   output_tokens=0, model=model, phase=phase)
        raise
    usage = completion.usage
    record_metrics(
        llm_calls=1,
        llm_failures=0,
        input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
        output_tokens=getattr(usage, "completion_tokens", 0) or 0,
        model=completion.model or model,
        phase=phase,
        log_path=metrics_path,
    )
    return completion


def parse(system, user, schema, max_tokens=16000, *, metrics_path=None,
          phase="structured_output", tier="A"):
    """One structured-output request. Returns (parsed Pydantic object, model name).

    A busy model (503) is skipped for the next fallback right away; rate limits (429),
    other server errors and network errors are retried with growing waits.
    """
    require(tier)
    selected_model = model_for(tier)
    models = [m for m in [selected_model] + CONFIG.get("fallbacks", [])
              if time.time() >= _busy_until.get(m, 0)] or [selected_model]
    completion = None
    for attempt in range(MAX_RETRIES + 1):
        error = None
        for model in models:
            try:
                completion = _call(model, system, user, schema, max_tokens,
                                   metrics_path=metrics_path, phase=phase, tier=tier)
                break                                 # success
            except openai.InternalServerError as e:
                error = e
                if getattr(e, "status_code", None) != 503:
                    break                             # other server error: wait, retry
                # 503 = model overloaded: skip it for a while (failed calls still count
                # against free-tier rate limits) and try the next model right away
                if model != models[-1]:
                    _busy_until[model] = time.time() + BUSY_SKIP_SECONDS
            except (openai.RateLimitError, openai.APIConnectionError, openai.APITimeoutError) as e:
                error = e
                break                                 # wait, then retry
        if completion is not None:
            break
        if attempt == MAX_RETRIES:
            raise RuntimeError(f"gave up after {MAX_RETRIES} retries: {error}") from error
        wait = min(90, 5 * 2 ** attempt) + random.uniform(0, 3)
        print(f"    ({type(error).__name__}; retrying in {wait:.0f}s)", flush=True)
        time.sleep(wait)
    return _parse_completion(completion, selected_model, metrics_path=metrics_path,
                             phase=phase)


def parse_visual(system, user, image_bytes, mime_type, schema, max_tokens=4000, tier="A"):
    """Send one page image and validate the model's structured visual observations."""
    require(tier)
    encoded = base64.b64encode(image_bytes).decode("ascii")
    _pace()
    model = model_for(tier)
    try:
        completion = client(tier).chat.completions.parse(
            model=model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": [
                    {"type": "text", "text": user},
                    {"type": "image_url", "image_url": {
                        "url": f"data:{mime_type};base64,{encoded}"}},
                ]},
            ],
            response_format=schema,
            max_completion_tokens=max_tokens,
        )
    except Exception:
        record_metrics(llm_calls=1, llm_failures=1, input_tokens=0,
                       output_tokens=0, model=model, phase="visual_understanding")
        raise
    usage = completion.usage
    record_metrics(
        llm_calls=1,
        llm_failures=0,
        input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
        output_tokens=getattr(usage, "completion_tokens", 0) or 0,
        model=completion.model or model,
        phase="visual_understanding",
    )
    return _parse_completion(completion, model, phase="visual_understanding")


def _parse_completion(completion, fallback_model, metrics_path=None,
                      phase="structured_output"):
    choice = completion.choices[0]
    if choice.finish_reason == "length":
        record_metrics(log_path=metrics_path, llm_calls=0, llm_failures=1, phase=phase,
                   model=completion.model or fallback_model, failure="response_cut_off")
        raise RuntimeError("the response was cut off (max tokens)")
    if getattr(choice.message, "refusal", None):
        record_metrics(log_path=metrics_path, llm_calls=0, llm_failures=1, phase=phase,
                   model=completion.model or fallback_model, failure="refusal")
        raise RuntimeError(f"the model refused: {choice.message.refusal}")
    if choice.message.parsed is None:
        record_metrics(log_path=metrics_path, llm_calls=0, llm_failures=1, phase=phase,
                   model=completion.model or fallback_model, failure="invalid_structured_output")
        raise RuntimeError("the model did not return valid JSON for the schema")
    return choice.message.parsed, completion.model or fallback_model


if __name__ == "__main__":
    from pydantic import BaseModel

    class Check(BaseModel):
        answer: str
        number: int

    require()
    print("Provider:", describe())
    parsed, model = parse("Reply in the requested JSON format.",
                          "What is the capital of France, and 6 times 7?", Check)
    print("OK:", parsed, "| model:", model)
