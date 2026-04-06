// Korado AI - Modern ChatGPT-style UI
// Main JavaScript file

let conversationHistory = [];
let SESSION_ID = localStorage.getItem('korado_session_id');
if (!SESSION_ID) {
    SESSION_ID = crypto.randomUUID();
    localStorage.setItem('korado_session_id', SESSION_ID);
}

// Initialize on page load
document.addEventListener('DOMContentLoaded', () => {
    // Auto-resize textarea
    const textarea = document.getElementById('questionInput');
    if (textarea) {
        textarea.addEventListener('input', autoResize);
        textarea.addEventListener('keydown', handleKeyPress);
    }
    
    // Toggle sidebar on mobile
    const toggleBtn = document.getElementById('toggleSidebar');
    const sidebar = document.getElementById('sidebar');
    if (toggleBtn && sidebar) {
        toggleBtn.addEventListener('click', () => {
            sidebar.classList.toggle('-translate-x-full');
        });
    }
    
    // Check system health
    checkSystemHealth();
    setInterval(checkSystemHealth, 30000); // Every 30 seconds
});

function autoResize() {
    const textarea = document.getElementById('questionInput');
    textarea.style.height = 'auto';
    textarea.style.height = Math.min(textarea.scrollHeight, 150) + 'px';
}

function handleKeyPress(e) {
    if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        sendQuestion();
    }
}

function askSample(question) {
    document.getElementById('questionInput').value = question;
    sendQuestion();
}

async function sendQuestion() {
    const input = document.getElementById('questionInput');
    const question = input.value.trim();

    if (!question) return;

    input.value = '';
    autoResize();

    const chatContainer = document.getElementById('chatContainer');
    const welcomeScreen = document.getElementById('welcomeScreen');
    if (welcomeScreen) welcomeScreen.remove();

    addMessage(question, 'user');

    // Create streaming message bubble
    const msgId = 'msg-' + Date.now();
    const streamDiv = createStreamingBubble(msgId);
    chatContainer.appendChild(streamDiv);
    chatContainer.scrollTop = chatContainer.scrollHeight;

    const sendButton = document.getElementById('sendButton');
    sendButton.disabled = true;
    sendButton.classList.add('opacity-50', 'cursor-not-allowed');

    let fullAnswer = '';
    let sources = [];
    let confidence = '';
    let suggestions = [];

    try {
        const response = await fetch('/ask/stream', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ question, korado_only: true, session_id: SESSION_ID })
        });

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
                    if (ev.token) {
                        fullAnswer += ev.token;
                        contentEl.innerHTML = formatMarkdown(fullAnswer);
                        chatContainer.scrollTop = chatContainer.scrollHeight;
                    } else if (ev.sources !== undefined) {
                        sources = ev.sources || [];
                        confidence = ev.confidence || '';
                        suggestions = ev.suggestions || [];
                    } else if (ev.error) {
                        fullAnswer = 'Došlo je do greške: ' + ev.error;
                        contentEl.innerHTML = formatMarkdown(fullAnswer);
                    }
                } catch (_) {}
            }
        }

        // Finalize bubble with confidence, sources, suggestions
        finalizeStreamingBubble(msgId, fullAnswer, question, sources, confidence, suggestions);

        conversationHistory.push({ question, answer: fullAnswer, sources, confidence, timestamp: new Date().toISOString() });

    } catch (error) {
        console.error('Error:', error);
        const contentEl = document.getElementById(`${msgId}-content`);
        if (contentEl) contentEl.innerHTML = 'Došlo je do greške pri obradi vašeg pitanja. Molimo pokušajte ponovno.';
    } finally {
        sendButton.disabled = false;
        sendButton.classList.remove('opacity-50', 'cursor-not-allowed');
    }
}

function createStreamingBubble(msgId) {
    const div = document.createElement('div');
    div.id = msgId;
    div.className = 'chat-message ai-message px-4 py-3';
    div.innerHTML = `
        <div class="max-w-2xl mx-auto flex items-start gap-3">
            <div class="ai-avatar mt-0.5"><i class="fas fa-brain text-white text-xs"></i></div>
            <div class="flex-1 min-w-0">
                <p class="text-xs font-semibold text-gray-500 mb-1.5">Korado AI</p>
                <div id="${msgId}-content" class="ai-text">
                    <div class="flex gap-1 items-center h-5">
                        <div class="typing-dot"></div>
                        <div class="typing-dot"></div>
                        <div class="typing-dot"></div>
                    </div>
                </div>
            </div>
        </div>
    `;
    return div;
}

function finalizeStreamingBubble(msgId, answer, question, sources, confidence, suggestions) {
    messageStore[msgId] = { question, answer };
    const bubble = document.getElementById(msgId);
    if (!bubble) return;

    let confidenceBadge = '';
    if (confidence) {
        const cls = confidence.includes('jako') ? 'badge-high' : confidence.includes('slabo') ? 'badge-low' : 'badge-medium';
        confidenceBadge = `<div class="mt-2"><span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium ${cls}"><i class="fas fa-shield-alt"></i>${escapeHtml(confidence)}</span></div>`;
    }

    let sourcesHtml = '';
    if (sources && sources.length > 0) {
        sourcesHtml = `<div class="mt-3 flex flex-wrap gap-2">
            ${sources.map(s => `<a href="${escapeHtml(s.url)}" target="_blank" class="source-chip"><i class="fas fa-link"></i>${escapeHtml(s.title)}${s.hhmm ? ' · ' + s.hhmm : ''} <span class="opacity-60">${((s.score||0)*100).toFixed(0)}%</span></a>`).join('')}
        </div>`;
    }

    let suggestionsHtml = '';
    if (suggestions && suggestions.length > 0) {
        suggestionsHtml = `<div class="mt-3">
            <p class="text-xs text-gray-400 mb-2">Možeš me pitati:</p>
            <div class="flex flex-wrap gap-2">
                ${suggestions.map(s => `<button onclick="askSample(${JSON.stringify(s)})" class="suggestion-btn">${escapeHtml(s)}</button>`).join('')}
            </div>
        </div>`;
    }

    const contentEl = document.getElementById(`${msgId}-content`);
    if (contentEl) {
        contentEl.innerHTML = formatMarkdown(answer);
        // Insert after content inside the flex container
        const wrapper = contentEl.parentElement;
        if (wrapper) {
            wrapper.insertAdjacentHTML('beforeend', `
                ${confidenceBadge}
                ${sourcesHtml}
                ${suggestionsHtml}
                <div class="mt-2 flex items-center gap-0.5">
                    <button onclick="speakAnswer('${msgId}')" class="msg-action-btn" title="Slušaj"><i class="fas fa-volume-up"></i></button>
                    <button onclick="sendFeedback('${msgId}', 'up')" class="msg-action-btn" title="Dobar odgovor"><i class="fas fa-thumbs-up"></i></button>
                    <button onclick="sendFeedback('${msgId}', 'down')" class="msg-action-btn" title="Loš odgovor"><i class="fas fa-thumbs-down"></i></button>
                    <span id="${msgId}-feedback-status" class="text-xs text-gray-400 ml-1"></span>
                </div>
            `);
        }
    }

    const chatContainer = document.getElementById('chatContainer');
    chatContainer.scrollTop = chatContainer.scrollHeight;
}

// Map msgId -> {question, answer} for feedback/TTS
const messageStore = {};

function addMessage(content, role, sources = [], confidence = '', question = '') {
    const chatContainer = document.getElementById('chatContainer');
    const messageDiv = document.createElement('div');
    messageDiv.className = 'chat-message px-4 py-3';

    if (role === 'user') {
        messageDiv.innerHTML = `
            <div class="max-w-2xl mx-auto flex justify-end">
                <div class="user-bubble">${escapeHtml(content)}</div>
            </div>
        `;
    } else {
        const msgId = 'msg-' + Date.now();
        messageStore[msgId] = { question, answer: content };

        let confidenceBadge = '';
        if (confidence) {
            const cls = confidence.includes('jako') ? 'badge-high' : confidence.includes('slabo') ? 'badge-low' : 'badge-medium';
            confidenceBadge = `<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium ${cls}"><i class="fas fa-shield-alt"></i>${escapeHtml(confidence)}</span>`;
        }

        let sourcesHtml = '';
        if (sources && sources.length > 0) {
            sourcesHtml = `<div class="mt-3 flex flex-wrap gap-2">
                ${sources.map(s => `<a href="${escapeHtml(s.url)}" target="_blank" class="source-chip"><i class="fas fa-link"></i>${escapeHtml(s.title)}${s.hhmm ? ' · ' + s.hhmm : ''} <span class="opacity-60">${((s.score||0)*100).toFixed(0)}%</span></a>`).join('')}
            </div>`;
        }

        messageDiv.className = 'chat-message ai-message px-4 py-3';
        messageDiv.innerHTML = `
            <div class="max-w-2xl mx-auto flex items-start gap-3">
                <div class="ai-avatar mt-0.5"><i class="fas fa-brain text-white text-xs"></i></div>
                <div class="flex-1 min-w-0">
                    <p class="text-xs font-semibold text-gray-500 mb-1.5">Korado AI</p>
                    <div id="${msgId}-content" class="ai-text">${formatMarkdown(content)}</div>
                    ${confidenceBadge ? `<div class="mt-2">${confidenceBadge}</div>` : ''}
                    ${sourcesHtml}
                    <div class="mt-2 flex items-center gap-0.5">
                        <button onclick="speakAnswer('${msgId}')" class="msg-action-btn" title="Slušaj">
                            <i class="fas fa-volume-up"></i>
                        </button>
                        <button onclick="sendFeedback('${msgId}', 'up')" class="msg-action-btn" title="Dobar odgovor">
                            <i class="fas fa-thumbs-up"></i>
                        </button>
                        <button onclick="sendFeedback('${msgId}', 'down')" class="msg-action-btn" title="Loš odgovor">
                            <i class="fas fa-thumbs-down"></i>
                        </button>
                        <span id="${msgId}-feedback-status" class="text-xs text-gray-400 ml-1"></span>
                    </div>
                </div>
            </div>
        `;
    }

    chatContainer.appendChild(messageDiv);
    chatContainer.scrollTop = chatContainer.scrollHeight;
}

function addTypingIndicator() {
    const chatContainer = document.getElementById('chatContainer');
    const typingDiv = document.createElement('div');
    const typingId = 'typing-' + Date.now();
    typingDiv.id = typingId;
    typingDiv.className = 'chat-message px-4 py-3';
    typingDiv.innerHTML = `
        <div class="max-w-2xl mx-auto flex items-start gap-3">
            <div class="ai-avatar mt-0.5"><i class="fas fa-brain text-white text-xs"></i></div>
            <div class="flex gap-1 items-center h-6">
                <div class="typing-dot"></div>
                <div class="typing-dot"></div>
                <div class="typing-dot"></div>
            </div>
        </div>
    `;
    chatContainer.appendChild(typingDiv);
    chatContainer.scrollTop = chatContainer.scrollHeight;
    return typingId;
}

function removeTypingIndicator(typingId) {
    const typingDiv = document.getElementById(typingId);
    if (typingDiv) {
        typingDiv.remove();
    }
}

function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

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
    let inUl = false;

    const closeUl = () => { if (inUl) { out.push('</ul>'); inUl = false; } };

    for (let i = 0; i < lines.length; i++) {
        const raw = lines[i];
        const line = raw.trim();

        // H1
        if (/^# /.test(line)) {
            closeUl();
            out.push(`<h2 style="font-size:1.0625rem;font-weight:700;margin:18px 0 8px;color:#111827;">${inlineFormat(line.slice(2))}</h2>`);
        // H2
        } else if (/^## /.test(line)) {
            closeUl();
            out.push(`<h3 style="font-size:0.9375rem;font-weight:700;margin:14px 0 6px;color:#374151;border-bottom:1px solid #f0f0f0;padding-bottom:4px;">${inlineFormat(line.slice(3))}</h3>`);
        // H3
        } else if (/^### /.test(line)) {
            closeUl();
            out.push(`<h4 style="font-size:0.875rem;font-weight:600;margin:10px 0 4px;color:#4b5563;">${inlineFormat(line.slice(4))}</h4>`);
        // Bullet (- or * or •, with optional indent)
        } else if (/^[\s]*[-*•] /.test(raw)) {
            const indent = raw.match(/^(\s*)/)[1].length;
            const content = line.replace(/^[-*•] /, '');
            const ml = indent > 0 ? 'margin-left:1.25rem;' : '';
            if (!inUl) { out.push('<ul style="margin:6px 0;padding-left:1.25rem;list-style:disc;">'); inUl = true; }
            out.push(`<li style="margin:3px 0;${ml}">${inlineFormat(content)}</li>`);
        // Numbered list
        } else if (/^\d+\. /.test(line)) {
            closeUl();
            const content = line.replace(/^\d+\. /, '');
            out.push(`<p style="margin:4px 0;padding-left:1rem;">${inlineFormat(content)}</p>`);
        // Horizontal rule
        } else if (/^---+$/.test(line)) {
            closeUl();
            out.push('<hr style="border:none;border-top:1px solid #e5e7eb;margin:12px 0;">');
        // Empty line → paragraph break
        } else if (line === '') {
            closeUl();
            out.push('<div style="height:8px;"></div>');
        // Normal paragraph
        } else {
            closeUl();
            out.push(`<p style="margin:4px 0;line-height:1.7;">${inlineFormat(line)}</p>`);
        }
    }
    closeUl();

    let result = out.join('\n');

    // 3. Restore code blocks
    result = result.replace(/\x00CODE(\d+)\x00/g, (_, i) => {
        const code = codeBlocks[i].replace(/^```\w*\n?/, '').replace(/```$/, '');
        return `<pre style="background:#f3f4f6;padding:10px 12px;border-radius:8px;overflow-x:auto;font-size:0.8125rem;margin:8px 0;"><code>${escapeHtml(code)}</code></pre>`;
    });

    return result;
}

function inlineFormat(text) {
    // Escape HTML first, then apply inline markdown
    let t = escapeHtml(text);
    t = t.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
    t = t.replace(/\*(.+?)\*/g, '<em>$1</em>');
    t = t.replace(/`(.+?)`/g, '<code style="background:#f3f4f6;padding:1px 5px;border-radius:4px;font-size:0.875em;">$1</code>');
    t = t.replace(/\[IZVOR (\d+)\]/g, '<span style="display:inline-flex;align-items:center;gap:3px;padding:1px 7px;border-radius:9999px;background:#eff6ff;color:#1d4ed8;font-size:0.75rem;font-weight:500;border:1px solid #bfdbfe;"><i class="fas fa-link" style="font-size:0.65rem;"></i>Izvor $1</span>');
    return t;
}

async function checkSystemHealth() {
    try {
        const response = await fetch('/health');
        const statusIndicator = document.getElementById('statusIndicator');
        const statusText = document.getElementById('statusText');
        
        if (response.ok) {
            statusIndicator.style.background = '#22c55e';
            statusText.textContent = 'Online';
        } else {
            statusIndicator.style.background = '#ef4444';
            statusText.textContent = 'Greška';
        }
    } catch (error) {
        const statusIndicator = document.getElementById('statusIndicator');
        const statusText = document.getElementById('statusText');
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

// Clear conversation
function clearConversation() {
    if (confirm('Želite li obrisati cijeli razgovor?')) {
        conversationHistory = [];
        location.reload();
    }
}

// TTS: send answer text to /tts and play the returned audio
async function speakAnswer(msgId) {
    const data = messageStore[msgId];
    if (!data) return;
    // Strip markdown-style formatting for cleaner speech
    const plainText = data.answer
        .replace(/\[IZVOR \d+\]/g, '')
        .replace(/\[ODGOVOR\]|\[DETALJI\]|\[SIGURNOST\]/g, '')
        .replace(/\*\*(.+?)\*\*/g, '$1')
        .replace(/\*(.+?)\*/g, '$1')
        .trim();
    try {
        const resp = await fetch(`/tts?text=${encodeURIComponent(plainText)}`, { method: 'POST' });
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

// Feedback: send thumbs up/down to /feedback
async function sendFeedback(msgId, rating) {
    const data = messageStore[msgId];
    if (!data) return;
    const statusEl = document.getElementById(`${msgId}-feedback-status`);
    try {
        await fetch('/feedback', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ question: data.question, answer: data.answer, rating }),
        });
        if (statusEl) statusEl.textContent = rating === 'up' ? '👍 Hvala!' : '👎 Bilježimo';
    } catch (e) {
        if (statusEl) statusEl.textContent = 'Greška';
    }
}
