'use strict';

// ============================================================
// Utilities
// ============================================================

function getVal(value) {
  if (!value || typeof value !== 'object') return null;
  for (const k of ['stringValue', 'intValue', 'boolValue', 'doubleValue']) {
    if (k in value) return value[k];
  }
  if ('arrayValue' in value && value.arrayValue && value.arrayValue.values) {
    return value.arrayValue.values.map(getVal);
  }
  return null;
}

// Spans recorded before the enum-normalization fix in openinference-streaming.patch
// have the span kind stringified as "OpenInferenceSpanKindValues.MEMBER_NAME"
// (Python's str(enum)). Strip that prefix so old and new spans render the same way.
const ENUM_STR_PREFIX = 'OpenInferenceSpanKindValues.';

function getSpanKind(attrs, spanName = '') {
  const kind = getVal((attrs || {})['openinference.span.kind']);
  if (typeof kind === 'string' && kind.startsWith(ENUM_STR_PREFIX)) return kind.slice(ENUM_STR_PREFIX.length);
  if (kind) return kind;
  const operation = getVal((attrs || {})['gen_ai.operation.name']);
  if (operation === 'invoke_agent') return 'AGENT';
  if (operation === 'chat' || spanName.endsWith('ChatModel')) return 'LLM';
  return null;
}

function escHtml(s) {
  if (typeof s !== 'string') s = String(s ?? '');
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function lazyDetails(summaryText, buildFn, open) {
  const d = document.createElement('details');
  const s = document.createElement('summary');
  s.textContent = summaryText;
  d.appendChild(s);
  let populated = open;
  d.addEventListener('toggle', () => {
    if (d.open) {
      if (!populated) d.appendChild(buildFn());
      populated = true;
    } else {
      while (d.lastChild !== s) d.removeChild(d.lastChild);
      populated = false;
    }
  });
  if (open) {
    d.appendChild(buildFn());
    d.open = true;
  }
  return d;
}

function el(tag, attrs) {
  const e = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (k === 'className') e.className = v;
      else if (k === 'textContent') e.textContent = v;
      else if (k === 'innerHTML') e.innerHTML = v;
      else if (k.startsWith('on')) e.addEventListener(k.slice(2).toLowerCase(), v);
      else e.setAttribute(k, v);
    }
  }
  for (let i = 2; i < arguments.length; i++) {
    const child = arguments[i];
    if (child == null) continue;
    if (typeof child === 'string') e.appendChild(document.createTextNode(child));
    else if (child instanceof Node) e.appendChild(child);
  }
  return e;
}

function fmtTime(nanos) {
  if (!nanos) return '-';
  const d = new Date(nanos / 1e6);
  const pad = n => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' '
    + pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
}

function fmtTimeShort(nanos) {
  if (!nanos) return '-';
  const d = new Date(nanos / 1e6);
  const pad = n => String(n).padStart(2, '0');
  return pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
}

function fmtDuration(startNanos, endNanos) {
  if (!endNanos || !startNanos) return '-';
  const ms = (endNanos - startNanos) / 1e6;
  if (ms < 1000) return ms.toFixed(0) + 'ms';
  if (ms < 60000) return (ms / 1000).toFixed(1) + 's';
  return (ms / 60000).toFixed(1) + 'm';
}

function parseTraceHash(hash) {
  // Parse #/trace/<issue>/<traceId>[/<spanId>]
  // OTEL trace IDs are 32 hex chars, span IDs are 16 hex chars
  if (!hash.startsWith('#/trace/')) return null;
  const parts = hash.slice(8).split('/');
  if (parts.length < 2) return null;

  const isTraceId = s => /^[0-9a-f]{32}$/i.test(s);
  const isSpanId = s => /^[0-9a-f]{16}$/i.test(s);

  const lastPart = parts[parts.length - 1];
  const secondToLast = parts.length >= 2 ? parts[parts.length - 2] : null;

  let spanId = null;
  let traceId = null;
  let issue = null;

  try {
    if (isSpanId(lastPart) && isTraceId(secondToLast)) {
      // Hash has spanId: #/trace/<issue>/<traceId>/<spanId>
      spanId = parts.pop().toLowerCase();
      traceId = parts.pop().toLowerCase();
      issue = decodeURIComponent(parts.join('/'));
    } else if (isTraceId(lastPart)) {
      // Hash has no spanId: #/trace/<issue>/<traceId>
      traceId = parts.pop().toLowerCase();
      issue = decodeURIComponent(parts.join('/'));
    } else {
      return null;
    }
  } catch (e) {
    // Malformed percent-encoding in issue
    console.error('Failed to parse trace hash:', hash, e);
    return null;
  }

  return {issue, traceId, spanId};
}

function fmtTokens(n) {
  if (n >= 1e6) return (n / 1e6).toFixed(1) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'k';
  return String(n);
}

function llmTokenCounts(attrs) {
  return {
    promptTokens: Number(getVal(attrs['llm.token_count.prompt']) ?? getVal(attrs['gen_ai.usage.input_tokens']) ?? 0),
    completionTokens: Number(getVal(attrs['llm.token_count.completion'])
      ?? getVal(attrs['gen_ai.usage.output_tokens']) ?? 0),
    cacheRead: Number(getVal(attrs['metadata.usage.cached_prompt_tokens'])
      ?? getVal(attrs['gen_ai.usage.cache_read.input_tokens']) ?? 0),
    cacheWrite: Number(getVal(attrs['metadata.usage.cached_creation_tokens'])
      ?? getVal(attrs['gen_ai.usage.cache_creation.input_tokens']) ?? 0),
  };
}

function fmtPromptTokens({promptTokens, cacheRead, cacheWrite}, suffix = '') {
  const parts = [];
  if (cacheRead) parts.push(fmtTokens(cacheRead) + ' cached');
  if (cacheWrite) parts.push(fmtTokens(cacheWrite) + ' new');
  return fmtTokens(promptTokens) + suffix + (parts.length ? ' (' + parts.join(', ') + ')' : '');
}

function aggregateLlmStats(spans) {
  const stats = {calls: 0, promptTokens: 0, completionTokens: 0, cacheRead: 0, cacheWrite: 0, models: new Set()};

  function collect(span) {
    const attrs = span.attributes || {};
    if (getSpanKind(attrs, span.name) === 'LLM') {
      const usage = llmTokenCounts(attrs);
      stats.calls++;
      stats.promptTokens += usage.promptTokens;
      stats.completionTokens += usage.completionTokens;
      stats.cacheRead += usage.cacheRead;
      stats.cacheWrite += usage.cacheWrite;
      const model = getVal(attrs['llm.model_name']) ?? getVal(attrs['gen_ai.response.model'])
        ?? getVal(attrs['gen_ai.request.model']);
      if (model) stats.models.add(model);
    }
    if (span.children) span.children.forEach(collect);
  }

  spans.forEach(collect);
  return stats;
}

function isTraceComplete(spans) {
  return spans.some(s => !s.parent_span_id && s.end_time && !getVal(s.attributes?.['temporal.grouped']));
}

function fmtAgo(nanos) {
  if (!nanos) return '';
  const ms = Date.now() - nanos / 1e6;
  if (ms < 60000) return 'just now';
  if (ms < 3600000) return Math.floor(ms / 60000) + 'm ago';
  if (ms < 86400000) return Math.floor(ms / 3600000) + 'h ago';
  return Math.floor(ms / 86400000) + 'd ago';
}

function fmtToolCall(name, inputValue) {
  try {
    const parsed = JSON.parse(inputValue);
    const args = parsed.input || parsed;
    const parts = [];
    for (const [k, v] of Object.entries(args)) {
      let vs;
      if (v === null) vs = 'null';
      else if (typeof v === 'string') {
        vs = '"' + (v.length > 60 ? v.slice(0, 57) + '…' : v) + '"';
      } else vs = JSON.stringify(v);
      parts.push(k + '=' + vs);
    }
    const argsStr = parts.join(', ');
    const full = name + '(' + argsStr + ')';
    if (full.length > 120) return {name, args: argsStr.slice(0, 120 - name.length - 2) + '…'};
    return {name, args: argsStr};
  } catch (e) {
    return {name, args: null};
  }
}

function statusClass(code) {
  if (code === 1) return 'ok';
  if (code === 2) return 'error';
  return '';
}

function statusLabel(code) {
  if (code === 1) return 'Ok';
  if (code === 2) return 'Error';
  return 'Unset';
}

// ============================================================
// API Client
// ============================================================

const api = {
  async recentTraces(opts) {
    const p = new URLSearchParams({view: 'grouped'});
    if (opts.since) p.set('since', opts.since);
    if (opts.workflow) p.set('workflow', opts.workflow);
    if (opts.limit) p.set('limit', opts.limit);
    const qs = p.toString();
    const res = await fetch('/traces/recent' + (qs ? '?' + qs : ''));
    if (!res.ok) throw new Error(await res.text());
    return res.json();
  },

  async issues() {
    const res = await fetch('/traces/');
    if (!res.ok) throw new Error(await res.text());
    return res.json();
  },

  async spans(issue, opts) {
    const p = new URLSearchParams({view: 'grouped'});
    if (opts.traceId) p.set('trace_id', opts.traceId);
    if (opts.agentType) p.set('agent_type', opts.agentType);
    if (opts.name) p.set('name', opts.name);
    if (opts.last) p.set('last', opts.last);
    if (opts.since) p.set('since', opts.since);
    const qs = p.toString();
    const res = await fetch('/traces/' + encodeURIComponent(issue) + (qs ? '?' + qs : ''));
    if (!res.ok) throw new Error(await res.text());
    return res.json();
  },
};

// ============================================================
// OIDC PKCE Authentication
// ============================================================

const oidc = {
  config: null,
  _configPromise: null,

  async loadConfig() {
    if (this.config) return this.config;
    if (this._configPromise) return this._configPromise;
    this._configPromise = fetch('/oidc-config.json').then(async r => {
      if (!r.ok) return null;
      this.config = await r.json();
      return this.config;
    }).catch(() => null);
    return this._configPromise;
  },

  isEnabled() {
    return this.config && this.config.authority && this.config.client_id;
  },

  getAccessToken() {
    try {
      const raw = sessionStorage.getItem('oidc_access_token');
      const exp = sessionStorage.getItem('oidc_token_exp');
      if (!raw) return null;
      if (exp && Date.now() / 1000 > Number(exp) - 30) {
        this.clearTokens();
        return null;
      }
      return raw;
    } catch (e) { return null; }
  },

  getUserEmail() {
    try { return sessionStorage.getItem('oidc_user_email'); } catch (e) { return null; }
  },

  clearTokens() {
    try {
      sessionStorage.removeItem('oidc_access_token');
      sessionStorage.removeItem('oidc_id_token');
      sessionStorage.removeItem('oidc_token_exp');
      sessionStorage.removeItem('oidc_user_email');
      sessionStorage.removeItem('oidc_code_verifier');
    } catch (e) {}
  },

  async login() {
    const cfg = await this.loadConfig();
    if (!cfg) return;
    const verifier = _generateCodeVerifier();
    const challenge = await _sha256Base64Url(verifier);
    try { sessionStorage.setItem('oidc_code_verifier', verifier); } catch (e) {}

    const redirectUri = window.location.origin + '/';
    const params = new URLSearchParams({
      response_type: 'code',
      client_id: cfg.client_id,
      redirect_uri: redirectUri,
      scope: cfg.scope || 'openid id.username',
      code_challenge: challenge,
      code_challenge_method: 'S256',
      state: location.hash || '#/',
    });
    location.href = cfg.authority + '/protocol/openid-connect/auth?' + params.toString();
  },

  async handleCallback(code, returnHash) {
    const cfg = await this.loadConfig();
    if (!cfg) return;
    let verifier;
    try { verifier = sessionStorage.getItem('oidc_code_verifier'); } catch (e) {}
    if (!verifier) return;

    const redirectUri = window.location.origin + '/';
    const body = new URLSearchParams({
      grant_type: 'authorization_code',
      client_id: cfg.client_id,
      redirect_uri: redirectUri,
      code: code,
      code_verifier: verifier,
    });

    try {
      const res = await fetch(cfg.authority + '/protocol/openid-connect/token', {
        method: 'POST',
        headers: {'Content-Type': 'application/x-www-form-urlencoded'},
        body: body.toString(),
      });
      if (!res.ok) throw new Error('Token exchange failed');
      const data = await res.json();
      sessionStorage.setItem('oidc_access_token', data.access_token);
      if (data.id_token) {
        sessionStorage.setItem('oidc_id_token', data.id_token);
      }
      if (data.expires_in) {
        sessionStorage.setItem('oidc_token_exp', String(Date.now() / 1000 + data.expires_in));
      }
      if (data.id_token) {
        const claims = _parseJwtPayload(data.id_token);
        const displayName = (claims && (claims.preferred_username || claims.email)) || null;
        if (displayName) {
          sessionStorage.setItem('oidc_user_email', displayName);
        }
      }
      sessionStorage.removeItem('oidc_code_verifier');
    } catch (e) {
      console.error('OIDC token exchange error:', e);
    }
    // Navigate to the original hash (stored in state param)
    history.replaceState(null, '', location.pathname + (returnHash || '#/'));
  },

  logout() {
    const cfg = this.config;
    let idToken;
    try { idToken = sessionStorage.getItem('oidc_id_token'); } catch (e) {}
    this.clearTokens();
    renderHeader();
    if (cfg) {
      const redirectUri = window.location.origin + '/';
      const params = new URLSearchParams({post_logout_redirect_uri: redirectUri});
      if (idToken) params.set('id_token_hint', idToken);
      location.href = cfg.authority + '/protocol/openid-connect/logout?' + params.toString();
    }
  },
};

function _generateCodeVerifier() {
  const arr = new Uint8Array(32);
  crypto.getRandomValues(arr);
  return _base64UrlEncode(arr);
}

async function _sha256Base64Url(str) {
  const buf = new TextEncoder().encode(str);
  const hash = await crypto.subtle.digest('SHA-256', buf);
  return _base64UrlEncode(new Uint8Array(hash));
}

function _base64UrlEncode(bytes) {
  let binary = '';
  for (const b of bytes) binary += String.fromCharCode(b);
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function _parseJwtPayload(jwt) {
  try {
    const parts = jwt.split('.');
    if (parts.length < 2) return null;
    const payload = parts[1].replace(/-/g, '+').replace(/_/g, '/');
    return JSON.parse(atob(payload));
  } catch (e) { return null; }
}

// ============================================================
// State
// ============================================================

const state = {
  view: 'recent',
  recentTraces: [],
  currentTraceId: null,
  currentIssue: null,
  spans: [],
  spanIds: new Set(),
  pollTimeoutId: null,
  pollGen: 0,
  filterSince: 10800,
  filterWorkflow: '',
  issueFilterSince: 86400,
  previousHash: '#/',
};

// ============================================================
// Polling
// ============================================================

function stopPolling() {
  state.pollGen++;
  if (state.pollTimeoutId) {
    clearTimeout(state.pollTimeoutId);
    state.pollTimeoutId = null;
  }
}

function startPolling(fn, intervalMs) {
  stopPolling();
  const gen = state.pollGen;
  async function tick() {
    if (state.pollGen !== gen) return;
    try { await fn(); } catch (e) {}
    if (state.pollGen !== gen) return;
    state.pollTimeoutId = setTimeout(tick, intervalMs);
  }
  state.pollTimeoutId = setTimeout(tick, intervalMs);
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    stopPolling();
  } else if (state.view === 'trace' && state.currentIssue && state.currentTraceId) {
    if (!isTraceComplete(state.spans)) {
      startPolling(() => pollNewSpans(state.currentIssue, state.currentTraceId), 5000);
    }
  } else if (state.view === 'recent' || state.view === 'issues' || state.view === 'issue') {
    route();
  }
});

// ============================================================
// Router
// ============================================================

function route() {
  stopPolling();
  window.removeEventListener('scroll', onScroll);
  if (sidebarScrollHandler) { window.removeEventListener('scroll', sidebarScrollHandler); sidebarScrollHandler = null; }
  const hash = location.hash || '#/';
  const app = document.getElementById('app');
  app.innerHTML = '';

  document.querySelector('.jump-bottom')?.remove();
  jumpBtn = null;
  currentHighlightedSpan = null;

  const prevHash = state.previousHash;
  state.previousHash = hash;

  if (hash.startsWith('#/trace/')) {
    const parsed = parseTraceHash(hash);
    if (parsed) {
      state.view = 'trace';
      state.currentIssue = parsed.issue;
      state.currentTraceId = parsed.traceId;
      renderTraceDetail(app, parsed.issue, parsed.traceId, prevHash, parsed.spanId);
    } else {
      state.view = 'recent';
      state.currentIssue = null;
      state.currentTraceId = null;
      renderRecent(app, 'Invalid trace URL');
    }
  } else if (hash.startsWith('#/issues/')) {
    const issue = decodeURIComponent(hash.slice(9));
    state.view = 'issue';
    state.currentIssue = issue;
    renderIssueDetail(app, issue);
  } else if (hash === '#/issues') {
    state.view = 'issues';
    renderIssues(app);
  } else if (hash === '#/submit') {
    state.view = 'submit';
    renderSubmitForm(app);
  } else {
    state.view = 'recent';
    renderRecent(app);
  }

  updateNav();
}

function updateNav() {
  document.querySelectorAll('.header-nav a').forEach(a => {
    const href = a.getAttribute('href');
    if (state.view === 'recent' && href === '#/') a.classList.add('active');
    else if ((state.view === 'issues' || state.view === 'issue') && href === '#/issues') a.classList.add('active');
    else if (state.view === 'submit' && href === '#/submit') a.classList.add('active');
    else a.classList.remove('active');
  });
}

window.addEventListener('hashchange', route);

// ============================================================
// Header
// ============================================================

function renderHeader() {
  const header = document.getElementById('header');
  header.innerHTML = '';
  const logo = el('a', {className: 'header-logo', href: '#/'});
  logo.appendChild(el('img', {className: 'header-avatar', src: '/static/ymir-avatar.png'}));
  logo.appendChild(document.createTextNode('Ymir traces'));
  header.appendChild(logo);
  header.appendChild(el('nav', {className: 'header-nav'},
    el('a', {href: '#/'}, 'recent'),
    el('a', {href: '#/issues'}, 'issues'),
    el('a', {href: '#/submit'}, 'submit')));
  header.appendChild(el('div', {className: 'header-spacer'}));
  header.appendChild(el('span', {className: 'header-status', id: 'header-status'}));

  // Auth controls
  if (oidc.isEnabled()) {
    const email = oidc.getUserEmail();
    const token = oidc.getAccessToken();
    if (token && email) {
      header.appendChild(el('span', {className: 'header-user'}, email));
      header.appendChild(el('button', {className: 'header-btn', onClick: () => oidc.logout()}, '[logout]'));
    } else if (token) {
      header.appendChild(el('button', {className: 'header-btn', onClick: () => oidc.logout()}, '[logout]'));
    } else {
      header.appendChild(el('button', {className: 'header-btn', onClick: () => oidc.login()}, '[login]'));
    }
  }

  header.appendChild(el('button', {
    className: 'header-btn',
    onClick: toggleTheme,
    id: 'theme-btn',
  }, themeLabel()));
}

function themeLabel() {
  return document.documentElement.classList.contains('dark') ? '[light]' : '[dark]';
}

function toggleTheme() {
  document.documentElement.classList.toggle('dark');
  const isDark = document.documentElement.classList.contains('dark');
  try { localStorage.setItem('theme', isDark ? 'dark' : 'light'); } catch(e) {}
  const btn = document.getElementById('theme-btn');
  if (btn) btn.textContent = themeLabel();
}

function setStatus(text) {
  const el = document.getElementById('header-status');
  if (el) el.textContent = text;
}

// ============================================================
// Recent Traces View
// ============================================================

async function renderRecent(container, message) {
  if (message) container.appendChild(el('div', {className: 'error-banner'}, message));
  container.appendChild(el('div', {className: 'loading'}, 'loading traces...'));

  const filtersBar = el('div', {className: 'filters'});

  const sinceSelect = el('select', {className: 'filter-select', onChange: (e) => {
    state.filterSince = parseInt(e.target.value);
    refreshRecent(container);
  }});
  for (const [label, val] of [['1h', 3600], ['3h', 10800], ['12h', 43200], ['24h', 86400], ['3d', 259200], ['7d', 604800], ['30d', 2592000]]) {
    const opt = el('option', {value: val}, label);
    if (val === state.filterSince) opt.selected = true;
    sinceSelect.appendChild(opt);
  }

  const workflowInput = el('input', {
    className: 'filter-input',
    type: 'text',
    placeholder: 'workflow filter',
    value: state.filterWorkflow,
    onInput: (e) => {
      state.filterWorkflow = e.target.value;
    },
    onKeydown: (e) => {
      if (e.key === 'Enter') refreshRecent(container);
    },
  });

  filtersBar.appendChild(el('span', {className: 'filter-label'}, 'since:'));
  filtersBar.appendChild(sinceSelect);
  filtersBar.appendChild(el('span', {className: 'filter-label'}, 'workflow:'));
  filtersBar.appendChild(workflowInput);

  try {
    const data = await api.recentTraces({
      since: state.filterSince,
      workflow: state.filterWorkflow || undefined,
    });
    if (state.view !== 'recent') return;
    state.recentTraces = data.traces || [];
    container.innerHTML = '';
    if (message) container.appendChild(el('div', {className: 'error-banner'}, message));
    container.appendChild(filtersBar);
    renderTraceCards(container, state.recentTraces);
    setStatus(state.recentTraces.length + ' traces');
  } catch (e) {
    if (state.view !== 'recent') return;
    container.innerHTML = '';
    if (message) container.appendChild(el('div', {className: 'error-banner'}, message));
    container.appendChild(filtersBar);
    container.appendChild(el('div', {className: 'error-banner'}, 'Failed to load traces: ' + e.message));
  }

  startPolling(() => refreshRecent(container), 30000);
}

async function refreshRecent(container) {
  try {
    const data = await api.recentTraces({
      since: state.filterSince,
      workflow: state.filterWorkflow || undefined,
    });
    if (state.view !== 'recent') return;
    state.recentTraces = data.traces || [];
    const grid = container.querySelector('.trace-grid');
    const filters = container.querySelector('.filters');
    container.innerHTML = '';
    if (filters) container.appendChild(filters);
    renderTraceCards(container, state.recentTraces);
    setStatus(state.recentTraces.length + ' traces');
  } catch (e) {
    // silently skip failed polls
  }
}

function renderTraceCards(container, traces) {
  if (traces.length === 0) {
    container.appendChild(el('div', {className: 'empty-state'}, 'No traces found.'));
    return;
  }

  const grid = el('div', {className: 'trace-grid'});
  for (const t of traces) {
    const sc = statusClass(t.status_code);
    const card = el('div', {
      className: 'trace-card' + (sc ? ' status-' + sc : ''),
      onClick: () => {
        const issue = (t.issues && t.issues[0]) || '_';
        location.hash = '#/trace/' + encodeURIComponent(issue) + '/' + t.trace_id;
      },
    });

    card.appendChild(el('div', {className: 'trace-card-header'},
      el('span', {className: 'status-dot ' + sc}),
      el('span', {className: 'trace-card-workflow'},
        (t.workflow || 'unknown') + (t.workstream ? ' · ' + t.workstream : '')),
      el('span', {className: 'trace-card-time'}, fmtAgo(t.start_time)),
    ));

    if (t.issues && t.issues.length > 0) {
      const badges = el('div', {className: 'trace-card-issues'});
      for (const issue of t.issues) {
        badges.appendChild(el('a', {
          className: 'issue-badge',
          href: '#/issues/' + encodeURIComponent(issue),
          onClick: (e) => e.stopPropagation(),
        }, issue));
      }
      card.appendChild(badges);
    }

    const meta = el('div', {className: 'trace-card-meta'});
    meta.appendChild(el('span', {}, fmtDuration(t.start_time, t.end_time)));
    meta.appendChild(el('span', {}, t.num_spans + ' spans'));
    if (t.error_count > 0) {
      meta.appendChild(el('span', {className: 'error-count'}, t.error_count + ' errors'));
    }
    card.appendChild(meta);

    grid.appendChild(card);
  }
  container.appendChild(grid);
}

// ============================================================
// Trace Detail View
// ============================================================

// Shared by the initial render and every live-update poll so the header
// metadata (including the workstream) cannot drift between the two paths.
function renderTraceMeta(meta, spans) {
  meta.innerHTML = '';
  if (spans.length === 0) return;
  const first = spans[0];
  meta.appendChild(el('span', {}, 'started: ' + fmtTime(first.start_time)));
  meta.appendChild(el('span', {}, 'spans: ' + spans.length));
  const workstream = spans
    .map(s => getVal((s.attributes || {})['workstream.name']))
    .find(v => typeof v === 'string' && v);
  if (workstream) meta.appendChild(el('span', {}, 'workstream: ' + workstream));
  const errors = spans.filter(s => s.status_code === 2).length;
  if (errors > 0) meta.appendChild(el('span', {className: 'error-count'}, 'errors: ' + errors));
  const llmStats = aggregateLlmStats(spans);
  if (llmStats.calls > 0) {
    meta.appendChild(el('span', {}, 'LLM calls: ' + llmStats.calls));
    let tokenSummary = 'tokens: ' + fmtTokens(llmStats.promptTokens) + ' in';
    if (llmStats.cacheRead || llmStats.cacheWrite) {
      const parts = [];
      if (llmStats.cacheRead) parts.push(fmtTokens(llmStats.cacheRead) + ' cached');
      if (llmStats.cacheWrite) parts.push(fmtTokens(llmStats.cacheWrite) + ' new');
      tokenSummary += ' (' + parts.join(', ') + ')';
    }
    tokenSummary += ' / ' + fmtTokens(llmStats.completionTokens) + ' out';
    meta.appendChild(el('span', {}, tokenSummary));
    if (llmStats.models.size > 0) meta.appendChild(el('span', {}, 'model: ' + [...llmStats.models].join(', ')));
  }
}

async function renderTraceDetail(container, issue, traceId, prevHash, targetSpanId) {
  container.appendChild(el('div', {className: 'loading'}, 'loading spans...'));

  try {
    const data = await api.spans(issue, {traceId: traceId});
    if (state.view !== 'trace' || state.currentTraceId !== traceId || state.currentIssue !== issue) return;
    state.spans = data.spans || [];
    state.spanIds = new Set(state.spans.map(s => s.span_id));

    container.innerHTML = '';

    const tree = buildSpanTree(state.spans);
    const agents = collectAgents(tree, 0);

    const hasSidebar = agents.length > 0;
    const layout = el('div', {className: 'trace-layout'});
    if (!hasSidebar) layout.style.gridTemplateColumns = '1fr';
    if (hasSidebar) layout.appendChild(renderSidebar(agents));
    const main = el('div', {className: 'trace-main'});

    let backHref = '#/';
    let backLabel = '← recent traces';
    if (prevHash && prevHash.startsWith('#/issues/')) {
      backHref = prevHash;
      backLabel = '← ' + decodeURIComponent(prevHash.slice(9));
    }
    main.appendChild(el('a', {className: 'back-link', href: backHref}, backLabel));
    const header = el('div', {className: 'trace-detail-header'});
    header.appendChild(el('h1', {}, issue + ' / ' + traceId));
    const meta = el('div', {className: 'trace-detail-meta'});
    if (state.spans.length > 0) {
      const first = state.spans[0];
      meta.appendChild(el('span', {}, 'started: ' + fmtTime(first.start_time)));
      meta.appendChild(el('span', {}, 'spans: ' + state.spans.length));
      const errors = state.spans.filter(s => s.status_code === 2).length;
      if (errors > 0) meta.appendChild(el('span', {className: 'error-count'}, 'errors: ' + errors));
      const llmStats = aggregateLlmStats(state.spans);
      if (llmStats.calls > 0) {
        meta.appendChild(el('span', {}, 'LLM calls: ' + llmStats.calls));
        const tokenSummary = 'tokens: ' + fmtPromptTokens(llmStats, ' in')
          + ' / ' + fmtTokens(llmStats.completionTokens) + ' out';
        meta.appendChild(el('span', {}, tokenSummary));
        if (llmStats.models.size > 0) meta.appendChild(el('span', {}, 'model: ' + [...llmStats.models].join(', ')));
      }
    }
    header.appendChild(meta);
    main.appendChild(header);
    const spanList = el('div', {className: 'span-list', id: 'span-list'});
    renderSpanTree(spanList, tree, 0);
    main.appendChild(spanList);
    layout.appendChild(main);
    container.appendChild(layout);

    setupAutoScroll();

    if (targetSpanId) {
      const expectedTraceId = traceId;
      const expectedIssue = issue;
      requestAnimationFrame(() => {
        if (state.view !== 'trace' || state.currentTraceId !== expectedTraceId || state.currentIssue !== expectedIssue) return;
        const target = document.getElementById('span-' + targetSpanId);
        if (target) {
          autoScroll = false;
          target.scrollIntoView({behavior: 'smooth', block: 'center'});
          target.style.backgroundColor = 'var(--highlight-bg)';
          currentHighlightedSpan = target;
          setTimeout(() => {
            target.style.backgroundColor = '';
            if (currentHighlightedSpan === target) currentHighlightedSpan = null;
          }, 2000);
        }
      });
    }

    if (isTraceComplete(state.spans)) {
      setStatus('completed · ' + state.spans.length + ' spans');
    } else {
      startPolling(() => pollNewSpans(issue, traceId), 5000);
      setStatus('live');
    }
  } catch (e) {
    if (state.view !== 'trace' || state.currentTraceId !== traceId || state.currentIssue !== issue) return;
    container.innerHTML = '';
    container.appendChild(el('div', {className: 'error-banner'}, 'Failed to load spans: ' + e.message));
  }
}

async function pollNewSpans(issue, traceId) {
  try {
    const data = await api.spans(issue, {traceId: traceId});
    if (state.view !== 'trace' || state.currentTraceId !== traceId || state.currentIssue !== issue) return;
    const allSpans = data.spans || [];
    let changed = false;

    const existingById = new Map();
    for (const s of state.spans) existingById.set(s.span_id, s);

    for (const s of allSpans) {
      const existing = existingById.get(s.span_id);
      if (!existing) {
        state.spans.push(s);
        state.spanIds.add(s.span_id);
        changed = true;
      } else if (existing.end_time !== s.end_time || existing.status_code !== s.status_code ||
                 existing.parent_span_id !== s.parent_span_id) {
        Object.assign(existing, s);
        changed = true;
      }
    }
    if (!changed) return;
    state.spans.sort((a, b) => (a.start_time || 0) - (b.start_time || 0));

    // Re-render full tree so placeholders and hierarchy stay correct
    const spanList = document.getElementById('span-list');
    if (!spanList) return;
    const scrollY = window.scrollY;
    spanList.innerHTML = '';
    const tree = buildSpanTree(state.spans);
    renderSpanTree(spanList, tree, 0);
    window.scrollTo({top: scrollY});

    const agents = collectAgents(tree, 0);
    const oldSidebar = document.getElementById('trace-sidebar');
    if (agents.length > 0 && oldSidebar) {
      oldSidebar.replaceWith(renderSidebar(agents));
    } else if (agents.length > 0 && !oldSidebar) {
      const layout = spanList.closest('.trace-layout');
      if (layout) layout.insertBefore(renderSidebar(agents), layout.firstChild);
    }

    const meta = document.querySelector('.trace-detail-meta');
    if (meta) {
      meta.innerHTML = '';
      const first = state.spans[0];
      if (first) meta.appendChild(el('span', {}, 'started: ' + fmtTime(first.start_time)));
      meta.appendChild(el('span', {}, 'spans: ' + state.spans.length));
      const errors = state.spans.filter(s => s.status_code === 2).length;
      if (errors > 0) meta.appendChild(el('span', {className: 'error-count'}, 'errors: ' + errors));
      const llmStats = aggregateLlmStats(state.spans);
      if (llmStats.calls > 0) {
        meta.appendChild(el('span', {}, 'LLM calls: ' + llmStats.calls));
        const tokenSummary = 'tokens: ' + fmtPromptTokens(llmStats, ' in')
          + ' / ' + fmtTokens(llmStats.completionTokens) + ' out';
        meta.appendChild(el('span', {}, tokenSummary));
        if (llmStats.models.size > 0) meta.appendChild(el('span', {}, 'model: ' + [...llmStats.models].join(', ')));
      }
    }

    maybeAutoScroll();
    if (isTraceComplete(state.spans)) {
      stopPolling();
      setStatus('completed · ' + state.spans.length + ' spans');
    } else {
      setStatus('live · ' + state.spans.length + ' spans');
    }
  } catch (e) {
    // silently skip failed polls
  }
}

// ============================================================
// Span Tree
// ============================================================

function buildSpanTree(spans) {
  const byId = new Map();
  const roots = [];
  for (const span of spans) {
    const node = {...span, children: []};
    const attrs = span.attributes || {};
    if (getVal(attrs['gen_ai.operation.name']) === 'invoke_agent') {
      node.name = getVal(attrs['gen_ai.agent.name']) || span.name;
      // Pydantic AI leaves the status unset after a successful invocation.
      if (span.status_code === 0 && span.end_time && getVal(attrs['final_result']) != null) {
        node.status_code = 1;
      }
    }
    byId.set(span.span_id, node);
  }
  // Synthesize placeholders for missing parents
  const missingParents = new Map();
  for (const span of spans) {
    const pid = span.parent_span_id;
    if (pid && !byId.has(pid)) {
      if (!missingParents.has(pid)) missingParents.set(pid, []);
      missingParents.get(pid).push(span);
    }
  }
  const placeholders = [];
  for (const [pid, children] of missingParents) {
    const earliest = Math.min(...children.map(c => c.start_time));
    const name = children.map(c => getVal((c.attributes || {})['agent.name'])).find(Boolean) || null;
    const placeholder = {
      trace_id: children[0].trace_id, span_id: pid, parent_span_id: '',
      name, start_time: earliest, end_time: null, status_code: 0,
      jira_issue: null, agent_type: null, attributes: {}, _placeholder: true,
    };
    placeholders.push(placeholder);
    byId.set(pid, {...placeholder, children: []});
  }
  // Nest placeholders in the same trace: earliest is the root
  const byTrace = new Map();
  for (const p of placeholders) {
    if (!byTrace.has(p.trace_id)) byTrace.set(p.trace_id, []);
    byTrace.get(p.trace_id).push(p);
  }
  for (const group of byTrace.values()) {
    if (group.length > 1) {
      group.sort((a, b) => a.start_time - b.start_time);
      const rootPid = group[0].span_id;
      for (let i = 1; i < group.length; i++) {
        group[i].parent_span_id = rootPid;
        byId.get(group[i].span_id).parent_span_id = rootPid;
      }
    }
  }
  // Name placeholders: root always from workflow.name, non-root from agent.name only
  for (const p of placeholders) {
    const node = byId.get(p.span_id);
    const isRoot = !p.parent_span_id;
    if (isRoot) {
      const wfAttr = (missingParents.get(p.span_id) || [])
        .map(c => getVal((c.attributes || {})['workflow.name'])).find(Boolean);
      if (typeof wfAttr === 'string') {
        node.name = wfAttr.endsWith('Workflow') ? wfAttr : wfAttr[0].toUpperCase() + wfAttr.slice(1) + 'Workflow';
      } else if (!node.name) {
        node.name = '(in progress)';
      }
    } else if (!node.name) {
      node.name = '(agent)';
    }
  }
  for (const p of placeholders) {
    const node = byId.get(p.span_id);
    const parent = byId.get(node.parent_span_id);
    if (parent) {
      parent.children.push(node);
    } else {
      roots.push(node);
    }
  }
  // Build tree for real spans
  for (const span of spans) {
    const node = byId.get(span.span_id);
    const parent = byId.get(span.parent_span_id);
    if (parent) {
      parent.children.push(node);
    } else {
      roots.push(node);
    }
  }
  // Sort children by start_time
  for (const node of byId.values()) {
    node.children.sort((a, b) => a.start_time - b.start_time);
  }
  roots.sort((a, b) => a.start_time - b.start_time);
  return roots;
}

function isEmptyLlm(node) {
  const attrs = node.attributes || {};
  if (getSpanKind(attrs, node.name) !== 'LLM') return false;
  if (getVal(attrs['gen_ai.operation.name']) === 'chat') return false;
  if (getVal(attrs['llm.output_messages.0.message.contents.0.message_content.type'])) return false;
  if (getVal(attrs['llm.output_messages.0.message.tool_calls.0.tool_call.function.name'])) return false;
  return true;
}

function renderSpanTree(container, nodes, depth, parent) {
  const parentAttrs = parent?.attributes || {};
  const parentKind = getSpanKind(parentAttrs, parent?.name);
  const finalResult = parentKind === 'AGENT' && parent.end_time ? getVal(parentAttrs['final_result']) : null;
  const finalChat = finalResult != null && parent.status_code !== 2
    ? nodes.findLast(node => getVal(node.attributes?.['gen_ai.operation.name']) === 'chat') : null;
  for (const node of nodes) {
    if (parentKind === 'TOOL' && node.name === 'error') continue;
    if (isEmptyLlm(node)) continue;
    container.appendChild(renderSpanRow(node, depth, node === finalChat));
    renderSpanTree(container, node.children, depth + 1, node);
  }
  if (finalResult != null) {
    container.appendChild(renderFinalAnswer(finalResult, depth, parent.status_code));
  }
}

function renderFinalAnswer(result, depth, statusCode) {
  const status = statusClass(statusCode);
  return el('div', {className: 'span-row ' + (statusCode === 2 ? 'has-error' : 'kind-tool'),
    style: 'padding-left: ' + (10 + depth * 20) + 'px'},
    el('div', {className: 'span-row-header'},
      el('span', {className: 'span-name'}, 'final_answer'),
      el('span', {className: 'span-kind'}, 'RESULT'),
      status ? el('span', {className: 'span-status ' + status}, statusLabel(statusCode)) : null),
    el('div', {className: 'span-detail'}, renderFinalAnswerContent(result)));
}

function renderSpanRow(span, depth, isFinalChat) {
  const attrs = span.attributes || {};
  const kind = getSpanKind(attrs, span.name);
  let effectiveStatus = span.status_code;
  if (kind === 'TOOL' && span.name === 'run_shell_command') {
    try {
      const out = JSON.parse(getVal(attrs['output.value']) || '{}');
      if (out.exit_code !== 0) effectiveStatus = 2;
    } catch (e) {}
  }
  const sc = statusClass(effectiveStatus);

  let kindClass = '';
  if (kind === 'LLM') kindClass = 'kind-llm';
  else if (kind === 'TOOL') kindClass = 'kind-tool';
  else if (kind === 'AGENT' || kind === 'CHAIN') kindClass = 'kind-agent';
  if (effectiveStatus === 2) kindClass = 'has-error';

  const row = el('div', {
    className: 'span-row ' + kindClass,
    id: 'span-' + span.span_id,
    style: 'padding-left: ' + (10 + depth * 20) + 'px',
  });

  const header = el('div', {
    className: 'span-row-header',
    onClick: () => {
      // Clear previous highlight immediately
      if (currentHighlightedSpan) {
        currentHighlightedSpan.style.backgroundColor = '';
      }
      const hash = location.hash;
      const parsed = parseTraceHash(hash);
      if (parsed) {
        const newHash = '#/trace/' + encodeURIComponent(parsed.issue) + '/' + parsed.traceId + '/' + span.span_id;
        history.replaceState(null, '', newHash);
        row.style.backgroundColor = 'var(--highlight-bg)';
        currentHighlightedSpan = row;
        setTimeout(() => {
          row.style.backgroundColor = '';
          if (currentHighlightedSpan === row) currentHighlightedSpan = null;
        }, 2000);
      }
    },
    style: 'cursor: pointer',
  });
  if (kind === 'TOOL' && span.name === 'final_answer') {
    header.appendChild(el('span', {className: 'span-name'}, span.name));
  } else if (kind === 'TOOL' && span.name === 'run_shell_command') {
    const inputVal = getVal(attrs['input.value']);
    let cmd = span.name;
    try {
      const parsed = JSON.parse(inputVal);
      cmd = (parsed.input || parsed).command || cmd;
    } catch (e) {}
    const nameSpan = el('span', {className: 'span-name'}, '$ ');
    nameSpan.appendChild(el('span', {className: 'span-args'}, cmd));
    header.appendChild(nameSpan);
  } else if (kind === 'TOOL') {
    const inputVal = getVal(attrs['input.value']);
    const tc = fmtToolCall(span.name, inputVal);
    const nameSpan = el('span', {className: 'span-name'}, tc.name);
    if (tc.args !== null) {
      nameSpan.appendChild(el('span', {className: 'span-args'}, '(' + tc.args + ')'));
    }
    header.appendChild(nameSpan);
  } else {
    header.appendChild(el('span', {className: 'span-name'}, span.name));
  }
  if (kind) header.appendChild(el('span', {className: 'span-kind'}, kind));
  if (sc) header.appendChild(el('span', {className: 'span-status ' + sc}, statusLabel(effectiveStatus)));

  const isAgent = kind === 'AGENT' || kind === 'CHAIN' || span._placeholder;
  let usage = null;
  if (kind === 'LLM') usage = llmTokenCounts(attrs);
  else if (isAgent && span.children?.length) usage = aggregateLlmStats(span.children);
  if (usage && (usage.promptTokens || usage.completionTokens)) {
    const tokenText = fmtPromptTokens(usage) + ' → ' + fmtTokens(usage.completionTokens);
    header.appendChild(el('span', {className: 'span-tokens'}, tokenText));
  }

  header.appendChild(el('span', {className: 'span-duration'}, fmtDuration(span.start_time, span.end_time)));
  row.appendChild(header);

  const detail = extractDetail(attrs, span.name, effectiveStatus, isFinalChat);
  if (detail) {
    const detailDiv = el('div', {className: 'span-detail'});
    detailDiv.appendChild(detail);
    row.appendChild(detailDiv);
  }

  const attrHtml = renderAttrs(attrs);
  if (attrHtml) row.appendChild(attrHtml);

  return row;
}

// ============================================================
// Span Detail Extraction
// ============================================================

function parseErrorOutput(output) {
  const contextMarker = '\nContext: ';
  const contextOffset = output.lastIndexOf(contextMarker);
  const errorOutput = contextOffset === -1 ? output : output.slice(0, contextOffset);
  let message = errorOutput;
  let additionalContext = null;

  const jsonOffset = errorOutput.indexOf('{');
  if (jsonOffset !== -1) {
    try {
      const error = JSON.parse(errorOutput.slice(jsonOffset));
      if (typeof error.text === 'string') message = error.text;
    } catch (e) {}
  }
  if (contextOffset !== -1) {
    const contextLines = output.slice(contextOffset + contextMarker.length).split('\n');
    try {
      let context;
      let contextLineCount = 1;
      try {
        context = JSON.parse(contextLines[0]);
      } catch (e) {
        context = JSON.parse(contextLines.join('\n'));
        contextLineCount = contextLines.length;
      }
      if (context.additional_context && typeof context.additional_context === 'object'
          && !Array.isArray(context.additional_context)) {
        additionalContext = context.additional_context;
      }
      const suffix = contextLines.slice(contextLineCount).join('\n').trim();
      if (suffix) message += '\n' + suffix;
    } catch (e) {}
  }
  return {message, additionalContext};
}

function extractAdditionalContext(attrs) {
  const prefix = 'metadata.additional_context.';
  const context = {};
  for (const [key, value] of Object.entries(attrs)) {
    if (key.startsWith(prefix)) context[key.slice(prefix.length)] = getVal(value);
  }
  return Object.keys(context).length > 0 ? context : null;
}

function formatContextValue(value) {
  return typeof value === 'string' ? value : JSON.stringify(value, null, 2);
}

function renderErrorDetail(output, attrs) {
  const {message, additionalContext: outputContext} = parseErrorOutput(String(output));
  const additionalContext = extractAdditionalContext(attrs) || outputContext;
  const frag = document.createDocumentFragment();
  frag.appendChild(el('div', {className: 'detail-error', textContent: message.slice(0, 1000)}));

  if (additionalContext && Object.keys(additionalContext).length > 0) {
    const context = el('div', {className: 'additional-context'});
    context.appendChild(el('div', {className: 'additional-context-title'}, 'Additional context'));
    const values = el('dl', {className: 'additional-context-values'});
    for (const key of Object.keys(additionalContext).sort()) {
      values.appendChild(el('dt', {textContent: key}));
      values.appendChild(el('dd', {textContent: formatContextValue(additionalContext[key])}));
    }
    context.appendChild(values);
    frag.appendChild(context);
  }
  return frag;
}

function renderGenericErrorDetail(attrs, statusCode) {
  if (statusCode !== 2) return null;
  const output = getVal(attrs['output.value']);
  return output ? renderErrorDetail(output, attrs) : null;
}

function llmOutputParts(attrs) {
  const output = getVal(attrs['gen_ai.output.messages']);
  if (typeof output === 'string') {
    try {
      const messages = JSON.parse(output);
      if (Array.isArray(messages)) {
        return messages.flatMap(message => Array.isArray(message?.parts) ? message.parts : []);
      }
    } catch (e) {}
  }

  const parts = [];
  for (let i = 0; ; i++) {
    const prefix = 'llm.output_messages.0.message.contents.' + i + '.message_content.';
    const type = getVal(attrs[prefix + 'type']);
    if (type == null) break;
    parts.push({type, content: getVal(attrs[prefix + 'text'])});
  }
  for (let i = 0; ; i++) {
    const prefix = 'llm.output_messages.0.message.tool_calls.' + i + '.tool_call.function.';
    const name = getVal(attrs[prefix + 'name']);
    if (name == null) break;
    parts.push({type: 'tool_call', name, arguments: getVal(attrs[prefix + 'arguments'])});
  }
  return parts;
}

function renderFinalAnswerContent(value) {
  let content = String(value);
  try { content = JSON.stringify(JSON.parse(content), null, 2); } catch (e) {}
  return lazyDetails('content (' + content.length + ' chars)',
    () => el('pre', {className: 'detail-tool-io', textContent: content}), true);
}

function extractDetail(attrs, spanName, statusCode, isFinalChat) {
  const kind = getSpanKind(attrs, spanName);
  if (kind === 'LLM') {
    const frag = document.createDocumentFragment();
    const toolCalls = [];
    for (const part of llmOutputParts(attrs)) {
      if (!part) continue;
      const text = part.content;
      if (part.type === 'tool_call' && part.name) {
        const args = part.arguments ?? '';
        toolCalls.push({name: part.name, args: typeof args === 'string' ? args : JSON.stringify(args)});
      } else if (typeof text === 'string' && text) {
        if (part.type === 'thinking' || part.type === 'reasoning') {
          frag.appendChild(lazyDetails('reasoning (' + text.length + ' chars)',
            () => el('div', {className: 'detail-reasoning', textContent: text}), true));
        } else if (part.type === 'text') {
          const renderText = () => el('div', {className: 'detail-text', textContent: text});
          frag.appendChild(isFinalChat ? lazyDetails('raw response', renderText) : renderText());
        }
      }
    }
    if (toolCalls.length > 0) {
      const label = toolCalls.map(tc => tc.name).join(', ');
      frag.appendChild(lazyDetails('tool calls: ' + label, () => {
        const f = document.createDocumentFragment();
        for (const tc of toolCalls) {
          const truncated = tc.args.length > 500 ? tc.args.slice(0, 500) + '...' : tc.args;
          const toolDiv = el('div', {className: 'detail-tool-call'},
            el('div', {className: 'detail-tool-name', textContent: tc.name}));
          if (truncated) {
            toolDiv.appendChild(el('pre', {textContent: truncated}));
          }
          f.appendChild(toolDiv);
        }
        return f;
      }));
    }

    if (statusCode === 2) {
      const errorDetail = renderGenericErrorDetail(attrs, statusCode);
      if (errorDetail) frag.appendChild(errorDetail);
    }
    return frag.childNodes.length ? frag : null;
  }

  if (spanName === 'error') {
    const output = getVal(attrs['output.value']);
    if (output) {
      return renderErrorDetail(output, attrs);
    }
    return null;
  }

  if (kind === 'TOOL' && spanName === 'final_answer') {
    const inputVal = getVal(attrs['input.value']);
    if (inputVal == null) return renderGenericErrorDetail(attrs, statusCode);
    let response = inputVal;
    try {
      const parsed = JSON.parse(inputVal);
      const args = parsed.input || parsed;
      response = typeof args.response === 'string' ? args.response : JSON.stringify(args);
    } catch (e) {}
    const contentDetail = renderFinalAnswerContent(response);
    if (statusCode !== 2) return contentDetail;
    const frag = document.createDocumentFragment();
    frag.appendChild(contentDetail);
    const errorDetail = renderGenericErrorDetail(attrs, statusCode);
    if (errorDetail) frag.appendChild(errorDetail);
    return frag;
  }

  if (kind === 'TOOL' && spanName === 'run_shell_command') {
    const frag = document.createDocumentFragment();
    const outputVal = getVal(attrs['output.value']);
    if (outputVal == null) return null;
    let result;
    try { result = JSON.parse(outputVal); } catch (e) {
      frag.appendChild(el('pre', {className: 'detail-tool-io', textContent: outputVal}));
      return frag;
    }
    if (result.stdout) {
      frag.appendChild(lazyDetails('stdout (' + result.stdout.length + ' chars)',
        () => el('pre', {className: 'detail-tool-io', textContent: result.stdout}), true));
    }
    if (result.stderr) {
      frag.appendChild(lazyDetails('stderr (' + result.stderr.length + ' chars)',
        () => el('pre', {className: 'detail-error', textContent: result.stderr}), true));
    }
    if (result.exit_code !== 0) {
      frag.appendChild(el('div', {className: 'detail-error', textContent: 'exit code: ' + result.exit_code}));
    }
    return frag.childNodes.length ? frag : null;
  }

  if (kind === 'TOOL') {
    const frag = document.createDocumentFragment();
    let found = false;

    const inputVal = getVal(attrs['input.value']);
    if (inputVal != null) {
      let pretty;
      try {
        const parsed = JSON.parse(inputVal);
        pretty = JSON.stringify(parsed.input || parsed, null, 2);
      } catch (e) {
        pretty = String(inputVal);
      }
      frag.appendChild(lazyDetails('input (' + pretty.length + ' chars)',
        () => el('pre', {className: 'detail-tool-io', textContent: pretty})));
      found = true;
    }
    const outputVal = getVal(attrs['output.value']);
    if (outputVal != null) {
      const str = String(outputVal);
      const isError = str.startsWith('ToolError');
      const cls = isError ? 'detail-error' : 'detail-tool-io';
      let pretty = isError ? str.replace(/\n\s*Context: .*/g, '') : str;
      if (!isError) {
        try { pretty = JSON.stringify(JSON.parse(str), null, 2); } catch (e) {}
      }
      if (isError) {
        frag.appendChild(renderErrorDetail(str, attrs));
        found = true;
        return found ? frag : null;
      }
      frag.appendChild(lazyDetails((isError ? 'error' : 'output') + ' (' + pretty.length + ' chars)',
        () => el('pre', {className: cls, textContent: pretty}), true));
      found = true;
    }
    return found ? frag : null;
  }

  return renderGenericErrorDetail(attrs, statusCode);
}

function renderAttrs(attrs) {
  if (!attrs) return null;
  // Keep price data in the trace, but omit it from the attribute viewer.
  const keys = Object.keys(attrs)
    .filter(key => !/(?:^|[._-])(?:cost|price)(?:$|[._-])/i.test(key))
    .sort();
  if (keys.length === 0) return null;

  const lines = keys.map(k => {
    const v = getVal(attrs[k]);
    return '<span class="attr-key">' + escHtml(k) + '</span>: ' + escHtml(String(v));
  }).join('\n');

  return lazyDetails(keys.length + ' attributes',
    () => el('pre', {innerHTML: lines}));
}

// ============================================================
// Agent Sidebar
// ============================================================

function collectAgents(nodes, depth) {
  const agents = [];
  for (const node of nodes) {
    const attrs = node.attributes || {};
    const kind = getSpanKind(attrs) || '';
    const isAgent = kind === 'AGENT' || kind === 'CHAIN' || node._placeholder
      || node.name.endsWith('Workflow') || node.name.endsWith('Agent') || node.name.endsWith('Analyst');
    if (isAgent) {
      agents.push({
        span_id: node.span_id,
        name: node.name,
        depth: depth,
        status_code: node.status_code,
        end_time: node.end_time,
        children: node.children ? collectAgents(node.children, depth + 1) : [],
      });
    } else if (node.children && node.children.length > 0) {
      agents.push(...collectAgents(node.children, depth));
    }
  }
  return agents;
}

let sidebarScrollHandler = null;
let sidebarScrollLocked = false;
let sidebarScrollLockTimer = null;

function updateSidebarActive(nav, spanIds) {
  if (sidebarScrollLocked) return;
  const headerBottom = 50;
  let active = null;
  for (const id of spanIds) {
    const elem = document.getElementById('span-' + id);
    if (!elem) continue;
    if (elem.getBoundingClientRect().top <= headerBottom) active = id;
  }
  if (active == null && spanIds.length > 0) {
    active = spanIds[0];
  }
  nav.querySelectorAll('.sidebar-item').forEach(item => {
    item.classList.toggle('active', item.getAttribute('data-span-id') === active);
  });
}

function setSidebarActive(nav, spanId) {
  nav.querySelectorAll('.sidebar-item').forEach(item => {
    item.classList.toggle('active', item.getAttribute('data-span-id') === spanId);
  });
}

function renderSidebar(agents) {
  const nav = el('nav', {className: 'trace-sidebar', id: 'trace-sidebar'});

  function addItems(list, depth) {
    for (const agent of list) {
      const sc = statusClass(agent.status_code);
      const item = el('div', {
        className: 'sidebar-item',
        style: 'padding-left: ' + (8 + depth * 16) + 'px',
        'data-span-id': agent.span_id,
        onClick: () => {
          // Clear previous highlight immediately
          if (currentHighlightedSpan) {
            currentHighlightedSpan.style.backgroundColor = '';
          }
          const hash = location.hash;
          const parsed = parseTraceHash(hash);
          if (parsed) {
            const newHash = '#/trace/' + encodeURIComponent(parsed.issue) + '/' + parsed.traceId + '/' + agent.span_id;
            history.replaceState(null, '', newHash);
          }
          const target = document.getElementById('span-' + agent.span_id);
          if (target) {
            setSidebarActive(nav, agent.span_id);
            sidebarScrollLocked = true;
            if (sidebarScrollLockTimer) clearTimeout(sidebarScrollLockTimer);
            target.scrollIntoView({behavior: 'smooth', block: 'center'});
            target.style.backgroundColor = 'var(--highlight-bg)';
            currentHighlightedSpan = target;
            setTimeout(() => {
              target.style.backgroundColor = '';
              if (currentHighlightedSpan === target) currentHighlightedSpan = null;
            }, 2000);
          }
        },
      });
      item.appendChild(el('span', {className: 'status-dot ' + sc}));
      item.appendChild(el('span', {textContent: agent.name}));
      nav.appendChild(item);
      if (agent.children.length > 0) {
        addItems(agent.children, depth + 1);
      }
    }
  }

  addItems(agents, 0);

  const spanIds = [];
  function gatherIds(list) {
    for (const a of list) {
      spanIds.push(a.span_id);
      gatherIds(a.children);
    }
  }
  gatherIds(agents);

  if (sidebarScrollHandler) window.removeEventListener('scroll', sidebarScrollHandler);
  sidebarScrollHandler = () => {
    if (sidebarScrollLocked) {
      if (sidebarScrollLockTimer) clearTimeout(sidebarScrollLockTimer);
      sidebarScrollLockTimer = setTimeout(() => { sidebarScrollLocked = false; }, 150);
      return;
    }
    updateSidebarActive(nav, spanIds);
  };
  window.addEventListener('scroll', sidebarScrollHandler, {passive: true});
  requestAnimationFrame(() => updateSidebarActive(nav, spanIds));

  return nav;
}

// ============================================================
// Auto-scroll
// ============================================================

let autoScroll = true;
let jumpBtn = null;
let currentHighlightedSpan = null;

function setupAutoScroll() {
  autoScroll = true;
  window.addEventListener('scroll', onScroll);
}

function onScroll() {
  if (state.view !== 'trace') {
    window.removeEventListener('scroll', onScroll);
    return;
  }
  const nearBottom = (window.innerHeight + window.scrollY) >= (document.body.scrollHeight - 100);
  if (nearBottom) {
    autoScroll = true;
    if (jumpBtn) { jumpBtn.remove(); jumpBtn = null; }
  } else {
    autoScroll = false;
    if (!jumpBtn) {
      jumpBtn = el('button', {
        className: 'jump-bottom',
        onClick: () => {
          // Update URL to last rendered span
          const hash = location.hash;
          const parsed = parseTraceHash(hash);
          if (parsed) {
            const lastSpanRow = document.querySelector('.span-list .span-row:last-child');
            if (lastSpanRow && lastSpanRow.id && lastSpanRow.id.startsWith('span-')) {
              const lastSpanId = lastSpanRow.id.slice(5);
              const newHash = '#/trace/' + encodeURIComponent(parsed.issue) + '/' + parsed.traceId + '/' + lastSpanId;
              history.replaceState(null, '', newHash);
            }
          }
          autoScroll = true;
          window.scrollTo({top: document.body.scrollHeight, behavior: 'smooth'});
          if (jumpBtn) { jumpBtn.remove(); jumpBtn = null; }
        },
      }, '↓ jump to bottom');
      document.body.appendChild(jumpBtn);
    }
  }
}

function maybeAutoScroll() {
  if (autoScroll) {
    window.scrollTo({top: document.body.scrollHeight, behavior: 'smooth'});
  } else if (!jumpBtn) {
    jumpBtn = el('button', {
      className: 'jump-bottom',
      onClick: () => {
        autoScroll = true;
        window.scrollTo({top: document.body.scrollHeight, behavior: 'smooth'});
        if (jumpBtn) { jumpBtn.remove(); jumpBtn = null; }
      },
    }, '↓ jump to bottom');
    document.body.appendChild(jumpBtn);
  }
}

// ============================================================
// Issues View
// ============================================================

async function renderIssues(container) {
  container.appendChild(el('div', {className: 'loading'}, 'loading issues...'));

  try {
    const data = await api.issues();
    if (state.view !== 'issues') return;
    const issues = data.issues || [];
    container.innerHTML = '';
    container.appendChild(el('div', {className: 'view-title'}, 'Issues (' + issues.length + ')'));

    if (issues.length === 0) {
      container.appendChild(el('div', {className: 'empty-state'}, 'No issues found.'));
      return;
    }

    const list = el('div', {className: 'issue-list'});
    for (const issue of issues) {
      list.appendChild(el('a', {
        className: 'issue-row',
        href: '#/issues/' + encodeURIComponent(issue),
      }, issue));
    }
    container.appendChild(list);
    setStatus(issues.length + ' issues');
  } catch (e) {
    if (state.view !== 'issues') return;
    container.innerHTML = '';
    container.appendChild(el('div', {className: 'error-banner'}, 'Failed to load issues: ' + e.message));
  }

  startPolling(() => refreshIssues(container), 30000);
}

async function refreshIssues(container) {
  try {
    const data = await api.issues();
    if (state.view !== 'issues') return;
    const issues = data.issues || [];
    container.innerHTML = '';
    container.appendChild(el('div', {className: 'view-title'}, 'Issues (' + issues.length + ')'));
    if (issues.length === 0) {
      container.appendChild(el('div', {className: 'empty-state'}, 'No issues found.'));
    } else {
      const list = el('div', {className: 'issue-list'});
      for (const issue of issues) {
        list.appendChild(el('a', {
          className: 'issue-row',
          href: '#/issues/' + encodeURIComponent(issue),
        }, issue));
      }
      container.appendChild(list);
    }
    setStatus(issues.length + ' issues');
  } catch (e) {}
}

// ============================================================
// Issue Detail View
// ============================================================

function sinceNanos(seconds) {
  return (Date.now() - seconds * 1000) * 1e6;
}

async function renderIssueDetail(container, issue) {
  container.appendChild(el('div', {className: 'loading'}, 'loading traces for ' + issue + '...'));

  const filtersBar = el('div', {className: 'filters'});
  const sinceSelect = el('select', {className: 'filter-select', onChange: (e) => {
    state.issueFilterSince = parseInt(e.target.value);
    refreshIssueDetail(container, issue);
  }});
  for (const [label, val] of [['1h', 3600], ['3h', 10800], ['12h', 43200], ['24h', 86400], ['3d', 259200], ['7d', 604800], ['30d', 2592000], ['all', 0]]) {
    const opt = el('option', {value: val}, label);
    if (val === state.issueFilterSince) opt.selected = true;
    sinceSelect.appendChild(opt);
  }
  filtersBar.appendChild(el('span', {className: 'filter-label'}, 'since:'));
  filtersBar.appendChild(sinceSelect);

  try {
    const opts = {};
    if (state.issueFilterSince > 0) opts.since = sinceNanos(state.issueFilterSince);
    const data = await api.spans(issue, opts);
    if (state.view !== 'issue' || state.currentIssue !== issue) return;
    const spans = data.spans || [];
    container.innerHTML = '';
    container.appendChild(el('a', {className: 'back-link', href: '#/issues'}, '← issues'));
    container.appendChild(filtersBar);
    container.appendChild(el('div', {className: 'view-title'}, issue));

    if (spans.length === 0) {
      container.appendChild(el('div', {className: 'empty-state'}, 'No traces found.'));
      return;
    }

    renderIssueTraces(container, issue, spans);
  } catch (e) {
    if (state.view !== 'issue' || state.currentIssue !== issue) return;
    container.innerHTML = '';
    container.appendChild(el('a', {className: 'back-link', href: '#/issues'}, '← issues'));
    container.appendChild(filtersBar);
    container.appendChild(el('div', {className: 'error-banner'}, 'Failed to load: ' + e.message));
  }

  startPolling(() => refreshIssueDetail(container, issue), 30000);
}

function traceWorkflowName(spans) {
  const root = spans.find(s => !s.parent_span_id || s.parent_span_id === '');
  if (root) return root.name;
  for (const s of spans) {
    const wf = getVal((s.attributes || {})['workflow.name']);
    if (typeof wf === 'string') return wf.endsWith('Workflow') ? wf : wf[0].toUpperCase() + wf.slice(1) + 'Workflow';
  }
  return spans[0]?.name || 'trace';
}

function renderIssueTraces(container, issue, spans) {
  const byTrace = new Map();
  for (const s of spans) {
    if (!byTrace.has(s.trace_id)) byTrace.set(s.trace_id, []);
    byTrace.get(s.trace_id).push(s);
  }

  const traceIds = [...byTrace.keys()];
  traceIds.sort((a, b) => {
    const aStart = byTrace.get(a)[0].start_time || 0;
    const bStart = byTrace.get(b)[0].start_time || 0;
    return bStart - aStart;
  });

  for (const tid of traceIds) {
    const traceSpans = byTrace.get(tid);
    const label = traceWorkflowName(traceSpans);
    const first = traceSpans[0];
    const errors = traceSpans.filter(s => s.status_code === 2).length;
    const sc = errors > 0 ? 'error' : statusClass(first.status_code);

    const group = el('div', {className: 'trace-group'});
    const header = el('div', {className: 'trace-group-header', onClick: () => {
      location.hash = '#/trace/' + encodeURIComponent(issue) + '/' + tid;
    }});
    header.appendChild(el('span', {className: 'status-dot ' + sc}));
    header.appendChild(el('span', {}, label + ' — ' + tid.slice(0, 16) + '…'));
    header.appendChild(el('span', {className: 'trace-card-time'}, fmtAgo(first.start_time)));
    header.appendChild(el('span', {}, traceSpans.length + ' spans'));
    if (errors > 0) header.appendChild(el('span', {className: 'error-count'}, errors + ' errors'));
    group.appendChild(header);
    container.appendChild(group);
  }

  setStatus(traceIds.length + ' traces, ' + spans.length + ' spans');
}

async function refreshIssueDetail(container, issue) {
  try {
    const opts = {};
    if (state.issueFilterSince > 0) opts.since = sinceNanos(state.issueFilterSince);
    const data = await api.spans(issue, opts);
    if (state.view !== 'issue' || state.currentIssue !== issue) return;
    const spans = data.spans || [];
    const filters = container.querySelector('.filters');
    const backLink = container.querySelector('.back-link');
    container.innerHTML = '';
    if (backLink) container.appendChild(backLink);
    if (filters) container.appendChild(filters);
    container.appendChild(el('div', {className: 'view-title'}, issue));

    if (spans.length === 0) {
      container.appendChild(el('div', {className: 'empty-state'}, 'No traces found.'));
      setStatus('0 traces');
      return;
    }

    renderIssueTraces(container, issue, spans);
  } catch (e) {}
}

// ============================================================
// Submit Consolidation Form
// ============================================================

function renderSubmitForm(container) {
  container.appendChild(el('div', {className: 'view-title'}, 'Submit consolidation job'));

  if (!oidc.isEnabled()) {
    container.appendChild(el('div', {className: 'error-banner'}, 'OIDC is not configured. Authentication is required to submit jobs.'));
    return;
  }

  const token = oidc.getAccessToken();
  if (!token) {
    const msg = el('div', {className: 'submit-login-prompt'});
    msg.appendChild(el('p', {}, 'You need to log in to submit consolidation jobs.'));
    msg.appendChild(el('button', {className: 'submit-btn', onClick: () => oidc.login()}, 'Log in'));
    container.appendChild(msg);
    return;
  }

  const form = el('div', {className: 'submit-form'});

  const pkgLabel = el('label', {className: 'submit-label'}, 'Package');
  const pkgInput = el('input', {className: 'submit-input', type: 'text', placeholder: 'e.g. expat', id: 'submit-package'});
  form.appendChild(pkgLabel);
  form.appendChild(pkgInput);

  const branchLabel = el('label', {className: 'submit-label'}, 'Target branch');
  const branchInput = el('input', {className: 'submit-input', type: 'text', placeholder: 'e.g. rhel-9.8.0', id: 'submit-branch'});
  form.appendChild(branchLabel);
  form.appendChild(branchInput);

  const issuesLabel = el('label', {className: 'submit-label'}, 'Source issues (optional, exactly 2)');
  const issuesRow = el('div', {className: 'submit-issues-row'});
  const issue1 = el('input', {className: 'submit-input submit-input-half', type: 'text', placeholder: 'e.g. RHEL-12345', id: 'submit-issue1'});
  const issue2 = el('input', {className: 'submit-input submit-input-half', type: 'text', placeholder: 'e.g. RHEL-67890', id: 'submit-issue2'});
  issuesRow.appendChild(issue1);
  issuesRow.appendChild(issue2);
  form.appendChild(issuesLabel);
  form.appendChild(issuesRow);

  const stratLabel = el('label', {className: 'submit-label'}, 'Release strategy (optional)');
  const stratSelect = el('select', {className: 'submit-input', id: 'submit-strategy'});
  stratSelect.appendChild(el('option', {value: ''}, '— default —'));
  stratSelect.appendChild(el('option', {value: 'merged'}, 'merged'));
  stratSelect.appendChild(el('option', {value: 'per_commit'}, 'per_commit'));
  form.appendChild(stratLabel);
  form.appendChild(stratSelect);

  const resultDiv = el('div', {className: 'submit-result', id: 'submit-result'});

  const submitBtn = el('button', {
    className: 'submit-btn',
    id: 'submit-btn',
    onClick: () => doSubmitConsolidation(resultDiv),
  }, 'Submit');
  form.appendChild(submitBtn);
  form.appendChild(resultDiv);
  container.appendChild(form);
}

async function doSubmitConsolidation(resultDiv) {
  const pkg = document.getElementById('submit-package').value.trim();
  const branch = document.getElementById('submit-branch').value.trim();
  const issue1 = document.getElementById('submit-issue1').value.trim();
  const issue2 = document.getElementById('submit-issue2').value.trim();
  const strategy = document.getElementById('submit-strategy').value;

  resultDiv.innerHTML = '';
  resultDiv.className = 'submit-result';

  if (!pkg || !branch) {
    resultDiv.className = 'submit-result submit-error';
    resultDiv.textContent = 'Package and target branch are required.';
    return;
  }

  const payload = {package: pkg, target_branch: branch};
  if (issue1 && issue2) {
    payload.source_issues = [issue1, issue2];
  } else if (issue1 || issue2) {
    resultDiv.className = 'submit-result submit-error';
    resultDiv.textContent = 'Source issues must be exactly 2 (or leave both empty).';
    return;
  }
  if (strategy) payload.release_strategy = strategy;

  const token = oidc.getAccessToken();
  if (!token) {
    resultDiv.className = 'submit-result submit-error';
    resultDiv.textContent = 'Session expired. Please log in again.';
    return;
  }

  const btn = document.getElementById('submit-btn');
  btn.disabled = true;
  btn.textContent = 'Submitting...';

  try {
    const apiUrl = oidc.config.api_url.replace(/\/+$/, '');
    const res = await fetch(apiUrl + '/api/consolidation', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + token,
      },
      body: JSON.stringify(payload),
    });
    const data = await res.json();

    if (res.status === 201) {
      resultDiv.className = 'submit-result submit-success';
      resultDiv.textContent = 'Job submitted successfully.';
    } else if (res.status === 200 && data.reason === 'already_queued') {
      resultDiv.className = 'submit-result submit-warning';
      resultDiv.textContent = 'Job already queued for this package/branch.';
    } else if (res.status === 409) {
      resultDiv.className = 'submit-result submit-warning';
      resultDiv.textContent = 'Conflict: a pending or active job already exists.';
    } else if (res.status === 400) {
      resultDiv.className = 'submit-result submit-error';
      resultDiv.textContent = 'Validation error: ' + (data.error || JSON.stringify(data.details));
    } else if (res.status === 401) {
      resultDiv.className = 'submit-result submit-error';
      resultDiv.textContent = 'Unauthorized — your session may have expired. Please log in again.';
    } else {
      resultDiv.className = 'submit-result submit-error';
      resultDiv.textContent = 'Error ' + res.status + ': ' + (data.error || res.statusText);
    }
  } catch (e) {
    resultDiv.className = 'submit-result submit-error';
    resultDiv.textContent = 'Network error: ' + e.message;
  } finally {
    btn.disabled = false;
    btn.textContent = 'Submit';
  }
}

// ============================================================
// Keyboard shortcuts
// ============================================================

document.addEventListener('keydown', (e) => {
  if (e.target.tagName === 'INPUT' || e.target.tagName === 'SELECT' || e.target.tagName === 'TEXTAREA') return;
  if (e.key === 'Escape') {
    if (state.view === 'trace') location.hash = '#/';
    else if (state.view === 'issue') location.hash = '#/issues';
  }
  if (e.key === 'r' && !e.ctrlKey && !e.metaKey) {
    route();
  }
});

// ============================================================
// Init
// ============================================================

(async function init() {
  await oidc.loadConfig();

  // Handle OIDC callback: ?code=...&state=...
  const params = new URLSearchParams(location.search);
  if (params.has('code')) {
    const code = params.get('code');
    const returnHash = params.get('state') || '#/';
    await oidc.handleCallback(code, returnHash);
  }

  renderHeader();
  route();
})();
