Unicode true
!include "MUI2.nsh"
!include "FileFunc.nsh"
!include "x64.nsh"
!include "WinVer.nsh"
!define APP "VR LinkDesk"
!define KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\PicoLinkDesk"
Name "${APP} ${VERSION}"
OutFile "${OUTPUT}"
InstallDir "$LOCALAPPDATA\Programs\VR LinkDesk"
InstallDirRegKey HKCU "${KEY}" "InstallLocation"
RequestExecutionLevel user
SetCompressor /SOLID lzma
AllowSkipFiles off
VIProductVersion "${VERSION}.0"
VIAddVersionKey "ProductName" "${APP}"
VIAddVersionKey "FileDescription" "VR LinkDesk安装向导"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "LegalCopyright" "VR LinkDesk"
!define MUI_ICON "${PAYLOAD}/runtime/LinkDesk.ico"
!define MUI_UNICON "${PAYLOAD}/runtime/LinkDesk.ico"
!ifdef DELTA
!define MUI_WELCOMEPAGE_TITLE "更新 VR LinkDesk"
!define MUI_WELCOMEPAGE_TEXT "将 VR LinkDesk 从 ${BASE} 更新到 ${VERSION}。请先结束正在执行的任务。"
!insertmacro MUI_PAGE_WELCOME
!else
!define MUI_WELCOMEPAGE_TITLE "欢迎安装 VR LinkDesk"
!define MUI_WELCOMEPAGE_TEXT "通过 USB 或 Wi-Fi 管理 PICO 和 Quest 头显，拖入 APK 或 ZIP 进行安装。$\r$\n$\r$\n如果旧版仍在运行，安装向导会先确认是否退出旧版并继续升级。"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_DIRECTORY
!endif
!insertmacro MUI_PAGE_INSTFILES
!define MUI_PAGE_CUSTOMFUNCTION_PRE SkipUpdateFinish
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_UNPAGE_FINISH
!insertmacro MUI_LANGUAGE "SimpChinese"
Function .onVerifyInstDir
  ReadRegStr $0 HKCU "${KEY}" "InstallLocation"
  ${If} $0 != ""
  ${AndIf} $0 != $INSTDIR
    IfFileExists "$0\Uninstall.exe" 0 +2
    Abort
  ${EndIf}
FunctionEnd
Var OnlineUpdate
Function SkipUpdateFinish
  ${If} $OnlineUpdate == 1
    Abort
  ${EndIf}
FunctionEnd

Function .onInstSuccess
  ${If} $OnlineUpdate == 1
    SetOutPath "$INSTDIR"
    ClearErrors
    Exec '"$INSTDIR\VR LinkDesk.exe"'
    ${If} ${Errors}
      MessageBox MB_OK|MB_ICONEXCLAMATION "新版已安装，但无法自动启动。请从开始菜单打开 VR LinkDesk。"
    ${EndIf}
  ${EndIf}
FunctionEnd

Function .onInit
  ${GetParameters} $0
  ${If} $0 == "/LINKDESKUPDATE"
    StrCpy $OnlineUpdate 1
  ${EndIf}
  ${IfNot} ${RunningX64}
  ${OrIfNot} ${AtLeastWin10}
    MessageBox MB_ICONSTOP "此版本需要 Windows 10 或更高版本的 64 位系统。"
    Abort
  ${EndIf}
FunctionEnd

Var KeepAdb
Var KeepAdbApi
Var KeepAdbUsbApi

Function RequireClosedApp
  ClearErrors
  File /oname=close_running.exe "${CLOSEHELPER}"
  ${If} ${Errors}
    Goto close_check_failed
  ${EndIf}
  StrCpy $0 "interactive"
  IfSilent 0 +2
  StrCpy $0 "silent"
  DetailPrint "正在检查运行中的 VR LinkDesk。"
  ClearErrors
  ExecWait '"$PLUGINSDIR\close_running.exe" "$INSTDIR" "$HWNDPARENT" "$0"' $1
  ${If} ${Errors}
    Goto close_check_failed
  ${EndIf}
  ${If} $1 == 0
    Return
  ${ElseIf} $1 == 1
    DetailPrint "已取消升级。当前版本尚未改动。"
    SetErrorLevel 1
    Abort
  ${EndIf}
close_check_failed:
  MessageBox MB_OK|MB_ICONEXCLAMATION "未确认 VR LinkDesk 已退出。请完成或停止当前任务，关闭旧版后重试。当前版本尚未改动。" /SD IDOK
  SetErrorLevel 2
  Abort
FunctionEnd

!macro CheckWritable FILE
  Push "${FILE}"
  Call RequireWritable
!macroend

Function RequireWritable
  Pop $0
  ; GENERIC_WRITE, exclusive access, OPEN_EXISTING. Do not create or truncate anything.
  System::Call 'kernel32::CreateFileW(w "$INSTDIR\$0", i 0x40000000, i 0, p 0, i 3, i 0x80, p 0) p .r1 ?e'
  Pop $2
  ${If} $1 != -1
    System::Call 'kernel32::CloseHandle(p r1)'
  ${ElseIf} $2 != 2
  ${AndIf} $2 != 3
    MessageBox MB_OK|MB_ICONSTOP "无法更新 $0：文件正在使用或无法写入。当前版本尚未改动。" /SD IDOK
    SetErrorLevel 2
    Abort
  ${EndIf}
FunctionEnd

!macro CheckAdb FILE KEEP
  Push "${FILE}"
  Call SameAdbFile
  Pop ${KEEP}
  ${If} ${KEEP} != 1
    !insertmacro CheckWritable "runtime\${FILE}"
  ${EndIf}
!macroend

Function SameAdbFile
  Pop $0
  StrCpy $9 0
  ; Read-only handles can compare an ADB executable or DLL already mapped by the service.
  System::Call 'kernel32::CreateFileW(w "$INSTDIR\runtime\$0", i 0x80000000, i 7, p 0, i 3, i 0x80, p 0) p .r1'
  StrCmp $1 "-1" compare_done
  System::Call 'kernel32::CreateFileW(w "$PLUGINSDIR\$0", i 0x80000000, i 7, p 0, i 3, i 0x80, p 0) p .r2'
  StrCmp $2 "-1" close_installed
  System::Alloc 65536
  Pop $3
  System::Alloc 65536
  Pop $4
  StrCmp $3 "0" free_buffers
  StrCmp $4 "0" free_buffers
compare_next:
  System::Call 'kernel32::ReadFile(p r1, p r3, i 65536, *i .r5, p 0) i .r7'
  StrCmp $7 "0" free_buffers
  System::Call 'kernel32::ReadFile(p r2, p r4, i 65536, *i .r6, p 0) i .r7'
  StrCmp $7 "0" free_buffers
  StrCmp $5 $6 0 free_buffers
  StrCmp $5 "0" compare_equal
  System::Call 'ntdll::RtlCompareMemory(p r3, p r4, p r5) p .r8'
  StrCmp $8 $5 compare_next free_buffers
compare_equal:
  StrCpy $9 1
free_buffers:
  System::Free $4
  System::Free $3
  System::Call 'kernel32::CloseHandle(p r2)'
close_installed:
  System::Call 'kernel32::CloseHandle(p r1)'
compare_done:
  Push $9
FunctionEnd

!macro InstallAdb FILE KEEP
  ${If} ${KEEP} != 1
    System::Call 'kernel32::CopyFileW(w "$PLUGINSDIR\${FILE}", w "$INSTDIR\runtime\${FILE}", i 0) i .r0'
    ${If} $0 == 0
      StrCpy $0 "runtime\${FILE}"
      Goto install_failed
    ${EndIf}
  ${EndIf}
!macroend

!macro AppShortcut PATH
  ClearErrors
  CreateShortcut "${PATH}" "$INSTDIR\VR LinkDesk.exe" "" "$INSTDIR\runtime\LinkDesk.ico"
  ${IfNot} ${Errors}
    ExecWait '"$INSTDIR\VR LinkDesk.exe" --register-shortcut "${PATH}"' $0
    ${If} $0 != 0
      DetailPrint "无法注册 VR LinkDesk 快捷方式的任务栏标识。"
    ${EndIf}
  ${EndIf}
!macroend

Section "VR LinkDesk（必选）"
  SectionIn RO
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
!ifdef DELTA
  ReadRegStr $0 HKCU "${KEY}" "DisplayVersion"
  ReadRegStr $1 HKCU "${KEY}" "InstallLocation"
  ${If} $0 != "${BASE}"
  ${OrIf} $1 == ""
  ${OrIf} $1 != $INSTDIR
    MessageBox MB_OK|MB_ICONSTOP "此增量包仅适用于已安装的 ${BASE} 版本。请下载匹配的增量包或完整安装包。" /SD IDOK
    SetErrorLevel 2
    Abort
  ${EndIf}
  Call RequireClosedApp
  ClearErrors
  File /oname=apply.exe "${APPLY}"
  SetOutPath "$PLUGINSDIR\files"
  File /r "${DELTA}/*"
  WriteUninstaller "$PLUGINSDIR\files\Uninstall.exe"
  IfErrors delta_failed
  ExecWait '"$PLUGINSDIR\apply.exe" "$INSTDIR" "$PLUGINSDIR\files"' $0
  IfErrors delta_failed
  ${If} $0 == 1
    MessageBox MB_OK|MB_ICONSTOP "当前安装文件与 ${BASE} 不匹配，请下载完整安装包。" /SD IDOK
    SetErrorLevel 2
    Abort
  ${ElseIf} $0 != 0
delta_failed:
    MessageBox MB_OK|MB_ICONSTOP "增量更新未完成，请关闭相关程序，检查磁盘空间后重试或使用完整安装包修复。" /SD IDOK
    SetErrorLevel 2
    Abort
  ${EndIf}
  WriteRegStr HKCU "${KEY}" "DisplayVersion" "${VERSION}"
!else
  Call RequireClosedApp
  ClearErrors
  File "${PAYLOAD}/runtime/adb.exe"
  File "${PAYLOAD}/runtime/AdbWinApi.dll"
  File "${PAYLOAD}/runtime/AdbWinUsbApi.dll"
  ${If} ${Errors}
    MessageBox MB_OK|MB_ICONSTOP "无法准备安装文件。当前版本尚未改动。" /SD IDOK
    SetErrorLevel 2
    Abort
  ${EndIf}
  !insertmacro CheckAdb "adb.exe" $KeepAdb
  !insertmacro CheckAdb "AdbWinApi.dll" $KeepAdbApi
  !insertmacro CheckAdb "AdbWinUsbApi.dll" $KeepAdbUsbApi
  !include "${PREFLIGHT}"
  !insertmacro CheckWritable "Uninstall.exe"

  SetOutPath "$INSTDIR"
  ClearErrors
  File /r /x adb.exe /x AdbWinApi.dll /x AdbWinUsbApi.dll "${PAYLOAD}/*"
  StrCpy $0 "应用文件"
  IfErrors install_failed
  !insertmacro InstallAdb "adb.exe" $KeepAdb
  !insertmacro InstallAdb "AdbWinApi.dll" $KeepAdbApi
  !insertmacro InstallAdb "AdbWinUsbApi.dll" $KeepAdbUsbApi
  ReadRegStr $0 HKCU "${KEY}" "InstallLocation"
  ${If} $0 == $INSTDIR
    Delete "$INSTDIR\PICO无线调试.exe"
    Delete "$SMPROGRAMS\PICO 无线调试.lnk"
    Delete "$DESKTOP\PICO 无线调试.lnk"
  ${EndIf}
  ClearErrors
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  StrCpy $0 "Uninstall.exe"
  IfErrors install_failed
  !insertmacro AppShortcut "$SMPROGRAMS\VR LinkDesk.lnk"
  WriteRegStr HKCU "${KEY}" "DisplayName" "${APP}"
  WriteRegStr HKCU "${KEY}" "DisplayIcon" "$INSTDIR\runtime\LinkDesk.ico"
  WriteRegStr HKCU "${KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegDWORD HKCU "${KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${KEY}" "NoRepair" 1
  Goto install_done
install_failed:
  MessageBox MB_OK|MB_ICONSTOP "无法写入 $0。安装未完成。" /SD IDOK
  SetErrorLevel 2
  Abort
install_done:
!endif
SectionEnd
!ifndef DELTA
Section "创建桌面快捷方式"
  !insertmacro AppShortcut "$DESKTOP\VR LinkDesk.lnk"
SectionEnd
!endif
Section "Uninstall"
  DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "PicoForge.VRLinkDesk"
  Delete "$SMPROGRAMS\VR LinkDesk.lnk"
  Delete "$DESKTOP\VR LinkDesk.lnk"
  !include "${MANIFEST}"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
  DeleteRegKey HKCU "${KEY}"
SectionEnd
