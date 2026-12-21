# SPDX-License-Identifier: GPL-3.0-or-later
"""RGBA channel packing for layer masks when a stack nears the GPU sampler limit.

OpenGL EEVEE allows 32 fragment shader texture image units (`GL_MAX_TEXTURE_IMAGE_UNITS`)
and reserves 2 for its own pass bindings, leaving 30 for a material. A plain
image consumes 1 unit; a UDIM (`TILED`) image consumes 2 (the tile array plus
the tile-map lookup texture), so a UDIM material hits the ceiling at just 15
textures and EEVEE falls back to the magenta error shader for the whole model.

Every layer mask is single-channel greyscale data stored in an RGBA image.
Packing four inactive masks into one `Non-Color`, `CHANNEL_PACKED` RGBA image
cuts sampler pressure 4x (and 8x for single-tile UDIMs, which sample a plain
2D image with a UV tile offset and `CLIP` extension).

Invariants:
* Under budget, this module does nothing -- zero packs, zero extra images,
  zero overhead.
* The active layer's mask is never packed, so brush strokes always write
  directly into the live image the shader samples.
* Existing packs stay valid across recompiles until one of their source masks
  is edited, resized, or made live, so switching active layers does not copy
  pixels until the unpacked count itself pushes past the budget.
* Pack images are transient caches (`_PaintR2_MaskPack_*`), excluded from
  `storage.py` and regenerated on file load if missing.
"""

import bpy
import numpy as np

from . import udim


PACK_PREFIX = "_PaintR2_MaskPack_"

# Conservative OpenGL floor when no GPU context is active (background tests).
_FALLBACK_MAX_TEXTURES = 32
# EEVEE uses 2 fragment samplers internally; keep 2 extra for fade/preview headroom.
_EEVEE_HEADROOM = 4

# Per-material cache: material_name -> _MaterialPackState.
_states = {}
# Rename history `(old_name, new_name)` for reconciling undo/redo of renames.
_rename_log = []


class _PackSlot:
    """One RGBA pack image holding up to four greyscale source masks."""

    __slots__ = ("pack_name", "key", "sources", "uv_offset")

    def __init__(self, pack_name, key, sources, uv_offset):
        self.pack_name = pack_name
        self.key = key                  # (tiles_tuple, tile_sizes_tuple)
        self.sources = list(sources)    # up to 4 source image names (None = unused)
        self.uv_offset = uv_offset      # (u_off, v_off) for single-tile UDIM, else None


class _MaterialPackState:
    """Cached packs and live-mask LRU for one material."""

    __slots__ = ("packs", "plan", "live_order", "serial")

    def __init__(self):
        self.packs = []         # list[_PackSlot]
        self.plan = {}          # source_name -> (pack_name, channel, uv_offset)
        self.live_order = []    # recently live source image names (newest last)
        self.serial = 0


def _state_for(material_name):
    state = _states.get(material_name)
    if state is None:
        state = _MaterialPackState()
        _states[material_name] = state
    return state


def sampler_budget():
    """Usable material texture sampler units on this GPU backend."""
    limit = 0
    try:
        import gpu

        limit = int(gpu.capabilities.max_textures_frag_get())
    except Exception:
        limit = 0
    if limit <= 0:
        limit = _FALLBACK_MAX_TEXTURES
    return max(8, limit - _EEVEE_HEADROOM)


def _image_samplers(image):
    if image is None:
        return 0
    return 2 if udim.is_tiled(image) else 1


def _tree_samplers(tree, seen_trees=None):
    """Samplers used by linked Image Texture nodes inside a custom node group."""
    if tree is None:
        return 0
    if seen_trees is None:
        seen_trees = set()
    ptr = tree.as_pointer()
    if ptr in seen_trees:
        return 0
    seen_trees.add(ptr)

    total = 0
    for node in tree.nodes:
        if node.bl_idname == 'ShaderNodeTexImage' and node.image is not None:
            if any(output.is_linked for output in node.outputs):
                total += _image_samplers(node.image)
        elif node.bl_idname == 'ShaderNodeGroup' and node.node_tree is not None:
            total += _tree_samplers(node.node_tree, seen_trees)
    return total


def _visible_mask_layers(document):
    """Yield every layer index that will actually be compiled right now."""
    def walk(indices):
        for index in indices:
            layer = document.layers[index]
            if not layer.visible or not document.participates(index):
                continue
            if layer.layer_type == 'GROUP':
                children = list(walk(document.child_indices(index)))
                if children:
                    yield from children
                    yield index
            else:
                yield index

    yield from walk(document.root_indices())


def _non_mask_samplers(document, material):
    """Samplers needed by everything other than layer `mask_image`s."""
    from . import meshmaps

    total = 0
    seen_images = set()
    active_channels = document.active_channels()

    def count_image(image):
        nonlocal total
        if image is None:
            return
        ptr = image.as_pointer()
        if ptr in seen_images:
            return
        seen_images.add(ptr)
        total += _image_samplers(image)

    # Baked high-poly normal backdrop, when present.
    if 'NORMAL' in active_channels and material is not None:
        try:
            baked = meshmaps.stored(material, 'NORMAL')
        except (AttributeError, KeyError, TypeError):
            baked = None
        if baked is not None:
            count_image(baked)

    for index in _visible_mask_layers(document):
        layer = document.layers[index]

        if layer.mask_enabled and layer.has_mask:
            for effect in layer.mask_effects:
                if not effect.enabled:
                    continue
                if effect.effect_type == 'PAINT' and effect.image is not None:
                    count_image(effect.image)
                elif effect.effect_type == 'PATTERN':
                    total += _tree_samplers(effect.pattern.node_tree)

        if layer.layer_type == 'GROUP':
            continue

        if layer.layer_type == 'PAINT':
            if layer.writes('BASE_COLOR') and layer.image is not None:
                count_image(layer.image)
        elif layer.layer_type == 'FILL':
            for channel in active_channels:
                if layer.writes(channel):
                    record = layer.channel(channel)
                    if record.image is not None:
                        count_image(record.image)
        elif layer.layer_type == 'PROCEDURAL':
            if layer.procedural.enabled:
                total += _tree_samplers(layer.procedural.node_tree)

        for effect in layer.effects:
            if not effect.enabled:
                continue
            if effect.effect_type == 'PAINT' and effect.image is not None:
                count_image(effect.image)
            elif effect.effect_type == 'PATTERN':
                total += _tree_samplers(effect.pattern.node_tree)

    return total


def _image_key(image):
    """Compatibility key for packing: `(tiles_tuple, sizes_tuple)`, or None."""
    if image is None or not image.has_data:
        return None
    tiles = tuple(sorted(udim.tiles_of(image))) if udim.is_tiled(image) else (None,)
    sizes = []
    for tile in tiles:
        size = udim.tile_size(image, tile)
        if size is None or size[0] <= 0 or size[1] <= 0:
            return None
        sizes.append((int(size[0]), int(size[1])))
    return (tiles, tuple(sizes))


def _pack_samplers_for_key(key):
    """How many samplers a pack for `key` costs: 1 for flat or single-tile UDIM, 2 for multi-tile."""
    tiles = key[0]
    return 2 if len(tiles) > 1 else 1


def _uv_offset_for_key(key):
    """`(u_off, v_off)` for a single-tile UDIM pack, else None."""
    tiles = key[0]
    if len(tiles) == 1 and tiles[0] is not None:
        tile = tiles[0]
        return (float((tile - 1001) % 10), float((tile - 1001) // 10))
    return None


def _build_pack_image(material_name, serial, key, source_images):
    """Create and populate one `Non-Color`, `CHANNEL_PACKED` RGBA pack image."""
    tiles, sizes = key
    name = f"{PACK_PREFIX}{material_name}_{serial}"
    existing = bpy.data.images.get(name)
    if existing is not None:
        try:
            bpy.data.images.remove(existing)
        except RuntimeError:
            pass

    multi_tile = len(tiles) > 1
    if multi_tile:
        width, height = sizes[0]
        pack = bpy.data.images.new(
            name, width, height, alpha=True, float_buffer=False, tiled=True
        )
        pack.colorspace_settings.name = 'Non-Color'

        pack.tiles[0].number = tiles[0]
        for tile_num in tiles[1:]:
            pack.tiles.new(tile_num)

        for idx, (tile_num, (tw, th)) in enumerate(zip(tiles, sizes)):
            pack.tiles.active_index = idx
            with bpy.context.temp_override(edit_image=pack):
                bpy.ops.image.tile_fill(
                    color=(1.0, 1.0, 1.0, 1.0),
                    width=tw,
                    height=th,
                    float=False,
                    alpha=True,
                )
        pack.tiles.active_index = 0
    else:
        width, height = sizes[0]
        pack = bpy.data.images.new(name, width=width, height=height, alpha=True)
        pack.colorspace_settings.name = 'Non-Color'

    # Critical: keep R, G, B, A completely independent even where Alpha == 0.
    pack.alpha_mode = 'CHANNEL_PACKED'
    pack.use_fake_user = False

    for tile_num, (tw, th) in zip(tiles, sizes):
        out = np.ones((th * tw, 4), dtype=np.float32)
        buf = np.empty(th * tw * 4, dtype=np.float32)
        for ch, src in enumerate(source_images):
            if src is None:
                continue
            src_tile = tile_num if udim.is_tiled(src) else None
            with udim.on_tile(src, src_tile):
                src.pixels.foreach_get(buf)
            out[:, ch] = buf[0::4]

        dst_tile = tile_num if multi_tile else None
        with udim.on_tile(pack, dst_tile):
            pack.pixels.foreach_set(out.ravel())
        pack.update()

    return pack


def _pack_is_valid(slot, mask_by_name):
    """True when `slot`'s cached image still exists and matches its source masks."""
    pack = bpy.data.images.get(slot.pack_name)
    if pack is None or not pack.has_data:
        return False
    used = 0
    for src_name in slot.sources:
        if src_name is None:
            continue
        src = mask_by_name.get(src_name)
        if src is None:
            continue
        if _image_key(src) != slot.key:
            return False
        used += 1
    return used > 0


def _touch_live(state, image_name):
    if not image_name:
        return
    if image_name in state.live_order:
        state.live_order.remove(image_name)
    state.live_order.append(image_name)


def _purge_unused_packs(material_name, keep_names):
    prefix = f"{PACK_PREFIX}{material_name}_"
    for image in list(bpy.data.images):
        if image.name.startswith(prefix) and image.name not in keep_names:
            try:
                if image.users == 0:
                    bpy.data.images.remove(image)
            except RuntimeError:
                pass


def plan_for(document, material=None, budget=None):
    """Return `{source_image_name: (pack_image, channel, uv_offset)}` for a compile.

    Returns an empty dict whenever the stack already fits within the GPU
    sampler budget (zero overhead on ordinary stacks).
    """
    if document is None or material is None:
        return {}

    solo_mode, _solo_index = document.solo_target()
    if solo_mode == 'MASK':
        return {}

    budget = sampler_budget() if budget is None else int(budget)
    state = _state_for(material.name)

    # Collect every mask image that will actually be sampled in this compile.
    mask_order = []
    mask_by_name = {}
    for index in _visible_mask_layers(document):
        layer = document.layers[index]
        if not layer.mask_enabled or layer.mask_image is None:
            continue
        img = layer.mask_image
        if img.name not in mask_by_name:
            mask_by_name[img.name] = img
            mask_order.append(img.name)

    if not mask_order:
        state.plan.clear()
        return {}

    base_samplers = _non_mask_samplers(document, material)
    raw_mask_samplers = sum(_image_samplers(mask_by_name[n]) for n in mask_order)

    # Fast path: everything fits live without packing.
    if base_samplers + raw_mask_samplers <= budget:
        state.plan.clear()
        return {}

    # Always keep the active layer's mask live so brush strokes hit it directly.
    protected = set()
    active_layer = document.active_layer
    if active_layer is not None and active_layer.mask_image is not None:
        protected.add(active_layer.mask_image.name)
        _touch_live(state, active_layer.mask_image.name)

    # Also protect whatever image the paint brush is currently aimed at, so a
    # shared mask stays live across every material that references it.
    scene = getattr(bpy.context, "scene", None)
    tool_settings = getattr(scene, "tool_settings", None)
    image_paint = getattr(tool_settings, "image_paint", None)
    canvas = getattr(image_paint, "canvas", None)
    if canvas is not None and canvas.name in mask_by_name:
        protected.add(canvas.name)
        _touch_live(state, canvas.name)

    # Drop any cached pack that is broken or whose data disappeared.
    valid_packs = []
    for slot in state.packs:
        # Remove protected masks from existing packs without discarding the
        # other masks sitting in the same pack.
        cleaned = [
            name if (name in mask_by_name and name not in protected) else None
            for name in slot.sources
        ]
        if any(cleaned):
            slot.sources = cleaned
            if _pack_is_valid(slot, mask_by_name):
                valid_packs.append(slot)
    state.packs = valid_packs

    # Determine which visible masks are already covered by valid packs.
    packed_map = {}
    used_packs = []
    for slot in state.packs:
        entries = [
            (ch, name) for ch, name in enumerate(slot.sources)
            if name is not None and name in mask_by_name and name not in protected
        ]
        if not entries:
            continue
        # Avoid paying a pack sampler for a single mask if leaving it live is
        # just as cheap (except single-tile UDIM where 1 pack sampler < 2 UDIM).
        if len(entries) == 1:
            only_img = mask_by_name[entries[0][1]]
            if _pack_samplers_for_key(slot.key) >= _image_samplers(only_img):
                continue
        used_packs.append(slot)
        for ch, name in entries:
            packed_map[name] = (slot, ch)

    # Compute current sampler count with existing packs + remaining live masks.
    live_names = [n for n in mask_order if n not in packed_map]

    def current_samplers():
        pack_cost = sum(_pack_samplers_for_key(s.key) for s in used_packs)
        live_cost = sum(_image_samplers(mask_by_name[n]) for n in live_names)
        return base_samplers + pack_cost + live_cost

    # If still over budget, pack non-protected live masks (oldest-used first)
    # in batches of 4 per compatibility bucket until under budget.
    if current_samplers() > budget:
        live_rank = {name: i for i, name in enumerate(state.live_order)}
        candidates = [n for n in live_names if n not in protected]
        # Pack least-recently-used masks first so recently edited masks stay live.
        candidates.sort(key=lambda n: (live_rank.get(n, -1), mask_order.index(n)))

        # Group candidates by compatibility key.
        buckets = {}
        for name in candidates:
            key = _image_key(mask_by_name[name])
            if key is None:
                continue
            buckets.setdefault(key, []).append(name)

        # Build packs of up to 4 masks per bucket. Prioritize full groups of 4
        # (and single-tile UDIMs where even 1-3 masks save samplers).
        batches = []
        for key, names in buckets.items():
            for i in range(0, len(names), 4):
                chunk = names[i:i + 4]
                live_cost = sum(_image_samplers(mask_by_name[n]) for n in chunk)
                pack_cost = _pack_samplers_for_key(key)
                saving = live_cost - pack_cost
                if saving > 0:
                    batches.append((saving, key, chunk))

        batches.sort(key=lambda item: -item[0])

        for _saving, key, chunk in batches:
            if current_samplers() <= budget:
                break
            state.serial += 1
            src_imgs = [mask_by_name[n] for n in chunk]
            pack_img = _build_pack_image(material.name, state.serial, key, src_imgs)
            slot = _PackSlot(
                pack_img.name,
                key,
                chunk + [None] * (4 - len(chunk)),
                _uv_offset_for_key(key),
            )
            state.packs.append(slot)
            used_packs.append(slot)
            for ch, name in enumerate(chunk):
                packed_map[name] = (slot, ch)
                if name in live_names:
                    live_names.remove(name)

    # Final resolved plan: source_image_name -> (pack_image, channel, uv_offset).
    plan = {}
    state.plan.clear()
    keep_pack_names = set()
    for name, (slot, ch) in packed_map.items():
        pack_img = bpy.data.images.get(slot.pack_name)
        if pack_img is None:
            continue
        plan[name] = (pack_img, ch, slot.uv_offset)
        state.plan[name] = (slot.pack_name, ch, slot.uv_offset)
        keep_pack_names.add(slot.pack_name)

    # Keep only packs still in use and purge orphans.
    state.packs = [s for s in state.packs if s.pack_name in keep_pack_names]
    _purge_unused_packs(material.name, keep_pack_names)
    return plan


def is_packed(material, image):
    """True when `image` is currently sampled from a packed atlas on `material`."""
    if material is None or image is None:
        return False
    state = _states.get(material.name)
    return state is not None and image.name in state.plan


def mark_live(material, image):
    """Mark `image` as live/dirty on `material` so it is unpacked on next compile."""
    if material is None or image is None:
        return False
    state = _states.get(material.name)
    if state is None:
        return False

    name = image.name
    _touch_live(state, name)
    changed = name in state.plan
    state.plan.pop(name, None)
    for slot in state.packs:
        for i, src in enumerate(slot.sources):
            if src == name:
                slot.sources[i] = None
                changed = True
    return changed


def invalidate_image(image_name):
    """Drop `image_name` from every cached pack. Returns materials needing recompile."""
    if not image_name:
        return []
    affected = []
    for mat_name, state in list(_states.items()):
        was_planned = image_name in state.plan
        if was_planned:
            state.plan.pop(image_name, None)
        for slot in state.packs:
            for i, src in enumerate(slot.sources):
                if src == image_name:
                    slot.sources[i] = None
        if was_planned:
            mat = bpy.data.materials.get(mat_name)
            if mat is not None:
                affected.append(mat)
    return affected


def _apply_rename(old_name, new_name):
    for state in _states.values():
        if old_name in state.plan:
            state.plan[new_name] = state.plan.pop(old_name)
        for slot in state.packs:
            for i, src in enumerate(slot.sources):
                if src == old_name:
                    slot.sources[i] = new_name
        for i, name in enumerate(state.live_order):
            if name == old_name:
                state.live_order[i] = new_name


def rename_image(old_name, new_name):
    """Update cached pack entries in place when a mask image is renamed."""
    if not old_name or not new_name or old_name == new_name:
        return
    _rename_log.append((old_name, new_name))
    _apply_rename(old_name, new_name)


def reconcile_after_undo():
    """Keep cached pack keys aligned with `bpy.data.images` after undo/redo."""
    for old_name, new_name in _rename_log:
        has_old = old_name in bpy.data.images
        has_new = new_name in bpy.data.images
        if has_old and not has_new:
            _apply_rename(new_name, old_name)
        elif has_new and not has_old:
            _apply_rename(old_name, new_name)


def clear():
    """Drop all in-memory pack caches (file load / unregister)."""
    _states.clear()
    _rename_log.clear()


def restore_after_load():
    """Rebuild any transient mask pack images that lost pixel data across save/load."""
    from . import nodegen

    clear()
    for material in bpy.data.materials:
        document = getattr(material, "paintr2", None)
        if document is None or not len(document.layers):
            continue
        group = nodegen.find_group(material)
        if group is None:
            continue
        needs_rebuild = any(
            node.bl_idname == 'ShaderNodeTexImage'
            and node.image is not None
            and node.image.name.startswith(PACK_PREFIX)
            and not node.image.has_data
            for node in group.nodes
        )
        if needs_rebuild:
            nodegen.compile_material(material)
