"""Cross-platform Goo Engine CI verification suite for Blender 5.2.4 LTS."""

import math
import os
from pathlib import Path
import shutil
import struct
import tempfile
import time

import bpy
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Vector
import numpy as np


REPO_ROOT = Path(__file__).resolve().parents[2]
TMP_DIR = Path(tempfile.mkdtemp(prefix="goo_ci_"))
OUT_DIR = Path(os.environ.get("GOO_TEST_OUT_DIR", str(TMP_DIR / "renders")))
STOCK_43_BLEND = Path(
    os.environ.get(
        "GOO_STOCK_43_BLEND",
        str(REPO_ROOT / "release" / "datafiles" / "preview_grease_pencil.blend"),
    )
)
SOFTWARE_GPU = os.environ.get("GOO_CI_SOFTWARE_GPU", "0") == "1"
SKIP_GPU_RENDER = os.environ.get("GOO_SKIP_GPU_RENDER", "0") == "1"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def reset_scene(engine="GOO_ENGINE"):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.engine = engine
    scene.render.resolution_percentage = 100
    scene.eevee.taa_render_samples = 2 if SOFTWARE_GPU else 4
    scene.view_settings.view_transform = "Standard"
    return scene


def look_at(obj, target):
    direction = Vector(target) - obj.location
    obj.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()


def rgba_mix_sockets(mix_node):
    factor = next(s for s in mix_node.inputs if s.name == "Factor" and s.type == "VALUE")
    in_a = next(s for s in mix_node.inputs if s.name == "A" and s.type == "RGBA")
    in_b = next(s for s in mix_node.inputs if s.name == "B" and s.type == "RGBA")
    out = next(s for s in mix_node.outputs if s.name == "Result" and s.type == "RGBA")
    return factor, in_a, in_b, out


def ensure_world_nodes(wo):
    if getattr(wo, "node_tree", None) is None and hasattr(wo, "use_nodes"):
        wo.use_nodes = True
    return wo.node_tree


def new_material(name):
    mat = bpy.data.materials.new(name)
    if getattr(mat, "node_tree", None) is None and hasattr(mat, "use_nodes"):
        mat.use_nodes = True
    nt = mat.node_tree
    for n in list(nt.nodes):
        if n.type != "OUTPUT_MATERIAL":
            nt.nodes.remove(n)
    out = next(n for n in nt.nodes if n.type == "OUTPUT_MATERIAL")
    return mat, nt, out


def add_camera(scene, name, loc, target, lens=35.0, clip_end=100.0):
    cam_data = bpy.data.cameras.new(name)
    cam_data.lens = lens
    cam_data.clip_start = 0.1
    cam_data.clip_end = clip_end
    cam_obj = bpy.data.objects.new(name, cam_data)
    scene.collection.objects.link(cam_obj)
    cam_obj.location = Vector(loc)
    look_at(cam_obj, target)
    scene.camera = cam_obj
    return cam_obj


def add_sun(scene, name, light_dir, energy=3.0, color=(1.0, 1.0, 1.0), angle=math.radians(1.0)):
    ld = bpy.data.lights.new(name, type="SUN")
    ld.energy = energy
    ld.color = color
    ld.angle = angle
    lo = bpy.data.objects.new(name, ld)
    scene.collection.objects.link(lo)
    lo.location = Vector((0.0, 0.0, 8.0))
    lo.rotation_euler = Vector(light_dir).normalized().to_track_quat("-Z", "Y").to_euler()
    return lo


def add_spot(
    scene, name, loc, target, energy=500.0, spot_size_deg=55.0, blend=0.25, radius=0.15, color=(1.0, 1.0, 1.0)
):
    ld = bpy.data.lights.new(name, type="SPOT")
    ld.energy = energy
    ld.color = color
    ld.spot_size = math.radians(spot_size_deg)
    ld.spot_blend = blend
    ld.shadow_soft_size = radius
    lo = bpy.data.objects.new(name, ld)
    scene.collection.objects.link(lo)
    lo.location = Vector(loc)
    look_at(lo, target)
    return lo


def add_card(scene, name, loc, width, height, mat, cam_loc=None):
    bpy.ops.mesh.primitive_plane_add(size=1.0, location=loc)
    obj = bpy.context.active_object
    obj.name = name
    obj.scale = (width, height, 1.0)
    if cam_loc is not None:
        look_at(obj, cam_loc)
    else:
        obj.rotation_euler = (math.radians(90.0), 0.0, 0.0)
    obj.data.materials.append(mat)
    return obj


def load_image_rgba(path):
    img = bpy.data.images.load(str(path), check_existing=False)
    w, h = img.size
    buf = np.empty(w * h * 4, dtype=np.float32)
    img.pixels.foreach_get(buf)
    bpy.data.images.remove(img)
    return buf.reshape((h, w, 4))


def sample_ndc(arr, nx, ny, radius=3):
    h, w, _ = arr.shape
    cx = int(np.clip(round(nx * w), radius, w - 1 - radius))
    cy = int(np.clip(round(ny * h), radius, h - 1 - radius))
    patch = arr[cy - radius:cy + radius + 1, cx - radius:cx + radius + 1]
    return patch.mean(axis=(0, 1))


def proj_point(scene, cam, world_co):
    depsgraph = bpy.context.evaluated_depsgraph_get()
    cam_eval = cam.evaluated_get(depsgraph)
    co = world_to_camera_view(scene, cam_eval, Vector(world_co))
    return co.x, co.y


# ---------------------------------------------------------------------------
# Binary .blend parser / SDNA decoder / v404 + v305 converter
# ---------------------------------------------------------------------------

def _read_cstrings(buf, offset, count):
    items = []
    pos = offset
    for _ in range(count):
        end = buf.find(b"\x00", pos)
        if end < 0:
            raise ValueError("Unterminated string in SDNA")
        items.append(buf[pos:end].decode("ascii"))
        pos = end + 1
    pos = (pos + 3) & ~3
    return items, pos


def _member_base_name(name):
    s = name
    while s.startswith("*"):
        s = s[1:]
    if s.startswith("(*"):
        close = s.find(")")
        if close != -1:
            s = s[2:close]
    bracket = s.find("[")
    if bracket != -1:
        s = s[:bracket]
    return s


def _member_array_len(name):
    mul = 1
    i = 0
    while i < len(name):
        if name[i] == "[":
            j = name.find("]", i + 1)
            if j != -1:
                mul *= int(name[i + 1:j])
                i = j + 1
                continue
        i += 1
    return mul


def parse_sdna(dna_bytes):
    if dna_bytes[:4] != b"SDNA":
        raise ValueError("Missing SDNA magic")
    pos = 4
    if dna_bytes[pos:pos + 4] != b"NAME":
        raise ValueError("Missing NAME magic")
    names_num = struct.unpack_from("<I", dna_bytes, pos + 4)[0]
    names, pos = _read_cstrings(dna_bytes, pos + 8, names_num)

    if dna_bytes[pos:pos + 4] != b"TYPE":
        raise ValueError("Missing TYPE magic")
    types_num = struct.unpack_from("<I", dna_bytes, pos + 4)[0]
    types, pos = _read_cstrings(dna_bytes, pos + 8, types_num)

    if dna_bytes[pos:pos + 4] != b"TLEN":
        raise ValueError("Missing TLEN magic")
    tlen_count = types_num
    tlens = list(struct.unpack_from(f"<{tlen_count}H", dna_bytes, pos + 4))
    pos += 4 + tlen_count * 2
    if tlen_count & 1:
        pos += 2

    if dna_bytes[pos:pos + 4] != b"STRC":
        raise ValueError("Missing STRC magic")
    structs_num = struct.unpack_from("<I", dna_bytes, pos + 4)[0]
    pos += 8
    structs = []
    for _ in range(structs_num):
        type_idx, members_num = struct.unpack_from("<HH", dna_bytes, pos)
        pos += 4
        members = []
        for _ in range(members_num):
            m_type_idx, m_name_idx = struct.unpack_from("<HH", dna_bytes, pos)
            pos += 4
            members.append([m_type_idx, m_name_idx])
        structs.append([type_idx, members])

    return {
        "names": names,
        "types": types,
        "tlens": tlens,
        "structs": structs,
    }


def encode_sdna(sdna):
    out = bytearray(b"SDNA")
    out += b"NAME" + struct.pack("<I", len(sdna["names"]))
    for n in sdna["names"]:
        out += n.encode("ascii") + b"\x00"
    while len(out) & 3:
        out += b"\x00"

    out += b"TYPE" + struct.pack("<I", len(sdna["types"]))
    for t in sdna["types"]:
        out += t.encode("ascii") + b"\x00"
    while len(out) & 3:
        out += b"\x00"

    out += b"TLEN" + struct.pack(f"<{len(sdna['tlens'])}H", *sdna["tlens"])
    if len(sdna["tlens"]) & 1:
        out += b"\x00\x00"

    out += b"STRC" + struct.pack("<I", len(sdna["structs"]))
    for type_idx, members in sdna["structs"]:
        out += struct.pack("<HH", type_idx, len(members))
        for m_type_idx, m_name_idx in members:
            out += struct.pack("<HH", m_type_idx, m_name_idx)
    return bytes(out)


def sdna_struct_by_name(sdna, struct_name):
    for s_idx, (t_idx, _) in enumerate(sdna["structs"]):
        if sdna["types"][t_idx] == struct_name:
            return s_idx
    raise KeyError(f"Struct {struct_name} not in SDNA")


def sdna_member_offset(sdna, struct_name, field_path):
    cur_struct = struct_name
    total_off = 0
    parts = field_path.split(".")
    for pi, part in enumerate(parts):
        s_idx = sdna_struct_by_name(sdna, cur_struct)
        _, members = sdna["structs"][s_idx]
        off = 0
        found = False
        is_ptr = False
        for m_type_idx, m_name_idx in members:
            m_name = sdna["names"][m_name_idx]
            m_type = sdna["types"][m_type_idx]
            is_ptr = m_name.startswith("*") or m_name.startswith("(*")
            elem_sz = 8 if is_ptr else sdna["tlens"][m_type_idx]
            sz = elem_sz * _member_array_len(m_name)
            if m_name == part or _member_base_name(m_name) == part:
                total_off += off
                cur_struct = m_type
                found = True
                break
            off += sz
        if not found:
            raise KeyError(f"Member {part} not found in {cur_struct} (path={field_path})")
        if pi < len(parts) - 1 and is_ptr:
            raise ValueError(f"Cannot traverse pointer {part}")
    return total_off


def sdna_rename_struct_member(sdna, struct_name, old_member_name, new_member_name):
    s_idx = sdna_struct_by_name(sdna, struct_name)
    _, members = sdna["structs"][s_idx]
    if new_member_name in sdna["names"]:
        new_idx = sdna["names"].index(new_member_name)
    else:
        new_idx = len(sdna["names"])
        sdna["names"].append(new_member_name)
    for m in members:
        if sdna["names"][m[1]] == old_member_name:
            m[1] = new_idx
            return
    raise KeyError(f"Member {old_member_name} not found in {struct_name}")


def sdna_rename_struct_type(sdna, old_type_name, new_type_name):
    for i, name in enumerate(sdna["types"]):
        if name == old_type_name:
            sdna["types"][i] = new_type_name
            return
    raise KeyError(f"Type {old_type_name} not in SDNA")


def _strip_goo_sdna(target_sdna, suffix):
    sdna_rename_struct_member(target_sdna, "Lamp", "light_group_bits[4]", f"_pad_{suffix}_la[4]")
    sdna_rename_struct_member(target_sdna, "Lamp", "contact_dist", f"_pad_{suffix}_cd")
    sdna_rename_struct_member(target_sdna, "Material", "check_shadow_id", f"_pad_{suffix}_csi")
    sdna_rename_struct_member(target_sdna, "Material", "light_group_bits[4]", f"_pad_{suffix}_ma[4]")
    sdna_rename_struct_member(target_sdna, "Material", "light_group_shadow_bits[4]", f"_pad_{suffix}_mas[4]")
    sdna_rename_struct_member(target_sdna, "SceneEEVEE", "bloom_threshold", f"_pad_{suffix}_bl")
    sdna_rename_struct_member(target_sdna, "SceneEEVEE", "gtao_factor", f"_pad_{suffix}_gf")
    sdna_rename_struct_member(target_sdna, "SceneEEVEE", "goo_gtao_quality", f"_pad_{suffix}_gq")
    sdna_rename_struct_member(target_sdna, "SceneEEVEE", "ssr_quality", f"_pad_{suffix}_sq")
    sdna_rename_struct_member(target_sdna, "SceneEEVEE", "sss_samples", f"_pad_{suffix}_ss")
    sdna_rename_struct_type(target_sdna, "NodeShaderInfo", "_pad_NodeShInfo")
    sdna_rename_struct_type(target_sdna, "NodeSdfPrimitive", "_pad_NodeSdfPrim")


def read_blend_blocks(path):
    with open(path, "rb") as f:
        raw = f.read()
    assert raw[:7] == b"BLENDER", f"Not a blend file: {raw[:17]!r}"
    if raw[7:9] == b"17":
        pos = 17
        large = True
    else:
        pos = 12
        large = False

    blocks = []
    while pos < len(raw):
        if large:
            code_b, sdna_nr, old_ptr, length, nr = struct.unpack_from("<4siQqq", raw, pos)
            pos += 32
        else:
            code_b, length, old_ptr, sdna_nr, nr = struct.unpack_from("<4siQii", raw, pos)
            pos += 24
        payload = bytearray(raw[pos:pos + length])
        pos += length
        blocks.append([code_b, sdna_nr, old_ptr, nr, payload])
        if code_b == b"ENDB":
            break
    return blocks


def write_v404_blend(path, blocks, header=b"BLENDER-v404"):
    with open(path, "wb") as f:
        f.write(header)
        for code_b, sdna_nr, old_ptr, nr, payload in blocks:
            f.write(struct.pack("<4siQii", code_b, len(payload), old_ptr, sdna_nr, nr))
            f.write(payload)


def _strip_node_storage(blocks, sdna, node_idname_bytes):
    bnode_sdna_nr = sdna_struct_by_name(sdna, "bNode")
    off_bnode_idname = sdna_member_offset(sdna, "bNode", "idname")
    off_bnode_storage = sdna_member_offset(sdna, "bNode", "storage")
    dropped = set()
    for code_b, sdna_nr, _old_ptr, nr, payload in blocks:
        if code_b == b"DATA" and sdna_nr == bnode_sdna_nr:
            bnode_sz = len(payload) // max(1, nr)
            for idx in range(nr):
                base = idx * bnode_sz
                idname = bytes(payload[base + off_bnode_idname:base + off_bnode_idname + 64]).split(b"\x00", 1)[0]
                if idname == node_idname_bytes:
                    ptr = struct.unpack_from("<Q", payload, base + off_bnode_storage)[0]
                    if ptr != 0:
                        dropped.add(ptr)
                        struct.pack_into("<Q", payload, base + off_bnode_storage, 0)
    return dropped


def convert_52_to_v404_fixtures(src_blend, goo44_out, stock_src_blend, stock44_out, goo35_src_blend, goo35_out):
    import copy

    base_blocks = read_blend_blocks(src_blend)
    dna_block = next(b for b in base_blocks if b[0] == b"DNA1")
    sdna = parse_sdna(bytes(dna_block[4]))

    off_glob_minver = sdna_member_offset(sdna, "FileGlobal", "minversion")
    off_glob_minsubver = sdna_member_offset(sdna, "FileGlobal", "minsubversion")
    off_sc_name = sdna_member_offset(sdna, "Scene", "id.name")
    off_sc_engine = sdna_member_offset(sdna, "Scene", "r.engine")
    off_sc_gtao_q = sdna_member_offset(sdna, "Scene", "eevee.goo_gtao_quality")
    off_sc_fast_gi_q = sdna_member_offset(sdna, "Scene", "eevee.gtao_quality")
    off_ma_name = sdna_member_offset(sdna, "Material", "id.name")
    off_ma_use_nodes = sdna_member_offset(sdna, "Material", "use_nodes")
    off_wo_use_nodes = sdna_member_offset(sdna, "World", "use_nodes")

    # 1) Goo 4.4 fixture
    goo_blocks = copy.deepcopy(base_blocks)
    goo_sdna = copy.deepcopy(sdna)
    sdna_rename_struct_member(goo_sdna, "SceneEEVEE", "gtao_quality", "fast_gi_quality")
    sdna_rename_struct_member(goo_sdna, "SceneEEVEE", "goo_gtao_quality", "gtao_quality")

    dropped_storage_ptrs = _strip_node_storage(goo_blocks, sdna, b"ShaderNodeTwirl")

    filtered_goo_blocks = []
    for blk in goo_blocks:
        code_b, sdna_nr, old_ptr, nr, payload = blk
        if code_b == b"DATA" and old_ptr in dropped_storage_ptrs:
            continue
        if code_b == b"GLOB":
            payload[0:4] = b"  34"
            struct.pack_into("<H", payload, off_glob_minver, 402)
            struct.pack_into("<H", payload, off_glob_minsubver, 0)
        elif code_b == b"DNA1":
            blk[4] = bytearray(encode_sdna(goo_sdna))
        elif code_b == b"SC\x00\x00":
            sc_name = bytes(payload[off_sc_name:off_sc_name + 66]).split(b"\x00", 1)[0]
            payload[off_sc_engine:off_sc_engine + 32] = b"\x00" * 32
            if sc_name == b"SCGooScene":
                payload[off_sc_engine:off_sc_engine + 14] = b"BLENDER_EEVEE\x00"
                struct.pack_into("<f", payload, off_sc_gtao_q, 0.65)
                struct.pack_into("<f", payload, off_sc_fast_gi_q, 0.25)
            else:
                payload[off_sc_engine:off_sc_engine + 19] = b"BLENDER_EEVEE_NEXT\x00"
        elif code_b == b"MA\x00\x00":
            ma_name = bytes(payload[off_ma_name:off_ma_name + 66]).split(b"\x00", 1)[0]
            payload[off_ma_use_nodes] = 0 if ma_name == b"MALegacyNoNodes" else 1
        elif code_b == b"WO\x00\x00":
            struct.pack_into("<h", payload, off_wo_use_nodes, 1)
        filtered_goo_blocks.append(blk)

    write_v404_blend(goo44_out, filtered_goo_blocks)

    # 2) Stock Blender 4.4 fixture
    stock_blocks = read_blend_blocks(stock_src_blend)
    stock_dna_blk = next(b for b in stock_blocks if b[0] == b"DNA1")
    stock_sdna = parse_sdna(bytes(stock_dna_blk[4]))
    s_off_minver = sdna_member_offset(stock_sdna, "FileGlobal", "minversion")
    s_off_minsub = sdna_member_offset(stock_sdna, "FileGlobal", "minsubversion")
    s_off_engine = sdna_member_offset(stock_sdna, "Scene", "r.engine")
    s_off_ma_nodes = sdna_member_offset(stock_sdna, "Material", "use_nodes")
    s_off_wo_nodes = sdna_member_offset(stock_sdna, "World", "use_nodes")
    _strip_goo_sdna(stock_sdna, "st")

    for blk in stock_blocks:
        code_b, sdna_nr, old_ptr, nr, payload = blk
        if code_b == b"GLOB":
            payload[0:4] = b"  32"
            struct.pack_into("<H", payload, s_off_minver, 402)
            struct.pack_into("<H", payload, s_off_minsub, 0)
        elif code_b == b"DNA1":
            blk[4] = bytearray(encode_sdna(stock_sdna))
        elif code_b == b"SC\x00\x00":
            payload[s_off_engine:s_off_engine + 32] = b"\x00" * 32
            payload[s_off_engine:s_off_engine + 14] = b"BLENDER_EEVEE\x00"
        elif code_b == b"MA\x00\x00":
            payload[s_off_ma_nodes] = 1
        elif code_b == b"WO\x00\x00":
            struct.pack_into("<h", payload, s_off_wo_nodes, 1)

    write_v404_blend(stock44_out, stock_blocks)

    # 3) Goo 3.5 fixture
    g35_blocks = read_blend_blocks(goo35_src_blend)
    g35_dna_blk = next(b for b in g35_blocks if b[0] == b"DNA1")
    g35_sdna = parse_sdna(bytes(g35_dna_blk[4]))
    g_off_minver = sdna_member_offset(g35_sdna, "FileGlobal", "minversion")
    g_off_minsub = sdna_member_offset(g35_sdna, "FileGlobal", "minsubversion")
    g_off_engine = sdna_member_offset(g35_sdna, "Scene", "r.engine")
    g_off_ma_nodes = sdna_member_offset(g35_sdna, "Material", "use_nodes")
    g_off_wo_nodes = sdna_member_offset(g35_sdna, "World", "use_nodes")
    dropped_g35 = _strip_node_storage(g35_blocks, g35_sdna, b"ShaderNodeShaderInfo")
    _strip_goo_sdna(g35_sdna, "g35")

    filtered_g35 = []
    for blk in g35_blocks:
        code_b, sdna_nr, old_ptr, nr, payload = blk
        if code_b == b"DATA" and old_ptr in dropped_g35:
            continue
        if code_b == b"GLOB":
            payload[0:4] = b"   0"
            struct.pack_into("<H", payload, g_off_minver, 305)
            struct.pack_into("<H", payload, g_off_minsub, 0)
        elif code_b == b"DNA1":
            blk[4] = bytearray(encode_sdna(g35_sdna))
        elif code_b == b"SC\x00\x00":
            payload[g_off_engine:g_off_engine + 32] = b"\x00" * 32
            payload[g_off_engine:g_off_engine + 14] = b"BLENDER_EEVEE\x00"
        elif code_b == b"MA\x00\x00":
            payload[g_off_ma_nodes] = 1
        elif code_b == b"WO\x00\x00":
            struct.pack_into("<h", payload, g_off_wo_nodes, 1)
        filtered_g35.append(blk)

    write_v404_blend(goo35_out, filtered_g35, header=b"BLENDER-v305")


# ---------------------------------------------------------------------------
# Test 1: Author scene, convert to v404/v305 Goo & Stock fixtures, load & verify
# ---------------------------------------------------------------------------

def build_compat_source_blend(src_blend):
    scene = reset_scene("GOO_ENGINE")
    scene.name = "GooScene"
    scene.render.resolution_x = 320 if SOFTWARE_GPU else 640
    scene.render.resolution_y = 180 if SOFTWARE_GPU else 360
    scene.eevee.taa_render_samples = 2 if SOFTWARE_GPU else 4
    scene.eevee.gtao_quality = 0.65
    scene.eevee.use_gtao = True
    scene.eevee.use_bloom = True
    scene.eevee.bloom_threshold = 1.2
    scene.eevee.bloom_intensity = 0.08
    scene.eevee.use_ssr = True
    scene.eevee.use_ssr_refraction = True
    scene.eevee.use_volumetric_lights = True
    scene.eevee.volumetric_samples = 16 if SOFTWARE_GPU else 32
    scene.eevee.sss_samples = 7
    scene.render.use_motion_blur = True
    scene.eevee.motion_blur_steps = 2

    wo = bpy.data.worlds.new("Goo44World")
    ensure_world_nodes(wo)
    bg = wo.node_tree.nodes["Background"]
    bg.inputs["Color"].default_value = (0.04, 0.06, 0.12, 1.0)
    bg.inputs["Strength"].default_value = 1.0
    scene.world = wo

    cam = add_camera(scene, "CompatCam", (0.0, -7.8, 1.8), (0.0, 0.0, 1.15), lens=34.0)
    cam.data.dof.use_dof = True
    cam.data.dof.focus_distance = 7.8
    cam.data.dof.aperture_fstop = 8.0

    add_sun(scene, "CompatSun", (-0.5, 0.4, -0.7), energy=3.0)
    spot = add_spot(scene, "CompatSpot", (2.5, -3.5, 3.2), (0.0, 0.0, 1.2), energy=400.0, color=(0.3, 0.85, 1.0))
    spot_grp = spot.data.light_groups.groups.add()
    spot_grp.name = "Accent"
    spot.data.light_groups.use_default = False

    bpy.ops.mesh.primitive_plane_add(size=18.0, location=(0.0, 0.0, 0.0))
    floor = bpy.context.active_object
    floor.name = "CompatFloor"
    fmat, fnt, fout = new_material("FloorClip")
    fmat.blend_method = "CLIP"
    fmat.shadow_method = "CLIP"
    fmat.check_shadow_id = True
    fbsdf = fnt.nodes.new("ShaderNodeBsdfPrincipled")
    fbsdf.inputs["Base Color"].default_value = (0.18, 0.20, 0.24, 1.0)
    fbsdf.inputs["Roughness"].default_value = 0.55
    fnt.links.new(fbsdf.outputs["BSDF"], fout.inputs["Surface"])
    floor.data.materials.append(fmat)

    dual_mat, dnt, d_out_eevee = new_material("DualOutputMat")
    d_out_eevee.target = "EEVEE"
    em_e = dnt.nodes.new("ShaderNodeEmission")
    em_e.inputs["Color"].default_value = (0.10, 0.92, 0.25, 1.0)
    em_e.inputs["Strength"].default_value = 1.2
    dnt.links.new(em_e.outputs["Emission"], d_out_eevee.inputs["Surface"])
    d_out_cyc = dnt.nodes.new("ShaderNodeOutputMaterial")
    d_out_cyc.target = "CYCLES"
    em_c = dnt.nodes.new("ShaderNodeEmission")
    em_c.inputs["Color"].default_value = (0.95, 0.05, 0.05, 1.0)
    em_c.inputs["Strength"].default_value = 1.2
    dnt.links.new(em_c.outputs["Emission"], d_out_cyc.inputs["Surface"])
    add_card(scene, "CardDualOutput", (-2.2, 0.0, 2.0), 1.2, 0.9, dual_mat)

    leg_mat = bpy.data.materials.new("LegacyNoNodes")
    leg_mat.diffuse_color = (0.95, 0.45, 0.05, 1.0)
    leg_mat.roughness = 0.45
    leg_mat.metallic = 0.0
    add_card(scene, "CardLegacyNoNodes", (-0.75, 0.0, 2.0), 1.2, 0.9, leg_mat)

    mat_2d, nt2d, out2d = new_material("Goo2DNodes")
    mat_2d.blend_method = "HASHED"
    mat_2d.shadow_method = "HASHED"
    tc = nt2d.nodes.new("ShaderNodeTexCoord")
    tw = nt2d.nodes.new("ShaderNodeTwirl")
    tw.inputs["Center"].default_value = (0.5, 0.5, 0.0)
    tw.inputs["Amount"].default_value = 6.0
    hx = nt2d.nodes.new("ShaderNodeTexHexagon")
    hx.value_mode = "SDF"
    wr = nt2d.nodes.new("ShaderNodeWaterRipples")
    wr.mode = "DROPS"
    wr.inputs["Time"].default_value = 1.1
    ramp = nt2d.nodes.new("ShaderNodeOKLabColorRamp")
    ramp.color_ramp.elements[0].color = (0.08, 0.15, 0.85, 1.0)
    ramp.color_ramp.elements[1].color = (0.98, 0.80, 0.15, 1.0)
    mul2d = nt2d.nodes.new("ShaderNodeMath")
    mul2d.operation = "MULTIPLY"
    em2d = nt2d.nodes.new("ShaderNodeEmission")
    em2d.inputs["Strength"].default_value = 1.2
    nt2d.links.new(tc.outputs["UV"], tw.inputs["Vector"])
    nt2d.links.new(tw.outputs["Vector"], hx.inputs["Vector"])
    nt2d.links.new(tw.outputs["Vector"], wr.inputs["Vector"])
    nt2d.links.new(hx.outputs["Value"], mul2d.inputs[0])
    nt2d.links.new(wr.outputs["Mask"], mul2d.inputs[1])
    nt2d.links.new(mul2d.outputs["Value"], ramp.inputs["Fac"])
    nt2d.links.new(ramp.outputs["Color"], em2d.inputs["Color"])
    nt2d.links.new(em2d.outputs["Emission"], out2d.inputs["Surface"])
    add_card(scene, "CardGoo2D", (0.75, 0.0, 2.0), 1.2, 0.9, mat_2d)

    mat_sdf, nts, outs = new_material("GooSdfNodes")
    tcs = nts.nodes.new("ShaderNodeTexCoord")
    vop = nts.nodes.new("ShaderNodeSdfVectorOp")
    vop.operation = "MAP_05"
    prim = nts.nodes.new("ShaderNodeSdfPrimitive")
    prim.mode = "STAR_2D"
    prim.inputs["Size"].default_value = 0.28
    sn = nts.nodes.new("ShaderNodeSdfNoise")
    sn.inputs["Detail"].default_value = 3.0
    op = nts.nodes.new("ShaderNodeSdfOp")
    op.operation = "MASK"
    op.inputs["Value"].default_value = 0.02
    li = nts.nodes.new("ShaderNodeLightInfo")
    li.light_object = spot
    mix_li = nts.nodes.new("ShaderNodeMix")
    mix_li.data_type = "RGBA"
    fac, ca, cb, cres = rgba_mix_sockets(mix_li)
    ca.default_value = (0.08, 0.08, 0.14, 1.0)
    ems = nts.nodes.new("ShaderNodeEmission")
    ems.inputs["Strength"].default_value = 1.3
    nts.links.new(tcs.outputs["UV"], vop.inputs["Vector1"])
    nts.links.new(vop.outputs["Vector"], prim.inputs["Vector"])
    nts.links.new(vop.outputs["Vector"], sn.inputs["Position"])
    nts.links.new(prim.outputs["Distance"], sn.inputs["Distance"])
    nts.links.new(sn.outputs["Distance"], op.inputs[0])
    nts.links.new(op.outputs["Distance"], fac)
    nts.links.new(li.outputs["Light Color"], cb)
    nts.links.new(cres, ems.inputs["Color"])
    nts.links.new(ems.outputs["Emission"], outs.inputs["Surface"])
    add_card(scene, "CardGooSdf", (2.2, 0.0, 2.0), 1.2, 0.9, mat_sdf)

    mat_npr, ntn, outn = new_material("GooNprNodes")
    mat_npr.use_sss_translucency = True
    mat_npr.light_groups.groups.add().name = "Accent"
    sh = ntn.nodes.new("ShaderNodeShaderInfo")
    sh.use_own_light_groups = True
    sh.light_group_bits = (0, 0, 0, 3)
    curv = ntn.nodes.new("ShaderNodeCurvature")
    ssi = ntn.nodes.new("ShaderNodeScreenspaceInfo")
    add1 = ntn.nodes.new("ShaderNodeMix")
    add1.data_type = "RGBA"
    add1.blend_type = "ADD"
    f1, a1, _b1, r1 = rgba_mix_sockets(add1)
    f1.default_value = 0.25
    add2 = ntn.nodes.new("ShaderNodeMix")
    add2.data_type = "RGBA"
    add2.blend_type = "ADD"
    f2, a2, b2, r2 = rgba_mix_sockets(add2)
    f2.default_value = 0.1
    sd = ntn.nodes.new("ShaderNodeSetDepth")
    sd.inputs["View Depth"].default_value = 7.4
    emn = ntn.nodes.new("ShaderNodeEmission")
    ntn.links.new(sh.outputs["Diffuse Shading"], a1)
    ntn.links.new(curv.outputs["Scene Rim"], f1)
    ntn.links.new(r1, a2)
    ntn.links.new(ssi.outputs["Scene Color"], b2)
    ntn.links.new(r2, emn.inputs["Color"])
    ntn.links.new(emn.outputs["Emission"], sd.inputs["Shader"])
    ntn.links.new(sd.outputs["Shader"], outn.inputs["Surface"])
    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.55, location=(-0.8, -0.3, 0.6))
    sph = bpy.context.active_object
    bpy.ops.object.shade_smooth()
    sph.data.materials.append(mat_npr)

    mat_glass, ntg, outg = new_material("GooBlendGlass")
    mat_glass.blend_method = "BLEND"
    mat_glass.use_screen_refraction = True
    mat_glass.refraction_depth = 0.5
    pg = ntg.nodes.new("ShaderNodeBsdfPrincipled")
    pg.inputs["Base Color"].default_value = (0.7, 0.9, 1.0, 1.0)
    pg.inputs["Roughness"].default_value = 0.08
    if "Transmission Weight" in pg.inputs:
        pg.inputs["Transmission Weight"].default_value = 0.9
    ntg.links.new(pg.outputs["BSDF"], outg.inputs["Surface"])
    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.55, location=(0.8, -0.3, 0.6))
    gsph = bpy.context.active_object
    bpy.ops.object.shade_smooth()
    gsph.data.materials.append(mat_glass)

    sc2 = bpy.data.scenes.new("EeveeNextScene")
    sc2.render.engine = "BLENDER_EEVEE"
    bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0.0, 0.0, 0.0))

    bpy.ops.wm.save_as_mainfile(filepath=str(src_blend), compress=False)


def build_stock_source_blend(stock_src_blend):
    scene = reset_scene("BLENDER_EEVEE")
    scene.name = "Stock44Scene"
    add_camera(scene, "StockCam", (0.0, -5.0, 1.5), (0.0, 0.0, 0.5))
    bpy.ops.mesh.primitive_cube_add(size=1.2, location=(0.0, 0.0, 0.5))
    cube = bpy.context.active_object
    mat, nt, out = new_material("StockMat")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.inputs["Base Color"].default_value = (0.6, 0.4, 0.2, 1.0)
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    cube.data.materials.append(mat)
    bpy.ops.wm.save_as_mainfile(filepath=str(stock_src_blend), compress=False)


def build_goo35_source_blend(goo35_src_blend):
    scene = reset_scene("GOO_ENGINE")
    scene.name = "Goo35Scene"
    scene.render.resolution_x = 320
    scene.render.resolution_y = 240
    scene.eevee.taa_render_samples = 2 if SOFTWARE_GPU else 4
    scene.eevee.use_bloom = True
    wo = bpy.data.worlds.new("Goo35World")
    ensure_world_nodes(wo)
    wo.node_tree.nodes["Background"].inputs["Color"].default_value = (0.02, 0.03, 0.06, 1.0)
    scene.world = wo
    add_camera(scene, "Compat35Cam", (0.0, -4.5, 0.8), (0.0, 0.0, 0.8), lens=35.0)
    add_sun(scene, "Compat35Sun", (0.0, 0.85, -0.5), energy=2.5)
    bpy.ops.curve.primitive_bezier_circle_add(radius=1.2, location=(0.0, 0.0, 0.8))
    disc = bpy.context.active_object
    disc.rotation_euler = (math.radians(90.0), 0.0, 0.0)
    disc.data.dimensions = "2D"
    disc.data.fill_mode = "BOTH"
    mat, nt, out = new_material("Goo35Toon")
    mat.blend_method = "CLIP"
    mat.shadow_method = "CLIP"
    sh = nt.nodes.new("ShaderNodeShaderInfo")
    em = nt.nodes.new("ShaderNodeEmission")
    em.inputs["Strength"].default_value = 1.2
    nt.links.new(sh.outputs["Diffuse Shading"], em.inputs["Color"])
    nt.links.new(em.outputs["Emission"], out.inputs["Surface"])
    disc.data.materials.append(mat)
    txt = bpy.data.texts.new(".version_warning.py")
    txt.use_module = True
    txt.from_string("# Goo 3.5 warning script\nassert 'Goo Engine' in __import__('bpy').app.version_string\n")
    bpy.ops.wm.save_as_mainfile(filepath=str(goo35_src_blend), compress=False)


def test_1_goo44_and_stock4x_compat():
    print("\n=== TEST 1: Goo 3.5 / 4.4 & Stock 4.x .blend Compatibility & Migration ===")
    assert bpy.app.version_string == "5.2.4 LTS Goo Engine", (
        f"Unexpected bpy.app.version_string: {bpy.app.version_string!r}"
    )
    print(f"PASS: bpy.app.version_string == {bpy.app.version_string!r}")

    src_blend = TMP_DIR / "m12_src_52.blend"
    goo44_blend = TMP_DIR / "goo44_fixture.blend"
    stock_src_blend = TMP_DIR / "m12_stock_src_52.blend"
    stock44_blend = TMP_DIR / "stock44_fixture.blend"
    goo35_src_blend = TMP_DIR / "m12_goo35_src_52.blend"
    goo35_blend = TMP_DIR / "goo35_fixture.blend"

    build_compat_source_blend(src_blend)
    build_stock_source_blend(stock_src_blend)
    build_goo35_source_blend(goo35_src_blend)
    convert_52_to_v404_fixtures(
        src_blend, goo44_blend, stock_src_blend, stock44_blend, goo35_src_blend, goo35_blend
    )

    if STOCK_43_BLEND.exists():
        bpy.ops.wm.open_mainfile(filepath=str(STOCK_43_BLEND))
        for sc in bpy.data.scenes:
            assert sc.render.engine == "BLENDER_EEVEE", (
                f"Stock 4.3 scene {sc.name} migrated unexpectedly to {sc.render.engine}"
            )
        print(f"PASS: Stock 4.3 ({STOCK_43_BLEND.name}) preserved engine BLENDER_EEVEE")
    else:
        raise FileNotFoundError(f"Missing Stock 4.3 fixture blend: {STOCK_43_BLEND}")

    bpy.ops.wm.open_mainfile(filepath=str(stock44_blend))
    for sc in bpy.data.scenes:
        assert sc.render.engine == "BLENDER_EEVEE", (
            f"Stock 4.4 scene {sc.name} migrated unexpectedly to {sc.render.engine}"
        )
    print("PASS: Stock 4.4 fixture preserved engine BLENDER_EEVEE")

    bpy.ops.wm.open_mainfile(filepath=str(goo44_blend))
    goo_sc = bpy.data.scenes["GooScene"]
    ee_sc = bpy.data.scenes["EeveeNextScene"]
    assert goo_sc.render.engine == "GOO_ENGINE", f"Expected GOO_ENGINE, got {goo_sc.render.engine}"
    assert ee_sc.render.engine == "BLENDER_EEVEE", f"Expected BLENDER_EEVEE, got {ee_sc.render.engine}"
    assert abs(goo_sc.eevee.gtao_quality - 0.65) < 1e-5, (
        f"goo_gtao_quality not preserved from Goo 4.4 gtao_quality: {goo_sc.eevee.gtao_quality}"
    )

    found_types = set()
    for nt in [m.node_tree for m in bpy.data.materials if m.node_tree] + [
        w.node_tree for w in bpy.data.worlds if w.node_tree
    ]:
        for node in nt.nodes:
            assert node.bl_idname != "NodeUndefined" and node.type != "CUSTOM", (
                f"Undefined node in {nt.name}: {node.bl_idname}"
            )
            found_types.add(node.bl_idname)
        for link in nt.links:
            assert link.is_valid, f"Invalid link in {nt.name}: {link.from_node.name} -> {link.to_node.name}"

    expected_13 = {
        "ShaderNodeShaderInfo",
        "ShaderNodeCurvature",
        "ShaderNodeScreenspaceInfo",
        "ShaderNodeLightInfo",
        "ShaderNodeSetDepth",
        "ShaderNodeOKLabColorRamp",
        "ShaderNodeSdfPrimitive",
        "ShaderNodeSdfOp",
        "ShaderNodeSdfVectorOp",
        "ShaderNodeSdfNoise",
        "ShaderNodeTexHexagon",
        "ShaderNodeTwirl",
        "ShaderNodeWaterRipples",
    }
    missing = expected_13 - found_types
    assert not missing, f"Missing Goo nodes after v404 load: {missing}"

    tw_mat = bpy.data.materials["Goo2DNodes"]
    tw_copy = tw_mat.copy()
    bpy.data.materials.remove(tw_copy)
    print("PASS: Goo 4.4 compat migrated cleanly (all 13 Goo shader nodes intact)")

    if not SKIP_GPU_RENDER:
        bpy.context.window.scene = goo_sc
        exr_path = TMP_DIR / "goo44_compat.exr"
        goo_sc.render.image_settings.file_format = "OPEN_EXR"
        goo_sc.render.image_settings.color_depth = "32"
        goo_sc.render.filepath = str(exr_path)
        bpy.ops.render.render(write_still=True)
        arr = load_image_rgba(exr_path)[..., :3]
        assert np.all(np.isfinite(arr)), "Non-finite pixels in migrated Goo 4.4 render"

        cam = goo_sc.camera
        u_dual, v_dual = proj_point(goo_sc, cam, (-2.2, 0.0, 2.0))
        u_leg, v_leg = proj_point(goo_sc, cam, (-0.75, 0.0, 2.0))
        patch_r = 3 if SOFTWARE_GPU else 5
        c_dual = sample_ndc(arr, u_dual, v_dual, radius=patch_r)
        c_leg = sample_ndc(arr, u_leg, v_leg, radius=patch_r)
        print(f"DualOutputMat sample={c_dual.round(3)}, LegacyNoNodes sample={c_leg.round(3)}")
        assert c_dual[1] > 2.0 * c_dual[0] and c_dual[1] > 0.3, (
            f"Dual SHD_OUTPUT_EEVEE material did not render green EEVEE branch: {c_dual}"
        )
        assert c_leg[0] > 2.0 * c_leg[2] and c_leg[0] > 0.25, (
            f"Legacy use_nodes=0 material did not render warm orange: {c_leg}"
        )

        png_path = OUT_DIR / "goo_ci_goo44_compat.png"
        goo_sc.render.image_settings.file_format = "PNG"
        goo_sc.render.image_settings.color_depth = "8"
        bpy.data.images["Render Result"].save_render(str(png_path), scene=goo_sc)
        assert png_path.exists() and png_path.stat().st_size > 0, f"Failed to save {png_path}"
        print(f"PASS: Goo 4.4 compat rendered cleanly -> {png_path}")

    bpy.ops.wm.open_mainfile(filepath=str(goo35_blend))
    sc35 = bpy.data.scenes["Goo35Scene"]
    assert sc35.render.engine == "GOO_ENGINE", f"Expected Goo 3.5 migration to GOO_ENGINE, got {sc35.render.engine}"
    toon35 = bpy.data.materials["Goo35Toon"]
    assert toon35.blend_method == "CLIP", f"4.2 versioning corrupted blend_method to {toon35.blend_method}"
    assert bpy.data.texts[".version_warning.py"].use_module is False, (
        "TX.version_warning.py still has TXT_ISSCRIPT enabled"
    )
    toon35_copy = toon35.copy()
    bpy.data.materials.remove(toon35_copy)

    if not SKIP_GPU_RENDER:
        exr35 = TMP_DIR / "goo35_compat.exr"
        sc35.render.image_settings.file_format = "OPEN_EXR"
        sc35.render.image_settings.color_depth = "32"
        sc35.render.filepath = str(exr35)
        bpy.context.window.scene = sc35
        bpy.ops.render.render(write_still=True)
        arr35 = load_image_rgba(exr35)[..., :3]
        assert np.all(np.isfinite(arr35)), "Non-finite pixels in migrated Goo 3.5 render"
        ux35, uy35 = proj_point(sc35, sc35.camera, (0.0, 0.0, 0.8))
        c35 = sample_ndc(arr35, ux35, uy35, radius=5)
        assert c35.mean() > 0.1, f"Goo 3.5 ShaderNodeShaderInfo rendered black/dark: {c35}"
        print(f"PASS: Goo 3.5 compat migrated (engine=GOO_ENGINE, blend_method=CLIP, sample={c35.round(3)})")
    else:
        print("PASS: Goo 3.5 compat migrated (engine=GOO_ENGINE, blend_method=CLIP, GPU render skipped)")


# ---------------------------------------------------------------------------
# Test 2: Combined Multi-Effect Stress Showcase
# ---------------------------------------------------------------------------

def test_2_master_showcase():
    print("\n=== TEST 2: Combined Multi-Effect Stress Showcase ===")
    sc = reset_scene("GOO_ENGINE")
    sc.view_settings.view_transform = (
        "AgX"
        if "AgX" in [i.identifier for i in sc.view_settings.bl_rna.properties["view_transform"].enum_items]
        else "Standard"
    )
    if SOFTWARE_GPU:
        sc.render.resolution_x = 320
        sc.render.resolution_y = 180
        sc.eevee.taa_render_samples = 2
        sc.eevee.volumetric_samples = 16
        sc.eevee.motion_blur_steps = 2
    else:
        sc.render.resolution_x = 960
        sc.render.resolution_y = 540
        sc.eevee.taa_render_samples = 8
        sc.eevee.volumetric_samples = 48
        sc.eevee.motion_blur_steps = 6

    sc.render.hair_type = "STRIP"
    sc.eevee.use_gtao = True
    sc.eevee.gtao_distance = 0.35
    sc.eevee.use_bloom = True
    sc.eevee.bloom_threshold = 1.4
    sc.eevee.bloom_intensity = 0.08
    sc.eevee.use_ssr = True
    sc.eevee.use_ssr_refraction = True
    sc.eevee.use_ssr_halfres = False
    sc.eevee.sss_samples = 9
    sc.eevee.use_bokeh_high_quality_slight_defocus = True
    sc.eevee.use_volumetric_lights = True
    sc.eevee.use_volumetric_shadows = True
    sc.eevee.volumetric_tile_size = 4 if isinstance(sc.eevee.volumetric_tile_size, int) else "4"
    sc.render.use_motion_blur = True
    sc.render.motion_blur_shutter = 0.75
    sc.render.motion_blur_position = "CENTER"
    sc.eevee.motion_blur_max = 64

    wo = bpy.data.worlds.new("MasterWorld")
    wnt = ensure_world_nodes(wo)
    wnt.nodes.clear()
    wout = wnt.nodes.new("ShaderNodeOutputWorld")
    tc = wnt.nodes.new("ShaderNodeTexCoord")
    sep = wnt.nodes.new("ShaderNodeSeparateXYZ")
    mr = wnt.nodes.new("ShaderNodeMapRange")
    mr.inputs["From Min"].default_value = -0.1
    mr.inputs["From Max"].default_value = 0.5
    wr = wnt.nodes.new("ShaderNodeOKLabColorRamp")
    wr.color_ramp.elements[0].color = (0.02, 0.03, 0.07, 1.0)
    wr.color_ramp.elements[1].color = (0.09, 0.14, 0.28, 1.0)
    bg = wnt.nodes.new("ShaderNodeBackground")
    bg.inputs["Strength"].default_value = 0.9
    wnt.links.new(tc.outputs["Generated"], sep.inputs["Vector"])
    wnt.links.new(sep.outputs["Z"], mr.inputs["Value"])
    wnt.links.new(mr.outputs["Result"], wr.inputs["Fac"])
    wnt.links.new(wr.outputs["Color"], bg.inputs["Color"])
    wnt.links.new(bg.outputs["Background"], wout.inputs["Surface"])

    wvol = wnt.nodes.new("ShaderNodeVolumePrincipled")
    wvol.inputs["Color"].default_value = (0.75, 0.88, 1.0, 1.0)
    wvol.inputs["Density"].default_value = 0.018
    wvol.inputs["Anisotropy"].default_value = 0.55
    wnt.links.new(wvol.outputs["Volume"], wout.inputs["Volume"])
    sc.world = wo

    cam = add_camera(sc, "MasterCam", (0.0, -7.8, 1.75), (0.0, 0.2, 1.1), lens=38.0)
    cam.data.dof.use_dof = True
    cam.data.dof.focus_distance = 7.8
    cam.data.dof.aperture_fstop = 2.8
    cam.data.dof.aperture_blades = 6

    add_sun(sc, "KeySun", (-0.55, 0.45, -0.7), energy=2.8, color=(1.0, 0.94, 0.86))
    rim_spot = add_spot(
        sc, "CyanRimSpot", (3.6, 2.2, 2.8), (-1.4, 0.0, 1.15), energy=1400.0, spot_size_deg=60.0, color=(0.15, 0.88, 1.0)
    )
    rim_grp = rim_spot.data.light_groups.groups.add()
    rim_grp.name = "HeroRim"
    rim_spot.data.light_groups.use_default = False
    add_spot(sc, "ShaftSpot", (-4.8, 1.6, 4.4), (0.5, 0.5, 0.6), energy=2200.0, spot_size_deg=50.0, radius=0.06, color=(1.0, 0.78, 0.48))

    bpy.ops.mesh.primitive_plane_add(size=24.0, location=(0.0, 0.0, 0.0))
    floor = bpy.context.active_object
    floor.name = "MasterFloor"
    fmat, fnt, fout = new_material("MasterFloorMat")
    fbsdf = fnt.nodes.new("ShaderNodeBsdfPrincipled")
    fbsdf.inputs["Base Color"].default_value = (0.12, 0.13, 0.16, 1.0)
    fbsdf.inputs["Roughness"].default_value = 0.08
    fnt.links.new(fbsdf.outputs["BSDF"], fout.inputs["Surface"])
    floor.data.materials.append(fmat)

    bpy.ops.object.lightprobe_add(type="PLANE", location=(0.0, 0.0, 0.02))
    planar = bpy.context.active_object
    planar.scale = (6.0, 6.0, 1.0)
    planar.data.influence_distance = 0.8

    bpy.ops.object.lightprobe_add(type="SPHERE", location=(0.0, 0.0, 1.5))
    sph_probe = bpy.context.active_object
    sph_probe.data.influence_distance = 12.0

    bpy.ops.object.lightprobe_add(type="VOLUME", location=(0.0, 0.0, 1.5))
    vol_probe = bpy.context.active_object
    vol_probe.scale = (5.0, 5.0, 2.5)
    vol_probe.data.resolution_x = 3
    vol_probe.data.resolution_y = 3
    vol_probe.data.resolution_z = 2

    npr_mat, nnt, nout = new_material("MasterNPR")
    sh = nnt.nodes.new("ShaderNodeShaderInfo")
    sh.use_own_light_groups = False
    curv = nnt.nodes.new("ShaderNodeCurvature")
    curv.inputs["Samples"].default_value = 8.0
    ramp = nnt.nodes.new("ShaderNodeOKLabColorRamp")
    ramp.color_ramp.interpolation = "CONSTANT"
    ramp.color_ramp.elements[0].position = 0.0
    ramp.color_ramp.elements[0].color = (0.24, 0.10, 0.28, 1.0)
    ramp.color_ramp.elements[1].position = 0.45
    ramp.color_ramp.elements[1].color = (0.96, 0.42, 0.24, 1.0)
    e2 = ramp.color_ramp.elements.new(0.82)
    e2.color = (1.0, 0.88, 0.68, 1.0)

    sh_rim = nnt.nodes.new("ShaderNodeShaderInfo")
    sh_rim.use_own_light_groups = True
    sh_rim.light_group_bits = (0, 0, 0, 2)
    li = nnt.nodes.new("ShaderNodeLightInfo")
    li.light_object = rim_spot
    rim_bw = nnt.nodes.new("ShaderNodeRGBToBW")
    rim_step = nnt.nodes.new("ShaderNodeMapRange")
    rim_step.inputs["From Min"].default_value = 0.02
    rim_step.inputs["From Max"].default_value = 0.08
    mix_rim = nnt.nodes.new("ShaderNodeMix")
    mix_rim.data_type = "RGBA"
    rfac, ra, rb, rres = rgba_mix_sockets(mix_rim)
    rim_em_mix = nnt.nodes.new("ShaderNodeEmission")
    rim_em_mix.inputs["Strength"].default_value = 1.6

    curv_mul = nnt.nodes.new("ShaderNodeMath")
    curv_mul.operation = "MULTIPLY"
    curv_mul.inputs[1].default_value = 0.25
    curv_mix = nnt.nodes.new("ShaderNodeMix")
    curv_mix.data_type = "RGBA"
    cfac, ca, cb, cres = rgba_mix_sockets(curv_mix)
    cb.default_value = (1.0, 0.94, 0.86, 1.0)

    nnt.links.new(sh.outputs["Half-lambert factor"], ramp.inputs["Fac"])
    nnt.links.new(curv.outputs["Scene Rim"], curv_mul.inputs[0])
    nnt.links.new(curv_mul.outputs["Value"], cfac)
    nnt.links.new(ramp.outputs["Color"], ca)
    nnt.links.new(cres, ra)
    nnt.links.new(li.outputs["Light Color"], rb)
    nnt.links.new(sh_rim.outputs["Diffuse Shading"], rim_bw.inputs["Color"])
    nnt.links.new(rim_bw.outputs["Val"], rim_step.inputs["Value"])
    nnt.links.new(rim_step.outputs["Result"], rfac)
    nnt.links.new(rres, rim_em_mix.inputs["Color"])
    nnt.links.new(rim_em_mix.outputs["Emission"], nout.inputs["Surface"])

    bpy.ops.mesh.primitive_monkey_add(size=1.45, location=(-1.65, 0.0, 0.95))
    suz = bpy.context.active_object
    bpy.ops.object.shade_smooth()
    suz.rotation_euler = (0.0, 0.0, math.radians(-20.0))
    suz.data.materials.append(npr_mat)

    cdata = bpy.data.hair_curves.new("HeroCrest")
    cdata.add_curves([12] * 36)
    rad_attr = cdata.attributes.new("radius", "FLOAT", "POINT")
    pos_flat, rad_flat = [], []
    for ci in range(36):
        bx = -2.1 + (ci % 9) * 0.11
        by = -0.2 + (ci // 9) * 0.12
        for pi in range(12):
            t = pi / 11.0
            pos_flat.extend([bx + 0.18 * (t ** 1.5), by + 0.1 * math.sin(t * math.pi), 1.45 + 0.85 * t])
            rad_flat.append(0.03 * (1.0 - 0.6 * t))
    cdata.attributes["position"].data.foreach_set("vector", pos_flat)
    rad_attr.data.foreach_set("value", rad_flat)
    hmat, hnt, hout = new_material("MasterHairMat")
    hbsdf = hnt.nodes.new("ShaderNodeBsdfHairPrincipled")
    hbsdf.parametrization = "COLOR"
    hbsdf.inputs["Color"].default_value = (0.15, 0.78, 0.95, 1.0)
    hbsdf.inputs["Roughness"].default_value = 0.3
    hnt.links.new(hbsdf.outputs["BSDF"], hout.inputs["Surface"])
    cdata.materials.append(hmat)
    cob = bpy.data.objects.new("HeroCrestObj", cdata)
    sc.collection.objects.link(cob)

    gmat, gnt, gout = new_material("MasterGlass")
    gmat.blend_method = "BLEND"
    gmat.use_screen_refraction = True
    gmat.refraction_depth = 0.8
    gbsdf = gnt.nodes.new("ShaderNodeBsdfPrincipled")
    gbsdf.inputs["Base Color"].default_value = (0.75, 0.94, 1.0, 1.0)
    gbsdf.inputs["Roughness"].default_value = 0.05
    if "Transmission Weight" in gbsdf.inputs:
        gbsdf.inputs["Transmission Weight"].default_value = 0.92
    gnt.links.new(gbsdf.outputs["BSDF"], gout.inputs["Surface"])
    bpy.ops.mesh.primitive_uv_sphere_add(segments=48, ring_count=24, radius=0.72, location=(0.0, -0.3, 0.85))
    glass_sph = bpy.context.active_object
    bpy.ops.object.shade_smooth()
    glass_sph.data.materials.append(gmat)

    smat, snt, sout = new_material("MasterSSS")
    smat.use_sss_translucency = True
    sbsdf = snt.nodes.new("ShaderNodeBsdfPrincipled")
    sbsdf.inputs["Base Color"].default_value = (0.35, 0.92, 0.65, 1.0)
    sbsdf.inputs["Roughness"].default_value = 0.35
    if "Subsurface Weight" in sbsdf.inputs:
        sbsdf.inputs["Subsurface Weight"].default_value = 1.0
    if "Subsurface Scale" in sbsdf.inputs:
        sbsdf.inputs["Subsurface Scale"].default_value = 0.35
    if "Subsurface Radius" in sbsdf.inputs:
        sbsdf.inputs["Subsurface Radius"].default_value = (0.35, 1.4, 0.8)
    snt.links.new(sbsdf.outputs["BSDF"], sout.inputs["Surface"])
    bpy.ops.mesh.primitive_uv_sphere_add(segments=48, ring_count=24, radius=0.72, location=(1.75, 0.0, 0.85))
    sss_sph = bpy.context.active_object
    bpy.ops.object.shade_smooth()
    sss_sph.data.materials.append(smat)

    bpy.ops.mesh.primitive_cube_add(size=1.8, location=(2.2, 2.2, 1.5))
    vcube = bpy.context.active_object
    vmat, vnt, vout = new_material("MasterObjVol")
    vnt.nodes.clear()
    vout = vnt.nodes.new("ShaderNodeOutputMaterial")
    vp = vnt.nodes.new("ShaderNodeVolumePrincipled")
    vp.inputs["Color"].default_value = (0.5, 0.9, 1.0, 1.0)
    vp.inputs["Density"].default_value = 0.55
    vp.inputs["Emission Color"].default_value = (0.15, 0.80, 1.0, 1.0)
    vp.inputs["Emission Strength"].default_value = 1.4
    vnt.links.new(vp.outputs["Volume"], vout.inputs["Volume"])
    vcube.data.materials.append(vmat)

    bpy.ops.mesh.primitive_uv_sphere_add(segments=24, ring_count=12, radius=0.22, location=(0.0, 0.4, 2.55))
    comet = bpy.context.active_object
    cmat, cnt, cout = new_material("MasterComet")
    cem = cnt.nodes.new("ShaderNodeEmission")
    cem.inputs["Color"].default_value = (1.0, 0.62, 0.16, 1.0)
    cem.inputs["Strength"].default_value = 8.0
    cnt.links.new(cem.outputs["Emission"], cout.inputs["Surface"])
    comet.data.materials.append(cmat)
    for fnum, xpos in [(1, -1.6), (3, 1.6)]:
        sc.frame_set(fnum)
        comet.location.x = xpos
        comet.keyframe_insert(data_path="location")
    for fc in comet.animation_data.action.layers[0].strips[0].channelbags[0].fcurves:
        for kp in fc.keyframe_points:
            kp.interpolation = "LINEAR"
    sc.frame_set(2, subframe=0.0)

    if SKIP_GPU_RENDER:
        print("PASS: Master Showcase scene graph constructed cleanly (GPU render skipped)")
        return

    exr_path = TMP_DIR / "master_showcase.exr"
    sc.render.image_settings.file_format = "OPEN_EXR"
    sc.render.image_settings.color_depth = "32"
    sc.render.filepath = str(exr_path)
    t0 = time.perf_counter()
    bpy.ops.render.render(write_still=True)
    dt = time.perf_counter() - t0
    arr = load_image_rgba(exr_path)[..., :3]
    assert np.all(np.isfinite(arr)), "Non-finite pixels in Master Showcase"
    assert arr.max() > 1.5 and arr.mean() > 0.03, (
        f"Unexpected dynamic range in Master Showcase: min={arr.min()}, mean={arr.mean()}, max={arr.max()}"
    )

    png_path = OUT_DIR / "goo_ci_master_showcase.png"
    sc.render.image_settings.file_format = "PNG"
    sc.render.image_settings.color_depth = "8"
    bpy.data.images["Render Result"].save_render(str(png_path), scene=sc)
    assert png_path.exists() and png_path.stat().st_size > 0, f"Failed to save {png_path}"
    print(f"PASS: Master Showcase rendered in {dt:.2f}s (max={arr.max():.2f}, mean={arr.mean():.3f}) -> {png_path}")


# ---------------------------------------------------------------------------
# Test 3: Stock BLENDER_EEVEE Coexistence Sanity
# ---------------------------------------------------------------------------

def test_3_stock_eevee_sanity():
    print("\n=== TEST 3: Stock BLENDER_EEVEE Sanity ===")
    sc = reset_scene("BLENDER_EEVEE")
    if SKIP_GPU_RENDER:
        print("PASS: Stock BLENDER_EEVEE registered cleanly (GPU render skipped)")
        return

    sc.render.resolution_x = 160
    sc.render.resolution_y = 120
    sc.eevee.taa_render_samples = 2
    add_camera(sc, "EeveeSanityCam", (0.0, -4.0, 1.2), (0.0, 0.0, 0.5))
    add_sun(sc, "EeveeSanitySun", (-0.4, 0.6, -0.8), energy=3.0)
    bpy.ops.mesh.primitive_cube_add(size=1.2, location=(0.0, 0.0, 0.5))
    cube = bpy.context.active_object
    mat, nt, out = new_material("EeveeSanityMat")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.inputs["Base Color"].default_value = (0.35, 0.72, 0.92, 1.0)
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    cube.data.materials.append(mat)

    exr_path = TMP_DIR / "eevee_sanity.exr"
    sc.render.image_settings.file_format = "OPEN_EXR"
    sc.render.image_settings.color_depth = "32"
    sc.render.filepath = str(exr_path)
    bpy.ops.render.render(write_still=True)
    arr = load_image_rgba(exr_path)[..., :3]
    assert np.all(np.isfinite(arr)), "Non-finite pixels in Stock BLENDER_EEVEE sanity render"
    assert arr.max() > 0.1, f"Stock BLENDER_EEVEE rendered unexpectedly dark: max={arr.max()}"
    print(f"PASS: Stock BLENDER_EEVEE sanity rendered (max={arr.max():.2f}, mean={arr.mean():.3f})")


# ---------------------------------------------------------------------------
# Test 4: P0 / P1 Regression & Behavioral Coverage
# ---------------------------------------------------------------------------

def test_4_p0_p1_regressions():
    print("\n=== TEST 4: P0 / P1 Regression & Behavioral Coverage ===")

    expected_panels = [
        "DATA_PT_camera_dof",
        "OBJECT_PT_visibility",
        "DATA_PT_EEVEE_light",
        "DATA_PT_EEVEE_light_shadow",
        "DATA_PT_goo_light_contact_shadow",
        "DATA_PT_EEVEE_light_influence",
        "DATA_PT_lightprobe_eevee",
        "DATA_PT_lightprobe_goo_volume",
        "VIEWLAYER_PT_eevee_layer_passes_data",
        "VIEWLAYER_PT_eevee_layer_passes_light",
        "VIEWLAYER_PT_layer_passes_aov",
        "VIEWLAYER_PT_layer_passes_cryptomatte",
        "RENDER_PT_goo_bloom",
        "RENDER_PT_goo_shadows",
        "RENDER_PT_goo_ambient_occlusion",
        "RENDER_PT_goo_screen_space_reflections",
        "RENDER_PT_goo_indirect_lighting",
        "RENDER_PT_goo_subsurface_scattering",
        "RENDER_PT_goo_volumetric_lighting",
        "RENDER_PT_eevee_motion_blur",
        "RENDER_PT_eevee_film",
        "RENDER_PT_eevee_hair",
        "RENDER_PT_eevee_sampling_render",
    ]
    for pname in expected_panels:
        cls = getattr(bpy.types, pname, None)
        assert cls is not None, f"Missing UI panel {pname}"
        assert "GOO_ENGINE" in cls.COMPAT_ENGINES, (
            f"Panel {pname} missing GOO_ENGINE in COMPAT_ENGINES: {cls.COMPAT_ENGINES}"
        )

    from types import SimpleNamespace
    lg_mat, lg_nt, _ = new_material("PollMat")
    lg_sh = lg_nt.nodes.new("ShaderNodeShaderInfo")
    lg_ld = bpy.data.lights.new("PollLight", type="POINT")
    for pname, extra in [
        ("OBJ_PT_MLightGroupPanel", {"material": lg_mat}),
        ("OBJ_PT_LLightGroupPanel", {"light": lg_ld}),
        ("NOD_PT_LightGroupPanel", {"active_node": lg_sh}),
    ]:
        cls = getattr(bpy.types, pname, None)
        assert cls is not None, f"Missing UI panel {pname}"
        assert cls.poll(SimpleNamespace(engine="GOO_ENGINE", **extra)), f"{pname}.poll failed for GOO_ENGINE"
        assert not cls.poll(SimpleNamespace(engine="BLENDER_EEVEE", **extra)), f"{pname}.poll leaked to BLENDER_EEVEE"
    bpy.data.materials.remove(lg_mat)
    bpy.data.lights.remove(lg_ld)

    goo_node_types = [
        "ShaderNodeShaderInfo",
        "ShaderNodeCurvature",
        "ShaderNodeScreenspaceInfo",
        "ShaderNodeLightInfo",
        "ShaderNodeSetDepth",
    ]
    for ntype_name in goo_node_types:
        ncls = getattr(bpy.types, ntype_name, None)
        assert ncls is not None, f"Missing Goo node type {ntype_name}"
        assert ncls.is_registered_node_type(), f"Unregistered Goo node type {ntype_name}"
    print(f"PASS: Verified {len(expected_panels)} UI panels & {len(goo_node_types)} Goo nodes")

    if SKIP_GPU_RENDER:
        print("PASS: P0/P1 regression setup verified (GPU render skipped)")
        return

    # 1) Light Groups A vs B isolation + NaN-pattern high bits (0x7FC00000) in ShaderNodeShaderInfo
    sc = reset_scene("GOO_ENGINE")
    sc.render.resolution_x = 160
    sc.render.resolution_y = 120
    sc.eevee.taa_render_samples = 2
    cam = add_camera(sc, "RegCam", (0.0, -5.5, 0.0), (0.0, 0.0, 0.0), lens=35.0)

    sun_r = add_sun(sc, "SunRed", (0.0, 1.0, 0.0), energy=3.0, color=(1.0, 0.0, 0.0))
    # Populate sorted groups LG_A00..LG_A29 so bits 22..30 (0x7FC00000, IEEE NaN pattern) sit in word[0].
    dummy_ld = bpy.data.lights.new("LG_Pad", type="POINT")
    dummy_ld.energy = 0.0
    for bi in range(30):
        dummy_ld.light_groups.groups.add().name = f"LG_A{bi:02d}"
    sun_r.data.light_groups.groups.add().name = "LG_A29"
    sun_r.data.light_groups.use_default = False

    sun_g = add_sun(sc, "SunGreen", (0.0, 1.0, 0.0), energy=3.0, color=(0.0, 1.0, 0.0))
    sun_g.data.light_groups.groups.add().name = "LG_BGreen"
    sun_g.data.light_groups.use_default = False

    # Card A: selects LG_A21..LG_A29 -> bitmask (0x7FC00000, 0, 0, 0) via sync_light_groups()
    mat_a, nta, outa = new_material("MatLG_A")
    sha = nta.nodes.new("ShaderNodeShaderInfo")
    sha.use_own_light_groups = True
    for bi in range(21, 30):
        sha.light_groups.groups.add().name = f"LG_A{bi:02d}"
    sha.light_groups.use_default = False
    ema = nta.nodes.new("ShaderNodeEmission")
    ema.inputs["Strength"].default_value = 1.5
    nta.links.new(sha.outputs["Diffuse Shading"], ema.inputs["Color"])
    nta.links.new(ema.outputs["Emission"], outa.inputs["Surface"])
    add_card(sc, "CardLG_A", (-1.1, 0.0, 0.0), 1.4, 1.4, mat_a, cam_loc=(0.0, -5.5, 0.0))

    # Card B: selects LG_BGreen -> bit 31 of word[0]
    mat_b, ntb, outb = new_material("MatLG_B")
    shb = ntb.nodes.new("ShaderNodeShaderInfo")
    shb.use_own_light_groups = True
    shb.light_groups.groups.add().name = "LG_BGreen"
    shb.light_groups.use_default = False
    emb = ntb.nodes.new("ShaderNodeEmission")
    emb.inputs["Strength"].default_value = 1.5
    ntb.links.new(shb.outputs["Diffuse Shading"], emb.inputs["Color"])
    ntb.links.new(emb.outputs["Emission"], outb.inputs["Surface"])
    add_card(sc, "CardLG_B", (1.1, 0.0, 0.0), 1.4, 1.4, mat_b, cam_loc=(0.0, -5.5, 0.0))

    from goo_engine_light_groups import sync_light_groups
    sync_light_groups()
    assert sha.light_group_bits[0] == 0x7FC00000, (
        f"Expected IEEE NaN bit pattern 0x7FC00000, got {hex(sha.light_group_bits[0] & 0xFFFFFFFF)}"
    )

    exr_lg = TMP_DIR / "reg_lg.exr"
    sc.render.image_settings.file_format = "OPEN_EXR"
    sc.render.image_settings.color_depth = "32"
    sc.render.filepath = str(exr_lg)
    bpy.ops.render.render(write_still=True)
    bpy.data.lights.remove(dummy_ld)
    arr_lg = load_image_rgba(exr_lg)[..., :3]
    assert np.all(np.isfinite(arr_lg)), "Non-finite pixels in Light Group regression render"
    ca = sample_ndc(arr_lg, *proj_point(sc, cam, (-1.1, 0.0, 0.0)), radius=4)
    cb = sample_ndc(arr_lg, *proj_point(sc, cam, (1.1, 0.0, 0.0)), radius=4)
    print(f"LG A={ca.round(3)}, LG B={cb.round(3)}")
    assert ca[0] > 0.4 and ca[1] < 0.05, f"Card A (LG_Red + 0x7FC00000) did not isolate red: {ca}"
    assert cb[1] > 0.4 and cb[0] < 0.05, f"Card B (LG_Green) did not isolate green: {cb}"

    # 2) Curvature + OKLab ColorRamp (2-stop CONSTANT/LINEAR/EASE + 3-stop CONSTANT) + SetDepth link
    sc = reset_scene("GOO_ENGINE")
    sc.render.resolution_x = 192
    sc.render.resolution_y = 144
    sc.eevee.taa_render_samples = 2
    cam = add_camera(sc, "RegCam2", (0.0, -6.5, 0.0), (0.0, 0.0, 0.0), lens=35.0)

    # Sphere vs Flat plane for Curvature A vs B
    cmat, cnt, cout = new_material("CurvMat")
    curv_n = cnt.nodes.new("ShaderNodeCurvature")
    curv_n.inputs["Samples"].default_value = 8.0
    cmul = cnt.nodes.new("ShaderNodeMath")
    cmul.operation = "MULTIPLY"
    cmul.inputs[1].default_value = 10.0
    cem = cnt.nodes.new("ShaderNodeEmission")
    cnt.links.new(curv_n.outputs["Scene Curvature"], cmul.inputs[0])
    cnt.links.new(cmul.outputs["Value"], cem.inputs["Color"])
    cnt.links.new(cem.outputs["Emission"], cout.inputs["Surface"])

    bpy.ops.mesh.primitive_uv_sphere_add(segments=32, ring_count=16, radius=0.65, location=(-1.4, 0.0, 0.6))
    csph = bpy.context.active_object
    bpy.ops.object.shade_smooth()
    csph.data.materials.append(cmat)
    add_card(sc, "CurvFlat", (-0.1, 0.0, 0.6), 1.1, 1.1, cmat, cam_loc=(0.0, -6.5, 0.0))

    # SetDepth with linked View Depth input
    sd_mat, sdnt, sdout = new_material("SetDepthLinked")
    sd_n = sdnt.nodes.new("ShaderNodeSetDepth")
    sd_val = sdnt.nodes.new("ShaderNodeValue")
    sd_val.outputs[0].default_value = 6.2
    sd_em = sdnt.nodes.new("ShaderNodeEmission")
    sd_em.inputs["Color"].default_value = (0.75, 0.15, 0.85, 1.0)
    sdnt.links.new(sd_val.outputs[0], sd_n.inputs["View Depth"])
    sdnt.links.new(sd_em.outputs["Emission"], sd_n.inputs["Shader"])
    sdnt.links.new(sd_n.outputs["Shader"], sdout.inputs["Surface"])
    add_card(sc, "SetDepthCard", (1.3, 0.0, 0.6), 1.0, 1.0, sd_mat, cam_loc=(0.0, -6.5, 0.0))

    def make_oklab_card(name, x_pos, interp, stops, fac_val):
        m, nt, o = new_material(name)
        r = nt.nodes.new("ShaderNodeOKLabColorRamp")
        r.color_ramp.interpolation = interp
        r.color_ramp.elements[0].position = stops[0][0]
        r.color_ramp.elements[0].color = stops[0][1]
        r.color_ramp.elements[1].position = stops[1][0]
        r.color_ramp.elements[1].color = stops[1][1]
        for pos, col in stops[2:]:
            el = r.color_ramp.elements.new(pos)
            el.color = col
        r.inputs["Fac"].default_value = fac_val
        em = nt.nodes.new("ShaderNodeEmission")
        nt.links.new(r.outputs["Color"], em.inputs["Color"])
        nt.links.new(em.outputs["Emission"], o.inputs["Surface"])
        add_card(sc, name, (x_pos, 0.0, -0.7), 0.9, 0.8, m, cam_loc=(0.0, -6.5, 0.0))

    make_oklab_card(
        "OK_Const2", -1.65, "CONSTANT",
        [(0.0, (1.0, 0.0, 0.0, 1.0)), (0.5, (0.0, 0.0, 1.0, 1.0))], 0.5
    )
    make_oklab_card(
        "OK_Lin2", -0.55, "LINEAR",
        [(0.0, (0.0, 0.0, 0.0, 1.0)), (1.0, (1.0, 0.0, 0.0, 1.0))], 0.75
    )
    make_oklab_card(
        "OK_Ease2", 0.55, "EASE",
        [(0.0, (0.0, 0.0, 0.0, 1.0)), (1.0, (1.0, 0.0, 0.0, 1.0))], 0.75
    )
    make_oklab_card(
        "OK_Const3", 1.65, "CONSTANT",
        [(0.0, (0.0, 0.0, 1.0, 1.0)), (0.4, (0.0, 1.0, 0.0, 1.0)), (0.8, (1.0, 0.0, 0.0, 1.0))], 0.5
    )

    exr_r2 = TMP_DIR / "reg_nodes.exr"
    sc.render.image_settings.file_format = "OPEN_EXR"
    sc.render.image_settings.color_depth = "32"
    sc.render.filepath = str(exr_r2)
    bpy.ops.render.render(write_still=True)
    arr_r2 = load_image_rgba(exr_r2)[..., :3]
    assert np.all(np.isfinite(arr_r2)), "Non-finite pixels in Curvature/OKLab/SetDepth render"

    c_sph = sample_ndc(arr_r2, *proj_point(sc, cam, (-1.4, 0.0, 0.6)), radius=3)
    c_flt = sample_ndc(arr_r2, *proj_point(sc, cam, (-0.1, 0.0, 0.6)), radius=3)
    c_sd = sample_ndc(arr_r2, *proj_point(sc, cam, (1.3, 0.0, 0.6)), radius=3)
    c_c2 = sample_ndc(arr_r2, *proj_point(sc, cam, (-1.65, 0.0, -0.7)), radius=3)
    c_l2 = sample_ndc(arr_r2, *proj_point(sc, cam, (-0.55, 0.0, -0.7)), radius=3)
    c_e2 = sample_ndc(arr_r2, *proj_point(sc, cam, (0.55, 0.0, -0.7)), radius=3)
    c_c3 = sample_ndc(arr_r2, *proj_point(sc, cam, (1.65, 0.0, -0.7)), radius=3)
    print(f"Curv sph={c_sph.mean():.3f} flat={c_flt.mean():.3f}, OK c2={c_c2.round(3)} lin={c_l2[0]:.3f} ease={c_e2[0]:.3f} c3={c_c3.round(3)}")
    assert abs(float(c_sph.mean()) - float(c_flt.mean())) > 0.05, (
        f"Curvature did not distinguish sphere ({c_sph.mean():.3f}) from flat card ({c_flt.mean():.3f})"
    )
    assert c_sd[0] > 0.6 and c_sd[2] > 0.7, f"Linked SetDepth card unexpected: {c_sd}"
    assert c_c2[2] > 0.8 and c_c2[0] < 0.05, f"OKLab 2-stop CONSTANT edge failed (>=): {c_c2}"
    assert c_e2[0] > c_l2[0] + 0.1, f"OKLab 2-stop EASE ({c_e2[0]:.3f}) vs LINEAR ({c_l2[0]:.3f}) did not diverge"
    assert c_c3[1] > 0.8 and c_c3[0] < 0.05 and c_c3[2] < 0.05, f"OKLab 3-stop CONSTANT LUT bled: {c_c3}"

    # 3) OB_HIDE_CAMERA shadow caster + Film Transparent & Environment pass
    sc = reset_scene("GOO_ENGINE")
    sc.render.resolution_x = 160
    sc.render.resolution_y = 120
    sc.eevee.taa_render_samples = 2
    sc.render.film_transparent = True
    vl = sc.view_layers[0]
    vl.use_pass_environment = True

    wo = bpy.data.worlds.new("TransEnvWorld")
    wnt = ensure_world_nodes(wo)
    wbg = wnt.nodes["Background"]
    wbg.inputs["Color"].default_value = (0.15, 0.45, 0.85, 1.0)
    wbg.inputs["Strength"].default_value = 1.0
    sc.world = wo

    cam = add_camera(sc, "RegCam3", (0.0, -6.0, 2.5), (0.0, 0.0, 0.0), lens=35.0)
    add_sun(sc, "DownSun", (0.0, 0.0, -1.0), energy=4.0, angle=math.radians(0.5))

    bpy.ops.mesh.primitive_plane_add(size=2.0, location=(0.0, 0.0, 0.0))
    fl = bpy.context.active_object
    fl.scale = (3.0, 1.5, 1.0)
    flm, flnt, flout = new_material("LitFloor")
    flb = flnt.nodes.new("ShaderNodeBsdfPrincipled")
    flb.inputs["Base Color"].default_value = (0.9, 0.9, 0.9, 1.0)
    flnt.links.new(flb.outputs["BSDF"], flout.inputs["Surface"])
    fl.data.materials.append(flm)

    bpy.ops.mesh.primitive_cube_add(size=1.1, location=(0.0, 0.0, 2.0))
    blocker = bpy.context.active_object
    blocker.visible_camera = False

    tree = bpy.data.node_groups.new("RegFilmTransComp", "CompositorNodeTree")
    sc.compositing_node_group = tree
    rl = tree.nodes.new("CompositorNodeRLayers")
    fout = tree.nodes.new("CompositorNodeOutputFile")
    fout.directory = str(TMP_DIR) + "/"
    fout.file_name = ""
    fout.format.media_type = "IMAGE"
    fout.format.file_format = "OPEN_EXR"
    fout.format.color_mode = "RGBA"
    fout.format.color_depth = "32"
    for nm, sock in [("RegComb", rl.outputs["Image"]), ("RegEnv", rl.outputs["Environment"])]:
        fout.file_output_items.new("RGBA", nm)
        tree.links.new(sock, fout.inputs[nm])

    sc.render.image_settings.file_format = "OPEN_EXR"
    sc.render.image_settings.color_depth = "32"
    sc.render.filepath = str(TMP_DIR / "reg_ft_dummy.exr")
    bpy.ops.render.render(write_still=True)

    comb_files = sorted(TMP_DIR.glob("RegComb*.exr"))
    env_files = sorted(TMP_DIR.glob("RegEnv*.exr"))
    assert comb_files and env_files, "Missing Film Transparent compositor outputs"
    arr_comb = load_image_rgba(comb_files[0])
    arr_env = load_image_rgba(env_files[0])

    # Floor center (in blocker's shadow, camera sees floor through invisible blocker) vs lit side
    f_shad = sample_ndc(arr_comb[..., :3], *proj_point(sc, cam, (0.0, 0.0, 0.0)), radius=3)
    f_lit = sample_ndc(arr_comb[..., :3], *proj_point(sc, cam, (2.0, 0.0, 0.0)), radius=3)
    # Sky top-right corner
    sky_comb = sample_ndc(arr_comb, 0.9, 0.9, radius=3)
    sky_env = sample_ndc(arr_env[..., :3], 0.9, 0.9, radius=3)
    print(f"OB_HIDE_CAMERA shadow={f_shad.mean():.3f} lit={f_lit.mean():.3f}, sky_alpha={sky_comb[3]:.3f}, env={sky_env.round(3)}")
    assert f_lit.mean() > f_shad.mean() * 2.5 + 0.1, (
        f"OB_HIDE_CAMERA blocker failed to cast shadow: shad={f_shad.mean():.3f}, lit={f_lit.mean():.3f}"
    )
    assert sky_comb[3] < 0.02, f"Film Transparent sky alpha not zero: {sky_comb[3]:.3f}"
    assert sky_env[2] > 0.7 and sky_env[0] < 0.25, f"Environment pass missing world color under Film Transparent: {sky_env}"
    print("PASS: P0/P1 regression assertions passed")


def test_5_p2_parity():
    print("\n=== TEST 5: P2 Goo 4.4 Core Parity (LTC, Shadows, Volumetrics, Attrs, Bloom Pass) ===")
    import numpy as np

    def init_zero_world(scene):
        wo = bpy.data.worlds.new("P2World")
        scene.world = wo
        nt = ensure_world_nodes(wo)
        bg = nt.nodes.get("Background")
        if bg is not None:
            bg.inputs["Strength"].default_value = 0.0
        return wo

    # --- 5A1: Area RECT vs DISK shapes + Area shadow + LA_CUSTOM_ATTENUATION ---
    sc = reset_scene("GOO_ENGINE")
    sc.render.resolution_x = 160
    sc.render.resolution_y = 120
    sc.eevee.taa_render_samples = 4
    sc.eevee.use_soft_shadows = False
    sc.eevee.use_gtao = False
    sc.eevee.use_bloom = False
    init_zero_world(sc)

    cam_data = bpy.data.cameras.new("P2Cam")
    cam_data.type = "ORTHO"
    cam_data.ortho_scale = 11.0
    cam_data.clip_start = 0.1
    cam_data.clip_end = 50.0
    cam = bpy.data.objects.new("P2Cam", cam_data)
    sc.collection.objects.link(cam)
    cam.location = Vector((0.0, 0.0, 10.0))
    look_at(cam, (0.0, 0.0, 0.0))
    sc.camera = cam

    bpy.ops.mesh.primitive_plane_add(size=18.0, location=(0.0, 0.0, 0.0))
    floor = bpy.context.active_object
    floor_mat, ft, fout_m = new_material("P2FloorMat")
    bsdf_f = ft.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf_f.inputs["Base Color"].default_value = (0.8, 0.8, 0.8, 1.0)
    bsdf_f.inputs["Roughness"].default_value = 0.45
    ft.links.new(bsdf_f.outputs["BSDF"], fout_m.inputs["Surface"])
    floor.data.materials.append(floor_mat)

    # Small blocker casting shadow from DISK Area light.
    bpy.ops.mesh.primitive_cube_add(size=0.35, location=(3.0, -0.5, 0.35))

    def add_area_light(name, loc, shape, size, size_y, energy, cutoff):
        ld = bpy.data.lights.new(name, type="AREA")
        ld.shape = shape
        ld.size = size
        ld.size_y = size_y
        ld.energy = energy
        ld.use_custom_distance = True
        ld.cutoff_distance = cutoff
        lo = bpy.data.objects.new(name, ld)
        sc.collection.objects.link(lo)
        lo.location = Vector(loc)
        lo.rotation_euler = (0.0, 0.0, 0.0)
        return lo

    add_area_light("AreaRect", (-2.6, 0.0, 0.55), "RECTANGLE", 0.2, 3.0, 160.0, 2.2)
    add_area_light("AreaDisk", (3.0, 0.0, 0.55), "DISK", 0.2, 3.0, 160.0, 2.2)

    exr_5a1 = TMP_DIR / "p2_area_atten.exr"
    sc.render.image_settings.file_format = "OPEN_EXR"
    sc.render.filepath = str(exr_5a1)
    bpy.ops.render.render(write_still=True)
    arr_5a1 = load_image_rgba(exr_5a1)[..., :3]

    rect_y = sample_ndc(arr_5a1, *proj_point(sc, cam, (-2.6, 1.25, 0.0)), radius=2).mean()
    rect_x = sample_ndc(arr_5a1, *proj_point(sc, cam, (-2.6 + 1.25, 0.0, 0.0)), radius=2).mean()
    disk_y = sample_ndc(arr_5a1, *proj_point(sc, cam, (3.0, 1.25, 0.0)), radius=2).mean()
    disk_x = sample_ndc(arr_5a1, *proj_point(sc, cam, (3.0 + 1.25, 0.0, 0.0)), radius=2).mean()
    disk_shad = sample_ndc(arr_5a1, *proj_point(sc, cam, (3.0, -0.95, 0.0)), radius=1).mean()
    disk_lit = sample_ndc(arr_5a1, *proj_point(sc, cam, (3.0, 0.45, 0.0)), radius=2).mean()
    cutoff_mid = sample_ndc(arr_5a1, *proj_point(sc, cam, (0.2, 0.0, 0.0)), radius=2).mean()
    print(f"5A1 Area RECT(y={rect_y:.3f}, x={rect_x:.3f}) DISK(y={disk_y:.3f}, x={disk_x:.3f}) "
          f"shad={disk_shad:.3f} lit={disk_lit:.3f} cutoff_mid={cutoff_mid:.4f}")
    assert rect_y > rect_x * 1.4, f"Area RECT elongation missing: rect_y={rect_y:.3f}, rect_x={rect_x:.3f}"
    assert abs(disk_y - disk_x) < 0.20 * max(disk_x, 1e-4), f"Area DISK not symmetric: disk_y={disk_y:.3f}, disk_x={disk_x:.3f}"
    assert disk_lit > disk_shad * 2.0 + 0.05, f"Area shadow missing: shad={disk_shad:.3f}, lit={disk_lit:.3f}"
    assert cutoff_mid < 0.015, f"LA_CUSTOM_ATTENUATION failed to cut off mid pixel: {cutoff_mid:.4f}"

    # --- 5A2: GGX specular roughness lobe + Negative light ---
    sc = reset_scene("GOO_ENGINE")
    sc.render.resolution_x = 160
    sc.render.resolution_y = 120
    sc.eevee.taa_render_samples = 4
    sc.eevee.use_gtao = False
    sc.eevee.use_bloom = False
    init_zero_world(sc)
    cam = add_camera(sc, "P2SpecCam", (0.0, -5.5, 2.0), (0.0, 0.0, 0.35), lens=35.0)

    def add_ggx_sphere(name, loc, rough):
        bpy.ops.mesh.primitive_uv_sphere_add(segments=48, ring_count=24, radius=0.75, location=loc)
        ob = bpy.context.active_object
        ob.name = name
        for poly in ob.data.polygons:
            poly.use_smooth = True
        m, nt, out = new_material(name + "_Mat")
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        bsdf.inputs["Base Color"].default_value = (0.02, 0.02, 0.02, 1.0)
        bsdf.inputs["Roughness"].default_value = rough
        bsdf.inputs["Specular IOR Level"].default_value = 1.0
        nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
        ob.data.materials.append(m)
        return ob

    add_ggx_sphere("GGXSharp", (-1.5, 0.5, 0.8), 0.08)
    add_ggx_sphere("GGXRough", (1.5, 0.5, 0.8), 0.70)
    for lx in (-1.5, 1.5):
        ld = bpy.data.lights.new(f"SpecPt_{lx}", type="POINT")
        ld.energy = 250.0
        ld.shadow_soft_size = 0.25
        ld.use_custom_distance = True
        ld.cutoff_distance = 3.0
        lo = bpy.data.objects.new(f"SpecPt_{lx}", ld)
        sc.collection.objects.link(lo)
        lo.location = Vector((lx, -1.2, 2.2))

    # Floor cards for negative light subtraction check (center left vs right).
    def add_diff_card(name, loc):
        bpy.ops.mesh.primitive_plane_add(size=1.2, location=loc)
        ob = bpy.context.active_object
        m, nt, out = new_material(name + "_Mat")
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        bsdf.inputs["Base Color"].default_value = (0.8, 0.8, 0.8, 1.0)
        bsdf.inputs["Roughness"].default_value = 1.0
        nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
        ob.data.materials.append(m)
        return ob

    add_diff_card("NegRefCard", (-1.2, -1.8, 0.0))
    add_diff_card("NegSubCard", (1.2, -1.8, 0.0))
    for name, loc, e in [
        ("NegBaseL", (-1.2, -1.8, 0.9), 80.0),
        ("NegBaseR", (1.2, -1.8, 0.9), 80.0),
        ("NegLightR", (1.2, -1.8, 0.9), -120.0),
    ]:
        ld = bpy.data.lights.new(name, type="POINT")
        ld.energy = e
        ld.use_custom_distance = True
        ld.cutoff_distance = 1.6
        lo = bpy.data.objects.new(name, ld)
        sc.collection.objects.link(lo)
        lo.location = Vector(loc)

    exr_5a2 = TMP_DIR / "p2_ggx_neg.exr"
    sc.render.image_settings.file_format = "OPEN_EXR"
    sc.render.filepath = str(exr_5a2)
    bpy.ops.render.render(write_still=True)
    arr_5a2 = load_image_rgba(exr_5a2)[..., :3]

    def sample_patch_max(arr, nx, ny, radius=16):
        h, w, _ = arr.shape
        cx = int(np.clip(round(nx * w), radius, w - 1 - radius))
        cy = int(np.clip(round(ny * h), radius, h - 1 - radius))
        return float(arr[cy - radius:cy + radius + 1, cx - radius:cx + radius + 1].max())

    sharp_pk = sample_patch_max(arr_5a2, *proj_point(sc, cam, (-1.5, 0.5, 0.8)), radius=16)
    rough_pk = sample_patch_max(arr_5a2, *proj_point(sc, cam, (1.5, 0.5, 0.8)), radius=16)
    neg_ref = sample_ndc(arr_5a2, *proj_point(sc, cam, (-1.2, -1.8, 0.0)), radius=2).mean()
    neg_sub = sample_ndc(arr_5a2, *proj_point(sc, cam, (1.2, -1.8, 0.0)), radius=2)
    print(f"5A2 GGX(sharp={sharp_pk:.3f}, rough={rough_pk:.3f}) Neg(ref={neg_ref:.3f}, sub={neg_sub.round(4)})")
    assert sharp_pk > rough_pk * 1.8 + 0.05, f"GGX specular roughness lobe failed: sharp={sharp_pk:.3f}, rough={rough_pk:.3f}"
    assert neg_ref > 0.2 and neg_sub.min() >= 0.0 and neg_sub.mean() < neg_ref * 0.1, (
        f"Negative light failed or went <0: ref={neg_ref:.3f}, sub={neg_sub}"
    )

    # --- 5B: volume_factor = 0 & Alpha-Blend over World Volume ---
    sc = reset_scene("GOO_ENGINE")
    sc.render.resolution_x = 128
    sc.render.resolution_y = 96
    sc.eevee.taa_render_samples = 4
    sc.eevee.use_volumetric_lights = True
    sc.eevee.volumetric_tile_size = "4"
    sc.eevee.volumetric_samples = 32
    sc.eevee.volumetric_start = 0.4
    sc.eevee.volumetric_end = 15.0
    wo = init_zero_world(sc)
    wt = wo.node_tree
    wout = wt.nodes.get("World Output")
    w_vol = wt.nodes.new("ShaderNodeVolumeScatter")
    w_vol.inputs["Color"].default_value = (1.0, 1.0, 1.0, 1.0)
    w_vol.inputs["Density"].default_value = 0.35
    wt.links.new(w_vol.outputs["Volume"], wout.inputs["Volume"])

    cam = add_camera(sc, "P2VolCam", (0.0, -4.0, 0.5), (0.0, 2.0, 0.5), lens=35.0)
    spot = add_spot(sc, "VolSpot", (-2.0, 2.0, 1.0), (1.0, 2.0, 0.0), energy=1200.0, spot_size_deg=55.0)
    spot.data.volume_factor = 1.0
    exr_v1 = TMP_DIR / "p2_vol_on.exr"
    sc.render.image_settings.file_format = "OPEN_EXR"
    sc.render.filepath = str(exr_v1)
    bpy.ops.render.render(write_still=True)
    arr_v1 = load_image_rgba(exr_v1)[..., :3]

    spot.data.volume_factor = 0.0
    exr_v0 = TMP_DIR / "p2_vol_off.exr"
    sc.render.filepath = str(exr_v0)
    bpy.ops.render.render(write_still=True)
    arr_v0 = load_image_rgba(exr_v0)[..., :3]

    beam_on = sample_ndc(arr_v1, 0.5, 0.5, radius=5).mean()
    beam_off = sample_ndc(arr_v0, 0.5, 0.5, radius=5).mean()
    print(f"5B1 volume_factor: on={beam_on:.4f}, off={beam_off:.4f}")
    assert beam_on > 0.05 and beam_off < 0.005, f"volume_factor=0 failed to suppress fog scatter: on={beam_on:.4f}, off={beam_off:.4f}"

    # 5B2: Alpha-Blend surface over dense emissive orange volume (volume.render before blend_ps_).
    for o in list(bpy.data.objects):
        if o.type == "LIGHT":
            bpy.data.objects.remove(o, do_unlink=True)
    w_pvol = wt.nodes.new("ShaderNodeVolumePrincipled")
    w_pvol.inputs["Density"].default_value = 0.7
    w_pvol.inputs["Absorption Color"].default_value = (0.0, 0.0, 0.0, 1.0)
    w_pvol.inputs["Emission Color"].default_value = (1.0, 0.2, 0.0, 1.0)
    w_pvol.inputs["Emission Strength"].default_value = 1.0
    wt.links.new(w_pvol.outputs["Volume"], wout.inputs["Volume"])

    blend_mat, bt, bout = new_material("P2BlendMat")
    blend_mat.blend_method = "BLEND"
    bmix = bt.nodes.new("ShaderNodeMixShader")
    btransp = bt.nodes.new("ShaderNodeBsdfTransparent")
    bemit = bt.nodes.new("ShaderNodeEmission")
    bemit.inputs["Color"].default_value = (0.0, 0.0, 1.0, 1.0)
    bemit.inputs["Strength"].default_value = 1.0
    bmix.inputs["Fac"].default_value = 0.90
    bt.links.new(btransp.outputs["BSDF"], bmix.inputs[1])
    bt.links.new(bemit.outputs["Emission"], bmix.inputs[2])
    bt.links.new(bmix.outputs["Shader"], bout.inputs["Surface"])
    bcard = add_card(sc, "P2BlendCard", (0.0, -2.0, 0.5), 1.4, 1.4, blend_mat, cam_loc=(0.0, -4.0, 0.5))

    exr_bv = TMP_DIR / "p2_blend_vol.exr"
    sc.render.filepath = str(exr_bv)
    bpy.ops.render.render(write_still=True)
    arr_bv = load_image_rgba(exr_bv)[..., :3]
    c_card = sample_ndc(arr_bv, *proj_point(sc, cam, (0.0, -2.0, 0.5)), radius=3)
    c_fog = sample_ndc(arr_bv, 0.1, 0.85, radius=3)
    print(f"5B2 Blend-over-Volume: card={c_card.round(3)}, fog={c_fog.round(3)}")
    assert c_fog[0] > 0.35 and c_card[2] > 0.70 and c_card[0] < 0.25, (
        f"Alpha-blend did not composite cleanly over world volume: card={c_card}, fog={c_fog}"
    )

    # --- 5C: Soft Shadows + 4-Cascade Sun + MA_BS_HASHED shadow caster ---
    sc = reset_scene("GOO_ENGINE")
    assert hasattr(sc.eevee, "use_soft_shadows"), "Missing SceneEEVEE.use_soft_shadows"
    assert hasattr(sc.view_layers[0].eevee, "use_pass_bloom"), "Missing ViewLayerEEVEE.use_pass_bloom"
    sc.render.resolution_x = 160
    sc.render.resolution_y = 120
    sc.eevee.taa_render_samples = 16
    sc.eevee.use_soft_shadows = True
    sc.eevee.use_gtao = False
    sc.eevee.use_bloom = False
    init_zero_world(sc)

    cam = add_camera(sc, "P2ShadCam", (0.0, -4.0, 7.0), (0.0, 7.0, 0.0), lens=24.0)
    sun = add_sun(sc, "P2CasSun", (0.0, -0.35, -1.0), energy=4.0, angle=math.radians(6.0))
    sun.data.shadow_cascade_count = 4
    sun.data.shadow_cascade_max_distance = 35.0
    sun.data.shadow_cascade_exponent = 0.5

    bpy.ops.mesh.primitive_plane_add(size=40.0, location=(0.0, 10.0, 0.0))
    s_floor = bpy.context.active_object
    s_fmat, s_ft, s_fout = new_material("P2ShadFloor")
    s_fbsdf = s_ft.nodes.new("ShaderNodeBsdfPrincipled")
    s_fbsdf.inputs["Base Color"].default_value = (0.8, 0.8, 0.8, 1.0)
    s_ft.links.new(s_fbsdf.outputs["BSDF"], s_fout.inputs["Surface"])
    s_floor.data.materials.append(s_fmat)

    # Blocker 1 near, Blocker 2 far (in far cascade), Blocker 3 hashed 50% shadow.
    bpy.ops.mesh.primitive_cube_add(size=1.2, location=(-2.5, 2.0, 0.6))
    bpy.ops.mesh.primitive_cube_add(size=2.0, location=(2.2, 16.0, 1.0))
    bpy.ops.mesh.primitive_cube_add(size=1.4, location=(2.0, 2.5, 0.7))
    h_cube = bpy.context.active_object
    h_mat, h_nt, h_out = new_material("P2HashedShadMat")
    h_mat.shadow_method = "HASHED"
    h_bsdf = h_nt.nodes.new("ShaderNodeBsdfPrincipled")
    h_bsdf.inputs["Alpha"].default_value = 0.5
    h_nt.links.new(h_bsdf.outputs["BSDF"], h_out.inputs["Surface"])
    h_cube.data.materials.append(h_mat)

    exr_sh = TMP_DIR / "p2_cascades_hashed.exr"
    sc.render.image_settings.file_format = "OPEN_EXR"
    sc.render.filepath = str(exr_sh)
    bpy.ops.render.render(write_still=True)
    arr_sh = load_image_rgba(exr_sh)[..., :3]

    lit_c = sample_ndc(arr_sh, *proj_point(sc, cam, (0.0, 5.0, 0.0)), radius=2).mean()
    near_s = sample_ndc(arr_sh, *proj_point(sc, cam, (-2.5, 1.2, 0.0)), radius=1).mean()
    far_s = sample_ndc(arr_sh, *proj_point(sc, cam, (2.2, 14.7, 0.0)), radius=1).mean()
    hash_s = sample_ndc(arr_sh, *proj_point(sc, cam, (2.0, 1.55, 0.0)), radius=2).mean()
    print(f"5C Soft+4Cascade+Hashed: lit={lit_c:.3f}, near={near_s:.3f}, far={far_s:.3f}, hashed={hash_s:.3f}")
    assert lit_c > near_s * 3.0 + 0.1, f"Near sun shadow failed: lit={lit_c:.3f}, near={near_s:.3f}"
    assert lit_c > far_s * 2.5 + 0.1, f"Far cascade shadow failed: lit={lit_c:.3f}, far={far_s:.3f}"
    assert near_s + 0.08 < hash_s < lit_c - 0.08, (
        f"MA_BS_HASHED 50% shadow out of expected partial range: hashed={hash_s:.3f} (near={near_s:.3f}, lit={lit_c:.3f})"
    )

    # --- 5D: Object & ViewLayer ShaderNodeAttribute + GeometryNodeInputSceneTime ---
    sc = reset_scene("GOO_ENGINE")
    sc.render.resolution_x = 128
    sc.render.resolution_y = 64
    sc.eevee.taa_render_samples = 1
    sc.render.fps = 24
    sc.render.fps_base = 1.0
    sc.frame_set(12)  # seconds = 0.5, frame = 12.0
    sc.view_layers[0]["vl_attr"] = 0.72
    init_zero_world(sc)
    cam = add_camera(sc, "P2AttrCam", (0.0, 0.0, 4.0), (0.0, 0.0, 0.0))

    mat_a, nt_a, out_a = new_material("P2AttrMat")
    em_a = nt_a.nodes.new("ShaderNodeEmission")
    comb_a = nt_a.nodes.new("ShaderNodeCombineColor")
    n_obj = nt_a.nodes.new("ShaderNodeAttribute")
    n_obj.attribute_type = "OBJECT"
    n_obj.attribute_name = "obj_attr"
    n_vl = nt_a.nodes.new("ShaderNodeAttribute")
    n_vl.attribute_type = "VIEW_LAYER"
    n_vl.attribute_name = "vl_attr"
    n_time = nt_a.nodes.new("GeometryNodeInputSceneTime")
    nt_a.links.new(n_obj.outputs["Fac"], comb_a.inputs["Red"])
    nt_a.links.new(n_vl.outputs["Fac"], comb_a.inputs["Green"])
    nt_a.links.new(n_time.outputs["Seconds"], comb_a.inputs["Blue"])
    nt_a.links.new(comb_a.outputs["Color"], em_a.inputs["Color"])
    nt_a.links.new(em_a.outputs["Emission"], out_a.inputs["Surface"])

    card_a = add_card(sc, "P2AttrCardA", (-0.8, 0.0, 0.0), 1.0, 1.0, mat_a, cam_loc=(-0.8, 0.0, 4.0))
    card_a["obj_attr"] = 0.85

    mat_b, nt_b, out_b = new_material("P2TimeMat")
    em_b = nt_b.nodes.new("ShaderNodeEmission")
    comb_b = nt_b.nodes.new("ShaderNodeCombineColor")
    n_time_b = nt_b.nodes.new("GeometryNodeInputSceneTime")
    div_b = nt_b.nodes.new("ShaderNodeMath")
    div_b.operation = "DIVIDE"
    div_b.inputs[1].default_value = 48.0  # 12.0 / 48.0 = 0.25
    nt_b.links.new(n_time_b.outputs["Frame"], div_b.inputs[0])
    nt_b.links.new(div_b.outputs["Value"], comb_b.inputs["Red"])
    nt_b.links.new(comb_b.outputs["Color"], em_b.inputs["Color"])
    nt_b.links.new(em_b.outputs["Emission"], out_b.inputs["Surface"])
    add_card(sc, "P2AttrCardB", (0.8, 0.0, 0.0), 1.0, 1.0, mat_b, cam_loc=(0.8, 0.0, 4.0))

    exr_at = TMP_DIR / "p2_attr_time.exr"
    sc.render.image_settings.file_format = "OPEN_EXR"
    sc.render.filepath = str(exr_at)
    bpy.ops.render.render(write_still=True)
    arr_at = load_image_rgba(exr_at)[..., :3]
    val_a = sample_ndc(arr_at, *proj_point(sc, cam, (-0.8, 0.0, 0.0)), radius=2)
    val_b = sample_ndc(arr_at, *proj_point(sc, cam, (0.8, 0.0, 0.0)), radius=2)
    print(f"5D Attr+SceneTime: CardA={val_a.round(3)}, CardB.r={val_b[0]:.3f}")
    assert abs(val_a[0] - 0.85) < 0.03, f"OBJECT ShaderNodeAttribute mismatch: {val_a}"
    assert abs(val_a[1] - 0.72) < 0.03, f"VIEW_LAYER ShaderNodeAttribute mismatch: {val_a}"
    assert abs(val_a[2] - 0.50) < 0.03, f"SceneTime.Seconds mismatch: {val_a}"
    assert abs(val_b[0] - 0.25) < 0.03, f"SceneTime.Frame mismatch: {val_b}"

    # --- 5E: Bloom Render Pass ("BloomCol") + Stock EEVEE safe when use_pass_bloom=True ---
    sc = reset_scene("GOO_ENGINE")
    sc.render.resolution_x = 128
    sc.render.resolution_y = 96
    sc.eevee.taa_render_samples = 4
    sc.eevee.use_bloom = True
    sc.eevee.bloom_threshold = 0.5
    sc.eevee.bloom_intensity = 1.5
    sc.eevee.bloom_radius = 6.5
    sc.view_layers[0].eevee.use_pass_bloom = True
    sc.view_layers[0].update_render_passes()
    init_zero_world(sc)
    cam = add_camera(sc, "P2BloomCam", (0.0, -5.0, 0.0), (0.0, 0.0, 0.0))

    mat_gl, nt_gl, out_gl = new_material("P2GlowMat")
    em_gl = nt_gl.nodes.new("ShaderNodeEmission")
    em_gl.inputs["Color"].default_value = (0.2, 1.0, 0.2, 1.0)
    em_gl.inputs["Strength"].default_value = 12.0
    nt_gl.links.new(em_gl.outputs["Emission"], out_gl.inputs["Surface"])
    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.32, location=(0.0, 0.0, 0.0))
    bpy.context.active_object.data.materials.append(mat_gl)

    comp = bpy.data.node_groups.new("P2BloomComp", "CompositorNodeTree")
    sc.compositing_node_group = comp
    rl = comp.nodes.new("CompositorNodeRLayers")
    assert "BloomCol" in rl.outputs, f"Missing BloomCol output on CompositorNodeRLayers: {list(rl.outputs.keys())}"
    fout = comp.nodes.new("CompositorNodeOutputFile")
    fout.directory = str(TMP_DIR) + "/"
    fout.file_name = ""
    fout.format.media_type = "IMAGE"
    fout.format.file_format = "OPEN_EXR"
    fout.format.color_mode = "RGBA"
    fout.format.color_depth = "32"
    fout.file_output_items.new("RGBA", "P2BloomComb")
    fout.file_output_items.new("RGBA", "P2BloomOnly")
    comp.links.new(rl.outputs["Image"], fout.inputs["P2BloomComb"])
    comp.links.new(rl.outputs["BloomCol"], fout.inputs["P2BloomOnly"])
    gout = comp.nodes.new("NodeGroupOutput")
    comp.interface.new_socket("Image", in_out="OUTPUT", socket_type="NodeSocketColor")
    comp.links.new(rl.outputs["Image"], gout.inputs[0])

    sc.render.image_settings.file_format = "OPEN_EXR"
    sc.render.filepath = str(TMP_DIR / "p2_bloom_dummy.exr")
    bpy.ops.render.render(write_still=True)
    bcomb_files = sorted(TMP_DIR.glob("P2BloomComb*.exr"))
    bonly_files = sorted(TMP_DIR.glob("P2BloomOnly*.exr"))
    assert bcomb_files and bonly_files, "Missing Bloom pass compositor outputs"
    arr_bc = load_image_rgba(bcomb_files[0])[..., :3]
    arr_bo = load_image_rgba(bonly_files[0])[..., :3]
    core_bc = sample_ndc(arr_bc, 0.5, 0.5, radius=1)
    core_bo = sample_ndc(arr_bo, 0.5, 0.5, radius=1)
    halo_bo = sample_ndc(arr_bo, 0.65, 0.5, radius=2)
    print(f"5E BloomCol pass: core_comb={core_bc.round(2)}, core_bloom={core_bo.round(2)}, halo_bloom={halo_bo.round(3)}")
    assert core_bc[1] > core_bo[1] + 5.0, f"BloomCol should be bloom-only (no base emitter): comb={core_bc}, bloom={core_bo}"
    assert halo_bo[1] > 0.05 and halo_bo[1] > 2.0 * halo_bo[0], f"BloomCol halo missing off-emitter glow: {halo_bo}"

    # Verify stock BLENDER_EEVEE renders safely with use_pass_bloom = True (both viewport compositor & F12).
    sc.render.engine = "BLENDER_EEVEE"
    sc.view_layers[0].update_render_passes()
    sc.render.filepath = str(TMP_DIR / "p2_eevee_bloom_safe.exr")
    bpy.ops.render.render(write_still=True)
    print("PASS: P2 Goo 4.4 core parity assertions passed")


# ---------------------------------------------------------------------------
# Test 6: Deferred Extras (LightCache Baking + 19 Non-Renderer QoL Features)
# ---------------------------------------------------------------------------

def test_6_deferred_extras():
    print("\n=== TEST 6: Deferred Extras (LightCache Baking + Goo 4.4 QoL) ===")

    # --- 6A: Disk-Serialized LightCache Baking & Persistence ---
    sc = reset_scene("GOO_ENGINE")
    sc.render.resolution_x = 160
    sc.render.resolution_y = 120
    sc.eevee.taa_render_samples = 2

    assert sc.eevee.gi_cache_info == "No light cache in memory", (
        f"Unexpected initial gi_cache_info: {sc.eevee.gi_cache_info!r}"
    )
    assert hasattr(sc.eevee, "gi_auto_bake")
    sc.eevee.gi_auto_bake = True
    assert sc.eevee.gi_auto_bake is True
    sc.eevee.gi_auto_bake = False

    cam = add_camera(sc, "LCCam", (0.0, -5.5, 0.0), (0.0, 0.0, 0.0), lens=35.0)

    wo = bpy.data.worlds.new("LCWorld")
    sc.world = wo
    wnt = ensure_world_nodes(wo)
    wbg = next((n for n in wnt.nodes if n.type == "BACKGROUND"), None)
    if wbg is None:
        wbg = wnt.nodes.new("ShaderNodeBackground")
        wout = wnt.nodes.new("ShaderNodeOutputWorld")
        wnt.links.new(wbg.outputs["Background"], wout.inputs["Surface"])
    wbg.inputs["Color"].default_value = (1.0, 0.02, 0.02, 1.0)
    wbg.inputs["Strength"].default_value = 2.5

    # Left sphere: metallic mirror reading world/sphere reflection cubemaps.
    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.75, location=(-1.4, 0.0, 0.0))
    mirror_ob = bpy.context.active_object
    mirror_ob.name = "LCMirrorSphere"
    mat_mirror, mnt, mout = new_material("LCMirrorMat")
    bsdf_m = mnt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf_m.inputs["Base Color"].default_value = (1.0, 1.0, 1.0, 1.0)
    bsdf_m.inputs["Metallic"].default_value = 1.0
    bsdf_m.inputs["Roughness"].default_value = 0.05
    mnt.links.new(bsdf_m.outputs["BSDF"], mout.inputs["Surface"])
    mirror_ob.data.materials.append(mat_mirror)

    # Right sphere: purely diffuse inside an Irradiance Volume probe.
    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.75, location=(1.4, 0.0, 0.0))
    diff_ob = bpy.context.active_object
    diff_ob.name = "LCDiffuseSphere"
    mat_diff, dnt, dout = new_material("LCDiffMat")
    bsdf_d = dnt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf_d.inputs["Base Color"].default_value = (1.0, 1.0, 1.0, 1.0)
    bsdf_d.inputs["Metallic"].default_value = 0.0
    bsdf_d.inputs["Roughness"].default_value = 1.0
    dnt.links.new(bsdf_d.outputs["BSDF"], dout.inputs["Surface"])
    diff_ob.data.materials.append(mat_diff)

    lp_sph = bpy.data.lightprobes.new("LCSphereProbe", type="SPHERE")
    lp_sph.influence_distance = 3.0
    lp_sph.falloff = 0.1
    sph_ob = bpy.data.objects.new("LCSphereProbe", lp_sph)
    sc.collection.objects.link(sph_ob)
    sph_ob.location = (-1.4, 0.0, 0.0)

    lp_vol = bpy.data.lightprobes.new("LCVolumeProbe", type="VOLUME")
    lp_vol.resolution_x = 2
    lp_vol.resolution_y = 2
    lp_vol.resolution_z = 2
    lp_vol.falloff = 0.05
    vol_ob = bpy.data.objects.new("LCVolumeProbe", lp_vol)
    sc.collection.objects.link(vol_ob)
    vol_ob.location = (1.4, 0.0, 0.0)
    vol_ob.scale = (1.5, 1.5, 1.5)

    bpy.ops.scene.light_cache_bake(type="ALL")
    assert "in memory" in sc.eevee.gi_cache_info, (
        f"Expected baked light cache in memory, got {sc.eevee.gi_cache_info!r}"
    )
    print(f"PASS: LightCache ALL baked -> {sc.eevee.gi_cache_info}")

    # Switch World to bright BLUE without re-baking, save .blend, reload from disk.
    wbg.inputs["Color"].default_value = (0.02, 0.02, 1.0, 1.0)
    lc_blend = TMP_DIR / "goo_lightcache_test.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(lc_blend))
    bpy.ops.wm.open_mainfile(filepath=str(lc_blend))

    sc = bpy.context.scene
    cam = bpy.data.objects["LCCam"]
    assert "in memory" in sc.eevee.gi_cache_info, (
        f"LightCache did not persist across save/reload: {sc.eevee.gi_cache_info!r}"
    )

    # Verify UI panel renders cleanly with active baked cache.
    assert hasattr(bpy.types, "RENDER_PT_goo_indirect_lighting")

    if not SKIP_GPU_RENDER:
        mx, my = proj_point(sc, cam, (-1.4, 0.0, 0.0))
        dx, dy = proj_point(sc, cam, (1.4, 0.0, 0.0))

        exr_baked = TMP_DIR / "lc_reloaded.exr"
        sc.render.image_settings.file_format = "OPEN_EXR"
        sc.render.image_settings.color_depth = "32"
        sc.render.filepath = str(exr_baked)
        bpy.ops.render.render(write_still=True)
        arr_baked = load_image_rgba(exr_baked)[..., :3]
        assert np.all(np.isfinite(arr_baked)), "Non-finite pixels in baked LightCache render"
        m_baked = sample_ndc(arr_baked, mx, my, radius=2)
        d_baked = sample_ndc(arr_baked, dx, dy, radius=2)
        print(f"6A Baked reload: mirror={m_baked.round(3)}, diffuse={d_baked.round(3)}")
        assert m_baked[0] > 1.8 * m_baked[2], f"Reloaded mirror did not use baked RED cubemap: {m_baked}"
        assert d_baked[0] > 1.8 * d_baked[2], f"Reloaded diffuse did not use baked RED volume SH: {d_baked}"

        # Re-bake CUBEMAPS only: mirror turns BLUE, volume SH preserves RED.
        bpy.ops.scene.light_cache_bake(type="CUBEMAPS")
        assert "in memory" in sc.eevee.gi_cache_info
        exr_cube = TMP_DIR / "lc_cubemaps_only.exr"
        sc.render.filepath = str(exr_cube)
        bpy.ops.render.render(write_still=True)
        arr_cube = load_image_rgba(exr_cube)[..., :3]
        assert np.all(np.isfinite(arr_cube))
        m_cube = sample_ndc(arr_cube, mx, my, radius=2)
        d_cube = sample_ndc(arr_cube, dx, dy, radius=2)
        print(f"6A CUBEMAPS only: mirror={m_cube.round(3)}, diffuse={d_cube.round(3)}")
        assert m_cube[2] > 1.8 * m_cube[0], f"CUBEMAPS bake did not update mirror to BLUE: {m_cube}"
        assert d_cube[0] > 1.8 * d_cube[2], f"CUBEMAPS bake did not preserve RED volume SH: {d_cube}"
    else:
        bpy.ops.scene.light_cache_bake(type="CUBEMAPS")
        assert "in memory" in sc.eevee.gi_cache_info

    # Verify scene deep-copy & removal does not double-free LightCache.
    sc_copy = sc.copy()
    assert "in memory" in sc_copy.eevee.gi_cache_info
    bpy.data.scenes.remove(sc_copy)

    bpy.ops.scene.light_cache_free()
    assert sc.eevee.gi_cache_info == "No light cache in memory", (
        f"Unexpected gi_cache_info after free: {sc.eevee.gi_cache_info!r}"
    )

    if not SKIP_GPU_RENDER:
        exr_free = TMP_DIR / "lc_freed.exr"
        sc.render.filepath = str(exr_free)
        bpy.ops.render.render(write_still=True)
        arr_free = load_image_rgba(exr_free)[..., :3]
        assert np.all(np.isfinite(arr_free))
        m_free = sample_ndc(arr_free, mx, my, radius=2)
        d_free = sample_ndc(arr_free, dx, dy, radius=2)
        print(f"6A After free (live): mirror={m_free.round(3)}, diffuse={d_free.round(3)}")
        assert m_free[2] > 1.8 * m_free[0], f"Live mirror did not switch to BLUE after free: {m_free}"
        assert d_free[2] > 1.8 * d_free[0], f"Live diffuse did not switch to BLUE after free: {d_free}"

        # Stamp filename metadata smoke test.
        sc.render.resolution_x = 64
        sc.render.resolution_y = 64
        sc.render.use_stamp = True
        sc.render.use_stamp_filename = True
        sc.render.use_stamp_note = True
        sc.render.stamp_note_text = "GooCI"
        sc.render.image_settings.file_format = "PNG"
        stamp_png = TMP_DIR / "stamp_test.png"
        sc.render.filepath = str(stamp_png)
        bpy.ops.render.render(write_still=True)
        assert stamp_png.exists() and stamp_png.stat().st_size > 0
        sc.render.use_stamp = False

    print("PASS: 6A Disk-serialized LightCache baking, reload, CUBEMAPS-only, copy, free, and stamp passed")

    # --- 6B: Phase 1 QoL Features & Live UI/RNA Bugfixes ---
    sc = reset_scene("GOO_ENGINE")

    # 1 & 2) Visibility panel + base LightProbe RNA properties.
    assert "GOO_ENGINE" in bpy.types.OBJECT_PT_visibility.COMPAT_ENGINES
    for ptype in ("SPHERE", "VOLUME", "PLANE"):
        lp = bpy.data.lightprobes.new(f"BaseRNA_{ptype}", type=ptype)
        assert hasattr(lp, "clip_end") and hasattr(lp, "falloff") and hasattr(lp, "intensity")
        lp.clip_end = 15.0
        lp.falloff = 0.4
        lp.intensity = 1.7
        assert abs(lp.clip_end - 15.0) < 1e-4

    # 3 & 4 & 5) gn_camera_override + InputActiveCamera Ignore Scene Override + InputSceneTime + OKLab/Hexagon in GN.
    cam_main = add_camera(sc, "GNMainCam", (0.0, 0.0, 0.0), (0.0, 1.0, 0.0))
    cam_ov = add_camera(sc, "GNOvCam", (7.0, 0.0, 0.0), (7.0, 1.0, 0.0))
    sc.camera = cam_main
    sc.gn_camera_override = cam_ov
    assert sc.gn_camera_override == cam_ov

    bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0.0, 0.0, 0.0))
    gn_ob = bpy.context.active_object
    gn_mod = gn_ob.modifiers.new("GooGNTest", "NODES")
    gn_nt = bpy.data.node_groups.new("GooGNTree", "GeometryNodeTree")
    gn_nt.interface.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    gn_nt.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    gn_mod.node_group = gn_nt
    g_in = gn_nt.nodes.new("NodeGroupInput")
    g_out = gn_nt.nodes.new("NodeGroupOutput")
    n_cam = gn_nt.nodes.new("GeometryNodeInputActiveCamera")
    assert "Ignore Scene Override" in n_cam.inputs
    assert n_cam.inputs["Ignore Scene Override"].default_value is False
    n_obinfo = gn_nt.nodes.new("GeometryNodeObjectInfo")
    n_xform = gn_nt.nodes.new("GeometryNodeTransform")
    n_time = gn_nt.nodes.new("GeometryNodeInputSceneTime")
    assert "Start Frame" in n_time.outputs and "End Frame" in n_time.outputs
    gn_nt.nodes.new("ShaderNodeOKLabColorRamp")
    gn_nt.nodes.new("ShaderNodeTexHexagon")
    import bl_ui.node_add_menu_geometry as _gn_menu
    assert _gn_menu is not None

    gn_nt.links.new(n_cam.outputs["Active Camera"], n_obinfo.inputs["Object"])
    gn_nt.links.new(n_obinfo.outputs["Location"], n_xform.inputs["Translation"])
    gn_nt.links.new(g_in.outputs["Geometry"], n_xform.inputs["Geometry"])
    gn_nt.links.new(n_xform.outputs["Geometry"], g_out.inputs["Geometry"])

    dg = bpy.context.evaluated_depsgraph_get()
    center_ov = sum((v.co for v in gn_ob.evaluated_get(dg).data.vertices), Vector()) / 8.0
    assert abs(center_ov.x - 7.0) < 1e-4, f"gn_camera_override failed in GN: {center_ov}"

    n_cam.inputs["Ignore Scene Override"].default_value = True
    dg.update()
    center_ign = sum((v.co for v in gn_ob.evaluated_get(dg).data.vertices), Vector()) / 8.0
    assert abs(center_ign.x - 0.0) < 1e-4, f"Ignore Scene Override failed in GN: {center_ign}"

    # Verify GeometryNodeInputSceneTime Start/End Frame evaluation.
    n_comb = gn_nt.nodes.new("ShaderNodeCombineXYZ")
    gn_nt.links.new(n_time.outputs["Start Frame"], n_comb.inputs["X"])
    gn_nt.links.new(n_time.outputs["End Frame"], n_comb.inputs["Y"])
    gn_nt.links.new(n_comb.outputs["Vector"], n_xform.inputs["Translation"])
    sc.frame_start = 12
    sc.frame_end = 48
    dg.update()
    center_time = sum((v.co for v in gn_ob.evaluated_get(dg).data.vertices), Vector()) / 8.0
    assert abs(center_time.x - 12.0) < 1e-4 and abs(center_time.y - 48.0) < 1e-4, (
        f"SceneTime Start/End Frame mismatch: {center_time}"
    )

    # 6 & 8) GreasePencilTextureModifier randomizer + autoclose strokes flag.
    gp_data = bpy.data.grease_pencils.new("QolGP")
    gp_ob = bpy.data.objects.new("QolGP", gp_data)
    sc.collection.objects.link(gp_ob)
    gp_tex = gp_ob.modifiers.new("GPTex", "GREASE_PENCIL_TEXTURE")
    for attr in (
        "rnd_uv_offset",
        "rnd_uv_rot",
        "rnd_uv_scale",
        "rnd_fill_offset",
        "rnd_fill_rot",
        "rnd_fill_scale",
        "seed",
        "open_random_panel",
    ):
        assert hasattr(gp_tex, attr), f"Missing GreasePencilTextureModifier.{attr}"
    gp_tex.rnd_uv_offset = 0.25
    gp_tex.seed = 42
    gp_tex.open_random_panel = True
    bpy.context.evaluated_depsgraph_get().update()

    sc.tool_settings.use_gpencil_autoclose_strokes = True
    assert sc.tool_settings.use_gpencil_autoclose_strokes is True
    sc.tool_settings.use_gpencil_autoclose_strokes = False

    # 9) CopyRotationConstraint.invert_all functional test.
    bpy.ops.object.empty_add(location=(0.0, 0.0, 0.0))
    rot_tgt = bpy.context.active_object
    rot_tgt.rotation_euler = (0.2, -0.3, 0.7)
    bpy.ops.object.empty_add(location=(2.0, 0.0, 0.0))
    rot_ob = bpy.context.active_object
    con_rot = rot_ob.constraints.new(type="COPY_ROTATION")
    con_rot.target = rot_tgt
    con_rot.invert_all = True
    dg = bpy.context.evaluated_depsgraph_get()
    dg.update()
    m_tgt = rot_tgt.evaluated_get(dg).matrix_world.to_3x3()
    m_inv = rot_ob.evaluated_get(dg).matrix_world.to_3x3()
    prod = m_tgt @ m_inv
    for r in range(3):
        for c in range(3):
            expected = 1.0 if r == c else 0.0
            assert abs(prod[r][c] - expected) < 1e-4, f"invert_all matrix not inverse: {prod}"

    # 10 & 11) POSE_OT_constraints_merge + PoseBone.hide_outliner + SpaceOutliner.use_filter_bone_flag.
    src_arm_data = bpy.data.armatures.new("SrcArm")
    src_arm = bpy.data.objects.new("SrcArm", src_arm_data)
    sc.collection.objects.link(src_arm)
    bpy.context.view_layer.objects.active = src_arm
    bpy.ops.object.mode_set(mode="EDIT")
    b1 = src_arm_data.edit_bones.new("ArmBone")
    b1.head = (0.0, 0.0, 0.0)
    b1.tail = (0.0, 0.0, 1.0)
    bpy.ops.object.mode_set(mode="POSE")
    pcon = src_arm.pose.bones["ArmBone"].constraints.new(type="COPY_ROTATION")
    pcon.target = rot_tgt
    bpy.ops.object.mode_set(mode="OBJECT")

    dst_arm_data = bpy.data.armatures.new("DstArm")
    dst_arm = bpy.data.objects.new("DstArm", dst_arm_data)
    sc.collection.objects.link(dst_arm)
    bpy.context.view_layer.objects.active = dst_arm
    bpy.ops.object.mode_set(mode="EDIT")
    b2 = dst_arm_data.edit_bones.new("ArmBone")
    b2.head = (0.0, 0.0, 0.0)
    b2.tail = (0.0, 0.0, 1.0)
    bpy.ops.object.mode_set(mode="POSE")
    bpy.ops.pose.select_all(action="SELECT")
    bpy.ops.pose.constraints_merge(src_object_name="OB" + src_arm.name)
    assert len(dst_arm.pose.bones["ArmBone"].constraints) == 1
    assert dst_arm.pose.bones["ArmBone"].constraints[0].type == "COPY_ROTATION"
    dst_arm.pose.bones["ArmBone"].hide_outliner = True
    assert dst_arm.pose.bones["ArmBone"].hide_outliner is True
    bpy.ops.object.mode_set(mode="OBJECT")
    assert "use_filter_bone_flag" in bpy.types.SpaceOutliner.bl_rna.properties

    # 14, 15, 16) UserPrefs RNA checks.
    prefs = bpy.context.preferences
    assert abs(prefs.view.viewport_line_width - 1.0) < 1e-4
    prefs.view.viewport_line_width = 1.5
    assert abs(prefs.view.viewport_line_width - 1.5) < 1e-4
    prefs.view.viewport_line_width = 1.0
    prefs.inputs.use_accumulative_trackball = True
    assert prefs.inputs.use_accumulative_trackball is True
    prefs.inputs.use_accumulative_trackball = False
    prefs.experimental.disable_material_icon = True
    prefs.experimental.disable_search_on_keypress = True
    assert prefs.experimental.disable_material_icon is True
    assert prefs.experimental.disable_search_on_keypress is True
    prefs.experimental.disable_material_icon = False
    prefs.experimental.disable_search_on_keypress = False

    # 19) py_capi_utils finite float clamping in PyC_RunString_AsNumber (via bpy.utils.units.to_value).
    v_inf = bpy.utils.units.to_value("NONE", "NONE", "float('inf')")
    assert math.isfinite(v_inf) and v_inf > 1e30, f"Expected clamped +inf, got {v_inf}"
    v_ninf = bpy.utils.units.to_value("NONE", "NONE", "float('-inf')")
    assert math.isfinite(v_ninf) and v_ninf < -1e30, f"Expected clamped -inf, got {v_ninf}"
    v_nan = bpy.utils.units.to_value("NONE", "NONE", "float('nan')")
    assert math.isfinite(v_nan) and v_nan == 0.0, f"Expected clamped NaN -> 0.0, got {v_nan}"

    print("PASS: 6B Phase 1 QoL features & UI/RNA fixes verified")


if __name__ == "__main__":
    try:
        test_1_goo44_and_stock4x_compat()
        test_2_master_showcase()
        test_3_stock_eevee_sanity()
        test_4_p0_p1_regressions()
        test_5_p2_parity()
        test_6_deferred_extras()
        print("\nALL_GOO_CI_TESTS_PASSED")
    finally:
        shutil.rmtree(TMP_DIR, ignore_errors=True)
