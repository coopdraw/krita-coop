"""Process-wide session controller.

Krita creates one docker per main window, so the session (and its timer)
lives here and every docker is just a view of it.
"""

import threading
import time
import traceback

from krita import Krita

try:
    from PyQt5.QtCore import QObject, QTimer, pyqtSignal
except ImportError:  # Krita 6 / PyQt6
    from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from . import net
from .cursors import CursorSharing
from .kritadoc import KritaDoc
from .session import GuestSession, HostSession

SETTINGS_GROUP = "krita_coop"


class Controller(QObject):
    changed = pyqtSignal()  # session started/ended
    message = pyqtSignal(str, str)  # kind, text

    def __init__(self):
        QObject.__init__(self)
        self.session = None
        self.history = []
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.cursors = CursorSharing()
        self.share_cursor = True  # always: each person's cursor is shown on the others' canvas
        self.public_ip = None  # the host's address as the internet sees it, once looked up
        self._ip_found = []  # filled by the lookup thread
        self._ip_asked = -1e9
        self._errors = 0
        self._ip_restore = False  # Instant Preview was on before the session
        self.router = None  # undokeys.UndoRouter, created with the first session
        try:
            Krita.instance().notifier().applicationClosing.connect(self.shutdown)
        except Exception:  # noqa: BLE001
            pass

    # ---- settings --------------------------------------------------------------
    def setting(self, key, default=""):
        return Krita.instance().readSetting(SETTINGS_GROUP, key, default)

    def set_setting(self, key, value):
        Krita.instance().writeSetting(SETTINGS_GROUP, key, str(value))

    # ---- session lifecycle -------------------------------------------------------
    def host(self, name, port, document=None):
        if self.session is not None:
            raise RuntimeError("You are already in a session.")
        doc = document or Krita.instance().activeDocument()
        if doc is None:
            raise RuntimeError("Open (or create) the document you want to share first.")
        if doc.animationLength() > 1 and doc.fullClipRangeEndTime() > 0:
            self._emit("warn", "Animated documents are shared one frame at a time (the current frame only).")
        s = HostSession(KritaDoc(doc), name, port=port)
        s.start()  # raises OSError if the port is taken
        self.public_ip = None
        self._ip_asked = -1e9
        self._begin(s)
        self.lookup_public_ip()
        return s

    # ---- the address to give to others ---------------------------------------------
    def lookup_public_ip(self, min_age=0.0):
        """Ask (in the background) which address the internet sees for this computer: with a
        VPN on, that is the VPN's. The docker shows it and puts it into the invite."""
        now = time.perf_counter()
        if now - self._ip_asked < min_age:
            return
        self._ip_asked = now
        found = self._ip_found

        def work():
            found.append(net.public_address())
        threading.Thread(target=work, name="krita-coop-address", daemon=True).start()

    def _take_public_ip(self):
        if self._ip_found:
            ip = self._ip_found.pop()
            del self._ip_found[:]
            if ip != self.public_ip and (ip is not None or self.public_ip is None):
                changed = self.public_ip is not None
                self.public_ip = ip
                if changed:
                    self._emit("warn", "Your address changed to %s: send your partner a new invite." % ip)
                self.changed.emit()

    def invite_address(self):
        """The address for the invite: the public one if known, else a local one, else None."""
        return self.public_ip or net.best_local_address(net.local_addresses())

    def join(self, name, address, code):
        if self.session is not None:
            raise RuntimeError("You are already in a session.")
        host, port = net.parse_address(address)
        if not net.normalize_code(code):
            raise ValueError("Enter the session code the host gave you.")
        s = GuestSession(KritaDoc.create, name, host, port, code)
        s.start()
        self._begin(s)
        return s

    def leave(self):
        if self.session is not None:
            self.session.stop("You left the session.")
            self._flush_events()
            self._end()

    def shutdown(self):
        if self.router is not None:
            self.router.stop()
        if self.session is not None:
            try:
                self.session.stop("Krita is closing.")
            except Exception:  # noqa: BLE001
                pass
            self._end()

    def _instant_preview(self, on):
        """Instant Preview paints a stroke on a small copy of the picture first and on the real
        layers only afterwards, so others would not see a stroke before it ends (and what they
        paint would not show up here during one). It is switched off for the session."""
        try:
            a = Krita.instance().action("level_of_detail_mode")
            if a is None or not a.isCheckable():
                return
            if not on and a.isChecked():
                a.trigger()
                self._ip_restore = True
                self._emit("info", "Instant Preview is switched off during the session, so strokes can be "
                                   "shared while they are painted. It comes back on when the session ends.")
            elif on and self._ip_restore:
                self._ip_restore = False
                if not a.isChecked():
                    a.trigger()
        except Exception:  # noqa: BLE001 - cosmetic
            pass

    def _begin(self, s):
        self.session = s
        self._errors = 0
        self._instant_preview(False)
        self.timer.start(s.cfg.tick_ms)
        try:
            if self.router is None:
                from .undokeys import UndoRouter
                self.router = UndoRouter(self)
                self.router.install()
            self.router.session_started(s)
        except Exception:  # noqa: BLE001
            self.report("warn", "Couldn't take over Undo/Redo (use the docker's Undo mine/Redo mine buttons):\n"
                        + traceback.format_exc())
        self._flush_events()
        self.changed.emit()

    def _end(self):
        s = self.session
        self.cursors.stop()
        self.session = None
        self.timer.stop()
        self._instant_preview(True)
        if self.router is not None and s is not None:
            self.router.session_ended(s)
        self.changed.emit()

    # ---- undo ----------------------------------------------------------------------
    def request(self, kind):
        """Undo/redo your own last change in the shared document (Ctrl+Z, menu, docker buttons)."""
        s = self.session
        if s is None or s.closed:
            return False
        if self.router is not None:
            self.router.watch_presses(True)  # a press on the canvas before it runs cancels it
        ok = s.request_undo() if kind == "undo" else s.request_redo()
        self._flush_events()
        return ok

    def report(self, kind, text, floating=False):
        """A message from the controller itself (not from the session)."""
        self._emit(kind, text)
        if floating:
            self._float(text)

    def _float(self, text):
        try:
            from .undokeys import floating
            floating(text)
        except Exception:  # noqa: BLE001
            pass

    # ---- loop ----------------------------------------------------------------------
    def _tick(self):
        s = self.session
        if s is None:
            self.timer.stop()
            return
        try:
            s.tick()
        except Exception:  # noqa: BLE001
            self._errors += 1
            s.log("Internal error:\n" + traceback.format_exc(), "error")
            if self._errors > 20:
                s.stop("Stopped after repeated internal errors (see the log above).")
        if not s.closed and s.doc is not None:
            try:
                self.cursors.update(s, self.share_cursor)
            except Exception:  # noqa: BLE001
                pass
        if s.role == "host":
            self._take_public_ip()
            self.lookup_public_ip(min_age=120.0)  # a VPN's address can change while hosting
        self._flush_events()
        if s.closed:
            self._end()

    def _emit(self, kind, text):
        self.history.append((time.strftime("%H:%M"), kind, text))
        del self.history[:-500]
        self.message.emit(kind, text)

    def _flush_events(self):
        s = self.session
        if s is None:
            return
        events, s.events = s.events, []
        for kind, text in events:
            if kind == "undo":
                continue  # an undo that worked: the picture shows it
            if kind == "undo-warn":
                # Ctrl+Z didn't do the obvious thing: say why, on the canvas where the user looks
                # (not in the chat). "Nothing to undo" needs no explanation.
                if not text.startswith("Nothing of yours"):
                    self._float(text)
                continue
            self._emit(kind, text)


_INSTANCE = None


def controller():
    global _INSTANCE
    if _INSTANCE is None:
        _INSTANCE = Controller()
    return _INSTANCE
