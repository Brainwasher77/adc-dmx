// ADC-DMX: ventana nativa. Arranca luces.py por dentro y lo cierra al salir.
import Cocoa
import CoreMIDI
import WebKit

final class App: NSObject, NSApplicationDelegate, WKUIDelegate, WKNavigationDelegate {
    var ventana: NSWindow!
    var web: WKWebView!
    var proceso: Process?
    var cerrando = false
    var fallos = 0
    var puerto = 0
    var despierto: NSObjectProtocol?
    var cliente = MIDIClientRef()
    var entrada = MIDIPortRef()
    var conectadas = Set<MIDIEndpointRef>()
    let carpeta = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        .appendingPathComponent("ADC-DMX")
    var incluido: String { Bundle.main.path(forResource: "luces", ofType: "py")! }
    var bajado: String { carpeta.appendingPathComponent("luces.py").path }

    func applicationDidFinishLaunching(_ n: Notification) {
        menu()
        despierto = ProcessInfo.processInfo.beginActivity(options: .userInitiatedAllowingIdleSystemSleep, reason: "Control de luces")
        web = WKWebView(frame: .zero, configuration: WKWebViewConfiguration())
        web.uiDelegate = self
        web.navigationDelegate = self
        ventana = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 820),
                           styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        ventana.title = "ADC-DMX"
        ventana.appearance = NSAppearance(named: .darkAqua)
        ventana.backgroundColor = NSColor(red: 0.098, green: 0.098, blue: 0.098, alpha: 1)
        ventana.minSize = NSSize(width: 760, height: 560)
        ventana.isReleasedWhenClosed = false
        ventana.contentView = web
        ventana.center()
        ventana.setFrameAutosaveName("principal")
        ventana.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        midi()
        arrancar()
    }

    // MARK: motor
    func version(_ ruta: String) -> (texto: String, n: [Int])? {
        guard let t = try? String(contentsOfFile: ruta, encoding: .utf8),
              let r = t.range(of: "\nVERSION = \"[0-9.]+\"", options: .regularExpression) else { return nil }
        let v = t[r].split(separator: "\"")[1]
        return (String(v), v.split(separator: ".").compactMap { Int($0) })
    }

    func elegir() -> String {
        if let b = version(bajado), let i = version(incluido), i.n.lexicographicallyPrecedes(b.n) { return bajado }
        return incluido
    }

    func python() -> String? {
        var c = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", NSHomeDirectory() + "/.homebrew/bin/python3"]
        if correr("/usr/bin/xcode-select", ["-p"]) != nil { c.append("/usr/bin/python3") }
        let prueba = ["-c", "import sys,http.server; sys.exit(sys.version_info<(3,8))"]
        for p in c where FileManager.default.isExecutableFile(atPath: p) && correr(p, prueba) != nil { return p }
        if let p = correr("/bin/zsh", ["-lc", "command -v python3"])?.trimmingCharacters(in: .whitespacesAndNewlines),
           p.hasPrefix("/"), p != "/usr/bin/python3", correr(p, prueba) != nil { return p }
        return nil
    }

    func correr(_ exe: String, _ args: [String]) -> String? {
        let p = Process(), s = Pipe()
        p.executableURL = URL(fileURLWithPath: exe)
        p.arguments = args
        p.standardOutput = s
        p.standardError = FileHandle.nullDevice
        guard (try? p.run()) != nil else { return nil }
        let d = s.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        return p.terminationStatus == 0 ? String(data: d, encoding: .utf8) : nil
    }

    func arrancar() {
        guard let py = python() else {
            return fatal("Falta Python 3", "Abre la Terminal, escribe  xcode-select --install  y acepta. Cuando termine, abre ADC-DMX otra vez.")
        }
        let guion = elegir()
        let p = Process(), salida = Pipe()
        p.executableURL = URL(fileURLWithPath: py)
        p.arguments = [guion]
        var env = ProcessInfo.processInfo.environment
        env["LUCES_PUERTO"] = String(puerto)
        env["LUCES_SIN_NAVEGADOR"] = "1"
        env["LUCES_MICRO"] = "1"
        env["LUCES_APP_DIR"] = carpeta.path
        env["LUCES_PADRE"] = String(ProcessInfo.processInfo.processIdentifier)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        p.environment = env
        p.standardOutput = salida
        salida.fileHandleForReading.readabilityHandler = { [weak self] h in
            let d = h.availableData
            if d.isEmpty { h.readabilityHandler = nil; return }
            for l in String(decoding: d, as: UTF8.self).split(separator: "\n") where l.hasPrefix("PUERTO ") {
                if let n = Int(l.dropFirst(7)) { DispatchQueue.main.async { self?.listo(n) } }
            }
        }
        p.terminationHandler = { [weak self] _ in DispatchQueue.main.async { self?.murio() } }
        do { try p.run(); proceso = p } catch { fatal("No pude abrir el motor", error.localizedDescription) }
    }

    func listo(_ n: Int) {
        // Tras actualizarse el motor reaparece en el mismo puerto: la página se recarga
        puerto = n
        web.load(URLRequest(url: URL(string: "http://127.0.0.1:\(n)/")!))
        DispatchQueue.main.asyncAfter(deadline: .now() + 20) { [weak self] in
            if self?.proceso?.isRunning == true { self?.fallos = 0 }
        }
    }

    func murio() {
        if cerrando { return }
        fallos += 1
        if fallos > 2 { return fatal("El motor de ADC-DMX se cerró", "Vuelve a abrir la app. Las luces siguen controladas desde el wing.") }
        // Si falló una versión bajada, vuelve a la que vino con la app
        if elegir() == bajado, let v = version(bajado) {
            try? v.texto.write(to: carpeta.appendingPathComponent("fallida.txt"), atomically: true, encoding: .utf8)
            try? FileManager.default.removeItem(atPath: bajado)
        }
        puerto = 0
        arrancar()
    }

    func fatal(_ t: String, _ d: String) {
        let a = NSAlert()
        a.messageText = t
        a.informativeText = d
        a.runModal()
        cerrando = true
        NSApp.terminate(nil)
    }

    // MARK: MIDI. Escucha todos los controladores y se lo pasa a la interfaz.
    func midi() {
        MIDIClientCreateWithBlock("ADC-DMX" as CFString, &cliente) { [weak self] n in
            if n.pointee.messageID == .msgSetupChanged { DispatchQueue.main.async { self?.fuentes() } }
        }
        MIDIInputPortCreateWithBlock(cliente, "Entrada" as CFString, &entrada) { [weak self] lista, _ in
            var js = ""
            for p in lista.unsafeSequence() {
                let n = min(Int(p.pointee.length), 256)
                let b = withUnsafeBytes(of: p.pointee.data) { Array($0.prefix(n)) }
                var i = 0
                while i < b.count {
                    let s = b[i]
                    if s >= 0x80 && s < 0xC0 && i + 2 < b.count {
                        js += "window.midi&&midi(\(s),\(b[i + 1] & 127),\(b[i + 2] & 127));"
                        i += 3
                    } else { i += 1 }
                }
            }
            if !js.isEmpty { DispatchQueue.main.async { self?.web.evaluateJavaScript(js, completionHandler: nil) } }
        }
    }

    func fuentes() {
        var nombres: [String] = []
        var vivas = Set<MIDIEndpointRef>()
        for i in 0..<MIDIGetNumberOfSources() {
            let f = MIDIGetSource(i)
            vivas.insert(f)
            if !conectadas.contains(f) { MIDIPortConnectSource(entrada, f, nil) }
            var t: Unmanaged<CFString>?
            if MIDIObjectGetStringProperty(f, kMIDIPropertyDisplayName, &t) == noErr, let t = t { nombres.append(t.takeRetainedValue() as String) }
        }
        conectadas = vivas
        if let d = try? JSONSerialization.data(withJSONObject: nombres), let j = String(data: d, encoding: .utf8) {
            web.evaluateJavaScript("window.midiListo&&midiListo(\(j))", completionHandler: nil)
        }
    }

    func webView(_ w: WKWebView, didFinish n: WKNavigation!) { fuentes() }

    // MARK: ventana
    func applicationShouldTerminateAfterLastWindowClosed(_ s: NSApplication) -> Bool { true }
    func applicationSupportsSecureRestorableState(_ app: NSApplication) -> Bool { true }
    func applicationWillTerminate(_ n: Notification) {
        cerrando = true
        guard let p = proceso, p.isRunning else { return }
        p.terminate()
        let fin = Date().addingTimeInterval(2)
        while p.isRunning && Date() < fin { usleep(50_000) }
    }

    func webView(_ w: WKWebView, runJavaScriptConfirmPanelWithMessage m: String, initiatedByFrame f: WKFrameInfo, completionHandler h: @escaping (Bool) -> Void) {
        let a = NSAlert()
        a.messageText = "ADC-DMX"
        a.informativeText = m
        a.addButton(withTitle: "Sí")
        a.addButton(withTitle: "Cancelar")
        a.beginSheetModal(for: ventana) { h($0 == .alertFirstButtonReturn) }
    }

    func webView(_ w: WKWebView, decidePolicyFor a: WKNavigationAction, decisionHandler h: @escaping (WKNavigationActionPolicy) -> Void) {
        h(a.request.url?.host == "127.0.0.1" ? .allow : .cancel)
    }

    // El micrófono solo se usa para seguir el tempo de la música. macOS pide permiso la primera vez.
    @available(macOS 12.0, *)
    func webView(_ w: WKWebView, requestMediaCapturePermissionFor o: WKSecurityOrigin, initiatedByFrame f: WKFrameInfo, type t: WKMediaCaptureType, decisionHandler h: @escaping (WKPermissionDecision) -> Void) {
        h(o.host == "127.0.0.1" && t == .microphone ? .grant : .deny)
    }

    func webViewWebContentProcessDidTerminate(_ w: WKWebView) { w.reload() }

    func menu() {
        let barra = NSMenu()
        func sub(_ t: String, _ items: [NSMenuItem]) {
            let i = NSMenuItem(), m = NSMenu(title: t)
            items.forEach(m.addItem)
            i.submenu = m
            barra.addItem(i)
        }
        sub("ADC-DMX", [
            NSMenuItem(title: "Acerca de ADC-DMX", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: ""),
            .separator(),
            NSMenuItem(title: "Ocultar ADC-DMX", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h"),
            NSMenuItem(title: "Salir de ADC-DMX", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")])
        sub("Edición", [
            NSMenuItem(title: "Cortar", action: #selector(NSText.cut(_:)), keyEquivalent: "x"),
            NSMenuItem(title: "Copiar", action: #selector(NSText.copy(_:)), keyEquivalent: "c"),
            NSMenuItem(title: "Pegar", action: #selector(NSText.paste(_:)), keyEquivalent: "v"),
            NSMenuItem(title: "Seleccionar todo", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")])
        let pc = NSMenuItem(title: "Pantalla completa", action: #selector(NSWindow.toggleFullScreen(_:)), keyEquivalent: "f")
        pc.keyEquivalentModifierMask = [.command, .control]
        sub("Ventana", [NSMenuItem(title: "Minimizar", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m"), pc])
        NSApp.mainMenu = barra
    }
}

let app = NSApplication.shared
let delegado = App()
app.delegate = delegado
app.setActivationPolicy(.regular)
app.run()
