"""Strands agent behavior for the sales department."""
from . import build_agent

SYSTEM_PROMPT = "営業部の業務を支援してください。提案や顧客への説明を求められたら、要点と確認が必要な事項を整理してください。"


def create_agent(model, messages, tools):
    return build_agent(model, messages, tools, system_prompt=SYSTEM_PROMPT)
