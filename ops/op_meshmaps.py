# SPDX-License-Identifier: GPL-3.0-or-later
"""Baking mesh maps, and setting a scene up to bake them off a high-poly.

Two operators, in the order they are used:

    paintr2.measure_cage          measure the two surfaces and write the
                                  extrusion and ray distance they need
    paintr2.bake_mesh_maps        bake, one set of maps per material in the
                                  paint set

There used to be a third -- `setup_highpoly_bake`, which made the collection
pair. "Set Models" makes `Paint` and `Paint_high` now, so a second button
that made a second kind of pair was a second convention to learn for nothing
(D142). Dropping the high-polys into `Paint_high` is the whole of the setup.

The pairing rules they both obey live in `paintset.py`, and the bake itself is
`meshmaps.py`. What is here is the reporting -- which is most of the value,
because every failure mode of a high-poly bake is silent otherwise.
"""

import shutil
import tempfile
import time

import bpy

from .. import paintset
from .. import external
from .. import isolation
from .. import meshmaps


def _selected_meshes(context):
    """The mesh objects to work on.

    The paint set first, because that is what the session is: a mesh map is
    baked for every model being painted, and with the models isolated the
    "selection" is whatever the last click in the viewport left behind.
    Outside a paint set the old rule stands -- the selection, or the active
    object -- so this still works on a file nobody has run Set Models on.
    """
    models = paintset.paint_objects()
    if models:
        return models

    chosen = [
        obj for obj in context.selected_objects
        if obj is not None and obj.type == 'MESH'
    ]
    if chosen:
        return chosen

    active = context.active_object
    if active is not None and active.type == 'MESH':
        return [active]
    return []


def model_bake_enabled(obj):
    """Whether the model is ticked for baking."""
    props = getattr(obj, "paintr2", None)
    return props is None or props.bake_enabled


def bake_targets(context):
    """The models a bake produces maps for: every ticked model.

    Each model in the paint set (or the selection outside a paint set) carries
    its own `Object.paintr2.bake_enabled` flag, on by default so an untouched
    scene bakes every model. Unticked models keep the maps they have.
    """
    return [obj for obj in _selected_meshes(context) if model_bake_enabled(obj)]


def bake_groups(context):
    """[(material, [models])]: what a bake makes, and who goes into each.

    **Maps are per material, not per model** (D160). A material is a texture
    set, and every model that carries it shares its texture -- so one map is
    baked for all of them together. Whether their UVs overlap is the
    artist's to keep apart, exactly as it is for the paint.

    The materials are those of `bake_targets` that are ticked in the Objects /
    Materials list (`bake_enabled`, D161); the models in each are every
    model that carries it. Baking a subset of models still has to include
    neighbours that share one of those materials, or their half of the map
    would be wiped by the half that was asked for.
    """
    models = _selected_meshes(context)
    order = []
    for obj in bake_targets(context):
        for material in meshmaps.materials_of(obj):
            if material not in order and bake_enabled(material):
                order.append(material)
    return [
        (material, [obj for obj in models
                    if material in meshmaps.materials_of(obj)])
        for material in order
    ]


def bake_enabled(material):
    """Whether the material is ticked for baking (D161)."""
    document = getattr(material, "paintr2", None)
    return document is None or document.bake_enabled


def _high_for(props, obj):
    """The high-poly `obj` bakes from, or None for a normal bake."""
    if not props.use_highpoly_bake:
        return None
    partner = paintset.find_high(obj, props.highpoly_suffix)
    return partner.object if partner else None


def _no_material(context):
    """The models a bake has no texture set to put a map in."""
    return [obj.name for obj in bake_targets(context)
            if not meshmaps.materials_of(obj)]


def occluders(context, obj):
    """The other models that may shadow `obj`'s AO. Empty for Self Only.

    Drawn from every model, not from `bake_targets`: choosing which models to
    bake is about which maps to *make*, and has nothing to say about what
    those maps see.
    """
    props = context.scene.paintr2
    if props.bake_occluders != 'MODELS':
        return []

    high_of = (lambda model: _high_for(props, model)) if props.use_highpoly_bake else None
    return meshmaps.occluders_for(obj, _selected_meshes(context), high_of)


def _dropped_note(names):
    """The front of a report for models that came out of a bake with no map.

    A bake where one of two models produced nothing still opens with
    "Baked N map(s)", and the reason lands at the end of the line behind a
    semicolon, where it reads as a footnote to a success. Naming those models
    first, in warning colour, is the difference between noticing and not
    (D157).
    """
    return f"No map for {', '.join(names)}. "


def _why(skipped, context=None):
    """The first reason a bake made nothing -- or, with none on record,
    whether no model or no material was ticked."""
    if skipped:
        return skipped[0]
    if context is not None and not bake_targets(context):
        return "No model is ticked for baking"
    return "No material is ticked for baking"


def _note(names, name):
    if name not in names:
        names.append(name)


def _bake_with_cycles(context, material, models, wanted, skipped, dropped,
                      fallback=None):
    """Bake one material's maps with Cycles. Returns (images, error).

    The one place both operators bake through Cycles: the Cycles operator for
    every material, the external one for a material its baker could not be
    started for. What to do with an error is the caller's -- the Cycles
    operator stops, the external one notes it and goes on.

    With Highpoly Bake on, each model that has a partner in `Paint_high` bakes
    from its high-poly and any model without one falls back to a normal bake
    (high-poly-only maps such as Normal and Height are skipped for it).
    """
    props = context.scene.paintr2
    parts = []
    no_high = []
    for obj in models:
        high = _high_for(props, obj)
        if props.use_highpoly_bake and high is None:
            no_high.append(obj.name)
        parts.append(meshmaps.BakePart(obj, high, occluders(context, obj)))
    if not parts:
        return {}, None

    # A hidden object is not in the depsgraph, and a ray that lands on
    # nothing bakes a blank map without saying so. The high-polys are in
    # `Paint_high` and the session hides that collection, so every bake goes
    # through here.
    with isolation.suspended(context):
        result = meshmaps.bake_material(
            material,
            parts,
            wanted,
            size=int(props.mesh_map_resolution),
            margin=props.bake_margin,
            smooth=props.curvature_smooth,
            options=meshmaps.BakeOptions.from_scene(context.scene),
        )

    if result.error is not None:
        return {}, result.error
    if not result.images:
        _note(dropped, material.name)
    elif fallback is not None:
        for name in no_high:
            _note(fallback, name)
    for identifier, reason in result.skipped:
        _note(skipped,
              f"{material.name}: {meshmaps.map_label(identifier)} {reason}")
    return result.images, None


class PAINTR2_OT_measure_cage(bpy.types.Operator):
    """Measure the selected pairs and fill in Extrusion and Max Ray Distance

    The two numbers do not have to be guessed. For every vertex of a low-poly
    the nearest point on its high-poly is found, and which side it is on is
    read off the low-poly's normal: outward is what the extrusion has to
    clear, inward is what the ray has to reach.

    What the fields get is the measured maximum times the safety factor,
    because a vertex is a sample and the surface between two of them can bulge
    further than either.
    """

    bl_idname = "paintr2.measure_cage"
    bl_label = "Measure"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return bool(bake_targets(context))

    def execute(self, context):
        props = context.scene.paintr2

        outward = 0.0
        inward = 0.0
        measured = 0
        missing = []

        for obj in bake_targets(context):
            partner = paintset.find_high(obj, props.highpoly_suffix)
            if not partner:
                missing.append(partner.reason)
                continue

            reading = meshmaps.measure_cage(obj, partner.object)
            if not reading.ok:
                missing.append(f"{obj.name}: {reading.error}")
                continue

            outward = max(outward, reading.outward)
            inward = max(inward, reading.inward)
            measured += 1

        if measured == 0:
            self.report(
                {'ERROR'},
                "Nothing to measure. " + (missing[0] if missing else ""),
            )
            return {'CANCELLED'}

        safety = props.cage_safety
        props.measured_outward = outward
        props.measured_inward = inward
        props.cage_extrusion = outward * safety
        props.max_ray_distance = (outward + inward) * safety * 2.0
        # A dent in the high-poly that the low-poly cuts across is exactly the
        # depth the height map has to be able to show.
        props.height_range = max(outward, inward, 1e-4) * safety

        note = f"Measured {measured} pair(s): out {outward:.4f}, in {inward:.4f}"
        if missing:
            note += f"  ({len(missing)} skipped)"
        self.report({'INFO'}, note)
        return {'FINISHED'}


class PAINTR2_OT_bake_mesh_maps_external(bpy.types.Operator):
    """Bake the ticked mesh maps with the external baker

    Modal, and that is the whole point: the bake runs in another process, so
    Blender keeps drawing, the progress bar is real, and Escape actually stops
    it. Cycles' bake blocks the main thread instead -- the window stops
    answering and the desktop offers to kill it.

    One run produces every ticked map. The BVH is built once and the UVs are
    rasterized once, where Cycles pays a scene sync and a BVH build per map.
    """

    bl_idname = "paintr2.bake_mesh_maps_external"
    bl_label = "Bake Mesh Maps"
    bl_options = {'REGISTER'}

    _timer = None
    _job = None
    _queue = None
    _done = 0
    _maps = 0

    @classmethod
    def poll(cls, context):
        return bool(_selected_meshes(context)) and external.available() is not None

    def _start_next(self, context):
        """Kick off the next model, or return False when there are none."""
        from .. import external as ext

        while self._queue:
            material, obj, high, tile = self._queue.pop(0)
            if material != self._material:
                self._flush()
                self._material = material

            if self._unstartable:
                self._fall_back(context, material)
                continue

            props = context.scene.paintr2
            options = meshmaps.BakeOptions.from_scene(context.scene)

            wanted = 0
            for identifier in meshmaps.MAP_IDS:
                if not getattr(props, "bake_map_" + identifier.lower(), False):
                    continue
                if meshmaps.needs_high(identifier) and high is None:
                    _note(self._skipped,
                          f"{obj.name}: {meshmaps.map_label(identifier)} "
                          "needs a high-poly")
                    continue
                wanted |= ext.MAP_BITS[identifier]

            if not wanted:
                self._done += 1
                _note(self._dropped, obj.name)
                continue

            try:
                path = ext.prepare(
                    obj, high, self._directory, int(props.mesh_map_resolution),
                    props.mesh_map_samples, wanted, options,
                    occluders=occluders(context, obj), material=material,
                    tile=tile)
            except Exception as error:  # noqa: BLE001
                _note(self._skipped, f"{obj.name}: {error}")
                _note(self._dropped, obj.name)
                continue

            self._current = obj
            self._tile = tile
            try:
                self._job = ext.Job(ext.available(), path, path[:-5] + ".pr2m")
            except OSError as error:
                # The binary is there and would not start: no OpenCL runtime,
                # an antivirus holding it, a file that is not for this
                # machine. It will not start for the next material either, so
                # the rest of the run is Cycles' -- slower, and a bake rather
                # than an error.
                self._job = None
                self._unstartable = str(error) or type(error).__name__
                self._fall_back(context, material)
                continue
            return True

        self._flush()
        return False

    def _fall_back(self, context, material):
        """Bake all of `material` with Cycles, in place of the baker.

        Whole materials, never half of one: the models of this material the
        baker already did are thrown away and Cycles bakes all of them, so a
        map is never one backend's on one model and the other's on the next.
        """
        rest = [entry for entry in self._queue if entry[0] == material]
        self._queue = [entry for entry in self._queue if entry[0] != material]
        self._pending = {}
        self._done += 1 + len(rest)

        props = context.scene.paintr2
        wanted = [identifier for identifier in meshmaps.MAP_IDS
                  if getattr(props, "bake_map_" + identifier.lower(), False)]
        images, error = _bake_with_cycles(
            context, material, self._groups.get(material, []), wanted,
            self._skipped, self._dropped, self._fallback)
        if error is not None:
            _note(self._skipped, f"{material.name}: {error}")
            _note(self._dropped, material.name)
        if images:
            self._models.update(model.name for model in self._groups.get(material, []))
            self._maps += len(images)
            self._materials += 1
            self._with_cycles += 1

    def _flush(self):
        """Turn the material collected so far into its images."""
        from .. import external as ext

        if self._material is not None and self._pending:
            images = ext.apply_maps(self._material, self._pending)
            self._maps += len(images)
            if images:
                self._materials += 1
        self._pending = {}

    def _queue_up(self, context):
        """Reset the run, and line up every (material, model, high-poly)."""
        props = context.scene.paintr2
        self._skipped = []
        self._dropped = []
        self._fallback = []
        self._done = 0
        self._maps = 0
        self._materials = 0
        self._material = None
        self._pending = {}
        self._current = None
        self._tile = None
        self._models = set()
        self._unstartable = ""
        self._with_cycles = 0
        self._groups = {}
        self._directory = tempfile.mkdtemp(prefix="paintr2_bake_")

        for name in _no_material(context):
            _note(self._skipped, f"{name} has no material to bake through")
            _note(self._dropped, name)

        self._queue = []
        for material, models in bake_groups(context):
            self._groups[material] = models
            for obj in models:
                high = _high_for(props, obj)
                if props.use_highpoly_bake and high is None:
                    _note(self._fallback, obj.name)
                # A UDIM material is one run per tile the model has faces on:
                # the baker rasterises 0..1 and nothing else.
                for tile in self._tiles(material, obj):
                    self._queue.append((material, obj, high, tile))
        self._total = len(self._queue)

    @staticmethod
    def _tiles(material, obj):
        """The UDIM tiles `obj` covers with `material`, or [None] if plain."""
        from .. import udim

        if udim.tiles_for(material) is None:
            return [None]
        tiles = set()
        for index, slot in enumerate(obj.material_slots):
            if slot.material == material:
                tiles.update(udim.object_tiles(obj, index)[0])
        return sorted(tiles)

    def execute(self, context):
        # Called when something runs the operator without a window -- a script,
        # or a headless session. There is no modal loop to hang off there, so
        # it waits instead. Same work, no progress bar.
        return self._run_blocking(context)

    def invoke(self, context, event):
        self._queue_up(context)
        if not self._queue or not self._start_next(context):
            if self._materials:
                # Everything went to Cycles, and is already done.
                self._report(context)
                self._finish(context)
                return {'FINISHED'}
            self.report({'ERROR'}, "Nothing to bake. " +
                        _why(self._skipped, context))
            self._finish(context)
            return {'CANCELLED'}

        window_manager = context.window_manager
        window_manager.progress_begin(0.0, 1.0)
        self._timer = window_manager.event_timer_add(0.1, window=context.window)
        window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type in {'ESC'}:
            self.report({'INFO'}, "Bake cancelled")
            self._finish(context)
            return {'CANCELLED'}

        if event.type != 'TIMER':
            return {'PASS_THROUGH'}

        if not self._job.poll():
            fraction = (self._done + self._job.progress) / max(1, self._total)
            context.window_manager.progress_update(fraction)
            context.area.tag_redraw() if context.area else None
            return {'RUNNING_MODAL'}

        if self._job.error:
            self.report({'ERROR'},
                        f"{self._current.name}: {self._job.error}")
            self._finish(context)
            return {'CANCELLED'}

        self._collect(context)
        self._done += 1

        if self._start_next(context):
            return {'RUNNING_MODAL'}

        self._report(context)
        self._finish(context)
        return {'FINISHED'}

    def _collect(self, context):
        """Lay one model's maps into its material's, still unfilled."""
        from .. import external as ext

        produced = ext.read_output(self._job.output_path)
        for identifier, pixels in produced.items():
            tiles = self._pending.setdefault(identifier, {})
            base = tiles.get(self._tile)
            if base is None or base.shape != pixels.shape:
                tiles[self._tile] = pixels
            else:
                meshmaps.merge_coverage(base, pixels)
        self._models.add(self._current.name)
        self._job.cleanup()

    def _run_blocking(self, context):
        self._queue_up(context)

        while self._start_next(context):
            while not self._job.poll():
                time.sleep(0.02)
            if self._job.error:
                self.report({'ERROR'}, f"{self._current.name}: {self._job.error}")
                self._finish(context)
                return {'CANCELLED'}
            self._collect(context)
            self._done += 1

        if self._materials == 0:
            self.report({'ERROR'}, "Nothing baked. " +
                        _why(self._skipped, context))
            self._finish(context)
            return {'CANCELLED'}

        self._report(context)
        self._finish(context)
        return {'FINISHED'}

    def _report(self, context):
        kind, note = self._summary()
        self.report(kind, note)

    def _summary(self):
        """The closing report as (kind, message)."""
        where = self._job.device if self._job else ""
        note = (f"Baked {self._maps} map(s) for {self._materials} material(s), "
                f"{len(self._models)} model(s)")
        if where:
            note += f" on {where}"
        if self._unstartable:
            note += (f"; {self._with_cycles} material(s) with Cycles - the "
                     f"external baker would not start: {self._unstartable}")
        normal = [name for name in self._fallback if name in self._models]
        if normal:
            note += f"; {len(normal)} model(s) baked normally (no high-poly)"
        if self._skipped:
            note += f"; skipped {len(self._skipped)} - {self._skipped[0]}"

        if self._dropped:
            return {'WARNING'}, _dropped_note(self._dropped) + note
        return ({'WARNING'} if self._unstartable else {'INFO'}), note

    def _finish(self, context):
        if self._job is not None:
            self._job.cancel()
            self._job.cleanup()
            self._job = None
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            context.window_manager.progress_end()
            self._timer = None
        if getattr(self, "_directory", None):
            shutil.rmtree(self._directory, ignore_errors=True)
            self._directory = None


class PAINTR2_OT_bake_mesh_maps(bpy.types.Operator):
    """Bake the ticked mesh maps, one set per material of the ticked models

    Off the model itself, or -- with Highpoly Bake on -- off its matching
    high-poly in `Paint_high`. Models without a high-poly partner still bake
    normally (high-poly-only maps such as Normal and Height are skipped for
    them).
    """

    bl_idname = "paintr2.bake_mesh_maps"
    bl_label = "Bake Mesh Maps"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return bool(_selected_meshes(context))

    def execute(self, context):
        props = context.scene.paintr2

        wanted = [
            identifier for identifier in meshmaps.MAP_IDS
            if getattr(props, "bake_map_" + identifier.lower(), True)
        ]
        if not wanted:
            self.report({'ERROR'}, "No mesh map is selected")
            return {'CANCELLED'}

        baked = 0
        maps = 0
        skipped = []
        dropped = []
        fallback = []

        for name in _no_material(context):
            _note(skipped, f"{name} has no material to bake through")
            _note(dropped, name)

        for material, models in bake_groups(context):
            images, error = _bake_with_cycles(
                context, material, models, wanted, skipped, dropped, fallback)
            if error is not None:
                self.report(
                    {'ERROR'},
                    f"{material.name}: mesh map bake failed: {error}",
                )
                return {'CANCELLED'}
            if images:
                baked += 1
                maps += len(images)

        if baked == 0:
            self.report(
                {'ERROR'},
                "Nothing baked. " + _why(skipped, context),
            )
            return {'CANCELLED'}

        note = f"Baked {maps} map(s) for {baked} material(s)"
        if fallback:
            note += f"; {len(fallback)} model(s) baked normally (no high-poly)"
        if skipped:
            note += f"; skipped {len(skipped)} - {skipped[0]}"

        if dropped:
            self.report({'WARNING'}, _dropped_note(dropped) + note)
            return {'FINISHED'}
        self.report({'INFO'}, note)
        return {'FINISHED'}


CLASSES = (
    PAINTR2_OT_measure_cage,
    PAINTR2_OT_bake_mesh_maps_external,
    PAINTR2_OT_bake_mesh_maps,
)
