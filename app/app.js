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
   HOLOGRAPHIC ORB — WebGL, zero dependencies, 2D fallback
   ════════════════════════════════════════════════════════════════════════ */

function rgbaFromHex(hex) {
  const h = hex.replace('#', '');
  const n = parseInt(h.length === 3 ? h.split('').map((c) => c + c).join('') : h, 16);
  return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255];
}

function currentAccent() {
  return getComputedStyle(document.documentElement).getPropertyValue('--accent').trim() || '#3fe0cf';
}

/* A canvas can only ever have one context type. If WebGL is unavailable or its
   programs fail, swap in a clean canvas so the 2D fallback can take it over. */
function swapCanvas(canvas) {
  const fresh = document.createElement('canvas');
  for (const attr of Array.from(canvas.attributes)) {
    fresh.setAttribute(attr.name, attr.value);
  }
  canvas.replaceWith(fresh);
  return fresh;
}

function createOrb(canvas) {
  const gl = canvas.getContext('webgl', {
    alpha: true, antialias: true, premultipliedAlpha: true,
    powerPreference: 'low-power',
  }) || canvas.getContext('experimental-webgl', { alpha: true, antialias: true });

  if (!gl) return createFallbackOrb(swapCanvas(canvas));

  /* ---- shaders ---- */

  const vsSphere = `
    attribute vec3 aPos;
    attribute vec3 aNor;
    uniform mat4 uProj, uView, uModel;
    uniform mediump float uTime, uEnergy;
    varying vec3 vNor, vPos;
    varying float vWave;

    float wobble(vec3 p) {
      return sin(p.x * 4.1 + uTime * 0.9) *
             sin(p.y * 5.3 - uTime * 0.7) *
             sin(p.z * 4.7 + uTime * 0.55);
    }

    void main() {
      vec3 n = normalize(aNor);
      float w = wobble(n) * (0.028 + uEnergy * 0.075);
      vec3 pos = aPos + n * w;
      vWave = w;
      vec4 wp = uModel * vec4(pos, 1.0);
      vPos = wp.xyz;
      vNor = normalize(mat3(uModel[0].xyz, uModel[1].xyz, uModel[2].xyz) * n);
      gl_Position = uProj * uView * wp;
    }`;

  const fsSphere = `
    precision mediump float;
    uniform vec3 uColorA, uColorB, uCam;
    uniform float uTime, uEnergy, uWarn;
    varying vec3 vNor, vPos;
    varying float vWave;

    void main() {
      vec3 N = normalize(vNor);
      vec3 V = normalize(uCam - vPos);
      float fres = pow(1.0 - clamp(dot(N, V), 0.0, 1.0), 2.15);

      float scan = sin((vPos.y * 34.0) - uTime * 1.9) * 0.5 + 0.5;
      scan = smoothstep(0.55, 1.0, scan);

      vec3 col = mix(uColorB, uColorA, clamp(fres * 1.15, 0.0, 1.0));
      col += uColorA * scan * 0.10;
      col += uColorA * uEnergy * 0.10;
      col += vec3(0.55, 0.68, 0.72) * uWarn * fres * 0.25;

      float alpha = clamp(fres * 0.62 + 0.045 + uEnergy * 0.05, 0.0, 0.92);
      gl_FragColor = vec4(col, alpha);
    }`;

  const vsPoints = `
    attribute vec3 aPos;
    attribute float aSeed;
    uniform mat4 uProj, uView, uModel;
    uniform float uTime, uEnergy, uDpr;
    varying float vAlpha;

    void main() {
      vec3 p = aPos;
      float c = cos(uTime * 0.06), s = sin(uTime * 0.06);
      p.xz = mat2(c, -s, s, c) * p.xz;

      float seed = aSeed * 6.28318;
      p += normalize(p) * sin(uTime * 1.25 + seed * 9.0) * (0.008 + uEnergy * 0.028);

      vec4 wp = uModel * vec4(p, 1.0);
      vec4 vp = uView * wp;
      gl_Position = uProj * vp;
      gl_PointSize = (1.1 + aSeed * 2.4) * uDpr * (2.4 / max(1.2, -vp.z));
      vAlpha = 0.18 + aSeed * 0.7;
    }`;

  const fsPoints = `
    precision mediump float;
    uniform vec3 uColor;
    uniform float uWarn;
    varying float vAlpha;

    void main() {
      vec2 d = gl_PointCoord - vec2(0.5);
      float r = length(d);
      if (r > 0.5) discard;
      float glow = smoothstep(0.5, 0.0, r);
      vec3 col = mix(uColor, vec3(1.0, 0.72, 0.32), uWarn * 0.8);
      gl_FragColor = vec4(col, glow * vAlpha);
    }`;

  const vsLines = `
    attribute vec3 aPos;
    uniform mat4 uProj, uView, uModel;
    void main() {
      gl_Position = uProj * uView * uModel * vec4(aPos, 1.0);
    }`;

  const fsLines = `
    precision mediump float;
    uniform vec3 uColor;
    uniform float uOpacity, uWarn;
    void main() {
      vec3 col = mix(uColor, vec3(1.0, 0.72, 0.32), uWarn * 0.85);
      gl_FragColor = vec4(col, uOpacity);
    }`;

  function compile(type, source) {
    const shader = gl.createShader(type);
    gl.shaderSource(shader, source);
    gl.compileShader(shader);
    if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
      console.warn('shader:', gl.getShaderInfoLog(shader));
      gl.deleteShader(shader);
      return null;
    }
    return shader;
  }

  function program(vs, fs) {
    const v = compile(gl.VERTEX_SHADER, vs);
    const f = compile(gl.FRAGMENT_SHADER, fs);
    if (!v || !f) return null;
    const p = gl.createProgram();
    gl.attachShader(p, v);
    gl.attachShader(p, f);
    gl.linkProgram(p);
    if (!gl.getProgramParameter(p, gl.LINK_STATUS)) {
      console.warn('program:', gl.getProgramInfoLog(p));
      return null;
    }
    return p;
  }

  const pSphere = program(vsSphere, fsSphere);
  const pPoints = program(vsPoints, fsPoints);
  const pLines = program(vsLines, fsLines);
  if (!pSphere || !pPoints || !pLines) return createFallbackOrb(swapCanvas(canvas));

  window.__jarvisOrbMode = 'webgl';

  /* ---- geometry ---- */

  function buildSphere(segments = 56, rings = 28) {
    const pos = [], nor = [], idx = [];
    for (let y = 0; y <= rings; y++) {
      const phi = (y / rings) * Math.PI;
      for (let x = 0; x <= segments; x++) {
        const theta = (x / segments) * Math.PI * 2;
        const nx = Math.sin(phi) * Math.cos(theta);
        const ny = Math.cos(phi);
        const nz = Math.sin(phi) * Math.sin(theta);
        pos.push(nx, ny, nz);
        nor.push(nx, ny, nz);
      }
    }
    for (let y = 0; y < rings; y++) {
      for (let x = 0; x < segments; x++) {
        const a = y * (segments + 1) + x;
        const b = a + segments + 1;
        idx.push(a, b, a + 1, b, b + 1, a + 1);
      }
    }
    return { pos: new Float32Array(pos), nor: new Float32Array(nor), idx: new Uint16Array(idx) };
  }

  const sphere = buildSphere();
  const spherePosBuf = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, spherePosBuf);
  gl.bufferData(gl.ARRAY_BUFFER, sphere.pos, gl.STATIC_DRAW);
  const sphereNorBuf = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, sphereNorBuf);
  gl.bufferData(gl.ARRAY_BUFFER, sphere.nor, gl.STATIC_DRAW);
  const sphereIdxBuf = gl.createBuffer();
  gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, sphereIdxBuf);
  gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, sphere.idx, gl.STATIC_DRAW);

  // Point cloud
  const POINTS = 1500;
  const pPos = new Float32Array(POINTS * 3);
  const pSeed = new Float32Array(POINTS);
  const golden = Math.PI * (3 - Math.sqrt(5));
  for (let i = 0; i < POINTS; i++) {
    const y = 1 - (i / (POINTS - 1)) * 2;
    const r = Math.sqrt(Math.max(0, 1 - y * y));
    const theta = golden * i;
    const shell = 1.015 + Math.random() * 0.24;
    pPos[i * 3] = Math.cos(theta) * r * shell;
    pPos[i * 3 + 1] = y * shell;
    pPos[i * 3 + 2] = Math.sin(theta) * r * shell;
    pSeed[i] = Math.random();
  }
  const pointsPosBuf = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, pointsPosBuf);
  gl.bufferData(gl.ARRAY_BUFFER, pPos, gl.STATIC_DRAW);
  const pointsSeedBuf = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, pointsSeedBuf);
  gl.bufferData(gl.ARRAY_BUFFER, pSeed, gl.STATIC_DRAW);

  // Three orbit rings
  function ringVertices(radius, segs, rotX, rotY, rotZ) {
    const verts = [];
    const cx = Math.cos(rotX), sx = Math.sin(rotX);
    const cy = Math.cos(rotY), sy = Math.sin(rotY);
    const cz = Math.cos(rotZ), sz = Math.sin(rotZ);
    const project = (x, y, z) => {
      // rotZ
      let x1 = x * cz - y * sz, y1 = x * sz + y * cz, z1 = z;
      // rotY
      let x2 = x1 * cy + z1 * sy, z2 = -x1 * sy + z1 * cy;
      // rotX
      let y3 = y1 * cx - z2 * sx, z3 = y1 * sx + z2 * cx;
      return [x2, y3, z3];
    };
    for (let i = 0; i < segs; i++) {
      const a = (i / segs) * Math.PI * 2;
      const b = ((i + 1) / segs) * Math.PI * 2;
      verts.push(...project(Math.cos(a) * radius, 0, Math.sin(a) * radius));
      verts.push(...project(Math.cos(b) * radius, 0, Math.sin(b) * radius));
    }
    return new Float32Array(verts);
  }

  const ringBufs = [
    ringVertices(1.30, 128, 0.0, 0.0, 0.0),
    ringVertices(1.36, 128, 1.12, 0.0, 0.22),
    ringVertices(1.42, 128, 0.42, 0.9, 1.05),
  ].map((data) => {
    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(gl.ARRAY_BUFFER, data, gl.STATIC_DRAW);
    return { buf, count: data.length / 3 };
  });

  /* ---- uniforms ---- */

  const uSphere = {
    proj: gl.getUniformLocation(pSphere, 'uProj'),
    view: gl.getUniformLocation(pSphere, 'uView'),
    model: gl.getUniformLocation(pSphere, 'uModel'),
    time: gl.getUniformLocation(pSphere, 'uTime'),
    energy: gl.getUniformLocation(pSphere, 'uEnergy'),
    colorA: gl.getUniformLocation(pSphere, 'uColorA'),
    colorB: gl.getUniformLocation(pSphere, 'uColorB'),
    cam: gl.getUniformLocation(pSphere, 'uCam'),
    warn: gl.getUniformLocation(pSphere, 'uWarn'),
  };
  const uPoints = {
    proj: gl.getUniformLocation(pPoints, 'uProj'),
    view: gl.getUniformLocation(pPoints, 'uView'),
    model: gl.getUniformLocation(pPoints, 'uModel'),
    time: gl.getUniformLocation(pPoints, 'uTime'),
    energy: gl.getUniformLocation(pPoints, 'uEnergy'),
    dpr: gl.getUniformLocation(pPoints, 'uDpr'),
    color: gl.getUniformLocation(pPoints, 'uColor'),
    warn: gl.getUniformLocation(pPoints, 'uWarn'),
  };
  const uLines = {
    proj: gl.getUniformLocation(pLines, 'uProj'),
    view: gl.getUniformLocation(pLines, 'uView'),
    model: gl.getUniformLocation(pLines, 'uModel'),
    color: gl.getUniformLocation(pLines, 'uColor'),
    opacity: gl.getUniformLocation(pLines, 'uOpacity'),
    warn: gl.getUniformLocation(pLines, 'uWarn'),
  };

  /* ---- matrices ---- */

  function multiply(a, b) {
    const o = new Float32Array(16);
    for (let c = 0; c < 4; c++) {
      for (let r = 0; r < 4; r++) {
        o[c * 4 + r] =
          a[r] * b[c * 4] + a[4 + r] * b[c * 4 + 1] +
          a[8 + r] * b[c * 4 + 2] + a[12 + r] * b[c * 4 + 3];
      }
    }
    return o;
  }
  function perspective(fovy, aspect, near, far) {
    const f = 1 / Math.tan(fovy / 2);
    const nf = 1 / (near - far);
    return new Float32Array([
      f / aspect, 0, 0, 0,
      0, f, 0, 0,
      0, 0, (far + near) * nf, -1,
      0, 0, 2 * far * near * nf, 0,
    ]);
  }
  function rotY(a) { const c = Math.cos(a), s = Math.sin(a); return new Float32Array([c, 0, -s, 0, 0, 1, 0, 0, s, 0, c, 0, 0, 0, 0, 1]); }
  function rotX(a) { const c = Math.cos(a), s = Math.sin(a); return new Float32Array([1, 0, 0, 0, 0, c, s, 0, 0, -s, c, 0, 0, 0, 0, 1]); }
  function scale(s) { return new Float32Array([s, 0, 0, 0, 0, s, 0, 0, 0, 0, s, 0, 0, 0, 0, 1]); }
  function lookAt(eye, center, up) {
    const sub = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
    const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
    const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
    const norm = (v) => { const l = Math.hypot(...v) || 1; return [v[0] / l, v[1] / l, v[2] / l]; };
    const z = norm(sub(eye, center));
    const x = norm(cross(up, z));
    const y = cross(z, x);
    return new Float32Array([
      x[0], y[0], z[0], 0,
      x[1], y[1], z[1], 0,
      x[2], y[2], z[2], 0,
      -dot(x, eye), -dot(y, eye), -dot(z, eye), 1,
    ]);
  }

  /* ---- color + pointer ---- */

  let accent = rgbaFromHex(currentAccent());
  let pointerX = 0, pointerY = 0, smoothX = 0, smoothY = 0;
  let energy = 0, warnLevel = 0;

  window.addEventListener('pointermove', (e) => {
    pointerX = (e.clientX / window.innerWidth) * 2 - 1;
    pointerY = (e.clientY / window.innerHeight) * 2 - 1;
  }, { passive: true });

  function getEnergy() {
    switch (state.aiState) {
      case 'LISTENING': return 0.28 + micLevel * 0.9;
      case 'THINKING': return 0.55 + Math.sin(performance.now() / 130) * 0.18;
      case 'PROCESSING': return 0.62 + Math.sin(performance.now() / 220) * 0.1;
      case 'SPEAKING': return 0.45 + Math.sin(performance.now() / 95) * 0.22;
      case 'WARNING': return 0.7 + Math.sin(performance.now() / 300) * 0.2;
      default: return 0.10 + Math.sin(performance.now() / 1400) * 0.05;
    }
  }

  let width = 0, height = 0, dpr = 1;

  function resize() {
    dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = Math.round(window.innerWidth * dpr);
    const h = Math.round(window.innerHeight * dpr);
    if (w === width && h === height) return;
    width = canvas.width = w;
    height = canvas.height = h;
    gl.viewport(0, 0, width, height);
  }

  const camera = [0, 0, 4.45];
  let last = performance.now();

  function frame(now) {
    const dt = Math.min(0.05, (now - last) / 1000);
    last = now;
    resize();

    smoothX += (pointerX - smoothX) * Math.min(1, dt * 3);
    smoothY += (pointerY - smoothY) * Math.min(1, dt * 3);

    const targetEnergy = clamp(getEnergy(), 0, 1.6);
    energy += (targetEnergy - energy) * Math.min(1, dt * 4);
    const targetWarn = state.aiState === 'WARNING' ? 1 : 0;
    warnLevel += (targetWarn - warnLevel) * Math.min(1, dt * 5);

    const t = now / 1000;
    const pulse = 1 + Math.sin(t * 1.6) * 0.008 + energy * 0.035;
    const model = multiply(
      multiply(rotY(t * 0.11 + smoothX * 0.35), rotX(-smoothY * 0.22 + Math.sin(t * 0.23) * 0.03)),
      scale(pulse)
    );

    const proj = perspective(0.92, width / height, 0.1, 100);
    const view = lookAt(camera, [0, 0, 0], [0, 1, 0]);

    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.enable(gl.BLEND);

    /* sphere */
    gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
    gl.useProgram(pSphere);
    gl.uniformMatrix4fv(uSphere.proj, false, proj);
    gl.uniformMatrix4fv(uSphere.view, false, view);
    gl.uniformMatrix4fv(uSphere.model, false, model);
    gl.uniform1f(uSphere.time, t);
    gl.uniform1f(uSphere.energy, energy);
    gl.uniform1f(uSphere.warn, warnLevel);
    gl.uniform3f(uSphere.colorA, accent[0], accent[1], accent[2]);
    gl.uniform3f(uSphere.colorB, accent[0] * 0.35 + 0.02, accent[1] * 0.55 + 0.05, accent[2] * 0.75 + 0.08);
    gl.uniform3f(uSphere.cam, camera[0], camera[1], camera[2]);

    gl.bindBuffer(gl.ARRAY_BUFFER, spherePosBuf);
    const aPos = gl.getAttribLocation(pSphere, 'aPos');
    gl.enableVertexAttribArray(aPos);
    gl.vertexAttribPointer(aPos, 3, gl.FLOAT, false, 0, 0);

    gl.bindBuffer(gl.ARRAY_BUFFER, sphereNorBuf);
    const aNor = gl.getAttribLocation(pSphere, 'aNor');
    gl.enableVertexAttribArray(aNor);
    gl.vertexAttribPointer(aNor, 3, gl.FLOAT, false, 0, 0);

    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, sphereIdxBuf);
    gl.drawElements(gl.TRIANGLES, sphere.idx.length, gl.UNSIGNED_SHORT, 0);
    gl.disableVertexAttribArray(aPos);
    gl.disableVertexAttribArray(aNor);

    /* rings */
    gl.blendFunc(gl.SRC_ALPHA, gl.ONE);
    gl.useProgram(pLines);
    gl.uniformMatrix4fv(uLines.proj, false, proj);
    gl.uniformMatrix4fv(uLines.view, false, view);
    gl.uniformMatrix4fv(uLines.model, false, model);
    gl.uniform3f(uLines.color, accent[0], accent[1], accent[2]);
    gl.uniform1f(uLines.warn, warnLevel);
    const lPos = gl.getAttribLocation(pLines, 'aPos');
    gl.enableVertexAttribArray(lPos);
    ringBufs.forEach((ring, i) => {
      gl.uniform1f(uLines.opacity, 0.10 + i * 0.035 + energy * 0.06);
      gl.bindBuffer(gl.ARRAY_BUFFER, ring.buf);
      gl.vertexAttribPointer(lPos, 3, gl.FLOAT, false, 0, 0);
      gl.drawArrays(gl.LINES, 0, ring.count);
    });
    gl.disableVertexAttribArray(lPos);

    /* point cloud */
    gl.useProgram(pPoints);
    gl.uniformMatrix4fv(uPoints.proj, false, proj);
    gl.uniformMatrix4fv(uPoints.view, false, view);
    gl.uniformMatrix4fv(uPoints.model, false, model);
    gl.uniform1f(uPoints.time, t);
    gl.uniform1f(uPoints.energy, energy);
    gl.uniform1f(uPoints.dpr, dpr);
    gl.uniform1f(uPoints.warn, warnLevel);
    gl.uniform3f(uPoints.color, accent[0], accent[1], accent[2]);

    gl.bindBuffer(gl.ARRAY_BUFFER, pointsPosBuf);
    const pPosLoc = gl.getAttribLocation(pPoints, 'aPos');
    gl.enableVertexAttribArray(pPosLoc);
    gl.vertexAttribPointer(pPosLoc, 3, gl.FLOAT, false, 0, 0);

    gl.bindBuffer(gl.ARRAY_BUFFER, pointsSeedBuf);
    const pSeedLoc = gl.getAttribLocation(pPoints, 'aSeed');
    gl.enableVertexAttribArray(pSeedLoc);
    gl.vertexAttribPointer(pSeedLoc, 1, gl.FLOAT, false, 0, 0);

    gl.drawArrays(gl.POINTS, 0, POINTS);
    gl.disableVertexAttribArray(pPosLoc);
    gl.disableVertexAttribArray(pSeedLoc);

    requestAnimationFrame(frame);
  }

  requestAnimationFrame(frame);

  return {
    setAccent(hex) { accent = rgbaFromHex(hex); },
    dispose() { /* single instance for the page lifetime */ },
  };
}

function createFallbackOrb(canvas) {
  const ctx = canvas.getContext('2d');
  window.__jarvisOrbMode = ctx ? '2d' : 'none';
  if (!ctx) return { setAccent() { /* no drawing surface available */ } };

  let accent = currentAccent();
  let dpr = 1, w = 0, h = 0;
  let energy = 0;

  function resize() {
    dpr = Math.min(2, window.devicePixelRatio || 1);
    w = canvas.width = Math.round(window.innerWidth * dpr);
    h = canvas.height = Math.round(window.innerHeight * dpr);
  }

  function frame(t) {
    resize();
    const target = state.aiState === 'LISTENING' ? 0.4 + micLevel * 0.7 : state.aiState === 'IDLE' ? 0.12 : 0.55;
    energy += (target - energy) * 0.05;
    ctx.clearRect(0, 0, w, h);
    const cx = w / 2, cy = h * 0.44, r = Math.min(w, h) * (0.20 + energy * 0.012);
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
  return { setAccent(hex) { accent = hex; } };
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
    .replace(/```[\s\S]*?```/g, ' code block ')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/[*_#>|~]/g, '')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .replace(/https?:\/\/\S+/g, 'link')
    .replace(/\s+/g, ' ')
    .trim();
}

function speak(text) {
  if (!ttsEnabled || !('speechSynthesis' in window)) return;
  const clean = cleanForSpeech(text);
  if (!clean) return;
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
  try { window.speechSynthesis?.cancel(); } catch { /* ignore */ }
  if (state.aiState === 'SPEAKING') applyState('IDLE');
}

async function startMeter() {
  if (meterCtx) return;
  try {
    meterStream = await navigator.mediaDevices.getUserMedia({ audio: true });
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
  if (state.busy) { toast('Busy', 'JARVIS is still working on the last command.', 'warn'); return; }
  stopSpeaking();
  recError = '';
  wantWhisper = false;
  startMeter();
  setMicUi(true);
  applyState('LISTENING');
  showCaption('');

  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) { startWhisper(); return; }

  try {
    recognition = new SR();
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
  } catch (err) {
    recActive = false;
    startWhisper();
  }
}

function endListening() {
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
  startMeter();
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
let streamMsg = null;
let streamBody = null;
let streamBuf = '';
let toolMsg = null;
let toolBox = null;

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

function streamStart() {
  streamBuf = '';
  const created = createMessage('assistant', '', { streaming: true, live: true });
  if (!created) return;
  streamMsg = created.msg;
  streamBody = created.body;
  streamMsg.classList.add('streaming');
}

function streamAppend(chunk) {
  if (!streamMsg) streamStart();
  if (!streamBody) return;
  streamBuf += chunk;
  streamBody.textContent = streamBuf;
  showCaption(streamBuf);
  const box = messagesEl();
  if (box && box.scrollHeight - box.scrollTop - box.clientHeight < 180) scrollChat();
}

function streamFinish(text) {
  const finalText = (text || streamBuf || '').trim();
  if (!streamMsg) {
    if (finalText) createMessage('assistant', finalText);
  } else {
    streamMsg.classList.remove('streaming');
    streamBody.innerHTML = renderMarkdown(finalText);
    const meta = streamMsg.querySelector('.msg-meta');
    if (meta) {
      meta.textContent = 'JARVIS';
      const stamp = document.createElement('span');
      stamp.className = 'stamp';
      stamp.textContent = timeString();
      meta.appendChild(stamp);
    }
    streamMsg.appendChild(buildActions(finalText));
  }
  streamMsg = null;
  streamBody = null;
  streamBuf = '';
  toolMsg = null;
  toolBox = null;
  showCaption('');
  scrollChat();
}

function ensureToolBox() {
  if (toolBox) return toolBox;
  const created = createMessage('assistant', '', { actions: false });
  if (!created) return null;
  created.meta.textContent = 'executing';
  created.msg.classList.add('tool-msg');
  toolMsg = created.msg;
  toolBox = document.createElement('div');
  toolBox.className = 'tools';
  created.msg.appendChild(toolBox);
  return toolBox;
}

function addToolChip(name, args) {
  const box = ensureToolBox();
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
  toolMsg.appendChild(detail);

  chip.addEventListener('click', () => {
    detail.hidden = !detail.hidden;
    if (!detail.hidden && !detail.textContent.trim()) detail.textContent = '(no details)';
  });

  box.appendChild(chip);
  scrollChat();
  return chip;
}

function finishToolChip(name, result) {
  const chips = $$('.tool-chip', toolBox || document);
  const chip = [...chips].reverse().find((c) => c.querySelector('.tool-name')?.textContent === name && !c.classList.contains('done'));
  if (!chip) return;
  chip.classList.add('done');
  const preview = String(result || '').trim().split('\n')[0].slice(0, 80);
  const slot = chip.querySelector('.tool-result');
  if (slot) slot.textContent = preview ? ' · ' + preview : '';
  if (result && chip._detail) chip._detail.textContent = String(result).slice(0, 4000);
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
      streamAppend(message.text || '');
      setBusy(true);
      break;

    case 'assistant_final': {
      const text = (message.text || '').trim();
      streamFinish(text);
      state.busy = false;
      setBusy(false);
      if (text) {
        addLog('ai', text);
        speak(text);
      }
      break;
    }

    case 'tool_call':
      state.busy = true;
      setBusy(true);
      addToolChip(message.name || 'tool', message.args || {});
      addLog('info', `→ ${message.name}`);
      break;

    case 'tool_result':
      finishToolChip(message.name || '', message.result || '');
      break;

    case 'log':
      addLog(message.level || 'info', message.msg || '');
      break;

    case 'metrics':
      applyMetrics(message);
      break;

    case 'confirm_request':
      openConfirm(message);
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
  $('#panel').setAttribute('aria-hidden', 'false');
  $$('.rail button').forEach((b) => b.classList.toggle('active', b.dataset.panel === name));
  panel.render();
  if (name === 'tools' && !state.tools.length) loadTools();
  if (name === 'memory') loadFacts();
}

function closePanel() {
  state.panelOpen = null;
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
        <div><div class="label">Spoken replies</div><div class="desc">JARVIS talks back through the browser.</div></div>
        <button class="switch ${ttsEnabled ? 'on' : ''}" id="sw-tts" aria-pressed="${ttsEnabled}"></button>
      </div>
      <div class="setting">
        <div><div class="label">Voice</div><div class="desc">Pick the closest thing to a British butler.</div></div>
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
  applyState(approved ? 'PROCESSING' : 'IDLE');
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
  if (state.busy) { toast('Busy', 'Still working on the last command.', 'warn'); return; }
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

  state.busy = true;
  setBusy(true);
  applyState('THINKING');
  toolMsg = null;
  toolBox = null;
  streamMsg = null;
  streamBody = null;
  streamBuf = '';
  if (!send({ type: 'user_text', text: value })) {
    state.busy = false;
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
  streamMsg = null;
  streamBody = null;
  streamBuf = '';
  toolMsg = null;
  toolBox = null;
  createMessage('assistant', 'Memory wiped. Clean slate.');
  toast('History cleared', 'Conversation memory for this session is empty.');
}

function resetSession() {
  sessionId = 'ui-' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36).slice(-4);
  store.set('session', sessionId);
  state.historyLoaded = false;
  const box = messagesEl();
  if (box) box.innerHTML = '';
  streamMsg = null; streamBody = null; streamBuf = ''; toolMsg = null; toolBox = null;
  state.logs = [];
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

function init() {
  // theme
  const savedAccent = store.get('accent', 'teal');
  document.documentElement.dataset.accent = savedAccent;
  if (store.get('reduced', '0') === '1') document.body.classList.add('reduced-motion');

  orb = createOrb($('#orb'));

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
