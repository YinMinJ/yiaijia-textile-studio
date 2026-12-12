# -*- coding: utf-8 -*-
"""启动器：负责依赖自检、端口选择、开浏览器、把错误留在窗口里。

双击「启动工作台.bat」走的就是这里。所有异常都写进 data/启动日志.txt，
窗口不会一闪就没。
"""
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
LOG = DATA / "启动日志.txt"

# 模块名 -> pip 包名
DEPS = [
    ("flask", "flask"),
    ("PIL", "pillow"),
    ("xlrd", "xlrd"),
    ("xlwt", "xlwt"),
    ("xlutils", "xlutils"),
    ("pypinyin", "pypinyin"),
    ("requests", "requests"),
    ("jieba", "jieba"),
    ("openpyxl", "openpyxl"),                 # 定价清单表 .xlsx
    ("numpy", "numpy"),                       # 详情页 OCR 的图像输入
    ("rapidocr_onnxruntime", "rapidocr_onnxruntime"),  # 详情页违禁词识别（离线）
    ("playwright", "playwright"),             # 找源头链接（用本机 Chrome）
]


def log(msg=""):
    """同时写到屏幕和日志文件。"""
    try:
        print(msg)
    except Exception:
        pass
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + str(msg) + "\n")
    except Exception:
        pass


def die(title, detail=""):
    """失败时把原因摊开，并停住窗口。"""
    log("")
    log("!" * 56)
    log("  启动失败：" + title)
    if detail:
        log(detail)
    log("  日志文件：%s" % LOG)
    log("!" * 56)
    try:
        input("\n按回车键关闭窗口…")
    except Exception:
        time.sleep(30)
    return 1


def ensure_deps():
    missing = [pkg for mod, pkg in DEPS if not _has(mod)]
    if not missing:
        return
    log("缺少依赖：%s，正在自动安装…" % "、".join(missing))
    cmd = [sys.executable, "-m", "pip", "install", "--quiet",
           "-i", "https://pypi.tuna.tsinghua.edu.cn/simple", *missing]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    still = [pkg for mod, pkg in DEPS if not _has(mod)]
    if still:
        raise RuntimeError(
            "以下依赖装不上：%s\n%s" % ("、".join(still),
                                  (r.stderr or r.stdout or "")[-800:])
        )
    log("依赖已装好。")


def _has(mod):
    try:
        __import__(mod)
        return True
    except Exception:
        return False


def port_free(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.25)
        return s.connect_ex(("127.0.0.1", port)) != 0


def pick_port(prefer=7799):
    if port_free(prefer):
        return prefer
    for p in range(prefer + 1, prefer + 21):
        if port_free(p):
            return p
    return prefer


def open_browser_later(port):
    """等服务真的能连上了再开浏览器，避免出现「无法访问」。"""
    if os.environ.get("WB_NO_BROWSER"):
        return
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                webbrowser.open("http://127.0.0.1:%d" % port)
                return
        except Exception:
            time.sleep(0.4)


def main():
    os.chdir(ROOT)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    log("=" * 56)
    log("  宜爱家 · 唯品会家纺工作台")
    log("  目录：%s" % ROOT)
    log("=" * 56)

    try:
        ensure_deps()
    except Exception as e:
        return die("运行库缺失", str(e))

    port = pick_port(7799)
    if port != 7799:
        log("7799 被别的程序占用了，改用 %d" % port)
    os.environ["WB_PORT"] = str(port)

    try:
        import app as wb
        from engine import db
        db.init_db()
    except Exception:
        return die("代码加载出错", traceback.format_exc())

    log("")
    log("  地址：http://127.0.0.1:%d" % port)
    log("  浏览器若没自动打开，手动复制上面的地址到浏览器")
    log("  这个窗口别关；关掉窗口 = 停止服务（数据都在）")
    log("=" * 56)
    log("")

    threading.Thread(target=open_browser_later, args=(port,), daemon=True).start()

    try:
        wb.app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
    except OSError as e:
        return die("端口启动失败（%s）" % port, str(e))
    except Exception:
        return die("服务异常退出", traceback.format_exc())
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
