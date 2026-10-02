"""CLI smoke tests (offline)."""

from typer.testing import CliRunner

from stlc.cli import app

runner = CliRunner()


def test_coverage_command_reports_before_and_after(tmp_path):
    result = runner.invoke(app, ["coverage", "--t", "2", "--out", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "50.56" in result.output and "100.00" in result.output
    assert (tmp_path / "coverage_t2.json").exists()


def test_brd_show_reports_version_and_no_drift():
    result = runner.invoke(app, ["brd", "show"])
    assert result.exit_code == 0, result.output
    assert "[v1.0]" in result.output or "[v1." in result.output
    assert "rules drift: none" in result.output
