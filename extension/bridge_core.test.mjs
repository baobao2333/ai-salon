import test from "node:test";
import assert from "node:assert/strict";
import { setImmediate as drain } from "node:timers/promises";
import { buildTriggerText, detectBlockerState, detectSeatFromUrl, evaluateCaptureProgress,
  normalizeAdminUrl, sameConversation, validateBindingHealth } from "./bridge_core.js";

test("seat detection is limited to the official HTTPS sites", () => {
  assert.equal(detectSeatFromUrl("https://chatgpt.com/c/123"), "chatgpt");
  assert.equal(detectSeatFromUrl("https://chatgpt.openai.com/"), "chatgpt");
  assert.equal(detectSeatFromUrl("https://gemini.google.com/app"), "gemini");
  for (const url of ["invalid", "http://chatgpt.com", "https://chatgpt.com:123", "https://chatgpt.com.example.com",
    "https://chatgpt.com@example.org", "https://user@chatgpt.com", "https://accounts.google.com", "file:///gemini.google.com"]) {
    assert.equal(detectSeatFromUrl(url), null, url);
  }
});

test("conversation identity allows only the first assigned path on the pinned origin", () => {
  for (const [seat, origin, home, path] of [
    ["chatgpt", "https://chatgpt.com", "/", "/c"],
    ["chatgpt", "https://chatgpt.openai.com", "/", "/c"],
    ["gemini", "https://gemini.google.com", "/app/", "/app"],
  ]) {
    const same = (before, after, allowMigration) =>
      sameConversation(new URL(before, origin), new URL(after, origin), seat, allowMigration);
    const pinned = `${path}/first`;
    assert.equal(same(home, `${pinned}/?source=home#latest`, false), false);
    assert.equal(same(home, `${pinned}/?source=home#latest`, true), true);
    assert.equal(same(`${pinned}?a=1`, `${pinned}/#latest`, false), true);
    assert.equal(same(pinned, `${path}/other`, true), false);
    assert.equal(same(pinned, home, true), false);
    assert.equal(same(home, `${path}/first/other`, true), false);
    assert.equal(same(home, `https://example.com${pinned}`, true), false);
    assert.equal(same(pinned, `https://example.com${pinned}`, true), false);
  }
});

test("admin origin accepts only literal loopback HTTP addresses with an explicit port", () => {
  assert.equal(normalizeAdminUrl(" http://127.0.0.1:4096/ "), "http://127.0.0.1:4096");
  assert.equal(normalizeAdminUrl("http://localhost:65535"), "http://localhost:65535");
  assert.equal(normalizeAdminUrl("http://localhost:80"), "http://localhost:80");
  for (const url of ["", "http://localhost", "http://localhost:0", "http://localhost:65536", "https://localhost:4096",
    "http://example.com:4096", "http://localhost.example.com:4096", "http://localhost:4096@example.com",
    "http://user@localhost:4096", "http://localhost:4096/api", "http://localhost:4096/../", "http://localhost:4096/?q=1",
    "http://localhost:4096#fragment", "http://localhost:4096\\@example.com/", "http://[::1]:4096", "http://127.1:4096",
    "http://2130706433:4096", "http://127.0.0.2:4096", "http://%6cocalhost:4096", "http://local\nhost:4096"]) {
    assert.equal(normalizeAdminUrl(url), null, url);
  }
});

test("prefixing never trims or rewrites the API prompt", () => {
  const prompt = "  请调用 AI Salon。\n按回合要求回复。\n";
  assert.equal(buildTriggerText({ prompt }, ""), prompt);
  assert.equal(buildTriggerText({ prompt }, " \t"), prompt);
  assert.equal(buildTriggerText({ prompt }, "  @AI Salon  "), `@AI Salon ${prompt}`);
  const alreadyPrefixed = `@AI Salon\n${prompt}`;
  assert.equal(buildTriggerText({ prompt: alreadyPrefixed }, "@AI Salon "), alreadyPrefixed);
  assert.equal(buildTriggerText({ prompt: "@AI Saloner" }, "@AI Salon"), "@AI Salon @AI Saloner");
});

const clear = { url: "https://chatgpt.com/c/123", bodyText: "讨论这场沙龙的目标。", hasCaptchaNode: false,
  hasConfirmDialog: false, hasLoginForm: false };

test("security, sign-in, rate and confirmation blockers require the operator", () => {
  for (const observed of [{ hasCaptchaNode: true }, { bodyText: "Cloudflare Turnstile" },
    { bodyText: "Verify that you are human" }, { bodyText: "请完成人机验证" }]) {
    assert.match(detectBlockerState({ ...clear, ...observed }), /人机验证/);
  }
  for (const observed of [{ hasLoginForm: true }, { bodyText: "Your session has expired" },
    { url: "https://chatgpt.com/auth/login?next=%2F" }]) {
    assert.match(detectBlockerState({ ...clear, ...observed }), /登录/);
  }
  for (const bodyText of ["Too many requests", "You've reached your usage limit", "You've reached the GPT-5 message limit", "达到消息上限"]) {
    assert.match(detectBlockerState({ ...clear, bodyText }), /频率限制/);
  }
  for (const observed of [{ hasConfirmDialog: true }, { bodyText: "Confirm tool call" }, { bodyText: "MCP connector permission" },
    { bodyText: "确认调用 MCP 工具" }]) {
    assert.match(detectBlockerState({ ...clear, ...observed }), /人工确认/);
  }
  assert.equal(detectBlockerState(clear), null);
});

const tag = "[TURN-02-180C]";
const previous = `${tag} 有标签的旧回复`;
const newReply = ` ${tag}\n新回复。\n`;
const inputs = { baselineCount: 1, currentMessages: [previous, newReply], isGenerating: false,
  lastText: "", stableTicks: 0, requiredStableTicks: 3, turnTag: tag };

function step(progress, fields = {}) {
  return evaluateCaptureProgress({ ...inputs, lastText: progress.lastText, stableTicks: progress.stableTicks, ...fields });
}

test("capture never returns existing bubbles or treats empty new bubbles as stable", () => {
  for (const currentMessages of [[previous], [previous, "  "], []]) {
    assert.deepEqual(step({ lastText: previous, stableTicks: 10 }, { currentMessages }),
      { state: "waiting", lastText: "", stableTicks: 0 });
  }
});

test("capture takes the latest new non-empty bubble only after three stable non-generating ticks", () => {
  const currentMessages = [previous, "新回复初稿", newReply, "\n"];
  let progress = step(inputs, { currentMessages });
  assert.deepEqual(progress, { state: "waiting", lastText: newReply, stableTicks: 0 });
  progress = step(progress, { currentMessages });
  assert.equal(progress.stableTicks, 1);
  progress = step(progress, { currentMessages, isGenerating: true });
  assert.deepEqual(progress, { state: "generating", lastText: newReply, stableTicks: 0 });
  for (const stableTicks of [1, 2]) {
    progress = step(progress, { currentMessages });
    assert.equal(progress.state, "waiting");
    assert.equal(progress.stableTicks, stableTicks);
  }
  assert.deepEqual(step(progress, { currentMessages }), { state: "ready", content: newReply, hasTurnTag: true,
    lastText: newReply, stableTicks: 3 });
  assert.deepEqual(step(progress, { currentMessages: [previous, "已改动"] }),
    { state: "waiting", lastText: "已改动", stableTicks: 0 });
  assert.equal(step({ lastText: "无标签的新回复", stableTicks: 2 },
    { currentMessages: [previous, "无标签的新回复"] }).hasTurnTag, false);
});

test("binding health needs both a composer and a send mechanism, not prior messages", () => {
  const healthy = { seat: "gemini", composerFound: true, sendButtonFound: true, assistantCount: 0 };
  assert.deepEqual(validateBindingHealth(healthy), { health_ok: true, health_detail: "网页就绪，已有 0 条助手回复" });
  assert.deepEqual(validateBindingHealth({ ...healthy, composerFound: false, sendButtonFound: false }),
    { health_ok: false, health_detail: "gemini 未找到输入框" });
  assert.deepEqual(validateBindingHealth({ ...healthy, sendButtonFound: false }),
    { health_ok: false, health_detail: "gemini 未找到发送方式" });
});

function globals(t, values) {
  Object.assign(globalThis, values);
  t.after(() => { for (const key of Object.keys(values)) delete globalThis[key]; });
}

test("worker pins conversations, recovers claims and isolates endpoint changes", async t => {
  const seat = "chatgpt";
  const home = "https://chatgpt.com/";
  const tab = { id: 7, url: `${home}c/unrelated`, status: "complete" };
  const queued = turn_id => ({ turn_id, assignee: seat, status: "queued", nudge_pending: false });
  let turn = queued("unrelated-home-turn");
  const state = { topic: { topic_id: "topic" }, room: { paused: false }, turns: [turn],
    seat_bindings: [{ seat, topic_id: "topic", tab_id: tab.id }] };
  const saved = { adminUrl: "http://localhost:43210", adminToken: "fixture-token",
    bindings: { [seat]: { tabId: tab.id, tabUrl: home, topicId: "topic" } },
    lastStatus: { [seat]: { health_ok: false, issue: "连接已断开" } } };
  let onAlarm, onMessage, badge, complete;
  let claimAvailable = true;
  const messages = [];
  const popup = { id: "fixture", url: "chrome-extension://fixture/popup.html" };
  globals(t, { chrome: {
    runtime: { id: popup.id, getURL: path => `chrome-extension://fixture/${path}`,
      getManifest: () => ({ version: "0.2.0" }), onMessage: { addListener: listener => { onMessage = listener; } },
      onStartup: { addListener() {} } },
    storage: { local: { setAccessLevel: async () => {}, get: async defaults => structuredClone({ ...defaults, ...saved }),
      set: async changes => Object.assign(saved, structuredClone(changes)) } },
    alarms: { get: async () => ({}), clear: async () => {}, onAlarm: { addListener: listener => { onAlarm = listener; } } },
    action: { setBadgeText: async ({ text }) => { badge = text; } },
    tabs: { get: (_id, resolve) => resolve(tab), query: async () => [tab], sendMessage: (_id, message, _options, resolve) => {
      assert.equal("adminToken" in message, false);
      switch (message.type) {
        case "HEALTH_CHECK": resolve({ health_ok: true, health_detail: "网页就绪" }); break;
        case "SCAN_EXISTING_REPLY": resolve({ ok: false }); break;
        case "DISPATCH_TURN": messages.push(message); complete = resolve; break;
        case "NUDGE_TURN": messages.push(message); resolve({ ok: true }); break;
        default: assert.fail(message.type);
      }
    } },
  } });
  t.mock.method(globalThis, "setInterval", () => 1);
  t.mock.method(globalThis, "fetch", async (url, { body }) => {
    const { origin, pathname } = new URL(url);
    assert.equal(origin, saved.adminUrl);
    const data = body && JSON.parse(body);
    switch (pathname.slice(5)) {
      case "state": return Response.json(state);
      case `turns/${turn.turn_id}`: return Response.json(turn);
      case "bridge/bind":
        state.seat_bindings = [data];
        return Response.json(data);
      case "bridge/heartbeat": return Response.json({});
      case "bridge/poll": {
        assert.equal(saved.inflight[seat], turn.turn_id, "persist before requesting a claim");
        if (!claimAvailable) return Response.json(null);
        const kind = turn.status === "queued" ? "turn" : "nudge";
        turn.status = "dispatched";
        turn.nudge_pending = false;
        return Response.json({ kind, prompt: kind, turn_id: turn.turn_id, turn_tag: tag, dispatch_nonce: "nonce" });
      }
      case "bridge/capture":
        assert.equal(data.content, newReply);
        turn.status = "draft_received";
        return Response.json(turn);
      case "bridge/report-issue":
        assert.equal(data.turn_id, turn.turn_id);
        turn.status = "needs_human";
        turn.needs_human_reason = data.reason;
        return Response.json(turn);
      default: assert.fail(pathname);
    }
  });
  const pulse = async () => { onAlarm({ name: "salon-poll" }); await drain(); };
  const request = message => new Promise(resolve => onMessage(message, popup, resolve));
  await import("./background.js?first-worker");
  await drain();
  assert.equal(saved.bindings[seat].tabUrl, home);
  assert.match(turn.needs_human_reason, /切换会话/);
  assert.deepEqual(messages, []);

  tab.url = home;
  turn = queued("first");
  state.turns.push(turn);
  await pulse();
  assert.deepEqual(messages.map(message => message.type), ["DISPATCH_TURN"]);
  assert.equal(saved.lastStatus[seat].issue, undefined);
  assert.equal(badge, "");

  tab.url += "c/pinned";
  state.room.paused = true;
  turn.nudge_pending = true;
  await pulse();
  assert.equal(saved.bindings[seat].tabUrl, tab.url);
  assert.equal(messages.length, 1);
  assert.equal(turn.nudge_pending, true);
  state.room.paused = false;
  await pulse();
  assert.deepEqual(messages.at(-1), { type: "NUDGE_TURN", seat, prompt: "nudge", turn_id: turn.turn_id });
  complete({ ok: true, content: newReply });
  await drain();
  assert.equal(turn.status, "draft_received");
  assert.deepEqual(saved.inflight, {});

  turn.status = "published";
  turn = queued("interrupted");
  state.turns.push(turn);
  await pulse();
  assert.equal(saved.inflight[seat], turn.turn_id);
  await import("./background.js?restarted-worker");
  await drain();
  assert.equal(messages.length, 3);
  assert.equal(turn.status, "needs_human");
  assert.match(turn.needs_human_reason, /后台中断/);
  assert.deepEqual(saved.inflight, {});
  await pulse();
  assert.equal(saved.lastStatus[seat].health_ok, true);
  assert.equal(saved.lastStatus[seat].issue, turn.needs_human_reason);
  assert.equal(badge, "!");

  tab.url = "https://chatgpt.com/c/other";
  turn = queued("wrong-conversation");
  state.turns.push(turn);
  await pulse();
  assert.equal(messages.length, 3);
  assert.equal(saved.bindings[seat].tabUrl, "https://chatgpt.com/c/pinned");
  assert.match(turn.needs_human_reason, /切换会话/);

  tab.url = saved.bindings[seat].tabUrl;
  turn = queued("empty-claim");
  state.turns.push(turn);
  claimAvailable = false;
  await pulse();
  assert.equal(messages.length, 3);
  assert.deepEqual(saved.inflight, {});
  assert.equal(badge, "");

  // The worker persisted the turn ID but stopped before the server processed the claim.
  saved.inflight = { [seat]: turn.turn_id };
  claimAvailable = true;
  await import("./background.js?restart-before-claim");
  await drain();
  assert.equal(turn.status, "dispatched");
  assert.equal(messages.length, 4);
  assert.equal(messages.at(-1).turn_id, turn.turn_id);

  const save = (adminUrl, adminToken) => request({ type: "SAVE_CONFIG", adminUrl, adminToken,
    seatPrefixes: { chatgpt: "", gemini: "" } });
  assert.equal((await save(saved.adminUrl, "replacement-token")).ok, true);
  assert.equal(saved.inflight[seat], turn.turn_id);
  const newAdminUrl = "http://localhost:43211";
  assert.equal((await save(newAdminUrl, "new-service-token")).ok, true);
  assert.equal(saved.adminUrl, newAdminUrl);
  assert.deepEqual(saved.bindings, {});
  assert.deepEqual(saved.lastStatus, {});
  assert.deepEqual(saved.inflight, {});
  assert.equal(badge, "");

  state.topic = { topic_id: "new-topic" };
  state.turns = [];
  state.seat_bindings = [];
  assert.equal((await request({ type: "BIND_CURRENT_TAB", seat })).ok, true);
  complete({ ok: true, content: newReply });
  await drain();
  assert.equal(turn.status, "dispatched", "a delayed reply must not be captured by the new service");
  assert.equal(saved.bindings[seat].topicId, "new-topic");
  assert.deepEqual(saved.inflight, {});

  // Switching to another topic automatically adopts an unused blank home chat tab.
  assert.equal((await request({ type: "UNBIND_SEAT", seat })).ok, true);
  tab.url = home;
  assert.equal((await request({ type: "BIND_CURRENT_TAB", seat })).ok, true);
  state.topic = { topic_id: "adopted-topic" };
  turn = queued("adopted-turn");
  state.turns = [turn];
  await pulse();
  assert.equal(saved.bindings[seat].topicId, "adopted-topic");
  assert.equal(turn.status, "dispatched");
});

test("content bridge pins before sending and queues a same-turn nudge until generation stops", async t => {
  const home = "https://chatgpt.com/";
  const pinned = `${home}c/pinned`;
  const visible = { getClientRects: () => [{}] };
  const bubble = innerText => ({ ...visible, matches: () => false, innerText });
  const messages = [bubble(previous)];
  const sent = [];
  const composer = { ...visible, isContentEditable: true, textContent: "",
    matches: selector => selector.includes('main [contenteditable="true"]'), focus() {}, dispatchEvent() {} };
  const send = { ...visible, getAttribute: () => null,
    click() { sent.push(composer.textContent); composer.textContent = ""; } };
  const confirmModal = { ...visible, innerText: "Allow MCP tool call confirmation", querySelector: s => s === "button" ? visible : null };
  const benignPopover = { ...visible, innerText: "Calling AI Salon", querySelector: () => null };
  let onMessage, generating = false, confirmation = false, showSend = false;
  globals(t, { chrome: { runtime: { id: "fixture", getURL: path => new URL(path, import.meta.url).href,
    onMessage: { addListener: listener => { onMessage = listener; } } } },
  location: { href: pinned }, getComputedStyle: () => ({ visibility: "visible" }),
  HTMLTextAreaElement: class {}, InputEvent: class {},
  document: { querySelectorAll(selector) {
    if (selector === 'main [contenteditable="true"]') return [composer];
    if (showSend && selector === 'button[data-testid="send-button"]') return [send];
    if (selector === '[data-message-author-role="assistant"]') return messages;
    if (generating && selector.includes('button[aria-label*="Stop"]')) return [visible];
    if (selector.startsWith("dialog[open]")) return confirmation ? [confirmModal] : [benignPopover];
    return [];
  } } });
  const timers = [];
  t.mock.method(globalThis, "setTimeout", callback => timers.push(callback));
  const tick = async () => { assert.equal(timers.length, 1); timers.shift()(); await drain(); };
  await import("./content_bridge.js");
  const request = (type, turn_id, args) => new Promise(resolve => onMessage(
    { type, seat: "chatgpt", turn_id, ...args }, { id: "fixture" }, resolve));
  const emptyHealth = await request("HEALTH_CHECK", undefined, {});
  assert.equal(emptyHealth.health_ok, true);
  assert.equal(emptyHealth.assistant_count, 1);
  showSend = true;
  const start = (tabUrl = home) =>
    request("DISPATCH_TURN", "first", { tabUrl, prompt: "trigger", turn_tag: tag, timeoutMs: 170000 });
  const wrongPage = start();
  await drain();
  assert.deepEqual(sent, []);
  assert.deepEqual(await wrongPage, { ok: false, issue: "网页已切换会话，未发送触发语" });

  location.href = home;
  let finished = false;
  const capture = start().then(result => { finished = true; return result; });
  await drain();
  assert.deepEqual(sent, ["trigger"]);
  location.href = pinned;
  const mismatch = { ok: false, issue: "当前网页没有匹配的进行中回合，催促未送达" };
  assert.deepEqual(await request("NUDGE_TURN", "other", { prompt: "wrong turn" }), mismatch);
  await tick();
  generating = true;
  assert.deepEqual(await request("NUDGE_TURN", "first", { prompt: "nudge" }), { ok: true });
  await tick();
  assert.deepEqual(sent, ["trigger"]);
  messages.push(bubble("截至催促前的回复"));
  generating = false;
  await tick();
  assert.deepEqual(sent, ["trigger", "nudge"]);
  for (let i = 0; i < 4; i++) await tick();
  assert.equal(finished, false);
  messages.push(bubble(newReply));
  for (let i = 0; i < 4; i++) await tick();
  assert.deepEqual(await capture, { ok: true, content: newReply });

  assert.deepEqual(await request("NUDGE_TURN", "first", { prompt: "late nudge" }), mismatch);
  const blocked = start(pinned);
  await drain();
  await request("NUDGE_TURN", "first", { prompt: "must not send" });
  confirmation = true;
  for (let i = 0; i < 15; i++) await tick();
  assert.match((await blocked).issue, /人工确认/);
  assert.deepEqual(sent, ["trigger", "nudge", "trigger"]);
});
