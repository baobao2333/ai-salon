(() => {
  // A classic isolated-world content script. The shared module contains only pure helpers.
  const core = import(chrome.runtime.getURL("bridge_core.js"));
  const configs = {
    chatgpt: {
      composer: ["#prompt-textarea", "textarea[data-id]", 'main [contenteditable="true"]'],
      send: ['button[data-testid="send-button"]', '#composer-submit-button[aria-label="Send prompt"]',
        'button[aria-label="Send message"]', 'button[aria-label="发送消息"]', 'button[aria-label="发送"]'],
      assistant: ['[data-message-author-role="assistant"]'],
      generating: 'button[data-testid="stop-button"], #composer-submit-button[aria-label*="Stop"], button[aria-label^="Stop generating"], button[aria-label="Stop"], button[aria-label*="停止"]',
      enter: '#prompt-textarea, textarea[data-id]',
    },
    gemini: {
      composer: ['rich-textarea [contenteditable="true"]', 'div.ql-editor[contenteditable="true"]',
        'div[role="textbox"][contenteditable="true"]'],
      send: ['button.send-button', 'button[aria-label="Send message"]', 'button[aria-label="Send"]',
        'button[aria-label="发送消息"]', 'button[aria-label="发送"]'],
      assistant: ['model-response', 'message-content'],
      generating: 'button[aria-label*="Stop"], button[aria-label*="停止"], .stop-icon',
      enter: 'rich-textarea [contenteditable="true"], div.ql-editor[contenteditable="true"]',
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

  function assistantNodes(config) {
    for (const selector of config.assistant) {
      const nodes = [...document.querySelectorAll(selector)];
      if (nodes.length) return nodes;
    }
    return [];
  }

  function assistantText(node) {
    // Gemini can expose both a message-content wrapper and its .markdown child. Count the response once.
    const body = node.matches("model-response") ? node.querySelector("message-content") ?? node.querySelector(".markdown") : node;
    return body && visible(body) ? body.innerText : "";
  }

  function blocker(helpers, composer) {
    // Inspect site notices, not arbitrary discussion text (which may itself discuss CAPTCHAs or permissions).
    const bodyText = composer ? [...document.querySelectorAll(notices)].filter(visible)
      .filter(node => !node.closest('[data-message-author-role], model-response, message-content'))
      .map(node => node.innerText).join("\n") : document.body.innerText;
    return helpers.detectBlockerState({ url: location.href, bodyText,
      hasCaptchaNode: Boolean(findVisible(captcha)), hasConfirmDialog: Boolean(findVisible(dialog)),
      hasLoginForm: Boolean(findVisible(login)) });
  }

  function health(helpers, seat) {
    const config = configs[seat];
    const composer = first(config.composer);
    const issue = blocker(helpers, composer);
    if (issue) return { health_ok: false, health_detail: issue };
    return helpers.validateBindingHealth({ seat, composerFound: Boolean(editable(composer)),
      sendButtonFound: Boolean(first(config.send) || canEnter(composer, config)),
      assistantCount: assistantNodes(config).length });
  }

  function writePrompt(composer, prompt) {
    composer.focus();
    if (composer instanceof HTMLTextAreaElement) {
      const { set } = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value");
      set.call(composer, prompt);
    } else {
      composer.textContent = prompt;
    }
    composer.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, inputType: "insertText", data: prompt }));
  }

  function sameConversation(before, after, seat) {
    if (before.origin !== after.origin) return false;
    if (before.pathname === after.pathname) return true;
    // The official sites assign a conversation URL when the first prompt is sent.
    return seat === "chatgpt"
      ? before.pathname === "/" && /^\/c\/[^/]+\/?$/.test(after.pathname)
      : /^\/app\/?$/.test(before.pathname) && /^\/app\/[^/]+\/?$/.test(after.pathname);
  }

  async function dispatch(helpers, { seat, prompt, turn_tag, timeoutMs }) {
    const config = configs[seat];
    const composer = first(config.composer);
    const fail = issue => ({ ok: false, issue });
    const gate = blocker(helpers, composer);
    if (gate) return fail(gate);
    if (!editable(composer)) return fail("未找到可用的网页输入框");
    if (!first(config.send) && !canEnter(composer, config)) return fail("未找到网页发送方式");
    if (findVisible(config.generating)) return fail("网页正在生成，请等待当前回复结束");
    if (composerText(composer).trim()) return fail("输入框中有未发送的内容，未覆盖");

    let conversation = new URL(location.href);
    writePrompt(composer, prompt);
    let baseline;
    for (let attempt = 0; attempt <= 12; attempt += 1) {
      const issue = blocker(helpers, composer);
      if (issue) return fail(issue);
      if (conversation.href !== location.href || first(config.composer) !== composer ||
          !editable(composer) || composerText(composer) !== prompt || findVisible(config.generating)) {
        return fail("网页会话或输入框已变化，未发送触发语");
      }
      const send = first(config.send);
      if (send && !send.disabled && send.getAttribute("aria-disabled") !== "true") {
        baseline = assistantNodes(config);
        send.click();
        break;
      }
      if (attempt === 12 && !send && canEnter(composer, config)) {
        baseline = assistantNodes(config);
        composer.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", bubbles: true, cancelable: true }));
        break;
      }
      if (attempt < 12) await delay(100);
    }
    if (!baseline) return fail("网页发送按钮未启用，未发送触发语");

    const deadline = performance.now() + timeoutMs;
    let progress = { lastText: "", stableTicks: 0 };
    while (performance.now() < deadline) {
      await delay(1000);
      const issue = blocker(helpers, first(config.composer));
      if (issue) return fail(issue);
      if (performance.now() >= deadline) break;
      const current = new URL(location.href);
      const nodes = assistantNodes(config);
      if (!sameConversation(conversation, current, seat) || baseline.some((node, index) => nodes[index] !== node)) {
        return fail("网页会话或历史回复已变化，未采集草稿");
      }
      conversation = current;
      progress = helpers.evaluateCaptureProgress({ baselineCount: baseline.length,
        currentMessages: nodes.map(assistantText), isGenerating: Boolean(findVisible(config.generating)),
        lastText: progress.lastText, stableTicks: progress.stableTicks, requiredStableTicks: 3, turnTag: turn_tag });
      if (progress.state === "ready") return { ok: true, content: progress.content };
    }
    return fail("网页回复超时或未完成生成");
  }

  let busy = false;
  async function handle(message) {
    const helpers = await core;
    const seat = helpers.detectSeatFromUrl(location.href);
    if (!seat || seat !== message.seat) {
      const issue = "网页与绑定的席位不匹配";
      return message.type === "HEALTH_CHECK" ? { health_ok: false, health_detail: issue } : { ok: false, issue };
    }
    if (message.type === "HEALTH_CHECK") return health(helpers, seat);
    if (busy) return { ok: false, issue: "该网页仍在处理上一条触发语" };
    busy = true;
    try {
      return await dispatch(helpers, message);
    } finally {
      busy = false;
    }
  }

  chrome.runtime.onMessage.addListener((message, sender, respond) => {
    if (sender.id !== chrome.runtime.id || sender.tab || !["HEALTH_CHECK", "DISPATCH_TURN"].includes(message.type)) return;
    void handle(message).then(respond);
    return true;
  });
})();
