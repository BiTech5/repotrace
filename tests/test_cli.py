import re
import subprocess
import sys
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID

import pytest
from typer.testing import CliRunner

from repotrace import cli
from repotrace.cli import app
from repotrace.storage import BugReport, ReportStore

runner = CliRunner()

# A deterministic failing command used across the capture tests.
CMD_FAIL = [sys.executable, "-c", "import sys; print('out'); sys.exit(3)"]
CMD_OK = [sys.executable, "-c", "print('ok')"]

# Keyword name -> CLI flag, used by ``cli_opts`` below.
FLAGS = {
    "tags": "--tags",
    "severity": "--severity",
    "title": "--title",
    "keep_going": "--keep-going",
    "exit_code_only": "--exit-code-only",
    "with_replay": "--replay",
    "no_metadata": "--no-metadata",
    "no_events": "--no-events",
    "overwrite": "--overwrite",
    "function_name": "--name",
    "as_markdown": "--markdown",
    "cwd": "--cwd",
    "timeout": "--timeout",
    "output": "--output",
}


def run(*args: str) -> object:
    return runner.invoke(app, list(args), catch_exceptions=False)


def cli_opts(**kwargs) -> list[str]:
    argv: list[str] = []
    for key, value in kwargs.items():
        flag = FLAGS[key]
        if value is True:
            argv.append(flag)
        else:
            argv.extend([flag, str(value)])
    return argv


@pytest.fixture
def store(tmp_path, monkeypatch):
    root = tmp_path / "reports"
    monkeypatch.setattr(cli, "DEFAULT_STORE", str(root))
    return root


def capture_report(store, command=None, **kwargs) -> str:
    result = run(
        "capture",
        "--store",
        str(store),
        *cli_opts(**kwargs),
        *(command or CMD_FAIL),
    )
    assert result.exit_code == 3, result.output
    return result.output.split()[1]


def rewrite_exit_code(store, report_id: str, exit_code: int) -> None:
    store_obj = ReportStore(store)
    stored = store_obj.load(report_id)
    store_obj.save(
        stored.model_copy(
            update={"metadata": dict(stored.metadata, exit_code=exit_code)}
        ),
        overwrite=True,
    )


def store_report(
    store,
    report_id: str,
    *,
    title: str = "Sample failure",
    tags: list[str] | None = None,
    severity: str | None = None,
    exit_code: int | None = None,
    created_at: datetime | None = None,
) -> str:
    metadata = {} if exit_code is None else {"exit_code": exit_code}
    kwargs = {} if created_at is None else {"created_at": created_at}
    ReportStore(store).save(
        BugReport(
            id=report_id,
            title=title,
            tags=tags or [],
            severity=severity,
            metadata=metadata,
            **kwargs,
        )
    )
    return report_id


def search_ids(output: str) -> list[str]:
    return re.findall(r"^\| `([^`]+)` \|", output, re.MULTILINE)


# --- capture ------------------------------------------------------------


def test_capture_persists_report_and_exits_with_command_code(store):
    result = run("capture", "--store", str(store), *CMD_FAIL)

    assert result.exit_code == 3
    report_id = result.output.split()[1]
    assert (store / f"{report_id}.json").exists()
    assert "exit code 3" in result.output


def test_capture_exits_zero_on_success(store):
    result = run("capture", "--store", str(store), *CMD_OK)

    assert result.exit_code == 0
    assert "exit code 0" in result.output


@pytest.mark.parametrize(
    ("options", "expected"), [([], 300), (["--timeout", "12.5"], 12.5)]
)
def test_cli_command_timeout(store, options, expected):
    with patch("repotrace.capture.subprocess", wraps=subprocess) as process:
        assert run("capture", *options, "--id", "sample", *CMD_OK).exit_code == 0
        assert run("replay", *options, "sample").exit_code == 0
        assert run("replay-all", *options).exit_code == 0

    timeouts = [call.kwargs["timeout"] for call in process.run.call_args_list]
    assert timeouts == [expected, expected, expected]


def test_cli_reports_timeout_without_a_traceback(store, tmp_path):
    report_id = capture_report(store)
    output_path = tmp_path / "report.md"
    expired = subprocess.TimeoutExpired(CMD_FAIL, 300)
    with patch("repotrace.capture.subprocess") as process:
        process.run.side_effect = expired
        for args in [
            ("capture", *CMD_FAIL),
            ("replay", report_id),
            (
                "report",
                "--store",
                str(store),
                "--output",
                str(output_path),
                "--replay",
                report_id,
            ),
        ]:
            result = run(*args)
            assert result.exit_code == 2
            assert "timed out after 300 seconds" in result.output

    assert ReportStore(store).list_ids() == [report_id]
    assert not output_path.exists()


def test_replay_all_records_timeout_and_continues(store):
    first_id = capture_report(store)
    second_id = capture_report(store)
    expired = subprocess.TimeoutExpired([*CMD_FAIL, "--secret-token"], 300)
    real_run = subprocess.run
    calls = 0

    def run_once_timeout(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise expired
        return real_run(*args, **kwargs)

    with patch("repotrace.capture.subprocess.run", side_effect=run_once_timeout):
        result = run("replay-all", "--store", str(store))

    assert result.exit_code == 0
    plain = " ".join(result.output.replace("│", " ").split())
    assert "failed 1" in plain
    assert "reproduced 1" in plain
    assert "TimeoutExpired: timed out after 300 seconds" in plain
    assert "--secret-token" not in plain
    assert first_id in plain
    assert second_id in plain


def test_capture_keep_going_masks_failure(store):
    result = run("capture", "--store", str(store), "--keep-going", *CMD_FAIL)

    assert result.exit_code == 0


def test_capture_missing_command_exits_two(store):
    result = run("capture", "--store", str(store), "definitely-not-a-real-binary-xyz")

    assert result.exit_code == 2
    assert "command not found" in result.output


def test_capture_passes_tags_and_severity(store):
    report_id = capture_report(store, tags="flaky,ci", severity="high")

    result = run("show", "--store", str(store), report_id)

    assert "high" in result.output
    assert "flaky, ci" in result.output


def test_capture_keeps_repeated_runs_with_distinct_uuid_ids(store):
    first = capture_report(store)
    second = capture_report(store)

    assert first != second
    assert UUID(first).version == 4
    assert UUID(second).version == 4
    assert set(ReportStore(store).list_ids()) == {first, second}


def test_capture_accepts_explicit_id(store):
    result = run("capture", "--store", str(store), "--id", "custom-id", *CMD_FAIL)

    assert result.exit_code == 3
    assert "custom-id" in result.output
    assert (store / "custom-id.json").exists()


@pytest.mark.parametrize("keep_going", [False, True])
def test_capture_rejects_duplicate_id_before_running_command(store, keep_going):
    first = run("capture", "--store", str(store), "--id", "fixed", *CMD_FAIL)
    assert first.exit_code == 3
    original = (store / "fixed.json").read_bytes()
    marker = store.parent / "duplicate-ran.txt"
    options = ["--keep-going"] if keep_going else []

    result = run(
        "capture",
        "--store",
        str(store),
        "--id",
        "fixed",
        "--cwd",
        str(store.parent),
        *options,
        sys.executable,
        "-c",
        "from pathlib import Path; Path('duplicate-ran.txt').write_text('ran')",
    )

    assert result.exit_code == 2
    assert "already exists" in result.output
    assert "--overwrite" in result.output
    assert (store / "fixed.json").read_bytes() == original
    assert not marker.exists()


@pytest.mark.parametrize("command, exit_code", [(CMD_OK, 0), (CMD_FAIL, 3)])
def test_capture_overwrites_only_when_explicitly_requested(store, command, exit_code):
    first = run(
        "capture",
        "--store",
        str(store),
        "--id",
        "fixed",
        "--title",
        "Original",
        *CMD_FAIL,
    )
    assert first.exit_code == 3

    result = run(
        "capture",
        "--store",
        str(store),
        "--id",
        "fixed",
        "--overwrite",
        "--title",
        "Replacement",
        *command,
    )

    assert result.exit_code == exit_code
    assert "captured fixed" in result.output
    assert ReportStore(store).load("fixed").metadata["exit_code"] == exit_code
    assert ReportStore(store).load("fixed").title == "Replacement"
    assert ReportStore(store).list_ids() == ["fixed"]


def test_capture_preserves_a_report_created_while_the_command_runs(store):
    payload = '{"id": "fixed", "title": "Another capture"}'
    result = run(
        "capture",
        "--store",
        str(store),
        "--id",
        "fixed",
        "--cwd",
        str(store.parent),
        sys.executable,
        "-c",
        f"from pathlib import Path; Path('reports/fixed.json').write_text({payload!r}, encoding='utf-8')",
    )

    assert result.exit_code == 2
    assert "--overwrite" in result.output
    assert (store / "fixed.json").read_text(encoding="utf-8") == payload


@pytest.mark.parametrize("separator", [[], ["--"]])
def test_capture_forwards_child_overwrite_flag(store, separator):
    result = run(
        "capture",
        "--store",
        str(store),
        *separator,
        sys.executable,
        "-c",
        "import sys; print(sys.argv[1])",
        "--overwrite",
    )

    assert result.exit_code == 0
    report = ReportStore(store).list()[0]
    stdout = [
        event["message"]
        for event in report.metadata["events"]
        if event["kind"] == "stdout"
    ]
    assert stdout == ["--overwrite\n"]


def test_child_overwrite_flag_does_not_authorize_replacing_a_report(store):
    first = run("capture", "--store", str(store), "--id", "fixed", *CMD_OK)
    assert first.exit_code == 0
    original = (store / "fixed.json").read_bytes()

    result = run(
        "capture",
        "--store",
        str(store),
        "--id",
        "fixed",
        sys.executable,
        "-c",
        "import sys; print(sys.argv[1:])",
        "--overwrite",
    )

    assert result.exit_code == 2
    assert "already exists" in result.output
    assert (store / "fixed.json").read_bytes() == original


# --- list / show --------------------------------------------------------


def test_list_reports(store):
    first = capture_report(store)
    second = capture_report(store)

    result = run("list", "--store", str(store))

    assert result.exit_code == 0
    assert "2 report(s)" in result.output
    assert first in result.output
    assert second in result.output


def test_list_reports_empty_store(store):
    result = run("list", "--store", str(store))

    assert result.exit_code == 0
    assert "no reports stored" in result.output


def test_show_prints_fields(store):
    report_id = capture_report(store, title="boom", severity="high")

    result = run("show", "--store", str(store), report_id)

    assert result.exit_code == 0
    assert "boom" in result.output
    assert "high" in result.output
    assert "metadata" in result.output


def test_show_as_markdown(store):
    report_id = capture_report(store)

    result = run("show", "--store", str(store), report_id, "--markdown")

    assert result.exit_code == 0
    assert result.output.startswith("# Capture report:")


def test_show_missing_report_exits_two(store):
    result = run("show", "--store", str(store), "nope")

    assert result.exit_code == 2
    assert "no such report" in result.output


# --- search -------------------------------------------------------------


def test_search_by_title(store):
    store_report(store, "a", title="Database timeout")
    store_report(store, "b", title="CLI rejects --json")

    result = run("search", "--store", str(store), "--title", "database")

    assert result.exit_code == 0
    assert "Database timeout" in result.output
    assert "CLI rejects" not in result.output
    assert "1 matching report(s)" in result.output


def test_search_by_tags(store):
    store_report(store, "a", tags=["flaky", "ci"])
    store_report(store, "b", tags=["flaky", "database"])

    result = run("search", "--store", str(store), "--tags", "flaky,ci", "--markdown")

    assert result.exit_code == 0
    assert search_ids(result.output) == ["a"]


def test_search_by_severity(store):
    store_report(store, "a", severity="high")
    store_report(store, "b", severity="low")

    result = run("search", "--store", str(store), "--severity", "HIGH", "--markdown")

    assert result.exit_code == 0
    assert search_ids(result.output) == ["a"]


def test_search_by_exit_code(store):
    store_report(store, "a", exit_code=3)
    store_report(store, "b", exit_code=1)

    result = run("search", "--store", str(store), "--exit-code", "3", "--markdown")

    assert result.exit_code == 0
    assert search_ids(result.output) == ["a"]


def test_search_by_inclusive_date_range(store):
    store_report(store, "a", created_at=datetime(2026, 1, 1, 12, tzinfo=UTC))
    store_report(store, "b", created_at=datetime(2026, 1, 2, 12, tzinfo=UTC))
    store_report(store, "c", created_at=datetime(2026, 1, 3, 12, tzinfo=UTC))

    result = run(
        "search",
        "--store",
        str(store),
        "--since",
        "2026-01-02",
        "--until",
        "2026-01-02",
        "--markdown",
    )

    assert result.exit_code == 0
    assert search_ids(result.output) == ["b"]


def test_search_combines_filters(store):
    store_report(
        store,
        "a",
        title="Database timeout",
        tags=["flaky", "ci"],
        severity="high",
        exit_code=3,
    )
    store_report(
        store,
        "b",
        title="Database migration",
        tags=["database"],
        severity="high",
        exit_code=3,
    )
    store_report(
        store,
        "c",
        title="Database timeout",
        tags=["flaky", "ci"],
        severity="low",
        exit_code=3,
    )

    result = run(
        "search",
        "--store",
        str(store),
        "--title",
        "database",
        "--tags",
        "flaky,ci",
        "--severity",
        "high",
        "--exit-code",
        "3",
        "--markdown",
    )

    assert result.exit_code == 0
    assert search_ids(result.output) == ["a"]


def test_search_no_match_exits_zero_with_message(store):
    store_report(store, "a", title="Database timeout")

    result = run("search", "--store", str(store), "--title", "missing")

    assert result.exit_code == 0
    assert "no matching reports" in result.output


def test_search_empty_store(store):
    result = run("search", "--store", str(store), "--title", "anything")

    assert result.exit_code == 0
    assert "no matching reports" in result.output


def test_search_markdown_output(store):
    store_report(store, "a", title="Database timeout", severity="high", exit_code=3)

    result = run("search", "--store", str(store), "--markdown")

    assert result.exit_code == 0
    assert result.output.startswith("# Search results")
    assert "| Report | Title | Severity | Exit code | Tags | Created |" in result.output


def test_search_invalid_date_exits_two(store):
    result = run("search", "--store", str(store), "--since", "not-a-date")

    assert result.exit_code == 2
    assert "invalid date" in result.output


def test_search_rejects_reversed_date_range(store):
    result = run(
        "search",
        "--store",
        str(store),
        "--since",
        "2026-03-01",
        "--until",
        "2026-02-01",
    )

    assert result.exit_code == 2
    assert "on or before" in result.output


def test_search_rejects_empty_tags(store):
    result = run("search", "--store", str(store), "--tags", ",,")

    assert result.exit_code == 2
    assert "at least one tag" in result.output


def test_search_rejects_empty_title(store):
    result = run("search", "--store", str(store), "--title", "  ")

    assert result.exit_code == 2
    assert "cannot be empty" in result.output


# --- replay -------------------------------------------------------------


def test_replay_matched_reproduces_and_exits_zero(store):
    report_id = capture_report(store)

    result = run("replay", "--store", str(store), report_id)

    assert result.exit_code == 0
    assert "matched" in result.output
    assert "no differences" in result.output
    assert report_id in result.output


def test_replay_differs_exits_one(store):
    report_id = capture_report(store)
    rewrite_exit_code(store, report_id, 0)

    result = run("replay", "--store", str(store), report_id)

    assert result.exit_code == 1
    assert "differs" in result.output
    assert "exit code 0 -> 3" in result.output


def test_replay_keep_going_masks_difference(store):
    report_id = capture_report(store)
    rewrite_exit_code(store, report_id, 0)

    result = run("replay", "--store", str(store), report_id, "--keep-going")

    assert result.exit_code == 0


def test_replay_exit_code_only(store):
    report_id = capture_report(store)

    result = run("replay", "--store", str(store), report_id, "--exit-code-only")

    assert result.exit_code == 0
    assert "matched" in result.output


def test_replay_missing_report_exits_two(store):
    result = run("replay", "--store", str(store), "nope")

    assert result.exit_code == 2


# --- replay-all ---------------------------------------------------------


def test_replay_all_prints_table(store):
    capture_report(store)

    result = run("replay-all", "--store", str(store))

    assert result.exit_code == 0
    assert "Replay summary" in result.output
    assert "reproducibility 100%" in result.output


def test_replay_all_exits_one_when_any_differs(store):
    report_id = capture_report(store)
    rewrite_exit_code(store, report_id, 0)

    result = run("replay-all", "--store", str(store))

    assert result.exit_code == 1
    assert "differs 1" in result.output


def test_replay_all_writes_markdown(store, tmp_path):
    capture_report(store)
    destination = tmp_path / "sweep.md"

    result = run("replay-all", "--store", str(store), "--output", str(destination))

    assert result.exit_code == 0
    assert destination.read_text(encoding="utf-8").startswith("# Replay summary")


def test_replay_all_output_guards_overwrite(store, tmp_path):
    capture_report(store)
    destination = tmp_path / "sweep.md"
    destination.write_text("existing", encoding="utf-8")

    result = run("replay-all", "--store", str(store), "--output", str(destination))

    assert result.exit_code != 0
    assert destination.read_text(encoding="utf-8") == "existing"


def test_replay_all_prints_the_failure_reason(store):
    ReportStore(store).save(BugReport(id="empty", title="no command"))

    result = run("replay-all", "--store", str(store))

    assert result.exit_code == 0
    plain = result.output.replace("│", " ").replace("┃", " ")
    collapsed = " ".join(plain.split())
    assert "failed 1" in collapsed
    assert "differs 0" in collapsed
    assert "ValueError" in collapsed
    assert "does not contain a command" in collapsed


def test_replay_all_empty_store(store):
    result = run("replay-all", "--store", str(store))

    assert result.exit_code == 0
    assert "replayed 0" in result.output


# --- report -------------------------------------------------------------


def test_report_prints_markdown(store):
    report_id = capture_report(store)

    result = run("report", "--store", str(store), report_id)

    assert result.exit_code == 0
    assert result.output.startswith("# Capture report:")
    assert "## Events" in result.output


def test_report_with_replay_includes_verdict(store):
    report_id = capture_report(store)

    with patch("repotrace.capture.subprocess", wraps=subprocess) as process:
        result = run("report", "--store", str(store), report_id, "--replay")

    assert process.run.call_args.kwargs["timeout"] == 300
    assert result.exit_code == 0
    assert "# Replay report — reproduced" in result.output
    assert "## Replay outcome" in result.output


def test_report_writes_file(store, tmp_path):
    report_id = capture_report(store)
    destination = tmp_path / "nested" / "report.md"

    result = run(
        "report", "--store", str(store), report_id, "--output", str(destination)
    )

    assert result.exit_code == 0
    assert destination.read_text(encoding="utf-8").startswith("# Capture report:")
    assert "wrote" in result.output


def test_report_flags_drop_sections(store):
    report_id = capture_report(store)

    result = run(
        "report", "--store", str(store), report_id, "--no-metadata", "--no-events"
    )

    assert "## Metadata" not in result.output
    assert "## Events" not in result.output
    assert "## Summary" in result.output


def test_report_missing_report_exits_two(store):
    result = run("report", "--store", str(store), "nope")

    assert result.exit_code == 2


# --- generate -----------------------------------------------------------


def test_generate_prints_test_source(store):
    report_id = capture_report(store)

    result = run("generate", "--store", str(store), report_id)

    assert result.exit_code == 0
    assert "def test_regression_" in result.output
    assert "assert result.returncode == EXPECTED_EXIT_CODE" in result.output


def test_generate_writes_file(store, tmp_path):
    report_id = capture_report(store)
    destination = tmp_path / "test_generated.py"

    result = run(
        "generate", "--store", str(store), report_id, "--output", str(destination)
    )

    assert result.exit_code == 0
    source = destination.read_text(encoding="utf-8")
    assert source.startswith('"""')
    assert "def test_regression_" in source


def test_generate_writes_a_test_that_passes(store, tmp_path):
    report_id = capture_report(store)
    destination = tmp_path / "test_generated.py"
    run("generate", "--store", str(store), report_id, "--output", str(destination))

    completed = subprocess.run(
        [sys.executable, "-m", "pytest", str(destination), "-q"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_generate_exit_code_only(store):
    report_id = capture_report(store)

    result = run("generate", "--store", str(store), report_id, "--exit-code-only")

    assert "assert result.stdout" not in result.output


def test_generate_missing_report_exits_two(store):
    result = run("generate", "--store", str(store), "nope")

    assert result.exit_code == 2


# --- top level ----------------------------------------------------------


def test_no_args_shows_help():
    result = run()

    assert result.exit_code != 0
    assert "Usage" in result.output


def test_help_lists_commands():
    result = run("--help")

    assert result.exit_code == 0
    for name in (
        "capture",
        "list",
        "search",
        "show",
        "replay",
        "replay-all",
        "report",
        "generate",
    ):
        assert name in result.output


def test_version_command():
    result = run("version")

    assert result.exit_code == 0
    assert result.output.strip()


def test_main_is_callable():
    assert callable(cli.main)


def test_replay_all_keeps_bracketed_failure_text_literal(store):
    missing = "tools/[/red]/runner"
    ReportStore(store).save(
        BugReport(
            id="missing", title="missing command", metadata={"command": [missing]}
        )
    )

    result = run("replay-all", "--store", str(store))

    assert result.exit_code == 0
    plain = " ".join(result.output.replace("│", " ").split())
    assert "failed 1" in plain
    assert missing in plain
