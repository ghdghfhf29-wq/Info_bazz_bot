import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx

from tenderbot.demo_telegram import live_sources
from tenderbot.sources import bidzaar_supplier


class LiveSourceTests(unittest.TestCase):
    def test_live_sources_disable_synthetic_feeds_and_keep_saved_settings(self):
        defaults = {
            "Demo": {"kind": "demo", "enabled": True},
            "bidzaar": {"kind": "bidzaar_supplier", "enabled": True},
        }
        saved = {"bidzaar": {"kind": "bidzaar_supplier", "enabled": True, "interval_minutes": 90}}
        result = live_sources(defaults, saved)
        self.assertFalse(result["Demo"]["enabled"])
        self.assertTrue(defaults["Demo"]["enabled"])
        self.assertEqual(result["bidzaar"]["interval_minutes"], 90)

    def test_pagination_overlaps_and_deduplicates(self):
        import asyncio

        rows = [{"name": str(i), "link": f"https://bidzaar.com/process/light/{i}",
                 "lastModified": f"2026-12-22T10:00:{i:02d}.500Z"}
                for i in range(1, 5)]
        requests = []

        def respond(request):
            query = parse_qs(urlsplit(str(request.url)).query)
            start = datetime.fromisoformat(query["FromDate"][0]).replace(tzinfo=timezone.utc)
            requests.append(start)
            result = [r for r in rows if datetime.fromisoformat(
                r["lastModified"].replace("Z", "+00:00")) >= start][:2]
            return httpx.Response(200, json=result)

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with patch("tenderbot.sources.secret", return_value=(
            "https://bidzaar.com/api/aggregator-integrator/supplier/"
            "287c6adb-628c-49f7-b901-17cbe19e24c4/procedures/purchases")), \
             patch("tenderbot.sources.now", return_value=datetime(2026, 12, 23, tzinfo=timezone.utc)), \
             patch("tenderbot.sources.httpx.AsyncClient", return_value=client):
            result = asyncio.run(bidzaar_supplier({"url_env": "FEED", "page_size": 2,
                                                   "from_date": "2026-12-22T10:00:00"}))
        self.assertEqual([r["title"] for r in result], ["1", "2", "3", "4"])
        self.assertGreater(len(requests), 1)


if __name__ == "__main__":
    unittest.main()
