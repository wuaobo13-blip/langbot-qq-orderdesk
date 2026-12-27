"""All addresses, catalog entries and identities here are test fixtures. No network."""

import json
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import market


class PriceReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(market.SCHEMA)
        self.admin = "test-owner"
        self.cfg = {"admin_qq": self.admin, "price_url": "https://feed.invalid/list"}
        self.items = [
            SimpleNamespace(key="sample-a", title="示例甲", cost=850, sale=1200),
            SimpleNamespace(key="sample-b", title="示例乙", cost=200, sale=300),
            SimpleNamespace(key="manual", title="手动项", cost=0, sale=675),
        ]
        self.desk = SimpleNamespace(
            cfg=self.cfg, db=self.db, admin=self.admin, uid=self.admin, reply=AsyncMock()
        )
        self.fetch = patch.object(market, "_fetch", return_value={"sample-a": "9.20"}).start()
        self.addCleanup(patch.stopall)
        patch.object(market, "products", return_value=self.items).start()

    async def command(self, text, quoted=None):
        self.assertTrue(market.CONTROL.match(text))
        self.desk.reply.reset_mock()
        await market.manage(self.desk, text, quoted)
        self.desk.reply.assert_awaited_once()
        return self.desk.reply.await_args.args[0]

    def price(self, index=0):
        return market.sale(self.db, self.cfg, self.items[index])

    async def test_owner_must_confirm_current_price(self):
        self.desk.uid = "test-buyer"
        self.assertIn("仅限", await self.command("查进价"))
        self.desk.uid = self.admin
        self.assertIn("取消引用", await self.command("确认调价 P001", "reply"))
        self.fetch.assert_not_called()
        self.assertIn("P001", await self.command("查进价 sample-a"))
        self.assertEqual(self.price(), 1200)
        self.fetch.return_value = {"sample-b": "2.12"}
        self.assertIn("未改价", await self.command("确认调价 P001"))
        self.assertEqual(self.price(), 1200)
        self.fetch.return_value = {"sample-a": "9.23"}
        self.assertIn("未改价", await self.command("确认调价 P001"))
        reviews = market._pending(self.db, self.admin)
        current = next(r for r in reviews if r["sku"] == "sample-a")
        self.assertNotEqual(current["id"], 1)
        confirm = f"确认调价 P{current['id']}"
        self.assertIn("已生效", await self.command(confirm))
        self.assertEqual(self.price(), 1273)
        self.assertIn("未改价", await self.command(confirm))
        self.assertEqual(market.sale(self.db, {"admin_qq": "another"}, self.items[0]), 1200)
        self.fetch.return_value = {"sample-a": "7"}
        await self.command("查进价")
        self.fetch.return_value = {"sample-a": "9.23"}
        await self.command("查进价")
        self.assertFalse(any(r["sku"] == "sample-a" for r in market._pending(self.db, self.admin)))
        self.assertEqual(self.price(), 1273)
        self.assertEqual(self.price(1), 300)
        self.assertIn("示例甲", await self.command("调价记录"))

    async def test_ignore_partial_and_invalid(self):
        self.fetch.return_value = {"sample-a": "9.50", "sample-b": False, "manual": 7, "other": 50}
        self.assertIn("未核实", await self.command("查进价"))
        self.assertEqual(len(market._pending(self.db, self.admin)), 1)
        self.assertIn("已忽略", await self.command("忽略调价 P001"))
        await self.command("查进价")
        self.assertFalse(market._pending(self.db, self.admin))
        self.fetch.return_value["sample-a"] = "9.51"
        await self.command("查进价")
        self.assertIn("P002", await self.command("待调价"))
        for value in [None, False, 0, -1, {}, "1.234", "NaN", "9e4"]:
            self.fetch.return_value["sample-a"] = value
            self.assertIn("未改价", await self.command("确认调价 P002"))
        self.assertEqual(self.price(), 1200)
        self.items[0].sale = 1300
        self.fetch.return_value = {"sample-a": "9.51"}
        self.assertIn("未改价", await self.command("确认调价 P002"))
        self.assertEqual(self.price(), 1300)

    async def test_interval_not_reset_by_manual_lookup(self):
        self.assertEqual(market.PERIOD, 12 * 60 * 60)
        self.assertEqual(market._reserve(self.db, self.admin, 0), 0)
        await self.command("查进价")
        self.assertEqual(market._reserve(self.db, self.admin, 70), market.PERIOD - 70)
        self.assertEqual(market._reserve(self.db, self.admin, market.PERIOD), 0)

    async def test_no_url_means_no_network(self):
        self.cfg["price_url"] = ""
        await self.command("查进价")
        self.fetch.assert_not_called()


class FeedTests(unittest.TestCase):
    def test_reject_nonpublic_or_credential_urls(self):
        for url in (
            "http://feed.invalid",
            "https://" + "user" + "@" + "feed.invalid",
            "https://feed.invalid?name=field",
            "https://feed.invalid/#tag",
            "https://feed.invalid:8080/",
        ):
            with self.assertRaises(ValueError):
                market._endpoint(url)
        for ip in ("127.0.0.1", "::1", "10.0.0.1", "169.254.1.1", "::ffff:127.0.0.1"):
            with patch.object(
                market.socket, "getaddrinfo", return_value=[(None, None, None, "", (ip, 443))]
            ):
                with self.assertRaises(ValueError):
                    market._endpoint("https://feed.invalid")

    def test_fixed_request_and_reject_redirect_duplicates_and_oversize(self):
        with (
            patch.object(market, "_endpoint", return_value=("feed.invalid", "mock", "/list")),
            patch.object(market, "_PinnedHTTPS") as https,
        ):
            client = https.return_value
            response = client.getresponse.return_value
            response.status = 302
            with self.assertRaises(ValueError):
                market._fetch("https://feed.invalid/list")
            self.assertEqual(client.request.call_args.args, ("GET", "/list"))
            client.close.assert_called_once()
            response.status = 200
            response.headers.get_content_type.return_value = "application/json"
            for data in (b'{"a":1,"a":2}', b"x" * (market.MAX_BYTES + 1), b"[]"):
                response.read.return_value = data
                with self.assertRaises(ValueError):
                    market._fetch("https://feed.invalid/list")
            response.read.return_value = json.dumps({"sample-a": "8.50"}).encode()
            self.assertEqual(market._fetch("https://feed.invalid/list"), {"sample-a": "8.50"})


if __name__ == "__main__":
    unittest.main()
