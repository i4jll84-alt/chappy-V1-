"""Read-only RSS board session owned by the regular research recorder."""

import json
import os
import queue
import re
import subprocess
import threading
from pathlib import Path

CODE = re.compile(r"[0-9][0-9A-Z]{3}")


class BoardReader:
    """Keep subscriptions alive between captures; EOF releases our unsaved book."""

    def __init__(self, project):
        self.project = project
        self.process = None
        self.answers = queue.Queue()

    def _open(self):
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        process = subprocess.Popen(
            [
                str(shell),
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(self.project / "scripts/read_rakuten_board.ps1"),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        answers = queue.Queue()

        def receive():
            try:
                for line in process.stdout:
                    answers.put(line)
            finally:
                answers.put(None)

        self.process = process
        self.answers = answers
        threading.Thread(target=receive, daemon=True).start()

    def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        try:
            process.stdin.close()
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            process.kill()
            process.wait(timeout=5)
        finally:
            process.stdout.close()

    def sample(self, codes):
        if (
            not isinstance(codes, list)
            or len(codes) != len(set(codes))
            or any(not isinstance(code, str) or not CODE.fullmatch(code) for code in codes)
        ):
            raise ValueError("invalid_rakuten_board_codes")
        if not codes:
            self.close()
            return {"state": "idle", "items": []}
        try:
            if self.process is not None and self.process.poll() is not None:
                self.close()
            if self.process is None:
                self._open()
            self.process.stdin.write((json.dumps({"codes": codes}) + "\n").encode("ascii"))
            self.process.stdin.flush()
            line = self.answers.get(timeout=8)
            data = json.loads(line) if line is not None else None
            if not isinstance(data, dict) or data.get("state") not in {"read", "unavailable"}:
                raise ValueError("invalid_board_output")
            return data
        except (OSError, ValueError, queue.Empty):
            self.close()
            return {"state": "unavailable", "reason": "board_reader_unavailable", "items": []}


def capture_board(project, at, reader):
    """Refresh late decisions/holdings every regular poll, including reconnects."""
    from zoneinfo import ZoneInfo

    try:
        from trading_system.research.c500_rakuten import capture_codes

        codes = capture_codes(project, at.astimezone(ZoneInfo("Asia/Tokyo")).date().isoformat())
        return {**reader.sample(codes), "requested_codes": codes}
    except (ImportError, OSError, ValueError, KeyError):
        reader.close()
        return {"state": "unavailable", "reason": "board_target_unavailable", "items": []}


def save_board_samples(db, data, start, end):
    """Preserve raw cells only for structurally verified, actually timed reads."""
    from datetime import UTC, datetime

    result = {"rakuten_board_state": "idle", "rakuten_board_targets": 0, "rakuten_board_samples": 0}
    if data is None:
        return result
    result["rakuten_board_state"] = data.get("state", "unavailable")
    codes = data.get("requested_codes", [])
    result["rakuten_board_targets"] = len(codes)
    if data.get("state") != "read":
        result["rakuten_board_reason"] = data.get("reason")
        return result
    rows = []
    try:
        items = data["items"]
        if (
            not isinstance(items, list)
            or [x["symbol"] for x in items] != codes
            or any(not isinstance(c, str) or not CODE.fullmatch(c) for c in codes)
            or len(set(codes)) != len(codes)
        ):
            raise ValueError("board_symbols_mismatch")
        for item in items:
            fields = item["fields"]
            if not isinstance(fields, dict):
                raise ValueError("board_fields_invalid")
            stamp = datetime.fromisoformat(item["known_at"].replace("Z", "+00:00"))
            if stamp.tzinfo is None or not start <= stamp <= end:
                raise ValueError("board_read_clock_invalid")
            rows.append(
                (
                    item["symbol"],
                    stamp.astimezone(UTC).isoformat(),
                    json.dumps(
                        fields,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                        allow_nan=False,
                    ),
                )
            )
    except (KeyError, ValueError, TypeError, AttributeError):
        result["rakuten_board_state"] = "invalid_snapshot"
        return result
    db.executemany(
        "INSERT INTO rakuten_board_samples(symbol,known_at,fields_json) VALUES(?,?,?)", rows
    )
    result["rakuten_board_samples"] = len(rows)
    return result
