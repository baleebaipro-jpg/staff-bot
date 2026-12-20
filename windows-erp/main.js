// RADI ERP для Windows (оболочка вокруг веб-кабинета) — только раздел ERP, как приложение RADI ERP на Android (?app=erp):
//  - вход через бот сотрудников (ссылка t.me открывается в Telegram на компьютере);
//  - или вход по логину/паролю, который выдал владелец;
//  - токен сессии хранится и не слетает между запусками;
//  - ссылки на Telegram / телефоны / другие сайты открываются во внешней программе.

const { app, BrowserWindow, shell, Menu, ipcMain } = require("electron");
const path = require("path");

const SERVER = "https://staff-bot-production-7a47ab13.up.railway.app/";
const START_URL = SERVER + "?app=erp";
const SERVER_HOST = new URL(SERVER).host;

// Одна копия приложения — второй запуск просто показывает уже открытое окно.
const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  let win = null;

  const isOurHost = (u) => {
    try { return new URL(u).host === SERVER_HOST; } catch (e) { return false; }
  };

  // Telegram, телефоны, другие сайты — во внешней программе, а не внутри кабинета.
  const openExternal = (u) => {
    if (/^(https?:|tg:|tel:|mailto:)/i.test(u || "")) shell.openExternal(u);
  };

  // Страница кабинета просит открыть ссылку наружу (вход через Telegram, телефоны).
  ipcMain.on("radi-open-external", (e, url) => openExternal(url));

  // Известная ошибка Electron на Windows: поле ввода перестаёт принимать клавиатуру — вернуть фокус окну.
  // Страница просит это при щелчке по полю, только если окно на самом деле не в фокусе.
  ipcMain.on("radi-refocus", () => {
    if (!win || win.isDestroyed()) return;
    if (!win.isFocused() || !win.webContents.isFocused()) { win.blur(); win.focus(); win.webContents.focus(); }
  });

  const createWindow = () => {
    win = new BrowserWindow({
      width: 1400,
      height: 880,
      minWidth: 900,
      minHeight: 600,
      backgroundColor: "#000000",
      autoHideMenuBar: true,
      title: "R-Kassa",
      icon: path.join(__dirname, "build", "icon.ico"),
      webPreferences: {
        preload: path.join(__dirname, "preload.js"),
        contextIsolation: true,
        nodeIntegration: false,
        spellcheck: false,
      },
    });

    Menu.setApplicationMenu(null); // без меню File/Edit/View — чистое окно

    // Правая кнопка мыши: «Копировать» выделенный текст, в полях — «Вырезать / Вставить».
    win.webContents.on("context-menu", (e, p) => {
      const items = [];
      if (p.isEditable) items.push({ label: "Вырезать", role: "cut", enabled: p.editFlags.canCut });
      if (p.selectionText && p.selectionText.trim() || p.isEditable) items.push({ label: "Копировать", role: "copy", enabled: p.editFlags.canCopy });
      if (p.isEditable) items.push({ label: "Вставить", role: "paste", enabled: p.editFlags.canPaste }, { type: "separator" }, { label: "Выделить всё", role: "selectAll" });
      if (items.length) Menu.buildFromTemplate(items).popup({ window: win });
    });

    // Переходы на чужой хост (t.me и т.п.) — наружу, внутри кабинета не открываем.
    win.webContents.on("will-navigate", (e, url) => {
      if (!isOurHost(url)) { e.preventDefault(); openExternal(url); }
    });
    win.webContents.setWindowOpenHandler(({ url }) => {
      if (isOurHost(url)) return { action: "allow" };
      openExternal(url);
      return { action: "deny" };
    });

    // Разрешить камеру/микрофон только своему серверу (видео-подтверждение, если понадобится).
    win.webContents.session.setPermissionRequestHandler((wc, perm, cb, details) => {
      const ok = isOurHost(details.requestingUrl || START_URL) &&
        (perm === "media" || perm === "clipboard-read" || perm === "clipboard-sanitized-write" || perm === "fullscreen");
      cb(!!ok);
    });

    const loadApp = () => win.loadURL(START_URL);
    loadApp();

    // Ctrl+R — обновить страницу без закрытия программы (F1–F5 — разделы R-Kassa, их ловит страница).
    win.webContents.on("before-input-event", (e, inp) => {
      if (inp.type !== "keyDown") return;
      if (inp.control && (inp.key === "r" || inp.key === "R")) {
        e.preventDefault();
        if (win.webContents.getURL().startsWith("data:")) loadApp(); else win.webContents.reload();
      }
    });
    // окно снова стало активным — отдаём фокус странице (лечит «не печатается» после переключения окон)
    win.on("focus", () => { try { win.webContents.focus(); } catch (e) {} });

    // Нет интернета — простая страница с кнопкой «Повторить».
    win.webContents.on("did-fail-load", (e, code, desc, failedUrl, isMainFrame) => {
      if (!isMainFrame || code === -3) return; // -3 = отменённая навигация (внешняя ссылка)
      const html =
        "<html><body style='background:#000;color:#f5f3ff;font-family:sans-serif;text-align:center;padding-top:18%'>" +
        "<div style='font-size:46px'>📡</div><h2>Нет интернета</h2>" +
        "<button onclick=\"location.href='" + START_URL + "'\" " +
        "style='margin-top:18px;padding:14px 30px;border:0;border-radius:14px;background:#8b5cf6;color:#fff;font-size:16px;cursor:pointer'>" +
        "Повторить</button></body></html>";
      win.loadURL("data:text/html;charset=utf-8," + encodeURIComponent(html));
    });

    win.on("closed", () => { win = null; });
  };

  app.on("second-instance", () => {
    if (win) { if (win.isMinimized()) win.restore(); win.focus(); }
  });

  app.whenReady().then(createWindow);

  app.on("window-all-closed", () => { app.quit(); });
  app.on("activate", () => { if (BrowserWindow.getAllWindows().length === 0) createWindow(); });
}
