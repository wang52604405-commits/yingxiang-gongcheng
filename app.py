import csv
import copy
from collections import OrderedDict
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, jsonify, redirect, render_template, request, send_file, send_from_directory, session
from werkzeug.datastructures import FileStorage
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

import licensing
import cloud_client
import mobile_sync
import tamper_guard
import tls_compat
import watermark_ocr
import municipal_export
import municipal_rules
import highway_rules
import professional_templates
from server import mobile_recognition

try:
    from openpyxl import load_workbook
except ImportError:  # pragma: no cover - handled at runtime with a clear message
    load_workbook = None

try:
    import xlrd
except ImportError:  # pragma: no cover - handled at runtime with a clear message
    xlrd = None


BASE_DIR = Path(__file__).resolve().parent
APP_DISPLAY_NAME = "工程影像管理平台"
SETUP_CONFIG_PATH = BASE_DIR / "album_config.json"
PORTABLE_DATA_DIR = BASE_DIR / "data"
DEFAULT_USER_DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "工程影像管理平台" / "data"
DATA_DIR = Path(os.environ.get("ALBUM_DATA_DIR", str(DEFAULT_USER_DATA_DIR))).expanduser()
ALBUMS_DIR = DATA_DIR / "albums"
USERS_PATH = DATA_DIR / "users.json"
OTHER_IMAGES_PATH = DATA_DIR / "other_images.json"
PROJECT_INFO_PATH = DATA_DIR / "project_info.json"
ENGINEERING_PROJECTS_PATH = DATA_DIR / "engineering_projects.json"
SHARE_POINTS_PATH = DATA_DIR / "share_points.json"
NUMBERING_RULES_PATH = DATA_DIR / "numbering_rules.json"
ENGINEERING_SETTINGS_PATH = DATA_DIR / "engineering_settings.json"
CLOUD_THUMB_CACHE_DIR = DATA_DIR / "cloud_thumbs"
OTHER_IMAGES_TEMPLATE_DIR = Path(os.environ.get("ALBUM_OTHER_IMAGES_TEMPLATE_DIR", r"E:\龙泉缓洪工程施工照片")).expanduser()
LEGACY_ALBUMS_DIR = BASE_DIR / "albums"
LEGACY_USERS_PATH = BASE_DIR / "users.json"
# 历史工程删除口令黑名单只保留不可逆指纹，仓库里不再存放明文。
LEGACY_DELETE_SAFETY_PASSWORD_SHA256 = "332c00d373a835412ac28763b0e8f274d8e76132ad759822f8546b0cf1fba4a9"
DEFAULT_ENGINEERING_PROJECT_ID = "default"
OTHER_IMAGE_MARKER = "_other_image"
SHARE_POINTS_PER_PERSON = 5
SHARE_POINTS_REDEEM_THRESHOLD = 30
SHARE_POINTS_DAILY_LIMIT = 6
LIFETIME_LICENSE_PRICE = 399
DEFAULT_PROJECT_TABLE = Path("")
PROJECT_TEMPLATE_XLSX_PATH = BASE_DIR / "assets" / "project_template.xlsx"
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}
PHOTO_CATEGORIES = {"construction", "supervision"}
PHOTO_CATEGORY_LABELS = {
    "construction": "施工单元影像",
    "supervision": "监理单元影像",
}
PHOTO_ORIENTATIONS = {"landscape", "portrait"}
PHOTO_ORIENTATION_LABELS = {
    "landscape": "横版",
    "portrait": "竖版",
}


def normalize_photo_rotation(value):
    try:
        rotation = int(value or 0)
    except (TypeError, ValueError):
        rotation = 0
    return rotation if rotation in {0, 90, 180, 270} else 0


def normalize_print_photo_size(value):
    try:
        size = float(value or 0)
    except (TypeError, ValueError):
        return 0
    if size <= 0:
        return 0
    return round(max(1, min(30, size)), 2)


def detect_photo_orientation(path):
    """不借助 AI，直接读图片像素判断方向：按 EXIF 摆正后，高>宽为竖版，否则横版。"""
    try:
        from PIL import Image, ImageOps

        with Image.open(path) as img:
            img = ImageOps.exif_transpose(img)
            width, height = img.size
        return "portrait" if height > width else "landscape"
    except Exception:
        return ""


def photo_exif_date(path):
    """从照片 EXIF 读拍摄时间，返回 YYYY-MM-DD 或空串。"""
    try:
        from PIL import Image

        with Image.open(path) as img:
            exif = img.getexif()
            raw = exif.get(0x9003) or exif.get(0x0132) or ""
        m = re.search(r"(20\d{2})[:\-/](\d{1,2})[:\-/](\d{1,2})", str(raw))
        if m:
            return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    except Exception:
        pass
    return ""


DEFAULT_NUMBERING_RULES = {
    "construction": {
        "template": "{code}-SY{seq}",
        "unit_template": "{unit_code}-SY{seq}",
        "process_template": "{unit_code}-{process_code}-SY{seq}",
        "start": 1,
        "digits": 3,
        "label": "施工单元影像",
    },
    "supervision": {
        "template": "{code}-JY{seq}",
        "unit_template": "{unit_code}-JY{seq}",
        "process_template": "{unit_code}-{process_code}-JY{seq}",
        "start": 1,
        "digits": 3,
        "label": "监理单元影像",
    },
}
DEFAULT_ENGINEERING_SETTINGS = {
    "numbering_mode": "custom",
    "process_prefix": "",
    "process_digits": 3,
    "unit_order_digits": 3,
    "print_layout": "landscape",
    "print_page_size": 4,
    "print_single_alignment": "center",
    "print_photo_preset": "5inch",
    "print_photo_width_cm": 12.7,
    "print_photo_height_cm": 8.9,
    "print_caption_font_size": 10.0,
    "print_caption_position": "bottom",
    "print_slip_side": "right",
    "print_caption_mode": "inline",
    "print_auto_fill": True,
    "print_caption_size_mm": 7.5,
    "print_margin_top_mm": 20.0,
    "print_margin_right_mm": 20.0,
    "print_margin_bottom_mm": 20.0,
    "print_margin_left_mm": 20.0,
    "print_horizontal_gap_mm": 2.0,
    "print_vertical_gap_mm": 2.0,
    "print_image_fit": "contain",
    "print_show_page_title": True,
    "print_caption_fields": ["title", "id", "part_name", "photo_date", "photographer"],
    "last_print_settings": {},
    "last_print_job": {},
    "watermark_ocr_enabled": True,
    "photo_detail_fields": [
        {"label": "编号", "source": "id", "value": ""},
        {"label": "题名", "source": "title", "value": ""},
        {"label": "施工部位", "source": "project_name", "value": ""},
        {"label": "桩号", "source": "custom", "value": ""},
        {"label": "简要描述", "source": "description", "value": ""},
        {"label": "摄影者", "source": "photographer", "value": ""},
        {"label": "拍摄时间", "source": "photo_date", "value": ""},
    ],
    "numbering_rules": DEFAULT_NUMBERING_RULES,
}
NUMBERING_POLICY_VERSION = 2
EXCEL_EXTENSIONS = {".xlsx", ".xlsm"}
LEGACY_EXCEL_EXTENSIONS = {".xls"}
PROJECT_IMPORT_EXTENSIONS = EXCEL_EXTENSIONS | {".csv"}
PROJECT_IMPORT_EXTENSIONS |= LEGACY_EXCEL_EXTENSIONS
PROJECT_TEMPLATE_HEADERS = [
    "合同工程名称",
    "单位工程名称",
    "单位工程编码",
    "分部工程名称",
    "分部工程编码",
    "单元工程名称",
    "单元工程编码",
    "关键词",
]
PROJECT_TEMPLATE_ROWS = [
    ["示例工程", "单位工程一", "GC-001", "分部工程一", "GC-001-01", "单元工程一", "GC-001-01-001", ""],
    ["示例工程", "单位工程一", "GC-001", "分部工程一", "GC-001-01", "单元工程二", "GC-001-01-002", ""],
    ["示例工程", "单位工程二", "GC-002", "分部工程一", "GC-002-01", "单元工程三", "GC-002-01-001", ""],
]


def default_standard_unit_rules():
    process = "process"
    unit = "unit"
    return [
        {"keywords": ["水泥土搅拌桩防渗墙"], "standard_unit_name": "水泥土搅拌防渗墙单元工程", "division_type": unit, "processes": []},
        {"keywords": ["水泥土搅拌桩"], "standard_unit_name": "水泥土搅拌桩法复合地基处理单元工程", "division_type": process, "processes": ["水泥土搅拌桩", "褥垫层"]},
        {"keywords": ["混凝土防渗墙", "防渗墙"], "standard_unit_name": "混凝土防渗墙单元工程", "division_type": process, "processes": ["混凝土防渗墙造孔", "混凝土防渗墙清孔", "混凝土防渗墙钢筋笼制作与安装", "混凝土浇筑"]},
        {"keywords": ["灌注桩"], "standard_unit_name": "钻孔灌注桩单元工程", "division_type": process, "processes": ["钻孔灌注桩钻孔", "钢筋笼制作与安装", "混凝土浇筑"]},
        {"keywords": ["预制桩"], "standard_unit_name": "钢筋混凝土预制桩单元工程", "division_type": unit, "processes": []},
        {"keywords": ["岸坡开挖"], "standard_unit_name": "土质岸坡开挖单元工程", "division_type": unit, "processes": []},
        {"keywords": ["土方开挖", "基坑开挖", "开挖"], "standard_unit_name": "土质地基开挖单元工程", "division_type": unit, "processes": []},
        {"keywords": ["石方开挖", "岩石开挖"], "standard_unit_name": "岩石地基开挖单元工程", "division_type": unit, "processes": []},
        {"keywords": ["堤基清理", "基础清理"], "standard_unit_name": "陆地基础清理和处理单元工程", "division_type": unit, "processes": []},
        {"keywords": ["堤身填筑", "土方填筑", "土料填筑", "土方回填", "回填"], "standard_unit_name": "土料填筑单元工程", "division_type": unit, "processes": []},
        {"keywords": ["土料吹填", "吹填"], "standard_unit_name": "土料吹填单元工程", "division_type": process, "processes": ["围堰修筑", "土料吹填"]},
        {"keywords": ["碎石垫层", "砂垫层", "粗砂碎石垫层", "砂砾垫层", "卵石垫层"], "standard_unit_name": "碎石或卵石与砂垫层单元工程", "division_type": unit, "processes": []},
        {"keywords": ["土工膜"], "standard_unit_name": "土工膜防渗单元工程", "division_type": process, "processes": ["下垫层", "土工膜铺设与回填"]},
        {"keywords": ["土工布", "土工织物铺设"], "standard_unit_name": "土工织物铺设单元工程", "division_type": unit, "processes": []},
        {"keywords": ["格宾石笼", "格网石笼"], "standard_unit_name": "格网石笼生态防护单元工程", "division_type": unit, "processes": []},
        {"keywords": ["石笼护坡"], "standard_unit_name": "石笼护坡单元工程", "division_type": unit, "processes": []},
        {"keywords": ["干砌石护坡", "干砌石"], "standard_unit_name": "干砌石护坡单元工程", "division_type": unit, "processes": []},
        {"keywords": ["浆砌石护坡", "浆砌石", "浆砌预制块"], "standard_unit_name": "浆砌石或浆砌预制块护坡单元工程", "division_type": unit, "processes": []},
        {"keywords": ["护脚", "防冲体抛投", "抛石"], "standard_unit_name": "护脚工程单元工程", "division_type": process, "processes": ["散抛石防冲体制备", "石笼防冲体制备", "预制块防冲体制备", "土工袋或土工包防冲体制备", "柴枕防冲体制备", "防冲体抛投"]},
        {"keywords": ["排水沟"], "standard_unit_name": "现浇混凝土排水沟单元工程", "division_type": unit, "processes": []},
        {"keywords": ["止水"], "standard_unit_name": "面板表面止水单元工程", "division_type": unit, "processes": []},
        {"keywords": ["预制构件安装", "T梁安装"], "standard_unit_name": "混凝土预制构件安装单元工程", "division_type": unit, "processes": []},
        {"keywords": ["普通混凝土", "钢筋混凝土", "混凝土垫层", "混凝土护底", "混凝土底板", "混凝土墙身", "混凝土中墩", "混凝土边墩", "混凝土缝墩", "混凝土检修板", "混凝土铺装", "混凝土"], "standard_unit_name": "普通混凝土单元工程", "division_type": unit, "processes": []},
        {"keywords": ["植草"], "standard_unit_name": "植草防护单元工程", "division_type": unit, "processes": []},
        {"keywords": ["植树"], "standard_unit_name": "植树防护单元工程", "division_type": unit, "processes": []},
    ]


def standard_rules_from_checklist():
    path = BASE_DIR / "水利单元工程划分清单.csv"
    if not path.exists():
        return []
    rules = []
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                name = str(row.get("单元名称") or "").strip()
                if not name:
                    continue
                processes = [p.strip() for p in str(row.get("工序名称") or "").split("、") if p.strip()]
                division = "process" if "划分工序" in str(row.get("备注") or "") and not str(row.get("备注") or "").startswith("不") else "unit"
                rules.append({"keywords": [name.replace("单元工程", "")], "standard_unit_name": name, "division_type": division, "processes": processes})
    except Exception:
        return []
    return rules


_STANDARD_UNIT_RULES_CACHE = None


def standard_unit_rules():
    """清单文件在安装后不变，进程内只读一次。"""
    global _STANDARD_UNIT_RULES_CACHE
    if _STANDARD_UNIT_RULES_CACHE is None:
        rules = default_standard_unit_rules() + standard_rules_from_checklist()
        for rule in rules:
            rule["division_type"] = "unit"
            rule["processes"] = []
        _STANDARD_UNIT_RULES_CACHE = rules
    return _STANDARD_UNIT_RULES_CACHE


def match_standard_unit(unit_name):
    text = normalize_match_text(unit_name)
    for rule in standard_unit_rules():
        for keyword in rule.get("keywords", []):
            keyword_text = normalize_match_text(keyword)
            if keyword and (keyword in str(unit_name or "") or keyword in text or (keyword_text and keyword_text in text)):
                return {
                    "standard_unit_name": rule.get("standard_unit_name", ""),
                    "division_type": "unit",
                    "processes": [],
                    "match_keyword": keyword,
                }
    return {"standard_unit_name": "", "division_type": "unit", "processes": [], "match_keyword": ""}

def _load_or_create_secret_key():
    """session 签名密钥：优先环境变量，否则随机生成并持久化到数据目录。

    公开已知的默认密钥会让局域网任意设备都能伪造 session cookie，
    这里必须用不可预测且跨重启稳定的随机值。
    """
    env_key = os.environ.get("ALBUM_SECRET_KEY")
    if env_key and len(env_key) >= 16:
        return env_key
    key_path = DATA_DIR / ".session_secret"
    try:
        if key_path.exists():
            secret = key_path.read_text(encoding="ascii").strip()
            if len(secret) >= 16:
                return secret
    except OSError:
        pass
    secret = os.urandom(32).hex()
    try:
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.write_text(secret, encoding="ascii")
    except OSError:
        pass
    return secret


app = Flask(__name__)
app.secret_key = _load_or_create_secret_key()
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024 * 1024
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
DATA_DIR.mkdir(parents=True, exist_ok=True)
ALBUMS_DIR.mkdir(parents=True, exist_ok=True)


@app.after_request
def _compress_text_responses(response):
    """压缩首页和 JSON；版本化静态资源由 asset_file 直接提供预压缩文件。"""
    if response.status_code != 200 or response.direct_passthrough:
        return response
    if "gzip" not in request.headers.get("Accept-Encoding", "").lower():
        return response
    if response.headers.get("Content-Encoding"):
        return response
    mimetype = str(response.mimetype or "")
    if not (mimetype.startswith("text/") or mimetype in {"application/json", "application/javascript"}):
        return response
    payload = response.get_data()
    if len(payload) < 1024:
        return response
    compressed = gzip.compress(payload, compresslevel=6)
    if len(compressed) >= len(payload):
        return response
    response.set_data(compressed)
    response.headers["Content-Encoding"] = "gzip"
    response.headers["Content-Length"] = str(len(compressed))
    response.headers["Vary"] = "Accept-Encoding"
    return response


@app.before_request
def _public_gate():
    """公网访问限制：非局域网 IP 只能走云预览受限通道，其余功能完全限制。"""
    if is_lan_request():
        return None
    path = request.path
    # 静态资源与云预览相关放行
    if path.startswith("/assets/") or path.startswith("/api/cloud/"):
        return None
    if path in {"/", "/license"}:
        return render_template("restricted.html"), 403
    # 其余一律受限
    if path.startswith("/api/"):
        return jsonify({"ok": False, "error": "公网访问受限：请在局域网内使用完整功能，或使用云预览查看"}), 403
    return render_template("restricted.html"), 403


def migrate_legacy_storage():
    if LEGACY_ALBUMS_DIR.exists() and not any(ALBUMS_DIR.iterdir()):
        shutil.copytree(LEGACY_ALBUMS_DIR, ALBUMS_DIR, dirs_exist_ok=True)
    if LEGACY_USERS_PATH.exists() and not USERS_PATH.exists():
        shutil.copy2(LEGACY_USERS_PATH, USERS_PATH)


migrate_legacy_storage()


def get_lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"


def runtime_host():
    return os.environ.get("ALBUM_HOST", "0.0.0.0")


def runtime_port():
    try:
        return int(os.environ.get("ALBUM_PORT", "5088"))
    except ValueError:
        return 5088


def is_local_setup_request():
    remote = (request.remote_addr or "").strip().lower()
    return remote in {"127.0.0.1", "::1", "localhost"} or remote.startswith("127.")


def is_lan_request():
    """是否局域网请求。公网（非局域网 IP）返回 False，用于公网访问受限。"""
    remote = (request.remote_addr or "").strip().lower()
    if remote in {"127.0.0.1", "::1", "localhost"} or remote.startswith("127."):
        return True
    # 常见私网段
    if remote.startswith("10.") or remote.startswith("192.168."):
        return True
    if remote.startswith("172."):
        try:
            second = int(remote.split(".")[1])
            if 16 <= second <= 31:
                return True
        except (ValueError, IndexError):
            pass
    return False


# 公网请求允许访问的路径（云预览受限入口）；其余功能完全限制
PUBLIC_ALLOWED_PREFIXES = (
    "/api/cloud/preview",
    "/api/cloud/preview-login",
    "/api/cloud/login",
    "/api/cloud/register",
    "/api/cloud/logout",
    "/api/cloud/status",
)


def public_restricted():
    """公网请求：非局域网 IP 访问完整功能时，强制走云预览受限通道。

    返回 True 表示已拦截（渲染受限提示），False 表示放行。
    """
    if is_lan_request():
        return False
    path = request.path
    # 静态资源、云预览相关放行
    if path.startswith("/assets/") or path.startswith("/api/cloud/"):
        return False
    if path in {"/", "/license"} or path.startswith("/api/cloud"):
        return False
    # 其余 API 与页面：公网一律受限
    return True


def write_text_file(path: Path, content: str):
    # .ps1 必须带 BOM，否则 Windows PowerShell 5.1 按 ANSI/GBK 解析中文会乱码；
    # .bat 保持无 BOM，避免 cmd 把首行 BOM 当成命令。
    encoding = "utf-8-sig" if str(path).lower().endswith(".ps1") else "utf-8"
    with path.open("w", encoding=encoding, newline="\r\n") as f:
        f.write(content.strip() + "\n")


def portable_start_bat(port: int):
    return f"""
@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "ALBUM_HOST=0.0.0.0"
set "ALBUM_PORT={port}"
set "ALBUM_DATA_DIR=D:\工程影像资料"

if not exist "%ALBUM_DATA_DIR%" mkdir "%ALBUM_DATA_DIR%"

where python >nul 2>nul
if errorlevel 1 (
  echo 未检测到 Python。请先安装 Python 3.9 或更高版本，并勾选 Add python.exe to PATH。
  echo 下载地址：https://www.python.org/downloads/
  pause
  exit /b 1
)

python -c "import flask, openpyxl" >nul 2>nul
if errorlevel 1 (
  echo 正在安装运行依赖，请稍等...
  python -m pip install -r requirements.txt
  if errorlevel 1 (
    echo 依赖安装失败。请检查网络后重新运行本文件。
    pause
    exit /b 1
  )
)

start "" powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Sleep -Seconds 2; Start-Process 'http://127.0.0.1:%ALBUM_PORT%/setup'"

echo.
echo 工程影像管理平台已启动。
echo 本机配置页：http://127.0.0.1:%ALBUM_PORT%/setup
echo 局域网登录网址会在下方显示。其他电脑需连接同一个局域网。
echo 若其他电脑无法打开，请在 Windows 防火墙中允许 TCP %ALBUM_PORT% 端口。
echo.
python run.py
pause
"""


def portable_autostart_ps1(port: int):
    return f"""
$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Port = {port}
$Python = Get-Command python -ErrorAction SilentlyContinue
if (-not $Python) {{
    exit 1
}}

$listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($listener) {{
    exit 0
}}

$env:ALBUM_HOST = "0.0.0.0"
$env:ALBUM_PORT = "$Port"
$env:ALBUM_DATA_DIR = "D:\工程影像资料"
New-Item -ItemType Directory -Path $env:ALBUM_DATA_DIR -Force | Out-Null

Start-Process `
    -FilePath $Python.Source `
    -ArgumentList "run.py" `
    -WorkingDirectory $ProjectDir `
    -WindowStyle Hidden `
    -RedirectStandardOutput "$ProjectDir\\server.out.log" `
    -RedirectStandardError "$ProjectDir\\server.err.log"
"""


def setup_status():
    port = runtime_port()
    lan_ip = get_lan_ip()
    local_url = f"http://127.0.0.1:{port}"
    lan_url = f"http://{lan_ip}:{port}"
    config = {}
    if SETUP_CONFIG_PATH.exists():
        try:
            config = json.loads(SETUP_CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            config = {}
    return {
        "host": runtime_host(),
        "port": port,
        "lan_ip": lan_ip,
        "local_url": local_url,
        "setup_url": f"{local_url}/setup",
        "lan_url": lan_url,
        "lan_setup_url": f"{lan_url}/setup",
        "data_dir": str(DATA_DIR),
        "portable_data_dir": str(PORTABLE_DATA_DIR),
        "app_dir": str(BASE_DIR),
        "python_exe": sys.executable,
        "start_script": str(BASE_DIR / "start_album.bat"),
        "config_path": str(SETUP_CONFIG_PATH),
        "firewall_command": (
            f'netsh advfirewall firewall add rule name="{APP_DISPLAY_NAME} {port}" '
            f"dir=in action=allow protocol=TCP localport={port}"
        ),
        "is_lan_bound": runtime_host() in {"0.0.0.0", "::"},
        "can_auto_config": is_local_setup_request(),
        "configured_at": config.get("configured_at", ""),
    }


def write_portable_setup(port: int):
    PORTABLE_DATA_DIR.mkdir(parents=True, exist_ok=True)
    portable_albums = PORTABLE_DATA_DIR / "albums"
    portable_albums.mkdir(parents=True, exist_ok=True)
    if LEGACY_ALBUMS_DIR.exists() and not any(portable_albums.iterdir()):
        shutil.copytree(LEGACY_ALBUMS_DIR, portable_albums, dirs_exist_ok=True)
    portable_users = PORTABLE_DATA_DIR / "users.json"
    if LEGACY_USERS_PATH.exists() and not portable_users.exists():
        shutil.copy2(LEGACY_USERS_PATH, portable_users)
    write_text_file(BASE_DIR / "start_album.bat", portable_start_bat(port))
    write_text_file(BASE_DIR / "autostart_album.ps1", portable_autostart_ps1(port))
    payload = {
        "configured_at": now_text(),
        "host": "0.0.0.0",
        "port": port,
        "portable_data_dir": str(PORTABLE_DATA_DIR),
        "start_script": str(BASE_DIR / "start_album.bat"),
    }
    SETUP_CONFIG_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def _auto_renumber_piles_all():
    """启动后自动把所有灌注桩单元按桩号连体+施工完成时间重排(三根一体)，后台执行。"""
    try:
        projects = manager.list_projects()
        for project in projects:
            code = str(project.get("project_code") or "")
            if not code:
                continue
            try:
                with manager._project_write_lock(code):
                    manager._repair_renumber_leftovers(code)
                    data = manager.get_project(code)
                    if not is_pile_unit(data):
                        continue
                    manager._auto_sort_piles_locked(code, data)
            except Exception:
                continue
        manager.invalidate_projects_cache()
    except Exception:
        pass


def run_lan_server():
    host = runtime_host()
    port = runtime_port()
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    if getattr(sys, "frozen", False):
        ok, problems = tamper_guard.verify_installation()
        if not ok:
            print("程序完整性校验未通过，拒绝启动：")
            for message in problems:
                print(" -", message)
            sys.exit(1)
    lan_ip = get_lan_ip()
    print(f"Local: http://127.0.0.1:{port}")
    print(f"LAN:   http://{lan_ip}:{port}")
    print("Keep this window open while other computers use the system.")
    # 启动后稍候同步一次云预览（缩略图+编号），不阻塞主服务
    threading.Timer(3.0, sync_cloud_preview_async).start()
    # 启动后立即拉取手机影像，随后每 30 秒静默重试。
    # Flask debug reloader 只在实际服务子进程启动，避免两个同步线程。
    if not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        ensure_desktop_mobile_sync_started()
    # 启动后自动把灌注桩单元按桩号连体+时间重排(三根一体)，不阻塞
    threading.Timer(6.0, _auto_renumber_piles_all).start()
    app.run(host=host, port=port, debug=debug, threaded=True)


def now_text():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def json_error(message, status=400):
    try:
        if request.path != "/api/client-error":
            cloud_client.report_error(
                "desktop_api",
                message,
                context={"method": request.method, "path": request.path, "status": status},
                severity="warning" if int(status) < 500 else "error",
            )
    except Exception:
        pass
    return jsonify({"ok": False, "error": message}), status


@app.errorhandler(Exception)
def handle_unexpected_error(exc):
    if isinstance(exc, HTTPException):
        return json_error(exc.description or "请求错误", exc.code or 500)
    stack = traceback.format_exc()
    traceback.print_exc()
    try:
        cloud_client.report_error(
            "desktop_unhandled",
            exc,
            context={"method": request.method, "path": request.path, "status": 500},
            severity="critical",
            stack=stack,
        )
    except Exception:
        pass
    # 不把内部异常消息/堆栈路径返回给客户端，避免信息泄露
    return json_error("服务器内部错误，请稍后重试。详情已记录到日志。", 500)


def read_text_with_fallback(path):
    raw = Path(path).read_bytes()
    last_error = None
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk", "cp936"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError as exc:
            last_error = exc
    raise ValueError(f"文件编码无法识别，请另存为 UTF-8 或 Excel xlsx 后再导入：{last_error}")


def deep_default_settings():
    return json.loads(json.dumps(DEFAULT_ENGINEERING_SETTINGS, ensure_ascii=False))


def _merge_engineering_settings(settings, saved):
    """把一份工程设置叠加到默认设置上，并保留旧版字段的兼容性。"""
    if not isinstance(saved, dict):
        return settings
    settings.update({key: value for key, value in saved.items() if key != "numbering_rules"})
    saved_rules = saved.get("numbering_rules")
    if isinstance(saved_rules, dict):
        for category in PHOTO_CATEGORIES:
            if isinstance(saved_rules.get(category), dict):
                settings["numbering_rules"][category].update(saved_rules[category])
    return settings


def _read_legacy_engineering_settings():
    """读取单工程时代的设置，只作为老工程首次隔离时的迁移来源。"""
    settings = deep_default_settings()
    if ENGINEERING_SETTINGS_PATH.exists():
        try:
            saved = json.loads(read_text_with_fallback(ENGINEERING_SETTINGS_PATH))
        except (OSError, ValueError, json.JSONDecodeError):
            saved = {}
        _merge_engineering_settings(settings, saved)
    legacy_rules = read_numbering_rules_file()
    for category in PHOTO_CATEGORIES:
        settings["numbering_rules"][category].update(legacy_rules.get(category, {}))
    return settings


LAST_PRINT_JOB_MAX_PHOTOS = 30000


def _normalize_last_print_job(value):
    """只保存可安全重放的上次打印照片清单，避免把临时界面状态写进工程设置。"""
    if not isinstance(value, dict):
        return {}
    raw_groups = value.get("groups")
    if not isinstance(raw_groups, list):
        return {}
    groups = []
    photo_count = 0
    for raw_group in raw_groups[:4]:
        if not isinstance(raw_group, dict):
            continue
        level = str(raw_group.get("level") or "全部影像").strip()[:60] or "全部影像"
        normalized_items = []
        for raw_item in list(raw_group.get("items") or [])[:300]:
            if not isinstance(raw_item, dict):
                continue
            project_code = str(raw_item.get("project_code") or "").strip()[:160]
            category = str(raw_item.get("category") or "").strip()
            if category and category not in PHOTO_CATEGORIES:
                continue
            raw_ids = raw_item.get("photo_ids")
            if not project_code or not isinstance(raw_ids, list):
                continue
            photo_ids = []
            seen = set()
            for photo_id in raw_ids:
                normalized_id = str(photo_id or "").strip()[:240]
                if not normalized_id or normalized_id in seen:
                    continue
                seen.add(normalized_id)
                photo_ids.append(normalized_id)
                photo_count += 1
                if photo_count >= LAST_PRINT_JOB_MAX_PHOTOS:
                    break
            if photo_ids:
                normalized_items.append({
                    "project_code": project_code,
                    "category": category,
                    "photo_ids": photo_ids,
                })
            if photo_count >= LAST_PRINT_JOB_MAX_PHOTOS:
                break
        if normalized_items:
            groups.append({"level": level, "items": normalized_items})
        if photo_count >= LAST_PRINT_JOB_MAX_PHOTOS:
            break
    if not groups:
        return {}
    try:
        saved_at = max(0, int(value.get("saved_at") or 0))
    except (TypeError, ValueError):
        saved_at = 0
    return {
        "version": 1,
        "mode": "pdf" if str(value.get("mode") or "").strip().lower() == "pdf" else "print",
        "groups": groups,
        "photo_count": photo_count,
        "saved_at": saved_at,
    }


PRINT_MARGIN_DEFAULT_MM = 20.0
LEGACY_FACTORY_PRINT_MARGINS_MM = (5.0, 6.0)
PRINT_MARGIN_SCHEMA_VERSION = 2
PRINT_MARGIN_FIELDS = (
    "print_margin_top_mm",
    "print_margin_right_mm",
    "print_margin_bottom_mm",
    "print_margin_left_mm",
)
LAST_PRINT_MARGIN_FIELDS = (
    "margin_top_mm",
    "margin_right_mm",
    "margin_bottom_mm",
    "margin_left_mm",
)


def _is_legacy_factory_print_margin(value):
    """旧出厂/内置预设页边距是 5mm 或 6mm。手改成其它数字的不算。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return any(abs(number - old) < 0.001 for old in LEGACY_FACTORY_PRINT_MARGINS_MM)


def _upgrade_legacy_print_margins(settings):
    """只把仍停在旧出厂默认上的页边距升到 20mm。

    已手改成与 5mm/6mm 不同的值保持原样。升过一次并记下版本后，
    用户再改回 6mm 也不会被下次读取盖掉。侧签用的 8mm 不在这份旧默认里。
    """
    try:
        version = int(settings.get("print_margin_schema_version") or 1)
    except (TypeError, ValueError):
        version = 1
    if version >= PRINT_MARGIN_SCHEMA_VERSION:
        settings["print_margin_schema_version"] = version
        return settings
    for field in PRINT_MARGIN_FIELDS:
        if _is_legacy_factory_print_margin(settings.get(field)):
            settings[field] = PRINT_MARGIN_DEFAULT_MM
    last_print = settings.get("last_print_settings")
    if isinstance(last_print, dict):
        for field in LAST_PRINT_MARGIN_FIELDS:
            if field not in last_print or not _is_legacy_factory_print_margin(last_print.get(field)):
                continue
            last_print[field] = "20" if isinstance(last_print.get(field), str) else PRINT_MARGIN_DEFAULT_MM
    settings["print_margin_schema_version"] = PRINT_MARGIN_SCHEMA_VERSION
    return settings


def _normalize_engineering_settings(settings):
    """校正工程设置，保证旧数据和手工编辑都不会破坏编号与打印。"""
    settings = settings if isinstance(settings, dict) else deep_default_settings()
    settings["numbering_mode"] = settings.get("numbering_mode") if settings.get("numbering_mode") in {"custom", "unit_order"} else "custom"
    try:
        settings["process_digits"] = max(1, min(8, int(settings.get("process_digits", 3))))
    except (TypeError, ValueError):
        settings["process_digits"] = 3
    try:
        settings["unit_order_digits"] = max(1, min(8, int(settings.get("unit_order_digits", 3))))
    except (TypeError, ValueError):
        settings["unit_order_digits"] = 3
    try:
        settings["print_page_size"] = int(settings.get("print_page_size", 4))
    except (TypeError, ValueError):
        settings["print_page_size"] = 4
    if not 1 <= settings["print_page_size"] <= 12:
        settings["print_page_size"] = 4
    settings["print_layout"] = "portrait" if settings.get("print_layout") == "portrait" else "landscape"
    requested_single_alignment = str(settings.get("print_single_alignment") or "").strip().lower()
    settings["print_single_alignment"] = (
        requested_single_alignment if requested_single_alignment in {"center", "top"} else "center"
    )
    settings["print_photo_preset"] = settings.get("print_photo_preset") if settings.get("print_photo_preset") in {"4inch", "5inch", "6inch", "custom"} else "5inch"
    preset_sizes = {"4inch": (10.2, 7.6), "5inch": (12.7, 8.9), "6inch": (15.2, 10.2)}
    if settings["print_photo_preset"] in preset_sizes:
        settings["print_photo_width_cm"], settings["print_photo_height_cm"] = preset_sizes[settings["print_photo_preset"]]
    settings["print_photo_width_cm"] = normalize_print_photo_size(settings.get("print_photo_width_cm", 0))
    settings["print_photo_height_cm"] = normalize_print_photo_size(settings.get("print_photo_height_cm", 0))
    try:
        settings["print_caption_font_size"] = max(5, min(14, float(settings.get("print_caption_font_size", 10.0))))
    except (TypeError, ValueError):
        settings["print_caption_font_size"] = 10.0
    settings["print_caption_position"] = settings.get("print_caption_position") if settings.get("print_caption_position") in {"hidden", "left", "right", "top", "bottom"} else "bottom"
    settings["print_slip_side"] = "left" if str(settings.get("print_slip_side") or "").strip().lower() == "left" else "right"
    settings["print_caption_mode"] = settings.get("print_caption_mode") if settings.get("print_caption_mode") in {"inline", "separate"} else "inline"
    settings["print_auto_fill"] = bool(settings.get("print_auto_fill", True))
    for field, default_value, minimum, maximum in [
        ("print_caption_size_mm", 7.5, 4.0, 60.0),
        ("print_margin_top_mm", 20.0, 0.0, 30.0),
        ("print_margin_right_mm", 20.0, 0.0, 30.0),
        ("print_margin_bottom_mm", 20.0, 0.0, 30.0),
        ("print_margin_left_mm", 20.0, 0.0, 30.0),
        ("print_horizontal_gap_mm", 2.0, 0.0, 20.0),
        ("print_vertical_gap_mm", 2.0, 0.0, 20.0),
    ]:
        try:
            settings[field] = max(minimum, min(maximum, float(settings.get(field, default_value))))
        except (TypeError, ValueError):
            settings[field] = default_value
    settings["print_image_fit"] = settings.get("print_image_fit") if settings.get("print_image_fit") in {"cover", "contain"} else "contain"
    settings["print_show_page_title"] = bool(settings.get("print_show_page_title", True))
    allowed_caption_fields = {"id", "title", "project_name", "part_name", "photo_date", "photographer", "description"}
    caption_fields = settings.get("print_caption_fields")
    if not isinstance(caption_fields, list):
        caption_fields = ["title", "id", "part_name", "photo_date", "photographer"]
    caption_fields = [field for field in caption_fields if field in allowed_caption_fields]
    try:
        caption_schema_version = int(settings.get("print_caption_fields_schema_version") or 1)
    except (TypeError, ValueError):
        caption_schema_version = 1
    if caption_schema_version < 2 and "part_name" not in caption_fields:
        insertion_index = caption_fields.index("id") + 1 if "id" in caption_fields else len(caption_fields)
        caption_fields.insert(insertion_index, "part_name")
    settings["print_caption_fields"] = caption_fields
    settings["print_caption_fields_schema_version"] = 2
    last_print = settings.get("last_print_settings")
    allowed_last_print_fields = {
        "layout", "page_size", "single_alignment", "photo_preset", "photo_width_cm",
        "photo_height_cm", "caption_position", "caption_size_mm", "caption_font_size",
        "margin_top_mm", "margin_right_mm", "margin_bottom_mm", "margin_left_mm",
        "horizontal_gap_mm", "vertical_gap_mm", "image_fit", "show_page_title", "caption_fields",
        "slip_side", "style",
    }
    settings["last_print_settings"] = (
        {str(key): value for key, value in last_print.items() if str(key) in allowed_last_print_fields}
        if isinstance(last_print, dict)
        else {}
    )
    settings["last_print_job"] = _normalize_last_print_job(settings.get("last_print_job"))
    fields = settings.get("photo_detail_fields")
    if not isinstance(fields, list) or not fields:
        settings["photo_detail_fields"] = deep_default_settings()["photo_detail_fields"]
    settings["watermark_ocr_enabled"] = True
    return _upgrade_legacy_print_margins(settings)


def read_engineering_settings(project_id=None, data=None):
    """读取当前工程的独立设置。

    老版只有一份工程设置文件。升级后不改写它；未迁移的当前工程仍可读到
    原有设置，第一次保存或新建工程后才会写入该工程自己的 metadata。
    传入已读入的工程列表时不再重复打开工程文件。
    """
    data = read_engineering_projects() if data is None else data
    target_id = project_id or data.get("active_id")
    project = next((item for item in data.get("projects", []) if item.get("id") == target_id), None)
    saved = project.get("engineering_settings") if isinstance(project, dict) else None
    if isinstance(saved, dict):
        settings = _merge_engineering_settings(deep_default_settings(), saved)
    else:
        settings = _read_legacy_engineering_settings()
    return _normalize_engineering_settings(settings)


def write_engineering_settings(payload):
    current = read_engineering_settings()
    payload = payload or {}
    current["numbering_mode"] = payload.get("numbering_mode") if payload.get("numbering_mode") in {"custom", "unit_order"} else current["numbering_mode"]
    current["process_prefix"] = str(payload.get("process_prefix", current.get("process_prefix", ""))).strip()
    for field, default_value in [("process_digits", 3), ("unit_order_digits", 3)]:
        try:
            current[field] = max(1, min(8, int(payload.get(field, current.get(field, default_value)))))
        except (TypeError, ValueError):
            raise ValueError(f"{field} 必须是数字")
    current["print_layout"] = "portrait" if payload.get("print_layout", current["print_layout"]) == "portrait" else "landscape"
    try:
        page_size = int(payload.get("print_page_size", current.get("print_page_size", 4)))
    except (TypeError, ValueError) as exc:
        raise ValueError("每页张数必须是数字") from exc
    if not 1 <= page_size <= 12:
        raise ValueError("每页张数只能填写 1 到 12")
    current["print_page_size"] = page_size
    requested_single_alignment = str(payload.get(
        "print_single_alignment", current.get("print_single_alignment", "center")
    ) or "").strip().lower()
    current["print_single_alignment"] = (
        requested_single_alignment
        if requested_single_alignment in {"center", "top"}
        else "center"
    )
    current["print_photo_preset"] = payload.get("print_photo_preset") if payload.get("print_photo_preset") in {"4inch", "5inch", "6inch", "custom"} else current.get("print_photo_preset", "5inch")
    current["print_photo_width_cm"] = normalize_print_photo_size(payload.get("print_photo_width_cm", current.get("print_photo_width_cm", 0)))
    current["print_photo_height_cm"] = normalize_print_photo_size(payload.get("print_photo_height_cm", current.get("print_photo_height_cm", 0)))
    preset_sizes = {"4inch": (10.2, 7.6), "5inch": (12.7, 8.9), "6inch": (15.2, 10.2)}
    if current["print_photo_preset"] in preset_sizes:
        current["print_photo_width_cm"], current["print_photo_height_cm"] = preset_sizes[current["print_photo_preset"]]
    try:
        current["print_caption_font_size"] = max(5, min(14, float(payload.get("print_caption_font_size", current.get("print_caption_font_size", 10.0)))))
    except (TypeError, ValueError) as exc:
        raise ValueError("照片说明字号必须是数字") from exc
    current["print_caption_position"] = payload.get("print_caption_position") if payload.get("print_caption_position") in {"hidden", "left", "right", "top", "bottom"} else current.get("print_caption_position", "bottom")
    requested_slip_side = str(payload.get("print_slip_side", current.get("print_slip_side", "right")) or "").strip().lower()
    current["print_slip_side"] = requested_slip_side if requested_slip_side in {"left", "right"} else "right"
    requested_caption_mode = payload.get("print_caption_mode", current.get("print_caption_mode", "inline"))
    current["print_caption_mode"] = requested_caption_mode if requested_caption_mode in {"inline", "separate"} else "inline"
    if "print_auto_fill" in payload:
        current["print_auto_fill"] = bool(payload.get("print_auto_fill"))
    for field, default_value, minimum, maximum in [
        ("print_caption_size_mm", 7.5, 4.0, 60.0),
        ("print_margin_top_mm", 20.0, 0.0, 30.0),
        ("print_margin_right_mm", 20.0, 0.0, 30.0),
        ("print_margin_bottom_mm", 20.0, 0.0, 30.0),
        ("print_margin_left_mm", 20.0, 0.0, 30.0),
        ("print_horizontal_gap_mm", 2.0, 0.0, 20.0),
        ("print_vertical_gap_mm", 2.0, 0.0, 20.0),
    ]:
        try:
            current[field] = max(minimum, min(maximum, float(payload.get(field, current.get(field, default_value)))))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} 必须是数字") from exc
    current["print_image_fit"] = payload.get("print_image_fit") if payload.get("print_image_fit") in {"cover", "contain"} else current.get("print_image_fit", "contain")
    current["print_show_page_title"] = bool(payload.get("print_show_page_title", current.get("print_show_page_title", True)))
    if isinstance(payload.get("print_caption_fields"), list):
        allowed_caption_fields = {"id", "title", "project_name", "part_name", "photo_date", "photographer", "description"}
        current["print_caption_fields"] = [field for field in payload.get("print_caption_fields") if field in allowed_caption_fields]
        current["print_caption_fields_schema_version"] = 2
    if isinstance(payload.get("last_print_settings"), dict):
        allowed_last_print_fields = {
            "layout", "page_size", "single_alignment", "photo_preset", "photo_width_cm",
            "photo_height_cm", "caption_position", "caption_size_mm", "caption_font_size",
            "margin_top_mm", "margin_right_mm", "margin_bottom_mm", "margin_left_mm",
            "horizontal_gap_mm", "vertical_gap_mm", "image_fit", "show_page_title", "caption_fields",
            "slip_side", "style",
        }
        current["last_print_settings"] = {
            str(key): value
            for key, value in payload["last_print_settings"].items()
            if str(key) in allowed_last_print_fields
        }
    if isinstance(payload.get("last_print_job"), dict):
        current["last_print_job"] = _normalize_last_print_job(payload["last_print_job"])
    # OCR 是批量自动归档的核心能力，不允许旧设置把它关闭。
    current["watermark_ocr_enabled"] = True
    if isinstance(payload.get("photo_detail_fields"), list):
        fields = []
        for item in payload.get("photo_detail_fields"):
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or "").strip()
            if not label:
                continue
            fields.append({
                "label": label[:30],
                "source": str(item.get("source") or "custom").strip()[:40],
                "value": str(item.get("value") or "").strip()[:200],
            })
        if fields:
            current["photo_detail_fields"] = fields
    if isinstance(payload.get("numbering_rules"), dict):
        current["numbering_rules"] = write_numbering_rules(payload.get("numbering_rules"), persist=False)
    # 设置不再写入全局 engineering_settings.json，改为跟随当前工程保存。
    # 旧文件只读保留，方便旧版回退或首次迁移，避免多工程之间相互覆盖。
    data = read_engineering_projects()
    project = current_engineering_project(data)
    project["engineering_settings"] = json.loads(json.dumps(current, ensure_ascii=False))
    project["settings_updated_at"] = now_text()
    write_engineering_projects(data)
    return current


def read_numbering_rules_file():
    rules = json.loads(json.dumps(DEFAULT_NUMBERING_RULES, ensure_ascii=False))
    if not NUMBERING_RULES_PATH.exists():
        return rules
    try:
        saved = json.loads(read_text_with_fallback(NUMBERING_RULES_PATH))
    except (OSError, ValueError, json.JSONDecodeError):
        return rules
    if not isinstance(saved, dict):
        return rules
    for category in PHOTO_CATEGORIES:
        item = saved.get(category) or {}
        if not isinstance(item, dict):
            continue
        for key in ("template", "unit_template", "process_template"):
            value = str(item.get(key) or "").strip()
            if value:
                rules[category][key] = value
        try:
            rules[category]["start"] = max(1, int(item.get("start", rules[category]["start"])))
        except (TypeError, ValueError):
            pass
        try:
            rules[category]["digits"] = max(1, min(8, int(item.get("digits", rules[category]["digits"]))))
        except (TypeError, ValueError):
            pass
    return rules


def read_numbering_rules():
    return read_engineering_settings().get("numbering_rules", read_numbering_rules_file())


def write_numbering_rules(payload, persist=True):
    rules = read_numbering_rules()
    for category in PHOTO_CATEGORIES:
        item = (payload or {}).get(category) or {}
        template = str(item.get("template") or rules[category]["template"]).strip()
        unit_template = str(item.get("unit_template") or item.get("template") or rules[category].get("unit_template") or template).strip()
        process_template = str(item.get("process_template") or rules[category].get("process_template") or unit_template).strip()
        for tpl in (template, unit_template, process_template):
            if "{seq}" not in tpl:
                raise ValueError("编号规则必须包含 {seq}")
        try:
            start = max(1, int(item.get("start", rules[category]["start"])))
        except (TypeError, ValueError) as exc:
            raise ValueError("起始编号必须是数字") from exc
        try:
            digits = max(1, min(8, int(item.get("digits", rules[category]["digits"]))))
        except (TypeError, ValueError) as exc:
            raise ValueError("编号位数必须是数字") from exc
        rules[category].update({"template": template, "unit_template": unit_template, "process_template": process_template, "start": start, "digits": digits})
    if persist:
        # 编号规则是工程设置的一部分。旧的编号规则文件保留不动，不再作为
        # 多工程之间的共享写入点。
        settings = read_engineering_settings()
        settings["numbering_rules"] = rules
        write_engineering_settings(settings)
    return rules


def numbering_start(category, rules=None):
    rule = (read_numbering_rules() if rules is None else rules).get(category) or {}
    try:
        return max(1, int(rule.get("start", 1)))
    except (TypeError, ValueError):
        return 1


def numbering_settings_signature(settings):
    """只对会改变照片编号的设置生成稳定签名。"""
    settings = settings if isinstance(settings, dict) else {}
    payload = {
        "policy_version": NUMBERING_POLICY_VERSION,
        "numbering_mode": settings.get("numbering_mode") or "custom",
        "unit_order_digits": settings.get("unit_order_digits") or 3,
        "numbering_rules": settings.get("numbering_rules") or DEFAULT_NUMBERING_RULES,
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def apply_current_engineering_numbering(force=False, data=None):
    """把当前工程已保存的编号规则应用到所有已有照片。"""
    settings = read_engineering_settings(data=data)
    signature = numbering_settings_signature(settings)
    applied = str(settings.get("numbering_applied_signature") or "")
    # 编号策略升级或用户修改规则后都立即重排。策略版本进入签名，确保
    # 旧的 SYDY/SYGX 短编号在升级后一次性迁移到项目划分编码。
    should_apply = bool(force) or applied != signature
    result = {"units": 0, "photos": 0, "changed": False}
    if should_apply:
        result = manager.renumber_current_engineering_projects()
        result["changed"] = True
    if should_apply or applied != signature:
        if data is None:
            data = read_engineering_projects()
        project = current_engineering_project(data)
        stored = project.get("engineering_settings")
        stored = dict(stored) if isinstance(stored, dict) else dict(settings)
        stored["numbering_applied_signature"] = signature
        project["engineering_settings"] = stored
        project["settings_updated_at"] = now_text()
        write_engineering_projects(data)
    return result


def format_numbering_id(project_code, category, sequence):
    category = category if category in PHOTO_CATEGORIES else "construction"
    rule = read_numbering_rules().get(category) or DEFAULT_NUMBERING_RULES[category]
    try:
        digits = max(1, min(8, int(rule.get("digits", 3))))
    except (TypeError, ValueError):
        digits = 3
    template = str(rule.get("template") or DEFAULT_NUMBERING_RULES[category]["template"])
    if "{seq}" not in template:
        template = DEFAULT_NUMBERING_RULES[category]["template"]
    return template.format(
        code=safe_project_code(project_code),
        unit_code=safe_project_code(project_code),
        unit_order=safe_project_code(project_code),
        process_code="",
        process_order="",
        category="JL" if category == "supervision" else "SG",
        seq=f"{int(sequence):0{digits}d}",
    )


def safe_project_code(code):
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", str(code or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-")
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError("项目划分编号不能为空或无效")
    return cleaned[:100]


def current_user():
    username = session.get("username")
    if not username:
        return None
    role = str(session.get("role") or "user")
    return {
        "username": username,
        "role": role,
        "project_ref": str(session.get("project_staff_project_ref") or ""),
    }


def login_required_json():
    user = current_user()
    if not user:
        return None, json_error("请先登录后再操作", 401)
    return user, None


@app.before_request
def _project_staff_write_boundary():
    """LAN staff may view and upload, never change owner-level project settings."""
    if session.get("role") != "project_staff":
        return None
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return None
    if request.path in {"/api/auth/logout", "/api/client-error"}:
        return None
    upload_routes = (
        "/api/upload/",
        "/api/upload-folder",
        "/api/upload-match-preview",
        "/api/upload-match-commit",
        "/api/upload-auto-match",
    )
    if any(request.path.startswith(path) for path in upload_routes):
        return None
    return json_error("项目人员入口仅允许查看和上传影像，负责人设置请由项目负责人操作", 403)


@app.route("/api/auth/me")
def auth_me():
    return jsonify({"ok": True, "user": current_user()})


def lan_access_config():
    """局域网访问控制：数据目录 lan_access.json。

    支持两种格式：
      {"password": "..."}            仅密码
      {"username": "...", "password": "..."}   账号+密码
    未配置口令时不再对局域网放行：非本机的写操作和媒体访问会被拒绝。
    本机 loopback 仍可登录、完成首次配置；口令配置后，局域网登录仍按原规则校验。
    """
    try:
        path = DATA_DIR / "lan_access.json"
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            username = str(data.get("username") or "").strip()
            password = str(data.get("password") or "").strip()
            return {"username": username, "password": password}
    except (OSError, ValueError):
        pass
    return {"username": "", "password": ""}


def _non_local_without_lan_password():
    """未配置局域网口令，且当前请求不是本机 loopback。"""
    if is_local_setup_request():
        return False
    return not str(lan_access_config().get("password") or "").strip()


def _require_lan_password(payload):
    """局域网登录需校验访问口令。未配置时仅本机可登录，其他电脑拒绝。"""
    cfg = lan_access_config()
    if is_local_setup_request():
        return
    if not str(cfg.get("password") or "").strip():
        raise ValueError("局域网尚未设置访问口令，请先在运行软件的电脑上完成设置")
    supplied_user = str(payload.get("username") or "").strip()
    supplied_pwd = str(payload.get("password") or "").strip()
    if cfg["username"]:
        # 账号+密码模式
        if supplied_user != cfg["username"] or supplied_pwd != cfg["password"]:
            raise ValueError("访问账号或密码错误，请联系管理员")
    else:
        # 仅密码模式
        if supplied_pwd != cfg["password"]:
            raise ValueError("局域网访问密码错误，请联系管理员")


@app.before_request
def _lan_open_door_guard():
    """未配置局域网口令时，拒绝非本机写操作。媒体接口在路由内再校验登录。"""
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return None
    if not _non_local_without_lan_password():
        return None
    return json_error("局域网尚未设置访问口令，请先在运行软件的电脑上完成设置", 403)


@app.route("/api/auth/register", methods=["POST"])
def auth_register():
    payload = request.get_json(silent=True) or request.form
    username = str(payload.get("username", "")).strip()
    if not 2 <= len(username) <= 30:
        return json_error("姓名长度需要为 2-30 个字符")
    try:
        _require_lan_password(payload)
    except ValueError as exc:
        return json_error(str(exc), 401)
    session["username"] = username
    session.permanent = bool(payload.get("remember", True))
    return jsonify({"ok": True, "user": current_user()})


@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    payload = request.get_json(silent=True) or request.form
    username = str(payload.get("username", "")).strip()
    if not 2 <= len(username) <= 30:
        return json_error("请输入 2-30 个字符的姓名", 401)
    try:
        _require_lan_password(payload)
    except ValueError as exc:
        return json_error(str(exc), 401)
    session["username"] = username
    session.permanent = bool(payload.get("remember", True))
    return jsonify({"ok": True, "user": current_user()})


@app.route("/api/auth/logout", methods=["POST"])
def auth_logout():
    session.clear()
    return jsonify({"ok": True})


class AlbumManager:
    """本地影像资料管理：项目划分、批量照片、编号、元数据、导出。"""

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._projects_cache = {}
        self._hierarchy_cache = {}
        self._photos_cache = {}
        self._part_units_cache = {}
        self._revision = 1
        self._cache_lock = threading.RLock()
        self._metadata_cache = OrderedDict()
        self._unit_summaries = {}
        self._legacy_checked = {}
        self._write_locks = {}
        self._write_locks_guard = threading.Lock()

    def _project_write_lock(self, project_code):
        """每个项目一把线程锁，串行化"读-改-写"metadata，防止并发上传丢数据。"""
        key = self._safe_code(project_code)
        with self._write_locks_guard:
            lock = self._write_locks.get(key)
            if lock is None:
                lock = self._write_locks[key] = threading.Lock()
            return lock

    def invalidate_projects_cache(self, project_code=None):
        """Invalidate derived totals, retaining unrelated immutable unit snapshots.

        Account/project switches and external bulk changes still use a full clear.
        Cache entries never replace the existing engineering ownership check.
        """
        with self._cache_lock:
            self._projects_cache = {}
            self._hierarchy_cache = {}
            self._part_units_cache = {}
            if project_code is None:
                self._photos_cache = {}
                self._metadata_cache.clear()
                self._unit_summaries.clear()
                self._legacy_checked.clear()
            else:
                code = self._safe_code(project_code)
                self._metadata_cache.pop(code, None)
                self._unit_summaries.pop(code, None)
                for cache in (self._photos_cache, self._legacy_checked):
                    for key in list(cache):
                        if (isinstance(key, tuple) and key[-1] == code) or key == code:
                            cache.pop(key, None)
            self._revision += 1

    @staticmethod
    def _metadata_signature(path):
        try:
            stat = path.stat()
            return (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        except OSError:
            return None

    def revision(self):
        return self._revision

    @staticmethod
    def _hierarchy_field(fields, aliases, fallback=""):
        for key in aliases:
            value = fields.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
        return str(fallback or "").strip()

    @staticmethod
    def _split_hierarchy_name_code(value):
        raw = str(value or "").strip()
        match = re.match(r"^(.*?)\s*[（(]\s*([^（）()]+)\s*[）)]\s*$", raw)
        if match:
            return match.group(1).strip(), match.group(2).strip()
        return raw, ""

    def project_hierarchy(self, project):
        fields = project.get("source_fields") or {}
        def code_field(aliases, fallback=""):
            if fields.get("内部归档标识"):
                for key in aliases:
                    value = fields.get(key)
                    if value is not None and str(value).strip():
                        return str(value)
                return str(fallback or "")
            return self._hierarchy_field(fields, aliases, fallback)
        unit_combined = self._hierarchy_field(fields, ["单位工程名称及编码", "单位工程"])
        part_combined = self._hierarchy_field(fields, ["分部工程名称及编码", "分部工程", "分项工程"])
        unit_fallback_name, unit_fallback_code = self._split_hierarchy_name_code(unit_combined)
        part_fallback_name, part_fallback_code = self._split_hierarchy_name_code(part_combined)
        item_code = code_field(["分项工程编码", "分项工程编号"])
        explicit_unit_code = self._hierarchy_field(fields, ["单元工程编码", "单元工程编号", "单元编码"])
        node_kind = self._hierarchy_field(fields, ["节点类型"])
        if not node_kind:
            node_kind = "item" if item_code and not explicit_unit_code else "unit"
        unit_name_fallback = "" if node_kind in {"item", "batch"} else project.get("project_name")
        unit_code_fallback = "" if node_kind in {"item", "batch"} else (project.get("display_project_code") or project.get("project_code"))
        return {
            "contract_name": code_field(["合同工程名称", "合同或标段名称", "标段名称"]),
            "unit_project_name": self._hierarchy_field(fields, ["单位工程名称"], unit_fallback_name),
            "unit_project_code": code_field(["单位工程编码", "单位工程编号"], unit_fallback_code),
            "sub_unit_name": self._hierarchy_field(fields, ["子单位工程名称"]),
            "sub_unit_code": code_field(["子单位工程编码", "子单位工程编号"]),
            "part_name": self._hierarchy_field(fields, ["分部工程名称", "分项工程名称"], part_fallback_name),
            "part_code": code_field(["分部工程编码", "分部工程编号", "分项工程编码"], part_fallback_code),
            "sub_part_name": self._hierarchy_field(fields, ["子分部工程名称"]),
            "sub_part_code": code_field(["子分部工程编码", "子分部工程编号"]),
            "item_name": self._hierarchy_field(fields, ["分项工程名称"]),
            "item_code": item_code,
            "node_kind": node_kind,
            "batch_code": code_field(["检验批编码", "检验批编号"]),
            "batch_name": self._hierarchy_field(fields, ["检验批名称"]),
            "archive_id": str(fields.get("内部归档标识") or ""),
            "parent_item_id": str(fields.get("父分项归档标识") or ""),
            "unit_name": self._hierarchy_field(fields, ["单元工程名称", "单元名称"], unit_name_fallback),
            "unit_code": self._hierarchy_field(fields, ["单元工程编码", "单元工程编号", "单元编码"], unit_code_fallback),
        }

    def part_key(self, hierarchy):
        identity = [
            active_engineering_project_id(),
            hierarchy.get("contract_name", ""),
            hierarchy.get("unit_project_name", ""),
            hierarchy.get("unit_project_code", ""),
            hierarchy.get("part_name", ""),
            hierarchy.get("part_code", ""),
        ]
        for optional_key in ("sub_unit_name", "sub_unit_code", "sub_part_name", "sub_part_code"):
            optional_value = str(hierarchy.get(optional_key) or "")
            if optional_value:
                identity.append(optional_value)
        return hashlib.sha256(json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()[:20]

    def slim_project(self, project):
        hierarchy = self.project_hierarchy(project)
        return {
            "project_code": project.get("project_code", ""),
            "display_project_code": project.get("display_project_code", ""),
            "project_name": project.get("project_name", ""),
            "photo_count": int(project.get("photo_count") or 0),
            "construction_photo_count": int(project.get("construction_photo_count") or 0),
            "supervision_photo_count": int(project.get("supervision_photo_count") or 0),
            "latest_upload": project.get("latest_upload", ""),
            "project_order": project.get("project_order"),
            "part_key": self.part_key(hierarchy),
            "division_type": hierarchy.get("node_kind", "unit"),
            "source_fields": self._public_source_fields(hierarchy),
        }

    def _public_source_fields(self, hierarchy):
        fields = {
            "合同工程名称": hierarchy["contract_name"],
            "单位工程名称": hierarchy["unit_project_name"],
            "单位工程编码": hierarchy["unit_project_code"],
            "分部工程名称": hierarchy["part_name"],
            "分部工程编码": hierarchy["part_code"],
            "单元工程名称": hierarchy["unit_name"],
            "单元工程编码": hierarchy["unit_code"],
        }
        if hierarchy.get("node_kind") in {"item", "batch"}:
            fields.update({
                "子单位工程名称": hierarchy.get("sub_unit_name", ""),
                "子单位工程编码": hierarchy.get("sub_unit_code", ""),
                "子分部工程名称": hierarchy.get("sub_part_name", ""),
                "子分部工程编码": hierarchy.get("sub_part_code", ""),
                "分项工程名称": hierarchy.get("item_name", ""),
                "分项工程编码": hierarchy.get("item_code", ""),
                "节点类型": hierarchy.get("node_kind"),
                "检验批名称": hierarchy.get("batch_name", ""),
                "检验批编码": hierarchy.get("batch_code", ""),
                "内部归档标识": hierarchy.get("archive_id", ""),
                "父分项归档标识": hierarchy.get("parent_item_id", ""),
            })
        return fields

    def hierarchy_snapshot(self):
        cache_key = active_engineering_project_id()
        cached = self._hierarchy_cache.get(cache_key)
        if cached is not None:
            return cached
        projects = self.list_projects()
        contracts = {}
        dashboard = {"project_count": 0, "photo_count": 0, "construction_photo_count": 0, "supervision_photo_count": 0}
        for project in projects:
            hierarchy = self.project_hierarchy(project)
            if not hierarchy["contract_name"] or not hierarchy["unit_project_name"] or not hierarchy["part_name"]:
                continue
            dashboard["project_count"] += 1
            for field in ("photo_count", "construction_photo_count", "supervision_photo_count"):
                dashboard[field] += int(project.get(field) or 0)
            contract = contracts.setdefault(hierarchy["contract_name"], {
                "name": hierarchy["contract_name"], "photo_count": 0, "construction_photo_count": 0,
                "supervision_photo_count": 0, "unit_count": 0, "units": {},
            })
            unit_identity = (
                hierarchy["unit_project_name"], hierarchy["unit_project_code"],
                hierarchy.get("sub_unit_name", ""), hierarchy.get("sub_unit_code", ""),
            )
            unit_label = " / ".join(
                part for part in (hierarchy["unit_project_name"], hierarchy.get("sub_unit_name", "")) if part
            )
            unit = contract["units"].setdefault(unit_identity, {
                "name": unit_label, "code": hierarchy["unit_project_code"],
                "photo_count": 0, "construction_photo_count": 0, "supervision_photo_count": 0,
                "unit_count": 0, "parts": {},
            })
            part_identity = (
                hierarchy["part_name"], hierarchy["part_code"],
                hierarchy.get("sub_part_name", ""), hierarchy.get("sub_part_code", ""),
            )
            part_label = " / ".join(
                part for part in (hierarchy["part_name"], hierarchy.get("sub_part_name", "")) if part
            )
            part = unit["parts"].setdefault(part_identity, {
                "name": part_label, "code": hierarchy["part_code"],
                "part_key": self.part_key(hierarchy), "photo_count": 0,
                "construction_photo_count": 0, "supervision_photo_count": 0, "unit_count": 0,
            })
            for node in (contract, unit, part):
                node["photo_count"] += int(project.get("photo_count") or 0)
                node["construction_photo_count"] += int(project.get("construction_photo_count") or 0)
                node["supervision_photo_count"] += int(project.get("supervision_photo_count") or 0)
                node["unit_count"] += 1
        result = []
        for contract in contracts.values():
            units = []
            for unit in contract.pop("units").values():
                unit["parts"] = list(unit["parts"].values())
                units.append(unit)
            contract["units"] = units
            result.append(contract)
        snapshot = {"hierarchy": result, "dashboard": dashboard}
        self._hierarchy_cache[cache_key] = snapshot
        return snapshot

    def projects_for_part(self, part_key, query=""):
        cache_key = (str(part_key or ""), str(query or ""), self._revision)
        cached = self._part_units_cache.get(cache_key)
        if cached is not None:
            return cached
        query_text = str(query or "").strip().lower()
        matches = []
        for project in self.list_projects():
            hierarchy = self.project_hierarchy(project)
            if self.part_key(hierarchy) != str(part_key or ""):
                continue
            slim = self.slim_project(project)
            if query_text and query_text not in json.dumps(slim, ensure_ascii=False).lower():
                continue
            matches.append(slim)
        self._part_units_cache[cache_key] = matches
        return matches

    def _safe_code(self, code):
        cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", str(code or "").strip())
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-")
        if not cleaned or cleaned in {".", ".."}:
            raise ValueError("项目划分编码不能为空或无效")
        return cleaned[:100]

    def _project_dir(self, project_code):
        return self.root / self._safe_code(project_code)

    def _photos_dir(self, project_code):
        return self._project_dir(project_code) / "photos"

    def _metadata_path(self, project_code):
        return self._project_dir(project_code) / "metadata.json"

    def _read_metadata(self, project_code):
        path = self._metadata_path(project_code)
        key = self._safe_code(project_code)
        signature = self._metadata_signature(path)
        with self._cache_lock:
            cached = self._metadata_cache.get(key)
            if signature is not None and cached is not None and cached[0] == signature:
                self._metadata_cache.move_to_end(key)
                return copy.deepcopy(cached[1])
        for attempt in range(6):
            try:
                with path.open("r", encoding="utf-8") as f:
                    data = json.load(f)
                break
            except PermissionError:
                # Atomic replacement on Windows can briefly deny a new reader.
                # A busy existing file is never an empty/new photo collection.
                if attempt == 5:
                    raise
                time.sleep(0.01 * (attempt + 1))
            except FileNotFoundError:
                if signature is not None:
                    if attempt == 5:
                        raise
                    time.sleep(0.01 * (attempt + 1))
                    continue
                return {"project_code": key, "project_name": key, "keywords": "", "source_fields": {}, "photos": []}
            except json.JSONDecodeError as exc:
                raise ValueError("单元资料记录无法解析，已保留原文件，请核查或从备份恢复") from exc
        if not isinstance(data, dict) or not isinstance(data.get("photos", []), list):
            raise ValueError("单元资料记录格式异常，已保留原文件")
        data.setdefault("project_code", self._safe_code(project_code))
        data.setdefault("project_name", data["project_code"])
        data.setdefault("keywords", "")
        data.setdefault("source_fields", {})
        data.setdefault("photos", [])
        # 两级照片分类：单元级（process_name 空）+ 工序级（process_name 非空）
        data.setdefault("division_type", "unit")
        data.setdefault("processes", [])
        if not isinstance(data.get("processes"), list):
            data["processes"] = []
        data["processes"] = [str(p).strip() for p in data["processes"] if str(p).strip()]
        for photo in data.get("photos", []):
            if isinstance(photo, dict):
                photo.setdefault("process_name", "")
                photo.setdefault("process_code", "")
        # Check again after reading: do not label a concurrently replaced file with
        # the old snapshot's fingerprint. Always return a caller-owned mutable copy.
        if signature is not None and signature == self._metadata_signature(path) and signature[1] <= 4 * 1024 * 1024:
            with self._cache_lock:
                self._metadata_cache[key] = (signature, copy.deepcopy(data))
                self._metadata_cache.move_to_end(key)
                while len(self._metadata_cache) > 16:
                    self._metadata_cache.popitem(last=False)
        return data

    def _write_metadata(self, project_code, data):
        project_dir = self._project_dir(project_code)
        project_dir.mkdir(parents=True, exist_ok=True)
        self._photos_dir(project_code).mkdir(parents=True, exist_ok=True)
        destination = self._metadata_path(project_code)
        temporary = destination.with_name(f".metadata-{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            # Windows readers/antivirus can briefly hold a non-delete-shared
            # handle. Retry only access conflicts, with a small bounded delay;
            # never remove the previous file or claim success after failure.
            for attempt in range(6):
                try:
                    os.replace(temporary, destination)
                    break
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        finally:
            temporary.unlink(missing_ok=True)
        self.invalidate_projects_cache(project_code)

    def _photo_url(self, project_code, filename):
        return f"/photos/{self._safe_code(project_code)}/{filename}"

    def _thumb_url(self, project_code, filename):
        return f"/thumbs/{self._safe_code(project_code)}/{self._thumb_filename(filename)}"

    # ------------------------------------------------------------ 缩略图
    THUMB_SUFFIX = "thumb_"
    THUMB_MAX_SIDE = 480
    THUMB_QUALITY = 80
    # v2: 缩略图名保留原图扩展名，并记录源文件签名。显示编号（如 SY001）
    # 会在删除/重排后被复用，绝不能再把编号文件名当作永久缓存身份。
    THUMB_CACHE_VERSION = 2
    PHOTO_MAX_SIDE = 3200
    PHOTO_MAX_BYTES = 300 * 1024
    PHOTO_MIN_TARGET_BYTES = 72 * 1024
    PHOTO_JPEG_QUALITY = 88

    def _thumb_filename(self, filename):
        # 保留原图扩展名，避免同一显示编号先后使用 JPG/PNG 时共用一个缓存文件。
        # 例：construction-...-SY001.jpg -> thumb_construction-...-SY001.jpg.webp
        name = Path(str(filename)).name
        return f"{self.THUMB_SUFFIX}{name}.webp"

    def _originals_dir(self, project_code):
        """每个单元独立保存永久原图；随工程备份移动，不参与日常列表扫描。"""
        return self._project_dir(project_code) / "_originals"

    def _original_path(self, project_code, filename):
        return self._originals_dir(project_code) / Path(str(filename)).name

    def _find_original(self, project_code, thumb_filename):
        """根据缩略图名反查原图；兼容 v1 不含原图扩展名的旧缩略图名。"""
        name = Path(str(thumb_filename)).name
        if not name.startswith(self.THUMB_SUFFIX):
            return None
        payload = name[len(self.THUMB_SUFFIX):]
        if payload.lower().endswith('.webp'):
            payload = payload[:-5]
        photos_dir = self._photos_dir(project_code)
        # v2 缩略图把原图完整文件名编码在 thumb 名内，可以精确定位，不猜扩展名。
        exact = photos_dir / Path(payload).name
        if exact.suffix.lower() in IMAGE_EXTENSIONS and exact.is_file():
            return exact
        # v1 兼容：thumb_<stem>.webp，只能按 stem 回查已有图片。
        legacy_stem = Path(payload).stem
        candidates = [
            candidate for ext in sorted(IMAGE_EXTENSIONS)
            if (candidate := photos_dir / f"{legacy_stem}{ext}").is_file()
        ]
        # 同 stem 出现多个扩展名时不能猜，避免把 A 照片的缩略图套到 B 照片。
        return candidates[0] if len(candidates) == 1 else None

    def _thumbnail_source_signature(self, original):
        stat = original.stat()
        identity = (
            f"{self.THUMB_CACHE_VERSION}:{original.name}:"
            f"{stat.st_mtime_ns}:{stat.st_size}:{getattr(stat, 'st_ino', 0)}"
        )
        return hashlib.sha256(identity.encode('utf-8')).hexdigest()[:24]

    def _thumbnail_signature_path(self, thumb_path):
        return thumb_path.with_name(thumb_path.name + '.source')

    def _ensure_thumbnail(self, project_code, filename):
        """保证缩略图与当前源文件一致；旧缓存或源文件变化时自动重建。"""
        try:
            from PIL import Image, ImageOps
        except Exception:
            return False

        temp_path = None
        signature_temp = None
        try:
            photos_dir = self._photos_dir(project_code)
            name = Path(str(filename)).name
            if name.startswith(self.THUMB_SUFFIX):
                thumb_name = name
                original = self._find_original(project_code, thumb_name)
            else:
                thumb_name = self._thumb_filename(name)
                original = photos_dir / name
            if original is None or not original.is_file():
                return False
            thumb_path = photos_dir / thumb_name
            signature_path = self._thumbnail_signature_path(thumb_path)
            source_signature = self._thumbnail_source_signature(original)
            if thumb_path.is_file():
                try:
                    if signature_path.read_text(encoding='ascii').strip() == source_signature:
                        return True
                except (OSError, UnicodeError):
                    pass
                # 旧缩略图没有签名，或同编号源文件已被替换：必须重建，不能继续显示旧图。

            with Image.open(original) as img:
                img = ImageOps.exif_transpose(img)
                img.thumbnail((self.THUMB_MAX_SIDE, self.THUMB_MAX_SIDE), Image.LANCZOS)
                if img.mode not in ("RGB", "L"):
                    img = img.convert("RGB")
                thumb_path.parent.mkdir(parents=True, exist_ok=True)
                temp_path = thumb_path.with_name(f".{thumb_path.name}.{uuid.uuid4().hex}.tmp")
                img.save(temp_path, "WEBP", quality=self.THUMB_QUALITY, method=4)
                os.replace(temp_path, thumb_path)
                temp_path = None
            signature_temp = signature_path.with_name(
                f".{signature_path.name}.{uuid.uuid4().hex}.tmp"
            )
            signature_temp.write_text(source_signature, encoding='ascii')
            os.replace(signature_temp, signature_path)
            signature_temp = None
            return True
        except Exception:
            return False
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
            if signature_temp is not None:
                signature_temp.unlink(missing_ok=True)

    def _encode_jpeg_to_budget(self, image, target_bytes):
        """逐级调质量和像素，优先保清晰度，并确保不超过目标大小。"""
        from PIL import Image

        if image.mode not in {"RGB", "L"}:
            if "A" in image.getbands():
                background = Image.new("RGB", image.size, "white")
                background.paste(image, mask=image.getchannel("A"))
                image = background
            else:
                image = image.convert("RGB")
        if max(image.size) > self.PHOTO_MAX_SIDE:
            image.thumbnail((self.PHOTO_MAX_SIDE, self.PHOTO_MAX_SIDE), Image.LANCZOS)
        best = b""
        working = image
        while True:
            for quality in (88, 84, 80, 76, 72, 68, 64, 60, 56, 52):
                output = io.BytesIO()
                working.save(
                    output,
                    "JPEG",
                    quality=quality,
                    subsampling=2,
                    optimize=True,
                    progressive=True,
                )
                payload = output.getvalue()
                if not best or len(payload) < len(best):
                    best = payload
                if len(payload) <= target_bytes:
                    return payload, working.size
            if max(working.size) <= 1280:
                return best, working.size
            next_size = (max(960, int(working.width * 0.84)), max(720, int(working.height * 0.84)))
            resized = working.copy()
            resized.thumbnail(next_size, Image.LANCZOS)
            if resized.size == working.size:
                return best, working.size
            working = resized

    def _encode_png_to_budget(self, image, target_bytes):
        """PNG 保持格式；通过调色板和逐级缩放控制体积。"""
        from PIL import Image

        if max(image.size) > self.PHOTO_MAX_SIDE:
            image.thumbnail((self.PHOTO_MAX_SIDE, self.PHOTO_MAX_SIDE), Image.LANCZOS)
        working = image
        best = b""
        while True:
            candidates = [working]
            if working.mode not in {"P", "1"}:
                converted = working.convert("RGBA" if "A" in working.getbands() else "RGB")
                candidates.extend([
                    converted.quantize(colors=256, method=Image.Quantize.FASTOCTREE),
                    converted.quantize(colors=128, method=Image.Quantize.FASTOCTREE),
                    converted.quantize(colors=64, method=Image.Quantize.FASTOCTREE),
                ])
            for candidate in candidates:
                output = io.BytesIO()
                candidate.save(output, "PNG", optimize=True, compress_level=9)
                payload = output.getvalue()
                if not best or len(payload) < len(best):
                    best = payload
                if len(payload) <= target_bytes:
                    return payload, working.size
            if max(working.size) <= 640:
                return best, working.size
            resized = working.copy()
            resized.thumbnail((max(640, int(working.width * 0.82)), max(480, int(working.height * 0.82))), Image.LANCZOS)
            if resized.size == working.size:
                return best, working.size
            working = resized

    def _save_optimized_upload(self, file_storage, target):
        """永久备份原图，并生成约原文件四分之一且最大 300KB 的日常使用图。"""
        original_bytes = 0
        try:
            file_storage.stream.seek(0)
            raw = file_storage.stream.read()
            original_bytes = len(raw)
            file_storage.stream.seek(0)
        except Exception:
            raw = b""
        if not raw:
            file_storage.save(target)
            stored_bytes = target.stat().st_size if target.exists() else 0
            return {"original_bytes": original_bytes, "stored_bytes": stored_bytes, "optimized": False}
        try:
            from PIL import Image, ImageOps

            project_code = target.parent.parent.name
            backup_path = self._original_path(project_code, target.name)
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            if not backup_path.exists():
                temp_backup = backup_path.with_suffix(backup_path.suffix + ".tmp")
                temp_backup.write_bytes(raw)
                os.replace(temp_backup, backup_path)
            intake_sha256 = hashlib.sha256(raw).hexdigest()

            with Image.open(io.BytesIO(raw)) as opened:
                image = ImageOps.exif_transpose(opened)
                image.load()
                pixel_size = image.size
                if len(raw) <= self.PHOTO_MAX_BYTES and max(image.size) <= self.PHOTO_MAX_SIDE:
                    optimized = raw
                else:
                    target_bytes = min(self.PHOTO_MAX_BYTES, max(self.PHOTO_MIN_TARGET_BYTES, len(raw) // 4))
                    if target.suffix.lower() in {".jpg", ".jpeg"}:
                        optimized, pixel_size = self._encode_jpeg_to_budget(image, target_bytes)
                    else:
                        optimized, pixel_size = self._encode_png_to_budget(image, target_bytes)
            use_optimized = len(optimized) < len(raw)
            payload = optimized if use_optimized else raw
            target.parent.mkdir(parents=True, exist_ok=True)
            temp_target = target.with_suffix(target.suffix + ".tmp")
            temp_target.write_bytes(payload)
            os.replace(temp_target, target)
            return {
                "original_bytes": len(raw),
                "stored_bytes": len(payload),
                "optimized": use_optimized,
                "pixel_width": pixel_size[0],
                "pixel_height": pixel_size[1],
                "original_backup": backup_path.name,
                "intake_sha256": intake_sha256,
            }
        except Exception:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            return {"original_bytes": len(raw), "stored_bytes": len(raw), "optimized": False}

    def _save_exact_mobile_original(self, file_storage, target):
        """把服务器中转的手机原图原字节落盘，不压缩、不改编码。"""
        file_storage.stream.seek(0)
        raw = file_storage.stream.read()
        file_storage.stream.seek(0)
        if not raw:
            raise ValueError("手机原图为空")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".mobile.tmp")
        try:
            temporary.write_bytes(raw)
            os.replace(temporary, target)
        except Exception:
            # 磁盘满、杀毒软件占用或原子替换失败时，不留下会被误认
            # 为已归档照片的半成品。服务器回执因此不会发生。
            temporary.unlink(missing_ok=True)
            raise
        return {
            "original_bytes": len(raw),
            "stored_bytes": len(raw),
            "optimized": False,
            "original_backup": "",
            "intake_sha256": hashlib.sha256(raw).hexdigest(),
            "exact_original": True,
        }

    def repair_mobile_original(self, project_code, photo_uuid, raw, details, original_name=""):
        """按永久 UUID 原子修复缺失/损坏的手机原图，成功后更新元数据。"""
        raw = bytes(raw or b"")
        expected_sha = str((details or {}).get("sha256") or "").strip().lower()
        expected_size = int((details or {}).get("size_bytes") or len(raw))
        if not raw or len(raw) != expected_size or hashlib.sha256(raw).hexdigest() != expected_sha:
            raise ValueError("待修复手机原图完整性校验失败")
        with self._project_write_lock(project_code):
            data = self._read_metadata(project_code)
            photo = next(
                (
                    item for item in data.get("photos", [])
                    if str(item.get("photo_uuid") or "").strip() == str(photo_uuid or "").strip()
                ),
                None,
            )
            if not photo:
                raise ValueError("找不到待修复的手机影像 UUID")
            filename = Path(str(photo.get("filename") or "")).name
            if not filename:
                raise ValueError("待修复手机影像缺少本地文件名")
            target = self._photos_dir(project_code) / filename
            if target.is_symlink():
                raise ValueError("拒绝修复符号链接影像文件")
            expected_extension = str((details or {}).get("extension") or "").lower()
            target_extension = target.suffix.lower()
            extension_matches = (
                expected_extension == target_extension
                or expected_extension == ".jpg" and target_extension == ".jpeg"
            )
            if not extension_matches:
                raise ValueError("服务器原图格式与本地影像扩展名不一致，已保留服务器原图")

            backup_name = ""
            if target.exists():
                backup_dir = self._project_dir(project_code) / "_mobile_sync_backups"
                backup_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                backup = backup_dir / f"corrupt-before-repair-{photo_uuid}-{stamp}{target.suffix.lower()}"
                shutil.copy2(target, backup)
                backup_name = backup.name

            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix(target.suffix + ".mobile-repair.tmp")
            try:
                temporary.write_bytes(raw)
                os.replace(temporary, target)
            except Exception:
                temporary.unlink(missing_ok=True)
                raise
            if target.stat().st_size != expected_size or hashlib.sha256(target.read_bytes()).hexdigest() != expected_sha:
                raise ValueError("手机原图修复落盘后校验失败，未发送服务器回执")

            photo.update({
                "mobile_original_received": True,
                "mobile_original_name": str(original_name or photo.get("mobile_original_name") or filename),
                "mobile_original_size_bytes": expected_size,
                "mobile_repair_backup": backup_name,
                "sha256": expected_sha,
                "stored_bytes": expected_size,
                "original_bytes": expected_size,
                "optimized": False,
                "pixel_width": int((details or {}).get("width") or photo.get("pixel_width") or 0),
                "pixel_height": int((details or {}).get("height") or photo.get("pixel_height") or 0),
            })
            thumb = target.parent / self._thumb_filename(filename)
            thumb.unlink(missing_ok=True)
            self._ensure_thumbnail(project_code, filename)
            self._write_metadata(project_code, data)
            return self._photo_item(data, photo)

    def _normalize_category(self, category):
        category = str(category or "construction").strip()
        return category if category in PHOTO_CATEGORIES else "construction"

    def _normalize_orientation(self, orientation):
        orientation = str(orientation or "landscape").strip()
        return orientation if orientation in PHOTO_ORIENTATIONS else "landscape"

    def _photo_filename(self, category, archive_id, ext, scope_code=""):
        ext = ".jpg" if ext == ".jpeg" else ext
        if scope_code:
            return f"{category}-{scope_code}-{safe_project_code(archive_id)}{ext}"
        return f"{category}-{safe_project_code(archive_id)}{ext}"

    def _id_number(self, photo_id):
        text = str(photo_id or "")
        match = re.search(r"(\d+)(?!.*\d)", text)
        if match:
            return int(match.group(1))
        if text.isdigit():
            return int(text)
        return 0

    def _next_id(self, project_code, category, process_name="", process_code=""):
        category = self._normalize_category(category)
        meta = self._read_metadata(project_code)
        process_name = str(process_name or "").strip()
        # 调用方不能只靠 GY 编码把单元照片塞进工序编号空间。
        process_code = self._process_code(meta, process_name) if process_name else ""
        used = set()
        candidate_photo = {"process_name": process_name, "process_code": process_code}
        target_scope = self._sequence_scope(meta, candidate_photo, category)
        scope_process_code = process_code
        for photo in meta.get("photos", []):
            photo_category = self._normalize_category(photo.get("category"))
            if photo_category == category and self._sequence_scope(meta, photo, category) == target_scope:
                used.add(self._id_number(photo.get("id")))
        photos_dir = self._photos_dir(project_code)
        if photos_dir.exists():
            for file_path in photos_dir.iterdir():
                if file_path.suffix.lower() not in IMAGE_EXTENSIONS:
                    continue
                stem = file_path.stem
                if stem.startswith(f"{category}-"):
                    if target_scope[1]:
                        if scope_process_code and scope_process_code not in stem:
                            continue
                    elif re.search(r"-GY\d+-", stem):
                        # 单元级作用域：跳过工序级文件（文件名含 -GYxxx-）
                        continue
                    used.add(self._id_number(stem.rsplit("-", 1)[-1]))
                elif category == "construction" and stem.isdigit():
                    used.add(int(stem))
        n = numbering_start(category)
        while n in used:
            n += 1
        return self._archive_id_for_photo(meta, candidate_photo, category, n)

    def _photo_item(self, data, photo):
        item = dict(photo)
        category = self._normalize_category(item.get("category"))
        item["category"] = category
        item["category_label"] = PHOTO_CATEGORY_LABELS[category]
        item.setdefault("title", "")
        item.setdefault("photo_date", "")
        item.setdefault("photographer", "")
        item.setdefault("description", "")
        item.setdefault("process_name", "")
        item.setdefault("process_code", "")
        item.setdefault("uploaded_by", "")
        item.setdefault("photographer_account_id", "")
        item.setdefault("uploaded_by_account_id", "")
        item.setdefault("project_owner_account_id", "")
        item.setdefault("capture_source", "")
        item["rotation"] = normalize_photo_rotation(item.get("rotation"))
        orientation = self._normalize_orientation(item.get("orientation"))
        item["orientation"] = orientation
        item["orientation_label"] = PHOTO_ORIENTATION_LABELS[orientation]
        # 用原图文件的修改时间做版本号，文件名被复用（如删除后重排）时浏览器不会拿到旧缓存
        version = ""
        try:
            original_path = self._photos_dir(data["project_code"]) / item["filename"]
            stamp = original_path.stat()
            # Same-second renumbering may reuse a filename for another UUID.
            identity = f"{item.get('photo_uuid', '')}:{stamp.st_mtime_ns}:{stamp.st_size}:{stamp.st_ino}"
            version = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
        except OSError:
            version = ""
        query = f"?v={version}" if version else ""
        item["url"] = self._photo_url(data["project_code"], item["filename"]) + query
        item["thumb_url"] = self._thumb_url(data["project_code"], item["filename"]) + query
        item["project_code"] = data["project_code"]
        item["project_name"] = data.get("project_name", data["project_code"])
        return item

    def _project_unit_order(self, data):
        fields = data.get("source_fields", {}) if isinstance(data, dict) else {}
        for key in ("项目划分顺序", "项目划分行号"):
            try:
                value = int(str(fields.get(key) or "").strip())
                if value > 0:
                    return value
            except (TypeError, ValueError):
                pass
        return 1

    def _process_code(self, data, process_name):
        processes = data.get("processes") or (data.get("source_fields") or {}).get("工序名称列表") or []
        if isinstance(processes, str):
            processes = [p.strip() for p in processes.split("、") if p.strip()]
        process_name = str(process_name or "").strip()
        try:
            index = processes.index(process_name) + 1
        except ValueError:
            index = 1
        return f"GY{index:03d}"

    def _sequence_scope(self, data, photo, category):
        category = self._normalize_category(category)
        photo = photo or {}
        process_name = str(photo.get("process_name") or "").strip()
        # 工序归属以“工序名称”作为唯一事实来源。旧数据偶有仅残留 GYxxx
        # 编码的情况；那仍是单元照片，不能被错编为 SYGX/JYGX。
        process_code = self._process_code(data, process_name) if process_name else ""
        return (category, process_code)

    def _numbering_snapshot(self):
        """One immutable-by-convention settings snapshot per operation, never a global cache."""
        settings = dict(read_engineering_settings())
        settings["numbering_rules"] = settings.get("numbering_rules") or read_numbering_rules()
        return settings

    def _numbering_is_current(self, data, settings):
        """Validate metadata only; edits must still repair legacy/gapped numbering.

        No image stat, directory scan, rename or thumbnail generation is needed
        when an ordinary unit already follows the current numbering policy.
        """
        counters = {}
        for photo in data.get("photos", []):
            category = self._normalize_category(photo.get("category"))
            process_name = str(photo.get("process_name") or "").strip()
            process_code = self._process_code(data, process_name) if process_name else ""
            scope = (category, process_code)
            index = counters.get(scope, numbering_start(category, settings["numbering_rules"]) - 1) + 1
            counters[scope] = index
            expected_id = self._archive_id_for_photo(data, photo, category, index, settings=settings)
            filename = str(photo.get("filename") or "")
            expected_name = self._photo_filename(category, expected_id, Path(filename).suffix.lower() or ".jpg", process_code)
            if (str(photo.get("id") or "") != expected_id or filename != expected_name
                    or photo.get("process_name", "") != process_name
                    or photo.get("process_code", "") != process_code):
                return False
        return True

    def _archive_id_for_photo(self, data, photo, category, sequence, settings=None):
        category = self._normalize_category(category)
        photo = photo or {}
        process_name = str(photo.get("process_name") or "").strip()
        process_code = self._process_code(data, process_name) if process_name else ""
        settings = self._numbering_snapshot() if settings is None else settings
        rules = settings.get("numbering_rules") or read_numbering_rules()
        rule = rules.get(category) or DEFAULT_NUMBERING_RULES[category]
        try:
            digits = max(1, min(8, int(rule.get("digits", 3))))
        except (TypeError, ValueError):
            digits = 3
        process_name = str((photo or {}).get("process_name") or "").strip()
        process_code = str((photo or {}).get("process_code") or "").strip() or self._process_code(data, process_name)
        unit_order_digits = int(settings.get("unit_order_digits") or 3)
        unit_order = f"{self._project_unit_order(data):0{unit_order_digits}d}"
        use_process = bool(process_name)
        if settings.get("numbering_mode") == "unit_order":
            if use_process:
                template = rule.get("process_template") or "{unit_order}-{process_code}-{category}{seq}"
            else:
                template = rule.get("unit_template") or "{unit_order}-{category}{seq}"
            unit_code = unit_order
        else:
            template = rule.get("process_template" if use_process else "unit_template") or rule.get("template") or DEFAULT_NUMBERING_RULES[category]["template"]
            unit_code = data.get("display_project_code") or data.get("project_code")
        try:
            photo_prefix = safe_project_code(unit_code)
        except ValueError:
            if not (data.get("source_fields") or {}).get("内部归档标识"):
                raise
            photo_prefix = safe_project_code(data["project_code"])
        if (data.get("source_fields") or {}).get("内部归档标识") and len(photo_prefix) > 64:
            # Keep room for the sequence suffix; filename sanitization must not
            # truncate two distinct photo IDs to the same on-disk filename.
            photo_prefix = photo_prefix[:40] + "-" + hashlib.sha256(str(unit_code).encode("utf-8")).hexdigest()[:16]
        return str(template).format(
            code=photo_prefix,
            unit_code=photo_prefix,
            unit_order=unit_order,
            process_code=process_code,
            process_order=process_code,
            category="JY" if category == "supervision" else "SY",
            seq=f"{int(sequence):0{digits}d}",
        )

    def _repair_renumber_leftovers(self, project_code):
        """把上次重新编号中断遗留的 .renumber-* 临时文件恢复为记录引用的正式名。

        只做文件改名与缩略图补生成，不改动 metadata.json、编号和顺序，
        保证记录与文件始终一致，避免照片“记录在、文件找不到”。
        """
        photos_dir = self._photos_dir(project_code)
        if not photos_dir.is_dir():
            return 0
        restored = 0
        for temp_path in sorted(photos_dir.glob(".renumber-*")):
            m = re.match(r"^\.renumber-\d+-(.+)$", temp_path.name)
            if not m:
                continue
            target_name = m.group(1)
            target_path = photos_dir / target_name
            if target_path.exists():
                # 目标已存在：记录与实际文件已对齐，残留临时文件不动，避免覆盖
                continue
            try:
                temp_path.rename(target_path)
            except OSError:
                continue
            self._ensure_thumbnail(project_code, target_name)
            restored += 1
        return restored

    def _renumber_category(self, project_code, data, category, settings=None):
        """Move images AND originals through a disjoint namespace before publishing.

        Original backup names can form cycles when a photo changes process. Never
        overwrite an occupied destination, and persist metadata before discarding
        the recovery map. Caller holds the unit write lock throughout.
        """
        settings = self._numbering_snapshot() if settings is None else settings
        category = self._normalize_category(category)
        photos_dir = self._photos_dir(project_code)
        self._repair_renumber_leftovers(project_code)
        counters, plans, moves = {}, [], []
        first_sequence = numbering_start(category, settings["numbering_rules"])
        for photo in data.get("photos", []):
            if self._normalize_category(photo.get("category")) != category:
                continue
            before = dict(photo)
            process_name = str(photo.get("process_name") or "").strip()
            process_code = self._process_code(data, process_name) if process_name else ""
            candidate = {**photo, "process_name": process_name, "process_code": process_code}
            scope = (category, process_code)
            index = counters.get(scope, first_sequence - 1) + 1
            counters[scope] = index
            new_id = self._archive_id_for_photo(data, candidate, category, index, settings=settings)
            old_name = str(photo.get("filename") or "")
            new_name = self._photo_filename(category, new_id, Path(old_name).suffix.lower() or ".jpg", process_code)
            normalized = {"id": new_id, "filename": new_name, "category": category,
                          "category_label": PHOTO_CATEGORY_LABELS[category],
                          "process_name": process_name, "process_code": process_code}
            if new_name == old_name and str(photo.get("id") or "") == new_id:
                photo.update(normalized)
                continue
            plan = {"photo": photo, "before": before, "after": normalized}
            plans.append(plan)
            old_image, new_image = photos_dir / Path(old_name).name, photos_dir / new_name
            if old_image.is_file() and old_image != new_image:
                moves.append({"old": old_image, "new": new_image})
            old_backup_name = str(photo.get("original_backup") or "")
            if old_backup_name:
                old_backup = self._original_path(project_code, old_backup_name)
                new_backup = self._original_path(project_code, new_name)
                if old_backup.is_file():
                    normalized["original_backup"] = new_name
                    if old_backup != new_backup:
                        moves.append({"old": old_backup, "new": new_backup})
        if not plans:
            return
        sources = [item["old"] for item in moves]
        destinations = [item["new"] for item in moves]
        if len(set(sources)) != len(sources) or len(set(destinations)) != len(destinations):
            raise ValueError("照片或原图备份引用重复，已停止重编号，未覆盖任何文件")
        for target in destinations:
            if target.exists() and target not in sources:
                raise ValueError("重编号目标存在未归属文件，已停止操作并保留原文件")
        stage_root = self._project_dir(project_code) / "_renumber_staging" / uuid.uuid4().hex
        stage_root.mkdir(parents=True, exist_ok=False)
        for index, item in enumerate(moves):
            item["stage"] = stage_root / f"stage-{index}{item['old'].suffix}"
            item["rollback"] = stage_root / f"rollback-{index}{item['old'].suffix}"
            item["current"] = item["old"]
        (stage_root / "recovery.json").write_text(json.dumps({
            "project_code": project_code,
            "moves": [{key: str(item[key]) for key in ("old", "new", "stage", "rollback")} for item in moves],
            "records": [{"before": item["before"], "after": item["after"]} for item in plans],
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        def rename_preserving(source, target):
            for attempt in range(6):
                try:
                    if target.exists():
                        raise FileExistsError(f"目标文件已存在，拒绝覆盖：{target}")
                    source.rename(target)
                    return
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.01 * (attempt + 1))

        try:
            for item in moves:
                rename_preserving(item["old"], item["stage"])
                item["current"] = item["stage"]
            for item in moves:
                rename_preserving(item["stage"], item["new"])
                item["current"] = item["new"]
            for item in plans:
                item["photo"].update(item["after"])
            self._write_metadata(project_code, data)
        except Exception as exc:
            rollback_errors = []
            for item in moves:
                if item["current"] == item["old"]:
                    continue
                try:
                    rename_preserving(item["current"], item["rollback"])
                    item["current"] = item["rollback"]
                except Exception as problem:
                    rollback_errors.append(str(problem))
            for item in moves:
                if item["current"] == item["old"]:
                    continue
                try:
                    rename_preserving(item["current"], item["old"])
                    item["current"] = item["old"]
                except Exception as problem:
                    rollback_errors.append(str(problem))
            for item in plans:
                item["photo"].clear()
                item["photo"].update(item["before"])
            self.invalidate_projects_cache(project_code)
            if not rollback_errors:
                shutil.rmtree(stage_root, ignore_errors=True)
            detail = f"；恢复文件保留在 {stage_root}" if rollback_errors else "；文件已恢复至操作前"
            raise RuntimeError(f"重编号未完成：{exc}{detail}") from exc
        else:
            shutil.rmtree(stage_root, ignore_errors=True)
            for item in plans:
                for name in (item["before"].get("filename", ""), item["after"]["filename"]):
                    try:
                        (photos_dir / self._thumb_filename(name)).unlink(missing_ok=True)
                    except OSError:
                        pass
            for item in plans:
                self._ensure_thumbnail(project_code, item["after"]["filename"])

    def create_project(self, project_code, project_name=None, keywords="", source_fields=None, project_order=None):
        original_code = self._safe_code(project_code)
        safe_code = original_code
        if self._metadata_path(safe_code).exists():
            existing = self._read_metadata(safe_code)
            if not project_matches_engineering(existing):
                base_code = self._safe_code(f"{active_engineering_project_id()}__{original_code}")
                safe_code = base_code
                index = 2
                while self._metadata_path(safe_code).exists():
                    existing = self._read_metadata(safe_code)
                    if project_matches_engineering(existing):
                        break
                    safe_code = self._safe_code(f"{base_code}-{index}")
                    index += 1
        data = self._read_metadata(safe_code)
        data["project_code"] = safe_code
        data["display_project_code"] = original_code
        data["project_name"] = str(project_name or data.get("project_name") or safe_code).strip()
        data["keywords"] = str(keywords or data.get("keywords") or "").strip()
        data["engineering_project_id"] = active_engineering_project_id()
        municipal = municipal_rules.is_municipal_name(current_engineering_project().get("industry"))
        highway = highway_rules.is_highway_name(current_engineering_project().get("industry"))
        source_fields = dict(source_fields or data.get("source_fields") or {})
        legacy_unit = str(data.get("division_type") or "") == "unit" and bool(
            (data.get("source_fields") or {}).get("单元工程编码") or data.get("photos")
        )
        if (municipal or highway) and legacy_unit:
            return data
        if municipal or highway or str(source_fields.get("节点类型") or "") in {"item", "batch"}:
            data["standard_unit_name"] = ""
            kind = "batch" if source_fields.get("节点类型") == "batch" else "item"
            data["division_type"] = kind
            data["processes"] = []
            source_fields["节点类型"] = kind
            source_fields["工程专业"] = highway_rules.INDUSTRY_NAME if highway else municipal_rules.INDUSTRY_NAME
            source_fields["分项工程编码"] = source_fields.get("分项工程编码") or original_code
            source_fields["分项工程名称"] = source_fields.get("分项工程名称") or data["project_name"]
            source_fields.pop("匹配标准单元", None)
            source_fields["划分类型"] = "检验批" if kind == "batch" else "分项工程"
            if source_fields.get("内部归档标识"):
                data["display_project_code"] = source_fields.get("检验批编码") if kind == "batch" else source_fields.get("分项工程编码")
            source_fields["工序名称列表"] = ""
        else:
            match = match_standard_unit(data["project_name"])
            if source_fields:
                match["standard_unit_name"] = source_fields.get("匹配标准单元") or match.get("standard_unit_name", "")
            data["standard_unit_name"] = match.get("standard_unit_name", "")
            data["division_type"] = "unit"
            data["processes"] = []
            source_fields.setdefault("单元工程编码", original_code)
            source_fields["划分类型"] = "不划分工序单元"
            source_fields["工序名称列表"] = ""
        if project_order is not None:
            try:
                data["project_order"] = int(project_order)
            except (TypeError, ValueError):
                pass
        source_fields["内部项目编码"] = safe_code
        source_fields["工程项目ID"] = active_engineering_project_id()
        source_fields["工程项目名称"] = current_engineering_project().get("project_name", "")
        data["source_fields"] = source_fields
        data.setdefault("photos", [])
        self._write_metadata(safe_code, data)
        return data

    def list_projects(self, query="", include_other=False):
        engineering_id = active_engineering_project_id()
        revision = self._revision
        cache_key = (engineering_id, str(query or ""), bool(include_other))
        if cache_key in self._projects_cache:
            return self._projects_cache[cache_key]
        projects = []
        query_text = str(query or "").strip().lower()
        for project_dir in self.root.iterdir():
            if not project_dir.is_dir():
                continue
            if project_dir.name.startswith("_"):
                continue
            signature = self._metadata_signature(project_dir / "metadata.json")
            with self._cache_lock:
                cached = self._unit_summaries.get(project_dir.name)
            if signature is not None and cached is not None and cached[0] == signature:
                membership, item = cached[1], copy.deepcopy(cached[2])
            else:
                try:
                    data = self._read_metadata(project_dir.name)
                except Exception:
                    continue
                membership = {
                    "engineering_project_id": data.get("engineering_project_id", ""),
                    "source_fields": {"工程项目ID": (data.get("source_fields") or {}).get("工程项目ID", "")},
                }
                source_fields = data.get("source_fields", {})
                is_other_image = bool(source_fields.get(OTHER_IMAGE_MARKER))
                photos = data.get("photos", [])
                construction_photo_count = sum(1 for photo in photos if photo.get("category") != "supervision")
                supervision_photo_count = sum(1 for photo in photos if photo.get("category") == "supervision")
                item = {
                    "project_code": data.get("project_code", project_dir.name),
                    "display_project_code": data.get("display_project_code") or source_fields.get("单元工程编码") or data.get("project_code", project_dir.name),
                    "project_name": data.get("project_name", project_dir.name),
                    "keywords": data.get("keywords", ""),
                    "photo_count": len(photos),
                    "construction_photo_count": construction_photo_count,
                    "supervision_photo_count": supervision_photo_count,
                    "latest_upload": photos[-1].get("upload_time", "") if photos else "",
                    "source_fields": source_fields,
                    "standard_unit_name": data.get("standard_unit_name", ""),
                    "division_type": data.get("division_type", "unit"),
                    "processes": data.get("processes", []),
                    "project_order": data.get("project_order"),
                    "is_other_image": is_other_image,
                }
                if signature is not None and signature == self._metadata_signature(project_dir / "metadata.json"):
                    with self._cache_lock:
                        self._unit_summaries[project_dir.name] = (signature, membership, copy.deepcopy(item))
            if not project_matches_engineering(membership, engineering_id):
                continue
            if item["is_other_image"] and not include_other:
                continue
            haystack = json.dumps(item, ensure_ascii=False).lower()
            if not query_text or query_text in haystack:
                projects.append(item)
        result = sorted(projects, key=self._project_sort_key)
        if revision == self._revision:
            with self._cache_lock:
                if len(self._projects_cache) >= 32:
                    self._projects_cache.clear()
                self._projects_cache[cache_key] = result
        return result

    def _project_sort_key(self, item):
        order = item.get("project_order")
        try:
            order_value = int(order)
        except (TypeError, ValueError):
            order_value = 10**12
        return (
            order_value,
            str(item.get("project_code") or "").lower(),
            str(item.get("project_name") or "").lower(),
        )

    def get_project(self, project_code):
        data = self._read_metadata(project_code)
        if not project_matches_engineering(data):
            raise FileNotFoundError("项目不属于当前工程")
        return data

    def get_photos(self, project_code):
        code = self._safe_code(project_code)
        engineering_id = active_engineering_project_id()
        key = (engineering_id, code)
        path = self._metadata_path(code)
        signature = self._metadata_signature(path)
        with self._cache_lock:
            cached = self._photos_cache.get(key)
        if signature is not None and cached is not None and cached[0] == signature:
            if not project_matches_engineering(cached[2], engineering_id):
                raise FileNotFoundError("项目不属于当前工程")
            return copy.deepcopy(cached[1])
        data = self.get_project(code)
        if not project_matches_engineering(data, engineering_id):
            raise FileNotFoundError("项目不属于当前工程")
        items = [self._photo_item(data, photo) for photo in data.get("photos", [])]
        membership = {"engineering_project_id": data.get("engineering_project_id", ""), "source_fields": data.get("source_fields", {})}
        if signature is not None and signature == self._metadata_signature(path):
            with self._cache_lock:
                if len(self._photos_cache) >= 16:
                    self._photos_cache.clear()
                self._photos_cache[key] = (signature, copy.deepcopy(items), membership)
        return items

    def repair_legacy_process_photo_scopes(self, project_code):
        """修复历史带工序单元编号问题。

        - 没有工序名却带 GY 编码的照片，属于单元照片，不能错标为工序照片；
        - 旧版短编号 SYDY001 / GY001-SYGX001 补上项目划分单元编码。

        修复仅重编号和安全改名，不删除照片、不改变题名或拍摄信息。
        """
        cache_key = (active_engineering_project_id(), self._safe_code(project_code))
        path = self._metadata_path(project_code)
        with self._project_write_lock(project_code):
            signature = self._metadata_signature(path)
            with self._cache_lock:
                checked = self._legacy_checked.get(cache_key)
            if signature is not None and checked == signature:
                return 0
            data = self.get_project(project_code)
            needs_repair = False
            has_processes = bool(data.get("processes") or [])
            for photo in data.get("photos", []):
                process_name = str(photo.get("process_name") or "").strip()
                process_code = str(photo.get("process_code") or "").strip()
                archive_id = str(photo.get("id") or "").upper()
                if not process_name and (
                    process_code
                    or archive_id.startswith(("SYGX", "JYGX"))
                ):
                    photo["process_code"] = ""
                    needs_repair = True
                elif process_name:
                    expected_code = self._process_code(data, process_name)
                    if process_code != expected_code:
                        photo["process_code"] = expected_code
                        needs_repair = True
                # 只迁移软件历史自动生成的短编号，用户自定义格式不参与。
                if has_processes and re.fullmatch(
                    r"(?:(?:SY|JY)DY\d+|GY\d+-(?:SY|JY)GX\d+)", archive_id
                ):
                    needs_repair = True
            if not needs_repair:
                if signature is not None and signature == self._metadata_signature(path):
                    with self._cache_lock:
                        self._legacy_checked[cache_key] = signature
                return 0
            for category in PHOTO_CATEGORIES:
                self._renumber_category(project_code, data, category)
            self._write_metadata(data["project_code"], data)
            return 1

    def optimize_existing_photo(self, project_code, photo_id):
        with self._project_write_lock(project_code):
            data = self.get_project(project_code)
            photo = next((item for item in data.get("photos", []) if str(item.get("id")) == str(photo_id)), None)
            if not photo:
                raise ValueError("照片不存在")
            target = self._photos_dir(project_code) / Path(str(photo.get("filename") or "")).name
            if not target.exists():
                raise ValueError("照片文件不存在")
            if photo.get("mobile_original_received"):
                # 手机原图是电脑端正式档案。无论后台任务还是用户手动触发
                # 优化，都只补缩略图，不重编码正式文件。
                self._ensure_thumbnail(project_code, target.name)
                return self._photo_item(data, photo)
            raw = target.read_bytes()
            result = self._save_optimized_upload(FileStorage(stream=io.BytesIO(raw), filename=target.name), target)
            photo["original_bytes"] = int(result.get("original_bytes") or len(raw))
            photo["stored_bytes"] = int(result.get("stored_bytes") or target.stat().st_size)
            photo["optimized"] = bool(result.get("optimized"))
            photo["original_backup"] = str(result.get("original_backup") or photo.get("original_backup") or "")
            thumb = self._photos_dir(project_code) / self._thumb_filename(target.name)
            thumb.unlink(missing_ok=True)
            self._ensure_thumbnail(project_code, target.name)
            self._write_metadata(project_code, data)
            return self._photo_item(data, photo)

    def restore_original_photo(self, project_code, photo_id):
        with self._project_write_lock(project_code):
            data = self.get_project(project_code)
            photo = next((item for item in data.get("photos", []) if str(item.get("id")) == str(photo_id)), None)
            if not photo:
                raise ValueError("照片不存在")
            backup_name = str(photo.get("original_backup") or "")
            backup = self._original_path(project_code, backup_name) if backup_name else None
            if not backup or not backup.exists():
                raise ValueError("该照片没有可恢复的原图备份")
            target = self._photos_dir(project_code) / Path(str(photo.get("filename") or "")).name
            temp_target = target.with_suffix(target.suffix + ".restore")
            shutil.copy2(backup, temp_target)
            os.replace(temp_target, target)
            photo["stored_bytes"] = target.stat().st_size
            photo["original_bytes"] = backup.stat().st_size
            photo["optimized"] = False
            thumb = self._photos_dir(project_code) / self._thumb_filename(target.name)
            thumb.unlink(missing_ok=True)
            self._ensure_thumbnail(project_code, target.name)
            self._write_metadata(project_code, data)
            return self._photo_item(data, photo)

    def _photo_archive_record(self, meta, compression, uploaded_by):
        meta = meta if isinstance(meta, dict) else {}
        compression = compression if isinstance(compression, dict) else {}
        incoming = meta.get("archive") if isinstance(meta.get("archive"), dict) else {}
        derived = bool(meta.get("mobile_compressed_200k")) or (
            bool(compression.get("optimized")) and not compression.get("exact_original") and not compression.get("original_backup")
        )
        if meta.get("preserve_mobile_original") or compression.get("exact_original") or compression.get("original_backup"):
            derived = bool(meta.get("mobile_compressed_200k"))
        raw_status = incoming.get("original") if isinstance(incoming.get("original"), dict) else {}
        if not raw_status.get("sha256"):
            raw_status = {
                **raw_status,
                "sha256": compression.get("intake_sha256") or meta.get("sha256") or "",
                "size_bytes": compression.get("original_bytes") or 0,
                "filename": meta.get("source_original_name") or meta.get("original_name") or "",
                "source": meta.get("capture_source") or "desktop",
                "status": "derived" if derived else ("preserved" if compression.get("intake_sha256") or compression.get("original_backup") or compression.get("exact_original") else "missing"),
                "warning": "手机或桌面只留下压缩/叠字副本，不能把日常使用图标成原片。" if derived else "",
            }
        archive = municipal_rules.sanitize_archive({**incoming, "original": raw_status})
        if highway_rules.is_highway_name(current_engineering_project().get("industry")) and not incoming.get("template_version"):
            archive["template_version"] = highway_rules.RULE_VERSION
        if not archive["times"]["uploaded_at"]:
            archive["times"]["uploaded_at"] = now_text()
        if uploaded_by and not archive["original"]["source"]:
            archive["original"]["source"] = str(uploaded_by)
        return archive

    def add_photos(self, project_code, files, category="construction", title="", photo_date="", photographer="", description="", uploaded_by="", orientation="landscape", process_name="", process_code="", per_file_meta=None):
        with self._project_write_lock(project_code):
            return self._add_photos_locked(project_code, files, category, title, photo_date, photographer, description, uploaded_by, orientation, process_name, process_code, per_file_meta)

    def _add_photos_locked(self, project_code, files, category="construction", title="", photo_date="", photographer="", description="", uploaded_by="", orientation="landscape", process_name="", process_code="", per_file_meta=None):
        data = self.get_project(project_code)
        category = self._normalize_category(category)
        orientation = self._normalize_orientation(orientation)
        process_name = str(process_name or "").strip()
        process_code = self._process_code(data, process_name) if process_name else ""
        photos_dir = self._photos_dir(project_code)
        photos_dir.mkdir(parents=True, exist_ok=True)
        added = []

        for file_storage in files:
            original_name = file_storage.filename or "image.jpg"
            ext = Path(original_name).suffix.lower()
            if ext not in IMAGE_EXTENSIONS:
                raise ValueError(f"只支持 JPG/PNG 图片：{original_name}")
            meta = (per_file_meta or {}).get(original_name, {}) or {}

            photo_id = self._next_id(data["project_code"], category, process_name, process_code)
            filename = self._photo_filename(category, photo_id, ext, process_code)
            target = photos_dir / filename
            while target.exists():
                photo_id = self._next_id(data["project_code"], category, process_name, process_code)
                filename = self._photo_filename(category, photo_id, ext, process_code)
                target = photos_dir / filename

            preserve_mobile_original = bool(meta.get("preserve_mobile_original"))
            compression = (
                self._save_exact_mobile_original(file_storage, target)
                if preserve_mobile_original
                else self._save_optimized_upload(file_storage, target)
            )
            self._ensure_thumbnail(project_code, filename)
            detected = detect_photo_orientation(target)
            if detected:
                orientation = self._normalize_orientation(detected)
            item = {
                "id": photo_id,
                "photo_uuid": str(meta.get("photo_uuid") or uuid.uuid4()),
                "category": category,
                "category_label": PHOTO_CATEGORY_LABELS.get(category, category),
                "title": str(meta.get("title") or title or "").strip(),
                "photo_date": str(meta.get("photo_date") or photo_date or "").strip(),
                "photographer": str(photographer or "").strip(),
                "description": str(description or "").strip(),
                "process_name": process_name,
                "process_code": process_code,
                "uploaded_by": str(uploaded_by or "").strip(),
                "photographer_account_id": str(meta.get("photographer_account_id") or "").strip(),
                "uploaded_by_account_id": str(meta.get("uploaded_by_account_id") or "").strip(),
                "project_owner_account_id": str(meta.get("project_owner_account_id") or "").strip(),
                "capture_source": str(meta.get("capture_source") or "desktop").strip(),
                "mobile_unclassified": bool(meta.get("mobile_unclassified")),
                "manual_review_required": bool(meta.get("manual_review_required")),
                "review_reason": str(meta.get("review_reason") or "").strip(),
                "site_part": str(meta.get("site_part") or "").strip(),
                "mobile_source_scope": str(meta.get("mobile_source_scope") or "").strip(),
                "orientation": orientation,
                "orientation_label": PHOTO_ORIENTATION_LABELS[orientation],
                "rotation": 0,
                "original_name": original_name,
                "upload_time": now_text(),
                "filename": filename,
                "watermark_text": str(meta.get("watermark_text") or "").strip(),
                "original_bytes": int(compression.get("original_bytes") or 0),
                "stored_bytes": int(compression.get("stored_bytes") or 0),
                "optimized": bool(compression.get("optimized")),
                "original_backup": str(compression.get("original_backup") or ""),
                "mobile_compressed_200k": bool(meta.get("mobile_compressed_200k")),
                "mobile_original_received": bool(meta.get("mobile_original_received")),
                "mobile_original_name": str(meta.get("source_original_name") or original_name).strip(),
                "mobile_original_size_bytes": int(
                    compression.get("stored_bytes") or meta.get("original_size_bytes") or 0
                ) if meta.get("mobile_original_received") else 0,
                "client_captured_at": str(meta.get("client_captured_at") or "").strip(),
                "sha256": str(meta.get("sha256") or "").strip().lower(),
                "archive": self._photo_archive_record(meta, compression, uploaded_by),
                "spatial": municipal_rules.sanitize_spatial(
                    meta.get("spatial") or (meta.get("archive") or {}).get("spatial")
                ),
                "pixel_width": int(meta.get("pixel_width") or compression.get("pixel_width") or 0),
                "pixel_height": int(meta.get("pixel_height") or compression.get("pixel_height") or 0),
            }
            data["photos"].append(item)
            try:
                self._write_metadata(data["project_code"], data)
            except Exception:
                # 只有文件与 metadata 都持久化成功才能向服务器回执。
                # metadata 写入失败时清理本次原图及缩略图，留待下周期重试。
                if preserve_mobile_original:
                    target.unlink(missing_ok=True)
                    (photos_dir / self._thumb_filename(filename)).unlink(missing_ok=True)
                    data["photos"].pop()
                raise
            added.append(self._photo_item(data, item))
        self._renumber_after_change(project_code, data)
        return added

    def copy_construction_to_supervision(self, project_code, process_name="", process_code=""):
        """把施工照片复制一份为监理影像，并按监理编号规则重新编号（JY...）。"""
        with self._project_write_lock(project_code):
            return self._copy_to_supervision_locked(project_code, process_name, process_code)

    def _copy_to_supervision_locked(self, project_code, process_name="", process_code=""):
        data = self.get_project(project_code)
        photos_dir = self._photos_dir(project_code)
        photos_dir.mkdir(parents=True, exist_ok=True)
        source_photos = [
            photo for photo in data.get("photos", [])
            if self._normalize_category(photo.get("category")) != "supervision"
            and (not process_name or str(photo.get("process_name") or "").strip() == process_name)
        ]
        if not source_photos:
            raise ValueError("该单元没有可用的施工照片")
        # 跳过已复制过的施工照片（按题名+工序去重），重复点击只补缺失的
        existing_supervision = {
            (
                str(p.get("title") or "").strip(),
                str(p.get("process_name") or "").strip(),
            )
            for p in data.get("photos", [])
            if self._normalize_category(p.get("category")) == "supervision"
        }
        source_photos = [
            photo for photo in source_photos
            if (
                str(photo.get("title") or "").strip(),
                str(photo.get("process_name") or "").strip(),
            ) not in existing_supervision
        ]
        if not source_photos:
            raise ValueError("施工照片都已复制到监理影像，无需重复复制")
        added = []
        for photo in source_photos:
            src_path = photos_dir / (photo.get("filename") or "")
            if not src_path.exists():
                continue
            ext = Path(src_path.name).suffix.lower() or ".jpg"
            photo_process_name = str(photo.get("process_name") or "").strip()
            # 复制也只认工序名称，不能把施工单元照片里遗留的 GY 编码
            # 传播到监理单元照片。
            photo_process_code = self._process_code(data, photo_process_name) if photo_process_name else ""
            photo_id = self._next_id(data["project_code"], "supervision", photo_process_name, photo_process_code)
            filename = self._photo_filename("supervision", photo_id, ext, photo_process_code)
            target = photos_dir / filename
            while target.exists():
                photo_id = self._next_id(data["project_code"], "supervision", photo_process_name, photo_process_code)
                filename = self._photo_filename("supervision", photo_id, ext)
                target = photos_dir / filename
            shutil.copy2(src_path, target)
            source_backup_name = str(photo.get("original_backup") or "")
            source_backup = self._original_path(project_code, source_backup_name) if source_backup_name else None
            target_backup = self._original_path(project_code, filename)
            if source_backup and source_backup.exists():
                target_backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_backup, target_backup)
            self._ensure_thumbnail(project_code, filename)
            detected = detect_photo_orientation(target)
            orientation = self._normalize_orientation(detected or photo.get("orientation"))
            item = {
                "id": photo_id,
                "photo_uuid": str(uuid.uuid4()),
                "category": "supervision",
                "category_label": PHOTO_CATEGORY_LABELS["supervision"],
                "title": str(photo.get("title") or "").strip(),
                "photo_date": str(photo.get("photo_date") or "").strip(),
                "photographer": str(photo.get("photographer") or "").strip(),
                "description": str(photo.get("description") or "").strip(),
                "process_name": photo_process_name,
                "process_code": photo_process_code,
                "uploaded_by": str(photo.get("uploaded_by") or "").strip(),
                "photographer_account_id": str(photo.get("photographer_account_id") or "").strip(),
                "uploaded_by_account_id": str(photo.get("uploaded_by_account_id") or "").strip(),
                "project_owner_account_id": str(photo.get("project_owner_account_id") or "").strip(),
                "capture_source": str(photo.get("capture_source") or "").strip(),
                "orientation": orientation,
                "orientation_label": PHOTO_ORIENTATION_LABELS[orientation],
                "rotation": normalize_photo_rotation(photo.get("rotation")),
                "original_name": str(photo.get("original_name") or src_path.name),
                "upload_time": now_text(),
                "filename": filename,
                "original_bytes": int(photo.get("original_bytes") or src_path.stat().st_size),
                "stored_bytes": int(target.stat().st_size),
                "optimized": bool(photo.get("optimized")),
                "original_backup": filename if target_backup.exists() else "",
                "archive": copy.deepcopy(photo.get("archive") or {}),
                "spatial": copy.deepcopy(photo.get("spatial") or {}),
            }
            data["photos"].append(item)
            added.append(self._photo_item(data, item))
        if not added:
            raise ValueError("施工照片文件不存在，无法复制")
        self._write_metadata(data["project_code"], data)
        self._renumber_after_change(project_code, data)
        return added

    def update_photo(self, project_code, photo_id, **updates):
        with self._project_write_lock(project_code):
            data = self.get_project(project_code)
            target_id = str(photo_id or "").strip()
            if not target_id:
                raise ValueError("照片编号不能为空")
            requested_uuid = str(updates.get("photo_uuid") or "").strip()
            for photo in data.get("photos", []):
                matches = (str(photo.get("photo_uuid") or "") == requested_uuid) if requested_uuid else (str(photo.get("id") or "") == target_id)
                if matches:
                    previous_process = str(photo.get("process_name") or "").strip()
                    if "title" in updates:
                        photo["title"] = str(updates.get("title") or "").strip()
                    if "photo_date" in updates:
                        photo["photo_date"] = str(updates.get("photo_date") or "").strip()
                    if "photographer" in updates:
                        photo["photographer"] = str(updates.get("photographer") or "").strip()
                    if "description" in updates:
                        photo["description"] = str(updates.get("description") or "").strip()
                    if "process_name" in updates:
                        new_process_name = str(updates.get("process_name") or "").strip()
                        if new_process_name and new_process_name not in (data.get("processes") or []):
                            raise ValueError("目标工序不存在，请重新选择")
                        photo["process_name"] = new_process_name
                        photo["process_code"] = self._process_code(data, new_process_name) if new_process_name else ""
                    if "orientation" in updates:
                        orientation = self._normalize_orientation(updates.get("orientation"))
                        photo["orientation"] = orientation
                        photo["orientation_label"] = PHOTO_ORIENTATION_LABELS[orientation]
                    if "rotation" in updates:
                        photo["rotation"] = normalize_photo_rotation(updates.get("rotation"))
                    if isinstance(updates.get("archive"), dict) or isinstance(updates.get("spatial"), dict):
                        current_archive = photo.get("archive") if isinstance(photo.get("archive"), dict) else {}
                        incoming_archive = updates.get("archive") if isinstance(updates.get("archive"), dict) else {}
                        archive_payload = {**current_archive, **incoming_archive}
                        # Caption edits only submit the nested fields shown by the
                        # editor. Preserve omitted provenance/acceptance details;
                        # an explicitly supplied empty field can still clear it.
                        for field in ("acceptance", "times", "gps", "original"):
                            previous = current_archive.get(field)
                            incoming = incoming_archive.get(field)
                            if isinstance(previous, dict) and isinstance(incoming, dict):
                                archive_payload[field] = {**previous, **incoming}
                        merged_archive = municipal_rules.sanitize_archive(archive_payload)
                        photo["archive"] = merged_archive
                        photo["spatial"] = municipal_rules.sanitize_spatial(
                            updates.get("spatial") if isinstance(updates.get("spatial"), dict) else photo.get("spatial")
                        )
                        if merged_archive.get("times", {}).get("confirmed_capture") and "photo_date" not in updates:
                            photo["photo_date"] = merged_archive["times"]["confirmed_capture"]
                    # The browser sends process_name even when only a caption changed.
                    # Keep pile sorting and all scope changes exactly as before. Ordinary
                    # canonical units need just one durable metadata write, not a full
                    # directory walk and two-category rename pass.
                    settings = self._numbering_snapshot()
                    scope_changed = previous_process != str(photo.get("process_name") or "").strip()
                    if is_pile_unit(data) or scope_changed or not self._numbering_is_current(data, settings):
                        self._renumber_after_change(project_code, data)
                    else:
                        self._write_metadata(data["project_code"], data)
                    return self._photo_item(data, photo)
            raise ValueError("照片不存在")


    def rename_process(self, project_code, process_name, new_name):
        """Rename one process while preserving its order/code and all photo ownership."""
        old_name = str(process_name or "").strip()
        next_name = str(new_name or "").strip()
        if not old_name:
            raise ValueError("原工序名称不能为空")
        if not next_name:
            raise ValueError("新工序名称不能为空")
        with self._project_write_lock(project_code):
            data = self.get_project(project_code)
            processes = [str(item or "").strip() for item in (data.get("processes") or []) if str(item or "").strip()]
            if old_name not in processes:
                raise ValueError("工序不存在")
            if next_name != old_name and next_name in processes:
                raise ValueError("同名单元工序已存在")
            if next_name == old_name:
                return data
            index = processes.index(old_name)
            processes[index] = next_name
            data["processes"] = processes
            for photo in data.get("photos", []):
                if str(photo.get("process_name") or "").strip() != old_name:
                    continue
                photo["process_name"] = next_name
                # 工序顺序不变，GY 编码因此保持不变。
                photo["process_code"] = self._process_code(data, next_name)
            self._renumber_after_change(data["project_code"], data)
            return data

    def delete_process(self, project_code, process_name):
        """删除空工序，并清理文件已不存在的历史残留照片记录。"""
        name = str(process_name or "").strip()
        if not name:
            raise ValueError("工序名称不能为空")
        with self._project_write_lock(project_code):
            data = self.get_project(project_code)
            processes = [
                str(item or "").strip()
                for item in (data.get("processes") or [])
                if str(item or "").strip()
            ]
            if name not in processes:
                raise LookupError("工序不存在")

            photos_dir = self._photos_dir(project_code)
            kept = []
            blockers = []
            stale_removed = 0
            for photo in list(data.get("photos") or []):
                if str(photo.get("process_name") or "").strip() != name:
                    kept.append(photo)
                    continue
                filename = Path(str(photo.get("filename") or "")).name
                if filename and (photos_dir / filename).is_file():
                    kept.append(photo)
                    blockers.append(photo)
                else:
                    # 文件已经被删掉时，这条 metadata 只是历史残留；不能继续阻塞工序删除。
                    stale_removed += 1

            if stale_removed:
                data["photos"] = kept

            if blockers:
                if stale_removed:
                    self._renumber_after_change(project_code, data)
                category_counts = {"施工": 0, "监理": 0}
                for photo in blockers:
                    label = "监理" if self._normalize_category(photo.get("category")) == "supervision" else "施工"
                    category_counts[label] += 1
                detail = "，".join(
                    f"{label}{count}张" for label, count in category_counts.items() if count
                )
                raise ValueError(f"工序「{name}」下还有照片（{detail}），请先移走或删除后再删除工序")

            processes.remove(name)
            data["processes"] = processes
            self._renumber_after_change(project_code, data)
            return data, stale_removed

    def move_photo(self, source_project_code, photo_id, target_project_code, category="", target_process_name=""):
        """Move one photo to another unit without changing its permanent photo_uuid.

        The source and destination unit locks are acquired in deterministic order.
        The source file is staged before any renumbering so the source namespace is
        free for compaction. If a later step fails, the method performs best-effort
        rollback from the staged original instead of deleting the only full image.
        """
        source_code = self._safe_code(source_project_code)
        target_code = self._safe_code(target_project_code)
        target_process_name = str(target_process_name or "").strip()
        if not source_code or not target_code:
            raise ValueError("源单元和目标单元不能为空")
        if source_code == target_code:
            # 同一单元只改变工序归属，沿用既有安全重编号逻辑。
            return self.update_photo(source_code, photo_id, process_name=target_process_name)

        first_code, second_code = sorted((source_code, target_code))
        first_lock = self._project_write_lock(first_code)
        second_lock = self._project_write_lock(second_code)
        with first_lock:
            with second_lock:
                source = self.get_project(source_code)
                target = self.get_project(target_code)
                target_processes = [str(item or "").strip() for item in (target.get("processes") or [])]
                if target_process_name and target_process_name not in target_processes:
                    raise ValueError("目标工序不存在，请重新选择")

                requested_category = self._normalize_category(category) if str(category or "").strip() else ""
                source_photos = source.get("photos", [])
                source_index = -1
                source_photo = None
                for index, item in enumerate(source_photos):
                    if str(item.get("id") or "") != str(photo_id or ""):
                        continue
                    if requested_category and self._normalize_category(item.get("category")) != requested_category:
                        continue
                    source_index = index
                    source_photo = item
                    break
                if source_photo is None:
                    raise ValueError("照片不存在")

                photo_uuid = str(source_photo.get("photo_uuid") or "").strip() or uuid.uuid4().hex
                if any(str(item.get("photo_uuid") or "") == photo_uuid for item in target.get("photos", [])):
                    raise ValueError("目标单元已存在同一照片，请刷新后核实")
                source_photo["photo_uuid"] = photo_uuid
                source_filename = str(source_photo.get("filename") or "").strip()
                source_path = self._photos_dir(source_code) / source_filename
                if not source_filename or not source_path.is_file():
                    raise ValueError("照片文件不存在，无法移动")

                stage_root = self.root / "_move_staging" / uuid.uuid4().hex
                stage_root.mkdir(parents=True, exist_ok=False)
                stage_photo = stage_root / ("photo" + (source_path.suffix or ".jpg"))
                stage_backup = None
                stage_thumb = None
                moved = None
                source_removed = False
                target_added = False
                dest_temp_path = None
                dest_backup_temp_path = None
                original_source = dict(source_photo)
                rollback_errors = []
                cleanup_safe = False
                # Preserve a local recovery map with the staged image if rollback fails.
                (stage_root / "recovery.json").write_text(json.dumps({
                    "source_code": source_code, "target_code": target_code,
                    "photo_uuid": photo_uuid, "source_photo": original_source,
                }, ensure_ascii=False, indent=2), encoding="utf-8")

                try:
                    # Stage the only source copy first. This frees the old filename so
                    # source renumbering can close gaps without colliding with it.
                    shutil.move(str(source_path), str(stage_photo))
                    source_thumb = self._photos_dir(source_code) / self._thumb_filename(source_filename)
                    if source_thumb.is_file():
                        stage_thumb = stage_root / "thumb.jpg"
                        shutil.move(str(source_thumb), str(stage_thumb))
                    backup_name = str(source_photo.get("original_backup") or "").strip()
                    if backup_name:
                        backup_path = self._originals_dir(source_code) / backup_name
                        if backup_path.is_file():
                            stage_backup = stage_root / ("original" + (backup_path.suffix or source_path.suffix or ".jpg"))
                            shutil.move(str(backup_path), str(stage_backup))

                    source_photos.pop(source_index)
                    source_removed = True
                    self._renumber_after_change(source_code, source)

                    target_photos_dir = self._photos_dir(target_code)
                    target_photos_dir.mkdir(parents=True, exist_ok=True)
                    temp_name = f".move-{uuid.uuid4().hex}{stage_photo.suffix or '.jpg'}"
                    dest_temp_path = target_photos_dir / temp_name
                    shutil.copy2(stage_photo, dest_temp_path)

                    moved = dict(original_source)
                    moved["filename"] = temp_name
                    moved["photo_uuid"] = photo_uuid
                    moved["process_name"] = target_process_name
                    if (source.get("source_fields") or {}).get("_mobile_unclassified") and not (target.get("source_fields") or {}).get(OTHER_IMAGE_MARKER):
                        moved["mobile_review_reason"] = str(moved.get("review_reason") or "")
                        moved["mobile_unclassified"] = False
                        moved["manual_review_required"] = False
                        moved["review_reason"] = ""
                        moved["mobile_classification_pending"] = bool(moved.get("mobile_original_received"))
                    moved["process_code"] = self._process_code(target, target_process_name) if target_process_name else ""
                    if stage_backup and stage_backup.is_file():
                        self._originals_dir(target_code).mkdir(parents=True, exist_ok=True)
                        backup_temp_name = f".move-{uuid.uuid4().hex}{stage_backup.suffix or '.jpg'}"
                        dest_backup_temp_path = self._originals_dir(target_code) / backup_temp_name
                        shutil.copy2(stage_backup, dest_backup_temp_path)
                        moved["original_backup"] = backup_temp_name
                    else:
                        moved["original_backup"] = ""

                    target.setdefault("photos", []).append(moved)
                    target_added = True
                    self._renumber_after_change(target_code, target)
                    result = self._photo_item(target, moved)
                    cleanup_safe = True
                    return result
                except Exception as exc:
                    # If the target already owns the staged record, first move that
                    # file out of its numbering namespace, then compact the target.
                    if target_added and moved is not None:
                        try:
                            moved_path = self._photos_dir(target_code) / str(moved.get("filename") or "")
                            if moved_path.is_file():
                                failed_target = stage_root / ("failed-target" + (moved_path.suffix or ".jpg"))
                                shutil.move(str(moved_path), str(failed_target))
                            moved_thumb = self._photos_dir(target_code) / self._thumb_filename(str(moved.get("filename") or ""))
                            moved_thumb.unlink(missing_ok=True)
                            moved_backup_name = str(moved.get("original_backup") or "").strip()
                            if moved_backup_name:
                                moved_backup = self._originals_dir(target_code) / moved_backup_name
                                if moved_backup.is_file():
                                    failed_backup = stage_root / ("failed-target-original" + (moved_backup.suffix or ".jpg"))
                                    shutil.move(str(moved_backup), str(failed_backup))
                            target["photos"] = [
                                item for item in target.get("photos", [])
                                if str(item.get("photo_uuid") or "") != photo_uuid
                            ]
                            self._renumber_after_change(target_code, target)
                        except Exception as rollback_exc:
                            rollback_errors.append(f"目标单元回滚失败：{rollback_exc}")
                    else:
                        try:
                            if dest_temp_path:
                                dest_temp_path.unlink(missing_ok=True)
                            if dest_backup_temp_path:
                                dest_backup_temp_path.unlink(missing_ok=True)
                        except Exception as rollback_exc:
                            rollback_errors.append(f"目标临时文件清理失败：{rollback_exc}")

                    if source_removed:
                        try:
                            rollback_name = f".rollback-{uuid.uuid4().hex}{stage_photo.suffix or '.jpg'}"
                            rollback_path = self._photos_dir(source_code) / rollback_name
                            shutil.copy2(stage_photo, rollback_path)
                            restored = dict(original_source)
                            restored["filename"] = rollback_name
                            restored["photo_uuid"] = photo_uuid
                            if stage_backup and stage_backup.is_file():
                                rollback_backup_name = f".rollback-{uuid.uuid4().hex}{stage_backup.suffix or '.jpg'}"
                                rollback_backup = self._originals_dir(source_code) / rollback_backup_name
                                shutil.copy2(stage_backup, rollback_backup)
                                restored["original_backup"] = rollback_backup_name
                            else:
                                restored["original_backup"] = ""
                            current = [
                                item for item in source.get("photos", [])
                                if str(item.get("photo_uuid") or "") != photo_uuid
                            ]
                            current.insert(min(source_index, len(current)), restored)
                            source["photos"] = current
                            self._renumber_after_change(source_code, source)
                        except Exception as rollback_exc:
                            rollback_errors.append(f"源单元回滚失败：{rollback_exc}")

                    else:
                        # Failure can happen after staging the image but before the
                        # metadata pop. Restore staged files even in that early window.
                        try:
                            if stage_photo.is_file() and not source_path.exists():
                                shutil.copy2(stage_photo, source_path)
                            if stage_thumb and stage_thumb.is_file():
                                shutil.copy2(stage_thumb, self._photos_dir(source_code) / self._thumb_filename(source_filename))
                            backup_name = str(original_source.get("original_backup") or "")
                            if backup_name and stage_backup and stage_backup.is_file():
                                shutil.copy2(stage_backup, self._originals_dir(source_code) / backup_name)
                        except Exception as rollback_exc:
                            rollback_errors.append(f"源文件恢复失败：{rollback_exc}")
                    if not rollback_errors:
                        try:
                            restored_data = self.get_project(source_code)
                            restored_photo = next(item for item in restored_data.get("photos", []) if str(item.get("photo_uuid") or "") == photo_uuid)
                            restored_path = self._photos_dir(source_code) / restored_photo["filename"]
                            if stage_photo.is_file() and restored_path.is_file():
                                cleanup_safe = hashlib.sha256(stage_photo.read_bytes()).digest() == hashlib.sha256(restored_path.read_bytes()).digest()
                            if not cleanup_safe:
                                rollback_errors.append("恢复校验未通过，已保留暂存原图")
                        except Exception as rollback_exc:
                            rollback_errors.append(f"恢复校验失败：{rollback_exc}")
                    message = f"照片移动失败：{exc}"
                    if rollback_errors:
                        message += "；" + "；".join(rollback_errors) + f"；恢复文件保留在 {stage_root}"
                    raise RuntimeError(message) from exc
                finally:
                    if cleanup_safe:
                        shutil.rmtree(stage_root, ignore_errors=True)

    def reorder_photo(self, project_code, photo_id, direction="up", category=""):
        with self._project_write_lock(project_code):
            data = self.get_project(project_code)
            photos = data.get("photos", [])
            target_id = str(photo_id or "").strip()
            if not target_id:
                raise ValueError("照片编号不能为空")

            target_index = -1
            for index, photo in enumerate(photos):
                if str(photo.get("id") or "") == target_id:
                    target_index = index
                    break
            if target_index < 0:
                raise ValueError("照片不存在")

            target = photos[target_index]
            category = self._normalize_category(category or target.get("category"))
            target_scope = self._sequence_scope(data, target, category)
            group_indexes = [
                index for index, photo in enumerate(photos)
                if self._normalize_category(photo.get("category")) == category
                and self._sequence_scope(data, photo, category) == target_scope
            ]
            try:
                position = group_indexes.index(target_index)
            except ValueError as exc:
                raise ValueError("照片不在当前排序分组内") from exc

            direction = str(direction or "up").strip().lower()
            next_position = position - 1 if direction in {"up", "prev", "previous"} else position + 1
            if next_position < 0 or next_position >= len(group_indexes):
                return self._photo_item(data, target)

            swap_index = group_indexes[next_position]
            photos[target_index], photos[swap_index] = photos[swap_index], photos[target_index]
            self._write_metadata(data["project_code"], data)
            return self._photo_item(data, target)

    def reorder_photos(self, project_code, ordered_ids, category="", renumber=False):
        with self._project_write_lock(project_code):
            data = self.get_project(project_code)
            photos = data.get("photos", [])
            ordered_ids = [str(item or "").strip() for item in (ordered_ids or []) if str(item or "").strip()]
            if len(ordered_ids) < 2:
                return

            by_id = {str(photo.get("id") or ""): photo for photo in photos}
            ordered = [by_id[photo_id] for photo_id in ordered_ids if photo_id in by_id]
            if len(ordered) != len(ordered_ids):
                raise ValueError("照片排序数据不完整")

            category = self._normalize_category(category or ordered[0].get("category"))
            target_scope = self._sequence_scope(data, ordered[0], category)
            for photo in ordered:
                if self._normalize_category(photo.get("category")) != category or self._sequence_scope(data, photo, category) != target_scope:
                    raise ValueError("只能在同一类影像、同一工序内拖拽排序")

            id_set = set(ordered_ids)
            target_indexes = [index for index, photo in enumerate(photos) if str(photo.get("id") or "") in id_set]
            if len(target_indexes) != len(ordered_ids):
                raise ValueError("照片排序位置不完整")

            for index, photo in zip(target_indexes, ordered):
                photos[index] = photo
            if renumber:
                self._renumber_category(project_code, data, category)
            self._write_metadata(data["project_code"], data)

    def auto_sort_piles(self, project_code):
        """灌注桩单元：按桩号分组（每根桩三个工序连体），桩之间按施工完成时间排序，并重新编号。"""
        with self._project_write_lock(project_code):
            data = self.get_project(project_code)
            self._auto_sort_piles_locked(project_code, data)
            return data

    def _auto_sort_piles_locked(self, project_code, data):
        """已持有项目写锁时调用：灌注桩连体排序 + 重新编号。"""
        if not is_pile_unit(data):
            raise ValueError("仅灌注桩类单元支持按桩号自动排序")
        ordered = []
        for category in ("construction", "supervision"):
            photos = [
                photo for photo in data.get("photos", [])
                if self._normalize_category(photo.get("category")) == category
            ]
            if not photos:
                continue
            groups = {}
            for photo in photos:
                pile = photo_pile_number(photo)
                groups.setdefault(pile, []).append(photo)
            dated = []
            undated = []
            unknowns = []
            for pile, group in groups.items():
                if pile is None:
                    # 识别不到桩号的照片固定排最后，保持原相对顺序
                    unknowns.extend(group)
                    continue
                # 组内按工序固定顺序排：钻孔 -> 钢筋笼 -> 混凝土
                group.sort(key=lambda p: pile_process_order(data, p))
                if pile_group_date(data, group):
                    dated.append((pile, group))
                else:
                    undated.append((pile, group))
            dated.sort(key=lambda item: (pile_group_date(data, item[1]), item[0] if item[0] is not None else (10 ** 12)))
            undated.sort(key=lambda item: item[0])
            for _, group in dated:
                ordered.extend(group)
            for _, group in undated:
                ordered.extend(group)
            ordered.extend(unknowns)
        data["photos"] = ordered
        settings = self._numbering_snapshot()
        for category in PHOTO_CATEGORIES:
            self._renumber_category(project_code, data, category, settings=settings)
        self._write_metadata(data["project_code"], data)

    def _ensure_pile_sorted(self, project_code, data):
        """照片变更后统一钩子：若为灌注桩单元则按桩号连体排序并重新编号。须在已持有写锁时调用。"""
        if is_pile_unit(data):
            self._auto_sort_piles_locked(project_code, data)
            return True
        return False

    def _renumber_after_change(self, project_code, data):
        """照片增/删/复制后，按当前顺序自动重新编号（编号=顺序），无需手动点击。

        灌注桩单元保持按日期自动排序并编号；其它单元按当前展示顺序编号。
        须在已持有写锁时调用。
        """
        if is_pile_unit(data):
            self._auto_sort_piles_locked(project_code, data)
        else:
            settings = self._numbering_snapshot()
            for category in PHOTO_CATEGORIES:
                self._renumber_category(project_code, data, category, settings=settings)
            self._write_metadata(data["project_code"], data)

    def renumber_current_engineering_projects(self):
        """保存编号规则后，立即重排当前工程全部单元的已有照片。"""
        units = 0
        changed_photos = 0
        project_codes = [
            str(item.get("project_code") or "").strip()
            for item in self.list_projects()
            if str(item.get("project_code") or "").strip()
        ]
        for project_code in project_codes:
            with self._project_write_lock(project_code):
                data = self.get_project(project_code)
                before = {
                    str(photo.get("photo_uuid") or id(photo)): (
                        str(photo.get("id") or ""), str(photo.get("filename") or "")
                    )
                    for photo in data.get("photos", [])
                }
                self._renumber_after_change(project_code, data)
                after = self.get_project(project_code)
                for photo in after.get("photos", []):
                    key = str(photo.get("photo_uuid") or id(photo))
                    current = (str(photo.get("id") or ""), str(photo.get("filename") or ""))
                    if before.get(key) != current:
                        changed_photos += 1
                units += 1
        return {"units": units, "photos": changed_photos}

    def classify(self, prompt):
        text = str(prompt or "").strip().lower()
        if not text:
            raise ValueError("请输入用于匹配项目划分的提示词")
        tokens = [t for t in re.split(r"[\s,，;；、/\\|]+", text) if t]
        best = None
        best_score = 0
        for project in self.list_projects():
            fields = project.get("source_fields", {})
            haystack = " ".join(
                [
                    project.get("project_code", ""),
                    project.get("project_name", ""),
                    project.get("keywords", ""),
                    json.dumps(fields, ensure_ascii=False),
                ]
            ).lower()
            score = 0
            for word in ["编码", "编号", "代码", "名称", "项目", "项目名称", "工程名称", "单位工程", "分部工程", "分项工程", "单元工程"]:
                if word in haystack:
                    score += 1
            for token in tokens:
                if token in haystack:
                    score += len(token) * 3
            if text in haystack:
                score += len(text) * 5
            if project.get("project_code", "").lower() in text:
                score += 100
            if score > best_score:
                best_score = score
                best = project
        if not best:
            raise ValueError("没有匹配到项目，请先导入项目划分表或换一个提示词")
        return {"project": best, "score": best_score}

    def import_highway_records(self, records, source_label="公路划分导入"):
        if not highway_rules.is_highway_name(current_engineering_project().get("industry")):
            raise ValueError("当前工程不是公路工程，不能按公路分项表导入。")
        prepared = []
        for raw in records or []:
            fields = dict(raw or {})
            fields["合同或标段名称"] = fields.get("合同或标段名称") or fields.get("合同工程名称") or current_engineering_project().get("project_name", "")
            prepared.append(fields)
        records = highway_rules.validate_import_records(prepared)
        # Original codes are display/numbering data, not filenames or global IDs.
        # A stable scoped ID supports repeated local codes without renumbering.
        seen = set()
        parent_names = {}
        item_names = {}

        def register_parents(fields):
            parent = (fields.get("合同或标段名称", ""),)
            for level in ("单位", "分部", "子分部"):
                code, name = fields.get(level + "工程编码", ""), fields.get(level + "工程名称", "")
                if not code:
                    continue
                key = parent + (level, code)
                if key in parent_names and parent_names[key] != name:
                    raise ValueError(f"同一父路径下{level}工程编码对应不同名称，请核对原划分；现有资料未更改。")
                parent_names[key] = name
                parent = key

        for existing in self.list_projects():
            fields = dict(existing.get("source_fields") or {})
            if highway_rules.is_highway_name(fields.get("工程专业")):
                fields["合同或标段名称"] = fields.get("合同或标段名称") or fields.get("合同工程名称") or current_engineering_project().get("project_name", "")
                identity = highway_rules.division_identity(fields)
                seen.add(identity)
                item_names[identity] = fields.get("分项工程名称", "")
                register_parents(fields)
        for fields in records:
            register_parents(fields)
            identity = highway_rules.division_identity(fields)
            if identity in item_names and item_names[identity] != fields.get("分项工程名称", ""):
                raise ValueError("同一父路径下分项工程编码对应不同名称，请核对原划分；现有资料未更改。")
        planned = []
        for fields in records:
            identity = highway_rules.division_identity(fields)
            if identity in seen:
                continue
            internal = highway_rules.storage_code(fields, active_engineering_project_id())
            if self._metadata_path(internal).exists():
                raise ValueError("内部归档标识已被占用，导入已停止，现有资料未更改。")
            planned.append((fields, internal))
        for row, (original, internal) in enumerate(planned, start=2):
            fields = dict(original)
            fields.update({"节点类型": "item", "工程专业": highway_rules.INDUSTRY_NAME,
                "内部归档标识": internal, "合同工程名称": fields["合同或标段名称"],
                "项目划分顺序": str(row - 1), "项目划分行号": str(row), "项目划分来源表": source_label})
            saved = self.create_project(internal, fields["分项工程名称"], " ".join(fields.values()), fields, row - 1)
            saved["display_project_code"] = fields["分项工程编码"]
            self._write_metadata(internal, saved)
        created = len(planned)
        return {"created": created, "skipped": len(records) - created, "updated": 0, "total": created, "source": source_label}

    def import_highway_file(self, source):
        path = Path(source)
        if path.suffix.lower() == ".csv":
            text = read_text_with_fallback(path)
            delimiter = "\t" if text.count("\t") >= text.count(",") else ","
            return self.import_highway_records(list(csv.DictReader(io.StringIO(text), delimiter=delimiter)), path.name)
        if path.suffix.lower() != ".xlsx":
            raise ValueError("公路划分请使用 csv 或 xlsx 文件。")
        if load_workbook is None:
            raise RuntimeError("缺少 openpyxl，请先安装项目依赖。")
        workbook = load_workbook(path, data_only=True)
        records = []
        try:
            for sheet in workbook.worksheets:
                rows = list(sheet.iter_rows(values_only=True))
                if not rows:
                    continue
                headers = [self._cell_text(value).replace(" ", "") for value in rows[0]]
                for raw in rows[1:]:
                    if any(self._cell_text(value) for value in raw):
                        records.append({h: raw[i] if i < len(raw) else "" for i, h in enumerate(headers) if h})
        finally:
            workbook.close()
        return self.import_highway_records(records, path.name)

    def import_municipal_batch_records(self, records, source_label):
        normalized = []
        for original in records:
            fields = dict(original)
            fields["合同或标段名称"] = fields.get("合同或标段名称") or fields.get("合同工程名称") or current_engineering_project().get("project_name", "")
            normalized.append(fields)
        records = municipal_rules.validate_batch_records(normalized)
        existing = self.list_projects()
        municipal_rules.validate_existing_names([p.get("source_fields") or {} for p in existing], records)
        by_path = {municipal_rules.division_identity(p.get("source_fields") or {}, p.get("division_type") == "batch"): p for p in existing}
        plans, skipped, parent_items_created = [], 0, 0
        for index, original in enumerate(records, start=1):
            fields = dict(original)
            batch = fields.get("节点类型") == "batch"
            key = municipal_rules.division_identity(fields, batch)
            if key in by_path:
                skipped += 1
                continue
            fields["合同工程名称"] = fields["合同或标段名称"]
            code = municipal_rules.division_storage_code(fields, active_engineering_project_id(), batch)
            if self._metadata_path(code).exists():
                raise ValueError("内部归档标识已存在，请核查划分；不会覆盖原资料。")
            parent_key = municipal_rules.division_identity(fields)
            parent = by_path.get(parent_key)
            if batch and parent is None:
                parent_code = municipal_rules.division_storage_code(fields, active_engineering_project_id())
                if self._metadata_path(parent_code).exists():
                    raise ValueError("父分项内部归档标识已存在，不会覆盖原资料。")
                parent_fields = {k: v for k, v in fields.items() if not k.startswith("检验批")}
                parent_fields.update({"节点类型": "item", "工程专业": municipal_rules.INDUSTRY_NAME,
                    "内部归档标识": parent_code, "项目划分来源表": source_label, "项目划分顺序": str(index)})
                parent = {"project_code": parent_code, "source_fields": parent_fields}
                by_path[parent_key] = parent
                plans.append((parent_code, parent_fields, index))
                parent_items_created += 1
            parent_fields = (parent or {}).get("source_fields") or {}
            parent_id = (parent_fields.get("内部归档标识") or parent_fields.get("分项工程编码") or parent.get("display_project_code")) if parent else municipal_rules.division_storage_code(fields, active_engineering_project_id())
            fields.update({"工程专业": municipal_rules.INDUSTRY_NAME, "内部归档标识": code,
                "父分项归档标识": parent_id,
                "项目划分来源表": source_label, "项目划分顺序": str(index)})
            plans.append((code, fields, index))
            by_path[key] = {"project_code": code, "source_fields": fields}
        # No write before every input and storage collision has passed validation.
        for code, fields, index in plans:
            name = fields["检验批名称"] if fields["节点类型"] == "batch" else fields["分项工程名称"]
            self.create_project(code, name, " ".join(fields.values()), fields, index)
        return {"created": len(plans) - parent_items_created, "parent_items_created": parent_items_created, "skipped": skipped, "updated": 0, "kept_legacy_units": 0, "total": len(plans), "source": source_label}

    def import_municipal_records(self, records, source_label="市政划分导入"):
        if not municipal_rules.is_municipal_name(current_engineering_project().get("industry")):
            raise ValueError("当前工程不是市政工程，不能按市政分项表导入。")
        created = 0
        skipped = 0
        kept_legacy = 0
        seen_codes = self._existing_project_code_keys()
        import_order = 0
        records = list(records or [])
        if any((p.get("source_fields") or {}).get("内部归档标识") for p in self.list_projects()) or any(any(str(k).strip() in {"检验批名称", "检验批编码", "检验批编号"} and str(v or "").strip() for k, v in dict(row).items()) for row in records):
            return self.import_municipal_batch_records(records, source_label)
        headers_seen = set()
        for raw_fields in records:
            for header in dict(raw_fields or {}):
                headers_seen.add(str(header or "").replace(" ", ""))
        joined = "".join(headers_seen)
        if "单元工程" in joined and "分项工程" not in joined:
            raise ValueError("市政划分要有分项工程名称和分项工程编码。不能把水利单元工程表直接当成市政分项。")
        for row_number, raw_fields in enumerate(records, start=2):
            fields = {}
            for header, value in dict(raw_fields or {}).items():
                header_text = str(header or "").strip().lstrip("\ufeff").replace(" ", "")
                if header_text:
                    fields[header_text] = municipal_rules.preserve_code_text(value)
            item_code = fields.get("分项工程编码") or fields.get("分项工程编号") or ""
            item_name = fields.get("分项工程名称") or ""
            if not item_code or not item_name:
                skipped += 1
                continue
            try:
                safe_code = self._safe_code(item_code)
            except ValueError:
                skipped += 1
                continue
            if self._name_key(safe_code) in seen_codes:
                skipped += 1
                continue
            import_order += 1
            fields.update({
                "节点类型": "item",
                "工程专业": municipal_rules.INDUSTRY_NAME,
                "分项工程编码": item_code,
                "分项工程名称": item_name,
                "合同工程名称": fields.get("合同或标段名称") or fields.get("合同工程名称") or current_engineering_project().get("project_name", ""),
                "项目划分顺序": str(import_order),
                "项目划分行号": str(row_number),
                "项目划分来源表": source_label,
            })
            before = self._metadata_path(safe_code).exists()
            saved = self.create_project(safe_code, item_name, " ".join(fields.values()), fields, import_order)
            if before and str(saved.get("division_type") or "") == "unit":
                kept_legacy += 1
            else:
                created += 1
            seen_codes.add(self._name_key(safe_code))
        return {"created": created, "skipped": skipped, "kept_legacy_units": kept_legacy, "updated": 0, "total": created, "source": source_label}

    def import_municipal_file(self, source):
        path = Path(source)
        suffix = path.suffix.lower()
        if suffix == ".csv":
            text = read_text_with_fallback(path)
            delimiter = "\t" if text.count("\t") >= text.count(",") else ","
            return self.import_municipal_records(list(csv.DictReader(io.StringIO(text), delimiter=delimiter)), path.name)
        if load_workbook is None:
            raise RuntimeError("缺少 openpyxl，请先运行：pip install -r requirements.txt")
        workbook = load_workbook(path, data_only=True)
        records = []
        for sheet in workbook.worksheets:
            rows = list(sheet.iter_rows(values_only=True))
            if not rows:
                continue
            headers = [self._cell_text(value).replace(" ", "") for value in rows[0]]
            for raw in rows[1:]:
                if not any(self._cell_text(value) for value in raw):
                    continue
                records.append({
                    header: municipal_rules.preserve_code_text(raw[index]) if index < len(raw) else ""
                    for index, header in enumerate(headers)
                    if header
                })
        return self.import_municipal_records(records, path.name)

    def import_projects_from_xlsx(self, source):
        if highway_rules.is_highway_name(current_engineering_project().get("industry")):
            return self.import_highway_file(source)
        if municipal_rules.is_municipal_name(current_engineering_project().get("industry")):
            return self.import_municipal_file(source)
        if load_workbook is None:
            raise RuntimeError("缺少 openpyxl，请先运行：pip install -r requirements.txt")

        path = Path(source)
        if not path.exists():
            raise FileNotFoundError(f"找不到项目划分表：{path}")
        if path.suffix.lower() not in EXCEL_EXTENSIONS:
            raise ValueError("项目划分表只支持 .xlsx/.xlsm")

        wb = load_workbook(path, data_only=True)
        created = 0
        skipped = 0
        seen_codes = self._existing_project_code_keys()
        import_order = 0

        for ws in wb.worksheets:
            rows = list(ws.iter_rows(values_only=True))
            if not rows:
                continue
            converted = self._legacy_division_records(rows)
            if converted:
                result = self.import_projects_from_records(converted, f"{ws.title}（自动识别）")
                created += result["created"]
                skipped += result["skipped"]
                continue
            header_index, headers = self._find_header(rows)
            if header_index is None:
                continue

            carry = {}
            for row_number, raw_row in enumerate(rows[header_index + 1 :], start=header_index + 2):
                row_values = [self._cell_text(v) for v in raw_row[: len(headers)]]
                if not any(row_values):
                    skipped += 1
                    continue

                fields = {}
                for i, header in enumerate(headers):
                    if not header:
                        continue
                    value = row_values[i] if i < len(row_values) else ""
                    if value:
                        carry[header] = value
                    elif self._is_hierarchy_header(header) and header in carry:
                        value = carry[header]
                    fields[header] = value

                if self._is_summary_row(fields):
                    skipped += 1
                    continue

                normalized_fields = self._normalize_project_fields(fields, ws.title)
                project_code = normalized_fields.get("单元工程编码", "")
                project_name = normalized_fields.get("单元工程名称", "")
                if not project_code:
                    skipped += 1
                    continue
                if not project_name:
                    project_name = project_code
                try:
                    safe_code = self._safe_code(project_code)
                except ValueError:
                    skipped += 1
                    continue
                code_key = self._name_key(safe_code)
                if not code_key or code_key in seen_codes:
                    skipped += 1
                    continue

                keywords = " ".join(v for v in normalized_fields.values() if v)
                import_order += 1
                normalized_fields["项目划分顺序"] = str(import_order)
                normalized_fields["项目划分来源表"] = ws.title
                normalized_fields["项目划分行号"] = str(row_number)
                match = match_standard_unit(project_name)
                normalized_fields["匹配标准单元"] = match.get("standard_unit_name", "")
                normalized_fields["划分类型"] = "划分工序单元" if match.get("division_type") == "process" else "不划分工序单元"
                normalized_fields["工序名称列表"] = "、".join(match.get("processes") or [])
                normalized_fields["匹配关键词"] = match.get("match_keyword", "")
                self.create_project(safe_code, project_name, keywords, normalized_fields, import_order)
                created += 1
                seen_codes.add(code_key)

        return {
            "created": created,
            "skipped": skipped,
            "updated": 0,
            "total": created,
            "source": str(path),
        }

    def import_projects_from_xls(self, source):
        if highway_rules.is_highway_name(current_engineering_project().get("industry")):
            raise ValueError("公路划分请使用 csv 或 xlsx，不套用水利单元表。")
        if municipal_rules.is_municipal_name(current_engineering_project().get("industry")):
            raise ValueError("市政划分请使用 csv 或 xlsx，并包含分项工程列。旧版 xls 仍只识别水利单元工程表。")
        """读取客户常用的旧版 Excel 文件，并自动识别项目划分层级。"""
        if xlrd is None:
            raise RuntimeError("缺少旧版 Excel 读取组件，请重新安装最新版软件")
        path = Path(source)
        if not path.exists():
            raise FileNotFoundError(f"找不到项目划分表：{path}")
        book = xlrd.open_workbook(str(path), on_demand=True)
        created = 0
        skipped = 0
        recognized = False
        try:
            for sheet in book.sheets():
                rows = [sheet.row_values(index) for index in range(sheet.nrows)]
                converted = self._legacy_division_records(rows)
                if not converted:
                    continue
                recognized = True
                result = self.import_projects_from_records(converted, f"{sheet.name}（自动识别）")
                created += result["created"]
                skipped += result["skipped"]
        finally:
            book.release_resources()
        if not recognized:
            raise ValueError("未识别到项目划分明细，请确认文件中包含单位工程、分部工程、单元工程名称和编码")
        return {"created": created, "skipped": skipped, "updated": 0, "total": created, "source": str(path)}

    def _legacy_division_records(self, rows):
        """把常见的合并单元格项目划分表自动转换为软件的八列结构。"""
        if len(rows) < 3:
            return []
        header_index = None
        for index, raw_row in enumerate(rows[:20]):
            values = [self._cell_text(value) for value in raw_row]
            joined = " ".join(values)
            if "单位工程" in joined and "分部工程" in joined and "单元工程" in joined:
                header_index = index
                break
        if header_index is None:
            return []
        headers = [self._cell_text(value).replace(" ", "") for value in rows[header_index]]
        data_start_index = header_index + 1
        unit_col = next((i for i, value in enumerate(headers) if "单位工程" in value), None)
        part_col = next((i for i, value in enumerate(headers) if "分部工程" in value), None)
        item_name_col = next((i for i, value in enumerate(headers) if "单元工程名称" in value), None)
        item_code_col = next((i for i, value in enumerate(headers) if "单元工程编号" in value or "单元工程编码" in value), None)
        # 两层合并表头：上一行是“子单位工程/分部工程/单元工程”，
        # 下一行才是“名称/编码”。例如湔江堰灌区项目划分表。
        if item_name_col is None or item_code_col is None:
            if header_index + 1 < len(rows):
                subheaders = [self._cell_text(value).replace(" ", "") for value in rows[header_index + 1]]
                combined_headers = []
                current_group = ""
                for index, header in enumerate(headers):
                    if header:
                        current_group = header
                    subheader = subheaders[index] if index < len(subheaders) else ""
                    combined_headers.append(f"{current_group}{subheader}" if current_group and subheader else header)
                candidate_unit_col = next((i for i, value in enumerate(combined_headers) if "单位工程名称" in value), None)
                candidate_part_col = next((i for i, value in enumerate(combined_headers) if "分部工程名称" in value), None)
                candidate_item_name_col = next((i for i, value in enumerate(combined_headers) if "单元工程名称" in value), None)
                candidate_item_code_col = next((i for i, value in enumerate(combined_headers) if "单元工程编号" in value or "单元工程编码" in value), None)
                if None not in {candidate_unit_col, candidate_part_col, candidate_item_name_col, candidate_item_code_col}:
                    headers = combined_headers
                    unit_col = candidate_unit_col
                    part_col = candidate_part_col
                    item_name_col = candidate_item_name_col
                    item_code_col = candidate_item_code_col
                    data_start_index = header_index + 2
        if None in {unit_col, part_col, item_name_col, item_code_col}:
            return []

        title = ""
        for raw_row in rows[:header_index]:
            for value in raw_row:
                text = self._cell_text(value)
                if "项目划分" in text:
                    title = re.sub(r"[\r\n]*项目划分及编码一览表.*$", "", text).strip()
                    break
            if title:
                break

        carry_unit = ""
        carry_part = ""
        records = []
        # 同时支持 A-1-1、A1-1-1 与 01-01-01 等工程划分编码。
        code_re = re.compile(r"(?:[A-Za-z]+\d*|\d+)(?:-[A-Za-z]*\d+)+")

        def split_name_code(value):
            text = self._cell_text(value)
            match = code_re.search(text)
            if not match:
                return text, ""
            name = (text[:match.start()] + text[match.end():]).strip(" \r\n-、，")
            return name, match.group(0)

        for raw_row in rows[data_start_index:]:
            values = [self._cell_text(value) for value in raw_row]
            if len(values) <= max(unit_col, part_col, item_name_col, item_code_col):
                continue
            if values[unit_col]:
                carry_unit = values[unit_col]
            if values[part_col]:
                carry_part = values[part_col]
            item_name = values[item_name_col]
            item_code = values[item_code_col]
            if not item_name or not item_code or not code_re.fullmatch(item_code):
                continue
            unit_name, unit_code = split_name_code(carry_unit)
            part_name, part_code = split_name_code(carry_part)
            parts = item_code.split("-")
            unit_code = unit_code or "-".join(parts[:2])
            part_code = part_code or "-".join(parts[:-1])
            markers = "".join(re.findall(r"^[●★☆▲△◆◇]+", item_name))
            clean_item_name = re.sub(r"^[●★☆▲△◆◇]+", "", item_name).strip()
            keywords = " ".join(filter(None, ["重要隐蔽" if "●" in markers else "", "关键部位" if "★" in markers else ""]))
            records.append({
                "合同工程名称": title,
                "单位工程名称": unit_name or unit_code,
                "单位工程编码": unit_code,
                "分部工程名称": part_name or part_code,
                "分部工程编码": part_code,
                "单元工程名称": clean_item_name,
                "单元工程编码": item_code,
                "关键词": keywords,
            })
        return records

    def import_projects_from_records(self, records, source_label="粘贴导入"):
        if highway_rules.is_highway_name(current_engineering_project().get("industry")):
            return self.import_highway_records(records, source_label)
        if municipal_rules.is_municipal_name(current_engineering_project().get("industry")):
            return self.import_municipal_records(records, source_label)
        created = 0
        skipped = 0
        seen_codes = self._existing_project_code_keys()
        import_order = 0

        for row_number, raw_fields in enumerate(records, start=2):
            fields = {}
            for header, value in dict(raw_fields or {}).items():
                header_text = str(header or "").strip().lstrip("\ufeff")
                if header_text:
                    fields[header_text] = self._cell_text(value)
            if not any(fields.values()):
                skipped += 1
                continue
            if self._is_summary_row(fields):
                skipped += 1
                continue

            normalized_fields = self._normalize_project_fields(fields, source_label)
            project_code = normalized_fields.get("单元工程编码") or self._pick_code(normalized_fields)
            project_name = normalized_fields.get("单元工程名称") or self._pick_name(normalized_fields) or project_code
            if not project_code:
                skipped += 1
                continue
            try:
                safe_code = self._safe_code(project_code)
            except ValueError:
                skipped += 1
                continue
            code_key = self._name_key(safe_code)
            if not code_key:
                skipped += 1
                continue

            keywords = " ".join(v for v in normalized_fields.values() if v)
            import_order += 1
            normalized_fields["项目划分顺序"] = str(import_order)
            normalized_fields["项目划分来源表"] = source_label
            normalized_fields["项目划分行号"] = str(row_number)
            match = match_standard_unit(project_name)
            normalized_fields["匹配标准单元"] = match.get("standard_unit_name", "")
            normalized_fields["划分类型"] = "划分工序单元" if match.get("division_type") == "process" else "不划分工序单元"
            normalized_fields["工序名称列表"] = "、".join(match.get("processes") or [])
            normalized_fields["匹配关键词"] = match.get("match_keyword", "")
            existed = code_key in seen_codes
            # 同一编码重新导入：复用已有单元(保留照片)，更新划分信息
            self.create_project(safe_code, project_name, keywords, normalized_fields, import_order)
            if existed:
                skipped += 1
            else:
                created += 1
                seen_codes.add(code_key)

        return {
            "created": created,
            "skipped": skipped,
            "updated": 0,
            "total": created,
            "source": source_label,
        }

    def import_projects_from_text(self, text):
        text = str(text or "").strip()
        if not text:
            raise ValueError("请粘贴项目划分表内容")
        delimiter = "\t" if text.count("\t") >= text.count(",") else ","
        reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
        if not reader.fieldnames:
            raise ValueError("粘贴内容缺少表头")
        return self.import_projects_from_records(reader, "粘贴导入")

    def clear_project_division(self):
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_dir = self.root / f"_deleted_projects_{stamp}"
        moved = 0
        for project_dir in list(self.root.iterdir()):
            if not project_dir.is_dir() or project_dir.name.startswith("_"):
                continue
            try:
                data = self._read_metadata(project_dir.name)
            except Exception:
                continue
            if not project_matches_engineering(data):
                continue
            backup_dir.mkdir(parents=True, exist_ok=True)
            target = backup_dir / project_dir.name
            suffix = 1
            while target.exists():
                suffix += 1
                target = backup_dir / f"{project_dir.name}_{suffix}"
            shutil.move(str(project_dir), str(target))
            moved += 1
        self.invalidate_projects_cache()
        return {"deleted": moved, "backup": str(backup_dir) if moved else ""}

    def _cell_text(self, value):
        if value is None:
            return ""
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value).strip()

    def _find_header(self, rows):
        best_index = None
        best_score = 0
        best_headers = []
        for idx, row in enumerate(rows[:30]):
            headers = [self._cell_text(v) for v in row]
            joined = " ".join(headers)
            score = 0
            for word in ["编码", "编号", "名称", "单位工程", "分部工程", "分项工程", "单元工程"]:
                if word in joined:
                    score += 1
            non_empty = sum(1 for h in headers if h)
            if score >= 2 and non_empty >= 2 and score > best_score:
                best_index = idx
                best_score = score
                best_headers = self._dedupe_headers(headers)
        if best_index is not None:
            return best_index, best_headers

        for idx, row in enumerate(rows[:10]):
            values = [self._cell_text(v) for v in row]
            if sum(1 for v in values if v) >= 2:
                return idx, self._dedupe_headers(values)
        return None, []

    def _dedupe_headers(self, headers):
        result = []
        counts = {}
        for i, header in enumerate(headers):
            name = header or f"列{i + 1}"
            counts[name] = counts.get(name, 0) + 1
            if counts[name] > 1:
                name = f"{name}_{counts[name]}"
            result.append(name)
        return result

    def _is_hierarchy_header(self, header):
        normalized_header = "".join(header.split()).lower()
        if any(k in normalized_header for k in ["单位", "分部", "分项", "单元", "工程", "项目", "编码", "编号", "代码", "名称"]):
            return True
        return any(k in header for k in ["单位", "分部", "分项", "单元", "工程", "项目", "编码", "编号", "名称"])

    def _normalized_header(self, header):
        return re.sub(r"\s+", "", str(header or "")).lower()

    def _get_field(self, fields, *needles):
        normalized_needles = [self._normalized_header(needle) for needle in needles]
        for header, value in fields.items():
            if not value:
                continue
            normalized_header = self._normalized_header(header)
            if any(needle and needle in normalized_header for needle in normalized_needles):
                return value
        return ""

    def _is_summary_row(self, fields):
        for header, value in fields.items():
            if not value:
                continue
            text = str(value).strip()
            if text == "合计" or text.startswith("合计"):
                return True
            if "序号" in header and "合计" in text:
                return True
        return False

    def _split_name_code(self, value):
        text = str(value or "").strip()
        if not text:
            return "", ""
        parts = [p.strip() for p in re.split(r"[\r\n]+", text) if p and p.strip()]
        code_pattern = re.compile(r"[A-Za-z]+[A-Za-z0-9-]*-\d(?:[A-Za-z0-9-]*)")
        code = ""
        name_parts = []
        for part in parts:
            match = code_pattern.search(part)
            if match:
                code = match.group(0)
                name = (part[: match.start()] + part[match.end() :]).strip(" -")
                if name:
                    name_parts.append(name)
            else:
                name_parts.append(part)
        if not code:
            match = code_pattern.search(text)
            if match:
                code = match.group(0)
                name = (text[: match.start()] + text[match.end() :]).strip(" \r\n-")
                return name, code
        return " ".join(name_parts).strip(), code

    def _unit_from_sheet(self, sheet_name, unit_code):
        parts = unit_code.split("-")
        inferred_code = "-".join(parts[:2]) if len(parts) >= 2 else ""
        return sheet_name.strip(), inferred_code

    def _normalize_project_fields(self, fields, sheet_name):
        normalized = dict(fields)
        unit_code = self._get_field(fields, "单元工程编码", "单元编码")
        unit_name = self._get_field(fields, "单元工程名称", "单元名称")
        if not unit_code:
            return normalized
        # 单元工程名称里混入编码时自动拆开（如“土方开挖（0+000-0+100） A-3-1-1”）
        if unit_name:
            code_tail = str(unit_code).strip()
            if code_tail and unit_name.endswith(code_tail):
                unit_name = unit_name[: -len(code_tail)].strip(" -")
            elif code_tail and f" {code_tail}" in unit_name:
                unit_name = unit_name.split(f" {code_tail}")[0].strip(" -")
            elif code_tail and f"\n{code_tail}" in unit_name:
                unit_name = unit_name.split(f"\n{code_tail}")[0].strip(" -")
            if not unit_name:
                unit_name = str(unit_code).strip()

        part_combined = self._get_field(fields, "分部工程名称及编码", "分部工程")
        part_name_candidate = self._get_field(fields, "分部工程名称")
        part_code_candidate = self._get_field(fields, "分部工程编码")
        combined_name, combined_code = self._split_name_code(part_combined)
        candidate_name, candidate_code = self._split_name_code(part_name_candidate)
        _, explicit_part_code = self._split_name_code(part_code_candidate)
        part_name = candidate_name or combined_name
        part_code = explicit_part_code or candidate_code or combined_code or part_code_candidate
        if not part_code:
            part_code = "-".join(unit_code.split("-")[:-1])

        unit_project_name = self._get_field(fields, "单位工程名称")
        unit_project_code = self._get_field(fields, "单位工程编码")
        unit_combined = self._get_field(fields, "单位工程名称及编码", "单位工程")
        combined_unit_name, combined_unit_code = self._split_name_code(unit_combined)
        unit_project_name = unit_project_name or combined_unit_name
        unit_project_code = unit_project_code or combined_unit_code
        inferred_unit_name, inferred_unit_code = self._unit_from_sheet(sheet_name, unit_code)
        unit_project_name = unit_project_name or inferred_unit_name
        unit_project_code = unit_project_code or inferred_unit_code

        project_info = read_project_info()
        contract_name = (
            self._get_field(fields, "合同工程名称")
            or project_info.get("project_name")
            or "未填写合同工程"
        )
        normalized.update(
            {
                "合同工程名称": contract_name,
                "单位工程名称": unit_project_name,
                "单位工程编码": unit_project_code,
                "单位工程名称及编码": f"{unit_project_name}\n{unit_project_code}".strip(),
                "分部工程名称": part_name,
                "分部工程编码": part_code,
                "分部工程名称及编码": f"{part_name}\n{part_code}".strip(),
                "单元工程名称": unit_name,
                "单元工程编码": unit_code,
                "来源工作表": sheet_name,
            }
        )
        return normalized

    def _pick_code(self, fields):
        normal_preferred = ["项目划分编码", "项目编码", "单元工程编码", "单元编码", "单位工程编码", "分部工程编码", "分项工程编码", "工程编号", "项目编号", "编号", "编码", "代码"]
        for key in normal_preferred:
            for header, value in fields.items():
                normalized_header = "".join(header.split()).lower()
                if value and key.lower() in normalized_header:
                    return value
        preferred = ["项目划分编码", "单元工程编号", "单位工程编号", "分部工程编号", "分项工程编号", "工程编号", "编号", "编码", "代码"]
        for key in preferred:
            for header, value in fields.items():
                if value and key in header:
                    return value
        for header, value in fields.items():
            if value and ("编号" in header or "编码" in header):
                return value
        return ""

    def _pick_name(self, fields):
        normal_preferred = ["单元工程名称", "项目划分名称", "项目名称", "工程名称", "单位工程名称", "分部工程名称", "分项工程名称", "单位工程", "分部工程", "分项工程", "名称"]
        for key in normal_preferred:
            for header, value in fields.items():
                normalized_header = "".join(header.split()).lower()
                if value and key.lower() in normalized_header:
                    return value
        preferred = ["单元工程名称", "项目划分名称", "项目名称", "工程名称", "单位工程", "分部工程", "分项工程", "名称"]
        for key in preferred:
            for header, value in fields.items():
                if value and key in header:
                    return value
        for header, value in fields.items():
            if value and "名称" in header:
                return value
        return ""

    def _name_key(self, name):
        return re.sub(r"\s+", "", str(name or "")).lower()

    def _existing_project_code_keys(self):
        keys = set()
        for project in self.list_projects():
            key = self._name_key(project.get("project_code"))
            if key:
                keys.add(key)
        return keys

    def export_csv(self, project_code):
        data = self._read_metadata(project_code)
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["项目编码", "项目名称", "照片编号", "照片文件", "原文件名", "描述", "上传时间"])
        for photo in data.get("photos", []):
            writer.writerow(
                [
                    data["project_code"],
                    data.get("project_name", ""),
                    photo.get("id", ""),
                    photo.get("filename", ""),
                    photo.get("original_name", ""),
                    photo.get("description", ""),
                    photo.get("upload_time", ""),
                ]
            )
        return output.getvalue().encode("utf-8-sig")

    def export_zip(self, project_code):
        data = self._read_metadata(project_code)
        memory = io.BytesIO()
        with zipfile.ZipFile(memory, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("metadata.json", json.dumps(data, ensure_ascii=False, indent=2))
            zf.writestr("metadata.csv", self.export_csv(project_code))
            photos_dir = self._photos_dir(project_code)
            watermark = watermark_text_for_user()
            for photo in data.get("photos", []):
                file_path = photos_dir / photo.get("filename", "")
                if not file_path.exists():
                    continue
                if watermark:
                    out = add_watermark_to_image(file_path, watermark)
                    if out is not None:
                        zf.writestr(f"photos/{file_path.name}", out.getvalue())
                        continue
                zf.write(file_path, f"photos/{file_path.name}")
        memory.seek(0)
        return memory

    def export_engineering_package(self):
        engineering_project = current_engineering_project()
        projects = self.list_projects(include_other=True)
        package = {
            "format": "engineering-image-package",
            "version": 1,
            "exported_at": now_text(),
            "engineering_project": engineering_project,
            "projects": [],
        }
        memory = io.BytesIO()
        with zipfile.ZipFile(memory, "w", zipfile.ZIP_DEFLATED) as zf:
            for project in projects:
                code = project.get("project_code")
                if not code:
                    continue
                data = self.get_project(code)
                package["projects"].append(data)
                photos_dir = self._photos_dir(code)
                watermark = watermark_text_for_user()
                for photo in data.get("photos", []):
                    file_path = photos_dir / photo.get("filename", "")
                    if not file_path.exists():
                        continue
                    if watermark:
                        out = add_watermark_to_image(file_path, watermark)
                        if out is not None:
                            zf.writestr(f"photos/{code}/{file_path.name}", out.getvalue())
                            continue
                    zf.write(file_path, f"photos/{code}/{file_path.name}")
            zf.writestr("package.json", json.dumps(package, ensure_ascii=False, indent=2))
        memory.seek(0)
        return memory

    def import_engineering_package(self, package_path):
        imported_projects = 0
        imported_photos = 0
        current_id = active_engineering_project_id()
        with zipfile.ZipFile(package_path) as zf:
            try:
                package = json.loads(zf.read("package.json").decode("utf-8-sig"))
            except KeyError as exc:
                raise ValueError("资料包缺少 package.json") from exc
            if package.get("format") != "engineering-image-package":
                raise ValueError("资料包格式不正确")
            for data in package.get("projects", []):
                if not isinstance(data, dict):
                    continue
                code = self._safe_code(data.get("project_code") or "")
                source_fields = dict(data.get("source_fields") or {})
                source_fields["工程项目ID"] = current_id
                source_fields["工程项目名称"] = current_engineering_project().get("project_name", "")
                data["project_code"] = code
                data["engineering_project_id"] = current_id
                data["source_fields"] = source_fields
                project_dir = self._project_dir(code)
                photos_dir = self._photos_dir(code)
                photos_dir.mkdir(parents=True, exist_ok=True)
                for photo in data.get("photos", []):
                    filename = secure_filename(photo.get("filename") or "")
                    if not filename:
                        continue
                    source_name = f"photos/{code}/{filename}"
                    if source_name not in zf.namelist():
                        continue
                    target = photos_dir / filename
                    suffix = 1
                    original_target = target
                    while target.exists():
                        suffix += 1
                        target = original_target.with_name(f"{original_target.stem}_{suffix}{original_target.suffix}")
                    with zf.open(source_name) as src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    photo["filename"] = target.name
                    imported_photos += 1
                project_dir.mkdir(parents=True, exist_ok=True)
                self._write_metadata(code, data)
                imported_projects += 1
        return {"imported_projects": imported_projects, "imported_photos": imported_photos}

    def dashboard(self, include_other=False):
        projects = self.list_projects(include_other=include_other)
        photo_count = sum(p["photo_count"] for p in projects)
        construction_photo_count = sum(p.get("construction_photo_count", 0) for p in projects)
        supervision_photo_count = sum(p.get("supervision_photo_count", 0) for p in projects)
        latest = ""
        for project in projects:
            if project["latest_upload"] and project["latest_upload"] > latest:
                latest = project["latest_upload"]
        return {
            "project_count": len(projects),
            "photo_count": photo_count,
            "construction_photo_count": construction_photo_count,
            "supervision_photo_count": supervision_photo_count,
            "latest_upload": latest,
        }


manager = AlbumManager(ALBUMS_DIR)

PHOTO_OPTIMIZATION_STATUS_PATH = DATA_DIR / "photo_optimization_status.json"
_photo_optimization_lock = threading.Lock()
_photo_optimization_thread = None
_photo_optimization_pause = threading.Event()
_photo_optimization_status = {
    "state": "idle", "total": 0, "completed": 0, "optimized": 0,
    "failed": 0, "saved_bytes": 0, "current": "", "errors": [],
}


def _public_photo_optimization_status():
    with _photo_optimization_lock:
        status = dict(_photo_optimization_status)
        status["errors"] = list(status.get("errors") or [])[-10:]
        status["paused"] = _photo_optimization_pause.is_set()
        return status


def _persist_photo_optimization_status():
    try:
        status = _public_photo_optimization_status()
        temp_path = PHOTO_OPTIMIZATION_STATUS_PATH.with_suffix(".tmp")
        temp_path.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp_path, PHOTO_OPTIMIZATION_STATUS_PATH)
    except OSError:
        pass


def _photo_optimization_worker():
    global _photo_optimization_thread
    try:
        work = []
        for project in manager.list_projects(include_other=True):
            code = str(project.get("project_code") or "")
            if not code:
                continue
            try:
                data = manager.get_project(code)
                for photo in data.get("photos", []):
                    if photo.get("mobile_original_received"):
                        # 手机原图以原字节作为电脑端正式归档，不参与旧的
                        # 300KB 日常使用图后台优化。
                        continue
                    target = manager._photos_dir(code) / Path(str(photo.get("filename") or "")).name
                    backup_name = str(photo.get("original_backup") or "")
                    backup_exists = bool(backup_name and manager._original_path(code, backup_name).exists())
                    if target.exists() and (target.stat().st_size > manager.PHOTO_MAX_BYTES or not backup_exists):
                        work.append((code, str(photo.get("id") or ""), target.stat().st_size))
            except Exception:
                continue
        with _photo_optimization_lock:
            _photo_optimization_status.update({
                "state": "running", "total": len(work), "completed": 0,
                "optimized": 0, "failed": 0, "saved_bytes": 0, "current": "", "errors": [],
            })
        _persist_photo_optimization_status()
        for code, photo_id, before_size in work:
            while _photo_optimization_pause.is_set():
                threading.Event().wait(0.25)
            with _photo_optimization_lock:
                _photo_optimization_status["current"] = f"{code} / {photo_id}"
            try:
                item = manager.optimize_existing_photo(code, photo_id)
                after_size = int(item.get("stored_bytes") or before_size)
                with _photo_optimization_lock:
                    _photo_optimization_status["completed"] += 1
                    if after_size < before_size:
                        _photo_optimization_status["optimized"] += 1
                        _photo_optimization_status["saved_bytes"] += before_size - after_size
            except Exception as exc:
                with _photo_optimization_lock:
                    _photo_optimization_status["completed"] += 1
                    _photo_optimization_status["failed"] += 1
                    _photo_optimization_status.setdefault("errors", []).append(f"{code}/{photo_id}: {exc}")
            if _photo_optimization_status["completed"] % 10 == 0:
                _persist_photo_optimization_status()
        with _photo_optimization_lock:
            _photo_optimization_status["state"] = "complete"
            _photo_optimization_status["current"] = ""
        _persist_photo_optimization_status()
    finally:
        with _photo_optimization_lock:
            _photo_optimization_thread = None


def ensure_photo_optimizer_started(delay_seconds=2.0):
    global _photo_optimization_thread
    with _photo_optimization_lock:
        if _photo_optimization_thread and _photo_optimization_thread.is_alive():
            return
        def delayed_worker():
            threading.Event().wait(max(0, float(delay_seconds)))
            _photo_optimization_worker()
        _photo_optimization_thread = threading.Thread(target=delayed_worker, name="photo-optimizer", daemon=True)
        _photo_optimization_thread.start()


def app_license_status():
    status = licensing.license_status()
    photo_count = manager.dashboard(include_other=True).get("photo_count", 0)
    free_cfg = cloud_client.product_config().get("free", {})
    trial_active = False
    trial_period_active = bool(status.get("trial_period_active"))
    upload_expiry_enabled = bool(free_cfg.get("upload_expiry_enabled", False))
    status.update({
        "trial_limit": status.get("trial_valid_days", 30),
        "photo_count": photo_count,
        "trial_active": trial_active,
        "trial_remaining": None if status.get("ok") else max(0, int(status.get("trial_days_remaining") or 0)),
        "upload_locked": upload_expiry_enabled and (not status.get("ok")) and not trial_period_active,
        "plan": "member" if status.get("ok") else "free",
        "free_forever": not upload_expiry_enabled,
        "free_photo_limit": int(free_cfg.get("photo_limit") or FREE_PHOTO_LIMIT),
    })
    return status


def _read_share_points():
    if not SHARE_POINTS_PATH.exists():
        return {"events": []}
    try:
        with SHARE_POINTS_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault("events", [])
            return data
    except Exception:
        pass
    return {"events": []}


def _write_share_points(data):
    SHARE_POINTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with SHARE_POINTS_PATH.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _share_target_key(value):
    text = re.sub(r"\s+", "", str(value or "").strip().lower())
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def share_points_status():
    data = _read_share_points()
    events = data.get("events") if isinstance(data.get("events"), list) else []
    valid_events = [event for event in events if event.get("points")]
    total = sum(int(event.get("points") or 0) for event in valid_events)
    today = datetime.now().strftime("%Y-%m-%d")
    today_count = sum(1 for event in valid_events if str(event.get("created_at", "")).startswith(today))
    return {
        "total_points": total,
        "points_per_share": SHARE_POINTS_PER_PERSON,
        "redeem_threshold": SHARE_POINTS_REDEEM_THRESHOLD,
        "daily_limit": SHARE_POINTS_DAILY_LIMIT,
        "today_count": today_count,
        "today_remaining": max(0, SHARE_POINTS_DAILY_LIMIT - today_count),
        "redeemable_count": total // SHARE_POINTS_REDEEM_THRESHOLD,
        "lifetime_price": LIFETIME_LICENSE_PRICE,
        "machine_id": licensing.machine_id(),
        "events": valid_events[-20:],
    }


def add_share_points(target, note=""):
    data = _read_share_points()
    events = data.get("events") if isinstance(data.get("events"), list) else []
    target_text = str(target or "").strip()
    target_key = _share_target_key(target_text)
    if not target_key:
        raise ValueError("请输入分享对象，例如微信群名、好友昵称或手机号后四位")
    if any(event.get("target_key") == target_key for event in events):
        raise ValueError("这个分享对象已记录过，不能重复积分")
    today = datetime.now().strftime("%Y-%m-%d")
    today_count = sum(1 for event in events if event.get("points") and str(event.get("created_at", "")).startswith(today))
    if today_count >= SHARE_POINTS_DAILY_LIMIT:
        raise ValueError(f"今日最多记录 {SHARE_POINTS_DAILY_LIMIT} 次分享，明天再继续")
    event = {
        "created_at": now_text(),
        "target_hint": target_text[:24],
        "target_key": target_key,
        "points": SHARE_POINTS_PER_PERSON,
        "note": str(note or "").strip()[:80],
        "machine_id": licensing.machine_id(),
    }
    events.append(event)
    data["events"] = events[-500:]
    _write_share_points(data)
    return share_points_status()


def request_print_style():
    return str(request.args.get("style") or "").strip().lower()


def print_layout_from_request():
    if request_print_style() == "album4":
        return "landscape"
    # 侧签是固定竖版：照片在左、侧签在右，上下各一行。
    if request_print_style() == "sidelabel":
        return "portrait"
    style = request_print_style()
    style_defaults = PRINT_STYLE_DEFAULTS.get(style)
    saved_layout = read_engineering_settings().get("print_layout", "landscape")
    default_layout = (
        style_defaults.get("print_layout", saved_layout)
        if style_defaults
        else saved_layout
    )
    layout = str(request.args.get("layout") or default_layout).strip().lower()
    return "portrait" if layout == "portrait" else "landscape"


def print_page_size_from_request():
    if request_print_style() == "album4":
        return 4
    if request_print_style() == "sidelabel":
        return 2
    style = request_print_style()
    style_defaults = PRINT_STYLE_DEFAULTS.get(style)
    default_size = (
        style_defaults["print_page_size"]
        if style_defaults
        else read_engineering_settings().get("print_page_size", 4)
    )
    try:
        value = int(request.args.get("page_size") or default_size)
    except (TypeError, ValueError):
        value = 4
    return value if 1 <= value <= 12 else 4


PRINT_PHOTO_PRESETS_CM = {
    "4inch": (10.2, 7.6),
    "5inch": (12.7, 8.9),
    "6inch": (15.2, 10.2),
}


PRINT_STYLE_DEFAULTS = {
    # New visible print presets. Paper direction and caption output mode are
    # intentionally NOT baked into these presets; the UI sends those as two
    # independent segmented choices.
    "one": {
        "print_page_size": 1,
        "print_single_alignment": "center",
        "print_photo_preset": "custom",
        "print_photo_width_cm": 1.0,
        "print_photo_height_cm": 1.0,
        "print_caption_position": "bottom",
        "print_caption_size_mm": 7.5,
        "print_caption_font_size": 10.0,
        "print_margin_top_mm": 20.0,
        "print_margin_right_mm": 20.0,
        "print_margin_bottom_mm": 20.0,
        "print_margin_left_mm": 20.0,
        "print_horizontal_gap_mm": 2.0,
        "print_vertical_gap_mm": 2.0,
        "print_image_fit": "contain",
        "print_show_page_title": True,
        "print_auto_fill": True,
    },
    "two": {
        "print_page_size": 2,
        "print_single_alignment": "center",
        "print_photo_preset": "custom",
        "print_photo_width_cm": 1.0,
        "print_photo_height_cm": 1.0,
        "print_caption_position": "bottom",
        "print_caption_size_mm": 7.5,
        "print_caption_font_size": 10.0,
        "print_margin_top_mm": 20.0,
        "print_margin_right_mm": 20.0,
        "print_margin_bottom_mm": 20.0,
        "print_margin_left_mm": 20.0,
        "print_horizontal_gap_mm": 3.0,
        "print_vertical_gap_mm": 3.0,
        "print_image_fit": "contain",
        "print_show_page_title": True,
        "print_auto_fill": True,
    },
    "four": {
        "print_page_size": 4,
        "print_single_alignment": "center",
        "print_photo_preset": "custom",
        "print_photo_width_cm": 1.0,
        "print_photo_height_cm": 1.0,
        "print_caption_position": "bottom",
        "print_caption_size_mm": 7.5,
        "print_caption_font_size": 10.0,
        "print_margin_top_mm": 20.0,
        "print_margin_right_mm": 20.0,
        "print_margin_bottom_mm": 20.0,
        "print_margin_left_mm": 20.0,
        "print_horizontal_gap_mm": 3.0,
        "print_vertical_gap_mm": 3.0,
        "print_image_fit": "contain",
        "print_show_page_title": True,
        "print_auto_fill": True,
    },
    # Compatibility aliases for old saved/bookmarked links. They now use the
    # safe cell allocator instead of fixed 18.5x12.3cm dimensions.
    "default": {"print_layout": "landscape", "print_page_size": 4, "print_photo_preset": "custom", "print_photo_width_cm": 1.0, "print_photo_height_cm": 1.0, "print_caption_position": "bottom", "print_caption_size_mm": 7.5, "print_caption_font_size": 10.0, "print_margin_top_mm": 20.0, "print_margin_right_mm": 20.0, "print_margin_bottom_mm": 20.0, "print_margin_left_mm": 20.0, "print_horizontal_gap_mm": 3.0, "print_vertical_gap_mm": 3.0, "print_image_fit": "contain", "print_show_page_title": True, "print_auto_fill": True},
    "portrait2": {"print_layout": "portrait", "print_page_size": 2, "print_photo_preset": "custom", "print_photo_width_cm": 1.0, "print_photo_height_cm": 1.0, "print_caption_position": "bottom", "print_caption_size_mm": 7.5, "print_caption_font_size": 10.0, "print_margin_top_mm": 20.0, "print_margin_right_mm": 20.0, "print_margin_bottom_mm": 20.0, "print_margin_left_mm": 20.0, "print_horizontal_gap_mm": 3.0, "print_vertical_gap_mm": 3.0, "print_image_fit": "contain", "print_show_page_title": True, "print_auto_fill": True},
    "landscape2": {"print_layout": "landscape", "print_page_size": 2, "print_photo_preset": "custom", "print_photo_width_cm": 1.0, "print_photo_height_cm": 1.0, "print_caption_position": "bottom", "print_caption_size_mm": 7.5, "print_caption_font_size": 10.0, "print_margin_top_mm": 20.0, "print_margin_right_mm": 20.0, "print_margin_bottom_mm": 20.0, "print_margin_left_mm": 20.0, "print_horizontal_gap_mm": 3.0, "print_vertical_gap_mm": 3.0, "print_image_fit": "contain", "print_show_page_title": True, "print_auto_fill": True},
    "single": {"print_layout": "landscape", "print_page_size": 1, "print_single_alignment": "center", "print_photo_preset": "custom", "print_photo_width_cm": 1.0, "print_photo_height_cm": 1.0, "print_caption_position": "bottom", "print_caption_size_mm": 7.5, "print_caption_font_size": 10.0, "print_margin_top_mm": 20.0, "print_margin_right_mm": 20.0, "print_margin_bottom_mm": 20.0, "print_margin_left_mm": 20.0, "print_horizontal_gap_mm": 2.0, "print_vertical_gap_mm": 2.0, "print_image_fit": "contain", "print_show_page_title": True, "print_auto_fill": True},
}


def print_settings_from_request():
    settings = read_engineering_settings()
    style = str(request.args.get("style") or "").strip().lower()
    style_defaults = PRINT_STYLE_DEFAULTS.get(style)
    if style_defaults:
        settings.update(style_defaults)
    preset = str(request.args.get("photo_preset") or settings.get("print_photo_preset") or "5inch")
    if preset not in {*PRINT_PHOTO_PRESETS_CM, "custom"}:
        preset = "5inch"
    if preset in PRINT_PHOTO_PRESETS_CM:
        width_cm, height_cm = PRINT_PHOTO_PRESETS_CM[preset]
    else:
        width_cm = normalize_print_photo_size(request.args.get("photo_width_cm") or settings.get("print_photo_width_cm")) or 12.7
        height_cm = normalize_print_photo_size(request.args.get("photo_height_cm") or settings.get("print_photo_height_cm")) or 8.9
    settings["print_photo_preset"] = preset
    settings["print_photo_width_cm"] = width_cm
    settings["print_photo_height_cm"] = height_cm
    single_alignment = str(
        request.args.get("single_alignment")
        or settings.get("print_single_alignment")
        or "center"
    ).strip().lower()
    settings["print_single_alignment"] = (
        single_alignment if single_alignment in {"center", "top"} else "center"
    )
    def request_float(name, default, minimum, maximum):
        try:
            return max(minimum, min(maximum, float(request.args.get(name, default))))
        except (TypeError, ValueError):
            return default

    position = str(request.args.get("caption_position") or settings.get("print_caption_position") or "bottom")
    settings["print_caption_position"] = position if position in {"hidden", "left", "right", "top", "bottom"} else "bottom"
    caption_mode = str(request.args.get("caption_mode") or settings.get("print_caption_mode") or "inline").strip().lower()
    settings["print_caption_mode"] = caption_mode if caption_mode in {"inline", "separate"} else "inline"
    auto_fill_raw = str(request.args.get("auto_fill", "1" if settings.get("print_auto_fill", True) else "0")).strip().lower()
    settings["print_auto_fill"] = auto_fill_raw not in {"0", "false", "no", "off"}
    settings["print_caption_font_size"] = request_float("caption_font_size", settings.get("print_caption_font_size", 10.0), 5.0, 14.0)
    settings["print_caption_size_mm"] = request_float("caption_size_mm", settings.get("print_caption_size_mm", 7.5), 4.0, 60.0)
    for side in ("top", "right", "bottom", "left"):
        key = f"print_margin_{side}_mm"
        settings[key] = request_float(f"margin_{side}_mm", settings.get(key, 20.0), 0.0, 30.0)
    settings["print_horizontal_gap_mm"] = request_float("horizontal_gap_mm", settings.get("print_horizontal_gap_mm", 2.0), 0.0, 20.0)
    settings["print_vertical_gap_mm"] = request_float("vertical_gap_mm", settings.get("print_vertical_gap_mm", 2.0), 0.0, 20.0)
    image_fit = str(request.args.get("image_fit") or settings.get("print_image_fit") or "contain")
    settings["print_image_fit"] = image_fit if image_fit in {"cover", "contain"} else "contain"
    show_page_title = str(request.args.get("show_page_title", "1" if settings.get("print_show_page_title", True) else "0")).lower()
    settings["print_show_page_title"] = show_page_title not in {"0", "false", "no", "off"}
    allowed_fields = {"id", "title", "project_name", "part_name", "photo_date", "photographer", "description"}
    raw_fields = request.args.get("caption_fields")
    if raw_fields is None:
        fields = settings.get("print_caption_fields") or ["title", "id", "part_name", "photo_date", "photographer"]
    else:
        fields = [item.strip() for item in str(raw_fields).split(",") if item.strip()]
    settings["print_caption_fields"] = [field for field in fields if field in allowed_fields]
    style = request_print_style()
    settings["print_style"] = style
    if style == "album4":
        # 整张 A4 由模板按毫米排版，不继承自定义方案的页边距、另页标签或裁切。
        settings.update(print_layout="landscape", print_page_size=4, print_caption_mode="inline",
                        print_show_page_title=True, print_image_fit="contain")
        settings["album_crop"] = request.args.get("image_fit") != "contain"
        engineering = current_engineering_project() or {}
        settings["album_project"] = str(engineering.get("project_name") or "").strip()
        settings["album_place"] = str(engineering.get("location") or "").strip()
        if not settings["album_place"] and engineering.get("id") == DEFAULT_ENGINEERING_PROJECT_ID:
            settings["album_place"] = str(read_project_info().get("location") or "").strip()
    if style == "sidelabel":
        # 侧签页边距跟版式走，不用自定义/出厂的 20mm，避免把侧签内容挤变形。
        for side in ("top", "right", "bottom", "left"):
            if request.args.get(f"margin_{side}_mm") is None:
                settings[f"print_margin_{side}_mm"] = SIDE_LABEL_MARGIN_MM
        settings["side_label_metrics"] = side_label_metrics()
        settings["print_show_page_title"] = False
        # 侧签照片框是固定 5 寸，必须裁满，不能再按「完整显示」上下留白。
        settings["print_image_fit"] = "cover"
        settings["print_caption_mode"] = "inline"
        requested_slip_side = str(request.args.get("slip_side") or settings.get("print_slip_side") or "right").strip().lower()
        settings["print_slip_side"] = requested_slip_side if requested_slip_side in {"left", "right"} else "right"
    return settings


def print_photo_ids_from_request():
    raw = str(request.args.get("ids") or "").strip()
    if not raw:
        return set()
    return {item.strip() for item in raw.split(",") if item.strip()}


def _last_print_item(project, photos, category=""):
    """将已经解析完成的照片固定为可重打的 ID 清单。"""
    photo_ids = [str(photo.get("id") or "").strip() for photo in photos or []]
    photo_ids = [photo_id for photo_id in photo_ids if photo_id]
    if not photo_ids:
        return {}
    return {
        "project_code": str((project or {}).get("project_code") or "").strip(),
        "category": category if category in PHOTO_CATEGORIES else "",
        "photo_ids": photo_ids,
    }


def remember_last_print_job(groups, mode="print"):
    """按当前工程记录本次真正进入预览的照片，供“上次打印”精确重放。"""
    payload = _normalize_last_print_job({
        "mode": mode,
        "groups": groups,
        "saved_at": int(time.time()),
    })
    if not payload:
        return {}
    try:
        settings = read_engineering_settings()
        settings["last_print_job"] = payload
        write_engineering_settings(settings)
    except Exception:
        # 打印本身不能因为“记住上次打印”失败而中断；下次仍可正常打印。
        app.logger.warning("保存上次打印任务失败", exc_info=True)
        return {}
    return payload


def restore_last_print_groups(print_settings):
    """从工程设置恢复上次已固定的照片 ID；已删除照片会自动跳过。"""
    job = _normalize_last_print_job(read_engineering_settings().get("last_print_job"))
    if not job:
        return [], {}
    layout = print_layout_from_request()
    page_size = print_page_size_from_request()
    photo_width_mm = float(print_settings["print_photo_width_cm"]) * 10
    photo_height_mm = float(print_settings["print_photo_height_cm"]) * 10
    project_groups = []
    for saved_group in job["groups"]:
        pages = []
        for saved_item in saved_group["items"]:
            project_code = saved_item["project_code"]
            try:
                project = manager.get_project(project_code)
            except Exception:
                continue
            category = saved_item.get("category") or ""
            photo_by_id = {
                str(photo.get("id") or ""): photo
                for photo in manager.get_photos(project_code)
            }
            photos = []
            for photo_id in saved_item["photo_ids"]:
                photo = photo_by_id.get(photo_id)
                if not photo:
                    continue
                if category and manager._normalize_category(photo.get("category")) != category:
                    continue
                photos.append(photo)
            if not photos:
                continue
            enriched = enrich_print_photos(project, photos, print_settings)
            name = project.get("project_name") or project.get("name") or project_code
            for page in layout_print_pages(
                enriched,
                layout,
                page_size,
                photo_width_mm,
                photo_height_mm,
                print_settings,
                unit_project=project,
            ):
                pages.append({"unit_name": name, "items": page})
        if pages:
            project_groups.append({"level": saved_group["level"], "pages": pages})
    return project_groups, job


def print_leaf_label(project=None):
    """Printed leaf terminology follows the stored node, not a changed specialty."""
    project = project if isinstance(project, dict) else {}
    fields = project.get("source_fields") or {}
    kind = fields.get("节点类型") or project.get("division_type") or (project.get("hierarchy") or {}).get("node_kind")
    if not kind:
        if fields.get("单元工程编码"):
            kind = "unit"
        elif fields.get("检验批编码"):
            kind = "batch"
        elif fields.get("分项工程编码"):
            kind = "item"
    if kind in {"unit", "item", "batch"}:
        return {"unit": "单元", "item": "分项", "batch": "检验批"}[kind]
    industry = current_engineering_project().get("industry")
    return "工程节点" if municipal_rules.is_municipal_name(industry) else "分项" if highway_rules.is_highway_name(industry) else "单元"


def print_leaf_name_label(project=None):
    leaf = print_leaf_label(project)
    return leaf + ("工程名称" if leaf in {"单元", "分项"} else "名称")


app.jinja_env.globals.update(print_leaf_label=print_leaf_label, print_leaf_name_label=print_leaf_name_label)


def _print_photo_source(project, photo):
    """合并照片与工程层级，供打印信息字段稳定读取。"""
    source = {}
    source.update(project.get("source_fields", {}) if isinstance(project, dict) else {})
    source.update(project or {})
    source.update(photo or {})
    source["project_name"] = side_label_unit_name(project) or str(project.get("project_name") or "")
    if not str(source.get("part_name") or "").strip():
        source["part_name"] = str(
            source.get("分部工程名称")
            or source.get("分项工程名称")
            or ""
        ).strip()
    return source


def photo_detail_rows(project, photo, print_settings=None):
    settings = read_engineering_settings()
    fields = settings.get("photo_detail_fields") or DEFAULT_ENGINEERING_SETTINGS["photo_detail_fields"]
    source = _print_photo_source(project, photo)
    rows = []
    for field in fields:
        label = str(field.get("label") or "").strip()
        key = str(field.get("source") or "").strip()
        if key == "project_name" and label in {"单元工程", "单元工程名称"}:
            label = print_leaf_name_label(project)
        if not label:
            continue
        value = str(field.get("value") or "").strip() if key == "custom" else str(source.get(key) or "").strip()
        if key == "photo_date":
            # 时刻只用于排序，打印时只显示日期
            m = re.match(r"^(\d{4}-\d{2}-\d{2})", value)
            value = m.group(1) if m else value
        if not value:
            continue
        rows.append({"label": label, "value": value, "source": key})
    if print_settings is None:
        return rows
    allowed = print_settings.get("print_caption_fields") or []
    if not allowed or print_settings.get("print_caption_position") == "hidden":
        return []
    row_by_source = {row.get("source"): row for row in rows}
    source_labels = {
        "title": "题名",
        "id": "编号",
        "project_name": print_leaf_name_label(project),
        "part_name": "分部工程",
        "photo_date": "拍摄日期",
        "photographer": "摄影人",
        "description": "描述",
    }
    source = _print_photo_source(project, photo)
    filtered = []
    for key in allowed:
        row = row_by_source.get(key)
        if row:
            filtered.append(row)
            continue
        value = str(source.get(key) or "").strip()
        if key == "photo_date":
            # 时刻只用于排序，打印时只显示日期
            m = re.match(r"^(\d{4}-\d{2}-\d{2})", value)
            value = m.group(1) if m else value
        if value:
            filtered.append({"label": source_labels.get(key, key), "value": value, "source": key})
    return filtered


def is_pile_unit(data):
    """水利灌注桩单元沿用连体排序。市政分项即使名称里有灌注桩，也不走这套排序。"""
    data = data if isinstance(data, dict) else {}
    fields = data.get("source_fields") if isinstance(data.get("source_fields"), dict) else {}
    if str(fields.get("节点类型") or data.get("division_type") or "") == "item":
        return False
    if municipal_rules.is_municipal_name(fields.get("工程专业", "")) or highway_rules.is_highway_name(fields.get("工程专业", "")):
        return False
    text = " ".join([
        str(data.get("standard_unit_name") or ""),
        str(data.get("project_name") or ""),
    ])
    return "灌注桩" in text


def photo_pile_number(photo):
    """从照片题名/原始文件名解析桩号，返回排序元组或 None。

    支持：1#桩、2#、桩3、4号桩 -> (N,)；
    Q11-1、右岸Q14-15、2-27#、14-15 -> (N1, N2)。
    """
    candidates = [
        str(photo.get("title") or "").strip(),
        str(photo.get("original_name") or "").strip(),
        Path(str(photo.get("filename") or "")).stem,
    ]
    dash_pattern = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]*\d{1,3})\s*[-—–－]\s*(\d{1,3})(?![\d])")
    simple_patterns = (
        re.compile(r"(\d+)\s*[#＃号]\s*桩"),
        re.compile(r"(\d+)\s*[#＃号]"),
        re.compile(r"桩\s*(\d+)"),
    )
    for text in candidates:
        if not text:
            continue
        m = dash_pattern.search(text)
        if m:
            left = re.search(r"(\d+)\s*$", m.group(1))
            if left:
                return (int(left.group(1)), int(m.group(2)))
        for pattern in simple_patterns:
            m = pattern.search(text)
            if m:
                return (int(m.group(1)),)
    return None


def pile_process_order(data, photo):
    """灌注桩工序排序：钻孔 -> 钢筋笼 -> 混凝土；工序从照片的工序字段或题名识别。"""
    process_name = str(photo.get("process_name") or "").strip()
    processes = data.get("processes") or []
    if isinstance(processes, str):
        processes = [p.strip() for p in processes.split("、") if p.strip()]
    if process_name:
        try:
            return processes.index(process_name)
        except ValueError:
            pass
    text = " ".join([
        process_name,
        str(photo.get("title") or ""),
        str(photo.get("original_name") or ""),
    ])
    for keyword, order in (("钻孔", 0), ("钢筋笼", 1), ("钢筋", 1), ("混凝土", 2), ("浇筑", 2)):
        if keyword in text:
            return order
    return 10 + len(processes)


def pile_group_date(data, group):
    """桩的时间排序键：取该桩最后一道工序（浇筑/混凝土）的拍摄日期。"""
    entries = [
        (pile_process_order(data, p), str(p.get("photo_date") or "").strip())
        for p in group
    ]
    entries = [(order, date) for order, date in entries if date]
    if not entries:
        return ""
    last_order = max(order for order, _ in entries)
    return min(date for order, date in entries if order == last_order)


def pile_photos_key(data, photos, photo):
    """连体排序基础键：桩的施工完成日期（最后工序日期）-> 桩号。"""
    pile = photo_pile_number(photo)
    group = [item for item in photos if photo_pile_number(item) == pile] if pile is not None else []
    group_date = pile_group_date(data, group) if group else ""
    return (
        0 if (pile is not None and group_date) else 1,
        group_date,
        pile if pile is not None else 10 ** 12,
    )


def enrich_print_photos(project, photos, print_settings=None):
    result = []
    processes = project.get("processes") or []
    process_order = {name: index for index, name in enumerate(processes)}
    for photo in photos:
        item = dict(photo)
        if (print_settings or {}).get("print_style") != "album4":
            item["detail_rows"] = photo_detail_rows(project, item, print_settings)
        item["_process_order"] = process_order.get(item.get("process_name"), 9999)
        result.append(item)
    if is_pile_unit(project):
        # 灌注桩：每根桩三个工序连体，桩之间按拍摄时间排序（监理跟随施工同一规则）
        return sorted(result, key=lambda p: pile_photos_key(project, result, p) + (
            pile_process_order(project, p),
            manager._id_number(p.get("id")),
            str(p.get("upload_time") or ""),
        ))
    return sorted(result, key=lambda p: (p.get("_process_order", 9999), p.get("process_name", ""), manager._id_number(p.get("id")), p.get("upload_time", "")))


def split_photos_by_level(project, photos):
    """把照片按两级分类拆分：单元照片（process_name 空）与工序照片（非空）。"""
    unit_photos = []
    process_photos = []
    for photo in photos:
        if str(photo.get("process_name") or "").strip():
            process_photos.append(photo)
        else:
            unit_photos.append(photo)
    return unit_photos, process_photos


PHOTO_5IN_LANDSCAPE = (127.0, 89.0)
PRINT_FIXED_GAP = 2.0
# 侧签版式：A4 竖版上下两张，两张之间只留 2 毫米，不再画整页横线。
# 照片框就是标准 5 寸横版（12.7×8.9cm），和侧签顶底对齐；图片裁满这个框，不再留白。
SIDE_LABEL_MARGIN_MM = 8.0
SIDE_LABEL_SLIP_MM = 40.0
SIDE_LABEL_PAIR_GAP_MM = 1.5
SIDE_LABEL_SEPARATOR_MM = 2.0
SIDE_LABEL_FRAME_ASPECT = PHOTO_5IN_LANDSCAPE[1] / PHOTO_5IN_LANDSCAPE[0]


def side_label_metrics():
    """侧签页的毫米尺寸。预览模板和实际排版共用这一套，避免两边各算各的。"""
    margin = float(SIDE_LABEL_MARGIN_MM)
    pair_gap = float(SIDE_LABEL_PAIR_GAP_MM)
    separator = float(SIDE_LABEL_SEPARATOR_MM)
    slip_w = float(SIDE_LABEL_SLIP_MM)
    inner_w = 210.0 - margin * 2.0
    inner_h = 297.0 - margin * 2.0
    band_h = (inner_h - separator) / 2.0
    nominal_w = float(PHOTO_5IN_LANDSCAPE[0])
    nominal_h = float(PHOTO_5IN_LANDSCAPE[1])
    available_w = inner_w - pair_gap - slip_w
    room_h = max(20.0, band_h - 4.0)
    # 标准 5 寸放得下就用标准尺寸。页边距变大时按比例缩小，宽高比保持 12.7:8.9。
    scale = min(1.0, available_w / nominal_w, room_h / nominal_h)
    photo_w = round(nominal_w * scale, 2)
    row_h = round(nominal_h * scale, 2)
    return {
        "margin_mm": margin,
        "pair_gap_mm": pair_gap,
        "separator_mm": separator,
        "row_gap_mm": separator,
        "photo_w": photo_w,
        "slip_w": round(slip_w, 2),
        "row_h": row_h,
        "band_h": round(band_h, 2),
        "page_w": round(inner_w, 2),
        "page_h": round(inner_h, 2),
    }


def format_side_label_date(value):
    """侧签日期写成 2023.11.3，和纸质侧签一样不补零。"""
    text = str(value or "").strip()
    match = re.match(r"^(\d{4})\s*[-./年]\s*(\d{1,2})\s*[-./月]\s*(\d{1,2})", text)
    if not match:
        return text
    year, month, day = (int(part) for part in match.groups())
    return f"{year}.{month}.{day}"


def side_label_photo_no(photo):
    """照片号印完整照片编号，和「修改照片信息」标题是同一串，每张照片各用自己的编号。"""
    return str((photo or {}).get("id") or "").strip()


def side_label_place(unit_project=None):
    """地点只取工程信息里填写的工程地点，不用归档地区，也不用单元上的其它地点。"""
    del unit_project
    try:
        engineering = current_engineering_project()
    except Exception:
        engineering = {}
    engineering = engineering if isinstance(engineering, dict) else {}
    place = str(engineering.get("location") or "").strip()
    if place:
        return place
    try:
        info = read_project_info()
    except Exception:
        info = {}
    info = info if isinstance(info, dict) else {}
    return str(info.get("location") or "").strip()


def side_label_photo_title(photo):
    """题名就是照片名称：优先题名，没有题名时用原文件名。不使用描述，也不使用单元工程名称。"""
    photo = photo if isinstance(photo, dict) else {}
    title = str(photo.get("title") or "").strip()
    if title:
        return title
    return str(photo.get("original_name") or photo.get("filename") or "").strip()


def side_label_unit_name(unit_project):
    """单元工程名称取项目划分里的单元工程名称，不回落到照片题名。"""
    unit_project = unit_project if isinstance(unit_project, dict) else {}
    if not unit_project:
        return ""
    try:
        hierarchy = manager.project_hierarchy(unit_project)
    except Exception:
        hierarchy = {}
    kind = (hierarchy or {}).get("node_kind") or unit_project.get("division_type")
    field = "batch_name" if kind == "batch" else "item_name" if kind == "item" else "unit_name"
    return str((hierarchy or {}).get(field) or unit_project.get("project_name") or "").strip()


def side_label_for_photo(photo, place="", unit_project=None):
    """纸质侧签六行：题名、照片号、单元工程名称、拍摄时间、摄影者、地点。"""
    photo = photo if isinstance(photo, dict) else {}
    return {
        "title": side_label_photo_title(photo),
        "photo_no": side_label_photo_no(photo),
        "unit_name": side_label_unit_name(unit_project),
        "unit_name_label": print_leaf_name_label(unit_project),
        "shot_at": format_side_label_date(photo.get("photo_date")),
        "photographer": str(photo.get("photographer") or "").strip(),
        "place": str(place or "").strip(),
    }


def _side_label_row_top(metrics, index):
    """两张从页面上方排下来，中间只留 2 毫米，不再用半页空白和整页横线隔开。"""
    row_h = float(metrics["row_h"])
    separator = float(metrics["separator_mm"])
    return round(max(0, int(index)) * (row_h + separator), 2)


def layout_side_label_pages(photos, unit_project=None, print_settings=None):
    """竖版一页两行。每行是 5 寸横版照片加侧签，侧签可在左或右；两行只隔 2 毫米。"""
    metrics = side_label_metrics()
    slip_side = str((print_settings or {}).get("print_slip_side") or "right").strip().lower()
    if slip_side not in {"left", "right"}:
        slip_side = "right"
    place = side_label_place(unit_project)
    photo_w = metrics["photo_w"]
    slip_w = metrics["slip_w"]
    row_h = metrics["row_h"]
    pair_gap = metrics["pair_gap_mm"]
    row_w = round(photo_w + pair_gap + slip_w, 2)
    pages = []
    photos = list(photos or [])
    for page_start in range(0, len(photos), 2):
        page_photos = photos[page_start:page_start + 2]
        current = []
        for index, photo in enumerate(page_photos):
            rotate = int(photo.get("rotation") or 0) % 360
            if str(photo.get("orientation") or "landscape") == "portrait":
                rotate = (rotate + 90) % 360
            item = dict(photo)
            item["_left"] = 0.0
            item["_top"] = _side_label_row_top(metrics, index)
            item["_w"] = row_w
            item["_h"] = row_h
            item["_photo_w"] = photo_w
            item["_caption_w"] = slip_w
            item["_block_h"] = row_h
            item["_caption_h"] = row_h
            item["_caption_position"] = slip_side
            item["_rotate"] = rotate
            item["_side_label"] = side_label_for_photo(photo, place, unit_project)
            current.append(item)
        if current:
            pages.append(current)
    return pages


def layout_album_four_pages(photos, unit_project, settings):
    """保持已选顺序，每个工程节点单独起页。只给打印副本添加排版字段。"""
    unit_project = unit_project or {}
    hierarchy = manager.project_hierarchy(unit_project)
    leaf = side_label_unit_name(unit_project)
    project_name = settings.get("album_project", "")
    section = str(hierarchy.get("unit_project_name") or leaf or unit_project.get("name") or "").strip()
    heading = "  ｜  ".join(filter(None, [project_name, section if section != project_name else ""]))
    items = []
    for photo in photos or []:
        archive = photo.get("archive")
        archive = archive if isinstance(archive, dict) else {}
        gps = archive.get("gps")
        gps = gps if isinstance(gps, dict) else {}
        place = (str(archive.get("location_text") or "").strip()
                 or str(gps.get("manual_place") or "").strip() or settings.get("album_place", ""))
        part = str(photo.get("site_part") or "").strip()
        if not part:
            process = str(photo.get("process_name") or "").strip()
            part = " ".join(filter(None, [leaf, process if process not in leaf else ""]))
        shot = str(photo.get("photo_date") or "").strip()
        match = re.match(r"^(\d{4})\s*[-./年]\s*(\d{1,2})\s*[-./月]\s*(\d{1,2})(?!\d)", shot)
        if match:
            year, month, day = match.groups()
            shot = f"{year}-{month.zfill(2)}-{day.zfill(2)}"
        fields = (side_label_photo_title(photo), side_label_photo_no(photo), part, shot,
                  str(photo.get("photographer") or "").strip(), place)
        # 编辑框中的 90° 表示左转。未手调时，竖片按顺时针横放，原片不变。
        manual = normalize_photo_rotation(photo.get("rotation"))
        angle = (-manual) % 360 if manual else (90 if photo.get("orientation") == "portrait" else 0)
        items.append(dict(photo, _album_heading=heading, _album_fields=fields,
                          _rotate=angle, _auto_rotate=not manual))
    return [items[i:i + 4] for i in range(0, len(items), 4)]


def layout_print_pages(photos, layout="landscape", page_size=4, photo_width_mm=None, photo_height_mm=None, print_settings=None, unit_project=None):
    if (print_settings or {}).get("print_style") == "album4":
        return layout_album_four_pages(photos, unit_project, print_settings)
    if str((print_settings or {}).get("print_style") or "") == "sidelabel":
        return layout_side_label_pages(photos, unit_project, print_settings)
    return layout_fixed_photo_pages(photos, layout, page_size, photo_width_mm, photo_height_mm, print_settings)


def _print_caption_h(photo, single_line=False):
    """照片下方说明文字高度：字号加大、最多两行；4 张/页时压缩排版但仍支持两行。"""
    detail_rows = photo.get("detail_rows") or []
    rows = len(detail_rows)
    if rows <= 0:
        return 0.0
    if single_line:
        # 4 张/页会把字段合成一行。短信息保持紧凑，字段较多时必须预留两行，
        # 否则浏览器虽不溢出，文字会被裁成半行，看起来像“压字”。
        summary_length = sum(
            len(str(row.get("label") or "")) + len(str(row.get("value") or "")) + 2
            for row in detail_rows
        )
        return 11.0 if summary_length > 44 else 6.0
    # 每行最多折成两行，行高压小
    return round(max(6.0, rows * 4.8 + 1.0), 1)


def layout_fixed_photo_pages(photos, layout="landscape", page_size=4, photo_width_mm=None, photo_height_mm=None, print_settings=None):
    """Lay out photos by allocating A4 cells first, then fitting each item inside.

    This removes the old failure mode where a fixed photo size plus a bottom
    caption exceeded the sheet and silently forced the second photo onto a new
    page. For 1/2/4 presets the grid is deterministic; custom counts choose the
    grid that best fits a 4:3 photo. Every block is centered inside its cell.
    """
    settings = print_settings or {}
    try:
        page_size = max(1, min(12, int(page_size or 4)))
    except (TypeError, ValueError):
        page_size = 4
    margin_top = float(settings.get("print_margin_top_mm", 20.0))
    margin_right = float(settings.get("print_margin_right_mm", 20.0))
    margin_bottom = float(settings.get("print_margin_bottom_mm", 20.0))
    margin_left = float(settings.get("print_margin_left_mm", 20.0))
    horizontal_gap = float(settings.get("print_horizontal_gap_mm", PRINT_FIXED_GAP))
    vertical_gap = float(settings.get("print_vertical_gap_mm", PRINT_FIXED_GAP))
    caption_position = str(settings.get("print_caption_position") or "bottom")
    caption_mode = str(settings.get("print_caption_mode") or "inline")
    caption_size = float(settings.get("print_caption_size_mm", 7.5))
    show_page_title = bool(settings.get("print_show_page_title", True))
    single_alignment = str(settings.get("print_single_alignment") or "center")
    auto_fill = bool(settings.get("print_auto_fill", True))

    if layout == "portrait":
        paper_w, paper_h = 210.0, 297.0
    else:
        paper_w, paper_h = 297.0, 210.0
    page_w = max(20.0, paper_w - margin_left - margin_right)
    title_h = 7.0 if show_page_title else 0.0
    page_h = max(20.0, paper_h - margin_top - margin_bottom - title_h)

    if page_size == 1:
        cols, rows = 1, 1
    elif page_size == 2:
        cols, rows = ((1, 2) if layout == "portrait" else (2, 1))
    elif page_size == 4:
        cols, rows = 2, 2
    else:
        best = None
        for candidate_cols in range(1, page_size + 1):
            candidate_rows = (page_size + candidate_cols - 1) // candidate_cols
            cell_w = (page_w - horizontal_gap * (candidate_cols - 1)) / candidate_cols
            cell_h = (page_h - vertical_gap * (candidate_rows - 1)) / candidate_rows
            if cell_w <= 0 or cell_h <= 0:
                continue
            # Score by the largest 4:3 image that can fit in the cell, then area.
            scale = min(cell_w / 4.0, cell_h / 3.0)
            score = (scale, cell_w * cell_h)
            if best is None or score > best[0]:
                best = (score, candidate_cols, candidate_rows)
        _, cols, rows = best or ((0, 0), 1, page_size)

    cell_w = max(10.0, (page_w - horizontal_gap * (cols - 1)) / cols)
    cell_h = max(10.0, (page_h - vertical_gap * (rows - 1)) / rows)
    requested_w = float(photo_width_mm or PHOTO_5IN_LANDSCAPE[0])
    requested_h = float(photo_height_mm or PHOTO_5IN_LANDSCAPE[1])
    single_line = page_size >= 4
    pages = []

    for page_start in range(0, len(photos), page_size):
        current = []
        page_photos = photos[page_start:page_start + page_size]
        for slot, photo in enumerate(page_photos):
            row = slot // cols
            col = slot % cols
            cell_left = col * (cell_w + horizontal_gap)
            cell_top = row * (cell_h + vertical_gap)

            detail_rows = photo.get("detail_rows") or []
            has_inline_caption = bool(detail_rows) and caption_mode != "separate" and caption_position != "hidden"
            caption_extent = max(
                caption_size,
                _print_caption_h(photo, single_line=single_line),
            ) if has_inline_caption else 0.0

            if has_inline_caption and caption_position in {"left", "right"}:
                caption_w = min(max(32.0, caption_extent), max(0.0, cell_w * 0.38))
                caption_h = cell_h
                available_w = max(10.0, cell_w - caption_w)
                available_h = cell_h
            elif has_inline_caption:
                caption_h = min(caption_extent, max(0.0, cell_h * 0.35))
                caption_w = cell_w
                available_w = cell_w
                available_h = max(10.0, cell_h - caption_h)
            else:
                caption_w = 0.0
                caption_h = 0.0
                available_w = cell_w
                available_h = cell_h

            if auto_fill:
                width = available_w
                height = available_h
            else:
                width = min(max(10.0, requested_w), available_w)
                height = min(max(10.0, requested_h), available_h)

            if has_inline_caption and caption_position in {"left", "right"}:
                # Caption follows the actual custom photo height if the user opted
                # out of auto-fill; in auto-fill it naturally equals the cell.
                caption_h = height
                block_w = width + caption_w
                block_h = height
            elif has_inline_caption:
                caption_w = width
                block_w = width
                block_h = height + caption_h
            else:
                block_w = width
                block_h = height

            x = cell_left + max(0.0, (cell_w - block_w) / 2.0)
            y = cell_top + max(0.0, (cell_h - block_h) / 2.0)
            if page_size == 1 and single_alignment == "top" and not auto_fill:
                y = cell_top

            rotate = int(photo.get("rotation") or 0) % 360
            if str(photo.get("orientation") or "landscape") == "portrait":
                rotate = (rotate + 90) % 360

            item = dict(photo)
            item["_left"] = round(x, 1)
            item["_top"] = round(y, 1)
            item["_w"] = round(block_w, 1)
            item["_h"] = round(height, 1)
            item["_photo_w"] = round(width, 1)
            item["_caption_w"] = round(caption_w, 1)
            item["_block_h"] = round(block_h, 1)
            item["_caption_h"] = round(caption_h, 1)
            item["_caption_position"] = caption_position
            item["_rotate"] = rotate
            item["_cell_w"] = round(cell_w, 1)
            item["_cell_h"] = round(cell_h, 1)
            current.append(item)
        if current:
            pages.append(current)
    return pages


def assign_unique_print_page_numbers(project_groups):
    """为一次打印任务的所有单元、工序页生成唯一工程页码。"""
    records = []
    for group_index, group in enumerate(project_groups or []):
        pages = list(group.get("pages") or []) if isinstance(group, dict) else []
        normalized_pages = []
        for raw_page in pages:
            page = dict(raw_page) if isinstance(raw_page, dict) else {"items": raw_page}
            unit_name = str(
                page.get("unit_name")
                or group.get("project_name")
                or group.get("name")
                or group.get("project_code")
                or ""
            )
            page["unit_name"] = unit_name
            normalized_pages.append(page)
            records.append((page, (group_index, unit_name)))
        group["pages"] = normalized_pages
    unit_totals = {}
    for _, unit_key in records:
        unit_totals[unit_key] = unit_totals.get(unit_key, 0) + 1
    unit_seen = {}
    for page_number, (page, unit_key) in enumerate(records, start=1):
        unit_seen[unit_key] = unit_seen.get(unit_key, 0) + 1
        page["print_page_number"] = page_number
        page["print_page_total"] = len(records)
        page["unit_page_number"] = unit_seen[unit_key]
        page["unit_page_total"] = unit_totals[unit_key]
    return project_groups


PHOTO_STATISTICS_COLUMNS = [
    "序号",
    "单元编码",
    "单元名称",
    "影像类别",
    "照片编号",
    "照片名称",
    "原文件名",
    "拍摄时间",
    "摄影者",
    "描述",
    "备注",
]


def export_photo_statistics_xlsx(codes=""):
    """按单元导出照片统计表：每个单元一行序号，列出照片编号、照片名称等信息。"""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    except Exception as exc:
        raise RuntimeError(f"缺少 openpyxl，请先运行：pip install -r requirements.txt（{exc}）")
    selected = {str(code).strip() for code in str(codes or "").split(",") if str(code).strip()}
    projects = manager.list_projects(include_other=False)
    if selected:
        projects = [item for item in projects if str(item.get("project_code") or "") in selected]
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "照片统计表"
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="4472C4")
    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    sheet.append(PHOTO_STATISTICS_COLUMNS)
    for cell in sheet[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border
    row_index = 2
    for project in projects:
        code = project.get("project_code") or ""
        data = manager.get_project(code)
        source_fields = data.get("source_fields") or {}
        display_code = data.get("display_project_code") or source_fields.get("单元工程编码") or code
        unit_name = data.get("project_name") or code
        # 用 get_photos（已按三根一体排序+重编号），保证编号与顺序一致
        photos = list(manager.get_photos(code))
        if not is_pile_unit(data):
            photos.sort(key=lambda p: (
                0 if manager._normalize_category(p.get("category")) == "construction" else 1,
                str(p.get("process_name") or ""),
                manager._id_number(p.get("id")),
            ))
        for index, photo in enumerate(photos, start=1):
            category = manager._normalize_category(photo.get("category"))
            title = str(photo.get("title") or "").strip()
            original_name = str(photo.get("original_name") or photo.get("filename") or "").strip()
            sheet.append([
                index,
                display_code,
                unit_name,
                PHOTO_CATEGORY_LABELS.get(category, category),
                str(photo.get("id") or "").strip(),
                title or original_name,
                original_name,
                str(photo.get("photo_date") or "").strip(),
                str(photo.get("photographer") or "").strip(),
                str(photo.get("description") or "").strip(),
                "",
            ])
            for cell in sheet[row_index]:
                cell.border = border
                cell.alignment = Alignment(vertical="center")
            row_index += 1
    sheet.freeze_panes = "A2"
    for column in sheet.columns:
        header = column[0]
        max_len = max(len(str(cell.value or "")) for cell in column)
        sheet.column_dimensions[header.column_letter].width = min(max(max_len + 2, 8), 40)
    memory = io.BytesIO()
    workbook.save(memory)
    memory.seek(0)
    return memory


def expired_license_response(action):
    status = app_license_status()
    if status.get("upload_locked"):
        return f"当前免费策略已暂停{action}，请联系管理员。", 403
    return None


def batch_print_permission_response():
    """批量打印由后台产品策略控制；会员始终允许，免费版默认禁止。"""
    if is_member_user():
        return None
    free_cfg = cloud_client.product_config(force=True).get("free", {})
    if not bool(free_cfg.get("batch_print_enabled", False)):
        return "免费版不支持批量打印，请进入单元后选择“打印当前”。升级会员可使用批量打印。", 403
    return None


def validate_upload_files(files):
    valid = []
    invalid = []
    for file_storage in files:
        if not file_storage or not file_storage.filename:
            continue
        original_name = file_storage.filename or "image.jpg"
        ext = Path(original_name).suffix.lower()
        if ext in IMAGE_EXTENSIONS:
            valid.append(file_storage)
        else:
            invalid.append(original_name)
    if invalid:
        sample = "、".join(invalid[:5])
        suffix = "等" if len(invalid) > 5 else ""
        raise ValueError(f"只支持 JPG/PNG 图片：{sample}{suffix}")
    if not valid:
        raise ValueError("请选择要上传的 JPG/PNG 图片")
    return valid


def _watermark_meta_for_upload(file_storage):
    """对单张照片做水印 OCR；施工内容固定作为题名，施工区域用于匹配单元。"""
    if not file_storage:
        return None
    try:
        file_storage.stream.seek(0)
        image_bytes = file_storage.stream.read()
        fields = watermark_ocr.recognize_watermark(image_bytes)
        file_storage.stream.seek(0)
    except Exception:
        return None
    meta = {}
    if fields.get("title"):
        meta["title"] = fields["title"]
    if fields.get("photo_date"):
        meta["photo_date"] = fields["photo_date"]
    for key in ("construction_area", "construction_content", "project_name", "watermark_text"):
        if fields.get(key):
            meta[key] = fields[key]
    return meta or None


def _enrich_watermark_metadata(files, shared_title, shared_date, enabled, form_title="", form_date=""):
    """对每张照片做水印 OCR，返回 (per_file_meta, shared_title, shared_date)。

    规则：表单显式填了题名/日期时保留（不被水印覆盖）；否则每张照片用自己水印文字补全，
    第一张识别到的水印回填到共享值做兜底（满足上传的必填日期校验）。
    """
    per_file_meta = {}
    if not enabled:
        return per_file_meta, shared_title, shared_date
    for file_storage in files:
        meta = _watermark_meta_for_upload(file_storage)
        if not meta:
            continue
        if form_title:
            meta.pop("title", None)
        if form_date:
            meta.pop("photo_date", None)
        if not meta:
            continue
        per_file_meta[file_storage.filename] = meta
        if not form_title and meta.get("title"):
            shared_title = meta["title"]
        if not form_date and not shared_date and meta.get("photo_date"):
            shared_date = meta["photo_date"]
    return per_file_meta, shared_title, shared_date


def normalize_match_text(value):
    return mobile_recognition.normalize_match_text(value)


def project_match_candidates(project):
    fields = project.get("source_fields") or {}
    raw_values = [
        project.get("project_code", ""),
        project.get("project_name", ""),
        fields.get("单元工程编码", ""),
        fields.get("单元工程名称", ""),
    ]
    values = []
    seen = set()
    for raw in raw_values:
        text = str(raw or "").strip()
        key = normalize_match_text(text)
        if not text or not key or key in seen:
            continue
        seen.add(key)
        values.append((text, key))
    return values


def match_project_by_filename(filename):
    stem = Path(filename or "").stem
    file_key = normalize_match_text(stem)
    if not file_key:
        return None
    best = None
    best_score = 0
    for project in manager.list_projects():
        code = str(project.get("project_code") or "").strip()
        if not code or not manager._metadata_path(code).exists():
            continue
        for raw, key in project_match_candidates(project):
            if len(key) < 2:
                continue
            score = 0
            if key == file_key:
                score = 100000 + len(key)
            elif key in file_key:
                is_code = raw == code or re.search(r"[A-Za-z0-9]", raw)
                score = (60000 if is_code else 30000) + len(key)
            elif file_key in key and len(file_key) >= 4:
                score = 10000 + len(file_key)
            if score > best_score:
                best_score = score
                best = project
    return best if best_score else None


FREE_PHOTO_LIMIT = 3000  # 断网且没有已缓存的线上额度时兜底；不覆盖已下发的配置
WATERMARK_TEXT = "乐嵘聚合"  # 免费版打印/导出水印文字


def watermark_text_for_user():
    """所有版本正常打印和导出，不叠加产品水印。"""
    return ""


def add_watermark_to_image(file_path, text=WATERMARK_TEXT):
    """在图片上叠加半透明斜向水印，返回带水印的 BytesIO（供免费版导出用）。
    text 为空或图片处理失败时返回原始文件字节。"""
    if not text:
        return None
    try:
        from PIL import Image, ImageDraw, ImageFont

        img = Image.open(file_path)
        if img.mode != "RGBA":
            img = img.convert("RGBA")
        w, h = img.size
        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        font_size = max(24, int(w / 10))
        try:
            font = ImageFont.truetype("msyh.ttc", font_size)
        except Exception:
            try:
                font = ImageFont.truetype("simhei.ttf", font_size)
            except Exception:
                font = ImageFont.load_default()
        # 在透明层上按网格画多个水印文字，再整层旋转合成，形成斜向水印
        step_x = int(w * 0.85)
        step_y = int(font_size * 2.6)
        for y in range(-font_size * 2, h + font_size, step_y):
            for x in range(-w, w + step_x, step_x):
                draw.text((x, y), text, font=font, fill=(255, 0, 0, 90))
        rotated = overlay.rotate(25, expand=False, resample=Image.BICUBIC)
        combined = Image.alpha_composite(img, rotated)
        out = io.BytesIO()
        combined.convert("RGB").save(out, format="JPEG", quality=92)
        out.seek(0)
        return out
    except Exception:
        return None


def is_member_user():
    """会员判定：登录的云账号有有效授权，或本机已有有效授权码，均视为会员。"""
    try:
        mem = cloud_client.membership_status()
        if mem.get("is_member"):
            return True
    except Exception:
        pass
    return bool(app_license_status().get("ok"))


# 云预览自动同步：离线兜底值；在线由服务器产品配置动态下发。
CLOUD_SYNC_THUMB_CAP = 240


def _cloud_thumbnail_bytes(project_code, filename, limits):
    """为电脑端既有照片生成云预览并按时间戳缓存，不上传电脑原图。"""
    original = manager._photos_dir(project_code) / Path(str(filename)).name
    if not original.exists():
        return b""
    side = max(320, int(limits.get("thumb_max_side") or 720))
    quality = max(40, min(92, int(limits.get("thumb_quality") or 76)))
    max_bytes = max(40_000, min(99 * 1024, int(limits.get("max_thumb_bytes") or 99 * 1024)))
    try:
        stat = original.stat()
        cache_key = hashlib.sha256(
            f"{original.resolve()}|{stat.st_mtime_ns}|{stat.st_size}|{side}|{quality}|{max_bytes}".encode("utf-8")
        ).hexdigest()[:24]
        cache_dir = CLOUD_THUMB_CACHE_DIR / manager._safe_code(project_code)
        cache_path = cache_dir / f"{cache_key}.webp"
        if cache_path.exists():
            return cache_path.read_bytes()
        from PIL import Image, ImageOps
        with Image.open(original) as img:
            img = ImageOps.exif_transpose(img)
            img.thumbnail((side, side), Image.LANCZOS)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            raw = b""
            working = img.copy()
            while True:
                for candidate_quality in range(quality, 39, -6):
                    memory = io.BytesIO()
                    working.save(memory, "WEBP", quality=candidate_quality, method=4)
                    raw = memory.getvalue()
                    if len(raw) <= max_bytes:
                        break
                if len(raw) <= max_bytes or max(working.size) <= 480:
                    break
                next_image = working.copy()
                next_image.thumbnail((max(480, int(working.width * 0.82)), max(360, int(working.height * 0.82))), Image.LANCZOS)
                if next_image.size == working.size:
                    break
                working = next_image
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path.write_bytes(raw)
        return raw
    except Exception as exc:
        cloud_client.report_error(
            "cloud_thumbnail",
            exc,
            context={"project_code": project_code, "filename": Path(str(filename)).name},
            severity="warning",
            stack=traceback.format_exc(),
        )
        return b""


def _build_cloud_sync_payload(max_thumbs=None):
    """枚举本机工程项目 + 缩略图，构造云预览同步 payload。"""
    import base64 as _b64

    limits = cloud_client.cloud_preview_limits()
    max_thumbs = min(
        int(max_thumbs or limits.get("max_thumbs_per_project") or CLOUD_SYNC_THUMB_CAP),
        int(limits.get("max_thumbs_per_project") or CLOUD_SYNC_THUMB_CAP),
    )
    max_b64 = int(limits.get("max_thumb_b64") or cloud_client.CLOUD_THUMB_MAX_B64)
    projects_payload = []
    try:
        items = manager.list_projects(include_other=True)
    except Exception:
        return []
    for item in items:
        code = str(item.get("project_code") or "")
        if not code:
            continue
        source = item.get("source_fields") or {}
        unit_name = str(source.get("单位工程名称") or source.get("单位名称") or "")
        part_name = str(source.get("分部工程名称") or source.get("分部名称") or "")
        thumbs = []
        try:
            photos = manager.get_photos(code)
            for photo in photos[:max_thumbs]:
                fname = str(photo.get("filename") or "")
                if not fname:
                    continue
                try:
                    raw = _cloud_thumbnail_bytes(code, fname, limits)
                    b64 = _b64.b64encode(raw).decode("ascii") if raw else ""
                    if not b64 or len(b64) > max_b64:
                        continue
                    thumbs.append({"photo_name": fname, "thumb_b64": b64})
                except Exception:
                    continue
        except Exception as exc:
            cloud_client.report_error(
                "cloud_sync",
                exc,
                context={"stage": "background_sync"},
                severity="error",
                stack=traceback.format_exc(),
            )
        projects_payload.append({
            "project_code": code,
            "project_name": str(item.get("project_name") or ""),
            "unit_name": unit_name,
            "part_name": part_name,
            "thumb_count": len(thumbs),
            "thumbs": thumbs,
        })
    return projects_payload


def sync_cloud_preview_async():
    """后台线程：把本机项目缩略图+编号同步到服务器云预览（账号隔离）。

    未登录云账号时，若配置了 ALBUM_CLOUD_AUTO_USER/ALBUM_CLOUD_AUTO_PASS，
    自动登录后同步（供服务器电脑无人工登录时自动上传云预览）。
    """
    def worker():
        try:
            payload = _build_cloud_sync_payload()
            if not payload:
                return
            # 未登录时尝试用环境变量账号自动登录
            if not cloud_client.membership_status().get("logged_in"):
                auto_user = os.environ.get("ALBUM_CLOUD_AUTO_USER", "").strip()
                auto_pass = os.environ.get("ALBUM_CLOUD_AUTO_PASS", "")
                if auto_user and auto_pass:
                    cloud_client.login(auto_user, auto_pass)
            # 单项目循环同步，避免大请求被服务器拒绝
            for proj in payload:
                result = cloud_client.sync_projects([proj])
                if not result.get("ok"):
                    cloud_client.report_error(
                        "cloud_sync_response",
                        result.get("error") or "云预览同步失败",
                        context={"project_code": proj.get("project_code", "")},
                        severity="warning",
                    )
        except Exception as exc:
            cloud_client.report_error(
                "cloud_sync",
                exc,
                context={"stage": "background_sync"},
                severity="error",
                stack=traceback.format_exc(),
            )
    threading.Thread(target=worker, daemon=True).start()


def free_photo_over_limit(incoming_count):
    """免费版：全部照片合计 >= FREE_PHOTO_LIMIT 时拦截上传。返回剩余额度或 None。"""
    photo_count = app_license_status().get("photo_count", 0)
    limit = int(cloud_client.product_config().get("free", {}).get("photo_limit") or FREE_PHOTO_LIMIT)
    remaining = max(0, limit - photo_count)
    if incoming_count > remaining:
        return remaining
    return None


def trial_upload_limit_response(incoming_count):
    # 会员：不限量
    if is_member_user():
        return None
    # 免费版：先查 300 张上限
    limit = int(cloud_client.product_config().get("free", {}).get("photo_limit") or FREE_PHOTO_LIMIT)
    remaining = free_photo_over_limit(incoming_count)
    if remaining is not None:
        return jsonify({
            "ok": False,
            "error": f"免费版照片总上限 {limit} 张，已达上限，无法再上传。升级会员可无限使用。",
            "license_required": True,
            "photo_limit_reached": True,
            "free_photo_limit": limit,
            "remaining": remaining,
        }), 403
    # 免费版默认永久免费；是否启用上传到期锁仅由服务器产品策略控制。
    status = app_license_status()
    if status.get("upload_locked"):
        return jsonify({
            "ok": False,
            "error": "试用期已到期，无法上传照片。升级会员可继续使用。",
            "license_required": True,
            "expired": True,
        }), 403
    return None


def read_other_images(project_id=None):
    """读取当前工程的其它影像目录树，不再让多个工程共用一棵树。"""
    engineering_data = read_engineering_projects()
    target_id = project_id or engineering_data.get("active_id")
    project = next(
        (item for item in engineering_data.get("projects", []) if item.get("id") == target_id),
        None,
    )
    stored = project.get("other_images") if isinstance(project, dict) else None
    if isinstance(stored, dict):
        nodes = stored.get("nodes", [])
        return {"nodes": json.loads(json.dumps(nodes, ensure_ascii=False)) if isinstance(nodes, list) else []}
    # 老版还没迁移时，保持当前工程可见；一旦新建第二个工程，会先固化到旧工程。
    return _legacy_other_images_data()


def write_other_images(data):
    nodes = (data or {}).get("nodes", [])
    if not isinstance(nodes, list):
        raise ValueError("其它影像目录格式不正确")
    engineering_data = read_engineering_projects()
    project = current_engineering_project(engineering_data)
    project["other_images"] = {"nodes": json.loads(json.dumps(nodes, ensure_ascii=False))}
    write_engineering_projects(engineering_data)


def natural_sort_key(text):
    """自然排序键：数字段按数值优先、文字段随后，段类型一致避免 int/str 混比崩溃。"""
    key = []
    for part in re.split(r"(\d+)", str(text or "")):
        if part.isdigit():
            key.append((0, int(part)))
        elif part:
            key.append((1, part.lower()))
    return key


def _extract_date_from_text(text):
    """从文件名提取日期，支持多种格式，返回 (ISO日期, 去掉日期后的文本)。
    - 2025年9月30日 / 2025-09-30 / 2025.9.30 / 2025/09/30
    - 20250930（8位连续）
    - IMG_20250930_143000（手机拍摄）
    - 9月30日（省略年份，取当前年）
    """
    year = datetime.now().year
    m = re.search(r"(20\d{2})\s*[年.\-/]\s*(\d{1,2})\s*[月.\-/]\s*(\d{1,2})\s*日?", text)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}", text.replace(m.group(0), "", 1)
    m = re.search(r"(20\d{2})(\d{2})(\d{2})", text)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}", text.replace(m.group(0), "", 1)
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
    if m:
        return f"{year}-{int(m.group(1)):02d}-{int(m.group(2)):02d}", text.replace(m.group(0), "", 1)
    return "", text


def parse_photo_name_parts(filename):
    """从照片文件名解析“简要描述”和“拍摄时间”。
    例如：001号2025年9月30日排水沟20原貌.jpg -> title=排水沟20原貌, photo_date=2025-09-30
    支持：2025-09-30排水沟.jpg、20250930钻孔.jpg、IMG_20250930_143000.jpg、9月30日钻孔.jpg
    """
    stem = Path(filename or "").stem
    text = str(stem).strip()
    photo_date, text = _extract_date_from_text(text)
    # 去掉 IMG_ / VID_ / DSC_ 等相机前缀；IMG_20250930_143000 里的时间戳也去掉
    text = re.sub(r"^(?:IMG|VID|DSC|PANO)_?", "", text, flags=re.I)
    text = re.sub(r"^[\s_\-]?\d{6}\s*$", "", text)  # 残留的 HHMMSS 时间戳
    text = re.sub(r"^\s*\d+[号#\s]*", "", text)
    text = re.sub(r"^[\s_\-—–·.]+|[\s_\-—–·.]+$", "", text)
    # 无说明文字时返回空（而不是回退整个文件名），日期仍可用
    return text, photo_date


def folder_core_name(name):
    """把文件夹/单元名称归一化成可比较的核心词：
    去掉空白、括号内容、桩号（如 0+000~0+500、K0+000—K0+255）。"""
    text = str(name or "").strip()
    text = re.sub(r"[★☆\s]+", "", text)
    text = re.sub(r"（[^）]*）|\([^)]*\)", "", text)
    text = re.sub(r"[Kk]?\d+\+\d+[—\-~～]?[Kk]?\d*\+\d*", "", text)
    text = re.sub(r"[Kk]?\d+\+\d+", "", text)
    return text


def match_folder_to_project(folder_name):
    """按文件夹名称自动匹配当前工程的单元工程。
    返回 (匹配到的项目, 候选名称列表)。"""
    folder = str(folder_name or "").strip()
    folder_key = folder_core_name(folder)
    if not folder or not folder_key:
        return None, []
    best = None
    best_score = 0
    candidates = []
    project_scores = {}
    for project in manager.list_projects():
        code = str(project.get("project_code") or "").strip()
        display_code = str(project.get("display_project_code") or "").strip()
        name = str(project.get("project_name") or "").strip()
        unit_name = str((project.get("source_fields") or {}).get("单元工程名称") or name or "").strip()
        for raw, base_score in ((code, 700), (display_code, 650), (unit_name, 500), (name, 450)):
            if not raw:
                continue
            key = folder_core_name(raw)
            if not key:
                continue
            score = 0
            if key == folder_key:
                score = 100000 + base_score + len(key)
            elif key and folder_key and (key in folder or folder_key in key):
                score = base_score + min(len(key), len(folder_key)) * 10
            if score > 0:
                candidates.append((raw, score))
            project_scores[code] = max(project_scores.get(code, 0), score)
            if score > best_score:
                best_score = score
                best = project
    candidates.sort(key=lambda item: item[1], reverse=True)
    if best_score and sum(value == best_score for value in project_scores.values()) > 1:
        best = None  # Repeated local codes/names require an explicit destination.
    return best, [item[0] for item in candidates[:5]]


def _match_signal_score(signal, candidate, source_kind, field_kind):
    """单条信号与项目字段的匹配分。层级字段只辅助，单元编码/名称才可高置信自动建议。"""
    return mobile_recognition.match_signal_score(signal, candidate, source_kind, field_kind)


def match_photo_to_projects(filename="", relative_path="", ocr_fields=None, limit=5):
    """多重规则匹配：施工区域 > 文件夹 > 文件名 > OCR工程名 > 施工内容关键词。"""
    shared = mobile_recognition.match_photo(
        filename=filename,
        relative_path=relative_path,
        ocr_fields=ocr_fields or {},
        candidates=manager.list_projects(),
        limit=limit,
    )
    alternatives = [
        {
            "project_code": item.get("project_code", ""),
            "display_project_code": item.get("display_project_code", ""),
            "project_name": item.get("project_name", ""),
            "unit_name": item.get("unit_name", ""),
            "part_name": item.get("part_name", ""),
            "score": item.get("score", 0),
            "reasons": item.get("reasons", []),
        }
        for item in shared.get("alternatives", [])
    ]
    return {
        "project_code": shared.get("project_code", ""),
        "project_name": shared.get("project_name", ""),
        "confidence": shared.get("confidence", "low"),
        "confidence_label": shared.get("confidence_label", "低"),
        "ambiguous": bool(shared.get("ambiguous")),
        "score": int(shared.get("score") or 0),
        "reasons": shared.get("reasons", []) or ["未找到可匹配的项目划分"],
        "alternatives": alternatives,
    }


def clean_folder_title(name):
    return re.sub(r"^\s*\d+[.、\-_]?\s*", "", str(name or "")).strip() or str(name or "").strip()


def other_folder_code(prefix, index):
    return f"{prefix}-{index:03d}" if prefix else f"QTYX-{index:03d}"


def build_other_nodes_from_folder(root: Path, parent_code=""):
    nodes = []
    if not root.exists() or not root.is_dir():
        return nodes
    children = sorted(
        [item for item in root.iterdir() if item.is_dir()],
        key=lambda item: natural_sort_key(item.name),
    )
    for index, child in enumerate(children, start=1):
        code = other_folder_code(parent_code, index)
        node = {
            "code": code,
            "name": clean_folder_title(child.name),
            "folder_name": child.name,
            "folder_path": str(child),
            "children": build_other_nodes_from_folder(child, code),
        }
        nodes.append(node)
    return nodes


def ensure_other_image_projects(nodes, path_parts=None, order_start=0):
    path_parts = path_parts or []
    order = order_start
    for node in nodes:
        order += 1
        code = str(node.get("code") or "").strip()
        name = str(node.get("name") or code).strip()
        folder_name = str(node.get("folder_name") or name).strip()
        current_path = path_parts + [folder_name]
        # 已存在的其它影像节点跳过，避免每次刷新都重写 metadata 并清空缓存
        metadata_path = manager._metadata_path(code)
        if metadata_path.exists():
            existing = manager.get_project(code)
            if (existing.get("source_fields") or {}).get(OTHER_IMAGE_MARKER):
                order = ensure_other_image_projects(node.get("children", []) or [], current_path, order)
                continue
        manager.create_project(
            code,
            name,
            source_fields={
                OTHER_IMAGE_MARKER: True,
                "工程其它影像": "是",
                "自定义编号": code,
                "文件夹名称": folder_name,
                "文件夹路径": str(node.get("folder_path") or ""),
                "层级路径": " / ".join(current_path),
            },
            project_order=order,
        )
        order = ensure_other_image_projects(node.get("children", []) or [], current_path, order)
    return order


def seed_other_images_from_folder(force=False):
    data = read_other_images()
    if data.get("nodes") and not force:
        ensure_other_image_projects(data.get("nodes") or [])
        return data
    # 新建工程明确带有空的其它影像树时，不能悄悄从另一工程的模板目录灌入。
    # 用户可在本工程内按需新建目录；老工程首次升级仍可按原逻辑读取模板。
    active = current_engineering_project()
    if isinstance(active.get("other_images"), dict) and not force:
        return data
    nodes = build_other_nodes_from_folder(OTHER_IMAGES_TEMPLATE_DIR)
    if not nodes:
        return data
    data = {"nodes": nodes, "source_folder": str(OTHER_IMAGES_TEMPLATE_DIR)}
    write_other_images(data)
    ensure_other_image_projects(nodes)
    return data


PROJECT_INFO_FIELDS = [
    "project_name",
    "project_code",
    "owner",
    "contractor",
    "supervisor",
    "location",
    "start_date",
    "description",
]


def safe_engineering_project_id(value):
    text = str(value or "").strip()
    if not text:
        return DEFAULT_ENGINEERING_PROJECT_ID
    text = re.sub(r"[^A-Za-z0-9_\-.]+", "-", text)
    text = text.strip("-._")
    return text[:80] or DEFAULT_ENGINEERING_PROJECT_ID


def default_engineering_project():
    info = read_project_info()
    name = info.get("project_name") or "默认工程"
    code = info.get("project_code") or DEFAULT_ENGINEERING_PROJECT_ID
    return {
        "id": DEFAULT_ENGINEERING_PROJECT_ID,
        "project_name": name,
        "project_code": code,
        "owner": info.get("owner", ""),
        "contractor": info.get("contractor", ""),
        "supervisor": info.get("supervisor", ""),
        "location": info.get("location", ""),
        "start_date": info.get("start_date", ""),
        "description": info.get("description", ""),
        "industry": info.get("industry", "水利工程") or "水利工程",
        "project_type": info.get("project_type", "水利工程（沿用项目划分）")
        or "水利工程（沿用项目划分）",
        "region": info.get("region", ""),
        "template_version": info.get("template_version", "V1.0") or "V1.0",
        "rule_version": "",
        "industry_code": "",
        "project_type_code": "",
        "cloud_owner_id": "",
        "cloud_owner_username": "",
        "cloud_owner_claimed_at": "",
        "cloud_project_ref": "",
        "delete_password_hash": "",
        "created_at": "",
        "updated_at": "",
    }


_ENGINEERING_READ_CACHE = {"sig": None, "data": None}


def _copy_engineering_data(data):
    return json.loads(json.dumps(data, ensure_ascii=False))


def read_engineering_projects():
    default_project = default_engineering_project()
    try:
        stat = ENGINEERING_PROJECTS_PATH.stat()
        signature = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        signature = None
    if (
        signature is not None
        and _ENGINEERING_READ_CACHE["sig"] == signature
        and isinstance(_ENGINEERING_READ_CACHE["data"], dict)
    ):
        return _copy_engineering_data(_ENGINEERING_READ_CACHE["data"])
    if signature is None:
        return {"active_id": default_project["id"], "projects": [default_project]}
    try:
        data = json.loads(ENGINEERING_PROJECTS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"active_id": default_project["id"], "projects": [default_project]}
    projects = []
    migrated = False
    seen = set()
    for item in data.get("projects", []) if isinstance(data, dict) else []:
        if not isinstance(item, dict):
            continue
        project = dict(default_project)
        project.update({key: str(item.get(key) or "").strip() for key in project.keys()})
        # 新版把“编号/打印/字段”和“其它影像目录”放在工程元数据里。
        # 这两个字段不是字符串，必须显式保留，不能被上面的旧字段兼容逻辑抹掉。
        if isinstance(item.get("engineering_settings"), dict):
            project["engineering_settings"] = json.loads(
                json.dumps(item["engineering_settings"], ensure_ascii=False)
            )
        if isinstance(item.get("other_images"), dict):
            project["other_images"] = json.loads(
                json.dumps(item["other_images"], ensure_ascii=False)
            )
        if item.get("settings_updated_at"):
            project["settings_updated_at"] = str(item.get("settings_updated_at") or "").strip()
        stored_hash = str(item.get("delete_password_hash") or "").strip()
        legacy_password = str(item.get("delete_password") or "").strip()
        if not stored_hash and legacy_password and not is_legacy_blocked_delete_password(legacy_password):
            stored_hash = generate_password_hash(legacy_password)
            migrated = True
        if legacy_password:
            migrated = True
        project["delete_password_hash"] = stored_hash
        project["id"] = safe_engineering_project_id(item.get("id") or item.get("project_code") or item.get("project_name"))
        if not project["id"] or project["id"] in seen:
            continue
        if not project.get("project_name"):
            project["project_name"] = project["id"]
        seen.add(project["id"])
        projects.append(project)
    if not projects:
        projects = [default_project]
    active_id = safe_engineering_project_id(data.get("active_id") if isinstance(data, dict) else "")
    if active_id not in {item["id"] for item in projects}:
        active_id = projects[0]["id"]
    normalized = {"active_id": active_id, "projects": projects}
    if migrated:
        try:
            ENGINEERING_PROJECTS_PATH.write_text(
                json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            stat = ENGINEERING_PROJECTS_PATH.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            signature = None
    if signature is not None:
        _ENGINEERING_READ_CACHE["sig"] = signature
        _ENGINEERING_READ_CACHE["data"] = normalized
        return _copy_engineering_data(normalized)
    return normalized


def write_engineering_projects(data):
    _ENGINEERING_READ_CACHE["sig"] = None
    _ENGINEERING_READ_CACHE["data"] = None
    for project in data.get("projects", []) if isinstance(data, dict) else []:
        if isinstance(project, dict):
            project.pop("delete_password", None)
    ENGINEERING_PROJECTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    ENGINEERING_PROJECTS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    active_project = current_engineering_project(data)
    write_project_info(active_project)
    return data


def backup_engineering_metadata(reason):
    """在会改变工程边界前做可恢复快照，不碰任何照片目录。"""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_dir = DATA_DIR / "backups" / "engineering-metadata" / f"{stamp}-{reason}"
    backup_dir.mkdir(parents=True, exist_ok=False)
    for source in (
        ENGINEERING_PROJECTS_PATH,
        PROJECT_INFO_PATH,
        ENGINEERING_SETTINGS_PATH,
        NUMBERING_RULES_PATH,
        OTHER_IMAGES_PATH,
    ):
        if source.exists():
            shutil.copy2(source, backup_dir / source.name)
    return backup_dir


def _legacy_other_images_data():
    if not OTHER_IMAGES_PATH.exists():
        return {"nodes": []}
    try:
        data = json.loads(read_text_with_fallback(OTHER_IMAGES_PATH))
    except (OSError, json.JSONDecodeError, ValueError):
        backup = OTHER_IMAGES_PATH.with_name(
            f"{OTHER_IMAGES_PATH.stem}.broken_{datetime.now().strftime('%Y%m%d_%H%M%S')}{OTHER_IMAGES_PATH.suffix}"
        )
        try:
            shutil.copy2(OTHER_IMAGES_PATH, backup)
        except OSError:
            pass
        return {"nodes": []}
    nodes = data.get("nodes", []) if isinstance(data, dict) else []
    return {"nodes": nodes if isinstance(nodes, list) else []}


def bind_legacy_project_state_before_split(data):
    """新建第二个工程前，把老的共享状态固化到旧工程，随后彻底分开。"""
    current = current_engineering_project(data)
    changed = False
    if not isinstance(current.get("engineering_settings"), dict):
        current["engineering_settings"] = _read_legacy_engineering_settings()
        current["settings_updated_at"] = now_text()
        changed = True
    if not isinstance(current.get("other_images"), dict):
        current["other_images"] = _legacy_other_images_data()
        changed = True
    return changed


def current_engineering_project(data=None):
    data = data or read_engineering_projects()
    active_id = data.get("active_id") or DEFAULT_ENGINEERING_PROJECT_ID
    for project in data.get("projects", []):
        if project.get("id") == active_id:
            return project
    return (data.get("projects") or [default_engineering_project()])[0]


_project_cloud_ownership_lock = threading.Lock()


def engineering_project_cloud_ref(project):
    """返回服务器 canonical 工程标识；旧本地工程可由 owner + local id 无损推导。"""
    project = project if isinstance(project, dict) else {}
    stored = str(
        project.get("cloud_project_ref")
        or project.get("project_ref")
        or ""
    ).strip()
    if stored:
        return stored
    owner_id = str(project.get("cloud_owner_id") or "").strip()
    local_project_id = str(project.get("id") or DEFAULT_ENGINEERING_PROJECT_ID).strip()
    return f"{owner_id}:{local_project_id}" if owner_id and local_project_id else ""


def current_project_cloud_ownership():
    """返回当前本地工程与已登录云账号的不可变归属关系。"""
    project = current_engineering_project()
    account_id = str(cloud_client.desktop_sync_account_id() or "").strip()
    account_username = str(cloud_client.desktop_sync_account_username() or "").strip()
    owner_id = str(project.get("cloud_owner_id") or "").strip()
    owner_username = str(project.get("cloud_owner_username") or "").strip()
    if not account_id:
        state = "logged_out"
    elif not owner_id:
        state = "unclaimed"
    elif owner_id == account_id:
        state = "matched"
    else:
        state = "mismatch"
    return {
        "project_id": str(project.get("id") or DEFAULT_ENGINEERING_PROJECT_ID),
        "project_name": str(project.get("project_name") or "默认工程"),
        "account_id": account_id,
        "account_username": account_username,
        "owner_id": owner_id,
        "owner_username": owner_username,
        "claimed_at": str(project.get("cloud_owner_claimed_at") or ""),
        "project_ref": engineering_project_cloud_ref(project),
        "local_project_id": str(project.get("id") or DEFAULT_ENGINEERING_PROJECT_ID),
        "state": state,
        "can_claim": state == "unclaimed",
        "sync_allowed": state == "matched",
    }


def claim_current_project_cloud_ownership():
    """把当前本地工程一次性归属到当前云账号；不提供静默转移。"""
    with _project_cloud_ownership_lock:
        account_id = str(cloud_client.desktop_sync_account_id() or "").strip()
        account_username = str(cloud_client.desktop_sync_account_username() or "").strip()
        if not account_id:
            raise ValueError("请先重新登录云账号，再绑定当前本地工程")
        data = read_engineering_projects()
        project = current_engineering_project(data)
        owner_id = str(project.get("cloud_owner_id") or "").strip()
        if owner_id and owner_id != account_id:
            owner_name = str(project.get("cloud_owner_username") or "另一账号").strip()
            raise ValueError(f"当前本地工程已属于账号 {owner_name}，为防串号不能直接改绑")
        if owner_id == account_id:
            return current_project_cloud_ownership()

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup_dir = DATA_DIR / "backups" / "cloud-account-bindings" / stamp
        backup_dir.mkdir(parents=True, exist_ok=False)
        if ENGINEERING_PROJECTS_PATH.exists():
            shutil.copy2(ENGINEERING_PROJECTS_PATH, backup_dir / ENGINEERING_PROJECTS_PATH.name)
        if PROJECT_INFO_PATH.exists():
            shutil.copy2(PROJECT_INFO_PATH, backup_dir / PROJECT_INFO_PATH.name)

        project["cloud_owner_id"] = account_id
        project["cloud_owner_username"] = account_username
        project["cloud_owner_claimed_at"] = now_text()
        project["cloud_project_ref"] = f"{account_id}:{project.get('id') or DEFAULT_ENGINEERING_PROJECT_ID}"
        write_engineering_projects(data)
        result = current_project_cloud_ownership()
        result["backup_dir"] = str(backup_dir)
        return result


def active_engineering_project_id():
    return current_engineering_project().get("id") or DEFAULT_ENGINEERING_PROJECT_ID


def project_matches_engineering(data, project_id=None):
    project_id = project_id or active_engineering_project_id()
    source_fields = data.get("source_fields", {}) if isinstance(data, dict) else {}
    stored = str(source_fields.get("工程项目ID") or data.get("engineering_project_id") or "").strip()
    stored = str(source_fields.get("工程项目ID") or stored).strip()
    return stored == project_id or (project_id == DEFAULT_ENGINEERING_PROJECT_ID and not stored)


def ensure_engineering_delete_password(value):
    expected_hash = str(current_engineering_project().get("delete_password_hash") or "")
    if not expected_hash:
        raise ValueError("当前工程尚未设置删除密码，请先在工程设置中设置")
    if not check_password_hash(expected_hash, str(value or "")):
        raise ValueError("当前工程删除密码错误")


def delete_password_fingerprint(password):
    return hashlib.sha256(str(password or "").encode("utf-8")).hexdigest()


def is_legacy_blocked_delete_password(password):
    """黑名单只比对 sha256 指纹，调用方不需要、也不应保存明文。"""
    candidate = str(password or "")
    if not candidate:
        return False
    digest = delete_password_fingerprint(candidate)
    expected = str(LEGACY_DELETE_SAFETY_PASSWORD_SHA256 or "").strip().lower()
    if len(digest) != len(expected) or not expected:
        return False
    return hmac.compare_digest(digest, expected)


def validate_engineering_delete_password(value):
    password = str(value or "").strip()
    if len(password) < 6 or len(password) > 32:
        raise ValueError("工程删除密码需为 6~32 位")
    if is_legacy_blocked_delete_password(password) or len(set(password)) < 3:
        raise ValueError("工程删除密码过于简单，请换一个不易猜到的密码")
    return password


def default_project_info():
    return {field: "" for field in PROJECT_INFO_FIELDS}


def read_project_info():
    if not PROJECT_INFO_PATH.exists():
        return default_project_info()
    try:
        data = json.loads(PROJECT_INFO_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default_project_info()
    info = default_project_info()
    if isinstance(data, dict):
        for field in PROJECT_INFO_FIELDS:
            info[field] = str(data.get(field) or "").strip()
    return info


def write_project_info(payload):
    info = default_project_info()
    for field in PROJECT_INFO_FIELDS:
        info[field] = str(payload.get(field) or "").strip()
    PROJECT_INFO_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROJECT_INFO_PATH.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    return info


def walk_other_nodes(nodes):
    for node in nodes:
        yield node
        yield from walk_other_nodes(node.get("children", []) or [])


def find_other_node(nodes, code):
    code = str(code or "").strip()
    for node in walk_other_nodes(nodes):
        if str(node.get("code") or "").strip() == code:
            return node
    return None


def remove_other_node(nodes, code):
    code = str(code or "").strip()
    for index, node in enumerate(list(nodes)):
        if str(node.get("code") or "").strip() == code:
            removed = nodes.pop(index)
            return removed
        removed = remove_other_node(node.get("children", []) or [], code)
        if removed:
            return removed
    return None


def other_node_codes(node):
    codes = []
    code = str((node or {}).get("code") or "").strip()
    if code:
        codes.append(code)
    for child in (node or {}).get("children", []) or []:
        codes.extend(other_node_codes(child))
    return codes


def delete_other_image_node(code):
    data = read_other_images()
    nodes = data.setdefault("nodes", [])
    removed = remove_other_node(nodes, code)
    if not removed:
        raise ValueError("其它影像目录不存在")

    removed_codes = other_node_codes(removed)
    for project_code in removed_codes:
        project_dir = manager._project_dir(project_code).resolve()
        root = manager.root.resolve()
        if root in project_dir.parents and project_dir.exists():
            shutil.rmtree(project_dir)

    write_other_images(data)
    manager.invalidate_projects_cache()
    return {"removed": removed, "removed_codes": removed_codes}


def enrich_other_nodes(nodes, project_map):
    enriched = []
    for node in nodes:
        code = str(node.get("code") or "").strip()
        children = enrich_other_nodes(node.get("children", []) or [], project_map)
        project = project_map.get(code, {})
        own_count = int(project.get("photo_count") or 0)
        child_count = sum(int(child.get("photo_count_total") or 0) for child in children)
        enriched.append({
            "code": code,
            "name": str(node.get("name") or code or "未命名").strip(),
            "children": children,
            "photo_count": own_count,
            "photo_count_total": own_count + child_count,
            "latest_upload": project.get("latest_upload", ""),
        })
    return enriched


def other_images_tree():
    data = seed_other_images_from_folder()
    projects = manager.list_projects(include_other=True)
    project_map = {
        project["project_code"]: project
        for project in projects
        if project.get("is_other_image")
    }
    nodes = enrich_other_nodes(data.get("nodes", []), project_map)
    return {
        "nodes": nodes,
        "photo_count": sum(int(node.get("photo_count_total") or 0) for node in nodes),
    }


def create_other_image_node(payload, internal_source_fields=None):
    raw_code = str(payload.get("code") or "").strip()
    if not raw_code:
        raise ValueError("请输入其它影像编号")
    code = manager._safe_code(raw_code)
    name = str(payload.get("name") or code).strip()
    parent_code = str(payload.get("parent_code") or "").strip()
    if not name:
        raise ValueError("请输入其它影像名称")

    data = read_other_images()
    nodes = data.setdefault("nodes", [])
    if find_other_node(nodes, code):
        raise ValueError("其它影像编号已存在")

    metadata_path = manager._metadata_path(code)
    if metadata_path.exists():
        existing = manager.get_project(code)
        if not (existing.get("source_fields") or {}).get(OTHER_IMAGE_MARKER):
            raise ValueError("该编号已被项目划分使用，请换一个编号")

    target_list = nodes
    if parent_code:
        parent = find_other_node(nodes, parent_code)
        if not parent:
            raise ValueError("上级其它影像不存在")
        target_list = parent.setdefault("children", [])

    project = manager.create_project(
        code,
        name,
        source_fields={
            OTHER_IMAGE_MARKER: True,
            "工程其它影像": "是",
            "上级编号": parent_code,
            "自定义编号": code,
            **dict(internal_source_fields or {}),
        },
    )
    # 与其它工程同名时，PhotoManager 会生成独立内部编号；目录树必须记录
    # 这个实际编号，才能永远打开本工程的照片，而不是同名工程的数据。
    node = {
        "code": str(project.get("project_code") or code),
        "display_code": code,
        "name": name,
        "children": [],
    }
    target_list.append(node)
    write_other_images(data)
    return node


_unclassified_lock = threading.RLock()


def ensure_unclassified_project(identity):
    """Create/reuse one durable staging album for exactly this cloud owner and engineering project."""
    with _unclassified_lock:
        current = mobile_sync._engineering_project_identity(current_engineering_project())
        if not current.get("owner_account_id") or current != identity:
            raise ValueError("账号或工程已切换，无法创建待分类目录")
        if current_project_cloud_ownership().get("state") != "matched":
            raise ValueError("请登录工程所属云账号")
        code = "MOBILE-WAIT-" + hashlib.sha256(current["project_ref"].encode("utf-8")).hexdigest()[:16]
        markers = {"_mobile_unclassified": True, "_mobile_unclassified_owner": current["owner_account_id"], "_mobile_unclassified_project_ref": current["project_ref"]}
        if manager._metadata_path(code).exists():
            data = manager.get_project(code)
            fields = data.get("source_fields") or {}
            if not fields.get(OTHER_IMAGE_MARKER) or any(fields.get(key) != value for key, value in markers.items()):
                raise ValueError("待分类目录编号已被占用，未改动现有资料")
            # Recover a tree-write interruption without recreating the original album.
            tree = read_other_images()
            if not find_other_node(tree.get("nodes", []), code):
                tree.setdefault("nodes", []).append({"code": code, "name": "待分类影像", "children": []})
                write_other_images(tree)
            return code
        node = create_other_image_node({"code": code, "name": "待分类影像"}, internal_source_fields=markers)
        return str(node["code"])


def unclassified_albums():
    ownership = current_project_cloud_ownership()
    if ownership.get("state") != "matched":
        raise ValueError("请登录当前工程所属账号后查看待分类影像")
    result = []
    for summary in manager.list_projects(include_other=True):
        data = manager.get_project(summary["project_code"])
        fields = data.get("source_fields") or {}
        if fields.get("_mobile_unclassified") and fields.get("_mobile_unclassified_owner") == ownership["owner_id"] and fields.get("_mobile_unclassified_project_ref") == ownership["project_ref"]:
            result.append(data)
    return result


@app.route("/unclassified")
def unclassified_page():
    if not current_user():
        return redirect("/")
    return render_template("unclassified.html")


@app.route("/api/unclassified")
def api_unclassified():
    _user, error = login_required_json()
    if error:
        return error
    try:
        albums = unclassified_albums()
        photos = [manager._photo_item(album, photo) for album in albums for photo in album.get("photos", [])]
        units = []
        for summary in manager.list_projects():
            data = manager.get_project(summary["project_code"])
            if (data.get("source_fields") or {}).get(OTHER_IMAGE_MARKER):
                continue
            hierarchy = manager.project_hierarchy(data)
            units.append({"code": data["project_code"], "name": data.get("project_name", ""), "path": " / ".join(str(hierarchy.get(key) or "") for key in ("unit_project_name", "part_name", "unit_name") if hierarchy.get(key)), "processes": data.get("processes") or []})
        current = current_engineering_project()
        return jsonify({"ok": True, "project_id": current.get("id") or DEFAULT_ENGINEERING_PROJECT_ID, "project_name": current.get("project_name", ""), "photos": photos, "count": len(photos), "units": units})
    except ValueError as exc:
        return json_error(str(exc), 403)


@app.route("/api/unclassified/classify", methods=["POST"])
def api_classify_unclassified():
    _user, error = login_required_json()
    if error:
        return error
    payload = request.get_json(silent=True) or {}
    try:
        with _unclassified_lock:
            _desktop_team_project_context()
            if str(payload.get("project_id") or "") != str(active_engineering_project_id()):
                raise ValueError("当前工程已切换，请刷新后重新选择")
            target = str(payload.get("target_project_code") or "").strip()
            if not target or manager._safe_code(target) != target or not manager._metadata_path(target).is_file():
                raise ValueError("目标单元不存在")
            target_data = manager.get_project(target)
            if (target_data.get("source_fields") or {}).get(OTHER_IMAGE_MARKER):
                raise ValueError("请选择工程划分中的单元")
            process = str(payload.get("target_process_name") or "").strip()
            if process and process not in (target_data.get("processes") or []):
                raise ValueError("目标工序不存在")
            photo_uuids = payload.get("photo_uuids")
            if not isinstance(photo_uuids, list) or not 1 <= len(photo_uuids) <= 100 or any(not mobile_sync._canonical_uuid(value) for value in photo_uuids):
                raise ValueError("请选择 1 至 100 张待分类照片")
            requested = list(dict.fromkeys(str(value) for value in photo_uuids))
            moved = []
            for permanent in requested:
                found = None
                for album in unclassified_albums():
                    for photo in album.get("photos", []):
                        if str(photo.get("photo_uuid")) == permanent:
                            found = (album["project_code"], photo["id"])
                            break
                    if found:
                        break
                if not found:
                    # Retrying a partially completed batch is safe: UUIDs already in
                    # the chosen unit are reported without moving or copying again.
                    existing = next((photo for photo in manager.get_project(target).get("photos", []) if str(photo.get("photo_uuid")) == permanent), None)
                    if existing:
                        moved.append(manager._photo_item(manager.get_project(target), existing))
                        continue
                    raise ValueError("所选照片已变化，请刷新列表后重试")
                moved.append(manager.move_photo(found[0], found[1], target, target_process_name=process))
            return jsonify({"ok": True, "photos": moved, "count": len(moved), "cloud_sync_pending": True})
    except (ValueError, FileNotFoundError) as exc:
        return json_error(str(exc), 400)
    except Exception as exc:
        return json_error(str(exc), 500)


@app.route("/")
def index():
    return render_template("index.html", default_project_table=str(DEFAULT_PROJECT_TABLE))


@app.route("/favicon.ico")
def favicon():
    return "", 204


@app.route("/poster")
def poster_page():
    return render_template("poster.html")


@app.route("/license")
def license_page():
    return render_template("license.html", license_status=app_license_status())


@app.route("/api/license/status")
def api_license_status():
    return jsonify({"ok": True, "license": app_license_status()})


@app.route("/api/license/activate", methods=["POST"])
def api_license_activate():
    payload = request.get_json(silent=True) or request.form
    code = str(payload.get("license_code", "")).strip()
    try:
        licensing.write_installed_license(code)
        return jsonify({"ok": True, "license": app_license_status()})
    except Exception as exc:
        return json_error(str(exc), 403)


@app.route("/api/cloud/status")
def api_cloud_status():
    payload = cloud_client.status()
    payload["project_ownership"] = current_project_cloud_ownership()
    return jsonify(payload)


@app.route("/api/cloud/project-ownership", methods=["GET", "POST"])
def api_cloud_project_ownership():
    _user, error = login_required_json()
    if error:
        return error
    if request.method == "GET":
        return jsonify({"ok": True, "project_ownership": current_project_cloud_ownership()})
    try:
        ownership = claim_current_project_cloud_ownership()
        return jsonify({"ok": True, "project_ownership": ownership})
    except ValueError as exc:
        return json_error(str(exc), 409)


def _desktop_team_project_context():
    """Owner-only context for managing members on the archive computer.

    Staff entry must not call this. A LAN browser login is not the album_server
    cloud session, and a mismatch here blocks approved people before their
    name and phone are checked.
    """
    ownership = current_project_cloud_ownership()
    if ownership.get("state") != "matched":
        if ownership.get("state") == "logged_out":
            raise ValueError("请先登录工程所属云账号")
        if ownership.get("state") == "unclaimed":
            raise ValueError("请先把当前工程绑定到云账号")
        raise ValueError("只有工程所属账号可以在归档电脑管理项目成员")
    machine_id = str(licensing.machine_id() or "").strip()
    if not machine_id:
        raise ValueError("当前电脑缺少稳定机器编号")
    return str(ownership.get("local_project_id") or DEFAULT_ENGINEERING_PROJECT_ID), machine_id


_STAFF_ENTRY_NAME_MISMATCH = "姓名或手机号与已审批的项目人员不一致"
_STAFF_ENTRY_BINDING_PROBLEM = "当前工程还没有绑定到这台电脑，或这台电脑的绑定有问题，暂时无法核验项目人员"
_STAFF_ENTRY_BINDING_CODES = {
    "project_not_found",
    "project_not_bound",
    "project_machine_unbound",
    "project_binding_mismatch",
    "wrong_desktop_machine",
    "desktop_machine_not_bound",
    "desktop_machine_required",
    "desktop_token_machine_mismatch",
}


def _desktop_staff_entry_context():
    """Local project id, archive machine, and bound project_ref for staff entry."""
    project = current_engineering_project()
    project_id = str(project.get("id") or DEFAULT_ENGINEERING_PROJECT_ID).strip() or DEFAULT_ENGINEERING_PROJECT_ID
    owner_id = str(project.get("cloud_owner_id") or "").strip()
    project_ref = engineering_project_cloud_ref(project)
    if not owner_id or not project_ref:
        raise ValueError("当前工程还没有绑定云账号，项目人员暂时无法从这里进入")
    if not owner_id.isdigit() or not project_ref.startswith(owner_id + ":"):
        raise ValueError(_STAFF_ENTRY_BINDING_PROBLEM)
    if project_ref.split(":", 1)[1] != project_id:
        raise ValueError(_STAFF_ENTRY_BINDING_PROBLEM)
    machine_id = str(licensing.machine_id() or "").strip()
    if not machine_id:
        raise ValueError("这台电脑缺少稳定机器编号，暂时无法核验项目人员")
    return project_id, machine_id, project_ref


def _rewrite_staff_entry_failure(result):
    """Keep staff-entry failures distinct from the member-management sentence."""
    payload = dict(result or {})
    code = str(payload.get("code") or "")
    if payload.get("logged_in") is False or code in {
        "account_identity_pending",
        "desktop_sync_token_required",
    }:
        payload["error"] = "这台归档电脑还没有可用的云账号连接，暂时无法核验项目人员"
        payload.setdefault("code", "archive_cloud_unavailable")
        return payload
    if code == "project_staff_not_approved":
        payload["error"] = _STAFF_ENTRY_NAME_MISMATCH
        return payload
    if code in _STAFF_ENTRY_BINDING_CODES or "管理项目成员" in str(payload.get("error") or ""):
        payload["error"] = _STAFF_ENTRY_BINDING_PROBLEM
        payload.setdefault("code", code or "project_binding_problem")
        return payload
    return payload


def _cloud_proxy_response(result):
    payload = dict(result or {})
    status = int(payload.get("http_status") or (200 if payload.get("ok") else 400))
    return jsonify(payload), max(200, min(599, status))


@app.route("/api/cloud/project-staff-entry", methods=["POST"])
def api_cloud_project_staff_entry():
    """Let an approved mini-program member enter the project on this server.

    A LAN browser only sends the person's name and phone. This process adds
    the project stored on this computer and this computer's machine id; it
    does not ask whether the browser's computer is the archive computer.
    Member management still requires the owning account on the archive
    computer. The cloud still refuses another account that only repeats a
    known machine id.
    """
    payload = request.get_json(silent=True) or {}
    display_name = str(payload.get("display_name") or "").strip()
    phone = str(payload.get("phone") or "").strip()
    if not display_name or len(display_name) > 60:
        return json_error("请输入审批时填写的真实姓名", 400)
    if not re.fullmatch(r"1[3-9][0-9]{9}", phone):
        return json_error("请输入审批时填写的11位手机号", 400)
    try:
        project_id, machine_id, project_ref = _desktop_staff_entry_context()
    except ValueError as exc:
        return json_error(str(exc), 409)
    result = cloud_client.desktop_verify_project_member(
        project_id,
        display_name,
        phone,
        machine_id,
        project_ref=project_ref,
    )
    if not result.get("ok"):
        return _cloud_proxy_response(_rewrite_staff_entry_failure(result))
    member = dict(result.get("member") or {})
    project = dict(result.get("project") or {})
    session.clear()
    session["username"] = str(member.get("display_name") or display_name)
    access_role = str(member.get("role") or "viewer").strip().lower()
    session["role"] = "project_admin" if access_role in {"owner", "admin"} else "project_staff"
    session["project_staff_project_ref"] = str(
        project.get("project_ref") or project.get("project_id") or ""
    )
    session.permanent = False
    return jsonify(
        {
            "ok": True,
            "user": current_user(),
            "project": project,
            "member": member,
        }
    )


@app.route("/api/cloud/project-members", methods=["GET"])
def api_cloud_project_members():
    _user, error = login_required_json()
    if error:
        return error
    try:
        project_id, machine_id = _desktop_team_project_context()
    except ValueError as exc:
        return json_error(str(exc), 409)
    return _cloud_proxy_response(
        cloud_client.desktop_project_members(project_id, machine_id)
    )


@app.route("/api/cloud/project-members/<member_account_id>", methods=["PATCH", "DELETE"])
def api_cloud_project_member(member_account_id):
    _user, error = login_required_json()
    if error:
        return error
    try:
        project_id, machine_id = _desktop_team_project_context()
    except ValueError as exc:
        return json_error(str(exc), 409)
    if request.method == "DELETE":
        result = cloud_client.desktop_remove_project_member(
            member_account_id, project_id, machine_id
        )
    else:
        payload = request.get_json(silent=True) or {}
        role = str(payload.get("role") or "").strip()
        if role not in {"admin", "capturer", "viewer"}:
            return json_error("成员角色无效", 400)
        result = cloud_client.desktop_update_project_member(
            member_account_id, project_id, role, machine_id
        )
    return _cloud_proxy_response(result)


@app.route("/api/cloud/project-invites", methods=["GET", "POST"])
def api_cloud_project_invites():
    _user, error = login_required_json()
    if error:
        return error
    try:
        project_id, machine_id = _desktop_team_project_context()
    except ValueError as exc:
        return json_error(str(exc), 409)
    if request.method == "GET":
        result = cloud_client.desktop_project_invites(project_id, machine_id)
    else:
        payload = request.get_json(silent=True) or {}
        role = str(payload.get("role") or "capturer").strip()
        if role not in {"admin", "capturer", "viewer"}:
            return json_error("邀请角色无效", 400)
        result = cloud_client.desktop_create_project_invite(
            project_id, role, machine_id
        )
    return _cloud_proxy_response(result)


@app.route("/api/cloud/project-invites/<invite_id>", methods=["DELETE"])
def api_cloud_project_invite(invite_id):
    _user, error = login_required_json()
    if error:
        return error
    try:
        project_id, machine_id = _desktop_team_project_context()
    except ValueError as exc:
        return json_error(str(exc), 409)
    return _cloud_proxy_response(
        cloud_client.desktop_revoke_project_invite(invite_id, project_id, machine_id)
    )


@app.route("/api/cloud/wechat-binding", methods=["GET", "DELETE"])
def api_cloud_wechat_binding():
    _user, error = login_required_json()
    if error:
        return error
    machine_id = licensing.machine_id()
    if request.method == "GET":
        result = cloud_client.desktop_wechat_binding(machine_id)
    else:
        payload = request.get_json(silent=True) or {}
        result = cloud_client.desktop_unbind_wechat(
            str(payload.get("password") or ""), machine_id
        )
    status = int(result.get("http_status") or (200 if result.get("ok") else 400))
    return jsonify(result), max(200, min(599, status))


@app.route("/api/cloud/product-config")
def api_cloud_product_config():
    return jsonify({"ok": True, "product": cloud_client.product_config(force=True)})


@app.route("/api/client-error", methods=["POST"])
def api_client_error():
    payload = request.get_json(silent=True) or {}
    message = str(payload.get("message") or "浏览器发生未知错误")
    cloud_client.report_error(
        str(payload.get("source") or "desktop_browser"),
        message,
        context={
            "page": str(payload.get("page") or request.path)[:300],
            "line": payload.get("line"),
            "column": payload.get("column"),
            "user_agent": request.headers.get("User-Agent", "")[:300],
            "extra": payload.get("context") if isinstance(payload.get("context"), dict) else {},
        },
        severity=str(payload.get("severity") or "error"),
        stack=str(payload.get("stack") or ""),
    )
    return jsonify({"ok": True, "message": "错误已反馈到后台"})


@app.route("/api/cloud/login", methods=["POST"])
def api_cloud_login():
    payload = request.get_json(silent=True) or {}
    result = desktop_mobile_sync_service().account_transition(
        lambda: cloud_client.login(
            str(payload.get("username") or "").strip(),
            str(payload.get("password") or ""),
        )
    )
    if not result.get("ok"):
        return jsonify({"ok": False, "error": result.get("error", "登录失败")}), 400
    session.pop("role", None)
    session.pop("project_staff_project_ref", None)
    session["username"] = str(result.get("account") or payload.get("username") or "").strip()
    session.permanent = bool(payload.get("remember", True))
    result["user"] = {"username": session["username"]}
    result["project_ownership"] = current_project_cloud_ownership()
    return jsonify(result)


@app.route("/api/cloud/send-code", methods=["POST"])
def api_cloud_send_code():
    payload = request.get_json(silent=True) or {}
    result = cloud_client.send_code(str(payload.get("account") or "").strip())
    if not result.get("ok"):
        return jsonify({"ok": False, "error": result.get("error", "发送失败")}), 400
    return jsonify(result)


@app.route("/api/cloud/register", methods=["POST"])
def api_cloud_register():
    payload = request.get_json(silent=True) or {}
    try:
        delete_password = validate_engineering_delete_password(payload.get("delete_password"))
    except ValueError as exc:
        return json_error(str(exc), 400)
    if delete_password != str(payload.get("delete_password_confirm") or ""):
        return json_error("两次输入的工程删除密码不一致", 400)
    result = cloud_client.register(
        str(payload.get("username") or "").strip(),
        str(payload.get("password") or ""),
        str(payload.get("code") or "").strip(),
        str(payload.get("invite_code") or "").strip(),
        str(payload.get("email") or "").strip(),
    )
    if not result.get("ok"):
        return jsonify({"ok": False, "error": result.get("error", "注册失败")}), 400
    registration = dict(result)
    login_result = desktop_mobile_sync_service().account_transition(
        lambda: cloud_client.login(
            str(payload.get("username") or "").strip(),
            str(payload.get("password") or ""),
        )
    )
    if not login_result.get("ok"):
        return jsonify({"ok": False, "error": "注册已完成，但自动登录失败，请返回登录页重新登录"}), 400
    result = {**registration, **login_result}
    session.pop("role", None)
    session.pop("project_staff_project_ref", None)
    session["username"] = str(login_result.get("account") or payload.get("username") or "").strip()
    session.permanent = bool(payload.get("remember", True))
    result["user"] = {"username": session["username"]}
    data = read_engineering_projects()
    active = current_engineering_project(data)
    active["delete_password_hash"] = generate_password_hash(delete_password)
    active.pop("delete_password", None)
    write_engineering_projects(data)
    result["delete_password_notice"] = "工程删除密码已设置，请妥善保存；平台不会显示或找回明文。"
    return jsonify(result)


@app.route("/api/cloud/forgot-password", methods=["POST"])
def api_cloud_forgot_password():
    payload = request.get_json(silent=True) or {}
    result = cloud_client.forgot_password(str(payload.get("account") or "").strip())
    if not result.get("ok"):
        return jsonify({"ok": False, "error": result.get("error", "发送失败")}), 400
    return jsonify(result)


@app.route("/api/cloud/reset-password", methods=["POST"])
def api_cloud_reset_password():
    payload = request.get_json(silent=True) or {}
    result = cloud_client.reset_password(
        str(payload.get("account") or "").strip(),
        str(payload.get("code") or "").strip(),
        str(payload.get("new_password") or ""),
    )
    if not result.get("ok"):
        return jsonify({"ok": False, "error": result.get("error", "重置失败")}), 400
    return jsonify(result)


@app.route("/api/cloud/invite-status")
def api_cloud_invite_status():
    if not cloud_client.membership_status().get("logged_in"):
        return jsonify({"ok": True, "logged_in": False, "registered_count": 0, "qualified_count": 0, "pending_count": 0})
    return jsonify(cloud_client.invite_status())


class DesktopUpdateError(RuntimeError):
    """可安全展示给用户的更新错误；消息中不得包含本机路径或下载地址。"""


UPDATE_ACTIVE_STATES = {"checking", "downloading", "verifying", "installing"}
UPDATE_PUBLIC_FIELDS = {
    "state",
    "job_id",
    "mandatory",
    "current_version",
    "latest_version",
    "downloaded_bytes",
    "total_bytes",
    "percent",
    "message",
    "error",
    "retryable",
    "updated_at",
}

# 安装助手接管后，正常情况会在数秒内关闭本服务；超过此时间仍没有新状态，
# 说明助手没有真正接管，必须恢复为可重试状态，不能无限显示“安装中”。
UPDATE_INSTALL_STALE_MS = 2 * 60 * 1000


UPDATE_HELPER_SCRIPT = r'''param(
    [Parameter(Mandatory = $true)][string]$InstallerPath,
    [Parameter(Mandatory = $true)][string]$InstallDir,
    [Parameter(Mandatory = $true)][string]$StatusPath,
    [Parameter(Mandatory = $true)][string]$JobId,
    [Parameter(Mandatory = $true)][string]$CurrentVersion,
    [Parameter(Mandatory = $true)][string]$LatestVersion,
    [Parameter(Mandatory = $true)][long]$PackageSize,
    [Parameter(Mandatory = $true)][int]$ServerPid
)
$ErrorActionPreference = 'Stop'
$allowedNames = @('album_server.exe', '工程影像管理平台.exe')
$installFull = [System.IO.Path]::GetFullPath($InstallDir).TrimEnd([char[]]'\/')
$installerFull = [System.IO.Path]::GetFullPath($InstallerPath)

function Write-UpdateStatus([string]$StateName, [string]$Message, [string]$PublicError, [bool]$Retryable) {
    try {
        $payload = @{
            state = $StateName
            job_id = $JobId
            mandatory = $true
            current_version = $CurrentVersion
            latest_version = $LatestVersion
            downloaded_bytes = $PackageSize
            total_bytes = $PackageSize
            percent = 100
            message = $Message
            error = $PublicError
            retryable = $Retryable
            updated_at = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
        } | ConvertTo-Json -Compress
        $statusDirectory = [System.IO.Path]::GetDirectoryName($StatusPath)
        [System.IO.Directory]::CreateDirectory($statusDirectory) | Out-Null
        # 页面会高频读取状态文件；直接重试写入，避免临时文件替换碰撞后悄悄
        # 丢失“已失败”状态，导致页面永远停在安装中。
        for ($attempt = 0; $attempt -lt 6; $attempt++) {
            try {
                [System.IO.File]::WriteAllText($StatusPath, $payload, (New-Object System.Text.UTF8Encoding($false)))
                return
            } catch {
                Start-Sleep -Milliseconds 120
            }
        }
    } catch { }
}

function Get-InstalledAppProcesses {
    $matches = @()
    foreach ($process in (Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)) {
        try {
            $executable = [string]$process.ExecutablePath
            if (-not $executable) { continue }
            $name = [System.IO.Path]::GetFileName($executable)
            if ($allowedNames -notcontains $name) { continue }
            $directory = [System.IO.Path]::GetDirectoryName([System.IO.Path]::GetFullPath($executable)).TrimEnd([char[]]'\/')
            if ([string]::Equals($directory, $installFull, [System.StringComparison]::OrdinalIgnoreCase)) {
                $matches += $process
            }
        } catch { }
    }
    return $matches
}

try {
    if (-not [System.IO.File]::Exists($installerFull) -or
        -not [string]::Equals([System.IO.Path]::GetExtension($installerFull), '.exe', [System.StringComparison]::OrdinalIgnoreCase)) {
        throw '安装包不存在或格式不正确'
    }
    Write-UpdateStatus 'installing' '正在关闭旧版本并安装…' '' $false
    $currentServer = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $ServerPid) -ErrorAction SilentlyContinue
    if (-not $currentServer -or @($currentServer | Where-Object {
        $candidate = $_
        @(Get-InstalledAppProcesses | Where-Object { $_.ProcessId -eq $candidate.ProcessId }).Count -eq 1
    }).Count -ne 1) {
        throw '无法确认当前服务进程，安装已停止'
    }

    Start-Sleep -Milliseconds 800
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        $running = @(Get-InstalledAppProcesses)
        if ($running.Count -eq 0) { break }
        foreach ($process in $running) {
            Stop-Process -Id ([int]$process.ProcessId) -Force -ErrorAction SilentlyContinue
        }
        Start-Sleep -Milliseconds 250
    }
    if (@(Get-InstalledAppProcesses).Count -ne 0) {
        throw '旧版本仍在运行，请关闭软件后重新下载'
    }

    & $installerFull '/VERYSILENT' '/SUPPRESSMSGBOXES' '/NORESTART' ("/DIR=" + $installFull)
    $installerExit = [int]$LASTEXITCODE
    if ($installerExit -ne 0) {
        throw ("安装程序未能完成（退出码 " + $installerExit + "）")
    }
    Write-UpdateStatus 'installed' '更新完成，正在打开新版本…' '' $false
    $launcher = Join-Path $installFull '工程影像管理平台.exe'
    if ([System.IO.File]::Exists($launcher)) {
        Start-Process -FilePath $launcher -WorkingDirectory $installFull -WindowStyle Hidden
    }
    exit 0
} catch {
    $publicMessage = [string]$_.Exception.Message
    if (-not $publicMessage -or $publicMessage.Contains($installFull) -or $publicMessage.Contains($installerFull)) {
        $publicMessage = '安装未能完成，请重新下载后再试'
    }
    Write-UpdateStatus 'failed' '更新失败' $publicMessage $true
    try {
        $launcher = Join-Path $installFull '工程影像管理平台.exe'
        # 如果旧程序仍活着，不能再启动一个托盘实例；只有已经关闭后才负责恢复。
        if (@(Get-InstalledAppProcesses).Count -eq 0 -and [System.IO.File]::Exists($launcher)) {
            Start-Process -FilePath $launcher -WorkingDirectory $installFull -WindowStyle Hidden
        }
    } catch { }
    exit 1
}
'''


class DesktopUpdateManager:
    """单进程更新协调器：后台下载、校验，再交给脱离服务进程的 helper 安装。"""

    def __init__(self, status_path=None):
        default_status_path = (
            Path(tempfile.gettempdir()).resolve()
            / "工程影像管理平台更新"
            / "status.json"
        )
        self.status_path = Path(status_path or default_status_path)
        self.lock = threading.Lock()
        self.worker = None
        self._last_persist = 0.0
        self._status = self._default_status()
        self._refresh_from_disk()

    @staticmethod
    def _default_status():
        return {
            "state": "idle",
            "job_id": "",
            "mandatory": False,
            "current_version": str(cloud_client.APP_VERSION),
            "latest_version": "",
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "percent": 0,
            "message": "",
            "error": "",
            "retryable": False,
            "updated_at": 0,
        }

    def _read_status_file(self):
        try:
            payload = json.loads(self.status_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return None
            return {key: payload.get(key) for key in UPDATE_PUBLIC_FIELDS if key in payload}
        except (OSError, ValueError, TypeError):
            return None

    def _refresh_from_disk(self):
        stored = self._read_status_file()
        if not stored:
            return
        stored_job = str(stored.get("job_id") or "")
        current_job = str(self._status.get("job_id") or "")
        stored_time = int(stored.get("updated_at") or 0)
        current_time = int(self._status.get("updated_at") or 0)
        stored_current_version = str(stored.get("current_version") or "")
        running_version = str(cloud_client.APP_VERSION)
        if stored_current_version and stored_current_version != running_version:
            completed_upgrade = str(stored.get("latest_version") or "") == running_version
            self._status = self._default_status()
            if completed_upgrade:
                self._status.update({
                    "state": "installed",
                    "current_version": running_version,
                    "latest_version": running_version,
                    "downloaded_bytes": int(stored.get("total_bytes") or 0),
                    "total_bytes": int(stored.get("total_bytes") or 0),
                    "percent": 100,
                    "message": "更新完成，正在打开新版本…",
                    "updated_at": int(time.time() * 1000),
                })
            self._persist_locked(force=True)
            return
        if (not current_job or stored_job == current_job) and stored_time >= current_time:
            self._status.update(stored)
        worker_alive = bool(self.worker and self.worker.is_alive())
        age_ms = int(time.time() * 1000) - int(self._status.get("updated_at") or 0)
        interrupted_download = self._status.get("state") in {"checking", "downloading", "verifying"}
        expired_install = self._status.get("state") == "installing" and age_ms > UPDATE_INSTALL_STALE_MS
        if not worker_alive and (interrupted_download or expired_install):
            self._status.update({
                "state": "failed",
                "message": "上次更新已中断",
                "error": "上次更新未能完成，请重新下载",
                "retryable": True,
                "updated_at": int(time.time() * 1000),
            })
            self._persist_locked(force=True)

    def _persist_locked(self, force=False):
        now = time.monotonic()
        if not force and now - self._last_persist < 0.75:
            return
        self._last_persist = now
        try:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = self.status_path.with_name(self.status_path.name + ".tmp")
            temp_path.write_text(
                json.dumps(self._status, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            temp_path.replace(self.status_path)
        except OSError:
            pass

    def _set(self, job_id, *, force_persist=False, **changes):
        with self.lock:
            if job_id and self._status.get("job_id") != job_id:
                return False
            self._status.update(changes)
            total = max(0, int(self._status.get("total_bytes") or 0))
            done = max(0, int(self._status.get("downloaded_bytes") or 0))
            self._status["percent"] = min(100, int(done * 100 / total)) if total else 0
            self._status["updated_at"] = int(time.time() * 1000)
            self._persist_locked(force=force_persist)
            return True

    def public_status(self):
        with self.lock:
            self._refresh_from_disk()
            payload = {key: self._status.get(key) for key in UPDATE_PUBLIC_FIELDS}
        payload["ok"] = True
        payload["supported"] = bool(getattr(sys, "frozen", False))
        return payload

    def start(self):
        with self.lock:
            self._refresh_from_disk()
            if self._status.get("state") in UPDATE_ACTIVE_STATES:
                payload = {key: self._status.get(key) for key in UPDATE_PUBLIC_FIELDS}
                payload.update({"ok": True, "supported": True, "started": False})
                return payload
            job_id = uuid.uuid4().hex
            self._status = {
                **self._default_status(),
                "state": "checking",
                "job_id": job_id,
                "mandatory": True,
                "message": "正在读取更新信息…",
                "updated_at": int(time.time() * 1000),
            }
            self._persist_locked(force=True)
            worker = threading.Thread(
                target=self._run,
                args=(job_id,),
                name="desktop-update-worker",
                daemon=True,
            )
            self.worker = worker
            worker.start()
            payload = {key: self._status.get(key) for key in UPDATE_PUBLIC_FIELDS}
        payload.update({"ok": True, "supported": True, "started": True})
        return payload

    @staticmethod
    def _validate_manifest(result):
        if not isinstance(result, dict) or not result.get("ok"):
            raise DesktopUpdateError("无法连接更新服务器，请检查网络后重新下载")
        if not result.get("has_update"):
            raise DesktopUpdateError("当前已是最新版本")
        latest_version = str(result.get("latest_version") or "").strip()
        if not re.fullmatch(r"A\d{8}-\d+\.\d+", latest_version):
            raise DesktopUpdateError("更新信息中的版本号无效，请联系管理员")
        sha256 = str(result.get("sha256") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise DesktopUpdateError("更新信息缺少有效的完整性校验值，请联系管理员")
        try:
            size = int(result.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if size <= 0 or size > 2 * 1024 * 1024 * 1024:
            raise DesktopUpdateError("更新信息缺少有效的安装包大小，请联系管理员")
        url = str(result.get("download_url") or "").strip()
        parts = urllib.parse.urlsplit(url)
        if (
            parts.scheme.lower() != "https"
            or not parts.hostname
            or parts.username
            or parts.password
            or any(ord(char) < 32 for char in url)
        ):
            raise DesktopUpdateError("更新下载地址无效，请联系管理员")
        return {
            "version": latest_version,
            "sha256": sha256,
            "size": size,
            "url": url,
        }

    @staticmethod
    def _hash_file(path):
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest().lower()

    def _download_package(self, job_id, manifest):
        update_dir = Path(tempfile.gettempdir()).resolve() / "工程影像管理平台更新"
        update_dir.mkdir(parents=True, exist_ok=True)
        target = update_dir / f"album-update-{manifest['sha256'][:16]}.exe"
        partial = target.with_suffix(".exe.part")
        expected_size = manifest["size"]
        expected_sha256 = manifest["sha256"]

        if target.exists():
            if target.stat().st_size == expected_size and self._hash_file(target) == expected_sha256:
                self._set(
                    job_id,
                    downloaded_bytes=expected_size,
                    total_bytes=expected_size,
                    message="安装包已下载，正在校验…",
                    force_persist=True,
                )
                return target
            target.unlink(missing_ok=True)

        existing = partial.stat().st_size if partial.exists() else 0
        if existing > expected_size:
            partial.unlink(missing_ok=True)
            existing = 0
        digest = hashlib.sha256()
        if existing:
            with open(partial, "rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            if existing == expected_size:
                if digest.hexdigest().lower() == expected_sha256:
                    partial.replace(target)
                    self._set(
                        job_id,
                        state="verifying",
                        downloaded_bytes=expected_size,
                        total_bytes=expected_size,
                        message="下载完成，正在校验安装包…",
                        force_persist=True,
                    )
                    return target
                partial.unlink(missing_ok=True)
                existing = 0
                digest = hashlib.sha256()

        headers = {"User-Agent": "album-updater/2.0", "Accept-Encoding": "identity"}
        if existing:
            headers["Range"] = f"bytes={existing}-"
        request_obj = urllib.request.Request(manifest["url"], headers=headers, method="GET")
        try:
            with tls_compat.secure_urlopen(request_obj, timeout=60) as response:
                final_url = str(getattr(response, "geturl", lambda: manifest["url"])() or manifest["url"])
                final_parts = urllib.parse.urlsplit(final_url)
                if final_parts.scheme.lower() != "https" or not final_parts.hostname or final_parts.username or final_parts.password:
                    raise DesktopUpdateError("更新服务器返回了不安全的下载地址，请联系管理员")
                status_code = int(getattr(response, "status", 200) or 200)
                if existing and status_code == 206:
                    content_range = str(response.headers.get("Content-Range") or "")
                    match = re.match(r"bytes\s+(\d+)-", content_range, re.IGNORECASE)
                    if not match or int(match.group(1)) != existing:
                        raise DesktopUpdateError("更新服务器未正确返回续传内容，请重新下载")
                    mode = "ab"
                    done = existing
                else:
                    mode = "wb"
                    done = 0
                    digest = hashlib.sha256()
                self._set(
                    job_id,
                    state="downloading",
                    downloaded_bytes=done,
                    total_bytes=expected_size,
                    message="正在下载安装包…",
                    force_persist=True,
                )
                with open(partial, mode) as output:
                    while True:
                        chunk = response.read(128 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
                        digest.update(chunk)
                        done += len(chunk)
                        if done > expected_size:
                            raise DesktopUpdateError("安装包大小与发布信息不一致，请重新下载")
                        self._set(
                            job_id,
                            downloaded_bytes=done,
                            total_bytes=expected_size,
                            message="正在下载安装包…",
                        )
                    output.flush()
                    os.fsync(output.fileno())
        except DesktopUpdateError:
            partial.unlink(missing_ok=True)
            raise
        except OSError as exc:
            message = "系统临时目录不可写，请检查磁盘空间和权限后重试"
            if not isinstance(exc, PermissionError):
                message = "下载安装包失败，请检查网络和磁盘空间后重新下载"
            raise DesktopUpdateError(message) from None
        except Exception:
            raise DesktopUpdateError("下载安装包失败，请检查网络后重新下载") from None

        size = partial.stat().st_size if partial.exists() else 0
        self._set(
            job_id,
            state="verifying",
            downloaded_bytes=size,
            total_bytes=expected_size,
            message="下载完成，正在校验安装包…",
            force_persist=True,
        )
        if size != expected_size:
            partial.unlink(missing_ok=True)
            raise DesktopUpdateError("安装包大小校验失败，请重新下载")
        if digest.hexdigest().lower() != expected_sha256:
            partial.unlink(missing_ok=True)
            raise DesktopUpdateError("安装包完整性校验失败，请重新下载")
        partial.replace(target)
        return target

    def _launch_installer(self, job_id, manifest, installer):
        install_dir = Path(sys.executable).resolve().parent
        system_root = Path(os.environ.get("SystemRoot") or r"C:\Windows").resolve()
        powershell = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if not powershell.is_file():
            raise DesktopUpdateError("系统缺少更新所需组件，请重新安装最新版")
        helper_path = installer.parent / f"album-update-helper-{job_id}.ps1"
        helper_path.write_text(UPDATE_HELPER_SCRIPT, encoding="utf-8-sig")
        command = [
            str(powershell),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(helper_path),
            "-InstallerPath",
            str(installer.resolve()),
            "-InstallDir",
            str(install_dir),
            "-StatusPath",
            str(self.status_path.resolve()),
            "-JobId",
            job_id,
            "-CurrentVersion",
            str(cloud_client.APP_VERSION),
            "-LatestVersion",
            manifest["version"],
            "-PackageSize",
            str(manifest["size"]),
            "-ServerPid",
            str(os.getpid()),
        ]
        creation_flags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        subprocess.Popen(
            command,
            cwd=str(installer.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=creation_flags,
        )

    def _run(self, job_id):
        try:
            manifest = self._validate_manifest(cloud_client.check_update())
            self._set(
                job_id,
                latest_version=manifest["version"],
                total_bytes=manifest["size"],
                message="正在准备下载…",
                force_persist=True,
            )
            installer = self._download_package(job_id, manifest)
            self._set(
                job_id,
                state="installing",
                downloaded_bytes=manifest["size"],
                total_bytes=manifest["size"],
                message="校验通过，正在关闭旧版本并安装…",
                error="",
                retryable=False,
                force_persist=True,
            )
            self._launch_installer(job_id, manifest, installer)
        except DesktopUpdateError as exc:
            self._set(
                job_id,
                state="failed",
                message="更新失败",
                error=str(exc),
                retryable=True,
                force_persist=True,
            )
        except Exception:
            self._set(
                job_id,
                state="failed",
                message="更新失败",
                error="更新过程中发生异常，请重新下载",
                retryable=True,
                force_persist=True,
            )
            try:
                cloud_client.report_error("desktop_update", "后台更新任务发生未预期异常")
            except Exception:
                pass


_desktop_update_manager = None
_desktop_update_manager_lock = threading.Lock()


def desktop_update_manager():
    global _desktop_update_manager
    with _desktop_update_manager_lock:
        if _desktop_update_manager is None:
            _desktop_update_manager = DesktopUpdateManager()
        return _desktop_update_manager


@app.route("/api/cloud/check-update")
def api_cloud_check_update():
    result = cloud_client.check_update()
    result = dict(result) if isinstance(result, dict) else {"ok": False, "error": "检查更新失败"}
    has_update = bool(result.get("has_update"))
    # 桌面端采用“发现新版本 → 用户下载覆盖安装”的稳定模式。
    # 旧版客户端也会据此停止自动关闭进程和后台安装。
    result["mandatory"] = False
    result["auto_update_supported"] = False
    result["manual_update_only"] = True
    result["manual_download_url"] = "/api/cloud/download-update" if has_update else ""
    return jsonify(result)


@app.route("/api/cloud/update-status")
def api_cloud_update_status():
    return jsonify(desktop_update_manager().public_status())


@app.route("/api/cloud/download-update")
def api_cloud_download_update():
    """源码调试模式可走浏览器下载；安装版使用后台自动更新。"""
    result = cloud_client.check_update()
    result = result if isinstance(result, dict) else {}
    url = str(result.get("download_url") or "")
    parts = urllib.parse.urlsplit(url)
    if (
        not result.get("has_update")
        or parts.scheme.lower() != "https"
        or not parts.hostname
        or parts.username
        or parts.password
    ):
        return jsonify({"ok": False, "error": "当前没有可下载的有效更新"}), 400
    return redirect(url)


@app.route("/api/cloud/apply-update", methods=["POST"])
def api_cloud_apply_update():
    """保留旧地址用于兼容，但禁止客户端自动下载、关闭或安装。"""
    return jsonify({
        "ok": False,
        "supported": False,
        "manual_update_only": True,
        "error": "已改为手动安装更新包：请下载后关闭软件，再覆盖安装",
        "manual_download_url": "/api/cloud/download-update",
    }), 410


@app.route("/api/cloud/logout", methods=["POST"])
def api_cloud_logout():
    result = desktop_mobile_sync_service().account_transition(cloud_client.logout)
    if result.get("ok"):
        session.clear()
    return jsonify(result)


_desktop_mobile_sync_service = None
_desktop_mobile_sync_service_lock = threading.Lock()


def desktop_mobile_sync_service():
    """取得本进程唯一的手机影像同步器。"""
    global _desktop_mobile_sync_service
    with _desktop_mobile_sync_service_lock:
        if _desktop_mobile_sync_service is None:
            _desktop_mobile_sync_service = mobile_sync.DesktopMobileSync(
                manager=manager,
                cloud=cloud_client,
                engineering_project_reader=current_engineering_project,
                other_images_reader=read_other_images,
                state_path=DATA_DIR / "mobile_sync_state.json",
                cache_dir=DATA_DIR / "mobile_sync_cache",
                interval_seconds=30,
                machine_id_reader=licensing.machine_id,
                unclassified_project_provider=ensure_unclassified_project,
            )
        return _desktop_mobile_sync_service


def ensure_desktop_mobile_sync_started():
    """启动同步线程；重复调用仍只会有一个实例。"""
    return desktop_mobile_sync_service().start()


def update_current_engineering_project_display_name(
    new_name=mobile_sync.TARGET_PROJECT_DISPLAY_NAME,
    expected_current_name="",
    dry_run=False,
):
    """显式更新当前工程显示名；不会在导入、启动或测试时自动改数据。"""
    return mobile_sync.update_engineering_project_display_name(
        ENGINEERING_PROJECTS_PATH,
        PROJECT_INFO_PATH,
        new_name=new_name,
        project_id=active_engineering_project_id(),
        expected_current_name=expected_current_name,
        dry_run=bool(dry_run),
    )


@app.route("/api/mobile-sync/status", methods=["GET"])
def api_mobile_sync_status():
    _user, error = login_required_json()
    if error:
        return error
    return jsonify(desktop_mobile_sync_service().status())


@app.route("/api/mobile-sync/run", methods=["POST"])
def api_mobile_sync_run():
    _user, error = login_required_json()
    if error:
        return error
    return jsonify(desktop_mobile_sync_service().run_once())


@app.route("/api/mobile-sync/backfill/pause", methods=["POST"])
def api_mobile_sync_backfill_pause():
    _user, error = login_required_json()
    if error:
        return error
    return jsonify(desktop_mobile_sync_service().pause_backfill())


@app.route("/api/mobile-sync/backfill/resume", methods=["POST"])
def api_mobile_sync_backfill_resume():
    _user, error = login_required_json()
    if error:
        return error
    return jsonify(desktop_mobile_sync_service().resume_backfill())


@app.route("/api/cloud/sync", methods=["POST"])
def api_cloud_sync():
    result = cloud_client.sync()
    if not result.get("ok"):
        return jsonify(result), 403 if result.get("offline_expired") else 400
    return jsonify(result)


@app.route("/api/numbering-rules", methods=["GET"])
def api_numbering_rules():
    return jsonify({"ok": True, "rules": read_numbering_rules()})


@app.route("/api/numbering-rules", methods=["POST"])
def api_save_numbering_rules():
    payload = request.get_json(silent=True) or {}
    try:
        rules = write_numbering_rules(payload.get("rules") or payload)
        return jsonify({"ok": True, "rules": rules})
    except ValueError as exc:
        return json_error(str(exc), 400)


@app.route("/api/engineering-settings", methods=["GET"])
def api_engineering_settings():
    return jsonify({"ok": True, "settings": read_engineering_settings(), "standard_rules": standard_unit_rules()[:80]})


@app.route("/api/engineering-settings", methods=["POST"])
def api_save_engineering_settings():
    user, error = login_required_json()
    if error:
        return error
    payload = request.get_json(silent=True) or {}
    try:
        requested = payload.get("settings") or payload
        settings = write_engineering_settings(requested)
        numbering_requested = isinstance(requested, dict) and any(
            key in requested for key in ("numbering_mode", "unit_order_digits", "numbering_rules")
        )
        renumbered = apply_current_engineering_numbering(force=numbering_requested)
        return jsonify({"ok": True, "settings": read_engineering_settings(), "renumbered": renumbered})
    except ValueError as exc:
        return json_error(str(exc), 400)


@app.route("/api/share-points", methods=["GET"])
def api_share_points():
    return jsonify({"ok": True, "share": share_points_status()})


@app.route("/api/share-points", methods=["POST"])
def api_add_share_points():
    try:
        payload = request.get_json(silent=True) or request.form
        share = add_share_points(payload.get("target", ""), payload.get("note", ""))
        return jsonify({"ok": True, "share": share})
    except Exception as exc:
        return json_error(str(exc), 400)


@app.route("/setup")
def setup_page():
    return render_template("setup.html")


@app.route("/api/setup/status")
def api_setup_status():
    return jsonify({"ok": True, "setup": setup_status()})


@app.route("/api/setup/auto-config", methods=["POST"])
def api_setup_auto_config():
    if not is_local_setup_request():
        return json_error("一键配置只能在服务器电脑本机运行，请在本机打开配置页。", 403)
    port = runtime_port()
    payload = request.get_json(silent=True) or {}
    if payload.get("port"):
        try:
            port = int(payload.get("port"))
        except (TypeError, ValueError):
            return json_error("端口号必须是数字")
    if not 1024 <= port <= 65535:
        return json_error("端口号需要在 1024-65535 之间")
    write_portable_setup(port)
    return jsonify({
        "ok": True,
        "setup": setup_status(),
        "message": "已生成便携启动配置。以后把整个文件夹发给别人，运行 start_album.bat 即可打开配置页。",
    })


@app.route("/api/dashboard")
def api_dashboard():
    return jsonify({"ok": True, "dashboard": manager.dashboard()})


def _public_project(project):
    """下发给前端的工程信息不包含删除密码（校验仍在服务端执行）。"""
    if not isinstance(project, dict):
        return project
    out = dict(project)
    out.pop("delete_password", None)
    password_hash = out.pop("delete_password_hash", "")
    # 工程设置和其它影像树通过各自接口读取，避免工程列表把完整配置重复下发。
    out.pop("engineering_settings", None)
    out.pop("other_images", None)
    out["delete_password_set"] = bool(password_hash)
    return out


@app.route("/professional-plan")
def professional_plan_page():
    return render_template("professional_plan.html")


@app.route("/api/professional-templates/catalog", methods=["GET"])
def api_professional_template_catalog():
    return jsonify({"ok": True, **professional_templates.catalog()})


@app.route("/api/professional-templates/requirements", methods=["GET"])
def api_professional_template_requirements():
    industry = str(request.args.get("industry") or "").strip()
    project_type = str(request.args.get("project_type") or "").strip()
    try:
        summary = professional_templates.plan_summary(industry, project_type)
        rows = professional_templates.requirements(industry, project_type)
    except (municipal_rules.MunicipalRuleError, highway_rules.HighwayRuleError) as exc:
        return json_error(str(exc), 400)
    return jsonify(
        {
            "ok": True,
            "industry": industry,
            "project_type": project_type,
            "summary": summary,
            "requirements": rows,
        }
    )


@app.route("/api/highway/template", methods=["GET"])
def api_highway_template():
    return jsonify({"ok": True, **highway_rules.template_document()})


@app.route("/api/highway/division-template.csv")
def api_highway_division_template():
    output = io.StringIO()
    csv.writer(output).writerow(highway_rules.IMPORT_HEADERS)
    return send_file(io.BytesIO(output.getvalue().encode("utf-8-sig")), mimetype="text/csv; charset=utf-8",
                     as_attachment=True, download_name="公路工程划分模板.csv")


@app.route("/api/municipal/template", methods=["GET"])
def api_municipal_template():
    return jsonify({"ok": True, **professional_templates.municipal_template_document()})


@app.route("/api/project-info", methods=["GET"])
def api_project_info():
    data = read_engineering_projects()
    return jsonify({
        "ok": True,
        "project_info": _public_project(current_engineering_project(data)),
        "engineering_projects": [_public_project(p) for p in data.get("projects", [])],
        "active_engineering_project_id": data.get("active_id"),
    })


def _truthy(value):
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _normalize_project_specialty(payload, existing=None):
    existing = existing or {}
    industry = str(payload.get("industry") or existing.get("industry") or "水利工程").strip() or "水利工程"
    project_type = str(payload.get("project_type") or "").strip()
    if highway_rules.is_highway_name(industry):
        previous = existing.get("rule_version") if highway_rules.is_highway_name(existing.get("industry")) else ""
        version = highway_rules.RULE_VERSION if _truthy(payload.get("confirm_template_upgrade")) else str(previous or highway_rules.RULE_VERSION)
        return highway_rules.INDUSTRY_NAME, highway_rules.canonical_project_type(project_type), version
    if municipal_rules.is_municipal_name(industry):
        industry = municipal_rules.INDUSTRY_NAME
        if not project_type:
            raise municipal_rules.MunicipalRuleError("project_type_required", "请选择市政工程类型。未知类型不会自动改成第一项，也不会套用全部拍摄清单。")
        project_type = municipal_rules.canonical_project_type(project_type)
        rule_version = str((existing.get("rule_version") if municipal_rules.is_municipal_name(existing.get("industry")) else "") or municipal_rules.RULE_VERSION)
        if _truthy(payload.get("confirm_template_upgrade")):
            rule_version = municipal_rules.RULE_VERSION
    else:
        rule_version = str(existing.get("rule_version") or "")
    return industry, project_type, rule_version


@app.route("/api/project-info", methods=["POST"])
def api_save_project_info():
    user, error = login_required_json()
    if error:
        return error
    payload = request.get_json(silent=True) or request.form
    try:
        data = read_engineering_projects()
        # 编辑页传入稳定 ID；名称或编号变化不应该意外变成一个新工程。
        project_id = safe_engineering_project_id(
            payload.get("id") or payload.get("project_code") or payload.get("project_name")
        )
        now = now_text()
        existing_project = next(
            (item for item in data.get("projects", []) if item.get("id") == project_id),
            None,
        )
        existing_hash = str((existing_project or {}).get("delete_password_hash") or "")
        try:
            normalized_industry, normalized_project_type, normalized_rule_version = _normalize_project_specialty(payload, existing_project)
        except (municipal_rules.MunicipalRuleError, highway_rules.HighwayRuleError) as exc:
            return json_error(str(exc), 400)
        if existing_project and (
            str(existing_project.get("industry") or "") != normalized_industry
            or str(existing_project.get("project_type") or "") != normalized_project_type
        ) and manager.list_projects() and not _truthy(payload.get("confirm_industry_change")):
            return json_error(
                "当前工程已有项目划分或照片。更换专业或类型不会删除节点、不会停用在途照片，也不会重编号。确认后只更新专业信息。",
                409,
            )
        new_pwd = str(payload.get("delete_password") or "").strip()
        if not existing_hash and not new_pwd:
            return json_error("当前工程尚未设置删除密码，请先设置独立的工程删除密码", 400)
        if new_pwd:
            new_pwd = validate_engineering_delete_password(new_pwd)
            password_hash = generate_password_hash(new_pwd)
        else:
            password_hash = existing_hash
        project = {
            "id": project_id,
            "project_name": str(payload.get("project_name") or project_id).strip(),
            "project_code": str(payload.get("project_code") or project_id).strip(),
            "owner": str(payload.get("owner") or "").strip(),
            "contractor": str(payload.get("contractor") or "").strip(),
            "supervisor": str(payload.get("supervisor") or "").strip(),
            "location": str(payload.get("location") or "").strip(),
            "start_date": str(payload.get("start_date") or "").strip(),
            "description": str(payload.get("description") or "").strip(),
            "industry": normalized_industry,
            "project_type": normalized_project_type,
            "region": str(payload.get("region") or "").strip(),
            "template_version": str(
                (existing_project or {}).get("template_version")
                or professional_templates.catalog().get("version")
                or "V1.0"
            ).strip(),
            "rule_version": normalized_rule_version,
            "industry_code": municipal_rules.INDUSTRY_CODE if municipal_rules.is_municipal_name(normalized_industry) else highway_rules.INDUSTRY_CODE if highway_rules.is_highway_name(normalized_industry) else "",
            "project_type_code": municipal_rules.subtype_code(normalized_project_type) if municipal_rules.is_municipal_name(normalized_industry) else "",
            "cloud_owner_id": str((existing_project or {}).get("cloud_owner_id") or ""),
            "cloud_owner_username": str(
                (existing_project or {}).get("cloud_owner_username") or ""
            ),
            "cloud_owner_claimed_at": str(
                (existing_project or {}).get("cloud_owner_claimed_at") or ""
            ),
            "cloud_project_ref": str(
                (existing_project or {}).get("cloud_project_ref") or ""
            ),
            "delete_password_hash": password_hash,
            "created_at": now,
            "updated_at": now,
        }
        if isinstance((existing_project or {}).get("engineering_settings"), dict):
            project["engineering_settings"] = json.loads(json.dumps(
                existing_project["engineering_settings"], ensure_ascii=False
            ))
        if isinstance((existing_project or {}).get("other_images"), dict):
            project["other_images"] = json.loads(json.dumps(
                existing_project["other_images"], ensure_ascii=False
            ))
        if (existing_project or {}).get("settings_updated_at"):
            project["settings_updated_at"] = str(existing_project["settings_updated_at"])
        replaced = False
        for index, item in enumerate(data.get("projects", [])):
            if item.get("id") == project_id:
                project["created_at"] = item.get("created_at") or now
                data["projects"][index] = project
                replaced = True
                break
        if not replaced:
            data.setdefault("projects", []).append(project)
        data["active_id"] = project_id
        write_engineering_projects(data)
        manager.invalidate_projects_cache()
        if str(project.get("cloud_owner_id") or "").strip():
            desktop_mobile_sync_service().request_project_sync()
        return jsonify({
            "ok": True,
            "project_info": _public_project(project),
            "engineering_projects": [_public_project(p) for p in data.get("projects", [])],
            "active_engineering_project_id": data.get("active_id"),
        })
    except Exception as exc:
        return json_error(str(exc))


@app.route("/api/engineering-projects", methods=["POST"])
def api_create_engineering_project():
    """创建一个完全独立的工程容器：照片、划分、专业规则和其它影像均为空白。"""
    user, error = login_required_json()
    if error:
        return error
    payload = request.get_json(silent=True) or request.form
    try:
        project_name = str(payload.get("project_name") or "").strip()
        project_code = str(payload.get("project_code") or "").strip()
        if not project_name:
            return json_error("请输入工程名称", 400)
        try:
            normalized_industry, normalized_project_type, normalized_rule_version = _normalize_project_specialty(payload)
        except (municipal_rules.MunicipalRuleError, highway_rules.HighwayRuleError) as exc:
            return json_error(str(exc), 400)
        delete_password = validate_engineering_delete_password(payload.get("delete_password"))
        data = read_engineering_projects()
        # 中文工程名没有 ASCII 编号时，生成内部 ID；用户看到的名称和工程编号保持原样。
        candidate = safe_engineering_project_id(project_code)
        if not project_code or candidate == DEFAULT_ENGINEERING_PROJECT_ID:
            candidate = f"project-{uuid.uuid4().hex[:12]}"
        project_id = candidate
        existing_ids = {str(item.get("id") or "") for item in data.get("projects", [])}
        if project_id in existing_ids:
            return json_error("工程编号已存在，请换一个", 409)
        if project_code and any(
            str(item.get("project_code") or "").strip().lower() == project_code.lower()
            for item in data.get("projects", [])
        ):
            return json_error("工程编号已存在，请换一个", 409)

        # 第一次拆分多工程前保留老工程的实际设置与其它影像目录，并留下磁盘快照。
        backup_dir = backup_engineering_metadata("before-create-project")
        bind_legacy_project_state_before_split(data)
        now = now_text()
        cloud_account_id = str(cloud_client.desktop_sync_account_id() or "").strip()
        cloud_account_username = str(cloud_client.desktop_sync_account_username() or "").strip()
        project = default_engineering_project()
        project.update({
            "id": project_id,
            "project_name": project_name,
            "project_code": project_code or project_id,
            "owner": str(payload.get("owner") or "").strip(),
            "contractor": str(payload.get("contractor") or "").strip(),
            "supervisor": str(payload.get("supervisor") or "").strip(),
            "location": str(payload.get("location") or "").strip(),
            "start_date": str(payload.get("start_date") or "").strip(),
            "description": str(payload.get("description") or "").strip(),
            "industry": normalized_industry,
            "project_type": normalized_project_type,
            "region": str(payload.get("region") or "").strip(),
            "template_version": str(
                professional_templates.catalog().get("version") or "V1.0"
            ).strip(),
            "rule_version": normalized_rule_version,
            "industry_code": municipal_rules.INDUSTRY_CODE if municipal_rules.is_municipal_name(normalized_industry) else highway_rules.INDUSTRY_CODE if highway_rules.is_highway_name(normalized_industry) else "",
            "project_type_code": municipal_rules.subtype_code(normalized_project_type) if municipal_rules.is_municipal_name(normalized_industry) else "",
            "delete_password_hash": generate_password_hash(delete_password),
            # 新工程直接归属当前已登录的主账号。否则它只能留在电脑本地，
            # 小程序看不到，也会误以为终身会员切换工程后失去上传权限。
            "cloud_owner_id": cloud_account_id,
            "cloud_owner_username": cloud_account_username,
            "cloud_owner_claimed_at": now if cloud_account_id else "",
            "cloud_project_ref": f"{cloud_account_id}:{project_id}" if cloud_account_id else "",
            # 必须是新副本：不能继承当前工程的编号、照片字段或打印设置。
            "engineering_settings": deep_default_settings(),
            # 空树明确表示不从其它工程自动读取目录或照片。
            "other_images": {"nodes": []},
            "created_at": now,
            "updated_at": now,
        })
        data.setdefault("projects", []).append(project)
        data["active_id"] = project_id
        write_engineering_projects(data)
        manager.invalidate_projects_cache()
        if cloud_account_id:
            desktop_mobile_sync_service().request_project_sync()
        return jsonify({
            "ok": True,
            "project_info": _public_project(project),
            "engineering_projects": [_public_project(item) for item in data.get("projects", [])],
            "active_engineering_project_id": project_id,
            "backup": str(backup_dir),
        })
    except ValueError as exc:
        return json_error(str(exc), 400)
    except Exception as exc:
        return json_error(str(exc), 500)


@app.route("/api/engineering-projects/active", methods=["POST"])
def api_set_active_engineering_project():
    user, error = login_required_json()
    if error:
        return error
    payload = request.get_json(silent=True) or request.form
    project_id = safe_engineering_project_id(payload.get("id"))
    data = read_engineering_projects()
    if project_id not in {item.get("id") for item in data.get("projects", [])}:
        return json_error("工程项目不存在", 404)
    data["active_id"] = project_id
    write_engineering_projects(data)
    manager.invalidate_projects_cache()
    selected = current_engineering_project(data)
    if str(selected.get("cloud_owner_id") or "").strip():
        desktop_mobile_sync_service().request_project_sync()
    return jsonify({
        "ok": True,
        "project_info": _public_project(current_engineering_project(data)),
        "engineering_projects": [_public_project(p) for p in data.get("projects", [])],
        "active_engineering_project_id": data.get("active_id"),
    })


@app.route("/api/engineering-projects/<path:project_id>", methods=["DELETE"])
def api_delete_engineering_project(project_id):
    user, error = login_required_json()
    if error:
        return error
    payload = request.get_json(silent=True) or request.form
    data = read_engineering_projects()
    target_id = safe_engineering_project_id(project_id)
    target = next((item for item in data.get("projects", []) if item.get("id") == target_id), None)
    if not target:
        return json_error("工程项目不存在", 404)
    target_hash = str(target.get("delete_password_hash") or "")
    if not target_hash:
        return json_error("当前工程尚未设置删除密码，请先编辑工程并设置", 403)
    if not check_password_hash(target_hash, str(payload.get("delete_password", ""))):
        return json_error("当前工程删除密码错误", 403)
    cloud_unbind = {"ok": True, "skipped": True}
    cloud_owner_id = str(target.get("cloud_owner_id") or "").strip()
    current_cloud_id = str(cloud_client.desktop_sync_account_id() or "").strip()
    if cloud_owner_id and cloud_owner_id == current_cloud_id:
        cloud_unbind = cloud_client.desktop_deactivate_project(
            target_id, licensing.machine_id()
        )
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = ALBUMS_DIR / f"_deleted_engineering_project_{target_id}_{stamp}"
    moved = 0
    for project_dir in list(ALBUMS_DIR.iterdir()):
        if not project_dir.is_dir() or project_dir.name.startswith("_"):
            continue
        try:
            metadata = manager._read_metadata(project_dir.name)
        except Exception:
            continue
        if project_matches_engineering(metadata, target_id):
            backup_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(project_dir), str(backup_dir / project_dir.name))
            moved += 1
    data["projects"] = [item for item in data.get("projects", []) if item.get("id") != target_id]
    if not data["projects"]:
        data["projects"] = [default_engineering_project()]
    if data.get("active_id") == target_id:
        data["active_id"] = data["projects"][0]["id"]
    write_engineering_projects(data)
    manager.invalidate_projects_cache()
    return jsonify({
        "ok": True,
        "deleted": moved,
        "backup": str(backup_dir) if moved else "",
        "project_info": _public_project(current_engineering_project(data)),
        "engineering_projects": [_public_project(p) for p in data.get("projects", [])],
        "active_engineering_project_id": data.get("active_id"),
        "cloud_unbind": cloud_unbind,
    })


@app.route("/api/projects", methods=["GET"])
def api_projects():
    query = request.args.get("q", "")
    projects = manager.list_projects(query)
    if str(request.args.get("slim") or "").lower() in {"1", "true", "yes"}:
        hierarchy_keys = {
            "节点类型", "工程专业", "内部归档标识", "父分项归档标识", "检验批名称", "检验批编码",
            "子单位工程名称", "子单位工程编码", "子分部工程名称", "子分部工程编码",
            "合同工程名称",
            "单位工程名称",
            "单位工程编码",
            "单位工程名称及编码",
            "单位工程",
            "分部工程名称",
            "分部工程编码",
            "分项工程名称",
            "分项工程编码",
            "分部工程名称及编码",
            "分部工程",
            "分项工程",
            "单元工程名称",
            "单元名称",
            "单元工程编码",
            "单元工程编号",
            "单元编码",
            "项目划分顺序",
            "导入顺序",
            "import_order",
        }
        slim_projects = []
        for project in projects:
            source_fields = project.get("source_fields") or {}
            slim_projects.append({
                "project_code": project.get("project_code", ""),
                "display_project_code": project.get("display_project_code", ""),
                "project_name": project.get("project_name", ""),
                "photo_count": project.get("photo_count", 0),
                "construction_photo_count": project.get("construction_photo_count", 0),
                "supervision_photo_count": project.get("supervision_photo_count", 0),
                "latest_upload": project.get("latest_upload", ""),
                "standard_unit_name": project.get("standard_unit_name", ""),
                "division_type": project.get("division_type", "unit"),
                "processes": project.get("processes", []),
                "project_order": project.get("project_order"),
                "is_other_image": project.get("is_other_image", False),
                "source_fields": {
                    key: value
                    for key, value in source_fields.items()
                    if key in hierarchy_keys
                },
                "part_key": manager.part_key(manager.project_hierarchy(project)),
            })
        projects = slim_projects
    return jsonify({"ok": True, "projects": projects})


@app.route("/api/bootstrap")
def api_bootstrap():
    user = current_user()
    if not user:
        return jsonify({
            "ok": True, "user": None, "revision": manager.revision(),
            "dashboard": {}, "hierarchy": [], "optimization_status": _public_photo_optimization_status(),
            "app_version": cloud_client.APP_VERSION,
        })
    engineering_data = read_engineering_projects()
    apply_current_engineering_numbering(force=False, data=engineering_data)
    active_project = current_engineering_project(engineering_data)
    snapshot = manager.hierarchy_snapshot()
    response = jsonify({
        "ok": True,
        "user": user,
        "revision": manager.revision(),
        "project_info": _public_project(active_project),
        "engineering_projects": [_public_project(item) for item in engineering_data.get("projects", [])],
        "active_engineering_project_id": engineering_data.get("active_id"),
        "settings": read_engineering_settings(data=engineering_data),
        "dashboard": snapshot["dashboard"],
        "hierarchy": snapshot["hierarchy"],
        "optimization_status": _public_photo_optimization_status(),
        "app_version": cloud_client.APP_VERSION,
        "professional_catalog": professional_templates.catalog(),
        "professional_plan_summary": professional_templates.plan_summary(
            active_project.get("industry", "水利工程"),
            active_project.get("project_type", ""),
        ),
    })
    ensure_photo_optimizer_started()
    response.headers["Cache-Control"] = "private, no-cache"
    response.set_etag(hashlib.sha256(response.get_data()).hexdigest())
    return response.make_conditional(request)


@app.route("/api/recent-uploads")
def api_recent_uploads():
    """最近上传的照片记录：上传人、单位/单元/分部、题名、日期、缩略图。"""
    user, error = login_required_json()
    if error:
        return error
    try:
        limit = max(1, min(100, int(request.args.get("limit") or 20)))
        scope = str(request.args.get("scope") or "construction").strip()
        include_other = scope == "other"
        records = []
        for project in manager.list_projects(include_other=include_other):
            code = str(project.get("project_code") or "")
            if not code:
                continue
            is_other = bool(project.get("is_other_image"))
            if scope == "construction" and is_other:
                continue
            if scope == "other" and not is_other:
                continue
            try:
                data = manager.get_project(code)
            except Exception:
                continue
            hierarchy = manager.project_hierarchy(project)
            unit_name = hierarchy.get("unit_project_name") or ""
            part_name = hierarchy.get("part_name") or ""
            for photo in data.get("photos", []):
                if not photo.get("upload_time"):
                    continue
                filename = str(photo.get("filename") or "")
                if not filename:
                    continue
                records.append({
                    "project_code": code,
                    "node_kind": "other" if is_other else hierarchy.get("node_kind", "unit"),
                    "project_name": project.get("project_name") or "",
                    "unit": unit_name,
                    "part": part_name,
                    "display_code": project.get("display_project_code") or project.get("project_code") or code,
                    "title": str(photo.get("title") or photo.get("original_name") or photo.get("filename") or ""),
                    "photo_date": str(photo.get("photo_date") or ""),
                    "upload_time": str(photo.get("upload_time") or ""),
                    "uploaded_by": str(photo.get("uploaded_by") or ""),
                    "category": str(photo.get("category") or ""),
                    "thumb_url": manager._thumb_url(code, filename),
                })
        records.sort(key=lambda item: str(item.get("upload_time") or ""), reverse=True)
        return jsonify({"ok": True, "records": records[:limit]})
    except Exception as exc:
        return json_error(str(exc), 500)


@app.route("/api/revision")
def api_revision():
    return jsonify({
        "ok": True,
        "authenticated": bool(current_user()),
        "revision": manager.revision(),
        "optimization_status": _public_photo_optimization_status(),
    })


@app.route("/api/units")
def api_units():
    user, error = login_required_json()
    if error:
        return error
    part_key = str(request.args.get("part_key") or "").strip()
    if not part_key:
        return json_error("缺少分部标识 part_key", 400)
    try:
        page = max(1, int(request.args.get("page") or 1))
        page_size = max(1, min(10000, int(request.args.get("page_size") or 20)))
    except (TypeError, ValueError):
        return json_error("分页参数无效", 400)
    projects = manager.projects_for_part(part_key, request.args.get("q", ""))
    total = len(projects)
    start = (page - 1) * page_size
    return jsonify({
        "ok": True, "part_key": part_key, "page": page, "page_size": page_size,
        "total": total, "pages": max(1, (total + page_size - 1) // page_size),
        "projects": projects[start:start + page_size],
    })


@app.route("/api/photo-optimization/status")
def api_photo_optimization_status():
    return jsonify({"ok": True, "status": _public_photo_optimization_status()})


@app.route("/api/photo-optimization/start", methods=["POST"])
def api_photo_optimization_start():
    user, error = login_required_json()
    if error:
        return error
    _photo_optimization_pause.clear()
    ensure_photo_optimizer_started(delay_seconds=0)
    return jsonify({"ok": True, "status": _public_photo_optimization_status()})


@app.route("/api/photo-optimization/pause", methods=["POST"])
def api_photo_optimization_pause():
    user, error = login_required_json()
    if error:
        return error
    _photo_optimization_pause.set()
    return jsonify({"ok": True, "status": _public_photo_optimization_status()})


@app.route("/api/photos/<path:project_code>/<photo_id>/optimize", methods=["POST"])
def api_optimize_photo(project_code, photo_id):
    user, error = login_required_json()
    if error:
        return error
    try:
        return jsonify({"ok": True, "photo": manager.optimize_existing_photo(project_code, photo_id)})
    except Exception as exc:
        return json_error(str(exc), 400)


@app.route("/api/photos/<path:project_code>/<photo_id>/restore-original", methods=["POST"])
def api_restore_original_photo(project_code, photo_id):
    user, error = login_required_json()
    if error:
        return error
    try:
        return jsonify({"ok": True, "photo": manager.restore_original_photo(project_code, photo_id)})
    except Exception as exc:
        return json_error(str(exc), 400)


@app.route("/originals/<path:project_code>/<photo_id>")
def original_photo_file(project_code, photo_id):
    denied = _media_access_error()
    if denied:
        return denied
    try:
        data = manager.get_project(project_code)
        photo = next((item for item in data.get("photos", []) if str(item.get("id")) == str(photo_id)), None)
        backup_name = str((photo or {}).get("original_backup") or "")
        if not backup_name:
            return "not found", 404
        return send_from_directory(manager._originals_dir(project_code), Path(backup_name).name)
    except Exception:
        return "not found", 404


@app.route("/api/projects", methods=["POST"])
def api_create_project():
    industry = current_engineering_project().get("industry")
    if municipal_rules.is_municipal_name(industry) or highway_rules.is_highway_name(industry):
        return json_error("请通过项目划分表导入完整父级和原编码。", 400)
    data = request.get_json(silent=True) or request.form
    project_code = data.get("project_code") or data.get("code") or data.get("name")
    project_name = data.get("project_name") or data.get("name") or project_code
    if not project_code:
        return json_error("请输入项目编码或名称")
    try:
        project = manager.create_project(project_code, project_name, data.get("keywords", ""))
        return jsonify({"ok": True, "project": project})
    except Exception as exc:
        return json_error(str(exc))


@app.route("/api/other-images/tree")
def api_other_images_tree():
    return jsonify({"ok": True, "tree": other_images_tree()})


@app.route("/api/other-images/nodes", methods=["POST"])
def api_create_other_image_node():
    user, error = login_required_json()
    if error:
        return error
    payload = request.get_json(silent=True) or request.form
    try:
        node = create_other_image_node(payload)
        return jsonify({
            "ok": True,
            "node": node,
            "tree": other_images_tree(),
            "projects": manager.list_projects(),
        })
    except Exception as exc:
        return json_error(str(exc))


@app.route("/api/other-images/nodes/<path:code>", methods=["DELETE"])
def api_delete_other_image_node(code):
    user, error = login_required_json()
    if error:
        return error
    try:
        result = delete_other_image_node(code)
        return jsonify({
            "ok": True,
            "result": result,
            "tree": other_images_tree(),
            "projects": manager.list_projects(),
        })
    except Exception as exc:
        return json_error(str(exc))


@app.route("/api/import-projects", methods=["POST"])
def api_import_projects():
    temp_path = None
    try:
        uploaded = request.files.get("file")
        if not uploaded or not uploaded.filename:
            return json_error("请选择要导入的项目划分表文件")

        ext = Path(uploaded.filename).suffix.lower()
        if ext not in PROJECT_IMPORT_EXTENSIONS:
            return json_error("支持直接导入 .xls/.xlsx/.xlsm/.csv 项目划分文件")

        if ext in EXCEL_EXTENSIONS and load_workbook is None:
            return json_error("缺少 openpyxl，请先运行：pip install -r requirements.txt", 500)

        safe_name = secure_filename(uploaded.filename)
        stem = Path(safe_name).stem or "projects"
        stamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
        temp_ext = ext
        head = uploaded.stream.read(4)
        uploaded.stream.seek(0)
        if ext == ".csv" and head.startswith(b"PK\x03\x04"):
            if load_workbook is None:
                return json_error("缺少 openpyxl，请先运行：pip install -r requirements.txt", 500)
            temp_ext = ".xlsx"
        temp_path = ALBUMS_DIR / f"_import_{stamp}_{stem}{temp_ext}"
        uploaded.save(temp_path)

        if temp_ext == ".csv":
            result = manager.import_projects_from_text(read_text_with_fallback(temp_path))
        elif temp_ext in LEGACY_EXCEL_EXTENSIONS:
            result = manager.import_projects_from_xls(temp_path)
        else:
            result = manager.import_projects_from_xlsx(temp_path)
        return jsonify({
            "ok": True,
            "message": "项目划分导入完成",
            "result": result,
            "projects": manager.list_projects(),
        })
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        return json_error(str(exc))
    except Exception as exc:
        return json_error(f"Excel 解析失败：{exc}", 500)
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink(missing_ok=True)


@app.route("/api/municipal/division-template.csv")
def api_municipal_division_template():
    project_type = str(request.args.get("project_type") or current_engineering_project().get("project_type") or "").strip()
    try:
        rows = municipal_rules.skeleton_rows(project_type, current_engineering_project().get("project_name", ""))
    except (municipal_rules.MunicipalRuleError, highway_rules.HighwayRuleError) as exc:
        return json_error(str(exc), 400)
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=list(municipal_rules.MUNICIPAL_IMPORT_HEADERS))
    writer.writeheader()
    writer.writerows(rows)
    memory = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    return send_file(memory, mimetype="text/csv; charset=utf-8", as_attachment=True, download_name="市政工程划分模板.csv")


@app.route("/api/engineering-division.csv")
def api_export_engineering_division():
    output = io.StringIO()
    municipal = municipal_rules.is_municipal_name(current_engineering_project().get("industry"))
    highway = highway_rules.is_highway_name(current_engineering_project().get("industry"))
    headers = list(highway_rules.IMPORT_HEADERS) if highway else list(municipal_rules.MUNICIPAL_IMPORT_HEADERS) if municipal else list(PROJECT_TEMPLATE_HEADERS)
    writer = csv.writer(output)
    writer.writerow(headers)
    for project in manager.list_projects():
        fields = project.get("source_fields") or {}
        if (municipal or highway) and str(fields.get("节点类型") or project.get("division_type") or "") not in {"item", "batch"}:
            continue
        if municipal or highway:
            writer.writerow([fields.get(header, "") for header in headers])
        else:
            writer.writerow([
                fields.get("合同工程名称", ""),
                fields.get("单位工程名称", ""),
                fields.get("单位工程编码", ""),
                fields.get("分部工程名称", ""),
                fields.get("分部工程编码", ""),
                fields.get("单元工程名称", "") or project.get("project_name", ""),
                fields.get("单元工程编码", "") or project.get("display_project_code", ""),
                project.get("keywords", ""),
            ])
    memory = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    return send_file(memory, mimetype="text/csv; charset=utf-8", as_attachment=True, download_name="当前项目划分.csv")


def _selected_archive_photos(photo_ids):
    wanted = {str(item).strip() for item in photo_ids if str(item).strip()}
    chosen = []
    originals = {}
    for project in manager.list_projects(include_other=True):
        code = project.get("project_code")
        data = manager.get_project(code)
        hierarchy = manager.project_hierarchy(data)
        for photo in data.get("photos") or []:
            keys = {str(photo.get("id") or ""), str(photo.get("photo_uuid") or "")}
            if wanted and not (keys & wanted):
                continue
            if not wanted:
                continue
            photo = dict(photo)
            photo["leaf"] = hierarchy
            photo["project_code"] = code
            archive = photo.get("archive") if isinstance(photo.get("archive"), dict) else {}
            original = archive.get("original") if isinstance(archive.get("original"), dict) else {}
            backup_name = str(photo.get("original_backup") or "")
            raw = b""
            if original.get("status") == "preserved" and backup_name:
                backup_path = manager._original_path(code, backup_name)
                if backup_path.is_file():
                    raw = backup_path.read_bytes()
            elif original.get("status") == "preserved" and photo.get("filename"):
                direct = manager._photos_dir(code) / str(photo.get("filename"))
                if direct.is_file() and not photo.get("optimized"):
                    raw = direct.read_bytes()
            originals[str(photo.get("photo_uuid") or "")] = raw
            chosen.append(photo)
    return chosen, originals


@app.route("/api/archive/search")
def api_archive_search():
    keyword = str(request.args.get("q") or "").strip().lower()
    phase = str(request.args.get("phase") or "").strip()
    template_code = str(request.args.get("template_code") or "").strip()
    stake = str(request.args.get("stake") or "").strip()
    well = str(request.args.get("well") or "").strip()
    matches = []
    for project in manager.list_projects(include_other=True):
        data = manager.get_project(project.get("project_code"))
        hierarchy = manager.project_hierarchy(data)
        for photo in data.get("photos") or []:
            archive = photo.get("archive") if isinstance(photo.get("archive"), dict) else {}
            spatial = photo.get("spatial") if isinstance(photo.get("spatial"), dict) else {}
            if phase and archive.get("phase") != phase:
                continue
            if template_code and archive.get("template_code") != template_code:
                continue
            spatial_text = json.dumps(spatial, ensure_ascii=False)
            if stake and stake not in spatial_text and stake not in str(archive.get("location_text") or ""):
                continue
            if well and well not in spatial_text:
                continue
            blob = json.dumps({"photo": photo, "leaf": hierarchy}, ensure_ascii=False).lower()
            if keyword and keyword not in blob:
                continue
            matches.append({
                "project_code": data.get("project_code"),
                "id": photo.get("id"),
                "photo_uuid": photo.get("photo_uuid"),
                "title": photo.get("title"),
                "photo_date": photo.get("photo_date"),
                "upload_time": photo.get("upload_time"),
                "archive": archive,
                "spatial": spatial,
                "leaf": {
                    "node_kind": hierarchy.get("node_kind"),
                    "item_code": hierarchy.get("item_code"),
                    "item_name": hierarchy.get("item_name"),
                    "unit_code": hierarchy.get("unit_code"),
                    "unit_name": hierarchy.get("unit_name"),
                },
            })
    return jsonify({"ok": True, "photos": matches})


@app.route("/api/archive-packages", methods=["POST"])
def api_archive_package():
    user, error = login_required_json()
    if error:
        return error
    payload = request.get_json(silent=True) or {}
    photo_ids = payload.get("photo_ids") or payload.get("photo_uuids") or []
    if isinstance(photo_ids, str):
        photo_ids = [item.strip() for item in photo_ids.splitlines() if item.strip()]
    photos, originals = _selected_archive_photos(photo_ids)
    if not photos:
        return json_error("请选择要整理的照片。照片组不从整棵工程树自动生成。", 400)
    group_id = str(payload.get("group_id") or uuid.uuid4().hex[:12])
    project_id = active_engineering_project_id()
    municipal_export.upsert_group(
        DATA_DIR,
        project_id,
        group_id,
        str(payload.get("title") or "照片组"),
        [{"project_code": item.get("project_code"), "photo_uuid": item.get("photo_uuid")} for item in photos],
    )
    package = municipal_export.build_package(
        str(payload.get("title") or "照片组"),
        photos,
        originals,
        expect_concealment=_truthy(payload.get("expect_concealment")),
        local_profile=str(payload.get("local_profile") or ""),
        rules=highway_rules if highway_rules.is_highway_name(current_engineering_project().get("industry")) else municipal_rules,
    )
    return send_file(
        io.BytesIO(package),
        mimetype="application/zip",
        as_attachment=True,
        download_name="公路照片整理包.zip" if highway_rules.is_highway_name(current_engineering_project().get("industry")) else "市政照片整理包.zip",
    )


@app.route("/api/project-template.csv")
def api_project_template():
    template_csv = BASE_DIR / "assets" / "project_template.csv"
    if template_csv.exists():
        return send_file(
            template_csv,
            mimetype="text/csv; charset=utf-8",
            as_attachment=True,
            download_name="项目划分导入模板.csv",
        )
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(PROJECT_TEMPLATE_HEADERS)
    writer.writerows(PROJECT_TEMPLATE_ROWS)
    memory = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    return send_file(
        memory,
        mimetype="text/csv; charset=utf-8",
        as_attachment=True,
        download_name="项目划分导入模板.csv",
    )


@app.route("/api/project-template.xlsx")
def api_project_template_xlsx():
    if load_workbook is None:
        return json_error("缺少 openpyxl，请先运行：pip install -r requirements.txt", 500)
    if PROJECT_TEMPLATE_XLSX_PATH.exists():
        return send_file(
            PROJECT_TEMPLATE_XLSX_PATH,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name="项目划分导入模板.xlsx",
        )
    try:
        from openpyxl import Workbook
    except Exception as exc:
        return json_error(f"Excel 模板生成失败：{exc}", 500)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "项目划分"
    sheet.append(PROJECT_TEMPLATE_HEADERS)
    for row in PROJECT_TEMPLATE_ROWS:
        sheet.append(row)
    for column in sheet.columns:
        max_len = max(len(str(cell.value or "")) for cell in column)
        sheet.column_dimensions[column[0].column_letter].width = min(max(max_len + 2, 12), 32)
    memory = io.BytesIO()
    workbook.save(memory)
    memory.seek(0)
    return send_file(
        memory,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name="项目划分导入模板.xlsx",
    )


@app.route("/api/import-projects-text", methods=["POST"])
def api_import_projects_text():
    try:
        _user, error = login_required_json()
        if error:
            return error
        payload = request.get_json(silent=True) or request.form
        result = manager.import_projects_from_text(payload.get("text", ""))
        return jsonify({
            "ok": True,
            "message": "粘贴项目划分导入完成",
            **result,
            "projects": manager.list_projects(),
        })
    except Exception as exc:
        return json_error(str(exc))


@app.route("/api/clear-projects", methods=["POST"])
def api_clear_projects():
    try:
        _user, error = login_required_json()
        if error:
            return error
        payload = request.get_json(silent=True) or request.form
        ensure_engineering_delete_password(payload.get("safety_password", ""))
        result = manager.clear_project_division()
        return jsonify({
            "ok": True,
            "message": "当前项目划分已清空",
            **result,
            "projects": manager.list_projects(),
        })
    except Exception as exc:
        return json_error(str(exc))


@app.route("/api/classify", methods=["POST"])
def api_classify():
    data = request.get_json(silent=True) or request.form
    try:
        return jsonify({"ok": True, **manager.classify(data.get("prompt", ""))})
    except Exception as exc:
        return json_error(str(exc))


@app.route("/api/upload/<path:project_code>", methods=["POST"])
def api_upload(project_code):
    user, error = login_required_json()
    if error:
        return error
    if not manager._metadata_path(project_code).exists():
        return json_error("项目不存在，请先创建或导入项目")
    files = request.files.getlist("files")
    if not files:
        single = request.files.get("file")
        files = [single] if single else []
    if not files:
        return json_error("请选择要上传的 JPG/PNG 图片")
    try:
        files = validate_upload_files(files)
        photo_date = str(request.form.get("photo_date") or "").strip()
        title = str(request.form.get("title") or "").strip()
        # 文件名自动识别：题名/日期未填时，从文件名解析；解析不到日期再读 EXIF
        for file_storage in files:
            parsed_title, parsed_date = parse_photo_name_parts(file_storage.filename)
            if not title and parsed_title:
                title = parsed_title
            if not photo_date:
                if parsed_date:
                    photo_date = parsed_date
                else:
                    try:
                        file_storage.stream.seek(0)
                        photo_date = photo_exif_date(file_storage.stream)
                        file_storage.stream.seek(0)
                    except Exception:
                        pass
        limit_response = trial_upload_limit_response(len(files))
        if limit_response:
            return limit_response
        per_file_meta, title, photo_date = _enrich_watermark_metadata(
            files,
            title,
            photo_date,
            True,
            form_title=str(request.form.get("title") or "").strip(),
            form_date=str(request.form.get("photo_date") or "").strip(),
        )
        if not photo_date:
            return json_error("请填写照片日期（文件名、EXIF 或水印中无日期）", 400)
        added = manager.add_photos(
            project_code,
            files,
            request.form.get("category", "construction"),
            title,
            photo_date,
            request.form.get("photographer", ""),
            request.form.get("description", ""),
            uploaded_by=user["username"],
            orientation=request.form.get("orientation", "landscape"),
            process_name=request.form.get("process_name", ""),
            process_code=request.form.get("process_code", ""),
            per_file_meta=per_file_meta or None,
        )
        sync_cloud_preview_async()  # 上传后自动同步缩略图到云预览
        return jsonify({"ok": True, "added": added, "photos": manager.get_photos(project_code)})
    except Exception as exc:
        return json_error(str(exc))


@app.route("/api/upload-folder", methods=["POST"])
def api_upload_folder():
    user, error = login_required_json()
    if error:
        return error
    files = request.files.getlist("files")
    if not files:
        return json_error("请选择文件夹中的照片")
    try:
        files = validate_upload_files(files)
    except ValueError as exc:
        return json_error(str(exc), 400)
    folder_name = str(request.form.get("folder_name") or "").strip()
    unit_code = str(request.form.get("unit_code") or "").strip()
    category = manager._normalize_category(request.form.get("category", "construction"))
    try:
        project = None
        if unit_code:
            try:
                project = manager.get_project(unit_code)
            except FileNotFoundError:
                return json_error("指定的单元不存在，请先导入项目划分。", 400)
        else:
            project, candidates = match_folder_to_project(folder_name)
            if not project:
                hint = "、".join(candidates) if candidates else "无"
                return json_error(
                    f"文件夹“{folder_name}”未匹配到单元（相近单元：{hint}）。"
                    "请确认已切换到对应工程并导入项目划分，或文件夹名包含单元编码/单元名称。",
                    400,
                )
        files = sorted(files, key=lambda item: natural_sort_key(item.filename or ""))
        added = []
        for file_storage in files:
            title, photo_date = parse_photo_name_parts(file_storage.filename)
            if not photo_date:
                try:
                    file_storage.stream.seek(0)
                    photo_date = photo_exif_date(file_storage.stream)
                    file_storage.stream.seek(0)
                except Exception:
                    pass
            per_file_meta = {}
            meta = _watermark_meta_for_upload(file_storage)
            if meta:
                if meta.get("title"):
                    title = meta["title"]
                if not photo_date and meta.get("photo_date"):
                    photo_date = meta["photo_date"]
                per_file_meta[file_storage.filename] = meta
            added.extend(manager.add_photos(
                project["project_code"],
                [file_storage],
                category=category,
                title=title,
                photo_date=photo_date or "",
                uploaded_by=user["username"],
                orientation="landscape",
                per_file_meta=per_file_meta or None,
            ))
        return jsonify({
            "ok": True,
            "added": added,
            "project_code": project.get("project_code"),
            "project_name": project.get("project_name"),
            "photos": manager.get_photos(project["project_code"]),
        })
    except Exception as exc:
        return json_error(str(exc), 500)


@app.route("/api/upload-match-preview", methods=["POST"])
def api_upload_match_preview():
    """只识别、不写入：返回每张照片的题名、区域、候选单元、置信度和依据。"""
    _user, error = login_required_json()
    if error:
        return error
    files = request.files.getlist("files")
    if not files:
        return json_error("请选择文件夹中的照片")
    try:
        files = validate_upload_files(files)
        if len(files) > 500:
            return json_error("单次最多审核 500 张照片，请分批导入。", 400)
        try:
            relative_paths = json.loads(request.form.get("relative_paths") or "[]")
        except json.JSONDecodeError:
            relative_paths = []
        if not isinstance(relative_paths, list):
            relative_paths = []
        rows = []
        for index, file_storage in enumerate(files):
            relative_path = str(relative_paths[index] if index < len(relative_paths) else file_storage.filename or "")
            parsed_title, parsed_date = parse_photo_name_parts(file_storage.filename)
            meta = _watermark_meta_for_upload(file_storage) or {}
            title = str(meta.get("construction_content") or meta.get("title") or parsed_title or "").strip()
            photo_date = str(meta.get("photo_date") or parsed_date or "").strip()
            if not photo_date:
                try:
                    file_storage.stream.seek(0)
                    photo_date = photo_exif_date(file_storage.stream)
                    file_storage.stream.seek(0)
                except Exception:
                    pass
            match = match_photo_to_projects(file_storage.filename, relative_path, meta)
            rows.append({
                "index": index,
                "filename": file_storage.filename,
                "relative_path": relative_path,
                "title": title,
                "photo_date": photo_date,
                "construction_area": str(meta.get("construction_area") or ""),
                "construction_content": str(meta.get("construction_content") or ""),
                "watermark_project_name": str(meta.get("project_name") or ""),
                "watermark_text": str(meta.get("watermark_text") or ""),
                **match,
            })
        return jsonify({
            "ok": True,
            "rows": rows,
            "summary": {
                "total": len(rows),
                "high": sum(1 for row in rows if row["confidence"] == "high"),
                "medium": sum(1 for row in rows if row["confidence"] == "medium"),
                "low": sum(1 for row in rows if row["confidence"] == "low"),
                "unmatched": sum(1 for row in rows if not row.get("project_code")),
            },
        })
    except Exception as exc:
        return json_error(str(exc), 500)


@app.route("/api/upload-match-commit", methods=["POST"])
def api_upload_match_commit():
    """提交用户审核后的批量匹配结果；没有明确单元的照片不会被写入。"""
    user, error = login_required_json()
    if error:
        return error
    files = request.files.getlist("files")
    if not files:
        return json_error("没有待导入照片")
    try:
        files = validate_upload_files(files)
        assignments = json.loads(request.form.get("assignments") or "[]")
        if not isinstance(assignments, list) or len(assignments) != len(files):
            return json_error("审核结果与照片数量不一致，请重新审核。", 400)
        selected = [item for item in assignments if isinstance(item, dict) and item.get("include", True)]
        if not selected:
            return json_error("请至少勾选一张照片。", 400)
        for item in selected:
            code = str(item.get("project_code") or "").strip()
            if not code:
                return json_error(f"“{item.get('filename') or '照片'}”尚未选择归档单元。", 400)
            manager.get_project(code)
        limit_response = trial_upload_limit_response(len(selected))
        if limit_response:
            return limit_response
        category = manager._normalize_category(request.form.get("category", "construction"))
        groups = {}
        total_added = 0
        for index, (file_storage, item) in enumerate(zip(files, assignments)):
            if not isinstance(item, dict) or not item.get("include", True):
                continue
            code = str(item.get("project_code") or "").strip()
            title = str(item.get("title") or "").strip()
            photo_date = str(item.get("photo_date") or "").strip()
            meta = {
                "title": title,
                "photo_date": photo_date,
                "watermark_text": str(item.get("watermark_text") or "")[:4000],
            }
            added = manager.add_photos(
                code,
                [file_storage],
                category=category,
                title=title,
                photo_date=photo_date,
                photographer=str(request.form.get("photographer") or "").strip(),
                uploaded_by=user["username"],
                orientation="landscape",
                per_file_meta={file_storage.filename: meta},
            )
            total_added += len(added)
            group = groups.setdefault(code, {"project_code": code, "project_name": manager.get_project(code).get("project_name", code), "count": 0})
            group["count"] += len(added)
        sync_cloud_preview_async()
        return jsonify({"ok": True, "added_count": total_added, "project_count": len(groups), "groups": list(groups.values())})
    except (ValueError, FileNotFoundError, json.JSONDecodeError) as exc:
        return json_error(str(exc), 400)
    except Exception as exc:
        return json_error(str(exc), 500)


@app.route("/api/upload-auto-match", methods=["POST"])
def api_upload_auto_match():
    user, error = login_required_json()
    if error:
        return error
    files = request.files.getlist("files")
    if not files:
        single = request.files.get("file")
        files = [single] if single else []
    if not files:
        return json_error("请选择要上传的 JPG/PNG 图片")
    try:
        files = validate_upload_files(files)
        photo_date = str(request.form.get("photo_date") or "").strip()
        if not photo_date:
            return json_error("请填写照片日期", 400)
        matched = {}
        unmatched = []
        for file_storage in files:
            project = match_project_by_filename(file_storage.filename)
            if not project:
                unmatched.append(file_storage.filename)
                continue
            code = project.get("project_code")
            matched.setdefault(code, {"project": project, "files": []})["files"].append(file_storage)

        matched_count = sum(len(item["files"]) for item in matched.values())
        if not matched_count:
            return json_error("没有照片匹配到单元。请把单元编码或单元名称放到照片文件名中。")
        limit_response = trial_upload_limit_response(matched_count)
        if limit_response:
            return limit_response

        groups = []
        total_added = 0
        for code, item in matched.items():
            for file_storage in item["files"]:
                # 逐张照片从文件名解析题名/日期（表单没填时）
                f_title, f_date = parse_photo_name_parts(file_storage.filename)
                per_date = photo_date or f_date
                if not per_date:
                    try:
                        file_storage.stream.seek(0)
                        per_date = photo_exif_date(file_storage.stream)
                        file_storage.stream.seek(0)
                    except Exception:
                        pass
                per_file_meta = {}
                meta = _watermark_meta_for_upload(file_storage)
                if meta:
                    if meta.get("title"):
                        f_title = meta["title"]
                    if not per_date and meta.get("photo_date"):
                        per_date = meta["photo_date"]
                    per_file_meta[file_storage.filename] = meta
                added = manager.add_photos(
                    code,
                    [file_storage],
                    request.form.get("category", "construction"),
                    f_title,
                    per_date or "",
                    request.form.get("photographer", ""),
                    request.form.get("description", ""),
                    uploaded_by=user["username"],
                    orientation=request.form.get("orientation", "landscape"),
                    process_name=request.form.get("process_name", ""),
                    process_code=request.form.get("process_code", ""),
                    per_file_meta=per_file_meta or None,
                )
                total_added += len(added)
            groups.append({
                "project_code": code,
                "project_name": item["project"].get("project_name") or code,
                "count": len(item["files"]),
                "files": [file_storage.filename for file_storage in item["files"]],
            })
        return jsonify({
            "ok": True,
            "added_count": total_added,
            "project_count": len(groups),
            "groups": groups,
            "unmatched": unmatched,
        })
    except Exception as exc:
        return json_error(str(exc))


@app.route("/api/photos/<path:project_code>")
def api_photos(project_code):
    try:
        # 每次进入单元时安全迁移历史工序归属和旧版带单元前缀编号。
        # 只调整编号和文件名，不会删除、压缩或改动照片内容与说明。
        manager.repair_legacy_process_photo_scopes(project_code)
        project = manager.get_project(project_code)
        return jsonify({"ok": True, "project": project, "photos": manager.get_photos(project_code)})
    except Exception as exc:
        return json_error(str(exc), 404)


@app.route("/api/photos/<path:project_code>/processes", methods=["POST"])
def api_add_process(project_code):
    """给单元添加工序，并切换为带单元编码前缀的两级照片编号。"""
    user, error = login_required_json()
    if error:
        return error
    payload = request.get_json(silent=True) or request.form
    name = str(payload.get("name") or "").strip()
    if not name:
        return json_error("工序名称不能为空", 400)
    try:
        with manager._project_write_lock(project_code):
            data = manager.get_project(project_code)
            processes = data.get("processes") or []
            if name in processes:
                return json_error(f"工序「{name}」已存在", 400)
            processes.append(name)
            data["processes"] = processes
            manager._renumber_after_change(project_code, data)
        return jsonify({"ok": True, "processes": data["processes"], "photos": manager.get_photos(project_code)})
    except Exception as exc:
        return json_error(str(exc), 500)



@app.route("/api/photos/<path:project_code>/processes/<path:process_name>", methods=["PATCH"])
def api_rename_process(project_code, process_name):
    """重命名工序；保留原顺序/GY 编码，并同步该工序下全部照片。"""
    user, error = login_required_json()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    new_name = str(data.get("name") or "").strip()
    try:
        project = manager.rename_process(project_code, process_name, new_name)
        sync_cloud_preview_async()
        return jsonify({
            "ok": True,
            "processes": project.get("processes") or [],
            "photos": manager.get_photos(project_code),
        })
    except ValueError as exc:
        return json_error(str(exc))
    except Exception as exc:
        return json_error(str(exc), 500)


@app.route("/api/photos/<path:project_code>/processes/<path:process_name>", methods=["DELETE"])
def api_delete_process(project_code, process_name):
    """删除空工序；自动清理文件已不存在、但仍残留在 metadata 中的照片记录。"""
    user, error = login_required_json()
    if error:
        return error
    try:
        data, stale_removed = manager.delete_process(project_code, process_name)
        return jsonify({
            "ok": True,
            "processes": data["processes"],
            "photos": manager.get_photos(project_code),
            "stale_removed": stale_removed,
        })
    except LookupError as exc:
        return json_error(str(exc), 404)
    except ValueError as exc:
        return json_error(str(exc), 400)
    except Exception as exc:
        return json_error(str(exc), 500)



@app.route("/api/photos/<path:project_code>/<photo_id>/move", methods=["POST"])
def api_move_photo(project_code, photo_id):
    """跨单元或同一单元工序间移动照片；保留永久 UUID、题名、日期、原图备份和拍摄信息。"""
    user, error = login_required_json()
    if error:
        return error
    data = request.get_json(silent=True) or {}
    target_project_code = str(data.get("target_project_code") or "").strip()
    if not target_project_code:
        return json_error("请选择目标单元")
    try:
        photo = manager.move_photo(
            project_code,
            photo_id,
            target_project_code,
            category=str(data.get("category") or ""),
            target_process_name=str(data.get("target_process_name") or ""),
        )
        sync_cloud_preview_async()
        return jsonify({
            "ok": True,
            "photo": photo,
            "source_project_code": project_code,
            "target_project_code": target_project_code,
        })
    except ValueError as exc:
        return json_error(str(exc))
    except Exception as exc:
        return json_error(str(exc), 500)


@app.route("/api/photos/<path:project_code>/<photo_id>", methods=["PATCH"])
def api_update_photo(project_code, photo_id):
    user, error = login_required_json()
    if error:
        return error
    data = request.get_json(silent=True) or request.form
    try:
        photo_date = str(data.get("photo_date") or "").strip()
        archive_payload = data.get("archive") if isinstance(data.get("archive"), dict) else None
        if not photo_date and archive_payload is None:
            return json_error("请填写照片日期", 400)
        if not photo_date and archive_payload is not None:
            photo_date = str(((archive_payload.get("times") or {}).get("confirmed_capture")) or "").strip()
        updates = {
            "photo_uuid": str(data.get("photo_uuid") or "").strip(),
            "title": data.get("title", ""),
            "photo_date": photo_date,
            "photographer": data.get("photographer", ""),
            "description": data.get("description", ""),
            "process_name": data.get("process_name", ""),
            "process_code": data.get("process_code", ""),
        }
        if archive_payload is not None:
            updates["archive"] = archive_payload
        if isinstance(data.get("spatial"), dict):
            updates["spatial"] = data.get("spatial")
        # 编辑题名、日期等普通信息时，不得把已识别的竖图方向重置为横图。
        # 老客户端可能不发送 orientation / rotation，因此仅在明确提供时更新。
        if "orientation" in data:
            updates["orientation"] = data.get("orientation")
        if "rotation" in data:
            updates["rotation"] = data.get("rotation")
        photo = manager.update_photo(project_code, photo_id, **updates)
        return jsonify({"ok": True, "photo": photo, "photos": manager.get_photos(project_code)})
    except Exception as exc:
        return json_error(str(exc), 404)


@app.route("/api/photos/<path:project_code>/renumber", methods=["POST"])
def api_renumber_photos(project_code):
    user, error = login_required_json()
    if error:
        return error
    try:
        with manager._project_write_lock(project_code):
            data = manager.get_project(project_code)
            payload = request.get_json(silent=True) or request.form
            category = str(payload.get("category") or "").strip()
            categories = [manager._normalize_category(category)] if category else list(PHOTO_CATEGORIES)
            for item in categories:
                manager._renumber_category(project_code, data, item)
            manager._write_metadata(data["project_code"], data)
        return jsonify({"ok": True, "photos": manager.get_photos(project_code)})
    except Exception as exc:
        return json_error(str(exc), 404)


@app.route("/api/photos/<path:project_code>/auto-sort-piles", methods=["POST"])
def api_auto_sort_piles(project_code):
    user, error = login_required_json()
    if error:
        return error
    try:
        manager.auto_sort_piles(project_code)
        photos = manager.get_photos(project_code)
        unmatched = [
            {
                "id": str(p.get("id") or ""),
                "title": str(p.get("title") or p.get("original_name") or p.get("filename") or ""),
            }
            for p in photos
            if photo_pile_number(p) is None
        ]
        return jsonify({"ok": True, "photos": photos, "unmatched": unmatched})
    except Exception as exc:
        return json_error(str(exc), 400)


@app.route("/api/auto-sort-piles-all", methods=["POST"])
def api_auto_sort_piles_all():
    """刷新时调用：全部灌注桩单元按桩号连体+施工完成时间自动归位并重新编号。"""
    user, error = login_required_json()
    if error:
        return error
    try:
        projects = manager.list_projects()
        sorted_units = 0
        photo_count = 0
        unmatched = {}
        for project in projects:
            code = project.get("project_code")
            if not code:
                continue
            with manager._project_write_lock(code):
                data = manager.get_project(code)
                if not is_pile_unit(data):
                    continue
                manager._auto_sort_piles_locked(code, data)
            sorted_units += 1
            photo_count += len(data.get("photos") or [])
            bad = [
                str(p.get("title") or p.get("id") or "")
                for p in data.get("photos", [])
                if photo_pile_number(p) is None
            ]
            if bad:
                unmatched[str(code)] = bad
        manager.invalidate_projects_cache()
        return jsonify({
            "ok": True,
            "sorted_units": sorted_units,
            "photo_count": photo_count,
            "unmatched": unmatched,
        })
    except Exception as exc:
        return json_error(str(exc), 500)


@app.route("/api/renumber-all", methods=["POST"])
def api_renumber_all():
    user, error = login_required_json()
    if error:
        return error
    try:
        projects = manager.list_projects()
        renumbered = 0
        for project in projects:
            code = project.get("project_code")
            if not code:
                continue
            with manager._project_write_lock(code):
                data = manager.get_project(code)
                if is_pile_unit(data):
                    # 灌注桩单元：先按桩号连体+施工完成时间排序，再编号（整体重排一次完成）
                    manager._auto_sort_piles_locked(code, data)
                else:
                    for category in PHOTO_CATEGORIES:
                        manager._renumber_category(code, data, category)
                manager._write_metadata(code, data)
                renumbered += len(data.get("photos") or [])
        manager.invalidate_projects_cache()
        return jsonify({
            "ok": True,
            "renumbered": renumbered,
            "project_count": len(projects),
            "projects": manager.list_projects(),
        })
    except Exception as exc:
        return json_error(str(exc), 500)


@app.route("/api/photos/<path:project_code>/copy-construction-to-supervision", methods=["POST"])
def api_copy_construction_to_supervision(project_code):
    user, error = login_required_json()
    if error:
        return error
    payload = request.get_json(silent=True) or request.form
    try:
        added = manager.copy_construction_to_supervision(
            project_code,
            process_name=payload.get("process_name", ""),
            process_code=payload.get("process_code", ""),
        )
        return jsonify({"ok": True, "added": added, "photos": manager.get_photos(project_code)})
    except Exception as exc:
        return json_error(str(exc), 400)


@app.route("/api/photos/<path:project_code>/reorder", methods=["POST"])
def api_reorder_photo(project_code):
    user, error = login_required_json()
    if error:
        return error
    payload = request.get_json(silent=True) or request.form
    try:
        manager.reorder_photo(
            project_code,
            payload.get("photo_id", ""),
            direction=payload.get("direction", "up"),
            category=payload.get("category", ""),
        )
        return jsonify({"ok": True, "photos": manager.get_photos(project_code)})
    except Exception as exc:
        return json_error(str(exc), 404)


@app.route("/api/photos/<path:project_code>/reorder-list", methods=["POST"])
def api_reorder_photos(project_code):
    user, error = login_required_json()
    if error:
        return error
    payload = request.get_json(silent=True) or request.form
    try:
        ordered_ids = payload.get("ordered_ids", [])
        if isinstance(ordered_ids, str):
            ordered_ids = [item.strip() for item in ordered_ids.split(",") if item.strip()]
        manager.reorder_photos(project_code, ordered_ids, category=payload.get("category", ""), renumber=payload.get("renumber") is True)
        return jsonify({"ok": True, "photos": manager.get_photos(project_code)})
    except Exception as exc:
        return json_error(str(exc), 404)


def _media_access_error():
    """原图、缩略图、永久原图都要有登录会话。未设局域网口令时非本机再拒绝一次。"""
    _user, error = login_required_json()
    if error:
        return error
    if _non_local_without_lan_password():
        return json_error("局域网尚未设置访问口令，请先在运行软件的电脑上完成设置", 401)
    return None


def _safe_media_name(filename):
    """取文件名基名并拒绝路径分隔符，保留中文等非 ASCII 字符。

    secure_filename 会把中文全变成下划线，导致中文编号照片 404，
    这里只做防路径遍历的最小处理（send_from_directory 内部还会再校验一次）。

    Windows 上 pathlib 会把反斜杠当成目录分隔符，``..\\secret.jpg`` 会先被剥成
    secret.jpg，后面的检查就拦不住。原始字符串里只要出现反斜杠，一律拒绝。
    """
    raw = str(filename or "")
    if "\\" in raw:
        return ""
    name = Path(raw).name
    if name in {"", ".", ".."} or "/" in name or "\\" in name:
        return ""
    return name


@app.route("/photos/<path:project_code>/<filename>")
def photo_file(project_code, filename):
    safe_name = _safe_media_name(filename)
    if not safe_name:
        return "not found", 404
    denied = _media_access_error()
    if denied:
        return denied
    resp = send_from_directory(manager._photos_dir(project_code), safe_name)
    if safe_name.endswith(".webp"):
        resp.mimetype = "image/webp"
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/thumbs/<path:project_code>/<filename>")
def thumb_file(project_code, filename):
    safe_name = _safe_media_name(filename)
    if not safe_name:
        return "not found", 404
    denied = _media_access_error()
    if denied:
        return denied
    if not safe_name.startswith(manager.THUMB_SUFFIX):
        safe_name = manager._thumb_filename(safe_name)
    # 即使缩略图已经存在，也必须核对源文件签名；SY001 等显示编号会被复用。
    if not manager._ensure_thumbnail(project_code, safe_name):
        return "not found", 404
    thumb_path = manager._photos_dir(project_code) / safe_name
    if not thumb_path.is_file():
        return "not found", 404
    resp = send_from_directory(manager._photos_dir(project_code), safe_name)
    resp.mimetype = "image/webp"
    # _photo_item 会给正常图库 URL 带源文件版本号，只有这种 URL 才可 immutable。
    # 兼容旧页面/最近上传等无版本 URL 时必须重新验证，不能把复用编号缓存一年。
    if str(request.args.get("v") or "").strip():
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    else:
        resp.headers["Cache-Control"] = "no-cache, max-age=0, must-revalidate"
    return resp


@app.route("/assets/<path:filename>")
def asset_file(filename):
    safe_name = secure_filename(filename)
    asset_dir = BASE_DIR / "assets"
    asset_path = asset_dir / safe_name
    if not safe_name or not asset_path.is_file():
        return "not found", 404
    use_gzip = "gzip" in request.headers.get("Accept-Encoding", "").lower()
    gzip_path = asset_dir / f"{safe_name}.gz"
    response = send_file(gzip_path if use_gzip and gzip_path.is_file() else asset_path, conditional=True)
    if safe_name.endswith(".css"):
        response.mimetype = "text/css"
    elif safe_name.endswith(".js"):
        response.mimetype = "application/javascript"
    if use_gzip and gzip_path.is_file():
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Vary"] = "Accept-Encoding"
    if re.search(r"-A\d{8}-\d+\.\d+\.(?:css|js)$", safe_name):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    else:
        response.headers["Cache-Control"] = "public, max-age=86400"
    return response


def ordered_unique_codes(*raw_values):
    """把逗号分隔的单元编码按“出现顺序”去重展开。

    批量打印必须严格跟随客户勾选顺序出页；用 set/sorted 会把顺序变成按编码
    字母排序，导致打印册错页。多个入参按先后拼接后统一去重。
    """
    seen = set()
    ordered = []
    for raw in raw_values:
        for item in str(raw or "").split(","):
            code = item.strip()
            if code and code not in seen:
                seen.add(code)
                ordered.append(code)
    return ordered


@app.route("/print/<category>/batch")
def print_album_category_batch(category):
    try:
        locked = expired_license_response("打印")
        if locked:
            return locked
        restricted = batch_print_permission_response()
        if restricted:
            return restricted
        category = manager._normalize_category(category)
        raw_codes = request.args.get("codes", "")
        codes = [code.strip() for code in raw_codes.split(",") if code.strip()]
        mode = str(request.args.get("mode") or "print").strip().lower()
        layout = print_layout_from_request()
        page_size = print_page_size_from_request()
        print_settings = print_settings_from_request()
        photo_width_mm = float(print_settings["print_photo_width_cm"]) * 10
        photo_height_mm = float(print_settings["print_photo_height_cm"]) * 10
        raw_units = request.args.get("units", "")
        raw_processes = request.args.get("processes", "")
        # 保持用户勾选顺序：这里必须用保序去重，不能用 set/sorted，
        # 否则打印册的页序会变成按编码字母排序，和客户的选择顺序不一致（错页）。
        unit_codes = ordered_unique_codes(raw_units)
        process_codes = ordered_unique_codes(raw_processes)
        unit_code_set = set(unit_codes)
        process_code_set = set(process_codes)
        has_level_selection = bool(raw_units or raw_processes)
        if not codes:
            # 兼容新参数：单元编码从 units/processes 汇总，同样保持勾选顺序
            codes = ordered_unique_codes(raw_units, raw_processes)
        if not codes:
            return "请选择要打印的工程节点", 400
        # 单元照片与工序照片分别成册：各册内部按单元顺序排，页码各自连续
        unit_book = {"level": print_leaf_label() + "照片", "pages": []}
        process_book = {"level": "工序照片", "pages": []}
        last_print_groups = [
            {"level": print_leaf_label() + "照片", "items": []},
            {"level": "工序照片", "items": []},
        ]
        printed_leaf_labels = set()
        unit_leaf_labels = set()
        for code in codes[:300]:
            project = manager.get_project(code)
            project_photos = [
                photo for photo in manager.get_photos(code)
                if manager._normalize_category(photo.get("category")) == category
            ]
            if not project_photos:
                continue
            enriched = enrich_print_photos(project, project_photos, print_settings)
            unit_photos, process_photos = split_photos_by_level(project, enriched)
            want_unit = not has_level_selection or code in unit_code_set
            want_process = not has_level_selection or code in process_code_set
            if (want_unit and unit_photos) or (want_process and process_photos):
                printed_leaf_labels.add(print_leaf_label(project))
            name = project.get("project_name") or project.get("name") or code
            if want_unit and unit_photos:
                unit_leaf_labels.add(print_leaf_label(project))
                last_item = _last_print_item(project, unit_photos, category)
                if last_item:
                    last_print_groups[0]["items"].append(last_item)
                for page in layout_print_pages(unit_photos, layout, page_size, photo_width_mm, photo_height_mm, print_settings, unit_project=project):
                    unit_book["pages"].append({"unit_name": name, "items": page})
            if want_process and process_photos:
                last_item = _last_print_item(project, process_photos, category)
                if last_item:
                    last_print_groups[1]["items"].append(last_item)
                for page in layout_print_pages(process_photos, layout, page_size, photo_width_mm, photo_height_mm, print_settings, unit_project=project):
                    process_book["pages"].append({"unit_name": name, "items": page})
        unit_book["level"] = (next(iter(unit_leaf_labels)) if len(unit_leaf_labels) == 1 else "工程节点") + "照片"
        last_print_groups[0]["level"] = unit_book["level"]
        printed_leaf_label = next(iter(printed_leaf_labels)) if len(printed_leaf_labels) == 1 else "工程节点"
        project_groups = []
        if unit_book["pages"]:
            project_groups.append(unit_book)
        if process_book["pages"]:
            project_groups.append(process_book)
        assign_unique_print_page_numbers(project_groups)
        remember_last_print_job(
            [group for group in last_print_groups if group["items"]],
            mode,
        )
        project = {
            "project_code": f"{'批量导出PDF' if mode == 'pdf' else '批量打印'} {len(project_groups)} 册",
            "project_name": "、".join((item.get("level") or "全部影像") for item in project_groups[:3])
                + (" 等" if len(project_groups) > 3 else ""),
        }
        return render_template(
            "print.html",
            project=project,
            photos=[],
            project_groups=project_groups,
            category=category,
            leaf_label_override=printed_leaf_label,
            print_layout=layout,
            print_page_size=page_size,
            print_settings=print_settings,
            watermark_text=watermark_text_for_user(),
            category_label=f"{PHOTO_CATEGORY_LABELS.get(category, category)}{'批量导出PDF' if mode == 'pdf' else '批量打印'}",
        )
    except Exception as exc:
        return str(exc), 404


@app.route("/print/<category>/<path:project_code>")
def print_album_category(category, project_code):
    try:
        locked = expired_license_response("打印")
        if locked:
            return locked
        category = manager._normalize_category(category)
        project = manager.get_project(project_code)
        layout = print_layout_from_request()
        page_size = print_page_size_from_request()
        print_settings = print_settings_from_request()
        photo_width_mm = float(print_settings["print_photo_width_cm"]) * 10
        photo_height_mm = float(print_settings["print_photo_height_cm"]) * 10
        photos = [
            photo for photo in manager.get_photos(project_code)
            if manager._normalize_category(photo.get("category")) == category
        ]
        selected_ids = print_photo_ids_from_request()
        if selected_ids:
            photos = [photo for photo in photos if str(photo.get("id") or "") in selected_ids]
        photos = enrich_print_photos(project, photos, print_settings)
        unit_photos, process_photos = split_photos_by_level(project, photos)
        project_groups = []
        last_print_groups = []
        if process_photos:
            if unit_photos:
                project_groups.append({
                    "project_code": project.get("project_code") or project_code,
                    "project_name": project.get("project_name") or project.get("name") or "",
                    "level": print_leaf_label(project) + "照片",
                    "photos": unit_photos,
                    "pages": layout_print_pages(unit_photos, layout, page_size, photo_width_mm, photo_height_mm, print_settings, unit_project=project),
                })
                last_item = _last_print_item(project, unit_photos, category)
                if last_item:
                    last_print_groups.append({"level": print_leaf_label(project) + "照片", "items": [last_item]})
            project_groups.append({
                "project_code": project.get("project_code") or project_code,
                "project_name": project.get("project_name") or project.get("name") or "",
                "level": "工序照片",
                "photos": process_photos,
                "pages": layout_print_pages(process_photos, layout, page_size, photo_width_mm, photo_height_mm, print_settings, unit_project=project),
            })
            last_item = _last_print_item(project, process_photos, category)
            if last_item:
                last_print_groups.append({"level": "工序照片", "items": [last_item]})
        else:
            project_groups.append({
                "project_code": project.get("project_code") or project_code,
                "project_name": project.get("project_name") or project.get("name") or "",
                "level": "",
                "photos": photos,
                "pages": layout_print_pages(photos, layout, page_size, photo_width_mm, photo_height_mm, print_settings, unit_project=project),
            })
            last_item = _last_print_item(project, photos, category)
            if last_item:
                last_print_groups.append({"level": "全部影像", "items": [last_item]})
        assign_unique_print_page_numbers(project_groups)
        remember_last_print_job(last_print_groups)
        return render_template(
            "print.html",
            project=project,
            photos=photos,
            project_groups=project_groups,
            category=category,
            print_layout=layout,
            print_page_size=page_size,
            print_settings=print_settings,
            watermark_text=watermark_text_for_user(),
            category_label=PHOTO_CATEGORY_LABELS.get(category, category),
        )
    except Exception as exc:
        return str(exc), 404


@app.route("/print/last")
def print_last_album():
    """重放本工程上次打印时实际选中的照片，而非重新按当前照片列表全选。"""
    try:
        locked = expired_license_response("打印")
        if locked:
            return locked
        print_settings = print_settings_from_request()
        layout = print_layout_from_request()
        page_size = print_page_size_from_request()
        project_groups, job = restore_last_print_groups(print_settings)
        if not job:
            return "本工程还没有可重打的照片，请先完成一次打印预览", 404
        if not project_groups:
            return "上次打印的照片已被删除或当前工程不可用，无法重新打印", 404
        assign_unique_print_page_numbers(project_groups)
        saved_count = int(job.get("photo_count") or 0)
        available_count = sum(
            len(page.get("items") or [])
            for group in project_groups
            for page in group.get("pages") or []
        )
        project = {
            "project_code": "上次打印",
            "project_name": f"恢复上次选择的 {available_count} / {saved_count} 张照片",
        }
        return render_template(
            "print.html",
            project=project,
            photos=[],
            project_groups=project_groups,
            category="",
            category_label="上次打印照片",
            print_layout=layout,
            print_page_size=page_size,
            print_settings=print_settings,
            watermark_text=watermark_text_for_user(),
        )
    except Exception as exc:
        return str(exc), 404


@app.route("/print/<path:project_code>")
def print_album(project_code):
    try:
        locked = expired_license_response("打印")
        if locked:
            return locked
        project = manager.get_project(project_code)
        layout = print_layout_from_request()
        page_size = print_page_size_from_request()
        print_settings = print_settings_from_request()
        photo_width_mm = float(print_settings["print_photo_width_cm"]) * 10
        photo_height_mm = float(print_settings["print_photo_height_cm"]) * 10
        photos = manager.get_photos(project_code)
        selected_ids = print_photo_ids_from_request()
        if selected_ids:
            photos = [photo for photo in photos if str(photo.get("id") or "") in selected_ids]
        photos = enrich_print_photos(project, photos, print_settings)
        project_groups = [{
            "project_code": project.get("project_code") or project_code,
            "project_name": project.get("project_name") or project.get("name") or "",
            "pages": layout_print_pages(photos, layout, page_size, photo_width_mm, photo_height_mm, print_settings, unit_project=project),
        }]
        assign_unique_print_page_numbers(project_groups)
        last_item = _last_print_item(project, photos)
        if last_item:
            remember_last_print_job([{"level": "全部影像", "items": [last_item]}])
        return render_template("print.html", project=project, photos=photos, project_groups=project_groups, category="", category_label="全部影像", print_layout=layout, print_page_size=page_size, print_settings=print_settings, watermark_text=watermark_text_for_user())
    except Exception as exc:
        return str(exc), 404


@app.route("/api/export/photo-statistics.xlsx")
def export_photo_statistics_route():
    locked = expired_license_response("导出统计")
    if locked:
        return locked
    try:
        memory = export_photo_statistics_xlsx(request.args.get("codes", ""))
        project = current_engineering_project()
        name = manager._safe_code(project.get("project_name") or project.get("id") or "工程")
        return send_file(
            memory,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name=f"照片统计表_{name}_{datetime.now().strftime('%Y%m%d')}.xlsx",
        )
    except Exception as exc:
        return json_error(str(exc), 500)


@app.route("/api/export/<path:project_code>/zip")
def export_zip_route(project_code):
    locked = expired_license_response("导出")
    if locked:
        return locked
    memory = manager.export_zip(project_code)
    return send_file(
        memory,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"{manager._safe_code(project_code)}_album.zip",
    )


@app.route("/api/engineering-package/export")
def export_engineering_package_route():
    locked = expired_license_response("导出工程资料包")
    if locked:
        return locked
    memory = manager.export_engineering_package()
    project = current_engineering_project()
    name = manager._safe_code(project.get("project_name") or project.get("id") or "工程资料包")
    return send_file(
        memory,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"{name}_工程影像资料包.zip",
    )


@app.route("/api/engineering-package/import", methods=["POST"])
def import_engineering_package_route():
    user, error = login_required_json()
    if error:
        return error
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return json_error("请选择工程影像资料包 ZIP 文件")
    if Path(uploaded.filename).suffix.lower() != ".zip":
        return json_error("资料包只支持 .zip 文件")
    temp_path = ALBUMS_DIR / f"_package_import_{datetime.now().strftime('%Y%m%d%H%M%S%f')}.zip"
    try:
        uploaded.save(temp_path)
        result = manager.import_engineering_package(temp_path)
        return jsonify({"ok": True, "message": "工程影像资料包导入完成", "result": result, "projects": manager.list_projects()})
    except Exception as exc:
        return json_error(str(exc))
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)


@app.route("/api/delete-photo/<path:project_code>/<photo_id>", methods=["POST"])
def delete_photo(project_code, photo_id):
    try:
        _user, error = login_required_json()
        if error:
            return error
        payload = request.get_json(silent=True) or request.form
        ensure_engineering_delete_password(payload.get("safety_password", ""))
        category = manager._normalize_category(payload.get("category", "construction"))
        requested_uuid = str(payload.get("photo_uuid") or "").strip()
        delete_event = {}
        with manager._project_write_lock(project_code):
            data = manager.get_project(project_code)
            photos_dir = manager._photos_dir(project_code)
            kept = []
            deleted = False
            for photo in data.get("photos", []):
                photo_category = manager._normalize_category(photo.get("category"))
                matches = (str(photo.get("photo_uuid") or "") == requested_uuid) if requested_uuid else (photo.get("id") == photo_id)
                if matches and photo_category == category:
                    delete_event = {
                        "photo_uuid": str(photo.get("photo_uuid") or "").strip(),
                        "local_project_code": str(project_code or "").strip(),
                        "local_photo_id": str(photo.get("id") or photo_id).strip(),
                    }
                    target = photos_dir / photo.get("filename", "")
                    if target.exists():
                        target.unlink()
                    thumb_target = photos_dir / manager._thumb_filename(photo.get("filename", ""))
                    if thumb_target.exists():
                        thumb_target.unlink()
                    backup_name = str(photo.get("original_backup") or "")
                    if backup_name:
                        original_target = manager._original_path(project_code, backup_name)
                        if original_target.exists():
                            original_target.unlink()
                    deleted = True
                else:
                    kept.append(photo)
            data["photos"] = kept
            manager._write_metadata(project_code, data)
            manager._renumber_after_change(project_code, data)
        cloud_delete = {
            "ok": True,
            "queued": False,
            "code": "photo_uuid_missing" if deleted else "photo_not_found",
        }
        if deleted and delete_event.get("photo_uuid"):
            # 云端删除使用本地动作捕获的永久 UUID，绝不再用目录清单差异猜测。
            # 入队仅写本地同步状态；断网、登出或服务器故障都不回滚本地删除。
            try:
                engineering_project = current_engineering_project()
                cloud_delete = desktop_mobile_sync_service().enqueue_photo_delete(
                    delete_event["photo_uuid"],
                    delete_event["local_project_code"],
                    delete_event["local_photo_id"],
                    project_id=str(engineering_project.get("id") or DEFAULT_ENGINEERING_PROJECT_ID),
                    cloud_account_id=str(engineering_project.get("cloud_owner_id") or ""),
                )
            except Exception as exc:
                cloud_delete = {
                    "ok": False,
                    "queued": False,
                    "code": "delete_queue_failed",
                    "error": str(exc)[:300],
                }
        return jsonify({
            "ok": True,
            "deleted": deleted,
            "cloud_delete": cloud_delete,
            "photos": manager.get_photos(project_code),
        })
    except Exception as exc:
        return json_error(str(exc))


@app.route("/api/delete-project/<path:project_code>", methods=["POST"])
def delete_project(project_code):
    try:
        _user, error = login_required_json()
        if error:
            return error
        payload = request.get_json(silent=True) or request.form
        ensure_engineering_delete_password(payload.get("safety_password", ""))
        manager.get_project(project_code)
        project_dir = manager._project_dir(project_code).resolve()
        root = manager.root.resolve()
        if root not in project_dir.parents:
            return json_error("项目路径无效")
        if project_dir.exists():
            shutil.rmtree(project_dir)
        manager.invalidate_projects_cache()
        return jsonify({"ok": True})
    except Exception as exc:
        return json_error(str(exc))


@app.route("/api/delete-node", methods=["POST"])
def delete_node():
    try:
        _user, error = login_required_json()
        if error:
            return error
        payload = request.get_json(silent=True) or request.form
        ensure_engineering_delete_password(payload.get("safety_password", ""))
        node_type = str(payload.get("type") or "").strip()
        name = str(payload.get("name") or "").strip()
        code = str(payload.get("code") or "").strip()
        field_map = {
            "contract": ("合同工程名称", ""),
            "unitProject": ("单位工程名称", "单位工程编码"),
            "part": ("分部工程名称", "分部工程编码"),
        }
        if node_type not in field_map:
            return json_error("删除层级不正确")
        name_field, code_field = field_map[node_type]
        combined_field = {"unitProject": "单位工程名称及编码", "part": "分部工程名称及编码", "contract": ""}.get(node_type, "")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_dir = ALBUMS_DIR / f"_deleted_{node_type}_{stamp}"
        moved = 0

        def node_candidates(data):
            """从元数据里取该层级的名称/编码候选（兼容旧表只有“名称及编码”合并列的情况）。"""
            fields = data.get("source_fields") or {}
            names = {str(fields.get(name_field) or "").strip()}
            codes = set()
            if code_field:
                codes.add(str(fields.get(code_field) or "").strip())
            combined = str(fields.get(combined_field) or "").strip()
            if combined:
                lines = [line.strip() for line in combined.splitlines() if line.strip()]
                if lines:
                    names.add(lines[0])
                    if len(lines) >= 2:
                        codes.add(lines[1])
            return names, codes

        for project_dir in list(ALBUMS_DIR.iterdir()):
            if not project_dir.is_dir() or project_dir.name.startswith("_"):
                continue
            try:
                data = manager._read_metadata(project_dir.name)
            except Exception:
                continue
            if not project_matches_engineering(data):
                continue
            names, codes = node_candidates(data)
            same_name = name in names
            same_code = (not code_field or not code) or code in codes
            if same_name and same_code:
                backup_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(project_dir), str(backup_dir / project_dir.name))
                moved += 1
        manager.invalidate_projects_cache()
        return jsonify({"ok": True, "deleted": moved, "backup": str(backup_dir) if moved else "", "projects": manager.list_projects()})
    except Exception as exc:
        return json_error(str(exc))


@app.route("/api/delete-unit/<path:project_code>", methods=["POST"])
def delete_unit(project_code):
    """删除单个单元工程：按编码精确匹配，整个目录移入 _deleted_project_* 备份，不做任何编号重排。"""
    try:
        _user, error = login_required_json()
        if error:
            return error
        payload = request.get_json(silent=True) or request.form
        ensure_engineering_delete_password(payload.get("safety_password", ""))
        manager.get_project(project_code)
        project_dir = manager._project_dir(project_code).resolve()
        root = manager.root.resolve()
        if root not in project_dir.parents:
            return json_error("项目路径无效")
        data = manager._read_metadata(project_code)
        if not project_matches_engineering(data):
            return json_error("该项目不是工程影像项目，不能删除")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_dir = ALBUMS_DIR / f"_deleted_project_{stamp}"
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(project_dir), str(backup_dir / project_dir.name))
        manager.invalidate_projects_cache()
        return jsonify({"ok": True, "deleted": 1, "backup": str(backup_dir), "projects": manager.list_projects()})
    except Exception as exc:
        return json_error(str(exc))


if __name__ == "__main__":
    run_lan_server()
