package uz.radi.erp;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.Manifest;
import android.provider.MediaStore;
import android.webkit.PermissionRequest;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.window.OnBackInvokedDispatcher;
import android.view.View;
import android.view.WindowManager;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

/**
 * RADI ERP — приложение для сотрудников: учёт продаж (раздел ERP кабинета, ?app=erp).
 * - запрет скриншотов и записи экрана (FLAG_SECURE), без копирования и долгого нажатия;
 * - вход через бот сотрудников (ссылка t.me открывается в Telegram) или по логину и паролю от владельца;
 * - кнопка «Назад» работает внутри кабинета;
 * - выбор фото (аватар, фото в постах).
 */
public class MainActivity extends Activity {
    private static final int FILE_REQ = 7;
    private static final int MEDIA_PERM_REQ = 8;
    private PermissionRequest pendingMedia;
    private WebView web;
    private ValueCallback<Uri[]> fileCallback;
    private String host;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        // Запрет снимков экрана, записи экрана и превью в списке недавних приложений
        getWindow().setFlags(WindowManager.LayoutParams.FLAG_SECURE, WindowManager.LayoutParams.FLAG_SECURE);
        host = Uri.parse(BuildConfig.SERVER).getHost();
        web = new WebView(this);
        setContentView(web);
        // Полосы сверху (часы) и снизу (кнопки Android) — цвета приложения, как в BILLZ: день — светлые, ночь — тёмные.
        // Страница сообщает тему (RadiApp.setBars), последняя запоминается — при запуске сразу нужный цвет.
        SharedPreferences pr = getSharedPreferences("bars", MODE_PRIVATE);
        applyBars(pr.getString("color", "#000000"), pr.getBoolean("light", false));

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setSupportZoom(false);
        s.setBuiltInZoomControls(false);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setUserAgentString(s.getUserAgentString() + " RadiErpApp/" + BuildConfig.VERSION_NAME);
        CookieManager.getInstance().setAcceptCookie(true);

        // Без долгого нажатия: не появляется меню «Копировать / Выделить всё»
        web.setLongClickable(false);
        web.setHapticFeedbackEnabled(false);
        web.setOnLongClickListener(v -> true);

        web.addJavascriptInterface(new Bridge(), "RadiApp");
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri u = request.getUrl();
                if (host != null && host.equals(u.getHost())) return false;  // свой сервер — внутри приложения
                openExternal(u.toString());  // Telegram, телефоны, другие сайты — во внешнем приложении
                return true;
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request.isForMainFrame()) showOffline();
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            /** Камера и микрофон для видео-подтверждения прихода — только своему серверу. */
            @Override
            public void onPermissionRequest(final PermissionRequest request) {
                runOnUiThread(() -> {
                    Uri o = request.getOrigin();
                    if (o == null || host == null || !host.equals(o.getHost())) { request.deny(); return; }
                    if (Build.VERSION.SDK_INT >= 23 && (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED
                            || checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED)) {
                        pendingMedia = request;
                        requestPermissions(new String[]{Manifest.permission.CAMERA, Manifest.permission.RECORD_AUDIO}, MEDIA_PERM_REQ);
                        return;
                    }
                    request.grant(request.getResources());
                });
            }

            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (fileCallback != null) fileCallback.onReceiveValue(null);
                fileCallback = callback;
                boolean video = false;
                for (String t : params.getAcceptTypes()) if (t != null && t.startsWith("video")) video = true;
                if (video) {  // запасной путь: системная камера записывает видео
                    Intent v = new Intent(MediaStore.ACTION_VIDEO_CAPTURE);
                    v.putExtra("android.intent.extras.CAMERA_FACING", 1);
                    v.putExtra("android.intent.extra.USE_FRONT_CAMERA", true);
                    v.putExtra(MediaStore.EXTRA_DURATION_LIMIT, 10);
                    try { startActivityForResult(v, FILE_REQ); return true; }
                    catch (ActivityNotFoundException e) { fileCallback = null; return false; }
                }
                Intent i = new Intent(Intent.ACTION_GET_CONTENT);
                i.addCategory(Intent.CATEGORY_OPENABLE);
                i.setType("image/*");
                try {
                    startActivityForResult(Intent.createChooser(i, "Rasm / Фото"), FILE_REQ);
                } catch (ActivityNotFoundException e) {
                    fileCallback = null;
                    return false;
                }
                return true;
            }
        });

        // Android 13+: «Назад» (кнопка и жест) — новым системным способом, иначе система может сразу закрыть приложение
        if (Build.VERSION.SDK_INT >= 33) {
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    OnBackInvokedDispatcher.PRIORITY_DEFAULT, this::handleBack);
        }

        if (savedInstanceState != null) web.restoreState(savedInstanceState);
        else web.loadUrl(BuildConfig.SERVER + "?app=erp");
    }

    private void applyBars(String color, boolean light) {
        int c;
        try { c = Color.parseColor(color); } catch (IllegalArgumentException e) { return; }
        getWindow().setStatusBarColor(c);
        getWindow().setNavigationBarColor(c);
        getWindow().getDecorView().setBackgroundColor(c);
        web.setBackgroundColor(c);
        View d = getWindow().getDecorView();
        int f = d.getSystemUiVisibility();
        if (Build.VERSION.SDK_INT >= 23)
            f = light ? (f | View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR) : (f & ~View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR);
        if (Build.VERSION.SDK_INT >= 26)
            f = light ? (f | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR) : (f & ~View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR);
        d.setSystemUiVisibility(f);
        if (Build.VERSION.SDK_INT >= 29) getWindow().setNavigationBarContrastEnforced(false);
    }

    private void showOffline() {
        String html = "<html><body style='background:#06050C;color:#f5f3ff;font-family:sans-serif;text-align:center;padding-top:40%'>"
                + "<div style='font-size:40px'>📡</div><h2>Internet yo'q / Нет интернета</h2>"
                + "<button style='margin-top:20px;padding:14px 28px;border:0;border-radius:14px;background:#7c3aed;color:#fff;font-size:16px' "
                + "onclick=\"location.href='" + BuildConfig.SERVER + "?app=erp'\">Qayta urinish / Повторить</button></body></html>";
        web.loadDataWithBaseURL(BuildConfig.SERVER, html, "text/html", "utf-8", null);
    }

    private void openExternal(String url) {
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
        } catch (ActivityNotFoundException e) {
            if (url.startsWith("tg:")) return;
            try { startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url))); } catch (Exception ignored) { }
        }
    }

    /** Мост для страницы: window.RadiApp.openExternal(url) */
    private class Bridge {
        @JavascriptInterface
        public void openExternal(final String url) {
            runOnUiThread(() -> MainActivity.this.openExternal(url));
        }

        @JavascriptInterface
        public String version() { return BuildConfig.VERSION_NAME; }

        /** Цвет полос Android под тему страницы: setBars("#f5f5f7", true) — день, setBars("#000000", false) — ночь. */
        @JavascriptInterface
        public void setBars(final String color, final boolean light) {
            runOnUiThread(() -> {
                applyBars(color, light);
                getSharedPreferences("bars", MODE_PRIVATE).edit().putString("color", color).putBoolean("light", light).apply();
            });
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == FILE_REQ && fileCallback != null) {
            Uri[] res = null;
            if (resultCode == RESULT_OK && data != null && data.getData() != null) res = new Uri[]{data.getData()};
            fileCallback.onReceiveValue(res);
            fileCallback = null;
        }
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(requestCode, permissions, results);
        if (requestCode != MEDIA_PERM_REQ || pendingMedia == null) return;
        boolean all = results.length > 0;
        for (int r : results) if (r != PackageManager.PERMISSION_GRANTED) all = false;
        if (all) pendingMedia.grant(pendingMedia.getResources()); else pendingMedia.deny();
        pendingMedia = null;
    }

    @Override
    public void onBackPressed() {
        handleBack();
    }

    /** «Назад»: сначала внутри кабинета (закрыть окно, прошлый шаг, прошлый экран); с главного — свернуть приложение. */
    private void handleBack() {
        web.evaluateJavascript(
                "(function(){try{return (window.appBack && window.appBack()) ? 'yes' : 'no'}catch(e){return 'no'}})()",
                value -> {
                    if (value != null && value.contains("yes")) return;
                    moveTaskToBack(true);
                });
    }

    @Override
    protected void onSaveInstanceState(Bundle outState) {
        super.onSaveInstanceState(outState);
        web.saveState(outState);
    }

    @Override
    protected void onResume() {
        super.onResume();
        web.onResume();
        // вернулись из Telegram после входа — страница сама ждёт подтверждения
    }

    @Override
    protected void onPause() {
        web.onPause();
        super.onPause();
    }
}
