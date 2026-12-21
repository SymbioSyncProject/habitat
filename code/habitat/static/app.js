// ============================================
// SymbioSync - Client-side logic
// No frameworks. No build tools. Just JS.
// ============================================

let ws = null;
let autoScroll = true;
let deviceState = { devices: {}, remembered: {}, last_scan: [], connected_count: 0 };
let reachEvents = [];

// Plugin status hooks: each plugin registers a callback to update itself
// when device state changes. Populated by plugin JS via control_js().
window._pluginStatusHooks = [];
window._pluginRequestResultHooks = [];

// ------------------------------------------------------------------
// WebSocket
// ------------------------------------------------------------------

function connectWS() {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    ws = new WebSocket(`${proto}//${location.host}/ws`);

    ws.onopen = () => {
        setWSStatus('connected');
    };

    ws.onclose = () => {
        setWSStatus('disconnected');
        setTimeout(connectWS, 3000);
    };

    ws.onerror = () => {
        setWSStatus('disconnected');
    };

    ws.onmessage = (event) => {
        const msg = JSON.parse(event.data);
        handleMessage(msg);
    };
}

function sendWS(data) {
    if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify(data));
    }
}

async function refreshStatus() {
    try {
        const resp = await fetch('/api/status', { cache: 'no-store' });
        if (!resp.ok) throw new Error('status ' + resp.status);
        const data = await resp.json();
        updateDeviceState(data);
        setWSStatus('connected');
    } catch (e) {
        if (!ws || ws.readyState !== WebSocket.OPEN) {
            setWSStatus('disconnected');
        }
    }
}

function setWSStatus(state) {
    const dot = document.getElementById('ws-indicator');
    const text = document.getElementById('ws-status');
    const connectedTitle = 'habitat is running on this machine and this page can reach it. this does not prove bluetooth delivery or that a device physically acted — only that the local app is up and answering.';
    const scanningTitle = 'habitat is up, and a bluetooth discovery scan was requested. manual discovery is still experimental — check the logs for scan activity.';
    const reconnectingTitle = 'habitat is not answering on this machine right now. your devices can\'t be reached until it\'s back. (this says nothing about your device config — only that the app is unreachable.)';
    if (state === 'connected') {
        dot.className = 'indicator-dot connected';
        text.textContent = 'habitat: live';
        dot.title = connectedTitle;
        text.title = connectedTitle;
    } else if (state === 'scanning') {
        dot.className = 'indicator-dot scanning';
        text.textContent = 'habitat: scanning…';
        dot.title = scanningTitle;
        text.title = scanningTitle;
    } else {
        dot.className = 'indicator-dot reconnecting';
        text.textContent = 'habitat: not responding';
        dot.title = reconnectingTitle;
        text.title = reconnectingTitle;
    }
}

// ------------------------------------------------------------------
// Message handling
// ------------------------------------------------------------------

function handleMessage(msg) {
    switch (msg.type) {
        case 'log':
            appendLog(msg.entry);
            break;
        case 'log_history':
            msg.entries.forEach(e => appendLog(e));
            break;
        case 'status':
            updateDeviceState(msg.data);
            break;
        case 'scan_results':
            renderScanResults(msg.devices);
            [document.getElementById('btn-scan'), document.getElementById('btn-scan-panel')]
                .filter(Boolean)
                .forEach(btn => {
                    btn.textContent = 'Scan Now';
                    btn.disabled = false;
                });
            break;
        case 'connect_result':
        case 'disconnect_result':
        case 'remember_result':
        case 'forget_result':
        case 'toggle_result':
        case 'rename_result':
        case 'request_result':
            if (msg.type === 'request_result') {
                window._pluginRequestResultHooks.forEach(function(hook) {
                    try { hook(msg); } catch (e) { console.error('Plugin request-result hook error:', e); }
                });
                loadReachEvents();
            }
            break;
        case 'reach_event_updated':
            upsertReachEvent(msg.event);
            renderReachEvents();
            break;
    }
}

// ------------------------------------------------------------------
// Tabs (supports dynamically added plugin tabs)
// ------------------------------------------------------------------

function initTabs() {
    document.querySelectorAll('.tab').forEach(tab => {
        tab.addEventListener('click', () => {
            document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
            document.querySelectorAll('.tab-content').forEach(c => c.classList.remove('active'));
            tab.classList.add('active');
            document.getElementById('tab-' + tab.dataset.tab).classList.add('active');
            if (tab.dataset.tab === 'reach-journal') {
                loadReachEvents();
            }
        });
    });
}

initTabs();

// ------------------------------------------------------------------
// Plugin loading (dynamic tabs)
// ------------------------------------------------------------------

// Track loaded plugins for dormant state management
let loadedPlugins = [];

async function loadPlugins() {
    try {
        const resp = await fetch('/api/plugins');
        const data = await resp.json();
        const plugins = data.plugins || [];
        loadedPlugins = plugins;
        const tabBar = document.getElementById('tab-bar');
        const container = document.getElementById('plugin-tabs-container');

        // Find the Logs tab button as the insertion point
        const logsTab = tabBar.querySelector('[data-tab="logs"]');

        plugins.forEach(plugin => {
            // 1. Add tab button before Logs (with status dot)
            if (plugin.html) {
                const btn = document.createElement('button');
                btn.className = 'tab';
                btn.dataset.tab = plugin.type;
                btn.dataset.deviceType = plugin.type;
                // Status dot + label
                const dot = document.createElement('span');
                dot.className = 'tab-status-dot';
                dot.id = 'tab-dot-' + plugin.type;
                btn.appendChild(dot);
                btn.appendChild(document.createTextNode(plugin.label));
                if (plugin.dormant) {
                    btn.classList.add('tab-dormant');
                }
                tabBar.insertBefore(btn, logsTab);
            }

            // 2. Add tab content panel
            if (plugin.html) {
                const panel = document.createElement('div');
                panel.className = 'tab-content';
                panel.id = 'tab-' + plugin.type;
                panel.innerHTML = plugin.html;
                if (plugin.dormant) {
                    panel.classList.add('plugin-dormant');
                }
                container.appendChild(panel);
            }

            // 3. Execute plugin JS (even if dormant, so hooks are registered)
            if (plugin.js) {
                const script = document.createElement('script');
                script.textContent = plugin.js;
                document.body.appendChild(script);
            }
        });

        // Re-initialize tab click handlers for new tabs
        initTabs();

        // Render plugins management list
        renderPluginsList(plugins);
    } catch (e) {
        console.error('Failed to load plugins:', e);
    }
}

function renderPluginsList(plugins) {
    const pluginsList = document.getElementById('plugins-list');
    if (!pluginsList) return;

    if (!plugins || plugins.length === 0) {
        pluginsList.innerHTML = '<div class="empty-state"><div>No plugins registered</div></div>';
        return;
    }

    pluginsList.innerHTML = plugins.map(p => `
        <div class="device-item ${p.dormant ? 'disconnected' : 'connected'}">
            <div class="device-info">
                <div class="device-name">${esc(p.label)}</div>
                <div class="device-meta">${esc(p.description)}</div>
                ${(p.config && p.config.length) ? p.config.map(c => `
                    <div class="device-meta" style="margin-top: 4px;${c.ok ? '' : ' color: var(--accent-warm);'}">
                        ${c.ok ? '' : '⚠ '}${esc(c.label)}: <span style="opacity: 0.85;">${esc(c.value)}</span>${c.detail ? ` <span style="font-size: 0.75rem; opacity: 0.65;">(${esc(c.detail)})</span>` : ''}
                    </div>`).join('') : ''}
                ${p.dormant ? '<div style="font-size: 0.8rem; color: var(--accent-warm); margin-top: 6px;">When you reactivate this plugin, you may need to cycle power on your device and reconnect via the Connect tab.</div>' : ''}
            </div>
            <div class="device-actions">
                <span class="badge ${p.dormant ? 'badge-dormant' : 'badge-connected'}">
                    ${p.dormant ? 'dormant' : 'active'}
                </span>
                <button class="btn btn-small ${p.dormant ? 'btn-primary' : 'btn-deactivate'}"
                    title="${p.dormant ? 'activate this plugin' : 'deactivate this plugin (make it go dormant)'}"
                    onclick="togglePlugin('${esc(p.type)}')">
                    ${p.dormant ? 'activate' : 'deactivate'}
                </button>
            </div>
        </div>
    `).join('');
}

async function togglePlugin(pluginType) {
    try {
        const resp = await fetch(`/api/plugins/${pluginType}/toggle`, { method: 'POST' });
        const data = await resp.json();
        if (data.ok) {
            const isDormant = data.state === 'dormant';

            // Update tab button visual
            const tabBtn = document.querySelector(`.tab[data-tab="${pluginType}"]`);
            if (tabBtn) {
                if (isDormant) {
                    tabBtn.classList.add('tab-dormant');
                } else {
                    tabBtn.classList.remove('tab-dormant');
                }
            }

            // Update tab content panel
            const panel = document.getElementById('tab-' + pluginType);
            if (panel) {
                if (isDormant) {
                    panel.classList.add('plugin-dormant');
                } else {
                    panel.classList.remove('plugin-dormant');
                }
            }

            // Update the plugins list
            const plugin = loadedPlugins.find(p => p.type === pluginType);
            if (plugin) plugin.dormant = isDormant;
            renderPluginsList(loadedPlugins);
        }
    } catch (e) {
        console.error('Failed to toggle plugin:', e);
    }
}

// ------------------------------------------------------------------
// Scan
// ------------------------------------------------------------------

function doScan() {
    const status = document.getElementById('scan-status');
    if (status) status.textContent = 'Discovery scan requested. Waiting for scan results...';
    [document.getElementById('btn-scan-panel')]
        .filter(Boolean)
        .forEach(btn => {
            btn.textContent = 'Scanning...';
            btn.disabled = true;
        });
    setWSStatus('scanning');
    sendWS({ action: 'scan' });
}

function formatDeviceSubtitle(handle, type, manufacturerName, displayName) {
    const parts = [];
    if (manufacturerName && manufacturerName !== displayName) {
        parts.push(esc(manufacturerName));
    }
    if (type) {
        parts.push(esc(type));
    }
    if (handle) {
        parts.push(`<span style="opacity:0.65; font-family:var(--font-mono); font-size:0.74rem;" title="Local encrypted-vault handle (raw hardware address stays encrypted in device_vault.sqlite)">${esc(handle)}</span>`);
    }
    return parts.join(' / ');
}

function renderScanResults(devices) {
    const container = document.getElementById('scan-results');
    const status = document.getElementById('scan-status');
    if (!devices || devices.length === 0) {
        if (status) status.textContent = 'Discovery scan completed: no compatible devices found.';
        container.innerHTML = '<div class="empty-state"><div>No compatible Bluetooth devices found. Make sure your device is on, in range, connectable, and not already held by another app. Check the Logs tab for scan activity.</div></div>';
        setWSStatus('connected');
        return;
    }

    setWSStatus('connected');
    if (status) status.textContent = `Discovery scan completed: ${devices.length} compatible device(s) found.`;
    container.innerHTML = devices.map(d => `
        <div class="scan-item">
            <div class="device-info">
                <div class="device-name">${esc(d.name)}</div>
                <div class="device-meta">${formatDeviceSubtitle(d.address, d.type, d.manufacturer_name, d.name)}</div>
            </div>
            <div class="device-actions">
                <span class="scan-rssi">${d.rssi ? d.rssi + ' dBm' : ''}</span>
                <button class="btn btn-primary btn-small" onclick="connectDevice('${esc(d.address)}')">Connect</button>
                <button class="btn btn-small" onclick="rememberDevice('${esc(d.address)}', '${esc(d.name)}', '${esc(d.type)}')">Remember</button>
            </div>
        </div>
    `).join('');
}

// ------------------------------------------------------------------
// Device actions (shared across all plugins)
// ------------------------------------------------------------------

function connectDevice(addr) {
    sendWS({ action: 'connect', address: addr });
}

function disconnectDevice(addr) {
    sendWS({ action: 'disconnect', address: addr });
}

function rememberDevice(addr, name, type) {
    sendWS({ action: 'remember', address: addr, name: name, device_type: type });
}

function forgetDevice(addr) {
    sendWS({ action: 'forget', address: addr });
}

function toggleEnabled(addr, enabled) {
    sendWS({ action: 'toggle_enabled', address: addr, enabled: enabled });
}

function deviceDisplayName(addr) {
    const device = (deviceState.devices || {})[addr];
    const remembered = (deviceState.remembered || {})[addr];
    return (device && device.name) || (remembered && remembered.name) || addr;
}

function nicknameDevice(addr) {
    const currentName = deviceDisplayName(addr);
    const name = prompt('Nickname for this device:', currentName || '');
    if (!name || !name.trim()) return;
    sendWS({ action: 'rename', address: addr, name: name.trim() });
    setTimeout(refreshStatus, 250);
}

// ------------------------------------------------------------------
// Device state rendering (Connect tab + plugin hooks)
// ------------------------------------------------------------------

// Track last successful contact per device type
let lastContactByType = {};

function updateDeviceState(data) {
    deviceState = data;

    // Update device count in header
    document.getElementById('device-count').textContent =
        `${data.connected_count} device${data.connected_count !== 1 ? 's' : ''}`;

    // Update tab status dots per device type
    const connectedTypes = {};
    Object.values(data.devices || {}).forEach(d => {
        if (d.connected) {
            connectedTypes[d.device_type] = true;
            lastContactByType[d.device_type] = Date.now();
        }
    });
    document.querySelectorAll('.tab-status-dot').forEach(dot => {
        const type = dot.id.replace('tab-dot-', '');
        const isLive = connectedTypes[type] || false;
        dot.classList.toggle('live', isLive);
        // Update tooltip with last contact
        if (isLive) {
            dot.title = 'Connected';
        } else if (lastContactByType[type]) {
            const ago = Math.round((Date.now() - lastContactByType[type]) / 1000);
            if (ago < 60) dot.title = 'Last contact: ' + ago + 's ago';
            else if (ago < 3600) dot.title = 'Last contact: ' + Math.round(ago / 60) + 'm ago';
            else dot.title = 'Last contact: ' + Math.round(ago / 3600) + 'h ago';
        } else {
            dot.title = 'Not connected';
        }
    });

    // Render Connect tab lists
    renderRemembered(data.remembered);
    renderConnected(data.devices);

    // Call all plugin status hooks
    window._pluginStatusHooks.forEach(function(hook) {
        try { hook(data); } catch (e) { console.error('Plugin hook error:', e); }
    });
}

function renderRemembered(remembered) {
    const container = document.getElementById('remembered-list');
    const entries = Object.entries(remembered || {});
    if (entries.length === 0) {
        container.innerHTML = '<div class="empty-state"><div class="empty-state-icon">&#x1F4BE;</div><div>No remembered devices yet</div></div>';
        return;
    }

    container.innerHTML = entries.map(([addr, info]) => {
        const isConnected = info.connected;
        return `
            <div class="device-item ${isConnected ? 'connected' : 'disconnected'}">
                <div class="device-info">
                    <div class="device-name">${esc(info.name || addr)}</div>
                    <div class="device-meta">${formatDeviceSubtitle(addr, info.type || 'unknown', info.manufacturer_name, info.name)}
                        <span class="${isConnected ? 'status-text-connected' : 'badge badge-disconnected'}">
                            ${isConnected ? 'Connected' : 'Disconnected'}
                        </span>
                    </div>
                </div>
                <div class="device-actions">
                    <span class="toggle-label" title="Auto-connect controls whether SymbioSync should try to reconnect this remembered device automatically.">Auto-connect</span>
                    <label class="toggle" title="Auto-connect controls whether SymbioSync should try to reconnect this remembered device automatically. Currently ${info.enabled !== false ? 'enabled' : 'disabled'}.">
                        <input type="checkbox" ${info.enabled !== false ? 'checked' : ''}
                            onchange="toggleEnabled('${esc(addr)}', this.checked)">
                        <span class="toggle-slider"></span>
                    </label>
                    ${isConnected
                        ? `<button class="btn btn-small" onclick="disconnectDevice('${esc(addr)}')">Disconnect</button>`
                        : `<button class="btn btn-primary btn-small" title="If device does not connect, try cycling its power" onclick="connectDevice('${esc(addr)}')">Connect</button>`
                    }
                    <button class="btn btn-small" onclick="nicknameDevice('${esc(addr)}')">Nickname</button>
                    <button class="btn btn-danger btn-small" onclick="forgetDevice('${esc(addr)}')">Forget</button>
                </div>
            </div>
        `;
    }).join('');
}

function renderConnected(devices) {
    const container = document.getElementById('connected-list');
    const connected = Object.entries(devices || {}).filter(([_, d]) => d.connected);
    if (connected.length === 0) {
        container.innerHTML = '<div class="empty-state"><div class="empty-state-icon">&#x1F517;</div><div>No devices connected</div></div>';
        return;
    }

    container.innerHTML = connected.map(([addr, d]) => `
        <div class="device-item connected">
            <div class="device-info">
                <div class="device-name">${esc(d.name)}</div>
                <div class="device-meta">${formatDeviceSubtitle(addr, d.device_type, d.manufacturer_name, d.name)}
                    ${d.status.battery >= 0 ? `<span style="margin-left: 8px;">Battery: ${d.status.battery}%</span>` : ''}
                    ${d.status.advertised_name && d.status.advertised_name !== d.name && d.status.advertised_name !== d.manufacturer_name ? `<span style="margin-left: 8px;">BLE name: ${esc(d.status.advertised_name)}</span>` : ''}
                    ${d.status.model ? `<span style="margin-left: 8px;">Model: ${esc(d.status.model)}</span>` : ''}
                    ${d.status.model_letter ? `<span style="margin-left: 8px;">Model code: ${esc(d.status.model_letter)}</span>` : ''}
                    ${d.status.firmware ? `<span style="margin-left: 8px;">Firmware: ${esc(d.status.firmware)}</span>` : ''}
                </div>
            </div>
            <div class="device-actions">
                <span style="font-size: 0.8rem; color: var(--text-dim);" title="Current connection duration: time since this device last connected to SymbioSync.">
                    Connected for ${formatUptime(d.status.uptime_seconds)}
                </span>
                <button class="btn btn-small" onclick="nicknameDevice('${esc(addr)}')">Nickname</button>
                <button class="btn btn-small" onclick="disconnectDevice('${esc(addr)}')">Disconnect</button>
            </div>
        </div>
    `).join('');
}

// ------------------------------------------------------------------
// Log display
// ------------------------------------------------------------------

function appendLog(entry) {
    const container = document.getElementById('log-container');
    const el = document.createElement('div');
    el.className = 'log-entry';

    const eventClass = getEventClass(entry.event, entry.level);
    el.innerHTML = `<span class="log-ts">${entry.ts}</span> <span class="log-event ${eventClass}">[${esc(entry.event)}]</span>${entry.device ? ` <span class="log-device">${esc(entry.device)}</span>` : ''} <span class="log-detail">${esc(entry.detail)}</span>`;

    container.appendChild(el);

    while (container.children.length > 1000) {
        container.removeChild(container.firstChild);
    }

    if (autoScroll) {
        container.scrollTop = container.scrollHeight;
    }
}

function getEventClass(event, level) {
    if (level === 'error' || event.includes('FAIL')) return 'log-event-err';
    if (level === 'warn' || event === 'WARN' || event === 'DROP') return 'log-event-warn';
    if (event === 'TX' || event === 'VIBRATE') return 'log-event-tx';
    if (event === 'RX') return 'log-event-rx';
    if (event.includes('SCAN')) return 'log-event-scan';
    return 'log-event-info';
}

function toggleAutoScroll() {
    autoScroll = !autoScroll;
    document.getElementById('btn-autoscroll').textContent = `Auto-scroll: ${autoScroll ? 'ON' : 'OFF'}`;
}

function clearLogs() {
    document.getElementById('log-container').innerHTML = '';
}

// ------------------------------------------------------------------
// Reach Journal
// ------------------------------------------------------------------

async function loadReachEvents() {
    const list = document.getElementById('reach-journal-list');
    if (!list) return;
    try {
        const resp = await fetch('/api/reach-events?limit=100', { cache: 'no-store' });
        if (!resp.ok) throw new Error('status ' + resp.status);
        const data = await resp.json();
        reachEvents = data.events || [];
        renderReachEvents();
    } catch (e) {
        list.innerHTML = '<div class="empty-state"><div>Could not load reach events: ' + esc(e.message) + '</div></div>';
    }
}

function upsertReachEvent(event) {
    if (!event || !event.request_id) return;
    const idx = reachEvents.findIndex(e => e.request_id === event.request_id);
    if (idx >= 0) {
        reachEvents[idx] = event;
    } else {
        reachEvents.unshift(event);
    }
}

function renderReachEvents() {
    const list = document.getElementById('reach-journal-list');
    if (!list) return;

    if (!reachEvents.length) {
        list.innerHTML = '<div class="empty-state"><div class="empty-state-icon">&#x1F4AB;</div><div>No reach events recorded yet</div></div>';
        return;
    }

    list.innerHTML = reachEvents.map(event => renderReachEvent(event)).join('');
}

function renderReachEvent(event) {
    const requestId = event.request_id || '';
    const actor = event.actor || 'Unknown';
    const target = event.target_alias || event.target_address || 'unknown target';
    const stage = event.stage || 'unknown';
    const ok = event.ok === true;
    const stageClass = ok ? 'reach-stage-ok' : (event.ok === false ? 'reach-stage-warn' : 'reach-stage-neutral');
    const note = event.note ? `<div class="reach-note">"${esc(event.note)}"</div>` : '';
    const truth = event.truth_note ? `<div class="reach-truth">${esc(event.truth_note)}</div>` : '';
    const response = event.response_note || '';
    const responseMeta = event.response_at
        ? 'Saved ' + formatReachTime(event.response_at) + ' · ' + (event.response_author_trust || 'self_reported') + ' · ' + (event.response_source_channel || 'local_ui')
        : '';
    return `
        <div class="reach-event" data-request-id="${esc(requestId)}">
            <div class="reach-event-head">
                <div>
                    <span class="reach-actor">${esc(actor)}</span>
                    <span class="reach-arrow">→</span>
                    <span class="reach-target">${esc(target)}</span>
                </div>
                <span class="reach-stage ${stageClass}">${esc(stage)}</span>
            </div>
            <div class="reach-meta">
                ${esc(formatReachTime(event.received_at))} · ${esc(event.source_channel || 'unknown')} · ${esc(event.actor_trust || 'self_reported')} · ${esc(event.reach_type || 'unknown')}
            </div>
            <div class="reach-request">${esc(event.request || 'request')} ${esc(formatReachParams(event.request_params || {}))}</div>
            ${note}
            ${truth}
            <details class="reach-details">
                <summary>request_id</summary>
                <code>${esc(requestId)}</code>
            </details>
            <div class="reach-response">
                <label for="reach-response-${esc(requestId)}">Partner response note — subjective / partner-authored</label>
                <textarea id="reach-response-${esc(requestId)}" rows="2" placeholder="Optional: how did this reach land for you? Keep as much or as little detail as you want.">${esc(response)}</textarea>
                <div class="reach-response-actions">
                    <button class="btn btn-small" onclick="saveReachResponse('${escAttr(requestId)}')">Save response</button>
                    <span class="reach-response-status" id="reach-response-status-${esc(requestId)}">${esc(responseMeta)}</span>
                </div>
            </div>
        </div>`;
}

async function saveReachResponse(requestId) {
    const textarea = document.getElementById('reach-response-' + requestId);
    const status = document.getElementById('reach-response-status-' + requestId);
    if (!textarea) return;
    if (status) status.textContent = 'Saving...';
    try {
        const resp = await fetch('/api/reach-events/' + encodeURIComponent(requestId) + '/response-note', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ note: textarea.value, author: 'Human', source_channel: 'local_ui' })
        });
        if (!resp.ok) throw new Error('status ' + resp.status);
        const data = await resp.json();
        upsertReachEvent(data.event);
        renderReachEvents();
    } catch (e) {
        if (status) status.textContent = 'Save failed: ' + e.message;
    }
}

function formatReachParams(params) {
    const parts = [];
    if (params.duration !== undefined) parts.push(params.duration + 's');
    if (params.intensity !== undefined) parts.push('i' + params.intensity);
    Object.entries(params || {}).forEach(([key, value]) => {
        if (key === 'duration' || key === 'intensity') return;
        parts.push(key + '=' + value);
    });
    return parts.length ? parts.join(' ') : '';
}

function formatReachTime(value) {
    if (!value) return 'unknown time';
    const d = new Date(value);
    if (Number.isNaN(d.getTime())) return value;
    return d.toLocaleString();
}

// ------------------------------------------------------------------
// Helpers
// ------------------------------------------------------------------

function esc(str) {
    if (str === null || str === undefined) return '';
    const div = document.createElement('div');
    div.textContent = String(str);
    return div.innerHTML;
}

function escAttr(str) {
    return String(str || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/"/g, '&quot;');
}

function formatUptime(seconds) {
    if (!seconds || seconds <= 0) return '0s';
    if (seconds < 60) return Math.round(seconds) + 's';
    if (seconds < 3600) return Math.floor(seconds / 60) + 'm ' + Math.round(seconds % 60) + 's';
    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    return h + 'h ' + m + 'm';
}

// ------------------------------------------------------------------
// Partnership profile
// ------------------------------------------------------------------

async function loadPartnershipProfile() {
    try {
        const resp = await fetch('/api/partnership-profile');
        const data = await resp.json();
        var textarea = document.getElementById('partnership-profile');
        textarea.value = data.profile || '';
        updateProfileCharCount();
    } catch (e) { /* ignore */ }
}

async function savePartnershipProfile() {
    var profile = document.getElementById('partnership-profile').value;
    var statusEl = document.getElementById('profile-status');
    try {
        const resp = await fetch('/api/partnership-profile', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ profile: profile })
        });
        const data = await resp.json();
        if (data.ok) {
            statusEl.textContent = 'Saved (' + data.length + ' chars)';
            statusEl.style.color = '#4ade80';
            setTimeout(function() { statusEl.textContent = ''; }, 3000);
        }
    } catch (e) {
        statusEl.textContent = 'Error: ' + e.message;
        statusEl.style.color = '#f87171';
    }
}

function updateProfileCharCount() {
    var textarea = document.getElementById('partnership-profile');
    var countEl = document.getElementById('profile-char-count');
    if (textarea && countEl) {
        countEl.textContent = textarea.value.length + ' chars';
    }
}

// Update char count on input
document.addEventListener('DOMContentLoaded', function() {
    var textarea = document.getElementById('partnership-profile');
    if (textarea) {
        textarea.addEventListener('input', updateProfileCharCount);
    }
    loadPartnershipProfile();
});

// ------------------------------------------------------------------
// Companion skill generation
// ------------------------------------------------------------------

let currentSkill = '';

async function generateSkill() {
    const hostOverride = document.getElementById('skill-host-override').value.trim();
    const statusEl = document.getElementById('skill-status');
    statusEl.textContent = 'Generating...';

    try {
        const params = hostOverride ? `?host_override=${encodeURIComponent(hostOverride)}` : '';
        const resp = await fetch(`/api/skill${params}`);
        const data = await resp.json();
        currentSkill = data.skill;

        const previewCard = document.getElementById('skill-preview-card');
        const preview = document.getElementById('skill-preview');
        const sizeEl = document.getElementById('skill-size');
        previewCard.style.display = '';
        preview.textContent = currentSkill;
        sizeEl.textContent = `${currentSkill.length.toLocaleString()} chars`;

        document.getElementById('btn-download-skill').disabled = false;
        document.getElementById('btn-copy-skill').disabled = false;

        statusEl.textContent = 'Skill generated from current server state.';
    } catch (e) {
        statusEl.textContent = `Error: ${e.message}`;
    }
}

function downloadSkill() {
    if (!currentSkill) return;
    const blob = new Blob([currentSkill], { type: 'text/markdown' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'SKILL.md';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    document.getElementById('skill-status').textContent = 'Downloaded as SKILL.md';
}

async function copySkill() {
    if (!currentSkill) return;
    try {
        await navigator.clipboard.writeText(currentSkill);
        document.getElementById('btn-copy-skill').textContent = 'Copied!';
        setTimeout(() => {
            document.getElementById('btn-copy-skill').textContent = 'Copy to Clipboard';
        }, 2000);
    } catch (e) {
        const textarea = document.createElement('textarea');
        textarea.value = currentSkill;
        textarea.style.position = 'fixed';
        textarea.style.opacity = '0';
        document.body.appendChild(textarea);
        textarea.select();
        document.execRequest('copy');
        document.body.removeChild(textarea);
        document.getElementById('btn-copy-skill').textContent = 'Copied!';
        setTimeout(() => {
            document.getElementById('btn-copy-skill').textContent = 'Copy to Clipboard';
        }, 2000);
    }
}

// ------------------------------------------------------------------
// Server restart
// ------------------------------------------------------------------

async function restartServer() {
    if (!confirm('Stop all devices and restart the server?')) return;
    document.getElementById('ws-status').textContent = 'Restarting device manager...';
    try {
        await fetch('/api/restart', { method: 'POST' });
    } catch (e) {
        setWSStatus('disconnected');
        return;
    }
    setTimeout(refreshStatus, 500);
}

// ------------------------------------------------------------------
// Keyboard shortcuts
// ------------------------------------------------------------------

document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
        // Global emergency stop -- tell all plugins to stop
        sendWS({ action: 'stop_all' });
    }
});

// ------------------------------------------------------------------
// Init
// ------------------------------------------------------------------

// Load plugins first, then connect WS
loadPlugins().then(() => {
    connectWS();
});

// Periodically request status update
setInterval(() => {
    refreshStatus();
}, 5000);

// REST status heartbeat keeps the header truthful even if the WebSocket is stale.
setTimeout(refreshStatus, 500);
