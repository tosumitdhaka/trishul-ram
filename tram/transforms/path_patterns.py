"""Helpers for simple dotted-path wildcard matching."""

from __future__ import annotations


class CompiledPathPattern:
    """Pre-split dotted-path wildcard pattern for fast repeated matching."""

    __slots__ = ("pattern", "tokens", "length", "fixed_pairs")

    def __init__(self, pattern: str) -> None:
        self.pattern = pattern
        self.tokens: tuple[str, ...] = tuple(pattern.split("."))
        self.length: int = len(self.tokens)
        self.fixed_pairs: tuple[tuple[int, str], ...] = tuple(
            (idx, token) for idx, token in enumerate(self.tokens) if token != "*"
        )

    def matches(self, path: str) -> bool:
        """Return True if *path* matches this compiled wildcard pattern."""
        return self.matches_tokens(path.split("."))

    def matches_tokens(self, path_tokens: list[str] | tuple[str, ...]) -> bool:
        """Return True if pre-split *path_tokens* match this compiled pattern."""
        if len(path_tokens) != self.length:
            return False
        for idx, expected in self.fixed_pairs:
            if path_tokens[idx] != expected:
                return False
        return True


def has_path_pattern(path: str) -> bool:
    """Return True when the dotted path contains wildcard segments."""
    return "*" in path.split(".")


def path_matches_pattern(path: str, pattern: str) -> bool:
    """Match dotted paths with single-segment `*` wildcards only."""
    path_tokens = path.split(".")
    pattern_tokens = pattern.split(".")
    if len(path_tokens) != len(pattern_tokens):
        return False
    return all(
        pattern_token == "*" or pattern_token == path_token
        for path_token, pattern_token in zip(path_tokens, pattern_tokens, strict=False)
    )
