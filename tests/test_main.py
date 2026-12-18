"""Entry-point behaviour: config layering, placeholder detection, --check."""

import sys
from datetime import date
from pathlib import Path

import pytest

from app import log_archive
from app.config import load_config
from app.main import main, warn_about_placeholders

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.yaml"


def write(tmp_path, text, name="config.yaml"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


REAL = """
dashboard:
  username: admin
  password: a-real-password
accounts:
  - name: Primary
    email: real@example.com
    password: a-real-secret
    applications:
      - schedule_id: "72856817"
"""


def test_no_warnings_for_real_values(tmp_path):
    assert warn_about_placeholders(load_config(write(tmp_path, REAL))) == []


def test_placeholder_email_and_password_are_flagged(tmp_path):
    text = REAL.replace("real@example.com", "you@example.com").replace(
        "a-real-secret", "REPLACE_ME"
    )
    warnings = warn_about_placeholders(load_config(write(tmp_path, text)))
    assert any("email" in w for w in warnings)
    assert any("password" in w for w in warnings)


def test_placeholder_dashboard_password_is_flagged(tmp_path):
    text = REAL.replace("password: a-real-password", "password: change-me-before-exposing")
    warnings = warn_about_placeholders(load_config(write(tmp_path, text)))
    assert any("dashboard.password" in w for w in warnings)


def test_placeholder_detection_is_case_insensitive(tmp_path):
    text = REAL.replace("a-real-secret", "Replace_Me")
    assert warn_about_placeholders(load_config(write(tmp_path, text)))


def test_shipped_example_is_all_placeholders(tmp_path):
    """The example must not look configured, or a user could run it unedited."""
    text = EXAMPLE.read_text(encoding="utf-8").replace(
        'password: ""', 'password: "x"'
    )
    warnings = warn_about_placeholders(load_config(write(tmp_path, text)))
    assert any("email" in w for w in warnings)


def test_check_succeeds_on_a_real_config(tmp_path, capsys):
    path = write(tmp_path, REAL)
    assert main(["--config", str(path), "--check"]) == 0
    out = capsys.readouterr().out
    assert "configuration is valid" in out
    # The summary must show what the user asked to see.
    assert "Primary" in out
    assert "72856817" in out


def test_check_reports_placeholders_and_fails(tmp_path, capsys):
    text = REAL.replace("a-real-secret", "REPLACE_ME")
    path = write(tmp_path, text)
    assert main(["--config", str(path), "--check"]) == 1
    out = capsys.readouterr().out
    assert "placeholder" in out


def test_check_rejects_a_broken_config(tmp_path, capsys):
    path = write(tmp_path, "accounts: []\n")
    assert main(["--config", str(path), "--check"]) == 2
    assert "configuration error" in capsys.readouterr().out


def test_check_reports_a_missing_file(tmp_path, capsys):
    assert main(["--config", str(tmp_path / "nope.yaml"), "--check"]) == 2
    assert "config.example.yaml" in capsys.readouterr().out


def test_main_archives_console_with_default_three_day_retention(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "logs"
    directory.mkdir()
    for day in ("2026-12-05", "2026-12-06", "2026-12-07"):
        (directory / f"watcher-{day}.log").write_text("old output\n", encoding="utf-8")
    monkeypatch.setenv("USVISA_LOG_DIR", str(directory))
    monkeypatch.delenv("USVISA_LOG_RETENTION_DAYS", raising=False)

    class LogDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 8)

    monkeypatch.setattr(log_archive, "date", LogDate)
    path = write(tmp_path, REAL)
    assert main(["--config", str(path), "--check"]) == 0
    output = capsys.readouterr().out
    assert "configuration is valid" in output
    assert (directory / "watcher-2026-12-08.log").read_text(encoding="utf-8") == output
    assert sorted(p.name for p in directory.iterdir()) == [
        "watcher-2026-12-06.log", "watcher-2026-12-07.log", "watcher-2026-12-08.log",
    ]


def test_archive_rotates_across_midnight_and_appends_after_restart(tmp_path, monkeypatch, capsys):
    today = date(2026, 12, 8)

    class LogDate(date):
        @classmethod
        def today(cls):
            return today

    monkeypatch.setattr(log_archive, "date", LogDate)
    (tmp_path / "unrelated.log").touch()
    (tmp_path / "watcher-2026-12-07.log").touch()
    with log_archive.archive_console(tmp_path, retention_days=2):
        print("before midnight", flush=True)
        today = date(2026, 12, 9)
        print("after midnight", file=sys.stderr, flush=True)
    with log_archive.archive_console(tmp_path, retention_days=2):
        print("after restart", flush=True)

    assert not (tmp_path / "watcher-2026-12-07.log").exists()
    assert (tmp_path / "unrelated.log").exists()
    assert (tmp_path / "watcher-2026-12-08.log").read_text(encoding="utf-8") == "before midnight\n"
    assert (tmp_path / "watcher-2026-12-09.log").read_text(encoding="utf-8") == "after midnight\nafter restart\n"
    console = capsys.readouterr()
    assert console.out == "before midnight\nafter restart\n"
    assert console.err == "after midnight\n"


def test_store_path_derives_from_data_dir(tmp_path):
    text = REAL + "\ndata_dir: /var/lib/usvisa\n"
    cfg = load_config(write(tmp_path, text))
    assert cfg.store_file == Path("/var/lib/usvisa/store.json")


def test_obsolete_state_file_key_is_reported(tmp_path, capsys):
    text = REAL + '\nstate_file: data/state.json\n'
    load_config(write(tmp_path, text))
    assert "obsolete" in capsys.readouterr().out


def test_test_telegram_without_config_exits_2(tmp_path, capsys):
    path = write(tmp_path, REAL)
    assert main(["--config", str(path), "--test-telegram"]) == 2
    assert "Telegram is not configured" in capsys.readouterr().out


def test_worker_log_does_not_interleave_under_concurrency(tmp_path, capsys):
    import re
    from concurrent.futures import ThreadPoolExecutor
    from app.notifier import TelegramNotifier
    from app.store import Store
    from app.worker import Worker

    cfg = load_config(write(tmp_path, REAL + f"\ndata_dir: {tmp_path}\n"))
    w = Worker(cfg, Store(path=cfg.store_file), TelegramNotifier(cfg.telegram, logger=lambda m: None))
    log_dir = tmp_path / "logs"

    with log_archive.archive_console(log_dir, retention_days=2):
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(w.log, f"line-{i}") for i in range(80)]
            for fut in futs:
                fut.result()

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 80
    pattern = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}\] line-\d+$")
    assert all(pattern.match(line) for line in lines)
