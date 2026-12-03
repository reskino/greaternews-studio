"""Groq: the second AI provider for the local GreaterNews tools, used when Claude fails (no API credit,
the Claude Code login unavailable, an outage). It does the same jobs with the same prompts:

    from groq_client import groq_json, groq_research, GroqUnavailable
    data = groq_json(system, user, schema)              # `user` may carry images (Claude-style blocks)
    data = groq_json(system, user, schema, vision=True) # ...and then a vision model reads them
    text, model = groq_research(prompt)                 # web research (gpt-oss + Groq's browser search)

Models are chosen from what the account can use RIGHT NOW. Groq retires models: the old default,
llama-3.3-70b-versatile, vanished in late 2026 and silently broke every Groq fallback. Work rotates
across every key in secrets.json, because the free tier allows about 8k tokens per minute per key
and model. A request's prompt plus max_tokens must stay under that, so callers keep requests small.
"""

import json
import os
import re
import time

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRETS_PATH = os.path.join(ROOT, "secrets.json")
API = "https://api.groq.com/openai/v1"

# Preference order per job; the first one the account can use wins.
TEXT_MODELS = ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"]
VISION_MODELS = ["qwen/qwen3.8-27b", "meta-llama/llama-4-maverick-17b-128e-instruct",
                 "meta-llama/llama-4-scout-17b-16e-instruct"]
SEARCH_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "groq/compound", "groq/compound-mini"]
MAX_IMAGES = 5   # Groq vision: at most 5 images per request


class GroqUnavailable(Exception):
    """No keys, every model/key refused, or no usable reply — the caller should fall back."""


class _FormatRejected(Exception):
    """This model can't do the requested response_format (or its output failed Groq's validation)."""


def _conf():
    try:
        with open(SECRETS_PATH, encoding="utf-8") as h:
            return json.load(h).get("groq") or {}
    except (OSError, ValueError):
        return {}


def keys():
    conf = _conf()
    out = []
    for k in list(conf.get("api_keys") or []) + [conf.get("api_key"), os.environ.get("GROQ_API_KEY")]:
        if k and k not in out:
            out.append(k)
    return out


_models = None


def available_models():
    """Model ids the account can use (cached per process). Empty set = couldn't ask (then try all)."""
    global _models
    if _models is None:
        _models = set()
        for key in keys()[:2]:
            try:
                r = requests.get(f"{API}/models", headers={"Authorization": f"Bearer {key}"}, timeout=20)
                if r.ok:
                    _models = {m["id"] for m in r.json().get("data", []) if m.get("active", True)}
                    break
            except requests.RequestException:
                continue
    return _models


def pick(prefs, configured=None, pattern=None):
    """Candidate models in order: the configured one (if usable), the preferences, then any other
    available model matching `pattern` (so a new vision model is found without a code change)."""
    avail = available_models()
    order = ([configured] if configured else []) + list(prefs)
    if pattern and avail:
        order += sorted(m for m in avail if re.search(pattern, m, re.I))
    seen, out = set(), []
    for m in order:
        if m and m not in seen and (not avail or m in avail):
            seen.add(m)
            out.append(m)
    return out


def text_models():
    return pick(TEXT_MODELS, _conf().get("llm_model"))


_key_index = 0
USAGE = {"tokens": 0, "calls": 0}   # this process's Groq spend (each key's org allows ~200k tokens/day/model)


def _next_key(ks):
    global _key_index
    key = ks[_key_index % len(ks)]
    _key_index += 1
    return key


def _wait_seconds(resp):
    """How long Groq asks us to wait (Retry-After header, or "try again in 1m2.5s / 2.36s / 750ms")."""
    try:
        return float(resp.headers.get("retry-after"))
    except (TypeError, ValueError):
        pass
    m = re.search(r"try again in (?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)s)?(?:([\d.]+)ms)?", resp.text or "")
    if not m or not any(m.groups()):
        return 10.0
    h, mi, s, ms = (float(x) if x else 0.0 for x in m.groups())
    return h * 3600 + mi * 60 + s + ms / 1000


def chat(messages, *, model, max_tokens=2000, temperature=0.3, response_format=None, tools=None,
         reasoning_effort=None, timeout=180, patience=300):
    """One chat completion on `model`, rotating keys through rate limits for up to `patience` seconds.
    Returns the reply text. Raises _FormatRejected or GroqUnavailable."""
    ks = keys()
    if not ks:
        raise GroqUnavailable("no groq keys in secrets.json")
    body = {"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": temperature}
    if response_format:
        body["response_format"] = response_format
    if tools:
        body["tools"] = tools
    if reasoning_effort and model.startswith("openai/gpt-oss"):
        body["reasoning_effort"] = reasoning_effort
    started, limited, errors, out_of_quota = time.time(), 0, [], set()
    while time.time() - started < patience:
        usable = [k for k in ks if k not in out_of_quota]
        if not usable:
            break
        key = _next_key(usable)
        try:
            r = requests.post(f"{API}/chat/completions", json=body, timeout=timeout,
                              headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        except requests.RequestException as e:
            errors.append(f"network: {str(e)[:80]}")
            time.sleep(2)
            continue
        text = r.text or ""
        if r.status_code == 200:
            try:
                reply = r.json()
                content = (reply["choices"][0]["message"].get("content") or "").strip()
                USAGE["tokens"] += int((reply.get("usage") or {}).get("total_tokens") or 0)
                USAGE["calls"] += 1
            except (ValueError, KeyError, IndexError, TypeError):
                content = ""
            if content:
                return content
            errors.append("empty reply (the reasoning used up max_tokens?)")
            body["max_tokens"] = min(int(body["max_tokens"] * 1.5), 7000)
            continue
        if r.status_code == 429:
            wait = _wait_seconds(r)
            if wait > 120 or "per day" in text or "TPD" in text or "RPD" in text:
                out_of_quota.add(key)   # this key's daily allowance is gone: use the others
                errors.append(f"{model}: a key hit its daily limit")
                continue
            limited += 1
            if limited % len(usable) == 0:   # every key is busy this minute: wait for the soonest
                time.sleep(min(wait + 0.5, 65))
            continue
        if r.status_code == 400 and response_format and re.search(r"response_format|json_schema|json_validate|json mode|schema", text, re.I):
            raise _FormatRejected(text[:200])
        if r.status_code in (404,) or "model_not_found" in text or "decommissioned" in text:
            raise GroqUnavailable(f"{model}: not available")
        if r.status_code == 413 or "too large" in text.lower():
            raise GroqUnavailable(f"{model}: request too large for the free tier ({text[:120]})")
        if r.status_code >= 500:
            errors.append(f"{model}: HTTP {r.status_code}")
            time.sleep(3)
            continue
        raise GroqUnavailable(f"{model}: HTTP {r.status_code} {text[:200]}")
    raise GroqUnavailable("; ".join(errors[-3:]) or f"{model}: still rate-limited after {patience}s")


def _closed(schema):
    """Strict JSON schema: every object closed and every property required."""
    if isinstance(schema, dict):
        out = {k: _closed(v) for k, v in schema.items()}
        if out.get("type") == "object":
            out["additionalProperties"] = False
            if "properties" in out:
                out["required"] = list(out["properties"])
        return out
    if isinstance(schema, list):
        return [_closed(v) for v in schema]
    return schema


def to_openai_content(user):
    """Claude-style content (str, or a list of text/image blocks) -> OpenAI/Groq style. Returns
    (content, image_count)."""
    if isinstance(user, str):
        return user, 0
    parts, images = [], 0
    for block in user:
        if block.get("type") == "text":
            parts.append({"type": "text", "text": block["text"]})
        elif block.get("type") == "image":
            src = block.get("source") or {}
            url = src.get("url") or f"data:{src.get('media_type', 'image/jpeg')};base64,{src.get('data', '')}"
            parts.append({"type": "image_url", "image_url": {"url": url}})
            images += 1
    return parts, images


def extract_json(text):
    """The JSON object in a reply: a ```json block, else the outermost {...}."""
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidate = blocks[-1] if blocks else text[text.find("{"): text.rfind("}") + 1]
    return json.loads(candidate)


def groq_json(system, user, schema, *, vision=False, max_tokens=2500, temperature=0.3, timeout=180, patience=300,
              reasoning_effort="low"):
    """Groq's stand-in for claude_json: a reply that must be JSON matching `schema` (checked for the
    top-level required keys). Tries strict structured output, then JSON mode, then plain text."""
    content, images = to_openai_content(user)
    if images > MAX_IMAGES:
        raise GroqUnavailable(f"{images} images in one request (Groq allows {MAX_IMAGES}) — split it")
    models = pick(VISION_MODELS, pattern=r"vision|-vl\b|llama-4") if (vision or images) else text_models()
    if not models:
        raise GroqUnavailable("no suitable Groq model available")
    hint = ("\n\nReply with ONE JSON object only, matching this JSON schema:\n" + json.dumps(schema))
    messages = [{"role": "system", "content": system + hint}, {"role": "user", "content": content}]
    formats = [{"type": "json_schema", "json_schema": {"name": "reply", "strict": True, "schema": _closed(schema)}},
               {"type": "json_object"}, None]
    errors = []
    for model in models:
        for fmt in formats:
            try:
                text = chat(messages, model=model, max_tokens=max_tokens, temperature=temperature,
                            response_format=fmt, reasoning_effort=reasoning_effort, timeout=timeout, patience=patience)
            except _FormatRejected as e:
                errors.append(f"{model} {fmt and fmt['type']}: {str(e)[:80]}")
                continue
            except GroqUnavailable as e:
                errors.append(str(e)[:160])
                break
            try:
                data = extract_json(text)
            except ValueError:
                errors.append(f"{model}: reply was not JSON")
                continue
            missing = [k for k in schema.get("required", []) if k not in data]
            if missing:
                errors.append(f"{model}: reply missing {missing}")
                continue
            USAGE["model"] = model
            return data
    raise GroqUnavailable("; ".join(errors[-3:]) or "no reply")


def groq_research(prompt, *, system=None, max_tokens=4500, reasoning_effort="medium", timeout=300, patience=420):
    """A web-researching call (gpt-oss with Groq's built-in browser search; the compound models search
    on their own). Keep `prompt` short: prompt + max_tokens must fit the ~8k tokens/minute limit.
    Returns (text, model)."""
    errors = []
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    for model in pick(SEARCH_MODELS):
        tools = [{"type": "browser_search"}] if model.startswith("openai/gpt-oss") else None
        try:
            return chat(messages, model=model, max_tokens=max_tokens, temperature=0.2, tools=tools,
                        reasoning_effort=reasoning_effort, timeout=timeout, patience=patience), model
        except (GroqUnavailable, _FormatRejected) as e:
            errors.append(str(e)[:160])
    raise GroqUnavailable("; ".join(errors[-3:]) or "no search model available")


if __name__ == "__main__":   # health check: python scripts/groq_client.py
    print("keys:", len(keys()))
    print("text models:", text_models())
    print("vision models:", pick(VISION_MODELS, pattern=r"vision|-vl\b|llama-4"))
    print("search models:", pick(SEARCH_MODELS))
    print(groq_json("Answer briefly.", "Say hello to a Ghanaian newsroom in five words.",
                    {"type": "object", "properties": {"reply": {"type": "string"}}, "required": ["reply"]}))
