"""MCP tool rules: aws-mcp (with a static run_script scan) and configured servers."""
from __future__ import annotations

import ast
from typing import Callable, Optional

from guard_aws import boto3_call_is_read
from guard_config import GuardConfig
from guard_shell import SQL_WRITE

AWS_MCP_READ_TOOLS = {
    "search_documentation", "read_documentation", "retrieve_skill", "list_regions",
    "get_regional_availability", "get_tasks", "recommend", "suggest_aws_commands",
}
AWS_MCP_CLI_FIELDS = ("cli_command", "command")
BLOCKED_NAMES = {"getattr", "setattr", "delattr", "eval", "exec", "compile", "__import__",
                 "globals", "locals", "vars", "__builtins__", "importlib", "open"}
BLOCKED_MODULES = {"boto3", "botocore", "importlib", "subprocess", "os", "socket", "ctypes"}
ALLOWED_AWS_MCP_HELPERS = {"search_functions"}


def scan_boto3_script(code: str) -> Optional[str]:
    """None when every AWS call in the script is a literal read-only call_boto3."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError) as exc:
        return f"run_script code could not be parsed ({type(exc).__name__})"
    call_funcs = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "call_boto3":
            call_funcs.add(id(node.func))
            if node.args or any(k.arg is None for k in node.keywords):
                return "run_script passes dynamic arguments to call_boto3"
            kwargs = {k.arg: k.value for k in node.keywords}
            values = []
            for key in ("service_name", "operation_name"):
                value = kwargs.get(key)
                if not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
                    return f"run_script call_boto3 has a non-literal {key}"
                values.append(value.value)
            if not boto3_call_is_read(*values):
                return f"run_script calls {values[0]}.{values[1]}, which is not on the read-only allowlist"
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            if node.id == "call_boto3" and id(node) not in call_funcs:
                return "run_script uses call_boto3 indirectly"
            if node.id in BLOCKED_NAMES:
                return f"run_script uses {node.id}, which defeats static checking"
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr.endswith("__"):
                return f"run_script uses the dunder attribute {node.attr}"
            if isinstance(node.value, ast.Name) and node.value.id == "aws_mcp" \
                    and node.attr not in ALLOWED_AWS_MCP_HELPERS:
                return f"run_script uses the aws_mcp helper {node.attr}, which is not allowlisted"
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            for name in names:
                if name.split(".")[0] in BLOCKED_MODULES:
                    return f"run_script imports {name}"
    return None


def aws_mcp_reason(tool: str, tool_input: dict, cfg: GuardConfig,
                   analyze_shell: Callable[[str], Optional[str]]) -> Optional[str]:
    base = tool[len("aws___"):] if tool.startswith("aws___") else tool
    if base in AWS_MCP_READ_TOOLS:
        return None
    if base == "run_script":
        if cfg.strict:
            return "aws-mcp run_script while the guard config is unavailable"
        code = tool_input.get("code")
        if not isinstance(code, str):
            return "aws-mcp run_script without a code string"
        return scan_boto3_script(code)
    if base == "get_presigned_url":
        requests = tool_input.get("requests")
        if isinstance(requests, list) and requests and all(
                isinstance(r, dict) and r.get("operation") == "download" for r in requests):
            return None
        return "aws-mcp presigned URL that is not download-only"
    for field_name in AWS_MCP_CLI_FIELDS:
        command = tool_input.get(field_name)
        if isinstance(command, str) and command.strip().startswith("aws "):
            reason = analyze_shell(command)
            return f"{reason} via aws-mcp" if reason else None
    return f"aws-mcp tool {base} is not on the read-only list"


def mcp_reason(name: str, tool_input: object, cfg: GuardConfig,
               analyze_shell: Callable[[str], Optional[str]]) -> Optional[str]:
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    for server in cfg.aws_mcp_servers:
        prefix = f"mcp__{server}__"
        if name.startswith(prefix):
            return aws_mcp_reason(name[len(prefix):], tool_input, cfg, analyze_shell)
    tool = name.rsplit("__", 1)[-1]
    for rule in cfg.mcp_sql_tools:
        if name.startswith(rule.prefix):
            sql = " ".join(str(tool_input.get(f, "")) for f in rule.fields)
            if SQL_WRITE.search(sql):
                return f"SQL write or DDL through {name}"
    for rule in cfg.mcp_write_tools:
        if name.startswith(rule.prefix) and rule.write_pattern.search(tool):
            return f"write tool {tool} on a guarded MCP server"
    return None
