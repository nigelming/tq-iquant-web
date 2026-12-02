import sys
import threading
from pathlib import Path
from typing import Optional

from core.config import load_config


class TDXConnectionError(Exception):
    pass


_tdx_lock = threading.Lock()
# 单例初始化专用锁：与 _tdx_lock 分开，避免「已持 _tdx_lock 的调用方再进
# get_tq()」时自锁死。tqcenter 非线程安全，initialize 必须串行。
_init_lock = threading.Lock()
_tq = None
_tq_initialized = False


def get_tdx_lock():
    return _tdx_lock


def _tdx_path() -> str:
    """从 config.yaml 读 tdx_path；缺失回退默认。"""
    cfg = load_config()
    p = cfg.get("tdx_path", "") or "D:\\zd_zyb"
    return p


def inject_tqcenter_path(tdx_path: str) -> bool:
    p = Path(tdx_path) / "PYPlugins"
    for sub in ("sys", "user"):
        candidate = p / sub
        if candidate.exists():
            s = str(candidate)
            if s not in sys.path:
                sys.path.append(s)
    return True


def _import_tq():
    """导入 tqcenter.tq；失败统一转成 TDXConnectionError（而非裸 ModuleNotFoundError）。

    裸 ModuleNotFoundError 不会被路由层识别，会冒泡成"服务器内部错误"，
    用户无法知道是通达信路径配置问题。
    """
    try:
        from tqcenter import tq
    except ModuleNotFoundError as e:
        raise TDXConnectionError(
            "无法加载 tqcenter（未在通达信目录的 PYPlugins 下找到 tqcenter.py）。"
            f"请检查配置中的通达信路径是否正确，当前路径：{_tdx_path()}"
        ) from e
    return tq


def get_tq():
    """获取 tqcenter.tq 单例，首次调用惰性 initialize 连接。

    连接标识用本文件路径（utils.py），唯一标识本进程。
    需通达信（回测版 new_tdx64）已启动并登录行情。
    """
    global _tq, _tq_initialized
    if _tq is not None and _tq_initialized:
        return _tq
    # 首次导入 + initialize 串行：两个线程并发进 initialize 会对同一 DLL 句柄
    # 重复初始化（tqcenter 非线程安全）。快路径在上面，正常调用无锁开销。
    with _init_lock:
        if _tq is None:
            inject_tqcenter_path(_tdx_path())
            _tq = _import_tq()
        if not _tq_initialized:
            try:
                _tq.initialize(__file__)
            except TDXConnectionError:
                raise
            except Exception as e:
                raise TDXConnectionError(
                    f"连接通达信失败，请确认通达信已启动并登录：{e}") from e
            _tq_initialized = True
    return _tq


def init_tq(tdx_path: str):
    """显式初始化（兼容旧接口）；tdx_path 用于注入 sys.path。"""
    global _tq, _tq_initialized
    inject_tqcenter_path(tdx_path)
    if _tq is None:
        _tq = _import_tq()
    try:
        _tq.initialize(__file__)
    except TDXConnectionError:
        raise
    except Exception as e:
        raise TDXConnectionError(f"连接通达信失败，请确认通达信已启动并登录：{e}") from e
    _tq_initialized = True


def close_tq():
    global _tq, _tq_initialized
    if _tq is not None:
        try:
            _tq.close()
        except Exception:
            pass
        _tq = None
        _tq_initialized = False


def reset_tq():
    """连接已死时重建单例：清全局标志 + 从 sys.modules 摘除 tqcenter 模块。

    通达信客户端重启后，进程内 tqcenter 的 DLL 连接会**静默死亡**（SDK 不抛
    异常，只返回空数据），get_tq() 快路径永远命中死单例——2026-11-24/25 两次
    hermes 14:20 信号被跳过且零日志的根因。唯一自愈路径是重建：必须同时把
    sys.modules 里的 tqcenter 摘掉，否则 `from tqcenter import tq` 拿到的仍是
    绑死旧 DLL 的同一模块对象，重新 initialize 无从谈起。

    刻意不调用 _tq.close()：死连接上的 close 可能挂起或刷打印，直接丢弃即可；
    下次 get_tq() 会重新导入模块并 initialize 建立新连接。
    """
    global _tq, _tq_initialized
    with _init_lock:
        _tq = None
        _tq_initialized = False
        for name in [n for n in sys.modules
                     if n == "tqcenter" or n.startswith("tqcenter.")]:
            sys.modules.pop(name, None)
