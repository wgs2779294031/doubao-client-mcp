"""Configuration shared by install.py and the package. No third-party imports."""
import os


def background_desktop():
    mode = os.getenv("DOUBAO_DESKTOP", "interactive").strip().lower()
    if mode not in ("interactive", "background"):
        raise ValueError("DOUBAO_DESKTOP 仅支持 interactive 或 background，未连接客户端")
    return mode == "background"


def requires_verification():
    setting = os.getenv("DOUBAO_ISOLATED", "0").strip().lower()
    if setting not in {"0", "1", "false", "true", "off", "on", "yes", "no"}:
        raise ValueError("DOUBAO_ISOLATED 应为 0 或 1，未连接客户端")
    return background_desktop() or setting in {"1", "true", "yes", "on"}


def port_number(value=None):
    isolated = requires_verification()
    if value is None:
        default = 9444 if background_desktop() else 9333 if isolated else 9222
        value = os.environ.get("DOUBAO_CDP_PORT", default)
    if type(value) not in (str, int) or not str(value).isascii() or not str(value).isdecimal():
        raise ValueError("端口必须为十进制整数")
    port = int(value)
    if not 1 <= port <= 65535:
        raise ValueError("端口必须在 1 到 65535 之间")
    if port == 9222 and isolated:
        raise ValueError("已要求独立实例，禁止使用主端口 9222")
    return port
