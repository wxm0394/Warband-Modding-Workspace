#!/usr/bin/env python3
"""
Warband Modding Workspace
统一战团 Mod 开发工作区主入口
"""
import os
import sys
from typing import MutableMapping, Optional, Sequence

# 确保项目根目录在 sys.path 中
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def configure_qt_opengl_env(
    argv: Optional[Sequence[str]] = None,
    environ: Optional[MutableMapping[str, str]] = None,
) -> bool:
    """
    仅在显式请求软件渲染（`WARBAND_FORCE_SOFTWARE_GL=1` 或 `--software-gl`）
    或无头测试环境（`QT_QPA_PLATFORM=offscreen`）时通过 `setdefault` 开启软件 OpenGL，
    默认保留桌面 GPU 硬件加速能力。
    返回是否启用了软件 OpenGL 环境变量。
    """
    env = os.environ if environ is None else environ
    args = sys.argv if argv is None else argv
    force_sw = (
        env.get("WARBAND_FORCE_SOFTWARE_GL", "").strip().lower() in ("1", "true", "yes", "on")
        or "--software-gl" in args
        or env.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
    )
    if force_sw:
        env.setdefault("QT_XCB_FORCE_SOFTWARE_OPENGL", "1")
        env.setdefault("LIBGL_ALWAYS_SOFTWARE", "1")
        env.setdefault("QT_QUICK_BACKEND", "software")
    return force_sw


if __name__ == "__main__":
    configure_qt_opengl_env()
    from apps.mod_launcher.workspace_window import main

    main()
