# SPDX-License-Identifier: GPL-3.0-or-later
"""Baking a compiled stack down to exportable textures.

An EMIT bake reads exactly the emission colour, which makes it the one bake
type that returns a channel untouched by lighting. So the recipe is: point
Emission at the channel being baked, bake, put the material back.

That used to be free -- the material *was* wired through Emission. Since the
channels arrived it is wired through a Principled BSDF instead (what you paint
is no longer what you see; roughness has to be seen under light). So the
Emission detour is now set up and torn down around each bake, by
`_channel_emission`, and the material is restored by recompiling it.

Measured facts on Blender 5.2 (see docs/05_BLENDER_52_NOTES.md):

* **Baking requires Cycles.** Under EEVEE `object.bake` fails outright with
  "Current render engine does not support baking", so the engine is switched
  for the duration of the bake and put back afterwards.
* `RenderSettings.engine` is a **dynamic** enum: introspecting
  `bl_rna.properties["engine"].enum_items` lists only `BLENDER_EEVEE`, yet
  assigning `'CYCLES'` works because the Cycles add-on registers its engine at
  runtime. Never decide Cycles is missing by reading that list -- try the
  assignment.
* The bake target is the **active Image Texture node at the material's top
  level**. Nodes inside a node group are not eligible, which is exactly why a
  temporary target node is added and removed around the bake.
* One `object.bake` call covers every material slot at once, each writing
  into its own target. No need to bake per material.
* A byte image with an sRGB colorspace stores *encoded* values: a linear 0.5
  reads back as ~0.737 through `image.pixels`. That is correct, not a bug --
  the PNG on disk ends up properly sRGB encoded.
* **A UDIM target takes the whole set in one bake** (D181): Cycles writes each
  tile at its own size, and leaves a tile no UV reaches untouched. What comes
  after -- filling, flipping green -- is per tile, and the file is one per tile,
  `Body_base_color.1001.png` and on.
"""

import contextlib
import os
import re

import bpy

from . import dilate
from . import meshmaps
from . import nodegen
from . import udim


BAKE_TARGET_NAME = "PaintR2 Bake Target"

FILE_FORMATS = {
    'PNG': ".png",
    'OPEN_EXR': ".exr",
    'TARGA': ".tga",
    'JPEG': ".jpg",
}


class BakeResult:
    """What a bake produced, for the operator to report."""

    def __init__(self):
        self.images = []        # (material, image) pairs
        self.saved = []         # filepaths written
        self.error = None       # the exception that stopped the bake
        self.skipped = []       # (material name, reason)

    @property
    def ok(self):
        return self.error is None and bool(self.images)


# --- baking one channel through Emission ------------------------------------


class _SoloSuspended:
    """Turn solo off for the length of a bake, and put it back after.

    Solo is a way of looking at the stack, never a property of it (D108). It
    lives inside the compiled group, though, which is exactly what a bake
    reads -- so without this, baking while looking at one layer would export
    that one layer and nothing would say why.
    """

    def __init__(self, materials):
        self.saved = []
        for material in materials:
            document = getattr(material, "paintr2", None)
            if document is None or document.solo_mode == 'NONE':
                continue
            self.saved.append(
                (material, document.solo_mode, document.solo_index)
            )
            document.solo_clear()
            nodegen.compile_material(material)

    def restore(self):
        for material, mode, index in self.saved:
            document = material.paintr2
            document.solo_index = index
            document.solo_mode = mode
            nodegen.compile_material(material)
        self.saved = []


class _EmissionDetour:
    """Point the material's surface at one channel, for the length of a bake.

    A context manager because the restore matters more than the setup: a bake
    that raises must not leave the user looking at a material wired to an
    Emission node. Restoring is a recompile -- the wiring is generated, so
    regenerating it is both the simplest and the most certain way back.
    """

    def __init__(self, material, channel, encode=False):
        self.material = material
        self.channel = channel
        # For a file rather than for reading back: Height goes out as
        # (h + 1) / 2, so a PNG -- which has no negative half -- holds a dent
        # (09_PLAN §4.1). Measured exact through a 16-bit PNG.
        self.encode = encode
        self.nodes = []

    def __enter__(self):
        from . import document as doc

        tree = self.material.node_tree
        group_node = tree.nodes.get(nodegen._OWNED["group"])
        output = nodegen._surface_output(tree)
        if group_node is None or output is None:
            raise RuntimeError("this material has no PaintR2 stack in it")

        source = group_node.outputs.get(doc.channel_label(self.channel))
        if source is None:
            raise RuntimeError(f"the stack has no {self.channel} output")

        emission = tree.nodes.new('ShaderNodeEmission')
        emission.name = "PaintR2 Bake Emission"
        emission.location = (-120.0, 320.0)
        self.nodes.append(emission)

        if self.encode and doc.channel_kind(self.channel) == 'SIGNED':
            shift = tree.nodes.new('ShaderNodeMath')
            shift.operation = 'MULTIPLY_ADD'
            shift.name = "PaintR2 Bake Encode"
            shift.location = (-300.0, 320.0)
            shift.inputs[1].default_value = 0.5
            shift.inputs[2].default_value = 0.5
            tree.links.new(source, shift.inputs[0])
            self.nodes.append(shift)
            source = shift.outputs[0]

        tree.links.new(source, emission.inputs["Color"])
        tree.links.new(emission.outputs["Emission"], output.inputs["Surface"])
        return self

    def __exit__(self, *exc):
        tree = self.material.node_tree
        for node in self.nodes:
            try:
                tree.nodes.remove(node)
            except (RuntimeError, ReferenceError):
                pass
        # The wiring is a generated product; regenerating it is the restore.
        nodegen.ensure_material_wiring(
            self.material, nodegen.ensure_group(self.material)
        )
        return False


class _NormalDetour(_EmissionDetour):
    """The surface's own normal, for an exported normal map.

    An exported normal carries the height in it (09_PLAN S9), and Cycles'
    tangent normal bake already reads Normal Map + Bump the way the viewport
    does (measured) -- so the export bakes the *surface* rather than the
    stack's Normal output. Built here rather than borrowed from the material,
    because Unlit and Mesh Map wire no surface detail at all, and an export
    must not depend on how the material is being looked at.
    """

    def __enter__(self):
        tree = self.material.node_tree
        group_node = tree.nodes.get(nodegen._OWNED["group"])
        output = nodegen._surface_output(tree)
        if group_node is None or output is None:
            raise RuntimeError("this material has no PaintR2 stack in it")

        surface = tree.nodes.new('ShaderNodeBsdfDiffuse')
        normal_map = tree.nodes.new('ShaderNodeNormalMap')
        normal_map.space = 'TANGENT'
        bump = tree.nodes.new('ShaderNodeBump')
        bump.inputs["Distance"].default_value = nodegen.HEIGHT_DISTANCE
        for node, y in ((surface, 320.0), (normal_map, 160.0), (bump, 0.0)):
            node.name = "PaintR2 Bake Normal"
            node.location = (-120.0, y + 320.0)
            self.nodes.append(node)

        tree.links.new(group_node.outputs["Normal"], normal_map.inputs["Color"])
        tree.links.new(group_node.outputs["Height"], bump.inputs["Height"])
        tree.links.new(normal_map.outputs["Normal"], bump.inputs["Normal"])
        tree.links.new(bump.outputs["Normal"], surface.inputs["Normal"])
        tree.links.new(surface.outputs["BSDF"], output.inputs["Surface"])
        return self


def _bake_call(bake_type, **extra):
    """`object.bake` with a normal bake's axes written out: the scene's own
    settings are the user's, and a swizzle left there by hand is not what an
    exported map should be made with."""
    if bake_type == 'NORMAL':
        extra.update(normal_space='TANGENT', normal_r='POS_X',
                     normal_g='POS_Y', normal_b='POS_Z')
    bpy.ops.object.bake(type=bake_type, **extra)


@contextlib.contextmanager
def _tile_margin(scene, images):
    """The margin type a UDIM target needs, for the duration (`udim.BAKE_MARGIN_TYPE`)."""
    bake = scene.render.bake
    if not any(udim.is_tiled(image) for image in images):
        yield
        return
    previous = bake.margin_type
    bake.margin_type = udim.BAKE_MARGIN_TYPE
    try:
        yield
    finally:
        bake.margin_type = previous


def _flip_green(image):
    """OpenGL to DirectX: the only difference is which way green points."""
    for tile in udim.tiles_of(image):
        pixels = udim.read(image, tile)
        pixels[..., 1] = 1.0 - pixels[..., 1]
        udim.write(image, tile, pixels)


# --- temporary bake targets -------------------------------------------------


def _add_bake_target(material, image):
    """Add the node `object.bake` will write into, and make it active.

    `object.bake` looks for a node that is BOTH active and selected. Getting
    that state right needs care:

    bpy_struct wrappers are transient -- `tree.nodes.active` hands back a
    *different Python object* for the same node, so `other is node` is never
    True. An `other.select = other is node` loop therefore deselects
    everything including the target, and the bake fails with "No active and
    selected image texture node found". Clear first, then set; never identity-
    compare bpy_structs.
    """
    tree = material.node_tree

    node = tree.nodes.new('ShaderNodeTexImage')
    node.name = BAKE_TARGET_NAME
    node.label = BAKE_TARGET_NAME
    node.image = image
    # Parked away from the compiled layout so it never overlaps anything.
    node.location = (400.0, 400.0)

    for other in tree.nodes:
        other.select = False

    node.select = True
    tree.nodes.active = node

    return node


def _remove_bake_target(material, node):
    if node is None:
        return
    try:
        material.node_tree.nodes.remove(node)
    except (RuntimeError, ReferenceError):
        pass


def _new_bake_image(name, size, float_buffer=False, colorspace='sRGB',
                    tiles=None):
    """A fresh image to bake into, replacing any previous one of that name.

    `tiles` makes it a UDIM image, `size` each.
    """
    existing = bpy.data.images.get(name)
    if existing is not None:
        if tiles:
            matches = udim.same_tiles(existing, tiles, size, float_buffer)
        else:
            matches = (
                not udim.is_tiled(existing)
                and tuple(existing.size) == (size, size)
                and existing.is_float == bool(float_buffer)
            )
        if matches:
            existing.colorspace_settings.name = colorspace
            return existing
        # Wrong size, wrong precision or the wrong tiles: start over rather
        # than baking into a mismatched buffer.
        bpy.data.images.remove(existing)

    if tiles:
        # Colour space before the bake, for the reason given below.
        return udim.new_image(name, size, (0.0, 0.0, 0.0, 0.0), tiles,
                              colorspace, float_buffer=bool(float_buffer))

    image = bpy.data.images.new(
        name,
        width=size,
        height=size,
        alpha=True,
        float_buffer=float_buffer,
    )
    # Before the bake, never after: Cycles writes through whatever the target
    # says it is, and an sRGB target silently encodes the value.
    image.colorspace_settings.name = colorspace
    return image


def bake_image_name(material, channel='BASE_COLOR'):
    """`Body_paint_roughness`. The material name is already unique."""
    from . import document as doc

    return f"{material.name}_{doc.channel_suffix(channel)}"


# --- the bake ---------------------------------------------------------------


def paint_materials(obj):
    """Material slots of `obj` that actually carry a PaintR2 stack."""
    found = []
    for slot in obj.material_slots:
        material = slot.material
        if material is None:
            continue
        if not hasattr(material, "paintr2") or not len(material.paintr2.layers):
            continue
        found.append(material)
    return found


def doc_colorspace(channel):
    """The colour space a channel's bake target must be created in.

    Measured, and quiet when it is wrong: a 0.3137 emission baked into an sRGB
    target reads back as 0.5961. Every channel but Base Color is data, not a
    picture, and has to be Non-Color.
    """
    from . import document as doc

    entry = doc.channel_entry(channel)
    return entry[4] if entry else 'Non-Color'


def _wants_float(channel, forced=False):
    """Whether this channel's target needs a float buffer, i.e. 16-bit PNG.

    Measured: the bit depth of a saved PNG comes from the image buffer and
    from nothing else -- the save settings are ignored. So this one flag is
    the whole of the decision, and Normal and Height are the two channels
    8 bits visibly fails.
    """
    from . import document as doc

    return bool(forced) or doc.channel_float(channel)


def bake_channels(obj, channels, size, margin=16, float_buffer=False,
                  on_channel=None, settings=None, encode=False,
                  normal_format='OPENGL', materials=None):
    """Bake several channels, one after another. Returns {channel: BakeResult}.

    One bake per channel is the only way there is: Cycles has no bake type
    that reads "the Roughness of this stack", so each channel takes its turn
    being wired to an Emission and read back. Measured at 0.67 s per channel
    at 2K, which is what makes the loop acceptable rather than clever.

    The scene's bake settings are taken once for the whole loop rather than
    per channel -- see `bake_settings` for what that costs in the window. An
    export of several models passes its own `settings` in and they are taken
    once for all of them: six round trips became two, and two became one.

    `on_channel(channel, index)` is called before each bake. This is the only
    seam a progress report has: the bake blocks the main thread from the first
    channel to the last, so anything that wants to say how far along it is has
    to say so from in here.
    """
    channels = list(channels)
    out = {}
    scene = bpy.context.scene

    held = (
        contextlib.nullcontext(settings) if settings is not None
        else bake_settings(scene, margin)
    )

    with held as current:
        for index, channel in enumerate(channels):
            if on_channel is not None:
                on_channel(channel, index)
            out[channel] = bake_object(
                obj, size, margin=margin, float_buffer=float_buffer,
                channel=channel, settings=current, encode=encode,
                normal_format=normal_format, materials=materials,
            )
            if out[channel].error is not None:
                # One channel failing means the material is in a state the next
                # bake would inherit; stop rather than pile failures up.
                break
    return out


# --- one bake for many models ------------------------------------------------
#
# Cycles bakes objects one at a time, even inside one `object.bake` call: every
# object costs a full-size pixel array and a scene sync. Measured, 20 cubes on
# one material, 3 channels at 2K: 32 s one call per model, 28 s one call for
# all of them. What is fast is *one object* -- so models that share a material
# are joined into a throwaway mesh and baked once (D163).
#
# That is only right when the channel does not care which object a point
# belongs to. A paint layer reads UVs, and joined UVs are the same UVs; a
# procedural reading Object coordinates would read the proxy's instead. So
# the graph feeding the channel is checked first, and anything not on the
# list below sends the bake down the slow, always-right path.

# Nodes whose output depends only on their inputs.
_PURE_NODES = frozenset({
    'ShaderNodeMath', 'ShaderNodeVectorMath', 'ShaderNodeMix',
    'ShaderNodeMixRGB', 'ShaderNodeMapRange', 'ShaderNodeClamp',
    'ShaderNodeValue', 'ShaderNodeRGB', 'ShaderNodeInvert',
    'ShaderNodeHueSaturation', 'ShaderNodeGamma', 'ShaderNodeBrightContrast',
    'ShaderNodeValToRGB', 'ShaderNodeRGBCurve', 'ShaderNodeFloatCurve',
    'ShaderNodeVectorCurve', 'ShaderNodeMapping', 'ShaderNodeRGBToBW',
    'ShaderNodeSeparateColor', 'ShaderNodeCombineColor',
    'ShaderNodeSeparateXYZ', 'ShaderNodeCombineXYZ', 'ShaderNodeVectorRotate',
    'NodeReroute', 'NodeGroupOutput',
})

# Textures that read an implicit coordinate when their Vector is unlinked:
# Generated for all of them, which is the object's own box. Linked, they are
# as pure as what feeds them.
_TEXTURE_NODES = frozenset({
    'ShaderNodeTexNoise', 'ShaderNodeTexChecker', 'ShaderNodeTexVoronoi',
    'ShaderNodeTexWave', 'ShaderNodeTexGradient', 'ShaderNodeTexMagic',
    'ShaderNodeTexBrick', 'ShaderNodeTexGabor',
})


# The per-object coordinates a joined proxy can carry for each model, as
# attributes, standing in for the Texture Coordinate outputs of the same name.
_COORDINATES = ("Object", "Generated", "Normal")


def _uv_only(material, channel):
    """True when `channel` of `material` reads nothing but UVs and constants."""
    return _join_needs(material, channel) == set()


def _join_needs(material, channel):
    """What a joined bake of `channel` needs carried per model, or None.

    An empty set: UVs and constants only. A set of `_COORDINATES`: the graph
    also reads those, and the proxy can carry them (`_CoordinateSwap`). None:
    it reads something no proxy can reproduce, and the models are baked as
    themselves.
    """
    from . import document as doc

    tree = material.node_tree
    group_node = tree.nodes.get(nodegen._OWNED["group"]) if tree else None
    if group_node is None:
        return None
    socket = group_node.outputs.get(doc.channel_label(channel))
    if socket is None:
        return None

    seen = set()
    needs = set()

    def links_into(node_socket, links):
        return [link for link in links
                if link.to_socket == node_socket and not link.is_muted]

    def walk(output, links, outer):
        """`outer` is the chain of (group node, parent links) we are inside."""
        node = output.node
        key = (node.as_pointer(), output.identifier, len(outer))
        if key in seen:
            return True
        seen.add(key)

        kind = node.bl_idname
        if kind == 'ShaderNodeGroup':
            inner = node.node_tree
            if inner is None:
                return False
            out = next((n for n in inner.nodes
                        if n.bl_idname == 'NodeGroupOutput'
                        and n.is_active_output), None) or next(
                (n for n in inner.nodes if n.bl_idname == 'NodeGroupOutput'),
                None)
            if out is None:
                return True
            target = next((i for i in out.inputs
                           if i.identifier == output.identifier), None)
            if target is None:
                return True
            return walk_input(target, inner.links, outer + [(node, links)])

        if kind == 'NodeGroupInput':
            if not outer:
                return False
            group, parent_links = outer[-1]
            target = next((i for i in group.inputs
                           if i.identifier == output.identifier), None)
            if target is None:
                return True
            return walk_input(target, parent_links, outer[:-1])

        if kind == 'ShaderNodeTexCoord':
            if output.name == "UV":
                return True
            if output.name in _COORDINATES and getattr(node, "object", None) is None:
                needs.add(output.name)
                return True
            return False
        if kind == 'ShaderNodeUVMap':
            return not node.uv_map
        if kind == 'ShaderNodeTexImage':
            vector = node.inputs.get("Vector")
            return node.projection == 'FLAT' and (
                vector is None or walk_input(vector, links, outer, implicit=True))
        if kind in _TEXTURE_NODES:
            vector = node.inputs.get("Vector")
            if vector is None:
                return False
            if not links_into(vector, links):
                # Unlinked, a procedural texture reads Generated.
                needs.add("Generated")
        elif kind not in _PURE_NODES:
            return False

        return all(walk_input(i, links, outer) for i in node.inputs
                   if i.enabled)

    def walk_input(node_input, links, outer, implicit=False):
        incoming = links_into(node_input, links)
        if not incoming:
            return True
        return all(walk(link.from_socket, links, outer) for link in incoming)

    try:
        return needs if walk(socket, tree.links, []) else None
    except (AttributeError, ReferenceError, RuntimeError):
        return None


class _CannotJoin(Exception):
    """A model the proxy cannot stand in for; bake the models as themselves."""


def _attribute_name(coordinate):
    return f"PaintR2 {coordinate}"


class _CoordinateSwap:
    """Point the materials' Texture Coordinate outputs at the proxy's
    attributes, for the length of one bake.

    Every `Object` / `Generated` / `Normal` link out of a Texture Coordinate
    node -- nested groups included -- is moved onto an Attribute node reading
    the same coordinate off the proxy, and a procedural texture with nothing
    in its Vector gets Generated linked in explicitly. Undone on exit by name,
    since node and socket wrappers do not survive the tree changing.
    """

    def __init__(self, materials):
        self.materials = list(materials)
        self.added = []      # (tree, node name)
        self.moved = []      # (tree, from node, from id, to node, to id)
        self.sources = {}

    def _source(self, tree, coordinate):
        key = (tree.as_pointer(), coordinate)
        if key in self.sources:
            return self.sources[key]
        attribute = tree.nodes.new('ShaderNodeAttribute')
        attribute.attribute_type = 'GEOMETRY'
        attribute.attribute_name = _attribute_name(coordinate)
        self.added.append((tree, attribute.name))
        socket = attribute.outputs["Vector"]
        if coordinate == "Normal":
            # Interpolated across a smooth face, an attribute is not unit
            # length; the shading normal Cycles hands out is.
            normalize = tree.nodes.new('ShaderNodeVectorMath')
            normalize.operation = 'NORMALIZE'
            self.added.append((tree, normalize.name))
            tree.links.new(socket, normalize.inputs[0])
            socket = normalize.outputs["Vector"]
        self.sources[key] = socket
        return socket

    def __enter__(self):
        visited = set()

        def visit(tree):
            if tree is None or tree.as_pointer() in visited:
                return
            visited.add(tree.as_pointer())
            for node in list(tree.nodes):
                kind = node.bl_idname
                if kind == 'ShaderNodeGroup':
                    visit(node.node_tree)
                elif kind == 'ShaderNodeTexCoord':
                    for link in list(tree.links):
                        if link.from_node != node or \
                                link.from_socket.name not in _COORDINATES:
                            continue
                        record = (tree, node.name, link.from_socket.identifier,
                                  link.to_node.name, link.to_socket.identifier)
                        to_socket = link.to_socket
                        coordinate = link.from_socket.name
                        tree.links.remove(link)
                        tree.links.new(self._source(tree, coordinate), to_socket)
                        self.moved.append(record)
                elif kind in _TEXTURE_NODES:
                    vector = node.inputs.get("Vector")
                    if vector is not None and not vector.is_linked:
                        tree.links.new(self._source(tree, "Generated"), vector)

        for material in self.materials:
            visit(material.node_tree)
        return self

    def __exit__(self, *exc):
        # Removing the added nodes takes every link they made with them.
        for tree, name in self.added:
            node = tree.nodes.get(name)
            if node is not None:
                tree.nodes.remove(node)
        for tree, from_node, from_id, to_node, to_id in self.moved:
            source = tree.nodes.get(from_node)
            target = tree.nodes.get(to_node)
            if source is None or target is None:
                continue
            out = next((o for o in source.outputs if o.identifier == from_id), None)
            into = next((i for i in target.inputs if i.identifier == to_id), None)
            if out is not None and into is not None:
                tree.links.new(out, into)
        self.added, self.moved, self.sources = [], [], {}
        return False


class _JoinedProxy:
    """The models, joined into one throwaway object, for one bake.

    Evaluated meshes in world space, the render-active UV map of each (what
    `TexCoord.UV` reads), and only the faces of `materials` -- a slot without
    a bake target would make Cycles refuse the bake. Removed on exit, mesh and
    all.
    """

    def __init__(self, objects, materials, needs=()):
        self.objects = objects
        self.materials = list(materials)
        self.needs = set(needs)
        self.obj = None

    def __enter__(self):
        import numpy as np

        depsgraph = bpy.context.evaluated_depsgraph_get()
        coords, loop_verts, loop_starts, mat_index, uvs = [], [], [], [], []
        # Per model, in the proxy's own vertex / corner order.
        carried = {name: [] for name in self.needs}
        vertex_base = 0
        loop_base = 0

        for model in self.objects:
            evaluated = model.evaluated_get(depsgraph)
            mesh = evaluated.to_mesh()
            try:
                layer = next((l for l in mesh.uv_layers if l.active_render),
                             mesh.uv_layers.active)
                if layer is None:
                    raise RuntimeError(f"{model.name} has no UV map")

                n_verts, n_loops = len(mesh.vertices), len(mesh.loops)

                co = np.empty(n_verts * 3, dtype=np.float64)
                mesh.vertices.foreach_get("co", co)
                matrix = np.array(evaluated.matrix_world, dtype=np.float64)
                co_local = co.reshape(-1, 3)
                co = co_local @ matrix[:3, :3].T + matrix[:3, 3]

                verts = np.empty(n_loops, dtype=np.int32)
                mesh.loops.foreach_get("vertex_index", verts)
                uv = np.empty(n_loops * 2, dtype=np.float32)
                layer.uv.foreach_get("vector", uv)
                uv = uv.reshape(-1, 2)

                # Triangles, not polygons: the proxy is built from Blender's
                # own triangulation, which is the one Cycles renders. On a
                # quad that is not planar the two halves face different ways,
                # and a flat-shaded Normal is the *triangle's* -- measured, a
                # polygon normal disagreed on 4% of a wall's texels.
                mesh.calc_loop_triangles()
                n_tris = len(mesh.loop_triangles)
                tri_loops = np.empty(n_tris * 3, dtype=np.int32)
                mesh.loop_triangles.foreach_get("loops", tri_loops)
                tri_loops = tri_loops.reshape(-1, 3)
                indices = np.empty(n_tris, dtype=np.int32)
                mesh.loop_triangles.foreach_get("material_index", indices)

                remap = np.array([
                    self.materials.index(slot.material)
                    if slot.material in self.materials else -1
                    for slot in model.material_slots
                ] or [-1], dtype=np.int32)
                indices = remap[np.clip(indices, 0, len(remap) - 1)]
                keep = indices >= 0
                if not keep.any():
                    continue

                picked = tri_loops[keep].reshape(-1)
                indices = indices[keep]

                if "Object" in self.needs:
                    carried["Object"].append(co_local)
                if "Generated" in self.needs:
                    carried["Generated"].append(self._generated(model, co_local))
                if "Normal" in self.needs:
                    carried["Normal"].append(
                        self._normals(mesh, n_loops, n_tris, tri_loops)[keep]
                        .reshape(-1, 3))

                coords.append(co)
                loop_verts.append(verts[picked] + vertex_base)
                uvs.append(uv[picked])
                loop_starts.append(np.arange(len(indices)) * 3 + loop_base)
                mat_index.append(indices)
                vertex_base += n_verts
                loop_base += len(picked)
            finally:
                evaluated.to_mesh_clear()

        if not loop_starts:
            raise RuntimeError("none of the models has a face to bake")

        mesh = bpy.data.meshes.new("PaintR2 Bake Proxy")
        mesh.vertices.add(vertex_base)
        mesh.vertices.foreach_set("co", np.concatenate(coords).ravel())
        mesh.loops.add(loop_base)
        mesh.loops.foreach_set("vertex_index", np.concatenate(loop_verts))
        starts = np.concatenate(loop_starts)
        mesh.polygons.add(len(starts))
        mesh.polygons.foreach_set("loop_start", starts)
        mesh.polygons.foreach_set("material_index", np.concatenate(mat_index))
        layer = mesh.uv_layers.new(name="UVMap")
        layer.uv.foreach_set("vector", np.concatenate(uvs).ravel())
        for name, chunks in carried.items():
            domain = 'CORNER' if name == "Normal" else 'POINT'
            attribute = mesh.attributes.new(
                _attribute_name(name), 'FLOAT_VECTOR', domain)
            attribute.data.foreach_set(
                "vector", np.concatenate(chunks).astype(np.float32).ravel())
        mesh.update(calc_edges=True)
        for material in self.materials:
            mesh.materials.append(material)

        self.obj = bpy.data.objects.new("PaintR2 Bake Proxy", mesh)
        bpy.context.scene.collection.objects.link(self.obj)
        bpy.context.view_layer.update()
        return self.obj

    @staticmethod
    def _normals(mesh, n_loops, n_tris, tri_loops):
        """What `TexCoord.Normal` reads at each triangle corner, in object
        space, as an (n_tris, 3, 3) array: the corner normal on a smooth
        triangle, the triangle's own geometric normal on a flat one."""
        import numpy as np

        corner = np.empty(n_loops * 3, dtype=np.float32)
        mesh.corner_normals.foreach_get("vector", corner)
        out = corner.reshape(-1, 3)[tri_loops]

        smooth = np.empty(n_tris, dtype=bool)
        mesh.loop_triangles.foreach_get("use_smooth", smooth)
        flat = np.empty(n_tris * 3, dtype=np.float32)
        mesh.loop_triangles.foreach_get("normal", flat)
        flat = flat.reshape(-1, 3)
        out[~smooth] = flat[~smooth][:, None, :]
        return out

    @staticmethod
    def _generated(model, co):
        """Cycles' Generated coordinate for each vertex of `model`.

        Generated is the *original* coordinate (orco) mapped through the
        mesh's texture space: `(orco - location) / (2 * size) + 0.5`, with a
        zero size giving a flat 0.5 -- Cycles' own `mesh_texture_space`. With
        modifiers the orco is the undeformed vertex, which can be read back
        only while the vertex count is unchanged; otherwise the models are
        baked as themselves.
        """
        import numpy as np

        data = model.data
        if len(data.vertices) != len(co):
            raise _CannotJoin(f"{model.name}: modifiers change its vertices")
        if model.modifiers:
            orco = np.empty(len(data.vertices) * 3, dtype=np.float64)
            data.vertices.foreach_get("co", orco)
            orco = orco.reshape(-1, 3)
        else:
            orco = co
        location = np.array(data.texspace_location, dtype=np.float64)
        size = np.array(data.texspace_size, dtype=np.float64)
        scale = np.divide(0.5, size, out=np.zeros(3), where=size != 0.0)
        return orco * scale - (location * scale - 0.5)

    def __exit__(self, *exc):
        if self.obj is not None:
            mesh = self.obj.data
            bpy.data.objects.remove(self.obj, do_unlink=True)
            bpy.data.meshes.remove(mesh)
            self.obj = None
        return False


def _bake_joined(context, objects, materials, channel):
    """The fast path: one object, one bake, the user's own margin -- and with
    every island in one object, Blender's margin sees all of them and cannot
    spill over any (D163). False when the models cannot be joined."""
    needs = set()
    for material in materials:
        wanted = _join_needs(material, channel)
        if wanted is None:
            return False
        needs |= wanted

    proxy = _JoinedProxy(objects, materials, needs)
    try:
        proxy_obj = proxy.__enter__()
    except _CannotJoin:
        proxy.__exit__(None, None, None)
        return False
    try:
        with _CoordinateSwap(materials) if needs else contextlib.nullcontext():
            select_only(context, proxy_obj)
            bpy.ops.object.bake(type='EMIT')
    finally:
        proxy.__exit__(None, None, None)
    return True


def _bake_models(context, objects, materials, channel, bake_type, surface_normal):
    """One bake of `objects`: alone, joined into one mesh, or all selected."""
    if len(objects) == 1:
        select_only(context, objects[0])
        _bake_call(bake_type)
    elif not surface_normal and _bake_joined(
            context, objects, materials, channel):
        # A surface normal is not joined: its tangents belong to each
        # model's own shading, which a throwaway mesh would recompute.
        pass
    else:
        # A channel that reads more than UVs, so the models cannot be
        # joined: one bake call for all of them instead. Cycles bakes every
        # selected object into its own materials' active image, and a
        # shared image collects every object's islands: what it does not
        # write it leaves alone (`use_clear` is off). One call per model
        # used to cost a scene sync and kernel setup each, plus a full-size
        # readback to merge -- 20 models, 3 channels, 2K: 32 s.
        #
        # Margin 0, so a model's margin cannot land on another model's
        # islands; `bake_object` gives every island its margin with
        # `dilate.fill` afterwards.
        select_only(context, objects[0])
        for model in objects[1:]:
            model.select_set(True)
        _bake_call(bake_type, margin=0)


def bake_object(obj, size, margin=16, float_buffer=False, channel='BASE_COLOR',
                settings=None, encode=False, normal_format='OPENGL',
                materials=None):
    """Bake one channel of every PaintR2 material on `obj` into its own image.

    `obj` may also be a list of models. **Models that share a material share
    its image** (D162): they are baked together in one call at margin 0, so
    every model's islands land in it and nothing spills over a neighbour's,
    and the image is filled once afterwards (D163). Baking them one call
    each, as the export used to, blanked the shared image every time -- the
    texture that came out held only the last model's UVs.

    Returns a BakeResult. The scene's bake settings are restored afterwards,
    the temporary target nodes are always removed and the material is always
    wired back -- even if the bake raises.

    `settings` is the dict a surrounding `bake_settings` block is already
    holding. Given one, this does not push or pop the scene's bake settings at
    all -- the caller owns them for the whole run. Left out, one bake manages
    its own, which is what a single call has always done.

    `encode` is the export's question rather than a reader's: Height comes
    out as (h + 1) / 2, and Normal as the surface's normal with the height in
    it, green flipped for `normal_format` DIRECTX (09_PLAN S9). Without it a
    channel is baked as the stack computes it -- what the tests read back.

    `materials` narrows the bake to those texture sets (the export's material
    chips, 12_PLAN). The models' other slots are not baked: they get a
    throwaway target, because Cycles refuses a bake with a material that has
    no active image, and their faces land in it and are dropped.
    """
    result = BakeResult()
    objects = list(obj) if isinstance(obj, (list, tuple)) else [obj]

    for model in objects:
        if model is None or model.type != 'MESH':
            result.error = RuntimeError("Select a mesh object")
            return result

        if not model.data.uv_layers:
            result.error = RuntimeError(f"{model.name} has no UV map")
            return result

    # Which models carry which material, in slot order, once each.
    users = {}
    for model in objects:
        for material in paint_materials(model):
            users.setdefault(material, [])
            if model not in users[material]:
                users[material].append(model)
    if materials is not None:
        wanted = set(materials)
        users = {m: models for m, models in users.items() if m in wanted}
    chosen = list(users)
    materials = chosen
    if not materials:
        result.error = RuntimeError("No PaintR2 material on this object")
        return result

    # Every other material on these models: baked into a throwaway image.
    others = []
    for model in objects:
        for slot in model.material_slots:
            other = slot.material
            if (other is None or other in users or other in others
                    or not other.use_nodes or other.node_tree is None):
                continue
            others.append(other)

    # A channel the material does not carry has no output socket to bake, and
    # asking for one is a mistake worth naming rather than a black image.
    missing = [m.name for m in materials if not m.paintr2.uses(channel)]
    if missing:
        result.error = RuntimeError(
            f"{channel.title()} is not switched on for {', '.join(missing)}"
        )
        return result

    context = bpy.context
    scene = context.scene

    # Whatever is being looked at, the bake reads the whole stack.
    solo = _SoloSuspended(materials)

    # Anything a drag left waiting on a timer lands now: a bake cannot wait
    # for one, and reading a stack one drag out of date is silent and wrong.
    nodegen.flush()

    # Make sure the shader matches the stack before reading it -- and, on a
    # UDIM material, that every tile the UVs reach has pixels to read.
    from . import prepare

    for material in materials:
        prepare.extend_tiles(material)
        nodegen.compile_material(material)

    from . import document as doc

    surface_normal = encode and doc.channel_kind(channel) == 'NORMAL'
    bake_type = 'NORMAL' if surface_normal else 'EMIT'

    targets = []
    detours = []
    for material in materials:
        image = _new_bake_image(
            bake_image_name(material, channel), size,
            float_buffer=_wants_float(channel, float_buffer),
            colorspace=doc_colorspace(channel),
            tiles=udim.tiles_for(material),
        )
        targets.append((material, image, _add_bake_target(material, image)))
        detours.append(
            _NormalDetour(material, channel) if surface_normal
            else _EmissionDetour(material, channel, encode)
        )

    elsewhere = None
    elsewhere_nodes = []
    if others:
        elsewhere = bpy.data.images.new("PaintR2 Bake Elsewhere", 8, 8)
        elsewhere_nodes = [(other, _add_bake_target(other, elsewhere))
                           for other in others]

    owns_settings = settings is None
    previous = _push_bake_settings(scene, margin) if owns_settings else settings
    previous_selection = [o for o in context.view_layer.objects if o.select_get()]
    previous_active = context.view_layer.objects.active

    try:
        if previous.get("engine") is None and scene.render.engine != BAKE_ENGINE:
            raise RuntimeError(
                "Baking needs the Cycles render engine, which is not available "
                "in this Blender build"
            )

        for detour in detours:
            detour.__enter__()

        for _material, image, _node in targets:
            dilate.blank(image)

        with _tile_margin(scene, [image for _, image, _ in targets]):
            _bake_models(context, objects, materials, channel, bake_type,
                         surface_normal)

        # Everything past the margin is still black with no alpha, and an
        # exported texture carries that black into whatever renders it: the
        # first mip level averages it into the island's edge texels and the
        # seam shows as a dark line. Filling is part of writing the texture,
        # not a polish step -- see dilate.py.
        for _material, image, _node in targets:
            dilate.fill(image)
            if surface_normal and normal_format == 'DIRECTX':
                _flip_green(image)

        result.images = [(material, image) for material, image, _ in targets]
    except Exception as error:  # noqa: BLE001
        result.error = error
    finally:
        for detour in detours:
            detour.__exit__(None, None, None)

        for material, _, node in targets:
            _remove_bake_target(material, node)
        for other, node in elsewhere_nodes:
            _remove_bake_target(other, node)
        if elsewhere is not None and elsewhere.name in bpy.data.images:
            bpy.data.images.remove(elsewhere)

        solo.restore()

        if owns_settings:
            _pop_bake_settings(scene, previous)

        for scene_object in context.view_layer.objects:
            scene_object.select_set(scene_object in previous_selection)
        context.view_layer.objects.active = previous_active

    return result


def bake_mask(obj, material, layer, margin=4):
    """Freeze a layer's procedural mask into its painted mask image.

    A pattern that can be re-edited forever is the point of a procedural
    (D78) -- until the moment you want to paint on it. Then it has to become
    pixels, and this is where that happens: the pattern is baked through
    Cycles the same way a channel is, straight into the layer's mask image.

    The layer keeps both masks and they multiply, so the procedural is turned
    *off* afterwards -- leaving it on would apply the same pattern twice.

    Returns a `BakeResult`. The material is left exactly as it was found.
    """
    from . import procedural
    from . import storage

    result = BakeResult()

    if not layer.mask_procedural.enabled:
        result.error = RuntimeError("that layer has no procedural mask")
        return result

    tree = material.node_tree
    output = nodegen._surface_output(tree)
    if output is None:
        result.error = RuntimeError("this material has no output to bake from")
        return result

    from . import clipboard
    from . import prepare

    prepare.extend_tiles(material)
    image = layer.mask_image
    if image is None or clipboard.is_image_shared(image):

        image, _ = prepare.image_for(
            material,
            prepare.unique_image_name(f"{material.name}_{layer.name}_mask"),
            int(bpy.context.scene.paintr2.image_resolution),
            (1.0, 1.0, 1.0, 1.0),
            colorspace='Non-Color',
        )
        layer.mask_image = image

    context = bpy.context
    scene = context.scene

    nodegen.flush()

    made = []
    target = None
    previous = _push_bake_settings(scene, margin)
    previous_selection = [o for o in context.view_layer.objects if o.select_get()]
    previous_active = context.view_layer.objects.active

    try:
        if previous.get("engine") is None and scene.render.engine != BAKE_ENGINE:
            raise RuntimeError(
                "Baking needs the Cycles render engine, which is not available "
                "in this Blender build"
            )

        before = set(tree.nodes)
        factor = procedural.build_factor(
            tree, layer.mask_procedural, -1400.0, 900.0
        )
        made = [node for node in tree.nodes if node not in before]
        if factor is None:
            raise RuntimeError("that pattern cannot be baked")

        emission = tree.nodes.new('ShaderNodeEmission')
        emission.name = "PaintR2 Mask Bake"
        emission.location = (-200.0, 900.0)
        made.append(emission)

        tree.links.new(factor, emission.inputs["Color"])
        tree.links.new(emission.outputs["Emission"], output.inputs["Surface"])

        target = _add_bake_target(material, image)

        select_only(context, obj)

        dilate.blank(image)
        with _tile_margin(scene, [image]):
            bpy.ops.object.bake(type='EMIT')
        dilate.fill(image)

        # The pattern is in the pixels now; leaving it switched on as well
        # would multiply the same mask by itself.
        layer.mask_procedural.enabled = False
        layer.mask_enabled = True

        storage.adopt_new_image(image)
        result.images = [(material, image)]
    except Exception as error:  # noqa: BLE001
        result.error = error
    finally:
        _remove_bake_target(material, target)
        for node in made:
            try:
                tree.nodes.remove(node)
            except (RuntimeError, ReferenceError):
                pass

        # The wiring is generated; regenerating it is the restore.
        nodegen.compile_material(material)

        _pop_bake_settings(scene, previous)

        for scene_object in context.view_layer.objects:
            scene_object.select_set(scene_object in previous_selection)
        context.view_layer.objects.active = previous_active

    return result


def bake_mask_result(obj, material, layer, size=0, margin=4):
    """Bake a layer's *finished* mask into a new image. Returns a BakeResult.

    The finished one: painted pixels, times the procedural pattern, through
    the whole mask effect stack. That is what the model is actually cut by,
    and it is the only thing worth calling "this layer's mask".

    Not `bake_mask`, which freezes a pattern *into* the layer's own mask image
    and switches the pattern off. This one touches nothing -- the image it
    produces belongs to the caller, and the layer is exactly as it was found.

    `size` of 0 means the mask image's own resolution, which keeps an export
    of a plain painted mask at the size it was painted at.
    """
    from . import storage

    result = BakeResult()

    if obj is None or obj.type != 'MESH':
        result.error = RuntimeError("Select a mesh object")
        return result
    if not obj.data.uv_layers:
        result.error = RuntimeError(f"{obj.name} has no UV map")
        return result
    if not layer.has_mask and not len(layer.mask_effects):
        result.error = RuntimeError("that layer has no mask")
        return result

    tree = material.node_tree
    output = nodegen._surface_output(tree)
    if output is None:
        result.error = RuntimeError("this material has no output to bake from")
        return result

    from . import prepare

    prepare.extend_tiles(material)

    if not size:
        painted = layer.mask_image
        size = painted.size[0] if painted is not None else int(
            bpy.context.scene.paintr2.image_resolution
        )

    context = bpy.context
    scene = context.scene

    nodegen.flush()

    made = []
    target = None
    image = None
    # A mask switched off is still a mask, and exporting one is a perfectly
    # ordinary thing to ask for -- the switch is about what the model shows,
    # not about what the mask is. So it is turned on for the bake and put back.
    was_enabled = layer.mask_enabled
    previous = _push_bake_settings(scene, margin)
    previous_selection = [o for o in context.view_layer.objects if o.select_get()]
    previous_active = context.view_layer.objects.active

    try:
        if previous.get("engine") is None and scene.render.engine != BAKE_ENGINE:
            raise RuntimeError(
                "Baking needs the Cycles render engine, which is not available "
                "in this Blender build"
            )

        if not was_enabled:
            layer.mask_enabled = True

        before = set(tree.nodes)
        # The compiler's own mask builder, pointed at the material's tree
        # instead of at the generated group. It emits nothing group-specific,
        # so the same function that decides what the mask *is* decides what
        # gets baked -- there is no second description to drift out of step.
        factor = nodegen._mask_socket(tree, layer, {}, 0, -1400.0, 900.0)
        made = [node for node in tree.nodes if node not in before]
        if factor is None:
            raise RuntimeError("that mask has nothing to bake")

        emission = tree.nodes.new('ShaderNodeEmission')
        emission.name = "PaintR2 Mask Export"
        emission.location = (-200.0, 900.0)
        made.append(emission)

        tree.links.new(factor, emission.inputs["Color"])
        tree.links.new(emission.outputs["Emission"], output.inputs["Surface"])

        image = _new_bake_image(
            f"{material.name}_{layer.name}_mask_export", size,
            float_buffer=False, colorspace='Non-Color',
            tiles=udim.tiles_for(material),
        )
        target = _add_bake_target(material, image)

        select_only(context, obj)
        dilate.blank(image)
        with _tile_margin(scene, [image]):
            bpy.ops.object.bake(type='EMIT')
        dilate.fill(image)

        result.images = [(material, image)]
        image = None
    except Exception as error:  # noqa: BLE001
        result.error = error
    finally:
        if image is not None:
            # It never became a result, so it must not be left in the file.
            try:
                bpy.data.images.remove(image)
            except (RuntimeError, ReferenceError):
                pass

        _remove_bake_target(material, target)
        for node in made:
            try:
                tree.nodes.remove(node)
            except (RuntimeError, ReferenceError):
                pass

        if layer.mask_enabled != was_enabled:
            layer.mask_enabled = was_enabled

        # The wiring is generated; regenerating it is the restore.
        nodegen.compile_material(material)

        _pop_bake_settings(scene, previous)

        for scene_object in context.view_layer.objects:
            scene_object.select_set(scene_object in previous_selection)
        context.view_layer.objects.active = previous_active

    return result


BAKE_ENGINE = 'CYCLES'


def select_only(context, obj):
    """Make `obj` the whole selection, without going through an operator.

    **MEASURED: `bpy.ops.object.select_all` fails in Texture Paint mode** --
    "context is incorrect" -- and the model is in Texture Paint mode for the
    whole time the PaintR2 window is open. Every bake started from inside the
    window therefore died on its first line, which is exactly what "bake does
    not happen in the add-on interface" was.

    `select_set` has no such restriction. It is also the shorter path: the
    operator only ever existed here to clear a selection.
    """
    for scene_object in context.view_layer.objects:
        if scene_object.select_get():
            scene_object.select_set(False)

    if obj is not None:
        obj.select_set(True)
        context.view_layer.objects.active = obj


def _push_bake_settings(scene, margin):
    """Apply the settings a clean EMIT bake needs, returning the old ones."""
    bake = scene.render.bake
    previous = {
        "margin": bake.margin,
        "use_clear": bake.use_clear,
        "target": bake.target,
        "engine": scene.render.engine,
    }

    bake.margin = margin
    # Off, so `_blank` can do the clearing instead. Blender's own clear blanks
    # to (0, 0, 0, 1) -- opaque black -- which leaves every texel claiming to
    # have been written and the alpha channel useless as a coverage mask.
    # `dilate.fill` needs that mask; see dilate.blank for the measurement.
    bake.use_clear = False
    bake.target = 'IMAGE_TEXTURES'

    # EEVEE cannot bake at all. The enum introspects as EEVEE-only even when
    # Cycles is installed, so the only way to find out is to try.
    if scene.render.engine != BAKE_ENGINE:
        try:
            scene.render.engine = BAKE_ENGINE
        except TypeError:
            previous["engine"] = None  # nothing to restore; Cycles is absent

    if hasattr(scene, "cycles"):
        previous["samples"] = scene.cycles.samples
        # EMIT is a straight shader evaluation; extra samples buy nothing.
        scene.cycles.samples = 1

        # One sample, but still one sample per texel of a 4K image across
        # every material on the object. `scene.cycles.device` defaults to CPU
        # and the preference the user set years ago does not move it; see
        # meshmaps._bake_device.
        previous["device"] = scene.cycles.device
        scene.cycles.device = meshmaps._bake_device()

    return previous


def _pop_bake_settings(scene, previous):
    bake = scene.render.bake
    bake.margin = previous["margin"]
    bake.use_clear = previous["use_clear"]
    bake.target = previous["target"]

    if "device" in previous and hasattr(scene, "cycles"):
        scene.cycles.device = previous["device"]

    if previous.get("engine"):
        scene.render.engine = previous["engine"]

    if "samples" in previous and hasattr(scene, "cycles"):
        scene.cycles.samples = previous["samples"]


@contextlib.contextmanager
def bake_settings(scene, margin):
    """Hold the EMIT bake settings for a whole run of bakes, not one.

    `_push_bake_settings` switches `render.engine` to Cycles and back, and
    doing that per channel is what an export used to cost: six round trips for
    two models of three channels. In a background Blender that is free -- there
    is no viewport to re-sync. In the window it is not: the PaintR2 region *is*
    a 3D viewport showing the very material being rewired, so each switch makes
    Blender drop and rebuild the draw engine's state for it.

    So the settings are taken once around the whole export and `bake_object` is
    told not to take them again. It still takes them for itself when called
    alone -- every test and the mask bake rely on that, and a single bake has
    nothing to amortise.
    """
    previous = _push_bake_settings(scene, margin)
    try:
        yield previous
    finally:
        _pop_bake_settings(scene, previous)


def cycles_available():
    """True when the engine can be switched to Cycles, i.e. baking can work."""
    scene = bpy.context.scene
    if scene is None:
        return False
    if scene.render.engine == BAKE_ENGINE:
        return True

    original = scene.render.engine
    try:
        scene.render.engine = BAKE_ENGINE
    except TypeError:
        return False
    finally:
        try:
            scene.render.engine = original
        except TypeError:
            pass
    return True


# --- saving -----------------------------------------------------------------


# What no file name may hold on Windows, plus the separators everywhere.
_UNSAFE_IN_FILE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def file_name(name):
    """`name` as a file name every platform accepts.

    Only what would fail is replaced. `bpy.path.clean_name` would also turn
    spaces, dots and every non-ASCII letter into underscores, and an exported
    texture is a file the user named and goes looking for by that name.
    Windows refuses `: * ? " < > |` outright and quietly drops a trailing dot
    or space, which would make two names one file.
    """
    cleaned = _UNSAFE_IN_FILE_NAME.sub("_", name).rstrip(". ")
    return cleaned or "_"


def export_stem(name, prefix="", suffix=""):
    """File stem with optional prefix and suffix, sanitized for every OS."""
    return file_name(f"{prefix or ''}{name}{suffix or ''}")


def save_image(image, directory, file_format='PNG', prefix="", suffix=""):
    """Write `image` into `directory`, returning the absolute path.

    A UDIM image is one file per tile; any suffix goes before Blender's
    `.<UDIM>` tile token so the tile number always remains at the end.
    """
    directory = bpy.path.abspath(directory)
    os.makedirs(directory, exist_ok=True)

    extension = FILE_FORMATS.get(file_format, ".png")
    stem = export_stem(image.name, prefix=prefix, suffix=suffix)
    tile = ".<UDIM>" if udim.is_tiled(image) else ""
    path = os.path.join(directory, stem + tile + extension)

    image.filepath_raw = path
    image.file_format = file_format
    image.save()

    return path
