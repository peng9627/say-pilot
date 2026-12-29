const MAX_ATTACHMENT_COUNT = 10;
const MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024;
const MAX_ATTACHMENT_TOTAL_BYTES = 20 * 1024 * 1024;
const MAX_FILENAME_CHARS = 120;
const ALLOWED_EXTENSIONS = new Set([
  ".bmp", ".c", ".cpp", ".csv", ".gif", ".go", ".heic", ".jpeg", ".jpg",
  ".js", ".jsx", ".json", ".md", ".pdf", ".png", ".py", ".rs", ".text",
  ".ts", ".tsx", ".txt", ".webp", ".yaml", ".yml",
]);
const IMAGE_EXTENSIONS = new Set([".bmp", ".gif", ".heic", ".jpeg", ".jpg", ".png", ".webp"]);
const TEXT_EXTENSIONS = new Set([
  ".c", ".cpp", ".csv", ".go", ".js", ".jsx", ".json", ".md", ".py", ".rs",
  ".text", ".ts", ".tsx", ".txt", ".yaml", ".yml",
]);

function filename(value) {
  let result = String(value || "").replaceAll("\\", "/").split("/").pop() || "";
  result = [...result].filter((char) => char >= " " && char !== "\x7f").join("").trim();
  if (!result || result === "." || result === "..") return "";
  if (result.length > MAX_FILENAME_CHARS) {
    const dot = result.lastIndexOf(".");
    const suffix = dot > 0 ? result.slice(dot) : "";
    result = result.slice(0, MAX_FILENAME_CHARS - suffix.length).trimEnd() + suffix;
  }
  return result;
}

function kindFor(name, mime) {
  const lower = String(name || "").toLowerCase();
  const dot = lower.lastIndexOf(".");
  const extension = dot >= 0 ? lower.slice(dot) : "";
  if (String(mime || "").startsWith("image/") || IMAGE_EXTENSIONS.has(extension)) return "image";
  if (String(mime || "") === "application/pdf" || extension === ".pdf") return "pdf";
  if (String(mime || "").startsWith("text/") || TEXT_EXTENSIONS.has(extension)) return "text";
  return "file";
}

function decodeBase64(raw, fallbackMime) {
  let value = String(raw || "");
  let mime = String(fallbackMime || "application/octet-stream").trim().toLowerCase().slice(0, 120);
  const match = value.match(/^data:([^;,]*)(;base64)?,([\s\S]*)$/i);
  if (match) {
    if (!match[2]) return null;
    mime = String(match[1] || mime).trim().toLowerCase().slice(0, 120);
    value = match[3];
  }
  value = value.replace(/\s+/g, "");
  if (!value) return null;
  try {
    const binary = atob(value);
    const bytes = new Uint8Array(binary.length);
    for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
    return { mime, bytes };
  } catch {
    return null;
  }
}

function error(code, message) {
  return { ok: false, error: code, message };
}

export function validateAttachments(items) {
  if (!Array.isArray(items) || !items.length) return { ok: true, attachments: [] };
  if (items.length > MAX_ATTACHMENT_COUNT) return error("TOO_MANY_ATTACHMENTS", `最多一次发送 ${MAX_ATTACHMENT_COUNT} 个附件`);
  const output = [];
  let total = 0;
  for (const item of items) {
    if (!item || typeof item !== "object") return error("INVALID_ATTACHMENT", "附件格式不正确");
    const name = filename(item.name);
    const extension = name.slice(name.lastIndexOf(".")).toLowerCase();
    if (!name || !ALLOWED_EXTENSIONS.has(extension)) return error("ATTACHMENT_TYPE_NOT_ALLOWED", `不支持发送这种文件：${name || "附件"}`);
    const decoded = decodeBase64(item.data, item.mime);
    if (!decoded || !decoded.bytes.length) return error("INVALID_ATTACHMENT_DATA", `附件内容无效：${name}`);
    if (decoded.bytes.length > MAX_ATTACHMENT_BYTES) return error("ATTACHMENT_TOO_LARGE", `单个附件不能超过 8 MB：${name}`);
    total += decoded.bytes.length;
    if (total > MAX_ATTACHMENT_TOTAL_BYTES) return error("ATTACHMENTS_TOO_LARGE", "附件总大小不能超过 20 MB");
    output.push({
      name,
      mime: decoded.mime,
      size: decoded.bytes.length,
      kind: kindFor(name, decoded.mime),
      data: String(item.data || ""),
    });
  }
  return { ok: true, attachments: output };
}

export function publicMetadata(items) {
  return (Array.isArray(items) ? items : []).slice(0, MAX_ATTACHMENT_COUNT).map((item) => ({
    id: String(item?.id || "").slice(0, 48),
    name: filename(item?.name),
    mime: String(item?.mime || "application/octet-stream").slice(0, 120),
    size: Math.max(0, Number(item?.size || 0)),
    kind: ["image", "text", "pdf", "file"].includes(String(item?.kind || "")) ? String(item.kind) : kindFor(item?.name, item?.mime),
  })).filter((item) => item.id && item.name);
}

export { ALLOWED_EXTENSIONS, MAX_ATTACHMENT_BYTES, MAX_ATTACHMENT_COUNT, MAX_ATTACHMENT_TOTAL_BYTES };
