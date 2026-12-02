; 사용자가 선택한 설치 언어로 안내를 표시한다. 다른 설치 언어는 영어를 사용한다.
!macro CmbCleanupText result korean chinese english
  ${If} $LANGUAGE == ${LANG_KOREAN}
    StrCpy ${result} "${korean}"
  ${ElseIf} $LANGUAGE == ${LANG_SIMPCHINESE}
  ${OrIf} $LANGUAGE == ${LANG_TRADCHINESE}
    StrCpy ${result} "${chinese}"
  ${Else}
    StrCpy ${result} "${english}"
  ${EndIf}
!macroend

!macro customUnInit
  Call un.CmbSetCleanupLabel
!macroend

!macro customUnInstallSection
  Var CmbDataCleanupSafe
  Var CmbCleanupMessage

  Function un.CmbCheckDataDirectory
    Exch $R0
    Push $R1
    Push $R2
    Push $R3
    System::Call 'kernel32::GetFileAttributesW(w "$R0") i.s'
    Pop $R3
    ${if} $R3 == -1
      StrCpy $CmbDataCleanupSafe 0
    ${else}
      IntOp $R1 $R3 & 0x400
      ${if} $R1 != 0
        StrCpy $CmbDataCleanupSafe 0
      ${else}
        IntOp $R3 $R3 & 0x10
        ${if} $R3 != 0
          ClearErrors
          FindFirst $R1 $R2 "$R0\*.*"
          ${if} ${Errors}
            StrCpy $CmbDataCleanupSafe 0
          ${else}
            ${do}
              ${if} $R2 != "."
              ${andIf} $R2 != ".."
                ${if} $R2 == "claude-accounts"
                  StrCpy $CmbDataCleanupSafe 0
                ${else}
                  Push "$R0\$R2"
                  Call un.CmbCheckDataDirectory
                ${endif}
              ${endif}
              ${if} $CmbDataCleanupSafe == 0
                ${exitDo}
              ${endif}
              FindNext $R1 $R2
            ${loopUntil} ${Errors}
            FindClose $R1
          ${endif}
        ${endif}
      ${endif}
    ${endif}
    Pop $R3
    Pop $R2
    Pop $R1
    Pop $R0
  FunctionEnd

  Section /o "un.Clear gateway settings and cache" SEC_REMOVE_CMB_DATA
    ${ifNot} ${isUpdated}
      StrCpy $0 "$APPDATA\codex-mobile-bridge-desktop"
      ${if} ${FileExists} "$0\gateway\gateway-control.json"
        !insertmacro CmbCleanupText $CmbCleanupMessage "게이트웨이 실행 기록이 남아 있어 설정 폴더를 보관했습니다. 게이트웨이를 중지한 뒤 다시 정리하세요." "网关尚有运行控制记录。为保护当前连接与资料，已保留设置目录；请先停止网关后再清理。" "The gateway still has an active control record. Stop the gateway before clearing its settings."
        MessageBox MB_OK|MB_ICONEXCLAMATION "$CmbCleanupMessage"
        Goto un_skip_cmb_data
      ${endif}
      ${if} $APPDATA != ""
        ${if} $0 != "$APPDATA"
          System::Call 'kernel32::GetFileAttributesW(w "$0") i.r1'
          ${if} $1 != -1
            IntOp $2 $1 & 0x10
            ${if} $2 != 0
              IntOp $2 $1 & 0x400
              ${if} $2 == 0
                StrCpy $CmbDataCleanupSafe 1
                Push "$0"
                Call un.CmbCheckDataDirectory
                ${if} $CmbDataCleanupSafe == 1
                  !insertmacro CmbCleanupText $CmbCleanupMessage "다음 폴더에서 Codex Mobile Bridge의 로컬 설정과 캐시를 삭제합니다.$\r$\n$0$\r$\nCodex와 다른 에이전트의 계정, 채팅, 설정은 유지됩니다. 계속할까요?" "仅删除 Codex Mobile Bridge 自己的本机设置与缓存：$\r$\n$0$\r$\nCodex 和其他 Agent 的账号、会话及配置不会删除。确认继续？" "Delete the local Codex Mobile Bridge settings and cache at:$\r$\n$0$\r$\nAccounts, chats and settings for Codex and other agents will be kept. Continue?"
                  MessageBox MB_YESNO|MB_ICONEXCLAMATION "$CmbCleanupMessage" IDNO un_skip_cmb_data
                  RMDir /r "$0"
                ${else}
                  !insertmacro CmbCleanupText $CmbCleanupMessage "게이트웨이 폴더를 보관했습니다. 앱 계정 정보나 폴더 링크, 확인할 수 없는 항목이 있습니다. 게이트웨이 파일인지 확인한 항목만 직접 삭제하세요." "网关目录含有客户端账号资料、目录链接或无法核验的项目。为保护 Agent 数据，已保留该目录，请仅手动清理确认属于网关的文件。" "The gateway folder contains account data, directory links or items that could not be verified. It was kept. Only remove files you know belong to the gateway."
                  MessageBox MB_OK|MB_ICONEXCLAMATION "$CmbCleanupMessage"
                ${endif}
              ${else}
                !insertmacro CmbCleanupText $CmbCleanupMessage "게이트웨이 데이터 폴더가 다른 경로를 가리켜 삭제하지 않았습니다." "网关数据目录是重解析路径。为保护其他应用数据，未删除该目录。" "The gateway data folder is a reparse point and was kept to protect other apps’ data."
                MessageBox MB_OK|MB_ICONEXCLAMATION "$CmbCleanupMessage"
              ${endif}
            ${endif}
          ${endif}
        ${endif}
      ${endif}
    ${endIf}
un_skip_cmb_data:
  SectionEnd

  Function un.CmbSetCleanupLabel
    !insertmacro CmbCleanupText $CmbCleanupMessage "게이트웨이 설정 및 캐시 삭제" "清理网关设置与缓存" "Clear gateway settings and cache"
    SectionSetText ${SEC_REMOVE_CMB_DATA} "$CmbCleanupMessage"
  FunctionEnd
!macroend
