import io
import json
import runpy
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from unittest.mock import mock_open, patch

import stripe_client
import oa_client
import pipeline
import vat_check
from oa_client import OAClient


ROOT = Path(pipeline.__file__).resolve().parent


class DemoTests(unittest.TestCase):
    def test_rate_gaps_and_unmodelled_sales_remain_visible(self):
        sale = {"seller_country": "MT", "customer_country": "MT", "product_type": "digital",
                "tax_charged": 20, "tax_rate": 0.20, "stripe_tax_enabled": True}
        cases = [
            ({}, {}, "info", "Standard rate not confirmed"),
            ({}, {"MT": 0.25}, "warn", "standard rate is 25%"),
            ({"customer_country": "FR"}, {}, "info", "rate not confirmed"),
            ({"customer_country": "FR"}, {"FR": 0.20}, "ok", "consumer's-country rate"),
            ({"customer_country": "FR", "product_type": "goods"}, {}, "info", "needs the full"),
        ]
        for changes, rates, status, detail in cases:
            with self.subTest(changes=changes, rates=rates):
                result = vat_check.check({**sale, **changes}, {"rules": {"standard_rates": rates}})
                self.assertEqual(result["status"], status)
                self.assertIn(detail, result["detail"])

    def test_offline_cli_renders_bundled_data(self):
        script = str(ROOT / "pipeline.py")
        client = OAClient(token=None)
        bundled = ROOT / "samples" / "sales.json"
        fixture = json.loads(bundled.read_text(encoding="utf-8"))[0]
        fixture["seller_name"] = "Croft Manor"
        with (
            TemporaryDirectory() as directory,
            patch.object(oa_client, "OAClient", return_value=client),
            patch.object(pipeline, "OAClient", return_value=client),
            patch.multiple(stripe_client, STRIPE_API_KEY=""),
            patch("urllib.request.urlopen", side_effect=AssertionError("Network forbidden")),
        ):
            with (
                redirect_stdout(io.StringIO()) as default,
                patch.object(sys, "argv", [script]),
                self.assertRaises(SystemExit) as exit_status,
            ):
                runpy.run_path(script, run_name="__main__")
            self.assertEqual(exit_status.exception.code, 0)
            explicit = Path(directory) / "custom.json"
            explicit.write_text(json.dumps(fixture), encoding="utf-8")
            with redirect_stdout(io.StringIO()) as custom:
                self.assertEqual(pipeline.main([script, str(explicit)]), 0)
        self.assertIn("[MOCK", default.getvalue())
        self.assertIn("🧾", default.getvalue())
        self.assertIn("OpenAccountants →", default.getvalue())
        self.assertIn("Croft Manor", custom.getvalue())

    def test_provider_selection_passes_through_the_extracted_records(self):
        fixture = json.loads((ROOT / "samples" / "sales.json").read_text(encoding="utf-8"))
        with (
            patch.multiple(stripe_client, STRIPE_API_KEY="fixture"),
            patch.object(stripe_client, "_extract_live", return_value=fixture) as extract,
        ):
            self.assertEqual(stripe_client.extract("ignored.json"), fixture)
        extract.assert_called_once_with()

    def test_adapter_decodes_both_response_formats(self):
        client = OAClient(token="fixture", url="https://example.invalid")
        replies = [
            {"result": {"structuredContent": {"skills_to_load": ["sample"]}}},
            {"result": {"content": [{"text": '{"rules": {}}'}]}},
        ]
        with patch("urllib.request.urlopen", side_effect=[io.BytesIO(json.dumps(reply).encode()) for reply in replies]) as url:
            self.assertEqual(client.start("sample", "US"), {"skills_to_load": ["sample"]})
            self.assertEqual(client.get_skill("sample"), {"rules": {}})
        payloads = [json.loads(call.args[0].data) for call in url.call_args_list]
        self.assertEqual([body["id"] for body in payloads], [1, 2])
        self.assertEqual([body["params"]["name"] for body in payloads], ["start", "get_skill"])

    def test_adapter_reports_transport_and_rpc_errors(self):
        client = OAClient(token="fixture", url="https://example.invalid")
        unavailable = HTTPError(client.url, 503, "Unavailable", {}, io.BytesIO(b"Try again"))
        self.addCleanup(unavailable.close)
        with patch("urllib.request.urlopen", side_effect=unavailable):
            with self.assertRaisesRegex(RuntimeError, "OA MCP HTTP 503"):
                client.start("sample", "US")
        response = io.BytesIO(b'{"error": {"code": -32603}}')
        with patch("urllib.request.urlopen", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "OA MCP error"):
                client.get_skill("sample")

    def test_svg_escapes_text_and_preserves_row_colours(self):
        rows = [
            ("  Stripe → OpenAccountants", "#58a6ff"),
            ("🧾 Croft Manor", "#e6edf3"),
            ("✅ Complete", "#3fb950"),
            ("⚠ Review", "#d29922"),
            ("OpenAccountants → Checked", "#39c5cf"),
            ("→ Review", "#8b949e"),
            ("Plain <text> & totals", "#c9d1d9"),
        ]
        terminal = "\n".join([rows[0][0], "", *(line for line, _ in rows[1:])]) + "\n"
        render = subprocess.CompletedProcess([], 0, stdout=terminal)
        with (
            patch("subprocess.run", return_value=render),
            patch("builtins.open", mock_open()) as write,
            redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as exit_status,
        ):
            runpy.run_path(str(ROOT / "make_svg.py"), run_name="__main__")
        self.assertEqual(exit_status.exception.code, 0)
        svg = ET.fromstring(write.return_value.write.call_args.args[0])
        text = svg.findall("{http://www.w3.org/2000/svg}text")
        self.assertEqual([(node.text, node.attrib["fill"]) for node in text], rows)
