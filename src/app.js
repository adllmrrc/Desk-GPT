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
    els.input.placeholder = state.streaming
      ? 'Desk GPT répond… (cliquez sur Arrêter pour interrompre)'
      : 'Écrivez un message à Desk GPT…';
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
      if (res && typeof res.auto_approve === 'boolean') {
        state.autoApprove = res.auto_approve;
        applyMode();
      }
    } catch (err) {
      // Le mode n'est pas critique : on reste sur le défaut (manuel).
      console.error('mode.get failed', err);
    }
  }

  function applyMode() {
    if (!els.modeToggle || !els.modeLabel) return;
    els.modeToggle.classList.toggle('on', state.autoApprove);
    els.modeLabel.textContent = state.autoApprove ? 'AUTO' : 'MANUEL';
    els.modeToggle.setAttribute('aria-pressed', String(state.autoApprove));
    els.modeToggle.title = state.autoApprove
      ? "Mode auto : accès complet au PC, tous les outils sans confirmation"
      : 'Mode manuel : confirmation requise avant chaque outil';
  }

  async function toggleMode() {
    if (state.streaming) {
      toast("Impossible de changer de mode pendant une réponse en cours.");
      return;
    }
    try {
      const res = await window.desk.mode.set(!state.autoApprove);
      if (res && typeof res.auto_approve === 'boolean') {
        state.autoApprove = res.auto_approve;
        applyMode();
        toast(state.autoApprove ? 'Mode auto activé' : 'Mode manuel activé');
      }
    } catch (err) {
      toast((err && err.message) || 'Changement de mode impossible.', true);
    }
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
    els.chatTitle.textContent = hasActive && state.activeMeta ? state.activeMeta.title : 'Desk GPT';
    if (state.streaming) {
      els.chatSubtitle.textContent = 'Réponse en cours…';
    } else if (hasActive && state.messages.length) {
      els.chatSubtitle.textContent = 'Discussion enregistrée localement · RANA 9B';
    } else {
      els.chatSubtitle.textContent = 'Assistant local gratuit · vos données restent sur ce PC';
    }
    els.renameChatBtn.disabled = !hasActive || state.streaming;
    els.deleteChatBtn.disabled = !hasActive || state.streaming;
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
    head.append(el('span', 'msg-author', 'Desk GPT'), el('span', 'local-badge', 'local'));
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
    details.appendChild(el('pre', 'tool-output', output));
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

  function buildMessageEl(msg) {
    if (msg.role === 'user') {
      const wrap = el('div', 'message user');
      wrap.dataset.testid = 'message-user';
      wrap.appendChild(el('div', 'user-bubble', msg.content || ''));
      return wrap;
    }
    const shell = makeAssistantShell();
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
    shell.text = content;
    return shell.el;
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
    thinking.append(spinner, el('span', '', 'Desk GPT prépare sa réponse…'));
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
        if (wasCancelled) toast('Réponse arrêtée.');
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
        showErrorBanner(ev.message || "Le moteur local s'est arrêté. Relancez Desk GPT.");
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
      els.approvalPreview.textContent = preview;
      show(els.approvalPreviewWrap);
    } else {
      els.approvalPreview.textContent = '';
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
      const empty = el('div', 'memory-empty', "Aucun souvenir enregistré pour le moment. Desk GPT retiendra ce que vous lui demandez de retenir.");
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
      left.append(el('div', 'memory-text', mem.text), el('div', 'memory-date', formatDate(mem.created_at)));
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

  async function openMemoryModal() {
    show(els.memoryOverlay);
    await loadMemories();
    renderMemoryList();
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
      message: 'Tous les souvenirs persistants seront supprimés définitivement. Desk GPT ne s’en souviendra plus dans les prochaines discussions.',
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

  // ------------------------------------------------------------------ modal helpers
  function closeTopModalByEscape() {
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

    els.input.addEventListener('input', () => {
      autoResizeInput();
      updateComposer();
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
      if (e.key !== 'Escape') return;
      if (!els.approvalOverlay.classList.contains('hidden')) {
        if (!state.approvalBusy) respondApproval(false);
        return;
      }
      closeTopModalByEscape();
    });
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
  }

  async function init() {
    cacheEls();
    bindEvents();
    window.desk.onEvent(handleEvent);
    updateComposer();
    renderHeader();
    renderConversationList();
    await Promise.all([refreshConversations(), loadStatus(true)]);
    await loadMode();
    applyMode();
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
