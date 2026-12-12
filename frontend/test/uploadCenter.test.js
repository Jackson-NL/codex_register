import test from "node:test";
import assert from "node:assert/strict";

import {
  UPLOAD_TARGETS,
  UPLOAD_TARGET_KEYS,
  normalizeTargetKeys,
  selectUploadableIds,
  buildUploadRequest,
  validateUploadConfig,
  retryTargets,
  aggregateUploadOutcome,
} from "../src/pages/uploadCenterUtils.js";

// 用与 sub2api.test.js 相同的账号夹具形状
const accounts = [
  { id: 1, email: "a@b.com", has_access_token: true },
  { id: 2, email: "c@d.com", has_access_token: false },
  { id: 3, email: "e@f.com", has_access_token: true },
];

test("UPLOAD_TARGETS 顺序固定且 key 与派生列表一致", () => {
  assert.deepEqual(UPLOAD_TARGET_KEYS, ["sub2api", "chatgpt2api"]);
  assert.equal(UPLOAD_TARGETS[0].supportsGroups, true);
  assert.equal(UPLOAD_TARGETS[1].supportsGroups, false);
});

test("normalizeTargetKeys 去重并按固定顺序排列（不随勾选顺序漂移）", () => {
  assert.deepEqual(normalizeTargetKeys(["chatgpt2api", "sub2api"]), ["sub2api", "chatgpt2api"]);
  assert.deepEqual(normalizeTargetKeys(["chatgpt2api", "chatgpt2api"]), ["chatgpt2api"]);
  assert.deepEqual(normalizeTargetKeys(["不存在的目标", "sub2api"]), ["sub2api"]);
  assert.deepEqual(normalizeTargetKeys(undefined), []);
  assert.deepEqual(normalizeTargetKeys("sub2api"), []); // 非数组一律当空
});

test("selectUploadableIds 与旧的两份同构实现行为一致", () => {
  const selected = [1, 2, 3, 404, "x", 0, -1, 2.5];
  const { ids, skipped } = selectUploadableIds(accounts, selected);
  assert.deepEqual(ids, [1, 3]);
  assert.deepEqual(skipped, [2, 404]); // 只有「存在但无 AT」进 skipped
});

test("buildUploadRequest 对两个目标产出各自的请求体", () => {
  const sub = buildUploadRequest("sub2api", [1, 3], {
    groupIds: ["42", "108"],
    concurrency: 5,
    options: { onlyNotUploaded: true, overwriteExisting: false, includeTokenError: true },
  });
  assert.deepEqual(sub.ids, [1, 3]);
  assert.deepEqual(sub.group_ids, [42, 108]);
  assert.equal(sub.concurrency, 5);
  assert.equal(sub.only_not_uploaded, true);
  assert.equal(sub.overwrite_existing, false);
  assert.equal(sub.include_token_error, true);
  assert.equal("group_ids" in sub, true);

  const gpt = buildUploadRequest("chatgpt2api", [1, 3], {
    options: { onlyNotUploaded: true, includeTokenError: false },
  });
  assert.deepEqual(gpt.ids, [1, 3]);
  assert.equal(gpt.only_not_uploaded, true);
  assert.equal("group_ids" in gpt, false); // 单实例池没有分组维度
  assert.equal("concurrency" in gpt, false);

  assert.throws(() => buildUploadRequest("unknown", [1], {}), /未知上传目标/);
});

test("validateUploadConfig 逐条给出人可读的阻塞原因", () => {
  assert.deepEqual(validateUploadConfig({ targets: [], uploadableCount: 0, groupIds: [] }), [
    "请至少选择一个上传目标",
    "所选账号缺少 access token，无法上传",
  ]);
  assert.deepEqual(
    validateUploadConfig({ targets: ["sub2api"], uploadableCount: 3, groupIds: [] }),
    ["请为 Sub2API 指定至少一个有效分组 ID"],
  );
  // 只勾 ChatGPT2API 时不得因缺分组而阻塞
  assert.deepEqual(
    validateUploadConfig({ targets: ["chatgpt2api"], uploadableCount: 3, groupIds: [] }),
    [],
  );
});

test("retryTargets 只重试失败目标；全成功时回退为全部重传", () => {
  const perTarget = { sub2api: { status: "success" }, chatgpt2api: { status: "failed" } };
  assert.deepEqual(retryTargets(perTarget, ["sub2api", "chatgpt2api"]), ["chatgpt2api"]);

  const allOk = { sub2api: { status: "success" }, chatgpt2api: { status: "success" } };
  assert.deepEqual(retryTargets(allOk, ["sub2api", "chatgpt2api"]), ["sub2api", "chatgpt2api"]);

  assert.deepEqual(retryTargets(null, ["sub2api"]), ["sub2api"]);
});

test("aggregateUploadOutcome 汇总成功/失败并给出 toast 等级", () => {
  const ok = aggregateUploadOutcome(
    {
      sub2api: { status: "success", result: { success: 12, failed: 0 } },
      chatgpt2api: { status: "success", result: { success: 9, failed: 1 } },
    },
    ["sub2api", "chatgpt2api"],
  );
  assert.equal(ok.level, "success");
  assert.match(ok.message, /sub2api 12\/0/);
  assert.match(ok.message, /chatgpt2api 9\/1/);

  const mixed = aggregateUploadOutcome(
    {
      sub2api: { status: "success", result: { success: 3, failed: 0 } },
      chatgpt2api: { status: "failed", error: "network" },
    },
    ["sub2api", "chatgpt2api"],
  );
  assert.equal(mixed.level, "warning");
  assert.equal(mixed.bad.length, 1);
  assert.equal(mixed.bad[0].target, "chatgpt2api");

  const allBad = aggregateUploadOutcome(
    { sub2api: { status: "failed", error: "boom" }, chatgpt2api: { status: "failed", error: "boom" } },
    ["sub2api", "chatgpt2api"],
  );
  assert.equal(allBad.level, "error");

  assert.equal(aggregateUploadOutcome(null, ["sub2api"]).message, "未执行任何上传");
});
