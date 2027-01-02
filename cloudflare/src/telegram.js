export async function telegramApi(env, method, payload) {
  const token = String(env.TELEGRAM_BOT_TOKEN || "");
  if (!token) return { ok: false, description: "TELEGRAM_BOT_TOKEN 未配置" };
  try {
    const response = await fetch(`https://api.telegram.org/bot${token}/${method}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => null);
    if (response.ok && data) return data;
    return { ok: false, description: data?.description || `Telegram HTTP ${response.status}` };
  } catch {
    return { ok: false, description: "Telegram 连接失败" };
  }
}

// 按 UTF-16 长度限制分段，边界遇到 emoji 时保留完整的代理对。
function* chunks(text) {
  for (let start = 0; start < text.length;) {
    let end = Math.min(start + 3900, text.length);
    if (end < text.length && /[\ud800-\udbff]/.test(text[end - 1])) end--;
    yield text.slice(start, end);
    start = end;
  }
}

export async function sendTelegramMessage(env, chatId, text, options = {}) {
  if (!chatId || !text) return 0;
  const { messageId, progress, replyMarkup } = options;
  let firstMessageId = 0;
  let first = true;
  for (const chunk of chunks(String(text))) {
    const payload = { chat_id: chatId, text: chunk, disable_web_page_preview: true };
    if (first && messageId) {
      const edited = await telegramApi(env, "editMessageText", { ...payload, message_id: messageId });
      // 进度只刷新占位消息。最终回复编辑失败时，改发新消息。
      if (progress) return edited.ok ? messageId : 0;
      if (edited.ok) {
        firstMessageId = messageId;
        first = false;
        continue;
      }
    }
    if (first && replyMarkup) payload.reply_markup = replyMarkup;
    const result = await telegramApi(env, "sendMessage", payload);
    if (!result.ok) break;
    if (first) firstMessageId = Number(result.result?.message_id || 0);
    first = false;
  }
  return firstMessageId;
}
