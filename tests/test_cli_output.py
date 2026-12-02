import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("python_flags", [[], ["-u"]], ids=["buffered", "unbuffered"])
def test_cli_exits_quietly_when_stdout_reader_closes(python_flags):
    reader, writer = os.pipe()
    os.close(reader)
    try:
        result = subprocess.run(
            [sys.executable, *python_flags, "-m", "legion", "help", "attacks"],
            stdout=writer,
            stderr=subprocess.PIPE,
            timeout=10,
        )
    finally:
        os.close(writer)
    assert result.returncode == 1
    assert result.stderr == b""


def test_cli_help_preserves_output_with_an_open_reader():
    result = subprocess.run(
        [sys.executable, "-m", "legion", "help", "attacks"],
        capture_output=True,
        timeout=10,
        check=True,
    )
    assert b"# Attacks:" in result.stdout
    assert result.stderr == b""


def test_an_einval_that_isnt_a_closed_stdout_still_raises(monkeypatch):
    """On Windows a closed pipe fails with EINVAL; any other EINVAL must not be swallowed as one."""
    import errno
    from legion import cli

    def broken(argv=None):
        raise OSError(errno.EINVAL, "Invalid argument")
    monkeypatch.setattr(cli, "_main", broken)
    with pytest.raises(OSError):
        cli.main(["status"])
