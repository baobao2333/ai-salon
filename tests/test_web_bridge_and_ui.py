from contextlib import closing
from html.parser import HTMLParser
import http.client
import json
from pathlib import Path
import secrets
import subprocess
import tempfile
from threading import Thread
import unittest

from admin_api import AdminServer
from salon_store import Store

ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "extension"
CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
SEAT_HOSTS = {"https://chatgpt.com/*", "https://chatgpt.openai.com/*", "https://gemini.google.com/*"}


class ConsoleMarkup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.external_resources = []
        self.scripts = []
        self.inline = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "link":
            self.external_resources.append(attrs.get("href"))
        if tag == "script":
            if "src" in attrs:
                self.external_resources.append(attrs["src"])
            else:
                self.inline = True

    def handle_endtag(self, tag):
        if tag == "script":
            self.inline = False

    def handle_data(self, data):
        if self.inline:
            self.scripts.append(data)


def node(*args, script=None):
    result = subprocess.run(["node", *args], cwd=ROOT, input=script, text=True,
                            capture_output=True, timeout=20)
    if result.returncode:
        raise AssertionError(f"node {' '.join(args)} failed:\n{result.stdout}{result.stderr}")


class ConsoleServingTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        store = Store(Path(directory) / "salon.sqlite3")
        store.initialize()
        self.token = secrets.token_urlsafe(32)
        self.server = AdminServer(0, store, self.token)
        self.addCleanup(self.server.server_close)
        worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, headers=None):
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as conn:
            conn.request(method, path, headers={} if headers is None else headers)
            response = conn.getresponse()
            return response.status, response.headers, response.read()

    def test_get_and_head_have_identical_headers_at_both_console_paths(self):
        pages = []
        for path in ("/", "/ui"):
            status, headers, body = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
            self.assertEqual(headers["Content-Length"], str(len(body)))
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(headers["Content-Security-Policy"], CSP)
            head_status, head_headers, head_body = self.request("HEAD", path)
            self.assertEqual(head_status, 200)
            self.assertEqual(head_body, b"")
            self.assertEqual(dict(head_headers.items()), {**dict(headers.items()), "Date": head_headers["Date"]})
            pages.append(body.decode("utf-8"))
        self.assertEqual(pages[0], pages[1])
        self.assertNotIn(self.token, pages[0])
        for title in ("连接解锁", "清除令牌", "暂停房间", "锁定前提并进入交锋（开启自动流转）", "手动补录草稿",
                      "手动派发下一回合", "发进公共讨论（ChatGPT 与 Gemini 可见）", "仅发给指挥官（Meta，不进公开流）",
                      "保留的分歧", "等待你确认执行范围"):
            self.assertIn(title, pages[0])
        markup = ConsoleMarkup()
        markup.feed(pages[0])
        self.assertEqual(markup.external_resources, [])
        self.assertEqual(len(markup.scripts), 1)
        self.assertNotIn("innerHTML", markup.scripts[0])
        node("--check", script=markup.scripts[0])

    def test_console_origin_allowlist_does_not_change_api_auth_or_preflight(self):
        for path in ("/", "/ui"):
            for method in ("GET", "HEAD"):
                for origin in ("https://example.com", "null", f"{self.server.url}.example", "chrome-extension://abc/spoof"):
                    with self.subTest(path=path, method=method, origin=origin):
                        status, headers, body = self.request(method, path, {"Origin": origin})
                        self.assertEqual(status, 403)
                        self.assertNotIn("Access-Control-Allow-Origin", headers)
                        self.assertNotIn(b"<!doctype html>", body)
                for origin in ("", self.server.url, f"http://localhost:{self.server.server_port}", "chrome-extension://abc"):
                    self.assertEqual(self.request(method, path, {"Origin": origin})[0], 200)
        self.assertEqual(self.request("POST", "/ui")[0], 404)
        self.assertEqual(self.request("GET", "/api/state")[0], 401)
        origin = "chrome-extension://abc"
        status, headers, body = self.request("OPTIONS", "/api/state", {"Origin": origin})
        self.assertEqual((status, headers["Access-Control-Allow-Origin"], body), (204, origin, b""))
        auth = {"Origin": origin, "Authorization": f"Bearer {self.token}"}
        self.assertEqual(self.request("GET", "/api/state", auth)[0], 200)

    def test_console_requires_exactly_one_loopback_host_at_the_listening_port(self):
        host = f"127.0.0.1:{self.server.server_port}"
        alias = f"LOCALHOST:{self.server.server_port}"
        foreign = f"example.com:{self.server.server_port}"
        for path in ("/", "/ui"):
            for method in ("GET", "HEAD"):
                for allowed in (host, alias):
                    self.assertEqual(self.request(method, path, {"Host": allowed})[0], 200)
                for invalid in (foreign, "localhost:0", "127.0.0.1"):
                    with self.subTest(path=path, method=method, host=invalid):
                        status, headers, body = self.request(method, path, {"Host": invalid})
                        self.assertEqual((status, headers["Content-Type"]), (403, "application/json"))
                        if method == "GET":
                            self.assertEqual(json.loads(body), {"error": "Host is not allowed."})
                        else:
                            self.assertEqual(body, b"")
        for hosts in ((), (host, host), (host, foreign)):
            with self.subTest(hosts=hosts):
                with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as conn:
                    conn.putrequest("GET", "/ui", skip_host=True)
                    for value in hosts:
                        conn.putheader("Host", value)
                    conn.endheaders()
                    response = conn.getresponse()
                    self.assertEqual(response.status, 403)
                    self.assertEqual(json.loads(response.read()), {"error": "Host is not allowed."})
        auth = {"Host": foreign, "Authorization": f"Bearer {self.token}"}
        self.assertEqual(self.request("GET", "/api/state", auth)[0], 200)

    def test_console_write_uses_same_origin_referrer_policy(self):
        status, headers, page = self.request("GET", "/ui")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        auth = {"Origin": "null", "Authorization": f"Bearer {self.token}"}
        self.assertEqual(self.request("POST", "/api/room/pause", auth)[0], 403)

        markup = ConsoleMarkup()
        markup.feed(page.decode("utf-8"))
        script = """
import assert from 'node:assert/strict';
globalThis.document = { getElementById: () => ({ addEventListener() {} }) };
globalThis.localStorage = { getItem: () => null };
const realFetch = fetch;
const origin = %s;
globalThis.fetch = (path, options) => {
  assert.equal(path, '/api/room/pause');
  assert.equal(options.method, 'POST');
  assert.equal(options.referrerPolicy, 'same-origin');
  // Node does not populate the browser-managed Origin header.
  return realFetch(new URL(path, origin), { ...options, headers: { ...options.headers, Origin: origin } });
};
%s
const room = await api({ token: %s, controller: new AbortController() }, 'POST', 'room/pause', {});
assert.equal(room.paused, true);
""" % (json.dumps(self.server.url), markup.scripts[0], json.dumps(self.token))
        node("--input-type=module", script=script)


class ExtensionChecks(unittest.TestCase):
    def test_manifest_has_only_expected_permissions_and_existing_files(self):
        manifest = json.loads((EXTENSION / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["manifest_version"], 3)
        self.assertEqual(manifest["name"], "AI Salon Tab Bridge")
        self.assertEqual(manifest["version"], "0.2.0")
        self.assertEqual(set(manifest["permissions"]), {"storage", "alarms", "tabs"})
        self.assertEqual(set(manifest["host_permissions"]), SEAT_HOSTS | {"http://localhost/*", "http://127.0.0.1/*"})
        self.assertNotIn("externally_connectable", manifest)
        self.assertEqual(manifest["background"], {"service_worker": "background.js", "type": "module"})
        self.assertEqual(manifest["action"], {"default_popup": "popup.html", "default_title": "AI Salon 席位桥接"})
        content, = manifest["content_scripts"]
        self.assertEqual(set(content["matches"]), SEAT_HOSTS)
        self.assertEqual(content["js"], ["content_bridge.js"])
        self.assertEqual(content["run_at"], "document_idle")
        exposed, = manifest["web_accessible_resources"]
        self.assertEqual(set(exposed["matches"]), SEAT_HOSTS)
        self.assertEqual(exposed["resources"], ["bridge_core.js"])
        for path in (manifest["background"]["service_worker"], manifest["action"]["default_popup"], *content["js"], *exposed["resources"]):
            self.assertTrue((EXTENSION / path).is_file(), path)

    def test_extension_js_syntax_and_core(self):
        for file in ("background.js", "content_bridge.js", "popup.js", "bridge_core.js"):
            with self.subTest(file=file):
                node("--check", f"extension/{file}")
        node("--test", "extension/bridge_core.test.mjs")


if __name__ == "__main__":
    unittest.main()
