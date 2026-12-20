import logging
import os

from app.observability import operational_logs


def test_separate_topics_no_payloads_or_exception_messages(tmp_path, capsys):
    secret = "dummy-private-string"
    with operational_logs(tmp_path):
        logging.getLogger("lpradar.scanner").info("manual_scan", extra={"count": 3})
        logging.getLogger("lpradar.fills").info("confirmed_sell", extra={"size": 20})
        logging.getLogger("lpradar.trading").info("farm_started", extra={"daily": secret})
        logging.getLogger("httpx").warning("GET https://example.com/bot%s", secret)
        try:
            raise RuntimeError(secret)
        except RuntimeError:
            logging.getLogger("lpradar.trading").exception("farm_failed")
    with operational_logs(tmp_path, worker=True):
        logging.getLogger("lpradar.recovery").info("recovery_completed", extra={"snapshots": 2})
    logs = {p.stem: p.read_text() for p in tmp_path.glob("*.log")}
    assert set(logs) == {"scanner", "fills", "trading", "errors", "recovery"}
    assert "manual_scan count=3" in logs["scanner"]
    assert "confirmed_sell size=20" in logs["fills"]
    assert "farm_started" in logs["trading"]
    assert "recovery_completed snapshots=2" in logs["recovery"]
    assert "farm_failed error=RuntimeError" in logs["errors"]
    assert "confirmed_sell" not in logs["trading"]
    assert "farm_started" not in logs["errors"]
    assert secret not in "".join(logs.values()) + capsys.readouterr().err
    if os.name == "posix":
        assert all(p.stat().st_mode & 0o077 == 0 for p in tmp_path.iterdir())


def test_rollover_limits_retention(tmp_path):
    with operational_logs(tmp_path, max_bytes=110, backups=2):
        for count in range(12):
            logging.getLogger("lpradar.scanner").info("manual_scan", extra={"count": count})
    assert sorted(p.name for p in tmp_path.glob("scanner*")) == [
        "scanner.log",
        "scanner.log.1",
        "scanner.log.2",
    ]
    assert "count=11" in (tmp_path / "scanner.log").read_text()


def test_log_storage_failure_does_not_block_bot(tmp_path, capsys):
    path = tmp_path / "file"
    path.touch()
    with operational_logs(path):
        logging.getLogger("lpradar.trading").error("farm_failed")
    assert "file logging unavailable" in capsys.readouterr().err
