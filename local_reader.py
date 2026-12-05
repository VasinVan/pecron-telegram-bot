"""Optional read-only LAN telemetry with a fresh-session retry."""
import base64
import ipaddress
import logging
import time

log = logging.getLogger(__name__)


def local_settings(config):
    ip, key = config.get("local_ip"), config.get("local_auth_key")
    if not ip and not key:
        return None
    try:
        if not isinstance(ip, str) or not isinstance(key, str):
            raise ValueError
        addr = ipaddress.IPv4Address(ip)
        if addr.is_multicast or addr.is_unspecified or addr.is_loopback:
            raise ValueError
        if len(base64.b64decode(key, validate=True)) not in (16, 24, 32):
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("Invalid pecron.local_ip or pecron.local_auth_key") from None
    return ip, key


class LocalReader:
    def __init__(self, config, normalize, *, factory=None, pause=time.sleep):
        self.settings = local_settings(config)
        self.device_key = config.get("device_key")
        self.normalize = normalize
        self.factory = factory
        self.pause = pause
        self.transport = None
        self.source = None

    def close(self):
        transport, self.transport = self.transport, None
        if transport is not None:
            try:
                transport.disconnect()
            except Exception:
                log.warning("Pecron LAN: disconnect failed")

    def read_local(self):
        ip, key = self.settings
        for attempt in (1, 2):
            try:
                if self.transport is None:
                    factory = self.factory
                    if factory is None:
                        from local_transport import LocalTransport
                        factory = LocalTransport
                    self.transport = factory(ip, key, timeout=5.0,
                                             multi_packet_timeout=3.0,
                                             device_key=self.device_key)
                if not self.transport.connected and not self.transport.connect():
                    reason = "connect_failed"
                else:
                    raw = self.transport.read_status()
                    if not isinstance(raw, dict) or not raw:
                        reason = "empty"
                    else:
                        sample = self.normalize(raw)
                        if all(sample.get(k) is not None for k in ("ups", "ac", "battery")):
                            log.info("Pecron LAN: device=%s ip=%s attempt=%d result=ok",
                                     self.device_key, ip, attempt)
                            return sample
                        reason = "partial"
            except Exception as error:
                reason = type(error).__name__
            log.warning("Pecron LAN: device=%s ip=%s attempt=%d result=%s",
                        self.device_key, ip, attempt, reason)
            self.close()
            if attempt == 1:
                self.pause(1.0)
        return None

    def read(self, cloud):
        if self.settings is not None:
            sample = self.read_local()
            if sample is not None:
                if self.source != "local":
                    log.info("Pecron telemetry source=LOCAL_TCP")
                self.source = "local"
                return sample
            log.warning("Pecron LAN: exhausted retries; fallback=CLOUD_REST")
        sample = cloud()
        if self.settings is not None and self.source != "cloud":
            log.info("Pecron telemetry source=CLOUD_REST")
        self.source = "cloud"
        return sample
