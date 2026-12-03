"""Filtering a command's output in the server, in place of the router's pipes.

Pipes are refused on every platform. Over NETCONF Junos drops most of them without saying
so (match, except, count, find, last, ...), which hands back the whole output as if it had
been filtered. On the Cisco command lines some pipes write files (redirect, tee, append,
file). The parameters of execute_command do the filtering instead, the same way everywhere.
"""
import re

LONGEST = 200           # characters of a pattern


def piped(command):
    """Whether the command has a pipe outside double quotes."""
    return "|" in re.sub(r'"[^"]*"', "", command)


REFUSAL = ("pipes are not accepted. Use this tool's parameters instead: include and exclude "
           "(regular expressions, for `| match`, `| include`, `| except`, `| exclude`), head "
           "and tail (a number of lines), count=true. For the configuration use get_config, "
           "which has format and compare_rollback.")


def pattern(text, what):
    if len(text) > LONGEST:
        raise ValueError(f"{what} is longer than {LONGEST} characters")
    try:
        return re.compile(text, re.IGNORECASE)
    except re.error as error:
        raise ValueError(f"{what} is not a regular expression: {error}") from error


def shape(text, include="", exclude="", head=0, tail=0, count=False):
    """The lines that match `include` and not `exclude`, then the first `head` or the last
    `tail` of them, or how many there are. Patterns ignore case, as the routers' do."""
    if head < 0 or tail < 0:
        raise ValueError("head and tail are numbers of lines, 0 for all")
    if head and tail:
        raise ValueError("give head or tail, not both")
    if not (include or exclude or head or tail or count):
        return text
    lines = text.splitlines()
    if include:
        wanted = pattern(include, "include")
        lines = [line for line in lines if wanted.search(line)]
    if exclude:
        unwanted = pattern(exclude, "exclude")
        lines = [line for line in lines if not unwanted.search(line)]
    if count:
        return f"Count: {len(lines)} lines"
    if head:
        lines = lines[:head]
    if tail:
        lines = lines[-tail:]
    return "\n".join(lines) or "(no lines match)"
