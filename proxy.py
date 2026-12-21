# SPDX-License-Identifier: GPL-3.0-or-later
"""Temporary world-space paint proxy for material-first multi-model painting.

Blender's Texture Paint can only paint one object at a time. When the user
selects a material in PaintR2 (D189), this module builds:

* ``_PaintR2_PaintProxy`` — one world-space mesh containing ONLY the faces
  belonging to the active material across all checked models. Vertex buffers
  stay disjoint per source object so ``Mesh Fill`` respects part boundaries.
* ``_PaintR2_RefProxy`` — optional unselectable reference mesh containing the
  remaining (non-active material) faces of those hidden source objects so the
  rest of the model stays visible while never catching paint strokes.

Because both proxies live at world origin with an identity matrix, Blender's
built-in brush symmetry (``use_mesh_mirror_*``) naturally mirrors around world
origin ``(0, 0, 0)``.
"""

import contextlib

import bpy
import numpy as np
from mathutils import Matrix

from . import paint
from . import paintset
from . import session


PAINT_PROXY_NAME = "_PaintR2_PaintProxy"
REF_PROXY_NAME = "_PaintR2_RefProxy"
PROXY_MARKER = paintset.PROXY_MARKER

_suspended_for_save = False


# --- queries ------------------------------------------------------------------


def is_proxy(obj):
    """True when `obj` is one of PaintR2's temporary proxy objects."""
    try:
        return bool(obj is not None and obj.get(PROXY_MARKER))
    except (AttributeError, ReferenceError, TypeError):
        return False


def _find_proxy(kind, scene=None):
    scene = scene or getattr(bpy.context, "scene", None)
    if scene is None:
        return None
    for obj in scene.objects:
        try:
            if obj.get(PROXY_MARKER) == kind:
                return obj
        except (AttributeError, ReferenceError, TypeError):
            continue
    return None


def paint_object(scene=None):
    """Return the active merged paint proxy object, or None."""
    return _find_proxy("PAINT", scene)


def ref_object(scene=None):
    """Return the active unselectable reference proxy object, or None."""
    return _find_proxy("REF", scene)


def is_active(scene=None):
    """True when a paint proxy is currently live in `scene`."""
    return paint_object(scene) is not None


def _eligible_sources(material, scene):
    if material is None or scene is None:
        return []
    return [
        obj for obj in paintset.paintable_objects(material, scene)
        if obj.type == 'MESH' and obj.data is not None and obj.data.uv_layers
    ]


def _current_signature(context=None):
    context = context or bpy.context
    scene = getattr(context, "scene", None)
    material = paint.active_material(context)
    sources = _eligible_sources(material, scene)
    return (
        material.name if material is not None else "",
        tuple(obj.name for obj in sources),
    )


def needs_sync(context=None):
    """True when the live proxy no longer matches the active material/models."""
    context = context or bpy.context
    scene = getattr(context, "scene", None)
    sig = _current_signature(context)
    if sig != session.state.proxy_signature:
        return True
    if sig[0] and sig[1] and paint_object(scene) is None:
        return True
    return False


# --- mirror persistence -------------------------------------------------------


def _capture_mirror(scene, obj):
    props = getattr(scene, "paintr2", None) if scene is not None else None
    if props is None or obj is None or obj.type != 'MESH':
        return
    with contextlib.suppress(AttributeError, ReferenceError):
        props.mirror_x = bool(obj.use_mesh_mirror_x)
        props.mirror_y = bool(obj.use_mesh_mirror_y)
        props.mirror_z = bool(obj.use_mesh_mirror_z)


def _apply_mirror(scene, obj):
    props = getattr(scene, "paintr2", None) if scene is not None else None
    if props is None or obj is None or obj.type != 'MESH':
        return
    with contextlib.suppress(AttributeError, ReferenceError):
        obj.use_mesh_mirror_x = bool(props.mirror_x)
        obj.use_mesh_mirror_y = bool(props.mirror_y)
        obj.use_mesh_mirror_z = bool(props.mirror_z)


# --- mesh extraction & merge --------------------------------------------------


def _extract_subset(
    mask,
    verts_w,
    loop_starts,
    loop_totals,
    loop_verts,
    uv_coords,
    use_smooth,
    corner_normals,
    mat_indices,
    flip_winding,
):
    """Extract only polygons where `mask` is True, with compacted vertices.

    Each call produces its own vertex range so merging multiple source objects
    never shares vertices across objects (keeping Mesh Fill bounded per part).
    """
    poly_idx = np.flatnonzero(mask)
    if len(poly_idx) == 0:
        return None

    starts = loop_starts[poly_idx]
    totals = loop_totals[poly_idx]
    smooth = use_smooth[poly_idx]
    mats = mat_indices[poly_idx]

    n_loops = int(totals.sum())
    if n_loops == 0:
        return None

    # Build flat source loop indices for selected polygons.
    offsets = np.arange(n_loops, dtype=np.int32)
    poly_rep = np.repeat(np.arange(len(poly_idx), dtype=np.int32), totals)
    local_starts = np.empty(len(poly_idx), dtype=np.int32)
    local_starts[0] = 0
    if len(poly_idx) > 1:
        np.cumsum(totals[:-1], out=local_starts[1:])

    within = offsets - local_starts[poly_rep]
    if flip_winding:
        # Reverse loop order inside each polygon to preserve outward winding
        # after a negative-determinant world transform.
        within = (totals[poly_rep] - 1) - within
    src_loop_idx = starts[poly_rep] + within

    sub_lv = loop_verts[src_loop_idx]
    sub_uv = uv_coords[src_loop_idx]
    sub_cn = corner_normals[src_loop_idx]

    # Compact to only vertices referenced by these polygons.
    unique_v, inverse = np.unique(sub_lv, return_inverse=True)
    sub_verts = verts_w[unique_v]
    sub_lv = inverse.astype(np.int32)

    return {
        "verts": sub_verts,
        "loop_verts": sub_lv,
        "loop_starts": local_starts,
        "loop_totals": totals.astype(np.int32),
        "uv": sub_uv,
        "smooth": smooth.astype(bool),
        "normals": sub_cn,
        "mat_index": mats.astype(np.int32),
    }


def _build_combined_mesh(name, parts, materials):
    """Build a single Blender Mesh datablock from extracted part dicts."""
    if not parts:
        return None

    verts_list = []
    lv_list = []
    ls_list = []
    lt_list = []
    uv_list = []
    sm_list = []
    cn_list = []
    mi_list = []

    v_offset = 0
    l_offset = 0
    for part in parts:
        verts_list.append(part["verts"])
        lv_list.append(part["loop_verts"] + v_offset)
        ls_list.append(part["loop_starts"] + l_offset)
        lt_list.append(part["loop_totals"])
        uv_list.append(part["uv"])
        sm_list.append(part["smooth"])
        cn_list.append(part["normals"])
        mi_list.append(part["mat_index"])

        v_offset += len(part["verts"])
        l_offset += len(part["loop_verts"])

    verts = np.concatenate(verts_list, axis=0)
    loop_verts = np.concatenate(lv_list, axis=0)
    loop_starts = np.concatenate(ls_list, axis=0)
    loop_totals = np.concatenate(lt_list, axis=0)
    uv = np.concatenate(uv_list, axis=0)
    smooth = np.concatenate(sm_list, axis=0)
    normals = np.concatenate(cn_list, axis=0)
    mat_indices = np.concatenate(mi_list, axis=0)

    mesh = bpy.data.meshes.new(name)
    mesh.vertices.add(len(verts))
    mesh.vertices.foreach_set("co", verts.ravel())

    mesh.loops.add(len(loop_verts))
    mesh.loops.foreach_set("vertex_index", loop_verts)

    mesh.polygons.add(len(loop_starts))
    mesh.polygons.foreach_set("loop_start", loop_starts)
    mesh.polygons.foreach_set("loop_total", loop_totals)
    mesh.polygons.foreach_set("use_smooth", smooth)
    mesh.polygons.foreach_set("material_index", mat_indices)

    uv_layer = mesh.uv_layers.new(name="UVMap")
    uv_layer.data.foreach_set("uv", uv.ravel())

    for mat in materials:
        mesh.materials.append(mat)

    mesh.update(calc_edges=True)

    # Preserve source corner normals so shading on the proxy matches the originals.
    if len(normals) == len(mesh.loops):
        with contextlib.suppress(RuntimeError, ValueError, TypeError):
            mesh.normals_split_custom_set(normals.tolist())

    return mesh


def _collect_parts(sources, material, context):
    """Evaluate `sources` and split faces into paint parts and reference parts."""
    depsgraph = context.evaluated_depsgraph_get()
    paint_parts = []
    ref_parts = []
    ref_materials = []
    ref_mat_map = {}
    used_sources = []

    for obj in sources:
        eval_obj = obj.evaluated_get(depsgraph)
        src = None
        try:
            src = eval_obj.to_mesh()
            if src is None or len(src.polygons) == 0:
                continue
            uv_layer = src.uv_layers.active
            if uv_layer is None:
                continue

            slots = eval_obj.material_slots
            active_slots = [
                i for i, slot in enumerate(slots)
                if slot.material is not None and slot.material.original == material
            ]
            if not active_slots:
                continue

            n_p = len(src.polygons)
            mat_indices = np.empty(n_p, dtype=np.int32)
            src.polygons.foreach_get("material_index", mat_indices)

            paint_mask = np.isin(mat_indices, active_slots)
            if not np.any(paint_mask):
                continue

            n_v = len(src.vertices)
            n_l = len(src.loops)
            verts = np.empty(n_v * 3, dtype=np.float32)
            src.vertices.foreach_get("co", verts)
            verts = verts.reshape((n_v, 3))

            world = eval_obj.matrix_world
            m3 = np.array(world.to_3x3(), dtype=np.float32)
            trans = np.array(world.translation, dtype=np.float32)
            verts_w = verts @ m3.T + trans

            flip_winding = world.determinant() < 0.0

            loop_starts = np.empty(n_p, dtype=np.int32)
            loop_totals = np.empty(n_p, dtype=np.int32)
            use_smooth = np.empty(n_p, dtype=bool)
            src.polygons.foreach_get("loop_start", loop_starts)
            src.polygons.foreach_get("loop_total", loop_totals)
            src.polygons.foreach_get("use_smooth", use_smooth)

            loop_verts = np.empty(n_l, dtype=np.int32)
            src.loops.foreach_get("vertex_index", loop_verts)

            uv_coords = np.empty(n_l * 2, dtype=np.float32)
            uv_layer.data.foreach_get("uv", uv_coords)
            uv_coords = uv_coords.reshape((n_l, 2))

            corner_normals = np.empty(n_l * 3, dtype=np.float32)
            src.corner_normals.foreach_get("vector", corner_normals)
            corner_normals = corner_normals.reshape((n_l, 3))

            try:
                normal_mat = np.linalg.inv(m3).T.astype(np.float32)
            except np.linalg.LinAlgError:
                normal_mat = np.eye(3, dtype=np.float32)
            cn_w = corner_normals @ normal_mat.T
            lengths = np.linalg.norm(cn_w, axis=1, keepdims=True)
            safe = np.where(lengths > 1e-8, lengths, 1.0)
            cn_w = cn_w / safe

            zero_mats = np.zeros(n_p, dtype=np.int32)
            p_part = _extract_subset(
                paint_mask,
                verts_w,
                loop_starts,
                loop_totals,
                loop_verts,
                uv_coords,
                use_smooth,
                cn_w,
                zero_mats,
                flip_winding,
            )
            if p_part is None:
                continue

            paint_parts.append(p_part)
            used_sources.append(obj)

            ref_mask = ~paint_mask
            if np.any(ref_mask):
                # Remap each non-active slot material into the shared ref list.
                slot_remap = np.zeros(max(1, len(slots)), dtype=np.int32)
                for s_idx, slot in enumerate(slots):
                    mat = slot.material.original if slot.material is not None else None
                    key = mat.name if mat is not None else ""
                    if key not in ref_mat_map:
                        ref_mat_map[key] = len(ref_materials)
                        ref_materials.append(mat)
                    slot_remap[s_idx] = ref_mat_map[key]
                clipped = np.clip(mat_indices, 0, len(slot_remap) - 1)
                remapped = slot_remap[clipped]
                r_part = _extract_subset(
                    ref_mask,
                    verts_w,
                    loop_starts,
                    loop_totals,
                    loop_verts,
                    uv_coords,
                    use_smooth,
                    cn_w,
                    remapped,
                    flip_winding,
                )
                if r_part is not None:
                    ref_parts.append(r_part)
        finally:
            if src is not None:
                eval_obj.to_mesh_clear()

    return paint_parts, ref_parts, ref_materials, used_sources


# --- cleanup helpers ----------------------------------------------------------


def _remove_proxy_objects(scene):
    """Remove all objects marked as PaintR2 proxies and their orphan meshes."""
    if scene is None:
        return
    to_remove = []
    for obj in list(scene.objects):
        try:
            if obj.get(PROXY_MARKER):
                to_remove.append(obj)
        except (AttributeError, ReferenceError, TypeError):
            continue

    for obj in to_remove:
        mesh = obj.data if obj.type == 'MESH' else None
        bpy.data.objects.remove(obj, do_unlink=True)
        if mesh is not None and mesh.users == 0:
            bpy.data.meshes.remove(mesh)


def _restore_hidden_sources(scene, view_layer):
    props = getattr(scene, "paintr2", None) if scene is not None else None
    if props is None:
        return
    for entry in list(props.proxy_hidden_objects):
        obj = bpy.data.objects.get(entry.name)
        if obj is not None:
            with contextlib.suppress(RuntimeError, ReferenceError):
                obj.hide_set(False, view_layer=view_layer)
    props.proxy_hidden_objects.clear()


def _unhide_solo_sources(scene, view_layer, sources):
    """Ensure eligible source objects are visible so depsgraph evaluates them."""
    props = getattr(scene, "paintr2", None) if scene is not None else None
    if props is None or view_layer is None:
        return
    hidden_names = [entry.name for entry in props.hidden_objects]
    for obj in sources:
        if obj.name in hidden_names:
            with contextlib.suppress(RuntimeError, ReferenceError):
                obj.hide_set(False, view_layer=view_layer)
            idx = hidden_names.index(obj.name)
            props.hidden_objects.remove(idx)
            hidden_names.pop(idx)


def _leave_paint_if_active(context):
    cur = getattr(context, "active_object", None)
    if cur is not None and cur.mode == paint.PAINT_MODE:
        with contextlib.suppress(RuntimeError):
            bpy.ops.object.mode_set(mode='OBJECT')
        return True
    return False


# --- public lifecycle ---------------------------------------------------------


def sync(context=None, force=False):
    """Rebuild the paint and reference proxies to match active material/models."""
    from . import isolation

    context = context or bpy.context
    scene = getattr(context, "scene", None)
    view_layer = getattr(context, "view_layer", None)
    if scene is None or view_layer is None:
        return False

    if not force and not needs_sync(context):
        return False

    props = getattr(scene, "paintr2", None)
    material = paint.active_material(context)
    sources = _eligible_sources(material, scene)
    signature = (
        material.name if material is not None else "",
        tuple(obj.name for obj in sources),
    )

    old_paint = paint_object(scene)
    if old_paint is not None:
        _capture_mirror(scene, old_paint)

    was_painting = _leave_paint_if_active(context)

    active_now = getattr(context, "active_object", None)
    if not session.state.pre_proxy_active_name and active_now is not None and not is_proxy(active_now):
        session.state.pre_proxy_active_name = active_now.name

    _remove_proxy_objects(scene)
    _restore_hidden_sources(scene, view_layer)
    _unhide_solo_sources(scene, view_layer, sources)
    view_layer.update()

    if not sources or material is None:
        session.state.proxy_signature = signature
        isolation.sync_fade(context)
        return True

    paint_parts, ref_parts, ref_materials, used_sources = _collect_parts(
        sources, material, context
    )
    if not paint_parts:
        session.state.proxy_signature = signature
        isolation.sync_fade(context)
        return True

    paint_mesh = _build_combined_mesh(PAINT_PROXY_NAME, paint_parts, [material])
    ref_mesh = _build_combined_mesh(REF_PROXY_NAME, ref_parts, ref_materials)

    # Hide only the source objects that actually contributed faces.
    if props is not None:
        for obj in used_sources:
            with contextlib.suppress(RuntimeError, ReferenceError):
                obj.hide_set(True, view_layer=view_layer)
                props.proxy_hidden_objects.add().name = obj.name

    paint_obj = bpy.data.objects.new(PAINT_PROXY_NAME, paint_mesh)
    scene.collection.objects.link(paint_obj)
    paint_obj.matrix_world = Matrix.Identity(4)
    paint_obj[PROXY_MARKER] = "PAINT"
    paint_obj.color[3] = 1.0
    _apply_mirror(scene, paint_obj)

    if ref_mesh is not None:
        ref_obj = bpy.data.objects.new(REF_PROXY_NAME, ref_mesh)
        scene.collection.objects.link(ref_obj)
        ref_obj.matrix_world = Matrix.Identity(4)
        ref_obj[PROXY_MARKER] = "REF"
        ref_obj.hide_select = True

    for other in list(getattr(context, "selected_objects", ())):
        with contextlib.suppress(RuntimeError, ReferenceError):
            other.select_set(False)
    with contextlib.suppress(RuntimeError, ReferenceError):
        paint_obj.select_set(True)
        view_layer.objects.active = paint_obj

    session.state.proxy_signature = signature
    isolation.sync_fade(context)

    if was_painting or paint.active_paint_image(context) is not None:
        paint.auto_sync_mode(context)

    return True


def teardown(context=None):
    """Remove live proxies and restore hidden source objects and active object."""
    context = context or bpy.context
    scene = getattr(context, "scene", None)
    view_layer = getattr(context, "view_layer", None)
    if scene is None:
        session.state.proxy_signature = None
        return

    old_paint = paint_object(scene)
    if old_paint is not None:
        _capture_mirror(scene, old_paint)

    active_now = getattr(context, "active_object", None)
    if active_now is not None and is_proxy(active_now) and active_now.mode == paint.PAINT_MODE:
        with contextlib.suppress(RuntimeError):
            bpy.ops.object.mode_set(mode='OBJECT')

    _remove_proxy_objects(scene)
    if view_layer is not None:
        _restore_hidden_sources(scene, view_layer)

    session.state.proxy_signature = None

    if view_layer is not None:
        restore_name = session.state.pre_proxy_active_name
        target = bpy.data.objects.get(restore_name) if restore_name else None
        if target is None or target.name not in view_layer.objects:
            candidates = paintset.paint_objects(scene)
            target = candidates[0] if candidates else None
        if target is not None and target.name in view_layer.objects:
            with contextlib.suppress(RuntimeError, ReferenceError):
                view_layer.objects.active = target

    session.state.pre_proxy_active_name = ""


def cleanup_stale(context=None):
    """Remove stray proxies left behind in a saved .blend file (safe on load)."""
    context = context or bpy.context
    scene = getattr(context, "scene", None)
    view_layer = getattr(context, "view_layer", None)

    for obj in list(bpy.data.objects):
        try:
            if not obj.get(PROXY_MARKER):
                continue
        except (AttributeError, ReferenceError, TypeError):
            continue
        mesh = obj.data if obj.type == 'MESH' else None
        bpy.data.objects.remove(obj, do_unlink=True)
        if mesh is not None and mesh.users == 0:
            bpy.data.meshes.remove(mesh)

    if scene is not None and view_layer is not None:
        _restore_hidden_sources(scene, view_layer)

    session.state.proxy_signature = None
    session.state.pre_proxy_active_name = ""


def suspend_for_save():
    """Temporarily tear down the proxy before saving a .blend file."""
    global _suspended_for_save
    if is_active():
        _suspended_for_save = True
        teardown(bpy.context)
    else:
        _suspended_for_save = False


def resume_after_save():
    """Rebuild the proxy after saving if one was active before save_pre."""
    global _suspended_for_save
    was_active = _suspended_for_save
    _suspended_for_save = False
    if was_active and session.state.is_open:
        sync(bpy.context, force=True)
        paint.auto_sync_mode(bpy.context)
