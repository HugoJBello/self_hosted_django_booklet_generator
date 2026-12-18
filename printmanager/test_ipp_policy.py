import gzip
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import shutil
import struct
import tempfile
from threading import Thread
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.test import SimpleTestCase

from .ipp_policy import document_compression, job_is_paused, job_status_detail, printer_readiness_error
from .services import CupsError, _ipp_job_operation, read_job_status


class IppPolicyTests(SimpleTestCase):
    def test_compression_depends_on_capabilities_not_manufacturer(self):
        for model in ("Brother MFC-L2800DW", "Brother HL-L2445DW", "EPSON", "HP", "unknown"):
            for formats in (["none"], ["none", "gzip"], []):
                with self.subTest(model=model, formats=formats):
                    identity = {"model": model, "compressions": formats}
                    self.assertEqual(document_compression(identity, 100, threshold=10),
                                     "gzip" if "gzip" in formats else None)
                    self.assertIsNone(document_compression(identity, 10, threshold=10))

    def test_missing_readiness_is_not_assumed_to_be_a_rejection(self):
        self.assertEqual(printer_readiness_error({}), "")
        self.assertEqual(printer_readiness_error({"accepting_jobs": True,
                                                  "state_reasons": ["media-empty-error"]}), "")
        self.assertIn("spool memory is full", printer_readiness_error({
            "accepting_jobs": False, "state_reasons": ["spool-area-full-report"],
        }))

    @patch("printmanager.services.inspect_ipp_printer")
    @patch("printmanager.services._ipp_job_operation")
    def test_paper_pause_and_resume_use_current_state_even_if_reason_is_stale(self, operation, inspect):
        job = SimpleNamespace(job_uri="ipp://printer/jobs/1", printer=SimpleNamespace(device_uri="ipp://printer"))
        operation.return_value = "job-state (enum) = processing-stopped\njob-state-reasons (keyword) = printer-stopped"
        inspect.return_value = {"state_reasons": ["media-empty-error"], "accepting_jobs": True}
        paused = read_job_status(job)
        self.assertEqual(paused["status"], "processing")
        self.assertIn("load paper", paused["detail"])
        self.assertIn("do not resend", paused["detail"])
        self.assertEqual(paused["attributes"]["printer-state-reasons"], "media-empty-error")
        inspect.reset_mock()
        operation.return_value = "job-state (enum) = processing\njob-state-reasons (keyword) = job-printing,printer-stopped"
        resumed = read_job_status(job)
        self.assertNotIn("paused", resumed["detail"].lower())
        inspect.assert_not_called()

    @patch("printmanager.services.inspect_ipp_printer", side_effect=CupsError("offline"))
    @patch("printmanager.services._ipp_job_operation", return_value="job-state (enum) = processing-stopped")
    def test_secondary_query_failure_keeps_known_job_state(self, operation, inspect):
        job = SimpleNamespace(job_uri="ipp://printer/jobs/1", printer=SimpleNamespace(device_uri="ipp://printer"))
        live = read_job_status(job)
        self.assertEqual(live["status"], "processing")
        self.assertIn("current job remains active", live["detail"])

    def test_numeric_and_keyword_job_states_agree(self):
        for state in ("4", "pending-held", "6", "processing-stopped"):
            self.assertTrue(job_is_paused({"job-state": state}))
        for state in ("5", "processing", "9", "completed", "8", "aborted"):
            self.assertFalse(job_is_paused({"job-state": state}))

    def test_resource_abort_is_not_described_as_a_recoverable_pause(self):
        detail = job_status_detail("error", {"job-state": "aborted",
            "job-state-reasons": "resources-are-not-ready"})
        self.assertIn("aborted", detail)
        self.assertNotIn("remains active", detail)


@skipUnless(shutil.which("ipptool"), "Requires CUPS ipptool")
class IppWireTests(SimpleTestCase):
    def test_document_data_matches_declared_compression_on_the_wire(self):
        # A local IPP receiver catches the original regression: cupsFileRead
        # decodes gzip FILE inputs unless ipptool also enables COMPRESSION.
        captured = []

        class Receiver(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def do_POST(self):
                self.connection.settimeout(5)
                data = bytearray()
                if self.headers.get("Transfer-Encoding") == "chunked":
                    while True:
                        count = int(self.rfile.readline().strip(), 16)
                        if not count:
                            self.rfile.readline()
                            break
                        data.extend(self.rfile.read(count))
                        self.rfile.read(2)
                else:
                    data.extend(self.rfile.read(int(self.headers["Content-Length"])))
                captured.append(bytes(data))
                response = bytes(data[:2]) + b"\x00\x00" + bytes(data[4:8]) + b"\x01"
                for tag, name, value in ((0x47, b"attributes-charset", b"utf-8"),
                                         (0x48, b"attributes-natural-language", b"en")):
                    response += struct.pack("!BH", tag, len(name)) + name
                    response += struct.pack("!H", len(value)) + value
                response += b"\x03"
                self.send_response(200)
                self.send_header("Content-Type", "application/ipp")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Receiver)
        server.timeout = 5
        payload = b"UNIRAST\0" + b"print pixels" * 1000
        try:
            with tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "document.urf"
                source.write_bytes(payload)
                printer = SimpleNamespace(device_uri=f"ipp://127.0.0.1:{server.server_port}/ipp/print")
                for compression, packed in ((None, False), ("gzip", False), ("gzip", True)):
                    with self.subTest(compression=compression, packed_input=packed):
                        source.write_bytes(gzip.compress(payload) if packed else payload)
                        receiver = Thread(target=server.handle_request, daemon=True)
                        receiver.start()
                        try:
                            _ipp_job_operation(printer=printer, job_uri=printer.device_uri + "/job-1",
                                operation="Send-Document", source_path=source, document_format="image/urf",
                                compression=compression, timeout=5)
                        finally:
                            receiver.join(timeout=6)
                        self.assertFalse(receiver.is_alive())
                        wire = captured[-1]
                        if compression:
                            document = wire[wire.index(b"\x1f\x8b"):]
                            self.assertEqual(gzip.decompress(document), payload)
                            self.assertLess(len(document), len(payload))
                        else:
                            self.assertTrue(wire.endswith(payload))
                self.assertEqual(len(captured), 3)
        finally:
            server.server_close()
