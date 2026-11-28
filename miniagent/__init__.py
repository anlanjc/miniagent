"""miniagent：自研 mini Agent 框架（零 Agent 框架依赖）。

公开入口：
    from miniagent import Agent, AgentConfig, MockLLM, ToolRegistry, tool
"""
from .approvals import ApprovalHub, ApprovalRequest
from .context import CompressionEvent, ContextConfig
from .core import Agent, AgentConfig, AgentEvent, AgentResult
from .llm import LLMError, LLMProvider, LLMResponse, MockLLM, OpenAICompatibleLLM, ToolCallReq
from .tools import Tool, ToolError, ToolRegistry, tool

__all__ = [
    "Agent", "AgentConfig", "AgentEvent", "AgentResult", "ApprovalHub", "ApprovalRequest",
    "CompressionEvent", "ContextConfig",
    "LLMError", "LLMProvider", "LLMResponse", "MockLLM", "OpenAICompatibleLLM", "ToolCallReq",
    "Tool", "ToolError", "ToolRegistry", "tool",
]
