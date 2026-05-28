"""统一日志配置。

设计目标：
- 文件 + 控制台双输出（文件方便闪退后看，控制台方便开发时看）
- 单文件 ``logs/gui.log``，append 模式；每次启动写一条 "=== START ===" 分隔
- 自动安装全局 excepthook：主线程 / 子线程 / asyncio / tkinter callback 的未处理异常都进日志
- 不依赖 PATH，日志目录用项目目录下的 ``logs/``，便于用户找
"""

from __future__ import annotations

import asyncio
import logging
import logging.handlers
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Optional


LOG_DIR_NAME = "logs"
LOG_FILE_NAME = "gui.log"

_already_initialized = False


def get_log_dir() -> Path:
    """日志目录：项目根目录下的 logs/。"""

    # 项目根目录 = 包目录的上一级
    project_root = Path(__file__).resolve().parent.parent
    log_dir = project_root / LOG_DIR_NAME
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


def get_log_path() -> Path:
    return get_log_dir() / LOG_FILE_NAME


def setup_logging(verbose: bool = False) -> logging.Logger:
    """配置 root logger：文件 + stderr 双输出，UTF-8 编码。

    安全地多次调用——只生效一次。
    """

    global _already_initialized
    root = logging.getLogger()
    if _already_initialized:
        return root

    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    # 清掉之前可能存在的 handlers，避免重复输出
    for h in list(root.handlers):
        root.removeHandler(h)

    fmt = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # 文件 handler：用 RotatingFileHandler 防止无限增长
    log_path = get_log_path()
    try:
        file_handler = logging.handlers.RotatingFileHandler(
            log_path,
            mode="a",
            maxBytes=2 * 1024 * 1024,  # 2MB
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)
    except Exception as exc:
        # 文件 handler 不能写就算了，至少保留控制台
        sys.stderr.write(f"[logger] cannot open log file {log_path}: {exc}\n")

    # 控制台 handler
    console_handler = logging.StreamHandler(stream=sys.stderr)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(fmt)
    root.addHandler(console_handler)

    # 写一条启动横幅
    sep = "=" * 70
    root.info(sep)
    root.info(
        "=== START === pid=%s python=%s platform=%s",
        os.getpid(),
        sys.version.split()[0],
        sys.platform,
    )
    root.info("=== 日志文件: %s", log_path)
    root.info(sep)

    _install_excepthooks(root)

    _already_initialized = True
    return root


def _install_excepthooks(logger: logging.Logger) -> None:
    """安装全局未处理异常处理器，确保任何路径的崩溃都被记录。"""

    # 主线程未处理异常
    def _sys_excepthook(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        logger.critical(
            "未处理的主线程异常: %s\n%s",
            exc_value,
            "".join(traceback.format_exception(exc_type, exc_value, exc_tb)),
        )

    sys.excepthook = _sys_excepthook

    # 子线程未处理异常（Python 3.8+）
    def _thread_excepthook(args) -> None:
        if args.exc_type is SystemExit:
            return
        logger.critical(
            "未处理的子线程异常 (thread=%s): %s\n%s",
            args.thread.name if args.thread else "?",
            args.exc_value,
            "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)),
        )

    if hasattr(threading, "excepthook"):
        threading.excepthook = _thread_excepthook  # type: ignore[assignment]

    # asyncio 未处理异常
    def _async_handler(loop, context) -> None:
        msg = context.get("exception") or context.get("message")
        logger.error("未处理的 asyncio 异常: %s (context=%s)", msg, context)

    # 不能在这里直接 set，因为 event loop 还没建。
    # GUI 模块自己在新建 loop 之后调用 loop.set_exception_handler(_async_handler)。
    setattr(sys, "_struct_ai_async_handler", _async_handler)


def get_async_exception_handler():
    """让外部代码取到 asyncio 异常处理器，再 set_exception_handler 到自己的 loop 上。"""

    return getattr(sys, "_struct_ai_async_handler", None)


def get_logger(name: str) -> logging.Logger:
    """方便子模块取 logger。"""

    return logging.getLogger(name)
