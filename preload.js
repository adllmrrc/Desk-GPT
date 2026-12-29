'use strict';

const { contextBridge, ipcRenderer } = require('electron');

async function invokeRequest(method, params) {
  const res = await ipcRenderer.invoke('desk:request', { method, params: params || {} });
  if (!res || !res.ok) {
    const err = new Error((res && res.error) || 'Erreur du moteur local.');
    err.kind = res && res.kind;
    throw err;
  }
  return res.result;
}

contextBridge.exposeInMainWorld('desk', {
  request: (method, params) => invokeRequest(method, params),
  onEvent: (callback) => {
    const listener = (_event, ev) => {
      try {
        callback(ev);
      } catch (err) {
        console.error('event handler error', err);
      }
    };
    ipcRenderer.on('backend:event', listener);
    return () => ipcRenderer.removeListener('backend:event', listener);
  },
  openWorkspace: () => ipcRenderer.invoke('desk:open-workspace'),
  openExternal: (url) => ipcRenderer.invoke('desk:open-external', url),
  copyText: (text) => ipcRenderer.invoke('desk:copy-text', text),
  notify: (title, body) => ipcRenderer.invoke('desk:notify', { title, body }),
  setTrayStatus: (text) => ipcRenderer.invoke('desk:tray-status', { text }),
  sysStats: () => ipcRenderer.invoke('desk:sys-stats'),
  setUiTheme: (theme) => ipcRenderer.invoke('desk:ui-theme', theme),
  mode: {
    get: () => ipcRenderer.invoke('desk:mode-get', {}),
    set: (params) => ipcRenderer.invoke('desk:mode-set', params && typeof params === 'object' ? params : { enabled: Boolean(params) }),
  },
  api: {
    status: () => ipcRenderer.invoke('desk:api-status', {}),
    start: () => ipcRenderer.invoke('desk:api-start', {}),
    stop: () => ipcRenderer.invoke('desk:api-stop', {}),
  },
  jobs: {
    create: (params) => ipcRenderer.invoke('desk:request', { method: 'jobs.create', params: params || {} }),
  },
  systemPrompt: {
    get: () => invokeRequest('system_prompt.get', {}),
    save: (content) => invokeRequest('system_prompt.save', { content }),
    restore: () => invokeRequest('system_prompt.restore', {}),
  },
});
