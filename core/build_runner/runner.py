import getpass
import os
import re
import shlex
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Optional, Callable, Tuple, List
from core.context import ProjectContext

DEFAULT_BUILD_COMMAND = "python3 build_module.py"

_FILE_LINE_RE = re.compile(r'File "([^"]+)", line (\d+)(?:, in (.+))?')
_FATAL_ERROR_RE = re.compile(
    r"^(?:Traceback \(most recent call last\):|"
    r"(?:SyntaxError|IndentationError|TabError|NameError|ImportError|ModuleNotFoundError|"
    r"TypeError|ValueError|KeyError|IndexError|AttributeError|RuntimeError|OSError|ZeroDivisionError):|"
    r"ERROR:)"
)


class BuildRunner:
    """负责调用 Module System 编译、解析错误行号、管理测试存档和拉起游戏"""

    @classmethod
    def resolve_build_command(cls, ctx: ProjectContext) -> List[str]:
        """优先尊重用户自定义的 build_command；若为默认值且目录仅有 .sh/.bat，则自动探测。"""
        source_dir = ctx.source_path
        configured = (ctx.config.build_command or "").strip()

        if configured and (
            configured != DEFAULT_BUILD_COMMAND or (source_dir / "build_module.py").exists()
        ):
            return shlex.split(configured)

        if (source_dir / "build_module.sh").exists():
            return ["bash", str(source_dir / "build_module.sh")]
        if (source_dir / "build_module.py").exists():
            return ["python3", "build_module.py"]
        if (source_dir / "build_module.bat").exists():
            return ["wine", "cmd", "/c", "build_module.bat"]
        if configured:
            return shlex.split(configured)
        return ["python3", "build_module.py"]

    @classmethod
    def run_build(
        cls,
        ctx: ProjectContext,
        output_callback: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[bool, str, List[dict]]:
        """
        运行编译脚本，返回: (成功布尔值, 完整输出文本, 解析出的错误列表[{file, line, scope, message}])。
        即使 build_module.sh 未设置 `set -e` 而在报错后返回 0，只要检测到 Python Traceback / 异常即判为失败。
        """
        source_dir = ctx.source_path
        if not source_dir.exists():
            return False, f"源码目录不存在: {source_dir}", []

        cmd = cls.resolve_build_command(ctx)

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=source_dir,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except Exception as e:
            return False, f"启动编译进程失败: {e}", []

        output_lines: List[str] = []
        parsed_errors: List[dict] = []
        has_fatal_error = False
        cancelled = False

        assert proc.stdout is not None
        while True:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                msg = "\n[已取消编译进程]\n"
                output_lines.append(msg)
                if output_callback:
                    output_callback(msg)
                break

            line = proc.stdout.readline()
            if not line and proc.poll() is not None:
                break
            if line:
                output_lines.append(line)
                if output_callback:
                    output_callback(line)

                stripped = line.strip()
                m = _FILE_LINE_RE.search(stripped)
                if m:
                    parsed_errors.append(
                        {
                            "file": m.group(1),
                            "line": int(m.group(2)),
                            "scope": m.group(3) or "",
                            "message": "",
                        }
                    )
                elif _FATAL_ERROR_RE.match(stripped):
                    has_fatal_error = True
                    if not stripped.startswith("Traceback"):
                        if parsed_errors and not parsed_errors[-1]["message"]:
                            parsed_errors[-1]["message"] = stripped
                        else:
                            parsed_errors.append(
                                {
                                    "file": "<build>",
                                    "line": 0,
                                    "scope": "",
                                    "message": stripped,
                                }
                            )

        exit_code = proc.poll()
        full_output = "".join(output_lines)
        success = (exit_code == 0) and (not cancelled) and (not has_fatal_error) and (len(parsed_errors) == 0)
        return success, full_output, parsed_errors

    @classmethod
    def launch_game(cls, ctx: ProjectContext) -> Tuple[bool, str]:
        """拉起游戏进程"""
        cmd_str = ctx.config.launch_command
        if not cmd_str:
            return False, "未配置 launch_command，请在项目设置中指定启动命令。"

        try:
            subprocess.Popen(
                cmd_str,
                shell=True,
                cwd=ctx.config.warband_root or str(ctx.module_path),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=(os.name != "nt"),
            )
            return True, f"已执行启动命令: {cmd_str}"
        except Exception as e:
            return False, f"拉起游戏失败: {e}"

    @classmethod
    def prepare_clean_test_save(cls, ctx: ProjectContext, template_save_path: Path) -> Tuple[bool, str]:
        """为快速测试部署干净的测试存档模板"""
        try:
            username = os.environ.get("USER") or os.environ.get("USERNAME") or getpass.getuser()
        except Exception:
            username = "user"
        save_dirs = [
            Path.home() / f".mbwarband/Savegames/{ctx.module_path.name}",
            Path.home() / f".wine/drive_c/users/{username}/Documents/Mount&Blade Warband Savegames/{ctx.module_path.name}",
        ]
        target_dir = None
        for d in save_dirs:
            if d.parent.exists():
                target_dir = d
                break

        if not target_dir:
            target_dir = save_dirs[0]

        target_dir.mkdir(parents=True, exist_ok=True)
        dest_save = target_dir / "sg00.sav"
        try:
            shutil.copy2(template_save_path, dest_save)
            return True, f"已将测试存档就绪于: {dest_save}"
        except Exception as e:
            return False, f"部署测试存档失败: {e}"
