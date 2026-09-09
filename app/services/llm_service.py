from llama_cpp import Llama
from app.core.config import settings
from pathlib import Path
import logging

logger = logging.getLogger(__name__)


class LLMService:
    def __init__(self):
        self._llama = None
    
    def load_model(self):
        model_path = Path(settings.model_path)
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
    
    def generate(self, system_prompt: str, messages: list[dict], max_tokens: int = None) -> str:
        if self._llama is None:
            return self._mock_response(messages)
        
        formatted_messages = [{"role": "system", "content": system_prompt}]
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            formatted_messages.append({"role": role, "content": content})
        
        response = self._llama.create_chat_completion(
            messages=formatted_messages,
            max_tokens=max_tokens or settings.max_tokens,
            temperature=settings.temperature,
            stop=["<|im_end|>", "<|endoftext|>"],
            repeat_penalty=1.3,
            frequency_penalty=0.3
        )
        
        return response["choices"][0]["message"]["content"].strip()
    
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
