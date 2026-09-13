from llama_cpp import Llama
from app.core.config import settings
from pathlib import Path
import asyncio
import logging
import os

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
        return self._resolve_model_path().name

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

    async def generate_async(self, system_prompt: str, messages: list[dict], max_tokens: int = None) -> str:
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