import Cocoa

let app = NSApplication.shared
let server = Process()
let root = Bundle.main.resourceURL!
server.executableURL = root.appendingPathComponent("runtime/bin/python3.13")
server.currentDirectoryURL = root
server.arguments = ["-B", "-s", "-E", "-X", "utf8", "config/studio_app.py", "--desktop"] + CommandLine.arguments.dropFirst()
let menu = NSMenu()
let submenu = NSMenu()
let title = menu.addItem(withTitle: "Studio", action: nil, keyEquivalent: "")
title.submenu = submenu
submenu.addItem(withTitle: "打开工作台", action: #selector(Controller.openStudio), keyEquivalent: "o")
submenu.addItem(withTitle: "退出 Studio", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
app.mainMenu = menu
class Controller: NSObject, NSApplicationDelegate {
    @objc func openStudio() {
        NSWorkspace.shared.open(URL(string: "http://127.0.0.1:19491/")!)
    }
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows: Bool) -> Bool {
        openStudio()
        return false
    }
    func applicationWillTerminate(_ notification: Notification) {
        if server.isRunning { server.terminate() }
    }
}
let controller = Controller()
app.delegate = controller
submenu.items.first?.target = controller
server.terminationHandler = { task in
    DispatchQueue.main.async {
        if task.terminationStatus != 0 && task.terminationReason == .exit {
            let alert = NSAlert()
            alert.messageText = "工作台启动失败，请检查本机端口 19491 和应用文件。"
            alert.runModal()
        }
        app.terminate(nil)
    }
}
try server.run()
app.run()
