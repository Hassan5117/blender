# SPDX-FileCopyrightText: 2025 Goo Engine Authors
# SPDX-FileCopyrightText: 2026 Goo Engine port contributors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
Light group key management for Goo Engine.
"""

import bpy
from bpy.types import Panel, Material, Light, PropertyGroup, UIList, Operator, ShaderNodeShaderInfo, ShaderNodeTree
from bpy.props import StringProperty, CollectionProperty, IntProperty, PointerProperty, EnumProperty, BoolProperty
from bpy.utils import register_classes_factory
from bpy.app.handlers import persistent
from itertools import chain
from ctypes import c_int32

SIZEOF_INT = 32
MAX_LIGHT_GROUP_BIT = 127
_SYNCING = False
_LINK_ITEMS_CACHE = []


def set_bit(vec, bit):
    index = bit // SIZEOF_INT
    mask = 1 << ((bit + 1) % SIZEOF_INT)
    if index > 3:
        return
    vec[index] = int(c_int32(vec[index] | mask).value)


def map_bits(data, mapping):
    new_bits = [0, 0, 0, 0]
    is_mat = isinstance(data, (Material, ShaderNodeShaderInfo))
    new_shadow_bits = [0, 0, 0, 0] if is_mat else None

    for grp in data.light_groups.groups:
        index = mapping.get(grp.name)
        if index is not None:
            set_bit(new_bits, index)
            if is_mat and not grp.ignore_shadow:
                set_bit(new_shadow_bits, index)

    if data.light_groups.use_default:
        set_bit(new_bits, MAX_LIGHT_GROUP_BIT)
        if is_mat and not data.light_groups.ignore_default_shadow:
            set_bit(new_shadow_bits, MAX_LIGHT_GROUP_BIT)

    bits_tuple = tuple(new_bits)
    if tuple(data.light_group_bits) != bits_tuple:
        data.light_group_bits = bits_tuple
    if is_mat:
        shadow_tuple = tuple(new_shadow_bits)
        if tuple(data.light_group_shadow_bits) != shadow_tuple:
            data.light_group_shadow_bits = shadow_tuple


def iter_light_group_owners():
    for mat in bpy.data.materials:
        yield mat

    for node_tree in chain(bpy.data.node_groups, (m.node_tree for m in bpy.data.materials)):
        if not node_tree:
            continue
        for node in node_tree.nodes:
            if isinstance(node, ShaderNodeShaderInfo) and node.use_own_light_groups:
                yield node

    for light in bpy.data.lights:
        yield light


def sync_light_groups():
    global _SYNCING
    if _SYNCING:
        return
    _SYNCING = True
    try:
        light_names = set()

        for light in bpy.data.lights:
            for grp in light.light_groups.groups:
                light_names.add(grp.name)

        if len(light_names) > MAX_LIGHT_GROUP_BIT:
            print("WARNING: Max number of light groups (127) reached. Some Light Groups will not be included.")

        # Assign bit numbers - default group is reserved at 127.
        bit_mapping = {
            name: index for index, name in enumerate(sorted(light_names)[:MAX_LIGHT_GROUP_BIT])
        }

        for data in iter_light_group_owners():
            map_bits(data, bit_mapping)
    finally:
        _SYNCING = False


def update_handler(_s, _c):
    sync_light_groups()


@persistent
def sync_handler(*_):
    sync_light_groups()


@persistent
def sync_dg_handler(_scn, dg):
    if _SYNCING or dg.mode == 'RENDER':
        return
    if not any(scn.render.engine == 'GOO_ENGINE' for scn in bpy.data.scenes):
        return

    for update in dg.updates:
        uid = update.id
        if not uid:
            continue
        if isinstance(uid, (Material, Light, ShaderNodeTree)):
            sync_light_groups()
            return


def rename_group(data, src, tgt):
    owner_id = data.id_data if hasattr(data, "id_data") else data
    if getattr(owner_id, "library", None) is not None:
        return
    for grp in data.light_groups.groups:
        if grp.name == src:
            grp.name = tgt


def get_name(self):
    return self.name


def set_name(self, value):
    orig_name = self.name
    value = value.strip()
    if not value or value == orig_name or value in get_name_set():
        return
    for data in iter_light_group_owners():
        rename_group(data, orig_name, value)
    sync_light_groups()


class LightGroup(PropertyGroup):
    name: StringProperty()
    viz_name: StringProperty(name="Name", get=get_name, set=set_name)
    ignore_shadow: BoolProperty(
        name="Ignore Shadows",
        description="Ignore shadows cast from this light group",
        default=False,
        options=set(),
        update=update_handler,
    )


class LightGroups(PropertyGroup):
    groups: CollectionProperty(type=LightGroup)
    group_index: IntProperty(name="Active Light Group", options=set())
    use_default: BoolProperty(
        name="Use default Light Group",
        default=True,
        description="Use builtin default light group",
        options=set(),
        update=update_handler,
    )
    ignore_default_shadow: BoolProperty(
        name="Ignore default Light Group shadows",
        default=False,
        description="Ignore default light group shadows",
        options=set(),
        update=update_handler,
    )


def get_name_set():
    names = set()
    for data in iter_light_group_owners():
        for grp in data.light_groups.groups:
            names.add(grp.name)
    return names


def unique_group_name():
    names = get_name_set()
    i = 1
    name = "LightGroup"
    while name in names:
        name = f"LightGroup.{i:03}"
        i += 1
    return name


class MAT_UL_LightGroupList(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_property, index=0, flt_flag=0):
        row = layout.row(align=True)
        row.prop(item, "viz_name", emboss=False, text="")
        if isinstance(data.id_data, (Material, ShaderNodeTree)):
            row.prop(
                item,
                "ignore_shadow",
                text="",
                icon="REC" if item.ignore_shadow else "OVERLAY",
                emboss=False,
            )

    def filter_items(self, context, data, propname):
        keys = getattr(data, propname)
        flt_flags = []
        flt_order = []

        helper_funcs = bpy.types.UI_UL_list

        if self.filter_name:
            flt_flags = helper_funcs.filter_items_by_name(
                self.filter_name, self.bitflag_filter_item, keys, "name"
            )

        if self.use_filter_sort_alpha:
            flt_order = helper_funcs.sort_items_by_name(keys, "name")

        return flt_flags, flt_order


def get_groups(obj):
    if obj is None:
        return None
    if obj.type == 'LIGHT':
        return obj.data.light_groups if obj.data is not None else None
    mat = obj.active_material
    if not mat and obj.material_slots:
        mat = obj.material_slots[0].material
    return mat.light_groups if mat is not None else None


def get_groups_ctx(ctx):
    active_node = getattr(ctx, "active_node", None)
    if active_node is not None and isinstance(active_node, ShaderNodeShaderInfo):
        return active_node.light_groups
    light = getattr(ctx, "light", None)
    if light is not None:
        return light.light_groups
    mat = getattr(ctx, "material", None)
    if mat is not None:
        return mat.light_groups
    return get_groups(getattr(ctx, "object", None))


def _draw_groups(layout, groups, show_shadow):
    row = layout.row()
    row.template_list(
        "MAT_UL_LightGroupList",
        "",
        groups,
        "groups",
        groups,
        "group_index",
        rows=5,
        type='DEFAULT',
    )
    col = row.column(align=True)
    col.operator("light_groups.link", icon='LINKED', text="")
    col.operator("light_groups.unlink", icon='UNLINKED', text="")
    col.separator()
    col.operator("light_groups.new", icon='ADD', text="")
    col.operator("light_groups.remove", icon='X', text="")
    col.separator()
    col.operator("light_groups.resync", icon='FILE_REFRESH', text="")

    row = layout.row()
    row.prop(groups, "use_default", text="Use Default Group")
    if show_shadow:
        row = row.row()
        row.enabled = groups.use_default
        row.prop(groups, "ignore_default_shadow", text="Ignore Default Shadows")


class ALightGroupPanel(Panel):
    bl_label = "Light Groups"
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'

    def get_groups(self, ctx):
        return get_groups_ctx(ctx)

    def draw(self, ctx):
        groups = self.get_groups(ctx)
        if groups is None:
            return
        _draw_groups(
            self.layout,
            groups,
            self.bl_context != "data" or self.bl_space_type == 'NODE_EDITOR',
        )


class OBJ_PT_MLightGroupPanel(ALightGroupPanel):
    bl_context = 'material'

    def get_groups(self, ctx):
        mat = getattr(ctx, "material", None)
        if mat is not None:
            return mat.light_groups
        ob = getattr(ctx, "object", None)
        if ob is not None and ob.active_material is not None:
            return ob.active_material.light_groups
        return None

    @classmethod
    def poll(cls, ctx):
        mat = getattr(ctx, "material", None)
        return ctx.engine == 'GOO_ENGINE' and mat is not None and not mat.grease_pencil


class OBJ_PT_LLightGroupPanel(ALightGroupPanel):
    bl_context = 'data'

    def get_groups(self, ctx):
        light = getattr(ctx, "light", None)
        if light is not None:
            return light.light_groups
        ob = getattr(ctx, "object", None)
        if ob is not None and ob.type == 'LIGHT' and ob.data is not None:
            return ob.data.light_groups
        space = getattr(ctx, "space_data", None)
        pin_id = getattr(space, "pin_id", None) if space is not None else None
        if isinstance(pin_id, Light):
            return pin_id.light_groups
        return None

    @classmethod
    def poll(cls, ctx):
        return ctx.engine == 'GOO_ENGINE' and getattr(ctx, "light", None) is not None


class NOD_PT_LightGroupPanel(ALightGroupPanel):
    bl_space_type = 'NODE_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'Node'

    @classmethod
    def poll(cls, ctx):
        return ctx.engine == 'GOO_ENGINE' and isinstance(getattr(ctx, "active_node", None), ShaderNodeShaderInfo)

    def get_groups(self, ctx):
        node = getattr(ctx, "active_node", None)
        if isinstance(node, ShaderNodeShaderInfo):
            return node.light_groups
        return None

    def draw(self, ctx):
        node = getattr(ctx, "active_node", None)
        if not isinstance(node, ShaderNodeShaderInfo):
            return
        layout = self.layout
        layout.prop(node, "use_own_light_groups", text="Use Own Light Groups")
        col = layout.column()
        col.enabled = node.use_own_light_groups
        _draw_groups(col, node.light_groups, True)


class LightGroupOp(Operator):
    bl_options = {'UNDO'}

    @staticmethod
    def get_groups(ctx):
        return get_groups_ctx(ctx)

    @classmethod
    def poll(cls, ctx):
        try:
            return cls.get_groups(ctx) is not None
        except Exception:
            return False


class LightGroupSelectionOp(Operator):
    bl_options = {'UNDO'}

    @staticmethod
    def get_groups(ctx):
        return get_groups_ctx(ctx)

    @classmethod
    def poll(cls, ctx):
        try:
            grp = cls.get_groups(ctx)
            return grp is not None and (0 <= grp.group_index < len(grp.groups))
        except Exception:
            return False


class MAT_OT_NewLightGroup(LightGroupOp):
    """Create a new unique light group"""
    bl_label = "New Light Group"
    bl_idname = "light_groups.new"

    def execute(self, ctx):
        lgs = self.get_groups(ctx)
        if lgs is None:
            return {'CANCELLED'}
        name = unique_group_name()
        new = lgs.groups.add()
        new.name = name

        lgs.group_index = lgs.groups.find(new.name)

        sync_light_groups()
        return {'FINISHED'}


def _link_light_group_items(_self, ctx):
    global _LINK_ITEMS_CACHE
    current = get_groups_ctx(ctx)
    existing = current.groups if current is not None else ()
    _LINK_ITEMS_CACHE = sorted([(x, x, x) for x in get_name_set() if x not in existing])
    return _LINK_ITEMS_CACHE


class MAT_OT_LinkLightGroup(LightGroupOp):
    """Link an existing light group to this data-block"""
    bl_label = "Link Existing Light Group"
    bl_idname = "light_groups.link"
    bl_property = "name"

    name: EnumProperty(items=_link_light_group_items)

    def invoke(self, context, _event):
        context.window_manager.invoke_search_popup(self)
        return {'RUNNING_MODAL'}

    def execute(self, ctx):
        lgs = self.get_groups(ctx)
        if lgs is None or not self.name or self.name in lgs.groups:
            return {'CANCELLED'}
        new = lgs.groups.add()
        new.name = self.name

        lgs.group_index = lgs.groups.find(new.name)

        sync_light_groups()
        return {'FINISHED'}


class MAT_OT_DeleteLightGroup(LightGroupSelectionOp):
    """Remove this light group from all data-blocks"""
    bl_label = "Delete Light Group"
    bl_idname = "light_groups.remove"

    def invoke(self, ctx, evt):
        return ctx.window_manager.invoke_confirm(self, evt)

    def execute(self, ctx):
        lgs = self.get_groups(ctx)
        if lgs is None or not (0 <= lgs.group_index < len(lgs.groups)):
            return {'CANCELLED'}
        grp_name = lgs.groups[lgs.group_index].name

        for data in iter_light_group_owners():
            owner_id = data.id_data if hasattr(data, "id_data") else data
            if getattr(owner_id, "library", None) is not None:
                continue
            if grp_name not in data.light_groups.groups:
                continue
            data.light_groups.groups.remove(data.light_groups.groups.find(grp_name))

        lgs.group_index = min(lgs.group_index, len(lgs.groups) - 1)

        sync_light_groups()
        return {'FINISHED'}


class MAT_OT_UnlinkLightGroup(LightGroupSelectionOp):
    """Remove this light group from this data-block"""
    bl_label = "Unlink Light Group"
    bl_idname = "light_groups.unlink"

    def execute(self, ctx):
        lgs = self.get_groups(ctx)
        if lgs is None or not (0 <= lgs.group_index < len(lgs.groups)):
            return {'CANCELLED'}
        lgs.groups.remove(lgs.group_index)

        lgs.group_index = min(lgs.group_index, len(lgs.groups) - 1)

        sync_light_groups()
        return {'FINISHED'}


class MAT_OT_ResyncLightGroups(LightGroupOp):
    """Ensure light group layers are up to date"""
    bl_label = "Resync Light Groups"
    bl_idname = "light_groups.resync"

    def execute(self, _ctx):
        sync_light_groups()
        return {'FINISHED'}


_classes = (
    LightGroup,
    LightGroups,
    MAT_UL_LightGroupList,
    OBJ_PT_MLightGroupPanel,
    OBJ_PT_LLightGroupPanel,
    NOD_PT_LightGroupPanel,
    MAT_OT_NewLightGroup,
    MAT_OT_LinkLightGroup,
    MAT_OT_DeleteLightGroup,
    MAT_OT_UnlinkLightGroup,
    MAT_OT_ResyncLightGroups,
)

_register, _unregister = register_classes_factory(classes=_classes)
_GOO_COMPAT_PANELS = []
_GOO_COMPAT_EXCLUDE_PANELS = {
    "DATA_PT_light",
    "DATA_PT_lightprobe",
    "DATA_PT_lightprobe_visibility",
    "DATA_PT_lightprobe_display",
    "EEVEE_MATERIAL_PT_viewport_settings",
}
_GOO_COMPAT_EXTRA_PANELS = (
    "RENDER_PT_eevee_hair",
    "RENDER_PT_eevee_performance",
    "RENDER_PT_eevee_performance_compositor",
    "RENDER_PT_eevee_performance_compositor_denoise_settings",
    "RENDER_PT_eevee_performance_viewport",
    "DATA_PT_EEVEE_light_distance",
)


def _iter_panel_subclasses(base):
    for sub in base.__subclasses__():
        yield sub
        yield from _iter_panel_subclasses(sub)


def register_goo_compat_panels():
    _GOO_COMPAT_PANELS.clear()
    seen = set()
    targets = []

    for panel in _iter_panel_subclasses(Panel):
        name = getattr(panel, "__name__", "")
        if not name or name in seen or name in _GOO_COMPAT_EXCLUDE_PANELS:
            continue
        compat = getattr(panel, "COMPAT_ENGINES", None)
        if compat is not None and "BLENDER_RENDER" in compat and "GOO_ENGINE" not in compat:
            seen.add(name)
            targets.append(panel)

    for name in _GOO_COMPAT_EXTRA_PANELS:
        if name in seen:
            continue
        panel = getattr(bpy.types, name, None)
        if panel is None:
            continue
        compat = getattr(panel, "COMPAT_ENGINES", None)
        if compat is not None and "GOO_ENGINE" not in compat:
            seen.add(name)
            targets.append(panel)

    for panel in targets:
        compat = panel.COMPAT_ENGINES
        if isinstance(compat, set):
            compat.add("GOO_ENGINE")
            _GOO_COMPAT_PANELS.append((panel, None))
        else:
            _GOO_COMPAT_PANELS.append((panel, compat))
            panel.COMPAT_ENGINES = set(compat) | {"GOO_ENGINE"}


def unregister_goo_compat_panels():
    for panel, orig in reversed(_GOO_COMPAT_PANELS):
        if orig is None:
            compat = getattr(panel, "COMPAT_ENGINES", None)
            if isinstance(compat, set):
                compat.discard("GOO_ENGINE")
        else:
            panel.COMPAT_ENGINES = orig
    _GOO_COMPAT_PANELS.clear()


def register():
    _register()
    register_goo_compat_panels()
    Material.light_groups = PointerProperty(type=LightGroups)
    Light.light_groups = PointerProperty(type=LightGroups)
    ShaderNodeShaderInfo.light_groups = PointerProperty(type=LightGroups)

    bpy.app.handlers.render_init.append(sync_handler)
    bpy.app.handlers.load_post.append(sync_handler)
    bpy.app.handlers.undo_post.append(sync_handler)
    bpy.app.handlers.redo_post.append(sync_handler)
    bpy.app.handlers.depsgraph_update_post.append(sync_dg_handler)


def unregister():
    for handler_list, fn in (
        (bpy.app.handlers.render_init, sync_handler),
        (bpy.app.handlers.load_post, sync_handler),
        (bpy.app.handlers.undo_post, sync_handler),
        (bpy.app.handlers.redo_post, sync_handler),
        (bpy.app.handlers.depsgraph_update_post, sync_dg_handler),
    ):
        if fn in handler_list:
            handler_list.remove(fn)

    for cls_type in (Material, Light, ShaderNodeShaderInfo):
        if hasattr(cls_type, "light_groups"):
            del cls_type.light_groups

    unregister_goo_compat_panels()
    _unregister()
