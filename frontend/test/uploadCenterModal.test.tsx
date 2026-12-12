import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";

type UploadJobResult = {
  success: number;
  failed: number;
  count: number;
  group_ids?: number[];
  concurrency?: number;
  remote_total?: number;
  results: unknown[];
  errors: unknown[];
};

type UploadRequestBody = {
  ids?: number[];
  group_ids?: number[];
  concurrency?: number;
  only_not_uploaded?: boolean;
  include_token_error?: boolean;
};

// 记录两个下游分别被调用了什么，用于断言「只勾一个目标时另一个不发请求」
const calls: {
  groups: number;
  sub2apiCreate: UploadRequestBody[];
  chatgpt2apiCreate: UploadRequestBody[];
} = {
  groups: 0,
  sub2apiCreate: [],
  chatgpt2apiCreate: [],
};

// 远端分组列表：可被单个用例改写（如「无分组可选」场景）
const groupsPayload: Array<{ id: number; name: string; platform: string; status: string }> = [
  { id: 42, name: "主池", platform: "openai", status: "active" },
];

const makeJob = (result: UploadJobResult) => ({
  job_id: "job-1",
  status: "completed",
  total: 1,
  processed: 1,
  success: result.success,
  failed: result.failed,
  current_email: "",
  result,
});

const sub2apiResult: UploadJobResult = {
  success: 2, failed: 0, count: 2, group_ids: [42], concurrency: 3, results: [], errors: [],
};
const chatgpt2apiResult: UploadJobResult = {
  success: 1, failed: 0, count: 1, remote_total: 10, results: [], errors: [],
};

vi.mock("../src/api", () => ({
  api: {
    sub2api: {
      groups: vi.fn(async () => {
        calls.groups += 1;
        return groupsPayload.map((g) => ({ ...g }));
      }),
      createUploadJob: vi.fn(async (body: UploadRequestBody) => {
        calls.sub2apiCreate.push(body);
        return makeJob(sub2apiResult);
      }),
      uploadJob: vi.fn(async () => makeJob(sub2apiResult)),
    },
    chatgpt2api: {
      createUploadJob: vi.fn(async (body: UploadRequestBody) => {
        calls.chatgpt2apiCreate.push(body);
        return makeJob(chatgpt2apiResult);
      }),
      uploadJob: vi.fn(async () => makeJob(chatgpt2apiResult)),
    },
  },
}));

vi.mock("../src/context/AppContext", () => ({
  useApp: () => ({ t: (v: string) => v, toast: () => {} }),
}));

import UploadCenterModal from "../src/pages/UploadCenterModal";

type TestAccount = {
  id: number;
  email: string;
  has_access_token: boolean;
  sub2api_upload_summary: null;
  chatgpt2api_upload_summary: null;
};

const accounts: TestAccount[] = [
  { id: 1, email: "a@b.com", has_access_token: true, sub2api_upload_summary: null, chatgpt2api_upload_summary: null },
  { id: 2, email: "c@d.com", has_access_token: true, sub2api_upload_summary: null, chatgpt2api_upload_summary: null },
];

const baseProps = () => ({
  open: true,
  onClose: vi.fn(),
  accounts,
  selectedIds: [1, 2],
  settings: { sub2api_group_ids: "42" },
  toast: vi.fn(),
  onUploaded: vi.fn(),
});

beforeEach(() => {
  calls.groups = 0;
  calls.sub2apiCreate.length = 0;
  calls.chatgpt2apiCreate.length = 0;
  groupsPayload.length = 0;
  groupsPayload.push({ id: 42, name: "主池", platform: "openai", status: "active" });
});

describe("UploadCenterModal", () => {
  it("两个目标默认都勾选，并显示可上传账号数", async () => {
    render(<UploadCenterModal {...baseProps()} />);
    expect(screen.getByRole("dialog", { name: "上传到下游" })).toBeTruthy();
    const boxes = screen.getAllByRole("checkbox") as HTMLInputElement[];
    // 前两个是目标 checkbox，默认都勾
    expect(boxes[0].checked).toBe(true);
    expect(boxes[1].checked).toBe(true);
    expect(screen.getByText("可上传 2 个")).toBeTruthy();
  });

  it("取消勾选 Sub2API 后不再拉取分组、也不发起 Sub2API 任务", async () => {
    const user = userEvent.setup();
    render(<UploadCenterModal {...baseProps()} />);
    // 弹窗默认两个目标都勾选，因此打开时会先拉一次分组（属正常行为）
    await waitFor(() => expect(calls.groups).toBe(1));
    const groupsAfterOpen = calls.groups;

    await user.click(screen.getAllByRole("checkbox")[0]);          // 取消 Sub2API
    await waitFor(() => expect(calls.groups).toBe(groupsAfterOpen)); // 取消后不再新增请求
    await user.click(screen.getByRole("button", { name: /开始上传/ }));

    await waitFor(() => expect(calls.chatgpt2apiCreate.length).toBe(1));
    expect(calls.sub2apiCreate.length).toBe(0);
    // 单实例池的请求体不应带分组/并发
    expect("group_ids" in calls.chatgpt2apiCreate[0]).toBe(false);
    expect("concurrency" in calls.chatgpt2apiCreate[0]).toBe(false);
  });

  it("两个目标都勾时并行发起，各自带正确的请求体", async () => {
    const user = userEvent.setup();
    render(<UploadCenterModal {...baseProps()} />);
    await waitFor(() => expect(screen.getByText(/主池/)).toBeTruthy());
    await user.click(screen.getByRole("button", { name: /开始上传/ }));

    await waitFor(() => expect(calls.sub2apiCreate.length).toBe(1));
    expect(calls.chatgpt2apiCreate.length).toBe(1);
    expect(calls.sub2apiCreate[0].group_ids).toEqual([42]);
    expect(calls.sub2apiCreate[0].concurrency).toBe(3);
    expect(calls.chatgpt2apiCreate[0].ids).toEqual([1, 2]);
  });

  it("两个目标都成功后各自渲染结果卡", async () => {
    const user = userEvent.setup();
    render(<UploadCenterModal {...baseProps()} />);
    await user.click(screen.getByRole("button", { name: /开始上传/ }));

    // 结果卡里带「目标分组」与「远端总数」，分别只属于 Sub2API / ChatGPT2API
    await waitFor(() => expect(screen.getByText(/目标分组 42/)).toBeTruthy());
    expect(screen.getByText(/远端总数 10/)).toBeTruthy();
    expect(screen.getByText(/成功 2/)).toBeTruthy();
    expect(screen.getByText(/成功 1/)).toBeTruthy();
  });

  it("Sub2API 分组为空且无分组可选时按钮禁用并给出阻塞原因", async () => {
    groupsPayload.length = 0; // 远端没有可选分组
    const props = baseProps();
    props.settings = {} as { sub2api_group_ids: string };
    render(<UploadCenterModal {...props} />);
    await waitFor(() => expect(screen.getByText(/请为 Sub2API 指定至少一个有效分组 ID/)).toBeTruthy());
    expect((screen.getByRole("button", { name: /开始上传/ }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("没有 access token 的账号时按钮禁用", async () => {
    const props = baseProps();
    props.accounts = [{ id: 1, email: "x@y.com", has_access_token: false, sub2api_upload_summary: null, chatgpt2api_upload_summary: null }];
    props.selectedIds = [1];
    render(<UploadCenterModal {...props} />);
    await waitFor(() => expect(screen.getByText(/所选账号缺少 access token/)).toBeTruthy());
    expect((screen.getByRole("button", { name: /开始上传/ }) as HTMLButtonElement).disabled).toBe(true);
  });
});
