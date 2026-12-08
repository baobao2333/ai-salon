export function detectSeatFromUrl(url) {
  if (!URL.canParse(url)) return null;
  const { protocol, hostname, port, username, password } = new URL(url);
  if (protocol !== "https:" || port || username || password) return null;
  if (hostname === "chatgpt.com" || hostname === "chatgpt.openai.com") return "chatgpt";
  return hostname === "gemini.google.com" ? "gemini" : null;
}

export function isBlankHomeUrl(url, seat) {
  if (!URL.canParse(url)) return false;
  const path = new URL(url).pathname.replace(/\/$/, "");
  return seat === "chatgpt" ? path === "" : seat === "gemini" && path === "/app";
}

export function sameConversation(before, after, seat, allowMigration) {
  if (before.origin !== after.origin) return false;
  const from = before.pathname.replace(/\/$/, "");
  const to = after.pathname.replace(/\/$/, "");
  if (from === to) return true;
  if (!allowMigration) return false;
  const isThread = seat === "chatgpt" ? /^\/c\/[^/]+$/.test(to) : /^\/app\/[^/]+$/.test(to);
  // First-turn chats can jump from home to an optimistic thread ID and then to the final thread ID.
  if (allowMigration === "from_home") return isThread;
  return (seat === "chatgpt" ? from === "" : from === "/app") && isThread;
}

export function normalizeAdminUrl(raw) {
  // Match the literal origin before URL parsing can canonicalize aliases, paths or credentials.
  const match = /^http:\/\/(127\.0\.0\.1|localhost):([0-9]{1,5})\/?$/i.exec(raw.trim());
  if (!match || Number(match[2]) < 1 || Number(match[2]) > 65535) return null;
  return `http://${match[1].toLowerCase()}:${Number(match[2])}`;
}

export function buildTriggerText({ prompt }, prefix) {
  const mention = prefix.trim();
  return !mention || prompt === mention || (prompt.startsWith(mention) && /^\s/.test(prompt.slice(mention.length)))
    ? prompt : `${mention} ${prompt}`;
}

const HUMAN_CHECK = /captcha|cloudflare turnstile|verify (?:that )?you (?:are|'re) human|checking (?:your browser|if the site connection is secure)|人机验证|验证您?是人类|验证你是人类/i;
const LOGIN_WALL = /(?:please )?(?:log|sign) ?in (?:again|to continue|to use)|session (?:has )?expired|登录已过期|会话已过期|请重新登录|登录后继续/i;
const RATE_LIMIT = /rate limit|too many requests|(?:reached|hit) (?:your|the) [^\n.]{0,40}\blimit\b|usage limit reached|请求过于频繁|达到(?:了)?(?:使用|消息|请求)上限|用量上限/i;
const CONFIRMATION = /(?:confirm|allow|approve) (?:the )?(?:tool|connector|app|action|MCP)|\b(?:MCP|tool|connector)\b.{0,24}\b(?:confirmation|permission|approval)\b|(?:MCP|工具|连接器).{0,16}(?:确认|授权|允许)|(?:确认|允许).{0,12}(?:调用|运行|执行).{0,12}(?:工具|连接器|MCP)/i;

export function isConfirmationText(text) {
  return CONFIRMATION.test(String(text || ""));
}

export function detectBlockerState({ url, bodyText, hasCaptchaNode, hasConfirmDialog, hasLoginForm }) {
  if (hasCaptchaNode || HUMAN_CHECK.test(bodyText)) return "网页要求人机验证，请手动完成";
  const path = URL.canParse(url) ? new URL(url).pathname : "";
  if (hasLoginForm || /^\/(?:auth\/)?(?:login|log-in|signin|sign-in)(?:\/|$)/i.test(path) || LOGIN_WALL.test(bodyText)) {
    return "网页要求登录或登录已过期，请手动处理";
  }
  if (RATE_LIMIT.test(bodyText)) return "网页触发使用频率限制，请稍后手动处理";
  if (hasConfirmDialog || CONFIRMATION.test(bodyText)) return "网页有待人工确认的弹窗（可能是工具授权）";
  return null;
}

export function evaluateCaptureProgress({ baselineCount, currentMessages, isGenerating, lastText,
  stableTicks, requiredStableTicks, turnTag }) {
  const candidate = currentMessages.slice(baselineCount).findLast(text => text.trim() !== "") ?? "";
  if (isGenerating) return { state: "generating", lastText: candidate, stableTicks: 0 };
  const ticks = candidate && candidate === lastText ? stableTicks + 1 : 0;
  if (candidate && ticks >= requiredStableTicks) {
    return { state: "ready", lastText: candidate, stableTicks: ticks, content: candidate,
      hasTurnTag: candidate.includes(turnTag) };
  }
  return { state: "waiting", lastText: candidate, stableTicks: ticks };
}

export function validateBindingHealth({ seat, composerFound, sendButtonFound, assistantCount }) {
  if (!composerFound) return { health_ok: false, health_detail: `${seat} 未找到输入框` };
  if (!sendButtonFound) return { health_ok: false, health_detail: `${seat} 未找到发送方式` };
  return { health_ok: true, health_detail: `网页就绪，已有 ${assistantCount} 条助手回复` };
}
