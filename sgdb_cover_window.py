import os
import sys
import time
import threading
import webbrowser
from io import BytesIO
from urllib.parse import quote

import requests
from PIL import Image
from PyQt5 import QtCore, QtGui, QtWidgets

from touch_scroll import enable_touch_scroll


SGDB_API_BASE_URL = "https://www.steamgriddb.com/api/v2"
DEFAULT_SGDB_API_KEY = "1b378d4482f7088146d2f7e320139b74"


def _get_sgdb_api_key():
    env_key = os.environ.get("QSAA_SGDB_API_KEY") or os.environ.get("STEAMGRIDDB_API_KEY")
    if env_key and env_key.strip():
        return env_key.strip()
    return DEFAULT_SGDB_API_KEY


def _get_sgdb_network_options():
    use_system_proxy = False
    proxy_url = ""

    env_use_system = os.environ.get("QSAA_SGDB_USE_SYSTEM_PROXY", "").strip().lower()
    if env_use_system in ("1", "true", "yes", "on"):
        use_system_proxy = True

    env_proxy = os.environ.get("QSAA_SGDB_PROXY", "").strip()
    if env_proxy:
        proxy_url = env_proxy

    return {
        "use_system_proxy": use_system_proxy,
        "proxy_url": proxy_url,
    }


class SteamGridDBApiClient:
    def __init__(self, api_key, timeout=(8, 20), use_system_proxy=False, proxy_url=""):
        self.base_url = SGDB_API_BASE_URL
        self.timeout = timeout
        self.session = requests.Session()
        self.session.trust_env = bool(use_system_proxy)
        if proxy_url:
            self.session.proxies.update({
                "http": proxy_url,
                "https": proxy_url,
            })
        self.session.headers.update({
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": "Steam-ROM-Manager/2.5 (QSAA)",
        })

    def _request(self, url, timeout=None):
        last_error = None
        request_timeout = timeout or self.timeout

        for attempt in range(3):
            try:
                resp = self.session.get(url, timeout=request_timeout)
                resp.raise_for_status()
                return resp
            except requests.exceptions.ProxyError as e:
                last_error = e
                if attempt == 0 and self.session.proxies:
                    self.session.proxies.clear()
                    continue
                if attempt <= 1 and self.session.trust_env:
                    self.session.trust_env = False
                    continue
                raise
            except (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout) as e:
                last_error = e
                if attempt < 2:
                    time.sleep(0.4 * (attempt + 1))
                    continue
                raise

        if last_error:
            raise last_error
        raise RuntimeError("SGDB request failed unexpectedly")

    def search_game(self, name):
        query = (name or "").strip()
        if not query:
            return []
        url = f"{self.base_url}/search/autocomplete/{quote(query)}"
        payload = self._request(url, timeout=(8, 25)).json()
        data = payload.get("data") if isinstance(payload, dict) else []
        return data if isinstance(data, list) else []

    def get_grids(self, game_id):
        gid = int(game_id)
        url = f"{self.base_url}/grids/game/{gid}?types=static&dimensions=600x900"
        payload = self._request(url, timeout=(8, 25)).json()
        data = payload.get("data") if isinstance(payload, dict) else []
        return data if isinstance(data, list) else []


def _download_cdn_bytes(url, sgdb_client, timeout=(8, 30)):
    if not url:
        return None

    image_session = requests.Session()
    image_session.trust_env = sgdb_client.session.trust_env
    if sgdb_client.session.proxies:
        image_session.proxies.update(sgdb_client.session.proxies)
    image_session.headers.update({
        "User-Agent": sgdb_client.session.headers.get("User-Agent", "QSAA"),
        "Accept": "image/*,*/*;q=0.8",
        "Referer": "https://www.steamgriddb.com/",
    })

    last_error = None
    for attempt in range(3):
        try:
            resp = image_session.get(url, timeout=timeout)
            resp.raise_for_status()
            return resp.content
        except requests.exceptions.ProxyError as e:
            last_error = e
            if attempt == 0 and image_session.proxies:
                image_session.proxies.clear()
                continue
            if attempt <= 1 and image_session.trust_env:
                image_session.trust_env = False
                continue
            raise
        except (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout) as e:
            last_error = e
            if attempt < 2:
                time.sleep(0.4 * (attempt + 1))
                continue
            raise

    if last_error:
        raise last_error
    return None


def _prepare_cover_bytes(raw_bytes):
    if not raw_bytes:
        return None
    with Image.open(BytesIO(raw_bytes)) as image:
        image = image.convert("RGB")
        if image.size != (600, 900):
            image = image.resize((600, 900), Image.LANCZOS)
        output = BytesIO()
        image.save(output, format="PNG")
        return output.getvalue()


def _apply_standalone_theme(app, gamepad_active=False):
    """独立运行（CLI 模式）时套用主程序主题与字体，保持界面风格一致。"""
    try:
        import basic_def
        basic_def.load_config()
        theme = basic_def.theme or "深色"
        styles = basic_def.build_theme_stylesheets(theme, gamepad_active)
    except Exception:
        return
    app.setFont(QtGui.QFont("Microsoft YaHei", 10))
    app.setStyleSheet(styles["app"])


def _install_standalone_translator(app):
    """独立运行时加载主程序语言翻译，返回翻译器（需由调用方持有引用）。"""
    try:
        import basic_def
        lang = (basic_def.language or "zh_CN").strip()
        qm_path = os.path.join(basic_def.SCRIPT_DIR, "_internal", "i18n", f"app_{lang}.qm")
        if not os.path.exists(qm_path):
            return None
        translator = QtCore.QTranslator()
        if translator.load(qm_path):
            app.installTranslator(translator)
            return translator
    except Exception:
        pass
    return None


def _resolve_exe_path(exe_path):
    path = (exe_path or "").strip().strip('"')
    if not path:
        return None
    if not os.path.exists(path):
        return path

    lower = path.lower()
    if lower.endswith(".lnk"):
        try:
            import win32com.client
            shell = win32com.client.Dispatch("WScript.Shell")
            shortcut = shell.CreateShortCut(path)
            target = (shortcut.TargetPath or "").strip()
            return target or path
        except Exception:
            return path
    if lower.endswith(".url"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("IconFile="):
                        return line.split("=", 1)[1].strip()
        except Exception:
            return path
    return path


class SgdbCoverWorkerBridge(QtCore.QObject):
    """工作线程专用信号桥。

    worker 只持有这个独立 QObject 发信号，绝不再引用对话框，
    这样即使对话框的 C++ 对象已被 Qt 销毁，worker 也不会崩溃。
    """

    search_done = QtCore.pyqtSignal(int, object, str)
    search_error = QtCore.pyqtSignal(int, str)
    grids_done = QtCore.pyqtSignal(int, object, str)
    grids_error = QtCore.pyqtSignal(int, str)
    thumb_done = QtCore.pyqtSignal(int, int, object)
    thumb_error = QtCore.pyqtSignal(int, int, str)
    cover_saved = QtCore.pyqtSignal(object, object)
    cover_error = QtCore.pyqtSignal(str)


class SgdbCoverPickerDialog(QtWidgets.QDialog):
    # 内嵌模式信号：封面选择完成 / 取消
    cover_selected = QtCore.pyqtSignal(object, object, object)  # (result_bytes, used_icon, sgdb_name)
    cover_cancelled = QtCore.pyqtSignal()

    def __init__(self, app_name, output_path, exe_path=None, remaining_games=None, parent=None):
        super().__init__(parent)
        self.app_name = app_name
        self.output_path = output_path
        self.exe_path = exe_path
        self.remaining_games = remaining_games

        self.result_bytes = None
        self.result_sgdb_name = None
        self.used_icon = False
        self.selected_game_name = None
        self._search_token = 0
        self._grid_token = 0
        self._thumb_total = 0
        self._thumb_loaded = 0
        self._grid_buttons = []
        self._grid_data = []
        self._all_search_games = []
        self._clipboard_hint_window = None
        # worker 专用信号桥。不能设 parent，否则会随对话框的 C++ 对象一起被 Qt 销毁
        self._bridge = SgdbCoverWorkerBridge()

        net = _get_sgdb_network_options()
        self.sgdb = SteamGridDBApiClient(
            _get_sgdb_api_key(),
            use_system_proxy=net["use_system_proxy"],
            proxy_url=net["proxy_url"],
        )
        self.net_mode = net["proxy_url"] or ("system-proxy" if net["use_system_proxy"] else "direct")

        self.parent_dir_name = None
        resolved = _resolve_exe_path(exe_path)
        if resolved:
            try:
                self.parent_dir_name = os.path.basename(os.path.dirname(resolved)) or None
            except Exception:
                self.parent_dir_name = None

        self._setup_ui()
        self._bind_signals()
        self._start_search(self.app_name)

    def _setup_ui(self):
        self.setWindowTitle(self.tr("SGDB封面选择 - %1").replace('%1', self.app_name))
        self.resize(1080, 800)

        main = QtWidgets.QVBoxLayout(self)

        top = QtWidgets.QHBoxLayout()
        top.addWidget(QtWidgets.QLabel(self.tr("SGDB搜索:")))
        self.search_edit = QtWidgets.QLineEdit(self.app_name)
        self.search_edit.returnPressed.connect(lambda: self._start_search(self.search_edit.text().strip()))
        top.addWidget(self.search_edit, 1)

        self.search_btn = QtWidgets.QPushButton(self.tr("搜索"))
        self.search_btn.clicked.connect(lambda: self._start_search(self.search_edit.text().strip()))
        top.addWidget(self.search_btn)
        main.addLayout(top)

        split = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        main.addWidget(split, 1)

        left = QtWidgets.QWidget()
        left_l = QtWidgets.QVBoxLayout(left)
        left_l.addWidget(QtWidgets.QLabel(self.tr("搜索结果:")))
        self.game_list = QtWidgets.QListWidget()
        self.game_list.itemDoubleClicked.connect(lambda _: self._load_selected_game_grids())
        self.game_list.itemClicked.connect(lambda _: self._load_selected_game_grids())
        self.game_list.itemActivated.connect(lambda _: self._load_selected_game_grids())
        left_l.addWidget(self.game_list, 1)

        self.apply_name_chk = QtWidgets.QCheckBox(self.tr("将SGDB游戏名称应用至本地"))
        self.apply_name_chk.setChecked(True)
        left_l.addWidget(self.apply_name_chk)
        split.addWidget(left)

        right = QtWidgets.QWidget()
        right_l = QtWidgets.QVBoxLayout(right)
        right_l.addWidget(QtWidgets.QLabel(self.tr("封面候选:")))
        self.scroll = QtWidgets.QScrollArea()
        self.scroll.setWidgetResizable(True)
        # 启用触摸滚动支持
        enable_touch_scroll(self.scroll)
        self.thumb_wrap = QtWidgets.QWidget()
        self.thumb_grid = QtWidgets.QGridLayout(self.thumb_wrap)
        self.thumb_grid.setContentsMargins(8, 8, 8, 8)
        self.thumb_grid.setSpacing(10)
        self.scroll.setWidget(self.thumb_wrap)
        right_l.addWidget(self.scroll, 1)
        split.addWidget(right)
        split.setSizes([340, 640])

        if isinstance(self.remaining_games, int) and self.remaining_games > 1:
            main.addWidget(QtWidgets.QLabel(self.tr("剩余待选封面: %1 个").replace('%1', str(self.remaining_games))))

        self.status_label = QtWidgets.QLabel(f"网络模式: {self.net_mode}")
        self.status_label.setStyleSheet("color:#2E7D9B;")
        main.addWidget(self.status_label)

        bottom = QtWidgets.QHBoxLayout()
        bottom.addStretch()
        self.sgdb_btn = QtWidgets.QPushButton(self.tr("查看SGDB网页"))
        self.sgdb_btn.clicked.connect(self._open_sgdb_page)
        bottom.addWidget(self.sgdb_btn)
        self.browser_btn = QtWidgets.QPushButton(self.tr("在浏览器中查找"))
        self.browser_btn.clicked.connect(self._open_browser_search_helper)
        bottom.addWidget(self.browser_btn)

        self.local_btn = QtWidgets.QPushButton(self.tr("选择本地图片"))
        self.local_btn.clicked.connect(self._select_local_image)
        bottom.addWidget(self.local_btn)

        cancel_btn = QtWidgets.QPushButton(self.tr("关闭"))
        cancel_btn.clicked.connect(self.reject)
        bottom.addWidget(cancel_btn)

        main.addLayout(bottom)

    def _bind_signals(self):
        self._bridge.search_done.connect(self._on_search_done)
        self._bridge.search_error.connect(self._on_search_error)
        self._bridge.grids_done.connect(self._on_grids_done)
        self._bridge.grids_error.connect(self._on_grids_error)
        self._bridge.thumb_done.connect(self._on_thumb_done)
        self._bridge.thumb_error.connect(self._on_thumb_error)
        self._bridge.cover_saved.connect(self._on_cover_saved)
        self._bridge.cover_error.connect(self._on_cover_error)

    def accept(self):
        """重写 accept：先发出 cover_selected 信号供内嵌模式使用，再调用父类 accept。"""
        self.cover_selected.emit(self.result_bytes, self.used_icon, self.result_sgdb_name)
        super().accept()

    def reject(self):
        """重写 reject：先发出 cover_cancelled 信号供内嵌模式使用，再调用父类 reject。"""
        self.cover_cancelled.emit()
        super().reject()

    def _run_thread(self, fn):
        t = threading.Thread(target=fn, daemon=True)
        t.start()

    def _set_status(self, text):
        self.status_label.setText(text)

    def _open_browser_search_helper(self):
        name = (self.search_edit.text() or "").strip() or (self.app_name or "").strip()
        if not name:
            self._set_status(self.tr("请输入游戏名称后再在浏览器中查找"))
            return

        try:
            query = quote(name)
            url = f"https://www.bing.com/images/search?q={query}"
            webbrowser.open(url)
        except Exception as e:
            self._set_status(self.tr("打开浏览器失败: %1").replace('%1', str(e)))
            return

        hint = ClipboardCoverHintWindow(self)
        self._clipboard_hint_window = hint
        hint.show()

    def _open_sgdb_page(self):
        name = (self.search_edit.text() or "").strip() or (self.app_name or "").strip()
        if not name:
            self._set_status(self.tr("请输入游戏名称后再查看SGDB网页"))
            return

        # 检查是否有选中的游戏
        item = self.game_list.currentItem()
        if item:
            payload = item.data(QtCore.Qt.UserRole) or {}
            game_id = payload.get("id")
            if game_id:
                url = f"https://www.steamgriddb.com/game/{game_id}"
            else:
                url = f"https://www.steamgriddb.com/search/grids?term={quote(name)}"
        else:
            url = f"https://www.steamgriddb.com/search/grids?term={quote(name)}"

        try:
            webbrowser.open(url)
        except Exception as e:
            self._set_status(self.tr("打开浏览器失败: %1").replace('%1', str(e)))
            return

        hint = ClipboardCoverHintWindow(self)
        self._clipboard_hint_window = hint
        hint.show()

    def _start_search(self, keyword):
        name = (keyword or "").strip()
        if not name:
            self._set_status(self.tr("请输入游戏名称"))
            return

        self._search_token += 1
        token = self._search_token
        self._set_status(self.tr("正在搜索: %1").replace('%1', name))
        self.game_list.clear()
        self._clear_thumbs()

        bridge = self._bridge
        sgdb = self.sgdb

        def worker():
            try:
                games = sgdb.search_game(name)
                bridge.search_done.emit(token, games, name)
            except Exception as e:
                bridge.search_error.emit(token, str(e))

        self._run_thread(worker)

    @QtCore.pyqtSlot(int, object, str)
    def _on_search_done(self, token, games, query_name):
        if token != self._search_token:
            return

        self._all_search_games = games if isinstance(games, list) else []
        self.game_list.clear()
        for game in self._all_search_games:
            item = QtWidgets.QListWidgetItem(f"{game.get('name', 'Unknown')} (ID: {game.get('id')})")
            item.setData(QtCore.Qt.UserRole, game)
            self.game_list.addItem(item)

        if self.parent_dir_name and _normalize_text(self.parent_dir_name) != _normalize_text(query_name):
            item = QtWidgets.QListWidgetItem(self.tr("使用 %1 搜索").replace('%1', self.parent_dir_name))
            item.setData(QtCore.Qt.UserRole, {"use_parent_search": True})
            self.game_list.addItem(item)

        if self.game_list.count() == 0:
            self._set_status(self.tr("未找到搜索结果: %1").replace('%1', query_name))
            return

        self.game_list.setCurrentRow(0)
        text = self.tr("搜索完成: %1，共 %2 条").replace('%1', query_name).replace('%2', str(len(self._all_search_games)))
        self._set_status(text)
        self._load_selected_game_grids()

    @QtCore.pyqtSlot(int, str)
    def _on_search_error(self, token, message):
        if token != self._search_token:
            return
        self._set_status(self.tr("搜索失败: %1").replace('%1', message))

    def _load_selected_game_grids(self):
        item = self.game_list.currentItem()
        if item is None:
            return
        payload = item.data(QtCore.Qt.UserRole) or {}

        if payload.get("use_parent_search"):
            self.search_edit.setText(self.parent_dir_name or "")
            self._start_search(self.parent_dir_name or "")
            return

        game_id = payload.get("id")
        self.selected_game_name = payload.get("name")
        if not game_id:
            self._set_status(self.tr("无效游戏ID"))
            return

        self._grid_token += 1
        token = self._grid_token
        self._set_status(self.tr("正在获取封面: %1").replace('%1', self.selected_game_name))
        self._clear_thumbs()

        bridge = self._bridge
        sgdb = self.sgdb
        game_name = self.selected_game_name or ""

        def worker():
            try:
                grids = sgdb.get_grids(game_id)
                bridge.grids_done.emit(token, grids, game_name)
            except Exception as e:
                bridge.grids_error.emit(token, str(e))

        self._run_thread(worker)

    @QtCore.pyqtSlot(int, object, str)
    def _on_grids_done(self, token, grids, game_name):
        if token != self._grid_token:
            return

        self._grid_data = [g for g in (grids or []) if isinstance(g, dict) and (g.get("thumb") or g.get("url"))][:12]
        self._thumb_total = len(self._grid_data)
        self._thumb_loaded = 0
        self._grid_buttons = []
        self._clear_thumbs()

        if not self._grid_data:
            self._set_status(self.tr("未找到封面: %1").replace('%1', game_name))
            return

        for idx, grid in enumerate(self._grid_data):
            btn = QtWidgets.QPushButton(self.tr("加载中..."))
            btn.setFixedSize(120, 180)
            btn.setEnabled(False)
            btn.clicked.connect(lambda _, i=idx: self._select_grid(i))
            self.thumb_grid.addWidget(btn, idx // 4, idx % 4)
            self._grid_buttons.append(btn)
            self._start_load_thumb(token, idx, grid)

        self._set_status(self.tr("正在加载缩略图: 0/%1").replace('%1', str(self._thumb_total)))

    @QtCore.pyqtSlot(int, str)
    def _on_grids_error(self, token, message):
        if token != self._grid_token:
            return
        self._set_status(self.tr("获取封面失败: %1").replace('%1', message))

    def _start_load_thumb(self, token, idx, grid):
        thumb_url = grid.get("url") or grid.get("thumb")
        bridge = self._bridge
        sgdb = self.sgdb
        download_failed_msg = self.tr("下载失败")

        def worker():
            try:
                raw = _download_cdn_bytes(thumb_url, sgdb, timeout=(8, 20))
                if raw:
                    grid['cached_bytes'] = raw  # 缓存下载的字节
                    # QPixmap 只能在 GUI 线程创建，这里仅传递原始字节
                    bridge.thumb_done.emit(token, idx, raw)
                else:
                    bridge.thumb_error.emit(token, idx, download_failed_msg)
            except Exception as e:
                bridge.thumb_error.emit(token, idx, str(e))

        self._run_thread(worker)

    @QtCore.pyqtSlot(int, int, object)
    def _on_thumb_done(self, token, idx, raw):
        if token != self._grid_token or idx >= len(self._grid_buttons):
            return
        pix = QtGui.QPixmap()
        if not pix.loadFromData(raw):
            self._on_thumb_error(token, idx, self.tr("无法解码图片"))
            return
        btn = self._grid_buttons[idx]
        btn.setIcon(QtGui.QIcon(pix))
        btn.setIconSize(QtCore.QSize(110, 165))
        btn.setText("")
        btn.setEnabled(True)
        self._thumb_loaded += 1
        text = self.tr("正在加载缩略图: %1/%2").replace('%1', str(self._thumb_loaded)).replace('%2', str(self._thumb_total))
        self._set_status(text)

    @QtCore.pyqtSlot(int, int, str)
    def _on_thumb_error(self, token, idx, message):
        if token != self._grid_token or idx >= len(self._grid_buttons):
            return
        btn = self._grid_buttons[idx]
        btn.setText(self.tr("加载失败"))
        btn.setEnabled(False)
        self._thumb_loaded += 1
        text = self.tr("缩略图加载异常(%1/%2): %3").replace('%1', str(self._thumb_loaded)).replace('%2', str(self._thumb_total)).replace('%3', message)
        self._set_status(text)

    def _select_grid(self, idx):
        if idx >= len(self._grid_data):
            return
        grid = self._grid_data[idx]
        self._set_status(self.tr("正在下载封面: %1").replace('%1', self.selected_game_name or self.app_name))

        # 使用缓存的字节，如果有的话
        cached_raw = grid.get('cached_bytes')
        if cached_raw:
            try:
                final_bytes = _prepare_cover_bytes(cached_raw)
                if final_bytes:
                    sgdb_name = self.selected_game_name if self.apply_name_chk.isChecked() and self.selected_game_name else None
                    self._bridge.cover_saved.emit(final_bytes, sgdb_name)
                    return
            except Exception as e:
                self._bridge.cover_error.emit(str(e))
                return

        # 如果没有缓存，下载
        candidate_urls = [grid.get("url"), grid.get("thumb")]
        bridge = self._bridge
        sgdb = self.sgdb
        sgdb_name = self.selected_game_name if self.apply_name_chk.isChecked() and self.selected_game_name else None
        download_failed_msg = self.tr("封面下载失败，url/thumb 均不可用")

        def worker():
            try:
                final_bytes = None
                for url in candidate_urls:
                    if not url:
                        continue
                    try:
                        raw = _download_cdn_bytes(url, sgdb, timeout=(8, 30))
                        final_bytes = _prepare_cover_bytes(raw)
                        if final_bytes:
                            break
                    except Exception:
                        continue
                if not final_bytes:
                    raise RuntimeError(download_failed_msg)

                bridge.cover_saved.emit(final_bytes, sgdb_name)
            except Exception as e:
                bridge.cover_error.emit(str(e))

        self._run_thread(worker)

    @QtCore.pyqtSlot(object, object)
    def _on_cover_saved(self, output_path, sgdb_name):
        self.result_bytes = output_path  # 这里output_path实际上是bytes
        self.result_sgdb_name = sgdb_name
        self.used_icon = False
        self.accept()

    @QtCore.pyqtSlot(str)
    def _on_cover_error(self, message):
        self._set_status(self.tr("封面保存失败: %1").replace('%1', message))

    def _select_local_image(self):
        def _on_picked(file_path):
            if not file_path:
                return

            try:
                self._process_local_image(file_path)
            except Exception as e:
                self._set_status(self.tr("本地图片处理失败: %1").replace('%1', str(e)))

        # 延迟导入避免循环依赖
        try:
            from main import _pick_file
            _pick_file(self, mode='file',
                       file_types=['.jpg', '.jpeg', '.png', '.bmp', '.gif'],
                       title=self.tr("选择本地图片"),
                       on_result=_on_picked)
        except Exception:
            # 回退原生对话框
            file_path, _ = QtWidgets.QFileDialog.getOpenFileName(
                self, self.tr("选择本地图片"), "",
                self.tr("图片文件 (*.jpg *.jpeg *.png *.bmp *.gif);;所有文件 (*.*)")
            )
            if file_path:
                _on_picked(file_path)

    def _process_local_image(self, file_path):
        try:
            with Image.open(file_path) as local_image:
                if local_image.mode != "RGB":
                    local_image = local_image.convert("RGB")
                target_size = (600, 900)
                scale = max(target_size[0] / local_image.width, target_size[1] / local_image.height)
                new_size = (int(local_image.width * scale), int(local_image.height * scale))
                local_image = local_image.resize(new_size, Image.LANCZOS)

                x = max(0, (local_image.width - target_size[0]) // 2)
                y = max(0, (local_image.height - target_size[1]) // 2)
                final_image = local_image.crop((x, y, x + target_size[0], y + target_size[1]))

                output = BytesIO()
                final_image.save(output, "PNG")
                final_bytes = output.getvalue()

            self.result_bytes = final_bytes
            self.result_sgdb_name = self.selected_game_name if self.apply_name_chk.isChecked() and self.selected_game_name else None
            self.used_icon = False
            self.accept()
        except Exception as e:
            self._set_status(self.tr("处理本地图片失败: %1").replace('%1', str(e)))

    def _clear_thumbs(self):
        while self.thumb_grid.count():
            item = self.thumb_grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._grid_buttons = []


def _normalize_text(value):
    return " ".join(str(value or "").strip().lower().split())


class ClipboardCoverHintWindow(QtWidgets.QDialog):
    def __init__(self, parent_dialog: "SgdbCoverPickerDialog"):
        super().__init__(parent_dialog)
        self.parent_dialog = parent_dialog
        self.setWindowFlags(
            QtCore.Qt.FramelessWindowHint
            | QtCore.Qt.WindowStaysOnTopHint
            | QtCore.Qt.Tool
        )
        self.setWindowOpacity(0.9)
        self.setModal(False)

        layout = QtWidgets.QVBoxLayout(self)
        label = QtWidgets.QLabel(
            self.tr("请在浏览器中找到合适的封面图片并复制到剪贴板，然后点击下方按钮从剪贴板读取图像作为封面。")
        )
        label.setWordWrap(True)
        layout.addWidget(label)

        btn = QtWidgets.QPushButton(self.tr("读取剪贴板中图像并使用为封面"))
        btn.setFixedHeight(40)
        btn.clicked.connect(self._read_clipboard_image)
        layout.addWidget(btn)

        cancel_btn = QtWidgets.QPushButton(self.tr("取消"))
        cancel_btn.setFixedHeight(40)
        cancel_btn.clicked.connect(self.close)
        layout.addWidget(cancel_btn)

        self.adjustSize()
        self._move_to_top_center()

    def _move_to_top_center(self):
        screen = QtWidgets.QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        x = geo.x() + (geo.width() - self.width()) // 2
        y = geo.y() + 10
        self.move(x, y)

    def _read_clipboard_image(self):
        cb = QtWidgets.QApplication.clipboard()
        img = cb.image()
        if img.isNull():
            pix = cb.pixmap()
            if not pix.isNull():
                img = pix.toImage()

        if img.isNull():
            self.parent_dialog._set_status(self.tr("剪贴板中未检测到图像，请先在浏览器中复制图片"))
            return

        try:
            buffer = QtCore.QBuffer()
            buffer.open(QtCore.QIODevice.WriteOnly)
            img.save(buffer, "PNG")
            data = bytes(buffer.data())

            with Image.open(BytesIO(data)) as pil_image:
                if pil_image.mode != "RGB":
                    pil_image = pil_image.convert("RGB")
                target_size = (600, 900)
                scale = max(target_size[0] / pil_image.width, target_size[1] / pil_image.height)
                new_size = (int(pil_image.width * scale), int(pil_image.height * scale))
                pil_image = pil_image.resize(new_size, Image.LANCZOS)

                x = max(0, (pil_image.width - target_size[0]) // 2)
                y = max(0, (pil_image.height - target_size[1]) // 2)
                final_image = pil_image.crop((x, y, x + target_size[0], y + target_size[1]))

                output = BytesIO()
                final_image.save(output, "PNG")
                final_bytes = output.getvalue()

            self.parent_dialog.result_bytes = final_bytes
            self.parent_dialog.result_sgdb_name = (
                self.parent_dialog.selected_game_name
                if self.parent_dialog.apply_name_chk.isChecked()
                and self.parent_dialog.selected_game_name
                else None
            )
            self.parent_dialog.used_icon = False
            self.parent_dialog.accept()
            self.close()
        except Exception as e:
            self.parent_dialog._set_status(self.tr("读取剪贴板图像失败: %1").replace('%1', str(e)))

class DialogGamepadNavigator(QtCore.QObject):
    """为独立窗口（CLI 模式）提供手柄导航。

    方向键/摇杆：在窗口内做空间焦点导航
    A 键：点击焦点控件（列表项则激活当前项）
    B 键：关闭提示窗口 / 取消并关闭封面选择器
    """

    _DIR_KEY_MAP = {
        'UP': QtCore.Qt.Key_Up,
        'DOWN': QtCore.Qt.Key_Down,
        'LEFT': QtCore.Qt.Key_Left,
        'RIGHT': QtCore.Qt.Key_Right,
    }

    def __init__(self, dialog, on_activate=None):
        super().__init__(dialog)
        self.dialog = dialog
        self.gamepad = None
        self._timer = None
        self._active = False
        self._on_activate = on_activate
        self._btn_a = None
        self._btn_b = None

        # 手柄支持可选：模块或设备不可用时静默退化
        try:
            from gamepad import (
                GamepadManager,
                SDL_CONTROLLER_BUTTON_A,
                SDL_CONTROLLER_BUTTON_B,
            )
        except Exception:
            return
        self._btn_a = SDL_CONTROLLER_BUTTON_A
        self._btn_b = SDL_CONTROLLER_BUTTON_B

        try:
            self.gamepad = GamepadManager()
        except Exception:
            self.gamepad = None
            return
        if not getattr(self.gamepad, "available", False):
            return

        self._timer = QtCore.QTimer(dialog)
        self._timer.timeout.connect(self._poll)
        self._timer.start(50)

    def stop(self):
        """停止轮询并释放手柄资源。"""
        if self._timer is not None:
            try:
                self._timer.stop()
            except Exception:
                pass
            self._timer = None
        if self.gamepad is not None:
            try:
                self.gamepad.cleanup()
            except Exception:
                pass
            self.gamepad = None

    # ---- 轮询与事件分发 ----

    def _poll(self):
        gp = self.gamepad
        if gp is None or not gp.available:
            return
        try:
            btn_pressed, _btn_released, dir_events = gp.poll()
        except Exception:
            return

        # 仅处理首个手柄
        btn_pressed = [(idx, btn) for idx, btn in btn_pressed if idx == 0]
        dir_events = [(idx, ev) for idx, ev in dir_events if idx == 0]
        if not btn_pressed and not dir_events:
            return

        # 首次手柄操作：激活焦点高亮并聚焦到首发控件
        if not self._active:
            self._active = True
            if self._on_activate is not None:
                try:
                    self._on_activate()
                except Exception:
                    pass
            self._focus_first()

        for _idx, ev in dir_events:
            base = ev
            if base.startswith('FIRST-'):
                base = base[len('FIRST-'):]
            elif base.endswith('_EDGE'):
                base = base[:-len('_EDGE')]
            if base in ('UP', 'DOWN', 'LEFT', 'RIGHT'):
                self._move(base)

        for _idx, btn in btn_pressed:
            if btn == self._btn_a:
                self._activate()
            elif btn == self._btn_b:
                self._back()

    # ---- 焦点导航 ----

    def _current_window(self):
        """返回当前操作的目标顶层窗口（以焦点所在窗口为准）。"""
        focus = QtWidgets.QApplication.focusWidget()
        if focus is not None and focus.isVisible():
            win = focus.window()
            if win is not None and win.isVisible():
                return win
        hint = getattr(self.dialog, '_clipboard_hint_window', None)
        if hint is not None and hint.isVisible():
            return hint
        win = QtWidgets.QApplication.activeWindow()
        if win is not None and win.isVisible():
            return win
        return self.dialog

    def _focus_first(self):
        window = self._current_window()
        candidates = self._focusable_widgets(window)
        if not candidates:
            return
        edit = getattr(self.dialog, 'search_edit', None)
        if edit is not None and edit in candidates:
            target = edit
        else:
            candidates.sort(key=lambda w: (w.mapToGlobal(w.rect().topLeft()).y(),
                                           w.mapToGlobal(w.rect().topLeft()).x()))
            target = candidates[0]
        target.setFocus()
        self._ensure_visible(target)

    @staticmethod
    def _is_scroll_viewport(widget):
        parent = widget.parentWidget()
        return isinstance(parent, QtWidgets.QAbstractScrollArea) and parent.viewport() is widget

    @classmethod
    def _focusable_widgets(cls, window):
        """收集窗口内可参与手柄导航的控件。"""
        result = []
        for w in window.findChildren(QtWidgets.QWidget):
            if not w.isVisible() or not w.isEnabled():
                continue
            if w.focusPolicy() == QtCore.Qt.NoFocus:
                continue
            # 滚动区自身与视口不参与导航（方向键由内部控件处理）
            if isinstance(w, QtWidgets.QScrollArea) or cls._is_scroll_viewport(w):
                continue
            if type(w) is QtWidgets.QFrame:
                continue
            result.append(w)
        return result

    def _move(self, direction):
        window = self._current_window()
        focus = QtWidgets.QApplication.focusWidget()
        if focus is None or (focus is not window and not window.isAncestorOf(focus)):
            self._focus_first()
            return

        # 列表：上下在条目间移动，到边缘后跳到其它控件
        if isinstance(focus, QtWidgets.QListWidget):
            step = -1 if direction == 'UP' else (1 if direction == 'DOWN' else 0)
            row = focus.currentRow()
            if step and 0 <= row + step < focus.count():
                focus.setCurrentRow(row + step)
                self._ensure_visible(focus)
                return
            self._move_spatial(direction, window)
            return

        # 文本输入：左右在光标到边缘时才跳出，上下交给空间导航
        if isinstance(focus, (QtWidgets.QLineEdit, QtWidgets.QTextEdit, QtWidgets.QPlainTextEdit)):
            if direction == 'LEFT' and focus.cursorPosition() == 0:
                self._move_spatial(direction, window)
                return
            if direction == 'RIGHT' and focus.cursorPosition() == len(focus.text()):
                self._move_spatial(direction, window)
                return
            key = self._DIR_KEY_MAP.get(direction)
            if key is not None:
                event = QtGui.QKeyEvent(QtCore.QEvent.KeyPress, key, QtCore.Qt.NoModifier)
                QtWidgets.QApplication.sendEvent(focus, event)
                if event.isAccepted():
                    return
            self._move_spatial(direction, window)
            return

        self._move_spatial(direction, window)

    def _move_spatial(self, direction, window):
        """空间导航：在指定方向上找最近的可聚焦控件并聚焦。"""
        focus = QtWidgets.QApplication.focusWidget()
        if focus is None:
            self._focus_first()
            return

        cur_rect = QtCore.QRect(focus.mapToGlobal(focus.rect().topLeft()), focus.size())
        best_widget = None
        best_score = None
        for w in self._focusable_widgets(window):
            if w is focus:
                continue
            w_rect = QtCore.QRect(w.mapToGlobal(w.rect().topLeft()), w.size())
            score = self._directional_score(cur_rect, w_rect, direction)
            if score is None:
                continue
            if best_score is None or score < best_score:
                best_score = score
                best_widget = w

        if best_widget is not None:
            best_widget.setFocus()
            self._ensure_visible(best_widget)

    @staticmethod
    def _directional_score(cur, target, direction):
        """计算从 cur 到 target 在指定方向上的距离分数。返回 None 表示不在该方向。"""
        if direction == 'UP':
            if target.bottom() > cur.top():
                return None
            perp = DialogGamepadNavigator._perp_dist(cur, target, True)
            para = cur.top() - target.bottom()
        elif direction == 'DOWN':
            if target.top() < cur.bottom():
                return None
            perp = DialogGamepadNavigator._perp_dist(cur, target, True)
            para = target.top() - cur.bottom()
        elif direction == 'LEFT':
            if target.right() > cur.left():
                return None
            perp = DialogGamepadNavigator._perp_dist(cur, target, False)
            para = cur.left() - target.right()
        elif direction == 'RIGHT':
            if target.left() < cur.right():
                return None
            perp = DialogGamepadNavigator._perp_dist(cur, target, False)
            para = target.left() - cur.right()
        else:
            return None
        return perp * 3 + para

    @staticmethod
    def _perp_dist(cur, target, horizontal):
        """计算两矩形在垂直轴上的偏移距离。"""
        if horizontal:
            overlap = min(cur.right(), target.right()) - max(cur.left(), target.left())
            if overlap > 0:
                return 0
            return max(cur.left(), target.left()) - min(cur.right(), target.right())
        overlap = min(cur.bottom(), target.bottom()) - max(cur.top(), target.top())
        if overlap > 0:
            return 0
        return max(cur.top(), target.top()) - min(cur.bottom(), target.bottom())

    @staticmethod
    def _ensure_visible(widget):
        parent = widget.parentWidget()
        while parent is not None:
            if isinstance(parent, QtWidgets.QScrollArea):
                parent.ensureWidgetVisible(widget)
                break
            parent = parent.parentWidget()

    # ---- 按键动作 ----

    def _activate(self):
        focus = QtWidgets.QApplication.focusWidget()
        if focus is None:
            self._focus_first()
            return
        if isinstance(focus, QtWidgets.QListWidget):
            item = focus.currentItem()
            if item is not None:
                # 触发 itemActivated，让对话框加载所选游戏的封面
                focus.itemActivated.emit(item)
            return
        if isinstance(focus, QtWidgets.QComboBox):
            focus.showPopup()
            return
        if isinstance(focus, QtWidgets.QAbstractButton):
            focus.click()
            return
        if isinstance(focus, (QtWidgets.QLineEdit, QtWidgets.QTextEdit, QtWidgets.QPlainTextEdit)):
            focus.setFocus()

    def _back(self):
        # 先关闭前方的剪贴板提示窗口
        hint = getattr(self.dialog, '_clipboard_hint_window', None)
        if hint is not None and hint.isVisible():
            hint.close()
            return
        self.dialog.reject()


def choose_cover_with_sgdb_qt(app_name, output_path, exe_path=None, remaining_games=None):
    app = QtWidgets.QApplication.instance()
    created = False
    translator = None
    navigator = None
    if app is None:
        app = QtWidgets.QApplication(sys.argv[:1])
        created = True
        # 独立运行（CLI 模式）：套用主程序主题与语言，保持界面一致
        _apply_standalone_theme(app)
        translator = _install_standalone_translator(app)

    dlg = SgdbCoverPickerDialog(
        app_name=app_name,
        output_path=output_path,
        exe_path=exe_path,
        remaining_games=remaining_games,
    )

    if created:
        def _enable_focus_highlight():
            _apply_standalone_theme(app, gamepad_active=True)

        navigator = DialogGamepadNavigator(dlg, on_activate=_enable_focus_highlight)

    accepted = dlg.exec_() == QtWidgets.QDialog.Accepted

    if navigator is not None:
        navigator.stop()

    result = (dlg.result_bytes if accepted else None, dlg.used_icon, dlg.result_sgdb_name)

    if created:
        app.quit()
    # translator 由局部变量持有到函数结束，避免被提前回收
    return result