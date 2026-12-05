import base64
import unittest
from unittest.mock import Mock
from local_reader import LocalReader, local_settings

CONFIG = {"device_key": "test", "local_ip": "192.168.1.50",
          "local_auth_key": base64.b64encode(b"x" * 16).decode()}
GOOD = {"ups": False, "ac": True, "battery": 0}


class LocalReaderTests(unittest.TestCase):
    def transport(self, result):
        t = Mock()
        t.connected = False
        t.connect.return_value = True
        t.read_status.return_value = result
        return t

    def reader(self, *transports):
        return LocalReader(CONFIG, lambda raw: raw, factory=Mock(side_effect=transports),
                           pause=Mock())

    def test_empty_reconnects(self):
        first, second = self.transport({}), self.transport(GOOD)
        reader = self.reader(first, second)
        cloud = Mock()
        with self.assertLogs("local_reader", level="INFO") as logs:
            self.assertEqual(reader.read(cloud), GOOD)
        first.disconnect.assert_called_once()
        second.connect.assert_called_once()
        cloud.assert_not_called()
        self.assertIn("attempt=1 result=empty", "\n".join(logs.output))
        self.assertIn("attempt=2 result=ok", "\n".join(logs.output))

    def test_fallback_and_recovery(self):
        reader = self.reader(self.transport({}), self.transport({"ac": True}), self.transport(GOOD))
        cloud = Mock(return_value={"ups": True, "ac": True, "battery": 99})
        self.assertEqual(reader.read(cloud), cloud.return_value)
        self.assertEqual(reader.read(cloud), GOOD)
        cloud.assert_called_once()

    def test_both_fail(self):
        reader = self.reader(self.transport({}), self.transport({}))
        with self.assertRaises(OSError):
            reader.read(Mock(side_effect=OSError("offline")))

    def test_cloud_only(self):
        reader = LocalReader({}, lambda raw: raw, factory=Mock())
        self.assertEqual(reader.read(lambda: GOOD), GOOD)
        reader.factory.assert_not_called()

    def test_invalid_key(self):
        with self.assertRaises(ValueError):
            local_settings(dict(CONFIG, local_auth_key="bad"))

    def test_connection_error(self):
        first, second = self.transport({}), self.transport(GOOD)
        first.read_status.side_effect = ConnectionError()
        self.assertEqual(self.reader(first, second).read(Mock()), GOOD)
        first.disconnect.assert_called_once()
