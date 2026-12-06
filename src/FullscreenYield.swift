//
//  FullscreenYield.swift
//  书办（ShuBan）· 别人全屏放映时让路
//
//  面板原来带 fullScreenAuxiliary，会跟进 Keynote / PowerPoint 的全屏空间，盖在幻灯片上。
//  同空间的放映（不新开空间、只把一扇窗铺满整屏）靠这个标志拦不住，还得把已经在屏幕上的窗 orderOut。
//  用户最小化过、或者这次是我们自己藏的，放映没结束之前，激活、Dock、状态栏、提醒都不许再抬上来。
//  放映结束只恢复「让路前还摊在屏幕上」的那些，事先藏好的保持原样。
//

import AppKit

enum ShubanWindows {
    /// 跟每一个普通桌面走，调度台里不散开，但**不**加入别人的全屏空间。
    ///
    /// 别在 makePanel / 提醒 / 录制条上另写一份：用例钉的就是这个常量。
    /// 加回 `.fullScreenAuxiliary` 会让面板重新盖住系统全屏空间里的幻灯片。
    /// 框选录屏区域那一扇是例外，它必须盖住屏幕才能框，不走这个常量。
    static let panelBehavior: NSWindow.CollectionBehavior = [.canJoinAllSpaces, .stationary]
}

/// 放映让路的纯判断。不碰真正的 NSWindow，验收可以不建窗口。
struct FullscreenYield {
    struct ForeignWindow: Equatable {
        var pid: Int32
        var bounds: CGRect   // AppKit 坐标（左下原点）
        var layer: Int
        var owner: String
    }

    struct Input {
        var ourPID: Int32
        var frontPID: Int32
        var frontBundleID: String?
        var options: NSApplication.PresentationOptions
        var windows: [ForeignWindow]
        var screens: [CGRect]
        var visibleFrames: [CGRect]
        /// 上一拍已经在让路。点 Dock 把书办激活时，铺满的窗还在就不能当成放映结束。
        var alreadyYielding: Bool
    }

    struct WindowState: Equatable {
        var id: String
        /// 在屏幕上，而且没有被最小化。
        var shown: Bool
        var miniaturized: Bool
    }

    struct Decision: Equatable {
        var hide: [String] = []
        var restore: [String] = []
        /// 放映前用户就最小化的。中途被激活路径弹起来时，塞回程序坞，别记进「结束时要摊开」。
        var reminiaturize: [String] = []
        var entered = false
        var left = false
        var yielding = false
    }

    enum StatusClick: Equatable {
        case hide
        case raise
        case ignore
    }

    /// 会把窗口重新摆到幻灯片上的入口。每加一个真正会 orderFront 的口，这里要加一项，
    /// 用例会把「放映中全部不许」钉死。接线在 AppDelegate、ReminderCenter、RecHUD。
    enum RevealPath: String, CaseIterable {
        case becomeActive
        case reopen
        case bringToFront
        case statusOcclusion
        case showCalendar
        case openFeature
        case reminder
        case recordingHUD
    }

    /// 连续几拍都「不像放映了」才恢复。放映信号抖一下不该把窗口盖回去。
    /// 生产环境是 2；用例默认 1，想钉防抖时再改。
    var clearNeeded = 1

    private(set) var yielding = false
    private(set) var autoHidden: [String] = []
    private var stayedMini: [String] = []
    /// 放映期间用户明确关掉的。结束时不摊开；中途若又被抬起来，只再藏一次，不记进待恢复。
    private var dismissed: [String] = []
    private var clearStreak = 0

    var mayReveal: Bool { !yielding }

    func allows(_ path: RevealPath) -> Bool {
        switch path {
        case .statusOcclusion:
            // 「被别的窗口挡住」在平时是抬上来的理由。放映时挡住是正常的。
            return statusClick(onScreen: true, unobscured: false) == .raise
        case .becomeActive, .reopen, .bringToFront, .showCalendar, .openFeature, .reminder, .recordingHUD:
            return mayReveal
        }
    }

    /// 状态栏左键 / 「显示·隐藏」。放映中：看得见就允许藏，已经藏了或只是被挡住，都不抬。
    func statusClick(onScreen: Bool, unobscured: Bool) -> StatusClick {
        if yielding {
            return (onScreen && unobscured) ? .hide : .ignore
        }
        return (onScreen && unobscured) ? .hide : .raise
    }

    /// 放映期间用户明着要打开某一扇（⌘2、菜单）。现在不摆上去，结束时再摊开。
    /// 还没在让路时调用是空操作，避免把一次普通打开记成「待恢复」。
    mutating func hold(_ id: String) {
        guard yielding, !id.isEmpty else { return }
        stayedMini.removeAll { $0 == id }
        dismissed.removeAll { $0 == id }
        if !autoHidden.contains(id) { autoHidden.append(id) }
    }

    /// 用户在放映期间把这扇窗关掉（点 ×，或状态栏在它还露着时选择隐藏）。
    mutating func forget(_ id: String) {
        autoHidden.removeAll { $0 == id }
        guard yielding, !id.isEmpty else { return }
        stayedMini.removeAll { $0 == id }
        if !dismissed.contains(id) { dismissed.append(id) }
    }

    /// 用户在放映期间最小化。结束时保持最小化；被激活路径弹起来就再塞回程序坞。
    mutating func noteUserMinimized(_ id: String) {
        autoHidden.removeAll { $0 == id }
        dismissed.removeAll { $0 == id }
        guard yielding, !id.isEmpty else { return }
        if !stayedMini.contains(id) { stayedMini.append(id) }
    }

    mutating func note(yielding now: Bool, windows: [WindowState]) -> Decision {
        if now {
            clearStreak = 0
            return beginOrContinue(windows)
        }
        guard yielding else {
            clearStreak = 0
            return Decision()
        }
        clearStreak += 1
        if clearStreak < clearNeeded {
            var d = tuck(windows)
            d.yielding = true
            return d
        }
        let back = autoHidden
        autoHidden = []
        stayedMini = []
        dismissed = []
        yielding = false
        clearStreak = 0
        return Decision(restore: back, left: true, yielding: false)
    }

    // MARK: 这一拍算不算「别人正在全屏放映」

    /// CGWindow 的 y 从上往下，主屏顶是 0。AppKit 的 y 从下往上，主屏底是 0。
    static func appKitRect(fromCG cg: CGRect, primaryHeight: CGFloat) -> CGRect {
        CGRect(x: cg.origin.x,
               y: primaryHeight - cg.origin.y - cg.height,
               width: cg.width,
               height: cg.height)
    }

    static func foreignWindow(from info: [String: Any], primaryHeight: CGFloat) -> ForeignWindow? {
        func num(_ any: Any?) -> CGFloat? {
            switch any {
            case let n as NSNumber: return CGFloat(truncating: n)
            case let n as Double: return CGFloat(n)
            case let n as CGFloat: return n
            case let n as Int: return CGFloat(n)
            default: return nil
            }
        }
        let pid = Int32(Int(num(info[kCGWindowOwnerPID as String]) ?? 0))
        let layer = Int(num(info[kCGWindowLayer as String]) ?? 0)
        let alpha = Double(num(info[kCGWindowAlpha as String]) ?? 1)
        guard alpha > 0.05 else { return nil }
        let boundsDict: [String: Any]?
        if let d = info[kCGWindowBounds as String] as? [String: Any] {
            boundsDict = d
        } else if let d = info[kCGWindowBounds as String] as? NSDictionary {
            var m: [String: Any] = [:]
            for key in d.allKeys {
                guard let ks = key as? String, let value = d[ks] else { continue }
                m[ks] = value
            }
            boundsDict = m
        } else {
            boundsDict = nil
        }
        guard let b = boundsDict,
              let x = num(b["X"]), let y = num(b["Y"]),
              let w = num(b["Width"]), let h = num(b["Height"]),
              w > 1, h > 1 else { return nil }
        let owner = info[kCGWindowOwnerName as String] as? String ?? ""
        let cg = CGRect(x: x, y: y, width: w, height: h)
        return ForeignWindow(pid: pid,
                             bounds: appKitRect(fromCG: cg, primaryHeight: primaryHeight),
                             layer: layer,
                             owner: owner)
    }

    static func shouldYield(_ i: Input) -> Bool {
        // 锁屏 / 屏保不是放映。这台机器经常锁着跑验收，锁着时若把窗藏起来，
        // 「关掉再开还在不在」这类用例会假红。
        if i.frontBundleID == "com.apple.loginwindow"
            || i.frontBundleID == "com.apple.ScreenSaver.Engine" {
            return false
        }
        // 系统全屏空间，或某个 app 把菜单栏直接藏了。书办自己不会设这些。
        // 书办刚被点活时这两个标志还在，就说明放映空间没退，不能拿激活当结束。
        if i.options.contains(.fullScreen) || i.options.contains(.hideMenuBar) {
            return true
        }
        let frontIsOther = i.frontPID != 0 && i.frontPID != i.ourPID
            && i.frontBundleID != "com.apple.finder"
        // PowerPoint 放映常用「自动藏菜单栏 + 自动藏程序坞」，不一定进系统全屏空间。
        // 单独的自动藏菜单栏是「菜单栏始终自动隐藏」，不算放映。Finder 在前台时也不算。
        let autoBoth = i.options.contains(.autoHideMenuBar) && i.options.contains(.autoHideDock)
        if autoBoth && frontIsOther { return true }

        // 层级高于普通文档窗、又铺满一块屏：同空间放映盖住了菜单栏。
        // 普通最大化是 layer 0，不会从这里进。
        if anyCovers(i.windows.filter { $0.layer >= 3 }, i, strict: false) { return true }

        // 前台那个 app 的窗把整屏（含菜单栏或程序坞那一条）铺满。
        // 菜单栏还在时，最大化窗短一截，铺不满。菜单栏和程序坞都设成始终自动隐藏时，
        // 尺寸上分不出最大化和放映，strict 会拒绝，免得一最大化就把书办藏起来。
        if frontIsOther && anyCovers(i.windows.filter { $0.pid == i.frontPID }, i, strict: true) {
            return true
        }

        // 已经在让路：点了 Dock / ⌘Tab 把书办变成前台，只要那扇铺满的窗还在就继续让。
        // 还没在让路时，不靠「背后随便一扇 layer 0」进，避免误伤。
        if i.alreadyYielding && anyCovers(i.windows, i, strict: false) { return true }
        return false
    }

    // MARK: 状态机

    private mutating func beginOrContinue(_ windows: [WindowState]) -> Decision {
        let entered = !yielding
        yielding = true
        if entered {
            stayedMini = windows.filter(\.miniaturized).map(\.id)
        }
        var d = tuck(windows)
        d.entered = entered
        d.yielding = true
        return d
    }

    /// 把「不该出现在幻灯片上」的窗收进名单。不清除已经记住的 autoHidden。
    private mutating func tuck(_ windows: [WindowState]) -> Decision {
        var hide: [String] = []
        var mini: [String] = []
        for w in windows {
            if dismissed.contains(w.id) {
                if w.shown { hide.append(w.id) }
                continue
            }
            if stayedMini.contains(w.id) {
                if !w.miniaturized { mini.append(w.id) }
                continue
            }
            if w.shown {
                if !autoHidden.contains(w.id) { autoHidden.append(w.id) }
                hide.append(w.id)
            }
        }
        return Decision(hide: hide, reminiaturize: mini, yielding: yielding)
    }

    private static let skipOwners: Set<String> = [
        "Window Server", "Dock", "SystemUIServer", "Control Center",
        "Notification Center", "Wallpaper", "loginwindow", "ScreenSaverEngine",
    ]

    private static func anyCovers(_ windows: [ForeignWindow], _ i: Input, strict: Bool) -> Bool {
        for w in windows {
            if w.pid == 0 || w.pid == i.ourPID { continue }
            if skipOwners.contains(w.owner) { continue }
            if w.layer < 0 || w.layer > 1500 { continue }
            for (idx, screen) in i.screens.enumerated() {
                let vis = idx < i.visibleFrames.count ? i.visibleFrames[idx] : screen
                if coversScreen(window: w.bounds, screen: screen, visible: vis, strict: strict) {
                    return true
                }
            }
        }
        return false
    }

    /// strict：可见区已经让出菜单栏或程序坞时，铺满整屏才算放映；两边都没让出时不认
    /// （最大化在「始终自动隐藏」下也会铺满，分不出来）。
    /// 非 strict：只要差不多盖住整屏就算，给「已经在让路、窗还在」和高层级窗用。
    static func coversScreen(window: CGRect, screen: CGRect, visible: CGRect, strict: Bool) -> Bool {
        guard window.width > 200, window.height > 200 else { return false }
        guard window.contains(screen.insetBy(dx: 4, dy: 4)) else { return false }
        if !strict { return true }
        let reservedH = screen.height - visible.height
        let reservedW = screen.width - visible.width
        return reservedH >= 12 || reservedW >= 12
    }

    // MARK: 验收（WECAL_FULLSCREEN_TEST=1）

    static func runSelfTest() {
        var pass = 0
        var fail = 0
        func check(_ name: String, _ ok: Bool, _ extra: String = "") {
            if ok { pass += 1; say("  ✓ \(name)") }
            else { fail += 1; say("  ✗ \(name) \(extra)") }
        }

        say("== 全屏让路用例 ==")

        let screen = CGRect(x: 0, y: 0, width: 1440, height: 900)
        // 菜单栏在顶上、程序坞在底下：可见区比整屏矮一截。最大化窗停在可见区，放映窗铺满整屏。
        let visible = CGRect(x: 0, y: 70, width: 1440, height: 805)
        let full = CGRect(x: 0, y: 0, width: 1440, height: 900)
        let zoomed = CGRect(x: 0, y: 70, width: 1440, height: 805)
        func win(_ pid: Int32, _ r: CGRect, layer: Int = 0, owner: String = "PowerPoint") -> ForeignWindow {
            ForeignWindow(pid: pid, bounds: r, layer: layer, owner: owner)
        }
        func input(front: Int32 = 2,
                   bundle: String? = "com.microsoft.Powerpoint",
                   options: NSApplication.PresentationOptions = [],
                   windows: [ForeignWindow] = [],
                   already: Bool = false,
                   screens: [CGRect] = [screen],
                   visibles: [CGRect] = [visible]) -> Input {
            Input(ourPID: 1, frontPID: front, frontBundleID: bundle, options: options,
                  windows: windows, screens: screens, visibleFrames: visibles, alreadyYielding: already)
        }
        let autoBoth: NSApplication.PresentationOptions = [.autoHideMenuBar, .autoHideDock]

        check("面板行为不含 fullScreenAuxiliary",
              !ShubanWindows.panelBehavior.contains(.fullScreenAuxiliary))
        check("普通桌面仍然都跟着走",
              ShubanWindows.panelBehavior.contains(.canJoinAllSpaces))
        check("调度台里不跟着散开",
              ShubanWindows.panelBehavior.contains(.stationary))

        check("没人放映 → 不让", !shouldYield(input()))
        check("锁屏不算放映（验收常在锁着的会话里跑）",
              !shouldYield(input(front: 3, bundle: "com.apple.loginwindow",
                                 options: [.fullScreen],
                                 windows: [win(3, full, layer: 1000, owner: "loginwindow")])))
        check("系统全屏空间 → 让，哪怕前台暂时是书办自己",
              shouldYield(input(front: 1, bundle: "com.zhanggefei.shuban",
                                options: [.fullScreen])))
        check("有人把菜单栏直接藏了 → 让",
              shouldYield(input(options: [.hideMenuBar])))
        check("只自动藏菜单栏（系统设置）→ 不让",
              !shouldYield(input(options: [.autoHideMenuBar])))
        check("只自动藏程序坞 → 不让",
              !shouldYield(input(options: [.autoHideDock])))
        check("菜单栏+程序坞都自动藏，前台是别的 app → 让（PowerPoint 这种）",
              shouldYield(input(options: autoBoth)))
        check("同一对标志但前台是 Finder → 不让",
              !shouldYield(input(front: 9, bundle: "com.apple.finder", options: autoBoth)))
        check("同一对标志但前台是书办自己、又没有铺满的窗 → 不让",
              !shouldYield(input(front: 1, bundle: "com.zhanggefei.shuban", options: autoBoth)))

        check("高层级窗铺满整屏 → 让，前台是不是它都算",
              shouldYield(input(front: 1, bundle: "com.zhanggefei.shuban",
                                windows: [win(2, full, layer: 8)])))
        check("前台的普通窗铺满整屏（含菜单栏那一条）→ 让",
              shouldYield(input(windows: [win(2, full)])))
        check("前台只是最大化（停在可见区，盖不住菜单栏）→ 不让",
              !shouldYield(input(windows: [win(2, zoomed)])))
        check("铺满的是书办自己的窗 → 不让",
              !shouldYield(input(windows: [win(1, full, owner: "书办")])))
        check("Dock / WindowServer 的整屏层不算放映",
              !shouldYield(input(windows: [win(7, full, layer: 20, owner: "Dock")])))
        check("小窗不算铺满",
              !shouldYield(input(windows: [win(2, CGRect(x: 100, y: 100, width: 400, height: 300))])))

        // 菜单栏和程序坞都没占位时，最大化也会含进整屏 inset，不能靠尺寸进让路。
        let bareVisible = CGRect(x: 0, y: 0, width: 1440, height: 894)
        check("可见区几乎等于整屏时，layer 0 铺满不算放映",
              !shouldYield(input(windows: [win(2, full)], visibles: [bareVisible])))
        check("这种屏幕上高层级铺满仍然算",
              shouldYield(input(windows: [win(2, full, layer: 3)], visibles: [bareVisible])))

        let second = CGRect(x: 1440, y: -180, width: 1920, height: 1080)
        let secondVisible = CGRect(x: 1440, y: 0, width: 1920, height: 900)
        check("副屏被前台铺满 → 让（投影那块）",
              shouldYield(input(windows: [win(2, second)],
                                screens: [screen, second],
                                visibles: [visible, secondVisible])))

        check("已经在让、前台变成书办、铺满的窗还在 → 继续让",
              shouldYield(input(front: 1, bundle: "com.zhanggefei.shuban",
                                windows: [win(2, full)], already: true)))
        check("已经在让、铺满的窗没了、也没有全屏标志 → 结束",
              !shouldYield(input(front: 1, bundle: "com.zhanggefei.shuban", already: true)))

        // 坐标：主屏高 900，CG 里副屏顶对齐主屏顶（y=0），翻到 AppKit 应是 y = -180。
        let flipped = appKitRect(fromCG: CGRect(x: 1440, y: 0, width: 1920, height: 1080), primaryHeight: 900)
        check("CG 窗口矩形翻成 AppKit 坐标",
              flipped == second, "实际 \(flipped)")
        let parsed = foreignWindow(from: [
            kCGWindowOwnerPID as String: NSNumber(value: 2),
            kCGWindowLayer as String: NSNumber(value: 0),
            kCGWindowAlpha as String: NSNumber(value: 1),
            kCGWindowOwnerName as String: "Keynote",
            kCGWindowBounds as String: ["X": 0, "Y": 0, "Width": 1440, "Height": 900],
        ], primaryHeight: 900)
        check("窗口列表字典解析出整屏窗",
              parsed == ForeignWindow(pid: 2, bounds: full, layer: 0, owner: "Keynote"),
              "实际 \(String(describing: parsed))")
        let invisible = foreignWindow(from: [
            kCGWindowOwnerPID as String: NSNumber(value: 2),
            kCGWindowAlpha as String: NSNumber(value: 0),
            kCGWindowBounds as String: ["X": 0, "Y": 0, "Width": 100, "Height": 100],
        ], primaryHeight: 900)
        check("完全透明的窗丢掉", invisible == nil)

        // —— 藏谁、恢复谁、哪些入口不许抬 ——
        let cal = "wecal.frame"
        let notes = "wecal.frame.notes"
        let record = "wecal.frame.record"
        let audio = "wecal.frame.audio"
        func st(_ id: String, _ shown: Bool, mini: Bool = false) -> WindowState {
            WindowState(id: id, shown: shown, miniaturized: mini)
        }

        var y = FullscreenYield()
        let idle = y.note(yielding: false, windows: [st(cal, true), st(notes, true)])
        check("没放映时不藏也不恢复", idle.hide.isEmpty && idle.restore.isEmpty && y.mayReveal)
        check("没放映时每个抬窗口的入口都开着",
              RevealPath.allCases.allSatisfy { y.allows($0) })
        check("没放映、窗口被挡住 → 状态栏要点成抬上来",
              y.statusClick(onScreen: true, unobscured: false) == .raise)
        check("没放映、窗口好好在 → 状态栏是藏",
              y.statusClick(onScreen: true, unobscured: true) == .hide)
        check("没放映、窗口已藏 → 状态栏是显示",
              y.statusClick(onScreen: false, unobscured: false) == .raise)

        let enter = y.note(yielding: true, windows: [
            st(cal, true), st(notes, true), st(record, false, mini: true),
        ])
        check("进入放映只藏当时还摊着的",
              enter.entered && enter.hide == [cal, notes] && enter.reminiaturize.isEmpty,
              "hide=\(enter.hide)")
        check("进入放映后所有抬窗口的入口都关掉",
              enter.yielding && RevealPath.allCases.allSatisfy { !y.allows($0) },
              RevealPath.allCases.filter { y.allows($0) }.map(\.rawValue).joined(separator: ","))
        check("放映中被挡住不再当成抬上来的理由",
              y.statusClick(onScreen: true, unobscured: false) == .ignore)
        check("放映中已经藏了，状态栏点一下也不抬",
              y.statusClick(onScreen: false, unobscured: false) == .ignore)
        check("放映中窗口若还看得见且没被挡，状态栏仍然是藏",
              y.statusClick(onScreen: true, unobscured: true) == .hide)

        let stay = y.note(yielding: true, windows: [
            st(cal, false), st(notes, false), st(record, false, mini: true),
        ])
        check("下一拍窗口已经藏好就不要重复藏",
              stay.hide.isEmpty && !stay.entered && y.autoHidden == [cal, notes])

        let popped = y.note(yielding: true, windows: [
            st(cal, false), st(notes, false), st(record, true, mini: false),
        ])
        check("用户事先最小化的被激活弹起来 → 塞回去，不记进待恢复",
              popped.reminiaturize == [record] && !y.autoHidden.contains(record),
              "mini=\(popped.reminiaturize) hidden=\(y.autoHidden)")

        check("放映前 hold 是空操作", {
            var z = FullscreenYield()
            z.hold(audio)
            return z.autoHidden.isEmpty && z.mayReveal
        }())
        y.hold(audio)
        check("放映中明着打开的窗记下来，结束再摊",
              y.autoHidden.contains(audio) && !y.mayReveal)

        let back = y.note(yielding: false, windows: [
            st(cal, false), st(notes, false), st(record, false, mini: true), st(audio, false),
        ])
        check("放映结束只恢复让路前可见的，加上放映中明着要开的",
              back.left && back.restore == [cal, notes, audio],
              "restore=\(back.restore)")
        check("事先最小化的不在恢复名单里", !back.restore.contains(record))
        check("恢复之后抬窗口的入口重新打开", y.mayReveal && y.allows(.bringToFront))

        var empty = FullscreenYield()
        let enterEmpty = empty.note(yielding: true, windows: [
            st(cal, false), st(record, false, mini: true),
        ])
        check("放映开始时本来就没窗在屏幕上：仍要挡住抬起",
              enterEmpty.entered && enterEmpty.hide.isEmpty && !empty.mayReveal)
        let leaveEmpty = empty.note(yielding: false, windows: [st(cal, false)])
        check("那种情况结束时没有窗要摊开",
              leaveEmpty.left && leaveEmpty.restore.isEmpty && empty.mayReveal)

        var deb = FullscreenYield()
        deb.clearNeeded = 2
        _ = deb.note(yielding: true, windows: [st(cal, true)])
        let flicker = deb.note(yielding: false, windows: [st(cal, false)])
        check("结束信号只来了一拍先不恢复",
              !flicker.left && flicker.restore.isEmpty && !deb.mayReveal)
        let again = deb.note(yielding: true, windows: [st(cal, false)])
        check("中途又判成还在放映，防抖计数清掉", !again.left && !deb.mayReveal)
        _ = deb.note(yielding: false, windows: [st(cal, false)])
        let confirmed = deb.note(yielding: false, windows: [st(cal, false)])
        check("连续两拍都不像放映了才恢复",
              confirmed.left && confirmed.restore == [cal] && deb.mayReveal,
              "left=\(confirmed.left) restore=\(confirmed.restore)")

        var gone = FullscreenYield()
        _ = gone.note(yielding: true, windows: [st(cal, true), st(notes, true)])
        gone.forget(notes)
        let poppedNotes = gone.note(yielding: true, windows: [st(cal, false), st(notes, true)])
        check("放映中用户关掉的窗，再冒出来也只藏，不回到待恢复",
              poppedNotes.hide == [notes] && !gone.autoHidden.contains(notes) && gone.autoHidden == [cal],
              "hide=\(poppedNotes.hide) hidden=\(gone.autoHidden)")
        let afterClose = gone.note(yielding: false, windows: [st(cal, false), st(notes, false)])
        check("放映结束不把用户关掉的窗摊开",
              afterClose.restore == [cal], "restore=\(afterClose.restore)")

        var miniLater = FullscreenYield()
        _ = miniLater.note(yielding: true, windows: [st(cal, true)])
        miniLater.noteUserMinimized(cal)
        let miniPop = miniLater.note(yielding: true, windows: [st(cal, true)])
        check("放映中用户最小化的，被弹起来就塞回程序坞",
              miniPop.reminiaturize == [cal] && miniLater.autoHidden.isEmpty,
              "mini=\(miniPop.reminiaturize) hidden=\(miniLater.autoHidden)")
        let miniLeave = miniLater.note(yielding: false, windows: [st(cal, false, mini: true)])
        check("这种最小化在放映结束后保持最小化",
              miniLeave.restore.isEmpty && miniLater.mayReveal)

        say("== 结果：\(pass) 通过 / \(fail) 失败 ==")
        exit(fail == 0 ? 0 : 1)
    }
}

/// 把「现在是不是别人在放映」接到真正的窗口上。判断在 FullscreenYield，这里只采样和执行。
@MainActor
final class FullscreenWatch {
    static let shared = FullscreenWatch()

    private var model = FullscreenYield()
    private var snapshot: () -> [FullscreenYield.WindowState] = { [] }
    private var apply: (FullscreenYield.Decision) -> Void = { _ in }
    private var started = false
    private var refreshing = false
    private var timer: Timer?
    private var observers: [NSObjectProtocol] = []

    var mayReveal: Bool { model.mayReveal }

    func statusClick(onScreen: Bool, unobscured: Bool) -> FullscreenYield.StatusClick {
        model.statusClick(onScreen: onScreen, unobscured: unobscured)
    }

    func holdUntilClear(_ id: String) {
        model.hold(id)
    }

    func forget(_ id: String) {
        model.forget(id)
    }

    func noteUserMinimized(_ id: String) {
        model.noteUserMinimized(id)
    }

    func start(snapshot: @escaping () -> [FullscreenYield.WindowState],
               apply: @escaping (FullscreenYield.Decision) -> Void) {
        self.snapshot = snapshot
        self.apply = apply
        model.clearNeeded = 2
        guard !started else { refresh(); return }
        started = true

        let center = NSWorkspace.shared.notificationCenter
        let names: [Notification.Name] = [
            NSWorkspace.didActivateApplicationNotification,
            NSWorkspace.didDeactivateApplicationNotification,
            NSWorkspace.activeSpaceDidChangeNotification,
            NSWorkspace.didHideApplicationNotification,
            NSWorkspace.didUnhideApplicationNotification,
        ]
        for name in names {
            observers.append(center.addObserver(forName: name, object: nil, queue: .main) { [weak self] _ in
                Task { @MainActor in self?.refresh() }
            })
        }
        observers.append(NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification,
            object: nil, queue: .main
        ) { [weak self] _ in
            Task { @MainActor in self?.refresh() }
        })
        // 已经在前台的 PowerPoint 按「放映」不会换 app，也不一定换空间。靠这个补上。
        timer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.refresh() }
        }
        refresh()
    }

    func refresh() {
        if refreshing { return }
        refreshing = true
        defer { refreshing = false }
        let now = Self.shouldYieldNow(already: model.yielding)
        let decision = model.note(yielding: now, windows: snapshot())
        apply(decision)
    }

    private static func shouldYieldNow(already: Bool) -> Bool {
        let front = NSWorkspace.shared.frontmostApplication
        let screens = NSScreen.screens
        let primary = screens.first { $0.frame.origin == .zero } ?? screens.first
        let primaryH = primary?.frame.height ?? 0
        return FullscreenYield.shouldYield(FullscreenYield.Input(
            ourPID: ProcessInfo.processInfo.processIdentifier,
            frontPID: front?.processIdentifier ?? 0,
            frontBundleID: front?.bundleIdentifier,
            options: NSApp.currentSystemPresentationOptions,
            windows: copyWindows(primaryHeight: primaryH),
            screens: screens.map(\.frame),
            visibleFrames: screens.map(\.visibleFrame),
            alreadyYielding: already))
    }

    private static func copyWindows(primaryHeight: CGFloat) -> [FullscreenYield.ForeignWindow] {
        let opts: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
        guard let raw = CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? NSArray else { return [] }
        var list: [FullscreenYield.ForeignWindow] = []
        for case let dict as NSDictionary in raw {
            var info: [String: Any] = [:]
            for key in dict.allKeys {
                guard let ks = key as? String, let value = dict[ks] else { continue }
                info[ks] = value
            }
            if let w = FullscreenYield.foreignWindow(from: info, primaryHeight: primaryHeight) {
                list.append(w)
            }
        }
        return list
    }
}
