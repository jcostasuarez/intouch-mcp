"""Drive WindowMaker's own script editors so WindowMaker compiles and saves script changes.

Run elevated (wm.exe requires administrator rights and Windows blocks input from a
lower integrity process):  python -m windowsmaker_mcp.uidriver <job.json>

The job names the application folder, the WindowMaker executable and a list of
edits. Each edit selects an existing script through the editor's own "..."
selector, puts the new source in the editor, presses Validate and only then
Save. Any message box (compile error, undefined tag, ...) aborts that edit:
"Define tag?" is always answered Cancel, "save changes?" always No. The result
file records what happened; the caller verifies the saved binaries afterwards.

Object jobs ("windows") open each window through File > Open Window, select the
target by clicking a point that only it covers, and refuse to continue unless
the status bar shows exactly the location from the window report. The link,
action script or Substitute Strings dialog then shows the current value, which
must match the report before anything is typed. Windows are saved only if every
change went through; the same elevated process then exports a new window report
so the caller can prove nothing else changed.

Control ids come from wm.exe's dialog resources (InTouch 10.5) and were checked
against the running editor.
"""
from __future__ import annotations

import json
import re
import struct
import subprocess
import sys
import time
import traceback
from pathlib import Path

from windowsmaker_mcp.common import script_lines, write_json
from windowsmaker_mcp.native import legacy_path

EDITORS = {
    # kind: (menu command, selector field id or None, slot combo mapping or None)
    'condition': (788, 2165, {'on_false': 0, 'while_false': 1, 'on_true': 2, 'while_true': 3}),
    'quickfunction': (797, 2190, None),
    'data_change': (789, 2170, None),
    'application': (786, None, {'on_startup': 0, 'while_running': 1, 'on_shutdown': 2}),
}
EDITOR, OK, CANCEL, SAVE, VALIDATE, PICK, COMBO = 1001, 51, 2, 2153, 2143, 2150, 57
IDOK, IDCANCEL, IDNO = 1, 2, 7
EXIT_COMMAND = 759
MAX_ATTEMPTS = 3   # Retry transient WindowMaker failures.

# Object editing (menu ids from wm.exe's WMAK menu; dialog ids from its dialog resources;
# both checked against the running editor).
OPEN_WINDOW, SAVE_ALL_WINDOWS, SELECT_ALL, ANIMATION_LINKS, SUBSTITUTE_STRINGS = 529, 809, 550, 740, 748
ERASE, SUBSTITUTE_TAGS = 549, 732         # Edit > Erase (Del), Special > Substitute Tags (Ctrl+E)
# Substitute Strings (EDIT_STRINGS) and Substitute Tags (EDIT_NAMES) share the paging layout below.
SUBSTITUTE = {'strings': (SUBSTITUTE_STRINGS, 'Substitute Strings ...', 'strings', False),
              'tags': (SUBSTITUTE_TAGS, 'Substitute Tagnames...', 'tags', True)}
WINDOW_LIST = 1007                       # "Windows to Open..." SysListView32
WINDOW_LIST_TITLE = 'Windows to Open...'
SELECTION_FIELDS = (3456, 3457, 3458, 3459)  # status bar X, Y, W, H of the selection
LINK_BUTTONS = {'disable': 2585, 'visibility': 2581, 'action': 2402}
LINK_TITLES = {'disable': 'Object Disabled -> Discrete Value', 'visibility': 'Object Visibility -> Discrete Value'}
ACTION_TITLE = 'Touch -> Action Script'
STRING_LABELS, STRING_EDITS, STRING_NEXT, STRING_COUNTER = 201, 401, 102, 103


class WindowMakerCrashed(RuntimeError):
    """wm.exe exited on its own. Nothing is saved before the final Save All, so a job can be restarted.
    `opening` names the window being opened when it happened (None if it died at another time)."""
    opening: str | None = None


def inside(point: tuple[int, int], area: tuple[int, int, int, int]) -> bool:
    left, top, right, bottom = area
    return left <= point[0] < right and top <= point[1] < bottom


def shift_into_view(point: tuple[int, int], bounds: tuple[int, int, int, int], margin: int = 8) -> tuple[int, int]:
    """How far to move a window (screen pixels) so that `point` lies inside `bounds` (left, top, right, bottom),
    at least `margin` from its edges; (0, 0) if it is already there."""
    left, top, right, bottom = bounds
    mx, my = min(margin, (right - left) // 4), min(margin, (bottom - top) // 4)
    def shift(value, low, high, m):
        if value >= high - m:
            return (high - 1 - m) - value
        if value < low + m:
            return (low + m) - value
        return 0
    return shift(point[0], left, right, mx), shift(point[1], top, bottom, my)


class Remote:
    """A buffer inside the (32-bit) WindowMaker process for list view and status bar messages."""

    def __init__(self, pid: int, size: int = 8192):
        import ctypes
        from ctypes import wintypes
        self.ct = ctypes
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.VirtualAllocEx.restype = ctypes.c_void_p
        k32.VirtualAllocEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD]
        k32.VirtualFreeEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD]
        for name in ('ReadProcessMemory', 'WriteProcessMemory'):
            getattr(k32, name).argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        u32 = ctypes.WinDLL('user32', use_last_error=True)
        u32.SendMessageW.restype = ctypes.c_ssize_t
        u32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
        self.k32, self.u32 = k32, u32
        # PROCESS_VM_OPERATION | VM_READ | VM_WRITE | QUERY_INFORMATION
        self.handle = k32.OpenProcess(0x0008 | 0x0010 | 0x0020 | 0x0400, False, pid)
        if not self.handle:
            raise OSError(ctypes.get_last_error(), 'OpenProcess failed')
        self.addr = k32.VirtualAllocEx(self.handle, None, size, 0x1000, 0x04)
        if not self.addr or self.addr > 0xFFFFFFFF:
            k32.CloseHandle(self.handle)
            raise OSError(ctypes.get_last_error(), 'Could not allocate a 32-bit buffer in WindowMaker')

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.k32.VirtualFreeEx(self.handle, self.addr, 0, 0x8000)
        self.k32.CloseHandle(self.handle)

    def send(self, hwnd, message, wparam, lparam=None):
        return self.u32.SendMessageW(hwnd, message, wparam, self.addr if lparam is None else lparam)

    def write(self, offset: int, data: bytes):
        buf = self.ct.create_string_buffer(data, len(data))
        if not self.k32.WriteProcessMemory(self.handle, self.addr + offset, buf, len(data), None):
            raise OSError(self.ct.get_last_error(), 'WriteProcessMemory failed')

    def read(self, offset: int, size: int) -> bytes:
        buf = self.ct.create_string_buffer(size)
        if not self.k32.ReadProcessMemory(self.handle, self.addr + offset, buf, size, None):
            raise OSError(self.ct.get_last_error(), 'ReadProcessMemory failed')
        return buf.raw

    @staticmethod
    def lvitem(item, state=0, mask=0, text_ptr=0):
        # LVITEMW (32-bit): mask, iItem, iSubItem, state, stateMask, pszText, cchTextMax, iImage, lParam, iIndent
        return struct.pack('<10I', 0x1 if text_ptr else 0x8, item, 0, state, mask, text_ptr, 2000 if text_ptr else 0, 0, 0, 0) + b'\0' * 24

    def listview_items(self, hwnd) -> list[str]:
        items = []
        for i in range(self.send(hwnd, 0x1004, 0, 0)):  # LVM_GETITEMCOUNT
            self.write(0, self.lvitem(i, text_ptr=self.addr + 256))
            length = self.send(hwnd, 0x1073, i)  # LVM_GETITEMTEXTW
            items.append(self.read(256, length * 2).decode('utf-16le'))
        return items

    def listview_set_state(self, hwnd, item, state, mask):
        self.write(0, self.lvitem(item, state, mask))
        return self.send(hwnd, 0x102B, item)  # LVM_SETITEMSTATE

    def listview_state(self, hwnd, item) -> int:
        """Selected/focused bits and the state image (check box) of one item."""
        return self.send(hwnd, 0x102C, item, 0xF003) & 0xFFFFFFFF  # LVM_GETITEMSTATE

    def listview_rect(self, hwnd, item) -> tuple[int, int, int, int]:
        self.send(hwnd, 0x1013, item, 0)  # LVM_ENSUREVISIBLE
        self.write(0, struct.pack('<4i', 0, 0, 0, 0))  # LVIR_BOUNDS
        self.send(hwnd, 0x100E, item)  # LVM_GETITEMRECT
        return struct.unpack('<4i', self.read(0, 16))


def answer_for(title: str, buttons: set[int]) -> int:
    """Which button to press on an unexpected popup. Never accept a change."""
    if title == 'Tagname Undefined':
        return IDCANCEL  # OK would open the Tagname Dictionary and create the tag
    if IDNO in buttons:
        return IDNO      # "save changes?" prompts
    if IDCANCEL in buttons:
        return IDCANCEL
    return IDOK          # plain message box


class Driver:
    def __init__(self, wm_exe: str, app: str, log):
        import win32con, win32gui, win32process
        self.con, self.gui, self.proc = win32con, win32gui, win32process
        self.log = log
        self.process = subprocess.Popen([wm_exe, legacy_path(app)])
        self.main = None

    # -------------------------------------------------------------- primitives
    def windows(self):
        found = []
        def collect(h, _):
            if self.proc.GetWindowThreadProcessId(h)[1] == self.process.pid and self.gui.IsWindowVisible(h):
                found.append(h)
        self.gui.EnumWindows(collect, None)
        return found

    def text(self, h) -> str:
        try:
            n = self.gui.SendMessage(h, self.con.WM_GETTEXTLENGTH, 0, 0)
            buf = self.gui.PyMakeBuffer((n + 1) * 2)
            self.gui.SendMessage(h, self.con.WM_GETTEXT, n + 1, buf)
            return buf.tobytes().decode('utf-16le', 'replace').split('\x00')[0]
        except Exception:
            return ''

    def children(self, h):
        kids = []
        try:
            self.gui.EnumChildWindows(h, lambda c, _: kids.append(c), None)
        except Exception:
            pass
        return kids

    def popups(self, known=()):
        result = []
        for h in self.windows():
            try:
                cls = self.gui.GetClassName(h)
            except Exception:  # closed while enumerating
                continue
            if h not in known and (cls == '#32770' or cls.endswith('SelBox')):
                result.append(h)
        return result

    def wait_popup(self, known=(), seconds=10):
        for _ in range(seconds * 4):
            time.sleep(0.25)
            fresh = self.popups(known)
            if fresh:
                time.sleep(0.4)
                return fresh[0]
        return None

    def item(self, dialog, cid):
        return self.gui.GetDlgItem(dialog, cid)

    def has_item(self, dialog, cid) -> bool:
        """GetDlgItem raises (error 1421) instead of returning 0 when the control does not exist."""
        try:
            return bool(self.item(dialog, cid))
        except Exception:
            return False

    def press(self, dialog, cid):
        self.gui.PostMessage(dialog, self.con.WM_COMMAND, cid, self.item(dialog, cid))

    def key(self, h, vk):
        self.gui.SendMessage(h, self.con.WM_KEYDOWN, vk, 0)
        self.gui.SendMessage(h, self.con.WM_KEYUP, vk, 0)
        time.sleep(0.12)

    def _class_name(self, h) -> str:
        try:
            return self.gui.GetClassName(h)
        except Exception:
            return ''

    def describe(self, h) -> dict:
        statics = []
        buttons = set()
        for c in self.children(h):
            cls = self._class_name(c)
            if cls == 'Static':
                statics.append(self.text(c))
            elif cls == 'Button':
                try:
                    buttons.add(self.gui.GetDlgCtrlID(c))
                except Exception:
                    continue
        return {'title': self.text(h), 'message': ' '.join(s for s in statics if s.strip()), 'buttons': buttons}

    def drain(self, known=(), seconds=3.0) -> list[dict]:
        """Dismiss popups that appear within `seconds`, never accepting anything."""
        seen = []
        end = time.time() + seconds
        while time.time() < end:
            time.sleep(0.25)
            for h in self.popups(known):
                info = self.describe(h)
                if info['title'] == WINDOW_LIST_TITLE:
                    # WindowMaker can show its startup window list late, during the first edit.
                    # It is not an answer to anything we did, so close it without counting it.
                    self.log(f'popup {info["title"]!r} (startup window list) -> {IDCANCEL}')
                    self.gui.PostMessage(h, self.con.WM_COMMAND, IDCANCEL, 0)
                    time.sleep(0.6)
                    continue
                choice = answer_for(info['title'], info['buttons'])
                self.log(f'popup {info["title"]!r}: {info["message"]!r} -> {choice}')
                seen.append({'title': info['title'], 'message': info['message']})
                self.gui.PostMessage(h, self.con.WM_COMMAND, choice, 0)
                time.sleep(0.6)
                end = max(end, time.time() + 1.5)
        return seen

    # -------------------------------------------------------------- lifecycle
    def start(self, timeout=240):
        for second in range(timeout):
            time.sleep(1)
            if self.process.poll() is not None:
                raise RuntimeError(f'WindowMaker exited during startup (code {self.process.returncode})')
            self.dismiss_window_list()
            self.main = next((h for h in self.windows() if self.gui.GetClassName(h) == 'Wmak Class'), None)
            if self.main and not self.popups() and second > 3:
                self.settle()
                return
        raise RuntimeError('WindowMaker did not become ready')

    def dismiss_window_list(self) -> bool:
        """Close the startup 'Windows to Open...' list if it is showing."""
        found = False
        for h in self.popups():
            if self.text(h) == WINDOW_LIST_TITLE:
                self.gui.PostMessage(h, self.con.WM_COMMAND, IDCANCEL, 0)
                found = True
        if found:
            time.sleep(0.8)
        return found

    def cpu_seconds(self) -> float:
        """CPU time wm.exe has used so far (kernel + user)."""
        times = self.proc.GetProcessTimes(int(self.process._handle))
        return (times['KernelTime'] + times['UserTime']) / 1e7

    def settle(self, margin=4.0, quiet=4.0, limit=60.0):
        """Wait until WindowMaker stops initialising (wizard DLLs load after the main window appears);
        opening a window too early crashed wm.exe in MFC42.DLL on InTouch 10.5. Being idle for input is not
        enough, so also wait until its CPU use stays near zero for `quiet` seconds (at most `limit`)."""
        import win32event
        try:
            win32event.WaitForInputIdle(int(self.process._handle), 30000)
        except Exception as exc:  # not fatal: fall back to the fixed margin
            self.log(f'WaitForInputIdle: {exc}')
        time.sleep(margin)
        try:
            started = calm_since = time.time()
            last = self.cpu_seconds()
            while time.time() - started < limit:
                time.sleep(1)
                now = self.cpu_seconds()
                if now - last > 0.1:         # still working
                    calm_since = time.time()
                elif time.time() - calm_since >= quiet:
                    break
                last = now
            self.log(f'settled after {time.time() - started + margin:.0f}s (cpu {last:.1f}s)')
        except Exception as exc:
            self.log(f'could not watch the CPU use: {exc}')
        self.alive()

    def alive(self, doing='starting'):
        if self.process.poll() is not None:
            raise WindowMakerCrashed(f'WindowMaker exited while {doing} (code {self.process.returncode:#x})')

    def close(self, timeout=90) -> int | None:
        for attempt in range(timeout):
            if self.process.poll() is not None:
                break
            dialogs = self.popups()
            if dialogs:
                for h in dialogs:
                    try:
                        info = self.describe(h)
                        if self.gui.GetClassName(h).endswith('SelBox') or info['title'] in (
                                'Condition Scripts', 'QuickFunctions', 'Data Change Scripts', 'Application Script'):
                            choice = IDCANCEL
                        else:
                            choice = answer_for(info['title'], info['buttons'])
                        self.log(f'close: {info["title"]!r} {info["message"]!r} -> {choice}')
                        self.gui.PostMessage(h, self.con.WM_COMMAND, choice, 0)
                    except Exception as exc:  # the dialog closed while we looked at it
                        self.log(f'close: dialog vanished ({exc})')
            elif self.main and attempt % 3 == 0:
                self.gui.PostMessage(self.main, self.con.WM_COMMAND, EXIT_COMMAND, 0)
            time.sleep(1)
        return self.process.poll()

    # -------------------------------------------------------------- edits
    def select_script(self, dialog, field, name) -> bool:
        if self.text(self.item(dialog, field)) == name:
            return True
        self.press(dialog, PICK)
        selector = self.wait_popup([dialog], 8)
        if not selector or not self.gui.GetClassName(selector).endswith('SelBox'):
            raise RuntimeError('Script selector did not open')
        edit = next((c for c in self.children(selector) if self.gui.GetClassName(c) == 'Edit'), None)
        self.key(edit, self.con.VK_HOME)
        previous = None
        for _ in range(5000):
            current = self.text(edit)
            if current == name or current == previous:
                break
            previous = current
            self.key(edit, self.con.VK_DOWN)
        if self.text(edit) != name:
            self.gui.PostMessage(selector, self.con.WM_COMMAND, IDCANCEL, 0)
            time.sleep(0.8)
            return False
        for message, code in ((self.con.WM_KEYDOWN, self.con.VK_RETURN), (self.con.WM_CHAR, 13),
                              (self.con.WM_KEYUP, self.con.VK_RETURN)):
            self.gui.PostMessage(edit, message, code, 0)
        time.sleep(1.5)
        return self.text(self.item(dialog, field)) == name

    def apply(self, edit: dict) -> dict:
        menu, field, slots = EDITORS[edit['kind']]
        result = {'id': edit['id'], 'status': 'failed', 'popups': []}
        if self.dismiss_window_list():
            self.log('closed the startup window list before the edit')
        self.gui.PostMessage(self.main, self.con.WM_COMMAND, menu, 0)
        dialog = self.wait_popup((), 10)
        if not dialog:
            result['error'] = 'Script editor did not open'
            return result
        try:
            if field and not self.select_script(dialog, field, edit['key']):
                result['error'] = f'Script {edit["key"]!r} not found in the editor selector'
                return result
            if slots:
                combo = self.item(dialog, COMBO)
                index = slots[edit['slot']]
                self.gui.SendMessage(combo, self.con.CB_SETCURSEL, index, 0)
                self.gui.SendMessage(dialog, self.con.WM_COMMAND, (self.con.CBN_SELCHANGE << 16) | COMBO, combo)
                time.sleep(0.5)
                result['popups'] += self.drain([dialog], 1.5)
                if self.gui.SendMessage(combo, self.con.CB_GETCURSEL, 0, 0) != index:
                    result['error'] = 'WindowMaker refused to switch script type (the currently shown script does not validate)'
                    return result
            editor = self.item(dialog, EDITOR)
            result['editor_before'] = self.text(editor)
            self.gui.SendMessage(editor, self.con.WM_SETTEXT, 0, edit['script'])
            self.gui.SendMessage(dialog, self.con.WM_COMMAND, (self.con.EN_CHANGE << 16) | EDITOR, editor)
            self.press(dialog, VALIDATE)
            result['popups'] += self.drain([dialog], 3)
            if result['popups']:
                result['error'] = 'WindowMaker rejected the script; nothing was saved'
                return result
            has_save = self.has_item(dialog, SAVE)   # Application Scripts has only OK
            self.press(dialog, SAVE if has_save else OK)
            result['popups'] += self.drain([dialog] if has_save else [], 3)
            if result['popups']:
                result['error'] = 'WindowMaker reported a problem while saving'
                return result
            result['status'] = 'saved'
            return result
        except Exception as exc:
            result['error'] = f'{type(exc).__name__}: {exc}'
            return result
        finally:
            if self.gui.IsWindow(dialog) and self.gui.IsWindowVisible(dialog):
                # After a successful Save nothing is pending; after a failure discard the edit.
                self.gui.PostMessage(dialog, self.con.WM_COMMAND, IDCANCEL, 0)
                result['popups'] += self.drain((), 2.5)

    # -------------------------------------------------------------- objects
    def click(self, hwnd, x, y):
        # Down and up back to back at the same point: a selection, never a drag.
        lparam = ((y & 0xFFFF) << 16) | (x & 0xFFFF)
        self.gui.PostMessage(hwnd, self.con.WM_LBUTTONDOWN, self.con.MK_LBUTTON, lparam)
        self.gui.PostMessage(hwnd, self.con.WM_LBUTTONUP, 0, lparam)

    def real_click(self, hwnd, x, y):
        """A click made with the real mouse (what a person does), only if `hwnd` is what is under the cursor.
        Posted button messages are not equivalent: wm.exe crashed in MFC42 when the Open Window list was
        driven that way, while opening the same window by hand works."""
        import win32api
        sx, sy = self.gui.ClientToScreen(hwnd, (x, y))
        try:
            self.gui.SetForegroundWindow(self.gui.GetAncestor(hwnd, self.con.GA_ROOT))
        except Exception as exc:  # Windows may refuse to change the foreground window
            self.log(f'SetForegroundWindow: {exc}')
        win32api.SetCursorPos((sx, sy))
        time.sleep(0.3)
        under = self.gui.WindowFromPoint((sx, sy))
        if under != hwnd:
            raise RuntimeError(f'Refusing to click {sx},{sy}: window {under} is under the cursor, not {hwnd}')
        win32api.mouse_event(self.con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        time.sleep(0.08)
        win32api.mouse_event(self.con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)

    def visible(self, h) -> bool:
        return bool(h) and self.gui.IsWindow(h) and self.gui.IsWindowVisible(h)

    def statusbar(self):
        return next((c for c in self.children(self.main) if self._class_name(c) == 'msctls_statusbar32'), None)

    def selection(self):
        bar = self.statusbar()
        if not bar:
            return None
        by_id = {}
        for c in self.children(bar):
            try:
                cid = self.gui.GetDlgCtrlID(c)
            except Exception:
                continue
            if cid in SELECTION_FIELDS:
                by_id[cid] = self.text(c).strip()
        if len(by_id) != len(SELECTION_FIELDS):
            return None
        try:
            return tuple(int(by_id[cid]) for cid in SELECTION_FIELDS)
        except ValueError:
            return None

    def find_control(self, root, cid, cls='Button'):
        return next((c for c in self.children(root)
                     if self.gui.GetDlgCtrlID(c) == cid and self.gui.GetClassName(c) == cls), None)

    def statics(self, dialog) -> list[str]:
        return [self.text(c) for c in self.children(dialog) if self.gui.GetClassName(c) == 'Static']

    def cancel(self, *dialogs):
        for dialog in dialogs:
            if not dialog:
                continue
            if self.visible(dialog):
                self.gui.PostMessage(dialog, self.con.WM_COMMAND, IDCANCEL, 0)
                time.sleep(0.8)

    def open_window(self, title: str):
        try:
            window = self._open_window(title)
        except WindowMakerCrashed as exc:
            exc.opening = title
            raise
        self.log_geometry(window, f'opened {title!r}')
        return window

    def _open_window(self, title: str):
        known = set(self.children(self.main))
        self.gui.PostMessage(self.main, self.con.WM_COMMAND, OPEN_WINDOW, 0)
        dialog = self.wait_popup((), 10)
        if not dialog or self.text(dialog) != 'Windows to Open...':
            raise RuntimeError('The Open Window dialog did not appear')
        try:
            view = self.item(dialog, WINDOW_LIST)
            with Remote(self.process.pid) as remote:
                items = remote.listview_items(view)
                if items.count(title) != 1:
                    raise RuntimeError(f'Window {title!r} is not listed exactly once in Open Window')
                index = items.index(title)
                left, top, right, bottom = remote.listview_rect(view, index)
                self.log(f'Open Window list before the click: {[hex(remote.listview_state(view, i)) for i in range(len(items))]}')
            # The list draws its own check boxes; a click on the box marks the window to open.
            self.real_click(view, left + 7, (top + bottom) // 2)
            with Remote(self.process.pid) as remote:
                self.log(f'Open Window list after the click: {[hex(remote.listview_state(view, i)) for i in range(len(items))]}')
            time.sleep(0.8)
            ok = self.item(dialog, IDOK)
            width, height = self.gui.GetClientRect(ok)[2:]
            self.real_click(ok, width // 2, height // 2)
        except Exception:
            self.cancel(dialog)
            raise
        for _ in range(120):
            time.sleep(0.5)
            self.alive(f'opening {title!r}')
            fresh = [c for c in self.children(self.main) if c not in known and self.gui.GetClassName(c) == 'AppWindow']
            if fresh:
                time.sleep(1.5)
                popups = self.drain((), 1.5)
                self.alive(f'opening {title!r}')
                titles = [self.text(c) for c in fresh]
                if titles != [title] or popups:
                    # An untitled frame is what a crashing wm.exe leaves behind; give it time to exit.
                    for _ in range(10):
                        time.sleep(0.5)
                        self.alive(f'opening {title!r}')
                    raise RuntimeError(f'Opening {title!r} opened {titles} with popups {popups}')
                return fresh[0]
        raise RuntimeError(f'Window {title!r} did not open')

    def visible_area(self, window) -> tuple[int, int, int, int]:
        """The part of the window's client area shown on screen (window client coordinates).
        Large windows are clipped by WindowMaker's MDI area; clicks outside it select nothing."""
        left, top, right, bottom = self.gui.GetClientRect(window)
        parent = self.gui.GetParent(window)
        if parent:
            p_left, p_top, p_right, p_bottom = self.gui.GetClientRect(parent)
            x0, y0 = self.gui.ScreenToClient(window, self.gui.ClientToScreen(parent, (p_left, p_top)))
            x1, y1 = self.gui.ScreenToClient(window, self.gui.ClientToScreen(parent, (p_right, p_bottom)))
            left, top, right, bottom = max(left, x0), max(top, y0), min(right, x1), min(bottom, y1)
        return left, top, right, bottom

    def geometry(self, window) -> dict:
        """Window frame and client rectangles and the MDI area, all in screen coordinates (for diagnostics)."""
        gui = self.gui
        left, top, right, bottom = gui.GetClientRect(window)
        info = {'window_rect': gui.GetWindowRect(window),
                'client': (*gui.ClientToScreen(window, (left, top)), *gui.ClientToScreen(window, (right, bottom)))}
        parent = gui.GetParent(window)
        if parent:
            p_left, p_top, p_right, p_bottom = gui.GetClientRect(parent)
            info['mdi'] = (*gui.ClientToScreen(parent, (p_left, p_top)), *gui.ClientToScreen(parent, (p_right, p_bottom)))
        return info

    def log_geometry(self, window, what: str):
        try:
            self.log(f'geometry ({what}): {self.geometry(window)} visible_area={self.visible_area(window)} '
                     f'mdi_class={self.gui.GetClassName(self.gui.GetParent(window))} '
                     f'main_window={self.gui.GetWindowRect(self.main)} maximized={bool(self.gui.IsZoomed(self.main))}')
        except Exception as exc:  # diagnostics must never break an edit
            self.log(f'geometry ({what}) unavailable: {exc}')

    def place(self, window, x: int, y: int):
        """Move a window to (x, y) in its parent's client coordinates, keeping size, order and focus."""
        flags = self.con.SWP_NOSIZE | self.con.SWP_NOZORDER | self.con.SWP_NOACTIVATE
        self.gui.SetWindowPos(window, 0, x, y, 0, 0, flags)
        time.sleep(0.5)

    def restore_positions(self) -> bool:
        """Put every moved window back exactly where it was (WindowMaker saves the position in the .win).
        True only if each one is at its original screen rectangle again."""
        ok = True
        for window, (x, y, rect) in list(getattr(self, 'moved', {}).items()):
            if self.gui.IsWindow(window):
                self.place(window, x, y)
                now = self.gui.GetWindowRect(window)
                if now != rect:
                    self.log(f'window {window} is at {now}, not back at {rect}')
                    ok = False
                else:
                    self.log(f'window {window} back at {rect}')
        self.moved = {}
        return ok

    def reach(self, window, target: dict) -> tuple[int, int]:
        """The client point to click for `target`. WindowMaker's MDI area has no scroll bars and zoom only
        enlarges (100-500%), so an object in a window placed mostly outside the visible area (fixed-position
        overlay windows on a small screen) is brought into view by moving the window itself. The original
        position is put back by restore_positions, which must run before anything is saved."""
        point = (target['px'], target['py'])
        if inside(point, self.visible_area(window)):
            return point
        self.log_geometry(window, f'object {point} outside the visible area')
        parent = self.gui.GetParent(window)
        if parent:
            geometry = self.geometry(window)
            left, top, *_ = geometry['client']
            dx, dy = shift_into_view((left + point[0], top + point[1]), geometry['mdi'])
            rect = geometry['window_rect']
            x, y = self.gui.ScreenToClient(parent, (rect[0], rect[1]))
            self.moved = getattr(self, 'moved', {})
            self.moved.setdefault(window, (x, y, rect))
            self.place(window, x + dx, y + dy)
            self.log(f'moved window by {dx},{dy}: now {self.gui.GetWindowRect(window)}')
            if inside(point, self.visible_area(window)):
                return point
        area = self.visible_area(window)
        self.log_geometry(window, f'object {point} still outside the visible area')
        if not self.restore_positions():
            raise RuntimeError('Could not put the window back where it was; nothing was saved')
        geometry = self.geometry(window)
        raise RuntimeError(f'The object at {point[0]},{point[1]} is outside the part of the window '
                           f'WindowMaker shows on this screen (x {area[0]}-{area[2]}, y {area[1]}-{area[3]}; '
                           f'window {geometry["window_rect"]}, MDI area {geometry.get("mdi")}), even after moving '
                           'the window; nothing was changed. Use a larger screen, or a whole-window substitution '
                           'without index.')

    def select(self, window, target: dict):
        self.click(window, *self.reach(window, target))
        time.sleep(0.8)
        got = self.selection()
        want = (target['x'], target['y'], target['width'], target['height'])
        if got != want:
            raise RuntimeError(f'Clicking {target["px"]},{target["py"]} selected {got}, expected {want}; nothing was changed')

    def links_dialog(self, button_id: int):
        """Open Animation Links for the selection and press one link button; returns (links dialog, editor)."""
        known = set(self.popups())
        self.gui.PostMessage(self.main, self.con.WM_COMMAND, ANIMATION_LINKS, 0)
        if not self.wait_popup(known, 8):
            raise RuntimeError('Animation Links did not open')
        time.sleep(1)
        # Two top-level dialogs: a header (OK, Prev/Next Link) and the link selection page.
        fresh = self.popups(known)
        links = next((h for h in fresh if self.find_control(h, 902)), None)
        page = next((h for h in fresh if self.find_control(h, button_id)), None)
        if not links or not page:
            info = self.describe(fresh[0]) if fresh else {'title': '', 'message': ''}
            self.cancel(links, *fresh)
            raise RuntimeError(f'Animation Links unavailable for this object: {info["message"] or info["title"]!r}')
        button = self.find_control(page, button_id)
        self.gui.PostMessage(page, self.con.WM_COMMAND, button_id, button)
        editor = self.wait_popup(set(fresh) | known, 8)
        if not editor:
            self.cancel(links)
            raise RuntimeError('The link editor did not open')
        self.link_pages = set(fresh)
        return links, editor

    def finish_links(self, links, editor, ok_id, result):
        pages = getattr(self, 'link_pages', set())
        known = set(self.popups()) - {links, editor} - pages
        self.press(editor, ok_id)
        result['popups'] += self.drain(known | pages | {links, editor}, 2.5)
        if result['popups'] or self.visible(editor):
            raise RuntimeError('WindowMaker rejected the link; nothing was saved')
        self.press(links, IDOK)
        result['popups'] += self.drain(known | pages, 2.5)
        if result['popups'] or self.visible(links):
            raise RuntimeError('WindowMaker reported a problem while applying the links')

    def set_link(self, window, op: dict, result: dict):
        self.select(window, op['target'])
        links, editor = self.links_dialog(LINK_BUTTONS[op['link']])
        try:
            if LINK_TITLES[op['link']] not in self.statics(editor):
                raise RuntimeError(f'Unexpected link editor {self.statics(editor)[:2]}')
            edit = self.item(editor, EDITOR)
            result['before'] = self.text(edit)
            if result['before'].strip() != op['before'].strip():
                raise RuntimeError(f'Current expression {result["before"]!r} differs from the report {op["before"]!r}')
            self.gui.SendMessage(edit, self.con.WM_SETTEXT, 0, op['expression'])
            self.gui.SendMessage(editor, self.con.WM_COMMAND, (self.con.EN_CHANGE << 16) | EDITOR, edit)
            self.finish_links(links, editor, IDOK, result)
        finally:
            self.cancel(editor, links)

    def set_action(self, window, op: dict, result: dict):
        self.select(window, op['target'])
        links, editor = self.links_dialog(LINK_BUTTONS['action'])
        try:
            if self.text(editor) != ACTION_TITLE:
                raise RuntimeError(f'Unexpected editor {self.text(editor)!r}')
            # The condition combo is owner-drawn (no readable text). The script shown must be the
            # one in the report, which pins the condition: objects with one action script only.
            result['condition_index'] = self.gui.SendMessage(self.item(editor, COMBO), self.con.CB_GETCURSEL, 0, 0)
            edit = self.item(editor, EDITOR)
            result['before'] = self.text(edit)
            if script_lines(result['before']) != script_lines(op['before']):
                raise RuntimeError('The action script in the editor differs from the report')
            self.gui.SendMessage(edit, self.con.WM_SETTEXT, 0, op['script'])
            self.gui.SendMessage(editor, self.con.WM_COMMAND, (self.con.EN_CHANGE << 16) | EDITOR, edit)
            known = set(self.popups())
            self.press(editor, VALIDATE)
            result['popups'] += self.drain(known, 3)
            if result['popups']:
                raise RuntimeError('WindowMaker rejected the script; nothing was saved')
            self.finish_links(links, editor, OK, result)
        finally:
            self.cancel(editor, links)

    def delete(self, window, op: dict, result: dict):
        """Erase exactly the object the report located (the selection is checked before erasing).
        The status bar keeps showing the erased bounds (observed on InTouch 10.5), so the proof that
        only this object went away is the window report exported after saving."""
        self.select(window, op['target'])
        known = set(self.popups())
        self.gui.PostMessage(self.main, self.con.WM_COMMAND, ERASE, 0)
        time.sleep(0.8)
        result['popups'] += self.drain(known, 2)
        if result['popups']:
            raise RuntimeError('WindowMaker asked something while erasing; nothing was confirmed')

    def substitute(self, window, op: dict, result: dict):
        menu, header, key, ignore_case = SUBSTITUTE[op['op']]
        if op.get('target'):
            self.select(window, op['target'])
        else:
            self.gui.PostMessage(self.main, self.con.WM_COMMAND, SELECT_ALL, 0)
            time.sleep(1)
        known = set(self.popups())
        self.gui.PostMessage(self.main, self.con.WM_COMMAND, menu, 0)
        dialog = self.wait_popup(known, 8)
        try:
            if not dialog or header not in self.statics(dialog):
                raise RuntimeError(f'{header} did not open')
            # Tag names are case-insensitive; the dialog lists them as the dictionary spells them.
            fold = str.casefold if ignore_case else (lambda s: s)
            wanted = {fold(k): v for k, v in op[key].items()}
            done, listed = set(), []
            counter = re.findall(r'\d+', self.text(self.item(dialog, STRING_COUNTER)))
            if len(counter) != 2:
                raise RuntimeError(f'Unexpected page counter {self.text(self.item(dialog, STRING_COUNTER))!r}')
            total, previous = int(counter[1]), None
            # The page counter is not refreshed while paging; a page identical to the last one is the end.
            for _ in range(total // 10 + 2):
                page = [(k, self.text(self.item(dialog, STRING_LABELS + k))) for k in range(10)
                        if self.visible(self.item(dialog, STRING_EDITS + k))]
                if page == previous:
                    break
                previous = page
                for k, current in page:
                    listed.append(current)
                    if fold(current) in wanted:
                        edit = self.item(dialog, STRING_EDITS + k)
                        self.gui.SendMessage(edit, self.con.WM_SETTEXT, 0, wanted[fold(current)])
                        self.gui.SendMessage(dialog, self.con.WM_COMMAND, (self.con.EN_CHANGE << 16) | (STRING_EDITS + k), edit)
                        done.add(fold(current))
                self.press(dialog, STRING_NEXT)
                time.sleep(0.8)
            result[f'{key}_listed'] = listed
            if done != set(wanted):
                raise RuntimeError(f'Not offered by {header}: {sorted(set(wanted) - done)}')
            self.press(dialog, IDOK)
            # An unknown new tag makes WindowMaker ask to define it: always cancelled, so the change fails.
            result['popups'] += self.drain(known, 2.5)
            if result['popups'] or self.visible(dialog):
                raise RuntimeError(f'WindowMaker reported a problem in {header}')
        finally:
            self.cancel(dialog)

    def edit_window(self, group: dict) -> list[dict]:
        window = self.open_window(group['window'])
        outcomes = []
        for op in group['ops']:
            result = {'id': op['id'], 'status': 'failed', 'popups': []}
            outcomes.append(result)
            try:
                {'link': self.set_link, 'action': self.set_action, 'strings': self.substitute,
                 'tags': self.substitute, 'delete': self.delete}[op['op']](window, op, result)
                result['status'] = 'applied'
            except Exception as exc:
                result['error'] = f'{type(exc).__name__}: {exc}'
                self.alive(f'editing {group["window"]!r}')  # a crash is retried, a refusal is not
                break
        try:
            restored = self.restore_positions()
        except Exception as exc:
            restored = False
            self.log(f'restoring the window position failed: {exc}')
        if not restored:
            failure = {'status': 'failed', 'error': 'Could not put the window back where it was; nothing was saved'}
            if outcomes:
                outcomes[-1].update(failure)
            else:  # a window opened only to be saved again (resolution conversion) has no edits
                outcomes.append({'id': f'open {group["window"]}', 'popups': [], **failure})
        return outcomes

    def save_all(self) -> list[dict]:
        known = set(self.popups())
        self.gui.PostMessage(self.main, self.con.WM_COMMAND, SAVE_ALL_WINDOWS, 0)
        return self.drain(known, 4)


def run_objects(driver: 'Driver', job: dict, output: dict, log):
    for group in job['windows']:
        outcomes = driver.edit_window(group)
        output['objects'] += outcomes
        log(f'window {group["window"]}: {[o["status"] for o in outcomes]}')
        if any(o['status'] != 'applied' for o in outcomes) or len(outcomes) != len(group['ops']):
            return False
    output['save_popups'] = driver.save_all()
    log(f'saved: {output["save_popups"]}')
    return not output['save_popups']


def run_report(job: dict, output: dict, log):
    """Export the window report from the same elevated process (one UAC prompt for the whole job)."""
    report = job.get('report')
    if not report:
        return
    process = subprocess.Popen(report['command_line'], cwd=job['app'])
    try:
        output['report_exit'] = process.wait(timeout=report.get('timeout', 1800))
    except subprocess.TimeoutExpired:
        output['report_exit'] = None
        log('report export timed out; terminating WindowMaker')
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)


def clear_stale_lock(app: str, log):
    """A wm.exe that crashes leaves appedit.lok (read-only) in the application folder, and the next
    WindowMaker then exits at startup with code 0. Only called once the crashed process is gone."""
    lock = Path(app) / 'appedit.lok'
    if lock.exists():
        try:
            lock.chmod(0o666)
            lock.unlink()
            log(f'removed the lock file {lock.name} left by the crashed WindowMaker')
        except OSError as exc:
            log(f'could not remove {lock}: {exc}')


def main(job_path: str) -> int:
    job_file = Path(job_path)
    job = json.loads(job_file.read_text(encoding='utf-8'))
    result_path = job_file.with_name('driver_result.json')
    log_path = job_file.with_name('driver.log')

    def log(message):
        with log_path.open('a', encoding='utf-8') as handle:
            handle.write(f'{time.strftime("%H:%M:%S")} {message}\n')

    restarts: list[str] = []
    opened_when_crashed: list[str | None] = []
    # Object jobs save only at the very end, so a crash before that leaves the files untouched and the
    # whole job can run again. Script jobs save per script and are never restarted.
    attempts = MAX_ATTEMPTS if job.get('windows') and not job.get('edits') else 1
    for attempt in range(attempts):
        output, saved, crashed = run_once(job, log)
        if not crashed or saved or attempt + 1 == attempts:
            break
        restarts.append(crashed)
        opened_when_crashed.append(output.get('crashed_opening'))
        log(f'{crashed}; nothing was saved, starting WindowMaker again')
        clear_stale_lock(job['app'], log)
    output['restarts'] = restarts
    # The same window killing wm.exe in every fresh session: report it plainly instead of a generic crash.
    window = output.get('crashed_opening')
    if crashed and window and len(restarts) + 1 == attempts and set(opened_when_crashed + [window]) == {window}:
        output['unopenable_window'] = window
        output['error'] = (output['error'] or '').rstrip() + (
            f'\nThis window could not be opened on this PC: WindowMaker closed itself ({crashed.split("(")[-1].rstrip(")")}) '
            f'each of the {attempts} times it opened {window!r}. Nothing was changed. The crash can be intermittent '
            '(try again), but if it repeats, edit this window on another PC (the plant PC) or with a whole-window replacement.')
    try:
        if saved and not output['still_running']:
            run_report(job, output, log)
    finally:
        write_json(result_path, output)
    return 0


def run_once(job: dict, log) -> tuple[dict, bool, str | None]:
    """One WindowMaker session: (result, saved, crash message if wm.exe died on its own)."""
    output = {'edits': [], 'objects': [], 'error': None, 'exit_code': None}
    driver = None
    saved, crashed = False, None
    try:
        driver = Driver(job['wm_exe'], job['app'], log)
        driver.start()
        log('WindowMaker ready')
        for edit in job.get('edits', []):
            outcome = driver.apply(edit)
            log(f'edit {edit["id"]}: {outcome["status"]} {outcome.get("error") or ""}')
            output['edits'].append(outcome)
        if job.get('windows'):
            saved = run_objects(driver, job, output, log)
    except WindowMakerCrashed as exc:
        crashed = str(exc)
        output['crashed_opening'] = exc.opening
        output['error'] = traceback.format_exc()
        log(output['error'])
    except Exception:
        output['error'] = traceback.format_exc()
        log(output['error'])
    finally:
        if driver is not None:
            if driver.process.poll() is not None:
                output['exit_code'] = driver.process.returncode
            else:
                try:
                    output['exit_code'] = driver.close()
                except Exception:
                    output['error'] = (output['error'] or '') + traceback.format_exc()
                    try:
                        output['exit_code'] = driver.process.wait(timeout=60)
                    except subprocess.TimeoutExpired:
                        output['exit_code'] = None
            output['still_running'] = output['exit_code'] is None
    return output, saved, crashed


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
