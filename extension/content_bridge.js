(() => {
  // A classic isolated-world content script. The shared module contains only pure helpers.
  const core = import(chrome.runtime.getURL("bridge_core.js"));
  const configs = {
    chatgpt: {
      composer: ["#prompt-textarea", 'div.ProseMirror[contenteditable="true"]', "textarea[data-id]",
        'form [contenteditable="true"]', 'main [contenteditable="true"]'],
      send: ['button[data-testid="send-button"]',
        '#composer-submit-button:not([data-testid="stop-button"]):not([aria-label*="Stop"]):not([aria-label*="停止"]):not([aria-label*="Voice"]):not([aria-label*="语音"]):not([aria-label*="Dictate"]):not([aria-label*="听写"])',
        'button[aria-label*="Send prompt"]', 'button[aria-label*="发送提示"]',
        'button[aria-label="Send message"]', 'button[aria-label="发送消息"]', 'button[aria-label="发送"]',
        'form button[type="submit"]:not([data-testid="stop-button"]):not([aria-label*="Stop"]):not([aria-label*="停止"]):not([aria-label*="Voice"]):not([aria-label*="语音"]):not([aria-label*="Dictate"]):not([aria-label*="听写"])'],
      assistant: [
        '[data-message-author-role="assistant"]',
        'article[data-turn="assistant"]',
        'section[data-turn="assistant"]',
        '[data-turn="assistant"]',
        'article[data-testid^="conversation-turn-"]:not([data-turn="user"])',
        '[data-testid^="conversation-turn-"]',
        '.agent-turn',
        '.markdown',
        '.prose',
      ],
      generating: 'button[data-testid="stop-button"], button[aria-label*="Stop"], button[aria-label*="停止"]',
      enter: '#prompt-textarea, div.ProseMirror[contenteditable="true"], textarea[data-id], form [contenteditable="true"], main [contenteditable="true"]',
    },
    gemini: {
      composer: ['rich-textarea [contenteditable="true"]', 'div.ql-editor[contenteditable="true"]',
        'div[role="textbox"][contenteditable="true"]'],
      send: ['button.send-button', 'button[aria-label="Send message"]', 'button[aria-label="Send"]',
        'button[aria-label="发送消息"]', 'button[aria-label="发送"]'],
      assistant: ['model-response', 'message-content'],
      generating: 'button[aria-label*="Stop"], button[aria-label*="停止"], .stop-icon',
      enter: 'rich-textarea [contenteditable="true"], div.ql-editor[contenteditable="true"], div[role="textbox"][contenteditable="true"]',
    },
  };
  const captcha = 'iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="challenges.cloudflare.com"], [data-sitekey], #challenge-form, #cf-challenge-running';
  const dialog = 'dialog[open], [role="alertdialog"], [role="dialog"], [aria-modal="true"]';
  const login = 'input[type="password"], form[action*="login"], form[action*="signin"]';
  const notices = '[role="alert"], [role="status"], [data-sonner-toast], mat-snack-bar-container, main h1, main h2';

  const visible = node => node.getClientRects().length > 0 && getComputedStyle(node).visibility === "visible";
  const findVisible = selector => [...document.querySelectorAll(selector)].find(visible);
  const first = selectors => {
    for (const selector of selectors) {
      const node = findVisible(selector);
      if (node) return node;
    }
    return null;
  };
  const editable = node => node && (node instanceof HTMLTextAreaElement ? !node.readOnly && !node.disabled : node.isContentEditable);
  const canEnter = (node, config) => node && node.matches(config.enter);
  const composerText = node => node instanceof HTMLTextAreaElement ? node.value : node.textContent;
  const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
  const fail = issue => ({ ok: false, issue });

  function queryAllDeep(selector, root = document) {
    const out = [];
    const visit = scope => {
      if (!scope?.querySelectorAll) return;
      for (const el of scope.querySelectorAll(selector)) out.push(el);
      if (scope.querySelectorAll) {
        for (const host of scope.querySelectorAll("*")) {
          if (host.shadowRoot) visit(host.shadowRoot);
        }
      }
    };
    visit(root);
    return out;
  }

  function assistantNodes(config) {
    for (const selector of config.assistant) {
      const nodes = queryAllDeep(selector).filter(node =>
        node.getAttribute?.("data-turn") !== "user"
        && node.getAttribute?.("data-message-author-role") !== "user"
        && !node.closest?.('[data-message-author-role="user"], [data-turn="user"], form')
        && !node.querySelector?.('[data-message-author-role="user"], [contenteditable="true"], textarea'));
      if (nodes.length) return nodes;
    }
    return [];
  }

  function findReplyByTurnTag(turnTag, helpers) {
    if (!turnTag || !document.body) return "";
    const tagRe = /\[TURN-\d{2}-[0-9A-F]{4}\]/g;
    // 1. Find the tightest visible element whose rendered innerText contains turnTag
    //    (works even when the tag is split across multiple inline spans).
    let deepest = null;
    for (const node of queryAllDeep("article, section, model-response, message-content, .markdown, .prose, div, p", document.body)) {
      if (!visible(node) || node.closest?.('[contenteditable="true"], textarea, form')) continue;
      if (node.querySelector?.('[contenteditable="true"], textarea, form')) continue;
      const txt = node.innerText || "";
      if (!txt.includes(turnTag) || txt.includes("get_turn_packet")) continue;
      const tags = new Set(txt.match(tagRe) || []);
      if (tags.size > 1) continue;
      if (!deepest || (txt.length >= (deepest.innerText || "").length && txt.length < 32000)) {
        deepest = node;
      }
    }
    if (deepest) return extractMarkdown(deepest, helpers);

    // 2. Final zero-selector fallback: slice directly from document.body.innerText starting at turnTag.
    const full = document.body.innerText || "";
    const idx = full.lastIndexOf(turnTag);
    if (idx === -1) return "";
    let slice = full.slice(idx);
    for (const stopper of ["请调用 AI Salon", "请继续当前 AI Salon", "ChatGPT 可能会犯错", "ChatGPT can make mistakes", "Gemini 可能会显示不准确"]) {
      const cut = slice.indexOf(stopper);
      if (cut > turnTag.length) slice = slice.slice(0, cut);
    }
    const nextTag = slice.slice(turnTag.length).search(tagRe);
    if (nextTag !== -1) slice = slice.slice(0, turnTag.length + nextTag);
    return slice.trim();
  }

  const SKIP_TAGS = /^(button|svg|style|script|nav|noscript|footer|related-queries|suggested-prompts|message-actions|response-actions|sources-carousel|mat-chip-listbox|source-footnote-popover)$/;
  const SKIP_SELECTOR = '.sr-only, [data-test-id="related-queries"], .related-queries, .suggested-prompts, .follow-up-suggestions, .response-footer, .feedback-container';

  function wrapInline(inner, marker) {
    if (!inner || !inner.trim() || inner.includes("\n")) return inner || "";
    const lead = inner.match(/^\s*/)[0];
    const trail = inner.match(/\s*$/)[0];
    const body = inner.trim();
    if (body.startsWith(marker) && body.endsWith(marker)) return inner;
    return `${lead}${marker}${body}${marker}${trail}`;
  }

  const SALON_MARKER_RE = /^(?:\*{0,2})-{2,}\s*SALON\s*-{2,}(?:\*{0,2})$/i;

  function extractMarkdown(root, helpers) {
    const codeBlocks = [];
    const stashCode = block => {
      const token = `\u0000CODEBLOCK${codeBlocks.length}\u0000`;
      codeBlocks.push(block);
      return token;
    };

    const formatTable = tableNode => {
      const rows = [];
      const rowNodes = [...(tableNode.querySelectorAll?.("tr") || [])].filter(tr =>
        visible(tr) && tr.closest?.("table") === tableNode);
      for (const tr of rowNodes) {
        const cells = [...(tr.children || [])]
          .filter(c => c.nodeType === 1 && /^(th|td)$/i.test(c.tagName || "") && visible(c))
          .map(c => [...(c.childNodes || [])].map(child => walk(child, 0)).join("")
            .replace(/\s*\n+\s*/g, " ").replace(/\|/g, "\\|").trim());
        if (cells.some(Boolean)) rows.push(cells);
      }
      if (!rows.length) return "";
      const cols = Math.max(...rows.map(r => r.length));
      const pad = r => Array.from({ length: cols }, (_, idx) => r[idx] || "");
      const header = pad(rows[0]);
      const sep = header.map(() => "---");
      const lines = [
        `| ${header.join(" | ")} |`,
        `| ${sep.join(" | ")} |`,
        ...rows.slice(1).map(r => `| ${pad(r).join(" | ")} |`),
      ];
      return `\n\n${lines.join("\n")}\n\n`;
    };

    const walk = (node, depth = 0) => {
      if (!node) return "";
      if (node.nodeType === 3) return node.nodeValue || "";
      if (node.nodeType !== 1 || !visible(node)) return "";
      const tag = String(node.tagName || "").toLowerCase();
      if (SKIP_TAGS.test(tag) || node.matches?.(SKIP_SELECTOR)) return "";
      if (tag === "br") return "\n";
      if (tag === "hr") return "\n\n---\n\n";
      if (tag === "pre") {
        const code = node.querySelector?.("code");
        const lang = ((code?.className || "").match(/language-([a-z0-9_+-]+)/i) || [])[1] || "";
        const rawCode = (code ?? node).textContent.replace(/\n$/, "");
        return `\n\n${stashCode(`\`\`\`${lang}\n${rawCode}\n\`\`\``)}\n\n`;
      }
      if (tag === "code" && !node.closest?.("pre")) {
        const rawCode = node.textContent || "";
        return rawCode.includes("`") ? `\`\` ${rawCode} \`\`` : `\`${rawCode}\``;
      }
      if (tag === "table") return formatTable(node);
      if (tag === "a" && node.getAttribute?.("href")) {
        const label = (node.innerText || node.textContent || "").trim();
        const href = node.href || node.getAttribute("href");
        const title = node.getAttribute("title") || "";
        if (helpers?.normalizeCapturedLink) return helpers.normalizeCapturedLink(label, href, title);
        return label && label !== href ? `[${label}](${href})` : href;
      }
      if (tag === "ul" || tag === "ol") {
        const items = [...(node.children || [])].filter(c => c.nodeType === 1 && String(c.tagName || "").toLowerCase() === "li" && visible(c));
        if (items.length) {
          const indent = "  ".repeat(depth);
          const contIndent = "  ".repeat(depth + 1);
          const startAttr = Number.parseInt(node.getAttribute?.("start") ?? "", 10);
          let nextNum = Number.isFinite(startAttr) ? startAttr : 1;
          const rendered = items.map(li => {
            let prefix = "- ";
            if (tag === "ol") {
              const liVal = Number.parseInt(li.getAttribute?.("value") ?? "", 10);
              const num = Number.isFinite(liVal) ? liVal : nextNum;
              prefix = `${num}. `;
              nextNum = num + 1;
            }
            const body = [...(li.childNodes || [])].map(child => walk(child, depth + 1)).join("")
              .replace(/\n{3,}/g, "\n\n").trim();
            if (!body) return "";
            const lines = body.split("\n");
            return `${indent}${prefix}${lines[0]}${lines.length > 1 ? "\n" + lines.slice(1).map(l => (!l.trim() ? "" : l.startsWith(contIndent) ? l : `${contIndent}${l.trimStart()}`)).join("\n") : ""}`;
          }).filter(Boolean).join("\n");
          return rendered ? (depth === 0 ? `\n\n${rendered}\n\n` : `\n${rendered}`) : "";
        }
      }
      const inner = [...(node.childNodes || [])].map(child => walk(child, depth)).join("");
      if (/^h[1-6]$/.test(tag)) {
        const heading = inner.replace(/\s*\n+\s*/g, " ").trim();
        if (!heading) return "";
        if (SALON_MARKER_RE.test(heading)) return "\n\n---SALON---\n\n";
        return `\n\n${"#".repeat(Number(tag[1]))} ${heading}\n\n`;
      }
      if (tag === "strong" || tag === "b") return wrapInline(inner, "**");
      if (tag === "em" || tag === "i") return wrapInline(inner, "*");
      if (tag === "del" || tag === "s") return wrapInline(inner, "~~");
      if (tag === "blockquote") {
        const quoted = inner.trim().split("\n").map(line => `> ${line}`).join("\n");
        return quoted ? `\n\n${quoted}\n\n` : "";
      }
      if (tag === "p") return inner.trim() ? `\n\n${inner.trim()}\n\n` : "";
      if (tag === "div" || tag === "li" || tag === "tr") return inner ? `${inner}\n` : "";
      return inner;
    };
    const cleaned = walk(root, 0).replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
    const md = cleaned.replace(/\u0000CODEBLOCK(\d+)\u0000/g, (_, idx) => codeBlocks[Number(idx)] ?? "");
    return md || root.innerText;
  }

  function assistantText(node, helpers) {
    // Gemini can expose both a message-content wrapper and its .markdown child.
    // ChatGPT articles can wrap tool-call headers around the actual .markdown reply.
    let body = node;
    if (node.matches?.("model-response")) {
      body = node.querySelector("message-content") ?? node.querySelector(".markdown");
    } else if (node.matches?.("article, .agent-turn, [data-testid^='conversation-turn-']")) {
      body = node.querySelector('[data-message-author-role="assistant"] .markdown')
        ?? node.querySelector('[data-message-author-role="assistant"]')
        ?? node.querySelector(".markdown")
        ?? node;
    }
    return body && visible(body) ? extractMarkdown(body, helpers) : "";
  }

  function hasConfirmModal(helpers) {
    // Only flag modals whose own text explicitly asks for tool/connector confirmation or approval
    // AND present an interactive button — ignore benign ChatGPT/Gemini popovers and activity drawers.
    const dialogs = [...document.querySelectorAll(dialog)].filter(visible);
    return dialogs.some(node => Boolean(node.querySelector?.("button")) && helpers.isConfirmationText(node.innerText));
  }

  function blocker(helpers, composer) {
    // Inspect site notices, not arbitrary discussion text (which may itself discuss CAPTCHAs or permissions).
    const bodyText = composer ? [...document.querySelectorAll(notices)].filter(visible)
      .filter(node => !node.closest('[data-message-author-role], model-response, message-content'))
      .map(node => node.innerText).join("\n") : document.body.innerText;
    return helpers.detectBlockerState({ url: location.href, bodyText,
      hasCaptchaNode: Boolean(findVisible(captcha)), hasConfirmDialog: hasConfirmModal(helpers),
      hasLoginForm: Boolean(findVisible(login)) });
  }

  function health(helpers, seat) {
    const config = configs[seat];
    const composer = first(config.composer);
    const issue = blocker(helpers, composer);
    if (issue) return { health_ok: false, health_detail: issue };
    const nodes = assistantNodes(config);
    const result = helpers.validateBindingHealth({ seat, composerFound: Boolean(editable(composer)),
      sendButtonFound: Boolean(first(config.send) || canEnter(composer, config)),
      assistantCount: nodes.length });
    return { ...result, assistant_count: nodes.length };
  }

  function writePrompt(composer, prompt) {
    composer.focus();
    if (composer instanceof HTMLTextAreaElement) {
      const { set } = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value");
      set.call(composer, prompt);
      composer.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, inputType: "insertText", data: prompt }));
      return;
    }
    if (typeof window !== "undefined" && typeof window.getSelection === "function" && typeof document.createRange === "function") {
      const selection = window.getSelection();
      if (selection) {
        const range = document.createRange();
        range.selectNodeContents(composer);
        selection.removeAllRanges();
        selection.addRange(range);
      }
    }
    if (typeof document.execCommand === "function") {
      document.execCommand("insertText", false, prompt);
    }
    if (composerText(composer).trim() !== prompt.trim()) {
      composer.textContent = prompt;
      composer.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, inputType: "insertText", data: prompt }));
    }
  }

  async function sendPrompt(helpers, config, prompt, conversation) {
    // Wait calmly if the page is still finishing a prior reply instead of throwing an immediate error.
    for (let waited = 0; waited < 90 && findVisible(config.generating); waited += 1) {
      await delay(1000);
    }
    const composer = first(config.composer);
    const gate = blocker(helpers, composer);
    if (gate) return fail(gate);
    if (!editable(composer)) return fail("未找到可用的网页输入框");
    if (!first(config.send) && !canEnter(composer, config)) return fail("未找到网页发送方式");
    if (findVisible(config.generating)) return fail("网页持续生成超过 90 秒仍未结束，请查看网页");
    if (composerText(composer).trim()) return fail("输入框中有未发送的内容，未覆盖");

    writePrompt(composer, prompt);
    for (let attempt = 0; attempt <= 12; attempt += 1) {
      const issue = blocker(helpers, composer);
      if (issue) return fail(issue);
      if (conversation.href !== location.href || first(config.composer) !== composer ||
          !editable(composer) || composerText(composer).trim() !== prompt.trim() || findVisible(config.generating)) {
        return fail("网页会话或输入框已变化，未发送触发语");
      }
      const send = first(config.send);
      if (send && !send.disabled && send.getAttribute("aria-disabled") !== "true") {
        const baseline = assistantNodes(config);
        send.click();
        return { ok: true, baseline };
      }
      if (attempt === 12 && !send && canEnter(composer, config)) {
        const baseline = assistantNodes(config);
        composer.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", bubbles: true, cancelable: true }));
        return { ok: true, baseline };
      }
      if (attempt < 12) await delay(100);
    }
    return fail("网页发送按钮未启用，未发送触发语");
  }

  async function dispatch(helpers, { seat, prompt, tabUrl, turn_tag, timeoutMs }, run) {
    const config = configs[seat];
    const initial = new URL(location.href);
    const startedFromHome = helpers.isBlankHomeUrl(tabUrl, seat);
    let conversation = initial;
    if (!helpers.sameConversation(new URL(tabUrl), conversation, seat, false)) {
      return fail("网页已切换会话，未发送触发语");
    }
    const sent = await sendPrompt(helpers, config, prompt, conversation);
    if (!sent.ok) return sent;
    let baselineCount = sent.baseline.length;
    let deadline = performance.now() + timeoutMs;
    const hardDeadline = performance.now() + Math.max(timeoutMs * 2, 480000);
    let progress = { lastText: "", stableTicks: 0 };
    let confirmTicks = 0;
    while (performance.now() < Math.min(deadline, hardDeadline)) {
      await delay(1000);
      const current = new URL(location.href);
      const nodes = assistantNodes(config);
      const migrationMode = startedFromHome ? "from_home" : true;
      if (!helpers.sameConversation(startedFromHome ? initial : conversation, current, seat, migrationMode)
          || nodes.length < baselineCount) {
        return fail("网页会话或历史回复已变化，未采集草稿");
      }
      conversation = current;
      const isGenerating = Boolean(findVisible(config.generating));
      const prevText = progress.lastText;
      let currentMessages = nodes.map(node => assistantText(node, helpers));
      let effectiveBaseline = baselineCount;
      // Selector-independent fallback: if the unique turn tag is visibly rendered on page, capture its container directly.
      if (!currentMessages.slice(baselineCount).some(t => t.trim() !== "")) {
        const tagText = findReplyByTurnTag(turn_tag, helpers);
        if (tagText) {
          currentMessages = [tagText];
          effectiveBaseline = 0;
        }
      }
      progress = helpers.evaluateCaptureProgress({ baselineCount: effectiveBaseline,
        currentMessages, isGenerating,
        lastText: progress.lastText, stableTicks: progress.stableTicks, requiredStableTicks: 3, turnTag: turn_tag });
      const activelyStreaming = isGenerating || progress.lastText !== prevText;
      if (activelyStreaming) {
        // Keep the idle deadline fresh while the model is visibly producing output.
        deadline = Math.max(deadline, performance.now() + 90000);
      }
      const issue = blocker(helpers, first(config.composer));
      if (issue) {
        const isConfirm = issue.includes("人工确认");
        if (!isConfirm) return fail(issue);
        confirmTicks = activelyStreaming ? 0 : confirmTicks + 1;
        if (confirmTicks >= 15) return fail(issue);
      } else {
        confirmTicks = 0;
      }
      if (performance.now() >= Math.min(deadline, hardDeadline)) break;
      if (run.nudge !== undefined && !isGenerating && !issue) {
        const prompt = run.nudge;
        run.nudge = undefined;
        const nudged = await sendPrompt(helpers, config, prompt, conversation);
        if (!nudged.ok) return nudged;
        baselineCount = nudged.baseline.length;
        progress = { lastText: "", stableTicks: 0 };
        confirmTicks = 0;
        continue;
      }
      if (progress.state === "ready") return { ok: true, content: progress.content };
    }
    return fail("网页回复超时或未完成生成");
  }

  let active;
  async function handle(message) {
    const helpers = await core;
    const seat = helpers.detectSeatFromUrl(location.href);
    if (!seat || seat !== message.seat) {
      const issue = "网页与绑定的席位不匹配";
      return message.type === "HEALTH_CHECK" ? { health_ok: false, health_detail: issue } : { ok: false, issue };
    }
    if (message.type === "HEALTH_CHECK") return health(helpers, seat);
    if (message.type === "SCAN_EXISTING_REPLY") {
      const config = configs[seat];
      if (findVisible(config.generating)) return { ok: false, generating: true };
      const tags = Array.isArray(message.turn_tags) ? message.turn_tags : [];
      for (const tag of tags) {
        const text = findReplyByTurnTag(tag, helpers);
        if (text && text.includes(tag) && text.trim().length > tag.length + 10) {
          return { ok: true, turn_tag: tag, content: text };
        }
      }
      return { ok: false };
    }
    if (message.type === "RECOVER_BY_TAG") {
      const config = configs[seat];
      if (findVisible(config.generating)) return { ok: false, generating: true };
      const text = findReplyByTurnTag(message.turn_tag, helpers);
      if (text && text.includes(message.turn_tag)) return { ok: true, content: text };
      const nodes = assistantNodes(config);
      const found = nodes.map(node => assistantText(node, helpers)).findLast(t => t.includes(message.turn_tag));
      return found ? { ok: true, content: found } : { ok: false };
    }
    if (message.type === "NUDGE_TURN") {
      if (active?.turnId !== message.turn_id) return fail("当前网页没有匹配的进行中回合，催促未送达");
      // The capture loop alone writes the composer and advances its baseline.
      active.nudge = message.prompt;
      return { ok: true };
    }
    if (active) return fail("该网页仍在处理上一条触发语");
    active = { turnId: message.turn_id };
    try {
      return await dispatch(helpers, message, active);
    } finally {
      active = undefined;
    }
  }

  chrome.runtime.onMessage.addListener((message, sender, respond) => {
    if (sender.id !== chrome.runtime.id || sender.tab ||
        !["HEALTH_CHECK", "DISPATCH_TURN", "NUDGE_TURN", "RECOVER_BY_TAG", "SCAN_EXISTING_REPLY"].includes(message.type)) return;
    void handle(message).then(respond);
    return true;
  });
})();
