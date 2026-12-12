/* ════════════════════════════════════════════════════════════════════════
   JARVIS — frontend core
   WebSocket agent link · holographic orb · voice · panels · palette
   ════════════════════════════════════════════════════════════════════════ */
'use strict';

/* ── tiny helpers ─────────────────────────────────────────────────────── */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const store = {
  get(key, fallback = null) {
    try { const v = localStorage.getItem('jarvis.' + key); return v === null ? fallback : v; }
    catch { return fallback; }
  },
  set(key, value) {
    try { localStorage.setItem('jarvis.' + key, String(value)); } catch { /* private mode */ }
  },
  del(key) { try { localStorage.removeItem('jarvis.' + key); } catch { /* ignore */ } },
};

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

function escapeAttr(s) { return escapeHtml(s).replace(/`/g, '&#96;'); }

function timeString(ts = Date.now()) {
  return new Date(ts).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

/* Minimal, safe markdown → HTML (no raw HTML ever passes through). */
function renderMarkdown(text) {
  const src = String(text || '');
  const blocks = [];
  let s = escapeHtml(src);

  s = s.replace(/```([\w+-]*)\n?([\s\S]*?)```/g, (_m, lang, code) => {
    blocks.push(`<pre><code data-lang="${escapeAttr(lang)}">${code.replace(/\n$/, '')}</code></pre>`);
    return `\u0000${blocks.length - 1}\u0000`;
  });

  s = s.replace(/`([^`\n]+)`/g, '<code>$1</code>');
  s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
    '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');

  const lines = s.split('\n');
  const out = [];
  let list = null;

  const flushList = () => {
    if (list) { out.push(`<${list.type}>${list.items.join('')}</${list.type}>`); list = null; }
  };

  for (const rawLine of lines) {
    const line = rawLine.trimEnd();
    const heading = /^(#{1,3})\s+(.*)$/.exec(line);
    const bullet = /^[-*]\s+(.*)$/.exec(line);
    const ordered = /^\d+[.)]\s+(.*)$/.exec(line);

    if (heading) {
      flushList();
      const level = heading[1].length;
      out.push(`<h${level}>${heading[2]}</h${level}>`);
    } else if (bullet || ordered) {
      const type = bullet ? 'ul' : 'ol';
      if (!list || list.type !== type) { flushList(); list = { type, items: [] }; }
      list.items.push(`<li>${(bullet || ordered)[1]}</li>`);
    } else if (!line.trim()) {
      flushList();
      out.push('');
    } else {
      flushList();
      out.push(line);
    }
  }
  flushList();

  // Group consecutive plain lines into paragraphs.
  const html = [];
  let para = [];
  const flushPara = () => {
    if (para.length) { html.push(`<p>${para.join('<br>')}</p>`); para = []; }
  };
  for (const line of out) {
    if (line === '' || /^<(ul|ol|h\d|pre)/.test(line)) { flushPara(); html.push(line); }
    else para.push(line);
  }
  flushPara();

  return html.join('').replace(/\u0000(\d+)\u0000/g, (_m, i) => blocks[Number(i)] || '');
}

/* ── session ──────────────────────────────────────────────────────────── */

let sessionId = store.get('session', '');
if (!sessionId) {
  sessionId = 'ui-' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36).slice(-4);
  store.set('session', sessionId);
}

/* ── app state ────────────────────────────────────────────────────────── */

const state = {
  cfg: {},
  aiState: 'IDLE',
  link: false,
  busy: false,
  metrics: null,
  logs: [],
  tools: [],
  facts: [],
  historyLoaded: false,
  paletteOpen: false,
  panelOpen: null,
  modalOpen: false,
};

/* ════════════════════════════════════════════════════════════════════════
   COLOR HELPERS
   ════════════════════════════════════════════════════════════════════════ */

function currentAccent() {
  return getComputedStyle(document.documentElement).getPropertyValue('--accent').trim() || '#3fe0cf';
}

function currentAccent2() {
  return getComputedStyle(document.documentElement).getPropertyValue('--accent2').trim() || '#7aa2ff';
}

function mixHex(a, b, t) {
  const norm = (hex) => {
    const h = String(hex || '').trim().replace('#', '');
    if (h.length === 3) return h.split('').map((c) => c + c).join('');
    return /^[0-9a-f]{6}$/i.test(h) ? h : '000000';
  };
  const pa = parseInt(norm(a), 16);
  const pb = parseInt(norm(b), 16);
  const k = clamp(t, 0, 1);
  const mix = (shift) => Math.round(((pa >> shift) & 255) * (1 - k) + ((pb >> shift) & 255) * k);
  const n = (mix(16) << 16) | (mix(8) << 8) | mix(0);
  return '#' + n.toString(16).padStart(6, '0');
}

/* ════════════════════════════════════════════════════════════════════════
   HOLOGRAPHIC ORB
   Powered by aura-fx (https://github.com/stas4000/aura-fx, MIT) — the
   vendored WebGL2 shader orb. It keeps one shared GL context and blits into
   the element's own canvas. If WebGL2 is unavailable we fall back to the
   hand-drawn 2D hologram below.
   ════════════════════════════════════════════════════════════════════════ */

const ORB_EFFECT = 'plasma-orb';

function createOrb(host) {
  const aura = window.Aura;
  const webgl2 = !!(aura && typeof aura.webgl2Supported === 'function' && aura.webgl2Supported());

  if (!webgl2) {
    const canvas = document.createElement('canvas');
    canvas.id = host.id;
    canvas.setAttribute('aria-hidden', 'true');
    host.replaceWith(canvas);
    return createFallbackOrb(canvas);
  }

  host.setAttribute('effect', ORB_EFFECT);
  host.setAttribute('seed', '3');
  host.setAttribute('speed', '1');
  window.__jarvisOrbMode = 'webgl';

  function applyPalette() {
    const accent = currentAccent();
    const accent2 = currentAccent2();
    host.setAttribute('color', accent);
    host.setAttribute('color2', accent2);
    host.setAttribute('color3', mixHex(accent, '#0b2740', 0.62));
  }
  applyPalette();

  let intensity = 0.8;
  let burst = 0;
  let reduced = false;
  let last = performance.now();

  function targetIntensity() {
    switch (state.aiState) {
      case 'LISTENING': return 0.95 + micLevel * 0.85;
      case 'THINKING': return 1.28;
      case 'PROCESSING': return 1.18;
      case 'SPEAKING': return 1.10;
      case 'WARNING': return 1.42;
      default: return 0.80;
    }
  }

  function frame(now) {
    const dt = Math.min(0.05, (now - last) / 1000) || 0.016;
    last = now;

    const isReduced = document.body.classList.contains('reduced-motion')
      || !!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    if (isReduced !== reduced) {
      reduced = isReduced;
      if (reduced) host.setAttribute('paused', '');
      else host.removeAttribute('paused');
    }

    burst = Math.max(0, burst - dt * 1.7);
    const target = targetIntensity() + burst;
    intensity += (target - intensity) * Math.min(1, dt * 4.4);
    if (typeof host.update === 'function') {
      host.update({ intensity: Math.round(intensity * 1000) / 1000 });
    }

    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);

  // The host ignores pointer input so it never blocks the interface, but the
  // shader still gets a feed for its parallax.
  let entered = false;
  window.addEventListener('pointermove', (event) => {
    if (!entered) {
      entered = true;
      host.dispatchEvent(new PointerEvent('pointerenter'));
    }
    host.dispatchEvent(new PointerEvent('pointermove', {
      clientX: event.clientX,
      clientY: event.clientY,
    }));
  }, { passive: true });

  return {
    setAccent() { applyPalette(); },
    pulse(strength = 1) { burst = Math.min(1.3, burst + strength * 0.55); },
    dispose() { /* lives for the page lifetime */ },
  };
}

function createFallbackOrb(canvas) {
  const ctx = canvas.getContext('2d');
  window.__jarvisOrbMode = ctx ? '2d' : 'none';
  if (!ctx) return { setAccent() { /* no drawing surface available */ }, pulse() {} };

  let accent = currentAccent();
  let dpr = 1, w = 0, h = 0;
  let energy = 0;

  function resize() {
    dpr = Math.min(2, window.devicePixelRatio || 1);
    const rect = canvas.getBoundingClientRect();
    const cw = rect.width || window.innerWidth;
    const ch = rect.height || window.innerHeight;
    const nw = Math.max(2, Math.round(cw * dpr));
    const nh = Math.max(2, Math.round(ch * dpr));
    if (nw === w && nh === h) return;
    w = canvas.width = nw;
    h = canvas.height = nh;
  }

  function frame(t) {
    resize();
    const target = state.aiState === 'LISTENING' ? 0.4 + micLevel * 0.7 : state.aiState === 'IDLE' ? 0.12 : 0.55;
    energy += (target - energy) * 0.05;
    ctx.clearRect(0, 0, w, h);
    const cx = w / 2, cy = h / 2, r = Math.min(w, h) * (0.28 + energy * 0.014);
    const time = t / 1000;

    const glow = ctx.createRadialGradient(cx, cy, r * 0.2, cx, cy, r * 1.55);
    glow.addColorStop(0, accent + '55');
    glow.addColorStop(0.55, accent + '18');
    glow.addColorStop(1, accent + '00');
    ctx.fillStyle = glow;
    ctx.beginPath(); ctx.arc(cx, cy, r * 1.55, 0, Math.PI * 2); ctx.fill();

    ctx.strokeStyle = accent + 'aa';
    ctx.lineWidth = 1.4 * dpr;
    for (let i = 0; i < 3; i++) {
      ctx.save();
      ctx.translate(cx, cy);
      ctx.rotate(time * (0.12 + i * 0.05) + i);
      ctx.scale(1, 0.28 + i * 0.12);
      ctx.beginPath(); ctx.arc(0, 0, r * (1.08 + i * 0.12), 0, Math.PI * 2); ctx.stroke();
      ctx.restore();
    }

    const core = ctx.createRadialGradient(cx - r * 0.3, cy - r * 0.3, r * 0.05, cx, cy, r);
    core.addColorStop(0, '#ffffff');
    core.addColorStop(0.35, accent + 'cc');
    core.addColorStop(1, accent + '22');
    ctx.fillStyle = core;
    ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2); ctx.fill();

    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
  return { setAccent(hex) { accent = hex; }, pulse() {} };
}

/* ════════════════════════════════════════════════════════════════════════
   VOICE
   ════════════════════════════════════════════════════════════════════════ */

let ttsEnabled = store.get('tts', '1') === '1';
let ttsRate = parseFloat(store.get('rate', '0.98')) || 0.98;
let ttsPitch = parseFloat(store.get('pitch', '0.9')) || 0.9;
let ttsVoiceName = store.get('voice', '');
let voices = [];
let ttsSpeaking = false;
let ttsWatchdog = null;

let micLevel = 0;
let meterCtx = null, meterStream = null, analyser = null, meterData = null;

let recognition = null;
let recActive = false;
let recFinal = '';
let wantWhisper = false;
let recError = '';

let recorder = null, recStream = null, recChunks = [];

function loadVoices() {
  if (!('speechSynthesis' in window)) return;
  voices = window.speechSynthesis.getVoices() || [];
}
window.speechSynthesis?.addEventListener?.('voiceschanged', () => {
  loadVoices();
  if (state.panelOpen === 'settings') renderSettings();
});

function pickVoice() {
  if (!voices.length) return null;
  if (ttsVoiceName) {
    const chosen = voices.find((v) => v.name === ttsVoiceName);
    if (chosen) return chosen;
  }
  const preferred = [
    'Google UK English Male', 'Microsoft Ryan', 'Microsoft George', 'Daniel',
    'Arthur', 'Oliver', 'Google UK English Female', 'Microsoft David',
  ];
  for (const name of preferred) {
    const v = voices.find((x) => x.name.toLowerCase().includes(name.toLowerCase()));
    if (v) return v;
  }
  return voices.find((v) => /en[-_]GB/i.test(v.lang)) ||
    voices.find((v) => /^en/i.test(v.lang)) || voices[0];
}

function cleanForSpeech(text) {
  return String(text)
    .replace(/```[\w+-]*\n?([\s\S]*?)```/g, ' $1 ')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/https?:\/\/\S+/g, 'link')
    .replace(/(^|\n)\s*[-•*]\s+/g, '$1')
    .replace(/\$\s+/g, ' ')
    .replace(/[\u2500-\u257f]/g, ' ')
    .replace(/[\u{1F000}-\u{1FAFF}\u2600-\u27BF\u2B00-\u2BFF\uFE0F]/gu, ' ')
    .replace(/\s*·\s*/g, ', ')
    .replace(/[*_#>|~]/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

let ttsAudio = null;          // single audio element, newest wins
let ttsObjectUrl = null;      // blob/MSE url backing ttsAudio
let ttsFetchCtrl = null;      // aborts a synthesis request that's no longer wanted

function ttsResetState() {
  ttsSpeaking = false;
  clearTimeout(ttsWatchdog);
  if (state.aiState === 'SPEAKING') applyState('IDLE');
}

function ttsDropAudio() {
  if (ttsAudio) {
    try { ttsAudio.pause(); } catch { /* ignore */ }
    try { ttsAudio.removeAttribute('src'); ttsAudio.load(); } catch { /* ignore */ }
  }
  ttsAudio = null;
  if (ttsObjectUrl) { try { URL.revokeObjectURL(ttsObjectUrl); } catch { /* ignore */ } ttsObjectUrl = null; }
}

/* Play a fish/mp3 response progressively via MediaSource: speech starts on
   the first bytes instead of after the whole clip is synthesized.
   Resolves true once playback finished, false if MSE bailed early. */
function playMSE(res) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (ok) => { if (!settled) { settled = true; resolve(!!ok); } };
    if (!window.MediaSource) { done(false); return; }
    try {
      const ms = new MediaSource();
      const objUrl = URL.createObjectURL(ms);
      ttsAudio = new Audio(objUrl);
      ttsObjectUrl = objUrl;
      ttsAudio.playbackRate = clamp(ttsRate, 0.5, 2);
      ttsAudio.onended = () => { if (ttsAudio) { ttsDropAudio(); ttsResetState(); } done(true); };
      ttsAudio.onerror = () => { if (ttsAudio) { ttsDropAudio(); ttsResetState(); } done(false); };
      ms.addEventListener('sourceopen', () => {
        let sb;
        try { sb = ms.addSourceBuffer('audio/mpeg'); } catch { done(false); return; }
        const queue = [];
        let eof = false, started = false;
        const pump = () => {
          if (sb.updating || !queue.length) {
            if (eof && ms.readyState === 'open') { try { ms.endOfStream(); } catch { /* ignore */ } }
            return;
          }
          try { sb.appendBuffer(queue.shift()); } catch { done(false); }
        };
        sb.addEventListener('updateend', pump);
        (async () => {
          try {
            const reader = res.body.getReader();
            for (;;) {
              const { done: d, value } = await reader.read();
              if (d) { eof = true; pump(); break; }
              queue.push(value);
              if (!started) {
                started = true;
                pump();
                ttsSpeaking = true;
                applyState('SPEAKING');
                clearTimeout(ttsWatchdog);
                ttsWatchdog = setTimeout(() => { if (ttsSpeaking) ttsResetState(); },
                  Math.min(150000, 6000 + 20)); // 6s default for typical reply
                ttsAudio.play().catch(() => { /* autoplay guard */ });
              } else pump();
            }
          } catch { /* aborted or connection lost */ if (ttsAudio) { ttsDropAudio(); ttsResetState(); } done(false); }
        })();
      });
    } catch { done(false); }
  });
}

async function playBlob(blob) {
  const audio = new Audio(URL.createObjectURL(blob));
  ttsAudio = audio;
  ttsObjectUrl = audio.src;
  audio.playbackRate = clamp(ttsRate, 0.5, 2);
  audio.onended = () => { if (ttsAudio === audio) { ttsDropAudio(); ttsResetState(); } };
  audio.onerror = () => { if (ttsAudio === audio) { ttsDropAudio(); ttsResetState(); } };
  await audio.play();
}

async function speak(text) {
  if (!ttsEnabled) return;
  const clean = cleanForSpeech(text);
  if (!clean) return;

  /* Newest utterance always wins. */
  if (ttsFetchCtrl) ttsFetchCtrl.abort();
  ttsDropAudio();
  const myCtrl = ttsFetchCtrl = new AbortController();
  applyState('SPEAKING');
  ttsSpeaking = true;
  // Watchdog contract: never wedge the HUD.
  clearTimeout(ttsWatchdog);
  ttsWatchdog = setTimeout(() => { if (ttsSpeaking) ttsResetState(); },
    Math.min(150000, 6000 + clean.split(/\s+/).length * 900));

  try {
    const res = await fetch('/api/tts', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: clean.slice(0, 1200) }),
      signal: myCtrl.signal,
    });
    if (res.ok) {
      const ctype = res.headers.get('content-type') || '';
      if (ctype.includes('mpeg') && window.MediaSource && MediaSource.isTypeSupported('audio/mpeg')) {
        if (await playMSE(res)) return;   // streamed — first words in ~0.5 s
        if (ttsFetchCtrl !== myCtrl) return;
        // MSE bailed before playing (rare) — refetch; server clip-cache is hot.
        const again = await fetch('/api/tts', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: clean.slice(0, 1200) }),
          signal: myCtrl.signal,
        });
        if (again.ok) { await playBlob(await again.blob()); return; }
      } else {
        await playBlob(await res.blob()); // Piper wav / generic
        return;
      }
    }
  } catch (err) {
    if (err && err.name === 'AbortError') return; // superseded by a newer utterance
  }
  if (ttsFetchCtrl !== myCtrl) return;

  /* Browser speechSynthesis fallback. */
  if (!('speechSynthesis' in window)) return;
  try {
    window.speechSynthesis.cancel();
    clearTimeout(ttsWatchdog);
    const utter = new SpeechSynthesisUtterance(clean.slice(0, 1200));
    const voice = pickVoice();
    if (voice) utter.voice = voice;
    utter.lang = voice ? voice.lang : 'en-GB';
    utter.rate = ttsRate;
    utter.pitch = ttsPitch;
    utter.volume = 1;
    utter.onstart = () => { ttsSpeaking = true; applyState('SPEAKING'); };
    utter.onend = () => { ttsSpeaking = false; clearTimeout(ttsWatchdog); applyState('IDLE'); };
    utter.onerror = () => { ttsSpeaking = false; clearTimeout(ttsWatchdog); applyState('IDLE'); };
    window.speechSynthesis.speak(utter);
    const estimate = 4000 + clean.split(/\s+/).length * 420;
    ttsWatchdog = setTimeout(() => {
      ttsSpeaking = false;
      if (state.aiState === 'SPEAKING') applyState('IDLE');
    }, Math.min(150000, estimate));
  } catch { /* TTS unavailable */ }
}

function stopSpeaking() {
  clearTimeout(ttsWatchdog);
  ttsSpeaking = false;
  if (ttsFetchCtrl) { try { ttsFetchCtrl.abort(); } catch { /* ignore */ } ttsFetchCtrl = null; }
  ttsDropAudio();
  try { window.speechSynthesis?.cancel(); } catch { /* ignore */ }
  if (state.aiState === 'SPEAKING') applyState('IDLE');
}

async function startMeter(existing) {
  if (meterCtx) return;
  try {
    meterStream = existing || await navigator.mediaDevices.getUserMedia({ audio: true });
    meterCtx = new (window.AudioContext || window.webkitAudioContext)();
    const source = meterCtx.createMediaStreamSource(meterStream);
    analyser = meterCtx.createAnalyser();
    analyser.fftSize = 512;
    analyser.smoothingTimeConstant = 0.75;
    source.connect(analyser);
    meterData = new Uint8Array(analyser.fftSize);
    const tick = () => {
      if (!analyser) return;
      analyser.getByteTimeDomainData(meterData);
      let sum = 0;
      for (let i = 0; i < meterData.length; i++) {
        const v = (meterData[i] - 128) / 128;
        sum += v * v;
      }
      micLevel = Math.min(1, Math.sqrt(sum / meterData.length) * 3.4);
      requestAnimationFrame(tick);
    };
    tick();
  } catch { /* mic meter is optional */ }
}

function stopMeter() {
  micLevel = 0;
  if (meterStream) { meterStream.getTracks().forEach((t) => t.stop()); meterStream = null; }
  if (meterCtx) { try { meterCtx.close(); } catch { /* ignore */ } meterCtx = null; }
  analyser = null;
  meterData = null;
}

function setMicUi(active) {
  $('#mic')?.classList.toggle('listening', active);
}

function beginListening() {
  stopSpeaking();
  recError = '';
  wantWhisper = false;
  setMicUi(true);
  applyState('LISTENING');
  showCaption('');
  startStreamSTT();
}

/* ── Live streaming STT — local whisper over /ws/stt ─────────────────────
   Mic → 16 kHz PCM-16 frames → server → partial transcripts while you're
   still talking → final on 1.2 s of quiet (or mic click). Falls back to
   browser SpeechRecognition, then to record-and-POST. */

let sttWS = null, sttCtx = null, sttProc = null, sttGain = null;
let sttStream = null;
let sttLastVoice = 0, sttHeard = false, sttStopped = false, sttIdleTimer = null;

async function startCapture() {
  try {
    sttStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 },
    });
  } catch {
    toast('Microphone blocked', 'Allow microphone access for this site in your browser.', 'error');
    finishListening();
    return false;
  }
  await startMeter(sttStream); // orb level rides the same stream — no second capture
  try {
    sttCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 16000 });
    if (sttCtx.sampleRate !== 16000) throw new Error('rate');
  } catch {
    try { sttCtx?.close(); } catch { /* ignore */ }
    sttCtx = new (window.AudioContext || window.webkitAudioContext)();
  }
  const ratio = sttCtx.sampleRate / 16000;
  const source = sttCtx.createMediaStreamSource(sttStream);
  sttProc = sttCtx.createScriptProcessor(2048, 1, 1);
  sttProc.onaudioprocess = (e) => {
    if (!sttWS || sttWS.readyState !== WebSocket.OPEN) return;
    const inp = e.inputBuffer.getChannelData(0);
    let out = inp;
    if (Math.abs(ratio - 1) > 0.001) { // context ran at native rate — resample
      const n = Math.floor(inp.length / ratio);
      out = new Float32Array(n);
      for (let i = 0; i < n; i++) {
        const pos = i * ratio, j = Math.floor(pos), frac = pos - j;
        const a = inp[j] || 0, b = inp[j + 1] || a;
        out[i] = a + (b - a) * frac;
      }
    }
    const pcm = new Int16Array(out.length);
    let sum = 0;
    for (let i = 0; i < out.length; i++) {
      const s = clamp(out[i], -1, 1);
      sum += s * s;
      pcm[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
    }
    const now = performance.now();
    if (sum / out.length > 0.0004) { sttLastVoice = now; sttHeard = true; }
    sttWS.send(pcm.buffer);
    // hands-free: once speech started, 1.2 s of quiet ends the utterance
    if (sttHeard && !sttStopped && now - sttLastVoice > 1200) {
      sttStopped = true;
      try { sttWS.send(JSON.stringify({ type: 'stop' })); } catch { /* ignore */ }
    }
  };
  sttGain = sttCtx.createGain();
  sttGain.gain.value = 0; // ScriptProcessor only ticks when wired to output
  sttProc.connect(sttGain);
  sttGain.connect(sttCtx.destination);
  return true;
}

function stopCapture() {
  clearTimeout(sttIdleTimer);
  sttIdleTimer = null;
  if (sttWS) {
    const s = sttWS; sttWS = null;
    s.onmessage = s.onerror = s.onclose = null;
    try { s.close(); } catch { /* ignore */ }
  }
  if (sttProc) { const p = sttProc; sttProc = null; p.onaudioprocess = null; try { p.disconnect(); } catch { /* ignore */ } }
  if (sttGain) { const g = sttGain; sttGain = null; try { g.disconnect(); } catch { /* ignore */ } }
  analyser = null; meterData = null; micLevel = 0;
  if (meterCtx) { const c = meterCtx; meterCtx = null; try { c.close(); } catch { /* ignore */ } }
  if (meterStream) { meterStream.getTracks().forEach((t) => t.stop()); meterStream = null; }
  sttCtx = null; sttStream = null;
}

async function startStreamSTT() {
  let wsOK = true;
  try {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    sttWS = new WebSocket(`${proto}://${location.host}/ws/stt`);
    sttWS.binaryType = 'arraybuffer';
  } catch { wsOK = false; }
  if (wsOK) {
    const opened = await new Promise((resolve) => {
      const s = sttWS;
      const timer = setTimeout(() => resolve(false), 2500);
      s.onopen = () => { clearTimeout(timer); resolve(true); };
      s.onerror = () => { clearTimeout(timer); resolve(false); };
      s.onclose = () => { clearTimeout(timer); resolve(false); };
    });
    if (!opened) { sttWS = null; wsOK = false; }
  }
  if (!wsOK) { streamSTTFallback(); return; }
  showCaption('listening — speak naturally, I follow in real time');
  if (!(await startCapture())) return;
  sttWS.onmessage = (event) => {
    let m; try { m = JSON.parse(event.data); } catch { return; }
    if (m.type === 'partial' && m.text) {
      showCaption(m.text); // live words as you speak
    } else if (m.type === 'final') {
      const text = (m.text || '').trim();
      stopCapture();
      showCaption('');
      setMicUi(false);
      if (text) sendText(text);
      else { toast('No speech', 'I could not make anything out.', 'warn'); applyState('IDLE'); }
    } else if (m.type === 'error') {
      toast('Transcription error', m.error || 'local STT failed', 'error');
    }
  };
  sttWS.onerror = () => { if (sttWS) { sttWS = null; stopCapture(); streamSTTFallback(); } };
  sttWS.onclose = () => { if (sttWS) { sttWS = null; stopCapture(); streamSTTFallback(); } };
  // never listen forever
  sttIdleTimer = setTimeout(() => {
    if (sttWS && !sttStopped) {
      sttStopped = true;
      try { sttWS.send(JSON.stringify({ type: 'stop' })); } catch { /* ignore */ }
    }
  }, 45000);
}

function streamSTTFallback() {
  showCaption('');
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (SR) { beginSR(); return; }
  startWhisper();
}

/* Browser SpeechRecognition — first fallback (needs Google reachability). */
function beginSR() {
  startMeter();
  try {
    recognition = new (window.SpeechRecognition || window.webkitSpeechRecognition)();
    recognition.lang = 'en-US';
    recognition.interimResults = true;
    recognition.continuous = false;
    recognition.maxAlternatives = 1;
    recFinal = '';

    recognition.onresult = (event) => {
      let interim = '';
      for (let i = event.resultIndex; i < event.results.length; i++) {
        const result = event.results[i];
        if (result.isFinal) recFinal += result[0].transcript;
        else interim += result[0].transcript;
      }
      if (interim) showCaption('… ' + interim.trim());
    };

    recognition.onerror = (event) => {
      recError = event.error || '';
      if (['network', 'service-not-allowed'].includes(recError)) {
        wantWhisper = true;
      } else if (recError === 'not-allowed') {
        toast('Microphone blocked', 'Allow microphone access for this site in your browser.', 'error');
      }
    };

    recognition.onend = () => {
      recActive = false;
      const text = recFinal.trim();
      recFinal = '';
      if (text) {
        sendText(text);
      } else if (wantWhisper) {
        wantWhisper = false;
        startWhisper();
        return;
      } else {
        finishListening(recError === 'no-speech' ? 'No speech detected' : '');
      }
    };

    recActive = true;
    recognition.start();
  } catch {
    recActive = false;
    startWhisper();
  }
}

function endListening() {
  if (sttWS) {
    sttStopped = true;
    try { sttWS.send(JSON.stringify({ type: 'stop' })); } catch { /* ignore */ }
    return;
  }
  if (recActive && recognition) {
    try { recognition.stop(); } catch { /* ignore */ }
    return;
  }
  if (recorder && recorder.state !== 'inactive') stopWhisper();
}

function finishListening(message) {
  setMicUi(false);
  stopMeter();
  if (message) showCaption('');
  applyState('IDLE');
}

async function startWhisper() {
  setMicUi(true);
  applyState('LISTENING');
  try {
    recStream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch {
    toast('Microphone blocked', 'Allow microphone access for this site in your browser.', 'error');
    finishListening();
    return;
  }
  startMeter(recStream);
  recChunks = [];
  let mime = '';
  for (const candidate of ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus']) {
    if (window.MediaRecorder?.isTypeSupported?.(candidate)) { mime = candidate; break; }
  }
  recorder = mime ? new MediaRecorder(recStream, { mimeType: mime }) : new MediaRecorder(recStream);
  recorder.ondataavailable = (event) => { if (event.data.size) recChunks.push(event.data); };
  recorder.onstop = async () => {
    if (recStream) { recStream.getTracks().forEach((t) => t.stop()); recStream = null; }
    setMicUi(false);
    stopMeter();
    const blob = new Blob(recChunks, { type: mime || 'audio/webm' });
    recChunks = [];
    if (!blob.size) { applyState('IDLE'); return; }
    applyState('PROCESSING');
    showCaption('transcribing locally…');
    try {
      const form = new FormData();
      form.append('file', new Blob([blob], { type: blob.type }), 'speech.webm');
      const res = await fetch('/api/stt', { method: 'POST', body: form });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || res.statusText);
      const text = (data.text || '').trim();
      showCaption('');
      if (text) sendText(text);
      else { toast('No speech', 'I could not make anything out.', 'warn'); applyState('IDLE'); }
    } catch (err) {
      showCaption('');
      toast('Transcription failed', err.message || 'Server STT unavailable.', 'error');
      applyState('IDLE');
    }
  };
  recorder.start();
  showCaption('recording — release or click the mic to stop');
  addLog('info', 'Recording audio for on-device transcription');
}

function stopWhisper() {
  try { recorder.stop(); } catch { /* ignore */ }
}

function toggleMic() {
  if (state.paletteOpen || state.modalOpen) return;
  if (window.speechSynthesis?.speaking) { stopSpeaking(); }
  if (sttWS) { endListening(); return; }
  if (recActive || (recorder && recorder.state !== 'inactive')) { endListening(); return; }
  beginListening();
}

/* ════════════════════════════════════════════════════════════════════════
   WEBSOCKET
   ════════════════════════════════════════════════════════════════════════ */

let ws = null;
let reconnectDelay = 700;
let pingTimer = null;

function connect() {
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  try {
    ws = new WebSocket(`${proto}://${location.host}/ws?session=${encodeURIComponent(sessionId)}`);
  } catch {
    setTimeout(connect, 1500);
    return;
  }

  ws.onopen = () => {
    state.link = true;
    reconnectDelay = 700;
    setLink(true);
    addLog('ok', 'Uplink established');
    clearInterval(pingTimer);
    pingTimer = setInterval(() => send({ type: 'ping' }), 25000);
  };

  ws.onclose = () => {
    state.link = false;
    state.busy = false;
    setLink(false);
    setBusy(false);
    clearInterval(pingTimer);
    setTimeout(connect, reconnectDelay);
    reconnectDelay = Math.min(8000, reconnectDelay * 1.65);
  };

  ws.onerror = () => { try { ws.close(); } catch { /* ignore */ } };

  ws.onmessage = (event) => {
    let message;
    try { message = JSON.parse(event.data); } catch { return; }
    handleMessage(message);
  };
}

function send(payload) {
  if (!ws || ws.readyState !== WebSocket.OPEN) return false;
  ws.send(JSON.stringify(payload));
  return true;
}

function setLink(online) {
  const chip = $('#link-chip');
  if (!chip) return;
  chip.classList.toggle('online', online);
  chip.classList.toggle('offline', !online);
  const label = chip.querySelector('span');
  if (label) label.textContent = online ? 'linked' : 'offline';
  $('#metric-chip')?.classList.toggle('stale', !online);
}

/* ════════════════════════════════════════════════════════════════════════
   MESSAGES / RENDERING
   ════════════════════════════════════════════════════════════════════════ */

const messagesEl = () => $('#messages');
const streams = new Map();   // sid -> { msg, body, buf } — parallel reply bubbles
const toolBoxes = new Map(); // sid -> { msg, box } — parallel tool-chip groups
let confirmQueue = [];       // risky dialogs shown one at a time

function scrollChat() {
  const box = messagesEl();
  if (box) box.scrollTop = box.scrollHeight;
}

function createMessage(role, text, opts = {}) {
  const box = messagesEl();
  if (!box) return null;

  const msg = document.createElement('div');
  msg.className = `msg ${role}`;

  const meta = document.createElement('div');
  meta.className = 'msg-meta';
  meta.textContent = role === 'user' ? (state.cfg.user_name || 'you') : 'JARVIS';
  if (opts.live) {
    const dot = document.createElement('span');
    dot.className = 'live-dot';
    meta.appendChild(dot);
  }

  const body = document.createElement('div');
  body.className = 'body';
  if (role === 'assistant' && !opts.streaming) body.innerHTML = renderMarkdown(text);
  else body.textContent = text || '';

  msg.appendChild(meta);
  msg.appendChild(body);

  if (opts.actions !== false && role === 'assistant' && !opts.streaming) {
    msg.appendChild(buildActions(text));
  }

  box.appendChild(msg);
  if (opts.animate !== false) scrollChat();
  layoutStage();
  return { msg, body, meta };
}

function buildActions(text) {
  const actions = document.createElement('div');
  actions.className = 'msg-actions';

  const copy = document.createElement('button');
  copy.textContent = 'copy';
  copy.onclick = async () => {
    try { await navigator.clipboard.writeText(text); toast('Copied', 'Reply copied to clipboard.'); }
    catch { toast('Copy failed', 'Clipboard unavailable.', 'warn'); }
  };

  const say = document.createElement('button');
  say.textContent = 'speak';
  say.onclick = () => speak(text);

  const retry = document.createElement('button');
  retry.textContent = 'again';
  retry.onclick = () => {
    const lastUser = [...$$('.msg.user .body')].pop();
    if (lastUser) sendText(lastUser.textContent || '');
  };

  actions.append(copy, say, retry);
  return actions;
}

function streamStart(sid) {
  const created = createMessage('assistant', '', { streaming: true, live: true });
  if (!created) return;
  created.msg.classList.add('streaming');
  streams.set(sid, { msg: created.msg, body: created.body, buf: '' });
}

function streamAppend(sid, chunk) {
  let s = streams.get(sid);
  if (!s) { streamStart(sid); s = streams.get(sid); }
  if (!s) return;
  s.buf += chunk;
  s.body.textContent = s.buf;
  showCaption(s.buf);
  const box = messagesEl();
  if (box && box.scrollHeight - box.scrollTop - box.clientHeight < 180) scrollChat();
}

function streamFinish(sid, text) {
  const s = streams.get(sid);
  const finalText = (text || (s ? s.buf : '')).trim();
  if (!s) {
    if (finalText) createMessage('assistant', finalText);
  } else {
    s.msg.classList.remove('streaming');
    s.body.innerHTML = renderMarkdown(finalText);
    const meta = s.msg.querySelector('.msg-meta');
    if (meta) {
      meta.textContent = 'JARVIS';
      const stamp = document.createElement('span');
      stamp.className = 'stamp';
      stamp.textContent = timeString();
      meta.appendChild(stamp);
    }
    s.msg.appendChild(buildActions(finalText));
    streams.delete(sid);
  }
  showCaption('');
  scrollChat();
}

function ensureToolBox(sid) {
  let entry = toolBoxes.get(sid);
  if (entry) return entry.box;
  const created = createMessage('assistant', '', { actions: false });
  if (!created) return null;
  created.meta.textContent = 'executing';
  created.msg.classList.add('tool-msg');
  const box = document.createElement('div');
  box.className = 'tools';
  created.msg.appendChild(box);
  toolBoxes.set(sid, { msg: created.msg, box });
  return box;
}

function addToolChip(name, args, tid, sid) {
  const box = ensureToolBox(sid);
  if (!box) return null;
  const chip = document.createElement('div');
  chip.className = 'tool-chip';
  chip.innerHTML = `<span class="status-dot"></span><span class="tool-name">${escapeHtml(name)}</span><span class="tool-result"></span>`;

  const detail = document.createElement('pre');
  detail.className = 'tool-detail';
  detail.hidden = true;
  const argText = args && Object.keys(args).length ? JSON.stringify(args, null, 2) : '';
  detail.textContent = argText ? `args ${argText}` : '';
  chip._detail = detail;
  chip._tid = tid || null;
  created_msg_append(box, detail);

  chip.addEventListener('click', () => {
    detail.hidden = !detail.hidden;
    if (!detail.hidden && !detail.textContent.trim()) detail.textContent = '(no details)';
  });

  box.appendChild(chip);
  scrollChat();
  return chip;
}

function finishToolChip(tid, name, result, sid) {
  // Prefer exact tid pairing (parallel-safe); fall back to name+box.
  const boxes = sid && toolBoxes.has(sid) ? [toolBoxes.get(sid).box] : [...toolBoxes.values()].map((e) => e.box);
  for (const box of boxes) {
    const chips = $$('.tool-chip', box);
    const chip = [...chips].reverse().find((c) =>
      (tid && c._tid === tid) ||
      (!tid && c.querySelector('.tool-name')?.textContent === name && !c.classList.contains('done')));
    if (chip) {
      chip.classList.add('done');
      const preview = String(result || '').trim().split('\n')[0]
        .replace(/[*`]/g, '')
        .replace(/^\s*[-•]\s+/, '')
        .slice(0, 80);
      const slot = chip.querySelector('.tool-result');
      if (slot) slot.textContent = preview ? ' · ' + preview : '';
      if (result && chip._detail) chip._detail.textContent = String(result).slice(0, 4000);
      return;
    }
  }
}

function created_msg_append(box, detail) {
  // detail lives on the group message, matching the original chip layout
  const group = box.closest('.msg') || box.parentElement;
  if (group) group.appendChild(detail);
}

/* ════════════════════════════════════════════════════════════════════════
   MESSAGE HANDLER
   ════════════════════════════════════════════════════════════════════════ */

function handleMessage(message) {
  switch (message.type) {
    case 'hello':
      state.cfg = message.config || {};
      applyConfig();
      break;

    case 'state':
      if (message.state) applyState(message.state);
      break;

    case 'assistant_delta':
      streamAppend(message.sid || 'main', message.text || '');
      setBusy(true);
      break;

    case 'assistant_final': {
      const text = (message.text || '').trim();
      streamFinish(message.sid || 'main', text);
      setBusy(streams.size > 0);
      if (text) {
        addLog('ai', text);
        speak(text);
        orb?.pulse(0.7);
      }
      break;
    }

    case 'tool_call':
      setBusy(true);
      addToolChip(message.name || 'tool', message.args || {}, message.tid, message.sid || 'main');
      addLog('info', `→ ${message.name}`);
      orb?.pulse(0.9);
      break;

    case 'tool_result':
      finishToolChip(message.tid, message.name || '', message.result || '', message.sid || 'main');
      orb?.pulse(0.4);
      break;

    case 'log':
      addLog(message.level || 'info', message.msg || '');
      break;

    case 'metrics':
      applyMetrics(message);
      break;

    case 'confirm_request':
      openConfirm(message);
      orb?.pulse(1.25);
      break;

    case 'notification':
      toast(message.title || 'JARVIS', message.message || '', 'ok', 7000);
      addLog('ok', `${message.title || 'JARVIS'}: ${message.message || ''}`);
      if (ttsEnabled) speak(`${message.message || message.title || ''}`);
      break;

    default:
      break;
  }
}

function applyConfig() {
  const cfg = state.cfg;
  const modelChip = $('#model-chip');
  if (modelChip) {
    if (cfg.llm_configured) {
      const short = String(cfg.llm_model || '').split('/').pop().split(':')[0];
      modelChip.textContent = short.slice(0, 26).toUpperCase();
      modelChip.classList.remove('local');
    } else {
      modelChip.textContent = 'LOCAL CORE';
      modelChip.classList.add('local');
    }
  }
  if (cfg.assistant_name) {
    document.title = cfg.assistant_name;
    const heading = $('.brand-text h1');
    if (heading) heading.textContent = cfg.assistant_name;
  }
  const sub = $('#brand-sub');
  if (sub && cfg.user_name) sub.textContent = `for ${cfg.user_name}`;

  if (!state.historyLoaded) {
    state.historyLoaded = true;
    loadHistory();
  }
  if (!cfg.llm_configured) {
    addLog('warn', 'No LLM key configured — local command router only');
    toast('Local core', 'No LLM key yet. Add one in .env for full conversation.', 'warn', 6000);
  } else {
    addLog('ok', `Language core: ${cfg.llm_model}`);
  }
  if (state.panelOpen === 'settings') renderSettings();
}

async function loadHistory() {
  try {
    const res = await fetch(`/api/history?session=${encodeURIComponent(sessionId)}`);
    const data = await res.json();
    const msgs = data.messages || [];
    if (!msgs.length) {
      createMessage('assistant',
        `Online, ${state.cfg.user_name || 'Commander'}. Ask me anything, or use the mic. ` +
        (state.cfg.llm_configured ? '' : 'Right now I am running on my local command core.'));
      return;
    }
    const box = messagesEl();
    if (box) box.innerHTML = '';
    for (const m of msgs) {
      if (m.role === 'user' || m.role === 'assistant') {
        createMessage(m.role, m.content, { animate: false });
      }
    }
    scrollChat();
  } catch { /* history is optional */ }
}

/* ════════════════════════════════════════════════════════════════════════
   STATE / TELEMETRY
   ════════════════════════════════════════════════════════════════════════ */

const STATE_COPY = {
  IDLE: ['standby', 'hold <kbd>space</kbd> to speak, or type below'],
  LISTENING: ['listening', 'speak now — release to send'],
  THINKING: ['thinking', 'reasoning about your request'],
  PROCESSING: ['executing', 'running tools on this machine'],
  SPEAKING: ['speaking', 'tap the mic to interrupt'],
  WARNING: ['authorization', 'confirmation required to continue'],
};

function applyState(next) {
  let name = String(next || 'IDLE').toUpperCase();
  if (name === 'IDLE' && ttsSpeaking) name = 'SPEAKING';
  state.aiState = name;
  document.body.dataset.aiState = name;
  const [label, sub] = STATE_COPY[name] || STATE_COPY.IDLE;
  const labelEl = $('#state-label');
  const subEl = $('#state-sub');
  if (labelEl) {
    labelEl.textContent = label;
    labelEl.classList.toggle('live', ['LISTENING', 'THINKING', 'PROCESSING', 'SPEAKING'].includes(name));
    labelEl.classList.toggle('warn', name === 'WARNING');
  }
  if (subEl) subEl.innerHTML = sub;
  const announcer = $('#announcer');
  if (announcer) announcer.textContent = `${label}. ${sub.replace(/<[^>]+>/g, '')}`;
}

function showCaption(text) {
  const caption = $('#caption');
  if (!caption) return;
  const clean = String(text || '').trim();
  caption.textContent = clean.slice(0, 420);
  caption.classList.toggle('show', !!clean);
}

function setBusy(busy) {
  state.busy = busy;
  const indicator = $('#busy-indicator');
  if (indicator) indicator.hidden = !busy;
  $('#composer')?.classList.toggle('working', busy);
  const send = $('#send');
  if (send) send.disabled = false;
}

function applyMetrics(m) {
  state.metrics = m;
  const set = (id, value) => { const el = $(id); if (el) el.textContent = value; };
  set('#m-cpu', `${m.cpu}%`);
  set('#m-ram', `${m.ram}%`);
  set('#m-temp', m.temp == null ? '--' : `${Math.round(m.temp)}°`);

  if (state.panelOpen === 'stats') renderStats();
}

function pctClass(pct) {
  if (pct >= 90) return 'crit';
  if (pct >= 75) return 'warn';
  return '';
}

function fmtUptime(sec) {
  const s = Math.max(0, Math.round(sec || 0));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${m}m`;
  return `${m}m`;
}

/* ════════════════════════════════════════════════════════════════════════
   LOG
   ════════════════════════════════════════════════════════════════════════ */

function addLog(level, msg) {
  const entry = { level: level || 'info', msg: String(msg || ''), ts: Date.now() };
  state.logs.push(entry);
  if (state.logs.length > 400) state.logs.shift();
  if (state.panelOpen === 'logs') renderLogs();
}

function renderLogs() {
  const body = $('#panel-body');
  if (!body) return;
  const rows = state.logs.slice(-250).map((entry) => (
    `<div class="log-line ${escapeAttr(entry.level)}">` +
    `<span class="t">${timeString(entry.ts)}</span>` +
    `<span class="lvl">${escapeHtml(entry.level)}</span>` +
    `<span class="msg">${escapeHtml(entry.msg)}</span></div>`
  )).join('');
  body.innerHTML = `<div class="log-list">${rows || '<div class="log-line"><span class="msg">no events yet</span></div>'}</div>`;
  body.scrollTop = body.scrollHeight;
}

/* ════════════════════════════════════════════════════════════════════════
   PANELS
   ════════════════════════════════════════════════════════════════════════ */

const PANELS = {
  stats: { eyebrow: 'telemetry', title: 'System', render: renderStats },
  tools: { eyebrow: 'capabilities', title: 'Tools', render: renderTools },
  memory: { eyebrow: 'persistent', title: 'Memory', render: renderMemory },
  logs: { eyebrow: 'events', title: 'Log', render: renderLogs },
  settings: { eyebrow: 'preferences', title: 'Settings', render: renderSettings },
};

function togglePanel(name) {
  if (state.panelOpen === name) closePanel();
  else openPanel(name);
}

function openPanel(name) {
  const panel = PANELS[name];
  if (!panel) return;
  state.panelOpen = name;
  $('#panel-eyebrow').textContent = panel.eyebrow;
  $('#panel-title').textContent = panel.title;
  $('#panel').classList.add('open');
  document.body.classList.add('panel-open');
  $('#panel').setAttribute('aria-hidden', 'false');
  $$('.rail button').forEach((b) => b.classList.toggle('active', b.dataset.panel === name));
  panel.render();
  if (name === 'tools' && !state.tools.length) loadTools();
  if (name === 'memory') loadFacts();
}

function closePanel() {
  state.panelOpen = null;
  document.body.classList.remove('panel-open');
  $('#panel')?.classList.remove('open');
  $('#panel')?.setAttribute('aria-hidden', 'true');
  $$('.rail button').forEach((b) => b.classList.remove('active'));
}

function statRow(label, value, pct, suffix = '%') {
  return (
    `<div class="stat-row"><div class="stat-top"><span>${escapeHtml(label)}</span>` +
    `<span class="v">${escapeHtml(String(value))}${pct == null ? '' : suffix}</span></div>` +
    (pct == null ? '' :
      `<div class="stat-track"><div class="stat-fill ${pctClass(pct)}" style="width:${clamp(pct, 0, 100)}%"></div></div>`) +
    `</div>`
  );
}

function renderStats() {
  const body = $('#panel-body');
  if (!body) return;
  const m = state.metrics;
  if (!m) { body.innerHTML = '<div class="notice">Waiting for telemetry…</div>'; return; }

  const procs = (m.procs || []).map((p) => (
    `<div class="proc"><span class="name">${escapeHtml(p.name)}</span>` +
    `<span class="bar"><i style="width:${clamp(p.cpu, 1, 100)}%"></i></span>` +
    `<span class="pct">${p.cpu.toFixed(1)}%</span></div>`
  )).join('');

  const batteryPct = m.battery ? m.battery.percent : null;

  body.innerHTML =
    `<div class="section">
      <div class="section-title">load</div>
      ${statRow('CPU', m.cpu, m.cpu)}
      ${statRow('Memory', m.ram, m.ram)}
      ${statRow('Swap', m.swap, m.swap)}
      ${statRow('Disk /', m.disk, m.disk)}
    </div>
    <div class="section">
      <div class="section-title">hardware</div>
      ${statRow('Temperature', m.temp == null ? 'n/a' : m.temp, m.temp == null ? null : clamp((m.temp - 30) * 1.6, 0, 100), '°C')}
      ${statRow('GPU', m.gpu == null ? 'n/a' : Math.round(m.gpu), m.gpu == null ? null : m.gpu)}
      ${statRow('System load', m.load, m.load)}
      ${statRow(m.battery?.charging ? 'Battery · charging' : 'Battery',
        batteryPct == null ? 'n/a' : batteryPct,
        batteryPct)}
    </div>
    <div class="section">
      <div class="section-title">network</div>
      <div class="kv-grid">
        <div class="kv"><span class="k">downlink</span><span class="v">${(m.net_in || 0).toFixed(1)} Mb/s</span></div>
        <div class="kv"><span class="k">uplink</span><span class="v">${(m.net_out || 0).toFixed(1)} Mb/s</span></div>
        <div class="kv"><span class="k">uptime</span><span class="v">${fmtUptime(m.uptime)}</span></div>
        <div class="kv"><span class="k">cores</span><span class="v">${m.cores}</span></div>
        <div class="kv"><span class="k">host</span><span class="v">${escapeHtml(m.host || 'local')}</span></div>
        <div class="kv"><span class="k">session</span><span class="v">${escapeHtml(sessionId.slice(-8))}</span></div>
      </div>
    </div>
    <div class="section">
      <div class="section-title">top processes</div>
      ${procs || '<div class="notice">No process data.</div>'}
    </div>`;
}

async function loadTools(force = false) {
  if (state.tools.length && !force) return;
  try {
    const res = await fetch('/api/tools');
    const data = await res.json();
    state.tools = data.tools || [];
    if (state.panelOpen === 'tools') renderTools();
    if (state.paletteOpen) {
      buildPalette();
      renderPalette($('#palette-input')?.value || '');
    }
  } catch { /* offline */ }
}

function renderTools() {
  const body = $('#panel-body');
  if (!body) return;
  if (!state.tools.length) {
    body.innerHTML = '<div class="notice">Loading capabilities…</div>';
    return;
  }
  const items = state.tools.map((tool) => (
    `<div class="tool-item" data-tool="${escapeAttr(tool.name)}">` +
    `<div class="n">${escapeHtml(tool.name)}</div>` +
    `<div class="d">${escapeHtml(tool.description || '')}</div></div>`
  )).join('');
  body.innerHTML =
    `<div class="notice">Everything here is a real tool the agent can call. Click one to put a request in the composer.</div>
     <div class="section" style="margin-top:16px">
       <div class="section-title">installed <span class="count">${state.tools.length}</span></div>
       ${items}
     </div>`;

  body.querySelectorAll('.tool-item').forEach((item) => {
    item.addEventListener('click', () => {
      const name = item.dataset.tool;
      const input = $('#input');
      if (input) {
        input.value = `Use the ${name} tool`;
        input.focus();
        autosize();
      }
      closePanel();
    });
  });
}

async function loadFacts() {
  try {
    const res = await fetch('/api/facts');
    const data = await res.json();
    state.facts = data.facts || [];
    if (state.panelOpen === 'memory') renderMemory();
  } catch { /* offline */ }
}

function renderMemory() {
  const body = $('#panel-body');
  if (!body) return;
  const facts = state.facts.map((fact) => (
    `<div class="fact-item"><span class="k">${escapeHtml(fact.key)}</span>` +
    `<span class="v">${escapeHtml(fact.value)}</span>` +
    `<button class="del" data-key="${escapeAttr(fact.key)}" aria-label="Delete fact">×</button></div>`
  )).join('');

  body.innerHTML =
    `<div class="section">
      <div class="section-title">durable facts <span class="count">${state.facts.length}</span></div>
      ${facts || '<div class="notice">Nothing stored yet. Say “remember that …” and it lands here.</div>'}
    </div>
    <div class="section">
      <div class="section-title">conversation</div>
      <div class="notice">History lives in SQLite and is tied to this session id.<br><b>${escapeHtml(sessionId)}</b></div>
      <div style="display:flex;gap:8px;margin-top:12px">
        <button class="btn ghost" id="btn-clear">clear history</button>
        <button class="btn ghost" id="btn-new-session">new session</button>
      </div>
    </div>`;

  body.querySelectorAll('.del').forEach((button) => {
    button.addEventListener('click', async () => {
      const key = button.dataset.key;
      try {
        await fetch(`/api/facts/${encodeURIComponent(key)}`, { method: 'DELETE' });
        state.facts = state.facts.filter((f) => f.key !== key);
        renderMemory();
        toast('Forgotten', `Removed “${key}”.`);
      } catch { toast('Failed', 'Could not delete that fact.', 'error'); }
    });
  });

  $('#btn-clear')?.addEventListener('click', () => clearConversation());
  $('#btn-new-session')?.addEventListener('click', () => resetSession());
}

function renderSettings() {
  const body = $('#panel-body');
  if (!body) return;
  const cfg = state.cfg;
  const voiceOptions = ['<option value="">auto (preferred)</option>']
    .concat(voices.map((v) => {
      const selected = v.name === ttsVoiceName ? ' selected' : '';
      return `<option value="${escapeAttr(v.name)}"${selected}>${escapeHtml(v.name)} — ${escapeHtml(v.lang)}</option>`;
    })).join('');

  const accents = [
    ['teal', '#3fe0cf'], ['amber', '#ffb547'], ['violet', '#b18cff'],
    ['green', '#8dff9e'], ['mono', '#d8e6ea'],
  ];
  const current = document.documentElement.dataset.accent || 'teal';
  const dots = accents.map(([name, hex]) => (
    `<button class="theme-dot ${name === current ? 'active' : ''}" data-accent="${name}" ` +
    `style="background:${hex}" title="${name}" aria-label="${name}"></button>`
  )).join('');

  body.innerHTML =
    `<div class="section">
      <div class="section-title">voice</div>
      <div class="setting">
        <div><div class="label">Spoken replies</div><div class="desc">${state.cfg?.tts_engine === 'fish' ? 'Fish Audio neural voice (cloud), streamed — speech starts while it synthesizes; local Piper as fallback.' : 'Piper neural voice, synthesized on this machine (browser voices as fallback).'}</div></div>
        <button class="switch ${ttsEnabled ? 'on' : ''}" id="sw-tts" aria-pressed="${ttsEnabled}"></button>
      </div>
      <div class="setting">
        <div><div class="label">Fallback voice</div><div class="desc">Used if the server voice is unavailable — closest thing to a British butler.</div></div>
        <select id="voice-select">${voiceOptions}</select>
      </div>
      <div class="setting">
        <div><div class="label">Rate</div><div class="desc"><span id="rate-val">${ttsRate.toFixed(2)}</span>×</div></div>
        <input type="range" id="rate" min="0.7" max="1.3" step="0.02" value="${ttsRate}" />
      </div>
      <div class="setting">
        <div><div class="label">Pitch</div><div class="desc"><span id="pitch-val">${ttsPitch.toFixed(2)}</span></div></div>
        <input type="range" id="pitch" min="0.6" max="1.4" step="0.02" value="${ttsPitch}" />
      </div>
      <div style="display:flex;gap:8px;margin-top:12px">
        <button class="btn ghost" id="btn-test-voice">test voice</button>
        <button class="btn ghost" id="btn-mute-all">stop speaking</button>
      </div>
    </div>

    <div class="section">
      <div class="section-title">appearance</div>
      <div class="setting">
        <div><div class="label">Accent</div><div class="desc">Drives the orb, glow and highlights.</div></div>
        <div class="theme-dots">${dots}</div>
      </div>
      <div class="setting">
        <div><div class="label">Reduce motion</div><div class="desc">Calmer animations.</div></div>
        <button class="switch ${document.body.classList.contains('reduced-motion') ? 'on' : ''}" id="sw-motion"></button>
      </div>
    </div>

    <div class="section">
      <div class="section-title">language core</div>
      ${cfg.llm_configured
        ? `<div class="notice">Connected. <b>${escapeHtml(cfg.llm_model || '')}</b><br>Change it in <b>.env</b> then restart.</div>`
        : `<div class="notice warn">No API key. Running the local command router.<br>Put <b>LLM_API_KEY</b> in <b>.env</b> and restart for full conversation.</div>`}
      <div class="setting">
        <div><div class="label">Session</div><div class="desc">${escapeHtml(sessionId)}</div></div>
        <div style="display:flex;gap:6px">
          <button class="btn ghost" id="btn-copy-session">copy</button>
          <button class="btn ghost" id="btn-new-session-2">reset</button>
        </div>
      </div>
    </div>

    <div class="section">
      <div class="section-title">shortcuts</div>
      <div class="kv-grid">
        <div class="kv"><span class="k">talk</span><span class="v">hold space</span></div>
        <div class="kv"><span class="k">commands</span><span class="v">ctrl + k</span></div>
        <div class="kv"><span class="k">mute</span><span class="v">v</span></div>
        <div class="kv"><span class="k">send</span><span class="v">enter</span></div>
        <div class="kv"><span class="k">newline</span><span class="v">shift + enter</span></div>
        <div class="kv"><span class="k">clear</span><span class="v">ctrl + shift + k</span></div>
      </div>
    </div>`;

  /* wiring */
  $('#sw-tts')?.addEventListener('click', (e) => {
    ttsEnabled = !ttsEnabled;
    store.set('tts', ttsEnabled ? '1' : '0');
    e.currentTarget.classList.toggle('on', ttsEnabled);
    e.currentTarget.setAttribute('aria-pressed', String(ttsEnabled));
    updateMuteButton();
    if (!ttsEnabled) stopSpeaking();
  });

  $('#voice-select')?.addEventListener('change', (e) => {
    ttsVoiceName = e.target.value;
    store.set('voice', ttsVoiceName);
    speak('Voice configured.');
  });

  const rate = $('#rate');
  rate?.addEventListener('input', () => {
    ttsRate = parseFloat(rate.value);
    store.set('rate', ttsRate);
    const label = $('#rate-val');
    if (label) label.textContent = ttsRate.toFixed(2);
  });

  const pitch = $('#pitch');
  pitch?.addEventListener('input', () => {
    ttsPitch = parseFloat(pitch.value);
    store.set('pitch', ttsPitch);
    const label = $('#pitch-val');
    if (label) label.textContent = ttsPitch.toFixed(2);
  });

  $('#btn-test-voice')?.addEventListener('click', () => {
    ttsSpeaking = false;
    speak(`All systems nominal, ${state.cfg.user_name || 'Commander'}.`);
  });
  $('#btn-mute-all')?.addEventListener('click', stopSpeaking);

  body.querySelectorAll('.theme-dot').forEach((dot) => {
    dot.addEventListener('click', () => setAccent(dot.dataset.accent));
  });

  $('#sw-motion')?.addEventListener('click', (e) => {
    const on = !document.body.classList.contains('reduced-motion');
    document.body.classList.toggle('reduced-motion', on);
    store.set('reduced', on ? '1' : '0');
    e.currentTarget.classList.toggle('on', on);
  });

  $('#btn-copy-session')?.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(sessionId); toast('Copied', 'Session id copied.'); }
    catch { toast('Copy failed', sessionId, 'warn'); }
  });
  $('#btn-new-session-2')?.addEventListener('click', resetSession);
}

function setAccent(name) {
  document.documentElement.dataset.accent = name;
  store.set('accent', name);
  orb?.setAccent(currentAccent());
  if (state.panelOpen === 'settings') renderSettings();
}

/* ════════════════════════════════════════════════════════════════════════
   PALETTE
   ════════════════════════════════════════════════════════════════════════ */

let paletteIndex = 0;
let paletteItems = [];

function buildPalette() {
  const commands = [
    { group: 'actions', title: 'System status', hint: 'live readings from this machine', icon: '⌁', run: () => sendText('system status') },
    { group: 'actions', title: 'Take a screenshot', hint: 'captures the screen', icon: '▣', run: () => sendText('take a screenshot') },
    { group: 'actions', title: 'Toggle voice output', hint: ttsEnabled ? 'currently on' : 'currently muted', icon: '◉', run: () => toggleMute() },
    { group: 'actions', title: 'Clear conversation', hint: 'wipes history for this session', icon: '⌫', run: () => clearConversation() },
    { group: 'actions', title: 'Stop speaking', hint: 'interrupt JARVIS', icon: '■', run: () => stopSpeaking() },
    { group: 'actions', title: 'Listen', hint: 'start voice capture', icon: '◎', run: () => beginListening() },
    { group: 'actions', title: 'Weather', hint: 'local forecast', icon: '☁', run: () => sendText("what's the weather") },
    { group: 'actions', title: 'Open browser', hint: 'launch firefox', icon: '↗', run: () => sendText('open firefox') },

    { group: 'panels', title: 'System telemetry', hint: 'CPU, RAM, processes', icon: '▤', run: () => openPanel('stats') },
    { group: 'panels', title: 'Capabilities', hint: 'all installed tools', icon: '▦', run: () => openPanel('tools') },
    { group: 'panels', title: 'Memory', hint: 'facts and history', icon: '◈', run: () => openPanel('memory') },
    { group: 'panels', title: 'Event log', hint: 'what JARVIS did', icon: '⌘', run: () => openPanel('logs') },
    { group: 'panels', title: 'Settings', hint: 'voice, accent, session', icon: '⚙', run: () => openPanel('settings') },

    { group: 'help', title: 'Show slash commands', hint: '/help', icon: '/', run: () => showHelp() },
    { group: 'help', title: 'Copy session id', hint: 'for debugging', icon: '⧉', run: async () => {
      try { await navigator.clipboard.writeText(sessionId); toast('Copied', sessionId); } catch { toast('Session', sessionId); }
    } },
  ];

  const tools = state.tools.map((tool) => ({
    group: 'tools',
    title: tool.name,
    hint: tool.description || '',
    icon: '›',
    run: () => {
      const input = $('#input');
      if (input) { input.value = `Use the ${tool.name} tool`; input.focus(); autosize(); }
    },
  }));

  paletteItems = [...commands, ...tools];
}

function openPalette() {
  if (state.modalOpen) return;
  state.paletteOpen = true;
  const palette = $('#palette');
  palette.hidden = false;
  const input = $('#palette-input');
  input.value = '';
  paletteIndex = 0;
  buildPalette();
  renderPalette('');
  setTimeout(() => input.focus(), 20);
  loadTools();
}

function closePalette() {
  state.paletteOpen = false;
  const palette = $('#palette');
  if (palette) palette.hidden = true;
}

function filterPalette(query) {
  const q = query.trim().toLowerCase();
  if (!q) return paletteItems;
  return paletteItems.filter((item) =>
    (item.title + ' ' + (item.hint || '') + ' ' + item.group).toLowerCase().includes(q)
  );
}

function renderPalette(query) {
  const list = $('#palette-list');
  if (!list) return;
  const filtered = filterPalette(query);
  paletteIndex = clamp(paletteIndex, 0, Math.max(0, filtered.length - 1));

  if (!filtered.length) {
    list.innerHTML = `<div class="palette-empty">No matches for “${escapeHtml(query)}”.</div>`;
    return;
  }

  let html = '';
  let group = '';
  filtered.forEach((item, index) => {
    if (item.group !== group) {
      group = item.group;
      html += `<div class="palette-group">${escapeHtml(group)}</div>`;
    }
    html +=
      `<div class="palette-item ${index === paletteIndex ? 'sel' : ''}" data-index="${index}" role="option">` +
      `<span class="pi-icon">${escapeHtml(item.icon || '›')}</span>` +
      `<span class="pi-text"><span class="pi-title">${escapeHtml(item.title)}</span>` +
      `<span class="pi-hint">${escapeHtml(item.hint || '')}</span></span>` +
      (index === paletteIndex ? '<span class="pi-key">↵</span>' : '') +
      `</div>`;
  });
  list.innerHTML = html;

  list.querySelectorAll('.palette-item').forEach((el) => {
    el.addEventListener('mouseenter', () => {
      paletteIndex = Number(el.dataset.index);
      list.querySelectorAll('.palette-item').forEach((x) => x.classList.remove('sel'));
      el.classList.add('sel');
    });
    el.addEventListener('click', () => runPaletteItem(Number(el.dataset.index)));
  });
  list.querySelector('.palette-item.sel')?.scrollIntoView({ block: 'nearest' });
}

function runPaletteItem(index) {
  const filtered = filterPalette($('#palette-input')?.value || '');
  const item = filtered[index];
  if (!item) return;
  closePalette();
  setTimeout(() => item.run(), 30);
}

function paletteKeydown(event) {
  if (!state.paletteOpen) return;
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault(); closePalette(); return;
  }
  if (event.key === 'Escape') { event.preventDefault(); closePalette(); return; }
  if (event.key === 'ArrowDown') { event.preventDefault(); paletteIndex++; renderPalette($('#palette-input').value); return; }
  if (event.key === 'ArrowUp') { event.preventDefault(); paletteIndex--; renderPalette($('#palette-input').value); return; }
  if (event.key === 'Enter') { event.preventDefault(); runPaletteItem(paletteIndex); return; }
}

/* ════════════════════════════════════════════════════════════════════════
   CONFIRM MODAL / TOASTS
   ════════════════════════════════════════════════════════════════════════ */

let pendingConfirm = null;

function openConfirm(request) {
  if (pendingConfirm) {
    // Another risky action is already awaiting a decision — queue this one.
    confirmQueue.push(request);
    addLog('warn', `Queued approval: ${request.tool}`);
    return;
  }
  showConfirm(request);
}

function showConfirm(request) {
  pendingConfirm = request;
  state.modalOpen = true;
  const modal = $('#modal');
  $('#modal-title').textContent = `${request.tool} needs approval`;
  $('#modal-reason').textContent = request.reason || 'This action can change or destroy data on your machine.';
  $('#modal-tool').textContent = request.tool;
  $('#modal-args').textContent = JSON.stringify(request.args || {}, null, 2);
  modal.hidden = false;
  applyState('WARNING');
  $('#modal-allow').focus();
}

function resolveConfirm(approved) {
  if (!pendingConfirm) return;
  send({ type: 'confirm_response', id: pendingConfirm.id, approved });
  addLog(approved ? 'ok' : 'warn', `${approved ? 'Authorized' : 'Denied'} ${pendingConfirm.tool}`);
  pendingConfirm = null;
  state.modalOpen = false;
  $('#modal').hidden = true;
  const next = confirmQueue.shift();
  if (next) showConfirm(next);
  else applyState(approved ? 'PROCESSING' : 'IDLE');
}

function toast(title, message, kind = 'ok', ttl = 4200) {
  const wrap = $('#toasts');
  if (!wrap) return;
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.innerHTML = `<span class="mark"></span><div class="text"><div class="tt"></div><div class="tm"></div></div>`;
  el.querySelector('.tt').textContent = title;
  el.querySelector('.tm').textContent = message;
  wrap.appendChild(el);

  const remove = () => {
    el.classList.add('out');
    setTimeout(() => el.remove(), 220);
  };
  const timer = setTimeout(remove, ttl);
  el.addEventListener('click', () => { clearTimeout(timer); remove(); });
}

/* ════════════════════════════════════════════════════════════════════════
   SEND / SLASH COMMANDS
   ════════════════════════════════════════════════════════════════════════ */

function autosize() {
  const input = $('#input');
  if (!input) return;
  input.style.height = 'auto';
  input.style.height = Math.min(160, input.scrollHeight) + 'px';
}

function sendText(text) {
  const value = String(text || '').trim();
  if (!value) return;
  if (!state.link) {
    toast('Offline', 'Backend is not connected. Start run.sh and retry.', 'error');
    applyState('IDLE');
    return;
  }

  createMessage('user', value);
  addLog('info', `you: ${value}`);
  const input = $('#input');
  if (input) { input.value = ''; autosize(); }
  $('#suggestions')?.classList.add('hidden');

  setBusy(true);
  applyState('THINKING');
  if (!send({ type: 'user_text', text: value })) {
    setBusy(false);
    applyState('IDLE');
    toast('Offline', 'Lost the link before sending. Reconnecting…', 'error');
  }
}

function showHelp() {
  clearPanelIfOpen();
  createMessage('assistant',
    `**Slash commands**\n` +
    `\`/stats\` telemetry · \`/tools\` capabilities · \`/memory\` facts · \`/logs\` events\n` +
    `\`/settings\` preferences · \`/mute\` voice · \`/stop\` speech · \`/clear\` history\n` +
    `\`/theme teal|amber|violet|green|mono\` · \`/session\` · \`/new\`\n\n` +
    `**Keys** — hold \`space\` to talk, \`ctrl+k\` palette, \`enter\` send, \`v\` mute.`);
  scrollChat();
}

function clearPanelIfOpen() { if (state.panelOpen) closePanel(); }

function handleSlash(text) {
  const parts = text.slice(1).split(/\s+/);
  const cmd = (parts[0] || '').toLowerCase();
  const arg = parts.slice(1).join(' ');

  switch (cmd) {
    case 'help': showHelp(); return true;
    case 'stats': openPanel('stats'); return true;
    case 'tools': openPanel('tools'); return true;
    case 'memory': openPanel('memory'); return true;
    case 'logs': openPanel('logs'); return true;
    case 'settings': openPanel('settings'); return true;
    case 'clear':
      clearConversation();
      return true;
    case 'new':
      resetSession();
      return true;
    case 'mute':
      toggleMute();
      return true;
    case 'stop':
      stopSpeaking();
      return true;
    case 'theme':
      if (['teal', 'amber', 'violet', 'green', 'mono'].includes(arg)) {
        setAccent(arg);
        toast('Accent', `Switched to ${arg}.`);
      } else {
        toast('Theme', 'Use teal, amber, violet, green or mono.', 'warn');
      }
      return true;
    case 'session':
      navigator.clipboard?.writeText(sessionId)
        .then(() => toast('Copied', sessionId))
        .catch(() => toast('Session', sessionId));
      return true;
    case 'model':
      toast('Language core',
        state.cfg.llm_configured ? (state.cfg.llm_model || 'configured') : 'local command router',
        state.cfg.llm_configured ? 'ok' : 'warn');
      return true;
    default:
      toast('Unknown command', `/${cmd} — type /help for the list.`, 'warn');
      return true;
  }
}

function clearConversation() {
  if (state.busy) { toast('Busy', 'Let the current task finish first.', 'warn'); return; }
  send({ type: 'clear_history' });
  const box = messagesEl();
  if (box) box.innerHTML = '';
  streams.clear();
  toolBoxes.clear();
  createMessage('assistant', 'Memory wiped. Clean slate.');
  toast('History cleared', 'Conversation memory for this session is empty.');
}

function resetSession() {
  sessionId = 'ui-' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36).slice(-4);
  store.set('session', sessionId);
  state.historyLoaded = false;
  const box = messagesEl();
  if (box) box.innerHTML = '';
  streams.clear(); toolBoxes.clear();
  state.logs = [];
  layoutStage();
  closePanel();
  toast('New session', 'Fresh conversation started.');
  try { ws?.close(); } catch { /* reconnect handler will dial the new session */ }
}

function toggleMute() {
  ttsEnabled = !ttsEnabled;
  store.set('tts', ttsEnabled ? '1' : '0');
  updateMuteButton();
  if (!ttsEnabled) stopSpeaking();
  toast('Voice output', ttsEnabled ? 'Unmuted.' : 'Muted.');
}

function updateMuteButton() {
  $('#btn-mute')?.classList.toggle('muted', !ttsEnabled);
}

/* ════════════════════════════════════════════════════════════════════════
   UPLOADS
   ════════════════════════════════════════════════════════════════════════ */

let dragDepth = 0;

async function uploadFiles(files) {
  for (const file of files) {
    const form = new FormData();
    form.append('file', file, file.name);
    try {
      const res = await fetch('/api/upload', { method: 'POST', body: form });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || res.statusText);
      const input = $('#input');
      if (input) {
        input.value = `I dropped ${data.name} at ${data.path}. `;
        input.focus();
        autosize();
      }
      toast('Uploaded', `${data.name} → ${data.path}`);
      addLog('ok', `Uploaded ${data.name}`);
    } catch (err) {
      toast('Upload failed', err.message || 'Unknown error', 'error');
    }
  }
}

/* ════════════════════════════════════════════════════════════════════════
   CLOCK
   ════════════════════════════════════════════════════════════════════════ */

function tickClock() {
  const el = $('#clock');
  if (el) el.textContent = timeString();
}

/* ════════════════════════════════════════════════════════════════════════
   BOOT
   ════════════════════════════════════════════════════════════════════════ */

let orb = null;

/* The orb owns the free band between the top bar and the chat dock. The dock
   grows upward as messages arrive, so measure it and shrink/re-center the orb
   instead of letting the conversation render on top of it. */
function layoutStage() {
  const dock = $('#dock');
  if (!dock) return;
  const vh = window.innerHeight;
  const topbar = document.querySelector('.topbar');
  const topbarBottom = Math.round(topbar?.getBoundingClientRect().bottom || 64);
  const stageTop = Math.max(72, topbarBottom + 10);
  const gap = 14;
  const dockTop = Math.min(
    Math.round(dock.getBoundingClientRect().top),
    vh - 60,
  );
  const band = Math.max(96, dockTop - gap - stageTop);
  const size = Math.max(96, Math.round(Math.min(
    band * 0.96,
    window.innerWidth * 0.8,
    vh * 0.64,
    760,
  )));
  const sig = `${stageTop}|${dockTop}|${size}`;
  if (sig === layoutStage.sig) return;
  layoutStage.sig = sig;
  const root = document.documentElement.style;
  root.setProperty('--stage-top', stageTop + 'px');
  root.setProperty('--dock-top', dockTop + 'px');
  root.setProperty('--orb-size', size + 'px');
}

function setupStageLayout() {
  layoutStage();
  const dock = $('#dock');
  const topbar = document.querySelector('.topbar');
  if ('ResizeObserver' in window) {
    const ro = new ResizeObserver(layoutStage);
    if (dock) ro.observe(dock);
    if (topbar) ro.observe(topbar);
  }
  window.addEventListener('resize', layoutStage);
  window.addEventListener('load', layoutStage);
  document.fonts?.ready?.then(layoutStage).catch(() => {});
  setTimeout(layoutStage, 240);
}

function init() {
  // theme
  const savedAccent = store.get('accent', 'teal');
  document.documentElement.dataset.accent = savedAccent;
  if (store.get('reduced', '0') === '1') document.body.classList.add('reduced-motion');

  orb = createOrb($('#orb'));
  setupStageLayout();

  // voice
  loadVoices();
  updateMuteButton();
  applyState('IDLE');
  tickClock();
  setInterval(tickClock, 10000);

  // link
  setLink(false);
  connect();
  loadTools();

  // composer
  const input = $('#input');
  const composer = $('#composer');

  composer?.addEventListener('submit', (event) => {
    event.preventDefault();
    submitInput();
  });

  input?.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      submitInput();
    }
  });
  input?.addEventListener('input', () => {
    autosize();
    $('#suggestions')?.classList.toggle('hidden', !!input.value.trim());
  });

  $('#mic')?.addEventListener('click', toggleMic);
  $('#btn-mute')?.addEventListener('click', toggleMute);
  $('#btn-palette-top')?.addEventListener('click', openPalette);
  $('#panel-close')?.addEventListener('click', closePanel);
  $('#scrim')?.addEventListener('click', closePanel);

  $$('.rail button').forEach((button) => {
    button.addEventListener('click', () => togglePanel(button.dataset.panel));
  });

  $$('#suggestions button').forEach((button) => {
    button.addEventListener('click', () => {
      const prompt = button.dataset.prompt || button.textContent;
      sendText(prompt);
    });
  });

  // palette
  $('#palette')?.addEventListener('click', (event) => {
    if (event.target.id === 'palette') closePalette();
  });
  $('#palette-input')?.addEventListener('input', (event) => {
    paletteIndex = 0;
    renderPalette(event.target.value);
  });

  // modal
  $('#modal-allow')?.addEventListener('click', () => resolveConfirm(true));
  $('#modal-deny')?.addEventListener('click', () => resolveConfirm(false));

  // keyboard
  document.addEventListener('keydown', (event) => {
    const inField = event.target.closest?.('input, textarea, select, [contenteditable]');

    if (state.paletteOpen) { paletteKeydown(event); return; }

    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
      event.preventDefault();
      if (state.paletteOpen) closePalette(); else openPalette();
      return;
    }

    if (state.modalOpen) {
      if (event.key === 'Escape') { event.preventDefault(); resolveConfirm(false); }
      if (event.key === 'Enter') { event.preventDefault(); resolveConfirm(true); }
      return;
    }

    if (event.key === 'Escape') {
      if (state.panelOpen) { closePanel(); return; }
    }

    if (inField) return;

    if ((event.ctrlKey || event.metaKey) && event.shiftKey && event.key.toLowerCase() === 'k') {
      event.preventDefault();
      clearConversation();
      return;
    }

    if (event.key === 'v' || event.key === 'V') {
      if (!event.ctrlKey && !event.metaKey && !event.altKey) toggleMute();
      return;
    }

    if (event.code === 'Space' && !event.repeat) {
      const tag = event.target.tagName;
      if (tag === 'BUTTON') return;
      event.preventDefault();
      beginListening();
      spaceHeld = true;
    }
  });

  document.addEventListener('keyup', (event) => {
    if (event.code === 'Space' && spaceHeld) {
      spaceHeld = false;
      endListening();
    }
  });

  window.addEventListener('pointerup', () => { if (spaceHeld) { spaceHeld = false; endListening(); } });

  // dragging files
  window.addEventListener('dragenter', (event) => {
    if (!event.dataTransfer?.types?.includes('Files')) return;
    dragDepth++;
    $('#dropzone').hidden = false;
  });
  window.addEventListener('dragleave', () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) $('#dropzone').hidden = true;
  });
  window.addEventListener('dragover', (event) => event.preventDefault());
  window.addEventListener('drop', (event) => {
    event.preventDefault();
    dragDepth = 0;
    $('#dropzone').hidden = true;
    const files = Array.from(event.dataTransfer?.files || []);
    if (files.length) uploadFiles(files);
  });

  // misc
  window.addEventListener('offline', () => toast('Network', 'This machine went offline.', 'warn'));

  addLog('ok', 'Interface online');
}

let spaceHeld = false;

function submitInput() {
  const input = $('#input');
  if (!input) return;
  const text = input.value.trim();
  if (!text) return;
  if (text.startsWith('/')) {
    input.value = '';
    autosize();
    handleSlash(text);
    return;
  }
  sendText(text);
}

/* boot */
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
else init();
