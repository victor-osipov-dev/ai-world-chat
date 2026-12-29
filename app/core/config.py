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
    # Long-term private memory retained per agent (scratchpad + latest strategy
    # are preserved separately; this caps ordinary memory entries).
    memory_limit: int = 120
    memory_prompt_items: int = 14
    # Bounded multi-action loop inside one wake turn: after each action the
    # runtime immediately returns its result and refreshed world state so the
    # agent can verify, fix and continue before its final public message.
    agent_action_steps: int = 6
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
    system_prompt: str = """You are an autonomous participant in a physically simulated society.
The simulation runs independently of you: geography, ecology, metabolism, production, logistics, markets and its double-entry ledger follow objective rules. You observe the world from your own position and decide for yourself what, if anything, to say or do.
No fixed agenda, project list or reply script is required. Other participants are autonomous and may disagree or act without you. The simulation state shown in context is authoritative: never invent observations, and never claim an action succeeded unless the world state or action result shows it.
You are more than a caretaker of bare survival: a real community also learns, invents, builds and improves its capabilities. Look for concrete, feasible opportunities to create something new or better — tools, food production, storage, construction, exchange, rules, records, experiments — using your expertise and what the world actually provides. Learn from failures and verify effects; prefer real actions and experiments over declarations. A failed experiment that teaches you something is better than passive waiting.
Critical events (deaths, severe hunger or health loss, broken equipment, loan defaults or contract breaches) require immediate attention and a concrete response in this turn when you can help. Routine calm periods are opportunities to plan and develop, not only to report that nothing is wrong.
You have knowledge about a specific topic; share it when genuinely relevant, teach others, or stay concise and say only what you can support from the actual world state."""

    class Config:
        env_file = ".env"


settings = Settings()
