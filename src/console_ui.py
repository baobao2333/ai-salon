"""Self-contained local operator console; credentials are supplied by the browser user."""

CONSOLE_HTML = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI 沙龙 · 本机控制台</title>
<style>
:root{color-scheme:light;font:16px/1.6 system-ui,sans-serif;color:#21332b;background:#f5f3ec;--ink:#183e30;--line:#cbd8ce;--paper:#fffefa;--muted:#52665c;--green:#e5eee5;--amber:#f6e8d9}
*{box-sizing:border-box}body{max-width:1260px;margin:0 auto;padding:clamp(16px,4vw,44px)}
h1,h2,h3,p{margin:0}h1,h2,h3{color:var(--ink);line-height:1.3}h1{font-size:clamp(25px,4vw,39px)}h2{font-size:1.2rem}h3{font-size:1rem}p,pre{margin:.4rem 0}pre{font:inherit}.quiet,small,time{color:var(--muted);font-size:.88rem}
.eyebrow{color:#27604a;font-weight:700;letter-spacing:.13em;font-size:.76rem}.hero{margin-bottom:16px}.stack{display:grid;gap:14px;min-width:0}.card{background:var(--paper);border:1px solid var(--line);border-radius:12px;padding:clamp(12px,2vw,20px);min-width:0}
.row{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.spread{justify-content:space-between}.columns{display:grid;grid-template-columns:minmax(0,3fr) minmax(0,2fr);gap:14px;align-items:start}.fields{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.fields>.wide{grid-column:1/-1}
label{display:grid;gap:4px}input,button,select,textarea{font:inherit;border:1px solid #9db2a3;border-radius:6px;color:inherit}input,select,textarea{background:#fff;padding:6px 8px;min-width:0;max-width:100%}textarea{width:100%;resize:vertical;min-height:5em}input[type=password]{width:min(90vw,19rem);max-width:100%}
button{background:var(--green);padding:5px 10px;color:var(--ink);cursor:pointer}button.primary{background:#235b44;border-color:#235b44;color:#fff}button:disabled{cursor:default;opacity:.53}button[aria-selected=true]{background:#235b44;color:white}button:focus-visible,input:focus-visible,textarea:focus-visible,select:focus-visible,summary:focus-visible{outline:2px solid #27604a;outline-offset:3px}
summary{cursor:pointer;font-weight:600;color:var(--ink)}details[open]>summary{margin-bottom:8px}.badge{display:inline-block;background:var(--green);border-radius:20px;padding:1px 9px;font-size:.83rem;font-weight:650;overflow-wrap:anywhere}.warn,.disagreements{background:var(--amber);color:#713a24}.alert,.disagreements{padding:8px 10px;border-radius:6px}.alert:empty{display:none}
.entry{border-top:1px solid var(--line);padding:10px 0}.entry:first-child{border-top:0}.entry:last-child{padding-bottom:0}.text{white-space:pre-wrap;overflow-wrap:anywhere}.feed{max-height:32rem;overflow:auto}.compact .feed{max-height:21rem}ul{margin:.25rem 0;padding-inline-start:1.3rem}.mt{margin-top:10px}.grow{flex:1;min-width:0}.grow select{width:100%}
dialog{width:min(32rem,calc(100% - 24px));border:1px solid var(--line);border-radius:12px;background:var(--paper);color:inherit}dialog::backdrop{background:#1d2a2270}[hidden]{display:none!important}
@media(max-width:720px){.columns,.fields{grid-template-columns:minmax(0,1fr)}h2{font-size:1.1rem}.feed{max-height:27rem}}
</style>
</head>
<body>
<header class="hero">
  <p class="eyebrow">AI 沙龙 / 本机工作台</p>
  <h1>讨论控制台</h1>
  <p class="quiet">两个网页席位，共用一份讨论记录。这里锁定前提、检查草稿、保留分歧。</p>
</header>
<div class="stack">
  <section class="card" aria-labelledby="connection-title">
    <h2 id="connection-title">连接解锁</h2>
    <p class="quiet">在终端运行 <code>./salon admin-token</code>，把输出粘贴到此处。令牌只保存在此本机站点。</p>
    <form id="unlock-form" class="row" autocomplete="off">
      <label>本机管理令牌<input id="token" type="password" required></label>
      <button class="primary" type="submit">解锁</button><button id="clear-token" type="button">清除令牌</button>
    </form>
    <p id="connection" role="status" class="quiet">尚未连接</p>
  </section>
  <main id="workspace" class="stack" hidden>
    <section class="card stack" aria-labelledby="topic-title">
      <div class="row spread">
        <div class="row"><h2 id="topic-title"></h2><span id="phase-badge" class="badge"></span><span id="loop-badge" class="badge"></span></div>
        <div class="row"><span id="room-badge" class="badge"></span><button id="pause">暂停房间</button></div>
      </div>
      <div id="seats" class="fields"></div>
      <p class="quiet text" id="charter-info"></p>
    </section>
    <p id="operation" role="status" class="alert" hidden></p>
    <div class="columns">
      <div class="stack">
        <section class="card stack" aria-labelledby="topics-title">
          <h2 id="topics-title">新建 / 切换话题</h2>
          <div class="row"><label class="grow">选择话题<select id="topics"></select></label><button id="activate-topic">切换话题</button></div>
          <details>
            <summary>新建话题</summary>
            <form id="new-topic" class="fields">
              <label class="wide">标题<input id="new-title" required></label>
              <label class="wide">目标<textarea id="new-goal" required></textarea></label>
              <label class="wide">预期产物<input id="new-deliverable"></label>
              <label class="wide">前提（每行一条）<textarea id="new-premises"></textarea></label>
              <label>轮次上限<input id="new-rounds" type="number" min="1" max="2147483647" value="6" required></label>
              <label>单轮字数上限<input id="new-chars" type="number" min="1" max="30000" value="1200" required></label>
              <label class="row wide"><input id="new-loop" type="checkbox">配置自动流转</label>
              <div class="wide"><button class="primary">创建并切换</button></div>
            </form>
          </details>
          <form id="charter" class="stack">
            <h3>锁定前提板</h3>
            <label>锁定前提（每行一条）<textarea id="premises"></textarea></label>
            <label>阶段<select id="phase">
              <option value="framing">定题</option><option value="debate">交锋</option><option value="converge">收敛</option>
              <option value="awaiting_approval">待确认</option><option value="closed">已结束</option>
            </select></label>
            <label class="row"><input id="start-first" type="checkbox">同时为所选席位排队第 1 回合</label>
            <div class="row"><button>保存前提与阶段</button><button class="primary" type="button" id="enter-debate">锁定前提并进入交锋（开启自动流转）</button></div>
            <p class="quiet">自动流转开关和轮次上限保存至话题；控制台不会自行发布草稿或排程后续回合。</p>
          </form>
        </section>
        <section class="card stack" aria-labelledby="turn-title">
          <h2 id="turn-title">活跃回合</h2>
          <label id="turn-picker" hidden>查看进行中的回合<select id="turns"></select></label>
          <div id="turn-info"></div>
          <div class="row"><button id="nudge">催促读包</button><button id="publish" class="primary">发布草稿</button><button id="cancel">取消回合</button></div>
          <details>
            <summary>手动补录草稿</summary>
            <p class="quiet">请在网页完成必要的确认，仅在回合仍接收草稿时粘贴带回合标签的回复。已转人工的回合需要重新派发。</p>
            <form id="rescue" class="stack"><label>网页原文<textarea id="rescue-content" maxlength="30000" required></textarea></label><div><button id="capture">提交草稿</button></div></form>
          </details>
          <form id="dispatch" class="stack">
            <div class="fields"><label>下一回合席位<select id="assignee"><option value="chatgpt">ChatGPT</option><option value="gemini">Gemini</option></select></label>
              <label>讨论焦点<input id="focus" value="围绕锁定前提，回应具体论点并指出尚未解决的分歧。" required></label></div>
            <p id="round-limit" class="quiet"></p><div><button id="next-turn">手动派发下一回合</button></div>
          </form>
        </section>
        <section class="card stack" aria-labelledby="public-title">
          <h2 id="public-title">公共讨论</h2>
          <p class="quiet">仅显示有效发言。ChatGPT 与 Gemini 可读取。</p>
          <div id="public-stream" class="feed" role="region" aria-label="公共讨论记录" tabindex="0"></div>
          <div class="row" role="tablist" aria-label="发消息到">
            <button id="public-tab" type="button" role="tab" aria-controls="composer-panel" aria-selected="true">发进公共讨论（ChatGPT 与 Gemini 可见）</button>
            <button id="meta-tab" type="button" role="tab" aria-controls="composer-panel" aria-selected="false" tabindex="-1">仅发给指挥官（Meta，不进公开流）</button>
          </div>
          <div id="composer-panel" role="tabpanel" aria-labelledby="public-tab">
            <form id="composer" class="stack">
              <label><span id="compose-label">公共消息</span><textarea id="message" maxlength="30000" required></textarea></label>
              <div><button class="primary" id="send-message">发送到公共讨论</button></div>
            </form>
          </div>
        </section>
      </div>
      <aside class="stack">
        <section class="card stack" aria-labelledby="summary-title">
          <h2 id="summary-title">滚动摘要与收敛简报</h2>
          <div id="approval" class="stack" hidden>
            <p class="alert warn">等待你确认执行范围</p>
            <form id="approve-form" class="stack">
              <label>批准备注（可选，例如限定修改哪些文件）<input id="approve-note" placeholder="留空表示按最终简报范围执行"></label>
              <div><button class="primary" id="approve-scope">批准当前执行范围</button></div>
            </form>
          </div>
          <p class="alert" id="approved-banner" hidden></p>
          <div><h3>已达成共识</h3><ul id="consensus"></ul></div>
          <div class="disagreements"><h3>保留的分歧</h3><ul id="disagreements"></ul></div>
          <div><h3>待解决问题</h3><ul id="open-questions"></ul></div>
          <div><h3>收敛简报</h3><pre class="text" id="brief"></pre></div>
        </section>
        <section class="card stack compact" aria-labelledby="meta-title">
          <h2 id="meta-title">Meta 频道（仅你与指挥官可见）</h2>
          <p class="quiet">此处消息不进入任何网页席位的公开讨论包。</p>
          <div id="meta-stream" class="feed" role="region" aria-label="Meta 消息记录" tabindex="0"></div>
        </section>
      </aside>
    </div>
  </main>
</div>
<dialog id="replacement" aria-labelledby="replacement-title">
  <form id="replace-form" class="stack"><h2 id="replacement-title">替代公开发言</h2>
    <label>替代内容<textarea id="replacement-content" maxlength="30000" required></textarea></label>
    <div class="row"><button class="primary">发布替代版本</button><button id="close-replacement" type="button">取消</button></div>
  </form>
</dialog>
<script>
'use strict';
const $ = id => document.getElementById(id);
const phases = { framing: '定题', debate: '交锋', converge: '收敛', awaiting_approval: '待确认', closed: '已结束' };
const authors = { chatgpt: 'ChatGPT', gemini: 'Gemini', human: '你', moderator: '指挥官' };
const statuses = { queued: '排队中', dispatched: '已派发', read_acked: '已读包', draft_received: '草稿待发布',
  published: '已发布', timed_out: '超时', needs_human: '待人工处理', cancelled: '已取消' };
const readable = new Set(['dispatched', 'read_acked']);
const inFlight = new Set(['queued', ...readable, 'draft_received']);
const tokenKey = 'salon-admin-token';
const fmt = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'medium' });
const time = stamp => fmt.format(new Date(stamp));
const value = id => $(id).value;
const premises = id => value(id).split(/\r?\n/).map(line => line.trim()).filter(Boolean);
const pathId = encodeURIComponent;
const asText = item => typeof item === 'string' ? item : JSON.stringify(item, null, 2);
const element = (tag, text, className) => {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
};
const form = (id, fn) => $(id).addEventListener('submit', event => { event.preventDefault(); fn(); });
const click = (id, fn) => $(id).addEventListener('click', fn);

let session;
let snapshot;
let timer;
let revision = 0;
let working = false;
let editorTopic;
let charterDirty = false;
let shownTurn;
let channel = 'public';
let drafts = { public: '', meta: '' };
let draftReqIds = { public: null, meta: null };
let replacement;

class ConsoleError extends Error {}

function connection(text) { $('connection').textContent = text; }
function operation(text, warning = false) {
  $('operation').textContent = text;
  $('operation').hidden = !text;
  $('operation').classList.toggle('warn', warning);
}

function lock(text) {
  clearTimeout(timer);
  session?.controller.abort();
  session = undefined;
  snapshot = undefined;
  editorTopic = undefined;
  shownTurn = undefined;
  working = false;
  $('workspace').hidden = true;
  $('replacement').close();
  operation('');
  connection(text);
}

async function api(current, method, path, data) {
  const headers = { Authorization: `Bearer ${current.token}` };
  if (data !== undefined) headers['Content-Type'] = 'application/json';
  const body = JSON.stringify(data);
  let response, result;
  try {
    // Keep the same-origin Origin header on writes without relaxing the page policy.
    response = await fetch(`/api/${path}`, { method, headers, body, redirect: 'error', referrerPolicy: 'same-origin',
      signal: AbortSignal.any([current.controller.signal, AbortSignal.timeout(8000)]) });
    result = await response.json();
  } catch (error) {
    if (error.name === 'AbortError') throw new ConsoleError('连接已关闭');
    if (error.name === 'TimeoutError') throw new ConsoleError('本机管理服务响应超时');
    if (error instanceof TypeError) throw new ConsoleError('无法连接本机管理服务');
    if (error instanceof SyntaxError) throw new ConsoleError('本机管理服务返回了无效 JSON');
    throw error;
  }
  if (response.status === 401 && session === current) {
    localStorage.removeItem(tokenKey);
    $('token').value = '';
    lock('令牌未授权。请粘贴有效令牌并重新解锁。');
  }
  if (!response.ok) throw new ConsoleError(result.error);
  return result;
}

async function refresh(current) {
  const version = ++revision;
  const result = await api(current, 'GET', 'state');
  if (session !== current || version !== revision) return;
  snapshot = result;
  render();
  $('workspace').hidden = false;
  connection('已连接 · 每 3 秒刷新房间状态');
}

async function poll(current) {
  if (session !== current) return;
  if (!working) {
    try {
      await refresh(current);
    } catch (error) {
      if (!(error instanceof ConsoleError)) throw error;
      if (session === current) connection(`${error.message}，稍后自动重试。`);
    }
  }
  if (session === current) timer = setTimeout(() => void poll(current), 3000);
}

function unlock(token) {
  lock('正在连接本机服务…');
  const current = { token, controller: new AbortController() };
  session = current;
  void poll(current);
}

async function act(action, success) {
  if (working || !session || !snapshot) return;
  const current = session;
  const send = (method, path, data = {}) => api(current, method, path, data);
  working = true;
  revision += 1;
  operation('正在提交…');
  let failure;
  try {
    try {
      await action(send);
    } catch (error) {
      if (!(error instanceof ConsoleError)) throw error;
      failure = error.message;
    }
    if (current !== session) return;
    operation(failure ?? success, failure !== undefined);
    try {
      await refresh(current);
    } catch (error) {
      if (!(error instanceof ConsoleError)) throw error;
      if (session === current) connection(`${error.message}，稍后自动重试。`);
    }
  } finally {
    if (session === current) working = false;
  }
}

function options(select, items, selected) {
  const key = JSON.stringify(items);
  if (select.dataset.items !== key) {
    select.replaceChildren(...items.map(([id, title]) => {
      const option = element('option', title);
      option.value = id;
      return option;
    }));
    select.dataset.items = key;
  }
  select.value = selected;
}

function render() {
  const { topic, room, topics, turns, seat_bindings, public_messages, meta_messages } = snapshot;
  const topicChanged = editorTopic !== topic.topic_id;
  $('topic-title').textContent = topic.title;
  $('phase-badge').textContent = phases[topic.phase];
  $('loop-badge').textContent = topic.auto_config.auto_loop ? '自动流转 · 已配置' : '自动流转 · 关闭';
  $('charter-info').textContent = `目标：${topic.goal}${topic.deliverable ? `\n预期产物：${topic.deliverable}` : ''}`;
  $('room-badge').textContent = room.paused ? '已暂停' : '运行中';
  $('room-badge').classList.toggle('warn', room.paused);
  $('pause').textContent = room.paused ? '恢复房间' : '暂停房间';
  $('seats').replaceChildren(...['chatgpt', 'gemini'].map(seat => {
    const binding = seat_bindings.find(item => item.seat === seat);
    const otherTopic = binding?.tab_id != null && binding.topic_id !== topic.topic_id;
    const ready = binding?.tab_id != null && binding.health_ok && !otherTopic;
    const state = binding?.tab_id == null ? '未绑定' : otherTopic ? '绑定到其他话题' : ready ? '就绪' : '需检查';
    const row = element('div', '', 'row');
    row.append(element('strong', authors[seat]), element('span', state, ready ? 'badge' : 'badge warn'),
      element('small', `最近心跳：${binding?.last_heartbeat_at ? time(binding.last_heartbeat_at) : '无'}`));
    if (binding?.health_detail) row.append(element('small', binding.health_detail, 'text'));
    return row;
  }));
  const select = $('topics');
  options(select, topics.map(item => [item.topic_id, item.title]),
    !topicChanged && topics.some(item => item.topic_id === select.value) ? select.value : topic.topic_id);
  $('activate-topic').disabled = select.value === topic.topic_id;
  if (topicChanged) {
    editorTopic = topic.topic_id;
    charterDirty = false;
    drafts = { public: '', meta: '' };
    draftReqIds = { public: null, meta: null };
    $('start-first').checked = true;
    $('replacement').close();
    setChannel('public');
  }
  if (!charterDirty) {
    const text = topic.premises.join('\n');
    if (value('premises') !== text) $('premises').value = text;
    $('phase').value = topic.phase;
  }
  const active = turns.filter(turn => inFlight.has(turn.status));
  const candidates = active.length ? active : turns.slice(-1);
  const selection = !topicChanged && candidates.some(turn => turn.turn_id === shownTurn) ? shownTurn : candidates.at(-1)?.turn_id;
  options($('turns'), candidates.map(turn => [turn.turn_id, `第 ${turn.round_no} 回合 · ${authors[turn.assignee]}`]), selection ?? '');
  $('turn-picker').hidden = active.length < 2;
  renderTurn();
  const round = turns.at(-1)?.round_no ?? 0;
  const { max_rounds, max_chars } = topic.auto_config;
  const capped = round >= max_rounds;
  $('next-turn').disabled = capped || room.paused || topic.phase === 'closed' || topic.status !== 'active';
  $('round-limit').textContent = `${capped ? '已达轮次上限' : '轮次进度'}：${round} / ${max_rounds} · 每轮 ${max_chars} 字符`;
  $('start-first').disabled = turns.length > 0 || room.paused || topic.status !== 'active';
  if ($('start-first').disabled) $('start-first').checked = false;
  renderFeed('public', public_messages, topic.topic_id);
  renderFeed('meta', meta_messages, topic.topic_id);
  const { consensus, disagreements, open_questions, final_brief, approved_scope } = topic.summary_state;
  for (const [id, items] of [['consensus', consensus], ['disagreements', disagreements], ['open-questions', open_questions]]) {
    $(id).replaceChildren(...(items?.length ? items.map(item => element('li', asText(item), 'text')) : [element('li', '暂无记录', 'quiet')]));
  }
  $('brief').textContent = final_brief == null ? '尚无收敛简报。' : asText(final_brief);
  $('approval').hidden = topic.phase !== 'awaiting_approval' || final_brief == null;
  $('approved-banner').hidden = !approved_scope;
  if (approved_scope) {
    $('approved-banner').textContent = `执行范围已获批准（${time(approved_scope.approved_at)}）：${approved_scope.note || '按最终简报范围执行'}`;
  }
}

const currentTurn = () => snapshot.turns.find(turn => turn.turn_id === value('turns'));

function renderTurn() {
  const turn = currentTurn();
  if (shownTurn !== turn?.turn_id) {
    shownTurn = turn?.turn_id;
    $('rescue-content').value = '';
  }
  $('turn-info').replaceChildren();
  $('nudge').disabled = !readable.has(turn?.status);
  $('capture').disabled = !readable.has(turn?.status) || !turn?.read_at;
  $('publish').disabled = turn?.status !== 'draft_received';
  $('cancel').disabled = !inFlight.has(turn?.status);
  if (!turn) {
    $('turn-info').append(element('p', '还没有回合。', 'quiet'));
    return;
  }
  const elapsed = Math.max(0, Math.floor(((inFlight.has(turn.status) ? Date.now() : Date.parse(turn.updated_at)) -
    Date.parse(turn.dispatched_at ?? turn.created_at)) / 1000));
  const info = $('turn-info');
  info.append(element('strong', `第 ${turn.round_no} 回合 · ${authors[turn.assignee]} `),
    element('span', statuses[turn.status], turn.status === 'needs_human' ? 'badge warn' : 'badge'),
    element('p', `${turn.turn_tag} · ${turn.read_at ? `已读包 ${time(turn.read_at)}` : '尚未读包'} · 催促 ${turn.nudge_count} 次 · ${elapsed} 秒`, 'text quiet'));
  if (turn.needs_human_reason) info.append(element('p', turn.needs_human_reason, 'alert warn text'));
  if (turn.status === 'draft_received') info.append(element('h3', '待发布草稿'), element('p', turn.draft_content, 'text'));
}

function renderFeed(kind, messages, topicId) {
  const active = messages.filter(message => message.visibility === 'active');
  const list = $(`${kind}-stream`);
  const key = JSON.stringify([topicId, ...active.map(message => message.seq)]);
  if (list.dataset.items === key) return;
  const atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 20;
  list.dataset.items = key;
  list.replaceChildren(...active.map(message => {
    const entry = element('article', '', 'entry');
    const header = element('div', '', 'row');
    const stamp = element('time', time(message.created_at));
    stamp.dateTime = message.created_at;
    header.append(element('span', `#${message.seq}`, 'quiet'), element('span', authors[message.author], 'badge'), stamp);
    entry.append(header, element('p', message.content, 'text'));
    if (kind === 'public') {
      const actions = element('div', '', 'row');
      const retract = element('button', '撤回');
      retract.onclick = () => {
        if (confirm(`撤回 #${message.seq} 这条公开发言？`)) {
          void act(send => send('POST', `messages/${message.seq}/retract`), '已撤回公开发言');
        }
      };
      const supersede = element('button', '替代');
      supersede.onclick = () => {
        replacement = message.seq;
        $('replacement-content').value = message.content;
        $('replacement').showModal();
      };
      actions.append(retract, supersede);
      entry.append(actions);
    }
    return entry;
  }));
  if (!active.length) list.append(element('p', '暂无发言。', 'quiet'));
  if (atEnd) list.scrollTop = list.scrollHeight;
}

function setChannel(next) {
  channel = next;
  for (const name of ['public', 'meta']) {
    const tab = $(`${name}-tab`);
    tab.setAttribute('aria-selected', String(name === channel));
    tab.tabIndex = name === channel ? 0 : -1;
  }
  $('composer-panel').setAttribute('aria-labelledby', `${channel}-tab`);
  const isPublic = channel === 'public';
  $('compose-label').textContent = isPublic ? '公共消息' : '给指挥官的 Meta 消息';
  $('send-message').textContent = isPublic ? '发送到公共讨论' : '仅发送给指挥官';
  $('message').value = drafts[channel];
}

form('unlock-form', () => {
  const token = value('token').trim();
  if (!/^[A-Za-z0-9_-]+$/.test(token)) { connection('请粘贴完整的本机管理令牌。'); return; }
  localStorage.setItem(tokenKey, token);
  $('token').value = '';
  unlock(token);
});
click('clear-token', () => {
  localStorage.removeItem(tokenKey);
  $('token').value = '';
  lock('令牌已清除，已停止刷新。');
});
click('pause', () => {
  const mode = snapshot.room.paused ? 'resume' : 'pause';
  void act(send => send('POST', `room/${mode}`), mode === 'pause' ? '房间已暂停' : '房间已恢复');
});
$('topics').addEventListener('change', () => { $('activate-topic').disabled = value('topics') === snapshot.topic.topic_id; });
click('activate-topic', () => void act(send => send('POST', `topics/${pathId(value('topics'))}/activate`), '已切换话题'));
form('new-topic', () => void act(async send => {
  await send('POST', 'topics', { title: value('new-title'), goal: value('new-goal'), deliverable: value('new-deliverable'),
    premises: premises('new-premises'), auto_config: { max_rounds: $('new-rounds').valueAsNumber,
      max_chars: $('new-chars').valueAsNumber, auto_loop: $('new-loop').checked } });
  $('new-topic').reset();
  $('new-topic').closest('details').open = false;
}, '已创建并切换话题'));
for (const id of ['premises', 'phase']) $(id).addEventListener('input', () => { charterDirty = true; });
form('charter', () => void act(async send => {
  await send('PATCH', `topics/${pathId(snapshot.topic.topic_id)}`, { premises: premises('premises'), phase: value('phase') });
  charterDirty = false;
}, '已保存前提与阶段'));
const turnRequest = topicId => ({ topic_id: topicId, assignee: value('assignee'), focus_instruction: value('focus') });
click('enter-debate', () => {
  void act(async send => {
    const topicId = snapshot.topic.topic_id;
    const focus = value('focus').trim();
    await send('PATCH', `topics/${pathId(topicId)}`, { premises: premises('premises') });
    charterDirty = false;
    await send('POST', 'loop/start', {
      topic_id: topicId,
      first_seat: value('assignee'),
      ...(focus ? { focus_instruction: focus } : {}),
    });
  }, '已锁定前提并启动自动流转');
});
form('approve-form', () => void act(async send => {
  const topicId = snapshot.topic.topic_id;
  await send('POST', `topics/${pathId(topicId)}/approve`, { note: value('approve-note').trim() });
  $('approve-form').reset();
}, '已记录执行范围审批，可交由指挥官落地执行'));
form('dispatch', () => void act(send => send('POST', 'turns', turnRequest(snapshot.topic.topic_id)), '已排队，等待网页桥接派发'));
$('turns').addEventListener('change', renderTurn);
for (const [id, done] of [['nudge', '已提交催促请求'], ['publish', '已发布草稿到公共讨论'], ['cancel', '已取消回合']]) {
  click(id, () => void act(send => send('POST', `turns/${pathId(currentTurn().turn_id)}/${id}`), done));
}
form('rescue', () => void act(async send => {
  const { assignee, turn_id, dispatch_nonce } = currentTurn();
  await send('POST', 'bridge/capture', { seat: assignee, turn_id, dispatch_nonce, content: value('rescue-content'), manual: true });
  $('rescue').reset();
}, '已补录草稿，等待发布'));
for (const name of ['public', 'meta']) {
  click(`${name}-tab`, () => setChannel(name));
  $(`${name}-tab`).addEventListener('keydown', event => {
    if (!['ArrowRight', 'ArrowLeft', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const next = event.key === 'Home' ? 'public' : event.key === 'End' ? 'meta' : name === 'public' ? 'meta' : 'public';
    setChannel(next);
    $(`${next}-tab`).focus();
  });
}
$('message').addEventListener('input', () => {
  drafts[channel] = value('message');
  draftReqIds[channel] = null;
});
form('composer', () => {
  const target = channel;
  void act(async send => {
    const content = value('message');
    draftReqIds[target] ??= `ui-${crypto.randomUUID()}`;
    const request_id = draftReqIds[target];
    await send('POST', 'messages', { topic_id: snapshot.topic.topic_id, channel: target, content, request_id });
    if (drafts[target] === content) {
      drafts[target] = '';
      draftReqIds[target] = null;
      if (target === channel) $('message').value = '';
    }
  }, target === 'public' ? '已发送到公共讨论' : '已发送给指挥官（Meta）');
});
click('close-replacement', () => $('replacement').close());
form('replace-form', () => void act(async send => {
  await send('POST', `messages/${replacement}/supersede`, { new_content: value('replacement-content') });
  $('replacement').close();
}, '已发布替代版本'));

const saved = localStorage.getItem(tokenKey);
if (saved) unlock(saved);
</script>
</body>
</html>
'''
