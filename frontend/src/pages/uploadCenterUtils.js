// 「上传到下游」统一入口的工具函数。
//
// 背景：原先 Sub2API 与 ChatGPT2API 各有一套上传按钮、弹窗、进度轮询与结果模板
// （Accounts.jsx 里合计 19 个上传态 + 6 个 handler + 4 个 memo + 2 个 Body 组件）。
// 两份「可上传账号选择器」是字节级等价的拷贝，两个 job 快照字段也完全同构，
// 因此把可共享的判定与请求构造集中到这里，UI 侧只保留一个弹窗。
//
// 本模块是**纯函数**：不 import React、不发请求，便于 node --test 直接跑。
// ⚠ 相对 import 必须带 .js 扩展名：node --test 跑的是原生 ESM，无扩展名会
//   ERR_MODULE_NOT_FOUND（Vite 两种都认，所以带扩展名对两边都安全）。
import { buildSub2APIUploadRequest } from "./sub2apiUtils.js";
import { buildChatGPT2APIUploadRequest } from "./chatgpt2apiUtils.js";

// 目标元数据：顺序即 UI 展示顺序，也是结果卡的排列顺序。
// supportsGroups 决定是否渲染 Sub2API 的分组/并发配置区。
export const UPLOAD_TARGETS = [
  { key: "sub2api", label: "Sub2API", supportsGroups: true },
  { key: "chatgpt2api", label: "ChatGPT2API", supportsGroups: false },
];

export const UPLOAD_TARGET_KEYS = UPLOAD_TARGETS.map((target) => target.key);

// 归一化目标勾选：去重 + 按固定顺序排列。
// 必须固定顺序，否则 Set 的迭代序会随用户勾选先后变化，
// 导致请求发起顺序、结果卡顺序与测试断言一起漂移。
export function normalizeTargetKeys(value) {
  const picked = new Set(Array.isArray(value) ? value : []);
  return UPLOAD_TARGET_KEYS.filter((key) => picked.has(key));
}

// 原 selectSub2APIUploadableIds / selectChatGPT2APIUploadableIds 的唯一实现。
// 语义：只保留「账号存在且有 access token」的 id；账号存在但无 AT 的进 skipped
// （用于提示「缺少 AT 跳过 N 个」）；不存在的 id 也进 skipped，但不重复计数。
export function selectUploadableIds(accounts = [], selectedIds = []) {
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

// 按目标构造请求体。两个下游的请求形状不同：
//   Sub2API     → ids + group_ids + concurrency + 可选 flag
//   ChatGPT2API → ids + 可选 flag（单实例账号池，无分组/并发维度）
export function buildUploadRequest(target, ids, cfg = {}) {
  if (target === "sub2api") {
    return buildSub2APIUploadRequest(ids, cfg.groupIds, cfg.concurrency, cfg.options);
  }
  if (target === "chatgpt2api") {
    return buildChatGPT2APIUploadRequest(ids, cfg.options);
  }
  throw new Error(`未知上传目标: ${target}`);
}

// 提交前的校验：返回人可读的阻塞原因数组，空数组表示可以提交。
// 注意「只勾 ChatGPT2API」时不得因缺分组而阻塞——分组只属于 Sub2API。
export function validateUploadConfig({ targets = [], uploadableCount = 0, groupIds = [] } = {}) {
  const errors = [];
  if (!targets.length) errors.push("请至少选择一个上传目标");
  if (!uploadableCount) errors.push("所选账号缺少 access token，无法上传");
  if (targets.includes("sub2api") && !groupIds.length) {
    errors.push("请为 Sub2API 指定至少一个有效分组 ID");
  }
  return errors;
}

// 「重新上传」的重试范围：只重试失败的目标。
// 若全部成功则回退成「全部再传一次」，否则用户点重新上传会什么都没发生。
export function retryTargets(perTarget, targets) {
  if (!perTarget) return targets;
  const failed = targets.filter((target) => perTarget[target]?.status !== "success");
  return failed.length ? failed : targets;
}

// 汇总各目标结果，产出 toast 文案与等级。
// perTarget: { sub2api: { status, result?, error? }, chatgpt2api: {...} }
export function aggregateUploadOutcome(perTarget, targets) {
  const ok = [];
  const bad = [];
  for (const target of targets) {
    const entry = perTarget?.[target];
    if (!entry) continue;
    if (entry.status === "success") ok.push({ target, result: entry.result });
    else bad.push({ target, error: entry.error || "未知错误" });
  }
  const parts = [
    ...ok.map((item) => `${item.target} ${item.result?.success ?? 0}/${item.result?.failed ?? 0}`),
    ...bad.map((item) => `${item.target} 失败`),
  ];
  return {
    ok,
    bad,
    level: bad.length ? (ok.length ? "warning" : "error") : "success",
    message: parts.length ? `上传完成：${parts.join(" · ")}` : "未执行任何上传",
  };
}