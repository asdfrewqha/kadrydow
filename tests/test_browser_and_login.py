"""Tests for managed browser auth (CDP cookies), httpx jar conversion, and real login/password flows."""
from __future__ import annotations

import asyncio
import http.cookiejar
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

PIPELINE_ROOT = Path(__file__).resolve().parent.parent
if str(PIPELINE_ROOT) not in sys.path:
    sys.path.insert(0, str(PIPELINE_ROOT))

from app.browser_auth import cdp_cookies_to_netscape, find_chromium_browser
from app.config import BinaryResolver
from app.main import create_app
from app.models import AppSettings
from app.providers.base import ProviderAuthError
from app.providers.kinopub import KinopubProvider
from app.providers.torrent_rt import RuTrackerProvider
from app.providers.web_hls import WebHlsProvider
from app.security import CredentialVault, cookies_netscape_to_dict, httpx_jar_to_netscape


def test_cdp_and_httpx_jar_to_netscape_multidomain():
    cdp_sample = [
        {"name": "bb_session", "value": "sess123", "domain": ".rutracker.org", "path": "/", "secure": True, "expires": 1999999999},
        {"name": "other", "value": "skip", "domain": ".example.org", "path": "/", "secure": False, "expires": -1},
        {"name": "bb_data", "value": "abc", "domain": "rutracker.org", "path": "/forum/", "secure": False, "expires": 0},
    ]
    text, count = cdp_cookies_to_netscape(cdp_sample, ("rutracker.org",))
    assert count == 2
    parsed = cookies_netscape_to_dict(text)
    assert parsed == {"bb_session": "sess123", "bb_data": "abc"}

    # Ensure duplicate cookie names on different domains never raise CookieConflict
    jar = http.cookiejar.CookieJar()
    for dom, val in ((".rutracker.org", "one"), ("sub.rutracker.org", "two")):
        c = http.cookiejar.Cookie(
            version=0, name="sid", value=val, port=None, port_specified=False,
            domain=dom, domain_specified=True, domain_initial_dot=dom.startswith("."),
            path="/", path_specified=True, secure=True, expires=1999999999,
            discard=False, comment=None, comment_url=None, rest={}, rfc2109=False,
        )
        jar.set_cookie(c)
    ntext, ncount = httpx_jar_to_netscape(jar, "rutracker")
    assert ncount == 2
    assert "one" in ntext and "two" in ntext


def test_find_chromium_browser_detects_installed_browser():
    # On Windows test host Chrome/Edge is installed
    browser = find_chromium_browser()
    if sys.platform == "win32":
        assert browser is not None and browser.is_file()


def test_rutracker_login_uses_cp1251_and_handles_captcha(tmp_path: Path):
    vault = CredentialVault(vault_dir=tmp_path, force_file_fallback=True)
    cfg = AppSettings(rutracker_base_url="https://rutracker.org")
    prov = RuTrackerProvider(cfg, vault, BinaryResolver(cfg))

    captured_body: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="<html><form><input name='login_username'></form></html>")
        captured_body.append(request.content)
        resp = httpx.Response(
            200,
            text="<html>OK</html>",
            headers={"Set-Cookie": "bb_session=RT_OK_999; Domain=.rutracker.org; Path=/; HttpOnly"},
        )
        return resp

    orig_client = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return orig_client(*args, **kwargs)

    with patch("app.providers.torrent_rt.httpx.AsyncClient", side_effect=mock_client):
        res = asyncio.run(prov.login_with_password("Юзер", "pass123"))

    assert res["ok"] is True
    assert captured_body, "Expected POST body"
    body_str = captured_body[0].decode("ascii")
    # "Вход" in CP1251 is %C2%F5%EE%E4 (NOT UTF-8 %D0%92%D1%85%D0%BE%D0%B4!)
    assert "%C2%F5%EE%E4" in body_str.upper()
    assert "%D0%92" not in body_str.upper()
    saved = vault.get("rutracker")
    assert "bb_session\tRT_OK_999" in saved["cookies_netscape"]

    # CAPTCHA page raises clear Russian ProviderAuthError
    def captcha_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><input name='cap_sid' value='123'></html>")

    with patch(
        "app.providers.torrent_rt.httpx.AsyncClient",
        side_effect=lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(captcha_handler), **kw),
    ):
        with pytest.raises(ProviderAuthError) as exc_info:
            asyncio.run(prov.login_with_password("Юзер", "pass123"))
    assert "капчу" in str(exc_info.value).lower()


def test_kinopub_password_oauth_and_web_csrf_fallback(tmp_path: Path):
    vault = CredentialVault(vault_dir=tmp_path, force_file_fallback=True)
    cfg = AppSettings()
    prov = KinopubProvider(cfg, vault, BinaryResolver(cfg))
    orig_client = httpx.AsyncClient

    # Case 1: OAuth2 password grant succeeds
    def oauth_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "KP_TOK_1", "refresh_token": "KP_REF_1"})

    with patch(
        "app.providers.kinopub.httpx.AsyncClient",
        side_effect=lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(oauth_ok), **kw),
    ):
        res = asyncio.run(prov.login_with_password("user@mail.ru", "pw"))
    assert res["ok"] is True and res["mode"] == "api_token"
    assert vault.get("kinopub")["api_token"] == "KP_TOK_1"

    # Case 2: OAuth fails -> CSRF web login succeeds
    vault.delete("kinopub")
    posted_forms: list[str] = []

    def web_fallback(request: httpx.Request) -> httpx.Response:
        if "oauth2/token" in str(request.url):
            return httpx.Response(400, json={"error": "unsupported_grant_type"})
        if request.method == "GET":
            return httpx.Response(200, text='<input type="hidden" name="_csrf-frontend" value="CSRF123">')
        posted_forms.append(request.content.decode("utf-8", errors="ignore"))
        return httpx.Response(
            200,
            text="<html>logged in</html>",
            headers={"Set-Cookie": "_identity-frontend=IDENT_OK; Domain=.kino.watch; Path=/; HttpOnly"},
        )

    with patch(
        "app.providers.kinopub.httpx.AsyncClient",
        side_effect=lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(web_fallback), **kw),
    ):
        res2 = asyncio.run(prov.login_with_password("user@mail.ru", "pw"))
    assert res2["ok"] is True and res2["mode"] == "cookies"
    assert any("CSRF123" in f for f in posted_forms)


def test_dle_web_login_and_api_endpoints(tmp_path: Path):
    vault = CredentialVault(vault_dir=tmp_path / "v", force_file_fallback=True)
    cfg = AppSettings()
    prov = WebHlsProvider(cfg, vault, BinaryResolver(cfg))
    orig_client = httpx.AsyncClient

    def dle_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="<html><meta charset='utf-8'></html>")
        return httpx.Response(
            200,
            text="<html>ok</html>",
            headers=[
                ("Set-Cookie", "dle_user_id=42; Domain=.kinogo1.biz; Path=/"),
                ("Set-Cookie", "dle_password=hash; Domain=.kinogo1.biz; Path=/; HttpOnly"),
            ],
        )

    with patch(
        "app.providers.web_hls.httpx.AsyncClient",
        side_effect=lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(dle_handler), **kw),
    ):
        res = asyncio.run(prov.login_with_password("https://mov.kinogo1.biz/", "u", "p", vault_key="kinogo"))
    assert res["ok"] is True
    assert vault.summary("kinogo")["has_active_session"] is True

    # API endpoint validation & browser-login status
    app = create_app(db_path=tmp_path / "api.db", vault_dir=tmp_path / "v2")
    with TestClient(app) as client:
        st = client.get("/api/credentials/rutracker/browser-login/status")
        assert st.status_code == 200
        assert st.json()["active"] is False

        bad = client.post("/api/credentials/rutracker/login", json={"username": "", "password": ""})
        assert bad.status_code == 400


def _bencode_simple(obj) -> bytes:
    if isinstance(obj, int):
        return f"i{obj}e".encode()
    if isinstance(obj, bytes):
        return f"{len(obj)}:".encode() + obj
    if isinstance(obj, dict):
        items = sorted(obj.items(), key=lambda kv: kv[0])
        return b"d" + b"".join(_bencode_simple(k) + _bencode_simple(v) for k, v in items) + b"e"
    raise TypeError(type(obj))


def test_rutracker_cloudflare_and_502_diagnostics_and_local_torrent(tmp_path: Path, monkeypatch):
    import app.providers.torrent_rt as rt_mod
    from app.models import TaskRecord
    from app.providers.base import ProviderError

    torrents_dir = tmp_path / "torrents"
    torrents_dir.mkdir()
    monkeypatch.setattr(rt_mod, "TORRENTS_DIR", torrents_dir)

    vault = CredentialVault(vault_dir=tmp_path / "v", force_file_fallback=True)
    cfg = AppSettings(disk1_path=str(tmp_path / "d1"))
    prov = RuTrackerProvider(cfg, vault, BinaryResolver(cfg))
    orig_client = httpx.AsyncClient

    # 1. Cloudflare 403 challenge on login.php
    def cf_login(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            text="<title>Just a moment...</title>",
            headers={"cf-mitigated": "challenge"},
        )

    with patch(
        "app.providers.torrent_rt.httpx.AsyncClient",
        side_effect=lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(cf_login), **kw),
    ):
        with pytest.raises(ProviderAuthError) as exc_cf:
            asyncio.run(prov.login_with_password("user", "pw"))
    assert "cloudflare" in str(exc_cf.value).lower()
    assert "не принял логин" not in str(exc_cf.value).lower()

    # 2. 502 Bad Gateway on login.php -> retryable ProviderError mentioning 502
    def gw_502(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="Bad Gateway")

    with patch(
        "app.providers.torrent_rt.httpx.AsyncClient",
        side_effect=lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(gw_502), **kw),
    ):
        with pytest.raises(ProviderError) as exc_502:
            asyncio.run(prov.login_with_password("user", "pw"))
    assert exc_502.value.retryable is True
    assert "502" in str(exc_502.value)

    # 3. Local .torrent pickup bypasses network completely
    sample_torrent = _bencode_simple({b"info": {b"name": b"Charade.1963.mkv", b"length": 1_200_000_000}})
    (torrents_dir / "[rutracker.org].t1820465.torrent").write_bytes(sample_torrent)
    task = TaskRecord(
        id=1,
        item_id="221056512",
        certificate_number="221056512",
        title="Шарада",
        provider="rutracker",
        source_url="https://rutracker.org/forum/viewtopic.php?t=1820465",
        source_id="1820465",
    )
    items = asyncio.run(prov.resolve(task))
    assert len(items) == 1
    assert items[0].torrent_bytes == sample_torrent


def test_worker_pauses_on_auth_error_and_torrents_upload(tmp_path: Path, monkeypatch):
    import app.main as main_mod
    from app.db import PipelineDB
    from app.models import ParsedCsvRow
    from app.worker import PipelineWorker

    d1, d2, d3 = tmp_path / "d1", tmp_path / "d2", tmp_path / "d3"
    for d in (d1, d2, d3):
        d.mkdir()
    db = PipelineDB(db_path=tmp_path / "w.db")
    vault = CredentialVault(vault_dir=tmp_path / "v", force_file_fallback=True)
    db.save_settings(AppSettings(disk1_path=str(d1), disk2_path=str(d2), disk3_path=str(d3), max_retries=0))

    rows = [
        ParsedCsvRow(row_number=2, certificate_number="1001", item_id="1001", title="T1", provider="rutracker", source_id="1820465", classification="ready_verified"),
        ParsedCsvRow(row_number=3, certificate_number="1002", item_id="1002", title="T2", provider="rutracker", source_id="1842606", classification="ready_verified"),
        ParsedCsvRow(row_number=4, certificate_number="1003", item_id="1003", title="T3", provider="kinogo", source_url="https://mov.kinogo1.biz/1.html", classification="ready_verified"),
        ParsedCsvRow(row_number=5, certificate_number="1004", item_id="1004", title="T4_local", provider="rutracker", source_id="9999999", classification="ready_verified"),
    ]
    db.add_tasks_from_csv(rows)

    worker = PipelineWorker(db=db, vault=vault)
    events: list[dict] = []

    async def _cap(ev: dict):
        events.append(ev)

    worker._broadcast_cb = _cap

    rt_prov = AsyncMock()
    rt_prov.resolve.side_effect = [ProviderAuthError("Cloudflare 403"), RuntimeError("local torrent ran")]
    kg_prov = AsyncMock()
    kg_prov.resolve.side_effect = RuntimeError("kinogo ran")

    def _prov_factory(name: str, _s, _r):
        return rt_prov if name == "rutracker" else kg_prov

    with patch.object(worker, "_make_provider", side_effect=_prov_factory):
        with patch(
            "app.worker.RuTrackerProvider.has_local_torrent",
            side_effect=lambda t: t.item_id == "1004",
        ):
            async def _run():
                await worker.start()
                await asyncio.wait_for(worker._loop_task, timeout=10)
            asyncio.run(_run())

    t1 = db.get_task_by_item_id("1001")
    t2 = db.get_task_by_item_id("1002")
    t3 = db.get_task_by_item_id("1003")
    t4 = db.get_task_by_item_id("1004")
    assert t1 is not None and t1.stage == "failed"
    assert t2 is not None and t2.stage == "failed" and "пропущено" in t2.error.lower()
    assert t3 is not None and t3.stage == "failed" and "kinogo ran" in t3.error
    assert t4 is not None and t4.stage == "failed" and "local torrent ran" in t4.error
    assert rt_prov.resolve.call_count == 2  # T1 remote + T4 local torrent; T2 fast-failed without HTTP!
    assert db.task_counts().get("queued", 0) == 0
    assert any(e.get("type") == "queue_alert" for e in events)
    assert not any(e.get("type") == "vpn_alert" for e in events)
    assert worker.is_running is False
    db.close()

    # Upload endpoint saves .torrent and requeues matching failed task
    tmp_tor = tmp_path / "up_torrents"
    tmp_tor.mkdir()
    monkeypatch.setattr(main_mod, "TORRENTS_DIR", tmp_tor)
    app = create_app(db_path=tmp_path / "up.db", vault_dir=tmp_path / "upv", torrents_dir=tmp_tor)
    with TestClient(app) as client:
        app.state.db.add_tasks_from_csv([rows[0]])
        app.state.db.update_task(app.state.db.get_task_by_item_id("1001").id, stage="failed", error="cf")
        tbytes = _bencode_simple({b"info": {b"name": b"M.mkv", b"length": 1000}})
        resp = client.post(
            "/api/torrents/upload",
            files=[("files", ("[rutracker.org].t1820465.torrent", tbytes, "application/x-bittorrent"))],
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["requeued"] == 1
        assert (tmp_tor / "[rutracker.org].t1820465.torrent").is_file() or (tmp_tor / "t1820465.torrent").is_file()
        assert app.state.db.get_task_by_item_id("1001").stage == "queued"


def test_smart_dropzone_migration_csv_lookup_and_clear_all(tmp_path: Path, monkeypatch):
    import app.main as main_mod

    tmp_user_csv = tmp_path / "csv_lib"
    tmp_tor = tmp_path / "torrents"
    tmp_user_csv.mkdir()
    tmp_tor.mkdir()
    monkeypatch.setattr(main_mod, "USER_CSV_DIR", tmp_user_csv)
    monkeypatch.setattr(main_mod, "TORRENTS_DIR", tmp_tor)

    # Place a stray .torrent saved as .csv in USER_CSV_DIR
    charade_torrent = _bencode_simple(
        {
            b"comment": b"https://rutracker.org/forum/viewtopic.php?t=1820465",
            b"info": {b"name": b"Charade (1963)", b"length": 1_500_000_000},
        }
    )
    (tmp_user_csv / "CHARADE.csv").write_bytes(charade_torrent)

    app = create_app(db_path=tmp_path / "smart.db", vault_dir=tmp_path / "sv", torrents_dir=tmp_tor)
    with TestClient(app) as client:
        # 1. Startup migration moved CHARADE.csv -> torrents/t1820465.torrent
        assert not (tmp_user_csv / "CHARADE.csv").exists()
        assert (tmp_tor / "t1820465.torrent").is_file()

        # 2. Uploading a .torrent to /api/csv/preview returns 400 and does NOT save it as .csv
        bad_prev = client.post(
            "/api/csv/preview",
            files={"file": ("OTHER.csv", charade_torrent, "text/csv")},
            data={"save_to_library": "true"},
        )
        assert bad_prev.status_code == 400
        assert ".torrent" in bad_prev.json()["detail"].lower()
        assert not (tmp_user_csv / "OTHER.csv").exists()

        # 3. Uploading CHARADE.torrent (no ID in filename!) into EMPTY queue auto-matches preset CSV (221056512 Шарада)
        up = client.post(
            "/api/torrents/upload",
            files=[("files", ("CHARADE.torrent", charade_torrent, "application/x-bittorrent"))],
        )
        assert up.status_code == 200
        assert up.json()["created"] == 1
        tasks = client.get("/api/tasks").json()["tasks"]
        assert len(tasks) == 1
        assert tasks[0]["certificate_number"] == "221056512"
        assert tasks[0]["title"] == "Шарада"
        assert tasks[0]["stage"] == "queued"

        # 4. clear-all clears the entire queue in 1 call
        clr = client.post("/api/queue/clear-all")
        assert clr.status_code == 200
        assert clr.json()["removed"] == 1
        assert client.get("/api/tasks").json()["tasks"] == []


def test_rutracker_official_api_torznab_and_vault_sync(tmp_path: Path, monkeypatch):
    import json as _json
    import app.providers.torrent_rt as rt_mod
    from app.providers.torrent_rt import RuTrackerProvider, build_magnet_uri

    iso_torrents = tmp_path / "empty_torrents"
    iso_torrents.mkdir()
    monkeypatch.setattr(rt_mod, "TORRENTS_DIR", iso_torrents)

    # 1. CredentialVault bi-directional mirroring between keyring and vault.enc
    fake_kr: dict[str, str] = {}

    class _FakeKeyring:
        @staticmethod
        def get_keyring():
            return _FakeKeyring()

        @staticmethod
        def get_password(_svc: str, key: str):
            return fake_kr.get(key)

        @staticmethod
        def set_password(_svc: str, key: str, val: str):
            fake_kr[key] = val

        @staticmethod
        def delete_password(_svc: str, key: str):
            fake_kr.pop(key, None)

    vdir = tmp_path / "vault_sync"
    # Pre-seed vault.enc with cookies (simulating Docker upload)
    f_vault = CredentialVault(vault_dir=vdir, force_file_fallback=True)
    f_vault.set("rutracker", {"cookies_netscape": ".rutracker.org\tTRUE\t/\tTRUE\t0\tbb_session\t0-1-abc\n"})
    # Seed keyring with username/password only (simulating Native Windows host)
    fake_kr["rutracker"] = _json.dumps({"username": "u", "password": "p"})

    with patch.dict(sys.modules, {"keyring": _FakeKeyring()}):
        k_vault = CredentialVault(vault_dir=vdir, force_file_fallback=False)
        merged = k_vault.get("rutracker")
        assert merged["username"] == "u"
        assert "bb_session" in merged["cookies_netscape"]
        k_vault.update("rutracker", torznab_url="http://127.0.0.1:9117/api")
        assert "torznab_url" in _json.loads(fake_kr["rutracker"])
        assert "torznab_url" in f_vault.get("rutracker")

    # 2. Official RuTracker public API v1 returns info_hash -> magnet URI
    from app.models import TaskRecord

    f_vault.update("rutracker", torznab_url="", api_token="")
    valid_hash = "FE63F7FA266E8F3F812FF637EB9025413CB58D51"
    orig_client = httpx.AsyncClient

    def mock_official_api(request: httpx.Request) -> httpx.Response:
        if "api.rutracker.cc" in str(request.url):
            return httpx.Response(200, json={"result": {"1820465": valid_hash}})
        return httpx.Response(404)

    prov = RuTrackerProvider(AppSettings(disk1_path=str(tmp_path / "d1")), f_vault, BinaryResolver())
    task = TaskRecord(
        id=1,
        item_id="221056512",
        certificate_number="221056512",
        title="Шарада",
        provider="rutracker",
        source_url="https://rutracker.org/forum/viewtopic.php?t=1820465",
        source_id="1820465",
    )
    with patch(
        "app.providers.torrent_rt.httpx.AsyncClient",
        side_effect=lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(mock_official_api), **kw),
    ):
        items = asyncio.run(prov.resolve(task))
    assert len(items) == 1
    assert items[0].download_url.startswith(f"magnet:?xt=urn:btih:{valid_hash}")
    assert build_magnet_uri(valid_hash, "Charade").startswith(f"magnet:?xt=urn:btih:{valid_hash}")

    # 3. Torznab XML (Jackett/Prowlarr) returns magnet attribute
    torznab_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">'
        '<channel><item><title>Charade</title>'
        f'<torznab:attr name="magneturl" value="magnet:?xt=urn:btih:{valid_hash}&amp;dn=Charade" />'
        '</item></channel></rss>'
    )
    f_vault.update("rutracker", torznab_url="http://127.0.0.1:9117/api/torznab", api_token="secret")

    def mock_torznab(request: httpx.Request) -> httpx.Response:
        if "127.0.0.1:9117" in str(request.url):
            assert request.url.params.get("apikey") == "secret"
            return httpx.Response(200, text=torznab_xml)
        return httpx.Response(404)

    with patch(
        "app.providers.torrent_rt.httpx.AsyncClient",
        side_effect=lambda *a, **kw: orig_client(*a, transport=httpx.MockTransport(mock_torznab), **kw),
    ):
        items_tz = asyncio.run(prov.resolve(task))
    assert len(items_tz) == 1
    assert items_tz[0].meta["source"] == "torznab_magnet"


def test_browser_auth_captures_existing_profile_session(tmp_path: Path):
    from app.browser_auth import BrowserLoginManager

    vault = CredentialVault(vault_dir=tmp_path / "bv", force_file_fallback=True)
    mgr = BrowserLoginManager(profile_dir=tmp_path / "prof")

    class _FakeProc:
        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=5):
            pass

    mgr._proc = _FakeProc()  # type: ignore[assignment]
    mgr._ws_url = "ws://127.0.0.1:1/fake"
    mgr._vault_ref = vault

    fake_cookies = [
        {"domain": ".rutracker.org", "name": "bb_session", "value": "0-999-live", "path": "/", "secure": True, "expires": 0}
    ]
    captured: list[tuple[str, int]] = []

    async def _on_cap(prov: str, cnt: int, _summary: dict):
        captured.append((prov, cnt))

    with patch("app.browser_auth._fetch_cdp_cookies", new=AsyncMock(return_value=fake_cookies)):
        asyncio.run(mgr._watch_session("rutracker", "https://rutracker.org/forum/login.php", vault, _on_cap))

    assert captured == [("rutracker", 1)]
    assert "bb_session" in vault.get("rutracker")["cookies_netscape"]
