#!/bin/bash
# Build a stable-signed MiniSkydive.app outside iCloud, link it into app/build/, and register the local Python brain path.
set -eu
cd "$(dirname "$0")/.."
ROOT="$(cd .. && pwd)"

CONFIG="${SKYDIVE_CONFIG:-release}"
SIGN_ID="${SKYDIVE_SIGN_ID:-}"
SIGN_KEYCHAIN="${SKYDIVE_SIGN_KEYCHAIN:-}"

# 通过伪终端把登录钥匙串中的口令喂给 unlock-keychain，避免 -p 把口令暴露在进程参数里。
unlock_dev_keychain() {
  [ -x /usr/bin/expect ] || return 1
  MINISKYDIVE_DEV_KEYCHAIN="$1" /usr/bin/expect <<'EXPECT' >/dev/null 2>&1
set timeout 8
log_user 0
set keychain $env(MINISKYDIVE_DEV_KEYCHAIN)
set password [string trimright [exec /usr/bin/security find-generic-password -w -a "Skydive-Agent Dev" -s "ai.miniskydive.signing" "$env(HOME)/Library/Keychains/login.keychain-db"] "\r\n"]
if {[string length $password] == 0} { exit 1 }
spawn /usr/bin/security unlock-keychain $keychain
expect {
  -re "(?i)password.*:" { send -- "$password\r"; exp_continue }
  timeout { set password ""; exit 1 }
  eof {}
}
set result [wait]
set password ""
exit [lindex $result 3]
EXPECT
}

if [ -z "$SIGN_ID" ]; then
  # 优先使用独立的本机开发钥匙串；固定证书让 macOS TCC 在重建后仍识别为同一应用。
  DEV_KEYCHAIN="$HOME/Library/Application Support/MiniSkydive/Signing/MiniSkydiveDev.keychain-db"
  if [ -f "$DEV_KEYCHAIN" ]; then
    # 解锁口令只存在于登录钥匙串，由 /usr/bin/security 读取经伪终端传递；不落盘、不进 argv。
    unlock_dev_keychain "$DEV_KEYCHAIN" || true
    if /usr/bin/security find-identity -v -p codesigning "$DEV_KEYCHAIN" 2>/dev/null | grep -q '"Skydive-Agent Dev"'; then
      SIGN_ID="Skydive-Agent Dev"
      SIGN_KEYCHAIN="$DEV_KEYCHAIN"
    fi
  fi
  # 兼容用户已自行安装到默认钥匙串的同名开发证书。
  if [ -z "$SIGN_ID" ] && /usr/bin/security find-identity -v -p codesigning 2>/dev/null | grep -q '"Skydive-Agent Dev"'; then
    SIGN_ID="Skydive-Agent Dev"
  fi
fi
if [ -z "$SIGN_ID" ] && [ "${SKYDIVE_ALLOW_ADHOC:-0}" != "1" ]; then
  echo "ERROR: 未找到固定签名身份。请安装本机开发证书，或显式设置 SKYDIVE_SIGN_ID；" >&2
  echo "       仅临时测试可设置 SKYDIVE_ALLOW_ADHOC=1 以允许 ad-hoc 签名（不会继承 TCC 授权）。" >&2
  exit 2
fi
BUILD_DIR="$HOME/Library/Application Support/MiniSkydive/Build"
OUT="$ROOT/app/build"
FINAL_APP="$OUT/MiniSkydive.app"

mkdir -p "$BUILD_DIR" "$OUT"
stage="$(mktemp -d "$OUT/.bundle.XXXXXXXX")"
STAGE_ROOT=""
cleanup_bundle_temp() {
  [ -z "${stage:-}" ] || rm -rf "$stage"
  [ -z "${STAGE_ROOT:-}" ] || rm -rf "$STAGE_ROOT"
}
trap cleanup_bundle_temp EXIT
build_with_swiftpm() {
  echo "==> Building MiniSkydiveApp with SwiftPM ($CONFIG)"
  swift build -c "$CONFIG" --product MiniSkydiveApp &&
    BIN="$(swift build -c "$CONFIG" --show-bin-path)"
}

if [[ ${SKYDIVE_USE_SWIFTC:-0} != 1 ]] && build_with_swiftpm 2>"$stage/swiftpm.log"; then
  cat "$stage/swiftpm.log" >&2
else
  if [[ -s "$stage/swiftpm.log" ]]; then
    if grep -q '^dyld\[' "$stage/swiftpm.log"; then
      echo "==> SwiftPM failed to load (dyld). Falling back to the Swift compiler." >&2
    else
      cat "$stage/swiftpm.log" >&2
    fi
  fi
  echo "==> Building MiniSkydiveApp with swiftc ($CONFIG)"
  BIN="$stage"
  target="$(uname -m)-apple-macosx14.0"
  SDKROOT="$(xcrun --show-sdk-path)"
  # CLT can have a newer, incompatible beta SDK next to its supported SDK.
  # Use the toolchain's default symlink if xcrun selected that newer SDK.
  default_sdk="$(dirname "$SDKROOT")/MacOSX.sdk"
  if [[ -d "$default_sdk" && ! "$SDKROOT" -ef "$default_sdk" ]] &&
     ! swiftc -sdk "$SDKROOT" -target "$target" -typecheck - </dev/null >/dev/null 2>&1; then
    SDKROOT="$default_sdk"
  fi
  export SDKROOT
  flags=(-sdk "$SDKROOT" -target "$target" -swift-version 5 -I "$BIN")
  if [[ "$CONFIG" == debug ]]; then
    flags+=(-Onone -g -D DEBUG)
  else
    flags+=(-O)
  fi
  shopt -s nullglob
  for module in MiniSkydiveKit; do
    echo "==> Compiling $module"
    swiftc "${flags[@]}" -module-name "$module" -parse-as-library \
      -emit-module -emit-module-path "$BIN/$module.swiftmodule" \
      -emit-library -static -o "$BIN/lib$module.a" Sources/"$module"/*/*.swift
  done
  swiftc "${flags[@]}" -module-name MiniSkydiveApp Sources/MiniSkydiveApp/*.swift \
    -L "$BIN" -lMiniSkydiveKit -framework ScreenCaptureKit \
    -framework AVFoundation -framework ApplicationServices -framework AppKit \
    -framework Carbon -framework Security -framework Metal -framework MetalKit \
    -framework QuartzCore -framework CoreText -framework NaturalLanguage -o "$BIN/MiniSkydiveApp"
fi

STAGE_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/miniskydive-bundle.XXXXXXXX")"
APP="$STAGE_ROOT/MiniSkydive.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN/MiniSkydiveApp" "$APP/Contents/MacOS/MiniSkydive"
cp "Resources/MiniSkydive-Info.plist" "$APP/Contents/Info.plist"
if [ ! -f "Resources/AppIcon.icns" ] && [ -x "$ROOT/.venv/bin/python" ]; then
  "$ROOT/.venv/bin/python" "scripts/make_icon.py"
fi
if [ -f "Resources/AppIcon.icns" ]; then
  cp "Resources/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"
fi
if [ -f "Resources/BrandMark.png" ]; then
  cp "Resources/BrandMark.png" "$APP/Contents/Resources/BrandMark.png"
fi
printf 'APPL????' > "$APP/Contents/PkgInfo"

# Strip Finder metadata / provenance xattrs from the freshly staged bundle before signing.
xattr -cr "$APP"

if [ -n "$SIGN_ID" ]; then
  # 本地自签名证书无法使用 Apple 时间戳服务；固定证书本身已足够让 TCC 在重建后识别为同一应用。
  if [ "$SIGN_ID" = "Skydive-Agent Dev" ]; then
    if [ -n "$SIGN_KEYCHAIN" ]; then
      codesign --keychain "$SIGN_KEYCHAIN" --force --options runtime --timestamp=none --entitlements "Resources/MiniSkydive.entitlements" --sign "$SIGN_ID" "$APP"
    else
      codesign --force --options runtime --timestamp=none --entitlements "Resources/MiniSkydive.entitlements" --sign "$SIGN_ID" "$APP"
    fi
  else
    if [ -n "$SIGN_KEYCHAIN" ]; then
      codesign --keychain "$SIGN_KEYCHAIN" --force --options runtime --timestamp --entitlements "Resources/MiniSkydive.entitlements" --sign "$SIGN_ID" "$APP"
    else
      codesign --force --options runtime --timestamp --entitlements "Resources/MiniSkydive.entitlements" --sign "$SIGN_ID" "$APP"
    fi
  fi
else
  codesign --force --options runtime --entitlements "Resources/MiniSkydive.entitlements" --sign - "$APP"
fi
codesign --verify --strict "$APP"
plutil -lint "$APP/Contents/Info.plist" >/dev/null

# 正式产物放在非 iCloud 目录，避免 FileProvider 回填 FinderInfo 破坏严格签名校验。
rm -rf "$BUILD_DIR/MiniSkydive.app" "$OUT/Skydive-Agent.app"
mv "$APP" "$BUILD_DIR/MiniSkydive.app"
xattr -cr "$BUILD_DIR/MiniSkydive.app"
codesign --verify --strict "$BUILD_DIR/MiniSkydive.app"
# app/build 仅保留指向正式产物的链接，兼容既有安装与打包脚本。
rm -rf "$FINAL_APP"
ln -s "$BUILD_DIR/MiniSkydive.app" "$FINAL_APP"
codesign --verify --strict "$FINAL_APP"

# Register the project root & venv Python so MiniSkydive.app always finds its brain
SUPPORT_DIR="$HOME/Library/Application Support/Skydive-Agent"
mkdir -p "$SUPPORT_DIR"
cat > "$SUPPORT_DIR/brain.json" <<JSON
{
  "python": "$ROOT/.venv/bin/python",
  "root": "$ROOT"
}
JSON

echo "==> done: $BUILD_DIR/MiniSkydive.app"
echo "    linked: $OUT/MiniSkydive.app"
echo "    registered brain: $ROOT/.venv/bin/python"
