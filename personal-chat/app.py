"""
personal-chat: a small web chat front end for a Vertex AI Agent Builder
(Discovery Engine) search app, designed to run on Cloud Run.

Routes:
  GET  /         -> single-page chat UI (inline HTML/CSS/JS, no CDN deps)
  POST /api/chat -> {"message": "...", "mode": "service-desk|classes|everything",
                     "history": [{"role": "user|assistant", "text": "..."}]}
                    -> {"answer": ..., "results": [...], "mode": ...,
                        "context_used": bool}
                    history is the thread's prior turns (sent from the UI's
                    sessionStorage thread). Follow-up messages are searched
                    with their thread context; standalone questions are
                    searched as-is. Context clears only when the user starts
                    a new thread in the UI.
  GET  /healthz  -> {"status": "ok"}   (also /health; run.app intercepts
                    the literal /healthz path at Google's frontend, so
                    external checks should use /health)

Modes (v2, Andrew's ChatGPT-style brain switcher by the prompt input):
  service-desk -> scope search to the knowledge-base (+ it-runbook if set)
  classes      -> scope search to the classes data store; until that store
                  is CONNECTED to the engine (CLASSES_STORE_CONNECTED=1),
                  returns an honest "not connected yet" answer, no fake search
  everything   -> no scoping; all stores connected to the engine

Config (env vars, defaults match the existing teams-chatbot-512002 setup):
  GCP_PROJECT                 (default: teams-chatbot-512002)
  AGENT_BUILDER_ENGINE        (default: personal-assistant-search_1792299110497)
  AGENT_BUILDER_SERVING_CONFIG(default: default_search)
  AGENT_BUILDER_LOCATION      (default: global)
  DATASTORE_KNOWLEDGE_BASE    (default: knowledge-base_1792298846479)
  DATASTORE_IT_RUNBOOK        (default: "" — set to it-runbook_1792292616565
                               only once that store is connected to the engine;
                               scoping to an unconnected store errors)
  DATASTORE_CLASSES           (default: classes_1792292564971)
  CLASSES_STORE_CONNECTED     (default: 0; set 1 once `classes` is connected
                               to the search app in the console)
  MOCK_MODE=1                 -> /api/chat returns canned data, no Google
                                 credentials or discoveryengine package needed
  PORT                        (set by Cloud Run; default 8080 locally)
"""

import html as _html
import os
import re

from flask import Flask, jsonify, render_template_string, request

app = Flask(__name__)

GCP_PROJECT = os.environ.get("GCP_PROJECT", "teams-chatbot-512002")
ENGINE = os.environ.get(
    "AGENT_BUILDER_ENGINE", "personal-assistant-search_1792299110497"
)
SERVING_CONFIG = os.environ.get("AGENT_BUILDER_SERVING_CONFIG", "default_search")
LOCATION = os.environ.get("AGENT_BUILDER_LOCATION", "global")
MOCK_MODE = os.environ.get("MOCK_MODE", "").lower() in ("1", "true", "yes")

DATASTORE_KNOWLEDGE_BASE = os.environ.get(
    "DATASTORE_KNOWLEDGE_BASE", "knowledge-base_1792298846479"
)
DATASTORE_IT_RUNBOOK = os.environ.get("DATASTORE_IT_RUNBOOK", "")
DATASTORE_CLASSES = os.environ.get("DATASTORE_CLASSES", "classes_1792292564971")
CLASSES_STORE_CONNECTED = os.environ.get(
    "CLASSES_STORE_CONNECTED", ""
).lower() in ("1", "true", "yes")

MODES = ("service-desk", "classes", "everything")
DEFAULT_MODE = "everything"

CLASSES_NOT_CONNECTED_ANSWER = (
    "The Classes brain isn't connected yet — your class documents "
    "(from the '00. Fall 2026 Class Stuf' folder) haven't been imported "
    "into the search index. The nightly sync pipeline will light this "
    "mode up. For now, try Service Desk or Everything mode."
)


# --------------------------------------------------------------------------
# Chat UI: one self-contained page. Inline CSS/JS only, so it works offline
# and behind any simple host. Styled like messaging a contact: a header with
# the assistant's name, bubbles (mine right / assistant left), Enter to send,
# and a "typing..." bubble while waiting on /api/chat.
# --------------------------------------------------------------------------
CHAT_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Chat — Personal Assistant</title>
<style>
  /* Seasonal palette tokens, mirroring the portfolio site's --s-* theme
     variables. The embedding page pushes the active theme via
     postMessage; standalone visits fall back to the same calendar
     schedule the portfolio uses. Standard = original navy. */
  :root {
    --bot-dark: #002d5a; --bot-primary: #0056b3; --bot-accent: #0056b3;
    --bot-tint: #eef1f4; --bot-bubble: #f1f3f4; --bot-border: #dadce0;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
         background: var(--bot-tint); display: flex; justify-content: center; }
  .phone { width: 100%; max-width: 560px; height: 100dvh; display: flex;
           flex-direction: column; background: #fff; box-shadow: 0 0 24px rgba(0,0,0,.08); }
  header { padding: 14px 18px; background: var(--bot-dark); border-bottom: 3px solid var(--bot-accent); color: #fff; display: flex;
           align-items: center; gap: 12px; }
  .avatar { width: 42px; height: 42px; border-radius: 50%; background: #fff;
            color: var(--bot-dark); display: flex; align-items: center; justify-content: center;
            font-weight: 700; overflow: hidden; flex: 0 0 auto;
            border: 2px solid var(--bot-accent); }
  .avatar img { width: 100%; height: 100%; object-fit: cover; display: block; }
  header .name { font-weight: 600; }
  header .status { font-size: 12px; opacity: .85; }
  header .head-info { flex: 1 1 auto; min-width: 0; }
  #new-thread { margin-left: auto; flex: 0 0 auto; background: transparent;
                border: 1px solid rgba(255,255,255,.75); color: #fff;
                padding: 6px 12px; font-size: 13px; border-radius: 999px;
                cursor: pointer; white-space: nowrap; }
  #new-thread:hover { background: rgba(255,255,255,.16); }
  #messages { flex: 1; overflow-y: auto; padding: 16px; display: flex;
              flex-direction: column; gap: 10px; }
  .bubble { max-width: 82%; padding: 10px 14px; border-radius: 18px;
            line-height: 1.45; white-space: pre-wrap; word-wrap: break-word; }
  .mine { align-self: flex-end; background: var(--bot-primary); color: #fff; border-bottom-right-radius: 4px; }
  .theirs { align-self: flex-start; background: var(--bot-bubble); color: #202124; border-bottom-left-radius: 4px; }
  .sources { font-size: 12px; margin-top: 8px; border-top: 1px solid #ddd; padding-top: 6px; }
  .sources a { color: var(--bot-primary); text-decoration: none; }
  .sources div { margin: 3px 0; }
  .sources .src-where { color: #80868b; }
  .guess-badge { display: inline-block; font-size: 11px; font-weight: 700;
                 letter-spacing: .04em; text-transform: uppercase;
                 background: #fef7e0; color: #7a5c00; border: 1px solid #f0d48a;
                 border-radius: 999px; padding: 2px 8px; margin-bottom: 6px; }
  /* Rendered Markdown inside bot bubbles (answers arrive as Markdown from
     the search summaries / KB documents — see renderMarkdown below). */
  .theirs h1, .theirs h2, .theirs h3, .theirs h4 { margin: 10px 0 4px; line-height: 1.3; }
  .theirs h1 { font-size: 17px; } .theirs h2 { font-size: 16px; }
  .theirs h3 { font-size: 15px; } .theirs h4 { font-size: 14px; }
  .theirs p { margin: 6px 0; }
  .theirs ul, .theirs ol { margin: 6px 0; padding-left: 22px; }
  .theirs li { margin: 3px 0; }
  .theirs li > ul, .theirs li > ol { margin: 3px 0; }
  .theirs hr { border: 0; border-top: 1px solid #dadce0; margin: 10px 0; }
  .theirs a { color: var(--bot-primary); }
  .theirs code { font-family: ui-monospace, Menlo, Consolas, monospace; font-size: .92em;
                 background: #e8eaed; padding: 1px 4px; border-radius: 4px; }
  .theirs pre { background: #e8eaed; padding: 8px; border-radius: 8px; overflow-x: auto; }
  .theirs pre code { background: none; padding: 0; }
  .theirs > :first-child { margin-top: 0; }
  .theirs > :last-child { margin-bottom: 0; }
  .typing span { display: inline-block; width: 7px; height: 7px; margin-right: 3px;
                 border-radius: 50%; background: #9aa0a6; animation: blink 1.2s infinite; }
  .typing span:nth-child(2) { animation-delay: .2s; } .typing span:nth-child(3) { animation-delay: .4s; }
  @keyframes blink { 0%, 80%, 100% { opacity: .25; } 40% { opacity: 1; } }
  form { padding: 12px; border-top: 1px solid #e0e0e0; }
  .composer-box { border: 1px solid #dadce0; border-radius: 24px; padding: 10px 12px;
                  display: flex; flex-direction: column; gap: 8px; background: #fff; }
  .composer-box:focus-within { border-color: var(--bot-primary); box-shadow: 0 0 0 2px var(--bot-tint); }
  textarea#input { width: 100%; padding: 4px 6px; border: 0; font-size: 15px; outline: none;
                   font-family: inherit; line-height: 1.45; resize: none;
                   max-height: 150px; overflow-y: auto; box-sizing: border-box; }
  .composer-bar { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  .picker-wrap { display: flex; align-items: center; gap: 8px; min-width: 0; }
  select#mode { appearance: none; -webkit-appearance: none; border: 0; cursor: pointer;
                background: #f1f3f4; color: #202124; font-size: 13.5px; font-weight: 500;
                padding: 7px 26px 7px 12px; border-radius: 999px; outline: none;
                background-image: url("data:image/svg+xml;charset=utf8,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='6' viewBox='0 0 10 6'%3E%3Cpath d='M1 1l4 4 4-4' fill='none' stroke='%235f6368' stroke-width='1.6' stroke-linecap='round'/%3E%3C/svg%3E");
                background-repeat: no-repeat; background-position: right 10px center; }
  select#mode:hover { background-color: #e8eaed; }
  #mode-hint { font-size: 12px; color: #80868b; white-space: nowrap; overflow: hidden;
               text-overflow: ellipsis; }
  button { padding: 9px 18px; border: 0; border-radius: 999px; background: var(--bot-primary);
           color: #fff; font-size: 14.5px; cursor: pointer; }
  button:disabled { opacity: .5; }
  /* Wide / landscape viewports (desktop, incl. the portfolio site's
     desktop embed): use the available width instead of the phone
     column. Narrow / portrait viewports keep the phone layout above. */
  @media (min-width: 900px) {
    .phone { max-width: 1080px; }
    #messages { padding: 20px 28px; gap: 12px; }
    .bubble { max-width: 74%; }
    form { padding: 14px 20px; }
  }
</style>
</head>
<body>
<div class="phone">
  <header>
    <div class="avatar"><img id="bot-avatar" src="https://andrewtvanekportfolio.online/images/bot-avatar-standard.png" alt="Class and Service Desk Bot" onerror="this.remove()"></div>
    <div class="head-info"><div class="name">Personal Assistant</div><div class="status">VanEk-1.5B · online — replies instantly</div></div>
    <button id="new-thread" type="button" title="Start a new thread — clears the conversation context">+ New thread</button>
  </header>
  <div id="messages">
    <div class="bubble theirs">Hi! Ask me anything from your knowledge base, runbooks, or classes.</div>
  </div>
  <form id="composer">
    <div class="composer-box">
      <textarea id="input" rows="1" placeholder="Ask anything…" autocomplete="off" autofocus></textarea>
      <div class="composer-bar">
        <div class="picker-wrap">
          <select id="mode" title="Choose which brain answers">
            <option value="everything" selected>Everything</option>
            <option value="service-desk">Service Desk</option>
            <option value="classes">Classes</option>
          </select>
          <span id="mode-hint">all sources</span>
        </div>
        <button type="submit" id="send">Send</button>
      </div>
    </div>
  </form>
</div>
<script src="https://cdn.jsdelivr.net/npm/marked@12.0.2/marked.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/dompurify@3.1.6/dist/purify.min.js"></script>
<script>
const messages = document.getElementById('messages');
const form = document.getElementById('composer');
const input = document.getElementById('input');
const sendBtn = document.getElementById('send');
const modeSel = document.getElementById('mode');
const modeHint = document.getElementById('mode-hint');

// Seasonal theming (Dec 22, 2026): palettes mirror the portfolio site's
// seasonal theme tokens so this panel matches the page embedding it.
// The portfolio pushes {type: "portfolio-theme", theme: <name>} whenever
// its theme changes; the avatar headshot swaps to the matching themed
// robot avatar variant hosted on the portfolio.
const BOT_THEMES = {
  standard:     { dark: '#002d5a', primary: '#0056b3', accent: '#0056b3', tint: '#eef1f4', bubble: '#f1f3f4' },
  christmas:    { dark: '#064e3b', primary: '#15803d', accent: '#ef4444', tint: '#f0fdf4', bubble: '#dcfce7' },
  thanksgiving: { dark: '#3d1a04', primary: '#b45309', accent: '#d97706', tint: '#fffbeb', bubble: '#fef3c7' },
  valentines:   { dark: '#4c0519', primary: '#e11d48', accent: '#f43f5e', tint: '#fff1f2', bubble: '#ffe4e6' },
  halloween:    { dark: '#21132f', primary: '#c2410c', accent: '#f97316', tint: '#fff7ed', bubble: '#ffedd5' },
  stpatricks:   { dark: '#064e3b', primary: '#047857', accent: '#d4af37', tint: '#ecfdf5', bubble: '#d1fae5' },
  patriotic:    { dark: '#172554', primary: '#1d4ed8', accent: '#dc2626', tint: '#eff6ff', bubble: '#dbeafe' },
  winter:       { dark: '#172a43', primary: '#2563eb', accent: '#94a3b8', tint: '#f0f9ff', bubble: '#e0f2fe' }
};
function applyBotTheme(name) {
  const theme = BOT_THEMES[name] || BOT_THEMES.standard;
  const root = document.documentElement.style;
  root.setProperty('--bot-dark', theme.dark);
  root.setProperty('--bot-primary', theme.primary);
  root.setProperty('--bot-accent', theme.accent);
  root.setProperty('--bot-tint', theme.tint);
  root.setProperty('--bot-bubble', theme.bubble);
  const avatar = document.getElementById('bot-avatar');
  if (avatar) {
    const suffix = BOT_THEMES[name] ? name : 'standard';
    avatar.src = 'https://andrewtvanekportfolio.online/images/bot-avatar-' + suffix + '.png';
  }
}
function calendarBotTheme() {
  const now = new Date(), month = now.getMonth(), day = now.getDate();
  if (month === 10 && day >= 18) return 'thanksgiving';
  if (month === 11 || (month === 0 && day <= 6)) return 'christmas';
  if (month === 0 || (month === 1 && day <= 6)) return 'winter';
  if (month === 1 && day >= 7 && day <= 15) return 'valentines';
  if (month === 9) return 'halloween';
  if (month === 2 && day >= 10 && day <= 17) return 'stpatricks';
  if (month === 6 && day <= 7) return 'patriotic';
  return 'standard';
}
applyBotTheme(new URLSearchParams(location.search).get('theme') || calendarBotTheme());
window.addEventListener('message', (event) => {
  if (event.origin !== 'https://andrewtvanekportfolio.online') return;
  if (event.data && event.data.type === 'portfolio-theme') applyBotTheme(event.data.theme);
});
// Ask the embedding page for its active theme (covers the race where
// the parent pushed before this listener existed, and the case where
// the visitor turned the seasonal theme off on the portfolio).
if (window.parent !== window) {
  window.parent.postMessage({ type: 'portfolio-theme-request' },
    'https://andrewtvanekportfolio.online');
}

const MODE_META = {
  'everything':   { placeholder: 'Ask anything…',                 hint: 'all sources' },
  'service-desk': { placeholder: 'Ask a service desk question…',  hint: 'knowledge base + runbooks' },
  'classes':      { placeholder: 'Ask about your classes…',       hint: 'your class docs' }
};

function applyMode() {
  const meta = MODE_META[modeSel.value] || MODE_META['everything'];
  input.placeholder = meta.placeholder;
  modeHint.textContent = meta.hint;
}

// Thread persistence (Andrew, Oct 25): ONE thread per browser tab, kept in
// sessionStorage — it survives reloads, dies with the tab, and is cleared
// ONLY by the New thread button (or tab close). The thread is the prior
// turns, sent as "history" with each /api/chat call so follow-up questions
// keep their context; the backend decides whether a message is a follow-up
// or a standalone question. Nothing is kept in persistent storage.
const THREAD_KEY = 'personalChat.thread.v1';
const GREETING = 'Hi! Ask me anything from your knowledge base, runbooks, or classes.';
let thread = loadThread();

function loadThread() {
  try {
    const raw = sessionStorage.getItem(THREAD_KEY);
    if (raw) {
      const t = JSON.parse(raw);
      if (t && Array.isArray(t.turns)) return { mode: t.mode || 'everything', turns: t.turns };
    }
  } catch (e) { /* storage unavailable (private mode etc.) — run in-memory */ }
  return { mode: 'everything', turns: [] };
}

function saveThread() {
  try { sessionStorage.setItem(THREAD_KEY, JSON.stringify(thread)); } catch (e) {}
}

function slimResults(results) {
  // Keep only what re-rendering a restored bubble needs; the full result
  // text is long and sessionStorage space is shared with the transcript.
  return (results || []).map(r => ({
    title: r.title || '', link: r.link || '',
    snippet: r.snippet || '', source_label: r.source_label || ''
  }));
}

if (MODE_META[thread.mode]) modeSel.value = thread.mode;
modeSel.addEventListener('change', () => {
  applyMode();
  thread.mode = modeSel.value;
  saveThread();
  input.focus();
});
applyMode();

// Multi-line composer (Andrew, Oct 23): the box grows as you type;
// Enter sends, Shift+Enter adds a line.
function autoGrow() {
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 150) + 'px';
}
input.addEventListener('input', autoGrow);
input.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    form.requestSubmit();
  }
});

function renderMarkdown(text) {
  // Bot answers arrive as Markdown (search summaries quote KB documents
  // verbatim, formatting included). Render + sanitize; if the CDN libs
  // failed to load, return null and the caller falls back to plain text.
  if (window.marked && window.DOMPurify) {
    try {
      return DOMPurify.sanitize(marked.parse(text, { breaks: true }));
    } catch (e) { /* fall through to plain text */ }
  }
  return null;
}

function addBubble(text, mine) {
  const d = document.createElement('div');
  d.className = 'bubble ' + (mine ? 'mine' : 'theirs');
  if (mine) {
    d.textContent = text;
  } else {
    const html = renderMarkdown(text);
    if (html !== null) {
      d.innerHTML = html;
      d.querySelectorAll('a').forEach(a => {
        a.target = '_blank'; a.rel = 'noopener';
      });
    } else {
      d.textContent = text;
    }
  }
  messages.appendChild(d);
  messages.scrollTop = messages.scrollHeight;
  return d;
}

function stripMd(text) {
  // Source titles/snippets arrive with raw Markdown markers from the
  // documents themselves. The Sources footer is a compact list, so unwrap
  // the markers to plain text instead of rendering them.
  return (text || '')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/\*([^*]+)\*/g, '$1')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/^#{1,6}\s+/gm, '')
    .replace(/\*\*/g, '')
    .replace(/`/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

function addGuessBadge(bubble) {
  // Admit-and-guess answers are visually distinct from sourced ones:
  // an amber badge above the text, and never a Sources footer.
  const badge = document.createElement('div');
  badge.className = 'guess-badge';
  badge.textContent = 'Best guess — not in the knowledge base';
  bubble.insertBefore(badge, bubble.firstChild);
  messages.scrollTop = messages.scrollHeight;
}

function addSources(bubble, results) {
  if (!results || !results.length) return;
  const box = document.createElement('div');
  box.className = 'sources';
  const label = document.createElement('div');
  label.textContent = 'Sources:';
  box.appendChild(label);
  results.forEach(r => {
    const row = document.createElement('div');
    if (r.link) {
      const a = document.createElement('a');
      a.href = r.link; a.target = '_blank'; a.rel = 'noopener';
      a.textContent = stripMd(r.title) || r.link;
      row.appendChild(a);
    } else {
      row.textContent = stripMd(r.title);
    }
    if (r.source_label) {
      const where = document.createElement('span');
      where.className = 'src-where';
      where.textContent = ' · ' + r.source_label;
      row.appendChild(where);
    }
    if (r.snippet) row.appendChild(document.createTextNode(' — ' + stripMd(r.snippet)));
    box.appendChild(row);
  });
  bubble.appendChild(box);
  messages.scrollTop = messages.scrollHeight;
}

// Restore the thread (if any) on load: re-render its turns in place of the
// static greeting bubble. An empty thread keeps the greeting as-is.
function restoreThread() {
  if (!thread.turns.length) return;
  messages.innerHTML = '';
  thread.turns.forEach(t => {
    if (t.role === 'user') {
      addBubble(t.text, true);
    } else {
      const b = addBubble(t.text, false);
      if (t.guess) addGuessBadge(b);
      addSources(b, t.results || []);
    }
  });
}
restoreThread();

document.getElementById('new-thread').addEventListener('click', () => {
  // The ONLY way context clears mid-session: drop the stored thread,
  // reset the transcript to the greeting, start fresh. Mode is a picker
  // preference, not context, so it stays where the user left it.
  thread = { mode: modeSel.value, turns: [] };
  saveThread();
  messages.innerHTML = '';
  addBubble(GREETING, false);
  input.value = '';
  autoGrow();
  input.focus();
});

form.addEventListener('submit', async (e) => {
  e.preventDefault();
  const text = input.value.trim();
  if (!text) return;
  // History = the thread BEFORE this message; the backend uses it only
  // when this message reads as a follow-up, and only turns from the SAME
  // mode/brain — each turn carries the mode it was asked in, so switching
  // the picker mid-thread starts context fresh for the new brain while
  // the old brain's thread stays stored.
  const reqMode = modeSel.value;
  const history = thread.turns.slice(-10).map(t => ({ role: t.role, text: t.text, mode: t.mode || '' }));
  addBubble(text, true);
  thread.turns.push({ role: 'user', text: text, mode: reqMode });
  saveThread();
  input.value = '';
  autoGrow();
  sendBtn.disabled = true;
  const typing = addBubble('', false);
  typing.classList.add('typing');
  typing.innerHTML = 'VanEk-1.5B is thinking <span></span><span></span><span></span>';
  try {
    const res = await fetch('/api/chat', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({message: text, mode: reqMode, history: history})
    });
    const data = await res.json();
    typing.remove();
    if (!res.ok) {
      addBubble('Sorry — ' + (data.error || ('error ' + res.status)), false);
    } else {
      const answerText = data.answer || '(no answer)';
      const b = addBubble(answerText, false);
      if (data.guess) addGuessBadge(b);
      addSources(b, data.results);
      thread.turns.push({ role: 'assistant', text: answerText, mode: reqMode, results: slimResults(data.results), guess: !!data.guess });
      thread.turns = thread.turns.slice(-30);
      saveThread();
    }
  } catch (err) {
    typing.remove();
    addBubble('Sorry — I could not reach the server.', false);
  } finally {
    sendBtn.disabled = false;
    input.focus();
  }
});
</script>
</body>
</html>
"""


@app.get("/")
def index():
    return render_template_string(CHAT_PAGE)


@app.get("/healthz")
@app.get("/health")
def healthz():
    return jsonify(status="ok")


# --------------------------------------------------------------------------
# Discovery Engine search
# --------------------------------------------------------------------------
def _serving_config_path() -> str:
    # Resource name for an engine serving config. Built as a string (rather
    # than via the client's helper) because the helper's signature changed
    # across google-cloud-discoveryengine versions (data_store vs engine).
    return (
        f"projects/{GCP_PROJECT}/locations/{LOCATION}"
        f"/collections/default_collection/engines/{ENGINE}"
        f"/servingConfigs/{SERVING_CONFIG}"
    )


def _unwrap(value):
    """Recursively turn proto-plus map/repeated composites into plain
    dicts/lists; scalars pass through."""
    if isinstance(value, dict):
        return {k: _unwrap(v) for k, v in value.items()}
    if hasattr(value, "items") and hasattr(value, "keys"):
        try:
            return {k: _unwrap(v) for k, v in value.items()}
        except Exception:
            pass
    if isinstance(value, (list, tuple)):
        return [_unwrap(v) for v in value]
    if hasattr(value, "__iter__") and not isinstance(value, (str, bytes)):
        try:
            return [_unwrap(v) for v in value]
        except Exception:
            return value
    return value


def _clean_text(text: str) -> str:
    """Strip the HTML markup/entities Discovery Engine embeds in snippets."""
    text = re.sub(r"<[^>]+>", "", text or "")
    return re.sub(r"\s+", " ", _html.unescape(text)).strip()


_KB_ARTICLE_GS = re.compile(r"^gs://[^/]+/kb-articles/(\d+)_.*\.txt$")
_KB_ANY_GS = re.compile(r"^gs://[^/]+/kb-articles/.+\.txt$")
_CLASSES_GS = re.compile(r"^gs://[^/]+/classes-live/(.+)$")

# KB slugs are lowercase-hyphenated. Title-case word by word, with a small
# map for the brand/acronym spellings plain capitalization would mangle.
_WORD_FIXES = {
    "byod": "BYOD",
    "globalprotect": "GlobalProtect",
    "vpn": "VPN",
    "duo": "Duo",
    "wifi": "Wi-Fi",
    "gvsu": "GVSU",
    "ios": "iOS",
    "url": "URL",
    "faq": "FAQ",
}


def _deslug(slug: str) -> str:
    words = slug.replace("-", " ").replace("_", " ").split()
    return " ".join(_WORD_FIXES.get(w.lower(), w.capitalize()) for w in words)


def _humanize_result(out: dict) -> dict:
    """Make result links/titles mean something to a human (Andrew, Oct 23).

    Discovery Engine hands back gs:// links into the uploads bucket — dead
    ends when clicked. Translate per store:
    - knowledge-base articles are TeamDynamix KB exports named
      "<articleId>_<slug>.txt"; the public article lives at
      /TDClient/60/ITServices/KB/ArticleDet?ID=<articleId> (verified live:
      ID 24098 redirects to the matching public article page).
    - other kb-articles files (custom_* desk notes) have no public page:
      drop the link, show a readable title.
    - classes docs are copies of Andrew's OneDrive files; the bucket path IS
      the OneDrive path, so show filename + folder instead of a dead link.
    """
    link = out.get("link") or ""
    m = _KB_ARTICLE_GS.match(link)
    if m:
        out["link"] = (
            "https://services.gvsu.edu/TDClient/60/ITServices/KB/ArticleDet"
            f"?ID={m.group(1)}"
        )
        slug = re.sub(r"^\d+_", "", out.get("title") or "")
        if slug and slug != (out.get("title") or ""):
            out["title"] = _deslug(slug)
        return out
    if _KB_ANY_GS.match(link):
        out["link"] = ""
        slug = re.sub(r"^custom_", "", out.get("title") or "")
        if slug:
            out["title"] = _deslug(slug)
        return out
    m = _CLASSES_GS.match(link)
    if m:
        parts = [p for p in m.group(1).split("/") if p]
        if parts:
            out["title"] = parts[-1]
            if len(parts) > 1:
                out["source_label"] = "OneDrive › " + " › ".join(parts[:-1])
            out["link"] = ""
        return out
    return out


def _extract_result(result) -> dict:
    """Pull title/link/snippet/full-text out of one search result.

    derived_struct_data is a protobuf Struct: a shallow dict() leaves nested
    values as protobuf wrappers and isinstance(..., dict) checks then fail
    silently (this is why the classes-mode fallback once saw no snippets).
    Convert via MessageToDict for real nested dicts. Document body text, when
    the request asks for it, lives in extractive_segments[].content.
    """
    doc = getattr(result, "document", None)
    data = {}
    if doc is not None:
        # Primary: convert the whole Document protobuf (derived_struct_data
        # itself is exposed as a map composite in this client version, whose
        # nested values stay wrapped — converting the parent message yields
        # real nested dicts).
        try:
            from google.protobuf import json_format

            doc_dict = json_format.MessageToDict(
                doc._pb, preserving_proto_field_name=True)
            data = doc_dict.get("derived_struct_data") or {}
        except Exception:
            data = {}
        if not data:
            derived = getattr(doc, "derived_struct_data", None)
            if derived:
                try:
                    data = _unwrap(dict(derived))
                except (TypeError, ValueError):
                    data = {}
    title = data.get("title") or (getattr(doc, "id", "") if doc else "")
    link = data.get("link") or ""
    snippet = ""
    snippets = data.get("snippets") or []
    if snippets and isinstance(snippets[0], dict):
        snippet = _clean_text(snippets[0].get("snippet", ""))
    segments = data.get("extractive_segments") or []
    seg_text = " ".join(
        _clean_text(s.get("content", ""))
        for s in segments
        if isinstance(s, dict)
    ).strip()
    return _humanize_result({
        "title": title,
        "link": link,
        "snippet": snippet,
        "text": seg_text or snippet,
    })


def _data_store_path(store_id: str) -> str:
    return (
        f"projects/{GCP_PROJECT}/locations/{LOCATION}"
        f"/collections/default_collection/dataStores/{store_id}"
    )


def _mode_data_store_specs(discoveryengine, mode: str):
    """Data-store scoping for a mode. Only stores CONNECTED to the engine
    may be listed — scoping to an unconnected store errors server-side,
    which is why it-runbook is env-gated and classes is flag-gated."""
    if mode == "service-desk":
        stores = [DATASTORE_KNOWLEDGE_BASE]
        if DATASTORE_IT_RUNBOOK:
            stores.append(DATASTORE_IT_RUNBOOK)
    elif mode == "classes":
        stores = [DATASTORE_CLASSES]
    else:  # everything -> no scoping
        return []
    return [
        discoveryengine.SearchRequest.DataStoreSpec(data_store=_data_store_path(s))
        for s in stores
        if s
    ]


# --------------------------------------------------------------------------
# Thread context (Oct 25 fix): the bot answered every message as a brand
# new search, so follow-ups ("now what about his email?") lost the thread.
# The UI now sends the thread's prior turns as history. Context is applied
# ONLY when the new message reads as a follow-up — a standalone question in
# the same thread is searched exactly as before, so first-question quality
# (and new-topic questions) are unchanged.
# --------------------------------------------------------------------------
_FOLLOWUP_REFERENCE = re.compile(
    r"\b(his|her|hers|him|she|he|they|them|their|theirs|its|it|that|"
    r"those|these|same|previous|above|again|more)\b",
    re.IGNORECASE,
)
# "this" is a follow-up reference ("what about this one?") EXCEPT in
# temporal noun phrases — "this semester" in a thread's first classes
# question is idiomatic, not anaphoric, and anchoring on it dragged a
# service-desk thread into a scoped classes search that found nothing
# (mode-switch test, Oct 25).
_THIS_REFERENCE = re.compile(
    r"\bthis\b(?!\s+(semester|class|course|week|month|year|time|fall|"
    r"spring|summer|winter|quarter|term)\b)",
    re.IGNORECASE,
)
# Corrections ("i'm on a mac actually", "the other one instead") are
# context by definition — they amend the previous turn. The deep-weeds
# test (Oct 25) showed one unflagged correction becoming the thread's
# ANCHOR and poisoning every later follow-up.
_CORRECTION = re.compile(
    r"\b(actually|instead|i mean|no wait|correction)\b",
    re.IGNORECASE,
)
_FOLLOWUP_START = re.compile(
    r"^\s*(now|and|but|so|also|ok|okay|then|what about|how about|"
    r"nice|great|cool|perfect|awesome|sweet|thanks|thank you|got it)\b",
    re.IGNORECASE,
)
# Step-sequel questions (Andrew's GlobalProtect case, Oct 25): a question
# about the NEXT step of a procedure in the previous answer — "where do I
# go after double-clicking the EXE?" — carries no pronoun and no follow-up
# opener, so the checks above missed it and it was searched standalone
# (retrieving an unrelated installer's double-click steps).
_STEP_SEQUEL = re.compile(
    r"\b(after|before|once)\s+[\w\-]+ing\b"
    r"|\b(where|what) do i (go|do|click|enter|type|put|choose|select)\b"
    r"|\bwhat'?s next\b|\bthen what\b|\bwhat next\b",
    re.IGNORECASE,
)
# Capitalized words that are generic in this knowledge base, not topics.
_GENERIC_CAPS = {
    "EXE", "PDF", "URL", "VPN", "WIFI", "ID", "PC", "MAC", "OS",
    "GVSU", "USB", "SSO", "MFA", "FAQ",
}


def _new_topic_entity(message: str, history_text: str):
    """A capitalized would-be topic word in the message that appears
    NOWHERE in the thread — the signature of a topic change, not a
    follow-up ("How do I install GlobalProtect after uninstalling it?"
    in a thread about something else). Sentence-initial words and
    generic KB acronyms don't count."""
    text = message or ""
    first_word_end = len(text) - len(text.lstrip())
    for m in re.finditer(r"\b[A-Z][a-zA-Z]{2,}\b", text):
        if m.start() <= first_word_end:
            continue  # sentence-initial capitalization, not a name
        word = m.group(0)
        if word.upper() in _GENERIC_CAPS:
            continue
        if word.lower() not in history_text:
            return word
    return None
_QUESTION_START = re.compile(
    r"^\s*(what|how|when|where|who|why|which|is|are|do|does|can|could|"
    r"explain|describe|list|tell)\b",
    re.IGNORECASE,
)


def _clean_history(raw) -> list:
    """Sanitize the client-sent history: last 10 turns of
    {"role": "user|assistant", "text": str, "mode": str|None}, texts
    truncated. A turn's mode (when sent) records which brain produced it;
    context is only ever drawn from turns of the CURRENT mode."""
    turns = []
    if isinstance(raw, list):
        for item in raw[-10:]:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "").strip().lower()
            if role in ("mine", "me"):
                role = "user"
            elif role in ("theirs", "bot"):
                role = "assistant"
            if role not in ("user", "assistant"):
                continue
            text = str(
                item.get("text") or item.get("content")
                or item.get("message") or ""
            ).strip()
            turn_mode = str(item.get("mode") or "").strip().lower()
            if turn_mode not in MODES:
                turn_mode = ""
            if text:
                turns.append({
                    "role": role, "text": text[:1200], "mode": turn_mode,
                })
    return turns


def _is_context_dependent(text: str) -> bool:
    """True when a message can't stand alone: it opens with a follow-up
    marker or conversational lead-in ("now…", "and…", "nice - …"), asks
    for the next step of a procedure ("…after double-clicking…", "where
    do I go…"), is a bare fragment ("email?"), or leans on a
    pronoun/reference while staying short. A long, fully specified
    question is standalone even if it contains a pronoun
    ("…sign into his account" in a complete first ask)."""
    text = text or ""
    words = text.split()
    if _FOLLOWUP_START.search(text):
        return True
    if _STEP_SEQUEL.search(text):
        return True
    if len(words) <= 3 and not _QUESTION_START.search(text):
        return True
    if len(words) <= 14 and (
        _FOLLOWUP_REFERENCE.search(text)
        or _THIS_REFERENCE.search(text)
        or _CORRECTION.search(text)
    ):
        return True
    return False


def _context_for(message: str, history: list, mode: str = ""):
    """Decide how this turn uses its thread.

    Returns (effective_query, intent_text, context_used):
    - effective_query: what Discovery Engine is actually searched with.
      For a follow-up it anchors on the thread's substantive question(s),
      so "now what about his email?" is searched as the sign-in question
      it belongs to, plus the email follow-up. In a longer chain the
      anchor is the last SUBSTANTIVE user turn plus the immediate prior
      user turn (when different) — otherwise turn 3 would anchor only on
      turn 2's fragment and lose the original topic again.
    - intent_text: message expanded with that anchor, used for draft
      detection / signature / draft-result picking, so a follow-up to a
      draft request is still treated as part of that draft request.
    """
    # Mode filter: context comes only from turns of the CURRENT brain.
    # The brains search different data stores, so anchoring a classes
    # question on a service-desk turn (pickers switched mid-thread)
    # scopes a nonsense query and finds nothing. Turns without a mode
    # (older clients) are assumed to be from the current mode.
    same_mode = [
        t for t in history if not mode or t.get("mode") in ("", mode)
    ]
    prior_users = [
        t["text"] for t in same_mode
        if t["role"] == "user" and t["text"].strip() != (message or "").strip()
    ]
    if not prior_users or not _is_context_dependent(message or ""):
        return message, message, False
    history_text = " ".join(t["text"] for t in same_mode).lower()
    if _new_topic_entity(message or "", history_text):
        # Names a brand-new topic the thread has never mentioned —
        # a topic change wearing follow-up phrasing. Search it clean.
        return message, message, False
    immediate = prior_users[-1]
    substantive = None
    for text in reversed(prior_users):
        if not _is_context_dependent(text):
            substantive = text
            break
    parts = []
    if substantive:
        parts.append(substantive[:300].rstrip("?.! "))
    if immediate != substantive:
        parts.append(immediate[:200].rstrip("?.! "))
    anchor = " ; ".join(parts)
    effective = f"{anchor} — follow-up: {message}"
    if mode in ("classes", "everything") and _COURSE_LIST_Q.search(anchor):
        # Follow-ups about the course list need special handling — both
        # obvious approaches fail empirically (Oct 25 probes): anchoring
        # retrieves only topic textbooks (the summary then can't name a
        # course), and injecting the MY_COURSES doc name into a long
        # query intermittently returns ZERO results. What works:
        # (a) "which one of those is about X?" → ask it standalone as
        #     "which course is about X?" — that phrasing retrieves the
        #     matching course's syllabus, which names the course.
        # (b) other follow-ups ("who teaches that one?") → resolve the
        #     single course code the thread just settled on and ask
        #     standalone with the code in place of the pronoun.
        which = re.sub(
            r"\bwhich one of (those|these|them)\b", "which course",
            message or "", flags=re.IGNORECASE)
        if which != (message or ""):
            return which, f"{anchor} {message}", True
        # Single-course resolution: if the thread just settled on ONE
        # course (the previous answer named exactly one code), a short
        # attribute follow-up ("who teaches that one?") searches best
        # standalone with the pronoun replaced by the code — the long
        # anchored query dilutes the code and retrieves topic lectures
        # whose summary then (honestly) hedges (verified live Oct 25).
        if not _COURSE_CODE.search(message or ""):
            code = None
            for turn in reversed(same_mode):
                codes = {
                    _norm_course_code(c)
                    for c in _COURSE_CODE.findall(turn["text"])
                }
                if len(codes) == 1:
                    code = next(iter(codes))
                    break
                if len(codes) > 1:
                    break
            if code:
                pretty = f"{code[:3]} {code[3:]}"
                subbed = re.sub(
                    r"\b(that one|this one|the same one)\b", pretty,
                    message or "", count=1, flags=re.IGNORECASE)
                if subbed == (message or ""):
                    subbed = re.sub(
                        r"\bit\b", pretty, message or "", count=1,
                        flags=re.IGNORECASE)
                if subbed != (message or ""):
                    return subbed, f"{anchor} {message}", True
                # No pronoun to resolve: the follow-up may be pivoting to
                # a DIFFERENT course ("what about the project management
                # one…") — never pin the settled code onto it; the
                # anchored query (plus the hedge-retry) handles those.
    if len(effective) > 600:
        effective = effective[:600]
    return effective, f"{anchor} {message}", True


# --- Classes pass (Oct 25): the course-list question -------------------
# The classes store contains MY_COURSES.md, an auto-generated doc whose
# full text IS Andrew's enrolled-course list — but the natural phrasing
# "What courses am I taking this semester?" never retrieves it (syllabi
# and worksheets outrank it, and the summary then names only one course).
# Asking for the doc by name retrieves it top-1 with a complete summary.
# So: course-list intent gets a dedicated lookup by document name, and
# follow-ups anchored on a course-list question get query handling of
# their own in _context_for (see the course-list block there).
_COURSE_LIST_Q = re.compile(
    r"\b(what|which|list|show|tell me)\b[^.?\n]{0,50}\b(courses|classes)\b"
    r"[^.?\n]{0,40}\b(taking|enrolled|signed up|registered|i take|i have|my)\b"
    r"|\bmy (courses|classes|course list|class list|schedule)\b"
    r"|\b(courses|classes) (i'?m|i am) (taking|enrolled)",
    re.IGNORECASE,
)
_MY_COURSES_TITLE = re.compile(r"my_?courses", re.IGNORECASE)
_COURSE_CODE = re.compile(r"\bCIS\s*\d{3}\b", re.IGNORECASE)


def _norm_course_code(code: str) -> str:
    """D5 (Andrew, Nov 14 2026): CIS 457 == CIS 458. The course is really
    458 (System Security, Olajide); material labeled 457 refers to it.
    Any 457 code extracted from a question or thread is treated as 458."""
    c = (code or "").replace(" ", "").upper()
    return "CIS458" if c == "CIS457" else c


def _compose_course_list(text: str) -> str:
    """Fallback answer from MY_COURSES' own text when no summary is
    generated: drop the generator banner, one course per line."""
    text = (text or "").strip()
    if len(text) < 40:
        return ""
    text = re.sub(
        r"Auto-generated[^.]*\.\s*Do not hand-edit\.\s*", "", text)
    text = text.lstrip("# ").strip()
    text = re.sub(r"\s+-\s+(CIS\s+\d+)", r"\n- \1", text)
    return text


def _dedupe_results(results: list) -> list:
    """Drop duplicate results: same title modulo version tokens AND same
    leading text (the classes store carries CIS 450 syllabus V2 and V3,
    which otherwise eat two of the five result slots)."""
    seen = set()
    out = []
    for r in results:
        title = re.sub(
            r"[^a-z0-9]+", " ", (r.get("title") or "").lower())
        title = re.sub(r"\b(v|version)\s*\d+\b", "", title).strip()
        key = (title, hash((r.get("text") or "")[:400]))
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def _course_list_answer(client, discoveryengine):
    """Answer a course-list question from the MY_COURSES document.
    Returns the standard result dict, or None to fall back to the
    normal search when the document can't be found."""
    specs = _mode_data_store_specs(discoveryengine, "classes")
    kwargs = dict(
        serving_config=_serving_config_path(),
        query="MY_COURSES",
        page_size=5,
        data_store_specs=specs,
        content_search_spec=discoveryengine.SearchRequest.ContentSearchSpec(
            snippet_spec=discoveryengine.SearchRequest.ContentSearchSpec.SnippetSpec(
                return_snippet=True
            ),
            extractive_content_spec=(
                discoveryengine.SearchRequest.ContentSearchSpec.ExtractiveContentSpec(
                    max_extractive_segment_count=3
                )
            ),
            summary_spec=discoveryengine.SearchRequest.ContentSearchSpec.SummarySpec(
                summary_result_count=5,
                include_citations=False,
                ignore_adversarial_query=True,
                ignore_non_summary_seeking_query=False,
            ),
        ),
    )
    if specs:
        kwargs["query_expansion_spec"] = (
            discoveryengine.SearchRequest.QueryExpansionSpec(
                condition=discoveryengine.SearchRequest.QueryExpansionSpec.Condition.AUTO
            )
        )
    response = client.search(discoveryengine.SearchRequest(**kwargs))
    results = _dedupe_results([_extract_result(r) for r in response.results])
    doc = next(
        (r for r in results
         if _MY_COURSES_TITLE.search(r.get("title") or "")),
        None,
    )
    if doc is None:
        return None
    summary_text = ""
    skipped = []
    if getattr(response, "summary", None):
        summary_text = (response.summary.summary_text or "").strip()
        skipped = list(
            getattr(response.summary, "summary_skipped_reasons", []) or [])
    if skipped or summary_text.startswith("A summary could not be generated"):
        summary_text = ""
    if summary_text:
        answer = summary_text
    else:
        answer = _compose_course_list(doc.get("text") or "")
        if not answer:
            return None
    results = [doc] + [r for r in results if r is not doc]
    return {"answer": answer, "results": results}


_SIMPLIFY_STOP = set(
    "what which when where who whom how about the a an one ones those "
    "these them it its is are was were do does did for of to in on at "
    "that this my i me and or".split()
)


def _simplify_query(message: str) -> str:
    """Content words of a follow-up, for the hedge-retry: strip pronouns,
    openers and stopwords ('what about the project management one — when
    is its midterm?' -> 'project management midterm')."""
    words = [
        w for w in re.findall(r"[a-z0-9']+", (message or "").lower())
        if w not in _SIMPLIFY_STOP and len(w) > 2
    ]
    return " ".join(words[:6])


def _simple_search(client, discoveryengine, query: str, mode: str,
                   specs_mode: str = ""):
    """One plain search with the standard content spec; returns
    (results, summary_text) with skipped/boilerplate summaries blanked.
    Used by the course-list hedge-retry. specs_mode overrides which
    mode's data-store scoping to use (the syllabus path forces the
    classes store even from Everything mode)."""
    specs = _mode_data_store_specs(discoveryengine, specs_mode or mode)
    kwargs = dict(
        serving_config=_serving_config_path(),
        query=query,
        page_size=5,
        data_store_specs=specs,
        content_search_spec=discoveryengine.SearchRequest.ContentSearchSpec(
            snippet_spec=discoveryengine.SearchRequest.ContentSearchSpec.SnippetSpec(
                return_snippet=True
            ),
            extractive_content_spec=(
                discoveryengine.SearchRequest.ContentSearchSpec.ExtractiveContentSpec(
                    max_extractive_segment_count=3
                )
            ),
            summary_spec=discoveryengine.SearchRequest.ContentSearchSpec.SummarySpec(
                summary_result_count=5,
                include_citations=False,
                ignore_adversarial_query=True,
                ignore_non_summary_seeking_query=False,
            ),
        ),
    )
    if specs:
        kwargs["query_expansion_spec"] = (
            discoveryengine.SearchRequest.QueryExpansionSpec(
                condition=discoveryengine.SearchRequest.QueryExpansionSpec.Condition.AUTO
            )
        )
    response = client.search(discoveryengine.SearchRequest(**kwargs))
    results = _dedupe_results([_extract_result(r) for r in response.results])
    summary_text = ""
    skipped = []
    if getattr(response, "summary", None):
        summary_text = (response.summary.summary_text or "").strip()
        skipped = list(
            getattr(response.summary, "summary_skipped_reasons", []) or [])
    if skipped or summary_text.startswith("A summary could not be generated"):
        summary_text = ""
    return results, summary_text


_HEDGE = re.compile(
    r"no information available|not enough information|no specific "
    r"information", re.IGNORECASE)


# --- Admit-and-guess (Andrew, Dec 22, 2026) -------------------------------
# When retrieval finds nothing, a bare "I couldn't find anything" is
# honest but useless, and a confident unsourced answer is worse. So the
# bot admits the miss plainly AND offers a clearly-labeled best guess:
# never cited, never dressed as KB content, results stay empty, and the
# UI shows a "Best guess" badge (guess=True). Sensitive/destructive/
# account-specific topics get the admission plus a safe next step only —
# no guess. Guess generation is Vertex AI Gemini via REST with ADC; any
# failure falls back to the plain admission, never an error page.
GUESS_MODEL = os.environ.get("GUESS_MODEL", "gemini-2.5-flash")
GUESS_LOCATION = os.environ.get("GUESS_LOCATION", "us-central1")

_GUESS_SENSITIVE = re.compile(
    r"\b(password|passcode|pin code|reset (my|his|her|their|the)|"
    r"bypass|unlock (my|his|her|their|the) account|credentials?|"
    r"social security|ssn|delete|wipe|erase|format (the|my)|"
    r"change (my|the) grade|grade change|someone else'?s account|"
    r"another (user|student|person)'?s|disable (mfa|two.factor|2fa)|"
    r"turn off (mfa|two.factor|2fa)|security question|"
    r"bank account|credit card|payment (info|information|details))\b",
    re.IGNORECASE,
)

_GUESS_PREFIX = (
    "That's not in the knowledge base, so this is my best guess — "
    "not a sourced answer:\n\n"
)
_GUESS_SENSITIVE_ANSWER = (
    "I couldn't find anything about that in your knowledge base, and "
    "that's not something I should guess at. The safe next step is to "
    "contact the IT Service Desk (616-331-2101, it@gvsu.edu) so a "
    "person can verify identity and handle it through the proper process."
)


def _best_guess_text(message: str) -> str:
    """One short, hedged, citation-free guess from general knowledge.
    Returns "" on any failure so callers fall back to plain admission."""
    import json as _json
    import urllib.request

    # Primary: Andrew's local model via the NUC gateway's token-guarded
    # guess route (Dec 22: Gemini API prepaid credits depleted, Vertex
    # publisher models 404 on this project — local Llama it is).
    gateway_token = os.environ.get("GUESS_GATEWAY_TOKEN", "")
    if gateway_token:
        try:
            req = urllib.request.Request(
                os.environ.get(
                    "GUESS_GATEWAY_URL",
                    "https://nucwol3-ssd.taile72a68.ts.net/website-chat/guess"),
                data=_json.dumps(
                    {"question": (message or "")[:1000]}).encode(),
                method="POST",
                headers={"Content-Type": "application/json",
                         "x-guess-token": gateway_token})
            with urllib.request.urlopen(req, timeout=60) as resp:
                text = _json.loads(resp.read()).get("guess", "").strip()
            text = re.sub(r"https?://\S+", "", text)
            text = re.sub(r"\[\d+\]", "", text).strip()
            if text:
                return text
        except Exception as exc:
            app.logger.error("GUESS_MODE gateway failed (%s code=%s)",
                             type(exc).__name__, getattr(exc, "code", "-"))

    import google.auth
    import google.auth.transport.requests

    creds, _ = google.auth.default(scopes=[
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/generative-language",
    ])
    creds.refresh(google.auth.transport.requests.Request())
    prompt = (
        "You are helping at a university IT service desk. The knowledge "
        "base had no answer to the question below. Give your best guess "
        "from general IT knowledge in 2-4 complete sentences: say what "
        "it most likely means, distinguish it from the alternative the "
        "asker suggested if they suggested one, and end with what to "
        "check first. Hedge honestly (\"usually\", \"most likely\"). "
        "Never cite sources, never invent university policy, phone "
        "numbers, URLs, or procedures, and never claim this came from "
        "a knowledge base.\n\nQuestion: " + (message or "")[:1000]
    )
    # Generative Language API first (this project has no Vertex publisher
    # model access — verified Dec 22, 404 in global/us-central1), Vertex
    # AI as fallback if that ever changes.
    urls = [
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GUESS_MODEL}:generateContent",
        f"https://{GUESS_LOCATION}-aiplatform.googleapis.com/v1/projects/"
        f"{GCP_PROJECT}/locations/{GUESS_LOCATION}/publishers/google/"
        f"models/{GUESS_MODEL}:generateContent",
    ]
    body = _json.dumps({
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 400},
    }).encode()
    data = None
    last_exc = None
    for url in urls:
        headers = {"Authorization": f"Bearer {creds.token}",
                   "Content-Type": "application/json",
                   "x-goog-user-project": GCP_PROJECT}
        # Gemini API wants an API key (OAuth alone 403s on scope);
        # restricted key lives in Secret Manager, mounted as env.
        api_key = os.environ.get("GUESS_API_KEY", "")
        if api_key and "generativelanguage" in url:
            headers["x-goog-api-key"] = api_key
        req = urllib.request.Request(
            url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = _json.loads(resp.read())
            break
        except Exception as exc:
            last_exc = exc
    if data is None:
        raise last_exc
    parts = (data.get("candidates", [{}])[0].get("content", {})
             .get("parts", []))
    text = "".join(p.get("text", "") for p in parts).strip()
    # Belt and braces: a guess must never carry citations or links.
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"\[\d+\]", "", text).strip()
    return text


def _admit_and_guess(message: str, mode: str, context_used: bool):
    """No-result answer: admit the miss, then a labeled guess (or a
    safe-next-step refusal for sensitive topics). results stay empty so
    no Sources footer can ever attach to a guess."""
    if _GUESS_SENSITIVE.search(message or ""):
        app.logger.info("GUESS_MODE sensitive-refusal mode=%s", mode)
        return {"answer": _GUESS_SENSITIVE_ANSWER, "results": [],
                "context_used": context_used, "guess": False,
                "guess_refused": True}
    try:
        guess = _best_guess_text(message)
    except Exception as exc:  # guess is a bonus, never a failure mode
        app.logger.error("GUESS_MODE generation failed (%s code=%s)",
                         type(exc).__name__, getattr(exc, "code", "-"))
        guess = ""
    if not guess:
        return {"answer": "I couldn't find anything about that in your "
                          "knowledge base.",
                "results": [], "context_used": context_used,
                "guess": False}
    app.logger.info("GUESS_MODE labeled-guess mode=%s chars=%d",
                    mode, len(guess))
    return {"answer": _GUESS_PREFIX + guess, "results": [],
            "context_used": context_used, "guess": True}


# --- v6 (Oct 25 night): syllabus-by-code for course attribute questions --
# Attribute questions about ONE course (who teaches it, when's the
# midterm, what textbook) answered through general search pick the
# WRONG course's documents: Craig Clay teaches two of the courses, so
# his docs dominate instructor queries, and the bot answered "Clay" for
# CIS 458 (actually Olajide). But a syllabus search by code is reliable
# ("CIS 458 syllabus" returns that syllabus top-1), so when a target
# course is identifiable — named in the question, named by its topic
# ("project management" -> CIS 450), or the single course the thread
# just settled on — answer from a classes-scoped syllabus search.
_COURSE_TOPICS = [
    ("management of information systems", "460"),
    ("project management", "450"),
    ("database security", "458"),
    ("system security", "458"),
    ("cyber forensics", "430"),
    ("computer forensics", "430"),
    ("forensics", "430"),
]
_ATTR_Q = re.compile(
    r"\b(who teaches|instructor|professor|teacher|taught by|midterm|"
    r"final exam|finals?\b|exam|textbook|office hours|when (is|does|are)|"
    r"what time|meeting (time|day)|grading|grade (breakdown|weights)|"
    r"prerequisite|classroom|required book)\b",
    re.IGNORECASE,
)


def _course_attribute_target(message: str, history: list):
    """Identify (course_code, query_message) for an attribute question,
    or None. Resolution order: code named in the message; course topic
    phrase in the message; the single course code the thread most
    recently settled on (pronouns in the message are replaced by it)."""
    msg = message or ""
    if not _ATTR_Q.search(msg):
        return None
    m = _COURSE_CODE.search(msg)
    if m:
        return _norm_course_code(m.group(0)), msg
    low = msg.lower()
    for phrase, digits in _COURSE_TOPICS:
        if phrase in low:
            return f"CIS{digits}", msg
    for turn in reversed(history):
        codes = {
            _norm_course_code(c)
            for c in _COURSE_CODE.findall(turn["text"])
        }
        if len(codes) == 1:
            code = next(iter(codes))
            pretty = f"{code[:3]} {code[3:]}"
            q = re.sub(
                r"\b(that one|this one|the same one)\b", pretty, msg,
                count=1, flags=re.IGNORECASE)
            if q == msg:
                q = re.sub(
                    r"\bit\b", pretty, msg, count=1, flags=re.IGNORECASE)
            return code, q
        if len(codes) > 1:
            break
    return None


_INSTRUCTOR_Q = re.compile(
    r"\b(who teaches|who is the instructor|instructor|professor|"
    r"taught by|teacher)\b", re.IGNORECASE)
_INSTRUCTOR_NAME = [
    # Colon-anchored first: in "Instructor Information Instructor:
    # Syed Ali Qasim…" the loose pattern's first match swallows the
    # second "Instructor" into a false capture; the colon form goes
    # straight to the real one.
    re.compile(
        r"[Ii]nstructor:\s*"
        r"([A-Z][\w.'-]+(?:\s+\([A-Za-z]+\))?(?:\s+[A-Z][\w.'-]+){1,2})"),
    re.compile(
        r"[Ii]nstructor[:\s]*"
        r"([A-Z][\w.'-]+(?:\s+\([A-Za-z]+\))?(?:\s+[A-Z][\w.'-]+){1,2})"),
    re.compile(
        r"[Tt]aught by\s+"
        r"([A-Z][\w.'-]+(?:\s+\([A-Za-z]+\))?(?:\s+[A-Z][\w.'-]+){1,2})"),
    re.compile(
        r"[Pp]rofessor\s+"
        r"([A-Z][\w.'-]+(?:\s+\([A-Za-z]+\))?(?:\s+[A-Z][\w.'-]+){1,2})"),
]
_NAME_STOP = {
    "Office", "Email", "Phone", "Telephone", "Hours", "Course",
    "Syllabus", "Information", "Systems", "Security", "Management",
    "Fall", "Contact", "Room", "Location",
}


def _extract_instructor(text: str) -> str:
    """Pull an instructor name out of a syllabus doc's text. '' if no
    confident match (caller falls back to the summary path)."""
    for pat in _INSTRUCTOR_NAME:
        # finditer, not search: a doc can mention "Instructor" first in
        # a heading ("Instructor Information Instructor: Syed Ali
        # Qasim…") where the first match is a false capture — validate
        # every match and take the first that checks out.
        for m in pat.finditer(text or ""):
            name = m.group(1).strip(" .,:;")
            tokens = name.split()
            # The capture may run one token too long ("Folu Olajide
            # Office Hours…") — trim trailing non-name tokens, then
            # require at least a first+last name with no stopwords.
            while tokens and tokens[-1].strip("()") in _NAME_STOP:
                tokens.pop()
            plain = [t.strip("()") for t in tokens]
            if len(tokens) >= 2 and not any(
                    t in _NAME_STOP for t in plain):
                return " ".join(tokens)
    return ""


def _syllabus_doc(results: list, digits: str):
    """The result that IS the course's syllabus doc: its title names
    the course code and says 'syllabus'."""
    for r in results:
        title = (r.get("title") or "").lower()
        if digits in title and "syllabus" in title:
            return r
    return None


def _course_attribute_answer(client, discoveryengine, message, history,
                             mode, context_used):
    """Answer a course attribute question from a syllabus-by-code
    search (classes store). None -> fall back to the normal flow."""
    target = _course_attribute_target(message, history)
    if target is None:
        return None
    code, q_msg = target
    pretty = f"{code[:3]} {code[3:]}"
    digits = code[3:]
    if _INSTRUCTOR_Q.search(message or ""):
        # Instructor questions get a DETERMINISTIC path (v6.1): even a
        # syllabus-scoped summary flips between the right syllabus and
        # another course's intro/bio docs (observed live: identical
        # query answered Olajide standalone but Clay in a thread). So
        # fetch the syllabus doc by code and extract the name from ITS
        # text; only fall through when extraction finds nothing.
        try:
            s_results, _ = _simple_search(
                client, discoveryengine, f"{pretty} syllabus", mode,
                specs_mode="classes")
        except Exception:
            s_results = []
        doc = _syllabus_doc(s_results, digits)
        if doc is not None:
            name = _extract_instructor(doc.get("text") or "")
            if name:
                ordered = [doc] + [r for r in s_results if r is not doc]
                return {
                    "answer": (
                        f"Based on the {pretty} syllabus, the course is "
                        f"taught by {name}."
                    ),
                    "results": ordered,
                    "context_used": context_used,
                }
    query = q_msg if pretty in q_msg else f"{q_msg} {pretty}"
    query = f"{query} syllabus"
    try:
        results, summary = _simple_search(
            client, discoveryengine, query, mode, specs_mode="classes")
    except Exception:
        return None
    if not summary or _HEDGE.search(summary):
        return None
    # Distrust the summary if nothing retrieved even mentions the code.
    if not any(
        digits in (r.get("title") or "")
        or digits in (r.get("text") or "")[:300]
        for r in results
    ):
        return None
    return {"answer": _maybe_sign(summary, message, results),
            "results": results, "context_used": context_used}


def search_agent_builder(message: str, mode: str = DEFAULT_MODE,
                         history=None) -> dict:
    """Run one Discovery Engine search and shape it for the chat UI."""
    # Imported lazily so MOCK_MODE (and local UI work) runs without the
    # package installed and without Google credentials.
    from google.cloud import discoveryengine_v1 as discoveryengine

    client = discoveryengine.SearchServiceClient()

    history = _clean_history(history)
    effective_query, intent_text, context_used = _context_for(
        message, history, mode)
    # Operational log only — never log the query text itself: the
    # effective query is the visitor's question (rewritten with thread
    # context for follow-ups), and stdout lands in Cloud Logging.
    print(f"search mode={mode} context_used={context_used}", flush=True)

    # Course-list fast path: answer "what courses am I taking?" from the
    # MY_COURSES document directly (see _COURSE_LIST_Q above). Only for
    # a standalone ask — a follow-up ABOUT the list goes through normal
    # anchored search with the doc name injected (see _context_for).
    if (not context_used and mode in ("classes", "everything")
            and _COURSE_LIST_Q.search(message or "")):
        fast = _course_list_answer(client, discoveryengine)
        if fast is not None:
            fast["context_used"] = context_used
            return fast

    # Syllabus-by-code path for course attribute questions (v6).
    if (mode in ("classes", "everything")
            and not _DRAFT_REQUEST.search(intent_text or "")):
        attr = _course_attribute_answer(
            client, discoveryengine, message, history, mode, context_used)
        if attr is not None:
            return attr

    specs = _mode_data_store_specs(discoveryengine, mode)
    request_kwargs = dict(
        serving_config=_serving_config_path(),
        query=effective_query,
        page_size=5,
        data_store_specs=specs,
        content_search_spec=discoveryengine.SearchRequest.ContentSearchSpec(
            snippet_spec=discoveryengine.SearchRequest.ContentSearchSpec.SnippetSpec(
                return_snippet=True
            ),
            # Ask for extractive segments too: for classes-store docs the
            # snippet is a short truncated excerpt, while extractive_segments
            # carry the document's full text (verified by API probe Oct 21 —
            # MY_COURSES' complete course list lives there). The no-summary
            # fallback digest is built from these.
            extractive_content_spec=(
                discoveryengine.SearchRequest.ContentSearchSpec.ExtractiveContentSpec(
                    max_extractive_segment_count=3
                )
            ),
            # Ask for a generated summary over the results. If the app's
            # serving config doesn't provide one, summary stays empty and we
            # fall back to the top snippet below.
            summary_spec=discoveryengine.SearchRequest.ContentSearchSpec.SummarySpec(
                summary_result_count=5,
                include_citations=False,
                ignore_adversarial_query=True,
                # Oct 24 experiment (Andrew's draft-shape problem): draft
                # prompts ("write me a response...") are not summary-seeking
                # questions, so with this True the API skipped summarization
                # and draft answers fell back to multi-source compilations.
                # False asks for a summary regardless, so drafts come back
                # single-response shaped; plain questions are unaffected
                # (they were summary-seeking already), adversarial queries
                # are still ignored above, and classes OUT_OF_DOMAIN skips
                # still fall back via summary_skipped_reasons.
                ignore_non_summary_seeking_query=False,
            ),
        ),
    )
    if specs:
        # Query expansion (synonym/related-phrasing matching) is only allowed
        # when the request is scoped to specific data stores. For unscoped
        # multi-datastore search the API rejects it (verified live Oct 21:
        # 400 "Setting query_expansion_spec proto fields is not allowed for
        # multi-datastore search"), so Everything mode omits it.
        request_kwargs["query_expansion_spec"] = (
            discoveryengine.SearchRequest.QueryExpansionSpec(
                condition=discoveryengine.SearchRequest.QueryExpansionSpec.Condition.AUTO
            )
        )
    request = discoveryengine.SearchRequest(**request_kwargs)

    response = client.search(request)
    results = _dedupe_results([_extract_result(r) for r in response.results])

    summary_text = ""
    skipped_reasons = []
    if getattr(response, "summary", None):
        summary_text = (response.summary.summary_text or "").strip()
        skipped_reasons = list(
            getattr(response.summary, "summary_skipped_reasons", []) or [])
    # When the API SKIPS summarization (e.g. OUT_OF_DOMAIN_QUERY_IGNORED,
    # observed on classes-scoped searches Oct 21), it still returns a canned
    # sentence as summary_text. Never present that boilerplate as an answer —
    # fall through to the snippet-based shaping below instead.
    if skipped_reasons or summary_text.startswith("A summary could not be generated"):
        summary_text = ""

    # Draft mode (Oct 24, dual-use law): a "write me a response" prompt
    # wants ONE paste-ready template, not a multi-source compilation.
    # Take the top result's full text (cleaned of doc-internal headers
    # and any signature the template itself carries), frame it with an
    # upbeat opener (Andrew's cheerful-draft tone, Oct 24), and let
    # _maybe_sign append his signature. This overrides both the summary
    # and the excerpt-digest paths for draft intents.
    if _DRAFT_REQUEST.search(intent_text or "") and results:
        with_text = [r for r in results if r.get("text")]
        if with_text:
            pick = _pick_draft_result(intent_text, with_text)
            draft = _clean_draft_text(pick["text"])
            if draft:
                return {"answer": _maybe_sign(
                    _DRAFT_FRAME + draft, intent_text, results),
                    "results": results, "context_used": context_used}

    if summary_text:
        answer = summary_text
    elif results:
        with_text = [r for r in results if r.get("text")]
        if with_text:
            where = {
                "classes": "your class documents",
                "service-desk": "the service desk knowledge base",
            }.get(mode, "your documents")
            lines = [f"Here's what I found in {where}:"]
            for r in with_text[:5]:
                lines.append(f"• {r['title']}: {r['text'][:450]}")
            answer = "\n".join(lines)
        else:
            titles = [r["title"] for r in results[:5] if r["title"]]
            if titles:
                answer = ("I found these in your sources: " + "; ".join(titles)
                          + ". See the sources below for details.")
            else:
                answer = (
                    f"I found {len(results)} result(s) — "
                    "see the sources below."
                )
    else:
        answer = "I couldn't find anything about that in your knowledge base."

    answer = _maybe_sign(answer, intent_text, results)
    if (context_used and mode in ("classes", "everything")
            and _COURSE_LIST_Q.search(intent_text or "")
            and (_HEDGE.search(answer or "")
                 or answer.startswith("I couldn't find anything"))):
        # Hedge-retry for course-list follow-ups: the anchored summary
        # sometimes answers "no information available…" even though the
        # fact sits in a syllabus/schedule doc — a short standalone query
        # of just the follow-up's content words retrieves it (e.g.
        # "project management midterm" -> the CIS 450 schedule and the
        # midterms cheat-sheet doc). One retry, only on a hedge.
        simple = _simplify_query(message or "")
        if simple and simple.lower() != (message or "").lower():
            try:
                r_results, r_summary = _simple_search(
                    client, discoveryengine, simple, mode)
            except Exception:
                r_results, r_summary = [], ""
            if r_summary and not _HEDGE.search(r_summary):
                return {"answer": _maybe_sign(r_summary, intent_text,
                                              r_results),
                        "results": r_results, "context_used": True}
    if (context_used and mode in ("classes", "everything")
            and answer.startswith("I couldn't find anything")
            and _COURSE_LIST_Q.search(intent_text or "")):
        # Safety net for course-list follow-ups: if the anchored search
        # came back empty, at least show the actual course list (fetched
        # by document name, which is reliable) instead of a dead end.
        fast = _course_list_answer(client, discoveryengine)
        if fast is not None:
            fast["context_used"] = True
            return fast

    if (((not results
            and answer.startswith("I couldn't find anything"))
            or re.search(r"no mention of|does not mention|"
                         r"no information (available|about)|"
                         r"not enough information",
                         answer or "", re.IGNORECASE))
            and not _DRAFT_REQUEST.search(intent_text or "")):
        # Second trigger: weak results whose summary itself admits no
        # mention of the thing asked (observed live Dec 22 paraphrase).
        # Admit-and-guess (Dec 22): retrieval found nothing and every
        # sourced safety net above already had its chance. Draft
        # requests are excluded — a guessed draft template would be
        # paste-ready misinformation with Andrew's name near it.
        return _admit_and_guess(message, mode, context_used)

    return {"answer": answer,
            "results": results, "context_used": context_used}


# Andrew's signature rule (Oct 24): when the user asks the bot to WRITE a
# response (a draft-style prompt, not a plain question), the answer must end
# with his desk signature block. Written in Markdown so the chat's renderer
# shows it as specified: bold name, italic title lines, then the two links
# clickable (services site + mailto). Applied post-answer because Discovery
# Engine's SummarySpec takes no custom prompt — appending here covers both
# the summary path and the excerpt-digest fallback identically.
SIGNATURE_BLOCK = (
    "\n\n**Andrew Van Ek**\n"
    "*IT Service Desk Student Employee*\n"
    "*GVSU Information Technology*\n"
    "616-331-2101\n"
    "[services.gvsu.edu](https://services.gvsu.edu)\n"
    "[it@gvsu.edu](mailto:it@gvsu.edu)"
)

_DRAFT_REQUEST = re.compile(
    r"\b(write|draft|compose|create|prepare)\b[^.\n]{0,60}"
    r"\b(response|reply|email|message)\b"
    r"|\bresponse\b[^.\n]{0,30}\bto (a |the )?user\b"
    r"|\b(draft|write|compose)\b[^.\n]{0,50}\bfor (a |the |an )?user\b",
    re.IGNORECASE,
)


_DRAFT_FRAME = (
    "Absolutely, happy to help! Here's a draft you can send:\n\n"
)

_DEVICE_WORDS = re.compile(
    r"\b(computer|laptop|desktop|mac|macbook|pc|phone|cell|mobile|"
    r"iphone|android|playstation|ps5|ps4|xbox|nintendo|switch|"
    r"tablet|ipad|smart tv|television|tv)\b",
    re.IGNORECASE,
)


# Device word -> substring to look for in a result TITLE, for
# GameNet drafts that name a device. Title matching beats ranking here:
# the More Information doc mentions phones AND computers, so the engine
# ranks it above the Phone template for phone prompts (observed Oct 24).
_DEVICE_TITLE_KEYS = [
    (r"playstation|ps5|ps4", "playstation"),
    (r"xbox", "xbox"),
    (r"nintendo|switch", "switch"),
    (r"computer|laptop|desktop|mac|macbook|pc", "computer"),
    (r"phone|cell|mobile|iphone|android", "phone"),
    (r"tablet|ipad", "tablet"),
    (r"smart tv|television|\btv\b", "tv"),
]


def _pick_draft_result(message: str, results):
    # GameNet device rule (Andrew, Oct 24): a draft prompt that names a
    # device gets the variant whose TITLE names that device — ranking
    # alone is unreliable (see _DEVICE_TITLE_KEYS). If NO device is
    # explicitly named, do NOT guess from ranking — fall back to the
    # device-unknown template that asks what type of device it is.
    # (Smart TVs need no denial template: they are allowed on GameNet.)
    top = results[0]
    msg = message or ""
    msg_lower = msg.lower()
    if "gamenet" not in msg_lower and "game net" not in msg_lower:
        return top
    for words, key in _DEVICE_TITLE_KEYS:
        if re.search(r"\b(" + words + r")\b", msg, re.IGNORECASE):
            for r in results:
                if key in (r.get("title") or "").lower():
                    return r
            break
    if not _DEVICE_WORDS.search(msg):
        for want in ("more information", "unknown device"):
            for r in results:
                if want in (r.get("title") or "").lower():
                    return r
    return top


def _clean_draft_text(text: str) -> str:
    # Live result text is a SINGLE line: _extract_result joins segments
    # with spaces and _clean_text collapses all whitespace, so the doc's
    # title, provenance note, greeting and body arrive as one line. The
    # old line-based stripper dropped that whole line when it started
    # with "# " — draft_len=0 live (Oct 24) while local multi-line tests
    # passed. Strip by pattern instead, never by line position.
    body = text or ""
    # Drop Muse's import-time provenance note wherever it sits.
    body = re.sub(r"\(Service Desk response template[^)]*\)", "", body)
    body = body.strip()
    # Drop a leading Markdown title ("# GameNet ...") up to the greeting.
    # Every desk template greets with Hello/Hi; if there is no greeting,
    # leave the text alone rather than risk deleting the body.
    if body.startswith("# "):
        m = re.search(r"\b(Hello|Hi)\b", body)
        if m:
            body = body[m.start():]
    # Drop any signature the template itself carries (Resolution
    # Response ends with one) so _maybe_sign appends the single
    # canonical block instead of doubling it.
    idx = body.find("Andrew Van Ek")
    if idx != -1:
        body = body[:idx].rstrip()
    return body.strip()


def _maybe_sign(answer: str, message: str, results) -> str:
    # Only real answers get signed: no results means the "couldn't find
    # anything" branch. Never sign twice: skip if the answer already ends
    # with the canonical block, or if the template's own signature is
    # still trailing (Resolution Response). The old substring guard
    # ("it@gvsu.edu" anywhere) wrongly suppressed signatures whenever a
    # quoted excerpt merely mentioned the address (GameNet draft, Oct 24).
    if not results:
        return answer
    tail = answer.rstrip()
    if (tail.endswith("[it@gvsu.edu](mailto:it@gvsu.edu)")
            or "Andrew Van Ek" in tail[-300:]):
        return answer
    if _DRAFT_REQUEST.search(message or ""):
        return tail + SIGNATURE_BLOCK
    return answer


MOCK_RESPONSES = {
    "classes": {
        "answer": (
            "[mock] Based on your class documents: you are taking CIS 458 "
            "(System Security) and CIS 460 (Management of Information Systems) "
            "this term. (Canned MOCK_MODE data — no Google call was made.)"
        ),
        "results": [
            {
                "title": "Fall 2026 class schedule",
                "link": "https://example.com/classes/fall-2026",
                "snippet": "CIS 458 System Security; CIS 460 Management of Information Systems.",
            },
            {
                "title": "Studying — where I left off",
                "link": "https://example.com/classes/study-guide",
                "snippet": "Pointer guide to current study materials.",
            },
        ],
    },
    "service-desk": {
        "answer": (
            "[mock] To register a device on the GVSU network, use the "
            "TeamDynamix Device Registration form, then connect with your "
            "GVSU credentials. (Canned MOCK_MODE data — no Google call was made.)"
        ),
        "results": [
            {
                "title": "Device Registration — TeamDynamix",
                "link": "https://us1.teamdynamix.com/tdapp/form/DeviceRegistration?__cust=gvsu",
                "snippet": "Register a device for network access.",
            },
            {
                "title": "Knowledge base — start here",
                "link": "https://example.com/kb/start",
                "snippet": "Index of service desk articles and runbooks.",
            },
        ],
    },
    "everything": {
        "answer": (
            "[mock] Searching everything: service desk KB plus your class "
            "documents. (Canned MOCK_MODE data — no Google call was made.)"
        ),
        "results": [
            {
                "title": "Knowledge base — start here",
                "link": "https://example.com/kb/start",
                "snippet": "Index of service desk articles and runbooks.",
            },
            {
                "title": "Fall 2026 class schedule",
                "link": "https://example.com/classes/fall-2026",
                "snippet": "CIS 458 System Security; CIS 460 Management of Information Systems.",
            },
        ],
    },
}


@app.post("/api/chat")
def chat():
    payload = request.get_json(silent=True) or {}
    message = str(payload.get("message", "")).strip()
    if not message:
        return jsonify(error="Field 'message' is required."), 400
    mode = str(payload.get("mode", DEFAULT_MODE)).strip().lower()
    if mode not in MODES:
        mode = DEFAULT_MODE

    if MOCK_MODE:
        body = dict(MOCK_RESPONSES[mode])
        body["mode"] = mode
        body["context_used"] = bool(_clean_history(payload.get("history")))
        return jsonify(body)

    if mode == "classes" and not CLASSES_STORE_CONNECTED:
        # Honest placeholder, not a fake search: the store exists but is
        # not connected to the engine (and is still being filled by sync).
        return jsonify(answer=CLASSES_NOT_CONNECTED_ANSWER, results=[], mode=mode)

    try:
        result = search_agent_builder(
            message, mode, history=payload.get("history"))
        result["mode"] = mode
        return jsonify(result)
    except Exception as exc:  # surface a clean error to the UI, not a 500 page
        # Log the failure class only. app.logger.exception() writes the
        # full traceback, and str(exc) can embed the request (including
        # the visitor's query) from the search API's error message;
        # echoing it to the client would leak the same detail there.
        app.logger.error("Discovery Engine search failed (%s)",
                         type(exc).__name__)
        return jsonify(error="Search is temporarily unavailable."), 502


if __name__ == "__main__":
    # Local/dev entry point. In production the Dockerfile runs gunicorn.
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
