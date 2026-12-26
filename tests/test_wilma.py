import json

import httpx
import pytest

import config
import wilma
from frontends import common
from tools import mail
from tools import wilma as wilma_tools

LOGIN_PAGE = """<form><input type="text" name="Login"><input type="password" name="Password">
<input type="hidden" name="SESSIONID" value=""><input type="hidden" name="returnpath" value="">
<input type="submit" name="submit" value="Kirjaudu sisään"></form>"""

ROLES = {
    "payload": [
        {"type": "passwd", "name": "Parent", "slug": ""},
        {"type": "guardian", "name": "Bertta Esimerkki", "slug": "/!1001"},
        {"type": "guardian", "name": "Aapo Esimerkki", "slug": "/!1002"},
    ]
}

MESSAGES = {
    "Messages": [
        {
            "Id": 5,
            "Subject": "Pidä huolta! -koulupoliisikonsertit Esimerkkilässä",
            "TimeStamp": "2026-10-19 16:08",
            "Sender": "Rehtori Meikäläinen",
            "Status": 1,
            "Replies": 0,
        },
        {
            "Id": 4,
            "Subject": "Retki",
            "TimeStamp": "2026-10-10 09:00",
            "Sender": "Opettaja",
            "Status": 0,
        },
    ]
}

DETAIL = {
    "messages": [
        {
            "Id": 5,
            "Subject": "Pidä huolta! -koulupoliisikonsertit Esimerkkilässä",
            "TimeStamp": "2026-10-19 16:08",
            "Sender": "Rehtori Meikäläinen",
            "Recipients": ["Huoltajat"],
            "ContentHtml": "<p>Hei!</p><p>Konsertti on <b>torstaina</b>.</p>",
            "ReplyList": [
                {
                    "Id": 9,
                    "TimeStamp": "2026-10-19 17:00",
                    "Sender": "Toinen",
                    "ContentHtml": "<p>Kiitos</p>",
                }
            ],
        }
    ]
}


NEWS_LIST_HTML = """<div class="panel-body">
<h2 class="no-border">19.10.</h2>
<div class="margin-bottom well"><h3>Syysloma</h3><p class="sub-text">Loma alkaa</p>
<span class="horizontal-link-container small"><a href="/!1001/news/301">Lue lisää</a>
<a href="/!1001/profiles/teachers/7" class="profile-link" title="Rehtori R">Reh</a></span>
<span class="vismaicon vismaicon-locked" title="Pysyvä tiedote"></span></div>
<h2 class="no-border">1.9.</h2>
<div class="margin-bottom well"><h3>Vanhempainilta</h3>
<span class="small"><a href="/!1001/news/302">Lue lisää</a></span></div>
</div>
<div class="panel"><div class="panel-body"><h2>Pysyvät tiedotteet</h2>
<div><a href="/!1001/news/301">Syysloma</a></div><div><a href="/!1001/news/300">Lukuvuositiedote</a></div></div></div>
<div class="panel"><div class="panel-body"><h2>Vanhat tiedotteet</h2>
<div><a href="/!1001/news/250">Kevätjuhla</a></div></div></div>"""

NEWS_DETAIL_HTML = """<html><head><title>
  Syysloma - Wilma</title></head><body><div class="panel-body"><h2>Syysloma</h2>
<div class="margin-bottom hidden" id="news-content"><p>Loma on <b>viikolla 42</b>.</p>
<p><a href="https://example.com/loma.pdf">Lomatiedote</a></p></div>
<div class="horizontal-link-container"><span><a href="/!1001/profiles/teachers/7" class="profile-link">Rehtori R</a></span>
<span class="small pull-right">Julkaistu 19.10.2026</span></div></div></body></html>"""


class FakeWilma:
    """Minimal Wilma: form login, roles, message list, message detail, bulletins."""

    def __init__(self, password="pw", mfa=False):
        self.password = password
        self.mfa = mfa
        self.valid_sids: set[str] = set()
        self.logins = 0
        self.calls: list[str] = []
        self.detail_json = True
        self.news_json = False
        self.roles_status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(f"{request.method} {path}")
        if path == "/login" and request.method == "GET":
            return httpx.Response(200, html=LOGIN_PAGE)
        if path == "/token":
            return httpx.Response(200, json={"Wilma2LoginID": "tok"})
        if path == "/login":
            form = dict(httpx.QueryParams(request.content.decode()))
            assert form["SESSIONID"] == "tok"
            if form["Password"] != self.password:
                return httpx.Response(303, headers={"location": "/?loginfailed"})
            self.logins += 1
            sid = f"sid{self.logins}"
            self.valid_sids = {sid}
            loc = "/mfa" if self.mfa else "/?checkcookie"
            return httpx.Response(
                303, headers={"location": loc, "set-cookie": f"Wilma2SID={sid}; Path=/"}
            )
        if path == "/mfa":
            return httpx.Response(200, html='<input id="mfa-formkey" value="fk1">')
        if path == "/api/v1/accounts/me/mfa/otp/check":
            form = dict(httpx.QueryParams(request.content.decode()))
            ok = form["formkey"] == "fk1" and json.loads(form["payload"])[
                "otp"
            ] == wilma.totp("JBSWY3DPEHPK3PXP")
            return httpx.Response(200, json={"payload": {"success": ok}})
        if (
            request.headers.get("cookie", "").removeprefix("Wilma2SID=")
            not in self.valid_sids
        ):
            return httpx.Response(302, headers={"location": "/login"})
        if path == "/forbidden":
            return httpx.Response(403)
        if path == "/":
            return httpx.Response(
                200,
                html='<a href="/!1001/">Bertta Esimerkki</a><a href="/!1001/messages">Viestit</a>',
            )
        if path == "/api/v1/accounts/me/roles":
            return httpx.Response(self.roles_status, json=ROLES)
        if path.endswith("/messages/list"):
            return httpx.Response(200, json=MESSAGES)
        if path.endswith("/messages/5"):
            if request.url.params.get("format") == "json" and self.detail_json:
                return httpx.Response(200, json=DETAIL)
            if request.url.params.get("format") == "json":
                return httpx.Response(404)
            return httpx.Response(
                200,
                html=(
                    '<div id="page-content-area"><h1>Vanha viesti</h1><table class="proptable">'
                    "<tr><th>Lähettäjä</th><td>Opettaja X</td></tr><tr><th>Lähetetty</th><td>19.10.2026 16:08</td></tr>"
                    '</table><div class="ckeditor hidden"><p>Vanhan Wilman sisältö</p></div></div>'
                ),
            )
        if path.endswith("/news"):
            if self.news_json:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 301,
                            "Title": "Syysloma",
                            "Published": "2026-10-19 08:00",
                        },
                        {
                            "id": 302,
                            "Title": "Vanhempainilta",
                            "Published": "2026-09-01 08:00",
                        },
                    ],
                )
            return httpx.Response(200, html=NEWS_LIST_HTML)
        if path.endswith("/news/301"):
            return httpx.Response(200, html=NEWS_DETAIL_HTML)
        return httpx.Response(404)


@pytest.fixture
def fake():
    return FakeWilma()


@pytest.fixture
def client(fake):
    return wilma.WilmaClient(
        "https://w.example", "u", "pw", transport=httpx.MockTransport(fake)
    )


@pytest.fixture
def patched(monkeypatch, client):
    monkeypatch.setattr(wilma, "get_client", lambda: client)
    return client


def test_totp_rfc6238_vector():
    # RFC 6238 appendix B, SHA1 secret "12345678901234567890", T=59 → 94287082 (last 6 digits).
    assert wilma.totp("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", at=59) == "287082"


def test_login_lazy_and_session_reused(client, fake):
    assert [s["name"] for s in client.students()] == [
        "Bertta Esimerkki",
        "Aapo Esimerkki",
    ]
    client.list_messages("1001")
    client.list_messages("1002")
    assert fake.logins == 1
    assert "GET /!1001/messages/list" in fake.calls


def test_relogin_when_session_cancelled(client, fake):
    client.list_messages("1001")
    fake.valid_sids = set()  # e.g. the parent logged in from a browser
    msgs = client.list_messages("1001")
    assert fake.logins == 2
    assert msgs[0]["id"] == 5


def test_bad_password_disables_further_logins(fake):
    c = wilma.WilmaClient(
        "https://w.example", "u", "wrong", transport=httpx.MockTransport(fake)
    )
    with pytest.raises(wilma.WilmaAuthError):
        c.list_messages(None)
    n = len(fake.calls)
    with pytest.raises(wilma.WilmaAuthError):
        c.list_messages(None)
    assert len(fake.calls) == n


def test_mfa_with_totp_secret():
    fake = FakeWilma(mfa=True)
    c = wilma.WilmaClient(
        "https://w.example",
        "u",
        "pw",
        "JBSWY3DPEHPK3PXP",
        transport=httpx.MockTransport(fake),
    )
    assert c.list_messages("1001")[0]["unread"] is True
    assert "POST /api/v1/accounts/me/mfa/otp/check" in fake.calls


def test_mfa_without_secret_is_actionable():
    fake = FakeWilma(mfa=True)
    c = wilma.WilmaClient(
        "https://w.example", "u", "pw", transport=httpx.MockTransport(fake)
    )
    with pytest.raises(wilma.WilmaAuthError, match="wilma_totp_secret"):
        c.list_messages(None)


def test_message_detail_json(client):
    msg = client.get_message("1001", 5)
    assert msg["sent_at"] == "2026-10-19T16:08+03:00"
    assert "**torstaina**" in msg["content"]
    assert msg["recipients"] == ["Huoltajat"]
    assert msg["replies"][0]["content"] == "Kiitos"


def test_message_detail_html_fallback(client, fake):
    fake.detail_json = False
    msg = client.get_message("1001", 5)
    assert msg["subject"] == "Vanha viesti"
    assert msg["sender"] == "Opettaja X"
    assert "Vanhan Wilman sisältö" in msg["content"]


def test_match_messages_truncated_subject_and_time():
    msgs = wilma.parse_message_list(MESSAGES)
    subj = "Viesti Wilmasta: Pidä huolta! -koulupoliisikonsertit Esi"
    assert [m["id"] for m in wilma.match_messages(msgs, subj, "19.10.2026 16:08")] == [
        5
    ]
    assert wilma.match_messages(msgs, subj, "19.10.2026 18:00") == []
    assert wilma.match_messages(msgs, "Viesti Wilmasta: Jotain muuta", None) == []


def test_find_wilma_message_dedups_across_children(patched):
    out = wilma_tools.find_wilma_message(
        "Viesti Wilmasta: Pidä huolta! -koulupoliisikonsertit Esi", "19.10.2026 16:08"
    )
    assert out["status"] == "found"
    assert out["students"] == ["Aapo Esimerkki", "Bertta Esimerkki"]
    assert "Konsertti" in out["content"]


def test_find_wilma_message_not_found(patched):
    assert (
        wilma_tools.find_wilma_message("Viesti Wilmasta: Ei ole")["status"]
        == "not_found"
    )


def test_list_and_read_tools(patched):
    out = wilma_tools.list_wilma_messages(student="bertta", unread_only=True)
    assert len(out["students"]) == 1
    assert [m["id"] for m in out["students"][0]["messages"]] == [5]
    msg = wilma_tools.read_wilma_message(5, student="1001")
    assert msg["student_name"] == "Bertta Esimerkki"
    with pytest.raises(ValueError, match="no Wilma student"):
        wilma_tools.list_wilma_messages(student="nobody")


def test_slash_wilma_parse_and_format(patched):
    kwargs = common.parse_wilma_args("--student bertta --unread --count 3")
    assert kwargs == {
        "student": "bertta",
        "folder": "inbox",
        "unread_only": True,
        "limit": 3,
    }
    text = common.format_wilma_result(wilma_tools.list_wilma_messages(**kwargs))
    assert "**Bertta Esimerkki**" in text
    assert "`5`" in text
    assert "[UNREAD]" in text


def test_get_client_requires_config(cfg_file, write_config):
    write_config(cfg_file)
    wilma.reset_client()
    with pytest.raises(ValueError, match="WILMA_USERNAME"):
        wilma.get_client()


def test_wilma_env_overrides(cfg_file, write_config, monkeypatch):
    write_config(cfg_file, wilma_url="https://a.example")
    monkeypatch.setenv("WILMA_USERNAME", "envuser")
    monkeypatch.setenv("WILMA_PASSWORD", "envpw")
    config.reset_cache()
    cfg = config.get_config()
    assert (cfg.wilma_url, cfg.wilma_username, cfg.wilma_password) == (
        "https://a.example",
        "envuser",
        "envpw",
    )


def test_403_on_live_session_does_not_relogin(client, fake):
    client.list_messages("1001")
    with pytest.raises(wilma.WilmaError, match="HTTP 403"):
        client.get("/forbidden")
    assert fake.logins == 1


def test_transient_roles_failure_is_not_cached(client, fake):
    fake.roles_status = 503
    with pytest.raises(wilma.WilmaError, match="HTTP 503"):
        client.students()
    fake.roles_status = 200
    assert len(client.students()) == 2


def test_missing_roles_api_falls_back_to_home_page(client, fake):
    fake.roles_status = 404
    assert client.students() == [{"number": "1001", "name": "Bertta Esimerkki"}]


def test_wilma_notification_detection():
    notif = {"from": "esimerkki@inschool.fi", "subject": "Viesti Wilmasta: Retki"}
    assert mail._is_wilma_notification(notif)
    assert not mail._is_wilma_notification(
        {"from": "esimerkki@inschool.fi", "subject": "Tiedote"}
    )
    assert not mail._is_wilma_notification(
        {"from": "x@example.com", "subject": "Viesti Wilmasta: Retki"}
    )


def test_parse_timestamp_short_date_and_published_prefix():
    from datetime import datetime

    today = datetime.now(wilma._TZ)
    dt = wilma.parse_timestamp("Julkaistu 27.9.")
    assert dt is not None and (dt.month, dt.day) == (9, 27)
    assert dt.year in (today.year, today.year - 1)
    assert (dt.date() - today.date()).days <= 180
    dt = wilma.parse_timestamp("Julkaistu 7.10.2025")
    assert dt is not None and dt.isoformat() == "2025-10-07T00:00:00+03:00"
    assert wilma.parse_timestamp("31.2.") is None


def test_parse_news_list_html():
    items = wilma.parse_news_list_html(NEWS_LIST_HTML)
    assert [i["id"] for i in items] == [301, 302, 300, 250]
    first = items[0]
    assert first["title"] == "Syysloma"
    assert first["author"] == "Rehtori R"
    assert first["pinned"] and not first["archived"]
    assert first["published"].startswith(f"{first['published'][:4]}-10-19")
    assert items[1] == {
        "id": 302,
        "title": "Vanhempainilta",
        "published": items[1]["published"],
        "author": None,
        "pinned": False,
        "archived": False,
    }
    assert items[2]["pinned"] and items[2]["published"] is None
    assert items[3]["archived"] and items[3]["title"] == "Kevätjuhla"


def test_parse_news_html_detail():
    item = wilma.parse_news_html(NEWS_DETAIL_HTML, 301)
    assert item["title"] == "Syysloma"
    assert item["author"] == "Rehtori R"
    assert item["published"] == "2026-10-19T00:00+03:00"
    assert "**viikolla 42**" in item["content"]
    assert item["links"] == [
        {"label": "Lomatiedote", "url": "https://example.com/loma.pdf"}
    ]


def test_news_list_json_when_wilma_speaks_it(client, fake):
    fake.news_json = True
    items = client.list_news("1001")
    assert [i["id"] for i in items] == [301, 302]
    assert items[0]["published"] == "2026-10-19T08:00+03:00"


def test_list_and_read_news_tools(patched):
    out = wilma_tools.list_wilma_news(student="bertta", since="2026-10-01")
    (block,) = out["students"]
    ids = [i["id"] for i in block["news"]]
    # 302 (1.9.) is before `since`; 300 is pinned+undated and kept; 250 is archived and hidden.
    assert ids == [301, 300]
    with_older = wilma_tools.list_wilma_news(student="bertta", include_older=True)
    assert [i["id"] for i in with_older["students"][0]["news"]] == [301, 302, 300, 250]
    item = wilma_tools.read_wilma_news(301, student="1001")
    assert item["student_name"] == "Bertta Esimerkki"
    assert "viikolla 42" in item["content"]
    with pytest.raises(ValueError, match="since"):
        wilma_tools.list_wilma_news(since="not a date")


def test_wilma_bulletin_notification_hint(monkeypatch):
    monkeypatch.setattr(
        mail, "get_config", lambda: type("C", (), {"wilma_url": "https://w"})()
    )
    emails = [
        {"from": "esimerkki@inschool.fi", "subject": "Uusia tiedotteita Wilmassa"},
        {"from": "esimerkki@inschool.fi", "subject": "Viesti Wilmasta: Retki"},
        {"from": "x@example.com", "subject": "Uusia tiedotteita"},
    ]
    mail.attach_handler_hints(emails)
    assert "list_wilma_news" in emails[0]["hint"]
    assert "find_wilma_message" in emails[1]["hint"]
    assert "hint" not in emails[2]
