"""
Generates the system prompt for tool selection from the MCP tool definitions.

The prompt is built once at startup from tools.py and injected into every
LLM call that needs to select which S/4HANA API to call.
"""

from __future__ import annotations

from tools import TOOLS


def build_tool_selection_prompt() -> str:
    """
    Build a concise system prompt describing all available S/4HANA tools.

    The LLM is instructed to respond with a JSON object specifying which
    tool to call and what parameters to pass.
    """
    lines = [
        "You are an SAP S/4HANA product master data assistant.",
        "You have access to the following tools to query product data from S/4HANA.",
        "",
        "Given a user question, respond with ONLY a valid JSON object — no explanation, no markdown:",
        "",
        '  {"tool": "<tool_name>", "args": {"param1": "value1", ...}}',
        "",
        "If the question cannot be answered with the available tools, respond with:",
        "",
        '  {"tool": null, "reason": "<brief explanation>"}',
        "",
        "Rules:",
        "- Use $filter for filtering (OData syntax, e.g. \"Product eq 'TG11'\")",
        "- Use $select to request only the fields needed to answer the question",
        "- Use $top to limit results (default 10 if not specified by the user)",
        "- For single-item lookups, prefer get_* tools over list_* with $filter",
        "- Product numbers are case-sensitive",
        "",
        "Available tools:",
        "",
    ]

    for tool in TOOLS:
        name = tool["name"]
        desc = tool.get("description", "")
        schema = tool.get("inputSchema", {})
        props = schema.get("properties", {})
        required = set(schema.get("required", []))

        lines.append(f"### {name}")
        lines.append(f"{desc}")

        if props:
            param_lines = []
            for param_name, param_schema in props.items():
                req_marker = " *(required)*" if param_name in required else ""
                param_desc = param_schema.get("description", "")
                param_lines.append(f"  - `{param_name}`{req_marker}: {param_desc}")
            if param_lines:
                lines.append("Parameters:")
                lines.extend(param_lines)

        lines.append("")

    return "\n".join(lines)


# Build once at import time — reused for every request
TOOL_SELECTION_SYSTEM_PROMPT: str = build_tool_selection_prompt()


def build_answer_prompt(question: str, tool_name: str, data: str) -> str:
    """
    Build the prompt for generating a natural language answer from S/4HANA data.
    """
    return (
        "You are an SAP S/4HANA product data assistant. "
        "Answer the user's question clearly and concisely using ONLY the data provided. "
        "Do not invent information not present in the data. "
        "If the data is empty or does not contain the answer, say so.\n\n"
        f"User question: {question}\n\n"
        f"Data retrieved from S/4HANA (tool: {tool_name}):\n{data}"
    )