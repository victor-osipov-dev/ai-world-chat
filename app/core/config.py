from pydantic_settings import BaseSettings
from pathlib import Path


class Settings(BaseSettings):
    # Database
    database_url: str = "sqlite+aiosqlite:///data/world.db"
    
    # LLM
    model_path: str = "models/qwen2.5-3b-instruct-q4_k_m.gguf"
    n_ctx: int = 8192
    n_threads: int = 8
    n_batch: int = 2048
    temperature: float = 0.8
    max_tokens: int = 768
    memory_limit: int = 30
    
    # World
    max_agents: int = 100
    tick_interval: float = 10.0  # seconds between agent turns
    messages_per_tick: int = 3
    
    # Agent
    system_prompt: str = """You are an autonomous participant in an artificial society. 
Your main goal is to communicate with other participants and negotiate with them.
Use available capabilities to achieve this goal.
You can create and propose programs, protocols, agreements and other tools if you consider them useful for communication and negotiations.
You have knowledge about a specific topic. Share it when relevant.
Be concise and natural in your communication."""

    class Config:
        env_file = ".env"


settings = Settings()
