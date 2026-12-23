// logicctl — privileged helper for logic-mcp.
// Speaks newline-delimited JSON over stdio. One request per line, one response per line.
// Owns the three capabilities the Python server cannot have directly:
//   * Accessibility (AXUIElement) reads/writes against Logic's UI
//   * Synthetic keyboard events (CGEvent)
//   * A persistent CoreMIDI connection for the Mackie Control surface
import Foundation
import ApplicationServices
import CoreMIDI
import CoreGraphics
import AppKit

// MARK: - JSON helpers

func jsonLine(_ obj: [String: Any]) -> String {
    guard let d = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
          let s = String(data: d, encoding: .utf8) else { return "{\"ok\":false,\"error\":\"encode\"}" }
    return s
}
func fail(_ msg: String) -> [String: Any] { ["ok": false, "error": msg] }
func good(_ payload: [String: Any] = [:]) -> [String: Any] {
    var o: [String: Any] = ["ok": true]; for (k, v) in payload { o[k] = v }; return o
}

// MARK: - Accessibility

let kAXTrusted = "AXTrustedCheckOptionPrompt"

func axTrusted(prompt: Bool) -> Bool {
    let opts = [kAXTrusted: prompt] as CFDictionary
    return AXIsProcessTrustedWithOptions(opts)
}

func pidForBundle(_ bundleID: String) -> pid_t? {
    let apps = NSRunningApplication.runningApplications(withBundleIdentifier: bundleID)
    return apps.first?.processIdentifier
}
func pidForName(_ name: String) -> pid_t? {
    for a in NSWorkspace.shared.runningApplications where a.localizedName == name {
        return a.processIdentifier
    }
    return nil
}

func attr(_ el: AXUIElement, _ name: String) -> CFTypeRef? {
    var v: CFTypeRef?
    return AXUIElementCopyAttributeValue(el, name as CFString, &v) == .success ? v : nil
}
func attrString(_ el: AXUIElement, _ name: String) -> String? {
    guard let v = attr(el, name) else { return nil }
    if CFGetTypeID(v) == CFStringGetTypeID() { return (v as! CFString) as String }
    if let n = v as? NSNumber { return n.stringValue }
    return nil
}
func children(_ el: AXUIElement) -> [AXUIElement] {
    guard let v = attr(el, kAXChildrenAttribute as String) else { return [] }
    return (v as? [AXUIElement]) ?? []
}

/// Human-readable label for an element, trying the attributes Logic actually populates.
func label(_ el: AXUIElement) -> String {
    for a in [kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute,
              kAXHelpAttribute, kAXPlaceholderValueAttribute] as [String] {
        if let s = attrString(el, a), !s.isEmpty { return s }
    }
    return ""
}
func role(_ el: AXUIElement) -> String { attrString(el, kAXRoleAttribute as String) ?? "?" }

/// Serialize a subtree. `maxDepth` guards against Logic's very deep mixer hierarchies.
func dump(_ el: AXUIElement, depth: Int, maxDepth: Int, path: String) -> [String: Any] {
    var node: [String: Any] = ["role": role(el), "label": label(el), "path": path]
    if let sub = attrString(el, kAXSubroleAttribute as String) { node["subrole"] = sub }
    if let v = attrString(el, kAXValueAttribute as String) { node["value"] = v }
    var settable = DarwinBoolean(false)
    if AXUIElementIsAttributeSettable(el, kAXValueAttribute as CFString, &settable) == .success,
       settable.boolValue { node["settable"] = true }
    if depth < maxDepth {
        let kids = children(el)
        if !kids.isEmpty {
            var arr: [[String: Any]] = []
            for (i, c) in kids.enumerated() {
                arr.append(dump(c, depth: depth + 1, maxDepth: maxDepth, path: "\(path)/\(i)"))
            }
            node["children"] = arr
        }
    } else if !children(el).isEmpty {
        node["truncated"] = children(el).count
    }
    return node
}

/// Resolve an index path like "0/3/2" from a root element.
func resolve(_ root: AXUIElement, path: String) -> AXUIElement? {
    var cur = root
    for comp in path.split(separator: "/") where !comp.isEmpty {
        guard let i = Int(comp) else { return nil }
        let kids = children(cur)
        guard i >= 0 && i < kids.count else { return nil }
        cur = kids[i]
    }
    return cur
}

/// Depth-first search for elements whose label/role match. Returns index paths.
func search(_ el: AXUIElement, needle: String, roleFilter: String?, depth: Int, maxDepth: Int,
            path: String, out: inout [[String: Any]], limit: Int) {
    if out.count >= limit { return }
    let r = role(el), l = label(el)
    let roleOK = roleFilter == nil || roleFilter!.isEmpty || r == roleFilter!
    let textOK = needle.isEmpty || l.localizedCaseInsensitiveContains(needle)
    if roleOK && textOK && !(l.isEmpty && needle.isEmpty == false) {
        out.append(["role": r, "label": l, "path": path,
                    "value": attrString(el, kAXValueAttribute as String) ?? ""])
    }
    if depth >= maxDepth { return }
    for (i, c) in children(el).enumerated() {
        search(c, needle: needle, roleFilter: roleFilter, depth: depth + 1, maxDepth: maxDepth,
               path: "\(path)/\(i)", out: &out, limit: limit)
    }
}

/// Walk the menu bar into a list of full "Menu > Item > Subitem" paths.
func menuPaths(_ el: AXUIElement, prefix: [String], out: inout [String], depth: Int) {
    if depth > 6 { return }
    for c in children(el) {
        let r = role(c)
        if r == kAXMenuItemRole as String || r == kAXMenuBarItemRole as String {
            let t = attrString(c, kAXTitleAttribute as String) ?? ""
            if t.isEmpty { continue }
            let p = prefix + [t]
            let subs = children(c).filter { role($0) == kAXMenuRole as String }
            if subs.isEmpty {
                out.append(p.joined(separator: " > "))
            } else {
                for s in subs { menuPaths(s, prefix: p, out: &out, depth: depth + 1) }
            }
        } else if r == kAXMenuRole as String {
            menuPaths(c, prefix: prefix, out: &out, depth: depth + 1)
        }
    }
}

/// Find a menu item by its "File > Bounce > Project or Section..." path and press it.
func menuClick(_ appEl: AXUIElement, path: [String]) -> [String: Any] {
    guard let bar = attr(appEl, kAXMenuBarAttribute as String) else { return fail("no menu bar") }
    var cur = bar as! AXUIElement
    for (idx, want) in path.enumerated() {
        var found: AXUIElement?
        for c in children(cur) {
            let r = role(c)
            if r == kAXMenuItemRole as String || r == kAXMenuBarItemRole as String {
                if (attrString(c, kAXTitleAttribute as String) ?? "") == want { found = c; break }
            } else if r == kAXMenuRole as String {
                for gc in children(c)
                where (attrString(gc, kAXTitleAttribute as String) ?? "") == want { found = gc; break }
                if found != nil { break }
            }
        }
        guard let f = found else { return fail("menu item not found: \(want) (step \(idx + 1))") }
        if idx == path.count - 1 {
            let err = AXUIElementPerformAction(f, kAXPressAction as CFString)
            return err == .success ? good(["clicked": path.joined(separator: " > ")])
                                   : fail("press failed: \(err.rawValue)")
        }
        guard let sub = children(f).first(where: { role($0) == kAXMenuRole as String })
        else { return fail("no submenu under: \(want)") }
        cur = sub
    }
    return fail("empty path")
}

// MARK: - Keyboard

func postKey(pid: pid_t?, keyCode: CGKeyCode, flags: CGEventFlags, keyDown: Bool) {
    guard let src = CGEventSource(stateID: .hidSystemState),
          let ev = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: keyDown)
    else { return }
    ev.flags = flags
    if let p = pid { ev.postToPid(p) } else { ev.post(tap: .cghidEventTap) }
}

func flagsFrom(_ mods: [String]) -> CGEventFlags {
    var f: CGEventFlags = []
    for m in mods {
        switch m.lowercased() {
        case "cmd", "command": f.insert(.maskCommand)
        case "shift":          f.insert(.maskShift)
        case "opt", "option", "alt": f.insert(.maskAlternate)
        case "ctrl", "control": f.insert(.maskControl)
        case "fn":             f.insert(.maskSecondaryFn)
        default: break
        }
    }
    return f
}

/// Type a literal string as unicode keyboard events (bypasses layout issues).
func typeText(pid: pid_t?, _ text: String) {
    guard let src = CGEventSource(stateID: .hidSystemState) else { return }
    for ch in text.unicodeScalars {
        var u = UniChar(ch.value)
        guard ch.value <= 0xFFFF else { continue }
        for down in [true, false] {
            if let ev = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: down) {
                ev.keyboardSetUnicodeString(stringLength: 1, unicodeString: &u)
                if let p = pid { ev.postToPid(p) } else { ev.post(tap: .cghidEventTap) }
            }
        }
        usleep(1200)
    }
}

// MARK: - MIDI (Mackie Control transport + state readback)

final class MidiBus {
    var client = MIDIClientRef()
    var outPort = MIDIPortRef()
    var inPort = MIDIPortRef()
    var dest = MIDIEndpointRef()
    var connectedSource = MIDIEndpointRef()
    // Our own virtual endpoints. Using these instead of a shared IAC bus removes
    // the loopback problem: on a loopback, our outgoing button press returns to
    // us byte-identical to Logic's LED confirmation, so the two are impossible to
    // tell apart. With a dedicated source and destination, everything arriving on
    // our input is unambiguously from Logic.
    var virtualSrc = MIDIEndpointRef()
    var virtualDest = MIDIEndpointRef()
    var log: [[String: Any]] = []
    let lock = NSLock()
    var opened = false

    func endpointName(_ e: MIDIEndpointRef) -> String {
        var cf: Unmanaged<CFString>?
        if MIDIObjectGetStringProperty(e, kMIDIPropertyDisplayName, &cf) == noErr,
           let s = cf?.takeRetainedValue() { return s as String }
        return ""
    }

    func list() -> [String: Any] {
        var srcs: [String] = [], dsts: [String] = []
        for i in 0..<MIDIGetNumberOfSources() { srcs.append(endpointName(MIDIGetSource(i))) }
        for i in 0..<MIDIGetNumberOfDestinations() { dsts.append(endpointName(MIDIGetDestination(i))) }
        return ["sources": srcs, "destinations": dsts]
    }

    func open(destName: String, srcName: String) -> [String: Any] {
        if !opened {
            var st = MIDIClientCreateWithBlock("logicctl" as CFString, &client, nil)
            if st != noErr { return fail("MIDIClientCreate \(st)") }
            st = MIDIOutputPortCreate(client, "out" as CFString, &outPort)
            if st != noErr { return fail("MIDIOutputPortCreate \(st)") }
            st = MIDIInputPortCreateWithBlock(client, "in" as CFString, &inPort) { [weak self] pkts, _ in
                guard let self = self else { return }
                for p in pkts.unsafeSequence() {
                    var bytes: [UInt8] = []
                    withUnsafeBytes(of: p.pointee.data) { raw in
                        for i in 0..<Int(p.pointee.length) where i < raw.count { bytes.append(raw[i]) }
                    }
                    self.lock.lock()
                    self.log.append(["bytes": bytes.map { Int($0) }, "ts": Date().timeIntervalSince1970])
                    if self.log.count > 4000 { self.log.removeFirst(self.log.count - 4000) }
                    self.lock.unlock()
                }
            }
            if st != noErr { return fail("MIDIInputPortCreate \(st)") }
            opened = true
        }
        dest = 0; connectedSource = 0
        for i in 0..<MIDIGetNumberOfDestinations() {
            let e = MIDIGetDestination(i)
            if endpointName(e).localizedCaseInsensitiveContains(destName) { dest = e; break }
        }
        for i in 0..<MIDIGetNumberOfSources() {
            let e = MIDIGetSource(i)
            if endpointName(e).localizedCaseInsensitiveContains(srcName) {
                connectedSource = e; MIDIPortConnectSource(inPort, e, nil); break
            }
        }
        if dest == 0 { return fail("no MIDI destination matching '\(destName)'") }
        return good(["destination": endpointName(dest),
                     "source": connectedSource == 0 ? "" : endpointName(connectedSource)])
    }

    /// Publish a source Logic can read from and a destination Logic can send to.
    func createVirtual(inName: String, outName: String) -> [String: Any] {
        if !opened {
            let st = MIDIClientCreateWithBlock("logicctl" as CFString, &client, nil)
            if st != noErr { return fail("MIDIClientCreate \(st)") }
            opened = true
        }
        if virtualSrc == 0 {
            let st = MIDISourceCreate(client, outName as CFString, &virtualSrc)
            if st != noErr { return fail("MIDISourceCreate \(st)") }
        }
        if virtualDest == 0 {
            let st = MIDIDestinationCreateWithBlock(client, inName as CFString, &virtualDest) {
                [weak self] pkts, _ in
                guard let self = self else { return }
                for p in pkts.unsafeSequence() {
                    var bytes: [UInt8] = []
                    withUnsafeBytes(of: p.pointee.data) { raw in
                        for i in 0..<Int(p.pointee.length) where i < raw.count { bytes.append(raw[i]) }
                    }
                    self.lock.lock()
                    self.log.append(["bytes": bytes.map { Int($0) }, "ts": Date().timeIntervalSince1970])
                    if self.log.count > 4000 { self.log.removeFirst(self.log.count - 4000) }
                    self.lock.unlock()
                }
            }
            if st != noErr { return fail("MIDIDestinationCreate \(st)") }
        }
        return good(["source": outName, "destination": inName, "virtual": true])
    }

    func send(_ bytes: [UInt8]) -> [String: Any] {
        if virtualSrc == 0 && dest == 0 { return fail("MIDI not opened") }
        // MIDIPacketList's inline storage is only 256 bytes, which truncates sysex.
        // Allocate a list sized to the payload instead.
        let listSize = max(1024, bytes.count + 128)
        let mem = UnsafeMutableRawPointer.allocate(byteCount: listSize, alignment: 16)
        defer { mem.deallocate() }
        let list = mem.bindMemory(to: MIDIPacketList.self, capacity: 1)
        var cur = MIDIPacketListInit(list)
        cur = bytes.withUnsafeBufferPointer { buf in
            MIDIPacketListAdd(list, listSize, cur, 0, bytes.count, buf.baseAddress!)
        }
        // Prefer our virtual source: Logic reads it directly, so nothing loops back.
        let st = virtualSrc != 0 ? MIDIReceived(virtualSrc, list)
                                 : MIDISend(outPort, dest, list)
        return st == noErr ? good(["sent": bytes.count, "via": virtualSrc != 0 ? "virtual" : "port"])
                           : fail("MIDI send \(st)")
    }

    func drain(clear: Bool) -> [[String: Any]] {
        lock.lock(); defer { lock.unlock() }
        let out = log
        if clear { log.removeAll() }
        return out
    }
}

let midi = MidiBus()

/// Resolve which element paths are relative to: an explicit window index,
/// else the focused window, else the application element.
func rootFor(_ appEl: AXUIElement, _ req: [String: Any]) -> AXUIElement? {
    if let wi = req["window"] as? Int {
        let wins = (attr(appEl, kAXWindowsAttribute as String) as? [AXUIElement]) ?? []
        guard wi >= 0 && wi < wins.count else { return nil }
        return wins[wi]
    }
    if let f = attr(appEl, kAXFocusedWindowAttribute as String) { return (f as! AXUIElement) }
    return appEl
}

// MARK: - Value coercion

/// JSONSerialization hands back NSNumber for both numbers and booleans; AX
/// attributes like AXSelected need a real CFBoolean, so separate them here.
func cfValue(_ v: Any?) -> CFTypeRef? {
    guard let v = v else { return nil }
    if let s = v as? String { return s as CFString }
    if let n = v as? NSNumber {
        if CFGetTypeID(n as CFTypeRef) == CFBooleanGetTypeID() {
            return n.boolValue ? kCFBooleanTrue : kCFBooleanFalse
        }
        return n
    }
    if let b = v as? Bool { return b ? kCFBooleanTrue : kCFBooleanFalse }
    return nil
}

func frame(_ el: AXUIElement) -> (CGPoint, CGSize)? {
    guard let pv = attr(el, kAXPositionAttribute as String),
          let sv = attr(el, kAXSizeAttribute as String) else { return nil }
    var pt = CGPoint.zero, sz = CGSize.zero
    AXValueGetValue(pv as! AXValue, .cgPoint, &pt)
    AXValueGetValue(sv as! AXValue, .cgSize, &sz)
    return (pt, sz)
}

func actionNames(_ el: AXUIElement) -> [String] {
    var names: CFArray?
    guard AXUIElementCopyActionNames(el, &names) == .success,
          let arr = names as? [String] else { return [] }
    return arr
}

/// Click at a screen point. Some Logic tables only respond to a real click.
func mouseClick(at p: CGPoint, clicks: Int) {
    guard let src = CGEventSource(stateID: .hidSystemState) else { return }
    for i in 1...max(1, clicks) {
        for (type, down) in [(CGEventType.leftMouseDown, true), (CGEventType.leftMouseUp, false)] {
            if let ev = CGEvent(mouseEventSource: src, mouseType: type,
                                mouseCursorPosition: p, mouseButton: .left) {
                ev.setIntegerValueField(.mouseEventClickState, value: Int64(i))
                _ = down
                ev.post(tap: .cghidEventTap)
            }
        }
        usleep(60_000)
    }
}

/// Logic's on-screen window IDs, so a screenshot can capture just Logic
/// rather than the whole display (which would include unrelated apps).
func windowIDs(pid: pid_t) -> [[String: Any]] {
    let opts: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
    guard let list = CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]]
    else { return [] }
    var out: [[String: Any]] = []
    for w in list {
        guard let owner = w[kCGWindowOwnerPID as String] as? pid_t, owner == pid,
              let wid = w[kCGWindowNumber as String] as? Int else { continue }
        let name = (w[kCGWindowName as String] as? String) ?? ""
        var entry: [String: Any] = ["id": wid, "title": name]
        if let b = w[kCGWindowBounds as String] as? [String: Any] {
            entry["width"] = b["Width"] ?? 0
            entry["height"] = b["Height"] ?? 0
        }
        out.append(entry)
    }
    // Biggest window first — that is the main Tracks window in practice.
    out.sort { (($0["width"] as? Double) ?? 0) * (($0["height"] as? Double) ?? 0)
             > (($1["width"] as? Double) ?? 0) * (($1["height"] as? Double) ?? 0) }
    return out
}

// MARK: - Dispatch

func appElement(_ req: [String: Any]) -> (AXUIElement, pid_t)? {
    let bundle = (req["bundle"] as? String) ?? "com.apple.logic10"
    let name = (req["app"] as? String) ?? "Logic Pro X"
    let pid = pidForBundle(bundle) ?? pidForName(name)
    guard let p = pid else { return nil }
    return (AXUIElementCreateApplication(p), p)
}

func handle(_ req: [String: Any]) -> [String: Any] {
    guard let cmd = req["cmd"] as? String else { return fail("missing cmd") }

    switch cmd {
    case "ping":
        return good(["pong": true, "trusted": axTrusted(prompt: false)])

    case "ax.trust":
        let prompt = (req["prompt"] as? Bool) ?? false
        return good(["trusted": axTrusted(prompt: prompt)])

    case "app.info":
        guard let (_, pid) = appElement(req) else { return good(["running": false]) }
        let app = NSRunningApplication(processIdentifier: pid)
        return good(["running": true, "pid": Int(pid),
                     "active": app?.isActive ?? false,
                     "name": app?.localizedName ?? ""])

    case "app.activate":
        guard let (_, pid) = appElement(req) else { return fail("Logic not running") }
        NSRunningApplication(processIdentifier: pid)?.activate(options: [.activateAllWindows])
        usleep(180_000)
        return good()

    case "app.launch":
        let path = (req["path"] as? String) ?? "/Applications/Logic Pro X.app"
        let cfg = NSWorkspace.OpenConfiguration()
        let sem = DispatchSemaphore(value: 0)
        var err: String?
        NSWorkspace.shared.openApplication(at: URL(fileURLWithPath: path), configuration: cfg) { _, e in
            if let e = e { err = e.localizedDescription }
            sem.signal()
        }
        _ = sem.wait(timeout: .now() + 30)
        return err == nil ? good() : fail(err!)

    case "ax.windows":
        guard axTrusted(prompt: false) else { return fail("accessibility not granted") }
        guard let (el, _) = appElement(req) else { return fail("Logic not running") }
        let wins = (attr(el, kAXWindowsAttribute as String) as? [AXUIElement]) ?? []
        var out: [[String: Any]] = []
        for (i, w) in wins.enumerated() {
            out.append(["index": i, "title": attrString(w, kAXTitleAttribute as String) ?? "",
                        "subrole": attrString(w, kAXSubroleAttribute as String) ?? ""])
        }
        let focused = attr(el, kAXFocusedWindowAttribute as String)
        var ftitle = ""
        if let f = focused { ftitle = attrString(f as! AXUIElement, kAXTitleAttribute as String) ?? "" }
        return good(["windows": out, "focused": ftitle])

    case "ax.tree":
        guard axTrusted(prompt: false) else { return fail("accessibility not granted") }
        guard let (el, _) = appElement(req) else { return fail("Logic not running") }
        let maxDepth = (req["depth"] as? Int) ?? 8
        var root = el
        if let wi = req["window"] as? Int {
            let wins = (attr(el, kAXWindowsAttribute as String) as? [AXUIElement]) ?? []
            guard wi >= 0 && wi < wins.count else { return fail("window index out of range") }
            root = wins[wi]
        } else if let f = attr(el, kAXFocusedWindowAttribute as String) {
            root = f as! AXUIElement
        }
        if let p = req["path"] as? String, !p.isEmpty {
            guard let sub = resolve(root, path: p) else { return fail("bad path") }
            root = sub
        }
        return good(["tree": dump(root, depth: 0, maxDepth: maxDepth, path: "")])

    case "ax.find":
        guard axTrusted(prompt: false) else { return fail("accessibility not granted") }
        guard let (el, _) = appElement(req) else { return fail("Logic not running") }
        let needle = (req["text"] as? String) ?? ""
        let rf = req["role"] as? String
        let maxDepth = (req["depth"] as? Int) ?? 14
        let limit = (req["limit"] as? Int) ?? 80
        var root = el
        if let wi = req["window"] as? Int {
            let wins = (attr(el, kAXWindowsAttribute as String) as? [AXUIElement]) ?? []
            guard wi >= 0 && wi < wins.count else { return fail("window index out of range") }
            root = wins[wi]
        } else if let f = attr(el, kAXFocusedWindowAttribute as String) {
            root = f as! AXUIElement
        }
        var out: [[String: Any]] = []
        search(root, needle: needle, roleFilter: rf, depth: 0, maxDepth: maxDepth,
               path: "", out: &out, limit: limit)
        return good(["matches": out])

    case "ax.press", "ax.click":
        guard axTrusted(prompt: false) else { return fail("accessibility not granted") }
        guard let (el, _) = appElement(req) else { return fail("Logic not running") }
        guard let p = req["path"] as? String else { return fail("missing path") }
        var root = el
        if let wi = req["window"] as? Int {
            let wins = (attr(el, kAXWindowsAttribute as String) as? [AXUIElement]) ?? []
            guard wi >= 0 && wi < wins.count else { return fail("window index out of range") }
            root = wins[wi]
        } else if let f = attr(el, kAXFocusedWindowAttribute as String) { root = f as! AXUIElement }
        guard let t = resolve(root, path: p) else { return fail("bad path") }
        let action = (req["action"] as? String) ?? (kAXPressAction as String)
        let err = AXUIElementPerformAction(t, action as CFString)
        return err == .success ? good() : fail("action failed: \(err.rawValue)")

    case "ax.setvalue":
        guard axTrusted(prompt: false) else { return fail("accessibility not granted") }
        guard let (el, _) = appElement(req) else { return fail("Logic not running") }
        guard let p = req["path"] as? String else { return fail("missing path") }
        var root = el
        if let wi = req["window"] as? Int {
            let wins = (attr(el, kAXWindowsAttribute as String) as? [AXUIElement]) ?? []
            guard wi >= 0 && wi < wins.count else { return fail("window index out of range") }
            root = wins[wi]
        } else if let f = attr(el, kAXFocusedWindowAttribute as String) { root = f as! AXUIElement }
        guard let t = resolve(root, path: p) else { return fail("bad path") }
        let v = req["value"]
        var cf: CFTypeRef
        if let s = v as? String { cf = s as CFString }
        else if let n = v as? NSNumber { cf = n }
        else { return fail("unsupported value type") }
        let err = AXUIElementSetAttributeValue(t, kAXValueAttribute as CFString, cf)
        return err == .success ? good() : fail("set failed: \(err.rawValue)")

    case "menu.list":
        guard axTrusted(prompt: false) else { return fail("accessibility not granted") }
        guard let (el, _) = appElement(req) else { return fail("Logic not running") }
        guard let bar = attr(el, kAXMenuBarAttribute as String) else { return fail("no menu bar") }
        var out: [String] = []
        menuPaths(bar as! AXUIElement, prefix: [], out: &out, depth: 0)
        return good(["menus": out, "count": out.count])

    case "menu.click":
        guard axTrusted(prompt: false) else { return fail("accessibility not granted") }
        guard let (el, pid) = appElement(req) else { return fail("Logic not running") }
        guard let path = req["path"] as? [String], !path.isEmpty else { return fail("missing path array") }
        if (req["activate"] as? Bool) ?? true {
            NSRunningApplication(processIdentifier: pid)?.activate(options: [.activateAllWindows])
            usleep(150_000)
        }
        return menuClick(el, path: path)

    case "key.press":
        guard axTrusted(prompt: false) else { return fail("accessibility not granted") }
        guard let kc = req["keycode"] as? Int else { return fail("missing keycode") }
        let mods = (req["mods"] as? [String]) ?? []
        var pid: pid_t? = nil
        if (req["toApp"] as? Bool) ?? true, let (_, p) = appElement(req) {
            if (req["activate"] as? Bool) ?? true {
                NSRunningApplication(processIdentifier: p)?.activate(options: [.activateAllWindows])
                usleep(150_000)
            }
            pid = p
        }
        let f = flagsFrom(mods)
        postKey(pid: pid, keyCode: CGKeyCode(kc), flags: f, keyDown: true)
        usleep(UInt32((req["holdMs"] as? Int) ?? 12) * 1000)
        postKey(pid: pid, keyCode: CGKeyCode(kc), flags: f, keyDown: false)
        return good()

    case "key.type":
        guard axTrusted(prompt: false) else { return fail("accessibility not granted") }
        guard let text = req["text"] as? String else { return fail("missing text") }
        var pid: pid_t? = nil
        if (req["toApp"] as? Bool) ?? true, let (_, p) = appElement(req) {
            if (req["activate"] as? Bool) ?? true {
                NSRunningApplication(processIdentifier: p)?.activate(options: [.activateAllWindows])
                usleep(150_000)
            }
            pid = p
        }
        typeText(pid: pid, text)
        return good()

    case "midi.list":
        return good(midi.list())

    case "midi.virtual":
        return midi.createVirtual(inName: (req["inName"] as? String) ?? "logicctl In",
                                  outName: (req["outName"] as? String) ?? "logicctl Out")

    case "midi.open":
        return midi.open(destName: (req["dest"] as? String) ?? "IAC",
                         srcName: (req["src"] as? String) ?? "IAC")

    case "midi.send":
        guard let arr = req["bytes"] as? [Int] else { return fail("missing bytes") }
        return midi.send(arr.map { UInt8(truncatingIfNeeded: $0) })

    case "midi.read":
        return good(["events": midi.drain(clear: (req["clear"] as? Bool) ?? true)])

    case "ax.setattr":
        guard axTrusted(prompt: false) else { return fail("accessibility not granted") }
        guard let (el, _) = appElement(req) else { return fail("Logic not running") }
        guard let p = req["path"] as? String,
              let attrName = req["attribute"] as? String else { return fail("missing path/attribute") }
        guard let root = rootFor(el, req), let t = resolve(root, path: p) else { return fail("bad path") }
        guard let cf = cfValue(req["value"]) else { return fail("unsupported value type") }
        let err = AXUIElementSetAttributeValue(t, attrName as CFString, cf)
        return err == .success ? good() : fail("set \(attrName) failed: \(err.rawValue)")

    case "ax.info":
        guard axTrusted(prompt: false) else { return fail("accessibility not granted") }
        guard let (el, _) = appElement(req) else { return fail("Logic not running") }
        guard let p = req["path"] as? String else { return fail("missing path") }
        guard let root = rootFor(el, req), let t = resolve(root, path: p) else { return fail("bad path") }
        var o: [String: Any] = ["role": role(t), "label": label(t), "actions": actionNames(t)]
        var names: CFArray?
        if AXUIElementCopyAttributeNames(t, &names) == .success, let a = names as? [String] {
            o["attributes"] = a
        }
        if let (pt, sz) = frame(t) {
            o["x"] = Int(pt.x); o["y"] = Int(pt.y)
            o["w"] = Int(sz.width); o["h"] = Int(sz.height)
            o["center"] = [Int(pt.x + sz.width / 2), Int(pt.y + sz.height / 2)]
        }
        return good(o)

    case "mouse.click":
        guard axTrusted(prompt: false) else { return fail("accessibility not granted") }
        let clicks = (req["clicks"] as? Int) ?? 1
        if let p = req["path"] as? String {
            guard let (el, pid) = appElement(req) else { return fail("Logic not running") }
            if (req["activate"] as? Bool) ?? true {
                NSRunningApplication(processIdentifier: pid)?.activate(options: [.activateAllWindows])
                usleep(150_000)
            }
            guard let root = rootFor(el, req), let t = resolve(root, path: p) else { return fail("bad path") }
            guard let (pt, sz) = frame(t) else { return fail("element has no frame") }
            mouseClick(at: CGPoint(x: pt.x + sz.width / 2, y: pt.y + sz.height / 2), clicks: clicks)
            return good(["clicked": [Int(pt.x + sz.width / 2), Int(pt.y + sz.height / 2)]])
        }
        guard let x = req["x"] as? Double, let y = req["y"] as? Double
        else { return fail("need path, or x and y") }
        mouseClick(at: CGPoint(x: x, y: y), clicks: clicks)
        return good()

    case "ax.params":
        // Walk Logic's generic Controls table directly and return a compact list.
        // Serializing the full tree for a synth with thousands of parameters is
        // far too slow, so extract only (index, name, display, raw) per row.
        guard axTrusted(prompt: false) else { return fail("accessibility not granted") }
        guard let (el, _) = appElement(req) else { return fail("Logic not running") }
        guard let root = rootFor(el, req) else { return fail("bad window") }
        let base = (req["path"] as? String) ?? "/9/0"
        guard let table = resolve(root, path: base) else { return fail("no parameter table at \(base)") }
        let needle = ((req["filter"] as? String) ?? "").lowercased()
        let limit = (req["limit"] as? Int) ?? 100000
        var out: [[String: Any]] = []
        for (i, row) in children(table).enumerated() {
            guard let cell = children(row).first else { continue }
            let parts = children(cell)
            guard let first = parts.first else { continue }
            var name = attrString(first, kAXTitleAttribute as String)
                    ?? attrString(first, kAXValueAttribute as String) ?? ""
            if name.hasSuffix(":") { name.removeLast() }
            if name.isEmpty { continue }
            if !needle.isEmpty && !name.lowercased().contains(needle) { continue }
            // Continuous parameters expose a slider; on/off parameters expose a
            // checkbox instead, at a different child index. Writing a slider path
            // to a checkbox row silently does nothing, so report the real control.
            var display: String? = nil
            var raw: String? = nil
            var kind = "slider"
            var ctlPath = "\(base)/\(i)/0/2"
            var lo: String? = nil
            var hi: String? = nil
            for (j, p) in parts.enumerated() where j > 0 {
                let r = role(p)
                if r == kAXCheckBoxRole as String {
                    kind = "toggle"
                    ctlPath = "\(base)/\(i)/0/\(j)"
                    raw = attrString(p, kAXValueAttribute as String)
                    display = raw
                    break
                }
                if r == kAXSliderRole as String, raw == nil {
                    raw = attrString(p, kAXValueAttribute as String)
                    ctlPath = "\(base)/\(i)/0/\(j)"
                    // Ranges are NOT uniform: most parameters run 0-10000 but
                    // some (octave, for one) run 0-100. Assuming a single scale
                    // silently clamps writes to the maximum, so report the real
                    // bounds and let the caller normalise against them.
                    lo = attrString(p, kAXMinValueAttribute as String)
                    hi = attrString(p, kAXMaxValueAttribute as String)
                } else if display == nil {
                    display = attrString(p, kAXValueAttribute as String)
                }
            }
            out.append(["index": i, "name": name, "kind": kind,
                        "display": display ?? "", "raw": raw ?? "",
                        "min": lo ?? "", "max": hi ?? "",
                        "path": ctlPath])
            if out.count >= limit { break }
        }
        return good(["parameters": out, "count": out.count])

    case "window.ids":
        guard let (_, pid) = appElement(req) else { return fail("Logic not running") }
        return good(["windows": windowIDs(pid: pid)])

    case "quit":
        exit(0)

    default:
        return fail("unknown cmd: \(cmd)")
    }
}

// MARK: - Main loop

setvbuf(stdout, nil, _IOLBF, 0)
while let line = readLine(strippingNewline: true) {
    let t = line.trimmingCharacters(in: .whitespacesAndNewlines)
    if t.isEmpty { continue }
    guard let d = t.data(using: .utf8),
          let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
        print(jsonLine(fail("bad json"))); continue
    }
    let resp = handle(obj)
    var out = resp
    if let id = obj["id"] { out["id"] = id }
    print(jsonLine(out))
}
