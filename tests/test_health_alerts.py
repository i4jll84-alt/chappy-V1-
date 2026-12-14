import json
import os
from datetime import datetime
from unittest.mock import Mock

import httpx
import pytest

from trading_system import health_alerts as a

DAY = "2026-12-14"
URL = "https://discord.com/api/webhooks/" + "1" * 18 + "/" + "x" * 64


@pytest.fixture(autouse=True)
def isolated_user_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))


def snapshot(issue=None):
    return {
        "components": {
            "kabu_panel": {
                "state": "prompt" if issue else "recording",
                "issues": [issue] if issue else [],
                "reason": "SECRET",
            }
        },
        "issues": [],
    }


def report(issue=None):
    return {
        "next": {"date": DAY},
        "finished_at": DAY + "T15:15:30+09:00",
        "before": snapshot(issue),
        "after": snapshot(issue),
    }


def test_masked_data_debounce_and_recovery(tmp_path, monkeypatch):
    secret = tmp_path / "helper"
    secret.write_bytes(b"encrypted")
    monkeypatch.setattr(a, "path", lambda: secret)
    monkeypatch.setattr(a, "protect", lambda *args, **kw: URL.encode())
    send = Mock(return_value=("sent", 0))

    def check(issue=None):
        return a.process(tmp_path, report(issue), {}, network=lambda *_: ["15:10:43"], deliver=send)

    assert check("SECRET")["state"] == "sent"
    first = send.call_args.args[1]
    assert "SECRET" not in first and "入力" in first and "15:10:43" in first
    assert check("SECRET")["state"] == "idle" and send.call_count == 1
    assert check()["state"] == "sent"
    assert "復旧" in send.call_args.args[1]
    assert check()["state"] == "idle" and send.call_count == 2
    saved = next((tmp_path / "alerts").glob("*.json")).read_text()
    assert "SECRET" not in saved and URL not in saved


def test_delivery_failure_retains_pending_without_saving_endpoint(tmp_path, monkeypatch):
    secret = tmp_path / "helper"
    secret.write_bytes(b"encrypted")
    monkeypatch.setattr(a, "path", lambda: secret)
    monkeypatch.setattr(a, "protect", lambda *args, **kw: URL.encode())
    send = Mock(side_effect=[RuntimeError(URL), ("sent", 0)])

    def check():
        return a.process(tmp_path, report("no_data"), {}, network=lambda *_: [], deliver=send)

    assert check()["pending"] == 1
    assert URL not in next((tmp_path / "alerts").glob("*.json")).read_text()
    assert check()["pending"] == 0 and send.call_count == 2


def test_no_registration_no_traffic(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "path", lambda: tmp_path / "absent")
    send = Mock()
    r = a.process(tmp_path, report("no_data"), {}, network=lambda *_: [], deliver=send)
    assert r["state"] == "disabled"
    send.assert_not_called()


def test_webhook_allowlist_wait_rate_limiting_and_no_redirect():
    called = []

    def mock(req):
        assert req.url.params["wait"] == "true"
        assert json.loads(req.content)["allowed_mentions"] == {"parse": []}
        called.append(True)
        return httpx.Response(429, json={"retry_after": 301.8})

    t = httpx.MockTransport(mock)
    for url in (
        "http://localhost",
        URL + "?x=1",
        URL.replace("discord.com", "discord.com.example"),
    ):
        assert a.send(url, "test", transport=t)[0] == "invalid_destination"
    assert a.send(URL, "test", transport=t) == ("rate_limited", 302)
    assert len(called) == 1
    assert (
        a.send(
            URL,
            "test",
            transport=httpx.MockTransport(
                lambda req: httpx.Response(302, headers={"Location": "https://example.org"})
            ),
        )[0]
        == "send_failed"
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_synthetic_dpapi_round_trip():
    data = b"synthetic-value"
    secured = a.protect(data)
    assert data not in secured and a.protect(secured, decrypt=True) == data


def test_dhcp_reads_only_event_times(monkeypatch):
    runner = Mock(return_value=Mock(stdout=b"15:10:43\r\nprivate\n"))
    monkeypatch.setattr(a.subprocess, "run", runner)
    monkeypatch.setenv("SystemRoot", "C:/Windows")
    t = datetime.fromisoformat(DAY + "T15:15:30+09:00")
    assert a.dhcp_events(t, t) == ["15:10:43"]
    assert "Id=1002" in runner.call_args.args[0][-1]


def test_short_station_disconnect_is_one_incident_and_restores_all_channels(tmp_path):
    log = tmp_path / "NetLib.Server.20261214.log"
    log.write_text(
        "15:10:43.4847,E,11111,0011 切断検知:DD(private)\n"
        "15:10:43.4939,E,11111,0012 切断検知:FF(private)\n"
        "15:10:44.0303,E,11111,0012 予期せぬエラー:FF(private)\n"
        "15:10:45.6410,I,11111,0013 接続完了:FF(private)\n"
        "15:10:45.6420,I,11111,0014 接続完了:DD(private)\n",
        encoding="cp932",
    )
    before = datetime.fromisoformat(DAY + "T15:05:00+09:00")
    middle = datetime.fromisoformat(DAY + "T15:10:45.641+09:00")
    after = datetime.fromisoformat(DAY + "T15:15:00+09:00")
    changes, opened = a.station_events(before, middle, [], folder=tmp_path)
    assert changes == [["15:10:43", "problem", "station"]] and opened == ["DD"]
    changes, opened = a.station_events(middle, after, opened, folder=tmp_path)
    assert changes == [["15:10:45", "recovered", "station"]] and not opened
    assert "private" not in a.render(changes)


def test_pending_restart_still_requires_fresh_data():
    current, events = a.changes(report("stale"), {"kabu_panel": "kabu_input"})
    assert not events and current
    value = report()
    value["after"]["components"]["kabu_panel"]["manual_stop"] = True
    assert a.changes(value, current) == (current, [])
