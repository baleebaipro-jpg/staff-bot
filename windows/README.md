# RADI Team для Windows

Приложение для компьютера (Windows) — тот же **кабинет руководителя**, что в Telegram и в приложении
на телефоне. Это тонкая оболочка (Electron) вокруг веб-кабинета: открывает `…/?app=windows`.

- Вход — через бот сотрудников (ссылка t.me открывается в Telegram на компьютере) **или** по логину/паролю
  руководителя. Токен сессии хранится и не слетает между запусками (`appauth.py`, `app_sessions`).
- Ссылки на Telegram, телефоны и другие сайты открываются во внешней программе, а не внутри кабинета.
- Руководитель видит всё (все филиалы) — как на телефоне, только на большом экране.

## Файлы
| Файл | Что |
|---|---|
| `main.js` | окно приложения, загрузка кабинета, внешние ссылки |
| `preload.js` | мост `window.RadiApp` (открыть ссылку наружу) |
| `package.json` | зависимости + сборка installer (electron-builder, NSIS) |
| `build/icon.ico` | иконка приложения (из иконки RADI Team) |
| `../.github/workflows/windows-build.yml` | сборка `.exe` в GitHub Actions |

## Сборка
Автоматически в GitHub Actions (вкладка Actions → **Build RADI Team (Windows)** → Run workflow),
результат — `RADI-Team-Windows` (installer `RADI-Team-Setup-*.exe`).

Локально (на Windows, нужен Node 20):
```
cd windows
npm install
npm run dist     # dist/RADI-Team-Setup-*.exe
```

## Адрес сервера
`main.js` → `SERVER`. Сейчас: `https://staff-bot-production-7a47ab13.up.railway.app/`.
