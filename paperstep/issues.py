"""One browser-safe error envelope. Never copy provider payloads, paths or unknown keys."""


class Issue(ValueError):
    def __init__(self, code, message, action, *, retryable=True, transient=False):
        super().__init__(message)
        self.code, self.action = code, action
        self.retryable, self.transient = retryable, transient


def failure(exc, stage, *, page=None, step=None, attempts=1):
    import openai
    if isinstance(exc, Issue):
        issue = exc
    elif stage in ('PDF', '上傳'):
        if isinstance(exc, TimeoutError):
            issue = Issue('PDF_TIMEOUT', 'PDF 工具處理逾時，未送出', '請稍後再試', transient=True)
        else:
            issue = Issue('PDF_LOCAL', '本機文件處理失敗，未送出', '確認 PDF 有文字層、工具可用及暫存空間足夠')
    elif isinstance(exc, (TimeoutError, openai.APITimeoutError)):
        issue = Issue('API_TIMEOUT', '模型逾時，仍可能計費', '確認服務狀態後再試', transient=True)
    elif isinstance(exc, openai.APIConnectionError):
        issue = Issue('API_CONNECTION', '無法連線', '確認服務網址與網路後再試', transient=True)
    elif isinstance(exc, openai.APIStatusError):
        status = exc.status_code
        temporary = status in (408, 409, 429) or 500 <= status < 600
        action = '請稍後再試並檢查服務額度' if temporary else '請確認授權、模型、網址及輸入上限，修改設定後重啟'
        issue = Issue(f'HTTP_{status}', f'服務回報 HTTP {status}', action, retryable=temporary, transient=temporary)
    else:
        issue = Issue('MODEL_RESPONSE', '無法處理服務回覆', '請檢查模型與服務相容性')
    retryable = issue.retryable and attempts < 3
    action = '已達三次上限，請保留成功結果並檢查設定' if attempts >= 3 else issue.action
    return dict(stage=stage, page=page, step=step, code=issue.code, message=str(issue),
                action=action, retryable=retryable, transient=issue.transient)
