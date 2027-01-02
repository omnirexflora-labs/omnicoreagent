"""Your agent. Change this file, then run: docker compose restart agent

The model comes from .env (AGENT_PROVIDER, AGENT_MODEL, and AGENT_BASE_URL for a
server that speaks the OpenAI API, such as a local one), its key from LLM_API_KEY.
"""

import os

from omnicoreagent import OmniCoreAgent, ToolRegistry

tools = ToolRegistry()


# A tool is a function of yours. idempotent=True says that a repeat does no harm,
# so a call that a crash cut off is simply made again. Without it, you are asked.
@tools.register_tool("word_count", idempotent=True)
def word_count(text: str) -> int:
    """Count the words in a text."""
    return len(text.split())


model = {
    "provider": os.environ.get("AGENT_PROVIDER") or "openai",
    "model": os.environ.get("AGENT_MODEL") or "gpt-5.4-mini",
}
if os.environ.get("AGENT_BASE_URL"):
    model["base_url"] = os.environ["AGENT_BASE_URL"]

agent = OmniCoreAgent(
    name="my-agent",
    system_instruction="You are a helpful assistant. Keep notes in your files when asked to remember something.",
    model_config=model,
    local_tools=tools,
)
