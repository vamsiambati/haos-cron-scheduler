/* WatchAlert Web UI (Home Assistant Ingress compatible) */

const baseHref = window.location.href.split("#")[0].split("?")[0];
const BASE_URL = baseHref.endsWith("/") ? baseHref : `${baseHref}/`;
const apiUrl = (path) => new URL(`api/${path.replace(/^\/+/, "")}`, BASE_URL).href;

if (!Object.hasOwn(HTMLElement.prototype, "popover")) {
  import("https://unpkg.com/@oddbird/popover-polyfill@latest/dist/popover.min.js").catch(() => { });
}

if (!("closedBy" in HTMLDialogElement.prototype)) {
  const isOutside = (e, dialog) => {
    const r = dialog.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
    let pressedOutside = false;
    dialog.addEventListener("pointerdown", (e) => { pressedOutside = isOutside(e, dialog); });
    dialog.addEventListener("pointerup", (e) => {
      if (pressedOutside && isOutside(e, dialog)) dialog.close();
    });
  }
}

const state = {
  health: null,
  jobs: [],
  channels: [],
  runs: [],
  templates: [],
  runningJobIds: new Set(),
  pollTimer: null,
};

const ErrorSync = (() => {
  const announcer = document.getElementById("aria-announcer");
  const flagged = new WeakSet();
  const announced = new WeakSet();
  let timer;

  const linkError = (el, shown) => {
    const errorId = el.dataset?.error;
    if (!errorId) return;
    const ids = (el.getAttribute("aria-describedby") || "")
      .split(/\s+/)
      .filter((id) => id && id !== errorId);
    if (shown) ids.push(errorId);
    if (ids.length) el.setAttribute("aria-describedby", ids.join(" "));
    else el.removeAttribute("aria-describedby");
  };

  const sync = (el, announce = false, forceShow = false) => {
    if (!el?.matches?.("input, select, textarea")) return;
    const supportsUserInvalid = CSS.supports("selector(:user-invalid)");
    const invalid = (supportsUserInvalid && !forceShow)
      ? el.matches(":user-invalid")
      : !el.validity.valid;
    if (!supportsUserInvalid || forceShow) {
      el.classList.toggle("user-invalid-fallback", invalid);
    }
    if (invalid) {
      el.setAttribute("aria-invalid", "true");
      linkError(el, true);
      flagged.add(el);
      if (announce && !announced.has(el)) {
        const errEl = document.getElementById(el.dataset.error || "");
        if (errEl && announcer) {
          clearTimeout(timer);
          timer = setTimeout(() => { announcer.textContent = errEl.textContent.trim(); }, 350);
        }
        announced.add(el);
      }
    } else if (flagged.has(el) || el.getAttribute("aria-invalid") !== "true") {
      el.setAttribute("aria-invalid", "false");
      linkError(el, false);
      flagged.delete(el);
      announced.delete(el);
    }
  };

  const init = (root = document) => {
    root.querySelectorAll("input, select, textarea").forEach((el) => el.setAttribute("aria-invalid", "false"));
    root.addEventListener("blur", (e) => sync(e.target, true), true);
    root.addEventListener("input", (e) => {
      if (e.target.getAttribute?.("aria-invalid") === "true") sync(e.target);
    });
    root.addEventListener("change", (e) => sync(e.target, true), true);
    root.addEventListener("invalid", (e) => {
      announced.add(e.target);
      sync(e.target, false, true);
    }, true);
  };

  const resetForm = (form) => {
    for (const el of form.elements) {
      if (!el.matches?.("input, select, textarea")) continue;
      el.setAttribute("aria-invalid", "false");
      el.classList.remove("user-invalid-fallback");
      linkError(el, false);
      flagged.delete(el);
      announced.delete(el);
    }
  };

  return { init, resetForm, sync };
})();

const CodeEditor = (() => {
  const LANG_LABELS = { python: "Python 3", bash: "Bash", shell: "Shell (sh)" };
  let editor, body, ta, gutterLines, langPill, statsEl, wrapBtn, tabBtn, expandBtn, resizer, runtimeEl;
  let tabIndents = true;
  let isWrapped = false;
  let lastLineCount = 0;
  let mirror = null;

  const insertText = (text) => {
    const { scrollTop, scrollLeft } = ta;
    ta.focus();
    let inserted = false;
    try { inserted = document.execCommand("insertText", false, text); } catch { inserted = false; }
    if (!inserted) {
      ta.setRangeText(text, ta.selectionStart, ta.selectionEnd, "end");
    }
    ta.scrollTop = scrollTop;
    ta.scrollLeft = scrollLeft;
  };

  const syncScroll = () => {
    if (!gutterLines || !ta) return;
    gutterLines.style.transform = `translateY(${-ta.scrollTop}px)`;
  };

  const ensureMirror = () => {
    if (mirror) return mirror;
    mirror = document.createElement("div");
    mirror.setAttribute("aria-hidden", "true");
    Object.assign(mirror.style, {
      position: "fixed",
      top: "-9999px",
      left: "-9999px",
      visibility: "hidden",
      pointerEvents: "none",
      whiteSpace: "pre-wrap",
      overflowWrap: "anywhere",
      boxSizing: "border-box",
      padding: "0",
      border: "0",
    });
    document.body.appendChild(mirror);
    return mirror;
  };

  const updateStats = (lines) => {
    if (!statsEl || !ta) return;
    const pos = ta.selectionStart ?? 0;
    const before = ta.value.slice(0, pos).split("\n");
    const ln = before.length;
    const col = before[before.length - 1].length + 1;
    statsEl.textContent = `Ln ${ln}, Col ${col} \u2022 ${lines.length} ${lines.length === 1 ? "line" : "lines"}`;
  };

  const updateGutter = () => {
    if (!ta || !gutterLines) return;
    const lines = ta.value.split("\n");
    updateStats(lines);

    if (lines.length !== lastLineCount) {
      const frag = document.createDocumentFragment();
      for (let i = 1; i <= lines.length; i += 1) {
        const span = document.createElement("span");
        span.textContent = String(i);
        frag.appendChild(span);
      }
      gutterLines.replaceChildren(frag);
      lastLineCount = lines.length;
    }

    const spans = gutterLines.children;
    if (!isWrapped || ta.offsetParent === null) {
      for (const s of spans) {
        if (s.style.minHeight) s.style.minHeight = "";
      }
      syncScroll();
      return;
    }

    const cs = getComputedStyle(ta);
    const innerWidth = ta.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
    if (innerWidth <= 0) return;

    const m = ensureMirror();
    m.style.width = `${innerWidth}px`;
    m.style.fontFamily = cs.fontFamily;
    m.style.fontSize = cs.fontSize;
    m.style.lineHeight = cs.lineHeight;
    m.style.tabSize = cs.tabSize;

    const mFrag = document.createDocumentFragment();
    for (const line of lines) {
      const row = document.createElement("div");
      row.textContent = line || " ";
      mFrag.appendChild(row);
    }
    m.replaceChildren(mFrag);

    const rows = m.children;
    for (let i = 0; i < spans.length; i += 1) {
      spans[i].style.minHeight = `${rows[i].offsetHeight}px`;
    }
    syncScroll();
  };

  const updateLangBadge = () => {
    if (!langPill || !runtimeEl) return;
    langPill.textContent = LANG_LABELS[runtimeEl.value] || runtimeEl.value || "Code";
  };

  const toggleTabMode = () => {
    tabIndents = !tabIndents;
    tabBtn.setAttribute("aria-pressed", String(tabIndents));
    tabBtn.textContent = tabIndents ? "Tab: Indent" : "Tab: Focus";
  };

  const toggleWrap = () => {
    isWrapped = !isWrapped;
    editor.classList.toggle("is-wrapped", isWrapped);
    ta.wrap = isWrapped ? "soft" : "off";
    wrapBtn.setAttribute("aria-pressed", String(isWrapped));
    updateGutter();
  };

  const setExpanded = (expanded) => {
    editor.classList.toggle("is-expanded", expanded);
    body.style.height = "";
    expandBtn.setAttribute("aria-pressed", String(expanded));
    expandBtn.textContent = expanded ? "Collapse" : "Expand";
    updateGutter();
  };

  const setEditorHeight = (px) => {
    const maxH = Math.max(480, Math.round(window.innerHeight * 0.78));
    const clamped = Math.round(Math.min(maxH, Math.max(160, px)));
    body.style.setProperty("--editor-height", `${clamped}px`);
    if (editor.classList.contains("is-expanded")) {
      body.style.height = `${clamped}px`;
    }
    resizer.setAttribute("aria-valuemax", String(maxH));
    resizer.setAttribute("aria-valuenow", String(clamped));
    updateGutter();
  };

  const handleTabKey = (shiftKey) => {
    const val = ta.value;
    const start = ta.selectionStart;
    const end = ta.selectionEnd;

    if (!shiftKey && start === end) {
      insertText("    ");
      updateGutter();
      return;
    }

    const lineStart = val.lastIndexOf("\n", start - 1) + 1;
    const effectiveEnd = (end > lineStart && val[end - 1] === "\n") ? end - 1 : end;
    const rawLineEnd = val.indexOf("\n", effectiveEnd);
    const lineEnd = rawLineEnd === -1 ? val.length : rawLineEnd;
    const block = val.slice(lineStart, lineEnd).split("\n");

    let firstDelta = 0;
    let totalDelta = 0;
    const nextBlock = block.map((line, idx) => {
      if (!shiftKey) {
        if (idx === 0) firstDelta = 4;
        totalDelta += 4;
        return `    ${line}`;
      }
      const m = line.match(/^(?: {1,4}|\t)/);
      const removed = m ? m[0].length : 0;
      if (idx === 0) firstDelta = -removed;
      totalDelta -= removed;
      return line.slice(removed);
    });

    const { scrollTop, scrollLeft } = ta;
    ta.setRangeText(nextBlock.join("\n"), lineStart, lineEnd, "preserve");
    const nextStart = Math.max(lineStart, start + firstDelta);
    const nextEnd = Math.max(nextStart, end + totalDelta);
    ta.setSelectionRange(nextStart, nextEnd);
    ta.scrollTop = scrollTop;
    ta.scrollLeft = scrollLeft;
    updateGutter();
  };

  const handleEnterKey = (e) => {
    const start = ta.selectionStart;
    if (start !== ta.selectionEnd) return;
    const lineStart = ta.value.lastIndexOf("\n", start - 1) + 1;
    const lineBefore = ta.value.slice(lineStart, start);
    let indent = (lineBefore.match(/^[ \t]*/) || [""])[0];
    if (runtimeEl?.value === "python" && lineBefore.trimEnd().endsWith(":")) {
      indent += "    ";
    }
    if (!indent) return;
    e.preventDefault();
    insertText(`\n${indent}`);
    updateGutter();
  };

  const init = () => {
    editor = document.getElementById("job-command-editor");
    body = document.getElementById("code-editor-body");
    ta = document.getElementById("job-command");
    gutterLines = document.getElementById("code-gutter-lines");
    langPill = document.getElementById("code-editor-lang");
    statsEl = document.getElementById("code-editor-stats");
    wrapBtn = document.getElementById("btn-code-wrap");
    tabBtn = document.getElementById("btn-code-tab");
    expandBtn = document.getElementById("btn-code-expand");
    resizer = document.getElementById("code-editor-resizer");
    runtimeEl = document.getElementById("job-runtime");
    if (!editor || !ta) return;

    ta.addEventListener("input", updateGutter);
    ta.addEventListener("scroll", syncScroll);
    ta.addEventListener("click", () => updateStats(ta.value.split("\n")));
    ta.addEventListener("keyup", () => updateStats(ta.value.split("\n")));
    ta.addEventListener("keydown", (e) => {
      if (e.isComposing) return;
      if (e.ctrlKey && !e.metaKey && !e.altKey && e.key.toLowerCase() === "m") {
        e.preventDefault();
        toggleTabMode();
        return;
      }
      if (e.key === "Tab" && tabIndents && !e.ctrlKey && !e.metaKey && !e.altKey) {
        e.preventDefault();
        handleTabKey(e.shiftKey);
        return;
      }
      if (e.key === "Enter" && !e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey) {
        handleEnterKey(e);
      }
    });

    runtimeEl?.addEventListener("change", updateLangBadge);
    wrapBtn.addEventListener("click", toggleWrap);
    tabBtn.addEventListener("click", toggleTabMode);
    expandBtn.addEventListener("click", () => {
      setExpanded(!editor.classList.contains("is-expanded"));
      ta.focus();
    });

    resizer.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      resizer.setPointerCapture(e.pointerId);
      const startY = e.clientY;
      const startH = body.getBoundingClientRect().height;
      const onMove = (ev) => setEditorHeight(startH + (ev.clientY - startY));
      const onUp = () => {
        resizer.removeEventListener("pointermove", onMove);
        resizer.removeEventListener("pointerup", onUp);
        resizer.removeEventListener("pointercancel", onUp);
      };
      resizer.addEventListener("pointermove", onMove);
      resizer.addEventListener("pointerup", onUp);
      resizer.addEventListener("pointercancel", onUp);
    });

    resizer.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
      e.preventDefault();
      const step = e.shiftKey ? 64 : 24;
      const cur = body.getBoundingClientRect().height;
      setEditorHeight(cur + (e.key === "ArrowDown" ? step : -step));
    });

    if ("ResizeObserver" in window) {
      new ResizeObserver(() => {
        if (isWrapped) updateGutter();
        else syncScroll();
      }).observe(ta);
    }

    updateLangBadge();
    updateGutter();
  };

  const refresh = ({ resetExpand = false } = {}) => {
    if (!editor) return;
    if (resetExpand && editor.classList.contains("is-expanded")) {
      setExpanded(false);
    }
    updateLangBadge();
    updateGutter();
  };

  return { init, refresh };
})();

let toastReturnFocusEl = null;

function isPopoverOpen(el) {
  try {
    return el.matches(":popover-open");
  } catch {
    return el.classList.contains(":popover-open");
  }
}

function syncToastRegionVisibility(region) {
  if (region.children.length > 0) {
    let shown = false;
    if (typeof region.showPopover === "function") {
      try {
        if (!isPopoverOpen(region)) region.showPopover();
        shown = true;
      } catch { }
    }
    if (!shown) region.classList.add("is-open");
  } else {
    if (typeof region.hidePopover === "function") {
      try {
        if (isPopoverOpen(region)) region.hidePopover();
      } catch { }
    }
    region.classList.remove("is-open", ":popover-open");
  }
}

function showToast(message, variant = "ok", timeoutMs = 4500) {
  if (document.querySelector("dialog[open]")) {
    const announcer = document.getElementById("aria-announcer");
    if (announcer) announcer.textContent = message;
    return;
  }
  const region = document.getElementById("toast-region");
  if (!region.children.length && document.activeElement && !region.contains(document.activeElement)) {
    toastReturnFocusEl = document.activeElement;
  }

  const toast = document.createElement("div");
  toast.className = `toast toast-${variant}`;

  const text = document.createElement("span");
  text.textContent = message;

  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "icon-btn";
  closeBtn.setAttribute("aria-label", "Dismiss notification");
  closeBtn.textContent = "×";

  let timer;
  let removed = false;
  const removeToast = () => {
    if (removed) return;
    removed = true;
    clearTimeout(timer);
    const wasFocused = toast.contains(document.activeElement);
    const sibling = toast.nextElementSibling || toast.previousElementSibling;
    toast.remove();
    syncToastRegionVisibility(region);
    if (wasFocused) {
      const nextFocus = sibling?.querySelector("button")
        || (toastReturnFocusEl?.isConnected ? toastReturnFocusEl : null);
      nextFocus?.focus?.();
    }
    if (!region.children.length) toastReturnFocusEl = null;
  };
  closeBtn.addEventListener("click", removeToast);

  toast.append(text, closeBtn);
  region.append(toast);
  syncToastRegionVisibility(region);

  if ("ariaNotify" in document) {
    try { document.ariaNotify(message); } catch { }
  } else {
    const announcer = document.getElementById("aria-announcer");
    if (announcer) announcer.textContent = message;
  }

  timer = setTimeout(removeToast, timeoutMs);
  toast.addEventListener("focusin", () => clearTimeout(timer));
  toast.addEventListener("focusout", () => {
    if (!removed) timer = setTimeout(removeToast, 2500);
  });
}

async function apiFetch(path, options = {}) {
  const resp = await fetch(apiUrl(path), {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const text = await resp.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!resp.ok) {
    const detail = data?.detail || resp.statusText || "Request failed";
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return data;
}

function fmtDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, { dateStyle: "short", timeStyle: "short" });
}

function statusPill(status) {
  if (status === "matched") return `<span class="pill pill-ok">Matched</span>`;
  if (status === "ok") return `<span class="pill pill-muted">Checked (No match)</span>`;
  if (status === "blocked") return `<span class="pill pill-warn">Blocked (Anti-bot)</span>`;
  if (status === "error") return `<span class="pill pill-err">Error</span>`;
  return `<span class="pill pill-muted">${escapeHtml(status || "Never run")}</span>`;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function renderStats() {
  document.getElementById("stat-total-jobs").textContent = String(state.jobs.length);
  document.getElementById("stat-active-jobs").textContent = String(state.jobs.filter((j) => j.enabled).length);
  document.getElementById("stat-channels").textContent = String(state.channels.filter((c) => c.enabled).length);
  document.getElementById("stat-notified").textContent = String(state.runs.filter((r) => r.notified).length);

  const pill = document.getElementById("ha-status-pill");
  const pw = state.health?.playwright_available ? "Playwright Ready" : "HTTP Only";
  if (state.health?.supervisor_connected) {
    pill.textContent = `HA Connected • ${pw} • ${state.health.timezone}`;
    pill.className = "pill pill-ok";
  } else {
    pill.textContent = `Standalone • ${pw} • ${state.health?.timezone || "UTC"}`;
    pill.className = "pill pill-muted";
  }
}

function renderJobs() {
  const tbody = document.getElementById("jobs-tbody");
  const empty = document.getElementById("jobs-empty");
  const wrap = document.getElementById("jobs-table-wrap");

  if (!state.jobs.length) {
    empty.hidden = false;
    wrap.hidden = true;
    tbody.innerHTML = "";
    return;
  }
  empty.hidden = true;
  wrap.hidden = false;

  tbody.innerHTML = state.jobs.map((job) => {
    const cfg = job.config || {};
    const urlCount = Array.isArray(cfg.urls) ? cfg.urls.length : 0;
    const firstUrl = urlCount ? cfg.urls[0] : cfg.url;
    const rawTarget = firstUrl || cfg.script || cfg.command || cfg.reminder_message || "—";
    const moreUrls = urlCount > 1 ? ` (+${urlCount - 1} more)` : "";
    const clip = (str) => (str.length > 90 ? `${str.slice(0, 89)}…` : str);
    const target = clip(String(rawTarget)) + moreUrls;
    const targetTitle = urlCount > 1 ? cfg.urls.join("\n") : (firstUrl || "");
    const typeLabel = job.job_type === "http" && cfg.render_js
      ? "HTTP + JS"
      : (job.job_type === "command" ? `CODE (${(cfg.runtime || "shell").toUpperCase()})` : job.job_type.toUpperCase());

    const running = Boolean(job.is_running || state.runningJobIds.has(job.id));
    const statusHtml = running
      ? `<span class="pill pill-running"><span class="spinner" aria-hidden="true"></span> Running…</span>`
      : statusPill(job.last_status);
    const statusSub = running
      ? "Executing check now…"
      : escapeHtml(job.last_summary || "Not run yet");
    const runBtnHtml = running
      ? `<button type="button" class="btn btn-sm btn-primary" data-action="run-job" data-id="${job.id}" disabled aria-busy="true"><span class="spinner" aria-hidden="true"></span> Running…</button>`
      : `<button type="button" class="btn btn-sm btn-primary" data-action="run-job" data-id="${job.id}">Run</button>`;

    return `
      <tr>
        <th scope="row">
          ${escapeHtml(job.name)}
          <span class="cell-sub mono">${escapeHtml(job.ha_binary_sensor)}</span>
          ${job.description ? `<span class="cell-sub">${escapeHtml(job.description)}</span>` : ""}
        </th>
        <td>
          <span class="pill pill-muted">${escapeHtml(typeLabel)}</span>
          <span class="cell-sub mono" title="${escapeHtml(targetTitle)}">${escapeHtml(target)}</span>
        </td>
        <td>
          <span class="mono">${escapeHtml(job.cron_expr)}</span>
          <span class="cell-sub">${escapeHtml(job.timezone)} &bull; Next: ${escapeHtml(fmtDate(job.next_run_at))}</span>
        </td>
        <td>
          ${statusHtml}
          <span class="cell-sub">${statusSub}</span>
        </td>
        <td>
          <button type="button" class="btn btn-sm ${job.enabled ? "btn-secondary" : "btn-ghost"}" data-action="toggle-job" data-id="${job.id}">
            ${job.enabled ? "Enabled" : "Paused"}
          </button>
        </td>
        <td>
          <div class="action-row">
            ${runBtnHtml}
            <button type="button" class="btn btn-sm btn-secondary" data-action="history-job" data-id="${job.id}">Logs</button>
            <button type="button" class="btn btn-sm btn-secondary" data-action="edit-job" data-id="${job.id}">Edit</button>
            <button type="button" class="btn btn-sm btn-danger" data-action="delete-job" data-id="${job.id}">Delete</button>
          </div>
        </td>
      </tr>
    `;
  }).join("");
}

function renderChannels() {
  const tbody = document.getElementById("channels-tbody");
  tbody.innerHTML = state.channels.map((ch) => {
    const cfg = ch.config || {};
    const target = cfg.service || cfg.event_name || cfg.url || cfg.webhook_url || cfg.chat_id || "Persistent Notification";
    return `
      <tr>
        <th scope="row">${escapeHtml(ch.name)}</th>
        <td><span class="pill pill-muted">${escapeHtml(ch.channel_type)}</span></td>
        <td class="mono cell-target" title="${escapeHtml(target)}">${escapeHtml(target)}</td>
        <td>${ch.is_default ? "Default" : "Optional"}</td>
        <td>${ch.enabled ? '<span class="pill pill-ok">Enabled</span>' : '<span class="pill pill-muted">Disabled</span>'}</td>
        <td>
          <div class="action-row">
            <button type="button" class="btn btn-sm btn-secondary" data-action="test-channel" data-id="${ch.id}">Test</button>
            <button type="button" class="btn btn-sm btn-secondary" data-action="edit-channel" data-id="${ch.id}">Edit</button>
            <button type="button" class="btn btn-sm btn-danger" data-action="delete-channel" data-id="${ch.id}">Delete</button>
          </div>
        </td>
      </tr>
    `;
  }).join("");
}

function renderRunDetailsBody(d) {
  if (!d || !Object.keys(d).length) return `<p class="muted">No details were recorded for this run.</p>`;
  const fmt = (v) => (v !== null && typeof v === "object" ? JSON.stringify(v) : String(v));
  const kv = (obj) => {
    const rows = Object.entries(obj).filter(([, v]) => v !== null && v !== undefined && v !== "");
    return rows.length
      ? `<dl class="kv">${rows.map(([k, v]) => `<dt>${escapeHtml(k)}</dt><dd>${escapeHtml(fmt(v))}</dd>`).join("")}</dl>`
      : "";
  };
  const headerBlock = (h) => (h && Object.keys(h).length
    ? `<pre class="excerpt">${escapeHtml(Object.entries(h).map(([k, v]) => `${k}: ${v}`).join("\n"))}</pre>`
    : "");
  const textBlock = (label, text) => (text
    ? `<p class="muted">${escapeHtml(label)}</p><pre class="excerpt">${escapeHtml(text)}</pre>`
    : "");

  const parts = [];
  if (d.request) {
    const { headers, ...rest } = d.request;
    parts.push(`<h4>Request</h4>${kv(rest)}${headerBlock(headers)}`);
  }
  if (Array.isArray(d.attempts) && d.attempts.length) {
    const items = d.attempts.map((a) => {
      const outcome = a.error
        ? `error: ${a.error}`
        : `HTTP ${a.status}, ${a.body_chars} chars${a.blocked ? ", blocked by anti-bot page" : ""}`;
      return `<li>${escapeHtml(a.fetcher)}: ${escapeHtml(outcome)} (${a.ms ?? "?"} ms)</li>`;
    }).join("");
    parts.push(`<h4>Attempts</h4><ol class="attempts">${items}</ol>`);
  }
  if (d.response) {
    const { headers, body_excerpt: body, ...rest } = d.response;
    parts.push(`<h4>Response</h4>${kv(rest)}${headerBlock(headers)}${textBlock(`Body (first ${(body || "").length} chars)`, body)}`);
  }
  if (d.evaluation) parts.push(`<h4>Evaluation</h4>${kv(d.evaluation)}`);
  if (d.command) {
    const { stdout, stderr, ...rest } = d.command;
    parts.push(`<h4>Command</h4>${kv(rest)}${textBlock("stdout", stdout)}${textBlock("stderr", stderr)}`);
  }
  if (Array.isArray(d.urls)) {
    d.urls.forEach((u, i) => {
      parts.push(`<details class="run-details"><summary>URL ${i + 1}: ${escapeHtml(u.url || "")} (${escapeHtml(u.status || "")})</summary>`
        + `<p>${escapeHtml(u.summary || "")}</p>${renderRunDetailsBody(u.details || {})}</details>`);
    });
  }
  if (Array.isArray(d.webhooks)) {
    d.webhooks.forEach((w) => {
      const req = w.request || {};
      const resp = w.response || {};
      const statusText = w.error
        ? `error: ${w.error}`
        : `HTTP ${resp.status ?? "?"}`;
      const { headers: reqHeaders, body: reqBody, ...reqRest } = req;
      const reqMeta = { ...reqRest, ...(w.ms !== undefined ? { ms: w.ms } : {}) };
      const { headers: respHeaders, body_excerpt: respBody, ...respRest } = resp;
      parts.push(
        `<details class="run-details" open>`
        + `<summary>Webhook: ${escapeHtml(w.channel_name || "Webhook")} (${escapeHtml(req.method || "POST")} ${escapeHtml(req.url || "")} &rarr; ${escapeHtml(statusText)})</summary>`
        + `<h4>Webhook Request</h4>${kv(reqMeta)}${headerBlock(reqHeaders)}${textBlock("Body", reqBody)}`
        + (w.error && !resp.status ? `<p class="error-msg" style="display:block">${escapeHtml(w.error)}</p>` : "")
        + (Object.keys(resp).length
          ? `<h4>Webhook Response</h4>${kv(respRest)}${headerBlock(respHeaders)}${textBlock(`Body (first ${(respBody || "").length} chars)`, respBody)}`
          : "")
        + `</details>`
      );
    });
  }
  if (d.truncated) parts.push(`<p class="muted">Some details were trimmed to fit the storage limit.</p>`);
  parts.push(`<details><summary class="muted">Raw JSON</summary><pre class="excerpt">${escapeHtml(JSON.stringify(d, null, 2))}</pre></details>`);
  return parts.join("");
}

function renderRunDetails(d) {
  if (!d || !Object.keys(d).length) return "";
  return `<details class="run-details"><summary>Request &amp; response details</summary>${renderRunDetailsBody(d)}</details>`;
}

// Runs table: details are fetched per run on first expand (the 15s dashboard poll stays lightweight).
function renderLazyRunDetails(run) {
  if (!run.has_details) return "";
  const cached = state.runDetails?.[run.id];
  return `<details class="run-details" data-run-id="${escapeHtml(run.id)}">`
    + `<summary>Request &amp; response details</summary>`
    + `<div class="run-details-body">${cached ? renderRunDetailsBody(cached) : `<p class="muted">Loading…</p>`}</div></details>`;
}

document.getElementById("runs-tbody").addEventListener("toggle", async (e) => {
  const el = e.target;
  if (!(el instanceof HTMLDetailsElement) || !el.open || !el.dataset.runId) return;
  const runId = el.dataset.runId;
  state.runDetails = state.runDetails || {};
  if (state.runDetails[runId]) return;
  const body = el.querySelector(".run-details-body");
  try {
    const run = await apiFetch(`runs/${encodeURIComponent(runId)}`);
    state.runDetails[runId] = run.details || {};
    body.innerHTML = renderRunDetailsBody(state.runDetails[runId]);
  } catch (err) {
    body.innerHTML = `<p class="error-msg" style="display:block">Could not load details: ${escapeHtml(err.message)}</p>`;
  }
}, true);

function renderRuns({ background = false } = {}) {
  const tbody = document.getElementById("runs-tbody");
  const clearBtn = document.getElementById("btn-clear-runs");
  if (clearBtn) clearBtn.disabled = !state.runs.length;
  if (!state.runs.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="muted">No job executions recorded yet.</td></tr>`;
    return;
  }
  // A background poll must not rebuild the table while the user reads an expanded run (keeps scroll and
  // selection). User actions (Refresh, Run now, saves) do rebuild, re-opening expanded runs from the cache.
  const expanded = [...tbody.querySelectorAll("details[data-run-id][open]")].map((el) => el.dataset.runId);
  if (background && expanded.length) return;
  tbody.innerHTML = state.runs.map((run) => `
    <tr>
      <th scope="row">${escapeHtml(run.job_name || run.job_id)}</th>
      <td>${escapeHtml(fmtDate(run.started_at))}</td>
      <td>${statusPill(run.status)}</td>
      <td>${run.notified ? '<span class="pill pill-ok">Sent</span>' : "No"}</td>
      <td>${escapeHtml(run.summary)}${run.error ? `<span class="cell-sub">${escapeHtml(run.error)}</span>` : ""}${renderLazyRunDetails(run)}</td>
      <td>${run.duration_ms} ms</td>
      <td><button type="button" class="btn btn-sm btn-danger" data-action="delete-run" data-id="${run.id}">Delete</button></td>
    </tr>
  `).join("");
  expanded.forEach((id) => {
    const el = tbody.querySelector(`details[data-run-id="${CSS.escape(id)}"]`);
    if (el) el.open = true;
  });
}

const WEB_MODES = {
  http: [
    ["contains_all", "Contains ALL keywords"],
    ["contains_any", "Contains ANY keyword"],
    ["not_contains", "Does NOT contain keyword"],
    ["regex", "Matches Regex"],
    ["status_code", "HTTP Status Code equals"],
    ["content_changed", "Content Changed since last run"],
  ],
  api: [
    ["truthy", "Extracted JSON value is truthy"],
    ["equals", "Equals value"],
    ["not_equals", "Not equals value"],
    ["contains", "Contains text"],
    ["regex", "Matches Regex"],
    ["gt", "Number > value"],
    ["lt", "Number < value"],
    ["len_gt", "Array/Object length > value"],
    ["content_changed", "Value Changed since last run"],
  ],
};

function updateJobTypeFields(jobType, selectedMode = null) {
  const fsWeb = document.getElementById("fs-web");
  const fsCmd = document.getElementById("fs-command");
  const fsRem = document.getElementById("fs-reminder");
  const wrapCss = document.getElementById("wrap-css-selector");
  const wrapJson = document.getElementById("wrap-json-path");
  const wrapPlaywright = document.getElementById("wrap-playwright-opts");
  const modeSelect = document.getElementById("job-web-mode");

  fsWeb.hidden = !(jobType === "http" || jobType === "api");
  fsCmd.hidden = jobType !== "command";
  fsRem.hidden = jobType !== "reminder";

  document.getElementById("job-url").required = (jobType === "http" || jobType === "api");
  syncUrlField();
  document.getElementById("job-command").required = (jobType === "command");
  document.getElementById("job-reminder-msg").required = (jobType === "reminder");

  if (jobType === "http" || jobType === "api") {
    wrapCss.hidden = jobType !== "http";
    wrapPlaywright.hidden = jobType !== "http";
    wrapJson.hidden = jobType !== "api";
    const opts = WEB_MODES[jobType];
    modeSelect.innerHTML = opts.map(([val, label]) => `<option value="${val}">${label}</option>`).join("");
    if (selectedMode) modeSelect.value = selectedMode;
  } else if (jobType === "command") {
    CodeEditor.refresh();
  }
}

function collectWebhookOverrideDrafts() {
  const drafts = {};
  document.querySelectorAll("#job-webhook-overrides [data-webhook-override-id]").forEach((card) => {
    const chId = card.dataset.webhookOverrideId;
    const rawHeaders = card.querySelector("[data-webhook-headers]")?.value ?? "";
    const rawBody = card.querySelector("[data-webhook-body]")?.value ?? "";
    drafts[chId] = { rawHeaders, rawBody };
  });
  return drafts;
}

function renderJobWebhookOverrides(savedOverrides = null) {
  const wrap = document.getElementById("job-webhook-overrides");
  const drafts = savedOverrides ? {} : collectWebhookOverrideDrafts();
  const checkedWebhooks = [...document.querySelectorAll('#job-channels-list input[name="job_channel_id"]:checked')]
    .map((el) => state.channels.find((c) => c.id === el.value))
    .filter((ch) => ch && ch.channel_type === "webhook");

  if (!checkedWebhooks.length) {
    wrap.hidden = true;
    wrap.innerHTML = "";
    return;
  }

  wrap.hidden = false;
  wrap.innerHTML = checkedWebhooks.map((ch) => {
    const method = (ch.config?.method || "POST").toUpperCase();
    const isPost = method === "POST";
    const ov = savedOverrides?.[ch.id];
    const draft = drafts[ch.id];
    const headersVal = draft
      ? draft.rawHeaders
      : (ov?.headers && Object.keys(ov.headers).length ? JSON.stringify(ov.headers, null, 2) : "");
    const bodyVal = draft
      ? draft.rawBody
      : (ov?.body === undefined || ov?.body === null
        ? ""
        : (typeof ov.body === "string" ? ov.body : JSON.stringify(ov.body, null, 2)));
    return `
      <fieldset class="sub-fieldset" data-webhook-override-id="${ch.id}">
        <legend>Webhook Headers${isPost ? " &amp; Body" : ""}: ${escapeHtml(ch.name)} (${escapeHtml(method)})</legend>
        <div class="form-grid">
          <div class="field span-2">
            <label>Headers (JSON) <span class="hint">(optional; merges with channel defaults, supports {{...}})</span></label>
            <textarea class="mono code-area" data-webhook-headers rows="2" placeholder='{"Authorization": "Bearer ...", "X-Job": "{{job_slug}}"}'>${escapeHtml(headersVal)}</textarea>
          </div>
          ${isPost ? `
          <div class="field span-2">
            <label>Body (JSON or Text) <span class="hint">(optional; supports {{title}}, {{message}}, {{summary}}, {{payload}}, {{matched}}, {{target}}, {{job_name}}, {{timestamp}}, {{#if matched}}...{{/if}})</span></label>
            <textarea class="mono code-area" data-webhook-body rows="4" placeholder='{"title": "{{title}}", "message": "{{message}}", "matched": {{matched}}, "url": "{{target}}"}'>${escapeHtml(bodyVal)}</textarea>
          </div>` : `<div class="field span-2"><span class="hint">GET webhooks do not send a request body.</span></div>`}
        </div>
      </fieldset>
    `;
  }).join("");
}

function populateJobChannelsCheckboxes(selectedIds = [], webhookOverrides = {}) {
  const wrap = document.getElementById("job-channels-list");
  if (!state.channels.length) {
    wrap.innerHTML = `<span class="muted">No channels configured.</span>`;
    renderJobWebhookOverrides({});
    return;
  }
  const selected = new Set(selectedIds);
  wrap.innerHTML = state.channels.map((ch) => `
    <label>
      <input type="checkbox" name="job_channel_id" value="${ch.id}" ${selected.has(ch.id) ? "checked" : ""}>
      ${escapeHtml(ch.name)} (${escapeHtml(ch.channel_type)})
    </label>
  `).join("");
  renderJobWebhookOverrides(webhookOverrides);
}

function openJobDialog(job = null) {
  const dialog = document.getElementById("job-dialog");
  const form = document.getElementById("job-form");
  form.reset();
  ErrorSync.resetForm(form);
  document.getElementById("cron-preview-box").hidden = true;

  const isEdit = Boolean(job && job.id);
  document.getElementById("job-dialog-title").textContent = isEdit ? "Edit Job" : "New Job";
  document.getElementById("job-id").value = isEdit ? job.id : "";

  const tz = job?.timezone || state.health?.timezone || "Asia/Kolkata";
  document.getElementById("job-name").value = job?.name || "";
  document.getElementById("job-desc").value = job?.description || "";
  document.getElementById("job-type").value = job?.job_type || "http";
  document.getElementById("job-timezone").value = tz;
  document.getElementById("job-cron").value = job?.cron_expr || "*/5 * * * *";
  document.getElementById("job-notify-on").value = job?.notify_on || "match";
  document.getElementById("job-cooldown").value = job?.cooldown_minutes ?? 60;
  document.getElementById("job-notify-error").checked = Boolean(job?.notify_on_error);
  document.getElementById("job-enabled").checked = job ? Boolean(job.enabled) : true;
  document.getElementById("job-publish-ha").checked = job ? job.publish_ha_entity !== false : true;
  document.getElementById("job-fire-ha").checked = job ? job.fire_ha_event !== false : true;
  document.getElementById("job-ha-event").value = job?.ha_event_name || "watchalert_triggered";
  document.getElementById("job-msg-title").value = job?.message_title || "WatchAlert: {{job_name}}";
  document.getElementById("job-msg-template").value = job?.message_template || "{{summary}}\nTarget: {{target}}\nChecked at: {{timestamp}}";

  const cfg = job?.config || {};
  updateJobTypeFields(job?.job_type || "http", cfg.match_mode);
  document.getElementById("job-url").value = (Array.isArray(cfg.urls) && cfg.urls.length ? cfg.urls : [cfg.url || ""]).join("\n");
  document.getElementById("job-multi-match").value = cfg.multi_match === "all" ? "all" : "any";
  syncUrlField();
  document.getElementById("job-method").value = cfg.method || "GET";
  document.getElementById("job-css").value = cfg.css_selector || "";
  document.getElementById("job-json-path").value = cfg.json_path || "";
  document.getElementById("job-web-value").value = cfg.match_value || "";
  document.getElementById("job-headers").value = cfg.headers ? JSON.stringify(cfg.headers) : "";
  document.getElementById("job-http-client").value = ["node", "httpx"].includes(cfg.http_client) ? cfg.http_client : "auto";

  const renderJs = Boolean(cfg.render_js);
  document.getElementById("job-render-js").checked = renderJs;
  document.getElementById("playwright-extra").hidden = !renderJs;
  document.getElementById("job-wait-selector").value = cfg.wait_for_selector || "";
  document.getElementById("job-wait-ms").value = cfg.wait_ms ?? 1500;

  document.getElementById("job-runtime").value = cfg.runtime || "python";
  document.getElementById("job-cmd-timeout").value = cfg.timeout_seconds ?? 60;
  document.getElementById("job-command").value = cfg.script || cfg.command || "";
  document.getElementById("job-cmd-mode").value = cfg.match_mode || "exit_zero";
  document.getElementById("job-cmd-value").value = cfg.match_value || "";
  document.getElementById("job-reminder-msg").value = cfg.reminder_message || "";

  populateJobChannelsCheckboxes(job?.channel_ids || [], cfg.webhook_overrides || {});
  dialog.showModal();
  syncUrlField();
  CodeEditor.refresh({ resetExpand: true });
}

function renderChannelDynamicFields(type, cfg = {}) {
  const wrap = document.getElementById("ch-dynamic-fields");
  if (type === "ha_notify") {
    wrap.innerHTML = `
      <div class="field">
        <label for="ch-ha-service">Home Assistant Service *</label>
        <input type="text" id="ch-ha-service" required value="${escapeHtml(cfg.service || "notify.notify")}" placeholder="notify.mobile_app_iphone">
      </div>`;
  } else if (type === "ha_persistent") {
    wrap.innerHTML = `
      <div class="field">
        <label for="ch-ha-notif-id">Notification ID Prefix <span class="hint">(optional)</span></label>
        <input type="text" id="ch-ha-notif-id" value="${escapeHtml(cfg.notification_id || "")}" placeholder="watchalert">
      </div>`;
  } else if (type === "ha_service") {
    const rawData = cfg.service_data ? JSON.stringify(cfg.service_data, null, 2) : '{\n  "entity_id": "script.my_alert"\n}';
    wrap.innerHTML = `
      <div class="form-grid">
        <div class="field span-2">
          <label for="ch-ha-any-service">Home Assistant Service *</label>
          <input type="text" id="ch-ha-any-service" required value="${escapeHtml(cfg.service || "")}" placeholder="script.turn_on or light.turn_on">
        </div>
        <div class="field span-2">
          <label for="ch-ha-service-data">Service Data JSON <span class="hint">(supports {{title}}, {{message}}, {{summary}})</span></label>
          <textarea id="ch-ha-service-data" class="mono code-area" rows="4">${escapeHtml(rawData)}</textarea>
        </div>
      </div>`;
  } else if (type === "ha_event") {
    wrap.innerHTML = `
      <div class="field">
        <label for="ch-ha-event-name">Home Assistant Event Name *</label>
        <input type="text" id="ch-ha-event-name" required value="${escapeHtml(cfg.event_name || "watchalert_triggered")}" placeholder="watchalert_triggered">
      </div>`;
  } else if (type === "webhook") {
    const method = (cfg.method || "POST").toUpperCase() === "GET" ? "GET" : "POST";
    const rawHeaders = cfg.headers && Object.keys(cfg.headers).length ? JSON.stringify(cfg.headers, null, 2) : "";
    const rawBody = cfg.body === undefined || cfg.body === null
      ? ""
      : (typeof cfg.body === "string" ? cfg.body : JSON.stringify(cfg.body, null, 2));
    wrap.innerHTML = `
      <div class="form-grid">
        <div class="field">
          <label for="ch-url">Webhook URL *</label>
          <input type="url" id="ch-url" required value="${escapeHtml(cfg.url || "")}" placeholder="https://example.com/webhook">
        </div>
        <div class="field">
          <label for="ch-webhook-method">HTTP Method</label>
          <select id="ch-webhook-method">
            <option value="POST" ${method === "POST" ? "selected" : ""}>POST</option>
            <option value="GET" ${method === "GET" ? "selected" : ""}>GET</option>
          </select>
        </div>
        <div class="field span-2">
          <label for="ch-webhook-headers">Headers (JSON) <span class="hint">(optional; supports {{job_name}}, {{title}}, {{summary}}, etc.)</span></label>
          <textarea id="ch-webhook-headers" class="mono code-area" rows="2" placeholder='{"Authorization": "Bearer ...", "X-Job": "{{job_slug}}"}'>${escapeHtml(rawHeaders)}</textarea>
        </div>
        <div class="field span-2" id="ch-webhook-body-wrap" ${method === "POST" ? "" : "hidden"}>
          <label for="ch-webhook-body">Body (JSON or Text) <span class="hint">(POST only; leave blank for default JSON payload; supports {{title}}, {{message}}, {{summary}}, {{payload}}, {{matched}}, {{target}}, {{#if matched}}...{{/if}})</span></label>
          <textarea id="ch-webhook-body" class="mono code-area" rows="4" placeholder='{"title": "{{title}}", "message": "{{message}}", "matched": {{matched}}, "url": "{{target}}"}'>${escapeHtml(rawBody)}</textarea>
        </div>
      </div>`;
    document.getElementById("ch-webhook-method").addEventListener("change", (ev) => {
      document.getElementById("ch-webhook-body-wrap").hidden = ev.target.value !== "POST";
    });
  } else if (type === "ntfy") {
    wrap.innerHTML = `
      <div class="field">
        <label for="ch-url">ntfy Topic URL *</label>
        <input type="url" id="ch-url" required value="${escapeHtml(cfg.url || "")}" placeholder="https://ntfy.sh/my-home-alerts">
      </div>`;
  } else if (type === "discord" || type === "slack") {
    wrap.innerHTML = `
      <div class="field">
        <label for="ch-webhook-url">Webhook URL *</label>
        <input type="url" id="ch-webhook-url" required value="${escapeHtml(cfg.webhook_url || cfg.url || "")}" placeholder="https://...">
      </div>`;
  } else if (type === "telegram") {
    wrap.innerHTML = `
      <div class="form-grid">
        <div class="field">
          <label for="ch-tg-token">Bot Token *</label>
          <input type="text" id="ch-tg-token" required value="${escapeHtml(cfg.bot_token || "")}" placeholder="123456:ABC...">
        </div>
        <div class="field">
          <label for="ch-tg-chat">Chat ID *</label>
          <input type="text" id="ch-tg-chat" required value="${escapeHtml(cfg.chat_id || "")}" placeholder="-100123456">
        </div>
      </div>`;
  }
}

function openChannelDialog(ch = null) {
  const dialog = document.getElementById("channel-dialog");
  const form = document.getElementById("channel-form");
  form.reset();
  ErrorSync.resetForm(form);

  document.getElementById("channel-dialog-title").textContent = ch ? "Edit Notification Channel" : "Add Notification Channel / HA Action";
  document.getElementById("channel-id").value = ch?.id || "";
  document.getElementById("channel-name").value = ch?.name || "";
  document.getElementById("channel-type").value = ch?.channel_type || "ha_notify";
  document.getElementById("channel-enabled").checked = ch ? Boolean(ch.enabled) : true;
  document.getElementById("channel-default").checked = ch ? Boolean(ch.is_default) : true;
  renderChannelDynamicFields(ch?.channel_type || "ha_notify", ch?.config || {});
  dialog.showModal();
}

function scheduleAutoRefresh() {
  clearTimeout(state.pollTimer);
  const anyRunning = state.runningJobIds.size > 0 || state.jobs.some((j) => j.is_running);
  const delayMs = anyRunning ? 2500 : 15000;
  state.pollTimer = setTimeout(() => {
    if (!document.hidden && !document.querySelector("dialog[open]")) {
      refreshAll({ background: true }).catch(() => { });
    } else {
      scheduleAutoRefresh();
    }
  }, delayMs);
}

async function refreshAll({ background = false } = {}) {
  const [health, jobs, channels, runs] = await Promise.all([
    apiFetch("health"),
    apiFetch("jobs"),
    apiFetch("channels"),
    apiFetch("runs?limit=50"),
  ]);
  state.health = health;
  state.jobs = jobs;
  state.channels = channels;
  state.runs = runs;
  renderStats();
  renderJobs();
  renderChannels();
  renderRuns({ background });
  scheduleAutoRefresh();
}

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const target = btn.dataset.tab;
    document.querySelectorAll(".tab-btn").forEach((b) => {
      const active = b === btn;
      b.classList.toggle("is-active", active);
      b.setAttribute("aria-selected", String(active));
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.hidden = p.id !== `tab-${target}`;
    });
  });
});

document.getElementById("btn-new-job").addEventListener("click", () => openJobDialog());
document.getElementById("btn-empty-new-job").addEventListener("click", () => openJobDialog());
document.getElementById("btn-refresh-jobs").addEventListener("click", refreshAll);
document.getElementById("btn-refresh-runs").addEventListener("click", refreshAll);
document.getElementById("btn-clear-runs").addEventListener("click", async () => {
  if (!state.runs.length) return;
  try {
    const res = await apiFetch("runs", { method: "DELETE" });
    state.runDetails = {};
    await refreshAll();
    showToast(`Cleared ${res.deleted ?? 0} run history item(s).`);
  } catch (err) {
    showToast(err.message, "err");
  }
});
document.getElementById("runs-tbody").addEventListener("click", async (e) => {
  const btn = e.target.closest('button[data-action="delete-run"]');
  if (!btn) return;
  const id = btn.dataset.id;
  btn.disabled = true;
  try {
    await apiFetch(`runs/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (state.runDetails) delete state.runDetails[id];
    await refreshAll();
    showToast("Run deleted.");
  } catch (err) {
    btn.disabled = false;
    showToast(err.message, "err");
  }
});
document.getElementById("btn-new-channel").addEventListener("click", () => openChannelDialog());

document.getElementById("job-type").addEventListener("change", (e) => {
  updateJobTypeFields(e.target.value);
});

document.getElementById("job-render-js").addEventListener("change", (e) => {
  document.getElementById("playwright-extra").hidden = !e.target.checked;
});

document.getElementById("channel-type").addEventListener("change", (e) => {
  renderChannelDynamicFields(e.target.value, {});
});

document.getElementById("job-channels-list").addEventListener("change", (e) => {
  if (e.target.matches('input[name="job_channel_id"]')) {
    renderJobWebhookOverrides();
  }
});

document.querySelectorAll(".chip[data-cron]").forEach((chip) => {
  chip.addEventListener("click", () => {
    document.getElementById("job-cron").value = chip.dataset.cron;
  });
});

document.getElementById("btn-preview-cron").addEventListener("click", async () => {
  const box = document.getElementById("cron-preview-box");
  try {
    const res = await apiFetch("cron/preview", {
      method: "POST",
      body: JSON.stringify({
        cron_expr: document.getElementById("job-cron").value,
        timezone: document.getElementById("job-timezone").value || "UTC",
        count: 5,
      }),
    });
    box.hidden = false;
    box.innerHTML = `<strong>Next 5 runs:</strong><br>${res.next_runs.map((d) => escapeHtml(fmtDate(d))).join(" &bull; ")}`;
  } catch (err) {
    box.hidden = false;
    box.textContent = `Invalid cron: ${err.message}`;
  }
});

for (const [btnId, dlgId] of [
  ["btn-close-job-dialog", "job-dialog"],
  ["btn-cancel-job", "job-dialog"],
  ["btn-close-channel-dialog", "channel-dialog"],
  ["btn-cancel-channel", "channel-dialog"],
  ["btn-close-templates", "templates-dialog"],
  ["btn-close-history", "history-dialog"],
]) {
  document.getElementById(btnId).addEventListener("click", () => {
    document.getElementById(dlgId).close("cancel");
  });
}

document.querySelectorAll("dialog").forEach((dlg) => {
  dlg.addEventListener("close", () => { dlg.returnValue = ""; });
});

// Target URL(s): one http(s) URL per line; the ANY/ALL selector appears once there is more than one.
function parseUrlLines() {
  return document.getElementById("job-url").value.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
}

function syncUrlField() {
  const field = document.getElementById("job-url");
  const lines = parseUrlLines();
  const bad = lines.find((l) => {
    try { return !["http:", "https:"].includes(new URL(l).protocol); } catch { return true; }
  });
  const webJob = ["http", "api"].includes(document.getElementById("job-type").value);
  field.setCustomValidity(webJob && bad ? `Not a valid http(s) URL: ${bad}` : "");
  // Grow with the content (long URLs wrap, so count rendered height, not lines); cap the height.
  field.style.height = "";
  if (field.offsetParent !== null) {  // only measurable once rendered (dialog open, fieldset visible)
    field.style.height = "auto";
    field.style.height = `${Math.min(field.scrollHeight + 2, 260)}px`;
  }
  document.getElementById("wrap-multi-match").hidden = lines.length < 2;
}

document.getElementById("job-url").addEventListener("input", syncUrlField);

document.getElementById("job-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.currentTarget;
  syncUrlField();
  if (!form.checkValidity()) {
    form.querySelector(":invalid")?.focus();
    return;
  }

  const jobType = document.getElementById("job-type").value;
  let config = {};
  if (jobType === "http" || jobType === "api") {
    let headersObj = undefined;
    const rawHeaders = document.getElementById("job-headers").value.trim();
    if (rawHeaders) {
      try { headersObj = JSON.parse(rawHeaders); }
      catch { showToast("Custom headers must be valid JSON.", "err"); return; }
    }
    config = {
      url: parseUrlLines()[0] || "",
      ...(parseUrlLines().length > 1 ? {
        urls: [...new Set(parseUrlLines())],
        multi_match: document.getElementById("job-multi-match").value,
      } : {}),
      method: document.getElementById("job-method").value,
      match_mode: document.getElementById("job-web-mode").value,
      match_value: document.getElementById("job-web-value").value.trim(),
      http_client: document.getElementById("job-http-client").value,
      ...(jobType === "http" ? {
        css_selector: document.getElementById("job-css").value.trim(),
        render_js: document.getElementById("job-render-js").checked,
        wait_for_selector: document.getElementById("job-wait-selector").value.trim(),
        wait_ms: Number(document.getElementById("job-wait-ms").value || 1500),
      } : {}),
      ...(jobType === "api" ? { json_path: document.getElementById("job-json-path").value.trim() } : {}),
      ...(headersObj ? { headers: headersObj } : {}),
    };
  } else if (jobType === "command") {
    config = {
      runtime: document.getElementById("job-runtime").value,
      script: document.getElementById("job-command").value,
      command: document.getElementById("job-command").value,
      timeout_seconds: Number(document.getElementById("job-cmd-timeout").value || 60),
      match_mode: document.getElementById("job-cmd-mode").value,
      match_value: document.getElementById("job-cmd-value").value.trim(),
    };
  } else {
    config = {
      reminder_message: document.getElementById("job-reminder-msg").value.trim(),
    };
  }

  const webhookOverrides = {};
  for (const card of document.querySelectorAll("#job-webhook-overrides [data-webhook-override-id]")) {
    const chId = card.dataset.webhookOverrideId;
    const rawHeaders = card.querySelector("[data-webhook-headers]")?.value.trim() || "";
    const rawBody = card.querySelector("[data-webhook-body]")?.value.trim() || "";
    let parsedHeaders;
    if (rawHeaders) {
      try {
        parsedHeaders = JSON.parse(rawHeaders);
      } catch {
        showToast("Webhook headers must be valid JSON.", "err");
        return;
      }
      if (!parsedHeaders || typeof parsedHeaders !== "object" || Array.isArray(parsedHeaders)) {
        showToast("Webhook headers must be a JSON object.", "err");
        return;
      }
    }
    if (parsedHeaders || rawBody) {
      webhookOverrides[chId] = {
        ...(parsedHeaders ? { headers: parsedHeaders } : {}),
        ...(rawBody ? { body: rawBody } : {}),
      };
    }
  }
  if (Object.keys(webhookOverrides).length) {
    config.webhook_overrides = webhookOverrides;
  }

  const channelIds = [...form.querySelectorAll('input[name="job_channel_id"]:checked')].map((el) => el.value);
  const payload = {
    name: document.getElementById("job-name").value.trim(),
    description: document.getElementById("job-desc").value.trim(),
    enabled: document.getElementById("job-enabled").checked,
    job_type: jobType,
    cron_expr: document.getElementById("job-cron").value.trim(),
    timezone: document.getElementById("job-timezone").value.trim(),
    config,
    notify_on: document.getElementById("job-notify-on").value,
    notify_on_error: document.getElementById("job-notify-error").checked,
    cooldown_minutes: Number(document.getElementById("job-cooldown").value || 0),
    channel_ids: channelIds,
    publish_ha_entity: document.getElementById("job-publish-ha").checked,
    fire_ha_event: document.getElementById("job-fire-ha").checked,
    ha_event_name: document.getElementById("job-ha-event").value.trim() || "watchalert_triggered",
    message_title: document.getElementById("job-msg-title").value.trim(),
    message_template: document.getElementById("job-msg-template").value.trim(),
  };

  const id = document.getElementById("job-id").value;
  try {
    if (id) await apiFetch(`jobs/${id}`, { method: "PUT", body: JSON.stringify(payload) });
    else await apiFetch("jobs", { method: "POST", body: JSON.stringify(payload) });
    document.getElementById("job-dialog").close("saved");
    await refreshAll();
    showToast(id ? "Job updated." : "Job created.");
  } catch (err) {
    showToast(`Save failed: ${err.message}`, "err");
  }
});

document.getElementById("channel-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.currentTarget;
  if (!form.checkValidity()) {
    form.querySelector(":invalid")?.focus();
    return;
  }

  const type = document.getElementById("channel-type").value;
  const config = {};
  if (type === "ha_notify") config.service = document.getElementById("ch-ha-service").value.trim();
  else if (type === "ha_persistent") config.notification_id = document.getElementById("ch-ha-notif-id").value.trim();
  else if (type === "ha_service") {
    config.service = document.getElementById("ch-ha-any-service").value.trim();
    const rawData = document.getElementById("ch-ha-service-data").value.trim();
    if (rawData) {
      try { config.service_data = JSON.parse(rawData); }
      catch { showToast("Service data must be valid JSON.", "err"); return; }
    }
  } else if (type === "ha_event") config.event_name = document.getElementById("ch-ha-event-name").value.trim();
  else if (type === "webhook") {
    config.url = document.getElementById("ch-url").value.trim();
    config.method = document.getElementById("ch-webhook-method").value === "GET" ? "GET" : "POST";
    const rawHeaders = document.getElementById("ch-webhook-headers").value.trim();
    if (rawHeaders) {
      let parsedHeaders;
      try { parsedHeaders = JSON.parse(rawHeaders); }
      catch { showToast("Webhook headers must be valid JSON.", "err"); return; }
      if (!parsedHeaders || typeof parsedHeaders !== "object" || Array.isArray(parsedHeaders)) {
        showToast("Webhook headers must be a JSON object.", "err");
        return;
      }
      config.headers = parsedHeaders;
    }
    if (config.method === "POST") {
      const rawBody = document.getElementById("ch-webhook-body").value.trim();
      if (rawBody) config.body = rawBody;
    }
  } else if (type === "ntfy") config.url = document.getElementById("ch-url").value.trim();
  else if (type === "discord" || type === "slack") config.webhook_url = document.getElementById("ch-webhook-url").value.trim();
  else if (type === "telegram") {
    config.bot_token = document.getElementById("ch-tg-token").value.trim();
    config.chat_id = document.getElementById("ch-tg-chat").value.trim();
  }

  const payload = {
    name: document.getElementById("channel-name").value.trim(),
    channel_type: type,
    enabled: document.getElementById("channel-enabled").checked,
    is_default: document.getElementById("channel-default").checked,
    config,
  };
  const id = document.getElementById("channel-id").value;
  try {
    if (id) await apiFetch(`channels/${id}`, { method: "PUT", body: JSON.stringify(payload) });
    else await apiFetch("channels", { method: "POST", body: JSON.stringify(payload) });
    document.getElementById("channel-dialog").close("saved");
    await refreshAll();
    showToast("Notification channel saved.");
  } catch (err) {
    showToast(`Channel error: ${err.message}`, "err");
  }
});

async function openJobHistoryDialog(job) {
  const runs = await apiFetch(`jobs/${job.id}/runs?limit=25`);
  const content = document.getElementById("history-content");
  document.getElementById("history-dialog-title").textContent = `Logs & HA Triggers: ${job.name}`;
  const triggerYaml = `# Option A: Event trigger in Home Assistant Automations\ntrigger:\n  - platform: event\n    event_type: ${job.ha_event_name || "watchalert_triggered"}\n    event_data:\n      job_slug: ${job.slug}\n      matched: true\n\n# Option B: Binary Sensor state trigger\ntrigger:\n  - platform: state\n    entity_id: ${job.ha_binary_sensor}\n    to: "on"`;

  const runsHtml = runs.length
    ? runs.map((r) => `
      <div class="history-item">
        <div class="template-top">
          <strong>${fmtDate(r.started_at)} (${r.duration_ms} ms)</strong>
          <div class="action-row">
            ${statusPill(r.status)} ${r.notified ? '<span class="pill pill-ok">Notified</span>' : ""}
            <button type="button" class="btn btn-sm btn-danger" data-action="delete-history-run" data-run-id="${r.id}" data-job-id="${job.id}">Delete</button>
          </div>
        </div>
        <p>${escapeHtml(r.summary)}</p>
        ${r.error ? `<p class="error-msg" style="display:block">${escapeHtml(r.error)}</p>` : ""}
        ${r.output_excerpt ? `<pre class="excerpt">${escapeHtml(r.output_excerpt)}</pre>` : ""}
        ${renderRunDetails(r.details)}
      </div>
    `).join("")
    : `<p class="muted">No runs recorded for this job yet.</p>`;

  content.innerHTML = `
    <div class="history-item">
      <div class="template-top">
        <strong>Home Assistant Automation Triggers &amp; Entities</strong>
        ${runs.length ? `<button type="button" class="btn btn-sm btn-danger" data-action="clear-job-runs" data-job-id="${job.id}">Clear Job Logs</button>` : ""}
      </div>
      <p class="muted">Entities: <code>${escapeHtml(job.ha_binary_sensor)}</code> &bull; <code>${escapeHtml(job.ha_sensor)}</code></p>
      <pre class="excerpt">${escapeHtml(triggerYaml)}</pre>
    </div>
    ${runsHtml}
  `;
  const dlg = document.getElementById("history-dialog");
  if (!dlg.open) dlg.showModal();
}

document.getElementById("history-content").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const { action, runId, jobId } = btn.dataset;
  const job = state.jobs.find((j) => j.id === jobId);
  btn.disabled = true;
  try {
    if (action === "delete-history-run" && runId) {
      await apiFetch(`runs/${encodeURIComponent(runId)}`, { method: "DELETE" });
      if (state.runDetails) delete state.runDetails[runId];
      await refreshAll();
      if (job) await openJobHistoryDialog(job);
      showToast("Run deleted.");
    } else if (action === "clear-job-runs" && jobId) {
      const res = await apiFetch(`runs?job_id=${encodeURIComponent(jobId)}`, { method: "DELETE" });
      state.runDetails = {};
      await refreshAll();
      if (job) await openJobHistoryDialog(job);
      showToast(`Cleared ${res.deleted ?? 0} log item(s).`);
    }
  } catch (err) {
    btn.disabled = false;
    showToast(err.message, "err");
  }
});

document.getElementById("jobs-tbody").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const { action, id } = btn.dataset;
  const job = state.jobs.find((j) => j.id === id);
  if (!job) return;

  try {
    if (action === "toggle-job") {
      await apiFetch(`jobs/${id}/toggle`, { method: "POST" });
      await refreshAll();
    } else if (action === "run-job") {
      state.runningJobIds.add(id);
      renderJobs();
      showToast(`Running "${job.name}"…`, "ok", 2500);
      try {
        const run = await apiFetch(`jobs/${id}/run`, { method: "POST" });
        state.runningJobIds.delete(id);
        await refreshAll();
        showToast(`${job.name}: ${run.summary}`, run.status === "error" || run.status === "blocked" ? "warn" : "ok");
      } finally {
        state.runningJobIds.delete(id);
        renderJobs();
      }
    } else if (action === "edit-job") {
      openJobDialog(job);
    } else if (action === "delete-job") {
      await apiFetch(`jobs/${id}`, { method: "DELETE" });
      await refreshAll();
      showToast(`Deleted "${job.name}".`);
    } else if (action === "history-job") {
      await openJobHistoryDialog(job);
    }
  } catch (err) {
    showToast(err.message, "err");
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("channels-tbody").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const { action, id } = btn.dataset;
  const ch = state.channels.find((c) => c.id === id);
  if (!ch) return;

  try {
    if (action === "test-channel") {
      const origLabel = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Testing…";
      try {
        const res = await apiFetch(`channels/${id}/test`, { method: "POST" });
        showToast(res.ok ? `Test sent via ${ch.name}: ${res.detail}` : `Test failed: ${res.detail}`, res.ok ? "ok" : "err");
      } finally {
        btn.disabled = false;
        btn.textContent = origLabel;
      }
    } else if (action === "edit-channel") {
      openChannelDialog(ch);
    } else if (action === "delete-channel") {
      await apiFetch(`channels/${id}`, { method: "DELETE" });
      await refreshAll();
      showToast(`Deleted channel "${ch.name}".`);
    }
  } catch (err) {
    showToast(err.message, "err");
  }
});

document.getElementById("btn-discover-ha").addEventListener("click", async () => {
  const banner = document.getElementById("ha-services-banner");
  try {
    const res = await apiFetch("ha/services");
    banner.hidden = false;
    if (res.available && res.services.length) {
      banner.innerHTML = `<strong>Discovered Home Assistant Services:</strong> <span class="mono">${res.services.map(escapeHtml).join(", ")}</span>`;
    } else {
      banner.textContent = res.error || "No Home Assistant notify services discovered.";
    }
  } catch (err) {
    showToast(err.message, "err");
  }
});

async function openTemplatesModal() {
  if (!state.templates.length) {
    state.templates = await apiFetch("templates");
  }
  const list = document.getElementById("templates-list");
  list.innerHTML = state.templates.map((t) => `
    <div class="template-card">
      <div class="template-top">
        <div>
          <h3>${escapeHtml(t.name)}</h3>
          <span class="pill pill-muted">${escapeHtml(t.badge)}</span>
        </div>
        <button type="button" class="btn btn-primary btn-sm" data-template-id="${escapeHtml(t.id)}">Use Template</button>
      </div>
      <p class="muted">${escapeHtml(t.summary)}</p>
    </div>
  `).join("");
  document.getElementById("templates-dialog").showModal();
}

document.getElementById("btn-open-templates").addEventListener("click", openTemplatesModal);
document.getElementById("btn-empty-templates").addEventListener("click", openTemplatesModal);

document.getElementById("templates-list").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-template-id]");
  if (!btn) return;
  const tpl = state.templates.find((t) => t.id === btn.dataset.templateId);
  if (!tpl) return;
  document.getElementById("templates-dialog").close();
  openJobDialog(tpl.payload);
});

ErrorSync.init();
CodeEditor.init();
refreshAll().catch((err) => showToast(`Failed to load scheduler: ${err.message}`, "err"));
