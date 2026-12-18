import pytest
from blastradius.errors import BlastRadiusError
from blastradius.sqlsplit import parameter_count, split_statements


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("SELECT 1; SELECT 2;", ["SELECT 1", "SELECT 2"]),
        ("SELECT 1", ["SELECT 1"]),
        (" ;; \n-- nothing here", []),
        ("SELECT 'a;b', 'it''s;'; SELECT 2", ["SELECT 'a;b', 'it''s;'", "SELECT 2"]),
        (r"SELECT E'\';'; SELECT 2", [r"SELECT E'\';'", "SELECT 2"]),
        ('SELECT ";" FROM "a"";b"', ['SELECT ";" FROM "a"";b"']),
        ("SELECT 1 -- a; b\n, 2", ["SELECT 1 \n, 2"]),
        ("SELECT /* ; /* ; */ ; */ 1; SELECT 2", ["SELECT   1", "SELECT 2"]),
        ("SELECT '--x'; SELECT '/*'", ["SELECT '--x'", "SELECT '/*'"]),
        ("DO $$ BEGIN; END $$; SELECT 1", ["DO $$ BEGIN; END $$", "SELECT 1"]),
        ("DO $f$ a; $$ b; $f$; SELECT 1", ["DO $f$ a; $$ b; $f$", "SELECT 1"]),
        ("PREPARE p AS SELECT $1; SELECT 2", ["PREPARE p AS SELECT $1", "SELECT 2"]),
    ],
)
def test_split(script: str, expected: list[str]) -> None:
    assert split_statements(script) == expected


@pytest.mark.parametrize(
    "script", ["SELECT 'a", 'SELECT "a', "SELECT /* a", "DO $$ a", "DO $x$ $$"]
)
def test_unterminated(script: str) -> None:
    with pytest.raises(BlastRadiusError, match="unterminated"):
        split_statements(script)


@pytest.mark.parametrize(
    ("statement", "count"),
    [
        ("SELECT 1", 0),
        ("SELECT $2, $1", 2),
        ("SELECT '$1', \"$2\", $$ $3 $$, $t$ $4 $t$", 0),
        ("SELECT a$1 FROM t WHERE b = $10", 10),
    ],
)
def test_parameter_count(statement: str, count: int) -> None:
    assert parameter_count(statement) == count
