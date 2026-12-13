"""素材提交：默认跳过已发过的行；勾选允许重发后可以再次导入。

不连生产库，不发信。导入决策用伪造的发信记录和账号池跑真实的
create_job_from_excel / parse_material_xlsx。
"""
import io
import json
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage

import mail_access as access
import mail_blaster_service as mb


RECIPIENT = "wangjiaqi.steven@bytedance.com"
SENT_IDS = [
    "6010601070055",
    "4010603012560",
    "7120003033796",
    "3290001116037",
    "8020003032114",
    "4120003033857",
]
_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
    b"\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDAT\x08\xd7c\xf8\xcf\xc0\xf0\x1f\x00\x05\x00\x01\xff\x89\x99=\x1d"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _xlsx(rows, image_at=None) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "素材"
    ws.append(["name", "id", "收件邮箱", "发送状态"])
    for name, material_id, email, status in rows:
        ws.append([name, material_id, email, status])
    if image_at:
        image = XLImage(io.BytesIO(_PNG))
        image.anchor = image_at
        ws.add_image(image)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _sent_again_xlsx() -> bytes:
    """截图里的六行：同一收件人、六个已发过的 id。最后一行发送状态也填了。"""
    rows = [
        ("已发", material_id, "WangJiaqi.Steven@ByteDance.com", "")
        for material_id in SENT_IDS[:-1]
    ]
    rows.append(("状态也填了", SENT_IDS[-1], "WangJiaqi.Steven@ByteDance.com", "已发送"))
    return _xlsx(rows)


def _mixed_xlsx() -> bytes:
    """已发记录、发送状态、两道都挡、缺邮箱、坏邮箱、全新行各一条。"""
    return _xlsx([
        ("已发记录", "6010601070055", "WangJiaqi.Steven@ByteDance.com", ""),
        ("只填状态", "4010603012560", "WangJiaqi.Steven@ByteDance.com", "已发送"),
        ("两道都挡", "7120003033796", "WangJiaqi.Steven@ByteDance.com", "已发送"),
        ("缺邮箱", "3290001116037", "", "已发送"),
        ("坏邮箱", "8020003032114", "不是邮箱", ""),
        ("全新", "9000000000001", "new@example.com", ""),
    ])


def _history_rows():
    return [{"recipient": RECIPIENT, "material_id": material_id} for material_id in SENT_IDS]


class _ImportHarness:
    def __init__(self):
        self.account = {
            "id": 1, "email": "one@hotmail.com",
            "effective_display_name": "One", "effective_signature_name": "One",
        }
        self.writes = []

    def run(self, file_bytes, **kwargs):
        def execute(sql, args=None):
            self.writes.append((sql, args))

        def execute_and_fetch_id(sql, args=None):
            self.writes.append((sql, args))
            return 7

        with patch.object(mb, "material_sender_pool", return_value=[self.account]), \
                patch.object(mb, "cooldown_map", return_value={}), \
                patch.object(mb, "store_image", return_value=11), \
                patch.object(mb.db, "query_all", return_value=_history_rows()), \
                patch.object(mb.db, "execute", side_effect=execute), \
                patch.object(mb.db, "execute_and_fetch_id", side_effect=execute_and_fetch_id), \
                patch.object(mb, "load_job", side_effect=lambda job_id: {"job": {"id": job_id}, "items": []}):
            return mb.create_job_from_excel(file_bytes=file_bytes, run_ocr=False, **kwargs)

    def item_writes(self):
        found = []
        for sql, args in self.writes:
            if "INSERT INTO mb_items" in sql:
                found.append({
                    "recipient": args[3],
                    "material_id": json.loads(args[6])["id"],
                    "image_id": args[4],
                })
        return found


class AllowResendImportTests(unittest.TestCase):
    def test_default_still_skips_history_and_filled_status(self):
        harness = _ImportHarness()
        with self.assertRaises(ValueError) as caught:
            harness.run(_sent_again_xlsx())
        message = str(caught.exception)
        self.assertIn("这个 Excel 里没有需要发送的行", message)
        for material_id in SENT_IDS[:-1]:
            self.assertIn(f"库里已有发送记录：{material_id} → {RECIPIENT}", message)
        self.assertIn("发送状态列已填「已发送」，视为发过了", message)
        self.assertEqual(harness.writes, [])

    def test_allow_resend_imports_history_and_filled_status(self):
        harness = _ImportHarness()
        payload = harness.run(_sent_again_xlsx(), allow_resend=True)
        excel = payload["excel"]
        self.assertTrue(excel["allow_resend"])
        self.assertEqual(excel["imported"], len(SENT_IDS))
        self.assertEqual(excel["skipped"], [])
        self.assertEqual([row["material_id"] for row in harness.item_writes()], SENT_IDS)
        self.assertTrue(all(row["recipient"] == RECIPIENT for row in harness.item_writes()))
        self.assertFalse(any("DELETE" in sql.upper() and "mb_history" in sql for sql, _ in harness.writes))
        self.assertTrue(any("INSERT INTO mb_items" in sql for sql, _ in harness.writes))
        for sql, _ in harness.writes:
            if "INSERT INTO mb_items" in sql:
                self.assertNotIn("status", sql)

    def test_default_still_imports_a_new_row_and_names_each_skip(self):
        harness = _ImportHarness()
        payload = harness.run(_mixed_xlsx())
        excel = payload["excel"]
        self.assertFalse(excel["allow_resend"])
        self.assertEqual([row["material_id"] for row in harness.item_writes()], ["9000000000001"])
        reasons = {item["row"]: item["reason"] for item in excel["skipped"]}
        self.assertIn("库里已有发送记录：6010601070055", reasons[2])
        self.assertIn("发送状态列已填「已发送」", reasons[3])
        self.assertIn("发送状态列已填「已发送」", reasons[4])
        self.assertIn("发送状态列已填「已发送」", reasons[5])
        self.assertEqual(reasons[6], "没有收件邮箱")

    def test_allow_resend_keeps_other_skip_reasons(self):
        harness = _ImportHarness()
        payload = harness.run(_mixed_xlsx(), allow_resend=True)
        imported = [row["material_id"] for row in harness.item_writes()]
        self.assertEqual(imported, [
            "6010601070055", "4010603012560", "7120003033796", "9000000000001",
        ])
        reasons = {item["row"]: item["reason"] for item in payload["excel"]["skipped"]}
        self.assertEqual(reasons, {5: "没有收件邮箱", 6: "没有收件邮箱"})
        self.assertTrue(any("格式不对" in err for err in payload["excel"]["errors"]))

    def test_resend_flag_defaults_off(self):
        harness = _ImportHarness()
        with self.assertRaises(ValueError) as caught:
            harness.run(_sent_again_xlsx(), allow_resend=False)
        self.assertIn("库里已有发送记录", str(caught.exception))

    def test_filled_status_keeps_image_only_when_resend_is_allowed(self):
        data = _xlsx([
            ("执照", "4120003033857", "WangJiaqi.Steven@ByteDance.com", "已发送"),
        ], image_at="A2")
        blocked = mb.parse_material_xlsx(data)
        self.assertEqual(len(blocked["rows"]), 1)
        self.assertTrue(blocked["rows"][0]["skip_reason"].startswith("发送状态列已填"))
        self.assertIsNone(blocked["rows"][0]["image_bytes"])

        opened = mb.parse_material_xlsx(data, allow_resend=True)
        self.assertEqual(opened["rows"][0]["skip_reason"], "")
        self.assertEqual(opened["rows"][0]["recipient"], RECIPIENT)
        self.assertEqual(opened["rows"][0]["image_bytes"], _PNG)
        self.assertEqual(opened["rows"][0]["vars"]["id"], "4120003033857")

    def test_record_send_appends_a_second_history_row(self):
        calls = []
        with patch.object(mb.db, "execute", side_effect=lambda sql, args=None: calls.append((sql, args))):
            for _ in range(2):
                mb.record_send(recipient="WangJiaqi.Steven@ByteDance.com",
                               material_id="6010601070055", material_name="已改正",
                               sender_account_id=1, sender_email="one@hotmail.com",
                               job_id=7, item_id=8, subject="主题")
        self.assertEqual(len(calls), 2)
        for sql, args in calls:
            self.assertIn("INSERT INTO mb_history", sql)
            self.assertNotIn("DELETE", sql.upper())
            self.assertEqual(args[0], RECIPIENT)
            self.assertEqual(args[1], "6010601070055")


class AllowResendRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from test_mail_isolation import test_app
        cls.app = test_app()
        cls.client = cls.app.test_client()

    def setUp(self):
        self.actor = patch.object(access.Actor, "load", return_value=access.Actor(1, admin=True))
        self.actor.start()
        self.addCleanup(self.actor.stop)

    def test_page_checkbox_is_off_by_default_and_explains_the_effect(self):
        with patch.object(mb, "defaults_for_page", return_value={
            "subject": "s", "body": "b", "signature": "sig", "loaded_from": "",
        }):
            response = self.client.get("/mail-blaster")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        box = re.search(r"<input[^>]*id=\"allow-resend\"[^>]*>", html)
        self.assertIsNotNone(box)
        self.assertNotIn("checked", box.group(0))
        self.assertIn("允许重发已发过的行", html)
        self.assertIn("原发信记录保留", html)
        self.assertIn("同一封邮件会再发一遍", html)
        self.assertIn("allow_resend", Path("static/js/mail_blaster.js").read_text())

    def test_form_flag_reaches_create_job_only_when_checked(self):
        captured = []

        def fake_create(**kwargs):
            captured.append(kwargs)
            return {"job": {"id": 1}, "excel": {"needs_ocr": False}}

        with patch.object(mb, "create_job_from_excel", side_effect=fake_create):
            with self.client.session_transaction() as sess:
                sess["user_id"] = 1
            on = self.client.post("/api/mail-blaster/jobs/from-excel", data={
                "file": (io.BytesIO(b"not-really-xlsx"), "rows.xlsx"),
                "allow_resend": "1",
                "recipient": "fallback@example.com",
            })
            off = self.client.post("/api/mail-blaster/jobs/from-excel", data={
                "file": (io.BytesIO(b"not-really-xlsx"), "rows.xlsx"),
            })
            ignored = self.client.post("/api/mail-blaster/jobs/from-excel", data={
                "file": (io.BytesIO(b"not-really-xlsx"), "rows.xlsx"),
                "allow_resend": "true",
            })
        self.assertEqual(on.status_code, 200)
        self.assertEqual(off.status_code, 200)
        self.assertEqual(ignored.status_code, 200)
        self.assertEqual([call["allow_resend"] for call in captured], [True, False, False])
        self.assertEqual(captured[0]["file_bytes"], b"not-really-xlsx")
        self.assertEqual(captured[0]["fallback_recipient"], "fallback@example.com")


if __name__ == "__main__":
    unittest.main()
