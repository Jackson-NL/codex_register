import asyncio
import unittest

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api import chatgpt2api as chatgpt2api_api
from app.db import Base
from app.models import Account, AccountChatGPT2ApiUpload
from app.services.chatgpt2api import (
    CHATGPT2API_IMPORT_CHUNK,
    ChatGPT2APIClient,
    ChatGPT2APIError,
    UPLOAD_STATUS_ERROR,
    UPLOAD_STATUS_NOT_UPLOADED,
    UPLOAD_STATUS_REPLACED,
    UPLOAD_STATUS_TOKEN_ERROR,
    UPLOAD_STATUS_UPLOADED,
    UPLOAD_STATUS_UP_TO_DATE,
    _local_token_preview,
    _preview_matches,
    _preview_suffix,
    build_chatgpt2api_account_payload,
    filter_chatgpt2api_upload_accounts,
    write_chatgpt2api_upload_status_rows,
)


LONG_TOKEN_A = "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.aaaa1111bbbb2222cccc3333SIGN"
LONG_TOKEN_B = "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.aaaa1111bbbb2222cccc4444MARK"


class FakeResponse:
    def __init__(self, status_code, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else ""

    def json(self):
        return self._payload


class PreviewHelperTests(unittest.TestCase):
    def test_preview_suffix_and_match(self):
        self.assertEqual(_preview_suffix("abc123...wxyz"), "wxyz")
        self.assertEqual(_preview_suffix("********"), "")
        self.assertEqual(_local_token_preview(LONG_TOKEN_A), f"{LONG_TOKEN_A[:6]}...{LONG_TOKEN_A[-4:]}")
        self.assertEqual(_local_token_preview("short"), "********")
        self.assertTrue(_preview_matches("abc123...SIGN", LONG_TOKEN_A))
        self.assertFalse(_preview_matches("abc123...SIGN", LONG_TOKEN_B))
        # token 过短时远端是 ********，无法比对，按不匹配处理（安全方向：删旧传新）。
        self.assertFalse(_preview_matches("********", "shorttoken"))


class PayloadTests(unittest.TestCase):
    def test_payload_includes_credentials_and_source(self):
        account = Account(
            id=1,
            phone="15550001111",
            email="person@example.com",
            password="secret-pass",
            access_token=LONG_TOKEN_A,
            refresh_token="rt-token",
            id_token="id-token",
            account_id="acc-123",
            user_id="user-456",
            plan_type="free",
            totp_secret="JBSWY3DPEHPK3PXP",
            proxy="http://127.0.0.1:7890",
        )
        payload = build_chatgpt2api_account_payload(account)
        self.assertEqual(payload["access_token"], LONG_TOKEN_A)
        self.assertEqual(payload["email"], "person@example.com")
        self.assertEqual(payload["login_password"], "secret-pass")
        self.assertEqual(payload["two_factor_secret"], "JBSWY3DPEHPK3PXP")
        self.assertEqual(payload["refresh_token"], "rt-token")
        self.assertEqual(payload["id_token"], "id-token")
        self.assertEqual(payload["source_type"], "openai-register")
        self.assertEqual(payload["status"], "正常")
        self.assertTrue(payload["enabled"])
        # 本地代理地址对远端不可达，不上传 proxy。
        self.assertNotIn("proxy", payload)

    def test_payload_rejects_missing_access_token(self):
        account = Account(id=1, phone="15550001111", email="person@example.com")
        with self.assertRaises(ValueError):
            build_chatgpt2api_account_payload(account)


class UploadDecisionTests(unittest.IsolatedAsyncioTestCase):
    def _account(self, **overrides):
        fields = {
            "id": 1,
            "phone": "15550001111",
            "email": "person@example.com",
            "password": "secret-pass",
            "access_token": LONG_TOKEN_A,
        }
        fields.update(overrides)
        return Account(**fields)

    async def _run_upload(self, accounts, remote_items, request):
        client = ChatGPT2APIClient(base_url="https://chatgpt2api.example", admin_key="key", request=request)
        return await client.upload_accounts(accounts)

    async def test_missing_access_token_records_token_error_without_remote_calls(self):
        calls = []

        async def request(method, url, headers, json=None):
            calls.append((method, url, json))
            return FakeResponse(200, {"items": [], "total": 0})

        result = await self._run_upload([self._account(access_token="")], [], request)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["errors"][0]["kind"], "token_error")
        self.assertEqual(calls, [])

    async def test_remote_same_token_marks_up_to_date_without_import(self):
        calls = []

        async def request(method, url, headers, json=None):
            calls.append((method, url, json))
            if method == "GET":
                return FakeResponse(200, {"items": [{"email": "person@example.com", "token_preview": _local_token_preview(LONG_TOKEN_A), "status": "正常"}], "total": 1})
            return FakeResponse(200, {})

        result = await self._run_upload([self._account()], [], request)
        self.assertEqual(result["success"], 1)
        self.assertEqual(result["results"][0]["action"], UPLOAD_STATUS_UP_TO_DATE)
        self.assertEqual(result["import_added"], 0)
        # 列表一次请求，无删除/导入调用。
        self.assertEqual([call[0] for call in calls], ["GET"])

    async def test_remote_different_token_deletes_then_imports(self):
        calls = []

        async def request(method, url, headers, json=None):
            calls.append((method, url, json))
            if method == "GET":
                return FakeResponse(200, {"items": [{"email": "person@example.com", "token_preview": _local_token_preview(LONG_TOKEN_B), "status": "正常"}], "total": 1})
            if method == "DELETE":
                # 首轮命中删除一条；之后该 email 已不存在，进入 missing 列表。
                if len([call for call in calls if call[0] == "DELETE"]) > 1:
                    return FakeResponse(200, {"removed": 0, "errors": list((json or {}).get("tokens", []))})
                return FakeResponse(200, {"removed": 1, "errors": []})
            return FakeResponse(200, {"added": 1, "skipped": 0, "items": []})

        result = await self._run_upload([self._account()], [], request)
        self.assertEqual(result["success"], 1)
        self.assertEqual(result["results"][0]["action"], UPLOAD_STATUS_REPLACED)
        self.assertEqual(result["deleted_remote"], 1)
        self.assertEqual(result["import_added"], 1)
        # 第二轮 DELETE 是删除后的复核轮（远端 missing 才终止），确认无残留重复。
        methods = [call[0] for call in calls]
        self.assertEqual(methods, ["GET", "DELETE", "DELETE", "POST"])
        self.assertEqual(calls[1][2], {"tokens": ["person@example.com"]})
        self.assertEqual(calls[3][2]["accounts"][0]["access_token"], LONG_TOKEN_A)

    async def test_remote_duplicate_email_entries_removed_across_rounds(self):
        calls = []
        delete_rounds = 0

        async def request(method, url, headers, json=None):
            nonlocal delete_rounds
            calls.append((method, url, json))
            if method == "GET":
                return FakeResponse(200, {"items": [{"email": "person@example.com", "token_preview": _local_token_preview(LONG_TOKEN_B)}], "total": 1})
            if method == "DELETE":
                delete_rounds += 1
                if delete_rounds <= 2:
                    return FakeResponse(200, {"removed": 1, "errors": []})
                return FakeResponse(200, {"removed": 0, "errors": list((json or {}).get("tokens", []))})
            return FakeResponse(200, {"added": 1, "skipped": 0, "items": []})

        result = await self._run_upload([self._account()], [], request)
        # 远端同 email 有两条旧条目：两轮各删一条后第三轮返回 missing，循环终止。
        self.assertEqual(result["deleted_remote"], 2)
        delete_calls = [call for call in calls if call[0] == "DELETE"]
        self.assertEqual(len(delete_calls), 3)

    async def test_no_remote_entry_imports_directly(self):
        calls = []

        async def request(method, url, headers, json=None):
            calls.append((method, url, json))
            if method == "GET":
                return FakeResponse(200, {"items": [], "total": 0})
            return FakeResponse(200, {"added": 1, "skipped": 0, "items": []})

        result = await self._run_upload([self._account()], [], request)
        self.assertEqual(result["success"], 1)
        self.assertEqual(result["results"][0]["action"], UPLOAD_STATUS_UPLOADED)
        methods = [call[0] for call in calls]
        self.assertEqual(methods, ["GET", "POST"])

    async def test_import_failure_marks_chunk_errors(self):
        async def request(method, url, headers, json=None):
            if method == "GET":
                return FakeResponse(200, {"items": [], "total": 0})
            return FakeResponse(500, text="boom")

        result = await self._run_upload([self._account()], [], request)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["success"], 0)
        self.assertIn("HTTP 500", result["errors"][0]["error"])

    async def test_import_chunks_large_batches(self):
        calls = []
        accounts = [self._account(id=index + 1, phone=f"1555000{index:05d}", email=f"user{index}@example.com") for index in range(CHATGPT2API_IMPORT_CHUNK + 1)]

        async def request(method, url, headers, json=None):
            calls.append((method, url, json))
            if method == "GET":
                return FakeResponse(200, {"items": [], "total": 0})
            return FakeResponse(200, {"added": len(json["accounts"]), "skipped": 0, "items": []})

        result = await self._run_upload(accounts, [], request)
        self.assertEqual(result["success"], len(accounts))
        import_calls = [call for call in calls if call[0] == "POST"]
        self.assertEqual(len(import_calls), 2)
        self.assertEqual(len(import_calls[0][2]["accounts"]), CHATGPT2API_IMPORT_CHUNK)
        self.assertEqual(len(import_calls[1][2]["accounts"]), 1)


class ClientAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_admin_key_raises_before_request(self):
        client = ChatGPT2APIClient(base_url="https://chatgpt2api.example", admin_key="")
        with self.assertRaises(ChatGPT2APIError) as context:
            await client._headers()
        self.assertTrue(context.exception.fatal)

    async def test_401_maps_to_fatal_auth_error(self):
        async def request(method, url, headers, json=None):
            self.assertEqual(headers["X-API-Key"], "key")
            return FakeResponse(401, text="unauthorized")

        client = ChatGPT2APIClient(base_url="https://chatgpt2api.example", admin_key="key", request=request)
        with self.assertRaises(ChatGPT2APIError) as context:
            await client.list_accounts()
        self.assertTrue(context.exception.fatal)
        self.assertIn("Admin Key", str(context.exception))


class StatusRowTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=engine)
        self.session = sessionmaker(bind=engine)()
        self.session.add(Account(id=1, phone="15550001111", email="person@example.com", access_token=LONG_TOKEN_A))
        self.session.commit()
        self.account = self.session.get(Account, 1)

    def tearDown(self):
        self.session.close()

    def test_filter_skips_synced_and_token_error(self):
        self.session.add(AccountChatGPT2ApiUpload(account_id=1, email="person@example.com", status=UPLOAD_STATUS_UPLOADED))
        self.session.commit()
        selected, skipped = filter_chatgpt2api_upload_accounts(self.session, [self.account], only_not_uploaded=True)
        self.assertEqual(selected, [])
        self.assertEqual(skipped[0]["reason"], "已同步过，被「只传未同步」过滤")

        row = self.session.get(AccountChatGPT2ApiUpload, 1)
        row.status = UPLOAD_STATUS_TOKEN_ERROR
        self.session.commit()
        selected, skipped = filter_chatgpt2api_upload_accounts(self.session, [self.account])
        self.assertEqual(selected, [])
        self.assertIn("token_error", skipped[0]["reason"])

        selected, _ = filter_chatgpt2api_upload_accounts(self.session, [self.account], include_token_error=True)
        self.assertEqual(len(selected), 1)

    def test_write_rows_maps_actions_and_upserts(self):
        result = {
            "results": [
                {"account_id": 1, "email": "person@example.com", "action": UPLOAD_STATUS_REPLACED, "token_preview": _local_token_preview(LONG_TOKEN_A), "remote_status": "正常"},
            ],
            "errors": [],
        }
        write_chatgpt2api_upload_status_rows(self.session, [self.account], result)
        self.session.commit()
        row = self.session.query(AccountChatGPT2ApiUpload).one()
        self.assertEqual(row.status, UPLOAD_STATUS_REPLACED)
        self.assertEqual(row.token_preview, _local_token_preview(LONG_TOKEN_A))
        self.assertIsNotNone(row.uploaded_at)

        # 再写一次 up_to_date：同一行更新而非新增（account_id 唯一）。
        result = {
            "results": [
                {"account_id": 1, "email": "person@example.com", "action": UPLOAD_STATUS_UP_TO_DATE, "token_preview": _local_token_preview(LONG_TOKEN_A), "remote_status": "正常"},
            ],
            "errors": [],
        }
        write_chatgpt2api_upload_status_rows(self.session, [self.account], result)
        self.session.commit()
        self.assertEqual(self.session.query(AccountChatGPT2ApiUpload).count(), 1)
        row = self.session.query(AccountChatGPT2ApiUpload).one()
        self.assertEqual(row.status, UPLOAD_STATUS_UP_TO_DATE)

    def test_write_rows_records_error_and_missing(self):
        result = {"results": [], "errors": [{"account_id": 1, "email": "person@example.com", "error": "导入失败", "kind": ""}]}
        write_chatgpt2api_upload_status_rows(self.session, [self.account], result, missing_ids=[99])
        self.session.commit()
        rows = self.session.query(AccountChatGPT2ApiUpload).all()
        by_account = {row.account_id: row for row in rows}
        self.assertEqual(by_account[1].status, UPLOAD_STATUS_ERROR)
        self.assertEqual(by_account[1].last_error, "导入失败")
        # 账号 99 本地不存在：不能为它写状态行（FK 约束），只在响应 errors 里提示。
        self.assertEqual(len(rows), 1)


class RouteTests(unittest.IsolatedAsyncioTestCase):
    class FakeClient:
        def __init__(self):
            self.uploaded = None

        async def upload_accounts(self, accounts, progress_callback=None):
            self.uploaded = [account.id for account in accounts]
            if progress_callback:
                for account in accounts:
                    await progress_callback({"account_id": account.id, "email": account.email, "status": "success"})
            return {
                "count": len(accounts),
                "success": len(accounts),
                "failed": 0,
                "results": [
                    {"account_id": account.id, "email": account.email, "action": UPLOAD_STATUS_UPLOADED, "token_preview": _local_token_preview(account.access_token), "remote_status": "正常"}
                    for account in accounts
                ],
                "errors": [],
                "remote_total": 0,
                "import_added": len(accounts),
                "import_skipped": 0,
                "deleted_remote": 0,
                "residual_duplicates": [],
            }

        async def list_accounts(self):
            return []

        async def aclose(self):
            return None

    def setUp(self):
        engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        self.session_factory = sessionmaker(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.session = sessionmaker(bind=engine)()
        self.session.add(
            Account(id=1, phone="15550001111", email="person@example.com", password="password", access_token=LONG_TOKEN_A)
        )
        self.session.commit()
        self.fake_client = RouteTests.FakeClient()
        self.original_factory = chatgpt2api_api.chatgpt2api_client_from_settings
        chatgpt2api_api.chatgpt2api_client_from_settings = lambda **kwargs: self.fake_client
        self.original_session_local = chatgpt2api_api.SessionLocal
        chatgpt2api_api.SessionLocal = self.session_factory

    def tearDown(self):
        chatgpt2api_api.chatgpt2api_client_from_settings = self.original_factory
        chatgpt2api_api.SessionLocal = self.original_session_local
        self.session.close()

    async def test_upload_route_writes_status_rows(self):
        payload = chatgpt2api_api.ChatGPT2APIUploadBody(ids=[1])
        result = await chatgpt2api_api.upload_to_chatgpt2api(payload, self.session)
        self.assertEqual(result["success"], 1)
        self.assertEqual(self.fake_client.uploaded, [1])
        row = self.session.query(AccountChatGPT2ApiUpload).one()
        self.assertEqual(row.status, UPLOAD_STATUS_UPLOADED)

    async def test_upload_route_skips_missing_account(self):
        payload = chatgpt2api_api.ChatGPT2APIUploadBody(ids=[1, 99])
        result = await chatgpt2api_api.upload_to_chatgpt2api(payload, self.session)
        self.assertEqual(result["success"], 1)
        self.assertEqual(result["errors"][-1]["account_id"], 99)
        self.assertIn("本地账号不存在", result["errors"][-1]["error"])
        # 不存在的账号不写状态行（FK 约束）。
        self.assertEqual(self.session.query(AccountChatGPT2ApiUpload).count(), 1)

    async def test_upload_job_completes_with_progress(self):
        payload = chatgpt2api_api.ChatGPT2APIUploadBody(ids=[1])
        created = await chatgpt2api_api.create_chatgpt2api_upload_job(payload, self.session)
        state = created
        for _ in range(10):
            await asyncio.sleep(0)
            state = chatgpt2api_api.get_chatgpt2api_upload_job(created["job_id"])
            if state["status"] == "completed":
                break
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["success"], 1)
        self.assertEqual(state["result"]["import_added"], 1)
        task = chatgpt2api_api._UPLOAD_JOBS.get(created["job_id"], {}).get("task")
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_upload_status_route_filters_by_status(self):
        self.session.add(AccountChatGPT2ApiUpload(account_id=1, email="person@example.com", status=UPLOAD_STATUS_UPLOADED))
        self.session.commit()
        data = chatgpt2api_api.list_chatgpt2api_upload_status(status="uploaded", db=self.session)
        self.assertEqual(data["total"], 1)
        data = chatgpt2api_api.list_chatgpt2api_upload_status(status=UPLOAD_STATUS_ERROR, db=self.session)
        self.assertEqual(data["total"], 0)

    async def test_upload_status_route_rejects_unknown_status(self):
        with self.assertRaises(HTTPException) as context:
            chatgpt2api_api.list_chatgpt2api_upload_status(status="bogus", db=self.session)
        self.assertEqual(context.exception.status_code, 400)

    async def test_unknown_job_returns_404(self):
        with self.assertRaises(HTTPException) as context:
            chatgpt2api_api.get_chatgpt2api_upload_job("missing-job")
        self.assertEqual(context.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
