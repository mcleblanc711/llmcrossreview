"""The one exception every service raises.

Services return dataclasses and raise ``LLMCrossreviewError``; they never print and never
call ``SystemExit``, so the CLI and a later MCP server can share them.
"""

from __future__ import annotations


class LLMCrossreviewError(Exception):
    """A refusal or failure, with a message meant for the operator."""
