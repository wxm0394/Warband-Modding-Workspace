import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple


_VALID_RES_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")
_BRF_SECTIONS = {"mesh", "material", "texture", "body", "shader", "skeleton", "animation", "end"}


@dataclass
class BrfIndex:
    """只读 BRF 资源索引，用于 Linux 场景与建模体检（零外部依赖）"""
    declared_mod_resources: List[str] = field(default_factory=list)
    loaded_brf_files: List[str] = field(default_factory=list)
    missing_brf_files: List[str] = field(default_factory=list)
    invalid_brf_files: Dict[str, str] = field(default_factory=dict)  # brf_name -> reason
    meshes: Set[str] = field(default_factory=set)
    bodies: Set[str] = field(default_factory=set)
    materials: Set[str] = field(default_factory=set)
    textures: Set[str] = field(default_factory=set)
    mesh_to_brf: Dict[str, str] = field(default_factory=dict)
    body_to_brf: Dict[str, str] = field(default_factory=dict)
    available_dds: Set[str] = field(default_factory=set)  # lowercased filename stems


@dataclass
class SceneRecord:
    """scenes.txt 单条场景元数据"""
    id: str  # e.g., "scn_town_1_center"
    display_name: str
    flags: int = 0
    mesh_name: str = "none"
    body_name: str = "none"
    min_x: float = 0.0
    min_y: float = 0.0
    max_x: float = 100.0
    max_y: float = 100.0
    water_level: float = -100.0
    terrain_code: str = ""
    outer_terrain: str = "0"

    @property
    def bounds(self) -> Tuple[float, float, float, float]:
        return (self.min_x, self.min_y, self.max_x, self.max_y)


@dataclass
class ScenePropRecord:
    """scene_props.txt 单条场景物件定义"""
    id: str  # e.g., "spr_castle_tower"
    flags: int = 0
    mesh_name: str = "0"
    collision_body: str = "0"


def _read_len_str(data: bytes, off: int) -> Optional[Tuple[str, int]]:
    if off + 4 > len(data):
        return None
    (n,) = struct.unpack_from("<I", data, off)
    if n == 0 or n > 128 or off + 4 + n > len(data):
        return None
    raw = data[off + 4 : off + 4 + n]
    try:
        s = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    return s, off + 4 + n


def _find_section_offsets(data: bytes) -> List[Tuple[str, int, int]]:
    """
    在 BRF 字节流中定位合法的节头（length-prefixed ASCII 节名: mesh/body/material/texture/shader/skeleton/animation/end）。
    返回 [(section_name, header_offset, payload_offset), ...]。
    """
    hits: List[Tuple[str, int, int]] = []
    for sec in _BRF_SECTIONS:
        needle = struct.pack("<I", len(sec)) + sec.encode("ascii")
        start = 0
        while True:
            pos = data.find(needle, start)
            if pos == -1:
                break
            payload_off = pos + len(needle)
            if sec == "end":
                hits.append((sec, pos, payload_off))
            elif payload_off + 4 <= len(data):
                (cnt,) = struct.unpack_from("<i", data, payload_off)
                # 节后必须紧跟合理的条目数
                if 0 <= cnt <= 20_000:
                    hits.append((sec, pos, payload_off))
            start = pos + 1
    hits.sort(key=lambda t: t[1])
    return hits


def _extract_names_in_section(section_name: str, chunk: bytes) -> List[str]:
    """从单个 BRF 节切片中提取声明的资源名。"""
    if len(chunk) < 4:
        return []
    (count,) = struct.unpack_from("<i", chunk, 0)
    if count <= 0 or count > 20_000:
        return []

    names: List[str] = []
    off = 4

    # 1. 精确解析 texture 节: (len+name, flags:int32) * count
    if section_name == "texture":
        for _ in range(count):
            res = _read_len_str(chunk, off)
            if res is None:
                break
            name, off = res
            if off + 4 > len(chunk):
                break
            off += 4
            if _VALID_RES_NAME_RE.match(name):
                names.append(name)
        if names:
            return names

    # 2. 精确解析 material 节: name, flags(4), shader, diffuseA, diffuseB, bump, enviro, spec, rgb(12), coeff(4)
    if section_name == "material":
        ok_all = True
        temp: List[str] = []
        cur = 4
        for _ in range(count):
            r0 = _read_len_str(chunk, cur)
            if r0 is None:
                ok_all = False
                break
            mat_name, cur = r0
            if cur + 4 > len(chunk):
                ok_all = False
                break
            cur += 4  # flags
            for _s in range(5):  # shader, diffuseA, diffuseB, bump, enviro
                rs = _read_len_str(chunk, cur)
                if rs is None:
                    # 某些旧版本 material 可能是 4 个字符串，失败则退回通用扫描
                    ok_all = False
                    break
                _, cur = rs
            if not ok_all:
                break
            # 可选 spec 字符串
            rs_spec = _read_len_str(chunk, cur)
            if rs_spec is not None:
                _, cur = rs_spec
            if cur + 16 > len(chunk):
                ok_all = False
                break
            cur += 16  # spec_rgb(3f) + coeff(f)
            if _VALID_RES_NAME_RE.match(mat_name):
                temp.append(mat_name)
        if ok_all and temp:
            return temp

    # 3. 通用安全提取（用于 mesh / body 及变体版本）：首项必在 off=4，后续扫描合法长度前缀标识符
    first = _read_len_str(chunk, 4)
    if first is not None and _VALID_RES_NAME_RE.match(first[0]):
        names.append(first[0])
        scan_off = first[1]
    else:
        scan_off = 4

    # 若 count > 1，保守扫描长度在 [2, 64] 且匹配标识符规则的 length-prefixed 字符串
    if count > 1:
        pos = scan_off
        end_limit = len(chunk) - 4
        while pos < end_limit and len(names) < count * 4:
            (n,) = struct.unpack_from("<I", chunk, pos)
            if 2 <= n <= 64 and pos + 4 + n <= len(chunk):
                raw = chunk[pos + 4 : pos + 4 + n]
                if all(32 < b < 127 for b in raw):
                    cand = raw.decode("ascii")
                    if _VALID_RES_NAME_RE.match(cand) and cand not in _BRF_SECTIONS:
                        if section_name == "body":
                            # 碰撞体名通常以 bo_ 开头，或在紧凑测试格式中紧跟在计数后
                            if cand.startswith("bo_") or len(names) < count:
                                names.append(cand)
                        else:
                            names.append(cand)
                        pos += 4 + n
                        continue
            pos += 1

    # 去重保序
    seen: Set[str] = set()
    uniq: List[str] = []
    for nm in names:
        if nm not in seen:
            seen.add(nm)
            uniq.append(nm)
    return uniq


def parse_brf_file(brf_path: Path) -> Tuple[bool, str, Dict[str, List[str]]]:
    """
    只读解析单个 Warband .brf 文件，校验 `rfver ` 头部并提取各节资源名。
    返回 (is_valid, error_msg, {"mesh": [...], "body": [...], "material": [...], "texture": [...]}).
    """
    result: Dict[str, List[str]] = {"mesh": [], "body": [], "material": [], "texture": []}
    data = brf_path.read_bytes()
    if len(data) < 14:
        return False, "BRF 文件过小（不足 14 字节）", result

    hdr = _read_len_str(data, 0)
    if hdr is None or hdr[0] != "rfver ":
        return False, "缺少标准 Warband 'rfver ' 文件头（可能是损坏或旧版非战团 BRF）", result

    sections = _find_section_offsets(data)
    for idx, (sec_name, _hdr_off, payload_off) in enumerate(sections):
        if sec_name not in result:
            continue
        next_hdr = sections[idx + 1][1] if idx + 1 < len(sections) else len(data)
        chunk = data[payload_off:next_hdr]
        extracted = _extract_names_in_section(sec_name, chunk)
        result[sec_name].extend(extracted)

    return True, "", result


def index_mod_brfs(mod_dir: Path) -> BrfIndex:
    """
    读取 <mod_dir>/module.ini 中的 load_mod_resource，索引 <mod_dir>/Resource/*.brf
    与 <mod_dir>/Textures/*.dds（Linux 下大小写不敏感匹配）。
    """
    index = BrfIndex()
    ini_path = mod_dir / "module.ini"
    res_dir = mod_dir / "Resource"
    tex_dir = mod_dir / "Textures"

    # 索引本地 Textures/*.dds
    if tex_dir.exists():
        for f in tex_dir.iterdir():
            if f.is_file() and f.suffix.lower() == ".dds":
                index.available_dds.add(f.stem.lower())

    # 大小写不敏感建立 Resource/*.brf 映射
    brf_lookup: Dict[str, Path] = {}
    if res_dir.exists():
        for f in res_dir.iterdir():
            if f.is_file() and f.suffix.lower() == ".brf":
                brf_lookup[f.stem.lower()] = f

    if ini_path.exists():
        ini_text = ini_path.read_text(encoding="utf-8", errors="replace")
        for line in ini_text.splitlines():
            clean = line.split("#", 1)[0].strip()
            if not clean or "=" not in clean:
                continue
            k, v = [p.strip() for p in clean.split("=", 1)]
            if k.lower() == "load_mod_resource" and v:
                index.declared_mod_resources.append(v)

    for res_name in index.declared_mod_resources:
        brf_path = brf_lookup.get(res_name.lower())
        if brf_path is None:
            index.missing_brf_files.append(f"{res_name}.brf")
            continue

        ok, err, parsed = parse_brf_file(brf_path)
        if not ok:
            index.invalid_brf_files[brf_path.name] = err
            continue

        index.loaded_brf_files.append(brf_path.name)
        for m in parsed["mesh"]:
            index.meshes.add(m)
            index.mesh_to_brf.setdefault(m, brf_path.name)
        for b in parsed["body"]:
            index.bodies.add(b)
            index.body_to_brf.setdefault(b, brf_path.name)
        for mat in parsed["material"]:
            index.materials.add(mat)
        for tex in parsed["texture"]:
            index.textures.add(tex)

    return index


def parse_scenes_txt(file_path: Path) -> List[SceneRecord]:
    """解析 Warband scenes.txt 提取场景 ID、边界坐标、水面高度与地形代码。"""
    records: List[SceneRecord] = []
    if not file_path.exists():
        return records

    lines = [l.strip() for l in file_path.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    if not lines or not lines[0].startswith("scenesfile version"):
        return records

    idx = 2
    while idx < len(lines):
        line = lines[idx]
        if line.startswith("scn_"):
            parts = line.split()
            scn_id = parts[0]
            disp = parts[1].replace("_", " ") if len(parts) > 1 else scn_id
            flags = int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else 0
            mesh_name = parts[3] if len(parts) > 3 else "none"
            body_name = parts[4] if len(parts) > 4 else "none"
            try:
                min_x = float(parts[5]) if len(parts) > 5 else 0.0
                min_y = float(parts[6]) if len(parts) > 6 else 0.0
                max_x = float(parts[7]) if len(parts) > 7 else 100.0
                max_y = float(parts[8]) if len(parts) > 8 else 100.0
                water_level = float(parts[9]) if len(parts) > 9 else -100.0
            except ValueError:
                min_x, min_y, max_x, max_y, water_level = 0.0, 0.0, 100.0, 100.0, -100.0
            terrain_code = parts[10] if len(parts) > 10 else ""
            outer_terrain = lines[idx + 3] if idx + 3 < len(lines) and not lines[idx + 3].startswith("scn_") else "0"

            records.append(
                SceneRecord(
                    id=scn_id,
                    display_name=disp,
                    flags=flags,
                    mesh_name=mesh_name,
                    body_name=body_name,
                    min_x=min_x,
                    min_y=min_y,
                    max_x=max_x,
                    max_y=max_y,
                    water_level=water_level,
                    terrain_code=terrain_code,
                    outer_terrain=outer_terrain,
                )
            )
        idx += 1
    return records


def parse_scene_props_txt(file_path: Path) -> Dict[str, ScenePropRecord]:
    """解析 Warband scene_props.txt 提取 spr_id -> (mesh_name, collision_body, flags)。"""
    props: Dict[str, ScenePropRecord] = {}
    if not file_path.exists():
        return props

    lines = [l.strip() for l in file_path.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    if not lines or not lines[0].startswith("scene_propsfile version"):
        return props

    for line in lines[2:]:
        if line.startswith("spr_"):
            parts = line.split()
            spr_id = parts[0]
            try:
                flags = int(parts[1]) if len(parts) > 1 else 0
            except ValueError:
                flags = 0
            # 标准格式: spr_id flags hit_points mesh_name collision_body_name num_triggers
            mesh_name = parts[3] if len(parts) > 3 else "0"
            body_name = parts[4] if len(parts) > 4 else "0"
            props[spr_id] = ScenePropRecord(
                id=spr_id,
                flags=flags,
                mesh_name=mesh_name,
                collision_body=body_name,
            )
    return props
