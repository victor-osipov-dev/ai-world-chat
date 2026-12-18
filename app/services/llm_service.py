from llama_cpp import Llama
from app.core.config import settings
from pathlib import Path
import asyncio
import logging
import os
import shlex
import shutil

logger = logging.getLogger(__name__)

SELECTION_FILE = Path("data/selected_model.txt")


class LLMService:
    def __init__(self):
        self._llama = None
        self._lock = asyncio.Lock()
        self._load_task = None

    def _resolve_model_path(self) -> Path:
        if SELECTION_FILE.exists():
            name = SELECTION_FILE.read_text(encoding="utf-8").strip()
            candidate = Path("models") / name
            if Path(name).name == name and candidate.exists():
                return candidate
        return Path(settings.model_path)

    def available_models(self) -> list[dict]:
        models = []
        models_dir = Path("models")
        if models_dir.is_dir():
            for entry in os.scandir(models_dir):
                if entry.is_file() and entry.name.lower().endswith(".gguf"):
                    models.append({
                        "name": entry.name,
                        "size_mb": round(entry.stat().st_size / (1024 * 1024))
                    })
        return sorted(models, key=lambda m: m["name"].lower())

    def current_model_name(self) -> str:
        provider = self.provider_name()
        if provider == "jcode":
            return settings.jcode_model
        if provider == "opencode":
            return settings.opencode_model
        return self._resolve_model_path().name

    # ---------- external provider: jcode (OpenCode Go / Iceman Contributor Free) ----------

    def provider_name(self) -> str:
        return (settings.llm_provider or "local").strip().lower()

    def _jcode_tokens(self) -> list[str]:
        tokens = shlex.split(settings.jcode_command or "")
        return tokens or ["jcode"]

    def jcode_available(self) -> bool:
        tokens = self._jcode_tokens()
        if not tokens:
            return False
        exe = tokens[0]
        if Path(exe).exists():
            return True
        return shutil.which(exe) is not None

    @staticmethod
    def _flatten_prompt(system_prompt: str, messages: list[dict]) -> str:
        parts = [f"SYSTEM:\n{system_prompt}"]
        for msg in messages:
            role = str(msg.get("role", "user")).upper()
            parts.append(f"{role}:\n{msg.get('content', '')}")
        parts.append("ASSISTANT:\n")
        return "\n\n".join(parts)

    async def _jcode_generate(self, system_prompt: str, messages: list[dict]) -> str:
        prompt = self._flatten_prompt(system_prompt, messages)
        args = self._jcode_tokens()
        pattern = shlex.split(settings.jcode_run_args or "run --model {model}") or ["run", "--model", "{model}"]
        args += [tok.format(model=settings.jcode_model) for tok in pattern]
        prompt_mode = (settings.jcode_prompt_mode or "stdin").strip().lower()
        stdin_bytes = None
        if prompt_mode == "arg":
            args.append(prompt)
        else:
            stdin_bytes = prompt.encode("utf-8", errors="replace")
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out_bytes, _ = await asyncio.wait_for(
                proc.communicate(input=stdin_bytes), timeout=settings.jcode_timeout
            )
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                await proc.communicate()
            except Exception:
                pass
            raise RuntimeError(f"jcode timed out after {settings.jcode_timeout}s")
        raw = (out_bytes or b"").decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            raise RuntimeError(f"jcode exited with code {proc.returncode}: {raw[-500:]}")
        if not raw:
            raise RuntimeError("jcode returned empty output")
        return raw

    # ---------- external provider: opencode (OpenCode Go HTTP API) ----------

    @staticmethod
    def _opencode_api_key() -> str | None:
        return os.environ.get("OPENCODE_GO_API_KEY") or os.environ.get("OPENCODE_API_KEY")

    def opencode_available(self) -> bool:
        return bool(self._opencode_api_key())

    def _opencode_sync(self, system_prompt: str, messages: list[dict],
                       max_tokens: int | None) -> str:
        import json
        import urllib.request

        key = self._opencode_api_key()
        if not key:
            raise RuntimeError("OPENCODE_GO_API_KEY is not set")
        url = settings.opencode_base_url.rstrip("/") + "/chat/completions"
        budget = int(max_tokens or settings.opencode_max_tokens)
        max_budget = max(budget, int(settings.opencode_max_tokens) * 2)
        last_reason = ""
        while True:
            body = {
                "model": settings.opencode_model,
                "messages": [{"role": "system", "content": system_prompt}, *messages],
                "max_tokens": budget,
                "temperature": settings.temperature,
            }
            if settings.opencode_reasoning_effort:
                body["reasoning_effort"] = settings.opencode_reasoning_effort
            payload = json.dumps(body).encode("utf-8")
            request = urllib.request.Request(
                url, data=payload, method="POST",
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    # The gateway rejects the default urllib signature (Cloudflare 1010)
                    # and needs a session id for routing.
                    "User-Agent": "opencode/1.0",
                    "x-opencode-session": (
                        os.environ.get("OPENCODE_SESSION_ID") or f"world-sim-{os.getpid()}"
                    ),
                },
            )
            with urllib.request.urlopen(request, timeout=settings.opencode_timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
            choice = (data.get("choices") or [{}])[0]
            content = (choice.get("message") or {}).get("content")
            if content and content.strip():
                return content.strip()
            last_reason = str(choice.get("finish_reason") or "unknown")
            # A reasoning model can spend the whole budget thinking. Retry
            # once with a larger budget instead of returning an empty answer.
            if budget >= max_budget:
                raise RuntimeError(
                    f"opencode returned empty output (finish={last_reason}, "
                    f"max_tokens={budget})"
                )
            budget = min(max_budget, budget * 2)
            logger.warning(
                "opencode returned empty output (finish=%s); retrying with max_tokens=%s",
                last_reason, budget,
            )

    async def _opencode_generate(self, system_prompt: str, messages: list[dict],
                                 max_tokens: int | None = None) -> str:
        return await asyncio.to_thread(
            self._opencode_sync, system_prompt, messages, max_tokens
        )

    async def _try_opencode(self, system_prompt: str, messages: list[dict],
                            max_tokens: int | None = None) -> str | None:
        if self.provider_name() != "opencode":
            return None
        if not self.opencode_available():
            logger.warning(
                "llm_provider=opencode but OPENCODE_GO_API_KEY is not set; "
                "falling back to local model"
            )
            return None
        try:
            text = await self._opencode_generate(system_prompt, messages, max_tokens)
            logger.info(
                "opencode (%s) response: %d chars", settings.opencode_model, len(text)
            )
            return text
        except Exception as e:
            logger.warning("opencode generation failed: %s; falling back to local model", e)
            return None

    def status(self) -> dict:
        provider = self.provider_name()
        return {
            "provider": provider,
            "jcode_available": self.jcode_available(),
            "jcode_command": settings.jcode_command,
            "jcode_model": settings.jcode_model,
            "opencode_available": self.opencode_available(),
            "opencode_base_url": settings.opencode_base_url,
            "opencode_model": settings.opencode_model,
        }

    def _load_model_sync(self, model_path: Path):
        if not model_path.exists():
            logger.warning(f"Model not found at {model_path}. Using mock mode.")
            self._llama = None
            return

        try:
            self._llama = Llama(
                model_path=str(model_path),
                n_ctx=settings.n_ctx,
                n_threads=settings.n_threads,
                n_batch=settings.n_batch,
                verbose=False
            )
            logger.info(f"Model loaded from {model_path}")
        except Exception as e:
            logger.error(f"Failed to load model: {e}. Using mock mode.")
            self._llama = None

    def start_load(self):
        if self._load_task is None:
            model_path = self._resolve_model_path()
            self._load_task = asyncio.create_task(
                asyncio.to_thread(self._load_model_sync, model_path)
            )
            logger.info(f"Model loading started in background: {model_path.name}")

    async def _ensure_loaded(self):
        if self._load_task is not None:
            await self._load_task

    @staticmethod
    def _trim_formatted(formatted_messages: list[dict]) -> list[dict]:
        if len(formatted_messages) <= 2:
            raise ValueError("Context too large to shrink further")
        return [formatted_messages[0]] + formatted_messages[2:]

    def _create(self, formatted_messages: list[dict], max_tokens: int, stream: bool):
        return self._llama.create_chat_completion(
            messages=formatted_messages,
            max_tokens=max_tokens,
            temperature=settings.temperature,
            stop=["<|im_end|>", "<|endoftext|>"],
            repeat_penalty=1.3,
            frequency_penalty=0.3,
            stream=stream
        )

    def _generate_sync(self, formatted_messages: list[dict], max_tokens: int) -> str:
        for _attempt in range(5):
            try:
                response = self._create(formatted_messages, max_tokens, stream=False)
                return response["choices"][0]["message"]["content"].strip()
            except ValueError as e:
                if "exceed context window" not in str(e):
                    raise
                if len(formatted_messages) <= 2:
                    raise
                formatted_messages = self._trim_formatted(formatted_messages)
                logger.warning("Context window overflow, trimmed messages, retrying")
        return ""

    def _stream_sync(self, formatted_messages: list[dict], max_tokens: int, on_delta) -> str:
        buffer: list[str] = []
        for _attempt in range(5):
            try:
                stream = self._create(formatted_messages, max_tokens, stream=True)
                for chunk in stream:
                    try:
                        delta = chunk["choices"][0]["delta"].get("content")
                    except (KeyError, IndexError, TypeError):
                        delta = None
                    if delta:
                        buffer.append(delta)
                        if on_delta:
                            on_delta(delta)
                return ''.join(buffer)
            except ValueError as e:
                if "exceed context window" not in str(e):
                    raise
                if len(formatted_messages) <= 2:
                    raise
                buffer = []
                if on_delta:
                    on_delta(None)
                formatted_messages = self._trim_formatted(formatted_messages)
                logger.warning("Context window overflow while streaming, trimmed messages, retrying")
        return ''.join(buffer)

    async def _generate_check(self, system_prompt: str, messages: list[dict], max_tokens: int = None) -> list[dict]:
        formatted_messages = [{"role": "system", "content": system_prompt}]
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            formatted_messages.append({"role": role, "content": content})
        return formatted_messages

    async def _try_jcode(self, system_prompt: str, messages: list[dict]) -> str | None:
        if self.provider_name() != "jcode":
            return None
        if not self.jcode_available():
            logger.warning("llm_provider=jcode but '%s' was not found; falling back to local model", settings.jcode_command)
            return None
        try:
            async with self._lock:
                text = await self._jcode_generate(system_prompt, messages)
            logger.info("jcode (%s) response: %d chars", settings.jcode_model, len(text))
            return text
        except Exception as e:
            logger.warning("jcode generation failed: %s; falling back to local model", e)
            return None

    async def generate_async(self, system_prompt: str, messages: list[dict], max_tokens: int = None) -> str:
        jcode_text = await self._try_jcode(system_prompt, messages)
        if jcode_text is not None:
            return jcode_text
        opencode_text = await self._try_opencode(system_prompt, messages, max_tokens)
        if opencode_text is not None:
            return opencode_text
        await self._ensure_loaded()

        formatted_messages = await self._generate_check(system_prompt, messages)

        async with self._lock:
            if self._llama is None:
                return self._mock_response(messages)
            return await asyncio.to_thread(
                self._generate_sync,
                formatted_messages,
                max_tokens or settings.max_tokens
            )

    async def generate_stream(self, system_prompt: str, messages: list[dict], max_tokens: int = None, on_delta=None) -> str:
        jcode_text = await self._try_jcode(system_prompt, messages)
        if jcode_text is not None:
            if on_delta:
                on_delta(jcode_text)
            return jcode_text
        opencode_text = await self._try_opencode(system_prompt, messages, max_tokens)
        if opencode_text is not None:
            if on_delta:
                on_delta(opencode_text)
            return opencode_text
        await self._ensure_loaded()

        formatted_messages = await self._generate_check(system_prompt, messages)

        async with self._lock:
            if self._llama is None:
                text = self._mock_response(messages)
                if on_delta:
                    on_delta(text)
                return text
            return await asyncio.to_thread(
                self._stream_sync,
                formatted_messages,
                max_tokens or settings.max_tokens,
                on_delta
            )

    async def reload_model(self, model_name: str) -> None:
        basename = Path(model_name).name
        candidate = Path("models") / basename
        if basename != model_name or not candidate.exists():
            raise ValueError(f"Model not found: {model_name}")

        async with self._lock:
            SELECTION_FILE.parent.mkdir(exist_ok=True)
            SELECTION_FILE.write_text(basename, encoding="utf-8")
            self._llama = None
            await asyncio.to_thread(self._load_model_sync, candidate)
        logger.info(f"Switched model to {basename}")

    def _mock_response(self, messages: list[dict]) -> str:
        if not messages:
            return "Hello! I'm ready to communicate."

        last_msg = messages[-1].get("content", "").lower()

        if "привет" in last_msg or "hello" in last_msg:
            return "Hello! Nice to meet you. What would you like to discuss?"
        elif "программ" in last_msg or "program" in last_msg:
            return "I can help create a program for that. What should it do?"
        elif "договор" in last_msg or "agreement" in last_msg:
            return "I'm open to making an agreement. What are your terms?"
        else:
            return "Interesting. Tell me more about that."


llm_service = LLMService()