#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
version=$(cat VERSION)
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
dev_app=""
if [[ $# -gt 0 ]]; then
    [[ $# == 2 && "$1" == --dev-app && "$2" == /* && "$2" == *.app ]] || {
        echo "用法：build.sh [--dev-app 项目任务目录内的绝对路径.app]" >&2; exit 1;
    }
    parent=$(cd "$(dirname "$2")" && pwd -P)
    case "$parent/" in "$PWD/.codex/work/"?*) ;; *) echo "开发包必须位于项目任务目录。" >&2; exit 1 ;; esac
    dev_app="$parent/$(basename "$2")"
    [[ ! -e "$dev_app" && ! -L "$dev_app" ]] || { echo "开发包路径已存在。" >&2; exit 1; }
fi
name="VR-LinkDesk-macOS-arm64-$version"
work="$PWD/.codex/work/wifi-install"
source tools/wireless/mac-signing.sh
signing_identity=$(linkdesk_signing_identity)
linkdesk_verify_installed_signing "$signing_identity"
cast_runtime="${LINKDESK_ELECTRON_RUNTIME:-$PWD/.codex/work/pico-electron-cast/runtime}"
[[ -d "$cast_runtime/Electron.app" && -f "$cast_runtime/LICENSE" && -f "$cast_runtime/LICENSES.chromium.html" && -f "$cast_runtime/version" && "$(cat "$cast_runtime/version")" == "45.0.0" ]] || {
    echo "缺少已验证的 Electron 45.0.0 运行时或许可文件，已停止打包。" >&2; exit 1;
}
codesign --verify --deep --strict "$cast_runtime/Electron.app"
codesign --verify -R="anchor apple generic and certificate leaf = H\"$signing_identity\"" "$cast_runtime/Electron.app"
[[ -f tools/wireless/pico-cast/main.cjs && -f tools/wireless/pico-cast/toolbar.html ]] || {
    echo "缺少 PICO 投屏组件，已停止打包。" >&2; exit 1;
}
mkdir -p "$work"
if [[ -z "$dev_app" ]]; then
    mkdir -p dist/history
    [[ ! -e "dist/$name.app" && ! -e "dist/$name.dmg" ]] || { echo "该版本已存在，请先更新 VERSION";exit 1; }
fi
export TMPDIR="$work"
stage=$(mktemp -d "$work/package.XXXXXX")
app="$stage/VR LinkDesk.app"
trap 'if [[ -d "$app" ]]; then mv "$app" "$stage/verified-payload"; fi' EXIT
mkdir -p "$app/Contents/"{MacOS,Resources} "$stage/AppIcon.iconset"
cp -R tools/wireless/images "$app/Contents/Resources/"
resources="$app/Contents/Resources"
python3.12 -B tools/wireless/current_release.py > "$resources/CURRENT_RELEASE.txt"
mkdir -p "$resources/PicoCast"
ditto tools/wireless/pico-cast "$resources/PicoCast/component"
ditto "$cast_runtime" "$resources/PicoCast/runtime"
linkdesk_sign_cast_runtime "$resources/PicoCast/runtime/Electron.app" "$signing_identity"
bash tools/wireless/catalog.sh "$stage/catalog"
python3.12 -B tools/wireless/companion/spatial_build.py "$resources/LinkDeskCompanion.apk"
cp "$stage/catalog/classes.dex" "$resources/catalog.dex"
cp "$stage/catalog/"{linkdesk.jar,android-notice.txt} "$resources/"
"${JAVA_HOME:+$JAVA_HOME/bin/}jlink" --add-modules java.base,jdk.crypto.ec,java.logging,java.xml,java.naming,jdk.unsupported --strip-debug --no-header-files --no-man-pages --output "$resources/jre"
sdk="${ANDROID_HOME:-$HOME/Library/Android/sdk}/platform-tools"
python_root="$(python3.12 -I -S -c 'import sys;print(sys.prefix)')"
mkdir -p "$resources/bin" "$resources/lib/python3.12/lib-dynload"
cp "$python_root/lib/python3.12/LICENSE.txt" "$resources/lib/python3.12/lib-dynload/"
cp "$sdk/adb" "$python_root/bin/python3.12" "$resources/bin/"
cp "$sdk/NOTICE.txt" "$python_root/lib/python3.12/LICENSE.txt" tools/deploy/{wireless,device_flow_model,direct_session,direct_link,desk,clipboard_image,cleanup,device_files,packages,openxr_port,task_events}.py "$resources/"
cp tools/wireless/mac_delta.py "$resources/"
(cd "$python_root/lib/python3.12" && /usr/bin/zip -q -r "$resources/lib/python312.zip" . -i '*.py' -x 'site-packages/*' 'test/*' 'ensurepip/*' 'idlelib/*' 'tkinter/*')
FORGE_ROOT="$stage" "$resources/bin/python3.12" -I -S "$resources/wireless.py" --help >/dev/null
"$resources/bin/adb" version >/dev/null
FORGE_ROOT="$stage" "$resources/bin/python3.12" -I -S -B -c 'import sys;sys.path.insert(0,sys.argv[1]);import desk,cleanup,device_files,packages,direct_session,direct_link,device_flow_model,ssl' "$resources"
build=$(date -u +%Y%m%d%H%M%S)
compiler=(xcrun swiftc -target arm64-apple-macosx14.0 -parse-as-library -module-cache-path "$work/modules")
[[ -z "$dev_app" ]] || compiler+=(-D DEBUG)
"${compiler[@]}" tools/wireless/Icon.swift -o "$stage/makeicon"
artwork=tools/wireless/companion/spatial/src/main/res/drawable
"$stage/makeicon" "$stage/AppIcon.iconset" "$artwork"
cp "$stage/AppIcon.iconset/icon_512x512@2x.png" "$resources/LinkDesk.png"
iconutil -c icns "$stage/AppIcon.iconset" -o "$app/Contents/Resources/AppIcon.icns"
"${compiler[@]}" -O "$PWD/tools/wireless/"{Assistant,DeviceFlow,DirectLink,MicrophoneGuard,WandRecovery,InputSection,Clipboard,Capture,InstanceLifecycle}.swift -o "$app/Contents/MacOS/VRLinkDesk"
cat > "$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>com.picoforge.wireless</string>
<key>CFBundleExecutable</key><string>VRLinkDesk</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleName</key><string>VR LinkDesk</string>
<key>CFBundleDisplayName</key><string>VR LinkDesk</string>
<key>CFBundleIconFile</key><string>AppIcon</string>
<key>CFBundleShortVersionString</key><string>$version</string>
<key>CFBundleVersion</key><string>$build</string>
<key>NSMicrophoneUsageDescription</key><string>在其他功能页面显示所选麦克风的实时输入电平，不保存音频。</string>
<key>NSLocalNetworkUsageDescription</key><string>通过 Wi-Fi 连接你已授权的头显，并在 Mac 上查看 PICO 网页投屏。</string>
<key>NSAppTransportSecurity</key><dict>
<key>NSAllowsLocalNetworking</key><true/>
</dict>
<key>NSHighResolutionCapable</key><true/>
</dict></plist>
PLIST
plutil -lint "$app/Contents/Info.plist"
codesign --force --sign "$signing_identity" "$app"
linkdesk_verify_signing "$app" "$signing_identity"
if [[ -n "$dev_app" ]]; then
    ditto "$app" "$dev_app"
    linkdesk_verify_signing "$dev_app" "$signing_identity"
    echo "已生成开发包：$dev_app"
    exit 0
fi
mkdir "$stage/source"
ditto "$app" "$stage/source/VR LinkDesk.app"
ln -s /Applications "$stage/source/Applications"
python3.12 -B tools/wireless/layout.py "$stage/source"
cp "$resources/AppIcon.icns" "$stage/source/.VolumeIcon.icns"
# Package the signed tree without attaching a writable volume on the user's Mac.
SetFile -a C "$stage/source"
hdiutil create -quiet -volname "VR LinkDesk" -fs HFS+ -format UDZO -srcfolder "$stage/source" "$stage/$name.dmg"
hdiutil verify "$stage/$name.dmg"
"$stage/makeicon" "$stage/AppIcon.iconset" "$artwork" "$stage/$name.dmg"
for old in dist/{PICO,VR}-LinkDesk-macOS-arm64-[0-9]*; do
  [[ -e "$old" ]] || continue
  mv "$old" "dist/history/$(basename "${old%.*}")-$build.${old##*.}"
done
mv "$stage/$name.dmg" dist/
shasum -a 256 "dist/$name.dmg"
