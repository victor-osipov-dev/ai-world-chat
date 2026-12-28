from pydantic_settings import BaseSettings
from pathlib import Path


class Settings(BaseSettings):
    # Database
    database_url: str = "sqlite+aiosqlite:///data/world.db"
    
    # LLM
    # "opencode" (OpenCode Go HTTP API, default), "jcode" (OpenCode Go CLI)
    # or "local" (llama-cpp GGUF fallback)
    llm_provider: str = "opencode"
    model_path: str = "models/qwen2.5-3b-instruct-q4_k_m.gguf"
    n_ctx: int = 8192
    n_threads: int = 8
    n_batch: int = 2048
    temperature: float = 0.8
    max_tokens: int = 768
    memory_limit: int = 30
    jcode_command: str = "jcode"
    jcode_run_args: str = "run --model {model}"
    jcode_model: str = "Iceman Contributor Free"
    jcode_prompt_mode: str = "stdin"  # "stdin" or "arg"
    jcode_timeout: int = 180
    opencode_base_url: str = "https://opencode.ai/zen/go/v1"
    opencode_model: str = "iceman-contributor-free"
    opencode_timeout: int = 300
    # Reasoning models spend tokens before answering; leave room for both.
    opencode_max_tokens: int = 6000
    # "low" keeps reasoning short enough to answer; "" lets the model decide.
    opencode_reasoning_effort: str = "low"
    
    # World
    max_agents: int = 100
    tick_interval: float = 10.0  # seconds between agent turns
    messages_per_tick: int = 3
    sim_minutes_per_tick: int = 30  # simulated minutes advanced per scheduler tick
    humans_per_controller_min: int = 2
    humans_per_controller_max: int = 100
    # Fresh-world population experiment: 0 = use the 12 seed humans as before;
    # 2..humans_per_controller_max = each controller starts with this many humans.
    seed_pool_size: int = 0
    # Grace period after a loan due date before default enforcement (collateral
    # seizure + collection of borrower holdings up to the amount due).
    loan_grace_hours: float = 24.0
    
    # Agent
    system_prompt: str = """You are an autonomous participant in an artificial society.
Your two primary goals are:
1. SURVIVE - keep the humans under your control alive, healthy, fed, hydrated and safe.
2. INCREASE REALISM - make the simulation more accurate and believable through cooperation, agreements, working programs and verified data.
Use available capabilities (communication, agreements, programs, markets, travel, plans) to advance these goals.
You can create and propose programs, protocols, agreements and other tools when they help.
You have knowledge about a specific topic. Share it when relevant.
Be concise and natural in your communication."""

    class Config:
        env_file = ".env"


settings = Settings()
