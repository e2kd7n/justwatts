"""A fake ANT+ USB stick that speaks the serial protocol: answers config messages, broadcasts from
simulated sensors on open channels (with the extended channel id), and can be unplugged."""
import threading
import time

from justwatts import ant
from justwatts.antradio import StickError


class FakeSensor:
    def __init__(self, dev_type, number, trans=5):
        self.dev_type, self.number, self.trans = dev_type, number, trans
        self.pages = []        # queued pages, sent one per broadcast
        self.page = None       # repeated when the queue is empty (a sensor keeps broadcasting)
        self.on = True         # in range
        self.acks = []         # acknowledged data it received
        self.reply = None      # page sent once after an ack (calibration answer)

    def send(self, *pages):
        self.pages.extend(bytes(p) for p in pages)


class FakeStick:
    def __init__(self):
        self.sensors = []
        self.plugged = True
        self.busy = False      # another program has it
        self.opens = 0
        self.lock = threading.Lock()
        self.out = bytearray()
        self.channels = {}     # ch -> {"id": (type, num, trans), "open": bool, "locked": sensor}
        self.writes = []
        self.period_s = 0.01   # a broadcast per open channel this often
        self._last = 0.0
        self.ext = False
        self.ext_supported = True  # False: a stick that rejects extended messages (scan asks for the channel id)
        self.key = None

    def factory(self):
        stick = self

        class T:
            name = "FakeStick"

            def open(self):
                if not stick.plugged:
                    raise StickError("missing")
                if stick.busy:
                    raise StickError("access", "(busy)")
                stick.opens += 1

            def read(self, timeout_ms):
                if not stick.plugged:
                    raise OSError("unplugged")
                end = time.monotonic() + timeout_ms / 1000
                while True:
                    stick._tick()
                    with stick.lock:
                        if stick.out:
                            data, stick.out[:] = bytes(stick.out), b""
                            return data
                    if time.monotonic() >= end:
                        return b""
                    time.sleep(0.002)

            def write(self, data):
                if not stick.plugged:
                    raise OSError("unplugged")
                for mid, p in ant.Parser().feed(bytes(data)):
                    stick._handle(mid, p)

            def close(self):
                pass
        return T

    def sensor(self, dev_type, number, trans=5):
        s = FakeSensor(dev_type, number, trans)
        self.sensors.append(s)
        return s

    def _emit(self, mid, payload):
        with self.lock:
            self.out += ant.message(mid, payload)

    def _resp(self, ch, mid, code=0):
        self._emit(ant.MSG_CHANNEL_EVENT, [ch, mid, code])

    def _handle(self, mid, p):
        self.writes.append((mid, bytes(p)))
        if mid == ant.MSG_RESET:
            self.channels = {}
            self._emit(ant.MSG_STARTUP, [0])
        elif mid == ant.MSG_NETWORK_KEY:
            self.key = list(p[1:])
            self._resp(p[0], mid)
        elif mid == ant.MSG_ENABLE_EXT:
            self.ext = bool(p[1]) and self.ext_supported
            self._resp(0, mid, 0 if self.ext_supported else 0x28)  # 0x28: invalid message
        elif mid == ant.MSG_REQUEST and p[1] == ant.MSG_CHANNEL_ID:
            c = self.channels.get(p[0])
            s = c and c["locked"]
            if s:
                self._emit(ant.MSG_CHANNEL_ID, [p[0], s.number & 0xFF, s.number >> 8, s.dev_type, s.trans])
        elif mid == ant.MSG_ASSIGN:
            self.channels[p[0]] = {"id": None, "open": False, "locked": None}
            self._resp(p[0], mid)
        elif mid == ant.MSG_CHANNEL_ID:
            self.channels[p[0]]["id"] = (p[3], p[1] | p[2] << 8, p[4])
            self._resp(p[0], mid)
        elif mid in (ant.MSG_PERIOD, ant.MSG_RF_FREQ, ant.MSG_SEARCH_TIMEOUT):
            self._resp(p[0], mid)
        elif mid == ant.MSG_OPEN:
            self.channels[p[0]]["open"] = True
            self._resp(p[0], mid)
        elif mid == ant.MSG_CLOSE:
            self._resp(p[0], mid)
            if p[0] in self.channels:
                self.channels[p[0]]["open"] = False
            self._emit(ant.MSG_CHANNEL_EVENT, [p[0], 1, ant.EV_CHANNEL_CLOSED])
        elif mid == ant.MSG_UNASSIGN:
            self.channels.pop(p[0], None)
            self._resp(p[0], mid)
        elif mid == ant.MSG_ACKNOWLEDGED:
            c = self.channels.get(p[0])
            s = c and c["locked"]
            if s:
                s.acks.append(bytes(p[1:9]))
                self._emit(ant.MSG_CHANNEL_EVENT, [p[0], 1, ant.EV_TX_COMPLETED])
                if s.reply:
                    s.pages.insert(0, s.reply)
                    s.reply = None

    def _match(self, cid, s):
        t, n, tr = cid
        return t == s.dev_type and (n == 0 or n == s.number) and (tr == 0 or tr == s.trans)

    def _tick(self):
        now = time.monotonic()
        if now - self._last < self.period_s:
            return
        self._last = now
        for ch, c in list(self.channels.items()):
            if not c["open"] or not c["id"]:
                continue
            s = c["locked"]
            if s is None or not s.on:
                if s is not None and not s.on:
                    c["locked"] = None
                    self._emit(ant.MSG_CHANNEL_EVENT, [ch, 1, ant.EV_RX_FAIL_GO_TO_SEARCH])
                s = next((x for x in self.sensors if x.on and self._match(c["id"], x)), None)
                if s is None:
                    continue
                c["locked"] = s
            if s.pages:
                page = s.pages.pop(0)
                s.page = page
            elif s.page is not None:
                page = s.page
            else:
                continue
            payload = [ch, *page]
            if self.ext:
                payload += [0x80, s.number & 0xFF, s.number >> 8, s.dev_type, s.trans]
            self._emit(ant.MSG_BROADCAST, payload)
