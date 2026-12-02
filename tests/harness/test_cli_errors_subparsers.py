import pytest

from harness.cli_errors import FriendlyParser


def test_subcommand_errors_keep_the_parents_tag_and_exit_code(capsys):
    root = FriendlyParser(prog="x", command="/test", tag="test")
    root.exit_code = 7
    sub = root.add_subparsers(dest="cmd")
    sub.add_parser("run").add_argument("--ok")
    with pytest.raises(SystemExit) as e:
        root.parse_args(["run", "--bad"])
    assert e.value.code == 7
    assert capsys.readouterr().err.startswith("[test] STOP:")
