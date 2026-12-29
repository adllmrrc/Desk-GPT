'use strict';

(function () {
  const $ = (sel, root) => (root || document).querySelector(sel);
  const LOGO_SVG = '<svg viewBox="0 0 24 24" fill="none"><path d="M12 2.2l1.9 5.3 5.6 1.5-5.6 1.6L12 16l-1.9-5.4L4.5 9l5.6-1.5L12 2.2z" fill="currentColor"/><path d="M18.6 14.2l.9 2.3 2.5.6-2.5.8-.9 2.1-.8-2.1-2.6-.8 2.6-.6.8-2.3z" fill="currentColor" opacity=".87"/></svg>';
  const ICON_PENCIL = '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20h4L19 9l-4-4L4 16v4z"/><path d="M13.5 6.5l4 4"/></svg>';
  const ICON_TRASH = '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5M14 11v5"/></svg>';
  const ICON_PLAN = '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 6h11M9 12h11M9 18h11"/><path d="M4 6l1 1 2-2M4 12l1 1 2-2M4 18l1 1 2-2"/></svg>';

  // ------------------------------------------------------------------ couche FX (facultative)
  // Toute la partie visuelle avancée vit dans fx.js (window.DeskFX). Si elle est absente
  // ou en erreur, l'application continue de fonctionner normalement.
  function fx(name) {
    const api = window.DeskFX;
    if (!api || typeof api[name] !== 'function') return undefined;
    try {
      return api[name].apply(api, Array.prototype.slice.call(arguments, 1));
    } catch (err) {
      console.error('fx error', err);
      return undefined;
    }
  }
  function fxReduced() {
    return !window.DeskFX || fx('getEffects') === 'off';
  }
  function brand() {
    const current = fx('getBrand');
    if (current && current.name) return current;
    const isDark = document.documentElement.dataset.theme === 'dark';
    return {
      name: isDark ? 'Dark GPT' : 'Desk GPT',
      subtitle: 'Assistant local gratuit · vos données restent sur ce PC',
    };
  }
  function appName() {
    return brand().name;
  }

  const els = {};
  const state = {
    conversations: [],
    activeId: null,
    activeMeta: null,
    messages: [],
    streaming: false,
    stopRequested: false,
    wasCancelled: false,
    runId: null,
    current: null,
    pendingApproval: null,
    approvalBusy: false,
    memories: [],
    searchQuery: '',
    searchTimer: null,
    confirmCallback: null,
    renameId: null,
    toastTimer: null,
    status: null,
    selectSeq: 0,
    convSeq: 0,
    renderScheduled: false,
    autoApprove: false,
    simulation: false,
    benchTimer: null,
    benchRunning: false,
    permissionLevel: 'standard',
    stepByStep: false,
    models: [],
    activeModel: '',
    paletteIndex: 0,
    paletteItems: [],
    paletteSeq: 0,
    findMarks: [],
    findIndex: -1,
    editMsgId: null,
    planEditPlan: null,
    filesPath: '.',
    filesCurrent: null,
    memorySuggestions: [],
    profile: {},
    estimateTimer: null,
    tasks: [],
    missionState: null,
    systemPrompt: {
      content: '',
      savedContent: '',
      originalContent: '',
      dirty: false,
      saving: false,
      error: null,
      success: null,
    },
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function show(node) { if (node) node.classList.remove('hidden'); }
  function hide(node) { if (node) node.classList.add('hidden'); }

  function downloadText(filename, content, mime) {
    const blob = new Blob([String(content == null ? '' : content)], { type: mime || 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  }

  function redactSecretsClient(text) {
    let out = String(text == null ? '' : text);
    out = out.replace(/\b(sk-[A-Za-z0-9_-]{12,})\b/g, '***');
    out = out.replace(/\b(ghp_[A-Za-z0-9]{20,})\b/g, '***');
    out = out.replace(/\b(AKIA[0-9A-Z]{16})\b/g, '***');
    out = out.replace(/(\b(?:api[_-]?key|secret|password|passwd|pwd|token)\s*[:=]\s*['"]?)([^\s'";,]{6,})/gi, '$1***');
    return out;
  }

  // Visionneuse de diff : lignes supprimées à gauche, ajoutées à droite.
  function renderDiffInto(node, text) {
    if (!node) return;
    const raw = String(text == null ? '' : text);
    const lines = raw.replace(/\r\n/g, '\n').split('\n');
    const looksDiff = lines.some((l) => /^(\+\+\+|---|@@|\+[^+]|-[^-])/.test(l));
    if (!looksDiff) {
      node.textContent = raw;
      return;
    }
    node.textContent = '';
    const frag = document.createDocumentFragment();
    let delBuf = [];
    let addBuf = [];
    const flush = () => {
      const n = Math.max(delBuf.length, addBuf.length);
      for (let i = 0; i < n; i += 1) {
        const row = el('div', 'diff-row');
        const left = el('span', 'diff-del', delBuf[i] == null ? '' : '− ' + delBuf[i]);
        const right = el('span', 'diff-add', addBuf[i] == null ? '' : '+ ' + addBuf[i]);
        row.append(left, right);
        frag.appendChild(row);
      }
      delBuf = [];
      addBuf = [];
    };
    for (const line of lines) {
      if (line.startsWith('-') && !line.startsWith('---')) {
        if (addBuf.length) flush();
        delBuf.push(line.slice(1));
      } else if (line.startsWith('+') && !line.startsWith('+++')) {
        addBuf.push(line.slice(1));
      } else if (line.startsWith('@@') || line.startsWith('---') || line.startsWith('+++')) {
        flush();
        frag.appendChild(el('div', 'diff-head', line));
      } else {
        flush();
        const row = el('div', 'diff-row diff-ctx');
        row.appendChild(el('span', 'diff-ctx-text', line.startsWith(' ') ? line.slice(1) : line));
        frag.appendChild(row);
      }
    }
    flush();
    node.appendChild(frag);
    node.classList.add('diff-view');
  }

  function cacheEls() {
    els.titleDot = $('#title-dot');
    els.titleStatusText = $('#title-status-text');
    els.newChatBtn = $('#new-chat-btn');
    els.searchInput = $('#conversation-search');
    els.conversationList = $('#conversation-list');
    els.convCount = $('#conv-count');
    els.memoryBtn = $('#memory-btn');
    els.memoryCount = $('#memory-count');
    els.workspaceBtn = $('#workspace-btn');
    els.statusDot = $('#status-dot');
    els.serverTitle = $('#server-title');
    els.serverSub = $('#server-sub');
    els.chatTitle = $('#chat-title');
    els.chatSubtitle = $('#chat-subtitle');
    els.modeToggle = $('#mode-toggle');
    els.modeLabel = $('#mode-label');
    els.renameChatBtn = $('#rename-chat-btn');
    els.deleteChatBtn = $('#delete-chat-btn');
    els.chatScroll = $('#chat-scroll');
    els.emptyState = $('#empty-state');
    els.messages = $('#messages');
    els.errorBanner = $('#error-banner');
    els.errorText = $('#error-text');
    els.errorRetry = $('#error-retry');
    els.errorClose = $('#error-close');
    els.input = $('#composer-input');
    els.composer = $('#composer');
    els.sendBtn = $('#send-btn');
    els.stopBtn = $('#stop-btn');
    els.stopLabel = $('#stop-label');
    els.toast = $('#toast');
    els.tasks = $('#tasks');
    // Approval
    els.approvalOverlay = $('#approval-overlay');
    els.approvalModal = $('#approval-modal');
    els.approvalTitle = $('#approval-title');
    els.approvalRisk = $('#approval-risk');
    els.approvalIcon = $('#approval-icon');
    els.approvalExact = $('#approval-exact');
    els.approvalCommandWrap = $('#approval-command-wrap');
    els.approvalCommand = $('#approval-command');
    els.approvalDetails = $('#approval-details');
    els.approvalPreviewWrap = $('#approval-preview-wrap');
    els.approvalPreviewLabel = $('#approval-preview-label');
    els.approvalPreview = $('#approval-preview');
    els.approvalNote = $('#approval-note');
    els.approvalAllow = $('#approval-allow');
    els.approvalDeny = $('#approval-deny');
    // Memory
    els.memoryOverlay = $('#memory-overlay');
    els.memoryClose = $('#memory-close');
    els.memoryList = $('#memory-list');
    els.memoryForm = $('#memory-form');
    els.memoryInput = $('#memory-input');
    els.memoryClear = $('#memory-clear');
    els.memoryDone = $('#memory-done');
    // Rename
    els.renameOverlay = $('#rename-overlay');
    els.renameForm = $('#rename-form');
    els.renameInput = $('#rename-input');
    els.renameCancel = $('#rename-cancel');
    // Confirm
    els.confirmOverlay = $('#confirm-overlay');
    els.confirmTitle = $('#confirm-title');
    els.confirmMessage = $('#confirm-message');
    els.confirmCancel = $('#confirm-cancel');
    els.confirmOk = $('#confirm-ok');
    // System prompt
    els.systemPromptOverlay = $('#system-prompt-overlay');
    els.systemPromptModal = $('#system-prompt-modal');
    els.systemPromptTitle = $('#system-prompt-title');
    els.systemPromptContent = $('#system-prompt-content');
    els.systemPromptCounter = $('#system-prompt-counter');
    els.systemPromptTokenEst = $('#system-prompt-token-est');
    els.systemPromptWarning = $('#system-prompt-warning');
    els.systemPromptError = $('#system-prompt-error');
    els.systemPromptSuccess = $('#system-prompt-success');
    els.systemPromptSave = $('#system-prompt-save');
    els.systemPromptRestore = $('#system-prompt-restore');
    els.systemPromptCancel = $('#system-prompt-cancel');
    els.systemPromptCopy = $('#system-prompt-copy');
    els.systemPromptBtn = $('#system-prompt-btn');
    els.systemPromptImport = $('#system-prompt-import');
    els.systemPromptExport = $('#system-prompt-export');
    els.systemPromptClose = $('#system-prompt-close');
    els.systemPromptFileInput = $('#system-prompt-file-input');
    // Étape, simulation, export, historique des runs, audit, banc
    els.statStep = $('#stat-step');
    els.simToggle = $('#sim-toggle');
    els.simLabel = $('#sim-label');
    els.exportChatBtn = $('#export-chat-btn');
    els.runsBtn = $('#runs-btn');
    els.runsOverlay = $('#runs-overlay');
    els.runsList = $('#runs-list');
    els.runsClose = $('#runs-close');
    els.runsDone = $('#runs-done');
    els.runsRefresh = $('#runs-refresh');
    els.auditBtn = $('#audit-btn');
    els.auditOverlay = $('#audit-overlay');
    els.auditList = $('#audit-list');
    els.auditEvent = $('#audit-event');
    els.auditQuery = $('#audit-query');
    els.auditRefresh = $('#audit-refresh');
    els.auditCount = $('#audit-count');
    els.auditClose = $('#audit-close');
    els.auditDone = $('#audit-done');
    els.benchBtn = $('#bench-btn');
    els.benchOverlay = $('#bench-overlay');
    els.benchTask = $('#bench-task');
    els.benchStart = $('#bench-start');
    els.benchLog = $('#bench-log');
    els.benchState = $('#bench-state');
    els.benchClose = $('#bench-close');
    els.benchDone = $('#bench-done');
    // Vague 4 : HUD étendu, palette, recherche, fichiers, prompts, sauvegardes.
    els.chipCtx = $('#chip-ctx');
    els.chipOutside = $('#chip-outside');
    els.statOutside = $('#stat-outside');
    els.modelSelect = $('#model-select');
    els.stepToggle = $('#step-toggle');
    els.stepLabel = $('#step-label');
    els.filesBtn = $('#files-btn');
    els.promptsBtn = $('#prompts-btn');
    els.findBar = $('#find-bar');
    els.findInput = $('#find-input');
    els.findCount = $('#find-count');
    els.findPrev = $('#find-prev');
    els.findNext = $('#find-next');
    els.findClose = $('#find-close');
    els.paletteOverlay = $('#palette-overlay');
    els.paletteInput = $('#palette-input');
    els.paletteList = $('#palette-list');
    els.planEditOverlay = $('#plan-edit-overlay');
    els.planEditInput = $('#plan-edit-input');
    els.planEditCancel = $('#plan-edit-cancel');
    els.planEditSave = $('#plan-edit-save');
    els.editMsgOverlay = $('#edit-msg-overlay');
    els.editMsgInput = $('#edit-msg-input');
    els.editMsgCancel = $('#edit-msg-cancel');
    els.editMsgSave = $('#edit-msg-save');
    els.filesOverlay = $('#files-overlay');
    els.filesClose = $('#files-close');
    els.filesDone = $('#files-done');
    els.filesList = $('#files-list');
    els.filesEditor = $('#files-editor');
    els.filesCurrent = $('#files-current');
    els.filesSave = $('#files-save');
    els.filesUndo = $('#files-undo');
    els.filesNew = $('#files-new');
    els.filesRefresh = $('#files-refresh');
    els.filesUp = $('#files-up');
    els.filesState = $('#files-state');
    els.promptsOverlay = $('#prompts-overlay');
    els.promptsClose = $('#prompts-close');
    els.promptsDone = $('#prompts-done');
    els.promptsList = $('#prompts-list');
    els.promptsHistory = $('#prompts-history');
    els.promptTitle = $('#prompt-title');
    els.promptContent = $('#prompt-content');
    els.promptSave = $('#prompt-save');
    els.promptSaveCurrent = $('#prompt-save-current');
    els.dropOverlay = $('#drop-overlay');
    els.profileBox = $('.profile-box');
    els.profileName = $('#profile-name');
    els.profileLanguage = $('#profile-language');
    els.profileStyle = $('#profile-style');
    els.profileLevel = $('#profile-level');
    els.profileSave = $('#profile-save');
    els.memorySuggestions = $('#memory-suggestions');
    els.backupCreate = $('#backup-create');
    els.backupsList = $('#backups-list');
    els.auditExportJson = $('#audit-export-json');
    els.auditExportCsv = $('#audit-export-csv');
    els.diagExportBtn = $('#diag-export-btn');
    els.benchHistory = $('#bench-history');
  }

  // ------------------------------------------------------------------ utilities
  function formatRelativeTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    const diff = (Date.now() - d.getTime()) / 1000;
    if (diff < 60) return "à l'instant";
    if (diff < 3600) return `il y a ${Math.floor(diff / 60)} min`;
    if (diff < 86400) return `il y a ${Math.floor(diff / 3600)} h`;
    return d.toLocaleDateString('fr-FR', { day: '2-digit', month: '2-digit' });
  }

  function formatDate(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleDateString('fr-FR', { day: '2-digit', month: 'short', year: 'numeric' });
  }

  function toast(message, isError) {
    if (!els.toast) return;
    clearTimeout(state.toastTimer);
    els.toast.textContent = message;
    els.toast.classList.toggle('error', Boolean(isError));
    els.toast.classList.remove('hidden');
    fx('sound', isError ? 'error' : 'ok');
    state.toastTimer = setTimeout(() => els.toast.classList.add('hidden'), 3000);
  }

  function showErrorBanner(message) {
    els.errorText.textContent = message || 'Une erreur est survenue.';
    show(els.errorBanner);
  }

  function hideErrorBanner() {
    hide(els.errorBanner);
  }

  function scrollToBottom(force) {
    if (!els.chatScroll) return;
    const sc = els.chatScroll;
    const near = sc.scrollHeight - sc.scrollTop - sc.clientHeight < 230;
    if (force || near) sc.scrollTop = sc.scrollHeight;
  }

  function focusComposer() {
    setTimeout(() => {
      try { els.input.focus(); } catch (_) {}
    }, 20);
  }

  function autoResizeInput() {
    const ta = els.input;
    ta.style.height = 'auto';
    ta.style.height = Math.min(Math.max(ta.scrollHeight, 24), 180) + 'px';
  }

  function updateComposer() {
    const hasText = els.input.value.trim().length > 0;
    els.sendBtn.disabled = state.streaming || !hasText;
    els.stopBtn.classList.toggle('hidden', !state.streaming);
    els.stopBtn.disabled = state.stopRequested;
    els.stopLabel.textContent = state.stopRequested ? 'Arrêt…' : 'Arrêter';
    const name = appName();
    els.input.placeholder = state.streaming
      ? `${name} répond… (cliquez sur Arrêter pour interrompre)`
      : `Écrivez un message à ${name}…`;
  }

  // ------------------------------------------------------------------ status
  function applyStatus(st, err) {
    const ok = Boolean(st && st.ollama && st.ollama.ok);
    els.statusDot.className = 'status-dot ' + (ok ? 'ok' : 'offline');
    els.titleDot.className = 'dot ' + (ok ? 'ok' : 'offline');
    if (ok) {
      els.serverTitle.textContent = 'RANA 9B prêt';
      els.serverSub.textContent = `Ollama ${(st.ollama.version || '').trim()} · 127.0.0.1`.replace('  ', ' ');
      els.titleStatusText.textContent = 'Modèle prêt';
    } else {
      els.serverTitle.textContent = st ? 'Ollama indisponible' : 'Moteur local indisponible';
      els.serverSub.textContent = (st && st.ollama && st.ollama.error) || err || 'Démarrez Ollama puis réessayez.';
      els.titleStatusText.textContent = 'Hors ligne';
    }
    if (st && typeof st.memories === 'number') {
      els.memoryCount.textContent = String(st.memories);
    }
    updateOutsideChip(st);
    fx('setStatus', ok ? st : st || null);
  }

  async function loadStatus(force) {
    try {
      const st = await window.desk.request('status', { refresh: Boolean(force) });
      state.status = st;
      applyStatus(st);
      return st;
    } catch (err) {
      state.status = null;
      applyStatus(null, err && err.message);
      return null;
    }
  }

  // ------------------------------------------------------------------ system prompt editor (P11)
  async function loadSystemPrompt() {
    try {
      const res = await window.desk.systemPrompt.get();
      state.systemPrompt.content = res.content || '';
      state.systemPrompt.savedContent = res.content || '';
      state.systemPrompt.originalContent = res.original_content || res.content || '';
      state.systemPrompt.dirty = false;
      state.systemPrompt.error = null;
      state.systemPrompt.success = null;
      renderSystemPrompt();
    } catch (err) {
      state.systemPrompt.error = err && err.message ? err.message : 'Impossible de charger le prompt.';
      renderSystemPrompt();
    }
  }

  function estimateTokens(text) {
    return Math.max(1, Math.ceil(text.length / 4));
  }

  function renderSystemPrompt() {
    const sp = state.systemPrompt;
    if (!els.systemPromptContent) return;
    els.systemPromptContent.value = sp.content;
    const charCount = sp.content.length;
    const tokenEst = estimateTokens(sp.content);
    els.systemPromptCounter.textContent = `${charCount} caractère(s)`;
    els.systemPromptTokenEst.textContent = `~${tokenEst} token(s)`;
    // Warning si le prompt dépasse 25% du contexte (1024 tokens sur 4096)
    if (tokenEst > 1024) {
      els.systemPromptWarning.textContent = `Attention : le prompt occupe ~${Math.round((tokenEst / 4096) * 100)}% du contexte (4096 tokens).`;
      show(els.systemPromptWarning);
    } else {
      hide(els.systemPromptWarning);
    }
    // État des boutons
    els.systemPromptSave.disabled = !sp.dirty || sp.saving;
    els.systemPromptRestore.disabled = sp.content === sp.originalContent || sp.saving;
    els.systemPromptCopy.disabled = !sp.content || sp.saving;
    // Affichage erreur/succès
    els.systemPromptError.textContent = sp.error || '';
    els.systemPromptSuccess.textContent = sp.success || '';
    if (sp.error) show(els.systemPromptError); else hide(els.systemPromptError);
    if (sp.success) show(els.systemPromptSuccess); else hide(els.systemPromptSuccess);
  }

  function onSystemPromptInput() {
    const sp = state.systemPrompt;
    const newContent = els.systemPromptContent.value;
    sp.content = newContent;
    sp.dirty = newContent !== sp.savedContent;
    sp.error = null;
    sp.success = null;
    renderSystemPrompt();
  }

  async function saveSystemPrompt() {
    const sp = state.systemPrompt;
    if (!sp.dirty || sp.saving) return;
    sp.saving = true;
    sp.error = null;
    sp.success = null;
    renderSystemPrompt();
    try {
      await window.desk.systemPrompt.save(sp.content);
      state.systemPrompt.savedContent = sp.content;
      state.systemPrompt.dirty = false;
      state.systemPrompt.saving = false;
      state.systemPrompt.success = 'Prompt enregistré avec succès.';
      renderSystemPrompt();
    } catch (err) {
      state.systemPrompt.saving = false;
      state.systemPrompt.error = err && err.message ? err.message : 'Erreur lors de l’enregistrement.';
      renderSystemPrompt();
    }
  }

  async function restoreSystemPrompt() {
    if (!confirm('Restaurer le prompt système original NEXUS-Ω ? Toutes les modifications non enregistrées seront perdues.')) return;
    state.systemPrompt.saving = true;
    state.systemPrompt.error = null;
    state.systemPrompt.success = null;
    renderSystemPrompt();
    try {
      const res = await window.desk.systemPrompt.restore();
      state.systemPrompt.content = res.content || '';
      state.systemPrompt.savedContent = res.content || '';
      state.systemPrompt.originalContent = res.content || '';
      state.systemPrompt.dirty = false;
      state.systemPrompt.saving = false;
      state.systemPrompt.success = 'Prompt restauré à l’original NEXUS-Ω.';
      renderSystemPrompt();
    } catch (err) {
      state.systemPrompt.saving = false;
      state.systemPrompt.error = err && err.message ? err.message : 'Erreur lors de la restauration.';
      renderSystemPrompt();
    }
  }

  function cancelSystemPrompt() {
    state.systemPrompt.content = state.systemPrompt.savedContent;
    state.systemPrompt.dirty = false;
    state.systemPrompt.error = null;
    state.systemPrompt.success = null;
    renderSystemPrompt();
  }

  function copySystemPrompt() {
    const content = state.systemPrompt.content;
    if (!content) return;
    window.desk.copyText(content).then(() => {
      state.systemPrompt.success = 'Prompt copié dans le presse-papiers.';
      renderSystemPrompt();
      setTimeout(() => {
        state.systemPrompt.success = null;
        renderSystemPrompt();
      }, 2000);
    }).catch(() => {
      state.systemPrompt.error = 'Copie impossible.';
      renderSystemPrompt();
    });
  }

  function importSystemPrompt() {
    if (!els.systemPromptFileInput) return;
    els.systemPromptFileInput.value = '';
    els.systemPromptFileInput.click();
    els.systemPromptFileInput.onchange = async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      try {
        const text = await file.text();
        state.systemPrompt.content = text;
        state.systemPrompt.dirty = text !== state.systemPrompt.savedContent;
        state.systemPrompt.error = null;
        state.systemPrompt.success = null;
        renderSystemPrompt();
      } catch (err) {
        state.systemPrompt.error = 'Import impossible.';
        renderSystemPrompt();
      }
      els.systemPromptFileInput.value = '';
    };
  }

  function exportSystemPrompt() {
    const content = state.systemPrompt.content;
    if (!content) return;
    const blob = new Blob([content], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'system_prompt.txt';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    state.systemPrompt.success = 'Prompt exporté en TXT.';
    renderSystemPrompt();
    setTimeout(() => {
      state.systemPrompt.success = null;
      renderSystemPrompt();
    }, 2000);
  }

  function openSystemPromptModal() {
    loadSystemPrompt();
    show(els.systemPromptOverlay);
  }

  function closeSystemPromptModal() {
    hide(els.systemPromptOverlay);
  }

  async function loadMode() {
    try {
      const res = await window.desk.mode.get();
      if (res) {
        if (typeof res.auto_approve === 'boolean') state.autoApprove = res.auto_approve;
        state.permissionLevel = res.level || (res.auto_approve ? 'total' : 'standard');
        state.autoApprove = state.permissionLevel === 'total';
        state.stepByStep = Boolean(res.step_by_step);
        applyMode();
        applyStepByStep();
      }
    } catch (err) {
      // Le mode n'est pas critique : on reste sur le défaut (manuel).
      console.error('mode.get failed', err);
    }
  }

  function applyMode() {
    if (!els.modeToggle || !els.modeLabel) return;
    const level = state.permissionLevel || (state.autoApprove ? 'total' : 'standard');
    state.autoApprove = level === 'total';
    els.modeToggle.classList.toggle('on', state.autoApprove);
    els.modeToggle.classList.toggle('readonly', level === 'lecture');
    els.modeLabel.textContent = level === 'total' ? 'AUTO' : level === 'lecture' ? 'LECTURE' : 'MANUEL';
    els.modeToggle.setAttribute('aria-pressed', String(level !== 'standard'));
    els.modeToggle.title = level === 'total'
      ? 'Mode total : accès complet au PC, tous les outils sans confirmation'
      : level === 'lecture'
        ? 'Mode lecture seule : seuls les outils de lecture sont autorisés'
        : 'Mode standard : confirmation requise avant chaque action';
  }

  async function toggleMode() {
    if (state.streaming) {
      toast("Impossible de changer de mode pendant une réponse en cours.");
      return;
    }
    const order = ['standard', 'total', 'lecture'];
    const next = order[(order.indexOf(state.permissionLevel) + 1) % order.length];
    try {
      const res = await window.desk.request('mode.set', { level: next });
      state.permissionLevel = (res && res.level) || next;
      state.autoApprove = state.permissionLevel === 'total';
      applyMode();
      toast(state.permissionLevel === 'total'
        ? 'Mode total activé : outils sans confirmation, accès complet'
        : state.permissionLevel === 'lecture'
          ? 'Mode lecture seule activé'
          : 'Mode standard activé : confirmation avant chaque action');
    } catch (err) {
      toast((err && err.message) || 'Changement de mode impossible.', true);
    }
  }

  function applyStepByStep() {
    if (!els.stepToggle || !els.stepLabel) return;
    els.stepToggle.classList.toggle('active', state.stepByStep);
    els.stepToggle.setAttribute('aria-pressed', String(state.stepByStep));
    els.stepLabel.textContent = state.stepByStep ? 'ON' : 'OFF';
  }

  async function toggleStepByStep() {
    try {
      const res = await window.desk.request('mode.set', { step_by_step: !state.stepByStep });
      state.stepByStep = Boolean(res && res.step_by_step);
      applyStepByStep();
      toast(state.stepByStep ? 'Mode pas à pas activé : une étape par clic sur Continuer.' : 'Mode pas à pas désactivé.');
    } catch (err) {
      toast((err && err.message) || 'Changement impossible.', true);
    }
  }

  async function loadModels() {
    if (!els.modelSelect) return;
    try {
      const res = await window.desk.request('model.list', {});
      state.models = Array.isArray(res && res.models) ? res.models : [];
      state.activeModel = (res && res.active) || '';
      els.modelSelect.replaceChildren();
      const list = state.models.slice();
      if (state.activeModel && !list.includes(state.activeModel)) list.unshift(state.activeModel);
      for (const name of list) {
        const opt = el('option', '', name);
        opt.value = name;
        if (name === state.activeModel) opt.selected = true;
        els.modelSelect.appendChild(opt);
      }
    } catch (_) {}
  }

  async function changeModel() {
    if (!els.modelSelect) return;
    const model = els.modelSelect.value;
    if (!model || model === state.activeModel) return;
    try {
      const res = await window.desk.request('model.set', { model });
      state.activeModel = (res && res.model) || model;
      toast(`Modèle actif : ${state.activeModel}`);
    } catch (err) {
      toast((err && err.message) || 'Changement de modèle impossible.', true);
      els.modelSelect.value = state.activeModel;
    }
  }

  function updateOutsideChip(st) {
    const info = st && st.outside_access;
    const count = Number(info && info.count) || 0;
    if (els.chipOutside) els.chipOutside.classList.toggle('hidden', count <= 0);
    if (els.statOutside) els.statOutside.textContent = String(count);
    if (els.auditBtn) els.auditBtn.classList.toggle('has-alert', count > 0);
  }

  // ------------------------------------------------------------------ conversations
  async function refreshConversations() {
    const seq = ++state.convSeq;
    const query = state.searchQuery;
    try {
      const list = await window.desk.request('conversations.list', { query });
      if (seq !== state.convSeq) return;
      state.conversations = Array.isArray(list) ? list : [];
      if (state.activeId) {
        const found = state.conversations.find((c) => c.id === state.activeId);
        if (found && state.activeMeta) {
          state.activeMeta.title = found.title;
          state.activeMeta.updated_at = found.updated_at;
        }
      }
      renderConversationList();
      renderHeader();
    } catch (err) {
      console.error('conversations list failed', err);
    }
  }

  function renderConversationList() {
    const listEl = els.conversationList;
    // FLIP : on mémorise la position des entrées déjà présentes pour faire glisser
    // les discussions qui se déplacent, et faire entrer celles qui arrivent.
    const prevRects = new Map();
    const hadItems = Array.from(listEl.children).some((c) => c.dataset && c.dataset.id);
    if (hadItems && !fxReduced()) {
      Array.from(listEl.children).forEach((child) => {
        if (child.dataset && child.dataset.id) prevRects.set(String(child.dataset.id), child.getBoundingClientRect().top);
      });
    }
    const animate = prevRects.size > 0;
    listEl.replaceChildren();
    if (els.convCount) els.convCount.textContent = String(state.conversations.length);
    if (!state.conversations.length) {
      const msg = state.searchQuery
        ? 'Aucune discussion ne correspond à votre recherche.'
        : 'Aucune discussion. Cliquez sur « Nouvelle discussion » pour commencer.';
      listEl.appendChild(el('div', 'conv-empty', msg));
      return;
    }
    for (const conv of state.conversations) {
      const item = el('div', 'conv-item' + (conv.id === state.activeId ? ' active' : ''));
      item.dataset.testid = 'conv-item';
      item.dataset.id = conv.id;
      const main = el('div', 'conv-main');
      const title = el('div', 'conv-title', conv.title || 'Nouvelle discussion');
      title.title = conv.title || '';
      const preview = el('div', 'conv-preview', conv.preview || 'Aucun message pour le moment');
      main.append(title, preview);
      if (conv.run_status) {
        const statusText = String(conv.run_status);
        main.appendChild(el('span', 'conv-status conv-status--' + statusText.replace(/\s+/g, '-'), statusText));
      }
      const time = el('span', 'conv-time', formatRelativeTime(conv.updated_at));
      const actions = el('div', 'conv-actions');
      const renameBtn = el('button', 'icon-btn tiny');
      renameBtn.type = 'button';
      renameBtn.dataset.testid = 'conv-rename';
      renameBtn.title = 'Renommer';
      renameBtn.innerHTML = ICON_PENCIL;
      renameBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        openRenameModal(conv);
      });
      const delBtn = el('button', 'icon-btn tiny danger-hover');
      delBtn.type = 'button';
      delBtn.dataset.testid = 'conv-delete';
      delBtn.title = 'Supprimer';
      delBtn.innerHTML = ICON_TRASH;
      delBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        askDeleteConversation(conv);
      });
      actions.append(renameBtn, delBtn);
      item.append(main, time, actions);
      item.addEventListener('click', () => selectConversation(conv.id));
      listEl.appendChild(item);
      if (animate) {
        const key = String(conv.id);
        if (!prevRects.has(key)) {
          item.classList.add('conv-enter');
        } else {
          const dy = prevRects.get(key) - item.getBoundingClientRect().top;
          if (Math.abs(dy) > 1.5 && typeof item.animate === 'function') {
            item.animate(
              [{ transform: `translateY(${dy.toFixed(1)}px)` }, { transform: 'translateY(0)' }],
              { duration: 280, easing: 'cubic-bezier(.2, .8, .2, 1)' }
            );
          }
        }
      }
    }
  }

  async function selectConversation(id) {
    if (state.streaming) {
      if (id !== state.activeId) toast("Réponse en cours. Arrêtez-la avant de changer de discussion.");
      return;
    }
    const seq = ++state.selectSeq;
    try {
      const conv = await window.desk.request('conversations.get', { id });
      if (seq !== state.selectSeq) return;
      state.activeId = conv.id;
      state.activeMeta = { id: conv.id, title: conv.title, created_at: conv.created_at, updated_at: conv.updated_at };
      state.messages = conv.messages || [];
      hideErrorBanner();
      fx('setCore', 'idle');
      renderMessages();
      renderConversationList();
      renderHeader();
      updateComposer();
      focusComposer();
    } catch (err) {
      toast((err && err.message) || 'Discussion introuvable.', true);
    }
  }

  async function createNewConversation() {
    if (state.streaming) {
      toast("Réponse en cours. Arrêtez-la avant de créer une autre discussion.");
      return;
    }
    try {
      const conv = await window.desk.request('conversations.create', {});
      state.selectSeq += 1;
      state.activeId = conv.id;
      state.activeMeta = conv;
      state.messages = [];
      state.searchQuery = '';
      els.searchInput.value = '';
      state.conversations = [conv, ...state.conversations.filter((c) => c.id !== conv.id)];
      hideErrorBanner();
      fx('setCore', 'idle');
      renderConversationList();
      renderMessages();
      renderHeader();
      updateComposer();
      focusComposer();
    } catch (err) {
      toast((err && err.message) || 'Création impossible.', true);
    }
  }

  function renderHeader() {
    const hasActive = Boolean(state.activeId);
    els.chatTitle.textContent = hasActive && state.activeMeta ? state.activeMeta.title : appName();
    if (state.streaming) {
      els.chatSubtitle.textContent = 'Réponse en cours…';
    } else if (hasActive && state.messages.length) {
      els.chatSubtitle.textContent = 'Discussion enregistrée localement · RANA 9B';
    } else {
      els.chatSubtitle.textContent = brand().subtitle || 'Assistant local gratuit · vos données restent sur ce PC';
    }
    els.renameChatBtn.disabled = !hasActive || state.streaming;
    els.deleteChatBtn.disabled = !hasActive || state.streaming;
    if (els.exportChatBtn) els.exportChatBtn.disabled = !hasActive || !state.messages.length;
  }

  // ------------------------------------------------------------------ tâches (barre de tâches dynamique)
  function renderTasks(tasks) {
    if (!els.tasks) return;
    els.tasks.replaceChildren();
    const list = Array.isArray(tasks) ? tasks : [];
    if (!list.length) {
      els.tasks.appendChild(el('div', 'tasks-empty', 'Aucune tâche en cours.'));
      return;
    }
    const listEl = el('div', 'tasks-list');
    for (const t of list) {
      const status = t.status || 'pending';
      const item = el('div', 'task-item task-' + status);
      item.dataset.testid = 'task-item';
      item.dataset.id = String(t.id == null ? '' : t.id);
      const badge = el('span', 'task-badge', status);
      const title = el('span', 'task-title', t.label || t.name || 'Tâche');
      const detail = el('span', 'task-detail', t.detail || '');
      item.append(badge, title, detail);
      listEl.appendChild(item);
    }
    els.tasks.appendChild(listEl);
  }

  function renderMissionState() {
    const ms = state.missionState;
    if (!ms) return;
    const el = $('#mission-state');
    if (!el) return;
    const label = {
      understand: 'Compréhension',
      explore: 'Exploration',
      plan: 'Planification',
      execute: 'Exécution',
      observe: 'Observation',
      verify: 'Vérification',
      replan: 'Replanification',
      complete: 'Terminé',
      blocked: 'Bloqué',
      cancelled: 'Annulé',
    }[ms.state] || ms.state;
    el.textContent = label;
    el.className = 'mission-badge mission-' + ms.state;
    const remainingEl = $('#mission-remaining');
    if (remainingEl) remainingEl.textContent = String(ms.remaining ?? 0);
    const stepEl = $('#mission-step');
    if (stepEl) stepEl.textContent = String(ms.step_count ?? 0);
  }

  // ------------------------------------------------------------------ message rendering
  function makeAssistantShell() {
    const wrap = el('div', 'message assistant');
    wrap.dataset.testid = 'message-assistant';
    wrap.dataset.role = 'assistant';
    const avatar = el('div', 'avatar');
    avatar.innerHTML = LOGO_SVG;
    const body = el('div', 'msg-body');
    const head = el('div', 'msg-head');
    head.append(el('span', 'msg-author', appName()), el('span', 'local-badge', 'local'));
    const planSlot = el('div', 'plan-slot');
    const timelineSlot = el('div', 'timeline-slot');
    const contentEl = el('div', 'msg-content markdown');
    const sourcesSlot = el('div', 'sources-slot');
    body.append(head, planSlot, timelineSlot, contentEl, sourcesSlot);
    wrap.append(avatar, body);
    return {
      el: wrap,
      avatar,
      body,
      head,
      planSlot,
      timelineSlot,
      contentEl,
      sourcesSlot,
      text: '',
      events: [],
      plan: null,
      sources: [],
      toolEls: new Map(),
      hasContent: false,
    };
  }

  function buildPlanCard(plan) {
    if (!plan || !Array.isArray(plan.steps) || !plan.steps.length) return null;
    const total = plan.steps.length;
    const done = Math.max(0, Math.min(total, Number(plan.done) || 0));
    const card = el('div', 'plan-card');
    card.dataset.testid = 'plan-card';
    const head = el('div', 'plan-head');
    const title = el('span', 'plan-title');
    title.innerHTML = ICON_PLAN + '<span>Plan de travail</span>';
    const count = el('span', 'plan-count', `${done}/${total} étapes`);
    count.dataset.testid = 'plan-count';
    head.append(title, count);
    const editBtn = el('button', 'btn secondary small plan-edit', 'Modifier');
    editBtn.type = 'button';
    editBtn.dataset.testid = 'plan-edit';
    editBtn.title = 'Modifier les étapes du plan avant de continuer';
    editBtn.addEventListener('click', () => openPlanEdit(plan));
    head.appendChild(editBtn);
    if (done < total) {
      const cont = el('button', 'btn secondary small plan-continue', 'Continuer');
      cont.type = 'button';
      cont.dataset.testid = 'plan-continue';
      cont.title = 'Relancer le travail sur les étapes restantes';
      cont.addEventListener('click', () => {
        if (state.streaming) return;
        els.input.value = "Continue le plan là où il s'est arrêté : termine les étapes restantes, relance les tests et coche le plan.";
        autoResizeInput();
        updateComposer();
        sendMessage();
      });
      head.appendChild(cont);
    }
    const bar = el('div', 'plan-bar');
    const fill = el('div', 'plan-bar-fill');
    fill.style.width = Math.round((done / total) * 100) + '%';
    bar.appendChild(fill);
    const list = el('ol', 'plan-steps');
    plan.steps.forEach((stepText, idx) => {
      const status = idx < done ? 'completed' : idx === done && done < total ? 'current' : 'pending';
      const li = el('li', 'plan-step ' + status);
      li.dataset.testid = 'plan-step';
      li.dataset.status = status;
      const icon = el('span', 'step-icon', status === 'completed' ? '✓' : status === 'current' ? '●' : '○');
      li.append(icon, el('span', 'step-text', stepText));
      list.appendChild(li);
    });
    card.append(head, bar, list);
    return card;
  }

  function buildToolItem(ev) {
    const denied = Boolean(ev.denied);
    const ok = Boolean(ev.ok);
    const cls = denied ? 'denied' : ok ? 'ok' : 'failed';
    const details = el('details', 'tool-item ' + cls);
    details.dataset.testid = 'tool-item';
    details.dataset.tool = ev.name || '';
    details.dataset.state = cls;
    const summary = el('summary');
    summary.appendChild(el('span', 'tool-status', cls === 'ok' ? '✓' : cls === 'denied' ? '⊘' : '✕'));
    summary.appendChild(el('span', 'tool-label', ev.label || ev.name || 'Outil'));
    if (ev.detail) summary.appendChild(el('span', 'tool-detail', ev.detail));
    summary.appendChild(el('span', 'tool-summary', ev.summary || (ok ? 'Terminé' : 'Erreur')));
    summary.appendChild(el('span', 'caret', '▾'));
    details.appendChild(summary);
    const output = String(ev.output_preview || ev.summary || 'Aucune sortie.');
    const outEl = el('pre', 'tool-output');
    renderDiffInto(outEl, output);
    details.appendChild(outEl);
    return details;
  }

  function buildRunningTool(ev) {
    const details = el('details', 'tool-item running no-output');
    details.dataset.testid = 'tool-item';
    details.dataset.tool = ev.name || '';
    details.dataset.state = 'running';
    const summary = el('summary');
    const status = el('span', 'tool-status');
    status.innerHTML = '<span class="mini-spinner"></span>';
    summary.appendChild(status);
    summary.appendChild(el('span', 'tool-label', ev.label || ev.name || 'Outil'));
    if (ev.detail) summary.appendChild(el('span', 'tool-detail', ev.detail));
    summary.appendChild(el('span', 'tool-summary', 'En cours…'));
    summary.appendChild(el('span', 'caret', '▾'));
    details.appendChild(summary);
    return details;
  }

  function buildSourcesCard(sources) {
    const card = el('div', 'sources-card');
    card.dataset.testid = 'sources-card';
    card.appendChild(el('div', 'sources-title', 'Sources citées'));
    const list = el('div', 'sources-list');
    const seen = new Set();
    for (const s of sources) {
      if (!s || !s.source) continue;
      const key = s.source + '|' + (s.page == null ? '' : s.page);
      if (seen.has(key)) continue;
      seen.add(key);
      const chip = el('span', 'source-chip');
      chip.dataset.testid = 'source-chip';
      chip.textContent = s.page != null ? `${s.source} · page ${s.page}` : String(s.source);
      if (s.snippet) chip.title = s.snippet;
      list.appendChild(chip);
    }
    card.appendChild(list);
    return card;
  }

  function buildRunReport(msg) {
    const meta = msg.meta || {};
    const s = meta.session_summary || {};
    const lines = ['# Rapport de run', ''];
    if (s.objective) lines.push(`Objectif : ${s.objective}`, '');
    lines.push(`Statut : ${s.status || meta.status || 'terminé'}`);
    const files = s.files_modified || meta.files_modified || [];
    lines.push(`Fichiers modifiés (${files.length}) : ${files.join(', ') || 'aucun'}`);
    lines.push(`Tests : ${s.tests_passed || meta.tests_passed || 0} OK / ${s.tests_failed || meta.tests_failed || 0} KO`);
    lines.push(`Étapes : ${s.steps_taken || meta.steps_taken || 0}`);
    const dod = s.definition_of_done || meta.definition_of_done || [];
    if (dod.length) {
      lines.push('', '## Définition de terminé');
      for (const c of dod) lines.push(`- [${c.ok ? 'x' : ' '}] ${c.label}${c.detail ? ' — ' + c.detail : ''}`);
    }
    const plan = s.plan || meta.plan;
    if (plan && Array.isArray(plan.steps) && plan.steps.length) {
      const done = Number(plan.done) || 0;
      lines.push('', '## Plan');
      plan.steps.forEach((st, i) => lines.push(`${i < done ? '- [x]' : '- [ ]'} ${st}`));
      if (Array.isArray(s.todo) && s.todo.length) lines.push('', 'Reste à faire : ' + s.todo.join(' ; '));
    }
    if (Array.isArray(meta.events) && meta.events.length) {
      const tools = meta.events.filter((e) => e && e.type === 'tool');
      lines.push('', `## Outils (${tools.length})`);
      for (const t of tools.slice(0, 40)) lines.push(`- ${t.ok ? 'OK' : 'KO'} ${t.label || t.name}${t.detail ? ' — ' + t.detail : ''}`);
    }
    return redactSecretsClient(lines.join('\n'));
  }

  function addMessageActions(wrap, msg, shell) {
    const actions = el('div', 'msg-actions');
    const addBtn = (label, title, fn, extraClass) => {
      const b = el('button', 'msg-action' + (extraClass ? ' ' + extraClass : ''), label);
      b.type = 'button';
      b.title = title || label;
      b.addEventListener('click', (e) => { e.stopPropagation(); fn(); });
      actions.appendChild(b);
      return b;
    };
    if (msg.id != null) {
      if (msg.role === 'user') {
        addBtn('Modifier', 'Modifier ce message et relancer', () => openEditMsgModal(msg));
      } else {
        if (msg.meta && msg.meta.session_summary) {
          addBtn('Rapport', 'Copier le rapport structuré du run', async () => {
            try {
              await window.desk.copyText(buildRunReport(msg));
              toast('Rapport copié.');
            } catch (_) {
              toast('Copie impossible.', true);
            }
          });
        }
        addBtn('Régénérer', 'Supprimer cette réponse et relancer la demande', () => regenerateFromMessage(msg));
      }
      addBtn('Forker', "Dupliquer la discussion jusqu'ici dans une nouvelle discussion", () => forkFromMessage(msg));
      addBtn(msg.pinned ? 'Désépingler' : 'Épingler', 'Toujours rappeler ce message au modèle', () => togglePinMessage(msg, wrap));
    }
    (shell ? shell.body : wrap).appendChild(actions);
    if (msg.pinned) wrap.classList.add('msg-pinned');
  }

  function buildMessageEl(msg) {
    if (msg.role === 'user') {
      const wrap = el('div', 'message user');
      wrap.dataset.testid = 'message-user';
      if (msg.id != null) wrap.dataset.messageId = String(msg.id);
      wrap.appendChild(el('div', 'user-bubble', msg.content || ''));
      addMessageActions(wrap, msg, null);
      return wrap;
    }
    const shell = makeAssistantShell();
    shell.el.dataset.messageId = msg.id != null ? String(msg.id) : '';
    const meta = msg.meta || {};
    if (meta.cancelled) shell.head.appendChild(el('span', 'cancelled-badge', 'Réponse arrêtée'));
    const planCard = buildPlanCard(meta.plan);
    if (planCard) shell.planSlot.appendChild(planCard);
    for (const ev of meta.events || []) {
      if (ev && ev.type === 'tool') shell.timelineSlot.appendChild(buildToolItem(ev));
    }
    const content = msg.content || '';
    shell.contentEl.innerHTML = DeskMarkdown.render(content);
    if (content.trim()) shell.contentEl.classList.add('has-text');
    if (Array.isArray(meta.sources) && meta.sources.length) {
      shell.sourcesSlot.appendChild(buildSourcesCard(meta.sources));
    }
    addMessageActions(shell.el, msg, shell);
    shell.text = content;
    return shell.el;
  }

  // ------------------------------------------------------------------ édition, régénération, fork, épinglage
  function openEditMsgModal(msg) {
    if (state.streaming) {
      toast("Réponse en cours. Arrêtez-la avant de modifier un message.");
      return;
    }
    state.editMsgId = msg.id;
    els.editMsgInput.value = msg.content || '';
    show(els.editMsgOverlay);
    setTimeout(() => { try { els.editMsgInput.focus(); } catch (_) {} }, 30);
  }

  async function rewindToMessage(messageId, inclusive) {
    const res = await window.desk.request('conversations.rewind', {
      id: state.activeId,
      message_id: messageId,
      inclusive: inclusive !== false,
    });
    if (res && res.conversation) {
      state.messages = res.conversation.messages || [];
      renderMessages();
      renderHeader();
    }
    return res;
  }

  async function submitEditMsg() {
    const text = els.editMsgInput.value.trim();
    if (!text) return;
    if (state.editMsgId == null || !state.activeId) return;
    const id = state.editMsgId;
    hide(els.editMsgOverlay);
    try {
      await rewindToMessage(id, true);
      els.input.value = text;
      autoResizeInput();
      updateComposer();
      sendMessage();
    } catch (err) {
      toast((err && err.message) || 'Modification impossible.', true);
    }
  }

  async function regenerateFromMessage(msg) {
    if (state.streaming) {
      toast("Réponse en cours. Arrêtez-la avant de régénérer.");
      return;
    }
    const idx = state.messages.findIndex((m) => m.id === msg.id);
    let userMsg = null;
    if (idx >= 0) {
      for (let i = idx; i >= 0; i -= 1) {
        if (state.messages[i].role === 'user' && state.messages[i].id != null) {
          userMsg = state.messages[i];
          break;
        }
      }
    }
    if (!userMsg) userMsg = [...state.messages].reverse().find((m) => m.role === 'user' && m.id != null);
    if (!userMsg) return;
    try {
      await rewindToMessage(userMsg.id, true);
      els.input.value = userMsg.content || '';
      autoResizeInput();
      updateComposer();
      sendMessage();
    } catch (err) {
      toast((err && err.message) || 'Régénération impossible.', true);
    }
  }

  async function forkFromMessage(msg) {
    if (!state.activeId || msg.id == null) return;
    if (state.streaming) {
      toast("Réponse en cours. Arrêtez-la avant de dupliquer la discussion.");
      return;
    }
    try {
      const conv = await window.desk.request('conversations.fork', { id: state.activeId, message_id: msg.id });
      await refreshConversations();
      await selectConversation(conv.id);
      toast('Discussion dupliquée jusqu\'ici.');
    } catch (err) {
      toast((err && err.message) || 'Duplication impossible.', true);
    }
  }

  async function togglePinMessage(msg, wrap) {
    try {
      const res = await window.desk.request('messages.pin', { message_id: msg.id, pinned: !msg.pinned });
      msg.pinned = Boolean(res && res.pinned);
      wrap.classList.toggle('msg-pinned', msg.pinned);
      const btn = Array.from(wrap.querySelectorAll('.msg-action')).find((b) => /pingler/i.test(b.textContent || ''));
      if (btn) btn.textContent = msg.pinned ? 'Désépingler' : 'Épingler';
      toast(msg.pinned ? 'Message épinglé : il sera toujours rappelé au modèle.' : 'Message désépinglé.');
    } catch (err) {
      toast((err && err.message) || 'Épinglage impossible.', true);
    }
  }

  // ------------------------------------------------------------------ édition du plan
  function openPlanEdit(plan) {
    if (state.streaming) {
      toast("Réponse en cours. Arrêtez-la avant de modifier le plan.");
      return;
    }
    if (!state.activeId) return;
    state.planEditPlan = { steps: (plan && plan.steps ? plan.steps.slice() : []), done: Number(plan && plan.done) || 0 };
    els.planEditInput.value = state.planEditPlan.steps.join('\n');
    show(els.planEditOverlay);
    setTimeout(() => { try { els.planEditInput.focus(); } catch (_) {} }, 30);
  }

  async function savePlanEdit() {
    const steps = els.planEditInput.value.split('\n').map((s) => s.trim()).filter(Boolean);
    if (!steps.length) {
      toast('Le plan doit contenir au moins une étape.', true);
      return;
    }
    if (!state.activeId) return;
    const done = Math.min(steps.length, Number(state.planEditPlan && state.planEditPlan.done) || 0);
    try {
      await window.desk.request('plan.update', { conversation_id: state.activeId, steps, done });
      hide(els.planEditOverlay);
      for (const m of state.messages) {
        if (m.meta && m.meta.plan) m.meta.plan = { ...m.meta.plan, steps, done };
      }
      renderMessages();
      toast('Plan enregistré. Il sera utilisé au prochain Continuer.');
    } catch (err) {
      toast((err && err.message) || 'Enregistrement du plan impossible.', true);
    }
  }

  function renderMessages() {
    els.messages.replaceChildren();
    if (!state.activeId || !state.messages.length) {
      show(els.emptyState);
      return;
    }
    hide(els.emptyState);
    for (const msg of state.messages) els.messages.appendChild(buildMessageEl(msg));
    scrollToBottom(true);
  }

  function appendUserMessage(text) {
    hide(els.emptyState);
    const wrap = el('div', 'message user');
    wrap.dataset.testid = 'message-user';
    wrap.appendChild(el('div', 'user-bubble', text));
    els.messages.appendChild(wrap);
    scrollToBottom(true);
  }

  // ------------------------------------------------------------------ streaming content
  function beginStreamingTurn() {
    if (state.current) return;
    hide(els.emptyState);
    const shell = makeAssistantShell();
    shell.el.classList.add('streaming');
    const thinking = el('div', 'thinking-line');
    const spinner = el('span', 'mini-spinner');
    thinking.append(spinner, el('span', '', `${appName()} prépare sa réponse…`));
    shell.contentEl.appendChild(thinking);
    els.messages.appendChild(shell.el);
    state.current = shell;
    scrollToBottom(true);
  }

  function renderCurrentContent(cur) {
    if (!cur) return;
    if (cur.text.trim()) {
      cur.hasContent = true;
      cur.contentEl.classList.add('has-text');
      cur.contentEl.innerHTML = DeskMarkdown.render(cur.text);
    }
  }

  function scheduleContentRender() {
    const cur = state.current;
    if (!cur || state.renderScheduled) return;
    state.renderScheduled = true;
    requestAnimationFrame(() => {
      state.renderScheduled = false;
      if (state.current === cur) {
        renderCurrentContent(cur);
        scrollToBottom(false);
      }
    });
  }

  function refreshCurrentPlan(cur) {
    if (!cur) return;
    cur.planSlot.replaceChildren();
    const card = buildPlanCard(cur.plan);
    if (card) cur.planSlot.appendChild(card);
  }

  function refreshCurrentSources(cur) {
    if (!cur) return;
    cur.sourcesSlot.replaceChildren();
    if (cur.sources && cur.sources.length) cur.sourcesSlot.appendChild(buildSourcesCard(cur.sources));
  }

  // Télémétrie réelle : tokens/s et occupation du contexte à partir des statistiques
  // Ollama enregistrées dans message.meta.usage (aucun calcul inventé).
  function applyUsageFromMessage(msg) {
    const usage = msg && msg.meta && Array.isArray(msg.meta.usage) ? msg.meta.usage : null;
    if (!usage || !usage.length) return;
    let tokens = 0;
    let durationMs = 0;
    let ctxUsed = null;
    for (const u of usage) {
      if (!u || typeof u !== 'object') continue;
      const ev = Number(u.eval_count);
      const dur = Number(u.eval_duration_ms);
      if (Number.isFinite(ev) && ev > 0) tokens += ev;
      if (Number.isFinite(dur) && dur > 0) durationMs += dur;
      const promptCount = Number(u.prompt_eval_count);
      if (Number.isFinite(promptCount) && promptCount > 0) {
        ctxUsed = promptCount + (Number.isFinite(ev) && ev > 0 ? ev : 0);
      }
    }
    const tps = tokens > 0 && durationMs > 0 ? tokens / (durationMs / 1000) : null;
    fx('setUsage', { tps, ctxUsed, calls: usage.length, tokens });
  }

  function finalizeAssistant(msg) {
    const fresh = buildMessageEl(msg);
    fresh.classList.add('msg-final');
    if (state.current) {
      state.current.el.replaceWith(fresh);
      state.current = null;
    } else {
      els.messages.appendChild(fresh);
    }
    applyUsageFromMessage(msg);
    scrollToBottom(false);
  }

  // ------------------------------------------------------------------ sending / stopping
  async function sendMessage() {
    const text = els.input.value.trim();
    if (!text || state.streaming) return;
    hideErrorBanner();
    fx('sendWave', els.composer);
    fx('sound', 'send');
    fx('setCore', 'thinking');
    let created = false;
    try {
      if (!state.activeId) {
        const conv = await window.desk.request('conversations.create', {});
        state.selectSeq += 1;
        state.activeId = conv.id;
        state.activeMeta = conv;
        state.messages = [];
        state.conversations = [conv, ...state.conversations.filter((c) => c.id !== conv.id)];
        created = true;
        renderConversationList();
      }
      const cid = state.activeId;
      hide(els.emptyState);
      appendUserMessage(text);
      state.messages.push({ role: 'user', content: text });
      els.input.value = '';
      autoResizeInput();
      state.streaming = true;
      state.stopRequested = false;
      state.wasCancelled = false;
      state.runId = null;
      fx('setStreaming', true);
      updateComposer();
      renderHeader();
      scrollToBottom(true);
      try {
        const res = await window.desk.request('chat.send', { conversation_id: cid, text });
        if (!state.runId) state.runId = res.run_id;
        // Renseigne l'identifiant du message utilisateur enregistré : sans lui,
        // Régénérer ne retrouve pas le bon message et l'export l'ignore.
        if (res && res.user_message && state.activeId === cid) {
          const pending = [...state.messages].reverse().find((m) => m && m.role === 'user' && m.id == null);
          if (pending) Object.assign(pending, res.user_message);
        }
        if (!state.current && state.streaming) beginStreamingTurn();
      } catch (err) {
        state.streaming = false;
        state.stopRequested = false;
        state.runId = null;
        fx('setStreaming', false);
        fx('setCore', 'error');
        fx('sound', 'error');
        if (state.current) {
          state.current.el.remove();
          state.current = null;
        }
        state.messages.pop();
        const last = els.messages.lastElementChild;
        if (last && last.classList.contains('user')) last.remove();
        if (!state.messages.length) show(els.emptyState);
        els.input.value = text;
        autoResizeInput();
        updateComposer();
        renderHeader();
        refreshConversations();
        toast((err && err.message) || 'Envoi impossible.', true);
      }
    } catch (err) {
      fx('setStreaming', false);
      fx('setCore', 'idle');
      toast((err && err.message) || 'Création de discussion impossible.', true);
      if (created) refreshConversations();
    }
  }

  async function stopGeneration() {
    if (!state.streaming || state.stopRequested) return;
    state.stopRequested = true;
    updateComposer();
    try {
      await window.desk.request('chat.stop', {});
    } catch (err) {
      state.stopRequested = false;
      updateComposer();
      toast((err && err.message) || 'Arrêt impossible.', true);
    }
  }

  // ------------------------------------------------------------------ events
  function handleEvent(ev) {
    if (!ev || !ev.type) return;
    switch (ev.type) {
      case 'conversation_updated': {
        const conv = ev.conversation;
        if (conv && conv.id === state.activeId && state.activeMeta) {
          state.activeMeta.title = conv.title;
          state.activeMeta.updated_at = conv.updated_at;
          renderHeader();
        }
        refreshConversations();
        break;
      }
      case 'run_started': {
        if (ev.conversation_id !== state.activeId) break;
        state.streaming = true;
        state.stopRequested = false;
        state.wasCancelled = false;
        state.runId = ev.run_id;
        try { if (window.desk.setTrayStatus) window.desk.setTrayStatus(`${appName()} — travail en cours`); } catch (_) {}
        if (els.statStep) els.statStep.textContent = 'N/A';
        hideErrorBanner();
        fx('setStreaming', true);
        fx('setCore', 'thinking');
        if (!state.current) beginStreamingTurn();
        updateComposer();
        renderHeader();
        break;
      }
      case 'delta': {
        if (ev.conversation_id !== state.activeId || !state.current) break;
        state.current.text += ev.text || '';
        if (state.current.text.trim()) fx('setCore', 'answering');
        scheduleContentRender();
        break;
      }
      case 'plan': {
        if (ev.conversation_id !== state.activeId || !state.current) break;
        state.current.plan = ev.plan;
        refreshCurrentPlan(state.current);
        scrollToBottom(false);
        break;
      }
      case 'tool_start': {
        if (ev.conversation_id !== state.activeId || !state.current) break;
        const item = buildRunningTool(ev);
        state.current.toolEls.set(ev.id, item);
        state.current.timelineSlot.appendChild(item);
        fx('setCore', 'tool');
        fx('sound', 'tool');
        scrollToBottom(false);
        break;
      }
      case 'tool_result': {
        if (ev.conversation_id !== state.activeId || !state.current) break;
        const cur = state.current;
        const previous = cur.toolEls.get(ev.id);
        const built = buildToolItem(ev);
        if (previous && previous.isConnected) previous.replaceWith(built);
        else cur.timelineSlot.appendChild(built);
        cur.toolEls.set(ev.id, built);
        cur.events.push({
          type: 'tool',
          id: ev.id,
          name: ev.name,
          label: ev.label,
          detail: ev.detail,
          ok: ev.ok,
          denied: ev.denied,
          summary: ev.summary,
          output_preview: ev.output_preview,
        });
        fx('setCore', 'tool');
        fx('sound', ev.ok && !ev.denied ? 'ok' : 'error');
        scrollToBottom(false);
        break;
      }
      case 'sources': {
        if (ev.conversation_id !== state.activeId || !state.current) break;
        state.current.sources = ev.sources || [];
        refreshCurrentSources(state.current);
        scrollToBottom(false);
        break;
      }
      case 'approval_request': {
        openApprovalModal(ev.approval_id, ev.action || {});
        try {
          window.desk.notify(appName(), `Autorisation demandée : ${(ev.action && (ev.action.title || ev.action.tool)) || 'outil'}`);
        } catch (_) {}
        break;
      }
      case 'context_stats': {
        if (els.chipCtx) {
          const bits = [
            `Contexte : ${ev.after_chars} caractères envoyés sur ${ev.before_chars}`,
            ev.compacted ? `${ev.removed_chars} caractères compactés/retirés` : 'aucune compaction',
            `${ev.messages} messages → ${ev.kept} conservés`,
            `budget tokens ${ev.token_budget_used || 0}/${ev.token_budget_limit || 0}`,
          ];
          els.chipCtx.title = bits.join(' · ');
        }
        break;
      }
      case 'memory_suggestions': {
        const items = Array.isArray(ev.items) ? ev.items : [];
        if (!els.memoryOverlay.classList.contains('hidden')) loadMemorySuggestions();
        else if (items.length) toast(`Nouvelle suggestion de mémoire : ${items[0].text}`);
        break;
      }
      case 'docs_changed': {
        if (ev.stats) toast(`Documents réindexés : ${ev.stats.changed || 0} modifié(s), ${ev.stats.removed || 0} retiré(s).`);
        break;
      }
      case 'approval_resolved': {
        if (state.pendingApproval && state.pendingApproval.approvalId === ev.approval_id) {
          hideApprovalModal();
        }
        break;
      }
      case 'assistant_done': {
        if (ev.conversation_id !== state.activeId || !ev.message) break;
        // Garde la liste en mémoire alignée sur la base : Régénérer, Forker
        // et l'export Markdown travaillent sur state.messages.
        const doneIdx = ev.message.id == null
          ? -1
          : state.messages.findIndex((m) => m && m.id != null && m.id === ev.message.id);
        if (doneIdx >= 0) state.messages[doneIdx] = ev.message;
        else state.messages.push(ev.message);
        finalizeAssistant(ev.message);
        break;
      }
      case 'run_cancelled': {
        if (ev.conversation_id !== state.activeId) break;
        state.wasCancelled = true;
        if (state.current) {
          state.current.el.remove();
          state.current = null;
        }
        hideApprovalModal();
        fx('setStreaming', false);
        fx('setCore', 'idle');
        break;
      }
      case 'run_notice': {
        if (ev.conversation_id !== state.activeId) break;
        if (ev.message) toast(ev.message);
        break;
      }
      case 'run_error': {
        if (ev.conversation_id !== state.activeId) break;
        if (state.current) {
          state.current.el.remove();
          state.current = null;
        }
        hideApprovalModal();
        fx('setStreaming', false);
        fx('setCore', 'error');
        fx('sound', 'error');
        showErrorBanner(ev.message || 'Le moteur local a rencontré une erreur.');
        break;
      }
      case 'step_stats': {
        if (els.statStep) {
          const total = (Number(ev.prompt_tokens) || 0) + (Number(ev.eval_tokens) || 0);
          els.statStep.textContent = `#${ev.step || '?'} · ${ev.duration_s || 0} s · ${total} tok`;
          els.statStep.title = `Étape ${ev.step || '?'} : ${ev.duration_s || 0} s, ${ev.prompt_tokens || 0} tokens de prompt + ${ev.eval_tokens || 0} générés, ${ev.total_tokens || 0} cumulés`;
        }
        break;
      }
      case 'user_question': {
        const opts = Array.isArray(ev.options) && ev.options.length ? ` (${ev.options.join(' / ')})` : '';
        if (ev.question) toast(`Question de l'agent : ${ev.question}${opts}`);
        break;
      }
      case 'run_ended': {
        if (ev.conversation_id !== state.activeId) break;
        const wasCancelled = state.wasCancelled;
        state.streaming = false;
        state.stopRequested = false;
        state.runId = null;
        state.wasCancelled = false;
        if (state.current) {
          state.current.el.remove();
          state.current = null;
        }
        hideApprovalModal();
        fx('setStreaming', false);
        fx('setCore', 'idle');
        fx('refreshStats');
        updateComposer();
        renderHeader();
        refreshConversations();
        try { if (window.desk.setTrayStatus) window.desk.setTrayStatus(`${appName()} — prêt`); } catch (_) {}
        if (wasCancelled) toast('Réponse arrêtée.');
        if (document.hidden && !wasCancelled) {
          try {
            window.desk.notify(appName(), `Réponse prête${state.activeMeta && state.activeMeta.title ? ' — ' + state.activeMeta.title : ''}`);
          } catch (_) {}
        }
        focusComposer();
        break;
      }
      case 'memory_changed': {
        if (typeof ev.count === 'number') {
          els.memoryCount.textContent = String(ev.count);
        }
        if (!els.memoryOverlay.classList.contains('hidden')) {
          loadMemories().then(renderMemoryList).catch(() => {});
        } else {
          loadMemories().catch(() => {});
        }
        break;
      }
      case 'backend_down': {
        state.streaming = false;
        state.stopRequested = false;
        state.runId = null;
        if (state.current) {
          state.current.el.remove();
          state.current = null;
        }
        hideApprovalModal();
        fx('setStreaming', false);
        fx('setCore', 'error');
        fx('sound', 'error');
        updateComposer();
        renderHeader();
        applyStatus(null, ev.message || "Le moteur local s'est arrêté.");
        showErrorBanner(ev.message || `Le moteur local s'est arrêté. Relancez ${appName()}.`);
        break;
      }
      case 'task_updated': {
        if (Array.isArray(ev.tasks)) {
          state.tasks = ev.tasks;
        } else if (ev.task) {
          state.tasks = state.tasks.filter((t) => String(t.id) !== String(ev.task.id));
          state.tasks.push(ev.task);
        }
        renderTasks(state.tasks);
        break;
      }
      case 'mission_state': {
        state.missionState = {
          state: ev.state,
          objective: ev.objective,
          step_count: ev.step_count,
          replan_count: ev.replan_count,
          remaining: ev.remaining,
          verified_facts: ev.verified_facts || [],
          errors: ev.errors || [],
          results: ev.results || [],
        };
        renderMissionState();
        break;
      }
      default:
        break;
    }
  }

  // ------------------------------------------------------------------ approval modal
  function openApprovalModal(approvalId, action) {
    state.pendingApproval = { approvalId, action };
    state.approvalBusy = false;
    const risk = action.risk || 'normal';
    els.approvalModal.className = 'modal approval-modal' + (risk === 'danger' ? ' risk-danger' : risk === 'warning' ? ' risk-warning' : '');
    els.approvalTitle.textContent = action.title || 'Confirmation';
    els.approvalExact.textContent = action.exact || '';
    els.approvalExact.classList.toggle('mono', Boolean(action.command));
    if (action.command && action.command !== action.exact) {
      els.approvalCommand.textContent = action.command;
      show(els.approvalCommandWrap);
    } else {
      els.approvalCommand.textContent = '';
      hide(els.approvalCommandWrap);
    }
    els.approvalDetails.replaceChildren();
    for (const d of action.details || []) {
      const row = el('div', 'detail-row');
      row.append(el('span', 'detail-label', d.label || ''), el('span', 'detail-value', d.value == null ? '' : String(d.value)));
      els.approvalDetails.appendChild(row);
    }
    const preview = action.preview || '';
    if (preview) {
      els.approvalPreviewLabel.textContent = action.preview_label || 'Aperçu';
      els.approvalPreview.classList.remove('diff-view');
      renderDiffInto(els.approvalPreview, preview);
      show(els.approvalPreviewWrap);
    } else {
      els.approvalPreview.textContent = '';
      els.approvalPreview.classList.remove('diff-view');
      hide(els.approvalPreviewWrap);
    }
    els.approvalNote.textContent = action.note || '';
    els.approvalRisk.textContent = risk === 'danger' ? 'Risque élevé' : risk === 'warning' ? 'Attention' : 'Confirmation';
    els.approvalRisk.className = 'risk-badge' + (risk === 'warning' ? ' warning' : risk === 'danger' ? ' danger' : '');
    els.approvalIcon.textContent = risk === 'danger' ? '!' : risk === 'warning' ? '!' : '?';
    els.approvalAllow.textContent = action.allow_label || 'Autoriser';
    els.approvalAllow.className = 'btn primary' + (risk === 'danger' ? ' danger-allow' : '');
    els.approvalAllow.disabled = false;
    els.approvalDeny.disabled = false;
    show(els.approvalOverlay);
    fx('setCore', 'approval');
    fx('sound', 'approval');
    const id = approvalId;
    setTimeout(() => {
      if (state.pendingApproval && state.pendingApproval.approvalId === id) {
        try { els.approvalDeny.focus(); } catch (_) {}
      }
    }, 25);
  }

  function hideApprovalModal() {
    const hadApproval = state.pendingApproval !== null;
    hide(els.approvalOverlay);
    state.pendingApproval = null;
    state.approvalBusy = false;
    els.approvalAllow.disabled = false;
    els.approvalDeny.disabled = false;
    if (hadApproval) fx('setCore', state.streaming && !state.wasCancelled ? 'thinking' : 'idle');
  }

  async function respondApproval(approved) {
    if (!state.pendingApproval || state.approvalBusy) return;
    state.approvalBusy = true;
    els.approvalAllow.disabled = true;
    els.approvalDeny.disabled = true;
    const id = state.pendingApproval.approvalId;
    try {
      await window.desk.request('approval.respond', { approval_id: id, approved: Boolean(approved) });
      hideApprovalModal();
    } catch (err) {
      state.approvalBusy = false;
      els.approvalAllow.disabled = false;
      els.approvalDeny.disabled = false;
      toast((err && err.message) || 'Réponse impossible.', true);
    }
  }

  // ------------------------------------------------------------------ memory modal
  async function loadMemories() {
    try {
      const list = await window.desk.request('memory.list', {});
      state.memories = Array.isArray(list) ? list : [];
      els.memoryCount.textContent = String(state.memories.length);
    } catch (err) {
      console.error('memory list failed', err);
    }
  }

  function renderMemoryList() {
    els.memoryList.replaceChildren();
    if (!state.memories.length) {
      const empty = el('div', 'memory-empty', `Aucun souvenir enregistré pour le moment. ${appName()} retiendra ce que vous lui demandez de retenir.`);
      empty.dataset.testid = 'memory-empty';
      els.memoryList.appendChild(empty);
      els.memoryClear.disabled = true;
      return;
    }
    els.memoryClear.disabled = false;
    for (const mem of state.memories) {
      const item = el('div', 'memory-item');
      item.dataset.testid = 'memory-item';
      item.dataset.id = String(mem.id);
      const left = el('div');
      left.append(el('div', 'memory-text', mem.text));
      const metaLine = [];
      if (Array.isArray(mem.tags) && mem.tags.length) metaLine.push(mem.tags.map((t) => '#' + t).join(' '));
      if (Number(mem.importance) > 2) metaLine.push('★'.repeat(Math.min(5, Number(mem.importance) || 2)));
      if (mem.expires_at) metaLine.push('expire le ' + formatDate(mem.expires_at));
      metaLine.push(formatDate(mem.created_at));
      left.append(el('div', 'memory-date', metaLine.join(' · ')));
      const del = el('button', 'icon-btn tiny danger-hover');
      del.type = 'button';
      del.dataset.testid = 'memory-delete';
      del.title = 'Supprimer ce souvenir';
      del.innerHTML = ICON_TRASH;
      del.addEventListener('click', () => deleteMemory(mem.id));
      item.append(left, del);
      els.memoryList.appendChild(item);
    }
  }

  async function loadMemorySuggestions() {
    try {
      const res = await window.desk.request('memory.suggestions.list', {});
      state.memorySuggestions = Array.isArray(res && res.suggestions) ? res.suggestions : [];
    } catch (_) {
      state.memorySuggestions = [];
    }
  }

  function renderMemorySuggestions() {
    if (!els.memorySuggestions) return;
    els.memorySuggestions.replaceChildren();
    if (!state.memorySuggestions.length) return;
    els.memorySuggestions.appendChild(el('div', 'section-mini-label', 'Suggestions à valider'));
    for (const s of state.memorySuggestions) {
      const row = el('div', 'suggestion-item');
      row.appendChild(el('span', 'suggestion-text', s.text));
      const ok = el('button', 'btn primary small', 'Ajouter');
      ok.type = 'button';
      ok.addEventListener('click', () => approveSuggestion(s, false));
      const no = el('button', 'btn secondary small', 'Ignorer');
      no.type = 'button';
      no.addEventListener('click', () => dismissSuggestion(s.id));
      const group = el('div', 'btn-group');
      group.append(ok, no);
      row.appendChild(group);
      els.memorySuggestions.appendChild(row);
    }
  }

  async function approveSuggestion(s, force) {
    try {
      const res = await window.desk.request('memory.suggestions.approve', { id: s.id, force: Boolean(force) });
      if (res && res.ok === false && res.conflict) {
        openConfirm({
          title: 'Remplacer un souvenir ?',
          message: `« ${res.conflict.text} » contredit « ${s.text} ». Remplacer l'ancien souvenir ?`,
          confirmLabel: 'Remplacer',
          danger: true,
          onConfirm: () => approveSuggestion(s, true),
        });
        return;
      }
      if (res && res.ok === false) {
        toast(res.error || 'Ajout impossible.', true);
        return;
      }
      await loadMemories();
      renderMemoryList();
      await loadMemorySuggestions();
      renderMemorySuggestions();
      toast('Souvenir ajouté.');
    } catch (err) {
      toast((err && err.message) || 'Ajout impossible.', true);
    }
  }

  async function dismissSuggestion(id) {
    try {
      await window.desk.request('memory.suggestions.dismiss', { id });
      await loadMemorySuggestions();
      renderMemorySuggestions();
    } catch (_) {}
  }

  async function loadProfile() {
    try {
      const res = await window.desk.request('profile.get', {});
      const p = (res && res.profile) || {};
      state.profile = p;
      if (els.profileName) els.profileName.value = p.name || '';
      if (els.profileLanguage) els.profileLanguage.value = p.language || '';
      if (els.profileStyle) els.profileStyle.value = p.style || '';
      if (els.profileLevel) els.profileLevel.value = p.level || '';
    } catch (_) {}
  }

  async function saveProfile() {
    try {
      const res = await window.desk.request('profile.set', {
        name: els.profileName ? els.profileName.value.trim() : '',
        language: els.profileLanguage ? els.profileLanguage.value.trim() : '',
        style: els.profileStyle ? els.profileStyle.value.trim() : '',
        level: els.profileLevel ? els.profileLevel.value.trim() : '',
      });
      state.profile = (res && res.profile) || {};
      toast('Profil enregistré : il sera utilisé dans les prochaines réponses.');
    } catch (err) {
      toast((err && err.message) || 'Profil non enregistré.', true);
    }
  }

  async function openMemoryModal() {
    show(els.memoryOverlay);
    await Promise.all([loadMemories(), loadMemorySuggestions(), loadProfile()]);
    renderMemoryList();
    renderMemorySuggestions();
    setTimeout(() => { try { els.memoryInput.focus(); } catch (_) {} }, 30);
  }

  function closeMemoryModal() {
    hide(els.memoryOverlay);
  }

  async function deleteMemory(id) {
    try {
      await window.desk.request('memory.delete', { id });
      await loadMemories();
      renderMemoryList();
      toast('Souvenir supprimé.');
    } catch (err) {
      toast((err && err.message) || 'Suppression impossible.', true);
    }
  }

  function askClearMemory() {
    if (!state.memories.length) return;
    openConfirm({
      title: 'Effacer toute la mémoire ?',
      message: `Tous les souvenirs persistants seront supprimés définitivement. ${appName()} ne s’en souviendra plus dans les prochaines discussions.`,
      confirmLabel: 'Tout effacer',
      danger: true,
      onConfirm: async () => {
        await window.desk.request('memory.clear', {});
        await loadMemories();
        renderMemoryList();
        toast('Mémoire effacée.');
      },
    });
  }

  // ------------------------------------------------------------------ rename modal
  function openRenameModal(conv) {
    if (!conv) return;
    state.renameId = conv.id;
    els.renameInput.value = conv.title || '';
    show(els.renameOverlay);
    setTimeout(() => {
      try {
        els.renameInput.focus();
        els.renameInput.select();
      } catch (_) {}
    }, 30);
  }

  function closeRenameModal() {
    hide(els.renameOverlay);
    state.renameId = null;
  }

  async function submitRename() {
    const title = els.renameInput.value.trim();
    if (!title) {
      toast('Le titre ne peut pas être vide.', true);
      return;
    }
    const id = state.renameId;
    if (!id) return;
    try {
      const conv = await window.desk.request('conversations.rename', { id, title });
      if (state.activeId === id && state.activeMeta && conv) {
        state.activeMeta.title = conv.title;
      }
      closeRenameModal();
      await refreshConversations();
      renderHeader();
      toast('Discussion renommée.');
    } catch (err) {
      toast((err && err.message) || 'Renommage impossible.', true);
    }
  }

  // ------------------------------------------------------------------ confirm modal
  function openConfirm(opts) {
    state.confirmCallback = opts.onConfirm || null;
    els.confirmTitle.textContent = opts.title || 'Confirmer';
    els.confirmMessage.textContent = opts.message || '';
    els.confirmOk.textContent = opts.confirmLabel || 'Confirmer';
    els.confirmOk.className = 'btn primary' + (opts.danger ? ' danger-allow' : '');
    show(els.confirmOverlay);
    setTimeout(() => { try { els.confirmCancel.focus(); } catch (_) {} }, 25);
  }

  function closeConfirm() {
    hide(els.confirmOverlay);
    state.confirmCallback = null;
  }

  async function acceptConfirm() {
    const callback = state.confirmCallback;
    closeConfirm();
    if (!callback) return;
    try {
      await callback();
    } catch (err) {
      toast((err && err.message) || 'Action impossible.', true);
    }
  }

  function askDeleteConversation(conv) {
    if (!conv) return;
    if (state.streaming && state.activeId === conv.id) {
      toast("Arrêtez la réponse en cours avant de supprimer cette discussion.");
      return;
    }
    openConfirm({
      title: 'Supprimer cette discussion ?',
      message: `« ${conv.title || 'Nouvelle discussion'} » et tous ses messages seront supprimés définitivement.`,
      confirmLabel: 'Supprimer',
      danger: true,
      onConfirm: async () => {
        await window.desk.request('conversations.delete', { id: conv.id });
        // Sortie animée de l'entrée supprimée avant de reconstruire la liste.
        if (!fxReduced()) {
          const node = Array.from(els.conversationList.children).find(
            (c) => c.dataset && String(c.dataset.id) === String(conv.id)
          );
          if (node) {
            node.classList.add('conv-leave');
            await new Promise((resolve) => setTimeout(resolve, 200));
          }
        }
        if (state.activeId === conv.id) {
          state.selectSeq += 1;
          state.activeId = null;
          state.activeMeta = null;
          state.messages = [];
          renderMessages();
          renderHeader();
          updateComposer();
        }
        await refreshConversations();
        if (!state.activeId && state.conversations.length) {
          await selectConversation(state.conversations[0].id);
        }
        toast('Discussion supprimée.');
      },
    });
  }

  // ------------------------------------------------------------------ export Markdown
  function exportConversationMarkdown() {
    if (!state.activeId || !state.messages.length) return;
    const title = (state.activeMeta && state.activeMeta.title) || 'Discussion';
    const lines = [`# ${title}`, ''];
    for (const msg of state.messages) {
      const who = msg.role === 'user' ? 'Vous' : appName();
      lines.push(`## ${who}`, '');
      const sources = msg.meta && Array.isArray(msg.meta.sources) ? msg.meta.sources : [];
      const src = sources.filter((s) => s && s.source).map((s) => (s.page != null ? `${s.source} (page ${s.page})` : s.source));
      if (src.length) lines.push(`_Sources : ${src.join(', ')}_`, '');
      lines.push(redactSecretsClient(String(msg.content || '')), '');
    }
    const blob = new Blob([redactSecretsClient(lines.join('\n'))], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    const stamp = new Date().toISOString().slice(0, 16).replace(/[-:T]/g, '');
    a.href = url;
    a.download = `discussion-${stamp}.md`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    toast('Discussion exportée en Markdown.');
  }

  // ------------------------------------------------------------------ simulation
  function applySimulation(on) {
    state.simulation = Boolean(on);
    if (els.simToggle) {
      els.simToggle.setAttribute('aria-pressed', state.simulation ? 'true' : 'false');
      els.simToggle.classList.toggle('active', state.simulation);
    }
    if (els.simLabel) els.simLabel.textContent = state.simulation ? 'SIMU ON' : 'SIMU OFF';
  }

  async function loadSimulation() {
    try {
      const res = await window.desk.request('simulation.get', {});
      applySimulation(res && res.dry_run);
    } catch (_) {}
  }

  async function toggleSimulation() {
    try {
      const res = await window.desk.request('simulation.set', { enabled: !state.simulation });
      applySimulation(res && res.dry_run);
      toast(state.simulation ? 'Mode simulation activé : aucune action réelle.' : 'Mode simulation désactivé.');
    } catch (err) {
      toast((err && err.message) || 'Changement impossible.', true);
    }
  }

  // ------------------------------------------------------------------ historique des runs
  async function openRunsModal() {
    show(els.runsOverlay);
    await Promise.all([loadRuns(), loadBackups()]);
  }

  async function loadBackups() {
    if (!els.backupsList) return;
    els.backupsList.replaceChildren();
    try {
      const res = await window.desk.request('backup.list', {});
      const items = (res && res.backups) || [];
      if (!items.length) {
        els.backupsList.appendChild(el('div', 'memory-empty', 'Aucune sauvegarde pour le moment.'));
        return;
      }
      for (const b of items) {
        const row = el('div', 'memory-item backup-item');
        const left = el('div');
        left.appendChild(el('div', 'memory-text', b.name));
        left.appendChild(el('div', 'memory-date', `${formatDate(b.mtime)} · ${Math.max(1, Math.round((b.bytes || 0) / 1024))} Ko`));
        const btn = el('button', 'btn secondary small', 'Restaurer');
        btn.type = 'button';
        btn.addEventListener('click', () => restoreBackup(b.name));
        row.append(left, btn);
        els.backupsList.appendChild(row);
      }
    } catch (_) {}
  }

  async function createBackup() {
    try {
      const res = await window.desk.request('backup.create', {});
      await loadBackups();
      toast(`Sauvegarde créée : ${res.backup}`);
    } catch (err) {
      toast((err && err.message) || 'Sauvegarde impossible.', true);
    }
  }

  function restoreBackup(name) {
    openConfirm({
      title: 'Restaurer cette sauvegarde ?',
      message: `La base actuelle (discussions, mémoires, runs) sera remplacée par « ${name} ».`,
      confirmLabel: 'Restaurer',
      danger: true,
      onConfirm: async () => {
        await window.desk.request('backup.restore', { name });
        await refreshConversations();
        await loadMemories();
        await loadStatus(true);
        if (state.conversations.length) await selectConversation(state.conversations[0].id);
        else {
          state.activeId = null;
          state.messages = [];
          renderMessages();
          renderHeader();
        }
        toast('Sauvegarde restaurée.');
      },
    });
  }

  function closeRunsModal() {
    hide(els.runsOverlay);
  }

  async function loadRuns() {
    if (!els.runsList) return;
    els.runsList.replaceChildren();
    try {
      const jobs = await window.desk.request('run.list', {});
      const list = Array.isArray(jobs) ? jobs.slice(0, 40) : [];
      if (!list.length) {
        els.runsList.appendChild(el('div', 'memory-empty', 'Aucun run enregistré.'));
        return;
      }
      for (const job of list) {
        const item = el('div', 'memory-item run-item');
        item.dataset.testid = 'run-item';
        const left = el('div');
        left.appendChild(el('div', 'memory-text', `${job.run_id || job.id} · ${job.status || '?'}`));
        left.appendChild(el('div', 'memory-date', `${formatDate(job.created_at)} · ${job.conversation_id || 'sans discussion'}`));
        const btn = el('button', 'btn secondary small', 'Détails');
        btn.type = 'button';
        btn.addEventListener('click', async () => {
          const old = item.querySelector('.run-detail');
          if (old) { old.remove(); return; }
          try {
            const full = await window.desk.request('run.get', { run_id: job.run_id });
            const info = [
              `Statut : ${full.status}`,
              `Étapes : ${full.steps_taken} · Tests : ${full.tests_passed} OK / ${full.tests_failed} KO`,
              `Fichiers modifiés : ${(full.files_modified || []).join(', ') || 'aucun'}`,
            ];
            if (full.plan && Array.isArray(full.plan.steps) && full.plan.steps.length) {
              const done = Number(full.plan.done) || 0;
              info.push(`Plan : ${done}/${full.plan.steps.length}`);
              full.plan.steps.forEach((s, i) => info.push(`${i < done ? '✓' : '○'} ${s}`));
            }
            if (full.error) info.push(`Erreur : ${full.error}`);
            item.appendChild(el('pre', 'tool-output run-detail', info.join('\n')));
            const cps = Array.isArray(full.checkpoints) ? full.checkpoints : [];
            if (cps.length) {
              const cpRow = el('div', 'checkpoint-row');
              cpRow.appendChild(el('span', 'memory-date', 'Points de restauration : '));
              for (const cp of cps) {
                const b = el('button', 'btn secondary small', `Revenir à ${cp}`);
                b.type = 'button';
                b.title = 'Restaurer les fichiers suivis à cet instant';
                b.addEventListener('click', (e) => {
                  e.stopPropagation();
                  openConfirm({
                    title: 'Revenir à ce checkpoint ?',
                    message: `Les fichiers suivis du workspace seront restaurés à l'état du checkpoint ${cp}. Les fichiers créés après restent en place.`,
                    confirmLabel: 'Restaurer',
                    danger: true,
                    onConfirm: async () => {
                      const res = await window.desk.request('run.restore_checkpoint', { run_id: job.run_id, checkpoint: cp });
                      toast(res.summary || 'Checkpoint restauré.');
                      await refreshConversations();
                    },
                  });
                });
                cpRow.appendChild(b);
              }
              item.querySelector('.run-detail').after(cpRow);
            }
          } catch (err) {
            toast((err && err.message) || 'Détail impossible.', true);
          }
        });
        item.append(left, btn);
        els.runsList.appendChild(item);
      }
    } catch (err) {
      els.runsList.appendChild(el('div', 'memory-empty', (err && err.message) || 'Chargement impossible.'));
    }
  }

  // ------------------------------------------------------------------ journal d'audit
  async function openAuditModal() {
    show(els.auditOverlay);
    await loadAudit();
  }

  function closeAuditModal() {
    hide(els.auditOverlay);
  }

  async function loadAudit() {
    if (!els.auditList) return;
    els.auditList.replaceChildren();
    try {
      const res = await window.desk.request('audit.tail', {
        limit: 120,
        event: els.auditEvent ? els.auditEvent.value.trim() : '',
        query: els.auditQuery ? els.auditQuery.value.trim() : '',
      });
      const events = (res && res.events) || [];
      if (els.auditCount) els.auditCount.textContent = `${events.length} événement(s)`;
      if (!events.length) {
        els.auditList.appendChild(el('div', 'memory-empty', 'Aucun événement pour ce filtre.'));
        return;
      }
      for (const ev of events.slice().reverse()) {
        const item = el('div', 'audit-item');
        item.dataset.testid = 'audit-item';
        const time = String(ev.timestamp || ev.ts || ev.at || '').replace('T', ' ').slice(0, 19);
        item.appendChild(el('span', 'audit-time', time));
        item.appendChild(el('span', 'audit-event', String(ev.event || '?')));
        const rest = {};
        for (const k of Object.keys(ev)) {
          if (k === 'event' || k === 'timestamp' || k === 'ts' || k === 'at') continue;
          rest[k] = ev[k];
        }
        item.appendChild(el('span', 'audit-detail', JSON.stringify(rest)));
        els.auditList.appendChild(item);
      }
    } catch (err) {
      els.auditList.appendChild(el('div', 'memory-empty', (err && err.message) || 'Chargement impossible.'));
    }
  }

  async function exportAudit(fmt) {
    try {
      const res = await window.desk.request('audit.export', { format: fmt });
      downloadText(res.filename || ('audit.' + fmt), res.content || '', fmt === 'csv' ? 'text/csv;charset=utf-8' : 'application/x-ndjson;charset=utf-8');
      toast(`Audit exporté (${res.count || 0} événements).`);
    } catch (err) {
      toast((err && err.message) || 'Export impossible.', true);
    }
  }

  async function exportDiagnostic() {
    try {
      const res = await window.desk.request('diagnostic.export', {});
      try { await window.desk.copyText(res.text || ''); } catch (_) {}
      toast(`Diagnostic copié et enregistré : ${res.path}`);
    } catch (err) {
      toast((err && err.message) || 'Diagnostic impossible.', true);
    }
  }

  async function loadBenchHistory() {
    if (!els.benchHistory) return;
    try {
      const res = await window.desk.request('bench.history', {});
      const items = (res && res.items) || [];
      els.benchHistory.replaceChildren();
      if (!items.length) {
        els.benchHistory.appendChild(el('span', 'modal-desc', 'Aucun historique de banc pour le moment.'));
        return;
      }
      els.benchHistory.appendChild(el('div', 'section-mini-label', 'Historique des scores'));
      const max = Math.max(5, ...items.map((i) => Number(i.score_max) || 5));
      for (const it of items.slice(-8).reverse()) {
        const row = el('div', 'bench-hist-row');
        row.appendChild(el('span', 'bench-hist-label', `${it.task || '?'} · ${it.score_moyen}/${it.score_max || 5} · ${it.temps_moyen_s || '?'} s · ${it.model || ''}`));
        const bar = el('span', 'bench-hist-bar');
        const fill = el('i');
        fill.style.width = Math.max(4, Math.round(((Number(it.score_moyen) || 0) / max) * 100)) + '%';
        bar.appendChild(fill);
        row.appendChild(bar);
        els.benchHistory.appendChild(row);
      }
    } catch (_) {}
  }

  // ------------------------------------------------------------------ diagnostic / banc
  async function openBenchModal() {
    show(els.benchOverlay);
    loadBenchHistory();
    try {
      const res = await window.desk.request('bench.status', {});
      if (res && res.log_tail && els.benchLog) els.benchLog.textContent = res.log_tail;
      state.benchRunning = Boolean(res && res.running);
      if (els.benchStart) els.benchStart.disabled = state.benchRunning;
      if (els.benchState) els.benchState.textContent = state.benchRunning ? `En cours (${(res && res.task) || ''})…` : '';
      if (state.benchRunning) { clearTimeout(state.benchTimer); state.benchTimer = setTimeout(pollBench, 2000); }
    } catch (_) {}
  }

  function closeBenchModal() {
    hide(els.benchOverlay);
  }

  async function startBench() {
    if (state.benchRunning) return;
    const task = els.benchTask ? els.benchTask.value : 'full';
    try {
      await window.desk.request('bench.start', { task });
      state.benchRunning = true;
      if (els.benchStart) els.benchStart.disabled = true;
      if (els.benchState) els.benchState.textContent = `En cours (${task})…`;
      if (els.benchLog) els.benchLog.textContent = 'Lancement du banc…';
      clearTimeout(state.benchTimer);
      state.benchTimer = setTimeout(pollBench, 1500);
    } catch (err) {
      toast((err && err.message) || 'Lancement impossible.', true);
    }
  }

  async function pollBench() {
    if (!els.benchOverlay || els.benchOverlay.classList.contains('hidden')) {
      state.benchRunning = false;
      if (els.benchStart) els.benchStart.disabled = false;
      return;
    }
    try {
      const res = await window.desk.request('bench.status', {});
      if (els.benchLog) {
        els.benchLog.textContent = (res && res.log_tail) || 'Aucun lancement.';
        els.benchLog.scrollTop = els.benchLog.scrollHeight;
      }
      const wasRunning = state.benchRunning;
      state.benchRunning = Boolean(res && res.running);
      if (els.benchState) els.benchState.textContent = state.benchRunning ? `En cours (${(res && res.task) || ''})…` : 'Terminé.';
      if (els.benchStart) els.benchStart.disabled = state.benchRunning;
      if (wasRunning && !state.benchRunning) loadBenchHistory();
    } catch (_) {
      state.benchRunning = true;
    }
    if (state.benchRunning) state.benchTimer = setTimeout(pollBench, 2500);
  }

  // ------------------------------------------------------------------ explorateur de fichiers
  async function openFilesModal() {
    show(els.filesOverlay);
    await loadFiles(state.filesPath || '.');
  }

  function closeFilesModal() {
    hide(els.filesOverlay);
  }

  async function loadFiles(path) {
    try {
      const res = await window.desk.request('files.list', { path: path || '.' });
      state.filesPath = (res && res.path) || '.';
      renderFilesList((res && res.entries) || []);
      if (els.filesState) els.filesState.textContent = `Dossier : ${state.filesPath}`;
    } catch (err) {
      els.filesList.replaceChildren(el('div', 'memory-empty', (err && err.message) || 'Dossier illisible.'));
    }
  }

  function renderFilesList(entries) {
    els.filesList.replaceChildren();
    if (!entries.length) {
      els.filesList.appendChild(el('div', 'memory-empty', 'Dossier vide.'));
      return;
    }
    for (const entry of entries) {
      const row = el('button', 'file-row' + (entry.is_dir ? ' file-dir' : ''), (entry.is_dir ? '📁 ' : '📄 ') + entry.name);
      row.type = 'button';
      row.title = entry.path + (entry.is_dir ? '' : ` (${entry.size || 0} octets)`);
      row.addEventListener('click', () => {
        if (entry.is_dir) loadFiles(entry.path);
        else openFile(entry.path);
      });
      els.filesList.appendChild(row);
    }
  }

  async function openFile(path) {
    try {
      const res = await window.desk.request('files.read', { path });
      state.filesCurrent = res.path;
      els.filesCurrent.value = res.path;
      els.filesEditor.value = res.content || '';
      els.filesState.textContent = `${res.path} · ${res.total_chars || 0} caractères` + (res.truncated ? ' (tronqué à 300 000 caractères)' : '');
    } catch (err) {
      toast((err && err.message) || 'Lecture impossible.', true);
    }
  }

  async function saveFile() {
    const path = (els.filesCurrent.value || '').trim();
    if (!path) {
      toast('Indiquez un chemin de fichier.', true);
      return;
    }
    try {
      const res = await window.desk.request('files.write', { path, content: els.filesEditor.value });
      state.filesCurrent = res.path;
      els.filesCurrent.value = res.path;
      els.filesState.textContent = `Enregistré : ${res.path} (${res.bytes || 0} octets)`;
      toast('Fichier enregistré.');
      loadFiles(state.filesPath || '.');
    } catch (err) {
      toast((err && err.message) || 'Enregistrement impossible.', true);
    }
  }

  async function undoAgentEdit() {
    const path = (els.filesCurrent.value || '').trim();
    if (!path) {
      toast('Sélectionnez un fichier.', true);
      return;
    }
    try {
      const res = await window.desk.request('edit.undo', { path, steps: 1 });
      if (res && res.ok) {
        toast(res.summary || 'Modification annulée.');
        await openFile(res.path || path);
      } else {
        toast((res && (res.error || res.summary)) || 'Aucune version précédente.', true);
      }
    } catch (err) {
      toast((err && err.message) || 'Annulation impossible.', true);
    }
  }

  function newFileDraft() {
    state.filesCurrent = null;
    const base = state.filesPath && state.filesPath !== '.' ? state.filesPath + '/' : '';
    els.filesCurrent.value = base + 'nouveau.txt';
    els.filesEditor.value = '';
    els.filesState.textContent = 'Nouveau fichier : modifiez le chemin puis Enregistrer.';
    try { els.filesCurrent.focus(); els.filesCurrent.select(); } catch (_) {}
  }

  // ------------------------------------------------------------------ bibliothèque de prompts
  async function openPromptsModal() {
    show(els.promptsOverlay);
    await loadPrompts();
  }

  function closePromptsModal() {
    hide(els.promptsOverlay);
  }

  async function loadPrompts() {
    try {
      const res = await window.desk.request('prompts.list', {});
      renderPrompts(res.prompts || [], res.history || []);
    } catch (err) {
      toast((err && err.message) || 'Prompts indisponibles.', true);
    }
  }

  function usePrompt(text) {
    els.input.value = text;
    autoResizeInput();
    updateComposer();
    focusComposer();
    hide(els.promptsOverlay);
    toast('Prompt placé dans le composer.');
  }

  function renderPrompts(prompts, history) {
    els.promptsList.replaceChildren();
    els.promptsHistory.replaceChildren();
    if (!prompts.length) els.promptsList.appendChild(el('div', 'memory-empty', 'Aucun prompt enregistré.'));
    for (const p of prompts) {
      const row = el('div', 'memory-item');
      const left = el('div');
      left.appendChild(el('div', 'memory-text', p.title || 'Prompt'));
      left.appendChild(el('div', 'memory-date', `${formatDate(p.created_at)} · ${String(p.content || '').slice(0, 80).replace(/\n/g, ' ')}`));
      const use = el('button', 'btn secondary small', 'Utiliser');
      use.type = 'button';
      use.addEventListener('click', () => usePrompt(p.content || ''));
      const del = el('button', 'btn secondary small', 'Supprimer');
      del.type = 'button';
      del.addEventListener('click', async () => {
        try {
          await window.desk.request('prompts.delete', { id: p.id });
          loadPrompts();
        } catch (_) {}
      });
      const group = el('div', 'btn-group');
      group.append(use, del);
      row.append(left, group);
      els.promptsList.appendChild(row);
    }
    if (!history.length) els.promptsHistory.appendChild(el('div', 'memory-empty', 'Aucun prompt envoyé pour le moment.'));
    for (const h of history) {
      const row = el('button', 'history-row', String(h.text || '').replace(/\s+/g, ' ').slice(0, 140));
      row.type = 'button';
      row.title = 'Réutiliser ce prompt';
      row.addEventListener('click', () => usePrompt(h.text || ''));
      els.promptsHistory.appendChild(row);
    }
  }

  async function savePrompt(fromComposer) {
    const content = fromComposer ? els.input.value.trim() : els.promptContent.value.trim();
    if (!content) {
      toast('Le prompt est vide.', true);
      return;
    }
    try {
      await window.desk.request('prompts.add', { title: els.promptTitle.value.trim(), content });
      els.promptTitle.value = '';
      els.promptContent.value = '';
      await loadPrompts();
      toast('Prompt enregistré.');
    } catch (err) {
      toast((err && err.message) || 'Enregistrement impossible.', true);
    }
  }

  // ------------------------------------------------------------------ palette de commandes (Ctrl+K)
  function paletteCommands() {
    const setTheme = (name) => {
      const b = document.querySelector(`[data-theme-btn="${name}"]`);
      if (b) b.click();
    };
    return [
      { label: 'Nouvelle discussion', hint: 'Ctrl+N', run: createNewConversation },
      { label: 'Rechercher dans la discussion', hint: 'Ctrl+F', run: openFindBar },
      { label: 'Mémoire et suggestions', hint: 'souvenirs', run: openMemoryModal },
      { label: 'Fichiers du workspace (éditeur)', hint: 'explorer', run: openFilesModal },
      { label: 'Prompts enregistrés', hint: 'bibliothèque', run: openPromptsModal },
      { label: 'Historique des runs', hint: 'checkpoints, sauvegardes', run: openRunsModal },
      { label: "Journal d'audit", hint: 'exports JSON / CSV', run: openAuditModal },
      { label: 'Diagnostic — banc MiniBoutique', hint: 'scores', run: openBenchModal },
      { label: 'Exporter la discussion (Markdown)', hint: '', run: exportConversationMarkdown },
      { label: 'Prompt système (éditeur)', hint: '', run: openSystemPromptModal },
      { label: `Permissions : basculer (${state.permissionLevel})`, hint: 'lecture / standard / total', run: toggleMode },
      { label: `Mode pas à pas : ${state.stepByStep ? 'désactiver' : 'activer'}`, hint: '', run: toggleStepByStep },
      { label: `Mode simulation : ${state.simulation ? 'désactiver' : 'activer'}`, hint: '', run: toggleSimulation },
      { label: 'Thème Néon', hint: 'thème', run: () => setTheme('neon') },
      { label: 'Thème Matrix', hint: 'thème', run: () => setTheme('matrix') },
      { label: 'Thème Alerte rouge', hint: 'thème', run: () => setTheme('red') },
      { label: 'Thème Sans limite — Dark GPT', hint: 'thème', run: () => setTheme('dark') },
    ];
  }

  function openPalette() {
    show(els.paletteOverlay);
    els.paletteInput.value = '';
    renderPalette('');
    setTimeout(() => { try { els.paletteInput.focus(); } catch (_) {} }, 20);
  }

  function closePalette() {
    hide(els.paletteOverlay);
  }

  function renderPalette(query) {
    const q = String(query || '').trim().toLowerCase();
    const items = [];
    if (q.startsWith('/')) {
      items.push({
        label: `Envoyer la commande ${q}`,
        hint: 'commande locale',
        run: () => {
          closePalette();
          els.input.value = q;
          autoResizeInput();
          updateComposer();
          sendMessage();
        },
      });
    } else {
      for (const cmd of paletteCommands()) {
        if (!q || `${cmd.label} ${cmd.hint}`.toLowerCase().includes(q)) items.push(cmd);
      }
    }
    state.paletteItems = items;
    state.paletteIndex = 0;
    renderPaletteList();
    // Recherche dans toutes les discussions passées (asynchrone, anti-rebond simple).
    if (q.length >= 2 && !q.startsWith('/')) {
      const seq = ++state.paletteSeq;
      const needle = q;
      setTimeout(async () => {
        try {
          const res = await window.desk.request('conversations.search_all', { query: needle, limit: 8 });
          if (seq !== state.paletteSeq || els.paletteInput.value.trim().toLowerCase() !== needle) return;
          const results = (res && res.results) || [];
          for (const r of results) {
            items.push({
              label: `[${r.title}] ${String(r.snippet || '').replace(/\s+/g, ' ').slice(0, 90)}`,
              hint: 'discussion',
              run: () => {
                closePalette();
                if (!state.streaming) selectConversation(r.conversation_id);
              },
            });
          }
          state.paletteItems = items;
          renderPaletteList();
        } catch (_) {}
      }, 180);
    }
  }

  function renderPaletteList() {
    els.paletteList.replaceChildren();
    const items = state.paletteItems;
    if (!items.length) {
      els.paletteList.appendChild(el('div', 'memory-empty', 'Aucune commande trouvée.'));
      return;
    }
    items.forEach((item, idx) => {
      const row = el('button', 'palette-item' + (idx === state.paletteIndex ? ' active' : ''));
      row.type = 'button';
      row.appendChild(el('span', 'palette-label', item.label));
      if (item.hint) row.appendChild(el('span', 'palette-hint', item.hint));
      row.addEventListener('mousemove', () => {
        if (state.paletteIndex !== idx) {
          state.paletteIndex = idx;
          renderPaletteList();
        }
      });
      row.addEventListener('click', () => { closePalette(); try { item.run(); } catch (_) {} });
      els.paletteList.appendChild(row);
    });
  }

  function paletteKeydown(e) {
    const items = state.paletteItems;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (!items.length) return;
      state.paletteIndex = (state.paletteIndex + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
      renderPaletteList();
      const active = els.paletteList.querySelector('.palette-item.active');
      if (active && active.scrollIntoView) active.scrollIntoView({ block: 'nearest' });
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const item = items[state.paletteIndex];
      if (item) { closePalette(); try { item.run(); } catch (_) {} }
    } else if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      closePalette();
    }
  }

  // ------------------------------------------------------------------ recherche dans la conversation (Ctrl+F)
  function openFindBar() {
    if (!state.activeId) return;
    show(els.findBar);
    setTimeout(() => { try { els.findInput.focus(); els.findInput.select(); } catch (_) {} }, 20);
  }

  function closeFindBar() {
    clearFindHighlights();
    hide(els.findBar);
    if (els.findCount) els.findCount.textContent = '0/0';
  }

  function clearFindHighlights() {
    const marks = Array.from(els.messages.querySelectorAll('mark.find-hit'));
    for (const mark of marks) {
      const parent = mark.parentNode;
      if (!parent) continue;
      parent.replaceChild(document.createTextNode(mark.textContent || ''), mark);
      parent.normalize();
    }
    state.findMarks = [];
    state.findIndex = -1;
  }

  function runFind(query) {
    clearFindHighlights();
    const needle = String(query || '');
    if (!needle.trim()) {
      if (els.findCount) els.findCount.textContent = '0/0';
      return;
    }
    const low = needle.toLowerCase();
    const walker = document.createTreeWalker(els.messages, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        if (!node.nodeValue || !node.nodeValue.toLowerCase().includes(low)) return NodeFilter.FILTER_REJECT;
        const parentEl = node.parentElement;
        if (!parentEl || parentEl.closest('.msg-actions, .copy-btn, .tool-output')) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    for (const node of nodes) {
      const text = node.nodeValue || '';
      const lower = text.toLowerCase();
      const frag = document.createDocumentFragment();
      let pos = 0;
      let hit = lower.indexOf(low, pos);
      while (hit >= 0) {
        if (hit > pos) frag.appendChild(document.createTextNode(text.slice(pos, hit)));
        const mark = document.createElement('mark');
        mark.className = 'find-hit';
        mark.textContent = text.slice(hit, hit + needle.length);
        frag.appendChild(mark);
        state.findMarks.push(mark);
        pos = hit + needle.length;
        hit = lower.indexOf(low, pos);
      }
      if (pos < text.length) frag.appendChild(document.createTextNode(text.slice(pos)));
      if (node.parentNode) node.parentNode.replaceChild(frag, node);
    }
    state.findIndex = state.findMarks.length ? 0 : -1;
    updateFindCurrent(true);
  }

  function updateFindCurrent(scroll) {
    state.findMarks.forEach((m) => m.classList.remove('current'));
    if (state.findIndex >= 0 && state.findIndex < state.findMarks.length) {
      const m = state.findMarks[state.findIndex];
      m.classList.add('current');
      if (scroll && m.scrollIntoView) m.scrollIntoView({ block: 'center', behavior: 'smooth' });
    }
    if (els.findCount) {
      els.findCount.textContent = state.findMarks.length ? `${state.findIndex + 1}/${state.findMarks.length}` : '0/0';
    }
  }

  function stepFind(delta) {
    if (!state.findMarks.length) return;
    state.findIndex = (state.findIndex + delta + state.findMarks.length) % state.findMarks.length;
    updateFindCurrent(true);
  }

  // ------------------------------------------------------------------ glisser-déposer et estimation
  async function importDroppedFiles(fileList) {
    const files = Array.from(fileList || []).slice(0, 8);
    if (!files.length) return;
    const imported = [];
    for (const file of files) {
      if (file.size > 20 * 1024 * 1024) {
        toast(`${file.name} ignoré : plus de 20 Mo.`, true);
        continue;
      }
      try {
        const dataUrl = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result || ''));
          reader.onerror = () => reject(new Error('lecture impossible'));
          reader.readAsDataURL(file);
        });
        const res = await window.desk.request('files.import', { name: file.name, data_base64: dataUrl });
        imported.push(res.path);
      } catch (err) {
        toast(`${file.name} : ${(err && err.message) || 'import impossible'}`, true);
      }
    }
    if (imported.length) {
      const mention = imported.map((p) => `- ${p}`).join('\n');
      const prefix = els.input.value.trim() ? els.input.value.trimEnd() + '\n\n' : '';
      els.input.value = prefix + `Fichiers importés dans le workspace (utilise-les comme source) :\n${mention}\n`;
      autoResizeInput();
      updateComposer();
      focusComposer();
      hide(els.dropOverlay);
      toast(`${imported.length} fichier(s) importé(s) dans workspace/imports.`);
    }
  }

  function bindDragAndDrop() {
    let depth = 0;
    window.addEventListener('dragenter', (e) => {
      if (!e.dataTransfer || !Array.from(e.dataTransfer.types || []).includes('Files')) return;
      depth += 1;
      show(els.dropOverlay);
    });
    window.addEventListener('dragover', (e) => {
      if (e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files')) e.preventDefault();
    });
    window.addEventListener('dragleave', () => {
      depth = Math.max(0, depth - 1);
      if (!depth) hide(els.dropOverlay);
    });
    window.addEventListener('drop', (e) => {
      depth = 0;
      hide(els.dropOverlay);
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        e.preventDefault();
        importDroppedFiles(e.dataTransfer.files);
      }
    });
  }

  function scheduleEstimate() {
    clearTimeout(state.estimateTimer);
    const text = els.input.value.trim();
    if (!els.estimateHint) return;
    if (text.length < 15 || state.streaming) {
      hide(els.estimateHint);
      return;
    }
    state.estimateTimer = setTimeout(async () => {
      try {
        const res = await window.desk.request('chat.estimate', { text });
        if (res && res.project && res.text && els.input.value.trim() === text) {
          els.estimateHint.textContent = res.text;
          show(els.estimateHint);
        } else {
          hide(els.estimateHint);
        }
      } catch (_) {
        hide(els.estimateHint);
      }
    }, 400);
  }

  // ------------------------------------------------------------------ modal helpers
  function closeTopModalByEscape() {
    if (els.paletteOverlay && !els.paletteOverlay.classList.contains('hidden')) {
      closePalette();
      return;
    }
    if (els.planEditOverlay && !els.planEditOverlay.classList.contains('hidden')) {
      hide(els.planEditOverlay);
      return;
    }
    if (els.editMsgOverlay && !els.editMsgOverlay.classList.contains('hidden')) {
      hide(els.editMsgOverlay);
      return;
    }
    if (els.promptsOverlay && !els.promptsOverlay.classList.contains('hidden')) {
      closePromptsModal();
      return;
    }
    if (els.filesOverlay && !els.filesOverlay.classList.contains('hidden')) {
      closeFilesModal();
      return;
    }
    if (els.findBar && !els.findBar.classList.contains('hidden')) {
      closeFindBar();
      return;
    }
    if (!els.systemPromptOverlay.classList.contains('hidden')) {
      closeSystemPromptModal();
      return;
    }
    if (!els.confirmOverlay.classList.contains('hidden')) {
      closeConfirm();
      return;
    }
    if (!els.renameOverlay.classList.contains('hidden')) {
      closeRenameModal();
      return;
    }
    if (els.benchOverlay && !els.benchOverlay.classList.contains('hidden')) {
      closeBenchModal();
      return;
    }
    if (els.auditOverlay && !els.auditOverlay.classList.contains('hidden')) {
      closeAuditModal();
      return;
    }
    if (els.runsOverlay && !els.runsOverlay.classList.contains('hidden')) {
      closeRunsModal();
      return;
    }
    if (!els.memoryOverlay.classList.contains('hidden')) {
      closeMemoryModal();
    }
  }

  // ------------------------------------------------------------------ events binding
  function bindEvents() {
    els.newChatBtn.addEventListener('click', createNewConversation);
    els.searchInput.addEventListener('input', () => {
      state.searchQuery = els.searchInput.value.trim();
      clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(() => { refreshConversations(); }, 150);
    });

    els.memoryBtn.addEventListener('click', openMemoryModal);
    els.memoryClose.addEventListener('click', closeMemoryModal);
    els.memoryDone.addEventListener('click', closeMemoryModal);
    els.memoryOverlay.addEventListener('mousedown', (e) => { if (e.target === els.memoryOverlay) closeMemoryModal(); });
    els.memoryClear.addEventListener('click', askClearMemory);
    els.memoryForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const text = els.memoryInput.value.trim();
      if (!text) return;
      try {
        const res = await window.desk.request('memory.add', { text });
        if (res && res.ok === false && res.conflict) {
          openConfirm({
            title: 'Remplacer un souvenir ?',
            message: `« ${res.conflict.text} » contredit « ${text} ». Remplacer l'ancien souvenir ?`,
            confirmLabel: 'Remplacer',
            danger: true,
            onConfirm: async () => {
              try {
                await window.desk.request('memory.add', { text, force: true });
                els.memoryInput.value = '';
                await loadMemories();
                renderMemoryList();
                toast('Souvenir remplacé.');
              } catch (err) {
                toast((err && err.message) || 'Ajout impossible.', true);
              }
            },
          });
          return;
        }
        if (res && res.ok === false) {
          toast(res.error || 'Ajout impossible.', true);
          return;
        }
        els.memoryInput.value = '';
        await loadMemories();
        renderMemoryList();
        toast(res && res.duplicate ? 'Ce fait est déjà en mémoire.' : 'Souvenir ajouté.');
      } catch (err) {
        toast((err && err.message) || 'Ajout impossible.', true);
      }
    });

    els.workspaceBtn.addEventListener('click', async () => {
      try {
        const res = await window.desk.openWorkspace();
        if (res && res.ok === false) toast(res.error || 'Ouverture impossible.', true);
      } catch (err) {
        toast('Ouverture impossible.', true);
      }
    });

    els.renameChatBtn.addEventListener('click', () => openRenameModal(state.activeMeta));
    els.deleteChatBtn.addEventListener('click', () => askDeleteConversation(state.activeMeta));
    els.renameForm.addEventListener('submit', (e) => {
      e.preventDefault();
      submitRename();
    });
    els.renameCancel.addEventListener('click', closeRenameModal);
    els.renameOverlay.addEventListener('mousedown', (e) => { if (e.target === els.renameOverlay) closeRenameModal(); });

    els.confirmCancel.addEventListener('click', closeConfirm);
    els.confirmOk.addEventListener('click', acceptConfirm);
    els.confirmOverlay.addEventListener('mousedown', (e) => { if (e.target === els.confirmOverlay) closeConfirm(); });

    els.modeToggle.addEventListener('click', toggleMode);
    window.addEventListener('desk:theme', () => {
      updateComposer();
      renderHeader();
      document.querySelectorAll('.msg-author').forEach((node) => {
        if (/^(desk|dark) gpt$/i.test(String(node.textContent || '').trim())) {
          node.textContent = appName();
        }
      });
    });

    els.input.addEventListener('input', () => {
      autoResizeInput();
      updateComposer();
      scheduleEstimate();
    });
    els.input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendMessage();
      }
    });
    els.sendBtn.addEventListener('click', sendMessage);
    els.stopBtn.addEventListener('click', stopGeneration);

    els.errorRetry.addEventListener('click', async () => {
      const st = await loadStatus(true);
      if (st && st.ollama && st.ollama.ok) hideErrorBanner();
    });
    els.errorClose.addEventListener('click', hideErrorBanner);

    els.approvalAllow.addEventListener('click', () => respondApproval(true));
    els.approvalDeny.addEventListener('click', () => respondApproval(false));

    els.emptyState.addEventListener('click', (e) => {
      const btn = e.target.closest('.suggestion');
      if (!btn || state.streaming) return;
      els.input.value = btn.dataset.suggest || '';
      autoResizeInput();
      updateComposer();
      focusComposer();
    });

    els.messages.addEventListener('click', async (e) => {
      const copyBtn = e.target.closest('.copy-btn');
      if (copyBtn) {
        const block = copyBtn.closest('.code-block');
        const codeEl = block ? block.querySelector('code') : null;
        if (!codeEl) return;
        try {
          await window.desk.copyText(codeEl.textContent || '');
          copyBtn.classList.add('copied');
          const label = copyBtn.querySelector('.copy-label');
          const icon = copyBtn.querySelector('.copy-icon');
          if (label) label.textContent = 'Copié';
          if (icon) icon.textContent = '✓';
          clearTimeout(copyBtn._copyTimer);
          copyBtn._copyTimer = setTimeout(() => {
            copyBtn.classList.remove('copied');
            if (label) label.textContent = 'Copier';
            if (icon) icon.textContent = '⧉';
          }, 1600);
        } catch (err) {
          toast('Copie impossible.', true);
        }
        return;
      }
      const link = e.target.closest('a[data-external]');
      if (link) {
        e.preventDefault();
        const href = link.getAttribute('href') || '';
        if (/^https?:\/\//i.test(href)) window.desk.openExternal(href);
      }
    });

    document.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        openPalette();
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'f') {
        e.preventDefault();
        openFindBar();
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
        e.preventDefault();
        if (!state.streaming && els.input.value.trim()) sendMessage();
        return;
      }
      if (e.key !== 'Escape') return;
      if (!els.approvalOverlay.classList.contains('hidden')) {
        if (!state.approvalBusy) respondApproval(false);
        return;
      }
      const modalOpen = [els.systemPromptOverlay, els.confirmOverlay, els.renameOverlay, els.memoryOverlay, els.runsOverlay, els.auditOverlay, els.benchOverlay, els.paletteOverlay, els.planEditOverlay, els.editMsgOverlay, els.filesOverlay, els.promptsOverlay, els.findBar]
        .some((n) => n && !n.classList.contains('hidden'));
      if (!modalOpen && state.streaming) {
        stopGeneration();
        return;
      }
      closeTopModalByEscape();
    });
    // Export, simulation, historique, audit, banc
    if (els.exportChatBtn) els.exportChatBtn.addEventListener('click', exportConversationMarkdown);
    if (els.simToggle) els.simToggle.addEventListener('click', toggleSimulation);
    if (els.runsBtn) els.runsBtn.addEventListener('click', openRunsModal);
    if (els.runsClose) els.runsClose.addEventListener('click', closeRunsModal);
    if (els.runsDone) els.runsDone.addEventListener('click', closeRunsModal);
    if (els.runsRefresh) els.runsRefresh.addEventListener('click', loadRuns);
    if (els.runsOverlay) els.runsOverlay.addEventListener('mousedown', (e) => { if (e.target === els.runsOverlay) closeRunsModal(); });
    if (els.auditBtn) els.auditBtn.addEventListener('click', openAuditModal);
    if (els.auditClose) els.auditClose.addEventListener('click', closeAuditModal);
    if (els.auditDone) els.auditDone.addEventListener('click', closeAuditModal);
    if (els.auditRefresh) els.auditRefresh.addEventListener('click', loadAudit);
    if (els.auditOverlay) els.auditOverlay.addEventListener('mousedown', (e) => { if (e.target === els.auditOverlay) closeAuditModal(); });
    if (els.auditQuery) els.auditQuery.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); loadAudit(); } });
    if (els.auditEvent) els.auditEvent.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); loadAudit(); } });
    if (els.benchBtn) els.benchBtn.addEventListener('click', openBenchModal);
    if (els.benchClose) els.benchClose.addEventListener('click', closeBenchModal);
    if (els.benchDone) els.benchDone.addEventListener('click', closeBenchModal);
    if (els.benchStart) els.benchStart.addEventListener('click', startBench);
    if (els.benchOverlay) els.benchOverlay.addEventListener('mousedown', (e) => { if (e.target === els.benchOverlay) closeBenchModal(); });
    // System prompt modal
    els.systemPromptSave.addEventListener('click', saveSystemPrompt);
    els.systemPromptRestore.addEventListener('click', restoreSystemPrompt);
    els.systemPromptCancel.addEventListener('click', cancelSystemPrompt);
    els.systemPromptCopy.addEventListener('click', copySystemPrompt);
    els.systemPromptImport.addEventListener('click', importSystemPrompt);
    els.systemPromptExport.addEventListener('click', exportSystemPrompt);
    els.systemPromptClose.addEventListener('click', closeSystemPromptModal);
    els.systemPromptOverlay.addEventListener('mousedown', (e) => {
      if (e.target === els.systemPromptOverlay) closeSystemPromptModal();
    });
    els.systemPromptContent.addEventListener('input', onSystemPromptInput);
    els.systemPromptBtn.addEventListener('click', openSystemPromptModal);

    // Vague 4 : mode, modèle, palette, recherche, fichiers, prompts, profil, exports, sauvegardes.
    if (els.stepToggle) els.stepToggle.addEventListener('click', toggleStepByStep);
    if (els.modelSelect) els.modelSelect.addEventListener('change', changeModel);
    if (els.filesBtn) els.filesBtn.addEventListener('click', openFilesModal);
    if (els.filesClose) els.filesClose.addEventListener('click', closeFilesModal);
    if (els.filesDone) els.filesDone.addEventListener('click', closeFilesModal);
    if (els.filesOverlay) els.filesOverlay.addEventListener('mousedown', (e) => { if (e.target === els.filesOverlay) closeFilesModal(); });
    if (els.filesRefresh) els.filesRefresh.addEventListener('click', () => loadFiles(state.filesPath || '.'));
    if (els.filesUp) els.filesUp.addEventListener('click', () => {
      const cur = state.filesPath || '.';
      if (cur === '.' || cur === '') return;
      const parts = cur.replace(/\\/g, '/').split('/').filter(Boolean);
      parts.pop();
      loadFiles(parts.length ? parts.join('/') : '.');
    });
    if (els.filesNew) els.filesNew.addEventListener('click', newFileDraft);
    if (els.filesSave) els.filesSave.addEventListener('click', saveFile);
    if (els.filesUndo) els.filesUndo.addEventListener('click', undoAgentEdit);
    if (els.promptsBtn) els.promptsBtn.addEventListener('click', openPromptsModal);
    if (els.promptsClose) els.promptsClose.addEventListener('click', closePromptsModal);
    if (els.promptsDone) els.promptsDone.addEventListener('click', closePromptsModal);
    if (els.promptsOverlay) els.promptsOverlay.addEventListener('mousedown', (e) => { if (e.target === els.promptsOverlay) closePromptsModal(); });
    if (els.promptSave) els.promptSave.addEventListener('click', () => savePrompt(false));
    if (els.promptSaveCurrent) els.promptSaveCurrent.addEventListener('click', () => savePrompt(true));
    if (els.planEditCancel) els.planEditCancel.addEventListener('click', () => hide(els.planEditOverlay));
    if (els.planEditSave) els.planEditSave.addEventListener('click', savePlanEdit);
    if (els.planEditOverlay) els.planEditOverlay.addEventListener('mousedown', (e) => { if (e.target === els.planEditOverlay) hide(els.planEditOverlay); });
    if (els.editMsgCancel) els.editMsgCancel.addEventListener('click', () => hide(els.editMsgOverlay));
    if (els.editMsgSave) els.editMsgSave.addEventListener('click', submitEditMsg);
    if (els.editMsgOverlay) els.editMsgOverlay.addEventListener('mousedown', (e) => { if (e.target === els.editMsgOverlay) hide(els.editMsgOverlay); });
    if (els.paletteOverlay) els.paletteOverlay.addEventListener('mousedown', (e) => { if (e.target === els.paletteOverlay) closePalette(); });
    if (els.paletteInput) {
      els.paletteInput.addEventListener('input', () => renderPalette(els.paletteInput.value));
      els.paletteInput.addEventListener('keydown', paletteKeydown);
    }
    if (els.findInput) {
      els.findInput.addEventListener('input', () => runFind(els.findInput.value));
      els.findInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); stepFind(e.shiftKey ? -1 : 1); }
        else if (e.key === 'Escape') { e.preventDefault(); closeFindBar(); focusComposer(); }
      });
    }
    if (els.findPrev) els.findPrev.addEventListener('click', () => stepFind(-1));
    if (els.findNext) els.findNext.addEventListener('click', () => stepFind(1));
    if (els.findClose) els.findClose.addEventListener('click', closeFindBar);
    if (els.profileSave) els.profileSave.addEventListener('click', saveProfile);
    if (els.auditExportJson) els.auditExportJson.addEventListener('click', () => exportAudit('json'));
    if (els.auditExportCsv) els.auditExportCsv.addEventListener('click', () => exportAudit('csv'));
    if (els.diagExportBtn) els.diagExportBtn.addEventListener('click', exportDiagnostic);
    if (els.backupCreate) els.backupCreate.addEventListener('click', createBackup);
    bindDragAndDrop();
  }

  async function init() {
    cacheEls();
    const hint = el('div', 'estimate-hint hidden');
    hint.id = 'estimate-hint';
    const composerArea = document.querySelector('.composer-area');
    if (composerArea) composerArea.appendChild(hint);
    els.estimateHint = hint;
    bindEvents();
    window.desk.onEvent(handleEvent);
    updateComposer();
    renderHeader();
    renderConversationList();
    await Promise.all([refreshConversations(), loadStatus(true)]);
    await loadMode();
    applyMode();
    await loadSimulation();
    await loadModels();
    if (state.conversations.length) {
      await selectConversation(state.conversations[0].id);
    } else {
      renderMessages();
    }
    // Ollama may still be starting (auto-start by main process): refresh the
    // status badge while offline, without polling forever.
    let offlineChecks = 0;
    setInterval(async () => {
      if (state.streaming || offlineChecks >= 40) return;
      if (state.status && state.status.ollama && state.status.ollama.ok) return;
      offlineChecks += 1;
      await loadStatus(true);
    }, 3000);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
