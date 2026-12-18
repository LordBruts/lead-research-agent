"""scripts/bootstrap_env.py must fill blanks, never overwrite, never print a secret."""

import importlib.util
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("bootstrap_env", ROOT / "scripts/bootstrap_env.py")
bootstrap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bootstrap)

TEMPLATE = """# comment stays
OPENROUTER_API_KEY=
LEAD_DB_PASSWORD=
SEARXNG_SECRET=
LEAD_DB_PORT=5434
"""


def run(tmp_path: Path, existing: str | None = None) -> tuple[dict[str, str], Path]:
    (tmp_path / ".env.example").write_text(TEMPLATE)
    env = tmp_path / ".env"
    if existing is not None:
        env.write_text(existing)
    bootstrap.main(["--env", str(env), "--template", str(tmp_path / ".env.example")])
    return bootstrap.parse_env(env.read_text()), env


def test_generates_blank_secrets_and_keeps_defaults(tmp_path):
    values, env = run(tmp_path)
    assert len(values["LEAD_DB_PASSWORD"]) == 64  # hex(32 bytes)
    assert len(values["SEARXNG_SECRET"]) == 64
    assert values["LEAD_DB_PORT"] == "5434"
    assert values["OPENROUTER_API_KEY"] == ""  # user-supplied: never invented
    assert "# comment stays" in env.read_text()


def test_never_overwrites_existing_values_and_keeps_extras(tmp_path):
    existing = "LEAD_DB_PASSWORD=keep-me\nOPENROUTER_API_KEY=sk-test\nMY_EXTRA=1\n"
    values, _ = run(tmp_path, existing)
    assert values["LEAD_DB_PASSWORD"] == "keep-me"
    assert values["OPENROUTER_API_KEY"] == "sk-test"
    assert values["MY_EXTRA"] == "1"
    assert len(values["SEARXNG_SECRET"]) == 64  # only the blank one was generated


def test_second_run_changes_nothing(tmp_path):
    first, env = run(tmp_path)
    before = env.read_text()
    run(tmp_path)
    assert env.read_text() == before


def test_file_is_private_and_output_has_no_secret(tmp_path, capsys):
    values, env = run(tmp_path)
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    printed = capsys.readouterr().out
    assert values["LEAD_DB_PASSWORD"] not in printed
    assert values["SEARXNG_SECRET"] not in printed
    assert "LEAD_DB_PASSWORD" in printed  # names are reported, values are not
