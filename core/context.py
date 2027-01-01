import json
import logging
import subprocess
import sys
from pathlib import Path
from dataclasses import dataclass, asdict, fields
from typing import List, Optional

logger = logging.getLogger(__name__)

WINDOWS_WARBAND_PATHS = [
    Path("C:/Program Files (x86)/Steam/steamapps/common/MountBlade Warband"),
    Path("C:/Program Files/Steam/steamapps/common/MountBlade Warband"),
    Path("C:/Program Files (x86)/Mount&Blade Warband"),
    Path("C:/Program Files/Mount&Blade Warband"),
    Path("C:/GOG Games/Mount & Blade Warband"),
    Path("D:/SteamLibrary/steamapps/common/MountBlade Warband"),
]

LINUX_WARBAND_PATHS = [
    Path.home() / "GOG Games/Mount Blade Warband/game",
    Path.home() / ".steam/steam/steamapps/common/MountBlade Warband",
    Path.home() / ".local/share/Steam/steamapps/common/MountBlade Warband",
    Path.home() / ".wine/drive_c/Program Files (x86)/Mount&Blade Warband",
]


def get_common_warband_paths(platform: Optional[str] = None) -> List[Path]:
    """按当前操作系统优先返回常见 Warband 安装目录列表。"""
    plat = sys.platform if platform is None else platform
    if plat.startswith("win"):
        return list(WINDOWS_WARBAND_PATHS) + list(LINUX_WARBAND_PATHS)
    return list(LINUX_WARBAND_PATHS) + list(WINDOWS_WARBAND_PATHS)


COMMON_WARBAND_PATHS = get_common_warband_paths()


def _find_git_dir_upward(start_path: Path) -> Optional[Path]:
    """仅从指定目录向上查找 .git（绝不回退到工具自身的 Path.cwd()）。"""
    cur = start_path.resolve()
    for candidate in (cur, *cur.parents):
        git_entry = candidate / ".git"
        if git_entry.exists():
            return git_entry
    return None


@dataclass
class ProjectConfig:
    project_name: str = "Warband Project"
    warband_root: Optional[str] = None
    module_dir: str = ""
    module_system_dir: Optional[str] = None
    source_mode: bool = False
    module_ini: str = "module.ini"
    build_command: str = "python3 build_module.py"
    launch_command: str = ""
    cartographer_command: str = ""
    openbrf_command: str = ""
    backup_dir: str = ".workspace/backups"


@dataclass
class DetectionReport:
    has_module_troops_py: bool = False
    has_module_items_py: bool = False
    has_module_parties_py: bool = False
    has_troops_txt: bool = False
    has_parties_txt: bool = False
    has_item_kinds1_txt: bool = False
    has_map_txt: bool = False
    has_module_ini: bool = False
    is_git: bool = False
    git_branch: str = ""
    git_dirty: bool = False

    @property
    def is_source_ready(self) -> bool:
        return self.has_module_troops_py and self.has_module_items_py

    @property
    def is_txt_ready(self) -> bool:
        return self.has_troops_txt and self.has_parties_txt and self.has_item_kinds1_txt

    def summary(self) -> str:
        mode = "Module System (源码模式)" if self.is_source_ready else ("TXT 编译兼容模式" if self.is_txt_ready else "数据不全")
        lines = [
            f"检测状态: {mode}",
            f"  - module_troops.py : {'✓' if self.has_module_troops_py else '✗'}",
            f"  - module_items.py  : {'✓' if self.has_module_items_py else '✗'}",
            f"  - module_parties.py: {'✓' if self.has_module_parties_py else '✗'}",
            f"  - troops.txt       : {'✓' if self.has_troops_txt else '✗'}",
            f"  - parties.txt      : {'✓' if self.has_parties_txt else '✗'}",
            f"  - item_kinds1.txt  : {'✓' if self.has_item_kinds1_txt else '✗'}",
            f"  - map.txt          : {'✓' if self.has_map_txt else '✗'}",
            f"  - module.ini       : {'✓' if self.has_module_ini else '✗'}",
            f"  - Git 仓库         : {'✓ (' + self.git_branch + (' dirty' if self.git_dirty else ' clean') + ')' if self.is_git else '✗'}",
        ]
        return "\n".join(lines)


class ProjectContext:
    def __init__(self, config: ProjectConfig):
        self.config = config
        self.module_path = Path(config.module_dir).resolve() if config.module_dir else Path.cwd()
        self.source_path = Path(config.module_system_dir).resolve() if config.module_system_dir else self.module_path
        self.backup_path = self.module_path / config.backup_dir
        self.report = self.detect_environment()

    @classmethod
    def auto_detect(
        cls,
        module_dir: str | Path,
        warband_root: Optional[str | Path] = None,
        source_dir: Optional[str | Path] = None,
    ) -> "ProjectContext":
        m_dir = Path(module_dir).resolve()

        # 查找 Warband 根目录
        wb_root = None
        if warband_root and Path(warband_root).exists():
            wb_root = str(Path(warband_root).resolve())
        else:
            if m_dir.parent.name.lower() == "modules":
                wb_root = str(m_dir.parent.parent)
            else:
                for candidate in get_common_warband_paths():
                    if candidate.exists():
                        wb_root = str(candidate)
                        break

        s_dir = str(Path(source_dir).resolve()) if source_dir else None

        # 默认启动指令（按平台区分原生 Windows vs Linux/Wine）
        launch_cmd = ""
        if wb_root:
            wb_path = Path(wb_root)
            if sys.platform.startswith("win"):
                exe_path = wb_path / "mb_warband.exe"
                launch_cmd = f'"{exe_path}" -module "{m_dir.name}"'
            else:
                sh_script = wb_path / "mb_warband.sh"
                game_sh = wb_path / "game" / "mb_warband.sh"
                if sh_script.exists():
                    launch_cmd = f'bash "{sh_script}"'
                elif game_sh.exists():
                    launch_cmd = f'bash "{game_sh}"'
                else:
                    launch_cmd = f'wine "{wb_path / "mb_warband.exe"}" -module "{m_dir.name}"'

        config = ProjectConfig(
            project_name=m_dir.name,
            warband_root=wb_root,
            module_dir=str(m_dir),
            module_system_dir=s_dir,
            launch_command=launch_cmd,
            backup_dir=".workspace/backups",
        )
        ctx = cls(config)
        ctx.config.source_mode = ctx.report.is_source_ready
        return ctx

    def detect_environment(self) -> DetectionReport:
        r = DetectionReport()
        m = self.module_path
        s = self.source_path

        r.has_module_troops_py = (s / "module_troops.py").exists() or (m / "module_troops.py").exists()
        r.has_module_items_py = (s / "module_items.py").exists() or (m / "module_items.py").exists()
        r.has_module_parties_py = (s / "module_parties.py").exists() or (m / "module_parties.py").exists()

        r.has_troops_txt = (m / "troops.txt").exists()
        r.has_parties_txt = (m / "parties.txt").exists()
        r.has_item_kinds1_txt = (m / "item_kinds1.txt").exists()
        r.has_map_txt = (m / "map.txt").exists()
        r.has_module_ini = (m / self.config.module_ini).exists()

        # Git 探测：仅在 Mod 或源码目录树向上查找，不再误探测工作区工具自身仓库
        git_dir = _find_git_dir_upward(m)
        if git_dir is None and s != m:
            git_dir = _find_git_dir_upward(s)

        if git_dir is not None:
            r.is_git = True
            try:
                branch = subprocess.check_output(
                    ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                    cwd=git_dir.parent,
                    text=True,
                    stderr=subprocess.DEVNULL,
                ).strip()
                r.git_branch = branch
                status = subprocess.check_output(
                    ["git", "status", "--porcelain"],
                    cwd=git_dir.parent,
                    text=True,
                    stderr=subprocess.DEVNULL,
                ).strip()
                r.git_dirty = len(status) > 0
            except (OSError, subprocess.SubprocessError) as exc:
                logger.debug("Git status detection failed in %s: %s", git_dir.parent, exc)
                r.git_branch = "unknown"

        return r

    def get_source_file(self, filename: str) -> Optional[Path]:
        """优先从源码目录寻找，其次从 module 目录寻找"""
        if self.source_path and (self.source_path / filename).exists():
            return self.source_path / filename
        if (self.module_path / filename).exists():
            return self.module_path / filename
        return None

    def get_compiled_file(self, filename: str) -> Optional[Path]:
        p = self.module_path / filename
        return p if p.exists() else None

    def save(self, filepath: Optional[Path] = None):
        target = filepath or (self.module_path / ".workspace_config.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            json.dump(asdict(self.config), f, indent=2, ensure_ascii=False)

    @classmethod
    def load(cls, filepath: Path) -> "ProjectContext":
        with open(filepath, "r", encoding="utf-8") as f:
            raw_data = json.load(f)
        valid_keys = {f.name for f in fields(ProjectConfig)}
        filtered = {k: v for k, v in raw_data.items() if k in valid_keys}
        ctx = cls(ProjectConfig(**filtered))
        ctx.config.source_mode = ctx.report.is_source_ready
        return ctx
