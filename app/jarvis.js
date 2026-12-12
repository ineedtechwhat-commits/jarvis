/* ==========================================================================
   JARVIS LINK — connects the OMEGA X HUD to the real backend.
   Replaces the demo brain: real voice, real replies, real telemetry, real logs.
   ========================================================================== */
(function () {
  'use strict';

  window.JARVIS_REAL = true;              // tells patched HUD modules to stay idle
  const $ = (id) => document.getElementById(id);

  // ------------------------------------------------------------------ state
  let ws = null;
  let wsReady = false;
  let reconnectDelay = 800;
  let busy = false;
  let cfg = {};
  let lastMetrics = null;
  let liveLine = null;
  let liveText = '';

  let ttsEnabled = localStorage.getItem('jarvis_tts') !== '0';
  let voices = [];
  let speakQueue = null;

  // --------------------------------------------------------------- helpers
  const addLine = (type, text) => {
    if (typeof window._addVoiceLine === 'function') return window._addVoiceLine(type, text);
    const box = $('voice-transcript');
    if (!box) return;
    const div = document.createElement('div');
    div.className = `vt-line vt-${type}`;
    div.textContent = text;
    box.appendChild(div);
    while (box.children.length > 40) box.removeChild(box.firstChild);
    box.scrollTop = box.scrollHeight;
  };

  function addLog(level, msg) {
    const log = $('sys-log');
    if (!log) return;
    const ts = new Date().toTimeString().slice(0, 8);
    const line = document.createElement('div');
    line.className = `log-line log-${level}`;
    const tag = { info: 'INFO', ok: 'OK', ai: 'AI', warn: 'WARN', error: 'ERR' }[level] || 'INFO';
    line.innerHTML = `<span class="log-ts">${ts}</span><span class="log-lv">[${tag}]</span><span class="log-msg"></span>`;
    line.querySelector('.log-msg').textContent = msg;
    log.appendChild(line);
    while (log.children.length > 80) log.removeChild(log.firstChild);
    log.scrollTop = log.scrollHeight;
  }

  function setState(state) {
    if (window.JARVIS && JARVIS.aiState === state) return;   // avoid log spam
    if (typeof window.setAIState === 'function') window.setAIState(state);
  }

  function shortModel(name) {
    if (!name) return 'LOCAL CORE';
    return name.split('/').pop().split(':')[0].slice(0, 22).toUpperCase();
  }

  // ------------------------------------------------------------ link status
  function setLink(online) {
    wsReady = online;
    const item = $('link-status');
    if (!item) return;
    const dot = item.querySelector('.tb-dot');
    const label = item.querySelector('span');
    if (dot) {
      dot.className = 'tb-dot ' + (online ? 'green' : 'orange pulse');
    }
    if (label) label.textContent = online ? 'LINK: ONLINE' : 'LINK: OFFLINE';
  }

  function buildChip() {
    const center = document.querySelector('.tb-center');
    if (!center || $('link-status')) return;
    const item = document.createElement('div');
    item.className = 'tb-status-item';
    item.id = 'link-status';
    item.innerHTML = '<div class="tb-dot orange pulse"></div><span>LINK: OFFLINE</span>';
    center.appendChild(item);
  }

  // ---------------------------------------------------------------- connect
  function connect() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    try {
      ws = new WebSocket(`${proto}://${location.host}/ws`);
    } catch (e) {
      setTimeout(connect, 2000);
      return;
    }

    ws.onopen = () => {
      reconnectDelay = 800;
      setLink(true);
      addLog('ok', 'Uplink established — backend online');
      if (JARVIS.aiState === 'IDLE') setState('IDLE');
    };

    ws.onclose = () => {
      setLink(false);
      addLog('warn', 'Uplink lost — retrying');
      setTimeout(connect, reconnectDelay);
      reconnectDelay = Math.min(8000, reconnectDelay * 1.6);
    };

    ws.onerror = () => { try { ws.close(); } catch (e) {} };

    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      handle(msg);
    };
  }

  function send(obj) {
    if (!wsReady || !ws) return false;
    ws.send(JSON.stringify(obj));
    return true;
  }

  // --------------------------------------------------------------- messages
  function handle(msg) {
    switch (msg.type) {
      case 'hello':
        cfg = msg.config || {};
        applyConfig();
        break;

      case 'state':
        if (msg.state) setState(msg.state);
        break;

      case 'assistant_delta':
        if (!liveLine) {
          liveLine = document.createElement('div');
          liveLine.className = 'vt-line vt-ai';
          liveText = '';
          $('voice-transcript').appendChild(liveLine);
        }
        liveText += msg.text || '';
        liveLine.textContent = 'JARVIS ▶ ' + liveText;
        liveLine.scrollIntoView({ block: 'nearest' });
        break;

      case 'assistant_final': {
        const text = (msg.text || '').trim();
        if (liveLine) {
          liveLine.textContent = 'JARVIS ▶ ' + text;
          liveLine = null;
        } else {
          addLine('ai', 'JARVIS ▶ ' + text);
        }
        liveText = '';
        busy = false;
        if (text) {
          addLog('ai', 'Response delivered');
          speak(text);
        }
        break;
      }

      case 'tool_call':
        addLine('system', `⚙ EXECUTING · ${msg.name}`);
        break;

      case 'tool_result':
        break;   // the backend already streams a log line for each result

      case 'log':
        addLog(msg.level || 'info', msg.msg || '');
        break;

      case 'metrics':
        applyMetrics(msg);
        break;

      case 'confirm_request':
        askConfirm(msg);
        break;

      case 'notification':
        pushNotification(msg.title || 'JARVIS', msg.message || '');
        if (ttsEnabled) speak(`${msg.message || msg.title}`);
        break;

      case 'pong':
        break;
    }
  }

  function applyConfig() {
    const first = document.querySelector('.tb-center .tb-status-item span');
    if (first) first.textContent = cfg.llm_configured ? `AI: ${shortModel(cfg.llm_model)}` : 'AI: LOCAL CORE';
    if (!cfg.llm_configured) {
      addLog('warn', 'No LLM key configured — running local command router only');
    } else {
      addLog('ok', `Language core: ${cfg.llm_model}`);
    }
    if (cfg.assistant_name) document.title = `${cfg.assistant_name} — OMEGA X`;

    const transcript = $('voice-transcript');
    if (transcript) {
      transcript.innerHTML = '';
      addLine('system', '— UPLINK ESTABLISHED · CORE ONLINE —');
      addLine('ai', `JARVIS ▶ ${cfg.llm_configured ? 'All systems online' : 'Local core active, language core offline'}, ${cfg.user_name || 'Commander'}.`);
    }
  }

  // ------------------------------------------------------------- telemetry
  function applyMetrics(m) {
    lastMetrics = m;
    const set = (id, value) => { const el = $(id); if (el) el.textContent = value; };
    const bar = (id, pct) => { const el = $(id); if (el) el.style.width = Math.max(0, Math.min(100, pct)) + '%'; };

    set('cpu-pct', m.cpu + '%');
    set('gpu-pct', (m.gpu == null ? '--' : Math.round(m.gpu)) + '%');
    set('temp-val', (m.temp == null ? '--' : m.temp) + '°C');
    set('npu-val', m.disk + '%');
    bar('npu-bar', m.disk);
    set('ram-val', m.ram + '%');
    bar('ram-bar', m.ram);
    set('vram-val', m.swap + '%');
    bar('vram-bar', m.swap);
    const netTotal = (m.net_in || 0) + (m.net_out || 0);
    set('net-val', netTotal.toFixed(1) + ' Mb/s');
    bar('net-bar', Math.min(100, netTotal * 4));
    set('ci-val', m.load + '%');
    bar('ci-bar', m.load);

    set('tb-temp', (m.temp == null ? '--' : Math.round(m.temp)) + '°C');
    set('tb-nodes', String(m.cores));
    set('threat-count', '0');

    const procs = m.procs || [];
    const list = $('proc-list');
    if (list && procs.length) {
      list.innerHTML = procs.map((p) => {
        const pct = Math.max(2, Math.min(100, Math.round(p.cpu)));
        return `<div class="proc-item"><span class="proc-name">${escapeHtml(p.name)}</span>` +
          `<div class="proc-bar"><div class="proc-fill" style="width:${pct}%"></div></div>` +
          `<span class="proc-pct">${pct}%</span></div>`;
      }).join('');
    }

    updateTicker(m);
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function updateTicker(m) {
    const track = $('ticker-track');
    if (!track) return;
    const batt = m.battery ? `${m.battery.percent}%${m.battery.charging ? '⚡' : ''}` : 'N/A';
    const up = m.uptime || 0;
    const upStr = `${String(Math.floor(up / 3600)).padStart(2, '0')}:${String(Math.floor((up % 3600) / 60)).padStart(2, '0')}`;
    const items = [
      ['CPU', m.cpu + '%', m.cpu > 85],
      ['RAM', m.ram + '%', m.ram > 90],
      ['DISK', m.disk + '%', m.disk > 90],
      ['TEMP', (m.temp == null ? '--' : m.temp) + '°C', m.temp != null && m.temp > 80],
      ['GPU', (m.gpu == null ? '--' : Math.round(m.gpu) + '%')],
      ['NET IN', (m.net_in || 0).toFixed(1) + ' Mb/s'],
      ['NET OUT', (m.net_out || 0).toFixed(1) + ' Mb/s'],
      ['BATTERY', batt, m.battery ? m.battery.percent < 15 && !m.battery.charging : false],
      ['MACHINE UP', upStr],
      ['HOST', m.host || 'local'],
      ['CORES', String(m.cores || 0)],
      ['CORE', cfg.llm_configured ? shortModel(cfg.llm_model) : 'LOCAL'],
    ];

    // Build once so the CSS marquee animation is never restarted.
    if (track.children.length !== items.length * 2) {
      track.innerHTML = '';
      [...items, ...items].forEach(([label, val, warn]) => {
        const el = document.createElement('div');
        el.className = 'ticker-item';
        el.innerHTML = `${label}<span class="tv${warn ? ' warn' : ''}">${escapeHtml(val)}</span>`;
        track.appendChild(el);
      });
    }
    const values = track.querySelectorAll('.ticker-item .tv');
    items.forEach(([, val, warn], i) => {
      [0, 1].forEach((half) => {
        const el = values[half * items.length + i];
        if (!el) return;
        el.textContent = val;
        el.classList.toggle('warn', !!warn);
      });
    });
  }

  // ------------------------------------------------------------ confirm UI
  function askConfirm(req) {
    const overlay = document.createElement('div');
    overlay.style.cssText =
      'position:fixed;inset:0;z-index:99999;background:rgba(0,8,14,0.82);display:flex;' +
      'align-items:center;justify-content:center;backdrop-filter:blur(6px);font-family:var(--font-mono,monospace);';
    const card = document.createElement('div');
    card.style.cssText =
      'min-width:360px;max-width:560px;padding:22px 24px;border:1px solid rgba(255,150,0,0.55);' +
      'border-radius:8px;background:rgba(4,12,20,0.96);box-shadow:0 0 40px rgba(255,120,0,0.25);color:#e8f6ff;';
    const args = JSON.stringify(req.args || {});
    card.innerHTML =
      '<div style="color:#ff9a00;font-size:12px;letter-spacing:2px;margin-bottom:10px;">⚠ AUTHORIZATION REQUIRED</div>' +
      `<div style="font-size:14px;margin-bottom:8px;">JARVIS wants to run <b style="color:#ffd27a">${escapeHtml(req.tool)}</b></div>` +
      `<div style="font-size:11px;color:#8ab4d4;margin-bottom:6px;">${escapeHtml(req.reason || '')}</div>` +
      `<pre style="font-size:11px;color:#b9e9ff;background:rgba(0,245,255,0.05);border:1px solid rgba(0,245,255,0.12);` +
      `padding:10px;border-radius:4px;overflow:auto;max-height:160px;white-space:pre-wrap;">${escapeHtml(args)}</pre>` +
      '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:16px;">' +
      '<button id="jc-deny" style="background:transparent;border:1px solid rgba(255,60,80,0.5);color:#ff6680;padding:8px 18px;border-radius:4px;cursor:pointer;font-family:inherit;">DENY</button>' +
      '<button id="jc-allow" style="background:rgba(255,150,0,0.15);border:1px solid rgba(255,150,0,0.7);color:#ffb347;padding:8px 18px;border-radius:4px;cursor:pointer;font-family:inherit;">AUTHORIZE</button>' +
      '</div>';
    overlay.appendChild(card);
    document.body.appendChild(overlay);

    let done = false;
    const finish = (approved) => {
      if (done) return;
      done = true;
      overlay.remove();
      document.removeEventListener('keydown', onKey, true);
      send({ type: 'confirm_response', id: req.id, approved });
      addLog(approved ? 'ok' : 'warn', `${approved ? 'Authorized' : 'Denied'}: ${req.tool}`);
    };
    const onKey = (e) => {
      if (e.key === 'Escape') { e.stopPropagation(); finish(false); }
      if (e.key === 'Enter') { e.stopPropagation(); finish(true); }
    };
    $('jc-allow').onclick = () => finish(true);
    $('jc-deny').onclick = () => finish(false);
    document.addEventListener('keydown', onKey, true);
    $('jc-allow').focus();
  }

  // ---------------------------------------------------------------- speech
  function cleanForSpeech(text) {
    return text
      .replace(/```[\s\S]*?```/g, ' code block ')
      .replace(/`([^`]+)`/g, '$1')
      .replace(/[*_#>|~]/g, '')
      .replace(/https?:\/\/\S+/g, 'link')
      .replace(/\s+/g, ' ')
      .trim();
  }

  function pickVoice() {
    if (!voices.length) return null;
    const preferred = [
      'Google UK English Male', 'Microsoft Ryan', 'Microsoft George', 'Daniel',
      'Arthur', 'Oliver', 'Google UK English Female', 'Microsoft David',
    ];
    for (const name of preferred) {
      const v = voices.find((x) => x.name.toLowerCase().includes(name.toLowerCase()));
      if (v) return v;
    }
    return voices.find((v) => /en[-_]GB/i.test(v.lang)) || voices.find((v) => /^en/i.test(v.lang)) || voices[0];
  }

  let speakWatchdog = null;

  function speak(text) {
    if (!ttsEnabled || !('speechSynthesis' in window)) { setState('IDLE'); return; }
    const clean = cleanForSpeech(text);
    if (!clean) { setState('IDLE'); return; }
    try {
      window.speechSynthesis.cancel();
      clearTimeout(speakWatchdog);
      const u = new SpeechSynthesisUtterance(clean);
      const voice = pickVoice();
      if (voice) u.voice = voice;
      u.lang = voice ? voice.lang : 'en-GB';
      u.rate = 0.98;
      u.pitch = 0.9;
      u.volume = 1.0;
      u.onstart = () => setState('SPEAKING');
      u.onend = () => { clearTimeout(speakWatchdog); setState('IDLE'); };
      u.onerror = () => { clearTimeout(speakWatchdog); setState('IDLE'); };
      speakQueue = u;
      window.speechSynthesis.speak(u);
      // Some Linux/Brave setups never fire onend; don't get stuck in SPEAKING.
      const estimate = 4000 + clean.split(/\s+/).length * 420;
      speakWatchdog = setTimeout(() => {
        if (JARVIS.aiState === 'SPEAKING') setState('IDLE');
      }, estimate);
    } catch (e) {
      setState('IDLE');
    }
  }

  function stopSpeaking() {
    clearTimeout(speakWatchdog);
    try { window.speechSynthesis.cancel(); } catch (e) {}
  }

  function loadVoices() {
    if (!('speechSynthesis' in window)) return;
    voices = window.speechSynthesis.getVoices() || [];
    window.speechSynthesis.onvoiceschanged = () => { voices = window.speechSynthesis.getVoices() || []; };
  }

  // ------------------------------------------------------- browser mic (STT)
  let recognition = null;
  let recogActive = false;
  let recogFinal = '';
  let recogInterimLine = null;
  let wantServerSTT = false;

  function hasWebSpeech() {
    return !!(window.SpeechRecognition || window.webkitSpeechRecognition);
  }

  function setMicUI(active) {
    const btn = $('mic-btn');
    const status = $('mic-status');
    JARVIS.micActive = active;
    if (btn) btn.classList.toggle('active', active);
    if (status) {
      status.textContent = active ? '● LIVE' : '● STANDBY';
      status.style.color = active ? 'rgba(0,255,136,0.9)' : 'rgba(0,245,255,0.4)';
    }
    if (active) setState('LISTENING');
  }

  function startRecognition() {
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR) { startServerRecording(); return; }

    recognition = new SR();
    recognition.lang = 'en-US';
    recognition.interimResults = true;
    recognition.continuous = false;
    recognition.maxAlternatives = 1;
    recogFinal = '';

    recognition.onstart = () => {
      recogActive = true;
      setMicUI(true);
      addLine('system', '— LISTENING · SPEAK NOW —');
      addLog('info', 'Voice capture active');
    };

    recognition.onresult = (event) => {
      let interim = '';
      for (let i = event.resultIndex; i < event.results.length; i++) {
        const res = event.results[i];
        if (res.isFinal) recogFinal += res[0].transcript;
        else interim += res[0].transcript;
      }
      if (interim) {
        if (!recogInterimLine) {
          recogInterimLine = document.createElement('div');
          recogInterimLine.className = 'vt-line vt-user';
          recogInterimLine.style.opacity = '0.55';
          $('voice-transcript').appendChild(recogInterimLine);
        }
        recogInterimLine.textContent = '… ' + interim;
      }
    };

    recognition.onerror = (e) => {
      addLog('warn', 'Speech recognition error: ' + e.error);
      if (e.error === 'network' || e.error === 'service-not-allowed') {
        addLog('warn', 'Falling back to on-device transcription');
        wantServerSTT = true;
      }
    };

    recognition.onend = () => {
      recogActive = false;
      setMicUI(false);
      if (recogInterimLine) { recogInterimLine.remove(); recogInterimLine = null; }
      const text = recogFinal.trim();
      recogFinal = '';
      if (text) {
        sendText(text);
      } else if (wantServerSTT) {
        wantServerSTT = false;
        startServerRecording();
      } else {
        addLine('system', '— NO SPEECH DETECTED —');
        setState('IDLE');
      }
    };

    try {
      recognition.start();
    } catch (e) {
      addLog('warn', 'Could not start recognition: ' + e.message);
      startServerRecording();
    }
  }

  // --------------------------------------------- server-side Whisper fallback
  let mediaRecorder = null;
  let mediaStream = null;
  let chunks = [];

  async function startServerRecording() {
    try {
      mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (e) {
      addLog('error', 'Microphone permission denied');
      addLine('system', '— MICROPHONE UNAVAILABLE —');
      setState('IDLE');
      return;
    }
    chunks = [];
    mediaRecorder = new MediaRecorder(mediaStream, { mimeType: 'audio/webm' });
    mediaRecorder.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
    mediaRecorder.onstop = async () => {
      mediaStream.getTracks().forEach((t) => t.stop());
      setMicUI(false);
      setState('PROCESSING');
      addLine('system', '— TRANSCRIBING —');
      try {
        const form = new FormData();
        form.append('file', new Blob(chunks, { type: 'audio/webm' }), 'speech.webm');
        const res = await fetch('/api/stt', { method: 'POST', body: form });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || res.statusText);
        const text = (data.text || '').trim();
        if (text) sendText(text);
        else { addLine('system', '— NO SPEECH DETECTED —'); setState('IDLE'); }
      } catch (e) {
        addLog('error', 'Transcription failed: ' + e.message);
        addLine('system', '— TRANSCRIPTION UNAVAILABLE —');
        setState('IDLE');
      }
    };
    mediaRecorder.start();
    setMicUI(true);
    addLine('system', '— RECORDING · CLICK MIC TO STOP —');
    addLog('info', 'Recording audio for on-device transcription');
  }

  function stopServerRecording() {
    if (mediaRecorder && mediaRecorder.state !== 'inactive') mediaRecorder.stop();
  }

  // ------------------------------------------------------------- send text
  function sendText(text) {
    text = (text || '').trim();
    if (!text) return;
    if (!wsReady) {
      addLine('system', '— UPLINK OFFLINE · START THE BACKEND —');
      addLog('warn', 'Command dropped: backend not connected');
      setState('IDLE');
      return;
    }
    addLine('user', 'COMMANDER ▶ ' + text);
    addLog('info', 'Command: ' + text);
    busy = true;
    liveLine = null;
    liveText = '';
    setState('THINKING');
    send({ type: 'user_text', text });
  }

  // ------------------------------------------------------------- UI wiring
  function install() {
    buildChip();
    setLink(wsReady);

    // real log sink
    window.addLog = addLog;
    const sysLog = $('sys-log');
    if (sysLog) sysLog.innerHTML = '';
    addLog('ok', 'HUD online — canvases and telemetry ready');

    // relabel the decorative metric rows that now carry real values
    document.querySelectorAll('.mr-labels').forEach((row) => {
      const label = row.querySelector('span');
      if (!label) return;
      const t = label.textContent.trim();
      if (t === 'NEURAL PROCESSOR') label.textContent = 'DISK USAGE';
      if (t === 'GPU VRAM') label.textContent = 'SWAP USAGE';
      if (t === 'CONSCIOUSNESS INDEX') label.textContent = 'SYSTEM LOAD';
    });

    const input = $('voice-input');
    if (input) input.placeholder = 'Speak or type a command…';

    // "NODES" now reports CPU cores
    const nodesItem = $('tb-nodes') && $('tb-nodes').parentElement;
    if (nodesItem && nodesItem.childNodes[0]) nodesItem.childNodes[0].textContent = '🧠 CORES: ';

    const transcript = $('voice-transcript');
    if (transcript) transcript.innerHTML = '<div class="vt-line vt-system">— INITIALIZING UPLINK —</div>';

    // Send
    window.sendVoiceCmd = function () {
      const el = $('voice-input');
      if (!el || !el.value.trim()) return;
      const text = el.value.trim();
      el.value = '';
      sendText(text);
    };
    if (input) {
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); window.sendVoiceCmd(); }
      });
    }

    // Mic
    window.toggleMic = function () {
      if (window.speechSynthesis && window.speechSynthesis.speaking) {
        stopSpeaking();
        setState('IDLE');
      }
      if (recogActive) { try { recognition.stop(); } catch (e) {} return; }
      if (mediaRecorder && mediaRecorder.state === 'recording') { stopServerRecording(); return; }
      if (hasWebSpeech()) startRecognition();
      else startServerRecording();
    };

    // voice output toggle
    document.addEventListener('keydown', (e) => {
      if (e.target && e.target.tagName === 'INPUT') return;
      if (e.key === 'v' || e.key === 'V') {
        ttsEnabled = !ttsEnabled;
        localStorage.setItem('jarvis_tts', ttsEnabled ? '1' : '0');
        if (!ttsEnabled) stopSpeaking();
        addLog('info', 'Voice output ' + (ttsEnabled ? 'enabled' : 'muted'));
      }
    });

    // Ctrl+Shift+K clears conversation memory
    document.addEventListener('keydown', (e) => {
      if (e.ctrlKey && e.shiftKey && (e.key === 'K' || e.key === 'k')) {
        e.preventDefault();
        send({ type: 'clear_history' });
      }
    });

    loadVoices();
    setState('IDLE');
    addLog('ok', 'JARVIS link module initialized');
  }

  function pushNotification(title, message) {
    const container = $('notif-list');
    if (!container) return;
    const item = document.createElement('div');
    item.className = 'notif-item';
    item.innerHTML = `<div class="ni-icon">🔔</div><div><div class="ni-text"></div><div class="ni-time">${new Date().toTimeString().slice(0, 8)}</div></div>`;
    item.querySelector('.ni-text').textContent = `${title}: ${message}`;
    container.insertBefore(item, container.firstChild);
    while (container.children.length > 8) container.removeChild(container.lastChild);
  }

  // ----------------------------------------------------------- boot hookup
  const originalInit = window.initMainOS;
  window.initMainOS = function () {
    if (typeof originalInit === 'function') originalInit();
    install();
    connect();
  };

  // Safety net: if the boot sequence already finished before this file ran.
  if (window.JARVIS && window.JARVIS.booted) {
    setTimeout(() => { install(); connect(); }, 0);
  }
})();
