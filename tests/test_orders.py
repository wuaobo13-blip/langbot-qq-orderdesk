"""Synthetic identities and one-pixel PNG fixtures. No external services."""

import itertools
import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from order_config import catalog
from order_desk import Desk, connection

ROOT = Path(__file__).resolve().parents[1]
ADMIN, CUSTOMER, ANOTHER, BOT = (str(i) * 5 for i in range(1, 5))


def png(color):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes([0, color])))
        + chunk(b"IEND", b"")
    )


class OrderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name).resolve()
        self.config = dict(bot_uuid="demo", bot_qq=BOT, admin_qq=ADMIN, store_dir=str(self.dir))
        self.sample = json.loads((ROOT / "examples/catalog.example.json").read_text("utf8"))
        self.save_config()
        for i, method in enumerate(self.sample["methods"]):
            (self.dir / method["image"]).write_bytes(png(i))
        self.log = []
        self.fail = None
        self.n = itertools.count(1)

    def save_config(self):
        (self.dir / "catalog.json").write_text(json.dumps(self.sample, ensure_ascii=False), "utf8")

    async def send(self, to, text, image=None):
        if self.fail == to:
            raise TimeoutError
        self.log.append((to, text, image))
        return str(len(self.log))

    async def say(self, text, who=CUSTOMER, *, quote=None, mid=None):
        before = len(self.log)
        with connection(self.config) as db:
            d = Desk(self.config, db, self.send, who, "买家")
            self.handled = await d.handle(str(mid or next(self.n)), text, quote)
        return self.log[before:]

    async def test_opening_number_and_warranty(self):
        response = await self.say("1")
        self.assertIn("晨光月卡", response[0][1])
        await self.say("取消下单")
        self.assertIn("订单号", (await self.say("001"))[0][1])
        inquiry = await self.say("我选晨光月卡，怎么保修？")
        self.assertIn("联系管理员", inquiry[0][1])
        self.assertIn("晨光月卡", (await self.say("方式甲"))[0][1])
        self.assertTrue(all(to == CUSTOMER and not image for to, _, image in self.log))

    async def test_catalog_to_delivery(self):
        r = await self.say("下单 月卡")
        self.assertIn("请选择具体商品", r[0][1])
        self.assertNotIn("8.50", r[0][1])
        await self.say("1")
        self.assertIn("联系管理员", (await self.say("质保多久"))[0][1])
        await self.say("方式甲")
        await self.say("改用方式乙")
        await self.say("发码吗？")
        self.assertTrue(all(not row[2] and row[0] == CUSTOMER for row in self.log))
        out = await self.say("确认订单", mid="confirm")
        self.assertEqual([row[0] for row in out], [ADMIN, CUSTOMER])
        self.assertIn("12.50 元", out[0][1])
        self.assertEqual(out[1][2], png(1))
        self.assertEqual(await self.say("确认订单", mid="confirm"), [])
        self.assertNotIn("晨光", (await self.say("查订单 001", ANOTHER))[0][1])
        self.assertIn("仅限", (await self.say("发卡 001 SAMPLE-KEY", ANOTHER))[0][1])
        paid = await self.say("已付款 001")
        self.assertTrue(all("SAMPLE-KEY" not in r[1] for r in paid))
        denied = await self.say("发卡 001 SAMPLE-KEY http://example.invalid/", ADMIN)
        self.assertEqual([r[0] for r in denied], [ADMIN])
        issued = await self.say("发卡 001 SAMPLE-KEY https://example.invalid/redeem", ADMIN)
        self.assertIn("SAMPLE-KEY", issued[0][1])
        self.assertIn("https://example.invalid/redeem", issued[0][1])
        self.assertEqual(issued[0][0], CUSTOMER)
        self.assertIn("未再次发卡", (await self.say("发卡 001 SAMPLE-KEY", ADMIN))[0][1])
        with connection(self.config) as db:
            self.assertNotIn("SAMPLE-KEY", "\n".join(db.iterdump()))

    async def test_ack_required_and_delivery_lock(self):
        await self.say("下单 晨光月卡 方式甲")
        self.fail = ADMIN
        r = await self.say("确认订单")
        self.assertEqual(len(r), 1)
        self.assertIsNone(r[0][2])
        self.fail = None
        await self.say("确认订单")
        notice_id = str(len(self.log) - 1)
        self.fail = CUSTOMER
        r = await self.say("SAMPLE-KEY", ADMIN, quote=notice_id)
        self.assertIn("已锁定", r[0][1])
        self.fail = None
        self.assertIn("未再次发卡", (await self.say("发卡 001 SAMPLE-KEY", ADMIN))[0][1])
        await self.say("确认已送达 001", ADMIN)
        self.assertIn("已发卡", (await self.say("查订单 001"))[0][1])

    async def test_new_quotes_and_old_orders(self):
        await self.say("晨光月卡 方式甲")
        self.sample["products"][0]["sale"] = "13.50"
        self.save_config()
        changed = await self.say("确认订单")
        self.assertEqual(len(changed), 1)
        self.assertIn("重新选择", changed[0][1])
        await self.say("晨光月卡 方式甲")
        await self.say("确认订单")
        self.sample["products"][0]["sale"] = "14.50"
        self.save_config()
        self.assertIn("13.50 元", (await self.say("查订单 001"))[0][1])

    async def test_failed_notice_cannot_send_previous_method(self):
        await self.say("晨光月卡 方式甲")
        self.fail = ADMIN
        await self.say("确认订单")
        self.fail = None
        await self.say("改用方式乙")
        for _ in range(2):
            result = await self.say("确认订单")
            self.assertEqual([r[0] for r in result], [CUSTOMER])
            self.assertIn("取消订单 001", result[0][1])
            self.assertIsNone(result[0][2])
        await self.say("取消订单 001")
        await self.say("晨光月卡 方式乙")
        result = await self.say("确认订单")
        self.assertEqual(result[-1][2], png(1))
        self.assertIn("订单 002", result[-1][1])

    async def test_failed_notice_cannot_send_previous_price(self):
        await self.say("晨光月卡 方式甲")
        self.fail = ADMIN
        await self.say("确认订单")
        self.fail = None
        self.sample["products"][0]["sale"] = "13.50"
        self.save_config()
        self.assertIn("重新选择", (await self.say("确认订单"))[0][1])
        await self.say("晨光月卡 方式甲")
        self.assertIn("取消订单 001", (await self.say("确认订单"))[0][1])
        self.assertTrue(all(r[0] == CUSTOMER and not r[2] for r in self.log))
        self.assertIn("12.50 元", (await self.say("查订单 001"))[0][1])

    async def test_buyer_card_problem_is_local_and_alerts_admin(self):
        for who, error in ((CUSTOMER, "无效"), (ANOTHER, "已使用")):
            result = await self.say("卡密" + error + "，SAMPLE-KEY", who)
            self.assertTrue(self.handled)
            self.assertEqual([r[0] for r in result], [ADMIN, who])
            self.assertIn("卡密或兑换异常", result[0][1])
            self.assertNotIn("仅限管理员", result[1][1])
            self.assertTrue(all("SAMPLE-KEY" not in r[1] for r in result))

    async def test_secrets_and_quotes_never_reach_chat(self):
        for message, quote in [
            ("我的卡密是 SAMPLE-KEY", None),
            ("转人工 我的兑换码：SAMPLE-KEY", None),
            ("【已核款，订单 001】\n卡密：SAMPLE-KEY", None),
            ("这个怎么用", "mock-delivery"),
            ("", "mock-delivery"),
        ]:
            await self.say(message, quote=quote)
            self.assertTrue(self.handled)
        self.assertTrue(all("SAMPLE-KEY" not in r[1] for r in self.log))
        with connection(self.config) as db:
            self.assertNotIn("SAMPLE-KEY", "\n".join(db.iterdump()))
            self.assertEqual(db.execute("SELECT count(*) FROM orders").fetchone()[0], 0)
        await self.say("你好")
        self.assertFalse(self.handled)

    async def test_guard_private_files(self):
        self.sample["methods"][0]["image"] = "../sample.png"
        self.save_config()
        with self.assertRaises(ValueError):
            catalog(self.config)
        with self.assertRaises(ValueError):
            catalog(dict(self.config, store_dir=str(ROOT)))

    async def test_alert_does_not_forward_private_text(self):
        r = await self.say("转人工，private-note")
        self.assertEqual([v[0] for v in r], [ADMIN])
        self.assertNotIn("private-note", r[0][1])
        self.assertEqual(await self.say("转人工"), [])
        with connection(self.config) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM orders").fetchone()[0], 0)

    async def test_empty_feed_offline(self):
        with patch("market._fetch", side_effect=AssertionError("network forbidden")) as fetch:
            await self.say("查进价", ADMIN)
            fetch.assert_not_called()
