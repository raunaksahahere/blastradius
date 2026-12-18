"""Split a SQL script into statements the way psql does."""

import re

from blastradius.errors import BlastRadiusError

_TOKEN = re.compile(
    r"""
      (?P<line_comment>--[^\n]*)
    | (?P<block_comment>/\*)
    | (?P<escape_string>\b[eE]'(?:[^'\\]|\\.|'')*')
    | (?P<string>'(?:[^']|'')*')
    | (?P<identifier>"(?:[^"]|"")*")
    | (?P<dollar>(?<![\w$])\$(?:[^\W\d]\w*)?\$)
    | (?P<semicolon>;)
    | (?P<unterminated>['"])
    """,
    re.VERBOSE | re.DOTALL,
)
_COMMENT_EDGE = re.compile(r"/\*|\*/")


def split_statements(script: str) -> list[str]:
    """Return statements without comments or trailing semicolons.

    `BEGIN ATOMIC` function bodies are not supported; use a dollar-quoted body.
    """
    statements: list[str] = []
    current: list[str] = []
    position = 0

    def flush() -> None:
        statement = "".join(current).strip()
        if statement:
            statements.append(statement)
        current.clear()

    while match := _TOKEN.search(script, position):
        current.append(script[position : match.start()])
        position = match.end()
        match match.lastgroup:
            case "semicolon":
                flush()
            case "line_comment":
                pass
            case "block_comment":
                position = _end_of_block_comment(script, position)
                current.append(" ")
            case "dollar":
                tag = match.group()
                end = script.find(tag, position)
                if end < 0:
                    raise BlastRadiusError(f"unterminated {tag} quoted string")
                position = end + len(tag)
                current.append(script[match.start() : position])
            case "unterminated":
                raise BlastRadiusError(f"unterminated {match.group()} quote")
            case _:
                current.append(match.group())
    current.append(script[position:])
    flush()
    return statements


def _end_of_block_comment(script: str, position: int) -> int:
    depth = 1
    while depth:
        edge = _COMMENT_EDGE.search(script, position)
        if edge is None:
            raise BlastRadiusError("unterminated /* comment")
        depth += 1 if edge.group() == "/*" else -1
        position = edge.end()
    return position


def without_literals(statement: str) -> str:
    """The statement with strings and quoted names blanked, safe to search for keywords.

    Expects the output of `split_statements`, which has no comments left.
    """
    code: list[str] = []
    position = 0
    while match := _TOKEN.search(statement, position):
        code += [statement[position : match.start()], " "]
        position = match.end()
        if match.lastgroup == "dollar":
            position = statement.index(match.group(), position) + len(match.group())
    return "".join([*code, statement[position:]])


def parameter_count(statement: str) -> int:
    """The highest `$n` placeholder used."""
    return max(map(int, re.findall(r"\$(\d+)", without_literals(statement))), default=0)
