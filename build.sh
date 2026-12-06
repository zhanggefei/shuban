#!/bin/bash
# 编译并打包「书办」桌面办公助手
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
APP="$DIR/build/书办.app"
BIN="ShuBan"
SRC_DIR="$DIR/src"

echo "== 编译 =="
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

swiftc -O -swift-version 5 \
  -target arm64-apple-macosx13.0 \
  -o "$APP/Contents/MacOS/$BIN" \
  "$SRC_DIR"/*.swift \
  -framework SwiftUI -framework AppKit

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>书办</string>
  <key>CFBundleDisplayName</key><string>书办</string>
  <key>CFBundleExecutable</key><string>${BIN}</string>
  <key>CFBundleIdentifier</key><string>com.zhanggefei.shuban</string>
  <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>NSHumanReadableCopyright</key><string>Copyright © 2026 zhanggefei &lt;zhanggefei@126.com&gt; · MIT License</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <!-- 录屏开麦克风时，系统拿这条文案问用户；缺了它子进程收声会被静默拒掉 -->
  <key>NSMicrophoneUsageDescription</key><string>书办录屏时要把你的解说和会议声音一起录进去。</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>WECALProjectDir</key><string>${DIR}</string>
</dict>
</plist>
PLIST

cp "$DIR/assets/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"

# 数据快照兜底（app 被移动后仍能显示内容）
if [ -f "$DIR/data/data.json" ]; then
  cp "$DIR/data/data.json" "$APP/Contents/Resources/data.json"
fi

# 签名：优先用本机自签身份，退路才是 ad-hoc。
#
# ⚠️ 为什么不能每次都 ad-hoc：ad-hoc 的 designated requirement 就是「cdhash 相等」，
# 每改一行代码重新编译 cdhash 都变 → 系统认为换了个应用 → 屏幕录制 / 麦克风授权全部失效，
# 而系统设置里那条「书办」还勾着，于是出现「勾着、说没权限、重启也没用」的死结。
# 用自签证书签，DR 变成「identifier + 证书指纹」，重新编译不会动它，授权一次长期有效。
SIGN_ID="ShuBan Local Signing"
if security find-identity -v -p codesigning 2>/dev/null | grep -q "$SIGN_ID"; then
  codesign --force --sign "$SIGN_ID" "$APP" >/dev/null 2>&1 || codesign --force --sign - "$APP" >/dev/null 2>&1 || true
else
  codesign --force --sign - "$APP" >/dev/null 2>&1 || true
fi

# 产物只留一份：/Applications/书办.app。
# ⚠️ 别把 .app 留在仓库目录里 —— Spotlight 会把它和装好的那份并成两个同名图标，
# 点哪个全凭运气（2026-12-06 就是这么撞上的）。`.metadata_never_index` 实测挡不住
# （把 .app 放回去 6 秒又被索引），所以 build/书办.app 换成一指过去软链：脚本里的
# 老路径照旧能用，Spotlight 只认 /Applications 那一处。
if [ -w /Applications ] && [ -z "${WECAL_NO_INSTALL:-}" ]; then
  # 正在跑也能换：先把旧包挪开（改名是原子的，跑着的进程靠 inode 继续活），再放新的。
  if [ -e "/Applications/书办.app" ]; then
    rm -rf "/Applications/.书办.app.old"
    mv "/Applications/书办.app" "/Applications/.书办.app.old"
  fi
  ditto "$APP" "/Applications/书办.app"
  rm -rf "/Applications/.书办.app.old"
  rm -rf "$APP"
  ln -s /Applications/书办.app "$APP"
  echo "已安装：/Applications/书办.app（build/书办.app 是指向它的软链）"
fi

echo "== 完成 =="
echo "$APP"
