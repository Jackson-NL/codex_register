// 账号管理主编排组件（已拆分：accountsShared / AccountsToolbar / AccountsTable / AccountsDetailDrawer / AccountsRefreshPanel）
import { useEffect, useMemo, useRef, useState } from "react";
import { useLocation } from "react-router-dom";
import {
  ShieldCheck, KeyRound, FileText, Trash2,
  Loader2, Upload, FileJson, Pause, Play, Tag, RefreshCw,
} from "lucide-react";
import {
  Panel, Button, Badge, Input, Modal, Confirm, useAsyncData,
} from "../components/ui";
import { useApp } from "../context/AppContext";
import { api } from "../api";
import AccountsRefreshPanel from "./AccountsRefreshPanel";
import { StatPill, loadSavedViews, persistSavedViews, credentialFilter, isHealthy } from "./accountsShared";
import { AccountsToolbar, BatchActionBar } from "./AccountsToolbar";
import { buildColumns, AccountsTable } from "./AccountsTable";
import { AccountsDetailDrawer } from "./AccountsDetailDrawer";
import { PLANS, fmtAgo } from "../mock/data";
import {
  SUB2API_UPLOAD_STATUS_META, normalizeSub2APIUploadSummary,
} from "./sub2apiUtils";
import {
  CHATGPT2API_UPLOAD_STATUS_META, chatgpt2apiStatusBucket, normalizeChatGPT2APIUploadSummary,
} from "./chatgpt2apiUtils";
import UploadCenterModal from "./UploadCenterModal";

// 导出格式：与后端 credential_convert.OUTPUT_FORMATS 保持一致（12 种）。
// 顺序与 session.ameng2027.xyz 的「格式转换」下拉一致，便于对照。
const EXPORT_FORMAT_OPTIONS = [
  { value: "sub2api", label: "sub2api" },
  { value: "claude-code", label: "Claude Code" },
  { value: "claude-session", label: "Claude Session" },
  { value: "anthropic-api", label: "Anthropic API" },
  { value: "cpa", label: "CPA" },
  { value: "cockpit", label: "Cockpit" },
  { value: "9router", label: "9router" },
  { value: "codex", label: "Codex" },
  { value: "axonhub", label: "AxonHub" },
  { value: "codexmanager", label: "Codex-Manager" },
  { value: "session", label: "Session" },
  { value: "portable", label: "通用凭据" },
];

// 上传结果中并发设置未同步的账号信息（result 字段不一致，或 errors 里带未同步文案）。
// load_factor 为 None/0 时 Sub2API 会回退到 concurrency，视为可接受，不判未同步。
const sub2apiConcurrencyMismatch = (result) => {
  if (!result) return null;
  const resultMismatch = (result.results || []).find((item) => {
    const remoteConcurrency = Number(item.remote_concurrency);
    const remoteLoadFactor = Number(item.remote_load_factor);
    const concurrencyMismatch = remoteConcurrency !== Number(item.concurrency);
    const loadFactorMismatch = Number.isFinite(remoteLoadFactor) && remoteLoadFactor !== 0 && remoteLoadFactor !== Number(item.concurrency);
    return concurrencyMismatch || loadFactorMismatch;
  });
  if (resultMismatch) {
    return {
      target: resultMismatch.concurrency,
      remoteConcurrency: resultMismatch.remote_concurrency,
      remoteLoadFactor: resultMismatch.remote_load_factor,
    };
  }
  const errorMismatch = (result.errors || []).find((item) => typeof item.error === "string" && item.error.includes("并发设置未同步"));
  if (errorMismatch) {
    const match = errorMismatch.error.match(/远端 concurrency=([^，,]+)[，,]\s*远端 load_factor=([^，,]+)[，,]\s*目标=([^，,]+)/);
    if (match) {
      return { target: match[3], remoteConcurrency: match[1], remoteLoadFactor: match[2] };
    }
  }
  return null;
};

export default function Accounts() {
  const location = useLocation();
  const preset = location.state?.filter || {};
  const { toast, t } = useApp();
  const { data: raw, loading, error, reload } = useAsyncData(() => api.accounts.list());
  const { data: sub2apiSettings } = useAsyncData(() => api.settings.get().catch(() => null));

  const [q, setQ] = useState(preset.q || "");
  const [filters, setFilters] = useState({
    health: preset.health || "all",
    cred: "all",
    plan: "all",
    sub2api: "all",
    chatgpt2api: "all",
    rt: "all",
    tag: "all",
  });
  const setFilter = (key, value) => setFilters((f) => ({ ...f, [key]: value }));
  const [visibleCols, setVisibleCols] = useState(["email", "plan", "credentialStatus", "cred", "totp", "sub2api", "created_at"]);
  const [savedViews, setSavedViews] = useState(() => loadSavedViews());
  const [selected, setSelected] = useState([]);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(10);
  const [sort, setSort] = useState({ key: "", dir: "" });
  const [editAccount, setEditAccount] = useState(null);
  const [batchAction, setBatchAction] = useState(null);
  const [confirmDelete, setConfirmDelete] = useState(null); // { kind: "single", account } | { kind: "batch", ids }
  const [tagInput, setTagInput] = useState("");
  const [savingView, setSavingView] = useState(false);
  const [viewName, setViewName] = useState("");
  const [deleting, setDeleting] = useState(false);
  // 账号详情抽屉
  const [detail, setDetail] = useState(null);
  const [detailTab, setDetailTab] = useState("info");
  const [detailData, setDetailData] = useState(null);
  const [totpInput, setTotpInput] = useState("");
  const [savingTotp, setSavingTotp] = useState(false);
  const [detailBusy, setDetailBusy] = useState(false);
  const [transferModal, setTransferModal] = useState(null); // import | export
  const [transferFormat, setTransferFormat] = useState("cpa");
  const [transferFile, setTransferFile] = useState(null);
  const [transferDedup, setTransferDedup] = useState("skip");
  const [transferBusy, setTransferBusy] = useState(false);
  const transferFileRef = useRef(null);
  // 「上传到下游」统一弹窗：Sub2API / ChatGPT2API 两个目标共用一份状态与一次提交，
  // 原先这里是 19 个上传态 + 6 个 handler + 4 个 memo，已全部移入 UploadCenterModal。
  const [uploadCenterOpen, setUploadCenterOpen] = useState(false);
  const [sub2apiDetailAccount, setSub2apiDetailAccount] = useState(null);
  const [sub2apiDetailRows, setSub2apiDetailRows] = useState([]);
  const [sub2apiDetailLoading, setSub2apiDetailLoading] = useState(false);
  const [sub2apiDetailError, setSub2apiDetailError] = useState("");
  const [chatgpt2apiDetailAccount, setChatgpt2apiDetailAccount] = useState(null);
  const [chatgpt2apiDetailRows, setChatgpt2apiDetailRows] = useState([]);
  const [chatgpt2apiDetailLoading, setChatgpt2apiDetailLoading] = useState(false);
  const [chatgpt2apiDetailError, setChatgpt2apiDetailError] = useState("");

  // ---------- 账号信息刷新（与「刷新列表」区分） ----------
  const refreshSingleRef = useRef(null); // 由 AccountsRefreshPanel 注册
  const [refreshSingleBusyId, setRefreshSingleBusyId] = useState(null);
  const registerRefreshSingle = (fn, busyId) => {
    refreshSingleRef.current = fn;
    setRefreshSingleBusyId(busyId || null);
  };

  // 分组拉取与 settings 预填已随弹窗搬入 UploadCenterModal（只在勾选 Sub2API 时才请求）。

  const rows = useMemo(() => {
    if (!raw) return [];
    let list = raw.filter((a) => {
      if (filters.health !== "all") {
        // 两态判定与徽标同源（isHealthy → accStatus → 后端 health 字段），
        // 不再只看 status，避免「筛选说正常、徽标说异常」。
        const isNormal = isHealthy(a);
        if (filters.health === "normal" && !isNormal) return false;
        if (filters.health === "abnormal" && isNormal) return false;
      }
      if (filters.plan !== "all" && a.plan_type !== filters.plan) return false;
      if (filters.cred !== "all" && credentialFilter(a) !== filters.cred) return false;
      if (filters.sub2api !== "all") {
        const s = normalizeSub2APIUploadSummary(a.sub2api_upload_summary);
        if (filters.sub2api === "uploaded" && s.status !== "uploaded") return false;
        if (filters.sub2api === "partial" && s.status !== "partial") return false;
        if (filters.sub2api === "not_uploaded" && s.status !== "not_uploaded") return false;
        if (filters.sub2api === "error" && s.status !== "error") return false;
        if (filters.sub2api === "token_error" && !(s.status === "error" && s.last_error && s.last_error.includes("No access token available"))) return false;
      }
      if (filters.chatgpt2api !== "all") {
        const bucket = chatgpt2apiStatusBucket(normalizeChatGPT2APIUploadSummary(a.chatgpt2api_upload_summary).status);
        // token_error 是异常里的特例（缺 access_token），单独可筛。
        if (filters.chatgpt2api === "token_error") {
          const s = normalizeChatGPT2APIUploadSummary(a.chatgpt2api_upload_summary);
          if (s.status !== "token_error") return false;
        } else if (bucket !== filters.chatgpt2api) {
          return false;
        }
      }
      if (filters.rt === "with_rt" && !a.has_refresh_token) return false;
      if (filters.rt === "no_rt" && a.has_refresh_token) return false;
      if (filters.tag === "none" && a.tag) return false;
      if (filters.tag !== "all" && filters.tag !== "none" && (a.tag || "") !== filters.tag) return false;
      if (q && !`${a.id} ${a.email || ""} ${a.phone || ""} ${a.proxy || ""} ${a.tag || ""}`.toLowerCase().includes(q.toLowerCase())) return false;
      return true;
    });
    if (sort.key) {
      list = [...list].sort((x, y) => {
        const v = (x[sort.key] || "") > (y[sort.key] || "") ? 1 : (x[sort.key] || "") < (y[sort.key] || "") ? -1 : 0;
        return sort.dir === "asc" ? v : -v;
      });
    }
    return list;
  }, [raw, q, filters, sort]);

  const tagOptions = useMemo(() => {
    const tags = new Set();
    (raw || []).forEach((a) => { if (a.tag) tags.add(a.tag); });
    return [...tags].sort();
  }, [raw]);

  const pageRows = useMemo(() => rows.slice((page - 1) * pageSize, page * pageSize), [rows, page, pageSize]);
  const stats = useMemo(() => {
    const list = raw || [];
    const count = (fn) => list.filter(fn).length;
    return {
      total: list.length,
      filtered: rows.length,
      withAt: count((a) => a.has_access_token),
      withRt: count((a) => a.has_refresh_token),
      problem: count((a) => credentialFilter(a) === "abnormal"),
    };
  }, [raw, rows.length]);
  useEffect(() => setPage(1), [q, filters]);

  const toggleSort = (key) => {
    setSort((s) => (s.key === key ? { key, dir: s.dir === "asc" ? "desc" : "asc" } : { key, dir: "asc" }));
  };

  const doBatchPause = async (ids) => {
    try {
      await api.accounts.batch({ ids, action: "pause" });
      toast(`已暂停 ${ids.length} 个账号`, "success");
      reload();
    } catch (e) {
      toast(`暂停失败: ${e.message}`, "error");
    }
  };

  const doBatchResume = async (ids) => {
    try {
      await api.accounts.batch({ ids, action: "resume" });
      toast(`已恢复 ${ids.length} 个账号`, "success");
      reload();
    } catch (e) {
      toast(`恢复失败: ${e.message}`, "error");
    }
  };

  const [copyState, setCopyState] = useState({}); // `${id}:at|rt` -> "busy" | "done"
  const tokenCache = useRef(new Map()); // id -> { access_token, refresh_token, totp_secret } 完整凭证缓存
  // 列表刷新后清掉旧缓存，避免复制到过期 token
  useEffect(() => { tokenCache.current.clear(); }, [raw]);

  const writeClipboard = async (text) => {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return;
    }
    // 非 secure context（如局域网 IP 访问）降级方案
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    if (!ok) throw new Error("浏览器拒绝了剪贴板写入");
  };

  const TOKEN_LABEL = { at: "Access Token", rt: "Refresh Token", totp: "TOTP Secret" };

  const copyToken = async (a, which) => {
    const key = `${a.id}:${which}`;
    if (copyState[key] === "busy") return; // 防重复点击
    setCopyState((s) => ({ ...s, [key]: "busy" }));
    try {
      let d = tokenCache.current.get(a.id);
      if (!d) {
        d = await api.accounts.detail(a.id);
        tokenCache.current.set(a.id, d);
      }
      const v = which === "at" ? d.access_token : which === "rt" ? d.refresh_token : d.totp_secret;
      if (!v) { toast(`该账号没有 ${TOKEN_LABEL[which]}`, "info"); return; }
      await writeClipboard(v);
      setCopyState((s) => ({ ...s, [key]: "done" }));
      setTimeout(() => setCopyState((s) => { const n = { ...s }; delete n[key]; return n; }), 1600);
      toast(`已复制 ${TOKEN_LABEL[which]}`, "success");
    } catch (e) {
      toast(`复制失败: ${e.message}`, "error");
    } finally {
      setCopyState((s) => { if (s[key] !== "done") { const n = { ...s }; delete n[key]; return n; } return s; });
    }
  };

  const doDelete = async (id) => {
    setDeleting(true);
    try {
      const res = await api.accounts.del(id);
      toast(`已删除账号 ${id}（${res.deleted}）`, "success");
      reload();
    } catch (e) {
      toast(`删除失败: ${e.message}`, "error");
    } finally {
      setDeleting(false);
    }
  };

  const doBatchDelete = async (ids) => {
    if (!ids || !ids.length) return;
    setDeleting(true);
    try {
      // 走后端单次批量接口：一次请求、单事务提交，避免 N 次往返。
      const res = await api.accounts.batch({ ids, action: "delete" });
      const n = res?.count ?? ids.length;
      toast(`已删除 ${n} 个账号`, "success");
      setSelected([]);
      setConfirmDelete(null);
      reload();
    } catch (e) {
      toast(`批量删除失败: ${e.message}`, "error");
    } finally {
      setDeleting(false);
    }
  };

  // 打开账号详情抽屉：拉取完整详情
  const openDetail = async (a) => {
    setDetail(a);
    setDetailTab("info");
    setDetailData(null);
    setTotpInput("");
    setDetailBusy(true);
    try {
      const d = await api.accounts.detail(a.id);
      setDetailData(d);
    } catch (e) {
      toast(`加载详情失败: ${e.message}`, "error");
    }
    setDetailBusy(false);
  };

  // 保存备注（真实 PATCH）
  const saveNote = async () => {
    if (!editAccount) return;
    try {
      await api.accounts.patch(editAccount.id, { note: editAccount.note || "" });
      toast(`已保存备注（acc_${editAccount.id}）`, "success");
      setEditAccount(null);
      reload();
    } catch (e) {
      toast(`保存失败: ${e.message}`, "error");
    }
  };

  // 手工写入 / 清空 TOTP
  const saveTotp = async () => {
    if (!detail) return;
    setSavingTotp(true);
    try {
      const d = await api.accounts.writeTotp(detail.id, totpInput.trim());
      setDetailData(d);
      toast(totpInput.trim() ? "TOTP Secret 已写入" : "TOTP 已清空", "success");
      setTotpInput("");
      reload();
    } catch (e) {
      toast(`写入失败: ${e.message}`, "error");
    } finally {
      setSavingTotp(false);
    }
  };

  const columns = useMemo(() => {
    const { cols, ACTION_COL } = buildColumns({
      copyState, copyToken, refreshSingleBusyId, refreshSingleRef,
      openSub2apiDetail: (a) => openSub2apiDetailRef.current?.(a),
      setEditAccount, setSelected, setBatchAction, setConfirmDelete,
    });
    const visible = cols.filter((c) => visibleCols.includes(c.key)).map((c) =>
      c.sortable ? { ...c, sortDir: sort.key === c.key ? sort.dir : null, onClick: () => toggleSort(c.key) } : c,
    );
    return [...visible, ACTION_COL];
  }, [copyState, refreshSingleBusyId, visibleCols, sort]);

  // openSub2apiDetail 定义在下方（含 async 数据加载），用 ref 让 columns 稳定引用它
  const openSub2apiDetailRef = useRef(null);

  const doBatch = (action) => {
    setBatchAction(null);
    if (selected.length === 0) { toast("请先选择账号", "warning"); return; }
    if (action === "pause") doBatchPause(selected);
    if (action === "resume") doBatchResume(selected);
    if (action !== "tag") setSelected([]);
  };

  const [batchTagBusy, setBatchTagBusy] = useState(false);
  const doBatchTag = async () => {
    const tag = (tagInput || "").trim();
    if (!selected.length) { toast("请先选择账号", "warning"); return; }
    setBatchTagBusy(true);
    try {
      const r = await api.accounts.bulkTag({ ids: selected, tag });
      toast(`已为 ${r.updated} 个账号设置标签「${tag || "（清除）"}」`, "success");
      setBatchAction(null);
      setTagInput("");
      reload();
    } catch (e) {
      toast(e?.message || "打标签失败", "error");
    } finally {
      setBatchTagBusy(false);
    }
  };

  const saveView = () => {
    if (!viewName.trim()) { toast("请输入视图名称", "warning"); return; }
    const view = { name: viewName, filters: { ...filters }, cols: visibleCols };
    const next = [...savedViews, view];
    setSavedViews(next);
    persistSavedViews(next);
    setViewName("");
    setSavingView(false);
    toast("视图已保存（浏览器本地持久化）", "success");
  };

  const applyView = (v) => {
    setFilters((f) => ({ ...f, ...(v.filters || {}) }));
    if (v.cols) setVisibleCols(v.cols);
    toast(`已应用视图「${v.name}」`, "info");
  };

  const openTransfer = (mode) => {
    setTransferModal(mode);
    setTransferFormat("cpa");
    setTransferFile(null);
    setTransferDedup("skip");
  };

  const closeTransfer = () => {
    if (transferBusy) return;
    setTransferModal(null);
    setTransferFile(null);
  };

  const handleTransferFile = (event) => {
    setTransferFile(event.target.files?.[0] || null);
  };

  const doImport = async () => {
    if (!transferFile) {
      toast("请选择要导入的 JSON 文件", "warning");
      return;
    }
    setTransferBusy(true);
    try {
      const content = await transferFile.text();
      const result = await api.accounts.importData({ format: transferFormat, content, dedup: transferDedup });
      toast(
        `导入完成：成功 ${result.success} / 跳过 ${result.skipped} / 失败 ${result.failed}`,
        result.failed > 0 ? "warning" : "success",
      );
      setSelected([]);
      setTransferModal(null);
      setTransferFile(null);
      reload();
    } catch (err) {
      toast(`导入失败: ${err.message}`, "error");
    } finally {
      setTransferBusy(false);
    }
  };

  const doExport = async () => {
    if (selected.length === 0) {
      toast("请先选择要导出的账号", "warning");
      return;
    }
    setTransferBusy(true);
    try {
      const result = await api.accounts.exportData({ ids: selected, format: transferFormat });
      const blob = new Blob([result.content], { type: "application/json;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = result.filename || `accounts_${transferFormat}.json`;
      anchor.click();
      URL.revokeObjectURL(url);
      toast(`已导出 ${result.count} 个账号 · ${transferFormat} 格式`, "success");
      setTransferModal(null);
    } catch (err) {
      toast(`导出失败: ${err.message}`, "error");
    } finally {
      setTransferBusy(false);
    }
  };

  // 「上传到下游」统一入口：只做前置校验并打开弹窗，分组/并发/过滤/进度/结果全部归弹窗。
  const openUploadCenter = () => {
    if (selected.length === 0) {
      toast("请先选择要上传的账号", "warning");
      return;
    }
    setUploadCenterOpen(true);
  };

  const openSub2apiDetail = async (a) => {
    setSub2apiDetailAccount(a);
    setSub2apiDetailRows([]);
    setSub2apiDetailError("");
    setSub2apiDetailLoading(true);
    try {
      const res = await api.sub2api.uploadStatus({ accountId: a.id, pageSize: 100 });
      setSub2apiDetailRows(res.items || []);
    } catch (err) {
      setSub2apiDetailError(err?.message || "加载 Sub2API 上传明细失败");
    } finally {
      setSub2apiDetailLoading(false);
    }
  };
  // 让 columns(useMemo)与详情抽屉在 openSub2apiDetail 定义前也能安全引用
  openSub2apiDetailRef.current = openSub2apiDetail;

  // ChatGPT2API 上传明细（弹窗本身保留：数据形状是单条目卡片，与 Sub2API 的分组表格不同）
  const openChatgpt2apiDetail = async (a) => {
    setChatgpt2apiDetailAccount(a);
    setChatgpt2apiDetailRows([]);
    setChatgpt2apiDetailError("");
    setChatgpt2apiDetailLoading(true);
    try {
      const res = await api.chatgpt2api.uploadStatus({ accountId: a.id, pageSize: 100 });
      setChatgpt2apiDetailRows(res.items || []);
    } catch (err) {
      setChatgpt2apiDetailError(err?.message || "加载 ChatGPT2API 上传明细失败");
    } finally {
      setChatgpt2apiDetailLoading(false);
    }
  };
  const chatgpt2apiDetailRef = useRef(null);
  chatgpt2apiDetailRef.current = openChatgpt2apiDetail;

  // 详情抽屉里的「刷新信息」：复用单账号刷新
  const drawerRefreshBusy = refreshSingleBusyId === detail?.id;
  const drawerRefresh = () => {
    if (detail?.id) refreshSingleRef.current?.(detail.id);
  };

  return (
    <div className="space-y-3">
      <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <div className="flex items-center gap-2 text-[11px] font-medium uppercase tracking-wide text-blue-600">
              <ShieldCheck size={13} /> AccountOps
            </div>
            <h1 className="mt-1 text-lg font-semibold text-slate-900">账号管理</h1>
            <p className="mt-1 text-xs text-slate-500">集中查看账号、OAuth 凭据和 2FA 状态；列表只展示脱敏值。</p>
          </div>
          <div className="flex flex-wrap gap-2">
            <StatPill label="账号总数" value={stats.total} tone="blue" helper={`当前筛选 ${stats.filtered}`} onClick={() => { setFilters((f) => ({ ...f, cred: "all", health: "all" })); }} active={filters.cred === "all" && filters.health === "all"} />
            <StatPill label="已保存 AT / RT" value={`${stats.withAt}/${stats.withRt}`} tone="emerald" helper="可复制完整值" />
            <StatPill label="凭据异常" value={stats.problem} tone="red" helper="缺 AT 或已过期" onClick={() => setFilter("cred", "abnormal")} active={filters.cred === "abnormal"} />
          </div>
        </div>
      </div>

      {/* 账号信息刷新面板（远端身份/套餐/额度 + 凭据续期） */}
      <AccountsRefreshPanel
        selectedIds={selected}
        allTotal={stats.total}
        filteredCount={stats.filtered}
        onRefreshed={reload}
        registerSingleRefresh={registerRefreshSingle}
        toast={toast}
      />

      {/* 筛选工具栏（chip 化筛选 + localStorage 视图） */}
      <AccountsToolbar
        q={q} setQ={setQ}
        filters={filters} setFilter={setFilter}
        tagOptions={tagOptions}
        visibleCols={visibleCols} setVisibleCols={setVisibleCols}
        columns={[...buildColumns({ copyState, copyToken, refreshSingleBusyId, refreshSingleRef, openSub2apiDetail, setEditAccount, setSelected, setBatchAction, setConfirmDelete }).cols]}
        savedViews={savedViews}
        onSaveView={() => setSavingView(true)}
        onApplyView={applyView}
        onImport={() => openTransfer("import")}
        onExport={() => openTransfer("export")}
        onUpload={openUploadCenter}
      />

      {/* 数据表 */}
      <Panel pad={false} className="overflow-hidden shadow-sm">
        <AccountsTable
          columns={columns}
          pageRows={pageRows}
          loading={loading} error={error} reload={reload}
          selected={selected}
          onSelectAll={(v) => setSelected(v ? pageRows.map((r) => r.id) : [])}
          onSelectRow={(id, v) => setSelected((s) => v ? [...s, id] : s.filter((x) => x !== id))}
          rowClick={openDetail}
          page={page} setPage={setPage}
          pageSize={pageSize} onPageSize={setPageSize}
          total={rows.length}
          rowsCount={rows.length}
          filters={filters}
          q={q}
          onReloadList={reload}
          t={t}
        />
        {/* 批量操作条 */}
        <BatchActionBar
          selected={selected}
          onBatchAction={setBatchAction}
          onUpload={openUploadCenter}
          onBatchDelete={() => setConfirmDelete({ kind: "batch", ids: [...selected] })}
          busy={deleting}
          onCancel={() => setSelected([])}
        />
      </Panel>

      <Modal
        open={!!transferModal}
        onClose={closeTransfer}
        title={transferModal === "import" ? "导入账号" : "导出账号"}
        width={540}
        footer={
          <>
            <Button variant="secondary" onClick={closeTransfer} disabled={transferBusy}>取消</Button>
            {transferModal === "import" ? (
              <Button icon={<Upload size={13} />} onClick={doImport} loading={transferBusy}>开始导入</Button>
            ) : (
              <Button icon={<FileJson size={13} />} onClick={doExport} loading={transferBusy}>下载导出文件</Button>
            )}
          </>
        }>
        {transferModal === "import" ? (
          <div className="space-y-4 pt-4">
            <div className="rounded-md border border-blue-100 bg-blue-50/60 p-3 text-xs leading-relaxed text-blue-800">
              支持 Cockpit Tools 导出的 CPA 或 Sub2API JSON。导入内容会写入账号凭据；页面不会展示文件中的完整 token。
            </div>
            <input ref={transferFileRef} type="file" accept=".json,application/json" className="hidden" onChange={handleTransferFile} />
            <div className="flex items-center gap-3 rounded-md border border-slate-200 px-3 py-3">
              <FileJson size={20} className="shrink-0 text-slate-400" />
              <div className="min-w-0 flex-1">
                <div className="truncate text-[13px] text-slate-700">{transferFile?.name || "尚未选择 JSON 文件"}</div>
                <div className="mt-0.5 text-[11px] text-slate-400">{transferFile ? `${(transferFile.size / 1024).toFixed(1)} KB` : "请选择 CPA 或 Sub2API 导出文件"}</div>
              </div>
              <Button variant="secondary" size="sm" icon={<Upload size={13} />} onClick={() => transferFileRef.current?.click()}>选择文件</Button>
            </div>
            <div className="flex items-center gap-2 text-[13px]">
              <span className="text-slate-500">重复账号处理</span>
              <select value={transferDedup} onChange={(e) => setTransferDedup(e.target.value)}
                className="rounded-md border border-slate-200 bg-white px-2 py-1.5 text-[13px] text-slate-700">
                <option value="skip">跳过已存在账号</option>
                <option value="overwrite">覆盖已有凭据</option>
              </select>
            </div>
          </div>
        ) : (
          <div className="space-y-4 pt-4">
            <div className="rounded-md border border-amber-200 bg-amber-50 p-3 text-xs leading-relaxed text-amber-800">
              将导出所选账号的完整 OAuth 凭据、密码和 2FA 信息。文件可被其他工具直接导入，请按密码级别保管。
            </div>
            <div className="flex items-center justify-between rounded-md bg-slate-50 px-3 py-3 text-[13px] text-slate-600">
              <span>待导出账号</span>
              <Badge color={selected.length ? "info" : "warning"} dot>{selected.length ? `${selected.length} 个` : "未选择"}</Badge>
            </div>
            {!selected.length && <div className="text-xs text-red-600">请先在账号列表勾选账号，再下载导出文件。</div>}
          </div>
        )}
      </Modal>

      {/* Sub2API 上传明细 */}
      <Modal
        open={!!sub2apiDetailAccount}
        onClose={() => setSub2apiDetailAccount(null)}
        title={sub2apiDetailAccount ? `Sub2API 上传明细 · ${sub2apiDetailAccount.email || sub2apiDetailAccount.phone || `acc_${sub2apiDetailAccount.id}`}` : ""}
        width={760}
        footer={<>
          <Button variant="secondary" onClick={() => setSub2apiDetailAccount(null)}>关闭</Button>
          <Button variant="secondary" icon={<RefreshCw size={13} />} onClick={() => sub2apiDetailAccount && openSub2apiDetail(sub2apiDetailAccount)}>刷新</Button>
        </>}>
        {sub2apiDetailLoading ? (
          <div className="py-8 text-center text-xs text-slate-400"><Loader2 size={16} className="mx-auto mb-2 animate-spin" />正在加载上传明细…</div>
        ) : sub2apiDetailError ? (
          <div className="rounded-md border border-red-100 bg-red-50 p-3 text-xs leading-relaxed text-red-700">{sub2apiDetailError}</div>
        ) : sub2apiDetailRows.length === 0 ? (
          <div className="py-8 text-center text-xs text-slate-400">暂无上传记录（尚未同步或从未上传）。点击「同步 Sub2API 状态」后可查看各分组明细。</div>
        ) : (
          <div className="max-h-[60vh] overflow-auto">
            <table className="w-full text-xs">
              <thead>
                <tr className="border-b border-slate-200 bg-slate-50 text-left text-slate-500">
                  <th className="px-2 py-2">分组</th>
                  <th className="px-2 py-2">状态</th>
                  <th className="px-2 py-2">远端 ID</th>
                  <th className="px-2 py-2">AT / RT</th>
                  <th className="px-2 py-2">并发 / 负载</th>
                  <th className="px-2 py-2">最近核验</th>
                  <th className="px-2 py-2">错误信息</th>
                </tr>
              </thead>
              <tbody>
                {sub2apiDetailRows.map((row) => {
                  const meta = SUB2API_UPLOAD_STATUS_META[row.status] || { label: row.status, color: "neutral" };
                  return (
                    <tr key={row.id} className="border-b border-slate-100 align-top">
                      <td className="px-2 py-2"><span className="font-medium text-slate-700">{row.group_name || `分组 ${row.group_id}`}</span><div className="text-[11px] text-slate-400">#{row.group_id}</div></td>
                      <td className="px-2 py-2"><Badge color={meta.color}>{meta.label}</Badge></td>
                      <td className="px-2 py-2"><span className="mono text-slate-600">{row.remote_id || "—"}</span></td>
                      <td className="px-2 py-2">
                        <span className={row.has_access_token ? "text-emerald-600" : "text-slate-400"}>{row.has_access_token === true ? "✓" : row.has_access_token === false ? "✗" : "—"}</span>
                        {" / "}
                        <span className={row.has_refresh_token ? "text-emerald-600" : "text-slate-400"}>{row.has_refresh_token === true ? "✓" : row.has_refresh_token === false ? "✗" : "—"}</span>
                      </td>
                      <td className="px-2 py-2 tnum text-slate-600">{row.remote_concurrency ?? "—"} / {row.remote_load_factor ?? "—"}</td>
                      <td className="px-2 py-2 text-slate-500">{row.verified_at ? fmtAgo(new Date(row.verified_at).getTime()) : "—"}</td>
                      <td className="px-2 py-2"><span className="max-w-[220px] break-all text-red-600" title={row.last_error || ""}>{row.last_error || "—"}</span></td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </Modal>

      {/* ChatGPT2API 上传明细 */}
      <Modal
        open={!!chatgpt2apiDetailAccount}
        onClose={() => setChatgpt2apiDetailAccount(null)}
        title={chatgpt2apiDetailAccount ? `ChatGPT2API 上传明细 · ${chatgpt2apiDetailAccount.email || chatgpt2apiDetailAccount.phone || `acc_${chatgpt2apiDetailAccount.id}`}` : ""}
        width={620}
        footer={<>
          <Button variant="secondary" onClick={() => setChatgpt2apiDetailAccount(null)}>关闭</Button>
          <Button variant="secondary" icon={<RefreshCw size={13} />} onClick={() => chatgpt2apiDetailAccount && openChatgpt2apiDetail(chatgpt2apiDetailAccount)}>刷新</Button>
        </>}>
        {chatgpt2apiDetailLoading ? (
          <div className="py-8 text-center text-xs text-slate-400"><Loader2 size={16} className="mx-auto mb-2 animate-spin" />正在加载上传明细…</div>
        ) : chatgpt2apiDetailError ? (
          <div className="rounded-md border border-red-100 bg-red-50 p-3 text-xs leading-relaxed text-red-700">{chatgpt2apiDetailError}</div>
        ) : chatgpt2apiDetailRows.length === 0 ? (
          <div className="py-8 text-center text-xs text-slate-400">暂无上传记录（尚未同步或从未上传）。</div>
        ) : (
          <div className="space-y-2">
            {chatgpt2apiDetailRows.map((row) => {
              const meta = CHATGPT2API_UPLOAD_STATUS_META[row.status] || { label: row.status, color: "neutral" };
              return (
                <div key={row.id} className="rounded-md border border-slate-200 px-3 py-2.5 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <Badge color={meta.color} dot>{meta.label}</Badge>
                    <span className="text-[11px] text-slate-400">核验 {row.verified_at ? fmtAgo(new Date(row.verified_at).getTime()) : "—"}</span>
                  </div>
                  <div className="mt-1.5 flex flex-wrap gap-x-4 gap-y-0.5 text-[11px] text-slate-500">
                    <span>远端 token：<span className="mono">{row.token_preview || "—"}</span></span>
                    {row.remote_status && <span>远端状态：{row.remote_status}</span>}
                    <span>上传 {row.uploaded_at ? fmtAgo(new Date(row.uploaded_at).getTime()) : "—"}</span>
                  </div>
                  {row.last_error && <div className="mt-1 break-all text-[11px] text-red-600">{row.last_error}</div>}
                </div>
              );
            })}
          </div>
        )}
      </Modal>

      {/* 保存视图 */}
      <Modal open={savingView} onClose={() => setSavingView(false)} title="保存当前视图" width={400}
        footer={<><Button variant="secondary" onClick={() => setSavingView(false)}>取消</Button><Button onClick={saveView}>保存</Button></>}>
        <Input label="视图名称" value={viewName} onChange={(e) => setViewName(e.target.value)} placeholder="例如：待处理告警" />
        <div className="mt-3 rounded-md bg-slate-50 p-3 text-xs text-slate-500">
          将保存当前筛选与列显示配置到浏览器本地（localStorage），下次打开仍然生效。
        </div>
      </Modal>

      {/* 批量确认 */}
      <Confirm open={!!batchAction && batchAction !== "tag"} onClose={() => setBatchAction(null)}
        onConfirm={() => doBatch(batchAction)} danger={batchAction === "pause"}
        title={batchAction === "pause" ? "暂停所选账号" : "恢复所选账号"}
        message={batchAction === "pause"
          ? `确定暂停已选的 ${selected.length} 个账号？暂停后这些账号将停止任务调度。`
          : `确定恢复已选的 ${selected.length} 个账号？`}
        confirmText={batchAction === "pause" ? "确认暂停" : "确认恢复"} />

      {/* 删除确认 */}
      <Confirm open={!!confirmDelete} onClose={() => setConfirmDelete(null)} danger
        title={confirmDelete?.kind === "batch" ? `删除所选 ${confirmDelete.ids.length} 个账号` : "删除账号"}
        message={confirmDelete?.kind === "batch"
          ? `确定永久删除已选的 ${confirmDelete.ids.length} 个账号？此操作不可恢复。`
          : `确定永久删除「${confirmDelete?.account?.email || confirmDelete?.account?.phone || `#${confirmDelete?.account?.id}`}」？此操作不可恢复。`}
        confirmText="确认删除" loading={deleting}
        onConfirm={() => {
          if (confirmDelete?.kind === "batch") doBatchDelete(confirmDelete.ids);
          else doDelete(confirmDelete?.account?.id);
          setConfirmDelete(null);
        }} />

      <Modal open={batchAction === "tag"} onClose={() => setBatchAction(null)} title="为所选账号打标签" width={420}
        footer={<>
          <Button variant="secondary" onClick={() => setBatchAction(null)}>取消</Button>
          <Button onClick={doBatchTag} disabled={batchTagBusy}>{batchTagBusy ? "保存中…" : "应用"}</Button>
        </>}>
        <Input label="标签" value={tagInput} onChange={(e) => setTagInput(e.target.value)} placeholder="例如：post-fix-20260823 / 巴西 / 主池；留空=清除标签" />
        <div className="mt-2 flex flex-wrap gap-1.5">
          {[tagOptions[0] || "pre-fix-20260823", "post-fix-20260823", "巴西", "主池", "备用"].map((tg) => (
            <button key={tg} onClick={() => setTagInput(tg)} className="rounded border border-slate-200 px-2 py-0.5 text-xs text-slate-600 hover:border-blue-300 hover:text-blue-600">{tg}</button>
          ))}
        </div>
      </Modal>

      {/* 上传到下游：一个弹窗同时分发 Sub2API / ChatGPT2API（两目标独立任务、并行执行） */}
      <UploadCenterModal
        open={uploadCenterOpen}
        onClose={() => setUploadCenterOpen(false)}
        accounts={raw || []}
        selectedIds={selected}
        settings={sub2apiSettings}
        toast={toast}
        onUploaded={reload}
      />

      {/* 编辑元数据 */}
      <Modal open={!!editAccount} onClose={() => setEditAccount(null)} title={`编辑元数据 · acc_${editAccount?.id}`} width={440}
        footer={<><Button variant="secondary" onClick={() => setEditAccount(null)}>取消</Button><Button onClick={saveNote}>保存</Button></>}>
        {editAccount && (
          <div className="space-y-3">
            <div className="text-xs text-slate-400">备注会随账号详情保留。</div>
            <Input label="备注" value={editAccount.note || ""} onChange={(e) => setEditAccount({ ...editAccount, note: e.target.value })} placeholder="可选备注，例如：巴西主池 / 验证过" />
          </div>
        )}
      </Modal>

      {/* 账号详情抽屉（增强概览：资产状态卡 + 刷新信息入口） */}
      <AccountsDetailDrawer
        detail={detail} detailData={detailData}
        detailTab={detailTab} setDetailTab={setDetailTab}
        detailBusy={detailBusy}
        totpInput={totpInput} setTotpInput={setTotpInput}
        savingTotp={savingTotp} saveTotp={saveTotp}
        onClose={() => setDetail(null)}
        onEditNote={() => setEditAccount(detailData || detail)}
        onDelete={() => { setConfirmDelete({ kind: "single", account: detail }); setDetail(null); }}
        onRefreshSingle={drawerRefresh}
        refreshBusy={drawerRefreshBusy}
        onChatgpt2apiDetail={() => chatgpt2apiDetailRef.current?.(detail)}
      />
    </div>
  );
}

