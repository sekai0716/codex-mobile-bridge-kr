# 메시지 관리 / Message management

채팅“더 → 메시지 관리”보낼 큐와 확인되지 않은 기록을 봅니다. 대기 중인 기록이 있는 경우 입력 영역 위에 포털도 제공됩니다.。Web、Android 및 iOS 동일한 페이지 사용。

- **순서를 조정하세요**：메시지의 왼쪽 핸들을 드래그하거나“위로 이동 / 아래로 이동”。아직 전송되지 않았으며 게이트웨이에 보관된 메시지만 정렬할 수 있습니다. 순서는 게이트웨이에 저장되고 후속 전송은 이 순서대로 수행됩니다.。
- **철회하다**：보류 중인 대기열에서 제거되었습니다. 이미 클라이언트에 전달된 메시지는 이 작업으로 취소할 수 없습니다.。
- **편집하다**：독립적인 편집 영역에서 텍스트를 수정하고 저장 후 원래 대기열 위치와 원본 첨부 파일을 유지합니다. 채팅 입력 상자의 원본 초안, 인용문, 첨부 파일은 변경되지 않습니다. 메시지가 전송되면 수정할 수 없으며 편집된 내용은 그대로 유지됩니다.。
- **확인되지 않은 기록**：대화 진입 시 원본 버튼을 눌러 전송하세요. ID 결과를 확인하세요. 확인된 기록은 기존 클라이언트에 의해 차단 해제될 수 있습니다. 결과를 알 수 없거나 찾을 수 없는 경우 보관됩니다. 채팅 기록을 확인한 후 해당 기록을 명시적으로 무시할 수 있습니다. 이 작업은 채팅 메시지를 실행 취소하거나 다시 보내거나 삭제하지 않습니다.。
- **연결 끊김 및 여러 페이지**：실행 취소, 정렬 또는 편집 내용 저장은 결과가 명확하지 않은 경우 자동으로 다시 시도되지 않습니다. 다른 페이지에서 대기열이나 레코드가 수정되면 계속하기 전에 새로 고치거나 다시 엽니다.。

断开连接时，仍可编辑草稿、收起输入框、调整工具栏，以及查看本机上次同步的上下文用量、模型和额度。点击「存入待发」后，这条消息会出现在输入区上方。交给网关之前可编辑或撤回，也可以继续写下一条草稿。手机重新打开后会恢复两者。重新连到同一网关、原账号的会话可以发送时，页面按顺序投递待发消息。回执中断时，页面会显示「发送结果待确认」，并使用原消息编号核对。尚未选择「存入待发」的草稿会留在输入框。

网关明确拒绝、尚未发送的消息可在卡片上编辑或移除。保存编辑会在原排队位置重新待发，并保留附件和 Skill；其他待发消息和输入框草稿不变。发送结果未知时继续核对，不会因为查不到回执而自动重发。

Codex Desktop、本机 CLI、SSH CLI 和 WSL 的网关队列支持管理。Claude / DSH 已交给原生客户端的队列仍由原生客户端管理；页面会说明限制，不提供无效的排序。当前设备保存的未确认记录可以单独处理。

在本机 Codex App 选择“完成后发送”的消息会单独显示在“Codex 中待发送”。打开消息管理时会自动刷新，它们继续由 Codex 发送，编辑、排序和撤回请在电脑端操作。

旧版 Android App 请在原电脑连接中选择“更多 → 刷新页面”，再打开会话；只切回前台可能仍在使用旧页面。它只核对该电脑、账号、接入及会话的记录，不会清空其他草稿，也不会自动发送。

## English

Open **More → Message management** in a chat. A shortcut also appears above the composer when records need attention. Web, Android and iOS share this page.

- Drag a queued message by its handle, or use **Move up / Move down**. The gateway persists the order and uses it for dispatch.
- **Withdraw** removes an unsent message. It cannot undo a message already handed to the client.
- **Edit** changes a queued message in place, keeping its position and attachments. The separate editor preserves your chat draft and quotes. If dispatch has started, the edit is kept but cannot be applied.
- Old unconfirmed records are checked against their original submission IDs. Unknown or missing results remain visible for explicit dismissal; dismissal never resends or deletes chat messages.
- Ambiguous operations are not retried automatically. Conflicts between pages require refreshing or reopening the manager.

While disconnected, you can edit your draft, collapse the composer, rearrange its tools, and view the last synced context usage, models, and quota. Choose **Save to outbox** to keep a message on this device. You can edit or withdraw it before handoff and start another draft. Both survive reopening the mobile app. When the same gateway and session account are available to send, the app delivers pending messages in order. If a delivery receipt is interrupted, the app checks the original message ID. Text left in the composer stays a draft.

Messages explicitly rejected before sending can be edited or removed from their cards. Saving an edit returns the message to its original queue position, keeping its attachments and Skills. Other pending messages and your composer draft stay intact. Unknown results remain under receipt verification; a missing receipt never triggers an automatic resend.

Gateway-owned Codex Desktop, local CLI, SSH CLI and WSL queues are supported. Claude / DSH native queues remain managed by their native clients; unsupported actions are not offered. Device-local unconfirmed records can still be managed.

Messages queued in the local Codex App appear under **Queued in Codex** and refresh while Message management is open. Codex remains responsible for sending them. Use the desktop app to edit, reorder, or withdraw them.

In older Android apps, choose **More → Refresh page** in the existing computer connection, then reopen the chat. Returning to the foreground alone may keep the old page running. No app reinstall or automatic resend is required.
