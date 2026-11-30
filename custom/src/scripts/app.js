/* 文枢前端运行时。
 *
 * 站点是静态构建产物；换页由 Astro ClientRouter 接管（替换 <body> 内容，但不整页
 * 加载：不白屏、不重新解析 CSS/JS、已加载的 Pagefind 模块保留）。
 * 本文件是普通 <script> 的打包入口，跨页按 src 去重，
 * 因此只会执行一次：
 *   - 顶层只放「一次性」的事：document 级事件委托、系统主题监听；
 *   - 依赖当前 DOM 的初始化全部放进 initPage()，由 astro:page-load 调用
 *     （after-swap 先复位标记，保证每页恰好初始化一次）。
 * 状态（status）不再是构建输入：页面加载后用 /api/status-map 覆盖构建期快照，
 * 所以状态翻转不触发全站重建，也不整页刷新。
 */

const html = document.documentElement;
const UNASSIGNED = '未分领域';
const SB_KEY = 'ws-sidebar-scroll';
const PROJ_KEY = 'ws-side-projects';

const STATUS_TEXT = {
  pending: '待处理', executed: '已执行', implemented: '已实现',
  draft: '草稿', final: '定稿', accepted: '已采纳', archived: '已归档',
};
const THEME_LABELS = {
  auto: '跟随系统（点击切换为浅色）',
  light: '浅色（点击切换为深色）',
  dark: '深色（点击切换为跟随系统）',
};
const THEME_ICONS = { auto: '◐', light: '☀', dark: '☾' };
const systemThemeQuery = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;

/* ---------------- 主题 ---------------- */

function readThemeMode() {
  try {
    const saved = localStorage.getItem('ws-theme');
    if (saved === 'light' || saved === 'dark') return saved;
  } catch (_) {}
  return 'auto';
}

function applyTheme() {
  const mode = readThemeMode();
  html.dataset.theme = mode === 'auto'
    ? (systemThemeQuery && systemThemeQuery.matches ? 'dark' : 'light')
    : mode;
  html.dataset.themeMode = mode;
  return mode;
}

function syncThemeButton() {
  const btn = document.getElementById('theme-toggle');
  if (!btn) return;
  const mode = html.dataset.themeMode || 'auto';
  const label = '主题：' + (THEME_LABELS[mode] || THEME_LABELS.auto);
  btn.textContent = THEME_ICONS[mode] || THEME_ICONS.auto;
  btn.title = label;
  btn.setAttribute('aria-label', label);
}

if (systemThemeQuery) {
  const onSystemThemeChange = () => {
    if ((html.dataset.themeMode || 'auto') === 'auto') applyTheme();
  };
  if (systemThemeQuery.addEventListener) systemThemeQuery.addEventListener('change', onSystemThemeChange);
  else if (systemThemeQuery.addListener) systemThemeQuery.addListener(onSystemThemeChange);
}

function initThemeButton() {
  const btn = document.getElementById('theme-toggle');
  if (!btn || btn.dataset.wsBound) return;
  btn.dataset.wsBound = '1';
  btn.addEventListener('click', () => {
    const cur = readThemeMode();
    const next = cur === 'auto' ? 'light' : cur === 'light' ? 'dark' : 'auto';
    try { localStorage.setItem('ws-theme', next); } catch (_) {}
    applyTheme();
    syncThemeButton();
  });
}

/* ---------------- 剪贴板 ---------------- */

function copyText(text, done) {
  const fallback = () => {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-1000px';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); done(); } catch (_) {}
    ta.remove();
  };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done).catch(fallback);
  } else {
    fallback();
  }
}

/* ---------------- 状态：运行时同步 ----------------
 * 构建期写进 HTML 的状态只是快照；这里用 /api/status-map 覆盖。
 * 覆盖范围：文档状态徽章、顶栏待办数、侧栏项目/领域徽章、首页统计。
 */

async function fetchStatusMap() {
  try {
    const res = await fetch('/api/status-map', { headers: { Accept: 'application/json' } });
    if (!res.ok) return null;
    const data = await res.json();
    return data && data.docs ? data.docs : null;
  } catch (_) {
    return null;
  }
}

function paintBadge(el, status) {
  if (!status) return;
  el.className = 'badge ' + status;
  el.textContent = STATUS_TEXT[status] || status;
}

/** 只改单篇文档的徽章（状态翻转后立刻生效，不等整表刷新） */
function setDocStatus(id, status) {
  if (!id || !status) return;
  document.querySelectorAll('[data-status-badge]').forEach((el) => {
    if (el.getAttribute('data-doc-id') === id) paintBadge(el, status);
  });
}

function applyStatusMap(docs) {
  if (!docs) return;

  document.querySelectorAll('[data-status-badge]').forEach((el) => {
    const id = el.getAttribute('data-doc-id');
    const info = id ? docs[id] : null;
    if (info) paintBadge(el, info.status);
  });

  let total = 0;
  const byProject = new Map();
  const byDomain = new Map();
  const byType = { sql: 0, api: 0 };
  for (const id of Object.keys(docs)) {
    const info = docs[id];
    if (!info || info.status !== 'pending') continue;
    total++;
    const p = info.project || '';
    byProject.set(p, (byProject.get(p) || 0) + 1);
    const d = (info.domain || '').trim() || UNASSIGNED;
    const key = p + '\u0000' + d;
    byDomain.set(key, (byDomain.get(key) || 0) + 1);
    const t = info.type || '';
    if (t === 'sql') byType.sql++;
    else if (t === 'api' || t === 'openapi') byType.api++;
  }

  const chip = document.querySelector('[data-pending-chip]');
  if (chip) {
    const label = '待办 ' + total + ' 项';
    chip.title = label;
    chip.setAttribute('aria-label', label);
  }
  const badge = document.querySelector('[data-pending-badge]');
  if (badge) {
    badge.textContent = String(total);
    badge.hidden = total === 0;
  }
  document.querySelectorAll('[data-nav-pending]').forEach((el) => {
    el.textContent = String(total);
  });
  document.querySelectorAll('[data-proj-pending]').forEach((el) => {
    const n = byProject.get(el.getAttribute('data-name') || '') || 0;
    el.textContent = String(n);
    el.hidden = n === 0;
  });
  document.querySelectorAll('[data-proj-stat]').forEach((el) => {
    const key = (el.getAttribute('data-project') || '') + '\u0000' + (el.getAttribute('data-domain') || '');
    const n = byDomain.get(key) || 0;
    const dot = el.querySelector('.dot');
    const count = el.querySelector('.count');
    if (dot) dot.hidden = n === 0;
    if (count) count.hidden = n > 0;
  });
  document.querySelectorAll('[data-stat-pending]').forEach((el) => {
    const kind = el.getAttribute('data-stat-pending');
    const n = kind === 'all' ? total : (kind === 'sql' ? byType.sql : byType.api);
    el.textContent = String(n);
  });
}

async function refreshStatus() {
  const docs = await fetchStatusMap();
  if (docs) applyStatusMap(docs);
  return docs;
}

window.__wsStatus = { apply: applyStatusMap, refresh: refreshStatus, setDoc: setDocStatus, text: STATUS_TEXT };

/* ---------------- 侧栏 ---------------- */

let pagehideBound = false;

function initSidebar() {
  const sidebar = document.querySelector('.sidebar');
  if (!sidebar || sidebar.dataset.wsBound) return;
  sidebar.dataset.wsBound = '1';

  let openProjects = new Set();
  try { openProjects = new Set(JSON.parse(sessionStorage.getItem(PROJ_KEY) || '[]')); } catch (_) {}

  sidebar.querySelectorAll('.side-project').forEach((group) => {
    const name = group.dataset.name;
    const btn = group.querySelector('.side-project-name');
    if (!btn) return;
    if (openProjects.has(name)) group.classList.add('open');
    const syncAria = () => btn.setAttribute('aria-expanded', group.classList.contains('open') ? 'true' : 'false');
    syncAria();
    btn.addEventListener('click', () => {
      const open = group.classList.toggle('open');
      if (open) openProjects.add(name); else openProjects.delete(name);
      try { sessionStorage.setItem(PROJ_KEY, JSON.stringify([...openProjects])); } catch (_) {}
      syncAria();
    });
  });

  try {
    const y = sessionStorage.getItem(SB_KEY);
    if (y !== null) sidebar.scrollTop = Number(y) || 0;
  } catch (_) {}

  let sbRaf = 0;
  sidebar.addEventListener('scroll', () => {
    if (sbRaf) return;
    sbRaf = requestAnimationFrame(() => {
      sbRaf = 0;
      try { sessionStorage.setItem(SB_KEY, String(sidebar.scrollTop)); } catch (_) {}
    });
  }, { passive: true });

  if (!pagehideBound) {
    pagehideBound = true;
    window.addEventListener('pagehide', () => {
      const sb = document.querySelector('.sidebar');
      if (sb) { try { sessionStorage.setItem(SB_KEY, String(sb.scrollTop)); } catch (_) {} }
    });
  }

  const active = sidebar.querySelector('.side-topic.active');
  if (active && sidebar.clientHeight) {
    const sRect = sidebar.getBoundingClientRect();
    const aRect = active.getBoundingClientRect();
    const relTop = aRect.top - sRect.top;
    if (relTop < 0 || relTop + aRect.height > sidebar.clientHeight) {
      sidebar.scrollTop += relTop - (sidebar.clientHeight - aRect.height) / 2;
    }
  }
}

/* ---------------- 搜索 ---------------- */

let pf = null;
let flatIndex = null;

function debounce(fn, ms) {
  let t;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}

async function ensurePagefind() {
  if (pf) return pf;
  try {
    const url = '/pagefind/pagefind.js';
    pf = await import(/* @vite-ignore */ url);
    return pf;
  } catch (_) {
    pf = null;
    return null;
  }
}

async function ensureIndex() {
  if (!flatIndex) flatIndex = await (await fetch('/search-index.json')).json();
  return flatIndex;
}

function hlSnippet(snippet, term) {
  const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const text = esc(snippet || '');
  const safe = String(term ?? '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return safe ? text.replace(new RegExp(safe, 'gi'), (m) => '<mark class="search-hit">' + m + '</mark>') : text;
}

function initSearch() {
  const input = document.getElementById('q');
  const box = document.getElementById('results');
  if (!input || !box || input.dataset.wsBound) return;
  input.dataset.wsBound = '1';

  const renderHits = (hits) => {
    const query = input.value.trim();
    const withQ = (u) => u + (u.includes('?') ? '&' : '?') + 'q=' + encodeURIComponent(query);
    box.innerHTML = hits.length
      ? hits.map((h) => '<a href="' + withQ(h.url) + '"><b>' + h.title + '</b><span>' + h.meta + '</span>'
        + (h.excerpt ? '<div class="excerpt">' + h.excerpt + '</div>' : '') + '</a>').join('')
      : '<div class="empty">无结果</div>';
    box.hidden = false;
  };

  /* 模块分享：搜索限定在分享作用域内（服务端接口），不走 Pagefind 全站索引 */
  const searchShared = async (q) => {
    const sp = window.__wsShareScope;
    if (!sp) return false;
    try {
      const qs = new URLSearchParams({ q, topic: sp.topic || '' });
      if (sp.project) qs.set('project', sp.project);
      const res = await fetch('/api/share/search?' + qs);
      if (!res.ok) return false;
      const data = await res.json();
      const hits = (data.results || []).map((r) => ({
        url: r.url + '?share=1&q=' + encodeURIComponent(q),
        title: r.title,
        meta: [r.type, r.status ? (STATUS_TEXT[r.status] || r.status) : ''].filter(Boolean).join(' · '),
        excerpt: hlSnippet(r.snippet, q),
      }));
      renderHits(hits);
      if (!hits.length) { box.innerHTML = '<div class="empty">本模块内无结果</div>'; box.hidden = false; }
      return true;
    } catch (_) {
      return false;
    }
  };

  input.addEventListener('input', debounce(async () => {
    const q = input.value.trim();
    if (!q) { box.hidden = true; box.innerHTML = ''; return; }
    if (await searchShared(q)) return;
    const engine = await ensurePagefind();
    if (engine) {
      const search = await engine.search(q);
      const top = search.results.slice(0, 8);
      const data = await Promise.all(top.map((r) => r.data()));
      renderHits(data.map((d) => ({
        url: d.url,
        title: (d.meta && d.meta.title) || q,
        meta: [d.meta && d.meta.topic, d.meta && d.meta.type && d.meta.type.toUpperCase(), d.meta && STATUS_TEXT[d.meta.status]].filter(Boolean).join(' · '),
        excerpt: d.excerpt || '',
      })));
      return;
    }
    const data = await ensureIndex();
    const hits = data
      .filter((d) => (d.title + ' ' + d.topic + ' ' + (d.summary || '') + ' ' + d.project + ' ' + d.type).toLowerCase().includes(q.toLowerCase()))
      .slice(0, 10);
    renderHits(hits.map((h) => ({
      url: h.url,
      title: h.title,
      meta: h.project + ' · ' + h.topic + ' · ' + (STATUS_TEXT[h.status] || h.status),
      excerpt: '',
    })));
  }, 160));

  input.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    const first = box.querySelector('a');
    if (first) { e.preventDefault(); location.href = first.getAttribute('href'); }
  });
}

/* ---------------- 搜索词定位与高亮 ---------------- */

function initHighlight() {
  if (document.querySelector('.search-nav')) return;
  const params = new URLSearchParams(location.search);
  const q = (params.get('q') || '').trim();
  const container = document.querySelector('[data-pagefind-body]');
  if (!q || !container) return;

  const candidates = [q, ...q.split(/\s+/).filter(Boolean)];
  let marks = [];
  for (const term of candidates) {
    const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        if (!node.nodeValue || !node.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
        const p = node.parentElement;
        if (!p || p.closest('mark.search-hit')) return NodeFilter.FILTER_REJECT;
        const tag = p.tagName;
        if (tag === 'SCRIPT' || tag === 'STYLE') return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    for (const node of nodes) {
      const text = node.nodeValue;
      const lowerText = text.toLowerCase();
      const lowerTerm = term.toLowerCase();
      let idx = lowerText.indexOf(lowerTerm);
      if (idx === -1) continue;
      const frag = document.createDocumentFragment();
      let last = 0;
      while (idx !== -1) {
        if (idx > last) frag.appendChild(document.createTextNode(text.slice(last, idx)));
        const mark = document.createElement('mark');
        mark.className = 'search-hit';
        mark.textContent = text.slice(idx, idx + term.length);
        frag.appendChild(mark);
        last = idx + term.length;
        idx = lowerText.indexOf(lowerTerm, last);
      }
      if (last < text.length) frag.appendChild(document.createTextNode(text.slice(last)));
      node.parentNode.replaceChild(frag, node);
    }
    marks = [...container.querySelectorAll('mark.search-hit')];
    if (marks.length) break;
  }
  if (!marks.length) return;

  let cur = 0;
  const nav = document.createElement('div');
  nav.className = 'search-nav';
  nav.innerHTML = '<span class="q">「' + q + '」</span><span class="count"></span>'
    + '<button data-dir="-1" title="上一处">↑</button><button data-dir="1" title="下一处">↓</button>'
    + '<button data-close="1" title="关闭高亮">×</button>';
  document.body.appendChild(nav);
  const countEl = nav.querySelector('.count');
  const go = (i) => {
    cur = (i + marks.length) % marks.length;
    marks.forEach((m, k) => m.classList.toggle('current', k === cur));
    const rect = marks[cur].getBoundingClientRect();
    window.scrollTo({ top: rect.top + window.scrollY - 96, behavior: 'smooth' });
    countEl.textContent = (cur + 1) + ' / ' + marks.length;
  };
  nav.addEventListener('click', (e) => {
    const t = e.target;
    if (t.dataset && t.dataset.close) {
      nav.remove();
      marks.forEach((m) => m.classList.remove('current'));
      return;
    }
    if (t.dataset && t.dataset.dir) go(cur + Number(t.dataset.dir));
  });
  go(0);
}

/* ---------------- 代码块复制按钮 ---------------- */

const ICON_COPY = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>';
const ICON_DONE = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6L9 17l-5-5"></path></svg>';

function initCodeCopy() {
  document.querySelectorAll('.prose pre').forEach((pre) => {
    if (pre.dataset.wsCopy) return;
    const code = pre.querySelector('code');
    if (!code || !code.textContent.trim()) return;
    pre.dataset.wsCopy = '1';
    const wrap = document.createElement('div');
    wrap.className = 'code-wrap';
    pre.parentNode.insertBefore(wrap, pre);
    wrap.appendChild(pre);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'code-copy';
    btn.title = '复制代码';
    btn.setAttribute('aria-label', '复制代码');
    btn.setAttribute('data-pagefind-ignore', '');
    btn.innerHTML = ICON_COPY;
    btn.addEventListener('click', () => {
      copyText(code.innerText, () => {
        btn.innerHTML = ICON_DONE;
        btn.classList.add('copied');
        setTimeout(() => { btn.innerHTML = ICON_COPY; btn.classList.remove('copied'); }, 1500);
      });
    });
    wrap.appendChild(btn);
  });
}

/* ---------------- 模块分享作用域 ---------------- */

function moduleTopicOf() {
  const m = location.pathname.match(/^\/topics\/([^/]+)\/?$/);
  return m ? decodeURIComponent(m[1]) : '';
}
function moduleProjectOf() {
  const m = location.pathname.match(/^\/projects\/([^/]+)\/?$/);
  return m ? decodeURIComponent(m[1]) : '';
}
function decodePath(p) {
  try { return decodeURIComponent(p); } catch (_) { return p; }
}

async function bootShareScope(isShareView) {
  if (!isShareView) return;
  const qs = new URLSearchParams({ path: location.pathname });
  const topic = moduleTopicOf();
  const proj = moduleProjectOf();
  if (topic) qs.set('topic', topic);
  if (proj) {
    qs.set('project', proj);
    const tp = new URLSearchParams(location.search).get('type');
    if (tp) qs.set('type', tp);
  }
  qs.set('path', location.pathname);
  let ctx = null;
  try {
    const res = await fetch('/api/share/ctx?' + qs);
    if (res.ok) ctx = await res.json();
  } catch (_) { ctx = null; }
  if (!ctx) return;
  window.__wsShareScope = { topic: ctx.topic || '', project: ctx.project || '' };
  if (ctx.scope !== 'module' && ctx.scope !== 'topic' && ctx.scope !== 'project') return;
  /* 模块模式：保留侧栏与搜索框（内容换成模块清单与模块内搜索） */
  html.classList.add('module-mode');

  /* 侧栏：隐藏全站导航与项目树，换成本模块文档清单（站外标题一个都不泄露） */
  const sb = document.querySelector('.sidebar');
  if (sb) {
    sb.querySelectorAll('nav, .side-project').forEach((n) => (n.style.display = 'none'));
    const head = document.createElement('div');
    head.className = 'side-module-head';
    head.innerHTML = '<span class="side-module-title"></span><span class="side-module-count"></span>';
    head.querySelector('.side-module-title').textContent = ctx.topic || ctx.project;
    head.querySelector('.side-module-count').textContent = ctx.docs.length + ' 篇';
    const list = document.createElement('div');
    list.className = 'side-topics module';
    const here = decodePath(location.pathname).replace(/\/$/, '');
    for (const d of ctx.docs) {
      const a = document.createElement('a');
      a.className = 'side-topic' + (decodePath(d.url).replace(/\/$/, '') === here ? ' active' : '');
      a.href = d.url + '?share=1';
      const s1 = document.createElement('span');
      s1.textContent = d.title;
      const s2 = document.createElement('span');
      s2.className = 'count';
      s2.textContent = (d.type || '').toUpperCase();
      a.append(s1, s2);
      list.appendChild(a);
    }
    sb.insertBefore(list, sb.firstChild);
    sb.insertBefore(head, sb.firstChild);
    const active = sb.querySelector('.side-topic.active');
    if (active && sb.clientHeight) {
      const rel = active.getBoundingClientRect().top - sb.getBoundingClientRect().top;
      if (rel < 0 || rel + active.offsetHeight > sb.clientHeight) sb.scrollTop += rel - 16;
    }
  }
  /* 越界入口处理：访客点这些链接只会跳登录页（看起来像「侧边栏消失了」）。 */
  const shareTopic = ctx.topic || topic;
  const shareProject = ctx.project || proj;
  const landing = shareTopic
    ? '/topics/' + encodeURIComponent(shareTopic) + '/?share=1'
    : (shareProject ? '/projects/' + encodeURIComponent(shareProject) + '/?share=1'
      + (ctx.type ? '&type=' + encodeURIComponent(ctx.type) : '') : '');
  if (landing) {
    const brand = document.querySelector('a.brand');
    if (brand) brand.setAttribute('href', landing);
  }
  document.querySelectorAll('.breadcrumb a').forEach((a) => {
    const t = decodePath(a.getAttribute('href') || '').split('?')[0].replace(/\/$/, '');
    const inScope = (shareTopic && t === '/topics/' + shareTopic)
      || (shareProject && t === '/projects/' + shareProject);
    if (!inScope) a.replaceWith(document.createTextNode(a.textContent || ''));
  });
  /* 相关文档：只保留指向模块内文档的链接 */
  const allowed = new Set(ctx.docs.map((d) => decodePath(d.url).replace(/\/$/, '')));
  document.querySelectorAll('.related-block .meta-links a').forEach((a) => {
    const href = decodePath(a.getAttribute('href') || '').replace(/\/$/, '');
    if (!allowed.has(href)) a.remove();
  });
  document.querySelectorAll('.related-block').forEach((b) => {
    if (!b.querySelector('.meta-links a')) b.remove();
  });
  /* 搜索框提示语改成模块语义 */
  const q = document.getElementById('q');
  if (q) q.placeholder = '在本模块内搜索（Ctrl+K）';

  /* 落地页清理：只保留分享作用域内的文档 */
  if (topic || proj) {
    document.querySelectorAll('.version-chain, .module-share, .type-filter, .project-tools')
      .forEach((n) => n.remove());
    const allowedLanding = new Set(ctx.docs.map((d) => decodePath(d.url).replace(/\/$/, '')));
    let hidden = 0;
    const dropCard = (item) => {
      const a = item.querySelector('a[href]');
      const href = a ? decodePath(a.getAttribute('href') || '').replace(/\/$/, '') : '';
      if (!allowedLanding.has(href)) { item.remove(); hidden++; }
    };
    const tl = document.querySelector('.timeline');
    if (tl) tl.querySelectorAll('.tl-item').forEach(dropCard);
    const pg = document.querySelector('.project-groups');
    if (pg) pg.querySelectorAll('.project-card').forEach(dropCard);
    if (tl && !tl.querySelector('.tl-item')) tl.remove();
    if (pg) {
      pg.querySelectorAll('.type-group').forEach((g) => {
        if (!g.querySelector('.project-card')) g.remove();
      });
      if (!pg.querySelector('.project-card')) pg.remove();
    }
    const hero = document.querySelector('.hero') || document.querySelector('.project-hero');
    const sub0 = hero && hero.querySelector('p');
    if (hero) {
      const scopeName = topic
        ? '主题 · ' + topic
        : (ctx.type ? '项目 · ' + proj + ' · ' + ctx.type : '项目 · ' + proj);
      const txt = '本分享开放 ' + ctx.docs.length + ' 篇当前版文档'
        + (hidden ? '（已隐藏 ' + hidden + ' 篇不在分享范围内的文档）' : '')
        + '　范围：' + scopeName;
      const sub = sub0 || Object.assign(document.createElement('p'), { className: 'share-scope' });
      if (!sub0) hero.appendChild(sub);
      sub.textContent = txt;
    }
    if (!ctx.docs.length) {
      const p2 = document.createElement('p');
      p2.className = 'share-empty';
      p2.textContent = '本模块暂无可访问的文档。';
      (hero || pg || document.body).appendChild(p2);
    }
  }

  /* 项目落地页：只保留作用域内文档，隐藏历史版本与内部操作入口 */
  if (proj) {
    document.querySelectorAll('.module-share, .project-search, .type-filter').forEach((n) => n.remove());
    const hist = document.querySelector('.project-historical');
    if (hist) hist.remove();
    const allowedProject = new Set(ctx.docs.map((d) => decodePath(d.url).replace(/\/$/, '')));
    document.querySelectorAll('.project-card a[href]').forEach((a) => {
      const href = decodePath(a.getAttribute('href') || '').replace(/\/$/, '');
      if (!allowedProject.has(href)) { const c = a.closest('.project-card'); if (c) c.remove(); }
    });
    document.querySelectorAll('.type-group').forEach((g) => {
      if (!g.querySelector('.project-card')) g.remove();
    });
    const groups = document.querySelector('.project-groups');
    if (groups && !groups.querySelector('.project-card')) {
      groups.innerHTML = '<p class="empty">本模块暂无可访问的文档。</p>';
    }
    const stats = document.querySelector('.project-stats');
    if (stats) stats.innerHTML = '<span>本模块开放 <b>' + ctx.docs.length + '</b> 篇当前版文档</span>';
  }
}

/* ---------------- document 级委托（本模块只执行一次，故只绑一次） ---------------- */

document.addEventListener('click', (e) => {
  const t = e.target;
  if (!t || !t.closest) return;
  const btn = t.closest('[data-copy]');
  if (btn) {
    const label = btn.getAttribute('data-label') || btn.textContent;
    copyText(btn.getAttribute('data-copy') || '', () => {
      btn.textContent = '已复制 ✓';
      btn.classList.add('copied');
      setTimeout(() => { btn.textContent = label; btn.classList.remove('copied'); }, 1600);
    });
    return;
  }
  const box = document.getElementById('results');
  if (box && !t.closest('.search-wrap')) box.hidden = true;
});

/* 仅文档正文可复制，界面其他区域禁用 */
document.addEventListener('copy', (e) => {
  const sel = document.getSelection();
  if (!sel || sel.isCollapsed) return;
  const node = sel.anchorNode;
  const el = node && (node.nodeType === 1 ? node : node.parentElement);
  if (el && (el.closest('.prose') || el.closest('input, textarea'))) return;
  e.preventDefault();
});

window.addEventListener('keydown', (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    document.getElementById('q')?.focus();
  }
});

/* ---------------- 每页初始化 ---------------- */

function initPage() {
  applyTheme();
  syncThemeButton();
  const isShare = new URLSearchParams(location.search).get('share') === '1';
  html.classList.toggle('shared', isShare);
  html.classList.remove('module-mode');
  initThemeButton();
  initSidebar();
  initSearch();
  initHighlight();
  initCodeCopy();
  bootShareScope(isShare);
  if (!isShare) refreshStatus();
}

let pageReady = false;

document.addEventListener('astro:after-swap', () => {
  pageReady = false;
  applyTheme();
});
document.addEventListener('astro:page-load', () => {
  if (pageReady) return;
  pageReady = true;
  initPage();
});
const boot = () => {
  if (pageReady) return;
  pageReady = true;
  initPage();
};
if (document.readyState === 'complete') boot();
else document.addEventListener('DOMContentLoaded', boot);
