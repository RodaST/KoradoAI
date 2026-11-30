// Korado AI — sučelje razgovora (chat.html + chat.css).
// Server logic (stream, conversations, feedback, TTS) unchanged; this file
// only renders. All user text goes through escapeHtml / escapeAttr.

let conversationHistory = [];

// The server owns conversation identity now. The old client UUID in
// localStorage meant anyone who guessed one could read that history, and it
// never survived the 1-hour Redis TTL. null = the next question opens a new
// conversation; the server returns its id in the stream metadata.
let currentConversationId = null;
let currentUser = null;
let conversations = [];

// Answer mode: 'korado' (first person) or 'explora' (knowledge of all episodes).
const MODE_KEY = 'korado_mode';
let currentMode = 'korado';
try { if (localStorage.getItem(MODE_KEY) === 'explora') currentMode = 'explora'; } catch (_) {}

const MODE_UI = {
    korado: {
        title: 'Što te zanima danas?',
        text: 'Odgovara iz onoga što je rekao u Explori, a kad tema nije obrađena, kaže kako bi o njoj razmišljao.',
        placeholder: 'Pitaj Malog Korada',
        label: 'Mali Korado',
        starters: [
            ['AI', 'Što misliš o umjetnoj inteligenciji i kamo ide?'],
            ['Odluke', 'Kako bi ti pristupio velikoj životnoj odluci?'],
            ['Geopolitika', 'Kako analiziraš sukobe velikih sila?'],
            ['Neobrađeno', 'Što bi rekao o kriptovalutama?'],
        ],
    },
    explora: {
        title: 'Što želiš znati o Explori?',
        text: 'Što je rečeno, u kojoj emisiji, kako se stav mijenjao kroz vrijeme i kako bi se tome pristupilo.',
        placeholder: 'Pitaj o Explori',
        label: 'Znanje Explore',
        starters: [
            ['Teme', 'Koje su glavne teme Explore i kako se mijenjaju kroz vrijeme?'],
            ['Promjena stava', 'Kako se Koradov stav o Americi mijenjao kroz emisije?'],
            ['Sažetak', 'Sažmi sve emisije Explore u 15 točaka'],
            ['Veze', 'Kako su u Explori povezani tehnologija i moć?'],
        ],
    },
};

// Inline icons (Lucide-style strokes).
const SVG = {
    copy: '<svg class="i" viewBox="0 0 24 24"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"/></svg>',
    check: '<svg class="i" viewBox="0 0 24 24"><path d="M20 6 9 17l-5-5"/></svg>',
    speaker: '<svg class="i" viewBox="0 0 24 24"><path d="M11 5 6 9H3v6h3l5 4Z"/><path d="M15.5 8.5a5 5 0 0 1 0 7M18.5 5.5a9 9 0 0 1 0 13"/></svg>',
    up: '<svg class="i" viewBox="0 0 24 24"><path d="M7 10v11M15 5.9 14 10h5.8a2 2 0 0 1 2 2.3l-1.4 7A2 2 0 0 1 18.5 21H7V10l4-8a3 3 0 0 1 4 3.9Z"/></svg>',
    down: '<svg class="i" viewBox="0 0 24 24"><path d="M17 14V3M9 18.1 10 14H4.2a2 2 0 0 1-2-2.3l1.4-7A2 2 0 0 1 5.5 3H17v11l-4 8a3 3 0 0 1-4-3.9Z"/></svg>',
    play: '<svg viewBox="0 0 24 24"><path d="M7 4v16l13-8Z"/></svg>',
    ext: '<svg class="i" viewBox="0 0 24 24"><path d="M7 17 17 7M8 7h9v9"/></svg>',
    arrow: '<svg class="i" viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg>',
    trash: '<svg class="i" viewBox="0 0 24 24"><path d="M3 6h18M8 6V4h8v2M6 6l1 14h10l1-14"/></svg>',
    sources: '<svg class="i" viewBox="0 0 24 24"><path d="M4 19.5V5a2 2 0 0 1 2-2h14v16H6a2 2 0 0 0-2 2Z"/></svg>',
};

function setMode(mode) {
    currentMode = mode === 'explora' ? 'explora' : 'korado';
    try { localStorage.setItem(MODE_KEY, currentMode); } catch (_) {}
    applyMode();
}

function applyMode() {
    const ui = MODE_UI[currentMode];
    for (const [id, m] of [['modeKorado', 'korado'], ['modeExplora', 'explora']]) {
        const b = document.getElementById(id);
        if (b) { b.classList.toggle('active', currentMode === m); b.setAttribute('aria-checked', String(currentMode === m)); }
    }
    const pl = document.getElementById('pickerLabel'); if (pl) pl.textContent = ui.label;
    document.getElementById('modeMenu')?.classList.remove('open');
    const t = document.getElementById('welcomeTitle'); if (t) t.textContent = ui.title;
    const p = document.getElementById('welcomeText'); if (p) p.textContent = ui.text;
    const input = document.getElementById('questionInput'); if (input) input.placeholder = ui.placeholder;
    const grid = document.getElementById('starterGrid');
    if (grid) {
        grid.innerHTML = ui.starters.map(([head, q]) =>
            `<button type="button" data-ask="${escapeAttr(q)}" class="starter" title="${escapeAttr(q)}"><b>${escapeHtml(head)}</b>${escapeHtml(shorten(q, 46))}</button>`).join('');
    }
}

function shorten(s, n) { s = String(s); return s.length > n ? s.slice(0, n - 1).trimEnd() + '…' : s; }

function setEmpty(empty) {
    document.getElementById('app')?.classList.toggle('is-empty', empty);
}

// Monotonic ids: rendering a loaded conversation creates many messages within
// the same millisecond, and Date.now() alone gave them all the same id.
let messageSeq = 0;
const nextMessageId = () => `msg-${++messageSeq}`;
try { localStorage.removeItem('korado_session_id'); } catch (_) {}

// Any 401 means the session cookie expired or was revoked mid-session.
async function api(url, options = {}) {
    const resp = await fetch(url, { credentials: 'same-origin', ...options });
    if (resp.status === 401) {
        window.location.href = '/login.html';
        throw new Error('unauthenticated');
    }
    return resp;
}

/* ───────── tema, bočna traka, prečaci ───────── */
function currentTheme() { try { return localStorage.getItem('korado_theme') || 'system'; } catch (_) { return 'system'; } }
function applyTheme(t) {
    if (t === 'system') delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = t;
    document.querySelectorAll('[data-theme-set]').forEach(el => el.classList.toggle('active', el.dataset.themeSet === t));
}

function isMobile() { return window.matchMedia('(max-width: 820px)').matches; }

// Thread scroll: follow the stream only while the reader is at the bottom.
function nearBottom() {
    const c = document.getElementById('chatContainer');
    return c.scrollHeight - c.scrollTop - c.clientHeight < 120;
}
function scrollToEnd(force = false) {
    const c = document.getElementById('chatContainer');
    if (force || nearBottom()) c.scrollTop = c.scrollHeight;
}

document.addEventListener('DOMContentLoaded', () => {
    const textarea = document.getElementById('questionInput');
    if (textarea) {
        textarea.addEventListener('input', autoResize);
        textarea.addEventListener('keydown', handleKeyPress);
    }

    const app = document.getElementById('app');
    const toggleBtn = document.getElementById('toggleSidebar');
    const sidebar = document.getElementById('sidebar');
    const overlay = document.getElementById('sidebarOverlay');
    const setSidebar = (open) => {
        sidebar.classList.toggle('open', open);
        if (overlay) overlay.classList.toggle('open', open);
        if (toggleBtn) toggleBtn.setAttribute('aria-expanded', String(open));
    };
    let collapsed = false;
    try { collapsed = localStorage.getItem('korado_sb') === 'collapsed'; } catch (_) {}
    app.classList.toggle('sb-collapsed', collapsed && !isMobile());
    const setCollapsed = (c) => {
        app.classList.toggle('sb-collapsed', c);
        try { localStorage.setItem('korado_sb', c ? 'collapsed' : 'open'); } catch (_) {}
    };
    toggleBtn?.addEventListener('click', () => {
        if (isMobile()) setSidebar(!sidebar.classList.contains('open'));
        else setCollapsed(false);
    });
    document.getElementById('collapseSidebar')?.addEventListener('click', () => setCollapsed(true));
    overlay?.addEventListener('click', () => setSidebar(false));
    sidebar.addEventListener('click', (e) => { if (isMobile() && e.target.closest('a.sb-row')) setSidebar(false); });

    applyTheme(currentTheme());
    document.querySelectorAll('[data-theme-set]').forEach(el => el.addEventListener('click', () => {
        try { localStorage.setItem('korado_theme', el.dataset.themeSet); } catch (_) {}
        applyTheme(el.dataset.themeSet);
        document.getElementById('userMenu')?.classList.remove('open');
    }));

    // Menus (mode picker, profile): one open at a time, closed by outside click / Esc.
    const menus = { pickerBtn: 'modeMenu', meBtn: 'userMenu' };
    for (const [btnId, menuId] of Object.entries(menus)) {
        document.getElementById(btnId)?.addEventListener('click', (e) => {
            e.stopPropagation();
            const m = document.getElementById(menuId);
            const open = !m.classList.contains('open');
            Object.values(menus).forEach(id => document.getElementById(id)?.classList.remove('open'));
            m.classList.toggle('open', open);
        });
    }
    document.addEventListener('click', (e) => {
        if (!e.target.closest('.menu')) Object.values(menus).forEach(id => document.getElementById(id)?.classList.remove('open'));
    });

    document.getElementById('searchToggle')?.addEventListener('click', () => {
        const box = document.getElementById('searchBox');
        const open = !box.classList.contains('open');
        box.classList.toggle('open', open);
        const inp = document.getElementById('convSearch');
        if (open) inp.focus(); else { inp.value = ''; renderConversations(); }
    });

    document.getElementById('convSearch')?.addEventListener('input', renderConversations);

    // Delegated handlers: question chips and source players carry their data in
    // data-* attributes (no inline onclick with interpolated text).
    document.addEventListener('click', (e) => {
        const ask = e.target.closest('[data-ask]');
        if (ask) { askSample(ask.dataset.ask); return; }
        const play = e.target.closest('[data-audio]');
        if (play) { e.preventDefault(); playSource(play); return; }
        const conv = e.target.closest('[data-conv]');
        if (conv) {
            const id = Number(conv.dataset.conv);
            if (e.target.closest('.del')) { e.stopPropagation(); deleteConversation(id); }
            else { openConversation(id); if (isMobile()) setSidebar(false); }
        }
    });

    document.addEventListener('keydown', (e) => {
        const typing = /^(INPUT|TEXTAREA)$/.test(document.activeElement?.tagName);
        if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === 'o') { e.preventDefault(); startNewConversation(); }
        else if (e.key === '/' && !typing) { e.preventDefault(); textarea?.focus(); }
        else if (e.key === 'Escape') {
            document.querySelectorAll('.menu.open').forEach(m => m.classList.remove('open'));
            if (sidebar.classList.contains('open')) setSidebar(false);
        }
        else if ((e.key === 'Enter' || e.key === ' ') && document.activeElement?.dataset?.conv) { e.preventDefault(); document.activeElement.click(); }
    });

    const thread = document.getElementById('chatContainer');
    const toBottom = document.getElementById('toBottom');
    thread.addEventListener('scroll', () => toBottom.classList.toggle('show', !nearBottom()), { passive: true });
    toBottom.addEventListener('click', () => thread.scrollTo({ top: thread.scrollHeight, behavior: 'smooth' }));

    const h = new Date().getHours();
    const g = document.getElementById('greeting');
    if (g) g.textContent = h < 5 ? 'Laku noć' : h < 11 ? 'Dobro jutro' : h < 18 ? 'Dobar dan' : 'Dobra večer';

    checkSystemHealth();
    setInterval(checkSystemHealth, 30000);

    // Deep link from the Explora page: /?mode=explora&q=...
    const params = new URLSearchParams(location.search);
    // The link's mode becomes the saved choice and leaves the URL: otherwise a
    // new conversation or a refresh would bring back a different mode.
    if (params.get('mode')) {
        setMode(params.get('mode'));
        history.replaceState(null, '', location.pathname + location.hash);
    } else {
        applyMode();
    }
    loadIdentity();
    loadConversations();
    window.addEventListener('hashchange', route);
    route();
    // ?q= only prefills the box; the user presses send. Auto-submitting let any
    // link make a logged-in visitor ask (and pay for) an arbitrary question.
    const q = params.get('q');
    if (q) {
        history.replaceState(null, '', '/chat.html');
        textarea.value = q.slice(0, 2000);
    }
    autoResize();
    if (!isMobile()) textarea?.focus();
});

async function loadIdentity() {
    try {
        const resp = await api('/auth/me');
        if (!resp.ok) return;
        currentUser = await resp.json();
        const name = currentUser.display_name || currentUser.email;
        const emailEl = document.getElementById('userEmail');
        if (emailEl) emailEl.textContent = name;
        const av = document.getElementById('avatar');
        if (av && av.firstChild && av.firstChild.nodeType === Node.TEXT_NODE) av.firstChild.textContent = (name || 'K').trim().charAt(0).toUpperCase();
        if (currentUser.role === 'admin') {
            const nav = document.getElementById('adminNav');
            if (nav) nav.style.display = 'flex';
        }
    } catch (_) {}
}

async function logout() {
    try { await fetch('/auth/logout', { method: 'POST', credentials: 'same-origin' }); } catch (_) {}
    window.location.href = '/login.html';
}

/* ───────── popis razgovora ───────── */
async function loadConversations() {
    const list = document.getElementById('conversationList');
    if (!list) return;
    try {
        const resp = await api('/conversations');
        if (!resp.ok) throw new Error(String(resp.status));
        conversations = (await resp.json()).conversations || [];
        renderConversations();
    } catch (_) {
        list.innerHTML = '<p class="sb-empty">Greška pri učitavanju.</p>';
    }
}

function renderConversations() {
    const list = document.getElementById('conversationList');
    if (!list) return;
    const q = (document.getElementById('convSearch')?.value || '').trim().toLowerCase();
    const items = conversations.filter(c => !q || (c.title || '').toLowerCase().includes(q));
    if (!conversations.length) { list.innerHTML = '<p class="sb-empty">Još nema razgovora.</p>'; return; }
    if (!items.length) { list.innerHTML = '<p class="sb-empty">Nema razgovora s tim nazivom.</p>'; return; }
    let html = '';
    for (const c of items) {
        html += `<div class="sb-item${c.id === currentConversationId ? ' active' : ''}" data-conv="${Number(c.id)}" role="button" tabindex="0">
            <span class="t">${escapeHtml(c.title || 'Novi razgovor')}</span>
            <button type="button" class="del" title="Obriši" aria-label="Obriši razgovor">${SVG.trash}</button>
        </div>`;
    }
    list.innerHTML = html;
    const cur = conversations.find(c => c.id === currentConversationId);
    const tt = document.getElementById('threadTitle');
    if (tt) tt.textContent = cur ? (cur.title || '') : '';
}

async function openConversation(conversationId) {
    try {
        const resp = await api(`/conversations/${conversationId}/messages`);
        if (!resp.ok) return;
        const { messages } = await resp.json();
        currentConversationId = conversationId;

        const welcome = document.getElementById('welcomeScreen');
        if (welcome) welcome.remove();
        setEmpty(false);
        const container = document.getElementById('chatContainer');
        container.innerHTML = '';
        conversationHistory = [];

        let pendingQuestion = null;
        for (const m of messages) {
            if (m.role === 'user') {
                addMessage(m.content, 'user');
                pendingQuestion = m.content;
            } else {
                addMessage(m.content, 'assistant', m.sources || [], '', pendingQuestion || '', m.mode);
                pendingQuestion = null;
            }
        }
        // Continue in the mode of the last answer; older messages have none.
        const lastMode = messages.filter(m => m.role === 'assistant').pop()?.mode;
        if (lastMode) setMode(lastMode);
        container.insertAdjacentHTML('beforeend', '<div class="thread-pad"></div>');
        container.scrollTop = container.scrollHeight;
        renderConversations();
    } catch (_) {}
}

async function deleteConversation(conversationId) {
    if (!confirm('Obrisati ovaj razgovor?')) return;
    try {
        await api(`/conversations/${conversationId}`, { method: 'DELETE' });
        if (conversationId === currentConversationId) startNewConversation();
        else loadConversations();
    } catch (_) {}
}

function startNewConversation() {
    currentConversationId = null;
    conversationHistory = [];
    location.href = '/chat.html?mode=' + currentMode;
}

/* ───────── unos ───────── */
function autoResize() {
    const textarea = document.getElementById('questionInput');
    textarea.style.height = 'auto';
    textarea.style.height = Math.min(textarea.scrollHeight, 220) + 'px';
    document.getElementById('sendButton')?.classList.toggle('ready', textarea.value.trim().length > 0);
}

function handleKeyPress(e) {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendQuestion();
    }
}

function askSample(question) {
    if (document.getElementById('sendButton')?.disabled) return;
    document.getElementById('questionInput').value = question;
    sendQuestion();
}

async function sendQuestion() {
    const input = document.getElementById('questionInput');
    const question = input.value.trim();
    const sendButton = document.getElementById('sendButton');

    if (!question || sendButton.disabled) return;

    input.value = '';
    autoResize();

    const chatContainer = document.getElementById('chatContainer');
    const welcomeScreen = document.getElementById('welcomeScreen');
    if (welcomeScreen) welcomeScreen.remove();
    setEmpty(false);
    chatContainer.querySelector('.thread-pad')?.remove();

    addMessage(question, 'user');

    // Create streaming message bubble
    // Fixed for this question: the switch may be flipped while it streams.
    const mode = currentMode;
    const msgId = nextMessageId();
    const streamDiv = createStreamingBubble(msgId, mode);
    chatContainer.appendChild(streamDiv);
    chatContainer.insertAdjacentHTML('beforeend', '<div class="thread-pad"></div>');
    scrollToEnd(true);

    sendButton.disabled = true;

    let fullAnswer = '';
    let sources = [];
    let confidence = '';
    let suggestions = [];
    let queryId = null;
    let answerMode = 'grounded';
    let followUps = [];

    try {
        const response = await fetch('/ask/stream', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ question, korado_only: true, conversation_id: currentConversationId, mode }),
            credentials: 'same-origin'
        });

        if (response.status === 401) { window.location.href = '/login.html'; return; }
        if (!response.ok) throw new Error(`HTTP error! status: ${response.status}`);

        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        const contentEl = document.getElementById(`${msgId}-content`);

        let buffer = '';
        while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            const lines = buffer.split('\n');
            buffer = lines.pop(); // keep incomplete line

            for (const line of lines) {
                if (!line.startsWith('data: ')) continue;
                const raw = line.slice(6);
                if (raw === '[DONE]') break;
                try {
                    const ev = JSON.parse(raw);
                    if (ev.early_sources !== undefined) {
                        showEarlySources(msgId, ev.early_sources || []);
                    } else if (ev.token) {
                        const follow = nearBottom();
                        fullAnswer += ev.token;
                        contentEl.innerHTML = formatMarkdown(fullAnswer);
                        if (follow) scrollToEnd(true);
                    } else if (ev.sources !== undefined) {
                        sources = ev.sources || [];
                        confidence = ev.confidence || '';
                        suggestions = ev.suggestions || [];
                        queryId = ev.query_id || null;
                        answerMode = ev.answer_mode || 'grounded';
                        followUps = ev.follow_up_questions || [];
                        if (ev.conversation_id) {
                            const isNew = currentConversationId !== ev.conversation_id;
                            currentConversationId = ev.conversation_id;
                            if (isNew) loadConversations();
                        }
                    } else if (ev.error) {
                        fullAnswer = String(ev.error);
                        contentEl.innerHTML = formatMarkdown(fullAnswer);
                    }
                } catch (_) {}
            }
        }

        // Finalize bubble with confidence, sources, suggestions
        finalizeStreamingBubble(msgId, fullAnswer, question, sources, confidence, suggestions, queryId, answerMode, followUps);

        conversationHistory.push({ question, answer: fullAnswer, sources, confidence, timestamp: new Date().toISOString() });

    } catch (error) {
        console.error('Error:', error);
        const contentEl = document.getElementById(`${msgId}-content`);
        if (contentEl) contentEl.setAttribute('aria-busy', 'false');
        if (contentEl) contentEl.innerHTML = '<p>Došlo je do greške pri obradi vašeg pitanja. Molimo pokušajte ponovno.</p>';
    } finally {
        sendButton.disabled = false;
        autoResize();
    }
}

/* ───────── poruke ───────── */
function markLast() {
    const all = document.querySelectorAll('#chatContainer .msg-ai');
    all.forEach((el, i) => el.classList.toggle('last', i === all.length - 1));
}

function sourcesButton(sources) {
    if (!sources || !sources.length) return '';
    const dots = sources.slice(0, 3).map((_, i) => `<i>${i + 1}</i>`).join('');
    return `<button type="button" class="src-btn" onclick="toggleSources(this)" aria-expanded="false"><span class="dots">${dots}</span>Izvori</button>`;
}

function toggleSources(btn) {
    const panel = btn.closest('.msg-ai')?.querySelector('.sources:not(.early)');
    if (!panel) return;
    const open = !panel.classList.contains('open');
    panel.classList.toggle('open', open);
    btn.setAttribute('aria-expanded', String(open));
}

function actionsHtml(msgId, sources) {
    return `<div class="actions">
        <button type="button" onclick="copyAnswer('${msgId}', this)" class="act" title="Kopiraj" aria-label="Kopiraj odgovor">${SVG.copy}</button>
        <button type="button" onclick="speakAnswer('${msgId}')" class="act" title="Slušaj" aria-label="Slušaj odgovor">${SVG.speaker}</button>
        <button type="button" onclick="sendFeedback('${msgId}', 'up')" class="act" title="Dobar odgovor" aria-label="Dobar odgovor">${SVG.up}</button>
        <button type="button" onclick="sendFeedback('${msgId}', 'down')" class="act" title="Loš odgovor" aria-label="Loš odgovor">${SVG.down}</button>
        ${sourcesButton(sources)}
        <span id="${msgId}-feedback-status" class="act-status"></span>
    </div>`;
}

// Who wrote the answer. Empty for messages saved before modes were recorded.
function modeLabel(mode) {
    return Object.hasOwn(MODE_UI, mode || '') ? `<div class="by">${MODE_UI[mode].label}</div>` : '';
}

function createStreamingBubble(msgId, mode) {
    const div = document.createElement('div');
    div.id = msgId;
    div.className = 'turn msg-ai';
    div.innerHTML = `
        ${modeLabel(mode)}
        <div id="${msgId}-content" class="prose" aria-live="polite" aria-busy="true">
            <span class="thinking"><span>Pretražujem emisije</span></span>
        </div>
        <div id="${msgId}-early"></div>`;
    return div;
}

function confidenceTag(confidence) {
    if (!confidence) return '';
    const cls = confidence.includes('jako') ? 'ok' : confidence.includes('slabo') ? 'bad' : 'warn';
    return `<span class="${cls}">Pouzdanost: ${escapeHtml(confidence)}</span>`;
}

function finalizeStreamingBubble(msgId, answer, question, sources, confidence, suggestions, queryId, answerMode, followUps) {
    messageStore[msgId] = { question, answer, queryId };
    const bubble = document.getElementById(msgId);
    if (!bubble) return;

    answerMode = answerMode || 'grounded';
    followUps = followUps || [];

    let modeTag = '';
    if (answerMode !== 'grounded') {
        const modeMeta = {
            extrapolated: { cls: 'warn', label: 'Ekstrapolacija — dijelom moja interpretacija' },
            socratic:     { cls: 'info', label: 'Trebam preciznije pitanje' },
            fallback:     { cls: '',     label: 'Slabo pokriveno' },
        }[answerMode];
        if (modeMeta) modeTag = `<span class="${modeMeta.cls}">${escapeHtml(modeMeta.label)}</span>`;
    }
    const tags = modeTag || confidence ? `<div class="note">${[modeTag, confidenceTag(confidence)].filter(Boolean).join(' · ')}</div>` : '';

    const group = (head, qs) => qs && qs.length ? `<div class="next">
        <p class="next-head">${head}</p>
        ${qs.map(q => `<button type="button" data-ask="${escapeAttr(q)}" class="next-q">${escapeHtml(q)}${SVG.arrow}</button>`).join('')}
    </div>` : '';
    const nextHtml = group('Klikni za detaljnije pitanje', followUps) + group('Možeš me pitati i', suggestions);

    document.getElementById(`${msgId}-early`)?.remove();
    const contentEl = document.getElementById(`${msgId}-content`);
    if (contentEl) {
        contentEl.innerHTML = formatMarkdown(answer);
        contentEl.setAttribute('aria-busy', 'false');
        bubble.insertAdjacentHTML('beforeend', `${tags}${actionsHtml(msgId, sources)}${renderSources(sources)}${nextHtml}`);
    }
    markLast();
    scrollToEnd();
}

// Map msgId -> {question, answer} for feedback/TTS
const messageStore = {};

function addMessage(content, role, sources = [], confidence = '', question = '', mode = '') {
    const chatContainer = document.getElementById('chatContainer');
    const messageDiv = document.createElement('div');

    if (role === 'user') {
        messageDiv.className = 'turn msg-user';
        messageDiv.innerHTML = `<div class="bubble">${escapeHtml(content)}</div>`;
    } else {
        const msgId = nextMessageId();
        messageStore[msgId] = { question, answer: content };
        messageDiv.id = msgId;
        messageDiv.className = 'turn msg-ai';
        const tag = confidenceTag(confidence);
        messageDiv.innerHTML = `
            ${modeLabel(mode)}
            <div id="${msgId}-content" class="prose">${formatMarkdown(content)}</div>
            ${tag ? `<div class="note">${tag}</div>` : ''}
            ${actionsHtml(msgId, sources)}
            ${renderSources(sources)}`;
    }

    chatContainer.appendChild(messageDiv);
    markLast();
    scrollToEnd(true);
}

function escapeAttr(text) {
    return escapeHtml(String(text ?? '')).replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// Source cards. A card with audio plays the broadcast from the cited minute in
// an inline player; the small arrow opens the mp3 in a new tab.
function renderSources(sources, early = false) {
    if (!sources || !sources.length) return '';
    const rows = sources.map((s, i) => {
        const url = safeUrl(s.url);
        const n = `<span class="src-n">${i + 1}</span>`;
        const title = `<span class="src-t">${escapeHtml(s.title)}</span>`;
        const time = s.hhmm ? escapeHtml(s.hhmm) : '';
        if (url === '#') return `<div class="src">${n}${title}<span class="src-time">${time}</span></div>`;
        return `<div class="src-wrap">
            <button type="button" class="src" data-audio="${url}" data-start="${Number(s.start) || 0}"
                    aria-label="Poslušaj ${escapeAttr(s.title)}${s.hhmm ? ' od ' + escapeAttr(s.hhmm) : ''}">
                ${n}${title}<span class="src-time">${SVG.play}${time || 'Slušaj'}</span></button>
            <a href="${url}" target="_blank" rel="noopener noreferrer" class="src-ext" title="Otvori snimku" aria-label="Otvori snimku u novoj kartici">${SVG.ext}</a>
        </div>`;
    }).join('');
    const panel = `<div class="sources${early ? ' early' : ''}">${rows}<div class="source-player"></div></div>`;
    return early ? `<p class="sources-early-h">Izvori (${sources.length}) · odgovor stiže</p>${panel}` : panel;
}

function playSource(btn) {
    const box = btn.closest('.sources')?.querySelector('.source-player');
    if (!box) return;
    const src = btn.dataset.audio.split('#')[0];
    const start = Number(btn.dataset.start) || 0;
    let audio = box.querySelector('audio');
    if (!audio) {
        box.innerHTML = '<audio controls preload="none"></audio>';
        audio = box.querySelector('audio');
    }
    const seekAndPlay = () => { try { audio.currentTime = start; } catch (_) {} audio.play().catch(() => {}); };
    if (audio.dataset.src !== src) {
        audio.dataset.src = src;
        audio.src = src;
        audio.addEventListener('loadedmetadata', seekAndPlay, { once: true });
        audio.load();
    } else {
        seekAndPlay();
    }
}

function showEarlySources(msgId, sources) {
    const box = document.getElementById(`${msgId}-early`);
    if (!box || !sources.length) return;
    box.innerHTML = renderSources(sources, true);
}

// escapeHtml keeps markup inert but leaves the URL scheme intact, so a
// javascript:/data: href would still execute on click.
function safeUrl(url) {
    const raw = String(url || '');
    return /^https?:\/\//i.test(raw) ? escapeAttr(raw) : '#';
}

function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

// Minimal markdown → semantic HTML; styling lives in chat.css (.prose), so the
// same markup works in light and dark theme.
function formatMarkdown(text) {
    if (!text) return '';

    // 1. Protect code blocks from further processing
    const codeBlocks = [];
    text = text.replace(/```[\s\S]*?```/g, m => {
        codeBlocks.push(m);
        return `\x00CODE${codeBlocks.length - 1}\x00`;
    });

    // 2. Process line by line
    const lines = text.split('\n');
    const out = [];
    let list = null; // 'ul' | 'ol'

    const closeList = () => { if (list) { out.push(`</${list}>`); list = null; } };
    const openList = (kind) => { if (list !== kind) { closeList(); out.push(`<${kind}>`); list = kind; } };

    for (const raw of lines) {
        const line = raw.trim();
        if (/^# /.test(line)) { closeList(); out.push(`<h2>${inlineFormat(line.slice(2))}</h2>`); }
        else if (/^## /.test(line)) { closeList(); out.push(`<h3>${inlineFormat(line.slice(3))}</h3>`); }
        else if (/^#{3,6} /.test(line)) { closeList(); out.push(`<h4>${inlineFormat(line.replace(/^#+ /, ''))}</h4>`); }
        else if (/^\s*[-*•] /.test(raw) && list === 'ol' && /^\s+/.test(raw)) {
            out.push(`<li style="list-style:disc;margin-left:1.1rem">${inlineFormat(line.replace(/^[-*•] /, ''))}</li>`);
        }
        else if (/^\s*[-*•] /.test(raw)) {
            openList('ul');
            const indent = raw.match(/^(\s*)/)[1].length;
            out.push(`<li${indent > 0 ? ' style="margin-left:1.1rem"' : ''}>${inlineFormat(line.replace(/^[-*•] /, ''))}</li>`);
        }
        else if (/^\d+[.)] /.test(line)) { openList('ol'); out.push(`<li>${inlineFormat(line.replace(/^\d+[.)] /, ''))}</li>`); }
        else if (/^---+$/.test(line)) { closeList(); out.push('<hr>'); }
        else if (line === '') { closeList(); }
        else if (/^\x00CODE\d+\x00$/.test(line)) { closeList(); out.push(line); }
        else { closeList(); out.push(`<p>${inlineFormat(line)}</p>`); }
    }
    closeList();

    // 3. Restore code blocks
    return out.join('\n').replace(/\x00CODE(\d+)\x00/g, (_, i) => {
        if (codeBlocks[i] === undefined) return '';
        const code = codeBlocks[i].replace(/^```\w*\n?/, '').replace(/```$/, '');
        return `<pre><code>${escapeHtml(code)}</code></pre>`;
    });
}

function inlineFormat(text) {
    // Escape HTML first, then apply inline markdown
    let t = escapeHtml(text);
    t = t.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
    t = t.replace(/\*(.+?)\*/g, '<em>$1</em>');
    t = t.replace(/`(.+?)`/g, '<code>$1</code>');
    t = t.replace(/\[IZVOR (\d+)\]/g, '<span class="cite" title="Izvor $1">$1</span>');
    return t;
}

async function checkSystemHealth() {
    const statusIndicator = document.getElementById('statusIndicator');
    const statusText = document.getElementById('statusText');
    if (!statusIndicator || !statusText) return;
    try {
        const response = await fetch('/health');
        const ok = response.ok;
        statusIndicator.style.background = ok ? '#22c55e' : '#ef4444';
        statusText.textContent = ok ? 'Online' : 'Greška';
    } catch (error) {
        statusIndicator.style.background = '#ef4444';
        statusText.textContent = 'Offline';
    }
}

// Export conversation
function exportConversation() {
    const dataStr = JSON.stringify(conversationHistory, null, 2);
    const dataBlob = new Blob([dataStr], {type: 'application/json'});
    const url = URL.createObjectURL(dataBlob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `korado-conversation-${new Date().toISOString()}.json`;
    link.click();
    URL.revokeObjectURL(url);
}

// Kept for the export button; the sidebar uses startNewConversation().
function clearConversation() {
    if (confirm('Želite li započeti novi razgovor?')) startNewConversation();
}

function plainAnswer(answer) {
    return String(answer || '')
        .replace(/\[IZVOR \d+\]/g, '')
        .replace(/\[ODGOVOR\]|\[DETALJI\]|\[SIGURNOST\]/g, '')
        .replace(/\*\*(.+?)\*\*/g, '$1')
        .replace(/\*(.+?)\*/g, '$1')
        .trim();
}

async function copyAnswer(msgId, btn) {
    const data = messageStore[msgId];
    if (!data) return;
    try {
        await navigator.clipboard.writeText(plainAnswer(data.answer));
        btn.innerHTML = SVG.check;
        setTimeout(() => { btn.innerHTML = SVG.copy; }, 1400);
    } catch (_) {}
}

// TTS: send answer text to /tts and play the returned audio
async function speakAnswer(msgId) {
    const data = messageStore[msgId];
    if (!data) return;
    try {
        const resp = await api('/tts', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ text: plainAnswer(data.answer).slice(0, 1000) }),
        });
        if (!resp.ok) throw new Error('TTS failed');
        const blob = await resp.blob();
        const url = URL.createObjectURL(blob);
        const audio = new Audio(url);
        audio.play();
        audio.onended = () => URL.revokeObjectURL(url);
    } catch (e) {
        console.error('TTS error:', e);
    }
}

// Feedback: 👍 sends immediately; 👎 opens a reason picker + optional correction
const REASON_TAGS = [
    { key: 'too_short', label: 'Prekratko' },
    { key: 'off_topic', label: 'Van teme' },
    { key: 'generic', label: 'Preopćenito' },
    { key: 'wrong_source', label: 'Krivi izvor' },
    { key: 'factually_wrong', label: 'Netočno' },
    { key: 'cyrillic', label: 'Ćirilica u odgovoru' },
    { key: 'correction', label: 'Imam točan odgovor' },
    { key: 'other', label: 'Drugo' },
];

async function sendFeedback(msgId, rating) {
    const data = messageStore[msgId];
    if (!data) return;

    if (rating === 'up') {
        await postFeedback(msgId, { rating: 'up' });
        return;
    }
    openDownFeedback(msgId);
}

function openDownFeedback(msgId) {
    const statusEl = document.getElementById(`${msgId}-feedback-status`);
    if (statusEl) statusEl.textContent = '';
    const existing = document.getElementById(`${msgId}-down-form`);
    if (existing) { existing.remove(); return; }

    const bubble = document.getElementById(msgId);
    if (!bubble) return;

    bubble.insertAdjacentHTML('beforeend', `
        <div id="${msgId}-down-form" class="fb">
            <p class="fb-q">Što je bilo krivo?</p>
            <div class="fb-tags">
                ${REASON_TAGS.map(t => `<button type="button" data-tag="${t.key}" class="fb-tag">${t.label}</button>`).join('')}
            </div>
            <textarea id="${msgId}-correction" rows="2" placeholder="Neobavezno: ako znate točan ili bolji odgovor, napišite ga ovdje"></textarea>
            <div class="fb-bar">
                <button type="button" onclick="closeDownFeedback('${msgId}')" class="fbtn">Odustani</button>
                <button type="button" onclick="submitDownFeedback('${msgId}')" class="fbtn primary">Pošalji</button>
            </div>
        </div>`);

    const form = document.getElementById(`${msgId}-down-form`);
    form.querySelectorAll('.fb-tag').forEach(btn => {
        btn.addEventListener('click', () => {
            form.querySelectorAll('.fb-tag').forEach(b => b.classList.remove('sel'));
            btn.classList.add('sel');
            form.dataset.selectedTag = btn.dataset.tag;
        });
    });
    form.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
}

function closeDownFeedback(msgId) {
    const form = document.getElementById(`${msgId}-down-form`);
    if (form) form.remove();
}

async function submitDownFeedback(msgId) {
    const form = document.getElementById(`${msgId}-down-form`);
    if (!form) return;
    const tag = form.dataset.selectedTag || 'other';
    const correction = (document.getElementById(`${msgId}-correction`)?.value || '').trim();
    await postFeedback(msgId, {
        rating: 'down',
        reason_tag: tag,
        correction_text: correction || null,
    });
    form.remove();
}

async function postFeedback(msgId, payload) {
    const data = messageStore[msgId];
    if (!data) return;
    const statusEl = document.getElementById(`${msgId}-feedback-status`);
    try {
        const resp = await api('/feedback', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                question: data.question,
                answer: data.answer,
                query_id: data.queryId || null,
                conversation_id: currentConversationId,
                ...payload,
            }),
        });
        if (!resp.ok) throw new Error(String(resp.status));
        if (statusEl) statusEl.textContent = payload.rating === 'up' ? 'Hvala na ocjeni' : 'Zabilježeno, hvala';
        const btn = document.querySelector(`#${msgId} .act[aria-label="${payload.rating === 'up' ? 'Dobar odgovor' : 'Loš odgovor'}"]`);
        btn?.classList.add('on');
    } catch (e) {
        if (statusEl) statusEl.textContent = 'Greška pri slanju';
    }
}


/* ───────── prikazi u istom prozoru: razgovor · Sve emisije i teme ───────── */
// #emisije → popis emisija i tema; #c=<id> → otvori razgovor; ništa → razgovor.
const PAGES = {
    '#admin': { src: '/admin.html', title: 'Admin' },
    '#studio': { src: '/ingest.html', title: 'Content Studio' },
    '#analitika': { src: '/analytics.html', title: 'Analitika' },
};

function showView(v, hash = '') {
    const app = document.getElementById('app');
    document.getElementById('chatView').hidden = v !== 'chat';
    document.getElementById('emisijeView').hidden = v !== 'emisije';
    document.getElementById('frameView').hidden = v !== 'frame';
    app.classList.toggle('view-emisije', v === 'emisije');
    app.classList.toggle('view-frame', v === 'frame');
    document.querySelectorAll('[data-nav]').forEach(a => a.classList.toggle('active', a.dataset.nav === hash));
    if (v !== 'chat') { const tt = document.getElementById('threadTitle'); if (tt) tt.textContent = ''; }
    document.title = (v === 'emisije' ? 'Sve emisije i teme · ' : v === 'frame' ? PAGES[hash].title + ' · ' : '') + 'Mali Korado';
}

// Admin stranice se učitavaju u okvir unutar aplikacije; bočna traka ostaje ista.
function showPage(hash) {
    const frame = document.getElementById('pageFrame');
    const want = PAGES[hash].src + '?ugradeno=1';
    if (frame.getAttribute('src') !== want) frame.setAttribute('src', want);
    showView('frame', hash);
}

// Stranica u okviru javlja kamo je otišla (npr. gumb "Content Studio" na Adminu).
window.addEventListener('message', (e) => {
    if (e.origin !== location.origin || !e.data || e.data.korado !== 'stranica') return;
    const hash = Object.keys(PAGES).find(h => PAGES[h].src === e.data.path);
    if (hash && location.hash !== hash) { history.replaceState(null, '', '/chat.html' + hash); showView('frame', hash); }
});

function route() {
    const h = location.hash;
    if (h === '#emisije') { showView('emisije', h); loadExplora(); return; }
    if (PAGES[h]) { showPage(h); return; }
    showView('chat');
    const m = /^#c=(\d+)$/.exec(h);
    if (m) { history.replaceState(null, '', '/chat.html'); openConversation(Number(m[1])); }
}

let exTab = 'ep', exEpisodes = null, exTopics = [];

async function loadExplora() {
    if (exEpisodes) return;
    document.getElementById('tabEp').onclick = () => setExTab('ep');
    document.getElementById('tabTop').onclick = () => setExTab('top');
    document.getElementById('exQ').oninput = renderExplora;
    document.getElementById('exList').onclick = (e) => {
        const b = e.target.closest('[data-ex-ask]');
        if (b) askFromExplora(b.dataset.exAsk, b.dataset.exMode);
    };
    try {
        const [a, b] = await Promise.all([api('/explora/episodes'), api('/explora/topics')]);
        exEpisodes = (await a.json()).episodes || [];
        exTopics = (await b.json()).topics || [];
    } catch (_) {
        exEpisodes = null;
        document.getElementById('exList').innerHTML = '<p class="sb-empty">Greška pri učitavanju.</p>';
        return;
    }
    renderExplora();
}

function setExTab(t) {
    exTab = t;
    document.getElementById('tabEp').classList.toggle('active', t === 'ep');
    document.getElementById('tabTop').classList.toggle('active', t === 'top');
    renderExplora();
}

function fmtDate(iso) { if (!iso) return ''; const [y, m, d] = String(iso).split('-'); return `${+d}. ${+m}. ${y}.`; }

function askButton(q, mode) {
    return `<button type="button" class="ex-ask" data-ex-ask="${escapeAttr(q)}" data-ex-mode="${mode}"><svg class="i"><use href="#i-edit"/></svg>Pitaj o ovome</button>`;
}

function renderExplora() {
    if (!exEpisodes) return;
    const q = document.getElementById('exQ').value.trim().toLowerCase();
    const hit = (o) => !q || JSON.stringify(o).toLowerCase().includes(q);
    const list = document.getElementById('exList');
    const count = document.getElementById('exCount');
    if (exTab === 'ep') {
        const rows = exEpisodes.filter(hit);
        count.textContent = `${rows.length} od ${exEpisodes.length} emisija`;
        list.innerHTML = rows.map(e => {
            const title = String(e.title || '').replace(/-$/, '');
            const audio = /^https:\/\//.test(e.audio_url || '') ? `<audio controls preload="none" src="${escapeAttr(e.audio_url)}"></audio>` : '';
            return `<details class="ex-card">
                <summary>
                    <div class="ex-t">${escapeHtml(title)}</div>
                    <div class="ex-meta">${fmtDate(e.air_date)}${e.duration_seconds ? ' · ' + Math.round(e.duration_seconds / 60) + ' min' : ''}</div>
                    ${e.summary_short ? `<div class="ex-short">${escapeHtml(e.summary_short)}</div>` : ''}
                    ${e.topics?.length ? `<div class="ex-chips">${e.topics.map(t => `<span class="ex-chip">${escapeHtml(t)}</span>`).join('')}</div>` : ''}
                </summary>
                <div class="ex-body">
                    <div class="prose">${e.summary_long ? formatMarkdown(e.summary_long) : '<p>Sažetak još nije napravljen.</p>'}</div>
                    ${e.key_quotes?.length ? '<h4>Citati</h4>' + e.key_quotes.map(c => `<blockquote>${escapeHtml(c)}</blockquote>`).join('') : ''}
                    ${audio}
                    ${askButton('Sažmi emisiju ' + (e.air_date ? fmtDate(e.air_date).replace(/ /g, '') : title), 'explora')}
                </div>
            </details>`;
        }).join('') || '<p class="sb-empty">Ništa ne odgovara pretrazi.</p>';
    } else {
        const rows = exTopics.filter(hit);
        count.textContent = exTopics.length ? `${rows.length} od ${exTopics.length} tema` : '';
        list.innerHTML = rows.map(t => `<details class="ex-card">
                <summary>
                    <div class="ex-t">${escapeHtml(t.title)}</div>
                    <div class="ex-meta">${Number(t.episode_count) || 0} emisija · ${Number(t.fact_count) || 0} izjava · ${fmtDate(t.first_date)} – ${fmtDate(t.last_date)}</div>
                    ${t.keywords?.length ? `<div class="ex-chips">${t.keywords.map(k => `<span class="ex-chip">${escapeHtml(k)}</span>`).join('')}</div>` : ''}
                </summary>
                <div class="ex-body"><div class="prose">${formatMarkdown(t.card || '')}</div>${askButton('Što misliš o temi: ' + t.title + '?', 'korado')}</div>
            </details>`).join('') || '<p class="sb-empty">Teme još nisu izgrađene.</p>';
    }
}

// "Pitaj o ovome": novi razgovor s upisanim pitanjem; korisnik ga sam pošalje.
function askFromExplora(q, mode) {
    location.href = `/chat.html?mode=${mode === 'explora' ? 'explora' : 'korado'}&q=${encodeURIComponent(q)}`;
}
