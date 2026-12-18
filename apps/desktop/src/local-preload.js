// Local mode: the page talks to the local server directly; the app adds only "Show folder" for the debug log.
'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('JustWattsLocal', {
  app: 'desktop-local',
  openDebugFolder: () => ipcRenderer.invoke('open-debug-folder'),
});
