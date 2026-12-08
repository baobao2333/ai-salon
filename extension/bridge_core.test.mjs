import test from "node:test";
import assert from "node:assert/strict";
import { buildTriggerText, detectBlockerState, detectSeatFromUrl, evaluateCaptureProgress,
  normalizeAdminUrl, validateBindingHealth } from "./bridge_core.js";

test("seat detection is limited to the official HTTPS sites", () => {
  assert.equal(detectSeatFromUrl("https://chatgpt.com/c/123"), "chatgpt");
  assert.equal(detectSeatFromUrl("https://chatgpt.openai.com/"), "chatgpt");
  assert.equal(detectSeatFromUrl("https://gemini.google.com/app"), "gemini");
  for (const url of ["invalid", "http://chatgpt.com", "https://chatgpt.com:123", "https://chatgpt.com.example.com",
    "https://chatgpt.com@example.org", "https://user@chatgpt.com", "https://accounts.google.com", "file:///gemini.google.com"]) {
    assert.equal(detectSeatFromUrl(url), null, url);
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
