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

    def _generate_sync(self, formatted_messages: list[dict], max_tokens: int) -> str:
        response = self._llama.create_chat_completion(
            messages=formatted_messages,
            max_tokens=max_tokens,
            temperature=settings.temperature,
            stop=["<|im_end|>", "<|endoftext|>"],
            repeat_penalty=1.3,
            frequency_penalty=0.3
        )
        return response["choices"][0]["message"]["content"].strip()

    async def generate_async(self, system_prompt: str, messages: list[dict], max_tokens: int = None) -> str:
        await self._ensure_loaded()

        formatted_messages = [{"role": "system", "content": system_prompt}]
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            formatted_messages.append({"role": role, "content": content})

        async with self._lock:
            if self._llama is None:
                return self._mock_response(messages)
            return await asyncio.to_thread(
                self._generate_sync,
                formatted_messages,
                max_tokens or settings.max_tokens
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