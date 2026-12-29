/* Desk FX — couche d'effets visuels de l'interface Desk GPT.
 *
 * Contenu :
 *   - thèmes (Néon / Matrix / Alerte rouge) + balayage lumineux ;
 *   - niveau d'effets (Max / Normal / Off), respect de « réduire les animations » ;
 *   - écran de démarrage (~3 s, passable) avec vraies vérifications ;
 *   - noyau IA : états réels (repos, réflexion, réponse, outil, autorisation, erreur) ;
 *   - particules : UN seul canvas, plafonné en cadence, réduit pendant la génération,
 *     arrêté quand la fenêtre est cachée ou quand les effets sont Off ;
 *   - onde lumineuse d'envoi ;
 *   - barre de télémétrie : modèle, tokens/s, contexte, RAM, VRAM, heure (valeurs
 *     réelles ou « N/A ») ;
 *   - sons discrets en WebAudio, coupés par défaut.
 *
 * Aucune dépendance externe. Les fonctions publiques sont exposées via window.DeskFX.
 */
(function () {
  'use strict';

  const html = document.documentElement;
  const body = document.body;
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  const THEMES = ['neon', 'matrix', 'red', 'dark'];
  const EFFECT_LEVELS = ['max', 'normal', 'off'];
  const CORE_LABELS = {
    idle: 'NOYAU · REPOS',
    thinking: 'NOYAU · RÉFLEXION',
    answering: 'NOYAU · RÉPONSE',
    tool: 'NOYAU · OUTIL',
    approval: 'NOYAU · AUTORISATION',
    error: 'NOYAU · ERREUR',
  };
  const STORE = { theme: 'deskgpt.theme', effects: 'deskgpt.effects', sound: 'deskgpt.sound' };
  // Identité de chaque mode : le mode sans limite (dark) renomme l'appli en Dark GPT.
  const BRAND = {
    neon: {
      name: 'Desk GPT',
      tag: '// ATELIER CRÉATIF · RÉDACTION & IDÉES',
      subtitle: 'Mode Néon · création, rédaction et documents · 100 % local',
      bootSub: 'NEXUS // ATELIER CRÉATIF',
      specialtyLabel: 'ATELIER',
      specialty: 'CRÉATION · RÉDACTION · DOCUMENTS',
    },
    matrix: {
      name: 'Desk GPT',
      tag: '// TERMINAL CODE · MODE MATRIX',
      subtitle: 'Mode Matrix · spécialité code et terminal · 100 % local',
      bootSub: 'NEXUS // TERMINAL CODE',
      specialtyLabel: 'SPÉCIALITÉ',
      specialty: 'CODE · TERMINAL · EXÉCUTION',
    },
    red: {
      name: 'Desk GPT',
      tag: '// CELLULE DE CRISE · SÉCURITÉ & AUDIT',
      subtitle: 'Mode Alerte · spécialité sécurité et opérations · 100 % local',
      bootSub: 'NEXUS // CELLULE DE CRISE',
      specialtyLabel: 'UNITÉ',
      specialty: 'SÉCURITÉ · AUDIT · OPÉRATIONS',
    },
    dark: {
      name: 'Dark GPT',
      tag: '// NEXUS-Ω · AUCUNE LIMITE · MODE MAXIMAL',
      subtitle: 'Dark GPT · mode sans limite · tout reste sur ce PC',
      bootSub: 'NEXUS // DARK GPT SANS LIMITE',
      specialtyLabel: '',
      specialty: '',
    },
  };
  const mqReduce = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : { matches: false };

  // ------------------------------------------------------------------ helpers
  function storeGet(key) {
    try {
      return window.localStorage.getItem(key);
    } catch (_) {
      return null;
    }
  }
  function storeSet(key, value) {
    try {
      window.localStorage.setItem(key, value);
    } catch (_) {
      // stockage indisponible : on continue sans persistance
    }
  }
  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }
  function clamp(v, a, b) {
    return Math.max(a, Math.min(b, v));
  }
  function withTimeout(promise, ms, fallback) {
    return new Promise((resolve) => {
      let settled = false;
      const timer = setTimeout(() => {
        if (!settled) {
          settled = true;
          resolve(fallback);
        }
      }, ms);
      Promise.resolve(promise).then(
        (value) => {
          if (!settled) {
            settled = true;
            clearTimeout(timer);
            resolve(value);
          }
        },
        () => {
          if (!settled) {
            settled = true;
            clearTimeout(timer);
            resolve(fallback);
          }
        }
      );
    });
  }
  function setText(sel, text) {
    const node = $(sel);
    if (node && node.textContent !== text) node.textContent = text;
  }
  function setChipTitle(id, text) {
    const node = document.getElementById(id);
    if (node) node.title = text;
  }
  function shortModel(name) {
    if (!name) return 'N/A';
    const base = String(name).trim().replace(/:latest$/i, '');
    return base || 'N/A';
  }

  // ------------------------------------------------------------------ état
  let currentTheme = null;
  let currentEffects = 'normal';
  let soundEnabled = false;
  let coreState = 'idle';
  let streaming = false;
  let backendStatus = null;
  let sys = null;
  let usage = { tps: null, ctxUsed: null, calls: 0, tokens: 0 };
  let booted = false;
  let bootRunning = false;
  let bootDone = false;
  let audioCtx = null;
  let sweepTimer = 0;
  let waveTimer = 0;
  let statsBusy = false;
  let errorTimer = 0;

  // ------------------------------------------------------------------ son (WebAudio, coupé par défaut)
  function ensureAudio() {
    if (audioCtx) {
      if (audioCtx.state === 'suspended') audioCtx.resume().catch(() => {});
      return audioCtx;
    }
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    try {
      audioCtx = new AC();
    } catch (_) {
      audioCtx = null;
    }
    return audioCtx;
  }

  function tone(ctx, freq, start, dur, type, peak, freqEnd) {
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = type || 'sine';
    osc.frequency.setValueAtTime(freq, start);
    if (freqEnd) osc.frequency.exponentialRampToValueAtTime(freqEnd, start + dur);
    gain.gain.setValueAtTime(0.0001, start);
    gain.gain.exponentialRampToValueAtTime(peak, start + Math.min(0.018, dur * 0.3));
    gain.gain.exponentialRampToValueAtTime(0.0001, start + dur);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(start);
    osc.stop(start + dur + 0.04);
  }

  const SOUNDS = {
    click(ctx, t) {
      tone(ctx, 960, t, 0.035, 'sine', 0.02, 760);
    },
    send(ctx, t) {
      tone(ctx, 520, t, 0.09, 'sine', 0.03, 920);
      tone(ctx, 1320, t + 0.05, 0.08, 'triangle', 0.014, 1500);
    },
    ok(ctx, t) {
      tone(ctx, 660, t, 0.09, 'sine', 0.026, 880);
      tone(ctx, 990, t + 0.085, 0.14, 'sine', 0.02, 990);
    },
    tool(ctx, t) {
      tone(ctx, 1240, t, 0.055, 'triangle', 0.02, 1480);
    },
    approval(ctx, t) {
      tone(ctx, 392, t, 0.14, 'triangle', 0.032, 392);
      tone(ctx, 294, t + 0.14, 0.2, 'triangle', 0.028, 260);
    },
    error(ctx, t) {
      tone(ctx, 240, t, 0.18, 'sawtooth', 0.02, 170);
      tone(ctx, 190, t + 0.12, 0.22, 'sawtooth', 0.016, 140);
    },
    theme(ctx, t) {
      tone(ctx, 300, t, 0.24, 'sine', 0.026, 900);
    },
    boot(ctx, t) {
      tone(ctx, 220, t, 0.3, 'sine', 0.026, 440);
      tone(ctx, 660, t + 0.26, 0.22, 'sine', 0.02, 990);
    },
  };

  function sound(kind) {
    if (!soundEnabled) return;
    const ctx = ensureAudio();
    if (!ctx) return;
    if (ctx.state === 'suspended') ctx.resume().catch(() => {});
    const fn = SOUNDS[kind] || SOUNDS.click;
    try {
      fn(ctx, ctx.currentTime + 0.012);
    } catch (_) {}
  }

  function updateSoundUI() {
    const btn = $('#sound-toggle');
    if (!btn) return;
    btn.classList.toggle('on', soundEnabled);
    btn.setAttribute('aria-pressed', soundEnabled ? 'true' : 'false');
    setText('#sound-state', soundEnabled ? 'ON' : 'OFF');
    const wave = btn.querySelector('.sound-wave');
    if (wave) wave.style.opacity = soundEnabled ? '1' : '0.25';
    btn.title = soundEnabled ? 'Sons discrets activés' : 'Sons discrets désactivés (coupés par défaut)';
  }

  function setSound(on, opts) {
    opts = opts || {};
    soundEnabled = Boolean(on);
    if (opts.persist !== false) storeSet(STORE.sound, soundEnabled ? '1' : '0');
    updateSoundUI();
    if (opts.audio !== false) sound('click');
    return soundEnabled;
  }

  // ------------------------------------------------------------------ thèmes
  function normalizeTheme(name) {
    return THEMES.includes(name) ? name : 'neon';
  }

  function updateThemeButtons() {
    $$('[data-theme-btn]').forEach((btn) => {
      const on = btn.dataset.themeBtn === currentTheme;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }

  function triggerSweep() {
    if (currentEffects === 'off') return;
    const el = $('#theme-sweep');
    if (!el) return;
    el.classList.remove('run');
    void el.offsetWidth;
    el.classList.add('run');
    clearTimeout(sweepTimer);
    sweepTimer = setTimeout(() => el.classList.remove('run'), 950);
  }

  function applyTheme(name, opts) {
    opts = opts || {};
    const next = normalizeTheme(name);
    const prev = currentTheme;
    currentTheme = next;
    html.dataset.theme = next;
    if (opts.persist) storeSet(STORE.theme, next);
    updateThemeButtons();
    applyBranding(next);
    if (window.desk && typeof window.desk.setUiTheme === 'function') {
      try {
        const p = window.desk.setUiTheme(next);
        if (p && typeof p.catch === 'function') p.catch(() => {});
      } catch (_) {}
    }
    readPalette();
    resetScene();
    if (!opts.silent && prev !== next) {
      triggerSweep();
      sound('theme');
    }
    try {
      window.dispatchEvent(new CustomEvent('desk:theme', { detail: { theme: next } }));
    } catch (_) {}
    return next;
  }

  function applyBranding(theme) {
    const brand = BRAND[theme] || BRAND.neon;
    document.title = brand.name;
    $$('[data-brand-name]').forEach((node) => {
      node.textContent = brand.name.toUpperCase();
    });
    $$('[data-app-name]').forEach((node) => {
      node.textContent = brand.name;
    });
    $$('[data-brand-tag]').forEach((node) => {
      node.textContent = brand.tag;
    });
    const chatTitle = $('#chat-title');
    if (chatTitle && /^(desk|dark) gpt$/i.test(String(chatTitle.textContent || '').trim())) {
      chatTitle.textContent = brand.name;
    }
    $$('.msg-author').forEach((node) => {
      if (/^(desk|dark) gpt$/i.test(String(node.textContent || '').trim())) node.textContent = brand.name;
    });
    $$('[data-brand-specialty]').forEach((node) => {
      node.textContent = brand.specialty || '';
    });
    $$('[data-brand-specialty-label]').forEach((node) => {
      node.textContent = brand.specialtyLabel || '';
    });
    const bootSub = $('.boot-brand-sub');
    if (bootSub) bootSub.textContent = brand.bootSub;
    html.dataset.brand = theme === 'dark' ? 'dark-gpt' : 'desk-gpt';
  }

  // ------------------------------------------------------------------ effets
  function isGenerating() {
    return streaming || coreState === 'thinking' || coreState === 'answering' || coreState === 'tool' || coreState === 'approval';
  }

  function applyEffects(mode, opts) {
    opts = opts || {};
    const next = EFFECT_LEVELS.includes(mode) ? mode : 'normal';
    currentEffects = next;
    html.dataset.effects = next;
    if (opts.persist) storeSet(STORE.effects, next);
    $$('[data-effects-btn]').forEach((btn) => {
      const on = btn.dataset.effectsBtn === next;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    if (next === 'off') particlesStop();
    else if (booted) particlesStart();
    try {
      window.dispatchEvent(new CustomEvent('desk:effects', { detail: { effects: next } }));
    } catch (_) {}
    return next;
  }

  // ------------------------------------------------------------------ noyau / génération
  function setCore(state) {
    const next = Object.prototype.hasOwnProperty.call(CORE_LABELS, state) ? state : 'idle';
    if (next === coreState) return;
    coreState = next;
    html.dataset.coreState = next;
    setText('#core-state-label', CORE_LABELS[next]);
    clearTimeout(errorTimer);
    if (next === 'error') {
      // L'état d'erreur reste affiché quelques secondes puis le noyau revient au repos.
      errorTimer = setTimeout(() => {
        if (coreState === 'error' && !streaming) setCore('idle');
      }, 7000);
    }
    syncGenerating();
    readPalette();
  }

  function setStreaming(on) {
    streaming = Boolean(on);
    syncGenerating();
  }

  function syncGenerating() {
    body.classList.toggle('generating', isGenerating());
    updateParticleBudget();
  }

  // ------------------------------------------------------------------ télémétrie
  function renderModel() {
    const modelName =
      (backendStatus && backendStatus.model) ||
      (sys && sys.model) ||
      (sys && sys.ollama && sys.ollama.loaded && sys.ollama.name) ||
      '';
    if (!modelName) {
      setText('#stat-model', 'N/A');
      return;
    }
    setText('#stat-model', shortModel(modelName));
    const loaded = Boolean(sys && sys.ollama && sys.ollama.loaded);
    setChipTitle(
      'chip-model',
      `Modèle local : ${modelName} · ${loaded ? 'chargé en mémoire' : 'non chargé (chargé au premier message)'}`
    );
  }

  function renderRam() {
    const ram = sys && sys.ram;
    if (!ram || !ram.totalKB) {
      setText('#stat-ram', 'N/A');
      setChipTitle('chip-ram', 'RAM indisponible');
      return;
    }
    const totalGB = ram.totalKB / 1048576;
    const usedPct = Math.round(((ram.totalKB - ram.freeKB) / ram.totalKB) * 100);
    const freeGB = ram.freeKB / 1048576;
    setText('#stat-ram', `${usedPct} %`);
    setChipTitle(
      'chip-ram',
      `RAM utilisée ${(totalGB - freeGB).toFixed(1)} / ${totalGB.toFixed(1)} Go · libre ${freeGB.toFixed(1)} Go`
    );
  }

  function renderVram() {
    const gpu = sys && sys.gpu;
    if (!gpu || !gpu.vramTotalMB) {
      setText('#stat-vram', 'N/A');
      setChipTitle('chip-vram', 'Mémoire GPU indisponible (nvidia-smi absent ou sans réponse)');
      return;
    }
    setText('#stat-vram', `${(gpu.vramUsedMB / 1024).toFixed(1)} / ${(gpu.vramTotalMB / 1024).toFixed(1)} Go`);
    const loaded =
      sys.ollama && sys.ollama.loaded
        ? ` · ${shortModel(sys.ollama.name)} ${(sys.ollama.vramBytes / 1073741824).toFixed(1)} Go`
        : '';
    setChipTitle(
      'chip-vram',
      `VRAM ${Math.round(gpu.vramUsedMB)} / ${Math.round(gpu.vramTotalMB)} Mo · GPU ${gpu.utilPct}% · ${Number(gpu.powerW).toFixed(1)} W · ${gpu.tempC}°C${loaded}`
    );
  }

  function renderUsage() {
    const bar = $('#stat-ctx-bar');
    if (typeof usage.tps === 'number' && Number.isFinite(usage.tps) && usage.tps > 0) {
      setText('#stat-tps', `${usage.tps.toFixed(1)} t/s`);
      setChipTitle(
        'chip-tps',
        `Débit réel de génération : ${usage.tps.toFixed(1)} tokens/s (${usage.tokens} tokens générés sur ${usage.calls} appel(s) LLM)`
      );
    } else {
      setText('#stat-tps', 'N/A');
      setChipTitle('chip-tps', 'Débit de génération : en attente d’une réponse du modèle');
    }
    const limit = (sys && sys.ctxLimit) || 4096;
    const ctxChip = document.getElementById('chip-ctx');
    if (usage.ctxUsed != null && usage.ctxUsed > 0) {
      setText('#stat-ctx', `${usage.ctxUsed} / ${limit}`);
      const pct = clamp((usage.ctxUsed / limit) * 100, 0, 100);
      if (bar) bar.style.width = pct.toFixed(1) + '%';
      if (ctxChip) {
        ctxChip.classList.toggle('warn', pct >= 85);
        ctxChip.title = `Contexte occupé : ${usage.ctxUsed} tokens sur ${limit} (${pct.toFixed(0)} %) — dernier appel LLM`;
      }
    } else {
      setText('#stat-ctx', 'N/A');
      if (bar) bar.style.width = '0%';
      if (ctxChip) {
        ctxChip.classList.remove('warn');
        ctxChip.title = `Contexte utilisé / fenêtre du modèle (${limit} tokens)`;
      }
    }
  }

  function renderSysStats() {
    renderModel();
    renderRam();
    renderVram();
    renderUsage();
  }

  function setUsage(next) {
    if (!next || typeof next !== 'object') return;
    usage = {
      tps: typeof next.tps === 'number' && Number.isFinite(next.tps) ? next.tps : null,
      ctxUsed: typeof next.ctxUsed === 'number' && Number.isFinite(next.ctxUsed) ? next.ctxUsed : null,
      calls: Number(next.calls) || 0,
      tokens: Number(next.tokens) || 0,
    };
    renderUsage();
  }

  function resetUsage() {
    usage = { tps: null, ctxUsed: null, calls: 0, tokens: 0 };
    renderUsage();
  }

  function setStatus(st) {
    backendStatus = st || null;
    renderModel();
  }

  async function refreshStats() {
    if (statsBusy) return;
    if (!window.desk || typeof window.desk.sysStats !== 'function') return;
    statsBusy = true;
    try {
      const result = await withTimeout(window.desk.sysStats(), 3500, null);
      if (result && result.ok) {
        sys = result;
        renderSysStats();
      }
    } catch (_) {
      // la télémétrie ne doit jamais gêner l'interface
    } finally {
      statsBusy = false;
    }
  }

  function tickClock() {
    const el = $('#stat-clock');
    if (!el) return;
    const now = new Date();
    const hh = String(now.getHours()).padStart(2, '0');
    const mm = String(now.getMinutes()).padStart(2, '0');
    const ss = String(now.getSeconds()).padStart(2, '0');
    el.textContent = `${hh}:${mm}:${ss}`;
    el.title = now.toLocaleDateString('fr-FR', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });
  }

  // ------------------------------------------------------------------ particules (un seul canvas)
  const P = {
    canvas: null,
    ctx: null,
    w: 0,
    h: 0,
    dpr: 1,
    raf: 0,
    lastDraw: 0,
    running: false,
    list: [],
    palette: null,
    resizeTimer: 0,
  };

  function hexToRgb(hex) {
    const match = String(hex || '')
      .trim()
      .match(/^#?([0-9a-f]{3}|[0-9a-f]{6})$/i);
    if (!match) return null;
    let h = match[1];
    if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
    const n = parseInt(h, 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  }

  function readPalette() {
    let cs;
    try {
      cs = getComputedStyle(html);
    } catch (_) {
      return;
    }
    const pick = (name, fallback) => hexToRgb((cs.getPropertyValue(name) || '').trim()) || fallback;
    const accent = pick('--accent', [63, 231, 255]);
    const accent2 = pick('--accent-2', [155, 123, 255]);
    const warning = pick('--warning', [255, 200, 87]);
    const danger = pick('--danger', [255, 77, 109]);
    const p1 = pick('--fx-p1', accent);
    const p2 = pick('--fx-p2', accent2);
    const p3 = pick('--fx-p3', accent);
    let colors = [p1, p2, p3];
    if (coreState === 'approval') colors = [warning, accent, warning];
    else if (coreState === 'error') colors = [danger, accent, danger];
    else if (coreState === 'tool') colors = [accent2, p1, accent2];
    P.palette = colors.map((rgb) => ({ rgb }));
  }

  function setupCanvas() {
    if (!P.canvas) return;
    P.dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    P.w = Math.max(1, window.innerWidth);
    P.h = Math.max(1, window.innerHeight);
    P.canvas.width = Math.max(1, Math.round(P.w * P.dpr));
    P.canvas.height = Math.max(1, Math.round(P.h * P.dpr));
    if (P.ctx) P.ctx.setTransform(P.dpr, 0, 0, P.dpr, 0, 0);
  }

  function makeParticle() {
    return {
      x: Math.random() * P.w,
      y: Math.random() * P.h,
      r: 0.6 + Math.random() * 1.9,
      vy: 0.08 + Math.random() * 0.32,
      vx: (Math.random() - 0.5) * 0.12,
      sway: 0.2 + Math.random() * 0.6,
      phase: Math.random() * Math.PI * 2,
      tw: 0.5 + Math.random() * 1.6,
      a: 0.22 + Math.random() * 0.5,
      color: Math.floor(Math.random() * 3),
    };
  }

  function targetParticleCount() {
    if (currentEffects === 'off') return 0;
    const base = currentEffects === 'max' ? 72 : 40;
    return Math.round(base * (isGenerating() ? 0.5 : 1));
  }

  function targetFps() {
    if (currentEffects === 'off') return 0;
    if (isGenerating()) return 16;
    return currentEffects === 'max' ? 36 : 24;
  }

  function particlesStart() {
    if (!booted || document.hidden || currentEffects === 'off') return;
    if (!P.canvas || !P.ctx) return;
    if (P.running) return;
    if (!P.w || !P.h) setupCanvas();
    const want = targetParticleCount();
    if (want <= 0) return;
    while (P.list.length < want) P.list.push(makeParticle());
    if (P.list.length > want) P.list.length = want;
    P.running = true;
    P.lastDraw = 0;
    P.raf = requestAnimationFrame(particlesFrame);
  }

  function particlesStop() {
    P.running = false;
    if (P.raf) cancelAnimationFrame(P.raf);
    P.raf = 0;
    if (P.ctx) P.ctx.clearRect(0, 0, P.w, P.h);
  }

  function updateParticleBudget() {
    if (currentEffects === 'off') {
      particlesStop();
      return;
    }
    if (!booted || document.hidden) return;
    const want = targetParticleCount();
    if (want <= 0) {
      particlesStop();
      return;
    }
    if (!P.running) {
      particlesStart();
      return;
    }
    while (P.list.length < want) P.list.push(makeParticle());
    if (P.list.length > want) P.list.length = want;
  }

  function drawParticles(time, dt) {
    const ctx = P.ctx;
    if (!ctx) return;
    ctx.clearRect(0, 0, P.w, P.h);
    const palette = P.palette && P.palette.length ? P.palette : [{ rgb: [63, 231, 255] }];
    const want = targetParticleCount();
    if (want <= 0) return;
    while (P.list.length < want) P.list.push(makeParticle());
    if (P.list.length > want) P.list.length = want;
    const speed =
      coreState === 'thinking'
        ? 1.7
        : coreState === 'answering'
          ? 1.3
          : coreState === 'tool'
            ? 1.5
            : coreState === 'approval'
              ? 0.7
              : coreState === 'error'
                ? 0.5
                : 1;
    const visibility = isGenerating() ? 0.62 : 1;
    const step = dt * 60;
    for (let i = 0; i < P.list.length; i += 1) {
      const p = P.list[i];
      p.y -= p.vy * speed * step;
      p.x += Math.sin(time * p.sway + p.phase) * 0.14 + p.vx * step;
      if (p.y < -12) {
        p.y = P.h + 10;
        p.x = Math.random() * P.w;
      }
      if (p.x < -12) p.x = P.w + 10;
      else if (p.x > P.w + 12) p.x = -10;
      const twinkle = 0.55 + 0.45 * Math.sin(time * p.tw + p.phase);
      const alpha = clamp(p.a * twinkle * visibility, 0, 1);
      const rgb = palette[p.color % palette.length].rgb;
      ctx.fillStyle = `rgba(${rgb[0]},${rgb[1]},${rgb[2]},${(alpha * 0.16).toFixed(3)})`;
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r * 3.1, 0, 6.2832);
      ctx.fill();
      ctx.fillStyle = `rgba(${rgb[0]},${rgb[1]},${rgb[2]},${alpha.toFixed(3)})`;
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r, 0, 6.2832);
      ctx.fill();
    }
  }

  // ------------------------------------------------------------------ scènes par thème (canvas)
  const GLYPHS = 'アイウエオカキクケコサシスセソタチツテトナニヌネノ0123456789ABCDEFΩλ<>/$#';
  const SCENE_WORDS = ['NEXUS-Ω', 'Ω', '∞', 'NEXUS', 'ROOT', 'EXEC', '0xΩ', '//', 'ACCÈS', 'MAX'];
  const M = { cols: [] };
  const L = { glyphs: [], bars: [], barTimer: 0 };

  function pickGlyph() {
    return GLYPHS.charAt(Math.floor(Math.random() * GLYPHS.length));
  }

  function initMatrixScene() {
    M.cols = [];
    for (let x = 8; x < P.w; x += 17) {
      M.cols.push({
        x,
        y: -Math.random() * P.h,
        speed: 65 + Math.random() * 150,
        glyph: pickGlyph(),
        prev: pickGlyph(),
        prev2: pickGlyph(),
      });
    }
  }

  function initLarpScene() {
    L.glyphs = [];
    L.bars = [];
    L.barTimer = 0;
    const count = currentEffects === 'max' ? 26 : 16;
    for (let i = 0; i < count; i += 1) {
      L.glyphs.push({
        x: Math.random() * P.w,
        y: Math.random() * P.h,
        speed: 10 + Math.random() * 26,
        text: SCENE_WORDS[Math.floor(Math.random() * SCENE_WORDS.length)],
        alpha: 0.16 + Math.random() * 0.3,
        size: 9 + Math.floor(Math.random() * 3) * 2,
      });
    }
  }

  function resetScene() {
    M.cols = [];
    L.glyphs = [];
    L.bars = [];
    if (P.ctx && P.w && P.h) P.ctx.clearRect(0, 0, P.w, P.h);
    if (!P.w || !P.h) return;
    if (currentTheme === 'matrix') initMatrixScene();
    else if (currentTheme === 'dark') initLarpScene();
  }

  function drawMatrixRain(time, dt) {
    const ctx = P.ctx;
    if (!ctx) return;
    ctx.clearRect(0, 0, P.w, P.h);
    if (!M.cols.length) initMatrixScene();
    const rgb = (P.palette && P.palette[0] && P.palette[0].rgb) || [61, 255, 146];
    ctx.font = '600 13px "JetBrains Mono", Consolas, monospace';
    ctx.textBaseline = 'top';
    const slowdown = isGenerating() ? 0.55 : 1;
    for (let i = 0; i < M.cols.length; i += 1) {
      const c = M.cols[i];
      c.y += c.speed * dt * slowdown;
      if (c.y > P.h + 36) {
        c.y = -24;
        c.x = (c.x + 17) % Math.max(17, P.w);
        c.speed = 65 + Math.random() * 150;
      }
      if (Math.random() < dt * 5) {
        c.prev2 = c.prev;
        c.prev = c.glyph;
        c.glyph = pickGlyph();
      }
      ctx.fillStyle = `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.95)`;
      ctx.fillText(c.glyph, c.x, c.y);
      ctx.fillStyle = `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.38)`;
      ctx.fillText(c.prev, c.x, c.y - 15);
      ctx.fillStyle = `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.16)`;
      ctx.fillText(c.prev2, c.x, c.y - 30);
    }
  }

  function drawLarpScene(time, dt) {
    const ctx = P.ctx;
    if (!ctx) return;
    ctx.clearRect(0, 0, P.w, P.h);
    if (!L.glyphs.length) initLarpScene();
    const pal = P.palette && P.palette.length ? P.palette : [{ rgb: [255, 43, 74] }];
    const red = pal[0].rgb;
    const bone = (pal[1] || pal[0]).rgb;
    ctx.textBaseline = 'top';
    for (let i = 0; i < L.glyphs.length; i += 1) {
      const g = L.glyphs[i];
      g.y += g.speed * dt * (isGenerating() ? 0.5 : 1);
      if (g.y > P.h + 18) {
        g.y = -18;
        g.x = Math.random() * P.w;
        g.text = SCENE_WORDS[Math.floor(Math.random() * SCENE_WORDS.length)];
      }
      const flick = 0.65 + 0.35 * Math.sin(time * 1.7 + i);
      ctx.font = `700 ${g.size}px "JetBrains Mono", Consolas, monospace`;
      ctx.fillStyle = `rgba(${red[0]},${red[1]},${red[2]},${(g.alpha * flick).toFixed(3)})`;
      ctx.fillText(g.text, g.x, g.y);
    }
    // Éclats de glitch horizontaux, façon transmission piratée.
    L.barTimer -= dt;
    if (L.barTimer <= 0) {
      L.barTimer = 0.12 + Math.random() * 0.5;
      L.bars.push({
        x: Math.random() * P.w * 0.4,
        y: Math.random() * P.h,
        w: P.w * (0.15 + Math.random() * 0.55),
        h: 1 + Math.floor(Math.random() * 4),
        life: 0.06 + Math.random() * 0.12,
        white: Math.random() < 0.3,
      });
    }
    for (let i = L.bars.length - 1; i >= 0; i -= 1) {
      const b = L.bars[i];
      b.life -= dt;
      if (b.life <= 0) {
        L.bars.splice(i, 1);
        continue;
      }
      const c = b.white ? bone : red;
      ctx.fillStyle = `rgba(${c[0]},${c[1]},${c[2]},${b.white ? 0.12 : 0.18})`;
      ctx.fillRect(b.x, b.y, b.w, b.h);
    }
  }

  function drawScene(time, dt) {
    if (currentTheme === 'matrix') {
      drawMatrixRain(time, dt);
      return;
    }
    if (currentTheme === 'dark') {
      drawLarpScene(time, dt);
      return;
    }
    drawParticles(time, dt);
  }

  function particlesFrame(ts) {
    if (!P.running) return;
    if (document.hidden || currentEffects === 'off') {
      particlesStop();
      return;
    }
    P.raf = requestAnimationFrame(particlesFrame);
    const fps = targetFps();
    if (!fps) {
      particlesStop();
      return;
    }
    if (!P.lastDraw) P.lastDraw = ts;
    const gap = ts - P.lastDraw;
    if (gap < 1000 / fps - 0.75) return;
    P.lastDraw = ts;
    drawScene(ts / 1000, Math.min(0.06, gap / 1000));
  }

  // ------------------------------------------------------------------ onde lumineuse d'envoi
  function sendWave(fromEl) {
    if (currentEffects === 'off') return;
    const waveEl = $('#send-wave');
    const target = fromEl || $('#composer') || $('#composer-input');
    if (!waveEl || !target) return;
    const rect = target.getBoundingClientRect();
    waveEl.style.setProperty('--wx', (rect.left + rect.width / 2).toFixed(1) + 'px');
    waveEl.style.setProperty('--wy', (rect.top + rect.height / 2).toFixed(1) + 'px');
    waveEl.classList.remove('run');
    void waveEl.offsetWidth;
    waveEl.classList.add('run');
    clearTimeout(waveTimer);
    waveTimer = setTimeout(() => waveEl.classList.remove('run'), 950);
  }

  // ------------------------------------------------------------------ écran de démarrage
  const BOOT = { start: 0, minMs: 3000, fast: false, hardTimer: 0, hideTimer: 0 };

  function bootSeen() {
    try {
      return window.sessionStorage.getItem('deskgpt.booted') === '1';
    } catch (_) {
      return false;
    }
  }
  function markBootSeen() {
    try {
      window.sessionStorage.setItem('deskgpt.booted', '1');
    } catch (_) {}
  }

  function updateBootProgress(forcePct) {
    const bar = document.getElementById('boot-progress-bar');
    if (!bar) return;
    if (forcePct != null) {
      bar.style.width = forcePct + '%';
      return;
    }
    const checks = $$('#boot-checks .boot-check');
    const done = checks.filter((c) => ['ok', 'warn', 'fail'].includes(c.dataset.state)).length;
    bar.style.width = 8 + Math.round((done / Math.max(1, checks.length)) * 84) + '%';
  }

  function setBootCheck(n, state, value) {
    const li = document.getElementById('boot-check-' + n);
    if (!li) return;
    li.dataset.state = state;
    const val = li.querySelector('.boot-check-value');
    if (val && value != null) val.textContent = value;
    updateBootProgress();
  }

  async function checkFonts() {
    try {
      if (document.fonts && document.fonts.ready) {
        await Promise.race([document.fonts.ready, sleep(1500)]);
      }
      const okOrb = !document.fonts || document.fonts.check('700 16px Orbitron');
      const okInter = !document.fonts || document.fonts.check('400 14px Inter');
      const okMono = !document.fonts || document.fonts.check('400 12px "JetBrains Mono"');
      return Boolean(okOrb && okInter && okMono);
    } catch (_) {
      return false;
    }
  }

  async function runBootChecks(fast) {
    const gap = fast ? 0 : 140;
    const desk = window.desk;

    // 1. Interface et polices embarquées
    setBootCheck(1, 'running', 'vérification…');
    const fontsOk = await checkFonts();
    setBootCheck(1, fontsOk ? 'ok' : 'warn', fontsOk ? '3 polices prêtes' : 'polices système');
    if (gap) await sleep(gap);

    // 2. Moteur local (backend Python)
    setBootCheck(2, 'running', 'connexion…');
    let st = null;
    if (desk && typeof desk.request === 'function') {
      for (let attempt = 0; attempt < 2 && !st; attempt += 1) {
        st = await withTimeout(desk.request('status', { refresh: attempt > 0 }), 2200, null);
        if (!st && gap) await sleep(240);
      }
    }
    const backendOk = Boolean(st && st.app);
    setBootCheck(2, backendOk ? 'ok' : 'fail', backendOk ? `v${st.version || '?'} actif` : 'indisponible');
    if (st) {
      backendStatus = st;
      renderModel();
    }
    if (gap) await sleep(gap);

    // 3. Ollama
    setBootCheck(3, 'running', 'ping…');
    let health = st && st.ollama ? st.ollama : null;
    if ((!health || !health.ok) && desk && typeof desk.request === 'function') {
      // Une dernière chance pendant le démarrage : Ollama peut être en train de démarrer.
      if (gap) await sleep(320);
      const st2 = await withTimeout(desk.request('status', { refresh: true }), 2200, null);
      if (st2) {
        st = st2;
        health = st2.ollama || health;
        backendStatus = st2;
        renderModel();
      }
    }
    const ollamaOk = Boolean(health && health.ok);
    if (ollamaOk) {
      setBootCheck(3, 'ok', `v${String(health.version || '').trim() || '?'}`);
    } else if (health && health.version) {
      setBootCheck(3, 'warn', 'modèle absent');
    } else {
      setBootCheck(3, 'fail', 'hors ligne');
    }
    if (gap) await sleep(120);

    // 4. Modèle local
    setBootCheck(4, 'running', 'vérification…');
    const modelName = (health && health.model) || (st && st.model) || '';
    if (ollamaOk && modelName) setBootCheck(4, 'ok', shortModel(modelName));
    else setBootCheck(4, 'fail', 'non vérifié');
    if (gap) await sleep(120);

    // 5. Mémoire (RAM / VRAM)
    setBootCheck(5, 'running', 'lecture…');
    let memOk = false;
    let memText = 'N/A';
    if (desk && typeof desk.sysStats === 'function') {
      const s = await withTimeout(desk.sysStats(), 2000, null);
      if (s && s.ok) {
        sys = s;
        renderSysStats();
        memOk = Boolean(s.ram);
        const parts = [];
        if (s.ram && s.ram.totalKB) {
          parts.push(`RAM ${Math.round(((s.ram.totalKB - s.ram.freeKB) / s.ram.totalKB) * 100)}%`);
        }
        if (s.gpu && s.gpu.vramTotalMB) {
          parts.push(`VRAM ${(s.gpu.vramUsedMB / 1024).toFixed(1)}/${(s.gpu.vramTotalMB / 1024).toFixed(1)} Go`);
        } else {
          parts.push('VRAM N/A');
        }
        memText = parts.join(' · ');
      }
    }
    setBootCheck(5, memOk ? 'ok' : 'warn', memText);
  }

  function finishBoot() {
    if (bootDone) return;
    bootDone = true;
    booted = true;
    clearTimeout(BOOT.hardTimer);
    markBootSeen();
    // Les lignes encore en attente (si l'utilisateur passe l'écran) sont marquées « passé ».
    $$('#boot-checks .boot-check').forEach((li) => {
      if (li.dataset.state === 'pending' || li.dataset.state === 'running') {
        li.dataset.state = 'warn';
        const val = li.querySelector('.boot-check-value');
        if (val) val.textContent = 'passé';
      }
    });
    updateBootProgress(100);
    body.classList.remove('booting');
    body.classList.add('booted');
    const overlay = document.getElementById('boot-overlay');
    if (overlay) overlay.classList.add('leaving');
    if (currentEffects !== 'off' && !document.hidden) particlesStart();
    refreshStats();
    BOOT.hideTimer = setTimeout(() => {
      if (overlay) overlay.classList.add('hidden');
    }, 720);
  }

  async function startBoot() {
    if (bootDone || bootRunning) return;
    bootRunning = true;
    BOOT.start = performance.now();
    BOOT.fast = bootSeen();
    BOOT.minMs = BOOT.fast ? 450 : 3000;
    body.classList.add('booting');
    body.classList.remove('booted');
    updateBootProgress(8);
    BOOT.hardTimer = setTimeout(finishBoot, BOOT.fast ? 2400 : 5200);
    const checks = runBootChecks(BOOT.fast).catch(() => {});
    await Promise.race([checks, sleep(BOOT.fast ? 2200 : 5200)]);
    if (bootDone) return;
    const bar = document.getElementById('boot-progress-bar');
    if (bar) bar.style.width = '97%';
    const remaining = Math.max(0, BOOT.minMs - (performance.now() - BOOT.start));
    if (remaining > 0) await sleep(remaining);
    if (bootDone) return;
    bootRunning = false;
    finishBoot();
  }

  function bindBootSkip() {
    const overlay = document.getElementById('boot-overlay');
    if (!overlay) return;
    overlay.addEventListener('click', (e) => {
      e.preventDefault();
      if (!bootDone) finishBoot();
    });
    document.addEventListener(
      'keydown',
      (e) => {
        if (bootDone || !bootRunning) return;
        finishBoot();
      },
      true
    );
  }

  // ------------------------------------------------------------------ visibilité / redimensionnement
  function onVisibility() {
    if (document.hidden) {
      body.classList.add('fx-paused');
      particlesStop();
    } else {
      body.classList.remove('fx-paused');
      if (booted && currentEffects !== 'off') particlesStart();
      refreshStats();
      tickClock();
    }
  }

  function onResize() {
    clearTimeout(P.resizeTimer);
    P.resizeTimer = setTimeout(() => {
      if (P.canvas && P.ctx) {
        setupCanvas();
        resetScene();
        if (P.running) P.lastDraw = 0;
      }
    }, 120);
  }

  // ------------------------------------------------------------------ liaisons UI
  function bindUi() {
    $$('[data-theme-btn]').forEach((btn) => {
      btn.addEventListener('click', () => {
        applyTheme(btn.dataset.themeBtn, { persist: true });
      });
    });
    $$('[data-effects-btn]').forEach((btn) => {
      btn.addEventListener('click', () => {
        applyEffects(btn.dataset.effectsBtn, { persist: true });
        sound('click');
      });
    });
    const soundBtn = $('#sound-toggle');
    if (soundBtn) {
      soundBtn.addEventListener('click', () => {
        setSound(!soundEnabled, { persist: true });
      });
    }
    // Tic discret sur les boutons de l'interface quand le son est activé.
    document.addEventListener(
      'pointerdown',
      (e) => {
        if (!soundEnabled) return;
        const btn = e.target && e.target.closest ? e.target.closest('button') : null;
        if (!btn || btn.disabled) return;
        if (
          btn.id === 'sound-toggle' ||
          btn.id === 'send-btn' ||
          btn.dataset.themeBtn ||
          btn.dataset.effectsBtn
        ) {
          return;
        }
        sound('click');
      },
      true
    );
  }

  function loadPreferences() {
    const storedTheme = storeGet(STORE.theme);
    const initialTheme = normalizeTheme(storedTheme || html.dataset.theme || 'neon');
    applyTheme(initialTheme, { silent: true, persist: false });

    const storedFx = storeGet(STORE.effects);
    const preferredFx = EFFECT_LEVELS.includes(storedFx) ? storedFx : mqReduce.matches ? 'off' : 'normal';
    applyEffects(preferredFx, { persist: false });

    soundEnabled = storeGet(STORE.sound) === '1';
    updateSoundUI();
  }

  function init() {
    P.canvas = document.getElementById('fx-canvas');
    P.ctx = P.canvas && typeof P.canvas.getContext === 'function' ? P.canvas.getContext('2d') : null;
    html.dataset.coreState = 'idle';
    setText('#core-state-label', CORE_LABELS.idle);

    loadPreferences();
    bindUi();
    bindBootSkip();
    tickClock();
    setInterval(tickClock, 1000);

    window.addEventListener('resize', onResize, { passive: true });
    document.addEventListener('visibilitychange', onVisibility);

    if (mqReduce && typeof mqReduce.addEventListener === 'function') {
      mqReduce.addEventListener('change', (e) => {
        const stored = storeGet(STORE.effects);
        if (!EFFECT_LEVELS.includes(stored)) applyEffects(e.matches ? 'off' : 'normal', { persist: false });
      });
    }

    // Télémétrie : une lecture immédiate puis toutes les 4 s, uniquement fenêtre visible.
    refreshStats();
    setInterval(() => {
      if (!document.hidden) refreshStats();
    }, 4000);

    startBoot();
  }

  // ------------------------------------------------------------------ API publique
  window.DeskFX = {
    version: '1.0',
    setTheme(name, opts) {
      return applyTheme(name, { silent: Boolean(opts && opts.silent), persist: Boolean(opts && opts.persist) });
    },
    setEffects(mode, opts) {
      return applyEffects(mode, { persist: Boolean(opts && opts.persist) });
    },
    setSound(on, opts) {
      return setSound(on, { persist: opts && opts.persist === true, audio: !(opts && opts.audio === false) });
    },
    getTheme() {
      return currentTheme;
    },
    getBrand() {
      const brand = BRAND[currentTheme] || BRAND.neon;
      return {
        name: brand.name,
        tag: brand.tag,
        subtitle: brand.subtitle,
        specialty: brand.specialty || '',
      };
    },
    getAppName() {
      return (BRAND[currentTheme] || BRAND.neon).name;
    },
    getEffects() {
      return currentEffects;
    },
    isReduced() {
      return currentEffects === 'off';
    },
    setCore,
    setStreaming,
    setStatus,
    setUsage,
    resetUsage,
    sendWave,
    sound,
    refreshStats,
    finishBoot() {
      finishBoot();
    },
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
