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

function parseHttpUrl(raw) {
  const text = String(raw || "").trim();
  if (!text || !URL.canParse(text)) return null;
  const parsed = new URL(text);
  return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed : null;
}

function scanBalancedUrl(str, start) {
  let i = start;
  let depth = 0;
  while (i < str.length) {
    const ch = str[i];
    if (/[\s<>"'\u3000-\u303F\uFF00-\uFFEF\u2018-\u201F]/.test(ch)) break;
    if (ch === "(") {
      depth += 1;
    } else if (ch === ")") {
      if (depth === 0) break;
      depth -= 1;
    }
    i += 1;
  }
  return { url: str.slice(start, i), end: i, balanced: depth === 0 };
}

function extractGeminiSearchCitation(q, cleanLabel) {
  // 1. Explicit Markdown link embedded inside Google search query (e.g. ...，[原文链接](https://...))
  let pos = 0;
  while (pos < q.length) {
    const open = q.indexOf("[", pos);
    if (open === -1) break;
    const mid = q.indexOf("](", open + 1);
    if (mid === -1) break;
    const after = mid + 2;
    if (q.startsWith("https://", after) || q.startsWith("http://", after)) {
      const { url, end, balanced } = scanBalancedUrl(q, after);
      if (balanced && q[end] === ")" && parseHttpUrl(url)) {
        const cleanedTitle = `${q.slice(0, open)} ${q.slice(end + 1)}`
          .replace(/[，,。.;；:：\s]+$/g, "")
          .replace(/\s+/g, " ")
          .trim();
        return { embeddedUrl: url, title: cleanedTitle };
      }
    }
    pos = open + 1;
  }

  // 2. Footnote-style citation (^1 / 1) carrying a standalone URL (never rewrite search operators or unclosed markdown links)
  if (/^\^?\d{1,3}$/.test(cleanLabel)) {
    const idx = q.search(/https?:\/\//);
    if (idx !== -1) {
      const prefix = q.slice(0, idx);
      if (!/(?:^|\s)[a-z]+:$/i.test(prefix) && !prefix.endsWith("](")) {
        const { url, end, balanced } = scanBalancedUrl(q, idx);
        const trimmedUrl = url.replace(/[.,;:!?'"`]+$/, "");
        if (balanced && parseHttpUrl(trimmedUrl)) {
          const cleanedTitle = `${prefix} ${q.slice(end)}`
            .replace(/[，,。.;；:：\s]+$/g, "")
            .replace(/\s+/g, " ")
            .trim();
          return { embeddedUrl: trimmedUrl, title: cleanedTitle };
        }
      }
    }
  }
  return { embeddedUrl: "", title: q.replace(/\s+/g, " ").trim() };
}

export function unwrapLinkInfo(label, rawHref, rawTitle = "") {
  const cleanLabel = String(label || "").replace(/\s+/g, " ").trim();
  let title = String(rawTitle || "").replace(/\s+/g, " ").trim();
  let parsed = parseHttpUrl(rawHref);
  if (!parsed) return null;

  const isGoogleHost = host => host === "www.google.com" || host === "google.com";
  if (isGoogleHost(parsed.hostname.toLowerCase()) && parsed.pathname === "/url") {
    const inner = parseHttpUrl(parsed.searchParams.get("q") || parsed.searchParams.get("url"));
    if (inner) parsed = inner;
  }
  if (isGoogleHost(parsed.hostname.toLowerCase()) && parsed.pathname === "/search") {
    const q = (parsed.searchParams.get("q") || "").trim();
    if (q) {
      const { embeddedUrl, title: extractedTitle } = extractGeminiSearchCitation(q, cleanLabel);
      if (extractedTitle && !title) title = extractedTitle;
      const inner = parseHttpUrl(embeddedUrl);
      if (inner) {
        parsed = inner;
      } else if (/^\^?\d{1,3}$/.test(cleanLabel) && parsed.href.length > 260 && extractedTitle) {
        parsed = new URL(`https://www.google.com/search?q=${encodeURIComponent(extractedTitle.slice(0, 120))}`);
      }
    }
  }
  return { label: cleanLabel, url: parsed.href, title };
}

export function normalizeCapturedLink(label, rawHref, rawTitle = "") {
  const info = unwrapLinkInfo(label, rawHref, rawTitle);
  if (!info) return String(label || "").trim();
  if (!info.label) return "";
  const safeUrl = info.url.replace(/\(/g, "%28").replace(/\)/g, "%29");
  const safeLabel = info.label.replace(/\\/g, "\\\\").replace(/\[/g, "\\[").replace(/\]/g, "\\]");
  if (info.label === info.url && !info.title) return safeUrl;
  if (info.title && info.title !== info.label && info.title !== info.url) {
    const safeTitle = info.title.replace(/\\/g, "\\\\").replace(/"/g, "'").slice(0, 180);
    return `[${safeLabel}](${safeUrl} "${safeTitle}")`;
  }
  return `[${safeLabel}](${safeUrl})`;
}
