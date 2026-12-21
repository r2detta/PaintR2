# SPDX-License-Identifier: GPL-3.0-or-later
"""Painting into the active layer.

Blender's Texture Paint has two target modes. `'MATERIAL'` hunts for the
active Image Texture node of the material; `'IMAGE'` paints into a canvas you
hand it directly. PaintR2 uses `'IMAGE'`, and has to: its layer images live
inside a node group, where `'MATERIAL'` mode cannot reach them.

So the whole job of this module is keeping one thing true --

    tool_settings.image_paint.canvas == the active PAINT layer's image

-- whenever the active layer, the active material or the active object
changes. `document.py` calls `sync_canvas` from its update hooks.

Blender 5.2 note: `unified_paint_settings` moved off `ToolSettings` and onto
`ImagePaint`, and brushes are assets now (`Paint Hard` is the default).
"""

import bpy


PAINT_MODE = 'TEXTURE_PAINT'


def active_material(context=None):
    """The material currently selected for painting (material-first, D189).

    Resolves from `scene.paintr2.active_material` when valid against the paint
    set, falling back to `context.active_object.active_material`, then the
    first prepared material (or first material) in the paint set.
    """
    from . import paintset
    from . import prepare

    context = context or bpy.context
    scene = getattr(context, "scene", None)
    props = getattr(scene, "paintr2", None) if scene is not None else None
    name = getattr(props, "active_material", "") if props is not None else ""

    set_mats = paintset.paint_materials(scene)
    if name:
        mat = bpy.data.materials.get(name)
        if mat is not None and (not set_mats or mat in set_mats):
            return mat

    obj = getattr(context, "active_object", None)
    if obj is not None and obj.type == 'MESH' and obj.active_material is not None:
        return obj.active_material

    for mat in set_mats:
        if prepare.is_paint_material(mat):
            return mat
    return set_mats[0] if set_mats else None


def active_document(context=None):
    """The layer stack of the active material."""
    material = active_material(context)
    if material is None or not hasattr(material, "paintr2"):
        return None
    return material.paintr2


def active_paint_image(context=None):
    """The image of the active layer, if that layer can be painted into.

    A layer has two paintable images of its own -- its content and its mask --
    and `active_part` decides which one the brush writes into. That is why a
    Fill layer becomes paintable the moment it gets a mask.

    A **paint effect** is a third, and it wins while it is the selected one:
    it is an image inside one half of the layer, and selecting it is what says
    the brush goes there.
    """
    document = active_document(context)
    if document is None:
        return None

    layer = document.active_layer
    if layer is None:
        return None

    # The selected effect comes first when it is one that can be painted --
    # see `PR2_Layer.paintable_image`.
    return layer.paintable_image(document.active_effect)


def apply_paint_defaults(context=None):
    """Apply PaintR2's one-time projection paint defaults to this scene.

    Blender defaults to `use_normal_falloff = True` with `normal_angle = 80`,
    which drops paint strength to zero beyond 80 degrees and prevents painting
    steep or grazing front-facing surfaces. Disabling it once per scene fixes
    the cutoff while preserving any later user edit (D184).
    """
    context = context or bpy.context
    scene = getattr(context, "scene", None)
    props = getattr(scene, "paintr2", None)
    tool_settings = getattr(scene, "tool_settings", None)
    if props is None or tool_settings is None:
        return False

    if props.paint_defaults_applied:
        return False

    tool_settings.image_paint.use_normal_falloff = False
    props.paint_defaults_applied = True
    return True


def sync_canvas(context=None):
    """Point Blender's paint canvas at the active PAINT layer.

    Returns the image now being painted into, or None when there is nothing
    paintable (no document, or the active layer is a FILL layer).
    """
    context = context or bpy.context

    tool_settings = getattr(context.scene, "tool_settings", None)
    if tool_settings is None:
        return None

    image = active_paint_image(context)
    if image is None:
        return None

    image_paint = tool_settings.image_paint
    if image_paint.mode != 'IMAGE':
        image_paint.mode = 'IMAGE'
    if image_paint.canvas != image:
        image_paint.canvas = image

    # A mask packed into a shared atlas while inactive must become live again
    # before the brush paints into it, or strokes would write to a texture the
    # shader is not currently sampling -- on this material *and* any other
    # material sharing the mask.
    from . import maskpack
    from . import nodegen

    material = active_material(context)
    if material is not None and maskpack.is_packed(material, image):
        maskpack.mark_live(material, image)
        nodegen.compile_material(material)

    for affected in maskpack.invalidate_image(image.name):
        nodegen.compile_material(affected)

    return image


def is_painting(context=None):
    context = context or bpy.context
    obj = context.active_object
    return obj is not None and obj.mode == PAINT_MODE


def _paint_target(context):
    """The object Texture Paint runs against: the live proxy when open."""
    from . import proxy
    from . import session

    if session.state.is_open:
        return proxy.paint_object(getattr(context, "scene", None)), True
    return getattr(context, "active_object", None), False


def enter(context=None):
    """Switch to Texture Paint and aim it at the active layer.

    Returns (image, error_message).
    """
    context = context or bpy.context

    obj, using_proxy = _paint_target(context)
    if obj is None or obj.type != 'MESH':
        if using_proxy:
            cur = getattr(context, "active_object", None)
            if cur is not None and cur.mode == PAINT_MODE:
                try:
                    bpy.ops.object.mode_set(mode='OBJECT')
                except RuntimeError:
                    pass
            return None, "No enabled model uses the active material"
        return None, "Select a mesh object"

    if using_proxy and context.active_object is not obj:
        view_layer = getattr(context, "view_layer", None)
        if view_layer is not None:
            for other in list(getattr(context, "selected_objects", ())):
                try:
                    other.select_set(False)
                except RuntimeError:
                    pass
            try:
                obj.select_set(True)
                view_layer.objects.active = obj
            except RuntimeError as error:
                return None, str(error)

    if not obj.data.uv_layers:
        return None, f"{obj.name} has no UV map - unwrap it first"

    document = active_document(context)
    if document is None or not len(document.layers):
        return None, "No PaintR2 stack here - run Set Models first"

    image = active_paint_image(context)
    if image is None:
        return None, "Nothing to paint into - add a mask, or pick a paint layer"

    if obj.mode != PAINT_MODE:
        try:
            bpy.ops.object.mode_set(mode=PAINT_MODE)
        except RuntimeError as error:
            return None, str(error)

    apply_paint_defaults(context)
    sync_canvas(context)
    return image, None


def leave(context=None):
    context = context or bpy.context

    obj = context.active_object
    if obj is not None and obj.mode == PAINT_MODE:
        try:
            bpy.ops.object.mode_set(mode='OBJECT')
        except RuntimeError as error:
            return str(error)
    return None


def auto_sync_mode(context=None):
    """Follow the active layer in and out of Texture Paint.

    Selecting something paintable -- a paint layer, any layer's mask, or a
    paint effect inside either -- should just let you paint; selecting a plain
    Fill layer should not leave the brush armed over nothing. So the mode follows the selection rather
    than being a button the user has to remember.

    Returns the image now being painted into, or None.
    """
    context = context or bpy.context

    obj, using_proxy = _paint_target(context)
    if obj is None or obj.type != 'MESH':
        if using_proxy:
            cur = getattr(context, "active_object", None)
            if cur is not None and cur.mode == PAINT_MODE:
                try:
                    bpy.ops.object.mode_set(mode='OBJECT')
                except RuntimeError:
                    pass
        return None

    image = active_paint_image(context)
    painting = obj.mode == PAINT_MODE

    if image is not None:
        if using_proxy and context.active_object is not obj:
            view_layer = getattr(context, "view_layer", None)
            if view_layer is not None:
                for other in list(getattr(context, "selected_objects", ())):
                    try:
                        other.select_set(False)
                    except RuntimeError:
                        pass
                try:
                    obj.select_set(True)
                    view_layer.objects.active = obj
                except RuntimeError:
                    return None
        if not painting:
            if not obj.data.uv_layers:
                return None  # texture paint would be meaningless without UVs
            try:
                bpy.ops.object.mode_set(mode=PAINT_MODE)
            except RuntimeError:
                return None
        apply_paint_defaults(context)
        sync_canvas(context)
        return image

    if painting:
        try:
            bpy.ops.object.mode_set(mode='OBJECT')
        except RuntimeError:
            pass

    return None


def set_brush_cursor(visible, context=None):
    """Show or hide Blender's brush circle.

    Hiding it while the pointer is over PaintR2's own panels matters for more
    than looks: the brush cursor invalidates the region on every mouse move,
    and because the interface shares one region with the viewport, that means
    re-rendering the whole 3D scene just to move the pointer over a list.
    """
    context = context or bpy.context

    tool_settings = getattr(context.scene, "tool_settings", None)
    if tool_settings is None:
        return

    image_paint = tool_settings.image_paint
    if image_paint.show_brush != visible:
        image_paint.show_brush = visible


def active_brush(context=None):
    context = context or bpy.context
    tool_settings = getattr(context.scene, "tool_settings", None)
    if tool_settings is None:
        return None
    return tool_settings.image_paint.brush


# --- brush values ------------------------------------------------------------
#
# Unified paint settings override the brush. Measured defaults in 5.2:
#
#     use_unified_color    = True     -> brush.color is ignored
#     use_unified_size     = True     -> brush.size is ignored
#     use_unified_strength = False    -> brush.strength is used
#
# So `brush.color = ...` is silently a no-op on a fresh file, which is exactly
# why PaintR2's first brush controls did nothing. Blender's own UI solves this
# with `UnifiedPaintPanel.prop_unified`, which picks the owner per property;
# `brush_owner` is the same rule.

# Property name -> the toggle that hands it to the unified settings instead.
_UNIFIED_TOGGLES = {
    "color": "use_unified_color",
    "secondary_color": "use_unified_color",
    "size": "use_unified_size",
    "unprojected_size": "use_unified_size",
    "strength": "use_unified_strength",
    "weight": "use_unified_weight",
    "input_samples": "use_unified_input_samples",
    "use_color_jitter": "use_unified_color",
    "hue_jitter": "use_unified_color",
    "saturation_jitter": "use_unified_color",
    "value_jitter": "use_unified_color",
}


def unified_settings(context=None):
    """`ImagePaint.unified_paint_settings` -- moved here in 5.2, off ToolSettings."""
    context = context or bpy.context
    tool_settings = getattr(context.scene, "tool_settings", None)
    if tool_settings is None:
        return None
    return getattr(tool_settings.image_paint, "unified_paint_settings", None)


def brush_owner(prop, context=None):
    """Which datablock actually holds `prop` right now: unified settings or brush.

    Read *and* write through this. Reading the wrong one shows a value the
    stroke will not use; writing the wrong one changes nothing at all.
    """
    context = context or bpy.context
    brush = active_brush(context)

    toggle = _UNIFIED_TOGGLES.get(prop)
    if toggle is None:
        return brush

    settings = unified_settings(context)
    if settings is None:
        return brush

    if getattr(settings, toggle, False):
        return settings
    return brush


def brush_get(prop, default=None, context=None):
    owner = brush_owner(prop, context)
    if owner is None:
        return default
    return getattr(owner, prop, default)


def brush_set(prop, value, context=None):
    owner = brush_owner(prop, context)
    if owner is None:
        return
    try:
        setattr(owner, prop, value)
    except (AttributeError, TypeError, ValueError):
        pass
