from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "publish-homebrew-tap.sh"
FORMULA_REL = "Formula/gramps-web-mcp.rb"


def formula_text(version: str, *, include_version: bool = True) -> str:
    version_line = f'  version "{version}"\n' if include_version else ""
    return (
        "class GrampsWebMcp < Formula\n"
        f'  url "https://example.invalid/gramps_web_mcp-{version}.tar.gz"\n'
        f"{version_line}"
        f'  sha256 "{"a" * 64}"\n'
        "end\n"
    )


class TapSandbox:
    """A local bare "tap origin" plus two clones, with no network access."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.origin = root / "origin.git"
        self.tap = root / "tap"
        self.source = root / "source" / "gramps-web-mcp.rb"
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "LC_ALL": "C",
        }
        self.git("init", "--bare", str(self.origin))
        # Point the bare origin's HEAD at main so later clones check it out.
        self.git(
            "--git-dir",
            str(self.origin),
            "symbolic-ref",
            "HEAD",
            "refs/heads/main",
        )
        self.git("clone", str(self.origin), str(self.tap))
        self.source.parent.mkdir()
        self.source.write_text(formula_text("0.8.0"), encoding="utf-8")

    def git(
        self, *args: str, cwd: Path | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.root,
            env=self.env,
            capture_output=True,
            text=True,
            check=check,
        )

    def seed_tap(self, version: str, *, content: str | None = None) -> None:
        formula = self.tap / FORMULA_REL
        formula.parent.mkdir(parents=True, exist_ok=True)
        formula.write_text(
            content if content is not None else formula_text(version),
            encoding="utf-8",
        )
        self.git("add", "--", FORMULA_REL, cwd=self.tap)
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            f"Seed tap {version}",
            cwd=self.tap,
        )
        self.git("push", "origin", "HEAD:main", cwd=self.tap)

    def run_publish(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", str(SCRIPT), *args],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def publish_args(
        self,
        version: str,
        *,
        tap_dir: Path | None = None,
        formula: Path | None = None,
    ) -> list[str]:
        return [
            "--tap-dir",
            str(tap_dir if tap_dir is not None else self.tap),
            "--formula",
            str(formula if formula is not None else self.source),
            "--version",
            version,
        ]

    def origin_head(self) -> str:
        return self.git(
            "--git-dir", str(self.origin), "rev-parse", "main"
        ).stdout.strip()

    def origin_commit_count(self) -> int:
        return int(
            self.git(
                "--git-dir", str(self.origin), "rev-list", "--count", "main"
            ).stdout.strip()
        )

    def origin_formula(self) -> str:
        return self.git(
            "--git-dir", str(self.origin), "show", f"main:{FORMULA_REL}"
        ).stdout

    def origin_files(self) -> list[str]:
        return self.git(
            "--git-dir",
            str(self.origin),
            "ls-tree",
            "-r",
            "--name-only",
            "main",
        ).stdout.splitlines()

    def origin_commit_files(self) -> list[str]:
        output = self.git(
            "--git-dir",
            str(self.origin),
            "show",
            "--pretty=format:",
            "--name-only",
            "main",
        ).stdout
        return [line for line in output.splitlines() if line.strip()]

    def tap_head(self) -> str:
        return self.git("rev-parse", "HEAD", cwd=self.tap).stdout.strip()

    def tap_formula(self) -> str:
        return (self.tap / FORMULA_REL).read_text(encoding="utf-8")

    def staged_files(self) -> list[str]:
        return self.git(
            "diff", "--cached", "--name-only", cwd=self.tap
        ).stdout.splitlines()


@pytest.fixture
def sandbox(tmp_path: Path) -> TapSandbox:
    return TapSandbox(tmp_path)


def test_repairs_stale_tap_even_when_source_formula_is_already_current(
    sandbox: TapSandbox,
) -> None:
    """A re-run with an unchanged source formula still repairs an older tap."""
    sandbox.seed_tap("0.7.0")
    source_before = sandbox.source.read_text(encoding="utf-8")

    result = sandbox.run_publish(*sandbox.publish_args("0.8.0"))

    assert result.returncode == 0, result.stderr
    assert "Published Homebrew formula for 0.8.0" in result.stdout
    assert sandbox.tap_formula() == sandbox.source.read_text(encoding="utf-8")
    assert 'version "0.8.0"' in sandbox.origin_formula()
    assert sandbox.origin_commit_count() == 2
    assert (
        sandbox.git(
            "--git-dir",
            str(sandbox.origin),
            "log",
            "-1",
            "--pretty=%s",
            "main",
        ).stdout.strip()
        == "Refresh Homebrew formula for 0.8.0"
    )
    # The source formula is an input only; publishing must not rewrite it.
    assert sandbox.source.read_text(encoding="utf-8") == source_before


def test_version_is_derived_from_url_when_version_line_is_absent(
    sandbox: TapSandbox,
) -> None:
    sandbox.seed_tap(
        "0.7.0", content=formula_text("0.7.0", include_version=False)
    )
    sandbox.source.write_text(
        formula_text("0.8.0", include_version=False), encoding="utf-8"
    )

    result = sandbox.run_publish(*sandbox.publish_args("0.8.0"))

    assert result.returncode == 0, result.stderr
    assert "Published Homebrew formula for 0.8.0" in result.stdout
    assert sandbox.tap_formula() == sandbox.source.read_text(encoding="utf-8")
    assert 'version "' not in sandbox.origin_formula()


def test_equal_version_and_content_is_noop(sandbox: TapSandbox) -> None:
    sandbox.seed_tap("0.8.0")
    before = sandbox.origin_head()

    for _ in range(2):
        result = sandbox.run_publish(*sandbox.publish_args("0.8.0"))
        assert result.returncode == 0, result.stderr
        assert "Tap formula is already current for 0.8.0" in result.stdout
        assert sandbox.origin_head() == before
        assert sandbox.origin_commit_count() == 1


@pytest.mark.parametrize(
    ("tap_version", "publish_version"),
    [("0.7.0", "0.8.0"), ("0.9.0", "0.10.0")],
)
def test_older_tap_is_updated(
    sandbox: TapSandbox, tap_version: str, publish_version: str
) -> None:
    sandbox.seed_tap(tap_version)
    sandbox.source.write_text(formula_text(publish_version), encoding="utf-8")

    result = sandbox.run_publish(*sandbox.publish_args(publish_version))

    assert result.returncode == 0, result.stderr
    assert f'version "{publish_version}"' in sandbox.origin_formula()
    assert sandbox.origin_commit_count() == 2


@pytest.mark.parametrize(
    ("tap_version", "publish_version"),
    [("0.9.0", "0.8.0"), ("0.10.0", "0.9.0")],
)
def test_newer_tap_is_not_overwritten(
    sandbox: TapSandbox, tap_version: str, publish_version: str
) -> None:
    sandbox.seed_tap(tap_version)
    sandbox.source.write_text(formula_text(publish_version), encoding="utf-8")
    before = sandbox.origin_head()

    result = sandbox.run_publish(*sandbox.publish_args(publish_version))

    assert result.returncode == 0, result.stderr
    assert f"Tap formula version {tap_version} is newer" in result.stdout
    assert sandbox.origin_head() == before
    assert sandbox.origin_commit_count() == 1
    assert f'version "{tap_version}"' in sandbox.origin_formula()
    assert f'version "{tap_version}"' in sandbox.tap_formula()


def test_rejects_prerelease_version(sandbox: TapSandbox) -> None:
    sandbox.seed_tap("0.7.0")
    sandbox.source.write_text(formula_text("0.7.0rc1"), encoding="utf-8")
    before = sandbox.origin_head()
    tap_before = sandbox.tap_formula()

    result = sandbox.run_publish(*sandbox.publish_args("0.7.0rc1"))

    assert result.returncode == 2
    assert "version must be a final X.Y.Z release" in result.stderr
    assert sandbox.origin_head() == before
    assert sandbox.tap_formula() == tap_before


@pytest.mark.parametrize(
    ("source_content", "expected_error"),
    [
        (
            "class GrampsWebMcp < Formula\n"
            '  url "https://example.invalid/gramps_web_mcp-0.8.0.tar.gz"\n'
            f'  sha256 "{"b" * 64}"\n'
            "end\n",
            "source formula version 0.8.0 does not match",
        ),
        (formula_text("0.7.0"), "source formula version 0.7.0 does not match"),
        (
            formula_text("0.7.0rc1"),
            "source formula version 0.7.0rc1 does not match",
        ),
    ],
)
def test_rejects_missing_stale_or_prerelease_source_formula(
    sandbox: TapSandbox, source_content: str, expected_error: str
) -> None:
    sandbox.seed_tap("0.9.0")
    sandbox.source.write_text(source_content, encoding="utf-8")
    origin_before = sandbox.origin_head()
    tap_before = sandbox.tap_formula()
    tap_head_before = sandbox.tap_head()

    result = sandbox.run_publish(*sandbox.publish_args("0.9.0"))

    assert result.returncode == 2
    assert expected_error in result.stderr
    if "does not match" in expected_error:
        assert "--version 0.9.0" in result.stderr
    assert sandbox.origin_head() == origin_before
    assert sandbox.tap_formula() == tap_before
    assert sandbox.tap_head() == tap_head_before


def test_invalid_arguments_are_rejected(sandbox: TapSandbox) -> None:
    sandbox.seed_tap("0.8.0")
    tap = str(sandbox.tap)
    source = str(sandbox.source)
    cases = [
        ([], "--tap-dir, --formula, and --version are required"),
        (
            ["--tap-dir", tap, "--version", "0.8.0"],
            "--tap-dir, --formula, and --version are required",
        ),
        (
            ["--tap-dir", tap, "--formula", source],
            "--tap-dir, --formula, and --version are required",
        ),
        (
            ["--formula", source, "--version", "0.8.0"],
            "--tap-dir, --formula, and --version are required",
        ),
        (
            [
                "--tap-dir",
                str(sandbox.root / "missing"),
                "--formula",
                source,
                "--version",
                "0.8.0",
            ],
            "tap directory is not a git work tree",
        ),
        (
            [
                "--tap-dir",
                str(sandbox.root),
                "--formula",
                source,
                "--version",
                "0.8.0",
            ],
            "tap directory is not a git work tree",
        ),
        (
            [
                "--tap-dir",
                tap,
                "--formula",
                str(sandbox.root / "missing.rb"),
                "--version",
                "0.8.0",
            ],
            "formula file is not readable",
        ),
        (
            ["--tap-dir", tap, "--formula", source, "--version", "0.8"],
            "version must be a final X.Y.Z release",
        ),
        (
            ["--tap-dir", tap, "--formula", source, "--version", "v0.8.0"],
            "version must be a final X.Y.Z release",
        ),
        (["--bogus"], "unknown argument: --bogus"),
        (["--tap-dir"], "--tap-dir requires a value"),
    ]
    for args, expected in cases:
        result = sandbox.run_publish(*args)
        assert result.returncode == 2, (args, result.stdout, result.stderr)
        assert expected in result.stderr, (args, result.stderr)


def test_help_exits_zero(sandbox: TapSandbox) -> None:
    result = sandbox.run_publish("--help")

    assert result.returncode == 0
    assert "Usage: scripts/publish-homebrew-tap.sh" in result.stdout


def test_script_never_uses_force_push() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    push_lines = [
        line.strip()
        for line in text.splitlines()
        if re.search(r"\bgit\s+push\b", line)
    ]

    assert push_lines, "publish script must push the tap"
    for line in push_lines:
        assert "--force" not in line
        assert re.search(r"(?:^|\s)-f(?:\s|$)", line) is None
    assert any("HEAD:main" in line for line in push_lines)


def test_non_fast_forward_push_fails_without_rewriting_origin(
    sandbox: TapSandbox,
) -> None:
    sandbox.seed_tap("0.7.0")
    other = sandbox.root / "other-clone"
    sandbox.git("clone", str(sandbox.origin), str(other))
    other_formula = other / FORMULA_REL
    other_formula.write_text(formula_text("0.7.1"), encoding="utf-8")
    sandbox.git("add", "--", FORMULA_REL, cwd=other)
    sandbox.git(
        "-c",
        "user.name=Other",
        "-c",
        "user.email=other@example.com",
        "commit",
        "-m",
        "Concurrent tap update",
        cwd=other,
    )
    sandbox.git("push", "origin", "HEAD:main", cwd=other)
    remote_before = sandbox.origin_head()
    sandbox.source.write_text(formula_text("0.8.0"), encoding="utf-8")

    result = sandbox.run_publish(*sandbox.publish_args("0.8.0"))

    assert result.returncode != 0
    assert sandbox.origin_head() == remote_before
    assert 'version "0.7.1"' in sandbox.origin_formula()
    assert sandbox.origin_commit_count() == 2
    # The local publish commit exists, but it was not force-pushed.
    assert sandbox.tap_head() != remote_before


def test_unrelated_staged_file_is_not_committed_or_pushed(
    sandbox: TapSandbox,
) -> None:
    sandbox.seed_tap("0.7.0")
    sandbox.source.write_text(formula_text("0.8.0"), encoding="utf-8")
    notes = sandbox.tap / "NOTES.txt"
    notes.write_text("local notes\n", encoding="utf-8")
    sandbox.git("add", "--", "NOTES.txt", cwd=sandbox.tap)

    result = sandbox.run_publish(*sandbox.publish_args("0.8.0"))

    assert result.returncode == 0, result.stderr
    assert sandbox.origin_commit_count() == 2
    assert sandbox.origin_commit_files() == [FORMULA_REL]
    assert "NOTES.txt" not in sandbox.origin_files()
    assert "NOTES.txt" in sandbox.staged_files()
    assert notes.read_text(encoding="utf-8") == "local notes\n"


def test_unrelated_staged_file_does_not_create_commit_when_formula_current(
    sandbox: TapSandbox,
) -> None:
    sandbox.seed_tap("0.8.0")
    notes = sandbox.tap / "NOTES.txt"
    notes.write_text("local notes\n", encoding="utf-8")
    sandbox.git("add", "--", "NOTES.txt", cwd=sandbox.tap)
    before = sandbox.origin_head()

    result = sandbox.run_publish(*sandbox.publish_args("0.8.0"))

    assert result.returncode == 0, result.stderr
    assert "Tap formula is already current for 0.8.0" in result.stdout
    assert sandbox.origin_head() == before
    assert sandbox.origin_commit_count() == 1
    assert "NOTES.txt" in sandbox.staged_files()