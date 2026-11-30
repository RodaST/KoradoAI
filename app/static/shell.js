// Korado · zajednička bočna traka za stranice izvan razgovora (Admin, Content Studio,
// Analitika). Ista struktura i stil kao u chat.html (chat.css .sb*), da cijela
// aplikacija izgleda kao jedna. Ubacuje se u <aside id="appSidebar">.
(function () {
    'use strict';
    const SPRITE = `<svg width="0" height="0" style="position:absolute" aria-hidden="true">
<symbol id="i-edit" viewBox="0 0 24 24"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 1 1 3 3L7 19l-4 1 1-4Z"/></symbol>
<symbol id="i-book" viewBox="0 0 24 24"><path d="M4 19.5V5a2 2 0 0 1 2-2h14v16H6a2 2 0 0 0-2 2Z"/><path d="M8 7h8M8 11h6"/></symbol>
<symbol id="i-upload" viewBox="0 0 24 24"><path d="M12 15V3m-5 5 5-5 5 5"/><path d="M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4"/></symbol>
<symbol id="i-gauge" viewBox="0 0 24 24"><path d="M12 14l4-4"/><path d="M3.3 19a10 10 0 1 1 17.4 0"/></symbol>
<symbol id="i-chart" viewBox="0 0 24 24"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></symbol>
<symbol id="i-logout" viewBox="0 0 24 24"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="m16 17 5-5-5-5M21 12H9"/></symbol>
</svg>`;

    const esc = (t) => { const d = document.createElement('div'); d.textContent = t ?? ''; return d.innerHTML; };
    const here = location.pathname;
    const row = (href, icon, label) =>
        `<a class="sb-row${here === href ? ' active' : ''}" href="${href}"><svg class="i"><use href="#i-${icon}"/></svg>${label}</a>`;

    function render(el) {
        el.classList.add('sb');
        el.innerHTML = `
        <div class="sb-top"><a class="sb-logo" href="/chat.html" title="Mali Korado"><svg class="mark" viewBox="0 0 32 32" aria-hidden="true"><g fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round" stroke-linecap="round"><path d="M16 15C16.8 9 21 4.5 26.5 5 30.2 5.4 30.2 10.5 27.4 13.2 24.6 15.8 20 16.2 16 15Z M16 17C19 16.6 23.8 17.2 25 20.8 26.1 24 23 27.3 20.2 25.8 17.7 24.5 16.3 20.6 16 17Z"/><path d="M16 15C16.8 9 21 4.5 26.5 5 30.2 5.4 30.2 10.5 27.4 13.2 24.6 15.8 20 16.2 16 15Z M16 17C19 16.6 23.8 17.2 25 20.8 26.1 24 23 27.3 20.2 25.8 17.7 24.5 16.3 20.6 16 17Z" transform="translate(32 0) scale(-1 1)"/><path d="M16 10.6v13"/><path d="M15.6 10.5c-.4-2.3-1.5-3.9-2.9-4.6M16.4 10.5c.4-2.3 1.5-3.9 2.9-4.6" stroke-width="1.1"/></g></svg></a></div>
        <nav class="sb-nav">
            ${row('/chat.html', 'edit', 'Novi razgovor')}
            <a class="sb-row" href="/chat.html#emisije"><svg class="i"><use href="#i-book"/></svg>Sve emisije i teme</a>
        </nav>
        <div class="sb-scroll">
            <nav class="sb-nav" style="padding:0">
                ${row('/ingest.html', 'upload', 'Content Studio')}
                ${row('/admin.html', 'gauge', 'Admin')}
                ${row('/analytics.html', 'chart', 'Analitika')}
            </nav>
            <div class="sb-h">Razgovori</div>
            <nav id="shellConvs"><p class="sb-empty">Učitavam…</p></nav>
        </div>
        <div class="sb-foot">
            <div class="menu" id="userMenu" role="menu">
                <button class="menu-item" type="button" id="shellLogout"><svg class="i"><use href="#i-logout"/></svg>Odjava</button>
            </div>
            <button class="me" type="button" id="meBtn" aria-haspopup="menu">
                <span class="avatar" id="avatar">K<span id="statusIndicator"></span></span>
                <span class="me-txt"><p id="userEmail">…</p><p id="statusText">Online</p></span>
            </button>
        </div>`;

        const menu = el.querySelector('#userMenu');
        el.querySelector('#meBtn').addEventListener('click', (e) => { e.stopPropagation(); menu.classList.toggle('open'); });
        document.addEventListener('click', (e) => { if (!e.target.closest('.menu')) menu.classList.remove('open'); });
        el.querySelector('#shellLogout').addEventListener('click', async () => {
            try { await fetch('/auth/logout', { method: 'POST', credentials: 'same-origin' }); } catch (_) {}
            location.href = '/login.html';
        });

        fetch('/auth/me', { credentials: 'same-origin' }).then((r) => (r.ok ? r.json() : null)).then((u) => {
            if (!u) return;
            const name = u.display_name || u.email || '';
            el.querySelector('#userEmail').textContent = name;
            const av = el.querySelector('#avatar');
            if (av.firstChild && av.firstChild.nodeType === Node.TEXT_NODE) av.firstChild.textContent = (name || 'K').trim().charAt(0).toUpperCase();
        }).catch(() => {});

        fetch('/conversations', { credentials: 'same-origin' }).then((r) => (r.ok ? r.json() : null)).then((d) => {
            const box = el.querySelector('#shellConvs');
            const list = (d && d.conversations) || [];
            box.innerHTML = list.length
                ? list.map((c) => `<a class="sb-item" href="/chat.html#c=${Number(c.id)}"><span class="t">${esc(c.title || 'Novi razgovor')}</span></a>`).join('')
                : '<p class="sb-empty">Još nema razgovora.</p>';
        }).catch(() => {});
    }

    // Synchronous: the script tag sits right after <aside id="appSidebar">, so the
    // page's own scripts below already find #statusIndicator / #statusText.
    // Admin pages are light-only (their content uses fixed light colours).
    document.documentElement.dataset.theme = 'light';

    // Jedan prozor: ove stranice žive u okviru unutar chat.html (#admin, #studio, #analitika).
    const HASH = { '/admin.html': '#admin', '/ingest.html': '#studio', '/analytics.html': '#analitika' };
    const embedded = window.top !== window;
    if (!embedded && HASH[here]) { location.replace('/chat.html' + HASH[here]); return; }

    document.body.insertAdjacentHTML('afterbegin', SPRITE);
    const el = document.getElementById('appSidebar');
    // Sidebar is still rendered (page scripts use #statusIndicator / #statusText), just hidden.
    if (el) { render(el); if (embedded) el.style.display = 'none'; }

    if (embedded) {
        try { window.top.postMessage({ korado: 'stranica', path: here }, location.origin); } catch (_) {}
        // Links out of the page (chat, other admin pages) change the whole app, not the frame.
        document.addEventListener('click', (e) => {
            const a = e.target.closest('a[href]');
            if (!a || a.target === '_blank') return;
            const url = new URL(a.href, location.href);
            if (url.origin !== location.origin) return;
            const dest = HASH[url.pathname] ? '/chat.html' + HASH[url.pathname]
                : url.pathname === '/chat.html' || url.pathname === '/' ? url.pathname + url.search + url.hash : null;
            if (dest) { e.preventDefault(); window.top.location.href = dest; }
        });
    }
})();
