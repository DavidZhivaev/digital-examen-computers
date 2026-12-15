import ctypes
import sys

from PyQt5 import QtCore, QtGui, QtSvg, QtWidgets

ART = "/etc/digital-examen/screen-lock.svg"


class LockWindow(QtWidgets.QWidget):
    def __init__(self, screen, x11, art):
        flags = QtCore.Qt.FramelessWindowHint | QtCore.Qt.WindowStaysOnTopHint | QtCore.Qt.Tool
        if x11:
            flags |= QtCore.Qt.X11BypassWindowManagerHint
        super().__init__(flags=flags)
        self.art = art
        self.setWindowTitle("Экран заблокирован")
        self.setCursor(QtCore.Qt.BlankCursor)
        self.winId()
        self.windowHandle().setScreen(screen)
        self.setGeometry(screen.geometry())
        if x11:
            screen.geometryChanged.connect(self.setGeometry)
            self.show()
        else:
            self.showFullScreen()

    def paintEvent(self, _event):
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), QtGui.QColor("#f3f2f8"))
        size = self.art.defaultSize()
        size.scale(max(1, min(900, self.width() - 48)), max(1, self.height() - 48), QtCore.Qt.KeepAspectRatio)
        self.art.render(painter, QtCore.QRectF(
            (self.width() - size.width()) / 2, (self.height() - size.height()) / 2,
            size.width(), size.height(),
        ))

    def closeEvent(self, event):
        event.ignore()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QtCore.QEvent.WindowStateChange and self.isMinimized():
            QtCore.QTimer.singleShot(0, self.showFullScreen)


class X11Grab:
    def __init__(self):
        self.xlib = ctypes.CDLL("libX11.so.6")
        display, window = ctypes.c_void_p, ctypes.c_ulong
        integer = ctypes.c_int
        self.xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.xlib.XOpenDisplay.restype = display
        self.xlib.XCloseDisplay.argtypes = [display]
        self.xlib.XDefaultRootWindow.argtypes = [display]
        self.xlib.XDefaultRootWindow.restype = window
        self.xlib.XGrabKeyboard.argtypes = [display, window, integer, integer, integer, window]
        self.xlib.XGrabPointer.argtypes = [display, window, integer, ctypes.c_uint,
                                          integer, integer, window, window, window]
        self.xlib.XUngrabKeyboard.argtypes = [display, window]
        self.display = self.xlib.XOpenDisplay(None)
        if not self.display:
            raise OSError("X11 display is unavailable")

    def acquire(self):
        window = self.xlib.XDefaultRootWindow(self.display)
        if self.xlib.XGrabKeyboard(self.display, window, 0, 1, 1, 0):
            return False
        if self.xlib.XGrabPointer(self.display, window, 0, 0, 1, 1, 0, 0, 0):
            self.xlib.XUngrabKeyboard(self.display, 0)
            return False
        return True

    def close(self):
        self.xlib.XCloseDisplay(self.display)


def main(art_path=ART):
    app = QtWidgets.QApplication(sys.argv[:1])
    x11 = sys.argv[1] == "x11"
    art = QtSvg.QSvgRenderer(art_path)
    if not art.isValid() or not app.screens():
        return 1
    parent = QtCore.QSocketNotifier(0, QtCore.QSocketNotifier.Read)
    parent.activated.connect(app.quit)
    windows = {}

    def add_screen(screen):
        windows[screen] = LockWindow(screen, x11, art)

    def remove_screen(screen):
        window = windows.pop(screen, None)
        if window is not None:
            window.hide()
            window.deleteLater()

    for screen in app.screens():
        add_screen(screen)
    app.setQuitOnLastWindowClosed(False)
    app.screenAdded.connect(add_screen)
    app.screenRemoved.connect(remove_screen)
    grab = X11Grab() if x11 else None
    try:
        if grab is not None:
            attempts = 0

            def acquire():
                nonlocal attempts
                attempts += 1
                if grab.acquire():
                    return
                if attempts < 20:
                    QtCore.QTimer.singleShot(50, acquire)
                else:
                    app.exit(2)

            QtCore.QTimer.singleShot(0, acquire)
        return app.exec_()
    finally:
        if grab is not None:
            grab.close()


if __name__ == "__main__":
    sys.exit(main())
