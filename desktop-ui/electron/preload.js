'use strict';

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('__SAY_PILOT__', {
  invoke: function (command, payload) {
    return ipcRenderer.invoke('say-pilot:command', String(command), payload || {});
  },
  onBridgeEvent: function (callback) {
    if (typeof callback !== 'function') {
      return function () {};
    }
    const listener = function (_event, payload) {
      callback(payload);
    };
    ipcRenderer.on('bridge-event', listener);
    return function () {
      ipcRenderer.removeListener('bridge-event', listener);
    };
  },
  onWindowCommand: function (callback) {
    if (typeof callback !== 'function') {
      return function () {};
    }
    const listener = function (_event, command) {
      callback(command);
    };
    ipcRenderer.on('window-command', listener);
    return function () {
      ipcRenderer.removeListener('window-command', listener);
    };
  },
});
