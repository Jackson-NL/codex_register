import { describe, it, expect, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import React from "react";

// 锁死两件事，防止以后再退化：
//  1) 目标的复选框必须能被「目标名」精确定位（嵌套 label 会让可访问名被表单文案污染）；
//  2) 分组输入框必须只命中一个元素（嵌套 label 会让它同时命中复选框）。
vi.mock("../src/api", () => ({
  api: {
    sub2api: {
      groups: vi.fn(async () => [{ id: 42, name: "主池", platform: "openai", status: "active" }]),
      createUploadJob: vi.fn(),
      uploadJob: vi.fn(),
    },
    chatgpt2api: { createUploadJob: vi.fn(), uploadJob: vi.fn() },
  },
}));

vi.mock("../src/context/AppContext", () => ({
  useApp: () => ({ t: (v: string) => v, toast: () => {} }),
}));

import UploadCenterModal from "../src/pages/UploadCenterModal";

const accounts = [
  {
    id: 1, email: "a@b.com", has_access_token: true,
    sub2api_upload_summary: null, chatgpt2api_upload_summary: null,
  },
];

const props = () => ({
  open: true,
  onClose: vi.fn(),
  accounts,
  selectedIds: [1],
  settings: { sub2api_group_ids: "42" },
  toast: vi.fn(),
  onUploaded: vi.fn(),
});

describe("UploadCenterModal 的可访问性契约", () => {
  it("目标复选框按名字可精确定位，可访问名不被统计文案污染", async () => {
    render(<UploadCenterModal {...props()} />);
    const sub = screen.getByRole("checkbox", { name: "Sub2API" });
    const gpt = screen.getByRole("checkbox", { name: "ChatGPT2API" });
    expect(sub).toBeTruthy();
    expect(gpt).toBeTruthy();
    // 名字里不应混进「已上传 / 未上传 / 异常」这类统计文案
    for (const box of [sub, gpt]) {
      const name = box.getAttribute("aria-label") || "";
      expect(name).not.toMatch(/已上传|未上传|异常/);
    }
  });

  it("分组 ID 输入框只命中一个元素（不再与复选框同名）", async () => {
    render(<UploadCenterModal {...props()} />);
    await waitFor(() => expect(screen.getByText(/主池/)).toBeTruthy());
    const inputs = screen.getAllByLabelText("指定分组 ID（可填多个）");
    expect(inputs).toHaveLength(1);
    expect((inputs[0] as HTMLInputElement).type).toBe("text");
  });

  it("弹窗内不存在 label 嵌套 label（会破坏所有文本框的语义）", async () => {
    const { container } = render(<UploadCenterModal {...props()} />);
    await waitFor(() => expect(screen.getByText(/主池/)).toBeTruthy());
    const nested = container.querySelectorAll("label label");
    expect(nested.length).toBe(0);
  });
});
