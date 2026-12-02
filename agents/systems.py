"""Strands agent behavior for the systems department."""
from . import build_agent

SYSTEM_PROMPT = "システム部の業務を支援してください。技術的な質問では、確認できた事実、確認手順、必要な前提を整理してください。"


def create_agent(model, messages, tools):
    return build_agent(model, messages, tools, system_prompt=SYSTEM_PROMPT)
