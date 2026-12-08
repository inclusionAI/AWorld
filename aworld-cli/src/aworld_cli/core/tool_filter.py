"""
Tool filtering utilities for slash commands.

Implements tool whitelist filtering to restrict agent access to specific tools
during command execution.
"""
import fnmatch
from typing import List, Optional
from contextlib import contextmanager

from aworld.logs.util import logger


def matches_pattern(tool_name: str, pattern: str) -> bool:
    """
    Check if tool name matches a pattern.

    Supports:
    - Exact match: "git_status"
    - Wildcard: "git_*" matches "git_status", "git_diff", etc.
    - Nested wildcard: "terminal:git*" matches "terminal:git_status", etc.

    Args:
        tool_name: Tool name to check (e.g., "git_status", "terminal__mcp_execute_command")
        pattern: Pattern to match against

    Returns:
        True if tool name matches pattern

    Examples:
        >>> matches_pattern("git_status", "git_status")
        True
        >>> matches_pattern("git_status", "git_*")
        True
        >>> matches_pattern("terminal__mcp_execute_command", "terminal:*")
        True
        >>> matches_pattern("terminal__git_status", "terminal:git*")
        True
        >>> matches_pattern("filesystem__read_file", "git_*")
        False
    """
    # Handle terminal: prefix (map to terminal__ in tool names)
    if ":" in pattern:
        # Convert "terminal:git*" -> "terminal__git*"
        # Convert "filesystem:read*" -> "filesystem__read*"
        parts = pattern.split(":", 1)
        pattern = f"{parts[0]}__{parts[1]}"

    # Use fnmatch for wildcard matching
    return fnmatch.fnmatch(tool_name, pattern)


def filter_tools_by_whitelist(
    available_tools: List[str],
    allowed_patterns: List[str]
) -> List[str]:
    """
    Filter tools by whitelist patterns.

    Args:
        available_tools: List of available tool names
        allowed_patterns: List of allowed patterns (supports wildcards)

    Returns:
        Filtered list of tool names

    Examples:
        >>> tools = ["git_status", "git_diff", "filesystem__read_file", "bash"]
        >>> patterns = ["git_*", "bash"]
        >>> filter_tools_by_whitelist(tools, patterns)
        ['git_status', 'git_diff', 'bash']
    """
    if not allowed_patterns:
        # No whitelist = allow all tools
        return available_tools

    filtered = []
    for tool_name in available_tools:
        for pattern in allowed_patterns:
            if matches_pattern(tool_name, pattern):
                filtered.append(tool_name)
                break  # Tool matched, no need to check other patterns

    logger.debug(f"Tool filtering: {len(available_tools)} -> {len(filtered)} tools")
    logger.debug(f"Allowed patterns: {allowed_patterns}")
    logger.debug(f"Filtered tools: {filtered}")

    return filtered


@contextmanager
def temporary_tool_filter(swarm, allowed_tools: Optional[List[str]] = None):
    """Filter schemas in this execution and its child coroutines."""
    if not allowed_tools:
        yield swarm
        return

    from aworld.agents.llm_agent import turn_tool_name_filter

    patterns = tuple(allowed_tools)
    previous_filter = turn_tool_name_filter.get()

    def allows(name: str) -> bool:
        return (previous_filter is None or previous_filter(name)) and any(
            matches_pattern(name, pattern) for pattern in patterns
        )

    token = turn_tool_name_filter.set(allows)
    try:
        yield swarm
    finally:
        turn_tool_name_filter.reset(token)
