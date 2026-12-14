const chatMessages = document.getElementById("chat-messages");
const welcomeScreen = document.getElementById("welcome-screen");
const chatForm = document.getElementById("chat-form");
const userInput = document.getElementById("user-input");
const sendBtn = document.getElementById("send-btn");
const newChatBtn = document.getElementById("new-chat-btn");
const liveNavBtn = document.getElementById("live-nav-btn");
const appLayout = document.getElementById("app-layout");
const sidebar = document.getElementById("sidebar");
const sidebarBackdrop = document.getElementById("sidebar-backdrop");
const sidebarToggleBtn = document.getElementById("sidebar-toggle-btn");
const sidebarNewChatBtn = document.getElementById("sidebar-new-chat-btn");
const chatListEl = document.getElementById("chat-list");
const micBtn = document.getElementById("mic-btn");
const voiceModeSelect = document.getElementById("voice-mode-select");
const webSearchBtn = document.getElementById("web-search-btn");
const voiceStatus = document.getElementById("voice-status");
const toastEl = document.getElementById("toast");
const attachWrap = document.getElementById("attach-wrap");
const attachBtn = document.getElementById("attach-btn");
const attachMenu = document.getElementById("attach-menu");
const attachmentPreview = document.getElementById("attachment-preview");
const photoInput = document.getElementById("photo-input");
const videoInput = document.getElementById("video-input");
const fileInput = document.getElementById("file-input");
const avatarInput = document.getElementById("avatar-input");

const AVATAR_STORAGE_KEY = "spark_user_avatar";

let conversationHistory = [];
let currentChatId = null;
let savedChats = [];
let activeController = null;
let isStreaming = false;

let mediaRecorder = null;
let mediaStream = null;
let audioChunks = [];
let isRecording = false;
let isTranscribing = false;
let discardRecording = false;
let recordingTimerInterval = null;
let recordingSeconds = 0;
let transcribeController = null;
let statusClearTimer = null;
let toastTimer = null;

let activeSpeakBtn = null;
let activeAudio = null;
let activeAudioUrl = null;
let activeAudioController = null;

let pendingAttachment = null;
let sentMediaUrls = [];
let webSearchMode = "auto";

function autoResizeInput() {
  userInput.style.height = "auto";
  userInput.style.height = `${Math.min(userInput.scrollHeight, 200)}px`;
}

function scrollToBottom() {
  chatMessages.scrollTop = chatMessages.scrollHeight;
}

function escapeHtml(text) {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function formatMessageText(text) {
  const escaped = escapeHtml(text);

  // Render fenced code blocks first, then inline formatting outside them.
  const parts = escaped.split(/```([\s\S]*?)```/g);
  return parts
    .map((part, index) => {
      if (index % 2 === 1) {
        const cleaned = part.replace(/^[a-zA-Z0-9_-]+\n/, "");
        return `<pre><code>${cleaned}</code></pre>`;
      }
      return part
        .replace(/`([^`\n]+)`/g, "<code>$1</code>")
        .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
        .replace(/\n/g, "<br>");
    })
    .join("");
}

function getSavedAvatar() {
  try {
    return localStorage.getItem(AVATAR_STORAGE_KEY) || "";
  } catch (_) {
    return "";
  }
}

function renderAvatarContent(avatarEl) {
  const saved = getSavedAvatar();
  avatarEl.innerHTML = "";
  if (saved) {
    const img = document.createElement("img");
    img.src = saved;
    img.alt = "User avatar";
    avatarEl.appendChild(img);
  } else {
    avatarEl.textContent = "U";
  }
}

function refreshAllUserAvatars() {
  document.querySelectorAll(".user-avatar").forEach((el) => {
    renderAvatarContent(el);
  });
}

function createMessageBubble(role, text = "", extraClass = "", attachmentInfo = null) {
  if (welcomeScreen && welcomeScreen.parentElement) {
    welcomeScreen.remove();
  }

  const row = document.createElement("div");
  row.className = `message-row ${role}${extraClass ? ` ${extraClass}` : ""}`;

  const bubble = document.createElement("div");
  bubble.className = "bubble";

  if (role === "user") {
    if (attachmentInfo) {
      const mediaWrap = document.createElement("div");
      mediaWrap.className = "bubble-media";

      if (attachmentInfo.kind === "photo" && attachmentInfo.mediaUrl) {
        const img = document.createElement("img");
        img.src = attachmentInfo.mediaUrl;
        img.alt = attachmentInfo.name;
        mediaWrap.appendChild(img);
      } else if (attachmentInfo.kind === "video" && attachmentInfo.mediaUrl) {
        const video = document.createElement("video");
        video.src = attachmentInfo.mediaUrl;
        video.controls = true;
        video.playsInline = true;
        mediaWrap.appendChild(video);
      } else {
        const badge = document.createElement("div");
        badge.className = "bubble-file-badge";
        badge.textContent = attachmentInfo.label || `📄 ${attachmentInfo.name}`;
        mediaWrap.appendChild(badge);
      }
      bubble.appendChild(mediaWrap);
    }

    if (text) {
      const textEl = document.createElement("div");
      textEl.className = "bubble-text";
      textEl.textContent = text;
      bubble.appendChild(textEl);
    }

    const avatarEl = document.createElement("span");
    avatarEl.className = "user-avatar";
    renderAvatarContent(avatarEl);

    row.appendChild(bubble);
    row.appendChild(avatarEl);
  } else {
    bubble.innerHTML = formatMessageText(text);
    row.appendChild(bubble);
  }

  chatMessages.appendChild(row);
  scrollToBottom();
  return bubble;
}

const SEND_ARROW_ICON_SVG = `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 19V5M5 12l7-7 7 7" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"></path></svg>`;
const STOP_SQUARE_ICON_SVG = `<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor"></rect></svg>`;

function applyStaggeredLetters(el, labelText = null) {
  if (!el || el.tagName === "SELECT") return;
  let textEl = el.querySelector(".glow-pill-text");
  const raw = labelText !== null
    ? String(labelText)
    : (textEl ? textEl.textContent : el.textContent || "").trim();
  if (!raw) return;

  if (!textEl) {
    textEl = document.createElement("span");
    textEl.className = "glow-pill-text";
    Array.from(el.childNodes).forEach((node) => {
      if (node.nodeType === Node.TEXT_NODE) {
        node.remove();
      }
    });
    el.appendChild(textEl);
  }

  textEl.setAttribute("aria-label", raw);
  textEl.textContent = "";
  Array.from(raw).forEach((ch, index) => {
    const span = document.createElement("span");
    span.className = ch === " " ? "glow-char space" : "glow-char";
    span.style.setProperty("--char-index", String(index));
    span.setAttribute("aria-hidden", "true");
    span.textContent = ch === " " ? "\u00A0" : ch;
    textEl.appendChild(span);
  });
}

function ensureSheenPill(el, labelText = null, iconHtml = null) {
  if (!el) return;
  el.setAttribute("data-slot", "sheen-pill-button");

  let labelEl = el.querySelector('[data-layer="sheen-label"]');
  if (!labelEl) {
    const existingTextEl = el.querySelector(".sheen-label-text, .glow-pill-text");
    const existingSvg = el.querySelector("svg");
    const fallbackLabel = labelText !== null
      ? String(labelText)
      : (existingTextEl ? existingTextEl.textContent : el.textContent || "").trim();
    const resolvedIcon = iconHtml !== null ? iconHtml : (existingSvg ? existingSvg.outerHTML : "");

    el.innerHTML = "";
    const makeLayer = (name) => {
      const s = document.createElement("span");
      s.setAttribute("aria-hidden", "true");
      s.setAttribute("data-layer", name);
      return s;
    };
    const well = document.createElement("span");
    well.setAttribute("data-layer", "sheen-label-well");
    labelEl = document.createElement("span");
    labelEl.setAttribute("data-layer", "sheen-label");
    well.appendChild(labelEl);

    el.append(
      makeLayer("sheen-shade-veil"),
      makeLayer("sheen-light-band"),
      makeLayer("sheen-rim-wire"),
      well
    );
    if (fallbackLabel) {
      labelEl.innerHTML = `${resolvedIcon}<span></span>`;
      const txtNode = labelEl.querySelector("span:last-child");
      if (txtNode) txtNode.textContent = fallbackLabel;
    } else {
      labelEl.innerHTML = resolvedIcon;
    }
    return;
  }

  const nextLabel = labelText !== null ? String(labelText) : labelEl.textContent.trim();
  const nextIcon = iconHtml !== null
    ? iconHtml
    : (labelEl.querySelector("svg") ? labelEl.querySelector("svg").outerHTML : "");
  if (nextLabel) {
    labelEl.innerHTML = `${nextIcon}<span></span>`;
    const txtNode = labelEl.querySelector("span:last-child");
    if (txtNode) txtNode.textContent = nextLabel;
  } else {
    labelEl.innerHTML = nextIcon;
  }
}

function initGlowPillButtons() {
  document.querySelectorAll(".glow-pill-btn").forEach((btn) => {
    applyStaggeredLetters(btn);
  });
  document.querySelectorAll(".sheen-pill-btn").forEach((btn) => {
    ensureSheenPill(btn);
  });
}

function navigateSameTab(route) {
  if (!route) return;
  if (route.startsWith("#")) {
    const card = document.querySelector(".action-card");
    if (card) {
      card.scrollIntoView({ behavior: "smooth", block: "center" });
      return;
    }
    showToast("No active Live Console yet — send a task to start one.");
    userInput.focus();
    return;
  }
  try {
    const url = new URL(route, window.location.origin);
    if (url.origin === window.location.origin && url.pathname === window.location.pathname) {
      window.history.replaceState({}, "", url.pathname + url.search + url.hash);
      return;
    }
    window.location.assign(url.href);
  } catch (_) {
    window.location.assign(route);
  }
}

function hasActiveLiveStream() {
  return Boolean(document.querySelector('.action-card[data-streaming="true"]'));
}

function syncComposerActionButton() {
  const showStop = isStreaming || hasActiveLiveStream();
  sendBtn.disabled = false;
  sendBtn.classList.toggle("stop-mode", showStop);
  sendBtn.type = showStop ? "button" : "submit";
  if (showStop) {
    ensureSheenPill(sendBtn, "Stop", STOP_SQUARE_ICON_SVG);
    sendBtn.setAttribute("aria-label", "Stop agent");
    sendBtn.title = "Stop agent";
  } else {
    ensureSheenPill(sendBtn, "Send", SEND_ARROW_ICON_SVG);
    sendBtn.setAttribute("aria-label", "Send message");
    sendBtn.title = "Send message";
  }
}

function setSendingState(busy) {
  isStreaming = busy;
  userInput.disabled = busy;
  micBtn.disabled = busy || isTranscribing;
  voiceModeSelect.disabled = busy || isRecording || isTranscribing;
  webSearchBtn.disabled = busy;
  attachBtn.disabled = busy;
  syncComposerActionButton();
  document.querySelectorAll(".retry-btn").forEach((btn) => {
    btn.disabled = busy;
  });
}

async function stopAgentExecution() {
  try {
    await fetch("/stop_agent", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        stop_stream: true,
        chat_id: currentChatId || "",
      }),
    });
  } catch (_) {}

  userInControl = false;

  if (activeController) {
    activeController.abort();
    activeController = null;
  }

  document.querySelectorAll('.action-card[data-streaming="true"]').forEach((card) => {
    card.dataset.streaming = "false";
    card.dataset.active = "false";
    card.dataset.paused = "false";
    const badge = card.querySelector(".action-status-badge");
    if (badge) badge.textContent = "Stopped";
    updateLiveScreenFeed(card, true);
  });

  document.querySelectorAll(".message-row.assistant .bubble.streaming").forEach((bubble) => {
    bubble.classList.remove("streaming");
    const row = bubble.parentElement;
    setAgentStatusPill(row, bubble, "");
    if (!bubble.textContent.trim() || bubble.querySelector(".shining-text")) {
      bubble.textContent = "Stopped by user.";
    }
  });

  setSendingState(false);
  userInput.focus();
}

const ACTION_ICONS = {
  like: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7 10v12"/><path d="M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2a3.13 3.13 0 0 1 3 3.88Z"/></svg>`,
  dislike: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17 14V2"/><path d="M9 18.12 10 14H4.17a2 2 0 0 1-1.92-2.56l2.33-8A2 2 0 0 1 6.5 2H20a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-2.76a2 2 0 0 0-1.79 1.11L12 22a3.13 3.13 0 0 1-3-3.88Z"/></svg>`,
  retry: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 0 1 15-6.7L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-15 6.7L3 16"/><path d="M3 21v-5h5"/></svg>`,
  share: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><line x1="8.59" y1="13.51" x2="15.42" y2="17.49"/><line x1="15.41" y1="6.51" x2="8.59" y2="10.49"/></svg>`,
  copy: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`,
  check: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>`,
  speak: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/></svg>`,
  loadingSpeak: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><path d="M21 12a9 9 0 1 1-6.219-8.56"/></svg>`,
  stopSpeak: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>`,
  edit: `<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 1 1 3 3L7 19l-4 1 1-4Z"/></svg>`,
  trash: `<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>`,
};

function showToast(message) {
  if (!toastEl) return;
  if (toastTimer) {
    clearTimeout(toastTimer);
    toastTimer = null;
  }
  toastEl.textContent = message;
  toastEl.hidden = false;
  toastTimer = setTimeout(() => {
    toastEl.hidden = true;
    toastEl.textContent = "";
    toastTimer = null;
  }, 2400);
}

async function copyTextToClipboard(text) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const temp = document.createElement("textarea");
  temp.value = text;
  temp.setAttribute("readonly", "");
  temp.style.position = "fixed";
  temp.style.opacity = "0";
  document.body.appendChild(temp);
  temp.select();
  document.execCommand("copy");
  temp.remove();
}

function resetSpeakButton(btn) {
  if (!btn) return;
  btn.classList.remove("speaking", "loading");
  ensureSheenPill(btn, "", ACTION_ICONS.speak);
  btn.title = "Listen";
  btn.setAttribute("aria-label", "Listen");
  btn.setAttribute("aria-pressed", "false");
}

function stopSpeaking() {
  if (activeAudioController) {
    activeAudioController.abort();
    activeAudioController = null;
  }
  if (activeAudio) {
    activeAudio.onended = null;
    activeAudio.onerror = null;
    activeAudio.pause();
    activeAudio.src = "";
    activeAudio = null;
  }
  if (activeAudioUrl) {
    URL.revokeObjectURL(activeAudioUrl);
    activeAudioUrl = null;
  }
  if (activeSpeakBtn) {
    resetSpeakButton(activeSpeakBtn);
    activeSpeakBtn = null;
  }
}

async function toggleSpeakMessage(btn, rawText) {
  if (activeSpeakBtn === btn) {
    stopSpeaking();
    return;
  }

  stopSpeaking();

  const text = (rawText || "").trim();
  if (!text) return;

  activeSpeakBtn = btn;
  const controller = new AbortController();
  activeAudioController = controller;

  btn.classList.add("loading");
  ensureSheenPill(btn, "", ACTION_ICONS.loadingSpeak);
  btn.title = "Loading audio... Click to cancel";
  btn.setAttribute("aria-label", "Loading audio");
  btn.setAttribute("aria-pressed", "true");

  try {
    const response = await fetch("/tts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
      signal: controller.signal,
    });

    if (!response.ok) {
      let errMsg = `Audio generation failed (${response.status})`;
      try {
        const errData = await response.json();
        if (errData.error) errMsg = errData.error;
      } catch (_) {
        // Ignore JSON parse error.
      }
      throw new Error(errMsg);
    }

    const audioBlob = await response.blob();
    if (activeSpeakBtn !== btn || activeAudioController !== controller) {
      return;
    }

    activeAudioController = null;
    const objectUrl = URL.createObjectURL(audioBlob);
    const audio = new Audio(objectUrl);
    activeAudioUrl = objectUrl;
    activeAudio = audio;

    btn.classList.remove("loading");
    btn.classList.add("speaking");
    ensureSheenPill(btn, "", ACTION_ICONS.stopSpeak);
    btn.title = "Stop listening";
    btn.setAttribute("aria-label", "Stop listening");

    audio.onended = () => {
      if (activeAudio === audio) {
        stopSpeaking();
      }
    };

    audio.onerror = () => {
      if (activeAudio === audio) {
        stopSpeaking();
        showToast("Could not play generated audio.");
      }
    };

    await audio.play();
  } catch (err) {
    if (err && err.name === "AbortError") {
      return;
    }
    if (activeSpeakBtn === btn) {
      stopSpeaking();
    }
    showToast(err?.message || "Could not play audio.");
  }
}

function cycleWebSearchMode() {
  if (webSearchMode === "auto") webSearchMode = "on";
  else if (webSearchMode === "on") webSearchMode = "off";
  else webSearchMode = "auto";

  webSearchBtn.className = `web-search-btn sheen-pill-btn ${webSearchMode}`;
  const labelMap = {
    auto: "Web: Auto",
    on: "Web: On",
    off: "Web: Off",
  };
  const titleMap = {
    auto: "Live Web Search: Auto (uses search for current events). Click to toggle.",
    on: "Live Web Search: Always On for next message. Click to toggle.",
    off: "Live Web Search: Off. Click to toggle.",
  };
  ensureSheenPill(webSearchBtn, labelMap[webSearchMode]);
  webSearchBtn.title = titleMap[webSearchMode];
  webSearchBtn.setAttribute("aria-label", titleMap[webSearchMode]);
}

function attachSearchSources(row, sources = [], searchedWeb = false) {
  const existing = row.querySelector(".search-meta");
  if (existing) {
    existing.remove();
  }
  const cleanSources = Array.isArray(sources)
    ? sources.filter((s) => s && typeof s.url === "string" && /^https?:\/\//i.test(s.url))
    : [];

  if (!searchedWeb && cleanSources.length === 0) {
    return;
  }

  const wrap = document.createElement("div");
  wrap.className = "search-meta";

  const badge = document.createElement("span");
  badge.className = "searched-badge";
  badge.innerHTML = `<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle><line x1="2" y1="12" x2="22" y2="12"></line><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"></path></svg> Searched the web`;
  wrap.appendChild(badge);

  cleanSources.forEach((src) => {
    const link = document.createElement("a");
    link.className = "source-chip";
    link.href = src.url;
    link.target = "_self";
    link.textContent = src.title || src.url;
    link.title = src.url;
    wrap.appendChild(link);
  });

  const actionsBar = row.querySelector(".message-actions");
  if (actionsBar) {
    row.insertBefore(wrap, actionsBar);
  } else {
    row.appendChild(wrap);
  }
}

function createActionButton(iconSvg, tooltip, extraClass = "") {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = `action-btn sheen-pill-btn sheen-icon-btn${extraClass ? ` ${extraClass}` : ""}`;
  ensureSheenPill(btn, "", iconSvg);
  btn.title = tooltip;
  btn.setAttribute("aria-label", tooltip);
  return btn;
}

function attachMessageActions(row, bubble, historyIndex) {
  const existingBar = row.querySelector(".message-actions");
  if (existingBar) {
    existingBar.remove();
  }

  const bar = document.createElement("div");
  bar.className = "message-actions";

  const getText = () => conversationHistory[historyIndex]?.content || bubble.textContent || "";

  const likeBtn = createActionButton(ACTION_ICONS.like, "Like");
  likeBtn.setAttribute("aria-pressed", "false");

  const dislikeBtn = createActionButton(ACTION_ICONS.dislike, "Dislike");
  dislikeBtn.setAttribute("aria-pressed", "false");

  likeBtn.addEventListener("click", () => {
    const next = !likeBtn.classList.contains("active");
    likeBtn.classList.toggle("active", next);
    likeBtn.setAttribute("aria-pressed", String(next));
    if (next) {
      dislikeBtn.classList.remove("active");
      dislikeBtn.setAttribute("aria-pressed", "false");
    }
  });

  dislikeBtn.addEventListener("click", () => {
    const next = !dislikeBtn.classList.contains("active");
    dislikeBtn.classList.toggle("active", next);
    dislikeBtn.setAttribute("aria-pressed", String(next));
    if (next) {
      likeBtn.classList.remove("active");
      likeBtn.setAttribute("aria-pressed", "false");
    }
  });

  const retryBtn = createActionButton(ACTION_ICONS.retry, "Retry", "retry-btn");
  retryBtn.disabled = isStreaming;
  retryBtn.addEventListener("click", () => {
    retryResponse(row, bubble, historyIndex);
  });

  const shareBtn = createActionButton(ACTION_ICONS.share, "Share");
  shareBtn.addEventListener("click", async () => {
    const text = getText();
    if (!text) return;
    if (navigator.share) {
      try {
        await navigator.share({ title: "Spark AI", text });
        return;
      } catch (err) {
        if (err && err.name === "AbortError") {
          return;
        }
      }
    }
    try {
      await copyTextToClipboard(text);
      showToast("Link/Text copied to share!");
    } catch (_) {
      showToast("Could not copy text to share.");
    }
  });

  let copyResetTimer = null;
  const copyBtn = createActionButton(ACTION_ICONS.copy, "Copy");
  copyBtn.addEventListener("click", async () => {
    const text = getText();
    if (!text) return;
    try {
      await copyTextToClipboard(text);
      if (copyResetTimer) clearTimeout(copyResetTimer);
      copyBtn.classList.add("copied");
      ensureSheenPill(copyBtn, "", ACTION_ICONS.check);
      copyBtn.title = "Copied!";
      copyResetTimer = setTimeout(() => {
        copyBtn.classList.remove("copied");
        ensureSheenPill(copyBtn, "", ACTION_ICONS.copy);
        copyBtn.title = "Copy";
        copyResetTimer = null;
      }, 2000);
    } catch (_) {
      showToast("Could not copy text.");
    }
  });

  const listenBtn = createActionButton(ACTION_ICONS.speak, "Listen");
  listenBtn.setAttribute("aria-pressed", "false");
  listenBtn.addEventListener("click", () => {
    toggleSpeakMessage(listenBtn, getText());
  });

  bar.append(likeBtn, dislikeBtn, retryBtn, shareBtn, copyBtn, listenBtn);
  row.appendChild(bar);
}

function showVoiceStatus(message, type = "") {
  if (statusClearTimer) {
    clearTimeout(statusClearTimer);
    statusClearTimer = null;
  }
  voiceStatus.textContent = message;
  voiceStatus.className = `voice-status${type ? ` ${type}` : ""}`;
  voiceStatus.hidden = !message;

  if (type === "error" && message) {
    statusClearTimer = setTimeout(() => {
      clearVoiceStatus();
    }, 5000);
  }
}

function clearVoiceStatus() {
  if (statusClearTimer) {
    clearTimeout(statusClearTimer);
    statusClearTimer = null;
  }
  voiceStatus.textContent = "";
  voiceStatus.className = "voice-status";
  voiceStatus.hidden = true;
}

function formatDuration(totalSeconds) {
  const mins = Math.floor(totalSeconds / 60);
  const secs = totalSeconds % 60;
  return `${mins}:${String(secs).padStart(2, "0")}`;
}

function getSelectedVoiceModeLabel() {
  const option = voiceModeSelect.options[voiceModeSelect.selectedIndex];
  return option ? option.textContent : "Auto";
}

function stopRecordingTimer() {
  if (recordingTimerInterval) {
    clearInterval(recordingTimerInterval);
    recordingTimerInterval = null;
  }
}

function releaseMediaStream() {
  if (mediaStream) {
    mediaStream.getTracks().forEach((track) => track.stop());
    mediaStream = null;
  }
}

function setRecordingUI(active) {
  micBtn.classList.toggle("recording", active);
  micBtn.setAttribute("aria-pressed", String(active));
  micBtn.setAttribute("aria-label", active ? "Stop recording" : "Start voice recording");
  micBtn.title = active ? "Click to stop and transcribe" : "Voice input";
  voiceModeSelect.disabled = active || isTranscribing || isStreaming;

  if (active) {
    const modeLabel = getSelectedVoiceModeLabel();
    showVoiceStatus(
      `Recording ${formatDuration(recordingSeconds)} (${modeLabel}) — Click mic to stop`,
      "listening"
    );
  } else if (voiceStatus.classList.contains("listening")) {
    clearVoiceStatus();
  }
}

function appendTranscribedText(text) {
  const cleaned = (text || "").trim();
  if (!cleaned) return;
  const existing = userInput.value;
  if (!existing.trim()) {
    userInput.value = cleaned;
  } else {
    const separator = /\s$/.test(existing) ? "" : " ";
    userInput.value = `${existing}${separator}${cleaned}`;
  }
  autoResizeInput();
  userInput.scrollTop = userInput.scrollHeight;
  userInput.focus();
}

async function transcribeRecordedAudio(audioBlob, mode) {
  isTranscribing = true;
  micBtn.disabled = true;
  voiceModeSelect.disabled = true;
  showVoiceStatus("Transcribing...", "transcribing");

  const controller = new AbortController();
  transcribeController = controller;

  const ext = (audioBlob.type || "").includes("mp4")
    ? "m4a"
    : (audioBlob.type || "").includes("ogg")
      ? "ogg"
      : "webm";

  const formData = new FormData();
  formData.append("audio", audioBlob, `recording.${ext}`);
  formData.append("mode", mode);

  try {
    const response = await fetch("/transcribe", {
      method: "POST",
      body: formData,
      signal: controller.signal,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.error || `Transcription failed (${response.status})`);
    }
    if (data.text) {
      clearVoiceStatus();
      appendTranscribedText(data.text);
    } else {
      showVoiceStatus("Could not detect clear speech. Please try again.", "error");
    }
  } catch (err) {
    if (err && err.name === "AbortError") {
      return;
    }
    showVoiceStatus(err?.message || "Transcription failed. Please try again.", "error");
  } finally {
    if (transcribeController === controller) {
      transcribeController = null;
    }
    isTranscribing = false;
    micBtn.disabled = isStreaming;
    voiceModeSelect.disabled = isStreaming || isRecording;
  }
}

function stopVoiceInput(discard = false) {
  discardRecording = discard;
  stopRecordingTimer();

  if (discard && transcribeController) {
    transcribeController.abort();
    transcribeController = null;
  }

  if (mediaRecorder && isRecording) {
    isRecording = false;
    setRecordingUI(false);
    try {
      mediaRecorder.stop();
    } catch (_) {
      releaseMediaStream();
      mediaRecorder = null;
    }
    return;
  }

  isRecording = false;
  setRecordingUI(false);
  releaseMediaStream();
  mediaRecorder = null;
}

function getFriendlyMicError(err) {
  const name = err?.name || "";
  if (name === "NotAllowedError" || name === "PermissionDeniedError") {
    return "Microphone permission was denied. Please allow mic access in your browser settings and try again.";
  }
  if (name === "NotFoundError" || name === "DevicesNotFoundError") {
    return "No microphone was found. Please check that your mic is connected.";
  }
  if (name === "NotReadableError" || name === "TrackStartError") {
    return "Microphone is busy or used by another app. Close other mic apps and try again.";
  }
  return err?.message || "Could not access microphone. Please try again.";
}

function pickSupportedAudioMimeType() {
  if (typeof MediaRecorder === "undefined" || !MediaRecorder.isTypeSupported) {
    return "";
  }
  const candidates = [
    "audio/webm;codecs=opus",
    "audio/webm",
    "audio/mp4",
    "audio/ogg;codecs=opus",
    "audio/ogg",
  ];
  return candidates.find((type) => MediaRecorder.isTypeSupported(type)) || "";
}

async function startVoiceInput() {
  if (isStreaming || isTranscribing) return;

  if (isRecording) {
    stopVoiceInput(false);
    return;
  }

  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === "undefined") {
    showVoiceStatus(
      "Voice recording is not supported in this browser. Please try Chrome or Edge.",
      "error"
    );
    return;
  }

  clearVoiceStatus();
  discardRecording = false;

  try {
    mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (err) {
    releaseMediaStream();
    showVoiceStatus(getFriendlyMicError(err), "error");
    return;
  }

  const mimeType = pickSupportedAudioMimeType();
  const options = mimeType ? { mimeType } : undefined;
  let recorder;
  try {
    recorder = new MediaRecorder(mediaStream, options);
  } catch (err) {
    releaseMediaStream();
    showVoiceStatus(err?.message || "Could not start audio recorder.", "error");
    return;
  }

  mediaRecorder = recorder;
  audioChunks = [];
  recordingSeconds = 0;
  isRecording = true;
  const selectedMode = voiceModeSelect.value || "auto";

  recorder.ondataavailable = (event) => {
    if (event.data && event.data.size > 0) {
      audioChunks.push(event.data);
    }
  };

  recorder.onstop = () => {
    stopRecordingTimer();
    const shouldDiscard = discardRecording;
    const blobType = recorder.mimeType || mimeType || "audio/webm";
    const blob = new Blob(audioChunks, { type: blobType });
    audioChunks = [];
    mediaRecorder = null;
    releaseMediaStream();

    if (shouldDiscard || blob.size === 0) {
      if (!shouldDiscard) {
        showVoiceStatus("No audio was captured. Please try speaking again.", "error");
      }
      return;
    }

    transcribeRecordedAudio(blob, selectedMode);
  };

  recorder.onerror = () => {
    stopVoiceInput(true);
    showVoiceStatus("Audio recording error occurred. Please try again.", "error");
  };

  recorder.start(250);
  setRecordingUI(true);
  recordingTimerInterval = setInterval(() => {
    recordingSeconds += 1;
    if (isRecording) {
      setRecordingUI(true);
    }
  }, 1000);
}

function setAttachMenuOpen(open) {
  attachMenu.hidden = !open;
  attachBtn.setAttribute("aria-expanded", String(open));
}

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function clearPendingAttachment(revokeUrl = true) {
  if (pendingAttachment && revokeUrl && pendingAttachment.previewUrl) {
    URL.revokeObjectURL(pendingAttachment.previewUrl);
  }
  pendingAttachment = null;
  attachmentPreview.innerHTML = "";
  attachmentPreview.hidden = true;
}

function renderAttachmentPreview(item) {
  attachmentPreview.innerHTML = "";

  if (item.kind === "photo") {
    const img = document.createElement("img");
    img.className = "preview-thumb";
    img.src = item.previewUrl;
    img.alt = item.name;
    attachmentPreview.appendChild(img);
  } else if (item.kind === "video") {
    const video = document.createElement("video");
    video.className = "preview-thumb";
    video.src = item.previewUrl;
    video.muted = true;
    video.playsInline = true;
    attachmentPreview.appendChild(video);
  } else {
    const icon = document.createElement("div");
    icon.className = "preview-file-icon";
    icon.textContent = "📄";
    attachmentPreview.appendChild(icon);
  }

  const meta = document.createElement("div");
  meta.className = "preview-meta";

  const nameEl = document.createElement("div");
  nameEl.className = "preview-name";
  nameEl.textContent = item.name;

  const subEl = document.createElement("div");
  subEl.className = "preview-sub";
  subEl.textContent = formatBytes(item.file.size);

  meta.append(nameEl, subEl);

  const removeBtn = document.createElement("button");
  removeBtn.type = "button";
  removeBtn.className = "preview-remove sheen-pill-btn sheen-icon-btn";
  removeBtn.title = "Remove attachment";
  removeBtn.setAttribute("aria-label", "Remove attachment");
  ensureSheenPill(removeBtn, "×");
  removeBtn.addEventListener("click", () => clearPendingAttachment(true));

  attachmentPreview.append(meta, removeBtn);
  attachmentPreview.hidden = false;
}

function selectAttachment(file, kind) {
  if (!file) return;
  clearPendingAttachment(true);
  const previewUrl = kind === "photo" || kind === "video" ? URL.createObjectURL(file) : "";
  pendingAttachment = {
    file,
    kind,
    previewUrl,
    name: file.name,
  };
  renderAttachmentPreview(pendingAttachment);
  userInput.focus();
}

function saveCustomAvatar(file) {
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    const img = new Image();
    img.onload = () => {
      const maxSize = 128;
      const scale = Math.min(maxSize / img.width, maxSize / img.height, 1);
      const canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.round(img.width * scale));
      canvas.height = Math.max(1, Math.round(img.height * scale));
      const ctx = canvas.getContext("2d");
      ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
      const dataUrl = canvas.toDataURL("image/jpeg", 0.85);
      try {
        localStorage.setItem(AVATAR_STORAGE_KEY, dataUrl);
        refreshAllUserAvatars();
        showToast("Avatar updated!");
      } catch (_) {
        showToast("Could not save avatar image.");
      }
    };
    img.src = reader.result;
  };
  reader.readAsDataURL(file);
}

function isMobileViewport() {
  return window.innerWidth <= 768;
}

function setMobileSidebarOpen(open) {
  appLayout.classList.toggle("sidebar-open-mobile", open);
  sidebarBackdrop.hidden = !open;
  sidebarToggleBtn.setAttribute("aria-expanded", String(open));
}

function toggleSidebar() {
  if (isMobileViewport()) {
    setMobileSidebarOpen(!appLayout.classList.contains("sidebar-open-mobile"));
    return;
  }
  const collapsed = appLayout.classList.toggle("sidebar-collapsed");
  sidebarToggleBtn.setAttribute("aria-expanded", String(!collapsed));
}

function renderChatList() {
  chatListEl.innerHTML = "";
  if (!savedChats.length) {
    const empty = document.createElement("div");
    empty.className = "chat-list-empty";
    empty.textContent = "No saved chats yet.";
    chatListEl.appendChild(empty);
    return;
  }

  savedChats.forEach((chat) => {
    const item = document.createElement("div");
    item.className = `chat-item${chat.id === currentChatId ? " active" : ""}`;
    item.setAttribute("role", "listitem");

    const titleEl = document.createElement("span");
    titleEl.className = "chat-item-title";
    titleEl.textContent = chat.title || "New Chat";
    titleEl.title = chat.title || "New Chat";

    const actions = document.createElement("div");
    actions.className = "chat-item-actions";

    const renameBtn = document.createElement("button");
    renameBtn.type = "button";
    renameBtn.className = "chat-item-btn sheen-pill-btn sheen-icon-btn";
    renameBtn.title = "Rename chat";
    renameBtn.setAttribute("aria-label", "Rename chat");
    ensureSheenPill(renameBtn, "", ACTION_ICONS.edit);
    renameBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      renameSavedChat(chat);
    });

    const deleteBtn = document.createElement("button");
    deleteBtn.type = "button";
    deleteBtn.className = "chat-item-btn delete sheen-pill-btn sheen-icon-btn";
    deleteBtn.title = "Delete chat";
    deleteBtn.setAttribute("aria-label", "Delete chat");
    ensureSheenPill(deleteBtn, "", ACTION_ICONS.trash);
    deleteBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      deleteSavedChat(chat);
    });

    actions.append(renameBtn, deleteBtn);
    item.append(titleEl, actions);
    item.addEventListener("click", () => {
      openSavedChat(chat.id);
    });
    chatListEl.appendChild(item);
  });
}

async function loadChats(attempt = 0) {
  const retryDelaysMs = [500, 1500, 3000];
  try {
    const resp = await fetch("/chats", { cache: "no-store" });
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
    const data = await resp.json();
    savedChats = Array.isArray(data.chats) ? data.chats : [];
    renderChatList();
  } catch (_) {
    if (attempt < retryDelaysMs.length) {
      setTimeout(() => loadChats(attempt + 1), retryDelaysMs[attempt]);
      return;
    }
    showToast("Could not sync chat list. Retrying automatically on next message.");
  }
}

async function openSavedChat(chatId) {
  if (!chatId || isStreaming) return;
  stopVoiceInput(true);
  stopSpeaking();
  clearPendingAttachment(true);
  setAttachMenuOpen(false);

  try {
    const resp = await fetch(`/chats/${encodeURIComponent(chatId)}`);
    if (!resp.ok) {
      showToast("Could not load chat.");
      return;
    }
    const data = await resp.json();
    const loadedMessages = Array.isArray(data.messages) ? data.messages : [];

    currentChatId = chatId;
    conversationHistory = [];
    chatMessages.innerHTML = "";

    if (!loadedMessages.length) {
      chatMessages.appendChild(welcomeScreen);
    } else {
      loadedMessages.forEach((msg) => {
        conversationHistory.push({
          id: msg.id,
          role: msg.role,
          content: msg.content,
        });
        const idx = conversationHistory.length - 1;
        if (msg.role === "user") {
          const attInfo = msg.attachment_info
            ? { kind: "file", name: msg.attachment_info, label: `📎 ${msg.attachment_info}` }
            : null;
          createMessageBubble("user", msg.content, "", attInfo);
        } else {
          const bubble = createMessageBubble("assistant", msg.content, "");
          attachSearchSources(
            bubble.parentElement,
            msg.sources || [],
            Boolean(msg.searched_web)
          );
          attachMessageActions(bubble.parentElement, bubble, idx);
        }
      });
    }

    renderChatList();
    navigateSameTab(`/?chat=${encodeURIComponent(chatId)}`);
    if (isMobileViewport()) {
      setMobileSidebarOpen(false);
    }
    userInput.focus();
  } catch (_) {
    showToast("Failed to load chat.");
  }
}

async function renameSavedChat(chat) {
  const nextTitle = window.prompt("Rename chat:", chat.title || "New Chat");
  if (nextTitle === null) return;
  const trimmed = nextTitle.trim();
  if (!trimmed) return;

  try {
    const resp = await fetch(`/chats/${encodeURIComponent(chat.id)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: trimmed }),
    });
    if (!resp.ok) {
      throw new Error("Could not rename chat.");
    }
    await loadChats();
  } catch (err) {
    showToast(err?.message || "Could not rename chat.");
  }
}

async function deleteSavedChat(chat) {
  if (!window.confirm(`Delete "${chat.title || "New Chat"}"?`)) {
    return;
  }
  try {
    const resp = await fetch(`/chats/${encodeURIComponent(chat.id)}`, {
      method: "DELETE",
    });
    if (!resp.ok) {
      throw new Error("Could not delete chat.");
    }
    if (currentChatId === chat.id) {
      resetChat();
    }
    await loadChats();
  } catch (err) {
    showToast(err?.message || "Could not delete chat.");
  }
}

function renderShiningTextHtml(text) {
  return `<span class="shining-text">${escapeHtml(text)}</span>`;
}

function setAgentStatusPill(row, bubble, statusText) {
  if (!row) return;
  let pill = row.querySelector(".agent-status-pill");
  const rawClean = (statusText || "").trim();
  const clean = rawClean === "Thinking..." ? "Agent K is thinking..." : rawClean;
  if (!clean) {
    if (pill) pill.remove();
    return;
  }
  if (!pill) {
    pill = document.createElement("div");
    pill.className = "agent-status-pill";
    const dot = document.createElement("span");
    dot.className = "agent-status-dot";
    const label = document.createElement("span");
    label.className = "agent-status-text shining-text";
    pill.append(dot, label);
    row.insertBefore(pill, bubble);
  }
  const textEl = pill.querySelector(".agent-status-text");
  if (textEl) {
    textEl.textContent = clean;
  }
  scrollToBottom();
}

let userInControl = false;

function getActionCardSurfaceLabel(surface) {
  return surface === "browser" ? "Chrome Browser" : "Windows Desktop";
}

function updateLiveScreenFeed(card, forceRefresh = false) {
  if (!card) return;
  const img = card.querySelector(".action-live-screen");
  const modeLabel = card.querySelector(".action-screen-mode");
  if (!img) return;
  const surface = card.dataset.surface || "auto";
  const isStreamingCard = card.dataset.streaming === "true";
  const isActive = card.dataset.active === "true";
  const shouldStreamLive = isStreamingCard || isActive || userInControl;

  img.classList.toggle("interactive", userInControl);

  if (modeLabel) {
    if (userInControl) {
      modeLabel.textContent = `HANDED OVER · ${getActionCardSurfaceLabel(surface)}`;
    } else if (shouldStreamLive) {
      modeLabel.textContent = `LIVE · ${getActionCardSurfaceLabel(surface)}`;
    } else {
      modeLabel.textContent = `Paused · ${getActionCardSurfaceLabel(surface)}`;
    }
  }
  if (shouldStreamLive) {
    if (!img.getAttribute("src") || !img.getAttribute("src").includes("/api/live/stream") || forceRefresh) {
      const chatParam = currentChatId ? `&chat_id=${encodeURIComponent(currentChatId)}` : "";
      img.src = `/api/live/stream?mode=${encodeURIComponent(surface)}${chatParam}&t=${Date.now()}`;
    }
  } else {
    img.src = `/api/live/frame?mode=${encodeURIComponent(surface)}&t=${Date.now()}`;
  }
}

function syncTakeControlButtons() {
  document.querySelectorAll(".take-control-btn").forEach((btn) => {
    btn.classList.toggle("in-control", userInControl);
    ensureSheenPill(
      btn,
      userInControl ? "Hand Back / Resume Agent" : "Take Control"
    );
  });
  document.querySelectorAll(".action-card").forEach((card) => {
    updateLiveScreenFeed(card, true);
  });
}

async function sendLiveInput(payload) {
  if (!userInControl) return;
  try {
    await fetch("/api/live/input", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  } catch (_) {}
}

async function toggleTakeControl(card) {
  const endpoint = userInControl ? "/api/live/resume" : "/api/live/take-control";
  try {
    const resp = await fetch(endpoint, { method: "POST" });
    const data = await resp.json();
    userInControl = Boolean(data.in_control);
    syncTakeControlButtons();
    if (card) {
      const badge = card.querySelector(".action-status-badge");
      if (badge) {
        badge.textContent = userInControl
          ? "Handed Over"
          : card.dataset.active === "true"
            ? "Running"
            : card.dataset.streaming === "true"
              ? "Live"
              : "Stopped";
      }
      card.dataset.paused = userInControl ? "true" : "false";
    }
    if (userInControl) {
      showToast(
        data.window
          ? `You are in control (${data.window}). Automation paused.`
          : "You are in control. Automation paused."
      );
    } else {
      showToast("Handed control back to Agent K.");
    }
  } catch (err) {
    showToast(err.message || "Could not switch control mode.");
  }
}

function setShellFullscreen(shell, maxBtn, expand) {
  if (!shell || !maxBtn) return;
  shell.classList.toggle("fullscreen", expand);
  maxBtn.classList.toggle("sheen-icon-btn", !expand);
  ensureSheenPill(maxBtn, expand ? "Exit Fullscreen" : "⛶");
  maxBtn.title = expand ? "Exit Fullscreen (Esc)" : "Maximize Live View";
  if (expand) {
    shell.focus();
  }
}

function ensureActionCard(
  row,
  surface = "auto",
  statusText = "Running task...",
  badgeText = "Running",
  pausedByUser = false
) {
  if (!row) return null;
  let card = row.querySelector(".action-card");
  const formattedTask = (statusText || "Working...").startsWith("Task:")
    ? statusText
    : `Task: ${statusText || "Working..."}`;

  if (!card) {
    // Freeze any older card stream so only the active card streams live at 15-20 FPS.
    document.querySelectorAll('.action-card[data-streaming="true"]').forEach((oldCard) => {
      oldCard.dataset.streaming = "false";
      updateLiveScreenFeed(oldCard, true);
    });

    card = document.createElement("div");
    card.className = "action-card";
    card.dataset.active = "true";
    card.dataset.streaming = "true";
    card.dataset.paused = pausedByUser ? "true" : "false";
    card.dataset.surface = surface || "auto";

    const header = document.createElement("div");
    header.className = "action-card-header";

    const statusWrap = document.createElement("div");
    statusWrap.className = "action-status-wrap";

    const dot = document.createElement("span");
    dot.className = "action-live-dot";

    const statusLabel = document.createElement("span");
    statusLabel.className = "action-status-label";
    statusLabel.textContent = formattedTask;

    const statusBadge = document.createElement("span");
    statusBadge.className = "action-status-badge";
    statusBadge.textContent = badgeText;

    statusWrap.append(dot, statusLabel, statusBadge);
    header.append(statusWrap);

    const screenShell = document.createElement("div");
    screenShell.className = "action-screen-shell";
    screenShell.tabIndex = 0;

    const toolbar = document.createElement("div");
    toolbar.className = "action-screen-toolbar";

    const screenMode = document.createElement("span");
    screenMode.className = "action-screen-mode";
    screenMode.textContent = "LIVE";

    const controls = document.createElement("div");
    controls.className = "action-screen-controls";

    const takeCtrlBtn = document.createElement("button");
    takeCtrlBtn.type = "button";
    takeCtrlBtn.className = "take-control-btn sheen-pill-btn";
    takeCtrlBtn.classList.toggle("in-control", userInControl);
    ensureSheenPill(
      takeCtrlBtn,
      userInControl ? "Hand Back / Resume Agent" : "Take Control"
    );
    takeCtrlBtn.addEventListener("click", () => toggleTakeControl(card));

    const maxBtn = document.createElement("button");
    maxBtn.type = "button";
    maxBtn.className = "maximize-live-btn sheen-pill-btn sheen-icon-btn";
    ensureSheenPill(maxBtn, "⛶");
    maxBtn.title = "Maximize Live View";
    maxBtn.addEventListener("click", () => {
      const next = !screenShell.classList.contains("fullscreen");
      setShellFullscreen(screenShell, maxBtn, next);
    });

    controls.append(takeCtrlBtn, maxBtn);
    toolbar.append(screenMode, controls);

    const viewport = document.createElement("div");
    viewport.className = "action-viewport";

    const img = document.createElement("img");
    img.className = "action-live-screen";
    img.alt = "Agent K Live Screen Stream";
    img.addEventListener("click", (evt) => {
      if (!userInControl) return;
      const rect = img.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const nx = Math.max(0, Math.min(1, (evt.clientX - rect.left) / rect.width));
      const ny = Math.max(0, Math.min(1, (evt.clientY - rect.top) / rect.height));
      sendLiveInput({ type: "click", nx, ny });
    });

    screenShell.addEventListener("keydown", (evt) => {
      if (evt.key === "Escape" && screenShell.classList.contains("fullscreen")) {
        evt.preventDefault();
        setShellFullscreen(screenShell, maxBtn, false);
        return;
      }
      if (!userInControl) return;
      if (evt.key.length === 1 && !evt.ctrlKey && !evt.metaKey && !evt.altKey) {
        evt.preventDefault();
        sendLiveInput({ type: "type", text: evt.key });
      } else if (["Enter", "Backspace", "Tab", "ArrowUp", "ArrowDown"].includes(evt.key)) {
        evt.preventDefault();
        sendLiveInput({ type: "key", key: evt.key });
      }
    });

    viewport.appendChild(img);
    screenShell.append(toolbar, viewport);
    card.append(header, screenShell);

    const actionsBar = row.querySelector(".message-actions");
    if (actionsBar) {
      row.insertBefore(card, actionsBar);
    } else {
      row.appendChild(card);
    }
    updateLiveScreenFeed(card, true);
    syncComposerActionButton();
    scrollToBottom();
  }

  if (surface && surface !== "auto") {
    card.dataset.surface = surface;
  }
  card.dataset.active = "true";
  card.dataset.paused = pausedByUser ? "true" : "false";
  const label = card.querySelector(".action-status-label");
  if (label && statusText) {
    label.textContent = formattedTask;
  }
  const badge = card.querySelector(".action-status-badge");
  if (badge) {
    badge.textContent = pausedByUser ? "Handed Over" : badgeText;
  }
  updateLiveScreenFeed(card, false);
  syncComposerActionButton();
  return card;
}

function setActionCardCompleted(row, finalStatus = "", badgeText = "Completed", isPaused = false, stopped = false) {
  if (!row) return;
  const card = row.querySelector(".action-card");
  if (!card) return;
  card.dataset.active = isPaused ? "true" : "false";
  card.dataset.paused = isPaused ? "true" : "false";
  if (stopped) {
    card.dataset.streaming = "false";
  }
  const label = card.querySelector(".action-status-label");
  if (label && finalStatus) {
    label.textContent = finalStatus.startsWith("Task:") ? finalStatus : `Task: ${finalStatus}`;
  }
  const badge = card.querySelector(".action-status-badge");
  if (badge) {
    badge.textContent = userInControl ? "Handed Over" : badgeText;
  }
  if (stopped) {
    updateLiveScreenFeed(card, true);
  }
  syncComposerActionButton();
}

function finalizeAssistantTurn(row, assistantBubble, result, options = {}) {
  setAgentStatusPill(row, assistantBubble, "");
  if (result.stopped) {
    assistantBubble.classList.remove("streaming");
    setActionCardCompleted(row, "", "Stopped", false, true);
    if (!assistantBubble.textContent.trim()) {
      assistantBubble.textContent = "Stopped by user.";
    }
    return;
  }
  if (result.approvalRequired) {
    assistantBubble.classList.remove("streaming");
    if (!assistantBubble.textContent.trim()) {
      assistantBubble.innerHTML = `<span class="regen-label">Waiting for your approval...</span>`;
    }
    setActionCardCompleted(row, "", "Waiting", true);
    renderApprovalCard(row, assistantBubble, result.approvalRequired, options);
    return;
  }

  setActionCardCompleted(row, "", "Live", false, false);

  if (result.text) {
    if (options.retry && typeof options.historyIndex === "number") {
      conversationHistory[options.historyIndex].content = result.text;
      if (result.assistantMessageId) {
        conversationHistory[options.historyIndex].id = result.assistantMessageId;
      }
      attachSearchSources(row, result.sources, result.searchedWeb);
      attachMessageActions(row, assistantBubble, options.historyIndex);
    } else {
      conversationHistory.push({
        id: result.assistantMessageId,
        role: "assistant",
        content: result.text,
      });
      const assistantIndex = conversationHistory.length - 1;
      attachSearchSources(row, result.sources, result.searchedWeb);
      attachMessageActions(row, assistantBubble, assistantIndex);
    }
    loadChats();
  } else {
    assistantBubble.textContent = "(No response received.)";
  }
}

function renderApprovalCard(row, assistantBubble, approvalPayload, options = {}) {
  const existing = row.querySelector(".approval-card");
  if (existing) existing.remove();

  const card = document.createElement("div");
  card.className = "approval-card";

  const header = document.createElement("div");
  header.className = "approval-header";

  const badge = document.createElement("span");
  badge.className = "approval-badge";
  badge.textContent = "Critical Action Confirmation";

  const toolSpan = document.createElement("span");
  toolSpan.className = "approval-tool";
  const friendlyToolNames = {
    browser_controller: "Chrome Browser",
    desktop_controller: "Windows Desktop",
    file_manager: "File Manager",
    run_terminal: "PowerShell",
  };
  toolSpan.textContent = friendlyToolNames[approvalPayload.tool_name] || "Agent K";

  header.append(badge, toolSpan);

  const reason = document.createElement("p");
  reason.className = "approval-reason";
  reason.textContent = approvalPayload.reason || "Allow Agent K to proceed with this action?";

  const detailsBox = document.createElement("div");
  detailsBox.className = "approval-details";
  const detailRows = Array.isArray(approvalPayload.details) && approvalPayload.details.length > 0
    ? approvalPayload.details
    : Object.entries(approvalPayload.args || {})
        .filter(([, val]) => val !== "" && val !== null && val !== undefined)
        .map(([key, val]) => ({
          label: key.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase()),
          value: String(val),
        }));

  for (const item of detailRows) {
    const dRow = document.createElement("div");
    dRow.className = "approval-detail-row";
    const lbl = document.createElement("span");
    lbl.className = "approval-detail-label";
    lbl.textContent = `${item.label}:`;
    const val = document.createElement("span");
    val.className = "approval-detail-value";
    val.textContent = item.value;
    dRow.append(lbl, val);
    detailsBox.appendChild(dRow);
  }

  const actions = document.createElement("div");
  actions.className = "approval-actions";

  const approveBtn = document.createElement("button");
  approveBtn.type = "button";
  approveBtn.className = "approval-btn sheen-pill-btn approve";
  ensureSheenPill(approveBtn, "Approve & Run");

  const rejectBtn = document.createElement("button");
  rejectBtn.type = "button";
  rejectBtn.className = "approval-btn sheen-pill-btn reject";
  ensureSheenPill(rejectBtn, "Reject");

  approveBtn.addEventListener("click", () => {
    resumeAgentWithDecision(approvalPayload, "approve", card, row, assistantBubble, options);
  });
  rejectBtn.addEventListener("click", () => {
    resumeAgentWithDecision(approvalPayload, "reject", card, row, assistantBubble, options);
  });

  actions.append(approveBtn, rejectBtn);
  card.append(header, reason);
  if (detailRows.length > 0) {
    card.appendChild(detailsBox);
  }
  card.appendChild(actions);
  row.appendChild(card);
  scrollToBottom();
}

async function consumeSseResponse(response, assistantBubble) {
  let assistantText = "";
  let savedAssistantId = null;
  let sources = [];
  let searchedWeb = false;
  let approvalRequired = null;
  const row = assistantBubble.parentElement;

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;

    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split("\n");
    buffer = lines.pop() ?? "";

    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line.startsWith("data:")) continue;

      const dataStr = line.slice(5).trim();
      if (!dataStr) continue;

      let eventData;
      try {
        eventData = JSON.parse(dataStr);
      } catch (_) {
        continue;
      }

      if (eventData.error) {
        throw new Error(eventData.error);
      }

      if (eventData.meta && eventData.meta.chat_id) {
        currentChatId = eventData.meta.chat_id;
        if (eventData.meta.user_message_id && conversationHistory.length > 0) {
          const lastUser = conversationHistory[conversationHistory.length - 1];
          if (lastUser.role === "user") {
            lastUser.id = eventData.meta.user_message_id;
          }
        }
      }

      if (Object.prototype.hasOwnProperty.call(eventData, "status")) {
        setAgentStatusPill(row, assistantBubble, eventData.status);
      }

      if (eventData.action_card) {
        ensureActionCard(
          row,
          eventData.action_card.surface || "auto",
          eventData.action_card.status || "Running task...",
          eventData.action_card.paused_by_user ? "Handed Over" : "Running",
          Boolean(eventData.action_card.paused_by_user)
        );
      }

      if (eventData.approval_required) {
        approvalRequired = eventData.approval_required;
        return {
          text: assistantText,
          assistantMessageId: savedAssistantId,
          sources,
          searchedWeb,
          approvalRequired,
        };
      }

      if (eventData.stopped) {
        return {
          text: assistantText,
          assistantMessageId: savedAssistantId,
          sources,
          searchedWeb,
          approvalRequired: null,
          stopped: true,
        };
      }

      if (eventData.done) {
        if (eventData.chat_id) {
          currentChatId = eventData.chat_id;
        }
        if (eventData.assistant_message_id) {
          savedAssistantId = eventData.assistant_message_id;
        }
        if (Array.isArray(eventData.sources)) {
          sources = eventData.sources;
        }
        searchedWeb = Boolean(eventData.searched_web);
      }

      if (eventData.token) {
        if (!assistantText) {
          assistantBubble.innerHTML = "";
        }
        assistantText += eventData.token;
        assistantBubble.innerHTML = formatMessageText(assistantText);
        scrollToBottom();
      }
    }
  }

  return {
    text: assistantText,
    assistantMessageId: savedAssistantId,
    sources,
    searchedWeb,
    approvalRequired,
  };
}

async function resumeAgentWithDecision(
  approvalPayload,
  decision,
  cardEl,
  row,
  assistantBubble,
  options = {}
) {
  if (isStreaming) return;

  const btns = cardEl.querySelectorAll("button");
  btns.forEach((b) => {
    b.disabled = true;
  });

  const outcomeSpan = document.createElement("span");
  outcomeSpan.className = "approval-outcome";
  outcomeSpan.textContent = decision === "approve" ? "Approved" : "Rejected";
  const actionsDiv = cardEl.querySelector(".approval-actions");
  if (actionsDiv) {
    actionsDiv.replaceChildren(outcomeSpan);
  }

  setSendingState(true);
  assistantBubble.classList.add("streaming");
  assistantBubble.innerHTML = "";
  activeController = new AbortController();

  try {
    const bodyPayload = {
      approval_id: approvalPayload.approval_id,
      decision,
    };
    if (options.retry) {
      bodyPayload.retry = true;
    }
    if (options.messageId) {
      bodyPayload.message_id = options.messageId;
    }

    const response = await fetch("/api/agent/approve", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(bodyPayload),
      signal: activeController.signal,
    });

    if (!response.ok || !response.body) {
      let errMsg = `Approval request failed (${response.status})`;
      try {
        const errData = await response.json();
        if (errData.error) errMsg = errData.error;
      } catch (_) {}
      throw new Error(errMsg);
    }

    const result = await consumeSseResponse(response, assistantBubble);
    finalizeAssistantTurn(row, assistantBubble, result, options);
  } catch (err) {
    if (err.name === "AbortError") {
      return;
    }
    setAgentStatusPill(row, assistantBubble, "");
    row.classList.add("error");
    assistantBubble.textContent = err.message || "Approval execution failed.";
    showToast(err.message || "Could not resume agent execution.");
  } finally {
    assistantBubble.classList.remove("streaming");
    activeController = null;
    setSendingState(false);
    userInput.focus();
  }
}

async function streamChatToBubble(
  messagesPayload,
  assistantBubble,
  attachmentFile = null,
  options = {}
) {
  activeController = new AbortController();

  let fetchOptions;
  if (attachmentFile) {
    const formData = new FormData();
    formData.append("messages", JSON.stringify(messagesPayload));
    if (currentChatId) {
      formData.append("chat_id", currentChatId);
    }
    formData.append("web_search", webSearchMode);
    formData.append("file", attachmentFile);
    fetchOptions = {
      method: "POST",
      body: formData,
      signal: activeController.signal,
    };
  } else {
    const bodyPayload = {
      messages: messagesPayload,
      web_search: webSearchMode,
    };
    if (currentChatId) {
      bodyPayload.chat_id = currentChatId;
    }
    if (options.retry) {
      bodyPayload.retry = true;
    }
    if (options.messageId) {
      bodyPayload.message_id = options.messageId;
    }
    fetchOptions = {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(bodyPayload),
      signal: activeController.signal,
    };
  }

  console.log("[Agent K] Sending message | currentChatId =", currentChatId);

  const response = await fetch("/api/chat", fetchOptions);

  if (!response.ok || !response.body) {
    let errMsg =
      response.status === 429
        ? "Too many requests right now (429). Please wait a few seconds and try again."
        : `Request failed (${response.status})`;
    try {
      const errData = await response.json();
      if (errData.error) errMsg = errData.error;
    } catch (_) {
      // Ignore JSON parse failure on non-JSON error responses.
    }
    throw new Error(errMsg);
  }

  let result;
  try {
    result = await consumeSseResponse(response, assistantBubble);
  } catch (streamErr) {
    if (streamErr && streamErr.name === "AbortError") {
      throw streamErr;
    }
    throw new Error(
      (streamErr && streamErr.message) ||
        "Connection dropped while streaming response. Click Retry to recover."
    );
  }
  console.log("[Agent K] Response step complete | currentChatId =", currentChatId);
  return result;
}

async function retryResponse(row, assistantBubble, historyIndex) {
  if (isStreaming) return;
  if (isRecording) {
    stopVoiceInput(true);
  }
  stopSpeaking();

  const historyToSend = conversationHistory.slice(0, historyIndex);
  if (
    historyToSend.length === 0 ||
    historyToSend[historyToSend.length - 1].role !== "user"
  ) {
    showToast("Cannot find previous prompt to retry.");
    return;
  }

  const previousText = conversationHistory[historyIndex]?.content || "";
  const targetMessageId = conversationHistory[historyIndex]?.id || null;
  const existingBar = row.querySelector(".message-actions");
  if (existingBar) {
    existingBar.remove();
  }
  const existingSearch = row.querySelector(".search-meta");
  if (existingSearch) {
    existingSearch.remove();
  }
  const existingApproval = row.querySelector(".approval-card");
  if (existingApproval) {
    existingApproval.remove();
  }
  const existingActionCard = row.querySelector(".action-card");
  if (existingActionCard) {
    existingActionCard.remove();
  }

  setSendingState(true);
  assistantBubble.parentElement.classList.remove("error");
  assistantBubble.classList.add("streaming");
  assistantBubble.innerHTML = renderShiningTextHtml("Agent K is thinking...");

  let lastResult = null;
  try {
    lastResult = await streamChatToBubble(historyToSend, assistantBubble, null, {
      retry: true,
      messageId: targetMessageId,
    });
    if (lastResult.approvalRequired) {
      finalizeAssistantTurn(row, assistantBubble, lastResult, {
        retry: true,
        messageId: targetMessageId,
        historyIndex,
      });
      return;
    }
    if (lastResult.text) {
      finalizeAssistantTurn(row, assistantBubble, lastResult, {
        retry: true,
        messageId: targetMessageId,
        historyIndex,
      });
    } else {
      setAgentStatusPill(row, assistantBubble, "");
      conversationHistory[historyIndex].content = previousText;
      assistantBubble.innerHTML = formatMessageText(previousText);
      showToast("No response received. Restored previous reply.");
    }
  } catch (err) {
    if (err.name === "AbortError") {
      return;
    }
    setAgentStatusPill(row, assistantBubble, "");
    conversationHistory[historyIndex].content = previousText;
    assistantBubble.innerHTML = formatMessageText(previousText);
    showToast(err.message || "Could not regenerate response.");
  } finally {
    assistantBubble.classList.remove("streaming");
    activeController = null;
    setSendingState(false);
    if (
      !lastResult?.approvalRequired &&
      conversationHistory[historyIndex]?.content &&
      !row.querySelector(".message-actions")
    ) {
      attachMessageActions(row, assistantBubble, historyIndex);
    }
    userInput.focus();
  }
}

async function sendMessage(text) {
  if (isRecording) {
    stopVoiceInput(true);
  }
  stopSpeaking();
  setAttachMenuOpen(false);

  const rawTrimmed = text.trim();
  const attachment = pendingAttachment;
  if ((!rawTrimmed && !attachment) || isStreaming) {
    return;
  }

  const defaultPrompt =
    attachment && !rawTrimmed
      ? "Please analyze and describe this attachment."
      : rawTrimmed;

  const bubbleInfo = attachment
    ? {
        kind: attachment.kind,
        name: attachment.name,
        mediaUrl: attachment.previewUrl,
      }
    : null;
  if (bubbleInfo && bubbleInfo.mediaUrl) {
    sentMediaUrls.push(bubbleInfo.mediaUrl);
  }

  conversationHistory.push({ role: "user", content: defaultPrompt });
  createMessageBubble("user", rawTrimmed, "", bubbleInfo);

  clearPendingAttachment(false);
  userInput.value = "";
  autoResizeInput();
  setSendingState(true);

  const assistantBubble = createMessageBubble("assistant", "", "");
  const assistantRow = assistantBubble.parentElement;
  assistantBubble.classList.add("streaming");
  assistantBubble.innerHTML = renderShiningTextHtml("Agent K is thinking...");

  try {
    const result = await streamChatToBubble(
      conversationHistory,
      assistantBubble,
      attachment ? attachment.file : null
    );
    finalizeAssistantTurn(assistantRow, assistantBubble, result);
  } catch (err) {
    if (err.name === "AbortError") {
      return;
    }
    setAgentStatusPill(assistantRow, assistantBubble, "");
    assistantRow.classList.add("error");
    const friendlyErr =
      err && err.message && err.message !== "Failed to fetch"
        ? err.message
        : "Network connection interrupted. Please check Agent K server and click Retry.";
    assistantBubble.textContent = friendlyErr;
    showToast(friendlyErr);
    // Remove the unanswered user message so the next turn stays valid.
    if (
      conversationHistory.length > 0 &&
      conversationHistory[conversationHistory.length - 1].role === "user"
    ) {
      conversationHistory.pop();
    }
  } finally {
    assistantBubble.classList.remove("streaming");
    activeController = null;
    setSendingState(false);
    userInput.focus();
  }
}

function resetChat() {
  stopVoiceInput(true);
  stopSpeaking();
  clearVoiceStatus();
  clearPendingAttachment(true);
  setAttachMenuOpen(false);
  sentMediaUrls.forEach((url) => URL.revokeObjectURL(url));
  sentMediaUrls = [];
  if (activeController) {
    activeController.abort();
    activeController = null;
  }
  currentChatId = null;
  conversationHistory = [];
  chatMessages.innerHTML = "";
  chatMessages.appendChild(welcomeScreen);
  renderChatList();
  navigateSameTab("/");
  if (isMobileViewport()) {
    setMobileSidebarOpen(false);
  }
  setSendingState(false);
  userInput.value = "";
  autoResizeInput();
  userInput.focus();
}

sendBtn.addEventListener("click", () => {
  if (sendBtn.classList.contains("stop-mode")) {
    stopAgentExecution();
  }
});

chatForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if (isStreaming) return;
  sendMessage(userInput.value);
});

userInput.addEventListener("input", autoResizeInput);

userInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    sendMessage(userInput.value);
  }
});

micBtn.addEventListener("click", startVoiceInput);
webSearchBtn.addEventListener("click", cycleWebSearchMode);
newChatBtn.addEventListener("click", resetChat);
sidebarNewChatBtn.addEventListener("click", resetChat);
if (liveNavBtn) {
  liveNavBtn.addEventListener("click", (event) => {
    event.preventDefault();
    navigateSameTab("#live-console");
  });
}
sidebarToggleBtn.addEventListener("click", toggleSidebar);
sidebarBackdrop.addEventListener("click", () => setMobileSidebarOpen(false));

initGlowPillButtons();
syncComposerActionButton();
loadChats().then(() => {
  const initialChatId = new URLSearchParams(window.location.search).get("chat");
  if (initialChatId) {
    openSavedChat(initialChatId);
  }
});
userInput.focus();

window.addEventListener("focus", () => {
  if (!userInput.disabled && document.activeElement === document.body) {
    userInput.focus();
  }
});

attachBtn.addEventListener("click", (event) => {
  event.stopPropagation();
  if (isStreaming) return;
  setAttachMenuOpen(attachMenu.hidden);
});

attachMenu.addEventListener("click", (event) => {
  const item = event.target.closest(".attach-menu-item");
  if (!item) return;
  const action = item.getAttribute("data-action");
  setAttachMenuOpen(false);
  if (action === "photo") photoInput.click();
  else if (action === "video") videoInput.click();
  else if (action === "file") fileInput.click();
  else if (action === "avatar") avatarInput.click();
});

photoInput.addEventListener("change", () => {
  selectAttachment(photoInput.files[0], "photo");
  photoInput.value = "";
});

videoInput.addEventListener("change", () => {
  selectAttachment(videoInput.files[0], "video");
  videoInput.value = "";
});

fileInput.addEventListener("change", () => {
  selectAttachment(fileInput.files[0], "file");
  fileInput.value = "";
});

avatarInput.addEventListener("change", () => {
  saveCustomAvatar(avatarInput.files[0]);
  avatarInput.value = "";
});

document.addEventListener("click", (event) => {
  if (!attachMenu.hidden && !attachWrap.contains(event.target)) {
    setAttachMenuOpen(false);
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !attachMenu.hidden) {
    setAttachMenuOpen(false);
  }
});

/* ------------------------------------------------------------------ */
/* Particle Title Canvas Engine (ported from particle-title.tsx)       */
/* ------------------------------------------------------------------ */
(function initParticleTitle() {
  const rootEl = document.getElementById("particle-title-root");
  const cv = document.getElementById("particle-title-canvas");
  const heading = document.getElementById("particle-title-heading");
  if (!rootEl || !cv || !heading) return;

  const titleText = rootEl.getAttribute("data-text") || "What will you create today?";
  const MODES = ["smoke", "vortex", "sand", "burst", "sweep", "absorb"];
  const TIMING = { hold: 5200, field: 1400, travel: 4200 };
  const LIGHT = {
    ink: [32, 32, 32],
    page: [244, 245, 247],
    blobs: [
      { rgb: [176, 196, 214], a: 0.55, fx: 0.04, fy: 0.08, fw: 0.62, fh: 0.78 },
      { rgb: [255, 255, 255], a: 0.85, fx: 0.44, fy: 0.22, fw: 0.54, fh: 0.7 },
      { rgb: [226, 208, 196], a: 0.42, fx: 0.3, fy: 0.44, fw: 0.44, fh: 0.56 },
    ],
  };

  const reduceMq = window.matchMedia("(prefers-reduced-motion: reduce)");
  if (reduceMq.matches) {
    cv.style.display = "none";
    heading.className = "particle-reduced-heading";
    return;
  }

  function createRng(seed) {
    let a = seed >>> 0;
    return () => {
      a = (a + 0x6d2b79f5) >>> 0;
      let t = a;
      t = Math.imul(t ^ (t >>> 15), t | 1);
      t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  const clamp = (t) => (t < 0 ? 0 : t > 1 ? 1 : t);
  const mix = (a, b, t) => a + (b - a) * t;
  const smooth = (t) => {
    const c = clamp(t);
    return c * c * (3 - 2 * c);
  };
  const ease = (t) => {
    const c = clamp(t);
    return c < 0.5 ? 4 * c * c * c : 1 - Math.pow(-2 * c + 2, 3) / 2;
  };

  function createModeBag(seed) {
    const r = createRng(seed);
    let bag = [];
    let last = null;
    return () => {
      if (!bag.length) {
        bag = MODES.slice();
        for (let i = bag.length - 1; i > 0; i--) {
          const j = Math.floor(r() * (i + 1));
          [bag[i], bag[j]] = [bag[j], bag[i]];
        }
        if (bag[bag.length - 1] === last) {
          [bag[0], bag[bag.length - 1]] = [bag[bag.length - 1], bag[0]];
        }
      }
      last = bag.pop();
      return last;
    };
  }

  function blobStrength(b, A, x, y) {
    const bw = b.fw * A.w;
    const bh = b.fh * A.h;
    const cx = A.x + b.fx * A.w + bw / 2;
    const cy = A.y + b.fy * A.h + bh / 2;
    return Math.max(0, 1 - Math.hypot((x - cx) / (bw / 2), (y - cy) / (bh / 2))) * b.a;
  }

  function rimMask(A, x, y) {
    const r = Math.hypot((x - (A.x + A.w / 2)) / (A.w / 2), (y - (A.y + A.h / 2)) / (A.h / 2));
    return r < 0.55 ? 1 : r >= 1 ? 0 : 1 - (r - 0.55) / 0.45;
  }

  function glowAt(pal, A, x, y) {
    let [r, g, b] = pal.page;
    let vis = 0;
    const m = rimMask(A, x, y);
    for (const bl of pal.blobs) {
      const s = blobStrength(bl, A, x, y) * m;
      r = mix(r, bl.rgb[0], s);
      g = mix(g, bl.rgb[1], s);
      b = mix(b, bl.rgb[2], s);
      vis = Math.max(vis, s);
    }
    return { c: [r, g, b], s: vis };
  }

  function sampleFieldPoint(pal, rand, f, A) {
    let best = null;
    for (let k = 0; k < 4; k++) {
      const a = rand() * 6.2832;
      const q = Math.pow(rand(), 0.6);
      const x = f.cx + Math.cos(a) * f.rx * q;
      const y = f.cy + Math.sin(a) * f.ry * q;
      const g = glowAt(pal, A, x, y);
      if (!best || g.s > best.s) best = { x, y, c: g.c, s: g.s };
    }
    return best;
  }

  function plan(mode, p, W, H) {
    switch (mode) {
      case "smoke":
        return { delay: (1 - clamp(p.ny)) * 0.35 + p.r3 * 0.25, bend: (p.r1 - 0.5) * 150 };
      case "vortex":
        return {
          delay: (Math.hypot(p.hx - W / 2, p.hy - H / 2) / Math.max(1, W)) * 0.9 + p.r3 * 0.15,
          bend: (p.r2 > 0.5 ? 1 : -1) * (90 + p.r1 * 140),
        };
      case "sand":
        return { delay: p.nx * 0.6 + p.r3 * 0.18, bend: (p.r1 - 0.5) * 60 };
      case "burst":
        return { delay: p.r3 * 0.1, bend: (p.r2 - 0.5) * 26 };
      case "sweep":
        return { delay: (1 - p.nx) * 0.6 + p.r3 * 0.18, bend: -(60 + p.r1 * 90) };
      default:
        return { delay: p.r1 * 0.55, bend: (p.r2 - 0.5) * 100 };
    }
  }

  function bowAt(a, b, bend, t) {
    const e = ease(t);
    const dx = b[0] - a[0];
    const dy = b[1] - a[1];
    const L = Math.hypot(dx, dy) || 1;
    const bow = Math.sin(e * Math.PI) * bend;
    return [mix(a[0], b[0], e) + (-dy / L) * bow, mix(a[1], b[1], e) + (dx / L) * bow, e];
  }

  const rgbStr = (a, b, t) => {
    const c = (i) => Math.max(0, Math.min(255, Math.round(mix(a[i], b[i], t))));
    return `rgb(${c(0)},${c(1)},${c(2)})`;
  };

  function createEngine(canvasEl, text, pal) {
    const ctx = canvasEl.getContext("2d");
    if (!ctx) return null;
    const textCv = document.createElement("canvas");
    const nextMode = createModeBag((Date.now() & 0xffff) ^ 0x5a5a);
    const INTRO_LEAD = 0.08;
    const FONT_STACK = 'Inter,"PingFang SC","Microsoft YaHei",system-ui,sans-serif';
    let W = 0, H = 0, dpr = 1;
    let field = { cx: 0, cy: 0, rx: 0, ry: 0 };
    let box = { x: 0, y: 0, w: 0, h: 0 };
    let parts = [];
    let phase = "gathering";
    let mode = nextMode();
    let phaseStart = 0;
    let raf = 0;
    let timer = 0;
    let intro = true;
    let active = true;
    let destroyed = false;

    function reroll() {
      const r = createRng((Math.random() * 1e9) | 0);
      for (const p of parts) {
        const q = sampleFieldPoint(pal, r, field, box);
        p.fx = q.x;
        p.fy = q.y;
        p.fc = q.c;
      }
    }

    function build() {
      W = canvasEl.clientWidth;
      H = canvasEl.clientHeight;
      if (!W || !H) return;
      dpr = Math.min(2, window.devicePixelRatio || 1);
      canvasEl.width = Math.max(1, Math.round(W * dpr));
      canvasEl.height = Math.max(1, Math.round(H * dpr));
      textCv.width = canvasEl.width;
      textCv.height = canvasEl.height;
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      const fs = W >= 1100 ? 38 : Math.max(26, Math.min(38, W * 0.05));
      const ty = H / 2;
      box = { x: 0, y: 0, w: W, h: H };
      field = { cx: W / 2, cy: H / 2, rx: Math.min(560, W * 0.4), ry: Math.min(260, H * 0.3) };
      const o = textCv.getContext("2d");
      o.setTransform(dpr, 0, 0, dpr, 0, 0);
      o.clearRect(0, 0, W, H);
      o.font = `500 ${fs}px ${FONT_STACK}`;
      o.textAlign = "center";
      o.textBaseline = "middle";
      const m = o.measureText(text);
      const tx = W / 2 - (m.actualBoundingBoxRight - m.actualBoundingBoxLeft) / 2;
      o.fillStyle = `rgba(${pal.ink.join(",")},.95)`;
      o.fillText(text, tx, ty);
      const tw = m.width;
      const X0 = Math.max(0, Math.floor((tx - tw / 2 - 6) * dpr));
      const X1 = Math.min(canvasEl.width, Math.ceil((tx + tw / 2 + 6) * dpr));
      const Y0 = Math.max(0, Math.floor((ty - fs) * dpr));
      const Y1 = Math.min(canvasEl.height, Math.ceil((ty + fs) * dpr));
      const d = o.getImageData(0, 0, canvasEl.width, canvasEl.height).data;
      let cs = Math.max(2, Math.round(3 * dpr));
      let pts;
      for (;;) {
        pts = [];
        for (let y = Y0; y < Y1; y += cs) {
          for (let x = X0; x < X1; x += cs) {
            const w = Math.min(cs, canvasEl.width - x);
            const h = Math.min(cs, canvasEl.height - y);
            let hit = false;
            for (let yy = y; yy < y + h && !hit; yy++) {
              for (let xx = x; xx < x + w; xx++) {
                if (d[(yy * canvasEl.width + xx) * 4 + 3] > 0) {
                  hit = true;
                  break;
                }
              }
            }
            if (hit) pts.push([x, y, w, h]);
          }
        }
        if (pts.length <= 2400) break;
        cs++;
      }
      let minX = 1e9, maxX = -1e9;
      for (const p of pts) {
        p[4] = (p[0] + p[2] / 2) / dpr;
        p[5] = (p[1] + p[3] / 2) / dpr;
        if (p[4] < minX) minX = p[4];
        if (p[4] > maxX) maxX = p[4];
      }
      const r = createRng(7);
      parts = pts.map((p) => {
        const u = r();
        const size = u < 0.62 ? 0.9 + r() * 0.8 : u < 0.9 ? 1.8 + r() * 1.4 : 3.4 + r() * 3.2;
        return {
          rx: p[0], ry: p[1], rw: p[2], rh: p[3], hx: p[4], hy: p[5],
          nx: (p[4] - minX) / Math.max(1, maxX - minX),
          ny: (p[5] - (ty - fs / 2)) / fs,
          r1: r(), r2: r(), r3: r(), size, fx: 0, fy: 0, fc: [0, 0, 0], lt: 0, bend: 0, pa: 0,
        };
      });
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      reroll();
    }

    function drawRealText() {
      if (!canvasEl.width || !canvasEl.height) return;
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, canvasEl.width, canvasEl.height);
      ctx.globalAlpha = 1;
      ctx.drawImage(textCv, 0, 0);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }

    function frame(now) {
      raf = 0;
      if (!canvasEl.width || !canvasEl.height) return;
      const lead = intro && phase === "gathering" ? INTRO_LEAD : 0;
      const prog = clamp((now - phaseStart) / TIMING.travel + lead);
      const out = phase === "dissolving";
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.clearRect(0, 0, canvasEl.width, canvasEl.height);
      for (const p of parts) {
        const pl = plan(mode, p, W, H);
        const lt = clamp((prog - pl.delay * 0.55) / 0.45);
        p.lt = lt;
        p.bend = pl.bend;
        p.pa = out ? 1 - smooth(lt / 0.18) : smooth((lt - 0.82) / 0.18);
        if (p.pa <= 0.002) continue;
        ctx.globalAlpha = p.pa;
        ctx.drawImage(textCv, p.rx, p.ry, p.rw, p.rh, p.rx, p.ry, p.rw, p.rh);
      }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      for (const p of parts) {
        const lt = p.lt;
        if (lt <= 0 || lt >= 1) continue;
        const a = out ? [p.hx, p.hy] : [p.fx, p.fy];
        const b = out ? [p.fx, p.fy] : [p.hx, p.hy];
        const q = bowAt(a, b, out ? p.bend : -p.bend, lt);
        const e = out ? q[2] : 1 - q[2];
        let alpha = 0.1 + 0.9 * (1 - smooth((e - 0.45) / 0.55));
        alpha *= out ? 1 - smooth((lt - 0.85) / 0.15) : smooth(lt / 0.15) * (1 - p.pa);
        if (alpha <= 0.004) continue;
        ctx.globalAlpha = Math.min(1, alpha);
        ctx.fillStyle = rgbStr(pal.ink, p.fc, smooth(e / 0.6));
        ctx.beginPath();
        ctx.arc(q[0], q[1], (p.size * mix(1, 1.7, smooth(e))) / 2, 0, 6.2832);
        ctx.fill();
      }
      ctx.globalAlpha = 1;
      if (prog < 1) raf = requestAnimationFrame(frame);
      else advance();
    }

    function stopWork() {
      clearTimeout(timer);
      cancelAnimationFrame(raf);
      raf = 0;
    }

    function enter(next) {
      phase = next;
      phaseStart = performance.now();
      stopWork();
      if (!active || destroyed) return;
      if (next === "text") {
        intro = false;
        drawRealText();
        timer = window.setTimeout(advance, TIMING.hold);
      } else if (next === "field") {
        ctx.setTransform(1, 0, 0, 1, 0, 0);
        ctx.clearRect(0, 0, canvasEl.width, canvasEl.height);
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        timer = window.setTimeout(advance, TIMING.field);
      } else {
        if (next === "dissolving") {
          mode = nextMode();
          reroll();
        }
        frame(performance.now());
      }
    }

    function advance() {
      enter(
        phase === "text"
          ? "dissolving"
          : phase === "dissolving"
            ? "field"
            : phase === "field"
              ? "gathering"
              : "text"
      );
    }

    build();
    enter("gathering");
    return {
      setActive(on) {
        if (on === active || destroyed) return;
        active = on;
        if (on) enter(phase);
        else stopWork();
      },
      resize() {
        if (destroyed) return;
        stopWork();
        build();
        if (active) enter(phase);
        else if (phase === "text") drawRealText();
      },
    };
  }

  const engine = createEngine(cv, titleText, LIGHT);
  if (!engine) return;
  let visible = true;
  let size = `${cv.clientWidth}x${cv.clientHeight}`;
  const sync = () => engine.setActive(visible && !document.hidden);
  const io = new IntersectionObserver((entries) => {
    visible = entries[entries.length - 1].isIntersecting;
    sync();
  });
  io.observe(cv);

  let rz = 0;
  const ro = new ResizeObserver(() => {
    const next = `${cv.clientWidth}x${cv.clientHeight}`;
    if (next === size) return;
    size = next;
    clearTimeout(rz);
    rz = window.setTimeout(() => engine.resize(), 200);
  });
  ro.observe(cv);
  document.addEventListener("visibilitychange", sync);
  sync();
})();
