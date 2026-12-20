import difflib
import json
import os
import re
import sys
import threading

from PyQt5 import QtCore, QtWidgets
from PyQt5.QtCore import Qt

from basic_def import _build_unique_shortcut_path
from main import _pick_file
from scanner_manage_page import (
    _create_lnk,
    _get_work_folder,
    _is_ignored,
    _load_ignored_targets,
    _normalize_path,
    _parse_rom_extensions,
    _safe_name,
)


MODE_EXE = "exe"
MODE_ROM = "rom"

# 批量添加页的独立配置（记录最近使用的游戏库文件夹）
if getattr(sys, 'frozen', False):
    BATCH_ADD_CONFIG_PATH = os.path.join(os.path.dirname(sys.executable), 'config', 'batch_add.json')
else:
    BATCH_ADD_CONFIG_PATH = os.path.join(os.path.dirname(__file__), 'config', 'batch_add.json')

_MAX_RECENT_FOLDERS = 8


def _load_recent_folders():
    try:
        with open(BATCH_ADD_CONFIG_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception:
        return []

    raw = data.get('recent_folders') if isinstance(data, dict) else data
    if not isinstance(raw, list):
        return []

    folders = []
    seen = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            continue
        path = os.path.normpath(item.strip())
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        folders.append(path)
    return folders[:_MAX_RECENT_FOLDERS]


def _save_recent_folders(folders):
    try:
        os.makedirs(os.path.dirname(BATCH_ADD_CONFIG_PATH), exist_ok=True)
        with open(BATCH_ADD_CONFIG_PATH, 'w', encoding='utf-8') as f:
            json.dump({'recent_folders': folders[:_MAX_RECENT_FOLDERS]},
                      f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[BatchAdd] 保存游戏库文件夹记录失败: {e}")

# 常用模拟器参数模板：名称、参数模板、ROM 扩展名
EMULATOR_TEMPLATES = [
    ("RetroArch",  '-L cores\\core.dll "{rom}"', ".zip,.7z,.iso,.cue,.chd"),
    ("PCSX2",      '"{rom}"',                     ".iso,.bin,.cue,.chd,.gz"),
    ("Dolphin",    '--exec "{rom}"',              ".iso,.wbfs,.gcm,.ciso,.elf,.dol"),
    ("RPCS3",      '"{rom}"',                     ".pkg,.iso"),
    ("PPSSPP",     '"{rom}"',                     ".iso,.cso,.pbp,.elf"),
    ("Citra",      '"{rom}"',                     ".3ds,.cia,.cci,.3dsx"),
    ("MAME",       '"{rom}"',                     ".zip,.7z"),
    ("mednafen",   '"{rom}"',                     ".cue,.iso,.chd,.pce,.ngc"),
    ("Yuzu",       '"{rom}"',                     ".nsp,.xci,.nsz"),
    ("Ryujinx",    '"{rom}"',                     ".nsp,.xci"),
]

# 明显不是游戏主程序的目录 / 文件名关键字
_EXE_NOISE_DIRS = {
    "redist", "redistributables", "_commonredist", "commonredist",
    "directx", "vcredist", "dotnet", "installer", "install", "setup",
    "support", "thirdparty", "third_party", "uninstall", "crashreport",
    "crashpad", "easyanticheat", "battleye", "anticheat", "tools",
}
_EXE_NOISE_WORDS = (
    "unins", "uninstall", "setup", "installer", "update", "updater", "patcher",
    "crashreport", "crashpad", "crashhandler", "bugreport", "vcredist",
    "dxsetup", "dxwebsetup", "directx", "dotnet", "easyanticheat", "battleye",
    "anticheat", "helper", "notification", "notify", "python", "pythonw",
    "node", "javaw",
)
_EXE_NOISE_TOKENS = tuple(re.sub(r"[^0-9a-z]+", "", w.lower()) for w in _EXE_NOISE_WORDS)
# 这些通用运行时名只在完全匹配时视为噪声，避免误伤同名游戏
_EXE_NOISE_EXACT = {"python", "pythonw", "node", "javaw", "ffmpeg"}

# 扫描 EXE 时跳过的大型资源目录，避免遍历大量无效文件
_EXE_PRUNE_DIRS = _EXE_NOISE_DIRS | {
    "content", "assets", "audio", "video", "movies", "textures", "shaders",
    "sound", "sounds", "music", "maps", "paks", "assetbundles",
    "streamingassets", "localization",
}

_SKIP_GAME_DIRS = {
    "$recycle.bin", "system volume information", "$windows.~bt", "$windows.~ws",
    "recovery", "config.msi",
}

_ROM_EXT_PRIORITY = {
    ".m3u": 100, ".cue": 95, ".chd": 90, ".gdi": 85, ".iso": 80, ".rvz": 78,
    ".wbfs": 76, ".gcm": 74, ".nsp": 72, ".xci": 70, ".3ds": 68, ".cia": 66,
    ".pbp": 64, ".cso": 62, ".gz": 55, ".zip": 40, ".7z": 38, ".bin": 20,
}


def _norm_token(value):
    return re.sub(r"[^0-9a-z]+", "", str(value or "").lower())


def _entry_is_grey(entry):
    return bool(entry.get("added")) or entry.get("status") in ("empty", "ignored", "error")


def _iter_files(game_dir, exts, max_depth=5, prune_dirs=None):
    """递归遍历游戏文件夹，产出 (路径, 相对深度)。"""
    base = os.path.abspath(game_dir)
    for root, dirs, files in os.walk(base):
        rel = os.path.relpath(root, base)
        depth = 0 if rel == "." else rel.count(os.sep) + 1

        cleaned = []
        for d in dirs:
            if d.startswith("."):
                continue
            if prune_dirs and d.lower() in prune_dirs:
                continue
            cleaned.append(d)
        dirs[:] = cleaned
        if depth >= max_depth:
            dirs[:] = []

        for name in files:
            ext = os.path.splitext(name)[1].lower()
            if ext in exts:
                yield os.path.join(root, name), depth


def _pe_subsystem(path):
    """读取 PE 头 Subsystem，2=Windows GUI，3=控制台，失败返回 None。"""
    try:
        with open(path, "rb") as f:
            data = f.read(8192)
        if len(data) < 0x40 or data[:2] != b"MZ":
            return None
        e_lfanew = int.from_bytes(data[0x3C:0x40], "little")
        if e_lfanew <= 0 or e_lfanew + 24 + 70 > len(data):
            return None
        if data[e_lfanew:e_lfanew + 4] != b"PE\0\0":
            return None
        opt = e_lfanew + 24
        magic = int.from_bytes(data[opt:opt + 2], "little")
        if magic not in (0x10B, 0x20B):
            return None
        return int.from_bytes(data[opt + 68:opt + 70], "little")
    except Exception:
        return None


def _is_noise_exe(stem, rel_path):
    token = _norm_token(stem)
    if token in _EXE_NOISE_EXACT:
        return True
    for word in _EXE_NOISE_TOKENS:
        if word in _EXE_NOISE_EXACT:
            continue
        if word and word in token:
            return True
    parts = [p.lower() for p in rel_path.replace("\\", "/").split("/")[:-1]]
    return any(p in _EXE_NOISE_DIRS for p in parts)


def _score_exe(stem, folder_token, depth, size, subsystem):
    stem_token = _norm_token(stem)
    score = 0.0

    if stem_token and folder_token:
        score += difflib.SequenceMatcher(None, stem_token, folder_token).ratio() * 50.0
        if stem_token == folder_token:
            score += 30.0
        elif stem_token.startswith(folder_token) or folder_token.startswith(stem_token):
            score += 15.0

    if stem_token in ("game", "start", "client", "play"):
        score += 8.0
    if "launcher" in stem_token:
        score -= 12.0

    if subsystem == 2:
        score += 18.0
    elif subsystem == 3:
        score -= 15.0

    if size >= 8 * 1024 * 1024:
        score += 10.0
    elif size >= 1024 * 1024:
        score += 6.0
    elif size >= 200 * 1024:
        score += 2.0
    elif size < 64 * 1024:
        score -= 20.0

    score -= depth * 7.0
    return score


def _list_game_folders(root):
    """游戏库根目录下的每个一级子文件夹视为一个游戏；没有子文件夹时把根目录本身视为一个游戏。"""
    try:
        names = os.listdir(root)
    except OSError:
        return []

    folders = []
    for name in names:
        if name.startswith(".") or name.lower() in _SKIP_GAME_DIRS:
            continue
        path = os.path.join(root, name)
        try:
            if os.path.isdir(path):
                folders.append(path)
        except OSError:
            continue

    folders.sort(key=lambda p: os.path.basename(p).lower())
    return folders or [root]


def _collect_exe_rows(game_dir, folder_token, prune_dirs, max_depth):
    rows = []
    for path, depth in _iter_files(game_dir, {".exe"}, max_depth=max_depth, prune_dirs=prune_dirs):
        rel = os.path.relpath(path, game_dir)
        stem = os.path.splitext(os.path.basename(path))[0]
        if _is_noise_exe(stem, rel):
            continue
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        subsystem = _pe_subsystem(path)
        rows.append({
            "path": path,
            "rel": rel,
            "stem": stem,
            "size": size,
            "gui": subsystem == 2,
            "score": _score_exe(stem, folder_token, depth, size, subsystem),
        })
    return rows


def _exe_candidates(game_dir):
    folder_name = os.path.basename(os.path.normpath(game_dir))
    folder_token = _norm_token(folder_name)

    # 先做快速扫描（跳过大型资源目录）；EXE 可能在游戏文件夹的子文件夹中。
    rows = _collect_exe_rows(game_dir, folder_token, _EXE_PRUNE_DIRS, 6)
    if not rows:
        # 兜底：不跳过任何目录，递归更深，避免漏掉藏在子文件夹里的启动文件。
        rows = _collect_exe_rows(game_dir, folder_token, None, 10)

    rows.sort(key=lambda r: (-r["score"], r["rel"].lower()))
    return rows


def _rom_candidates(game_dir, exts):
    folder_name = os.path.basename(os.path.normpath(game_dir))
    folder_token = _norm_token(folder_name)
    rows = []

    for path, depth in _iter_files(game_dir, exts, max_depth=4):
        rel = os.path.relpath(path, game_dir)
        stem = os.path.splitext(os.path.basename(path))[0]
        ext = os.path.splitext(path)[1].lower()
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0

        score = _ROM_EXT_PRIORITY.get(ext, 10) * 8.0
        stem_token = _norm_token(stem)
        if stem_token and folder_token:
            score += difflib.SequenceMatcher(None, stem_token, folder_token).ratio() * 25.0
        score -= depth * 4.0
        if size >= 512 * 1024 * 1024:
            score += 2.0
        elif size < 64 * 1024:
            score -= 10.0

        rows.append({
            "path": path,
            "rel": rel,
            "stem": stem,
            "size": size,
            "gui": False,
            "score": score,
        })

    rows.sort(key=lambda r: (-r["score"], r["rel"].lower()))
    return rows


def _read_shortcuts(work_folder):
    """读取工作文件夹内所有 .lnk 的目标和参数，用于判断游戏是否已添加。"""
    result = []
    if not work_folder or not os.path.isdir(work_folder):
        return result

    try:
        import pythoncom
        import win32com.client
    except Exception:
        return result

    try:
        pythoncom.CoInitialize()
    except Exception:
        pass

    try:
        shell = win32com.client.Dispatch("WScript.Shell")
        for name in os.listdir(work_folder):
            if not name.lower().endswith(".lnk"):
                continue
            path = os.path.join(work_folder, name)
            try:
                shortcut = shell.CreateShortCut(path)
                result.append({
                    "name": name,
                    "target": str(shortcut.TargetPath or ""),
                    "args": str(shortcut.Arguments or ""),
                })
            except Exception:
                continue
    except Exception:
        pass
    finally:
        try:
            pythoncom.CoUninitialize()
        except Exception:
            pass

    return result


def _shortcut_matches_folder(shortcut, folder_norm, mode, emulator_norm):
    target = _normalize_path(shortcut.get("target"))
    if not target:
        return False

    if mode == MODE_EXE:
        if target == folder_norm:
            return True
        prefix = folder_norm.rstrip("\\/") + os.sep
        return target.startswith(prefix)

    if emulator_norm and target == emulator_norm:
        args = str(shortcut.get("args") or "").replace("/", "\\").lower()
        if folder_norm.lower() in args:
            return True

    # 兜底：快捷方式名称与游戏文件夹同名
    base = os.path.splitext(str(shortcut.get("name") or ""))[0].lower()
    return bool(base) and base == os.path.basename(folder_norm).lower()


def _new_entry(folder, mode):
    return {
        "folder": folder,
        "name": os.path.basename(os.path.normpath(folder)),
        "mode": mode,
        "added": False,
        "scanned": False,
        "checked": False,
        "candidates": [],
        "selected": "",
        "status": "empty",
    }


def _scan_game(folder, mode, options, shortcuts, ignored_targets, force_scan=False):
    entry = _new_entry(folder, mode)
    folder_norm = _normalize_path(folder)
    emulator_norm = _normalize_path(options.get("emulator", "")) if mode == MODE_ROM else ""

    entry["added"] = any(
        _shortcut_matches_folder(sc, folder_norm, mode, emulator_norm)
        for sc in shortcuts
    )
    if entry["added"] and not force_scan:
        entry["status"] = "added"
        return entry

    if mode == MODE_ROM:
        raw = _rom_candidates(folder, options.get("exts") or set())
    else:
        raw = _exe_candidates(folder)

    kept = []
    had_ignored = False
    for candidate in raw:
        if _is_ignored(candidate["path"], ignored_targets):
            had_ignored = True
            continue
        kept.append(candidate)

    entry["scanned"] = True
    entry["candidates"] = kept
    if kept:
        entry["selected"] = kept[0]["path"]

    if entry["added"]:
        entry["status"] = "added"
        entry["checked"] = False
    elif kept:
        entry["status"] = "new"
        entry["checked"] = True
    elif had_ignored:
        entry["status"] = "ignored"
    else:
        entry["status"] = "empty"
    return entry


def _scan_library(root, mode, options, shortcuts, ignored_targets, progress_cb=None):
    folders = _list_game_folders(root)
    total = len(folders)
    entries = []

    for index, folder in enumerate(folders):
        if progress_cb is not None:
            progress_cb(index + 1, total, os.path.basename(os.path.normpath(folder)))
        try:
            entries.append(_scan_game(folder, mode, options, shortcuts, ignored_targets))
        except Exception:
            entry = _new_entry(folder, mode)
            entry["status"] = "error"
            entries.append(entry)
    return entries


def _co_init():
    try:
        import pythoncom
        pythoncom.CoInitialize()
        return pythoncom
    except Exception:
        return None


def _co_uninit(pythoncom):
    if pythoncom is None:
        return
    try:
        pythoncom.CoUninitialize()
    except Exception:
        pass


_BLUE_BTN = (
    "QPushButton {"
    "  background-color: #2E7D9B;"
    "  color: white;"
    "  border: 2px solid transparent;"
    "  border-radius: 5px;"
    "  padding: 6px 12px;"
    "}"
    "QPushButton:hover { background-color: #245A71; }"
    "QPushButton:pressed { background-color: #1C4455; }"
    "QPushButton:focus {"
    "  background-color: #66ccff;"
    "  color: #003344;"
    "  border: 2px solid #ffffff;"
    "}"
    "QPushButton:disabled { background-color: #888888; color: #cccccc; }"
)

_LIST_STYLE = (
    "QListWidget { border: 2px solid #2E7D9B; border-radius: 5px; padding: 2px; }"
    "QListWidget::item { padding: 0px; }"
    "QListWidget::item:selected { background-color: #2E7D9B; color: white; }"
    "QListWidget::item:focus { background-color: #66ccff; color: #003344; }"
    "QListWidget:focus { border: 2px solid #66ccff; }"
)

_SMALL_BTN = (
    "QPushButton {"
    "  background-color: #555555;"
    "  color: white;"
    "  border: 1px solid transparent;"
    "  border-radius: 3px;"
    "  padding: 2px 6px;"
    "}"
    "QPushButton:hover { background-color: #2E7D9B; }"
    "QPushButton:focus { background-color: #66ccff; color: #003344; border: 1px solid #ffffff; }"
)


class _ElideLabel(QtWidgets.QLabel):
    """宽度不足时自动省略文本的 QLabel。"""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self._full_text = text or ""
        self.setMinimumWidth(0)
        self.setTextInteractionFlags(Qt.NoTextInteraction)

    def setText(self, text):
        self._full_text = text or ""
        self._update_elide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_elide()

    def _update_elide(self):
        width = max(self.width() - 4, 0)
        elided = self.fontMetrics().elidedText(self._full_text, Qt.ElideRight, width)
        super().setText(elided)


class _GameList(QtWidgets.QListWidget):
    """列表项宽度跟随视口，避免横向滚动。"""

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = self.viewport().width()
        for index in range(self.count()):
            item = self.item(index)
            hint = item.sizeHint()
            if hint.width() != width:
                hint.setWidth(width)
                item.setSizeHint(hint)


class _ClickableRow(QtWidgets.QWidget):
    """行容器：点击空白处时发出 clicked 信号（点击子控件不触发）。"""

    clicked = QtCore.pyqtSignal()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class BatchAddPage(QtWidgets.QWidget):
    """批量添加页：按游戏库子文件夹批量扫描 EXE / 模拟器 ROM。"""

    scan_progress = QtCore.pyqtSignal(int, int, str)
    scan_finished = QtCore.pyqtSignal(object)
    scan_failed = QtCore.pyqtSignal(str)
    single_scan_finished = QtCore.pyqtSignal(object)
    add_finished = QtCore.pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._mode = MODE_EXE
        self._entries = []
        self._entry_map = {}
        self._scanning = False
        self._adding = False
        self._scanned_root = ""
        self._setup_ui()
        self._load_folder_history()

        self.scan_progress.connect(self._on_scan_progress)
        self.scan_finished.connect(self._on_scan_finished)
        self.scan_failed.connect(self._on_scan_failed)
        self.single_scan_finished.connect(self._on_single_scan_finished)
        self.add_finished.connect(self._on_add_finished)

        self._update_mode_fields()
        self._update_buttons()

    # ------------------------------------------------------------------ UI
    def _setup_ui(self):
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.page_stack = QtWidgets.QStackedWidget()
        outer.addWidget(self.page_stack)

        main_page = QtWidgets.QWidget()
        root = QtWidgets.QVBoxLayout(main_page)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(8)

        desc = QtWidgets.QLabel(self.tr(
            "选择游戏库文件夹，每个一级子文件夹视为一个游戏。扫描会递归进入游戏文件夹的子文件夹查找 "
            "EXE（或 ROM），并自动选中每个游戏最可能的启动文件。已添加的游戏会置灰且默认不扫描，"
            "点击该行的「扫描」仍可重新扫描。"
        ))
        desc.setStyleSheet("color:#666;")
        desc.setWordWrap(True)
        root.addWidget(desc)

        top_row = QtWidgets.QHBoxLayout()
        top_row.setSpacing(8)
        top_row.addWidget(QtWidgets.QLabel(self.tr("扫描类型：")))
        self.mode_combo = QtWidgets.QComboBox()
        self.mode_combo.addItem(self.tr("EXE 游戏"), MODE_EXE)
        self.mode_combo.addItem(self.tr("模拟器 ROM"), MODE_ROM)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        top_row.addWidget(self.mode_combo)
        top_row.addSpacing(8)
        top_row.addWidget(QtWidgets.QLabel(self.tr("游戏库文件夹：")))
        self.folder_combo = QtWidgets.QComboBox()
        self.folder_combo.setEditable(True)
        self.folder_combo.setInsertPolicy(QtWidgets.QComboBox.NoInsert)
        self.folder_combo.setSizeAdjustPolicy(
            QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon
        )
        self.folder_combo.setMinimumContentsLength(28)
        self.folder_combo.setToolTip(self.tr("可直接输入路径，或从下拉列表中选择最近使用的游戏库文件夹"))
        self.folder_combo.lineEdit().setPlaceholderText(self.tr("包含多个游戏子文件夹的根目录"))
        self.folder_combo.editTextChanged.connect(self._on_folder_text_changed)
        top_row.addWidget(self.folder_combo, 1)
        self.folder_browse_btn = QtWidgets.QPushButton(self.tr("浏览"))
        self.folder_browse_btn.clicked.connect(self._browse_folder)
        top_row.addWidget(self.folder_browse_btn)
        self.scan_btn = QtWidgets.QPushButton(self.tr("扫描"))
        self.scan_btn.setStyleSheet(_BLUE_BTN)
        self.scan_btn.clicked.connect(self._on_scan_clicked)
        top_row.addWidget(self.scan_btn)
        root.addLayout(top_row)

        self.rom_box = QtWidgets.QWidget()
        rom_form = QtWidgets.QFormLayout(self.rom_box)
        rom_form.setContentsMargins(0, 0, 0, 0)
        rom_form.setHorizontalSpacing(8)
        rom_form.setVerticalSpacing(6)
        rom_form.setLabelAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)

        emulator_row = QtWidgets.QHBoxLayout()
        emulator_row.setContentsMargins(0, 0, 0, 0)
        emulator_row.setSpacing(6)
        self.emulator_input = QtWidgets.QLineEdit()
        self.emulator_input.setPlaceholderText(self.tr("模拟器可执行文件路径"))
        emulator_row.addWidget(self.emulator_input, 1)
        self.emulator_browse_btn = QtWidgets.QPushButton(self.tr("浏览"))
        self.emulator_browse_btn.clicked.connect(self._browse_emulator)
        emulator_row.addWidget(self.emulator_browse_btn)
        rom_form.addRow(self.tr("模拟器："), emulator_row)

        template_row = QtWidgets.QHBoxLayout()
        template_row.setContentsMargins(0, 0, 0, 0)
        template_row.setSpacing(6)
        self.template_btn = QtWidgets.QPushButton(self.tr("选择模板"))
        self.template_btn.setStyleSheet(_BLUE_BTN)
        self.template_btn.clicked.connect(self._show_template_page)
        template_row.addWidget(self.template_btn)
        self.template_info_label = QtWidgets.QLabel(self.tr("未选择模板，可直接手动填写参数"))
        self.template_info_label.setStyleSheet("color:#888;")
        template_row.addWidget(self.template_info_label, 1)
        rom_form.addRow(self.tr("模板："), template_row)

        self.args_input = QtWidgets.QLineEdit("{rom}")
        self.args_input.setPlaceholderText(self.tr("使用 {rom} 占位符"))
        self.args_input.textEdited.connect(self._on_rom_args_edited)
        rom_form.addRow(self.tr("参数："), self.args_input)

        self.rom_ext_input = QtWidgets.QLineEdit(".zip,.7z,.iso,.cue,.chd")
        self.rom_ext_input.setPlaceholderText(self.tr("ROM 扩展名，逗号分隔"))
        self.rom_ext_input.textEdited.connect(self._on_rom_args_edited)
        rom_form.addRow(self.tr("ROM 扩展名："), self.rom_ext_input)
        root.addWidget(self.rom_box)

        self.status_label = QtWidgets.QLabel(self.tr("请选择游戏库文件夹后点击「扫描」。"))
        self.status_label.setStyleSheet("color:#2E7D9B;")
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        self.list_widget = _GameList()
        self.list_widget.setMinimumHeight(120)
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list_widget.setStyleSheet(_LIST_STYLE)
        self.list_widget.itemClicked.connect(self._on_item_activated)
        self.list_widget.itemActivated.connect(self._on_item_activated)
        root.addWidget(self.list_widget, 1)

        button_row = QtWidgets.QHBoxLayout()
        button_row.setSpacing(8)
        self.select_all_btn = QtWidgets.QPushButton(self.tr("全选待添加"))
        self.select_all_btn.clicked.connect(self._select_all)
        button_row.addWidget(self.select_all_btn)
        self.select_none_btn = QtWidgets.QPushButton(self.tr("全不选"))
        self.select_none_btn.clicked.connect(self._select_none)
        button_row.addWidget(self.select_none_btn)
        button_row.addStretch()
        self.add_btn = QtWidgets.QPushButton(self.tr("批量添加 (0)"))
        self.add_btn.setStyleSheet(_BLUE_BTN)
        self.add_btn.clicked.connect(self._on_add_clicked)
        button_row.addWidget(self.add_btn)
        root.addLayout(button_row)

        # 主页面 + ROM 模板选择页
        self.page_stack.addWidget(main_page)
        self.template_page = self._build_template_page()
        self.page_stack.addWidget(self.template_page)
        self.page_stack.setCurrentIndex(0)

        # 供手柄导航使用：所有可交互控件均接收焦点
        for widget in self.findChildren(QtWidgets.QWidget):
            if isinstance(widget, (QtWidgets.QPushButton, QtWidgets.QLineEdit,
                                   QtWidgets.QComboBox, QtWidgets.QCheckBox,
                                   QtWidgets.QListWidget)):
                widget.setFocusPolicy(Qt.StrongFocus)

    # ------------------------------------------------------------- 模式 / 表单
    def _on_mode_changed(self):
        self._mode = self.mode_combo.currentData() or MODE_EXE
        self._clear_entries(self.tr("已切换扫描类型，请重新扫描。"))
        self.page_stack.setCurrentIndex(0)
        self._update_mode_fields()

    def _update_mode_fields(self):
        is_rom = self._mode == MODE_ROM
        self.rom_box.setVisible(is_rom)
        self._update_buttons()

    def _browse_folder(self):
        def _on_picked(directory):
            if directory:
                path = os.path.normpath(directory)
                self.folder_combo.setEditText(path)
                self._remember_folder(path)
                self.status_label.setText(self.tr("已选择文件夹，点击「扫描」开始。"))

        initial = self.folder_combo.currentText().strip()
        if initial:
            if os.path.isdir(initial):
                pass
            elif os.path.isdir(os.path.dirname(initial)):
                initial = os.path.dirname(initial)
            else:
                initial = None

        _pick_file(self, mode='directory',
                   initial_path=initial,
                   title=self.tr("选择游戏库文件夹"),
                   on_result=_on_picked)

    def _load_folder_history(self):
        """载入上次使用的游戏库文件夹，下次启动可直接点击「扫描」。"""
        folders = _load_recent_folders()
        if not folders:
            return
        self.folder_combo.blockSignals(True)
        try:
            self.folder_combo.clear()
            self.folder_combo.addItems(folders)
            self.folder_combo.setEditText(folders[0])
        finally:
            self.folder_combo.blockSignals(False)
        self.status_label.setText(
            self.tr("已载入上次使用的游戏库文件夹，可直接点击「扫描」。")
        )

    def _remember_folder(self, folder):
        """把当前游戏库文件夹记入最近使用列表并持久化。"""
        path = os.path.normpath(str(folder or "").strip())
        if not path:
            return
        key = os.path.normcase(path)
        folders = [p for p in _load_recent_folders() if os.path.normcase(p) != key]
        folders.insert(0, path)
        folders = folders[:_MAX_RECENT_FOLDERS]
        _save_recent_folders(folders)
        self._refresh_folder_history(folders, path)

    def _refresh_folder_history(self, folders, current):
        self.folder_combo.blockSignals(True)
        try:
            self.folder_combo.clear()
            self.folder_combo.addItems(folders)
            self.folder_combo.setEditText(current)
        finally:
            self.folder_combo.blockSignals(False)

    def _on_folder_text_changed(self, text):
        """游戏库文件夹变化后，旧的扫描结果不再可用。"""
        if not self._entries:
            return
        current = (text or "").strip()
        current_norm = os.path.normcase(os.path.normpath(current)) if current else ""
        if current_norm != self._scanned_root:
            self._clear_entries(self.tr("游戏库文件夹已更改，请重新扫描。"))

    def _browse_emulator(self):
        def _on_picked(file_path):
            if file_path:
                self.emulator_input.setText(os.path.normpath(file_path))

        _pick_file(self, mode='file',
                   file_types=['.exe'],
                   title=self.tr("选择模拟器可执行文件"),
                   on_result=_on_picked)

    def _build_template_page(self):
        """ROM 模拟器参数模板选择页。"""
        page = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(page)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)

        header = QtWidgets.QHBoxLayout()
        title = QtWidgets.QLabel(self.tr("模拟器参数模板"))
        title_font = title.font()
        title_font.setBold(True)
        title.setFont(title_font)
        header.addWidget(title)
        header.addStretch()
        self.template_back_btn = QtWidgets.QPushButton(self.tr("返回"))
        self.template_back_btn.clicked.connect(self._hide_template_page)
        header.addWidget(self.template_back_btn)
        layout.addLayout(header)

        desc = QtWidgets.QLabel(self.tr(
            "选择模板会自动填入参数和 ROM 扩展名；模拟器可执行文件仍需在 ROM 设置中单独选择。"
        ))
        desc.setStyleSheet("color:#888;")
        desc.setWordWrap(True)
        layout.addWidget(desc)

        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        content = QtWidgets.QWidget()
        content_layout = QtWidgets.QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(6)

        self._template_use_buttons = []
        for name, args, exts in EMULATOR_TEMPLATES:
            card = QtWidgets.QFrame()
            card.setObjectName("RomTemplateCard")
            card.setStyleSheet(
                "QFrame#RomTemplateCard {"
                "  border: 1px solid #2E7D9B;"
                "  border-radius: 6px;"
                "}"
            )
            card_layout = QtWidgets.QHBoxLayout(card)
            card_layout.setContentsMargins(10, 6, 10, 6)
            card_layout.setSpacing(8)

            text_box = QtWidgets.QVBoxLayout()
            text_box.setSpacing(2)

            name_label = QtWidgets.QLabel(name)
            name_font = name_label.font()
            name_font.setBold(True)
            name_label.setFont(name_font)
            text_box.addWidget(name_label)

            args_label = QtWidgets.QLabel(self.tr("参数：%1").replace('%1', args))
            args_label.setStyleSheet("color:#888;")
            args_label.setWordWrap(True)
            text_box.addWidget(args_label)

            exts_label = QtWidgets.QLabel(self.tr("扩展名：%1").replace('%1', exts))
            exts_label.setStyleSheet("color:#888;")
            exts_label.setWordWrap(True)
            text_box.addWidget(exts_label)

            card_layout.addLayout(text_box, 1)

            use_btn = QtWidgets.QPushButton(self.tr("使用"))
            use_btn.setStyleSheet(_BLUE_BTN)
            use_btn.setFixedWidth(70)
            use_btn.clicked.connect(
                lambda _checked=False, tpl=(name, args, exts): self._apply_rom_template(tpl)
            )
            card_layout.addWidget(use_btn)
            self._template_use_buttons.append(use_btn)

            content_layout.addWidget(card)

        content_layout.addStretch()
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        return page

    def _on_rom_args_edited(self, _text):
        self.template_info_label.setText(self.tr("自定义参数"))

    def _show_template_page(self):
        if self._mode != MODE_ROM:
            return
        self.page_stack.setCurrentIndex(1)
        if self._template_use_buttons:
            self._template_use_buttons[0].setFocus()

    def _hide_template_page(self):
        self.page_stack.setCurrentIndex(0)
        self.template_btn.setFocus()

    def _apply_rom_template(self, template):
        name, args, exts = template
        self.args_input.setText(args)
        self.rom_ext_input.setText(exts)
        self.template_info_label.setText(self.tr("当前模板：%1").replace('%1', name))
        self.page_stack.setCurrentIndex(0)
        self.status_label.setText(self.tr("已应用模板：%1").replace('%1', name))
        self.template_btn.setFocus()

    def _validate_inputs(self):
        root = self.folder_combo.currentText().strip()
        if not root:
            self.status_label.setText(self.tr("请先选择游戏库文件夹。"))
            return None
        root = os.path.normpath(root)
        if not os.path.isdir(root):
            self.status_label.setText(self.tr("所选游戏库文件夹不存在。"))
            return None

        options = {"mode": self._mode}
        if self._mode == MODE_ROM:
            emulator = self.emulator_input.text().strip()
            if not emulator:
                self.status_label.setText(self.tr("ROM 模式需要先选择模拟器可执行文件。"))
                return None
            emulator = os.path.normpath(emulator)
            if not os.path.isfile(emulator):
                self.status_label.setText(self.tr("模拟器路径无效。"))
                return None
            options["emulator"] = emulator
            options["args"] = self.args_input.text().strip() or "{rom}"
            options["exts"] = _parse_rom_extensions(self.rom_ext_input.text().strip())
        return root, options

    # ------------------------------------------------------------- 按钮状态
    def _checked_count(self):
        return sum(1 for e in self._entries if e.get("checked") and e.get("selected"))

    def _update_buttons(self):
        busy = self._scanning or self._adding
        checked = self._checked_count()

        self.scan_btn.setEnabled(not busy)
        self.scan_btn.setText(self.tr("扫描中...") if self._scanning else self.tr("扫描"))
        self.mode_combo.setEnabled(not busy)
        self.folder_combo.setEnabled(not busy)
        self.folder_browse_btn.setEnabled(not busy)
        self.rom_box.setEnabled(not busy)
        self.list_widget.setEnabled(not busy)
        self.select_all_btn.setEnabled(not busy and bool(self._entries))
        self.select_none_btn.setEnabled(not busy and bool(self._entries))

        if self._adding:
            self.add_btn.setText(self.tr("添加中..."))
        else:
            self.add_btn.setText(self.tr("批量添加 (%1)").replace("%1", str(checked)))
        self.add_btn.setEnabled(not busy and checked > 0)

    def _clear_entries(self, message=""):
        self._entries = []
        self._entry_map = {}
        self.list_widget.clear()
        if message:
            self.status_label.setText(message)
        self._update_buttons()

    # ------------------------------------------------------------- 扫描流程
    def _on_scan_clicked(self):
        if self._scanning or self._adding:
            return
        parsed = self._validate_inputs()
        if parsed is None:
            return
        root, options = parsed
        self._remember_folder(root)

        self._scanning = True
        self._scanned_root = os.path.normcase(os.path.normpath(root))
        self._entries = []
        self._entry_map = {}
        self.list_widget.clear()
        self.status_label.setText(self.tr("正在扫描游戏库..."))
        self._update_buttons()

        def worker():
            pythoncom = _co_init()
            try:
                work_folder = _get_work_folder()
                ignored = _load_ignored_targets()
                shortcuts = _read_shortcuts(work_folder)
                entries = _scan_library(
                    root, options["mode"], options, shortcuts, ignored,
                    progress_cb=lambda i, n, name: self.scan_progress.emit(i, n, name),
                )
            except Exception as e:
                self.scan_failed.emit(str(e))
                return
            finally:
                _co_uninit(pythoncom)
            self.scan_finished.emit(entries)

        threading.Thread(target=worker, daemon=True).start()

    def _on_scan_single(self, folder):
        if self._scanning or self._adding:
            return
        entry = self._entry_map.get(folder)
        if entry is None:
            return
        parsed = self._validate_inputs()
        if parsed is None:
            return
        _root, options = parsed

        self._scanning = True
        self.status_label.setText(self.tr("正在扫描：%1").replace("%1", entry.get("name", "")))
        self._update_buttons()

        def worker():
            pythoncom = _co_init()
            try:
                work_folder = _get_work_folder()
                ignored = _load_ignored_targets()
                shortcuts = _read_shortcuts(work_folder)
                scanned = _scan_game(folder, options["mode"], options,
                                     shortcuts, ignored, force_scan=True)
                # 保持原有的“已添加”标记，即使本次检测未命中
                if entry.get("added") and not scanned.get("added"):
                    scanned["added"] = True
                    scanned["status"] = "added"
                    scanned["checked"] = False
            except Exception as e:
                self.scan_failed.emit(str(e))
                return
            finally:
                _co_uninit(pythoncom)
            self.single_scan_finished.emit(scanned)

        threading.Thread(target=worker, daemon=True).start()

    def _on_scan_progress(self, index, total, name):
        text = self.tr("正在扫描 (%1/%2)：%3")
        self.status_label.setText(
            text.replace("%1", str(index)).replace("%2", str(total)).replace("%3", name)
        )

    def _on_scan_failed(self, error):
        self._scanning = False
        self._adding = False
        self.status_label.setText(self.tr("扫描失败：%1").replace("%1", error))
        self._update_buttons()

    def _on_scan_finished(self, entries):
        self._scanning = False
        self._entries = list(entries or [])
        self._rebuild_list()

        total = len(self._entries)
        added = sum(1 for e in self._entries if e.get("status") == "added")
        pending = sum(1 for e in self._entries if e.get("status") == "new")
        other = total - added - pending

        if total == 0:
            self.status_label.setText(self.tr("未找到可扫描的游戏文件夹。"))
        else:
            text = self.tr("扫描完成：共 %1 个游戏，已添加 %2 个，待添加 %3 个，其他 %4 个。")
            self.status_label.setText(
                text.replace("%1", str(total)).replace("%2", str(added))
                    .replace("%3", str(pending)).replace("%4", str(other))
            )
        self._update_buttons()

    def _on_single_scan_finished(self, entry):
        self._scanning = False
        folder = entry.get("folder")
        for index, old in enumerate(self._entries):
            if old.get("folder") == folder:
                self._entries[index] = entry
                break
        self._rebuild_list()
        self.status_label.setText(
            self.tr("已重新扫描：%1").replace("%1", entry.get("name", ""))
        )
        self._update_buttons()

    # ------------------------------------------------------------- 列表构建
    def _rebuild_list(self):
        scroll_value = self.list_widget.verticalScrollBar().value()
        self.list_widget.clear()
        self._entry_map = {e["folder"]: e for e in self._entries}

        width = self.list_widget.viewport().width()
        for entry in self._entries:
            item = QtWidgets.QListWidgetItem()
            item.setData(Qt.UserRole, entry["folder"])
            item.setSizeHint(QtCore.QSize(width if width > 0 else 600, 42))
            self.list_widget.addItem(item)
            self.list_widget.setItemWidget(item, self._make_row_widget(entry))

        self.list_widget.verticalScrollBar().setValue(scroll_value)
        self._update_buttons()

    def _status_text(self, entry):
        status = entry.get("status")
        if status == "added":
            return self.tr("已添加")
        if status == "new":
            return self.tr("待添加")
        if status == "ignored":
            return self.tr("已忽略")
        if status == "error":
            return self.tr("扫描失败")
        return self.tr("未找到 ROM") if entry.get("mode") == MODE_ROM else self.tr("未找到 EXE")

    def _placeholder_text(self, entry):
        if entry.get("added") and not entry.get("scanned"):
            return self.tr("点击扫描")
        return self._status_text(entry)

    def _make_row_widget(self, entry):
        folder = entry["folder"]
        grey = _entry_is_grey(entry)

        widget = _ClickableRow()
        widget.clicked.connect(lambda f=folder: self._on_row_clicked(f))
        row = QtWidgets.QHBoxLayout(widget)
        row.setContentsMargins(6, 3, 6, 3)
        row.setSpacing(8)

        candidates = entry.get("candidates") or []
        can_check = entry.get("scanned") and bool(candidates) and entry.get("status") != "ignored"

        checkbox = QtWidgets.QCheckBox()
        checkbox.setFocusPolicy(Qt.StrongFocus)
        checkbox.setEnabled(bool(can_check))
        checkbox.setChecked(bool(entry.get("checked")) and bool(can_check))
        checkbox.toggled.connect(
            lambda checked, f=folder: self._on_entry_checked(f, checked)
        )
        row.addWidget(checkbox)

        name_label = _ElideLabel(entry.get("name") or os.path.basename(folder))
        name_label.setToolTip(folder)
        font = name_label.font()
        font.setBold(True)
        name_label.setFont(font)
        if grey:
            name_label.setStyleSheet("color:#888;")
        row.addWidget(name_label, 2)

        if candidates:
            combo = QtWidgets.QComboBox()
            combo.setFocusPolicy(Qt.StrongFocus)
            combo.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
            combo.setMinimumWidth(220)
            for candidate in candidates:
                combo.addItem(candidate.get("rel") or os.path.basename(candidate["path"]),
                              candidate["path"])
                combo.setItemData(combo.count() - 1, candidate["path"], Qt.ToolTipRole)
            selected = entry.get("selected")
            for index, candidate in enumerate(candidates):
                if candidate["path"] == selected:
                    combo.setCurrentIndex(index)
                    break
            combo.currentIndexChanged.connect(
                lambda _index, f=folder, cb=combo: self._on_candidate_changed(f, cb)
            )
            row.addWidget(combo, 3)
        else:
            placeholder = QtWidgets.QLabel(self._placeholder_text(entry))
            placeholder.setStyleSheet("color:#888;")
            row.addWidget(placeholder, 3)

        status_label = QtWidgets.QLabel(self._status_text(entry))
        status_label.setMinimumWidth(72)
        if grey:
            status_label.setStyleSheet("color:#888;")
        else:
            status_label.setStyleSheet("color:#2E7D9B;")
        row.addWidget(status_label)

        scan_btn = QtWidgets.QPushButton(
            self.tr("重扫") if entry.get("scanned") else self.tr("扫描")
        )
        scan_btn.setFixedSize(52, 24)
        scan_btn.setFocusPolicy(Qt.StrongFocus)
        scan_btn.setStyleSheet(_SMALL_BTN)
        scan_btn.clicked.connect(lambda _checked=False, f=folder: self._on_scan_single(f))
        row.addWidget(scan_btn)

        return widget

    # ------------------------------------------------------------- 列表交互
    def _on_entry_checked(self, folder, checked):
        entry = self._entry_map.get(folder)
        if entry is not None:
            entry["checked"] = bool(checked)
        self._update_buttons()

    def _on_candidate_changed(self, folder, combo):
        entry = self._entry_map.get(folder)
        if entry is None:
            return
        entry["selected"] = combo.currentData() or ""
        self._update_buttons()

    def _on_item_activated(self, item):
        folder = item.data(Qt.UserRole)
        entry = self._entry_map.get(folder)
        if entry is None:
            return
        if entry.get("added") and not entry.get("scanned"):
            self._on_scan_single(folder)

    def _on_row_clicked(self, folder):
        """已添加且尚未扫描的行：点击后仍执行一次扫描。"""
        entry = self._entry_map.get(folder)
        if entry is None:
            return
        if entry.get("added") and not entry.get("scanned"):
            self._on_scan_single(folder)

    def _select_all(self):
        for entry in self._entries:
            if entry.get("status") == "new" and entry.get("candidates"):
                entry["checked"] = True
        self._rebuild_list()

    def _select_none(self):
        for entry in self._entries:
            entry["checked"] = False
        self._rebuild_list()

    # ------------------------------------------------------------- 批量添加
    def _on_add_clicked(self):
        if self._scanning or self._adding:
            return
        parsed = self._validate_inputs()
        if parsed is None:
            return
        _root, options = parsed

        selected = [e for e in self._entries if e.get("checked") and e.get("selected")]
        if not selected:
            self.status_label.setText(self.tr("请先勾选要添加的游戏。"))
            return

        self._adding = True
        self.status_label.setText(
            self.tr("正在添加 %1 个游戏...").replace("%1", str(len(selected)))
        )
        self._update_buttons()

        def worker():
            pythoncom = _co_init()
            created = []
            skipped = []
            errors = []
            try:
                work_folder = _get_work_folder()
                ignored = _load_ignored_targets()
                for entry in selected:
                    source_path = entry["selected"]
                    if _is_ignored(source_path, ignored):
                        skipped.append(entry.get("name", ""))
                        continue

                    base_name = _safe_name(
                        entry.get("name") or os.path.splitext(os.path.basename(source_path))[0]
                    )
                    try:
                        out_path = _build_unique_shortcut_path(work_folder, base_name)
                        if options["mode"] == MODE_ROM:
                            emulator = options["emulator"]
                            template = options.get("args") or "{rom}"
                            quoted = '"%s"' % source_path
                            arguments = template.replace("{rom}", quoted)
                            if "{rom}" not in template:
                                arguments = (template + " " + quoted).strip()
                            _create_lnk(
                                out_path,
                                target_path=emulator,
                                arguments=arguments,
                                working_dir=os.path.dirname(emulator),
                                icon_location=emulator,
                            )
                        else:
                            _create_lnk(
                                out_path,
                                target_path=source_path,
                                working_dir=os.path.dirname(source_path),
                                icon_location=source_path,
                            )
                        created.append(entry["folder"])
                    except Exception as e:
                        errors.append((entry.get("name", ""), str(e)))
                        print(f"[BatchAdd] failed: {entry.get('name', '')} ({e})")
            except Exception as e:
                errors.append(("worker", str(e)))
            finally:
                _co_uninit(pythoncom)

            self.add_finished.emit({
                "created": created,
                "skipped": skipped,
                "errors": errors,
                "mode": options["mode"],
            })

        threading.Thread(target=worker, daemon=True).start()

    def _on_add_finished(self, result):
        self._adding = False
        created = set(result.get("created") or [])
        skipped = result.get("skipped") or []
        errors = result.get("errors") or []

        for entry in self._entries:
            if entry["folder"] in created:
                entry["added"] = True
                entry["checked"] = False
                entry["status"] = "added"
        if created:
            self._rebuild_list()

        lines = [
            self.tr("已添加 %1 个游戏到工作文件夹。").replace("%1", str(len(created)))
        ]
        if skipped:
            lines.append(self.tr("已跳过 %1 个（在忽略列表中）。").replace("%1", str(len(skipped))))
        if errors:
            lines.append(self.tr("有 %1 个添加失败，请查看日志。").replace("%1", str(len(errors))))
        lines.append(self.tr("可到「添加游戏」页点击 run 加入 Sunshine。"))
        message = "\n".join(lines)

        self.status_label.setText(message.replace("\n", "  "))
        self._update_buttons()
        self._notify(message)

    def _notify(self, message):
        app = QtWidgets.QApplication.instance()
        if app is None:
            return
        for widget in app.topLevelWidgets():
            if hasattr(widget, "log_tab"):
                try:
                    widget.log_tab.show_success_notification(message)
                except Exception:
                    pass
                break
