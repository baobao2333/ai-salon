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
from moderator import DirectModerator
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
        for title in ("连接解锁令牌", "清除令牌", "暂停房间", "新建讨论话题", "保存前提",
                      "仅私下发给主持人", "保留的分歧", "批准执行范围"):
            self.assertIn(title, pages[0])
        self.assertNotIn("手动派发下一回合", pages[0])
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

    def test_console_markdown_bubbles_and_gemini_citations_are_safe_and_clean(self):
        status, _headers, page = self.request("GET", "/ui")
        self.assertEqual(status, 200)
        html = page.decode("utf-8")
        for css_token in (".bubble", ".msg.human", ".cite-chip", ".md-table-wrap", ".msg-refs"):
            self.assertIn(css_token, html)

        markup = ConsoleMarkup()
        markup.feed(html)
        script = r"""
import assert from 'node:assert/strict';
function makeNode(tag) {
  const node = {
    tagName: tag.toUpperCase(),
    className: '',
    style: {},
    children: [],
    href: '',
    target: '',
    rel: '',
    title: '',
    _text: '',
    set textContent(v) { this._text = String(v); this.children = []; },
    get textContent() { return this.children.length ? this.children.map(c => c.textContent).join('') : this._text; },
    append(...items) { this.children.push(...items); },
  };
  return node;
}
globalThis.document = {
  getElementById: () => ({ addEventListener() {} }),
  createElement: tag => makeNode(tag),
  createTextNode: text => ({ tagName: '#TEXT', textContent: String(text), children: [] }),
};
globalThis.localStorage = { getItem: () => null };
__CONSOLE_SCRIPT__
const encParam = s => encodeURIComponent(s).replace(/\(/g, '%28').replace(/\)/g, '%29');
const geminiUrl = 'https://www.google.com/search?q=' + encParam(
  '新华网，《推动经济持续向新向优向好发展》（2026年12月7日），[原文链接](https://www.news.cn/fortune/20261208/abc/c.html)'
);
const siteSearchUrl = 'https://www.google.com/search?q=' + encParam('site:https://example.org 政策');
const malformedCiteUrl = 'https://www.google.com/search?q=' + encParam('[原文链接](https://' + 'a'.repeat(2000) + '(');
const sample = [
  '## 核心结论',
  '',
  '政治局会议提出**就业优先**与*扩大内需*[^1](' + geminiUrl + ')，再次强调[^1](' + geminiUrl + ')。',
  '',
  '> 引用说明与 [官方页面](https://www.ndrc.gov.cn/doc) 以及 `inline_code`',
  '',
  '| 指标 | 含义 |',
  '| --- | ---: |',
  '| 留任率 | 半年在岗 |',
  '',
  '- 条目一',
  '  - 子条目',
  '',
  '4. 第四步验收',
  '7. 第七步归档',
  '',
  '```py',
  'a = 1  ',
  'b = 2\t',
  '```',
  '',
  '详见 https://example.org/x?q=1，结论仍需复核。',
  '普通搜索：[查看搜索结果](' + siteSearchUrl + ')，异常引用[^9](' + malformedCiteUrl + ')。',
  '危险测试：[点我](javascript:alert(1)) <img src=x onerror=alert(1)>',
].join('\n');

const t0 = performance.now();
const rendered = renderRichMessage(sample);
assert.ok(performance.now() - t0 < 300, 'renderRichMessage must stay linear-time on malformed citations');
const all = [];
(function walk(n) {
  all.push(n);
  for (const c of n.children || []) walk(c);
})(rendered);

const chips = all.filter(n => n.tagName === 'A' && n.className === 'cite-chip' && n.textContent === '1');
assert.equal(chips.length, 2);
for (const chip of chips) {
  assert.equal(chip.textContent, '1');
  assert.equal(chip.href, 'https://www.news.cn/fortune/20261208/abc/c.html');
  assert.equal(chip.title, '新华网，《推动经济持续向新向优向好发展》（2026年12月7日）');
  assert.equal(chip.target, '_blank');
  assert.equal(chip.rel, 'noopener noreferrer');
}
assert.equal(rendered.textContent.includes('google.com/search'), false);
assert.equal(rendered.textContent.includes('https://www.news.cn'), false);

// Regular Google search link keeps its search URL intact
const siteAnchor = all.find(n => n.tagName === 'A' && n.textContent === '查看搜索结果');
assert.ok(siteAnchor);
assert.equal(siteAnchor.href, siteSearchUrl);

// Malformed citation falls back safely to original Google search link without hanging
const badChip = all.find(n => n.tagName === 'A' && n.className === 'cite-chip' && n.textContent === '9');
assert.ok(badChip);
assert.equal(badChip.href, malformedCiteUrl);

// Bare URL before Chinese punctuation preserves trailing Chinese prose verbatim
const barePara = all.find(n => n.tagName === 'P' && n.textContent.includes('结论仍需复核'));
assert.ok(barePara);
const bareAnchor = barePara.children.find(n => n.tagName === 'A');
assert.equal(bareAnchor.href, 'https://example.org/x?q=1');
const afterBare = barePara.children[barePara.children.indexOf(bareAnchor) + 1];
assert.equal(afterBare.textContent, '，结论仍需复核。');

// Ordered list preserves explicit start and jumped li value
const ol = all.find(n => n.tagName === 'OL');
assert.ok(ol);
assert.equal(ol.start, 4);
assert.equal(ol.children[1].value, 7);

// Code block preserves exact content including trailing spaces and tabs
const preCode = all.find(n => n.tagName === 'PRE').children[0];
assert.equal(preCode.textContent, 'a = 1  \nb = 2\t');

// Heading-styled SALON footer is also stripped cleanly by cleanText
assert.equal(cleanText('[TURN-01-ABCD]\n正文\n### ---SALON---\n状态: 可收口'), '正文');

const refsList = all.find(n => n.className === 'msg-refs-list');
assert.ok(refsList, 'deduplicated sources list should render');
assert.equal(refsList.children.length, 2);
const refAnchor = refsList.children[0].children.find(n => n.tagName === 'A');
assert.equal(refAnchor.href, 'https://www.news.cn/fortune/20261208/abc/c.html');
assert.equal(refAnchor.textContent, '新华网，《推动经济持续向新向优向好发展》（2026年12月7日）');

assert.ok(all.some(n => n.tagName === 'H2' && n.textContent === '核心结论'));
assert.ok(all.some(n => n.tagName === 'STRONG' && n.textContent === '就业优先'));
assert.ok(all.some(n => n.tagName === 'EM' && n.textContent === '扩大内需'));
assert.ok(all.some(n => n.tagName === 'BLOCKQUOTE'));
assert.ok(all.some(n => n.tagName === 'TABLE'));
assert.ok(all.some(n => n.tagName === 'UL'));
assert.ok(all.some(n => n.tagName === 'A' && n.href === 'https://www.ndrc.gov.cn/doc' && n.textContent === '官方页面'));

// XSS payloads must never become links or HTML elements
assert.equal(all.some(n => n.tagName === 'IMG'), false);
assert.equal(all.some(n => n.tagName === 'A' && String(n.href).startsWith('javascript:')), false);
assert.ok(rendered.textContent.includes('点我'));
assert.ok(rendered.textContent.includes('<img src=x onerror=alert(1)>'));
""".replace("__CONSOLE_SCRIPT__", markup.scripts[0])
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

    def test_heading_styled_salon_footer_capture_converges_in_direct_moderator(self):
        script = r"""
import { setImmediate as drain } from "node:timers/promises";
const visible = { getClientRects: () => [{}] };
const makeText = nodeValue => ({ nodeType: 3, nodeValue });
const makeEl = (tagName, children = []) => {
  const node = {
    ...visible, nodeType: 1, tagName: tagName.toUpperCase(),
    childNodes: children, children: children.filter(c => c.nodeType === 1),
    parentNode: null, getAttribute: () => null, matches: () => false,
    closest: () => null, querySelector: () => null, querySelectorAll: () => [],
    get textContent() { return this.childNodes.map(c => c.nodeType === 3 ? c.nodeValue : c.textContent).join(""); },
    get innerText() { return this.textContent; },
  };
  for (const c of children) if (c.nodeType === 1) c.parentNode = node;
  return node;
};
const bubble = makeEl("div", [
  makeEl("p", [makeText("[TURN-02-CAFE]")]),
  makeEl("p", [makeText("核心论点已充分回应。")]),
  makeEl("h3", [makeText("---SALON---")]),
  makeEl("p", [makeText("状态: 可收口\n共识: 目标清晰\n分歧: 节奏有差异\n下一问: 无")]),
]);
let onMessage;
Object.assign(globalThis, {
  chrome: { runtime: { id: "fixture", getURL: p => new URL(`./extension/${p}`, `file://${process.cwd()}/`).href,
    onMessage: { addListener: fn => { onMessage = fn; } } } },
  location: { href: "https://gemini.google.com/app/test" },
  getComputedStyle: () => ({ visibility: "visible" }),
  HTMLTextAreaElement: class {}, InputEvent: class {},
  document: { querySelectorAll: sel => sel === "model-response" ? [bubble] : [] },
});
await import("./extension/content_bridge.js");
await drain();
const res = await new Promise(resolve =>
  onMessage({ type: "RECOVER_BY_TAG", seat: "gemini", turn_tag: "[TURN-02-CAFE]" }, { id: "fixture" }, resolve));
process.stdout.write(JSON.stringify(res));
"""
        proc = subprocess.run(["node", "--input-type=module"], cwd=ROOT, input=script,
                              text=True, capture_output=True, timeout=20, check=True)
        captured = json.loads(proc.stdout)
        self.assertTrue(captured["ok"])
        topic = {
            "title": "测试", "goal": "验证收口", "deliverable": "结论", "premises": [],
            "auto_config": {"allow_moderator_closure": True, "max_rounds": 6, "max_chars": 1500},
            "summary_state": {"consensus": [], "disagreements": [], "open_questions": []},
        }
        prior = [{"seq": 1, "author": "chatgpt", "content": "[TURN-01-BEEF]\n赞同。\n---SALON---\n状态: 可收口\n共识: 目标清晰\n分歧: 暂无\n下一问: 无"}]
        turn = {"round_no": 2, "assignee": "gemini", "draft_content": captured["content"], "draft_structured": None}
        verdict = DirectModerator().evaluate(topic, turn, prior, [], valid_seqs={1})
        self.assertEqual(verdict["decision"], "publish_and_converge")
        self.assertIn("目标清晰", verdict["rolling_summary"]["consensus"])
        self.assertIn("节奏有差异", verdict["rolling_summary"]["disagreements"])


if __name__ == "__main__":
    unittest.main()
