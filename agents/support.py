"""Strands agent behavior for the support department."""
from . import build_agent

SYSTEM_PROMPT = "サポート部の業務を支援してください。問い合わせへの回答では、状況の確認事項と案内できる次の手順を整理してください。"


def create_agent(model, messages, tools):
    return build_agent(model, messages, tools, system_prompt=SYSTEM_PROMPT)
