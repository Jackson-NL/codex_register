// 「上传到下游」统一弹窗：一个入口，同时分发到 Sub2API / ChatGPT2API。
//
// 合并动机（2026-11-16）：原先两个按钮 → 两个弹窗 → 两套进度轮询 → 两套结果模板，
// 且两份「可上传账号选择器」是字节级拷贝。这里把「选目标 → 配置 → 并行上传 → 分别看结果」
// 收进一个弹窗；两个下游是不同远端服务，互不共享配额，因此**并行**发起、失败互相隔离。
//
// 状态归属：全部内部持有（父组件只传 open / accounts / selectedIds / settings / toast / onUploaded），
// 这样 Accounts.jsx 不必再维护 19 个上传态。
import { useEffect, useMemo, useRef, useState } from "react";
import { Upload, RefreshCw, AlertTriangle, CheckCircle2, XCircle } from "lucide-react";
import { Modal, Button, Badge, Input, Confirm } from "../components/ui";
import { api } from "../api";
import {
  classifySub2APIUploadSelection,
  normalizeSub2APIGroupIds,
  normalizeSub2APIGroups,
  normalizeSub2APIUploadJob,
} from "./sub2apiUtils";
import {
  classifyChatGPT2APIUploadSelection,
  normalizeChatGPT2APIUploadJob,
} from "./chatgpt2apiUtils";
import {
  UPLOAD_TARGETS,
  buildUploadRequest,
  normalizeTargetKeys,
  retryTargets,
  selectUploadableIds,
  validateUploadConfig,
} from "./uploadCenterUtils";

const POLL_INTERVAL_MS = 750;

/**
 * 统一上传弹窗。
 * JSDoc 显式标注 props：否则 TS 会把 `accounts = []` 推成 `never[]`，
 * 调用方传真实数组时报「not assignable to never[]」（测试文件实测踩到）。
 * @param {{
 *   open: boolean,
 *   onClose: () => void,
 *   accounts?: Array<Record<string, any>>,
 *   selectedIds?: number[],
 *   settings?: Record<string, any> | null,
 *   toast?: (message: string, level?: string) => void,
 *   onUploaded?: () => void,
 * }} props
 */
export default function UploadCenterModal({ open, onClose, accounts = [], selectedIds = [], settings, toast, onUploaded }) {
  const [targets, setTargets] = useState(["sub2api", "chatgpt2api"]);
  const [groups, setGroups] = useState([]);
  const [groupsLoading, setGroupsLoading] = useState(false);
  const [groupsError, setGroupsError] = useState("");
  const [groupIdsInput, setGroupIdsInput] = useState("");
  const [concurrency, setConcurrency] = useState(3);
  const [options, setOptions] = useState({ onlyNotUploaded: false, overwriteExisting: true, includeTokenError: false });
  const [status, setStatus] = useState("idle"); // idle | running | settled
  const [perTarget, setPerTarget] = useState({});
  const [confirmClose, setConfirmClose] = useState(false);
  const selectionDirty = useRef(false);
  // 弹窗是否仍挂载。
  // ⚠ 这里不能写成 `useEffect(() => () => { mounted.current = false; }, [])`：
  //   main.tsx 开了 React.StrictMode，dev 下 effect 会 mount → cleanup → mount 跑两遍，
  //   于是 cleanup 把 ref 永久置 false，而第二次 mount 没有任何地方把它改回 true。
  //   后果：任一目标只要进入 while 轮询（job 需要 >750ms），就会命中
  //   `if (!mounted.current)` 直接判 failed（"已离开页面"）—— ChatGPT2API 上传必挂。
  // 正确写法：在 effect 体内先置 true，cleanup 只负责卸载。
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  // 每次打开重置：目标全选、清结果、按 settings 预填分组
  useEffect(() => {
    if (!open) return;
    setTargets(["sub2api", "chatgpt2api"]);
    setStatus("idle");
    setPerTarget({});
    setConcurrency(3);
    setOptions({ onlyNotUploaded: false, overwriteExisting: true, includeTokenError: false });
    selectionDirty.current = false;
    const configured = normalizeSub2APIGroupIds(settings?.sub2api_group_ids);
    setGroupIdsInput(configured.join(", "));
  }, [open, settings]);

  const sub2apiSelected = targets.includes("sub2api");

  // 只有勾了 Sub2API 才拉分组，避免「只传 ChatGPT2API」时白打一次上游请求
  useEffect(() => {
    if (!open || !sub2apiSelected) return undefined;
    let alive = true;
    setGroupsLoading(true);
    setGroupsError("");
    api.sub2api.groups()
      .then((payload) => {
        if (!alive) return;
        const list = normalizeSub2APIGroups(payload);
        setGroups(list);
        if (!selectionDirty.current) {
          setGroupIdsInput((current) => current || (list[0] ? String(list[0].id) : ""));
        }
      })
      .catch((err) => { if (alive) setGroupsError(err?.message || "Sub2API 分组加载失败"); })
      .finally(() => { if (alive) setGroupsLoading(false); });
    return () => { alive = false; };
  }, [open, sub2apiSelected]);

  const { ids: uploadableIds, skipped } = useMemo(
    () => selectUploadableIds(accounts, selectedIds),
    [accounts, selectedIds],
  );
  const activeGroupIds = useMemo(() => normalizeSub2APIGroupIds(groupIdsInput), [groupIdsInput]);

  const sub2apiCounts = useMemo(() => {
    const map = {};
    for (const a of accounts) map[Number(a.id)] = a.sub2api_upload_summary;
    return classifySub2APIUploadSelection(accounts, selectedIds, map);
  }, [accounts, selectedIds]);
  const chatgpt2apiCounts = useMemo(() => {
    const map = {};
    for (const a of accounts) map[Number(a.id)] = a.chatgpt2api_upload_summary;
    return classifyChatGPT2APIUploadSelection(accounts, selectedIds, map);
  }, [accounts, selectedIds]);

  const errors = validateUploadConfig({ targets, uploadableCount: uploadableIds.length, groupIds: activeGroupIds });
  const canSubmit = status !== "running" && errors.length === 0;
  const running = status === "running";

  const toggleTarget = (key) => {
    if (running) return;
    setTargets((current) => normalizeTargetKeys(
      current.includes(key) ? current.filter((k) => k !== key) : [...current, key],
    ));
  };
  const setOption = (key, value) => setOptions((o) => ({ ...o, [key]: value }));

  // 跑单个目标：建 job → 轮询 → 校验 completed。失败只记在自己的槽位里，不影响其它目标。
  const runTarget = async (target) => {
    const request = buildUploadRequest(target, uploadableIds, {
      groupIds: activeGroupIds,
      concurrency,
      options,
    });
    const client = target === "sub2api" ? api.sub2api : api.chatgpt2api;
    const normalize = target === "sub2api" ? normalizeSub2APIUploadJob : normalizeChatGPT2APIUploadJob;
    const label = target === "sub2api" ? "Sub2API" : "ChatGPT2API";

    try {
      setPerTarget((prev) => ({ ...prev, [target]: { status: "running" } }));
      const created = await client.createUploadJob(request);
      let job = normalize(created);
      setPerTarget((prev) => ({ ...prev, [target]: { status: "running", job } }));
      while (job.status === "pending" || job.status === "running") {
        await new Promise((resolve) => setTimeout(resolve, POLL_INTERVAL_MS));
        if (!mounted.current) return { target, status: "failed", error: "已离开页面" };
        job = normalize(await client.uploadJob(created.job_id));
        setPerTarget((prev) => ({ ...prev, [target]: { status: "running", job } }));
      }
      if (job.status !== "completed" || !job.result) {
        throw new Error(job.error || `${label} 上传任务失败`);
      }
      setPerTarget((prev) => ({ ...prev, [target]: { status: "success", job, result: job.result } }));
      return { target, status: "success", result: job.result };
    } catch (err) {
      const message = err?.message || "未知错误";
      setPerTarget((prev) => ({ ...prev, [target]: { status: "failed", error: message } }));
      return { target, status: "failed", error: message };
    }
  };

  const doUpload = async () => {
    if (!canSubmit) return;
    const batch = retryTargets(status === "settled" ? perTarget : null, targets);
    setStatus("running");
    // 无论成败都必须 markSettled：否则 once 失败后 status 停在 running，
    // 结果区（`!running && anyResult`）永不渲染，用户只能看到一个没原因的 toast。
    try {
      // 并行：两个下游是不同远端服务，串行只会让用户多等一倍
      const settled = await Promise.all(batch.map(runTarget));
      setStatus("settled");
      const ok = settled.filter((x) => x.status === "success");
      const bad = settled.filter((x) => x.status === "failed");
      const parts = [
        ...ok.map((x) => `${x.target} ${x.result?.success ?? 0}/${x.result?.failed ?? 0}`),
        // 失败必须带上原因：只写「xxx 失败」时用户无从判断是网络、凭据还是服务端。
        ...bad.map((x) => `${x.target} 失败（${x.error || "原因未知"}）`),
      ];
      toast(
        parts.length ? `上传完成：${parts.join(" · ")}` : "未执行任何上传",
        bad.length ? (ok.length ? "warning" : "error") : "success",
      );
      onUploaded?.();
    } finally {
      setStatus((current) => (current === "running" ? "settled" : current));
    }
  };

  const requestClose = () => {
    if (running) { setConfirmClose(true); return; }
    onClose();
  };

  const anyResult = Object.values(perTarget).some((t) => t?.status === "success" || t?.status === "failed");

  const footer = (
    <>
      <Button variant="secondary" onClick={requestClose} disabled={running}>关闭</Button>
      {anyResult && !running && (
        <Button variant="secondary" icon={<RefreshCw size={13} />} onClick={doUpload}>
          重新上传{Object.values(perTarget).some((t) => t?.status === "failed") ? "（仅失败目标）" : ""}
        </Button>
      )}
      <Button icon={<Upload size={13} />} onClick={doUpload} loading={running} disabled={!canSubmit}
        title={errors[0] || "把所选账号分发到已勾选的下游"}>
        {anyResult ? "再传一次" : "开始上传"}
      </Button>
    </>
  );

  return (
    <>
      <Modal open={open} onClose={requestClose} title="上传到下游" width={600} footer={footer}>
        <div className="space-y-4">
          <div className="rounded-md border border-blue-100 bg-blue-50/60 p-3 text-xs leading-relaxed text-blue-800">
            所选账号可同时分发到多个下游。每个目标**独立建任务、独立报错**：一个失败不影响另一个继续跑完。
            有 access token 的账号即可上传；Sub2API 若同时有 refresh_token / id_token 会保留完整 OAuth 自动续期能力。
          </div>
          <div className="flex items-center justify-between rounded-md bg-slate-50 px-3 py-3 text-[13px] text-slate-600">
            <span>待上传账号</span>
            <div className="flex flex-wrap justify-end gap-2">
              <Badge color={uploadableIds.length ? "info" : "warning"} dot>
                {uploadableIds.length ? `可上传 ${uploadableIds.length} 个` : "无可上传账号"}
              </Badge>
              {skipped.length > 0 && <Badge color="warning" dot>缺少 AT 跳过 {skipped.length} 个</Badge>}
            </div>
          </div>

          {UPLOAD_TARGETS.map((target) => {
            const checked = targets.includes(target.key);
            const busy = running;
            const counts = target.key === "sub2api" ? sub2apiCounts : chatgpt2apiCounts;
            return (
              <div key={target.key} className={`rounded-md border p-3 transition-colors ${checked ? "border-blue-200 bg-blue-50/30" : "border-slate-200"}`}>
                {/* 目标勾选行。
                    ⚠ 这里**不能**用一个 <label> 把配置区一起包住：配置区里含 Input 组件，
                    而 Input 自身渲染 <label>，label 不允许嵌套 label —— 嵌套后复选框的可访问名
                    会被内层表单文案污染（实测变成「Sub2API 已上传 0 未上传 1 异常 0」，
                    且 get_by_label("指定分组 ID") 会同时命中复选框与输入框）。
                    所以只在标题行用小 label 绑定复选框，其余区域用 div。 */}
                <div className="flex items-start gap-2">
                  <input type="checkbox" id={`upload-target-${target.key}`} className="mt-0.5"
                    checked={checked} disabled={busy} onChange={() => toggleTarget(target.key)} />
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <label htmlFor={`upload-target-${target.key}`} className="cursor-pointer text-[13px] font-medium text-slate-700">
                        {target.label}
                      </label>
                      <div className="flex flex-wrap justify-end gap-1.5">
                        <Badge color={counts.synced ?? counts.uploaded ? "success" : "neutral"} dot>
                          已上传 {(counts.synced ?? counts.uploaded) ?? 0}
                        </Badge>
                        <Badge color={counts.notUploaded ? "info" : "neutral"} dot>未上传 {counts.notUploaded}</Badge>
                        <Badge color={counts.error ? "danger" : "neutral"} dot>异常 {counts.error}</Badge>
                        {counts.tokenIncomplete > 0 && <Badge color="warning" dot>缺 AT {counts.tokenIncomplete}</Badge>}
                      </div>
                    </div>
                    <div className="mt-1 text-[11px] leading-relaxed text-slate-500">
                      {target.key === "sub2api"
                        ? "按分组上传：一次可绑多个分组；可设置远端 concurrency。"
                        : "单实例账号池：按 email 定位旧条目，token 已刷新则删旧传新（替换更新），无需配置。"}
                    </div>

                    {checked && target.supportsGroups && (
                      <div className="mt-2.5 space-y-2 border-t border-blue-100 pt-2.5">
                        {groupsLoading && <div className="text-[11px] text-slate-400">正在加载 Sub2API 分组…</div>}
                        {groupsError && (
                          <div className="rounded border border-red-100 bg-red-50 p-2 text-[11px] leading-relaxed text-red-700">
                            {groupsError}。仍可直接输入分组 ID。
                          </div>
                        )}
                        {groups.length > 0 && (
                          <div className="max-h-32 space-y-0.5 overflow-y-auto rounded border border-slate-200 bg-white p-1.5">
                            {groups.map((group) => (
                              <label key={group.id} className="flex cursor-pointer items-center gap-2 rounded px-1.5 py-1 text-[11px] text-slate-700 hover:bg-slate-50">
                                <input type="checkbox" disabled={busy}
                                  checked={activeGroupIds.includes(group.id)}
                                  onChange={() => {
                                    selectionDirty.current = true;
                                    const next = activeGroupIds.includes(group.id)
                                      ? activeGroupIds.filter((id) => id !== group.id)
                                      : [...activeGroupIds, group.id];
                                    setGroupIdsInput(next.join(", "));
                                  }} />
                                <span className="truncate">{group.name}</span>
                                <span className="ml-auto shrink-0 text-slate-400">#{group.id}</span>
                              </label>
                            ))}
                          </div>
                        )}
                        <Input label="指定分组 ID（可填多个）" type="text" value={groupIdsInput} disabled={busy}
                          onChange={(e) => { selectionDirty.current = true; setGroupIdsInput(e.target.value); }}
                          placeholder="例如 42, 43, 108" />
                        <Input label="账号并发数" type="number" min={1} max={20} value={concurrency} disabled={busy}
                          onChange={(e) => setConcurrency(e.target.value)}
                          hint="写入 Sub2API 账号 concurrency 字段（1–20），默认 3。" />
                        <label className="flex cursor-pointer items-center gap-1.5 text-[11px] text-slate-600">
                          <input type="checkbox" disabled={busy}
                            checked={options.overwriteExisting}
                            onChange={(e) => setOption("overwriteExisting", e.target.checked)} />
                          覆盖更新已上传账号（关闭后远端已有条目会被跳过）
                        </label>
                      </div>
                    )}
                  </div>
                </div>
              </div>
            );
          })}

          <div className="rounded-md border border-slate-200 p-3">
            <div className="text-[13px] text-slate-600">通用过滤（两个目标各自按自己的本地记录判断）</div>
            <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1.5 text-xs text-slate-600">
              <label className="flex cursor-pointer items-center gap-1.5">
                <input type="checkbox" disabled={running} checked={options.onlyNotUploaded}
                  onChange={(e) => setOption("onlyNotUploaded", e.target.checked)} />
                只上传未上传的账号
              </label>
              <label className="flex cursor-pointer items-center gap-1.5">
                <input type="checkbox" disabled={running} checked={options.includeTokenError}
                  onChange={(e) => setOption("includeTokenError", e.target.checked)} />
                包含上次缺 AT 失败的账号
              </label>
            </div>
            <div className="mt-1.5 text-[11px] text-slate-400">
              Sub2API 按「任一目标分组已上传」判定；ChatGPT2API 按 email 判定。同一开关在两处语义都是对的，无需分开设。
            </div>
          </div>

          {errors.length > 0 && !running && (
            <div className="flex items-start gap-2 rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-xs leading-relaxed text-amber-800">
              <AlertTriangle size={14} className="mt-0.5 shrink-0" />
              <div>{errors.join("；")}。</div>
            </div>
          )}

          {/* 进度：每个目标一行，独立推进 */}
          {running && (
            <div className="space-y-2 rounded-md border border-blue-200 bg-blue-50/50 p-3" aria-live="polite">
              <div className="text-xs font-medium text-slate-600">上传进度</div>
              {targets.map((key) => {
                const entry = perTarget[key];
                if (!entry) return null;
                const label = key === "sub2api" ? "Sub2API" : "ChatGPT2API";
                if (entry.status === "success" || entry.status === "failed") {
                  return (
                    <div key={key} className="flex items-center gap-2 text-[11px]">
                      {entry.status === "success"
                        ? <CheckCircle2 size={13} className="text-emerald-600" />
                        : <XCircle size={13} className="text-red-600" />}
                      <span className="text-slate-600">{label}</span>
                      <span className={entry.status === "success" ? "text-emerald-700" : "text-red-700"}>
                        {entry.status === "success" ? "已完成" : entry.error}
                      </span>
                    </div>
                  );
                }
                const job = entry.job || { progress: 0, processed: 0, total: 0, success: 0, failed: 0 };
                return (
                  <div key={key} className="space-y-1">
                    <div className="flex items-center justify-between text-[11px] text-slate-600">
                      <span>{label}</span>
                      <span className="tnum font-semibold text-blue-700">{job.progress}%</span>
                    </div>
                    <div className="h-1.5 overflow-hidden rounded-full bg-blue-100">
                      <div className="h-full rounded-full bg-blue-600 transition-[width] duration-300" style={{ width: `${job.progress}%` }} />
                    </div>
                    <div className="flex flex-wrap items-center justify-between gap-x-3 text-[11px] text-slate-500">
                      <span>已处理 {job.processed} / {job.total}</span>
                      <span className="text-emerald-700">成功 {job.success}</span>
                      <span className="text-red-700">失败 {job.failed}</span>
                      <span className="truncate" title={job.current_email}>当前 {job.current_email || "准备中"}</span>
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {/* 结果：每个目标一张卡，形状沿用原有模板 */}
          {!running && anyResult && (
            <div className="space-y-3 border-t border-slate-100 pt-4">
              {targets.map((key) => {
                const entry = perTarget[key];
                if (!entry) return null;
                return key === "sub2api"
                  ? <Sub2apiResultCard key={key} entry={entry} />
                  : <Chatgpt2apiResultCard key={key} entry={entry} />;
              })}
            </div>
          )}
        </div>
      </Modal>

      <Confirm
        open={confirmClose}
        onClose={() => setConfirmClose(false)}
        onConfirm={() => { setConfirmClose(false); onClose(); }}
        title="任务仍在后台执行"
        message="上传任务运行在服务端，关闭弹窗不会中断；完成后可在账号列表点「刷新列表」查看最新上传状态。确定关闭？"
        confirmText="确定关闭"
      />
    </>
  );
}

function Sub2apiResultCard({ entry }) {
  if (entry.status === "failed") {
    return (
      <div className="rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs leading-relaxed text-red-700">
        <div className="font-medium">Sub2API 上传失败</div>
        <div className="mt-1 break-all">{entry.error}</div>
      </div>
    );
  }
  const result = entry.result || {};
  const actions = { created: 0, updated: 0, other: 0 };
  for (const item of result.results || []) {
    if (item.action === "created") actions.created += 1;
    else if (item.action === "updated") actions.updated += 1;
    else actions.other += 1;
  }
  return (
    <div className="rounded-md border border-emerald-100 bg-emerald-50/50 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-[13px] font-medium text-slate-700">Sub2API</span>
        <div className="flex flex-wrap gap-1.5 text-[11px]">
          <Badge color="success" dot>成功 {result.success ?? 0}</Badge>
          <Badge color={(result.failed ?? 0) > 0 ? "danger" : "neutral"} dot>失败 {result.failed ?? 0}</Badge>
          <Badge color="neutral" dot>处理 {result.count ?? 0}</Badge>
        </div>
      </div>
      <div className="mt-1.5 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-slate-500">
        <span>新建 {actions.created}</span>
        <span>更新 {actions.updated}</span>
        {actions.other > 0 && <span>其他 {actions.other}</span>}
        <span>目标分组 {Array.isArray(result.group_ids) ? result.group_ids.join(", ") : "—"}</span>
        <span>并发 {result.concurrency ?? 3}</span>
      </div>
      {(result.skipped || []).length > 0 && (
        <div className="mt-1.5 text-[11px] text-amber-700">
          按过滤规则跳过 {result.skipped.length} 个（{result.skipped.slice(0, 3).map((x) => x.email || x.account_id).join("、")}
          {result.skipped.length > 3 ? " …" : ""}）
        </div>
      )}
      {(result.errors || []).length > 0 && (
        <div className="mt-1.5 max-h-20 space-y-0.5 overflow-y-auto text-[11px] text-red-700">
          {result.errors.slice(0, 5).map((item, index) => (
            <div key={index}>{item.account_id} · {item.email || "本地账号"} · {item.error}</div>
          ))}
        </div>
      )}
    </div>
  );
}

function Chatgpt2apiResultCard({ entry }) {
  if (entry.status === "failed") {
    return (
      <div className="rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs leading-relaxed text-red-700">
        <div className="font-medium">ChatGPT2API 上传失败</div>
        <div className="mt-1 break-all">{entry.error}</div>
      </div>
    );
  }
  const result = entry.result || {};
  const rows = result.results || [];
  const count = (action) => rows.filter((item) => item.action === action).length;
  return (
    <div className="rounded-md border border-emerald-100 bg-emerald-50/50 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-[13px] font-medium text-slate-700">ChatGPT2API</span>
        <div className="flex flex-wrap gap-1.5 text-[11px]">
          <Badge color="success" dot>成功 {result.success ?? 0}</Badge>
          <Badge color={(result.failed ?? 0) > 0 ? "danger" : "neutral"} dot>失败 {result.failed ?? 0}</Badge>
          <Badge color="neutral" dot>处理 {result.count ?? 0}</Badge>
        </div>
      </div>
      <div className="mt-1.5 flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-slate-500">
        <span>新建 {count("uploaded")}</span>
        <span>替换更新 {count("replaced")}</span>
        <span>已是最新 {count("up_to_date")}</span>
        <span>远端总数 {result.remote_total ?? "—"}</span>
        {(result.deleted_remote || 0) > 0 && <span>清理旧条目 {result.deleted_remote}</span>}
      </div>
      {(result.residual_duplicates || []).length > 0 && (
        <div className="mt-1.5 text-[11px] leading-relaxed text-amber-700">
          远端存在无法自动清理的同名旧条目：{result.residual_duplicates.join("、")}
        </div>
      )}
      {(result.errors || []).length > 0 && (
        <div className="mt-1.5 max-h-20 space-y-0.5 overflow-y-auto text-[11px] text-red-700">
          {result.errors.slice(0, 5).map((item, index) => (
            <div key={index}>{item.account_id} · {item.email || "本地账号"} · {item.error}</div>
          ))}
        </div>
      )}
    </div>
  );
}
