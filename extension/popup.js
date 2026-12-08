const $ = id => document.getElementById(id);
const seats = ["chatgpt", "gemini"];
let busy = false;
let timer;

function request(type, data) {
  return new Promise(resolve => chrome.runtime.sendMessage({ type, ...data }, response => {
    const error = chrome.runtime.lastError;
    resolve(error ? { ok: false, error: `无法联系扩展后台：${error.message}` } : response);
  }));
}

function notice(text, warning = false) {
  $("notice").textContent = text;
  $("notice").classList.toggle("warn", warning);
}

function render({ topic, bindings, lastStatus, connectionError }) {
  $("topic").textContent = topic ? `当前话题 · ${topic.title}` : connectionError || "等待连接本机服务";
  $("topic").classList.toggle("warn", Boolean(connectionError));
  for (const seat of seats) {
    const binding = bindings[seat];
    const status = lastStatus[seat];
    const matchesTopic = binding && topic?.topic_id === binding.topicId;
    const badge = $(`${seat}-health`);
    badge.textContent = !binding ? "未绑定" : topic && !matchesTopic ? "其他话题" :
      status?.health_ok && matchesTopic ? "就绪" : "需检查";
    badge.classList.toggle("warn", Boolean(status?.issue || binding && (!matchesTopic || !status?.health_ok)));
    $(`${seat}-info`).textContent = [binding?.tabUrl,
      binding && `绑定话题：${matchesTopic ? topic.title : binding.topicId}`,
      status?.health_detail, status?.issue !== status?.health_detail && status?.issue].filter(Boolean).join(" · ");
    $(`${seat}-unbind`).disabled = !binding;
    $(`${seat}-bind`).disabled = !topic;
  }
}

async function refresh() {
  const result = await request("GET_RUNTIME_STATUS");
  if (result.ok) render(result.data);
  else notice(result.error, true);
}

async function poll() {
  if (!busy) await refresh();
  timer = setTimeout(() => void poll(), 2500);
}

async function act(type, data, success) {
  if (busy) return;
  busy = true;
  notice("处理中…");
  try {
    const result = await request(type, data);
    if (result.ok) notice(success(result.data), result.data?.health_ok === false);
    else notice(result.error, true);
    await refresh();
  } finally {
    busy = false;
  }
}

$("config").addEventListener("submit", event => {
  event.preventDefault();
  void act("SAVE_CONFIG", { adminUrl: $("admin-url").value, adminToken: $("admin-token").value,
    seatPrefixes: Object.fromEntries(seats.map(seat => [seat, $(`${seat}-prefix`).value])) }, () => "已保存连接设置");
});
$("test").addEventListener("click", () => void act("TEST_CONNECTION", {}, topic => `连接成功 · ${topic.title}`));
for (const seat of seats) {
  $(`${seat}-bind`).addEventListener("click", () => void act("BIND_CURRENT_TAB", { seat }, health => health.health_detail));
  $(`${seat}-unbind`).addEventListener("click", () => void act("UNBIND_SEAT", { seat }, () => "已解绑"));
}

async function initialize() {
  const result = await request("GET_CONFIG");
  if (result.ok) {
    $("admin-url").value = result.data.adminUrl;
    $("admin-token").value = result.data.adminToken;
    for (const seat of seats) $(`${seat}-prefix`).value = result.data.seatPrefixes[seat];
  } else {
    notice(result.error, true);
  }
  await poll();
}
window.addEventListener("pagehide", () => clearTimeout(timer));
void initialize();
