import { describe, it, expect, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";

// 复现「真实 job 生命周期」：首次 created 返回 running，之后轮询才 completed。
// 旧测试的 mock 让 createUploadJob 直接返回 completed，绕过了 while 轮询循环，
// 因此把 mounted 相关的 bug 完全遮住了。
type UploadJobResult = {
  success: number;
  failed: number;
  count: number;
  remote_total?: number;
  results: unknown[];
  errors: unknown[];
};

const makeJob = (status: string, result: UploadJobResult | null) => ({
  job_id: "job-1",
  status,
  total: 1,
  processed: status === "completed" ? 1 : 0,
  success: result?.success ?? 0,
  failed: result?.failed ?? 0,
  current_email: "",
  result: status === "completed" ? result : null,
});

const doneResult: UploadJobResult = {
  success: 1, failed: 0, count: 1, remote_total: 10, results: [], errors: [],
};

vi.mock("../src/api", () => ({
  api: {
    sub2api: {
      groups: vi.fn(async () => []),
      createUploadJob: vi.fn(async () => makeJob("running", null)),
      uploadJob: vi.fn(async () => makeJob("completed", doneResult)),
    },
    chatgpt2api: {
      createUploadJob: vi.fn(async () => makeJob("running", null)),
      uploadJob: vi.fn(async () => makeJob("completed", doneResult)),
    },
  },
}));

vi.mock("../src/context/AppContext", () => ({
  useApp: () => ({ t: (v: string) => v, toast: () => {} }),
}));

import UploadCenterModal from "../src/pages/UploadCenterModal";

const accounts = [
  { id: 1, email: "a@b.com", has_access_token: true, sub2api_upload_summary: null, chatgpt2api_upload_summary: null },
];

describe("轮询循环里的 mounted 判断（StrictMode 双跑 effect）", () => {
  it("只勾 ChatGPT2API 并走到轮询时，不应报「已离开页面」", async () => {
    const user = userEvent.setup();
    const toast = vi.fn();
    // StrictMode：dev 下 effect 会 mount → cleanup → mount，必须模拟
    render(
      <React.StrictMode>
        <UploadCenterModal
          open
          onClose={vi.fn()}
          accounts={accounts}
          selectedIds={[1]}
          settings={{}}
          toast={toast}
          onUploaded={vi.fn()}
        />
      </React.StrictMode>,
    );

    // 取消 Sub2API 目标，只留 ChatGPT2API
    await user.click(screen.getAllByRole("checkbox")[0]);
    await user.click(screen.getByRole("button", { name: /开始上传/ }));

    // 关键断言：走到轮询后必须拿到成功结果卡（「远端总数 10」只在 success 分支渲染）。
    // 若 mounted 被 StrictMode 的 cleanup 永久置 false，会走 failed 分支并渲染
    // 「ChatGPT2API 上传失败 / 已离开页面」。
    await waitFor(() => expect(screen.getByText(/远端总数 10/)).toBeTruthy(), { timeout: 4000 });
    expect(screen.queryByText(/已离开页面/)).toBeNull();
    expect(screen.queryByText(/ChatGPT2API 上传失败/)).toBeNull();
  }, 10000);
});
