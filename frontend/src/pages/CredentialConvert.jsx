import { useCallback, useMemo, useRef, useState } from "react";
import {
  ArrowRightLeft,
  Clipboard,
  Copy,
  Download,
  Eye,
  EyeOff,
  FileJson,
  FolderOpen,
  Loader2,
  Upload,
  X,
} from "lucide-react";
import { api } from "../api";
import { Badge, Button } from "../components/ui";
import { useApp } from "../context/AppContext";

// 12 种输出格式，与后端 credential_convert.OUTPUT_FORMATS 及
// session.ameng2027.xyz 的「格式转换」下拉保持一致。
const OUTPUT_FORMATS = [
  { value: "sub2api", label: "sub2api", hint: "Sub2API 导入文件" },
  { value: "claude-code", label: "Claude Code", hint: "claudeAiOauth 结构" },
  { value: "claude-session", label: "Claude Session", hint: "sessionKey" },
  { value: "anthropic-api", label: "Anthropic API", hint: "ANTHROPIC_API_KEY" },
  { value: "cpa", label: "CPA", hint: "Cockpit / CPA 单账号" },
  { value: "cockpit", label: "Cockpit", hint: "Cockpit 账号结构" },
  { value: "9router", label: "9router", hint: "9router 账号结构" },
  { value: "codex", label: "Codex", hint: "~/.codex/auth.json" },
  { value: "axonhub", label: "AxonHub", hint: "AxonHub 账号结构" },
  { value: "codexmanager", label: "Codex-Manager", hint: "tokens + meta" },
  { value: "session", label: "Session", hint: "Session 会话结构" },
  { value: "portable", label: "通用凭据", hint: "session-studio-credentials" },
];

// 示例输入：一条 sub2api 结构，帮助用户理解能贴什么。
const SAMPLE = JSON.stringify(
  {
    exported_at: "2026-11-06T10:00:00.000Z",
    proxies: [],
    accounts: [
      {
        name: "demo-account",
        platform: "openai",
        type: "oauth",
        credentials: {
          access_token: "在此填入 access_token",
          refresh_token: "在此填入 refresh_token（可选）",
          email: "demo@example.com",
          chatgpt_account_id: "acct-demo",
          client_id: "app_demo",
          plan_type: "plus",
        },
        extra: { email: "demo@example.com" },
      },
    ],
  },
  null,
  2,
);

const maskSecrets = (value) => {
  const SECRET_KEYS =
    /token|api[_-]?key|session[_-]?key|secret|password|passwd|pwd|mfa[_-]?code|otp[_-]?code|verification[_-]?code|authorization|cookie/i;
  const walk = (item) => {
    if (Array.isArray(item)) return item.map(walk);
    if (item && typeof item === "object") {
      return Object.fromEntries(
        Object.entries(item).map(([key, val]) =>
          SECRET_KEYS.test(key) && typeof val === "string" && val
            ? [key, "****************"]
            : [key, walk(val)],
        ),
      );
    }
    return item;
  };
  return walk(value);
};

export default function CredentialConvert() {
  const { toast } = useApp();
  const fileRef = useRef(null);

  const [source, setSource] = useState("");
  const [format, setFormat] = useState("sub2api");
  const [output, setOutput] = useState("");
  const [summary, setSummary] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [revealSecrets, setRevealSecrets] = useState(false);
  const [dragOver, setDragOver] = useState(false);
  const payloadRef = useRef("");

  const preview = useMemo(() => {
    if (!output) return "";
    try {
      const parsed = JSON.parse(output);
      return JSON.stringify(revealSecrets ? parsed : maskSecrets(parsed), null, 2);
    } catch {
      return output;
    }
  }, [output, revealSecrets]);

  const runConvert = useCallback(
    async (content, nextFormat) => {
      const text = String(content ?? source).trim();
      if (!text) {
        setError("请先粘贴或拖入凭据内容");
        return;
      }
      setBusy(true);
      setError("");
      try {
        const result = await api.accounts.convertInput({
          content: text,
          format: nextFormat ?? format,
        });
        payloadRef.current = result?.content || "";
        setOutput(payloadRef.current);
        setSummary({
          count: result?.count ?? 0,
          detected: result?.detected ?? [],
          accounts: result?.accounts ?? [],
        });
      } catch (err) {
        setError(err?.message || "转换失败");
        setOutput("");
        setSummary(null);
        payloadRef.current = "";
      } finally {
        setBusy(false);
      }
    },
    [format, source],
  );

  const switchFormat = (next) => {
    setFormat(next);
    // 已有输入时切换格式立即按新格式重算，避免预览与下载不一致。
    if (source.trim()) runConvert(source, next);
  };

  const readFile = async (file) => {
    if (!file) return;
    try {
      const text = await file.text();
      setSource(text);
      await runConvert(text);
      toast(`已读取 ${file.name}`, "success");
    } catch (err) {
      setError(err?.message || "读取文件失败");
    }
  };

  const pasteFromClipboard = async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (!text.trim()) {
        toast("剪贴板是空的", "warning");
        return;
      }
      setSource(text);
      await runConvert(text);
      toast("已从剪贴板读取", "success");
    } catch {
      toast("读取剪贴板被浏览器拒绝，请手动粘贴", "warning");
    }
  };

  const download = () => {
    if (!payloadRef.current) return;
    const blob = new Blob([payloadRef.current], {
      type: "application/json;charset=utf-8",
    });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = `accounts_${format}.json`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
    toast(`已生成 ${format} 格式文件`, "success");
  };

  const copy = async () => {
    if (!preview) return;
    try {
      await navigator.clipboard.writeText(preview);
      toast("已复制到剪贴板", "success");
    } catch {
      toast("复制失败，请手动选择", "warning");
    }
  };

  const activeFormat = OUTPUT_FORMATS.find((item) => item.value === format);

  return (
    <div className="space-y-4">
      <header className="space-y-1">
        <div className="text-[11px] uppercase tracking-wide text-slate-400">
          CREDENTIAL WORKSPACE
        </div>
        <h1 className="text-lg font-semibold text-slate-800">格式转换</h1>
        <p className="text-[13px] text-slate-500">
          粘贴或拖入 GPT / Claude 凭据，转换成 12 种下游可直接导入的格式。转换在本地完成，不上传。
        </p>
      </header>

      <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
        {/* 左：输入 */}
        <section className="flex flex-col rounded-lg border border-slate-200 bg-white">
          <div className="flex items-center justify-between gap-2 border-b border-slate-100 px-4 py-3">
            <div>
              <div className="text-[11px] uppercase tracking-wide text-slate-400">输入源</div>
              <div className="text-[14px] font-medium text-slate-700">GPT / Claude 数据</div>
            </div>
            <div className="flex items-center gap-2">
              <input
                ref={fileRef}
                type="file"
                accept=".json,.jsonl,.ndjson,.txt"
                className="hidden"
                onChange={(event) => {
                  readFile(event.target.files?.[0]);
                  event.target.value = "";
                }}
              />
              <Button
                variant="secondary"
                icon={<Upload size={13} />}
                onClick={() => fileRef.current?.click()}
              >
                文件
              </Button>
              <Button
                variant="secondary"
                icon={<Clipboard size={13} />}
                onClick={pasteFromClipboard}
              >
                读取剪贴板
              </Button>
            </div>
          </div>

          <div className="px-4 pt-3">
            <div
              onDragOver={(event) => {
                event.preventDefault();
                setDragOver(true);
              }}
              onDragLeave={() => setDragOver(false)}
              onDrop={(event) => {
                event.preventDefault();
                setDragOver(false);
                readFile(event.dataTransfer.files?.[0]);
              }}
              onClick={() => fileRef.current?.click()}
              className={
                dragOver
                  ? "flex cursor-pointer items-center gap-3 rounded-md border border-dashed border-emerald-400 bg-emerald-50 px-3 py-2.5"
                  : "flex cursor-pointer items-center gap-3 rounded-md border border-dashed border-slate-300 bg-slate-50 px-3 py-2.5 hover:border-slate-400"
              }
            >
              <FileJson size={16} className="shrink-0 text-slate-500" />
              <div className="min-w-0 flex-1">
                <div className="text-[13px] font-medium text-slate-700">拖入账号文件</div>
                <div className="text-[11px] text-slate-400">
                  JSON / JSONL / TXT，支持 sub2api、CPA、Codex、AxonHub 等
                </div>
              </div>
            </div>
          </div>

          <div className="flex min-h-0 flex-1 flex-col px-4 py-3">
            <textarea
              value={source}
              onChange={(event) => setSource(event.target.value)}
              placeholder={"粘贴 GPT / Claude JSON、JSONL，或 sk-ant-* 凭据"}
              spellCheck={false}
              className="min-h-[300px] w-full flex-1 resize-none rounded-md border border-slate-200 bg-white p-3 font-mono text-[11.5px] leading-relaxed text-slate-700 outline-none focus:border-slate-400"
            />
          </div>

          <div className="flex items-center justify-between gap-2 border-t border-slate-100 px-4 py-2.5">
            <span className="text-[12px] text-slate-400">
              {source.trim() ? `${source.length} 字符` : "等待输入"}
            </span>
            <div className="flex items-center gap-2">
              {source ? (
                <Button
                  variant="secondary"
                  icon={<X size={13} />}
                  onClick={() => {
                    setSource("");
                    setOutput("");
                    setSummary(null);
                    setError("");
                    payloadRef.current = "";
                  }}
                >
                  清空
                </Button>
              ) : null}
              <Button variant="secondary" onClick={() => setSource(SAMPLE)}>
                载入示例
              </Button>
            </div>
          </div>
        </section>

        {/* 右：输出 */}
        <section className="flex flex-col rounded-lg border border-slate-200 bg-white">
          <div className="space-y-2.5 border-b border-slate-100 px-4 py-3">
            <div className="flex items-center justify-between gap-2">
              <div>
                <div className="text-[11px] uppercase tracking-wide text-slate-400">输出格式</div>
                <div className="text-[12px] text-slate-400">{activeFormat?.hint}</div>
              </div>
              <div className="flex items-center gap-2">
                <Button
                  variant="secondary"
                  icon={revealSecrets ? <EyeOff size={13} /> : <Eye size={13} />}
                  onClick={() => setRevealSecrets((prev) => !prev)}
                >
                  {revealSecrets ? "隐藏凭据" : "显示凭据"}
                </Button>
                <Button
                  icon={<ArrowRightLeft size={13} />}
                  onClick={() => runConvert(source)}
                  loading={busy}
                  disabled={!source.trim()}
                >
                  转换
                </Button>
              </div>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {OUTPUT_FORMATS.map((item) => {
                const active = item.value === format;
                return (
                  <button
                    key={item.value}
                    type="button"
                    onClick={() => switchFormat(item.value)}
                    title={item.hint}
                    className={
                      active
                        ? "rounded-md border border-slate-800 bg-slate-800 px-2.5 py-1 text-[12px] text-white"
                        : "rounded-md border border-slate-200 bg-white px-2.5 py-1 text-[12px] text-slate-600 hover:border-slate-300"
                    }
                  >
                    {item.label}
                  </button>
                );
              })}
            </div>
          </div>

          <div className="flex min-h-0 flex-1 flex-col px-4 py-3">
            <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
              <span className="flex items-center gap-1.5 text-[12px] text-slate-500">
                <FileJson size={13} /> 输出预览
                {summary ? (
                  <Badge color="info" dot>
                    {summary.count} 个账号
                    {summary.detected?.length
                      ? ` · 识别为 ${summary.detected.join(", ")}`
                      : ""}
                  </Badge>
                ) : null}
                {!revealSecrets && preview ? (
                  <span className="text-[11px] text-slate-400">（凭据已掩码）</span>
                ) : null}
              </span>
              <div className="flex items-center gap-2">
                <Button
                  variant="secondary"
                  icon={<Copy size={13} />}
                  onClick={copy}
                  disabled={!preview}
                >
                  复制
                </Button>
                <Button
                  icon={<Download size={13} />}
                  onClick={download}
                  disabled={!payloadRef.current}
                >
                  下载
                </Button>
              </div>
            </div>
            <pre className="min-h-[300px] flex-1 overflow-auto rounded-md bg-slate-950 p-3 text-[11.5px] leading-relaxed text-slate-100">
              {busy ? (
                <span className="inline-flex items-center gap-2 text-slate-300">
                  <Loader2 size={13} className="animate-spin" /> 转换中…
                </span>
              ) : (
                preview || "粘贴凭据后点「转换」"
              )}
            </pre>
          </div>
        </section>
      </div>

      {error ? (
        <div className="rounded-md border border-red-200 bg-red-50 px-3 py-2 text-[12px] text-red-700">
          {error}
        </div>
      ) : null}

      <p className="flex items-center gap-1.5 text-[11px] text-slate-400">
        <FolderOpen size={12} />
        转换只处理你粘贴的内容，不读取账号库、不发起上游请求；下载文件含完整凭据，请按密码级别保管。
      </p>
    </div>
  );
}
