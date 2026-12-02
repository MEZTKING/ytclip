"""AI-written titles, hooks, descriptions and hashtags for clips, using Claude.

Needs an Anthropic API key: set ANTHROPIC_API_KEY, or save one in the web UI
(stored in the user's app-data folder, never in the repo).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

DEFAULT_MODEL = "claude-opus-5-5"

SCHEMA = {
    "type": "object",
    "properties": {
        "clips": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "title": {"type": "string"},
                    "hook": {"type": "string"},
                    "description": {"type": "string"},
                    "hashtags": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["index", "title", "hook", "description", "hashtags"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["clips"],
    "additionalProperties": False,
}

SYSTEM = """You write metadata for short vertical video clips cut from a longer YouTube video \
(YouTube Shorts, TikTok, Instagram Reels). For each clip you get its transcript.

For every clip return:
- title: under 70 characters, specific to what happens in THIS clip, curiosity-driven but \
truthful. No clickbait that the clip doesn't deliver, no ALL CAPS sentences, at most one emoji.
- hook: one short line (under 12 words) for an on-screen text overlay in the first seconds.
- description: 1-2 sentences, natural, mentioning what the viewer will see or learn.
- hashtags: 3-6 relevant hashtags, each starting with #, mixing broad and specific.

Write in the same language as the transcript. If a transcript is empty or unclear, base the \
metadata on the video title and keep it generic rather than inventing details."""


# ---------------------------------------------------------------- key storage
def config_path() -> Path:
    root = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(root) / "ytclip" / "config.json"


def load_config() -> dict:
    try:
        return json.loads(config_path().read_text())
    except Exception:
        return {}


def save_config(**values) -> None:
    cfg = load_config()
    cfg.update({k: v for k, v in values.items() if v is not None})
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cfg, indent=2))
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def api_key() -> str | None:
    return os.environ.get("ANTHROPIC_API_KEY") or load_config().get("anthropic_api_key") or None


def available() -> tuple[bool, str]:
    try:
        import anthropic  # noqa: F401
    except ImportError:
        return False, "the 'anthropic' package is not installed (pip install anthropic)"
    if not api_key():
        return False, "no Anthropic API key (set ANTHROPIC_API_KEY or add one in the web UI settings)"
    return True, ""


# ---------------------------------------------------------------- generation
def generate(video_title: str, clips: list[dict], model: str | None = None, log=print) -> list[dict]:
    """clips: [{"name", "start", "end", "transcript"}] -> list of metadata dicts (same order)."""
    import anthropic

    ok, why = available()
    if not ok:
        raise RuntimeError(why)
    client = anthropic.Anthropic(api_key=api_key())
    parts = [f"Video title: {video_title}\n"]
    for i, c in enumerate(clips):
        text = (c.get("transcript") or "").strip() or "(no transcript available)"
        parts.append(f"<clip index=\"{i}\" length_seconds=\"{c['end'] - c['start']:.0f}\">\n{text}\n</clip>")
    log(f"   asking Claude ({model or DEFAULT_MODEL}) for titles...")
    try:
        response = client.beta.messages.create(
            model=model or DEFAULT_MODEL,
            max_tokens=16000,
            system=SYSTEM,
            messages=[{"role": "user", "content": "\n\n".join(parts)}],
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
            # if the request is ever declined, let the API retry it on a fallback model
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except anthropic.AuthenticationError:
        raise RuntimeError("the Anthropic API key was rejected - check it in settings")
    except anthropic.RateLimitError:
        raise RuntimeError("Anthropic rate limit reached - try again in a minute")
    except anthropic.APIStatusError as e:
        raise RuntimeError(f"Anthropic API error {e.status_code}: {e.message}")
    except anthropic.APIConnectionError:
        raise RuntimeError("could not reach the Anthropic API (network problem)")

    if response.stop_reason == "refusal":
        raise RuntimeError("Claude declined to write titles for this content")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("response was cut off (too many clips at once?)")
    text = next((b.text for b in response.content if b.type == "text"), "")
    data = json.loads(text)
    by_index = {d["index"]: d for d in data.get("clips", [])}
    out = []
    for i in range(len(clips)):
        d = by_index.get(i, {"title": "", "hook": "", "description": "", "hashtags": []})
        tags = [t if t.startswith("#") else "#" + t.lstrip("#") for t in d.get("hashtags", []) if t.strip()]
        out.append({"title": d["title"].strip(), "hook": d["hook"].strip(),
                    "description": d["description"].strip(), "hashtags": tags})
    return out


def write_sidecar(clip_file: Path, meta: dict) -> Path:
    """Save metadata next to the clip as <clip>.txt (easy copy/paste) and <clip>.json."""
    txt = (f"{meta['title']}\n\nHook: {meta['hook']}\n\n{meta['description']}\n\n"
           f"{' '.join(meta['hashtags'])}\n")
    clip_file.with_suffix(".txt").write_text(txt, encoding="utf-8")
    clip_file.with_suffix(".json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return clip_file.with_suffix(".txt")
