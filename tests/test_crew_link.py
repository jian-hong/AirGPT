"""AirGPT's link to Netie Crew: where it may connect, what it may ask, and how it reads times."""
from __future__ import annotations

import http.server
import json
import threading

import pytest

import crew_link as c


@pytest.fixture()
def crew(monkeypatch):
    """A small stand-in for Crew over real HTTP. ``say`` holds the answers, ``asked`` what arrived."""
    say: dict = {
        ("GET", "/crew/health"): (200, {"chosen": {"path": "direct"}}),
        ("GET", "/crew/questions"): (200, []),
        ("GET", "/crew/bots/status"): (200, {"routines_on": True}),
        ("GET", "/crew/bots"): (200, []),
    }
    asked: list = []

    class H(http.server.BaseHTTPRequestHandler):
        def do(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n)) if n else None
            asked.append((self.command, self.path, body))
            code, out = say.get((self.command, self.path), (404, {"detail": "Not Found"}))
            raw = json.dumps(out).encode()
            self.send_response(code)
            if code == 302:
                self.send_header("Location", "/crew/bots")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = do_PATCH = do_DELETE = do

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("AIRGPT_CREW_URL", f"http://127.0.0.1:{srv.server_port}")
    srv.say, srv.asked = say, asked
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("url", ["http://127.0.0.1:8020", "http://localhost:8020", "http://192.168.1.9:8806", "http://100.101.2.3:8806", "https://nas.tail1.ts.net", "http://nas.local:8806", "http://[::1]:8020"])
def test_this_pc_and_the_private_network_are_allowed(monkeypatch, url):
    monkeypatch.setenv("AIRGPT_CREW_URL", url + "/")
    assert c.url() == url


@pytest.mark.parametrize("url", ["https://example.com", "http://8.8.8.8", "http://169.254.169.254", "http://0.0.0.0:8020", "file:///etc/passwd", "http://a:b@127.0.0.1:8020", "http://127.0.0.1:8020/x", "http://127.0.0.1.example.com", "http://ts.net.example.com"])
def test_any_other_address_is_refused(monkeypatch, url):
    monkeypatch.setenv("AIRGPT_CREW_URL", url)
    with pytest.raises(c.CrewError):
        c.url()
    assert c.state()["state"] == "bad_url"


def test_ready_and_each_reason_it_is_not(crew, monkeypatch):
    assert c.state()["state"] == "ready"
    crew.say[("GET", "/crew/health")] = (200, {"chosen": {"path": "freeroute"}})
    crew.say[("GET", "/crew/freeroute")] = (200, {"armed": False})
    assert c.state()["state"] == "no_model"
    crew.say[("GET", "/crew/freeroute")] = (200, {"armed": True})
    assert c.state()["state"] == "ready"
    crew.say[("GET", "/crew/questions")] = (404, {})
    assert c.state()["state"] == "operator"
    crew.say[("GET", "/crew/questions")] = (401, {})
    assert c.state()["state"] == "signin"
    crew.say[("GET", "/crew/health")] = (200, {"hello": 1})
    assert c.state()["state"] == "not_crew"
    monkeypatch.setenv("AIRGPT_CREW_URL", "http://127.0.0.1:9")
    got = c.overview()
    assert got["state"] == "off" and got["message"] and got["helpers"] == []


def test_a_redirect_is_not_followed(crew):
    crew.say[("GET", "/crew/bots")] = (302, {})
    with pytest.raises(c.CrewError):
        c.call("GET", "/bots")
    assert [a[1] for a in crew.asked] == ["/crew/bots"]


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/crew/secrets"), ("GET", "/api/crew/helpers/../vault"), ("GET", "/api/crew/helpers/abc123/../../approvals"),
    ("GET", "/api/crew/helpers/ABC%2f"), ("PUT", "/api/crew/approvals"), ("POST", "/api/crew/helpers/abc123/file"), ("DELETE", "/api/crew"), ("GET", "/api/crewx")])
def test_only_the_named_operations_exist(crew, method, path):
    assert c.handle(method, path, b"{}")[0] == 404
    assert crew.asked == [], "nothing may reach Crew"


def test_only_known_fields_reach_crew(crew):
    crew.say[("POST", "/crew/bots")] = (200, {"id": "abc123", "name": "N"})
    raw = json.dumps({"name": "N", "job": "J", "admin": True, "routines": [{"instruction": "do it", "at": "08:00", "days": ["mon"], "evil": 1}]}).encode()
    assert c.handle("POST", "/api/crew/helpers", raw)[0] == 200
    sent = crew.asked[-1][2]
    assert set(sent) == {"name", "job", "kind", "uses", "routines"}
    assert set(sent["routines"][0]) == {"name", "instruction", "at", "days", "tz", "enabled"}


def test_an_approval_needs_a_real_yes_or_no(crew):
    crew.say[("POST", "/crew/confirms/abc123")] = (200, {"ok": True})
    for bad in (b"{}", b'{"approved":"false"}', b'{"approved":1}', b"[1]", b"{"):
        assert c.handle("POST", "/api/crew/asks/abc123", bad)[0] == 400
    assert crew.asked == []
    assert c.handle("POST", "/api/crew/asks/abc123", b'{"approved":false}')[0] == 200
    assert crew.asked[-1][2] == {"approved": False}


def test_crews_own_refusal_is_shown(crew):
    crew.say[("POST", "/crew/confirms/abc123")] = (409, {"detail": "Press again when it has stopped."})
    code, got = c.handle("POST", "/api/crew/asks/abc123", b'{"approved":true}')
    assert code == 409 and got["error"] == "Press again when it has stopped."


def test_a_chat_message_makes_the_default_helper_once(crew):
    crew.say[("POST", "/crew/bots")] = (200, {"id": "abc123", "name": c.DEFAULT_HELPER})
    crew.say[("POST", "/crew/spaces/abc123/messages")] = (200, {"run_id": "r1"})
    crew.say[("POST", "/crew/bots/abc123/routines")] = (200, {"id": "f00d00", "at": "08:30", "days": []})
    assert c.hand({"text": "Write it"})["run_id"] == "r1"
    crew.say[("GET", "/crew/bots")] = (200, [{"id": "abc123", "name": c.DEFAULT_HELPER}])
    got = c.hand({"text": "News", "schedule": {"at": "08:30", "days": [], "tz": "Asia/Kuala_Lumpur"}})
    assert got["schedule"]["id"] == "f00d00"
    assert sum(a[:2] == ("POST", "/crew/bots") for a in crew.asked) == 1
    assert crew.asked[-1][2]["instruction"] == "News" and crew.asked[-1][2]["tz"] == "Asia/Kuala_Lumpur"
    with pytest.raises(c.CrewError):
        c.hand({"text": "x", "helper_id": "dead00"})


def test_the_overview_gathers_schedules_and_what_waits(crew):
    crew.say[("GET", "/crew/bots")] = (200, [{"id": "abc123", "name": "A", "routines": 1, "needs_you": 1}])
    crew.say[("GET", "/crew/bots/abc123/routines")] = (200, [{"id": "aa0001", "enabled": True, "next_run": "2026-12-26T00:00:00+00:00"}])
    crew.say[("GET", "/crew/bots/abc123/chat")] = (200, {"asks": [{"id": "cc0001", "title": "T"}]})
    crew.say[("GET", "/crew/questions")] = (200, [{"id": "dd0001", "space_id": "abc123", "state": "open"}, {"id": "dd0002", "space_id": "abc123", "state": "answered"}, {"id": "dd0003", "space_id": "other1", "state": "open"}])
    got = c.overview()
    assert got["schedules"][0]["helper"] == "A" and got["asks"][0]["id"] == "cc0001"
    assert [q["id"] for q in got["questions"]] == ["dd0001"]


WEEK = ["mon", "tue", "wed", "thu", "fri"]


@pytest.mark.parametrize("text,at,days", [
    ("每天早上8点半总结新闻", "08:30", []), ("每个工作日下午6点写日报", "18:00", WEEK), ("每周一上午9点列出任务", "09:00", ["mon"]),
    ("每星期天晚上十点备份", "22:00", ["sun"]), ("每天 07:45 看邮件", "07:45", []), ("每日中午12点提醒", "12:00", []), ("每天总结", "09:00", []),
    ("setiap hari bekerja jam 8.30 pagi semak emel", "08:30", WEEK), ("setiap hari pukul 8 malam ringkaskan", "20:00", []), ("setiap Jumaat petang tulis laporan", "17:00", ["fri"])])
def test_chinese_and_malay_times(text, at, days):
    assert c.when(text) == {"at": at, "days": days}


@pytest.mark.parametrize("text", ["总结这份文件", "今天下午3点开会", "Ringkaskan fail ini", "每天25点", "", "Summarise my notes"])
def test_text_without_a_repeating_time_gives_none(text):
    assert c.when(text) is None


def test_a_proposal_is_corrected_named_and_honest(crew):
    crew.say[("POST", "/crew/bots/propose")] = (200, {"kind": "", "name": "Setiap hari pukul", "routines": [{"name": "Ringkaskan", "at": "08:00", "days": [], "instruction": "x", "yours": True}]})
    got = c.propose({"need": "setiap hari pukul 8 malam ringkaskan"})
    assert got["routines"][0]["at"] == "20:00" and got["name"] == "Ringkaskan" and got["note"] == ""
    crew.say[("POST", "/crew/bots/propose")] = (200, {"kind": "", "name": "每天早上8点半", "routines": []})
    got = c.propose({"need": "每天早上8点半总结新闻"})
    assert got["routines"][0]["at"] == "08:30" and got["name"] == "总结新闻"
    for need in ("every 2 hours check the price", "send the invoices every month", "每个月发账单", "every other week write a report"):
        assert c.propose({"need": need})["note"], need
    assert not c.propose({"need": "every Friday 5pm write up my notes"})["note"]


def test_the_browser_routes_are_for_the_host_only():
    import clipdrop

    assert "/api/crew" in clipdrop._HOST_ONLY_PREFIXES


@pytest.mark.parametrize("text,work", [
    ("Every day at 09:30 write my report", "Write my report"), ("tell me the 3 AI news every day", "Tell me the 3 AI news"),
    ("Every Friday 5pm, write my weekly report", "Write my weekly report"), ("Every Monday and Thursday at 9:00, list the open tasks", "List the open tasks"),
    ("setiap hari pukul 8 malam ringkaskan mesyuarat", "Ringkaskan mesyuarat"), ("每个工作日早上8点半总结AI新闻", "总结AI新闻"),
    ("Look at 3 quotes and pick one", "Look at 3 quotes and pick one"), ("Meet at 5 places in town", "Meet at 5 places in town"),
    ("every day", "every day"), ("Write my daily report", "Write my daily report")])
def test_the_work_is_kept_apart_from_its_timetable(text, work):
    assert c.task(text) == work


def test_a_helper_for_the_news_may_read_the_internet(crew):
    crew.say[("POST", "/crew/bots/propose")] = (200, {"kind": "", "name": "x", "routines": [], "uses": ["files"]})
    assert "web" in c.propose({"need": "tell me the AI news"})["uses"]
    assert "web" not in c.propose({"need": "write up my notes"})["uses"]
