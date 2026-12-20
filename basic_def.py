import os, sys, time, glob, json, re, shutil, threading, configparser, tempfile, ctypes, copy
from ctypes import wintypes
import tkinter as tk
import winreg, win32com.client, pythoncom
from PIL import Image, ImageDraw
from colorthief import ColorThief
from io import BytesIO
import requests
from icoextract import IconExtractor, IconExtractorError
from PyQt5 import QtCore, QtWidgets

config = configparser.ConfigParser()
# 始终使用与代码文件同级的绝对路径，避免相对工作目录导致的读写不一致
if getattr(sys, 'frozen', False):
    # 打包后的可执行文件：使用可执行文件所在目录
    config_file_path = os.path.join(os.path.dirname(sys.executable), 'config.ini')
    SCRIPT_DIR = os.path.dirname(sys.executable)
else:
    # 开发环境：使用当前模块文件所在目录下的 config.ini（绝对路径）
    config_file_path = os.path.join(os.path.dirname(__file__), 'config.ini')
    SCRIPT_DIR = os.path.dirname(__file__)

# 脚本目录下的 temp 文件夹，用于暂存封面文件
TEMP_COVERS_DIR = os.path.join(SCRIPT_DIR, 'temp')
hidden_files = []
folder_selected = ''
close_after_completion = True  # 默认开启
pseudo_sorting_enabled = False  # 新增伪排序适应选项，默认关闭
auto_delete_orphaned_entries = False  # 自动删除孤立条目（不再询问），默认关闭
restart_sunshine_after_add = False  # 添加后重启sunshine，默认关闭
theme = "深色"  # 主题设置，默认为深色
image_path_use_relative = False  # apps.json 中 image-path 使用相对路径（基地版兼容），默认关闭即写绝对路径
language = "zh_CN"  # 语言设置，默认为简体中文
autorun_scanner = False  # 进入添加游戏页时自动运行已启用的扫描器，默认关闭
apply_sgdb_name = True  # run 后扫描器处理封面时，SGDB 命中后自动应用 SGDB 游戏名称，默认开启
sunshine_api_fallback_used = False  # 新导入方式（Sunshine Web API）失败并回退到旧方式时置为 True

def get_app_install_path():
    app_name = "sunshine"
    try:
        # 打开注册表键，定位到安装路径信息
        registry_key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, 
                                      r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall")
        # 遍历注册表中的子项，查找对应应用名称
        for i in range(winreg.QueryInfoKey(registry_key)[0]):
            subkey_name = winreg.EnumKey(registry_key, i)
            subkey = winreg.OpenKey(registry_key, subkey_name)
            try:
                display_name, _ = winreg.QueryValueEx(subkey, "DisplayName")
                if app_name.lower() in display_name.lower():
                    install_location, _ = winreg.QueryValueEx(subkey, "DisplayIcon")
                    if os.path.exists(install_location):
                        return os.path.dirname(install_location)
            except FileNotFoundError:
                continue
    except Exception as e:
        print(f"Error: {e}")
    print(f"未检测到安装目录！")
    return os.path.dirname(sys.executable)
APP_INSTALL_PATH=get_app_install_path()


def get_covers_dir():
    return os.path.join(APP_INSTALL_PATH, "config", "covers")


def cover_filename_from_image_path(image_path):
    if not image_path:
        return ""
    return os.path.basename(str(image_path).replace("/", os.sep))


def ensure_cover_png_filename(filename):
    if not filename:
        return filename
    name = cover_filename_from_image_path(filename)
    base, _ = os.path.splitext(name)
    return f"{base}.png"


def ensure_cover_png_bytes(raw_bytes):
    """将封面图像字节统一转换为 600x900 的 PNG 格式。"""
    if not raw_bytes:
        return None
    try:
        with Image.open(BytesIO(raw_bytes)) as image:
            if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
                image = image.convert("RGBA")
            else:
                image = image.convert("RGB")
            if image.size != (600, 900):
                image = image.resize((600, 900), Image.LANCZOS)
            output = BytesIO()
            image.save(output, format="PNG")
            return output.getvalue()
    except Exception:
        return None


def normalize_cover_for_disk(filename, data):
    """将封面文件名与内容规范为 PNG，供写入磁盘使用。"""
    png_name = ensure_cover_png_filename(filename)
    png_data = ensure_cover_png_bytes(data)
    return png_name, png_data


def sync_apps_json_image_paths_to_png(apps_json):
    """确保 apps.json 中 image-path 的文件名后缀与磁盘 PNG 封面一致（仅处理新增条目）。"""
    for entry in apps_json.get("apps", []):
        # 仅处理新增条目：新增条目带有 cover_bytes，原有条目没有
        if "cover_bytes" not in entry:
            continue
        image_path = entry.get("image-path")
        if not image_path:
            continue
        old_name = cover_filename_from_image_path(image_path)
        new_name = ensure_cover_png_filename(old_name)
        if new_name != old_name:
            entry["image-path"] = format_image_path_for_apps_json(new_name)


def format_image_path_for_apps_json(cover_filename):
    """将封面文件名格式化为写入 apps.json 的 image-path 值。"""
    if not cover_filename:
        return cover_filename
    name = cover_filename_from_image_path(cover_filename)
    if image_path_use_relative:
        return name
    path = os.path.normpath(os.path.join(get_covers_dir(), name))
    # 统一为 Windows 反斜杠；json.dump 写入时会转义为 C:\\...\\file.png
    return path.replace("/", "\\")


def resolve_cover_file_path(image_path):
    """根据 apps.json 中的 image-path 解析封面文件的完整路径。"""
    if not image_path:
        return ""
    path = str(image_path).replace("/", os.sep)
    if os.path.isabs(path):
        return os.path.normpath(path)
    return os.path.join(get_covers_dir(), cover_filename_from_image_path(path))


def load_apps_json(json_path):
    # 加载已有的 apps.json
    if os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            # 如果普通 utf-8 读取失败，尝试用带 BOM 的 utf-8-sig 读取并回写为纯 utf-8
            try:
                with open(json_path, "r", encoding="utf-8-sig") as f:
                    data = json.load(f)
                try:
                    with open(json_path, "w", encoding="utf-8") as f:
                        json.dump(data, f, indent=4, ensure_ascii=False)
                except Exception as e2:
                    print(f"保存为 utf-8 失败: {e2}")
                return data
            except Exception as e2:
                print(f"读取 apps.json 失败: {e} / {e2}")
                # 使用 Win32 API弹窗提示
                try:
                    msg = f"读取 apps.json 失败：\n{e}\n{e2}\n。"
                    print("读取错误",msg)
                    sys.exit(1)
                except Exception:
                    pass
    else:
        # 如果文件不存在，返回一个空的基础结构
        return {"env": "", "apps": []}
    
def save_apps_json(apps_json, file_path, extra_covers=None, apply_to_sunshine=True):
    """
    保存 apps.json 与封面到 Sunshine 配置目录。仅在此处临时启动管理员进程完成写入，主程序保持普通权限。
    extra_covers: 可选 [(filename, bytes), ...]，例如管理界面更换封面时传入。
    apply_to_sunshine: 写入后是否通过 Sunshine Web API 应用更改；成功时无需重启 Sunshine。
    返回: bool，表示 API 应用是否成功（未安装 Sunshine 或禁用时返回 False）。
    """
    cover_tuples = []
    for entry in apps_json.get('apps', []):
        cover_bytes = entry.get('cover_bytes')
        if cover_bytes and isinstance(cover_bytes, bytes):
            image_path = entry.get('image-path')
            if image_path:
                filename = ensure_cover_png_filename(cover_filename_from_image_path(image_path))
                png_bytes = ensure_cover_png_bytes(cover_bytes)
                if png_bytes:
                    cover_tuples.append((filename, png_bytes))
                    if filename != cover_filename_from_image_path(image_path):
                        entry['image-path'] = format_image_path_for_apps_json(filename)
            del entry['cover_bytes']

    normalized_extra = []
    if extra_covers:
        for name, data in extra_covers:
            png_name, png_data = normalize_cover_for_disk(name, data)
            if png_name and png_data:
                normalized_extra.append((png_name, png_data))

    sync_apps_json_image_paths_to_png(apps_json)

    run_elevated_save(
        apps_json,
        file_path,
        cover_tuples_list=cover_tuples,
        temp_covers_dir=TEMP_COVERS_DIR if os.path.exists(TEMP_COVERS_DIR) else None,
        extra_covers=normalized_extra or None,
    )

    if os.path.exists(TEMP_COVERS_DIR):
        try:
            shutil.rmtree(TEMP_COVERS_DIR)
            print("已清空 temp 目录")
        except Exception as e:
            print(f"清空 temp 目录失败: {e}")

    # 新方式：通过 Sunshine Web API 应用更改，成功则无需重启 Sunshine
    api_applied = False
    if apply_to_sunshine and is_sunshine_installed():
        api_applied, api_message = push_apps_to_sunshine(apps_json)
        print(f"Sunshine API 应用更改: {api_message}")
        set_sunshine_api_fallback(not api_applied)
    return api_applied
def load_config():
    """加载配置文件并同步 `folder_selected` 变量"""
    global close_after_completion, pseudo_sorting_enabled, hidden_files, folder, folder_selected, steam_excluded_games, auto_delete_orphaned_entries, restart_sunshine_after_add, theme, image_path_use_relative, language, autorun_scanner, apply_sgdb_name, sunshine_api_fallback_used
    # 优先使用 UTF-8 打开配置文件以避免系统默认编码（如 GBK）导致的 UnicodeDecodeError。
    # 如果文件不存在则跳过，后续会调用 save_config() 创建默认文件。
    if os.path.exists(config_file_path):
        try:
            with open(config_file_path, 'r', encoding='utf-8') as f:
                config.read_file(f)
        except UnicodeDecodeError:
            try:
                # 尝试带 BOM 的 utf-8-sig
                with open(config_file_path, 'r', encoding='utf-8-sig') as f:
                    config.read_file(f)
            except Exception:
                # 回退到系统默认编码（例如 GBK/CP936），但使用 errors='replace' 避免抛出异常
                with open(config_file_path, 'r', encoding='cp936', errors='replace') as f:
                    config.read_file(f)
    else:
        # 文件不存在，保持 config 为空，后续 save_config() 会创建它
        pass
    folder = config.get('Settings', 'folder_selected', fallback='')
    # 同步到运行时使用的变量名
    folder_selected = folder
    hidden_files_str = config.get('Settings', 'hidden_files', fallback='')  # 获取隐藏的文件路径字符串
    hidden_files = hidden_files_str.split(',') if hidden_files_str else []  # 将字符串转换为列表
    close_after_completion = config.getboolean('Settings', 'close_after_completion', fallback=True)  # 获取关闭选项
    pseudo_sorting_enabled = config.getboolean('Settings', 'pseudo_sorting_enabled', fallback=False)  # 获取伪排序选项
    # 新增 steam_excluded_games
    steam_excluded_games_str = config.get('Settings', 'steam_excluded_games', fallback='')
    steam_excluded_games = steam_excluded_games_str.split(',') if steam_excluded_games_str else []
    # 新增 auto_delete_orphaned_entries
    auto_delete_orphaned_entries = config.getboolean('Settings', 'auto_delete_orphaned_entries', fallback=False)
    # 新增 restart_sunshine_after_add
    restart_sunshine_after_add = config.getboolean('Settings', 'restart_sunshine_after_add', fallback=False)
    # 新增 theme
    theme = config.get('Settings', 'theme', fallback='深色')
    image_path_use_relative = config.getboolean('Settings', 'image_path_use_relative', fallback=False)
    # 新增 language
    language = config.get('Settings', 'language', fallback='zh_CN')
    # 新增 autorun_scanner
    autorun_scanner = config.getboolean('Settings', 'autorun_scanner', fallback=False)
    # 新增 apply_sgdb_name
    apply_sgdb_name = config.getboolean('Settings', 'apply_sgdb_name', fallback=True)
    # 新导入方式失败并回退旧方式的标记
    sunshine_api_fallback_used = config.getboolean('Settings', 'sunshine_api_fallback_used', fallback=False)
    if os.path.exists(config_file_path)==False:
        save_config()  #没有配置文件保存下
    # 检查 folder 是否有效
    if not os.path.isdir(folder):
        
        # 弹窗提示
        folder = os.path.realpath(os.path.join(os.path.dirname(sys.executable), "appfolder")).replace("\\", "/")
        # 同步两个变量，确保后续代码使用的 `folder_selected` 有值
        folder_selected = folder
        if not os.path.exists(folder):
            os.makedirs(folder)  # 创建目录
        #folder = os.path.realpath(os.path.join(os.path.expanduser("~"), "Desktop")).replace("\\", "/") + "\n\n选择"是"使用程序目录，选择"否"使用桌面目录（之后可随时修改）"
        save_config()
    return folder

def save_config():
    """保存选择的目录到配置文件"""
    try:
        global hidden_files, folder, folder_selected, close_after_completion, pseudo_sorting_enabled, steam_excluded_games, auto_delete_orphaned_entries, restart_sunshine_after_add, theme, image_path_use_relative, language, autorun_scanner, apply_sgdb_name, sunshine_api_fallback_used  # 添加全局变量声明
        # 优先使用运行时的 `folder_selected`，保持一致性
        if folder_selected:
            folder = folder_selected
        
        # 保留现有的设置
        current_settings = dict(config['Settings']) if config.has_section('Settings') else {}
        
        # 更新设置
        config['Settings'] = {
            'folder_selected': folder,
            # 确保以字符串形式写入配置文件，避免 configparser 在不同环境下解析不一致
            'close_after_completion': str(close_after_completion),
            'pseudo_sorting_enabled': str(pseudo_sorting_enabled),
            # 将 hidden_files 列表转换为逗号分隔的字符串
            'hidden_files': ','.join(hidden_files) if hidden_files else '',
            # 新增 steam_excluded_games
            'steam_excluded_games': ','.join(steam_excluded_games) if steam_excluded_games else '',
            # 新增 auto_delete_orphaned_entries
            'auto_delete_orphaned_entries': str(auto_delete_orphaned_entries),
            # 新增 restart_sunshine_after_add
            'restart_sunshine_after_add': str(restart_sunshine_after_add),
            # 新增 theme
            'theme': theme,
            'image_path_use_relative': str(image_path_use_relative),
            # 新增 language
            'language': language,
            # 新增 autorun_scanner
            'autorun_scanner': str(autorun_scanner),
            # 新增 apply_sgdb_name
            'apply_sgdb_name': str(apply_sgdb_name),
            # 新导入方式失败并回退旧方式的标记
            'sunshine_api_fallback_used': str(sunshine_api_fallback_used),
        }
        
        # 保留 ignored_apps 如果存在
        if 'ignored_apps' in current_settings:
            config.set('Settings', 'ignored_apps', current_settings['ignored_apps'])
        
        # 显式使用 UTF-8 编码写入，确保跨平台和 BOM 行为一致
        with open(config_file_path, 'w', encoding='utf-8') as configfile:
            config.write(configfile)
    except Exception as e:
        print(f"保存配置文件时出错: {e}")


def build_theme_stylesheets(theme, gamepad_active=False):
    """生成主题样式表，供主窗口与独立窗口（如 CLI 封面选择器）共用。

    Args:
        theme: 主题名称（深色 / 经典 / 其他视为浅色）
        gamepad_active: 是否已通过手柄操作激活焦点高亮
    Returns:
        dict: {'app': 全局样式表, 'sidebar': 侧栏样式表}
    """
    # 焦点高亮样式：仅在用户操作过手柄后才显示，避免启动时有突兀的高亮
    focus_styles = ""
    sidebar_focus = ""
    if gamepad_active:
        focus_styles = (
            " QPushButton:focus { background-color: #66ccff; color: #003344; border: 2px solid #ffffff; }"
            " QPushButton:checked:focus { background-color: #66ccff; color: #003344; border: 2px solid #ffffff; }"
            " QLineEdit:focus { border: 2px solid #66ccff; }"
            " QComboBox:focus { border: 2px solid #66ccff; }"
            " QTextEdit:focus { border: 2px solid #66ccff; }"
            " QPlainTextEdit:focus { border: 2px solid #66ccff; }"
            " QCheckBox:focus { border: 2px solid #66ccff; }"
            " QListWidget::item:focus { background-color: #2E7D9B; color: #ffffff; }"
        )
        sidebar_focus = (
            " QPushButton:focus { border: 2px solid #66ccff; }"
            " QPushButton:checked:focus { background: #66ccff; color: #003344; border: 2px solid #ffffff; }"
        )

    if theme == "深色":
        stylesheet = (
            "QWidget { background-color: #2b2b2b; color: #ffffff; } "
            "QWidget:focus { outline: none; } "
            "QPushButton { background-color: #2E7D9B; color: white; border: 2px solid transparent; padding: 2px 6px; border-radius: 5px; } "
            "QPushButton:hover { background-color: #245A71; } "
            "QPushButton:pressed { background-color: #1C4455; } "
            "QPushButton:checked { background-color: #245A71; } "
            "QPushButton:disabled { background-color: #888888; color: #cccccc; } "
            "QLineEdit { background-color: #404040; color: #ffffff; border: 1px solid #555555; padding: 5px; } "
            "QComboBox { background-color: #404040; color: #ffffff; border: 1px solid #555555; padding: 5px; } "
            "QComboBox QAbstractItemView { background-color: #404040; color: #ffffff; selection-background-color: #2E7D9B; } "
            "QTextEdit { background-color: #404040; color: #ffffff; border: 1px solid #555555; } "
            "QPlainTextEdit { background-color: #404040; color: #ffffff; border: 1px solid #555555; } "
            "QLabel { color: #ffffff; } "
            "QFrame { background-color: #333333; border: none; } "
            "QScrollArea { background-color: #2b2b2b; border: none; } "
            "QCheckBox { color: #ffffff; } "
            "QCheckBox::indicator { width:44px; height:24px; border-radius:12px; } "
            "QCheckBox::indicator:unchecked { background: #505050; border: 1px solid #666666; } "
            "QCheckBox::indicator:checked { background: #2E7D9B; border: 1px solid #225962; } "
            "QTableWidget { background-color: #404040; color: #ffffff; gridline-color: #555555; } "
            "QTableWidget::item { background-color: #404040; color: #ffffff; } "
            "QTableWidget::item:selected { background-color: #2E7D9B; color: #ffffff; } "
            "QHeaderView::section { background-color: #505050; color: #ffffff; border: 1px solid #555555; padding: 4px; } "
            "QListWidget { background-color: #404040; color: #ffffff; } "
            "QListWidget::item { background-color: #404040; color: #ffffff; } "
            "QListWidget::item:selected { background-color: #2E7D9B; color: #ffffff; } "
            "QScrollBar:vertical { background: #2b2b2b; width: 12px; border-radius: 6px; } "
            "QScrollBar::handle:vertical { background: #505050; border-radius: 6px; min-height: 20px; } "
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; } "
            "QScrollBar:horizontal { background: #2b2b2b; height: 12px; border-radius: 6px; } "
            "QScrollBar::handle:horizontal { background: #505050; border-radius: 6px; min-width: 20px; } "
            "QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }"
            + focus_styles
        )
        sidebar_stylesheet = (
            "QWidget { background-color: #333333; } QPushButton { border: none; background: #404040; color: #ffffff; } "
            "QPushButton:checked { background: #2E7D9B; font-weight: 600; }" + sidebar_focus
        )
    elif theme == "经典":
        # 暂时默认为浅色
        stylesheet = ("QWidget:focus { outline: none; }" + focus_styles)
        sidebar_stylesheet = sidebar_focus
    else:  # 浅色
        stylesheet = (
            "QWidget:focus { outline: none; } "
            "QCheckBox::indicator { width:44px; height:24px; border-radius:12px; } "
            "QCheckBox::indicator:unchecked { background: #e6e6e6; border: 1px solid #d0d0d0; } "
            "QCheckBox::indicator:checked { background: #2E7D9B; border: 1px solid #225962; }"
            + focus_styles
        )
        sidebar_stylesheet = (
            "QWidget { background-color: #f0f0f0; } QPushButton { border: none; background: #f5f5f5; } "
            "QPushButton:checked { background: #e8e8e8; font-weight: 600; }" + sidebar_focus
        )

    return {"app": stylesheet, "sidebar": sidebar_stylesheet}


# ---------- 仅在实际保存 cover 与 apps.json 时以管理员权限运行的逻辑 ----------
def _run_as_admin_and_wait(exe_path, args):
    """使用 UAC 以管理员身份启动 exe_path，并等待其结束。成功返回 True，用户取消或失败返回 False。"""
    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    SW_HIDE = 0
    kernel32 = ctypes.windll.kernel32
    shell32 = ctypes.windll.shell32
    INFINITE = 0xFFFFFFFF

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", wintypes.DWORD),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", wintypes.INT),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hKeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hMonitor", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    sei.hwnd = None
    sei.lpVerb = "runas"
    sei.lpFile = exe_path
    # lpParameters 为命令行参数字符串（不含 exe 路径）
    param_str = " ".join('"%s"' % str(a).replace('"', r'\"') if " " in str(a) or "\\" in str(a) else str(a) for a in args)
    sei.lpParameters = param_str if args else None
    sei.lpDirectory = None
    sei.nShow = SW_HIDE
    sei.hInstApp = None
    sei.lpIDList = None
    sei.lpClass = None
    sei.hKeyClass = None
    sei.dwHotKey = 0
    sei.hMonitor = None
    sei.hProcess = None

    # ShellExecuteExW 需要宽字符
    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        err = ctypes.get_last_error()
        # 用户取消 UAC 通常为 1223 (ERROR_CANCELLED)
        if err == 1223:
            print("用户取消了管理员权限请求。")
        return False
    if not sei.hProcess or sei.hProcess == 0:
        return False
    kernel32.WaitForSingleObject(sei.hProcess, INFINITE)
    kernel32.CloseHandle(sei.hProcess)
    return True


def do_elevated_save_work(work_dir, apps_json_out_path, covers_dst_path):
    """
    在已提升权限的进程中执行：将 work_dir 内的 apps.json 与 covers 写入 Sunshine 配置目录。
    work_dir 下应有 apps.json 和 covers 子目录（存放封面文件）。
    """
    apps_src = os.path.join(work_dir, "apps.json")
    covers_src = os.path.join(work_dir, "covers")
    os.makedirs(covers_dst_path, exist_ok=True)
    apps_out_dir = os.path.dirname(apps_json_out_path)
    if apps_out_dir:
        os.makedirs(apps_out_dir, exist_ok=True)
    if os.path.isfile(apps_src):
        shutil.copy2(apps_src, apps_json_out_path)
    if os.path.isdir(covers_src):
        for name in os.listdir(covers_src):
            src = os.path.join(covers_src, name)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(covers_dst_path, name))


def run_elevated_save(apps_json_dict, apps_json_path, cover_tuples_list, temp_covers_dir=None, extra_covers=None):
    """
    仅在实际写入 cover 与 apps.json 时启动一个管理员权限进程完成写入，主程序保持普通权限。
    cover_tuples_list: [(filename, bytes), ...]
    temp_covers_dir: 可选，TEMP_COVERS_DIR 等，其下文件会一并复制到目标 covers 目录。
    extra_covers: 可选，[(filename, bytes), ...]，与 cover_tuples_list 一起写入。
    """
    work_dir = tempfile.mkdtemp(prefix="qsaa_save_")
    try:
        # 准备 apps.json（不包含 cover_bytes，否则无法 JSON 序列化）
        apps_for_save = copy.deepcopy(apps_json_dict)
        for entry in apps_for_save.get("apps", []):
            entry.pop("cover_bytes", None)
        sync_apps_json_image_paths_to_png(apps_for_save)
        apps_file = os.path.join(work_dir, "apps.json")
        with open(apps_file, "w", encoding="utf-8") as f:
            json.dump(apps_for_save, f, ensure_ascii=False, indent=4)

        covers_sub = os.path.join(work_dir, "covers")
        os.makedirs(covers_sub, exist_ok=True)
        all_covers = list(cover_tuples_list) if cover_tuples_list else []
        if extra_covers:
            all_covers.extend(extra_covers)
        for name, data in all_covers:
            png_name, png_data = normalize_cover_for_disk(name, data)
            if png_name and png_data:
                with open(os.path.join(covers_sub, png_name), "wb") as f:
                    f.write(png_data)
        if temp_covers_dir and os.path.isdir(temp_covers_dir):
            for name in os.listdir(temp_covers_dir):
                src = os.path.join(temp_covers_dir, name)
                if os.path.isfile(src):
                    with open(src, "rb") as f:
                        raw = f.read()
                    png_name, png_data = normalize_cover_for_disk(name, raw)
                    if png_name and png_data:
                        with open(os.path.join(covers_sub, png_name), "wb") as f:
                            f.write(png_data)

        covers_dst = os.path.join(APP_INSTALL_PATH, "config", "covers")
        if getattr(sys, "frozen", False):
            exe = sys.executable
            args = ["--elevated-save", "--work-dir", work_dir, "--apps-json-out", apps_json_path, "--covers-dst", covers_dst]
        else:
            main_py = os.path.abspath(os.path.join(SCRIPT_DIR, "main.py"))
            exe = sys.executable
            args = [main_py, "--elevated-save", "--work-dir", work_dir, "--apps-json-out", apps_json_path, "--covers-dst", covers_dst]

        ok = _run_as_admin_and_wait(exe, args)
        if not ok:
            raise PermissionError("需要管理员权限才能保存到 Sunshine 配置目录，请允许 UAC 提升。")
    finally:
        try:
            shutil.rmtree(work_dir, ignore_errors=True)
        except Exception:
            pass


def _build_unique_shortcut_path(target_folder, base_name):
    """Generate a non-conflicting .lnk path in target folder."""
    candidate = os.path.join(target_folder, f"{base_name}.lnk")
    if not os.path.exists(candidate):
        return candidate

    index = 1
    while True:
        candidate = os.path.join(target_folder, f"{base_name} ({index}).lnk")
        if not os.path.exists(candidate):
            return candidate
        index += 1


def add_files_to_work_folder_as_shortcuts(file_paths):
    """
    Add dropped .exe/.lnk files into work folder as shortcuts.
    - .exe: create new .lnk
    - .lnk: copy as .lnk (with auto-rename on name conflict)
    """
    global folder_selected

    load_config()
    if not folder_selected:
        folder_selected = os.path.realpath(
            os.path.join(os.path.dirname(sys.executable), "appfolder")
        ).replace("\\", "/")

    os.makedirs(folder_selected, exist_ok=True)
    shell = win32com.client.Dispatch("WScript.Shell")

    result = {
        "work_folder": folder_selected,
        "created": [],
        "skipped": [],
        "errors": [],
    }

    for raw_path in file_paths or []:
        src = (raw_path or "").strip().strip('"')
        if not src:
            continue
        if not os.path.exists(src):
            result["errors"].append((src, "file_not_found"))
            continue

        ext = os.path.splitext(src)[1].lower()
        if ext not in (".exe", ".lnk"):
            result["skipped"].append(src)
            continue

        base_name = os.path.splitext(os.path.basename(src))[0]
        shortcut_path = _build_unique_shortcut_path(folder_selected, base_name)

        try:
            if ext == ".lnk":
                shutil.copy2(src, shortcut_path)
            else:
                shortcut = shell.CreateShortCut(shortcut_path)
                shortcut.TargetPath = src
                shortcut.WorkingDirectory = os.path.dirname(src)
                shortcut.IconLocation = src
                shortcut.save()
            result["created"].append(shortcut_path)
            print(f"已创建快捷方式: {shortcut_path}")
        except Exception as e:
            result["errors"].append((src, str(e)))
            print(f"创建快捷方式失败: {src} -> {e}")

    return result
def get_lnk_files(include_hidden=False):
    # 获取当前工作目录下的所有 .lnk 文件
    lnk_files = glob.glob("*.lnk")
    valid_lnk_files = []
    
    # 过滤掉指向文件夹的快捷方式和已隐藏文件
    for lnk in lnk_files:
        try:
            # 检查是否在隐藏列表中（当不需要包含隐藏文件时）
            if not include_hidden and lnk in hidden_files:
                continue
                
            target_path = get_target_path_from_lnk(lnk)
            if os.path.isdir(target_path):
                print(f"跳过文件夹快捷方式: {lnk} -> {target_path}")
            else:
                valid_lnk_files.append(lnk)
        except Exception as e:
            print(f"无法获取 {lnk} 的目标路径: {e}")
    
    if include_hidden:
        print("找到所有.lnk文件（包含已隐藏）:")
    else:
        print("找到的可见.lnk文件:")
        
    for idx, lnk in enumerate(valid_lnk_files):
        print(f"{idx+1}. {lnk}")
    return valid_lnk_files

def get_target_path_from_lnk(lnk_file):
    pythoncom.CoInitialize()
    # 使用 win32com 获取快捷方式目标路径
    shell = win32com.client.Dispatch("WScript.Shell")
    shortcut = shell.CreateShortCut(lnk_file)
    return shortcut.TargetPath

def extract_icon(exe_path):
    try:
        extractor = IconExtractor(exe_path)
        output_icon_path = "temp_icon.ico"
        extractor.export_icon(output_icon_path, num=0)
        return output_icon_path
    except IconExtractorError as e:
        print(f"提取图标失败: {e}")
        return None

def get_dominant_colors(image, num_colors=2):
    with BytesIO() as output:
        image.save(output, format="PNG")
        img_bytes = output.getvalue()

    color_thief = ColorThief(BytesIO(img_bytes))
    return color_thief.get_palette(color_count=num_colors)

def create_image_with_icon(exe_path, output_path ,idx):
    try:
        # 检查是否为 .ico 文件
        if exe_path.lower().endswith('.ico'):
            icon_path = exe_path  # 直接使用 .ico 文件
        else:
            icon_path = extract_icon(exe_path)
            if icon_path is None:
                print(f"无法提取图标: {exe_path}")
                return

        with Image.open(icon_path) as icon_img:
            # 确保图标是RGBA模式
            if icon_img.mode != 'RGBA':
                icon_img = icon_img.convert('RGBA')

            icon_width, icon_height = icon_img.size

            # 调整图标大小，使最长边为 256 像素（无论原图大或小）。
            # 保持宽高比。直接改变原图以节省内存。
            max_dim = max(icon_width, icon_height)
            if max_dim != 256:
                scale = 256.0 / max_dim
                new_w = int(icon_width * scale)
                new_h = int(icon_height * scale)
                # Pillow 10+ removed ANTIALIAS; use LANCZOS which is equivalent
                icon_img = icon_img.resize((new_w, new_h), Image.LANCZOS)
                icon_width, icon_height = icon_img.size

            dominant_colors = get_dominant_colors(icon_img)
            # 将两个主要颜色调暗30%
            color1 = tuple(int(c * 0.7) for c in dominant_colors[0])
            color2 = tuple(int(c * 0.7) for c in dominant_colors[1])

            # Use PIL native gradient composition instead of per-pixel Python loops.
            # This greatly reduces CPU load and keeps UI responsive while covers are generated.
            # diagonal gradient: blend color1→color2 from top-left to bottom-right
            try:
                # create mask manually since linear_gradient doesn't support diagonal directly
                gradient_mask = Image.new('L', (600, 900))
                pix = gradient_mask.load()
                for yy in range(900):
                    for xx in range(600):
                        ratio = (xx / 600 + yy / 900) / 2
                        pix[xx, yy] = int(ratio * 255)
                bg_1 = Image.new('RGBA', (600, 900), color1 + (255,))
                bg_2 = Image.new('RGBA', (600, 900), color2 + (255,))
                img = Image.composite(bg_2, bg_1, gradient_mask)
            except Exception:
                # Fallback for any unexpected error, still manual diagonal loop
                img = Image.new('RGBA', (600, 900), color=color1 + (255,))
                draw = ImageDraw.Draw(img)
                for y in range(900):
                    for x in range(600):
                        ratio_x = x / 600
                        ratio_y = y / 900
                        ratio = (ratio_x + ratio_y) / 2
                        r = int(color1[0] * (1 - ratio) + color2[0] * ratio)
                        g = int(color1[1] * (1 - ratio) + color2[1] * ratio)
                        b = int(color1[2] * (1 - ratio) + color2[2] * ratio)
                        draw.point((x, y), fill=(r, g, b, 255))

            icon_x = (600 - icon_width) // 2
            icon_y = (900 - icon_height) // 2
            img.paste(icon_img, (icon_x, icon_y), icon_img.convert('RGBA'))

            img.save(output_path, format="PNG")
            print(f"图像已保存至 {output_path}")

        try:
            if not exe_path.lower().endswith('.ico'):
                os.remove(icon_path)  # 仅在提取图标时删除临时文件
            print(f"\n {exe_path}\n")
        except PermissionError:
            print(f"无法删除临时图标文件: {icon_path}. 稍后再试.")
            time.sleep(1)
            os.remove(icon_path)

    except Exception as e:
        print(f"创建图像时发生异常: {exe_path}\n异常信息: {e}")


def generate_app_entry(lnk_file, index):
    # 判断 lnk_file 是否为 .url 文件
    if lnk_file.lower().endswith('.url'):
        entry = {
            "name": os.path.splitext(lnk_file)[0],  # 使用快捷方式文件名作为名称
            "output": "",
            "cmd": "",
            "exclude-global-prep-cmd": "false",
            "elevated": "false",
            "auto-detach": "true",
            "wait-all": "true",
            "exit-timeout": "5",
            "menu-cmd": "",
            "image-path": format_image_path_for_apps_json(f"output_image{index}.png"),
            "detached": [
                f"\"{os.path.abspath(lnk_file)}\""
            ]
        }
    else:
        # 为每个快捷方式生成对应的 app 条目
        entry = {
            "name": os.path.splitext(lnk_file)[0],  # 使用快捷方式文件名作为名称
            "output": "",
            "cmd": f"\"{os.path.abspath(lnk_file)}\"",
            "exclude-global-prep-cmd": "false",
            "elevated": "false",
            "auto-detach": "true",
            "wait-all": "true",
            "exit-timeout": "5",
            "menu-cmd": "",
            "image-path": format_image_path_for_apps_json(f"output_image{index}.png"),
        }
    return entry

def add_entries_to_apps_json(valid_lnk_files, apps_json, modified_target_paths,image_target_paths):
    
    # 为每个有效的快捷方式生成新的条目并添加到 apps 中
    for index, lnk_file in enumerate(valid_lnk_files):
        # 检查是否在 modified_target_paths 中标记为存在
        if any(target_path == lnk_file and is_existing for target_path, is_existing in modified_target_paths):
            print(f"跳过已存在的条目: {lnk_file}")
            continue  # 跳过已有条目的处理
        matching_image_entry = next((item for item in image_target_paths if item[0] == lnk_file), None)
        app_entry = generate_app_entry(lnk_file, matching_image_entry[1])
        if app_entry:  # 仅在 app_entry 不为 None时添加
            apps_json["apps"].append(app_entry)
            print(f"新加入: {lnk_file}")

def _normalize_path(path):
    return os.path.normcase(os.path.abspath(path))


def _extract_shortcut_paths_from_entry(entry):
    """Extract .lnk/.url paths from app entry cmd/detached fields."""
    paths = []

    cmd = entry.get("cmd")
    if isinstance(cmd, str):
        cmd_val = cmd.strip().strip('"')
        if cmd_val.lower().endswith((".lnk", ".url")):
            paths.append(cmd_val)
    elif isinstance(cmd, (list, tuple)):
        for item in cmd:
            if isinstance(item, str):
                cmd_val = item.strip().strip('"')
                if cmd_val.lower().endswith((".lnk", ".url")):
                    paths.append(cmd_val)

    detached = entry.get("detached")
    if isinstance(detached, (list, tuple)):
        for item in detached:
            if isinstance(item, str):
                detached_val = item.strip().strip('"')
                if detached_val.lower().endswith((".lnk", ".url")):
                    paths.append(detached_val)

    return paths


def remove_entries_with_output_image(apps_json, base_names):
    """
    删除由 QSAA 生成封面的孤立条目：
    - 仅处理 image-path 含 output_image / _SGDB / _library_600x900 的条目
    - 仅当该条目的快捷方式路径不在当前工作目录中时删除
    功能由 auto_delete_orphaned_entries 开关控制（默认关闭）。
    """
    global auto_delete_orphaned_entries, folder_selected

    if not auto_delete_orphaned_entries:
        return

    work_dir = folder_selected or ""
    if not work_dir:
        return
    work_dir = _normalize_path(work_dir)

    current_shortcut_paths = set()
    for name in base_names:
        if not isinstance(name, str) or not name:
            continue
        current_shortcut_paths.add(_normalize_path(os.path.join(work_dir, name)))

    entries_to_delete = []
    for entry in apps_json.get('apps', []):
        image_path = entry.get("image-path", "")
        is_qsaa_cover = (
            "output_image" in image_path or
            "_SGDB" in image_path or
            "_library_600x900" in image_path
        )
        if not is_qsaa_cover:
            continue

        shortcut_paths = _extract_shortcut_paths_from_entry(entry)
        if not shortcut_paths:
            continue

        normalized_entry_paths = {_normalize_path(p) for p in shortcut_paths}
        if normalized_entry_paths.isdisjoint(current_shortcut_paths):
            entries_to_delete.append(entry)

    if not entries_to_delete:
        return

    apps_json['apps'] = [
        entry for entry in apps_json['apps']
        if entry not in entries_to_delete
    ]
    print(f"已自动删除 {len(entries_to_delete)} 个不在当前工作目录的条目")

def get_url_files(include_hidden=False):
    # 获取当前工作目录下的所有 .url 文件
    url_files = glob.glob("*.url")
    valid_url_files = []
    
    for url in url_files:
        try:
            # 检查是否在隐藏列表中（当不需要包含隐藏文件时）
            if not include_hidden and url in hidden_files:
                continue
                
            target_path = get_url_target_path(url)
            if not target_path:
                # 没有找到任何路径信息，但仍然把该文件视为有效条目
                print(f"注意: {url} 未包含 IconFile 或 URL 字段，后续将以空目标处理")
            valid_url_files.append((url, target_path))
        except Exception as e:
            # 现在 get_url_target_path 应该不再抛出，不过保留捕获以防万一
            print(f"无法获取 {url} 的目标路径: {e}")
    
    print("找到的 .url 文件:")
    for idx, (url, target) in enumerate(valid_url_files):
        print(f"{idx+1}. {url}")
    return valid_url_files

def get_url_target_path(url_file):
    """Read a .url file and return a target path.

    The original implementation only looked for an "IconFile=" line and
    raised an exception if it wasn't found.  This causes benign URL shortcuts
    (for example, web links) with no explicit icon entry to be skipped during
    scanning.

    To improve robustness we:
    1. Prefer the path from "IconFile=" if present (this is most useful for
       shortcuts that point to executables).
    2. Otherwise fall back to the URL specified by "URL=" so that purely
       web shortcuts still return something useful.
    3. If neither field is present return an empty string instead of raising
       an exception; callers can choose how to handle the missing target.
    """
    icon_path = None
    url_path = None

    with open(url_file, 'r', encoding='utf-8') as f:
        for raw in f:
            line = raw.strip()
            if not line or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip().lower()
            value = value.strip()
            if key == "iconfile" and value:
                icon_path = value
                # we prefer icon path but continue reading in case a URL also
                # exists; we don't break immediately so we can gather both
            elif key == "url" and value:
                url_path = value

    if icon_path:
        return icon_path
    if url_path:
        return url_path

    # nothing useful found; return empty string rather than throwing so the
    # caller can still add the shortcut but may not be able to generate a cover
    return ""

def restart_service():
    """
    发送POST请求以重启服务
    """
    try:
        port = get_sunshine_web_port()
        response = requests.post(f'https://localhost:{port}/api/restart', verify=False, timeout=5)
        if response.status_code == 200:
            print("sunshine服务重启")
        else:
            print(f"sunshine服务重启")
    except requests.exceptions.RequestException as e:
        print(f"sunshine服务已重启")


def is_sunshine_installed():
    """判断 Sunshine 是否已安装（存在配置文件或 apps.json）"""
    try:
        return (os.path.isfile(os.path.join(APP_INSTALL_PATH, "config", "sunshine.conf"))
                or os.path.isfile(get_sunshine_apps_json_path()))
    except Exception:
        return False


def get_sunshine_web_port(default=47990):
    """从 sunshine.conf 读取 Web 管理端口"""
    conf_path = os.path.join(APP_INSTALL_PATH, "config", "sunshine.conf")
    try:
        if os.path.isfile(conf_path):
            with open(conf_path, "r", encoding="utf-8", errors="ignore") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    if key.strip() == "port":
                        return int(value.strip())
    except Exception as e:
        print(f"读取 sunshine.conf 端口失败: {e}")
    return default


def push_apps_to_sunshine(apps_json):
    """
    通过 Sunshine Web 管理 API（POST /api/apps）整体保存应用列表并触发刷新，
    避免写文件后必须重启 Sunshine。本机回环请求无需登录凭据。
    返回 (是否成功, 提示信息)。
    """
    apps_for_send = copy.deepcopy(apps_json)
    for entry in apps_for_send.get("apps", []):
        entry.pop("cover_bytes", None)

    payload = {"apps": apps_for_send.get("apps", []), "editApp": {}}
    port = get_sunshine_web_port()
    last_error = None
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:
        pass

    for scheme in ("https", "http"):
        url = f"{scheme}://127.0.0.1:{port}/api/apps"
        try:
            resp = requests.post(url, json=payload, timeout=5, verify=False)
        except Exception as e:
            last_error = str(e)
            continue
        if resp.status_code != 200:
            last_error = f"HTTP {resp.status_code}"
            continue
        try:
            data = resp.json()
        except Exception:
            data = {}
        if str(data.get("status", "true")).lower() == "false":
            return False, str(data.get("error") or "Sunshine 拒绝保存")
        return True, "已通过 API 应用更改"

    return False, last_error or "无法连接 Sunshine"


def set_sunshine_api_fallback(used):
    """记录新导入方式是否失败回退（仅在配置已加载时写盘，避免子进程覆盖用户配置）"""
    global sunshine_api_fallback_used
    if sunshine_api_fallback_used == bool(used):
        return
    sunshine_api_fallback_used = bool(used)
    try:
        if config.has_section('Settings'):
            save_config()
    except Exception as e:
        print(f"保存回退标记失败: {e}")

def find_unused_index(apps_json, image_target_paths):
    existing_indices = {int(entry["image-path"].split("output_image")[-1].split(".png")[0]) for entry in apps_json['apps'] if "output_image" in entry.get("image-path", "")}
    existing_indices = existing_indices.union({ima[1] for ima in image_target_paths})  # 使用 union 合并集合
    index = 0
    while index in existing_indices:
        index += 1
    return index

def get_sunshine_apps_json_path():
    return os.path.join(APP_INSTALL_PATH, "config", "apps.json")


def safe_path_exists(path):
    try:
        return os.path.exists(path)
    except OSError:
        return False


def notify_run_error(message):
    print(message)
    try:
        app = QtWidgets.QApplication.instance()
        if app:
            # 优先嵌入主窗口（若存在）
            mw = None
            for w in app.topLevelWidgets():
                if hasattr(w, 'confirm_card') and callable(getattr(w, 'confirm_card', None)):
                    mw = w
                    break
            if mw is not None:
                mw.confirm_card('critical', QtCore.QCoreApplication.translate('basic_def', '错误'), message)
            else:
                QtWidgets.QMessageBox.critical(None, QtCore.QCoreApplication.translate('basic_def', '错误'), message)
    except Exception:
        pass


def initialize():
    global folder_selected, lnkandurl_files, output_folder, apps_json_path, target_paths, lnk_files, url_files
    # 确保 folder_selected 已设置，避免 os.chdir('') 导致 OSError
    load_config()

    if not folder_selected:
        # 回退到默认的 appfolder（与 load_config 中的逻辑一致）
        folder_selected = os.path.realpath(os.path.join(os.path.dirname(sys.executable), "appfolder")).replace("\\", "/")
        print(f"工作目录 '{folder_selected}'")
        os.makedirs(folder_selected, exist_ok=True)

    # 获取当前目录下所有有效的 .lnk 和 .url 文件
    try:
        os.chdir(folder_selected)  # 设置为用户选择的目录
    except Exception as e:
        print(f"无法切换到工作目录 '{folder_selected}'：{e}")
        return False
    lnk_files = get_lnk_files()
    url_files = get_url_files()
    
    target_paths = [get_target_path_from_lnk(lnk) for lnk in lnk_files]
    target_paths += [url[1] for url in url_files]  # 添加 .url 文件的目标路径
    lnkandurl_files = lnk_files + [url[0] for url in url_files]

    output_folder = get_covers_dir()
    apps_json_path = get_sunshine_apps_json_path()
    print(f"该应用会使用《{output_folder}》文件夹来存放输出的图像\n修改以下文件《{apps_json_path}》来添加sunshine应用程序")
    return True

SGDB_API_BASE_URL = "https://www.steamgriddb.com/api/v2"
DEFAULT_SGDB_API_KEY = "1b378d4482f7088146d2f7e320139b74"


def _normalize_name_for_match(name):
    text = str(name or "").lower().strip()
    text = re.sub(r"[\W_]+", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def _collect_cover_search_terms(app_name, target_path, shortcut_file):
    terms = []
    seen = set()

    def _push(value):
        if not isinstance(value, str):
            return
        value = value.strip().strip('"').strip("'")
        if not value:
            return
        norm = _normalize_name_for_match(value)
        if not norm or norm in seen:
            return
        seen.add(norm)
        terms.append(value)

    # 1. 优先使用应用显示名
    _push(app_name)
    # 2. 再用快捷方式文件名
    if shortcut_file:
        _push(os.path.splitext(os.path.basename(shortcut_file))[0])

    cleaned_target = str(target_path or "").strip().strip('"')
    if cleaned_target:
        base = os.path.splitext(os.path.basename(cleaned_target))[0]
        parent = os.path.basename(os.path.dirname(cleaned_target))

        # 过滤掉过于泛泛的目录名，避免产生大量低质量候选
        generic_parents = {
            "bin", "game", "games", "steam", "program files",
            "program files (x86)", "common"
        }
        _push(base)
        if parent.lower() not in generic_parents:
            _push(parent)

    # 限制搜索关键词数量，减少请求次数并提升整体速度
    return terms[:3]


class ConfirmCard(QtWidgets.QFrame):
    """
    通用嵌入式确认/提示卡片：类似 QMessageBox.question/critical/information/warning，
    但以覆盖在父窗口中心的小卡片形式呈现，用于嵌入主窗口内。

    使用方式：
        card = ConfirmCard(parent_widget, 'question', '标题', '内容提示',
                           yes_text='是', no_text='否', default_yes=False)
        card.on_finished(lambda result: ...)  # result: True 点击了是，False 点击了否/B关闭
        card.show()
    或快捷函数：
        ConfirmCard.question(parent, '标题', '提示', on_result=fn)
        ConfirmCard.information(parent, '标题', '提示', on_closed=fn)
    """

    ICON_STYLES = {
        'question':    {'color': '#66ccff', 'label': '?'},
        'information': {'color': '#2E7D9B', 'label': 'i'},
        'warning':     {'color': '#e6a23c', 'label': '!'},
        'critical':    {'color': '#ff4d4f', 'label': '×'},
    }

    def __init__(self, parent, card_type='question', title='', message='',
                 yes_text=None, no_text=None, default_yes=False, on_finished=None):
        super().__init__(parent)
        self._card_type = card_type
        self._finished = False
        self._result = False
        self._callbacks = []
        if on_finished is not None:
            self._callbacks.append(on_finished)

        # 样式
        self.setObjectName('ConfirmCard')
        self.setFrameShape(QtWidgets.QFrame.StyledPanel)
        self.setStyleSheet(
            "QFrame#ConfirmCard {"
            "  background-color: #2b2b2b;"
            "  border: 2px solid %s;" % self.ICON_STYLES.get(card_type, {}).get('color', '#2E7D9B')
            + "  border-radius: 10px;"
            "}"
            "QLabel { color: #ffffff; background: transparent; }"
            "QLabel#ccTitle { font-weight: bold; font-size: 16px; }"
            "QLabel#ccIcon {"
            "  background: %s;" % self.ICON_STYLES.get(card_type, {}).get('color', '#2E7D9B')
            + "  color: white; border-radius: 20px; font-weight: bold; font-size: 22px;"
            "}"
            "QPushButton {"
            "  background-color: #2E7D9B;"
            "  color: white;"
            "  border: 2px solid transparent;"
            "  border-radius: 5px;"
            "  padding: 2px 6px;"
            "}"
            "QPushButton:hover { background-color: #245A71; }"
            "QPushButton:pressed { background-color: #1C4455; }"
            "QPushButton:focus {"
            "  background-color: #66ccff; color: #003344; border: 2px solid #ffffff;"
            "}"
            "QPushButton#ccCancel { background-color: #555555; }"
            "QPushButton#ccCancel:hover { background-color: #444444; }"
            "QPushButton#ccCancel:focus {"
            "  background-color: #66ccff; color: #003344; border: 2px solid #ffffff;"
            "}"
        )

        # 尺寸自适应：question 有双按钮略宽，information/单按钮略窄
        is_question = (card_type == 'question')
        self.setMinimumWidth(340 if is_question else 320)
        self.setMaximumWidth(520)

        # 外层布局
        outer = QtWidgets.QHBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)
        outer.setSpacing(14)

        # 左侧图标
        icon_label = QtWidgets.QLabel()
        icon_label.setObjectName('ccIcon')
        icon_label.setAlignment(QtCore.Qt.AlignCenter)
        icon_label.setFixedSize(40, 40)
        icon_label.setText(self.ICON_STYLES.get(card_type, {}).get('label', 'i'))
        outer.addWidget(icon_label, 0, QtCore.Qt.AlignTop)

        # 右侧内容
        right = QtWidgets.QVBoxLayout()
        right.setSpacing(10)

        if title:
            t = QtWidgets.QLabel(title)
            t.setObjectName('ccTitle')
            t.setWordWrap(True)
            right.addWidget(t)

        if message:
            m = QtWidgets.QLabel(message)
            m.setWordWrap(True)
            m.setStyleSheet('color: #dddddd;')
            right.addWidget(m)

        right.addStretch()

        # 按钮行
        btn_row = QtWidgets.QHBoxLayout()
        btn_row.addStretch()
        btn_row.setSpacing(10)

        if is_question:
            no_t = no_text if no_text is not None else QtCore.QCoreApplication.translate('ConfirmCard', '否')
            yes_t = yes_text if yes_text is not None else QtCore.QCoreApplication.translate('ConfirmCard', '是')
            self._no_btn = QtWidgets.QPushButton(no_t)
            self._no_btn.setObjectName('ccCancel')
            self._no_btn.setFixedSize(80, 34)
            self._no_btn.setFocusPolicy(QtCore.Qt.StrongFocus)
            self._no_btn.clicked.connect(lambda: self._finish(False))

            self._yes_btn = QtWidgets.QPushButton(yes_t)
            self._yes_btn.setFixedSize(80, 34)
            self._yes_btn.setFocusPolicy(QtCore.Qt.StrongFocus)
            self._yes_btn.clicked.connect(lambda: self._finish(True))
            btn_row.addWidget(self._no_btn)
            btn_row.addWidget(self._yes_btn)
            self._default_btn = self._yes_btn if default_yes else self._no_btn
        else:
            ok_t = yes_text if yes_text is not None else QtCore.QCoreApplication.translate('ConfirmCard', '确定')
            self._yes_btn = QtWidgets.QPushButton(ok_t)
            self._yes_btn.setFixedSize(100, 34)
            self._yes_btn.setFocusPolicy(QtCore.Qt.StrongFocus)
            self._yes_btn.clicked.connect(lambda: self._finish(True))
            self._no_btn = None
            btn_row.addWidget(self._yes_btn)
            self._default_btn = self._yes_btn

        right.addLayout(btn_row)
        outer.addLayout(right, 1)

        # 根据内容自适应高度
        self.adjustSize()
        # 固定尺寸避免抖动
        w = max(self.width(), self.minimumWidth())
        h = max(self.height(), 130 if is_question else 110)
        self.setFixedSize(w, h)

    # ---- 外部 API ----

    def on_finished(self, callback):
        if self._finished:
            callback(self._result)
            return
        self._callbacks.append(callback)

    def show(self):
        self._center()
        self.raise_()
        super().show()
        # 聚焦默认按钮
        if self._default_btn is not None:
            self._default_btn.setFocus()

    def close_card(self):
        """外部（手柄 B 键等）关闭卡片，视为取消。"""
        self._finish(False)

    # ---- 静态便捷方法 ----

    @staticmethod
    def question(parent, title, message, yes_text=None, no_text=None, default_yes=False, on_result=None):
        card = ConfirmCard(parent, 'question', title, message,
                           yes_text=yes_text, no_text=no_text, default_yes=default_yes,
                           on_finished=on_result)
        card.show()
        return card

    @staticmethod
    def information(parent, title, message, on_closed=None):
        card = ConfirmCard(parent, 'information', title, message, on_finished=lambda _r: on_closed() if on_closed else None)
        card.show()
        return card

    @staticmethod
    def warning(parent, title, message, on_closed=None):
        card = ConfirmCard(parent, 'warning', title, message, on_finished=lambda _r: on_closed() if on_closed else None)
        card.show()
        return card

    @staticmethod
    def critical(parent, title, message, on_closed=None):
        card = ConfirmCard(parent, 'critical', title, message, on_finished=lambda _r: on_closed() if on_closed else None)
        card.show()
        return card

    # ---- 内部 ----

    def _center(self):
        pw = self.parentWidget()
        if pw is None:
            return
        pw_rect = pw.rect() if hasattr(pw, 'rect') else QtCore.QRect(0, 0, pw.width(), pw.height())
        x = pw_rect.x() + (pw_rect.width() - self.width()) // 2
        y = pw_rect.y() + (pw_rect.height() - self.height()) // 2
        self.move(x, y)

    def _finish(self, result):
        if self._finished:
            return
        self._finished = True
        self._result = result
        callbacks, self._callbacks = list(self._callbacks), []
        try:
            for cb in callbacks:
                try:
                    cb(result)
                except Exception:
                    pass
        finally:
            self.hide()
            self.deleteLater()


class SteamGridDBApiClient:
    def __init__(self, api_key, timeout=(8, 20), use_system_proxy=False, proxy_url=""):
        self.base_url = SGDB_API_BASE_URL
        self.timeout = timeout
        self.session = requests.Session()
        # Avoid inheriting a broken OS/env proxy by default.
        self.session.trust_env = bool(use_system_proxy)
        if proxy_url:
            self.session.proxies.update({
                "http": proxy_url,
                "https": proxy_url
            })
        self.session.headers.update({
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": "Steam-ROM-Manager/2.5 (QSAA)"
        })
        self._search_cache = {}
        self._grids_cache = {}

    def _request(self, url, timeout=None):
        last_error = None
        request_timeout = timeout or self.timeout

        for attempt in range(3):
            try:
                response = self.session.get(url, timeout=request_timeout)
                response.raise_for_status()
                return response
            except requests.exceptions.ProxyError as e:
                last_error = e
                # First fallback: explicit proxy misconfigured -> clear it.
                if attempt == 0 and self.session.proxies:
                    self.session.proxies.clear()
                    continue
                # Second fallback: env proxy misconfigured -> bypass env.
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

        cache_key = _normalize_name_for_match(query)
        if cache_key in self._search_cache:
            return self._search_cache[cache_key]

        from urllib.parse import quote
        url = f"{self.base_url}/search/autocomplete/{quote(query)}"
        # 收紧超时时间，提升失败快速返回的体验
        response = self._request(url, timeout=(6, 18))
        payload = response.json() if response.content else {}
        data = payload.get("data") if isinstance(payload, dict) else []
        games = data if isinstance(data, list) else []
        self._search_cache[cache_key] = games
        return games

    def get_grids(self, game_id):
        if not game_id:
            return []

        gid = int(game_id)
        if gid in self._grids_cache:
            return self._grids_cache[gid]

        url = f"{self.base_url}/grids/game/{gid}?types=static&dimensions=600x900"
        response = self._request(url, timeout=(6, 20))
        payload = response.json() if response.content else {}
        data = payload.get("data") if isinstance(payload, dict) else []
        grids = data if isinstance(data, list) else []
        self._grids_cache[gid] = grids
        return grids


def _get_sgdb_api_key():
    env_key = os.environ.get("QSAA_SGDB_API_KEY") or os.environ.get("STEAMGRIDDB_API_KEY")
    if env_key and env_key.strip():
        return env_key.strip()

    try:
        cfg_key = config.get("Settings", "sgdb_api_key", fallback="").strip()
        if cfg_key:
            return cfg_key
    except Exception:
        pass

    return DEFAULT_SGDB_API_KEY


def _get_sgdb_network_options():
    # Default to direct connection to avoid broken system proxy variables.
    use_system_proxy = False
    explicit_proxy = ""

    env_use_system = os.environ.get("QSAA_SGDB_USE_SYSTEM_PROXY", "").strip().lower()
    if env_use_system in ("1", "true", "yes", "on"):
        use_system_proxy = True

    env_proxy = os.environ.get("QSAA_SGDB_PROXY", "").strip()
    if env_proxy:
        explicit_proxy = env_proxy

    return {
        "use_system_proxy": use_system_proxy,
        "proxy_url": explicit_proxy
    }


def _score_sgdb_candidate(query_name, app_name, candidate_name):
    from difflib import SequenceMatcher

    candidate_norm = _normalize_name_for_match(candidate_name)
    if not candidate_norm:
        return 0.0

    best = 0.0
    for source in (query_name, app_name):
        source_norm = _normalize_name_for_match(source)
        if not source_norm:
            continue

        if source_norm == candidate_norm:
            score = 1.0
        elif source_norm.startswith(candidate_norm) or candidate_norm.startswith(source_norm):
            score = 0.96
        else:
            score = SequenceMatcher(None, source_norm, candidate_norm).ratio()

        source_tokens = set(source_norm.split())
        candidate_tokens = set(candidate_norm.split())
        overlap = source_tokens.intersection(candidate_tokens)
        if overlap:
            score += min(0.08, 0.02 * len(overlap))

        if score > best:
            best = score

    return min(best, 1.0)


def _pick_best_sgdb_game(sgdb_client, app_name, target_path, shortcut_file):
    terms = _collect_cover_search_terms(app_name, target_path, shortcut_file)
    if not terms:
        return None

    best_game = None
    best_score = 0.0
    seen_game_ids = set()

    for term in terms:
        games = sgdb_client.search_game(term)
        if not games:
            continue

        # 限制每个关键字参与打分的候选数量，降低比对开销
        for rank, game in enumerate(games[:8]):
            if not isinstance(game, dict):
                continue
            game_id = game.get("id")
            if not game_id or game_id in seen_game_ids:
                continue
            seen_game_ids.add(game_id)

            score = _score_sgdb_candidate(term, app_name, game.get("name", ""))
            score -= rank * 0.01
            if score > best_score:
                best_score = score
                best_game = game

            # 当已经有较高匹配度时，提前结束当前关键字的遍历
            if best_score >= 0.97 and rank >= 3:
                break

        # 如果已经找到非常接近的结果，则不再尝试后续关键字
        if best_score >= 0.995:
            break

    return best_game


def _pick_best_sgdb_grid(grids):
    candidates = [g for g in grids if isinstance(g, dict) and (g.get("url") or g.get("thumb"))]
    if not candidates:
        return None

    target_ratio = 600.0 / 900.0

    def _sort_key(grid):
        width = int(grid.get("width") or 0)
        height = int(grid.get("height") or 0)
        if width > 0 and height > 0:
            ratio_penalty = abs((width / float(height)) - target_ratio)
        else:
            ratio_penalty = 1.0

        raw_score = grid.get("score")
        try:
            score_value = float(raw_score) if raw_score is not None else 0.0
        except (TypeError, ValueError):
            score_value = 0.0

        return (ratio_penalty, -score_value)

    candidates.sort(key=_sort_key)
    return candidates[0]


def _download_sgdb_cover_bytes(url, sgdb_client):
    if not url:
        return None

    # Use a separate session for CDN image download and do NOT send API Authorization header.
    image_session = requests.Session()
    image_session.trust_env = sgdb_client.session.trust_env
    if sgdb_client.session.proxies:
        image_session.proxies.update(sgdb_client.session.proxies)
    image_session.headers.update({
        "User-Agent": sgdb_client.session.headers.get("User-Agent", "QSAA"),
        "Accept": "image/*,*/*;q=0.8",
        "Referer": "https://www.steamgriddb.com/"
    })

    last_error = None
    raw_bytes = None
    for attempt in range(3):
        try:
            response = image_session.get(url, timeout=(8, 30))
            response.raise_for_status()
            raw_bytes = response.content
            break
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

    if raw_bytes is None:
        if last_error:
            raise last_error
        return None

    if not raw_bytes:
        return None

    try:
        with Image.open(BytesIO(raw_bytes)) as image:
            image = image.convert("RGB")
            if image.size != (600, 900):
                image = image.resize((600, 900), Image.LANCZOS)

            output = BytesIO()
            image.save(output, format="PNG")
            return output.getvalue()
    except Exception:
        png_bytes = ensure_cover_png_bytes(raw_bytes)
        return png_bytes if png_bytes else raw_bytes


def try_get_sgdb_cover_bytes_for_entry(app_name, target_path, shortcut_file, sgdb_client=None):
    """返回 (cover_bytes, sgdb_game_name)。未命中时 cover_bytes 为 None。"""
    api = sgdb_client
    if api is None:
        api_key = _get_sgdb_api_key()
        if not api_key:
            return None, None
        net_options = _get_sgdb_network_options()
        api = SteamGridDBApiClient(
            api_key,
            use_system_proxy=net_options["use_system_proxy"],
            proxy_url=net_options["proxy_url"]
        )

    best_game = _pick_best_sgdb_game(api, app_name, target_path, shortcut_file)
    if not best_game:
        return None, None

    game_id = best_game.get("id")
    grids = api.get_grids(game_id)
    best_grid = _pick_best_sgdb_grid(grids)
    if not best_grid:
        return None, None

    sgdb_game_name = best_game.get("name")
    candidate_urls = [best_grid.get("url"), best_grid.get("thumb")]
    tried = set()
    for cover_url in candidate_urls:
        if not cover_url or cover_url in tried:
            continue
        tried.add(cover_url)
        try:
            cover_bytes = _download_sgdb_cover_bytes(cover_url, api)
            if cover_bytes:
                return cover_bytes, sgdb_game_name
        except requests.HTTPError as e:
            status = e.response.status_code if getattr(e, "response", None) is not None else None
            print(f"SGDB 资源下载失败 ({status}) {app_name}: {e}")
            continue
        except Exception as e:
            print(f"SGDB 资源下载异常 {app_name}: {e}")
            continue

    return None, None


def generate_covers_for_entries(pending_entries, output_folder, progress_callback=None, cover_ready_callback=None, cancel_event=None, cancel_sgdb_event=None):
    """
    根据待添加条目的 exe / 图标，生成封面图片（内存模式）。
    优先级：Steam 本地封面 -> SGDB 自动匹配封面 -> 图标生成封面。

    progress_callback(payload): optional callable for progress updates.
    cover_ready_callback(entry, source): optional callable when one entry gets cover bytes.
    cancel_event: threading.Event instance; if set, generation should stop as soon as possible.
    cancel_sgdb_event: threading.Event instance; if set, SGDB phase is skipped but icon fallback continues.
    """
    from concurrent.futures import ThreadPoolExecutor, FIRST_COMPLETED, wait as _wait_futures

    image_target_paths = []
    need_choose_cover_names = []

    total_count = len(pending_entries)
    done_count = 0
    success_count = 0
    steam_hits = 0
    sgdb_hits = 0
    icon_hits = 0
    failed_count = 0

    def _emit(stage, app_name=None, message=None):
        if not progress_callback:
            return
        payload = {
            "stage": stage,
            "app_name": app_name,
            "message": message or "",
            "done": done_count,
            "total": total_count,
            "success": success_count,
            "steam": steam_hits,
            "sgdb": sgdb_hits,
            "icon": icon_hits,
            "failed": failed_count,
        }
        try:
            progress_callback(payload)
        except Exception:
            pass

    def _mark_done(entry, source, ok):
        nonlocal done_count, success_count, steam_hits, sgdb_hits, icon_hits, failed_count

        done_count += 1
        if ok:
            success_count += 1
            if source == "steam":
                steam_hits += 1
            elif source == "sgdb":
                sgdb_hits += 1
            elif source == "icon":
                icon_hits += 1
            if cover_ready_callback:
                try:
                    cover_ready_callback(entry, source)
                except Exception:
                    pass
        else:
            failed_count += 1

    sgdb_api_key = _get_sgdb_api_key()
    sgdb_enabled = bool(sgdb_api_key)
    net_options = None

    if sgdb_enabled:
        try:
            net_options = _get_sgdb_network_options()
            net_mode = net_options["proxy_url"] or ("system-proxy" if net_options["use_system_proxy"] else "direct")
            print(f"SGDB 网络模式: {net_mode}")
            _emit("init", message=f"SGDB network mode: {net_mode}")
        except Exception as e:
            sgdb_enabled = False
            print(f"SGDB 初始化失败，回退图标封面: {e}")
            _emit("init_error", message=f"SGDB init failed: {e}")
    else:
        _emit("init", message="SGDB disabled, icon fallback only")

    print("--------------------生成封面--------------------")
    sgdb_candidates = []

    # helper to quit early if cancellation requested
    def _check_cancel():
        if cancel_event and cancel_event.is_set():
            print("Cover generation cancelled")
            _emit("cancelled", message="Cancelled by user")
            return True
        return False

    # 先做快速本地命中（Steam 本地封面）
    for idx, entry in enumerate(pending_entries, start=1):
        if _check_cancel():
            return image_target_paths, need_choose_cover_names

        app_name = entry["app_name"]
        shortcut_file = entry["shortcut_file"]
        image_index = entry["image_index"]

        image_target_paths.append((shortcut_file, image_index))
        entry["image-path"] = f"output_image{image_index}.png"

        _emit("local_check", app_name=app_name, message=f"Checking local cover ({idx}/{total_count})")
        steam_cover_bytes = try_get_steam_cover_bytes_for_shortcut(app_name, shortcut_file)
        if steam_cover_bytes:
            entry["cover_bytes"] = steam_cover_bytes
            print(f"已为 Steam 游戏 {app_name} 准备内存封面")
            _mark_done(entry, "steam", True)
            _emit("item_done", app_name=app_name, message="Steam local cover found")
            continue

        if sgdb_enabled:
            sgdb_candidates.append(entry)

    # 并发执行 SGDB 检索与下载
    # cancel_sgdb_event: 仅取消 SGDB 阶段，不影响后续图标兜底
    if cancel_sgdb_event and cancel_sgdb_event.is_set():
        sgdb_enabled = False
        _emit("sgdb_cancelled", message="SGDB phase cancelled by user, fallback to icon")
    if sgdb_enabled and sgdb_candidates and net_options is not None:
        max_workers = min(8, len(sgdb_candidates))
        env_workers = os.environ.get("QSAA_SGDB_WORKERS", "").strip()
        if env_workers:
            try:
                parsed = int(env_workers)
                if parsed > 0:
                    max_workers = min(max_workers, parsed)
            except ValueError:
                pass

        print(f"SGDB 并发线程数: {max_workers}")
        _emit("sgdb_start", message=f"Searching SGDB for {len(sgdb_candidates)} apps with {max_workers} workers")
        thread_local = threading.local()

        def _get_thread_client():
            client = getattr(thread_local, "sgdb_client", None)
            if client is None:
                client = SteamGridDBApiClient(
                    sgdb_api_key,
                    use_system_proxy=net_options["use_system_proxy"],
                    proxy_url=net_options["proxy_url"]
                )
                thread_local.sgdb_client = client
            return client

        def _fetch_sgdb_cover(entry):
            # allow individual tasks to abort early
            if cancel_event and cancel_event.is_set():
                return entry, None, None
            # SGDB 阶段单独取消：跳过实际请求
            if cancel_sgdb_event and cancel_sgdb_event.is_set():
                return entry, None, None
            client = _get_thread_client()
            cover_bytes, sgdb_game_name = try_get_sgdb_cover_bytes_for_entry(
                app_name=entry["app_name"],
                target_path=entry["target_path"],
                shortcut_file=entry["shortcut_file"],
                sgdb_client=client
            )
            return entry, cover_bytes, sgdb_game_name

        executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="sgdb")
        future_map = {executor.submit(_fetch_sgdb_cover, entry): entry for entry in sgdb_candidates}
        phase_stopped = False
        try:
            pending_futures = set(future_map.keys())
            while pending_futures:
                # 每 0.2s 醒一次检查取消标志，避免 as_completed 阻塞到在途请求超时才响应
                done_futures, pending_futures = _wait_futures(
                    pending_futures, timeout=0.2, return_when=FIRST_COMPLETED
                )
                if _check_cancel():
                    phase_stopped = True
                    break
                # SGDB 阶段被取消：停止等待剩余结果，跳到图标兜底
                if cancel_sgdb_event and cancel_sgdb_event.is_set():
                    _emit("sgdb_cancelled", message="SGDB phase cancelled, switching to icon fallback")
                    phase_stopped = True
                    break
                for future in done_futures:
                    entry = future_map[future]
                    app_name = entry["app_name"]
                    try:
                        _, sgdb_cover_bytes, sgdb_game_name = future.result()
                        if sgdb_cover_bytes:
                            entry["cover_bytes"] = sgdb_cover_bytes
                            # 根据 apply_sgdb_name 配置决定是否用 SGDB 游戏名称覆盖本地名称
                            if apply_sgdb_name and sgdb_game_name:
                                entry["app_name"] = sgdb_game_name
                            _mark_done(entry, "sgdb", True)
                            print(f"已从 SGDB 自动匹配封面: {app_name}")
                            _emit("item_done", app_name=app_name, message="SGDB cover downloaded")
                        else:
                            _emit("sgdb_miss", app_name=app_name, message="No SGDB match, fallback to icon")
                    except requests.RequestException as e:
                        print(f"SGDB 请求失败 {app_name}: {e}")
                        _emit("sgdb_error", app_name=app_name, message=f"SGDB request failed: {e}")
                    except Exception as e:
                        print(f"SGDB 匹配失败 {app_name}: {e}")
                        _emit("sgdb_error", app_name=app_name, message=f"SGDB matching failed: {e}")
        finally:
            if phase_stopped:
                # 未开始的任务直接取消；在途请求不再等待，立刻进入图标兜底
                for future in future_map:
                    future.cancel()
                executor.shutdown(wait=False)
            else:
                executor.shutdown(wait=True)

    # 兜底：剩余未命中的条目使用图标生成封面（保持串行，避免图标临时文件冲突）
    for entry in pending_entries:
        if _check_cancel():
            break
        if entry.get("cover_bytes"):
            continue

        app_name = entry["app_name"]
        target_path = entry["target_path"]
        image_index = entry["image_index"]

        _emit("icon_generating", app_name=app_name, message="Generating icon fallback cover")
        cover_buffer = BytesIO()
        create_image_with_icon(target_path, cover_buffer, image_index)
        cover_bytes = cover_buffer.getvalue()
        if cover_bytes:
            entry["cover_bytes"] = cover_bytes
            _mark_done(entry, "icon", True)
        else:
            _mark_done(entry, "icon", False)

        print(f"已生成封面 {app_name}")
        need_choose_cover_names.append(app_name)
        _emit("item_done", app_name=app_name, message="Icon fallback finished")

    _emit("finished", message="Cover generation completed")
    return image_target_paths, need_choose_cover_names


def runtomain():
    """
    扫描工作目录中的 .lnk / .url，通过 main window 显示确认窗口供用户选择要写入 Sunshine 的应用。
    在窗口显示期间后台异步生成封面，确认后写入 apps.json，并优先通过 Sunshine API 应用更改（失败时回退重启）。
    """
    global folder_selected, close_after_completion, pseudo_sorting_enabled, lnkandurl_files

    if not initialize():
        notify_run_error(f"无法切换到工作目录，请检查设置中的工作路径是否有效。\n\n路径: {folder_selected or '(未设置)'}")
        return

    # Sunshine covers 目录在确认添加时由提权进程创建，run 阶段无需预创建
    apps_json = load_apps_json(apps_json_path)

    # 获取 main window 实例
    app = QtWidgets.QApplication.instance()
    if app is None:
        return
    
    main_window = app.activeWindow()
    if main_window is None or not hasattr(main_window, 'show_confirm_add_window'):
        # 如果没有找到 main window，使用旧的对话框方式
        return _runtomain_legacy(apps_json)

    # 收集已有条目的名称（不含扩展名）用于去重
    existing_names = set()
    for entry in apps_json.get('apps', []):
        cmd = entry.get('cmd')
        if isinstance(cmd, str):
            cmd_str = cmd.strip('"')
            if cmd_str:
                existing_names.add(os.path.splitext(os.path.basename(cmd_str))[0])
        elif isinstance(cmd, (list, tuple)) and cmd:
            for item in cmd:
                if isinstance(item, str) and item:
                    item_str = item.strip('"')
                    existing_names.add(os.path.splitext(os.path.basename(item_str))[0])
                    break

        detached_list = entry.get('detached')
        if isinstance(detached_list, (list, tuple)):
            for detached_item in detached_list:
                if isinstance(detached_item, str) and detached_item:
                    di = detached_item.strip('"')
                    existing_names.add(os.path.splitext(os.path.basename(di))[0])

    # 删除孤立条目
    remove_entries_with_output_image(apps_json, lnkandurl_files)

    # 构造待添加的快捷方式列表（不写入 apps.json，只做预览）
    pending_entries = []

    # 加载忽略列表
    import json
    ignored_apps_str = config.get('Settings', 'ignored_apps', fallback='[]')
    try:
        ignored_apps = json.loads(ignored_apps_str)
    except json.JSONDecodeError:
        ignored_apps = []
    ignored_paths = [app.get('path') for app in ignored_apps]

    # 当前目录下的 .lnk
    for lnk in lnk_files:
        base_name = os.path.splitext(lnk)[0]
        if base_name in existing_names:
            continue
        try:
            target_path = get_target_path_from_lnk(lnk)
        except Exception as e:
            print(f"获取 {lnk} 目标路径失败: {e}")
            continue
        
        # 检查是否在忽略列表中
        if target_path in ignored_paths:
            print(f"跳过被忽略的应用: {base_name} ({target_path})")
            continue
            
        image_index = find_unused_index(apps_json, [])
        pending_entries.append({
            "app_name": base_name,
            "shortcut_file": lnk,
            "target_path": target_path,
            "image_index": image_index,
            "selected": True,
        })

    # .url 文件
    for url_file, target_path in url_files:
        base_name = os.path.splitext(url_file)[0]
        if base_name in existing_names:
            continue
        
        # 检查是否在忽略列表中
        if target_path in ignored_paths:
            print(f"跳过被忽略的应用: {base_name} ({target_path})")
            continue
            
        image_index = find_unused_index(apps_json, [])
        pending_entries.append({
            "app_name": base_name,
            "shortcut_file": url_file,
            "target_path": target_path,
            "image_index": image_index,
            "selected": True,
        })

    # 重新分配唯一的image_index以避免重复
    used_indices = set()
    for entry in pending_entries:
        image_index = find_unused_index(apps_json, [(None, idx) for idx in used_indices])
        entry["image_index"] = image_index
        used_indices.add(image_index)

    if not pending_entries:
        # 模拟一个错误，使用stderr输出以触发错误通知
        import sys
        error_message = "没有检测到需要添加的新应用。"
        print(f"{error_message}", file=sys.stderr)
        return
    
    # 通过 main window 显示确认窗口
    # 延迟导入以避免循环导入
    try:
        from confirm_add_window import ConfirmAddWindow
    except ImportError:
        ConfirmAddWindow = None
    
    if ConfirmAddWindow is None:
        return
    
    # 获取主窗口实例并显示确认窗口
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance()
    if app:
        main_window = None
        for widget in app.topLevelWidgets():
            if hasattr(widget, 'show_confirm_add_window'):
                main_window = widget
                break
        
        if main_window:
            main_window.show_confirm_add_window(
                pending_entries=pending_entries,
                apps_json=apps_json,
                apps_json_path=apps_json_path,
                output_folder=output_folder,
                pseudo_sorting_enabled=pseudo_sorting_enabled,
                close_after_completion=close_after_completion
            )


def _process_confirm_add_entries(selected_entries, apps_json, apps_json_path):
    """处理确认添加的条目，将其写入 apps.json。内存封面通过管理员进程写入目标目录。"""
    global pseudo_sorting_enabled, close_after_completion, restart_sunshine_after_add

    # 将选中的条目写入 apps.json（封面由 save_apps_json 通过提升权限统一写入）
    new_entries = []
    for entry in selected_entries:
        shortcut_file = entry["shortcut_file"]
        image_index = entry["image_index"]
        app_entry = generate_app_entry(shortcut_file, image_index)
        if app_entry:
            display_name = (entry.get("app_name") or "").strip()
            if display_name:
                app_entry["name"] = display_name

            custom_image_path = entry.get("image-path")
            if custom_image_path:
                app_entry["image-path"] = format_image_path_for_apps_json(custom_image_path)

            cover_bytes = entry.get("cover_bytes")
            if cover_bytes:
                app_entry["cover_bytes"] = cover_bytes

            new_entries.append(app_entry)
            print(f"新加入: {shortcut_file}")

    # 新游戏追加到 apps 列表末尾
    if new_entries:
        apps_json["apps"].extend(new_entries)

    # 如果启用了伪排序，更新名称前缀
    if pseudo_sorting_enabled:
        for idx, entry in enumerate(apps_json["apps"]):
            entry["name"] = re.sub(r'^\d{2} ', '', entry["name"])
            entry["name"] = f"{idx:02d} {entry['name']}"
        print("已添加伪排序标志")

    api_applied = save_apps_json(apps_json, apps_json_path)

    # 新方式失败时才回退到旧方式（重启 Sunshine 使其重新读取 apps.json）
    if not api_applied and restart_sunshine_after_add and is_sunshine_installed():
        restart_service()

    if close_after_completion:
        os._exit(0)

def _runtomain_legacy(apps_json):
    """旧的对话框方式（当没有 main window 时使用）"""
    global folder_selected, close_after_completion, pseudo_sorting_enabled, lnkandurl_files
    print("使用旧的对话框方式")
    return


def get_steam_base_dir():
    """
    获取Steam的安装目录
    返回: str - Steam安装路径，如果未找到则返回None
    """
    try:
        # 打开Steam的注册表键
        hkey = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam")
        
        # 获取SteamPath值
        steam_path = winreg.QueryValueEx(hkey, "SteamPath")[0]
        winreg.CloseKey(hkey)
        
        # 确保路径存在
        if os.path.exists(steam_path):
            return steam_path
            
    except WindowsError:
        return None
        
    return None
def generate_steamapp(app_id):
    # 检查图片文件是否存在
    steam_base_dir = get_steam_base_dir()
    image_path = f"{steam_base_dir}/appcache/librarycache/{app_id}_library_600x900.jpg"
    if not os.path.exists(image_path):
        image_path = f"{steam_base_dir}/appcache/librarycache/{app_id}_library_600x900_schinese.jpg"
        if not os.path.exists(image_path):
            return None  # 如果图片文件不存在，则返回None
    return image_path
# ========== 新增：为steam游戏快捷方式优先设置封面 ==========
def try_get_steam_cover_bytes_for_shortcut(app_name, target_path):
    """Return steam cover image bytes for shortcut if available, else None."""
    import re
    steamid = None
    try:
        if target_path.lower().endswith('.url') and os.path.exists(target_path):
            with open(target_path, 'r', encoding='utf-8') as f:
                for line in f:
                    if line.startswith("URL=") and "steam://rungameid/" in line:
                        m = re.search(r'steam://rungameid/(\d+)', line)
                        if m:
                            steamid = m.group(1)
                            break
    except Exception as e:
        print(f"检查steam快捷方式失败: {e}")
        return None

    if not steamid:
        return None

    steam_base_dir = get_steam_base_dir()
    if not steam_base_dir:
        return None

    image_path = f"{steam_base_dir}/appcache/librarycache/{steamid}/library_600x900.jpg"
    if not os.path.exists(image_path):
        image_path = f"{steam_base_dir}/appcache/librarycache/{steamid}/library_600x900_schinese.jpg"

    # 如果以上路径都不存在，尝试在 steamid 目录中搜索任何包含 library_600x900 的文件（例如子文件夹内名称为 library_600x900_schinese.jpg 的情况）
    if not os.path.exists(image_path):
        scan_dir = os.path.join(steam_base_dir, "appcache", "librarycache", steamid)
        if os.path.isdir(scan_dir):
            for root, dirs, files in os.walk(scan_dir):
                for fname in files:
                    if "library_600x900" in fname and fname.lower().endswith(".jpg"):
                        image_path = os.path.join(root, fname)
                        break
                if os.path.exists(image_path):
                    break

    # 仍无法找到时，继续尝试旧版的 library_capsule.jpg 查找逻辑
    if not os.path.exists(image_path):
        subdir = os.path.join(steam_base_dir, "appcache", "librarycache", steamid)
        if os.path.isdir(subdir):
            # 查找所有子文件夹下的 library_capsule.jpg
            for root, dirs, files in os.walk(subdir):
                if "library_capsule.jpg" in files:
                    image_path = os.path.join(root, "library_capsule.jpg")
                    break
            else:
                return None
        else:
            return None

    try:
        with open(image_path, 'rb') as f:
            return f.read()
    except Exception as e:
        print(f"读取Steam封面失败: {e}")
        return None
