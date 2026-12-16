import UIKit
import WebKit

/// R-Kassa для iPhone: раздел ERP кабинета (?app=erp) внутри приложения — так же, как Android R-Kassa (android-erp/).
/// - вход через бот сотрудников (ссылка t.me открывается в Telegram) или по логину и паролю;
/// - «назад» — свайп от левого края экрана (window.appBack на странице);
/// - цвет фона и полосы статуса — под тему страницы (window.RadiApp.setBars, день / ночь);
/// - как на Android (FLAG_SECURE): на скриншоте — пустой экран, при записи экрана — шторка.
final class WebViewController: UIViewController, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler {
    static let server = URL(string: "https://staff-bot-production-7a47ab13.up.railway.app/")!
    private var webView: WKWebView!
    private let shield = UIView()
    private var bg = UIColor.white
    private var lightBars = true

    override var preferredStatusBarStyle: UIStatusBarStyle { lightBars ? .darkContent : .lightContent }

    private var startURL: URL {
        var comps = URLComponents(url: Self.server, resolvingAgainstBaseURL: false)!
        comps.queryItems = [URLQueryItem(name: "app", value: "erp")]
        return comps.url!
    }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = bg

        let content = WKUserContentController()
        // мост для страницы (как RadiApp на Android): openExternal(url), version(), setBars(color, light)
        let bridge = """
        window.RadiApp = {
          openExternal: function (u) { window.webkit.messageHandlers.radi.postMessage(String(u)); },
          version: function () { return 'ios'; },
          setBars: function (c, l) { window.webkit.messageHandlers.bars.postMessage(String(c) + '|' + (l ? '1' : '0')); }
        };
        """
        content.addUserScript(WKUserScript(source: bridge, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        content.add(self, name: "radi")
        content.add(self, name: "bars")

        let cfg = WKWebViewConfiguration()
        cfg.userContentController = content
        cfg.allowsInlineMediaPlayback = true
        cfg.dataDetectorTypes = []
        cfg.applicationNameForUserAgent = "RKassaApp/ios"

        webView = WKWebView(frame: .zero, configuration: cfg)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.isOpaque = false
        webView.backgroundColor = bg
        webView.scrollView.backgroundColor = bg
        webView.allowsLinkPreview = false
        webView.scrollView.contentInsetAdjustmentBehavior = .always

        let host = secureContainer()
        view.addSubview(host)
        host.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            host.topAnchor.constraint(equalTo: view.topAnchor),
            host.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            host.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            host.trailingAnchor.constraint(equalTo: view.trailingAnchor),
        ])
        host.addSubview(webView)
        webView.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            webView.topAnchor.constraint(equalTo: host.topAnchor),
            webView.bottomAnchor.constraint(equalTo: host.bottomAnchor),
            webView.leadingAnchor.constraint(equalTo: host.leadingAnchor),
            webView.trailingAnchor.constraint(equalTo: host.trailingAnchor),
        ])

        // «Назад» — свайп от левого края
        let edge = UIScreenEdgePanGestureRecognizer(target: self, action: #selector(edgeBack(_:)))
        edge.edges = .left
        view.addGestureRecognizer(edge)

        // Шторка при записи экрана / трансляции
        shield.backgroundColor = .white
        shield.isHidden = true
        view.addSubview(shield)
        shield.frame = view.bounds
        shield.autoresizingMask = [.flexibleWidth, .flexibleHeight]
        let label = UILabel()
        label.text = "🔒 R-Kassa"
        label.textColor = .black
        label.font = .boldSystemFont(ofSize: 22)
        label.translatesAutoresizingMaskIntoConstraints = false
        shield.addSubview(label)
        label.centerXAnchor.constraint(equalTo: shield.centerXAnchor).isActive = true
        label.centerYAnchor.constraint(equalTo: shield.centerYAnchor).isActive = true
        NotificationCenter.default.addObserver(self, selector: #selector(captureChanged),
                                               name: UIScreen.capturedDidChangeNotification, object: nil)
        captureChanged()

        webView.load(URLRequest(url: startURL))
    }

    /// Контейнер, содержимое которого iOS не показывает на скриншотах (слой «защищённого» поля ввода).
    /// Если на этой версии iOS приём не сработал — обычный контейнер (приложение всё равно работает).
    private func secureContainer() -> UIView {
        let field = UITextField()
        field.isSecureTextEntry = true
        if let secure = field.subviews.first {
            secure.subviews.forEach { $0.removeFromSuperview() }
            secure.isUserInteractionEnabled = true
            return secure
        }
        return UIView()
    }

    @objc private func captureChanged() {
        shield.isHidden = !UIScreen.main.isCaptured
        if !shield.isHidden { view.bringSubviewToFront(shield) }
    }

    @objc private func edgeBack(_ g: UIScreenEdgePanGestureRecognizer) {
        guard g.state == .ended else { return }
        webView.evaluateJavaScript("(function(){try{return (window.appBack && window.appBack()) ? 'yes' : 'no'}catch(e){return 'no'}})()")
    }

    // MARK: мост и навигация

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let s = message.body as? String else { return }
        if message.name == "radi", let url = URL(string: s) {
            openExternal(url)
        } else if message.name == "bars" {
            let parts = s.split(separator: "|").map(String.init)
            applyBars(parts.first ?? "#ffffff", light: parts.count > 1 && parts[1] == "1")
        }
    }

    /// Тема страницы: фон за страницей и цвет значков в полосе статуса (тёмные на светлом, светлые на тёмном).
    private func applyBars(_ hex: String, light: Bool) {
        var h = hex.trimmingCharacters(in: .whitespaces)
        if h.hasPrefix("#") { h.removeFirst() }
        var v: UInt64 = 0
        guard h.count == 6, Scanner(string: h).scanHexInt64(&v) else { return }
        bg = UIColor(red: CGFloat((v >> 16) & 0xff) / 255, green: CGFloat((v >> 8) & 0xff) / 255,
                     blue: CGFloat(v & 0xff) / 255, alpha: 1)
        lightBars = light
        view.backgroundColor = bg
        webView.backgroundColor = bg
        webView.scrollView.backgroundColor = bg
        view.window?.backgroundColor = bg
        setNeedsStatusBarAppearanceUpdate()
    }

    private func openExternal(_ url: URL) {
        UIApplication.shared.open(url, options: [:], completionHandler: nil)
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = navigationAction.request.url else { return decisionHandler(.allow) }
        if url.host == Self.server.host || url.scheme == "about" || url.scheme == "data" || url.scheme == "blob" {
            return decisionHandler(.allow)
        }
        if navigationAction.targetFrame?.isMainFrame == false { return decisionHandler(.allow) }  // рамки страницы (печать чека)
        openExternal(url)  // Telegram, телефоны, другие сайты — во внешнем приложении
        decisionHandler(.cancel)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        showOffline()
    }

    private func showOffline() {
        let html = """
        <html><head><meta name='viewport' content='width=device-width,initial-scale=1'></head>
        <body style='background:#f5f5f7;color:#111;font-family:-apple-system;text-align:center;padding-top:40%'>
        <div style='font-size:40px'>📡</div><h2>Internet yo'q / Нет интернета</h2>
        <button style='margin-top:20px;padding:14px 28px;border:0;border-radius:14px;background:#7c3aed;color:#fff;font-size:16px'
          onclick="location.href='\(startURL.absoluteString)'">Qayta urinish / Повторить</button></body></html>
        """
        webView.loadHTMLString(html, baseURL: Self.server)
    }

    // MARK: камера и микрофон (фото товара, QR обмена, видео-подтверждение прихода в RADI Team) — только своему серверу

    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin,
                 initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType,
                 decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        decisionHandler(origin.host == Self.server.host ? .grant : .deny)
    }

    // MARK: window.alert / window.confirm на странице (без этого confirm в WKWebView всегда «нет»)

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let a = UIAlertController(title: nil, message: message, preferredStyle: .alert)
        a.addAction(UIAlertAction(title: "OK", style: .default) { _ in completionHandler() })
        present(a, animated: true)
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let a = UIAlertController(title: nil, message: message, preferredStyle: .alert)
        a.addAction(UIAlertAction(title: "Отмена", style: .cancel) { _ in completionHandler(false) })
        a.addAction(UIAlertAction(title: "OK", style: .default) { _ in completionHandler(true) })
        present(a, animated: true)
    }
}
