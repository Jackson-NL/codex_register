// ChatGPT2API（gptGrok2api）上传相关的前端工具函数。
// 结构对齐 sub2apiUtils.js，但无分组/并发维度（远端为单实例账号池）。

export function buildChatGPT2APIUploadRequest(ids, options = {}) {
  const request = {
    ids: ids.map(Number).filter((id) => Number.isInteger(id) && id > 0),
  };
  if (options.onlyNotUploaded) request.only_not_uploaded = true;
  if (options.includeTokenError) request.include_token_error = true;
  return request;
}

export function normalizeChatGPT2APIUploadJob(job) {
  const source = job && typeof job === "object" ? job : {};
  const total = Math.max(0, Number(source.total) || 0);
  const processed = Math.min(total, Math.max(0, Number(source.processed) || 0));
  return {
    status: source.status || "pending",
    total,
    processed,
    success: Math.max(0, Number(source.success) || 0),
    failed: Math.max(0, Number(source.failed) || 0),
    progress: total > 0 ? Math.round((processed / total) * 100) : source.status === "completed" ? 100 : 0,
    current_account_id: source.current_account_id ?? null,
    current_email: String(source.current_email || ""),
    error: String(source.error || ""),
    result: source.result && typeof source.result === "object" ? source.result : null,
  };
}

export function selectChatGPT2APIUploadableIds(accounts = [], selectedIds = []) {
  const byId = new Map((accounts || []).map((account) => [Number(account.id), account]));
  const ids = [];
  const skipped = [];
  for (const rawId of selectedIds || []) {
    const id = Number(rawId);
    if (!Number.isInteger(id) || id <= 0) continue;
    const account = byId.get(id);
    if (account?.has_access_token) ids.push(id);
    else skipped.push(id);
  }
  return { ids, skipped };
}

// ============================================================
// ChatGPT2API 上传状态（本地持久化）归一化
// ============================================================

export const CHATGPT2API_UPLOAD_STATUS_META = {
  not_uploaded: { label: "未同步", short: "未同步", color: "neutral" },
  uploaded: { label: "已上传", short: "已上传", color: "success" },
  up_to_date: { label: "已是最新", short: "最新", color: "success" },
  replaced: { label: "已替换更新", short: "已替换", color: "info" },
  token_error: { label: "No access token", short: "无 token", color: "danger" },
  error: { label: "上传异常", short: "异常", color: "danger" },
};

// 账号列表过滤器用的三态归类：同步过 / 未同步 / 异常。
export function chatgpt2apiStatusBucket(status) {
  if (["uploaded", "up_to_date", "replaced"].includes(status)) return "synced";
  if (status === "token_error" || status === "error") return "error";
  return "not_uploaded";
}

export function normalizeChatGPT2APIUploadSummary(summary) {
  if (!summary || typeof summary !== "object") {
    return {
      status: "not_uploaded",
      last_error: "",
      token_preview: "",
      uploaded_at: null,
    };
  }
  return {
    status: summary.status || "not_uploaded",
    last_error: String(summary.last_error || ""),
    token_preview: String(summary.token_preview || ""),
    uploaded_at: summary.uploaded_at || null,
  };
}

export function classifyChatGPT2APIUploadSelection(accounts = [], selectedIds = [], summaryByAccountId = {}) {
  const byId = new Map((accounts || []).map((account) => [Number(account.id), account]));
  const counts = { notUploaded: 0, synced: 0, error: 0, unknown: 0, tokenIncomplete: 0 };
  for (const rawId of selectedIds || []) {
    const id = Number(rawId);
    if (!Number.isInteger(id) || id <= 0) continue;
    const account = byId.get(id);
    if (!account) {
      counts.unknown += 1;
      continue;
    }
    if (!account.has_access_token) {
      counts.tokenIncomplete += 1;
      continue;
    }
    const summary = normalizeChatGPT2APIUploadSummary(summaryByAccountId[Number(account.id)]);
    const bucket = chatgpt2apiStatusBucket(summary.status);
    if (bucket === "synced") counts.synced += 1;
    else if (bucket === "error") counts.error += 1;
    else counts.notUploaded += 1;
  }
  return counts;
}
