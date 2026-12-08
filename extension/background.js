import { buildTriggerText, detectSeatFromUrl, isBlankHomeUrl, normalizeAdminUrl, sameConversation } from "./bridge_core.js";

const seats = ["chatgpt", "gemini"];
const version = chrome.runtime.getManifest().version;
const alarmName = "salon-poll";
const waiting = new Set(["queued", "dispatched", "read_acked"]);
const locked = new Set();
const active = new Map();
const heartbeatAt = new Map();
let config;
let timer;
let ticking = false;

class BridgeError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

async function initialize() {
  await chrome.storage.local.setAccessLevel({ accessLevel: "TRUSTED_CONTEXTS" });
  config = await chrome.storage.local.get({ adminUrl: "", adminToken: "",
    seatPrefixes: { chatgpt: "", gemini: "" }, bindings: {}, lastStatus: {}, inflight: {}, topicConversations: {} });
  await syncClock();
}

async function persist(changes) {
  Object.assign(config, changes);
  await chrome.storage.local.set(changes);
}

async function setInflight(seat, turnId) {
  const inflight = { ...config.inflight };
  if (turnId === undefined) delete inflight[seat];
  else inflight[seat] = turnId;
  await persist({ inflight });
}

async function setStatus(seat, status) {
  const previous = config.lastStatus[seat];
  if (previous?.health_ok !== status.health_ok || previous?.health_detail !== status.health_detail || previous?.issue !== status.issue) {
    await persist({ lastStatus: { ...config.lastStatus, [seat]: status } });
  }
}

async function updateBadge() {
  const needsHuman = seats.some(seat => config.lastStatus[seat]?.issue);
  await chrome.action.setBadgeText({ text: needsHuman ? "!" : "" });
}

async function api(path, data) {
  const origin = normalizeAdminUrl(config.adminUrl);
  if (!origin || !config.adminToken) throw new BridgeError("请先保存本机管理地址和令牌");
  const headers = { Authorization: `Bearer ${config.adminToken}` };
  if (data !== undefined) headers["Content-Type"] = "application/json";
  const body = JSON.stringify(data);
  let response, value;
  try {
    response = await fetch(`${origin}/api/${path}`, {
      method: data === undefined ? "GET" : "POST", headers, body,
      redirect: "error", credentials: "omit", signal: AbortSignal.timeout(5000),
    });
    if (response.headers.get("Content-Type")?.startsWith("application/json")) value = await response.json();
  } catch (error) {
    if (error.name === "TimeoutError") throw new BridgeError("连接本机管理服务超时");
    if (error instanceof TypeError) throw new BridgeError("无法连接本机管理服务");
    if (error instanceof SyntaxError) throw new BridgeError("本机管理服务返回了无效 JSON");
    throw error;
  }
  if (!response.ok) {
    const detail = response.status === 401 ? "管理令牌未授权" : value?.error;
    throw new BridgeError(detail || `本机管理服务返回 HTTP ${response.status}`, response.status);
  }
  if (value === undefined) throw new BridgeError("本机管理服务未返回 JSON");
  return value;
}

function getTab(tabId) {
  return new Promise((resolve, reject) => chrome.tabs.get(tabId, tab => {
    const error = chrome.runtime.lastError;
    if (error?.message === `No tab with id: ${tabId}.`) resolve(null);
    else if (error) reject(new BridgeError(`无法检查绑定标签页：${error.message}`));
    else resolve(tab);
  }));
}

function tabMessage(tabId, message) {
  return new Promise(resolve => chrome.tabs.sendMessage(tabId, message, { frameId: 0 }, response => {
    const error = chrome.runtime.lastError;
    if (error) resolve({ error: `网页桥接已断开，请检查或刷新绑定页（${error.message}）` });
    else resolve({ response });
  }));
}

async function checkHealth(tabId, seat) {
  const { error, response } = await tabMessage(tabId, { type: "HEALTH_CHECK", seat });
  return error ? { health_ok: false, health_detail: error } : response;
}

async function reportIssue(seat, reason, turnId) {
  await setStatus(seat, { health_ok: false, health_detail: reason, issue: reason });
  await updateBadge();
  await api("bridge/report-issue", { seat, turn_id: turnId, reason });
}

async function finishDispatch(seat, { dispatch, outcome }, mcpWriteEnabled = false) {
  const { turn_id, dispatch_nonce } = dispatch;
  const turn = await api(`turns/${encodeURIComponent(turn_id)}`);
  // The operator may have cancelled the turn or manually captured a draft in the meantime.
  if (!waiting.has(turn.status)) return;
  if (outcome.error || !outcome.response.ok) {
    if (mcpWriteEnabled && turn.status === "read_acked") return;
    await reportIssue(seat, outcome.error || outcome.response.issue, turn_id);
    return;
  }
  if (mcpWriteEnabled) {
    await setStatus(seat, { health_ok: true, health_detail: "MCP 写入模式已开启，等待模型调用提交工具" });
    await updateBadge();
    return;
  }
  try {
    await api("bridge/capture", { seat, turn_id, dispatch_nonce, content: outcome.response.content });
  } catch (error) {
    if (!(error instanceof BridgeError) || error.status !== 400) throw error;
    const current = await api(`turns/${encodeURIComponent(turn_id)}`);
    if (waiting.has(current.status)) {
      if (/read_at missing|verification tag/i.test(error.message)) {
        const nudged = await api(`turns/${encodeURIComponent(turn_id)}/nudge`, {});
        if (nudged.status === "needs_human") {
          await reportIssue(seat, `自动催促后仍未通过校验：${error.message}`, turn_id);
        } else {
          await setStatus(seat, { health_ok: true, health_detail: "模型未读包或漏写回合标签，已触发一次自动催促" });
          await updateBadge();
        }
        return;
      }
      await reportIssue(seat, `草稿未通过校验：${error.message}`, turn_id);
    }
    return;
  }
  await setStatus(seat, { health_ok: true, health_detail: "已收到网页草稿，等待发布" });
  await updateBadge();
}

async function pollSeat(seat, state) {
  const binding = config.bindings[seat];
  const run = active.get(seat);
  if (run?.outcome) {
    await finishDispatch(seat, run, Boolean(state.room.mcp_write_enabled));
    await setInflight(seat);
    active.delete(seat);
    return;
  }

  const interrupted = config.inflight[seat];
  if (!run && interrupted) {
    // The saved ID can predate the claim. If the model already read the packet, try tag-anchored capture first.
    const turn = await api(`turns/${encodeURIComponent(interrupted)}`);
    if (turn.status === "read_acked" && !state.room.mcp_write_enabled) {
      const recovered = await tabMessage(binding.tabId, { type: "RECOVER_BY_TAG", seat, turn_id: turn.turn_id, turn_tag: turn.turn_tag });
      if (recovered.response?.ok) {
        await api("bridge/capture", { seat, turn_id: turn.turn_id, dispatch_nonce: turn.dispatch_nonce, content: recovered.response.content });
        await setInflight(seat);
        await setStatus(seat, { health_ok: true, health_detail: "已恢复并采集网页回复" });
        await updateBadge();
        return;
      }
      if (recovered.response?.generating) return;
    }
    const abandoned = turn.status === "dispatched" || turn.status === "read_acked";
    if (abandoned) await reportIssue(seat, "网页桥接后台中断，请核对网页回复并手动处理", interrupted);
    await setInflight(seat);
    if (abandoned) return;
  }

  const tab = await getTab(binding.tabId);
  let sameTopic = binding.topicId === state.topic.topic_id;
  let turn = sameTopic ? state.turns.find(item => item.assignee === seat && waiting.has(item.status)) : undefined;
  if (!tab || detectSeatFromUrl(tab.url) !== seat) {
    const reason = tab ? "绑定标签页已离开对应的网页" : "绑定标签页已关闭";
    // A pending tab message reports its own disconnect, even if the active topic has changed.
    if (run) return;
    await reportIssue(seat, reason, turn?.turn_id);
    const bindings = { ...config.bindings };
    delete bindings[seat];
    await persist({ bindings });
    return;
  }
  if (tab.status === "loading" || tab.pendingUrl) return;
  const pinned = new URL(binding.tabUrl);
  const current = new URL(tab.url);
  const migrationMode = run?.startedFromHome ? "from_home" : Boolean(run);
  if (!sameConversation(pinned, current, seat, migrationMode)) {
    const issue = "绑定标签页已切换会话，请返回原会话或重新绑定";
    if (config.lastStatus[seat]?.issue !== issue || (!run && turn)) {
      await reportIssue(seat, issue, run ? undefined : turn?.turn_id);
    }
    heartbeatAt.delete(seat);
    return;
  }
  if (run && pinned.pathname !== current.pathname) {
    const convKey = `${seat}:${current.origin}${current.pathname.replace(/\/$/, "")}`;
    await persist({
      bindings: { ...config.bindings, [seat]: { ...binding, tabUrl: tab.url } },
      topicConversations: { ...config.topicConversations, [convKey]: binding.topicId },
    });
  }
  if (!sameTopic) {
    if (run) return;
    const convPath = current.pathname.replace(/\/$/, "");
    const isBlankHome = (seat === "chatgpt" && convPath === "") || (seat === "gemini" && convPath === "/app");
    if (isBlankHome) {
      const fresh = await checkHealth(binding.tabId, seat);
      if (fresh.health_ok && (fresh.assistant_count ?? 0) === 0) {
        await api("bridge/bind", { seat, topic_id: state.topic.topic_id, tab_id: binding.tabId, tab_url: tab.url,
          bridge_version: version, health_ok: fresh.health_ok, health_detail: fresh.health_detail });
        const updated = { ...binding, topicId: state.topic.topic_id, tabUrl: tab.url };
        await persist({ bindings: { ...config.bindings, [seat]: updated } });
        await setStatus(seat, fresh);
        await updateBadge();
        heartbeatAt.set(seat, Date.now());
        sameTopic = true;
        turn = state.turns.find(item => item.assignee === seat && waiting.has(item.status));
        state.seat_bindings = [...state.seat_bindings.filter(item => item.seat !== seat),
          { seat, tab_id: binding.tabId, topic_id: state.topic.topic_id, health_ok: true }];
      }
    }
    if (!sameTopic) {
      const issue = "当前标签页绑定在旧话题，请为新话题新开空白聊天并重新绑定";
      await setStatus(seat, { health_ok: false, health_detail: issue, issue });
      await updateBadge();
      return;
    }
  }
  const activeBinding = config.bindings[seat];
  const registered = state.seat_bindings.find(item => item.seat === seat);
  if (registered?.tab_id !== activeBinding.tabId || registered.topic_id !== activeBinding.topicId) {
    const issue = "本机服务中的席位绑定已变化，请重新绑定";
    await setStatus(seat, { health_ok: false, health_detail: issue, issue });
    await updateBadge();
    return;
  }

  let health = config.lastStatus[seat];
  if (Date.now() - (heartbeatAt.get(seat) ?? 0) >= 15000) {
    health = await checkHealth(binding.tabId, seat);
    await api("bridge/heartbeat", { seat, health_ok: health.health_ok, health_detail: health.health_detail });
    heartbeatAt.set(seat, Date.now());
    if (!health.health_ok && !run) {
      await reportIssue(seat, health.health_detail, turn?.turn_id);
      return;
    }
    const latest = state.turns.findLast(item => item.assignee === seat);
    const issue = health.health_ok
      ? (latest?.status === "needs_human" ? latest.needs_human_reason : undefined)
      : health.health_detail;
    await setStatus(seat, { ...health, issue });
    await updateBadge();
  }
  if (!health.health_ok || state.room.paused) return;
  // Passive zero-prompt recovery: if this seat already read a recent turn that hasn't been published yet,
  // scan the webpage for its finished reply BEFORE ever considering a new prompt.
  const recoverableStatuses = new Set(["dispatched", "read_acked", "timed_out", "needs_human"]);
  const hasAnyDraft = state.turns.some(item => item.status === "draft_received");
  if (!run && !hasAnyDraft && !state.room.mcp_write_enabled) {
    // Only consider the single latest turn for this seat so older failed turns never overwrite newer progress.
    const latestForSeat = state.turns.findLast(item => item.assignee === seat);
    if (latestForSeat && latestForSeat.read_at && recoverableStatuses.has(latestForSeat.status)) {
      const scanned = await tabMessage(binding.tabId, { type: "SCAN_EXISTING_REPLY", seat, turn_tags: [latestForSeat.turn_tag] });
      if (scanned.response?.ok) {
        await api("bridge/sync-reply", { seat, topic_id: state.topic.topic_id, content: scanned.response.content, resume_loop: true });
        await setStatus(seat, { health_ok: true, health_detail: "已直接同步网页里的已有回复" });
        await updateBadge();
        return;
      }
      if (scanned.response?.generating) return;
    }
  }
  if (!turn) return;
  if (run ? run.outcome || !turn.nudge_pending || turn.turn_id !== run.dispatch.turn_id
      : turn.status !== "queued" && !turn.nudge_pending) return;

  if (!run) await setInflight(seat, turn.turn_id);
  const dispatch = await api("bridge/poll", { seat });
  if (!dispatch) {
    if (!run) await setInflight(seat);
    return;
  }
  // Poll is scoped only by seat on the server. Never forward a claim from another topic or run.
  const expectedKind = run ? "nudge" : (turn.status === "queued" ? "turn" : "nudge");
  if (dispatch.turn_id !== turn.turn_id || dispatch.kind !== expectedKind) {
    await reportIssue(seat, "领取的派发不匹配当前回合，请核对后重试", dispatch.turn_id);
    if (!run) await setInflight(seat);
    return;
  }
  const message = { seat, prompt: buildTriggerText(dispatch, config.seatPrefixes[seat]), turn_id: dispatch.turn_id };
  if (run) {
    if (run.outcome) return;
    const outcome = await tabMessage(binding.tabId, { type: "NUDGE_TURN", ...message });
    if (outcome.error || !outcome.response.ok) run.outcome ??= outcome;
    return;
  }
  const pending = { dispatch, startedFromHome: isBlankHomeUrl(tab.url, seat) };
  active.set(seat, pending);
  void tabMessage(binding.tabId, { type: "DISPATCH_TURN", ...message, tabUrl: tab.url,
    turn_tag: dispatch.turn_tag, timeoutMs: 300000 }).then(outcome => {
    pending.outcome ??= outcome;
    return tick();
  });
}

async function withSeat(seat, task) {
  locked.add(seat);
  try {
    return await task();
  } finally {
    locked.delete(seat);
  }
}

async function tick() {
  await ready;
  if (ticking || !config.adminUrl || !config.adminToken || !Object.keys(config.bindings).length) return;
  ticking = true;
  try {
    const state = await api("state");
    await Promise.all(seats.filter(seat => config.bindings[seat] && !locked.has(seat)).map(seat => withSeat(seat, async () => {
      try {
        await pollSeat(seat, state);
      } catch (error) {
        if (!(error instanceof BridgeError)) throw error;
        heartbeatAt.delete(seat);
        await setStatus(seat, { health_ok: false, health_detail: error.message, issue: error.message });
        await updateBadge();
      }
    })));
  } catch (error) {
    if (!(error instanceof BridgeError)) throw error;
    for (const seat of seats.filter(seat => config.bindings[seat])) {
      await setStatus(seat, { health_ok: false, health_detail: error.message, issue: error.message });
      heartbeatAt.delete(seat);
    }
    await updateBadge();
  } finally {
    ticking = false;
    await syncClock();
  }
}

async function syncClock() {
  if (config.adminUrl && config.adminToken && Object.keys(config.bindings).length) {
    if (timer === undefined) timer = setInterval(() => void tick(), 2500);
    if (!await chrome.alarms.get(alarmName)) await chrome.alarms.create(alarmName, { periodInMinutes: 0.5 });
  } else {
    clearInterval(timer);
    timer = undefined;
    await chrome.alarms.clear(alarmName);
  }
}

async function bind(seat) {
  if (active.has(seat)) throw new BridgeError("席位正在处理回合，请等待完成或先解绑");
  const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (!tab || detectSeatFromUrl(tab.url) !== seat) throw new BridgeError("当前标签页与所选席位不匹配");
  if (tab.status === "loading" || tab.pendingUrl) throw new BridgeError("请等待当前网页加载完成后再绑定");
  const health = await checkHealth(tab.id, seat);
  const state = await api("state");
  const { topic } = state;
  const parsedUrl = new URL(tab.url);
  const convPath = parsedUrl.pathname.replace(/\/$/, "");
  const isSpecificThread = seat === "chatgpt" ? /^\/c\/[^/]+$/.test(convPath) : /^\/app\/[^/]+$/.test(convPath);
  const convKey = `${seat}:${parsedUrl.origin}${convPath}`;
  if (isSpecificThread && config.topicConversations?.[convKey] && config.topicConversations[convKey] !== topic.topic_id) {
    throw new BridgeError("该聊天线程已绑定过其他话题，请新开一个空白聊天页再绑定");
  }
  if (state.turns.length === 0 && health.assistant_count > 0) {
    throw new BridgeError("新话题要求绑定空白新聊天，当前页面已有历史回复，请先新开聊天");
  }
  if (typeof chrome.tabs.update === "function") {
    try { await chrome.tabs.update(tab.id, { pinned: true }); } catch { /* ignore pin failures in restricted windows */ }
  }
  await api("bridge/bind", { seat, topic_id: topic.topic_id, tab_id: tab.id, tab_url: tab.url,
    bridge_version: version, health_ok: health.health_ok, health_detail: health.health_detail });
  const topicConversations = isSpecificThread
    ? { ...config.topicConversations, [convKey]: topic.topic_id } : config.topicConversations;
  await persist({
    bindings: { ...config.bindings, [seat]: { tabId: tab.id, tabUrl: tab.url, topicId: topic.topic_id } },
    topicConversations,
  });
  await setStatus(seat, health.health_ok ? health : { ...health, issue: health.health_detail });
  await updateBadge();
  heartbeatAt.delete(seat);
  await syncClock();
  return health;
}

async function unbind(seat) {
  const binding = config.bindings[seat];
  if (!binding) return;
  const turnId = config.inflight[seat];
  const bindings = { ...config.bindings };
  const inflight = { ...config.inflight };
  delete bindings[seat];
  delete inflight[seat];
  await persist({ bindings, inflight });
  active.delete(seat);
  heartbeatAt.delete(seat);
  await setStatus(seat, { health_ok: false, health_detail: "已解绑" });
  await updateBadge();
  await syncClock();
  const state = await api("state");
  const registered = state.seat_bindings.find(item => item.seat === seat);
  if (registered?.tab_id === binding.tabId && registered.topic_id === binding.topicId) {
    if (turnId) {
      const turn = await api(`turns/${encodeURIComponent(turnId)}`);
      if (waiting.has(turn.status)) await api("bridge/report-issue", { seat, turn_id: turn.turn_id, reason: "标签页已手动解绑" });
    }
    await api("bridge/bind", { seat, topic_id: binding.topicId, bridge_version: version,
      health_ok: false, health_detail: "已解绑" });
  }
}

async function saveConfig(message) {
  const adminUrl = normalizeAdminUrl(message.adminUrl);
  const adminToken = message.adminToken.trim();
  if (!adminUrl) throw new BridgeError("管理地址必须是带端口的 http://127.0.0.1 或 http://localhost");
  if (!/^[A-Za-z0-9_-]+$/.test(adminToken)) throw new BridgeError("请填写有效的本机管理令牌");
  const endpointChanged = adminUrl !== config.adminUrl;
  if ((endpointChanged || adminToken !== config.adminToken) && (ticking || locked.size)) {
    throw new BridgeError("正在检查席位或处理回合，请稍后再更改连接设置");
  }
  const seatPrefixes = Object.fromEntries(seats.map(seat => [seat, message.seatPrefixes[seat].trim()]));
  if (endpointChanged) {
    active.clear();
    heartbeatAt.clear();
  }
  await persist({ adminUrl, adminToken, seatPrefixes,
    ...(endpointChanged ? { bindings: {}, lastStatus: {}, inflight: {}, topicConversations: {} } : {}) });
  await syncClock();
  await updateBadge();
}

async function command(message) {
  await ready;
  switch (message.type) {
    case "GET_CONFIG": {
      const { adminUrl, adminToken, seatPrefixes } = config;
      return { adminUrl, adminToken, seatPrefixes };
    }
    case "SAVE_CONFIG":
      return saveConfig(message);
    case "TEST_CONNECTION": {
      const { topic } = await api("state");
      return topic;
    }
    case "GET_RUNTIME_STATUS": {
      let topic = null, connectionError = "";
      if (config.adminUrl && config.adminToken) {
        try {
          ({ topic } = await api("state"));
        } catch (error) {
          if (!(error instanceof BridgeError)) throw error;
          connectionError = error.message;
        }
      }
      return { topic, bindings: config.bindings, lastStatus: config.lastStatus, connectionError };
    }
    case "BIND_CURRENT_TAB":
    case "UNBIND_SEAT": {
      const { seat } = message;
      if (!seats.includes(seat)) throw new BridgeError("未知席位");
      if (locked.has(seat)) throw new BridgeError("正在检查该席位，请稍后重试");
      return withSeat(seat, () => message.type === "BIND_CURRENT_TAB" ? bind(seat) : unbind(seat));
    }
    default:
      throw new BridgeError("未知的桥接操作");
  }
}

const ready = initialize();
chrome.runtime.onMessage.addListener((message, sender, respond) => {
  // Content scripts share the extension ID, but never receive popup configuration or the token.
  if (sender.id !== chrome.runtime.id || sender.url !== chrome.runtime.getURL("popup.html")) return;
  void command(message).then(data => respond({ ok: true, data }), error => {
    if (!(error instanceof BridgeError)) throw error;
    respond({ ok: false, error: error.message });
  });
  return true;
});
chrome.alarms.onAlarm.addListener(alarm => { if (alarm.name === alarmName) void tick(); });
chrome.runtime.onStartup.addListener(() => void tick());
void tick();
