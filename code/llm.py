"""Gemini API client with disk caching, rate limiting, retries, and token logging."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types

DEFAULT_MODEL_WRITER = "gemini-3.8-flash"
DEFAULT_MODEL_FAST = "gemini-3.5-flash-lite"


def load_dotenv_if_present(repo_root: Path) -> None:
    env_path = repo_root / ".env"
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


class GeminiClient:
    """Thread-safe, cached, rate-limited, token-logged Gemini JSON client."""

    def __init__(
        self,
        repo_root: str | Path,
        min_interval_sec: float = 1.0,
        max_retries: int = 6,
    ):
        self.repo_root = Path(repo_root)
        load_dotenv_if_present(self.repo_root)
        self.model_writer = os.environ.get("MODEL_WRITER", DEFAULT_MODEL_WRITER)
        self.model_fast = os.environ.get("MODEL_FAST", DEFAULT_MODEL_FAST)
        self.min_interval_sec = min_interval_sec
        self.max_retries = max_retries
        self._last_call_ts = 0.0
        self._lock = threading.Lock()
        self._rate_lock = threading.Lock()

        self.cache_dir = self.repo_root / "code" / ".cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache_db = self.cache_dir / "llm_cache.sqlite"
        self.usage_log = self.cache_dir / "token_usage.jsonl"

        self._conn = sqlite3.connect(str(self.cache_db), check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS llm_cache (
                cache_key TEXT PRIMARY KEY,
                model TEXT NOT NULL,
                stage TEXT NOT NULL,
                response_text TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        self._conn.commit()
        self._client: genai.Client | None = None

    def _get_client(self) -> genai.Client:
        if self._client is None:
            api_key = os.environ.get("GEMINI_API_KEY")
            if not api_key:
                raise RuntimeError("GEMINI_API_KEY is not set in environment or .env")
            self._client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(timeout=90_000),
            )
        return self._client

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _make_key(model: str, stage: str, prompt: str, thinking_budget: int | None) -> str:
        h = hashlib.sha256(
            f"{model}\n{stage}\ntb={thinking_budget}\n{prompt}".encode("utf-8")
        ).hexdigest()
        return h

    def _log_usage(
        self,
        model: str,
        stage: str,
        input_tokens: int,
        output_tokens: int,
        thinking_tokens: int,
        cached: bool,
    ) -> None:
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "model": model,
            "stage": stage,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "thinking_tokens": thinking_tokens,
            "cached": cached,
        }
        with self._lock:
            with open(self.usage_log, "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def generate_json(
        self,
        prompt: str,
        model: str | None = None,
        stage: str = "general",
        temperature: float = 0.0,
        thinking_budget: int | None = None,
        response_schema: Any = None,
    ) -> Any:
        target_model = model or self.model_fast
        key = self._make_key(target_model, stage, prompt, thinking_budget)
        with self._lock:
            row = self._conn.execute(
                "SELECT response_text FROM llm_cache WHERE cache_key = ?", (key,)
            ).fetchone()
        if row is not None:
            return json.loads(row[0])

        client = self._get_client()
        cfg_kwargs: dict[str, Any] = {
            "response_mime_type": "application/json",
            "temperature": temperature,
        }
        if thinking_budget is not None and "flash-lite" not in target_model:
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_budget=thinking_budget
            )
        if response_schema is not None:
            cfg_kwargs["response_schema"] = response_schema
        config = types.GenerateContentConfig(**cfg_kwargs)

        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            with self._rate_lock:
                elapsed = time.time() - self._last_call_ts
                if elapsed < self.min_interval_sec:
                    time.sleep(self.min_interval_sec - elapsed)
                self._last_call_ts = time.time()
            try:
                resp = client.models.generate_content(
                    model=target_model,
                    contents=prompt,
                    config=config,
                )
                text = resp.text
                if not text:
                    raise ValueError("Empty response text from Gemini")
                parsed = json.loads(text)

                um = resp.usage_metadata
                in_tok = int(getattr(um, "prompt_token_count", 0) or 0)
                cand_tok = int(getattr(um, "candidates_token_count", 0) or 0)
                think_tok = int(getattr(um, "thoughts_token_count", 0) or 0)
                out_tok = cand_tok + think_tok

                self._log_usage(target_model, stage, in_tok, out_tok, think_tok, cached=False)
                with self._lock:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO llm_cache (cache_key, model, stage, response_text, created_at) VALUES (?, ?, ?, ?, ?)",
                        (key, target_model, stage, text, datetime.now(timezone.utc).isoformat()),
                    )
                    self._conn.commit()
                return parsed
            except Exception as e:
                last_err = e
                msg = str(e)
                print(f"[llm] {stage} ({target_model}) attempt {attempt+1} error: {type(e).__name__}: {msg[:240]}", flush=True)
                if "400" in msg and "INVALID_ARGUMENT" in msg:
                    break
                if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                    if target_model != self.model_fast:
                        print(f"[llm] Quota exhausted on {target_model}; falling back to {self.model_fast}", flush=True)
                        target_model = self.model_fast
                        self.model_writer = self.model_fast
                        cfg_kwargs.pop("thinking_config", None)
                        config = types.GenerateContentConfig(**cfg_kwargs)
                        time.sleep(2.0)
                        continue
                    wait = min(45.0, (2 ** attempt) * 3.0)
                else:
                    wait = min(30.0, (2 ** attempt) * 1.5)
                time.sleep(wait)

        raise RuntimeError(f"Gemini call failed after {self.max_retries} attempts: {last_err}")

    def analyze_media(self, rel_path: str, file_path: Path) -> str:
        """Analyze an image or video once with MODEL_FAST and cache the summary."""
        target_model = self.model_fast
        key = self._make_key(target_model, "media", rel_path, None)
        with self._lock:
            row = self._conn.execute(
                "SELECT response_text FROM llm_cache WHERE cache_key = ?", (key,)
            ).fetchone()
        if row is not None:
            return json.loads(row[0]).get("summary", "")

        mime, _ = mimetypes.guess_type(str(file_path))
        if not mime:
            mime = "video/mp4" if file_path.suffix.lower() == ".mp4" else "image/jpeg"
        part = types.Part.from_bytes(data=file_path.read_bytes(), mime_type=mime)
        prompt = (
            "Describe ONLY what is visually or audibly shown in this ad creative in 2-3 concise sentences "
            "(opening scene, people, objects, on-screen text, product/CTA shown). Do not invent unseen details. "
            'Return JSON: {"summary": "..."}'
        )

        client = self._get_client()
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.0,
        )
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            with self._rate_lock:
                elapsed = time.time() - self._last_call_ts
                if elapsed < self.min_interval_sec:
                    time.sleep(self.min_interval_sec - elapsed)
                self._last_call_ts = time.time()
            try:
                resp = client.models.generate_content(
                    model=target_model,
                    contents=[part, prompt],
                    config=config,
                )
                text = resp.text
                if not text:
                    raise ValueError("Empty media response")
                parsed = json.loads(text)
                summary = str(parsed.get("summary", "")).strip()

                um = resp.usage_metadata
                in_tok = int(getattr(um, "prompt_token_count", 0) or 0)
                cand_tok = int(getattr(um, "candidates_token_count", 0) or 0)
                think_tok = int(getattr(um, "thoughts_token_count", 0) or 0)
                self._log_usage(target_model, "media", in_tok, cand_tok + think_tok, think_tok, cached=False)

                with self._lock:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO llm_cache (cache_key, model, stage, response_text, created_at) VALUES (?, ?, ?, ?, ?)",
                        (key, target_model, "media", json.dumps({"summary": summary}), datetime.now(timezone.utc).isoformat()),
                    )
                    self._conn.commit()
                return summary
            except Exception as e:
                last_err = e
                msg = str(e)
                print(f"[llm] media {rel_path} attempt {attempt+1} error: {type(e).__name__}: {msg[:200]}", flush=True)
                if "400" in msg and "INVALID_ARGUMENT" in msg:
                    break
                wait = min(45.0, (2 ** attempt) * 3.0) if ("429" in msg or "RESOURCE_EXHAUSTED" in msg) else min(30.0, (2 ** attempt) * 1.5)
                time.sleep(wait)

        print(f"[llm] media {rel_path} failed permanently: {last_err}", flush=True)
        return ""
