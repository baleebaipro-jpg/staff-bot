// Мост для страницы кабинета: window.RadiApp.* — как в приложении на телефоне.
// Нужен только для того, чтобы ссылки (Telegram-вход, телефоны) открывались во внешней программе.
const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("RadiApp", {
  openExternal: (url) => ipcRenderer.send("radi-open-external", String(url || "")),
  setBars: () => {},            // на Windows нет цветных полос статус-бара — ничего не делаем
  version: () => "1.2",
  refocus: () => ipcRenderer.send("radi-refocus"),  // клавиатура «отвалилась» от полей — вернуть фокус окну
});
