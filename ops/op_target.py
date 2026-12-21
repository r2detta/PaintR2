# SPDX-License-Identifier: GPL-3.0-or-later
"""Choosing what is being painted: which model, and which of its materials.

Both answers are kept in Blender's own state rather than beside it:

    which model     view_layer.objects.active
    which material  object.active_material_index

That is deliberate and it is what made multi-material work cheap. Every
existing path -- `paint.active_document`, `op_layers.active_material`, the
status line, the bake -- already asked Blender those two questions, so
pointing the Objects/Materials panel at them meant the whole of the rest of
the add-on followed without being told (D145). A `session.active_material`
of our own would have been a second answer for everything to disagree with.

The one thing Blender does not do for us is carry the *mode* across. Texture
Paint belongs to an object; making another object active leaves the brush
pointed at nothing. So switching models leaves paint mode on the way out and
enters it again on the way in.
"""

import bpy

from .. import isolation
from .. import paint
from .. import paintset
from .. import proxy
from .. import session


def _leave_paint(context):
    """Drop out of Texture Paint if we are in it. True when we were."""
    if not paint.is_painting(context):
        return False
    paint.leave(context)
    return True


class PAINTR2_OT_select_object(bpy.types.Operator):
    """Paint this model"""

    bl_idname = "paintr2.select_object"
    bl_label = "Select Model"
    bl_options = {'REGISTER', 'INTERNAL'}

    name: bpy.props.StringProperty(name="Object")

    def execute(self, context):
        obj = bpy.data.objects.get(self.name)
        if obj is None:
            self.report({'ERROR'}, f"No object named {self.name}")
            return {'CANCELLED'}

        if obj is context.active_object:
            return {'CANCELLED'}

        was_painting = _leave_paint(context)

        view_layer = context.view_layer
        for other in context.selected_objects:
            other.select_set(False)

        try:
            obj.select_set(True)
            view_layer.objects.active = obj
        except RuntimeError as error:
            self.report({'ERROR'}, f"Could not select {obj.name}: {error}")
            return {'CANCELLED'}

        # The fade is what says which model is being worked on, so it moves
        # with the selection rather than waiting for the next redraw.
        isolation.sync_fade(context)

        if was_painting:
            _image, error = paint.enter(context)
            if error:
                # Not a failure of the switch: the model is selected, it just
                # cannot be painted yet. Saying which is the useful half.
                self.report({'WARNING'}, error)
        else:
            paint.sync_canvas(context)

        session.tag_redraw()
        return {'FINISHED'}


class PAINTR2_OT_select_material(bpy.types.Operator):
    """Paint this material's stack across enabled models (D189)"""

    bl_idname = "paintr2.select_material"
    bl_label = "Select Material"
    bl_options = {'REGISTER', 'INTERNAL'}

    name: bpy.props.StringProperty(name="Material", default="")
    index: bpy.props.IntProperty(name="Slot", default=-1)

    def execute(self, context):
        material = None
        if self.name:
            material = bpy.data.materials.get(self.name)
        elif self.index >= 0:
            obj = context.active_object
            if obj is not None and 0 <= self.index < len(obj.material_slots):
                material = obj.material_slots[self.index].material

        if material is None:
            self.report({'ERROR'}, "No such material")
            return {'CANCELLED'}

        scene = getattr(context, "scene", None)
        if scene is not None and hasattr(scene, "paintr2"):
            scene.paintr2.active_material = material.name

        if not proxy.is_active(scene):
            obj = context.active_object
            if obj is not None and obj.type == 'MESH':
                for idx, slot in enumerate(obj.material_slots):
                    if slot.material == material:
                        obj.active_material_index = idx
                        break

        if session.state.is_open:
            proxy.sync(context)
        isolation.sync_fade(context)

        if session.state.is_open or paint.is_painting(context):
            paint.auto_sync_mode(context)
        else:
            paint.sync_canvas(context)

        session.tag_redraw()
        return {'FINISHED'}


def _sync_after_model_paint_change(context):
    if session.state.is_open:
        proxy.sync(context)
    isolation.sync_fade(context)
    if session.state.is_open:
        paint.auto_sync_mode(context)
    session.tag_redraw()


class PAINTR2_OT_toggle_model_paint(bpy.types.Operator):
    """Toggle whether this model participates in painting"""

    bl_idname = "paintr2.toggle_model_paint"
    bl_label = "Toggle Model Paint"
    bl_options = {'REGISTER', 'INTERNAL'}

    name: bpy.props.StringProperty(name="Object")

    def execute(self, context):
        obj = bpy.data.objects.get(self.name)
        if obj is None or not hasattr(obj, "paintr2"):
            return {'CANCELLED'}
        obj.paintr2.paint_enabled = not obj.paintr2.paint_enabled
        _sync_after_model_paint_change(context)
        bpy.ops.ed.undo_push(message="Toggle Model Paint")
        return {'FINISHED'}


class PAINTR2_OT_solo_model_paint(bpy.types.Operator):
    """Enable painting on only this model, or re-enable all if already solo"""

    bl_idname = "paintr2.solo_model_paint"
    bl_label = "Solo Model Paint"
    bl_options = {'REGISTER', 'INTERNAL'}

    name: bpy.props.StringProperty(name="Object")

    def execute(self, context):
        objs = paintset.paint_objects(context.scene)
        if not objs:
            return {'CANCELLED'}
        enabled = [o for o in objs if paintset.is_paint_enabled(o)]
        if len(enabled) == 1 and enabled[0].name == self.name:
            for obj in objs:
                obj.paintr2.paint_enabled = True
        else:
            for obj in objs:
                obj.paintr2.paint_enabled = (obj.name == self.name)
        _sync_after_model_paint_change(context)
        bpy.ops.ed.undo_push(message="Solo Model Paint")
        return {'FINISHED'}


class PAINTR2_OT_set_all_models_paint(bpy.types.Operator):
    """Enable or disable painting for every model in the paint set"""

    bl_idname = "paintr2.set_all_models_paint"
    bl_label = "Set All Models Paint"
    bl_options = {'REGISTER', 'INTERNAL'}

    enabled: bpy.props.BoolProperty(name="Enabled", default=True)

    def execute(self, context):
        for obj in paintset.paint_objects(context.scene):
            obj.paintr2.paint_enabled = bool(self.enabled)
        _sync_after_model_paint_change(context)
        bpy.ops.ed.undo_push(message="Set All Models Paint")
        return {'FINISHED'}


class PAINTR2_OT_isolate_refresh(bpy.types.Operator):
    """Hide everything outside the paint set again"""

    bl_idname = "paintr2.isolate_refresh"
    bl_label = "Refresh Isolation"
    bl_options = {'REGISTER', 'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return bool(paintset.paint_objects(context.scene))

    def execute(self, context):
        hidden = isolation.isolate(context)
        isolation.sync_fade(context)
        session.tag_redraw()
        self.report({'INFO'}, f"{hidden} object(s) hidden")
        return {'FINISHED'}


class PAINTR2_OT_show_all(bpy.types.Operator):
    """Show everything the paint session hid"""

    bl_idname = "paintr2.show_all"
    bl_label = "Show Hidden Objects"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return isolation.is_isolated(context)

    def execute(self, context):
        shown = isolation.restore(context)
        session.tag_redraw()
        self.report({'INFO'}, f"{shown} object(s) shown")
        return {'FINISHED'}


CLASSES = (
    PAINTR2_OT_select_object,
    PAINTR2_OT_select_material,
    PAINTR2_OT_toggle_model_paint,
    PAINTR2_OT_solo_model_paint,
    PAINTR2_OT_set_all_models_paint,
    PAINTR2_OT_isolate_refresh,
    PAINTR2_OT_show_all,
)
