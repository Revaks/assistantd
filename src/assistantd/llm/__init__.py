"""Stage 5 LLM interface (spec §13): an Ollama client plus a tool-calling service.

Everything here is optional and off by default (`policy.llm.enabled: false`): when the LLM is
unavailable, slash commands and automation keep working untouched.
"""
