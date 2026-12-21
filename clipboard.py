# SPDX-License-Identifier: GPL-3.0-or-later
"""Copying layers from one material's stack into another's.

With a texture set per material, the thing an artist wants to do second is
take the layer they just built and put it on the next set. `Ctrl C` /
`Ctrl V` do that, and the paste is a **copy, not a link** (D146): the pasted
layer gets its own images, and painting into one of the two afterwards does
not touch the other.

That distinction is the whole of why this module exists rather than a call to
`document.layers.add()` in an operator. Two things make an honest copy hard:

* **A layer is a tree of PropertyGroups**, not a record: channels, a
  procedural, an adjustment, two effect stacks each with their own filter and
  pattern. Naming the fields here would mean a new property silently failing
  to copy, so the copy walks RNA instead and copies whatever is there.

* **`image.copy()` does not copy a GENERATED image's pixels** (measured, and
  it is what made an exported mask come out flat -- D138). It re-derives them
  from `generated_color`, so a copied paint layer would come back the colour
  it was created in with every stroke gone. Pixels are moved by hand.

A group is copied with everything under it: what is copied is a *subtree*,
because a group without its children is not the thing that was on screen.

The clipboard is module state and dies with the Blender session. It holds
plain data rather than RNA wrappers -- a wrapper into a collection that has
since been reordered points at a different layer.
"""

import bpy
import numpy as np


# What was copied, as plain dicts. See `_read_group`.
_layers = []
_source = ""


class _Skip:
    """Properties never worth copying, by identifier."""

    ALWAYS = frozenset({"rna_type"})


def _inherits_property_group(fixed):
    """True when a fixed_type is one of our own PropertyGroups.

    `bpy.types.PropertyGroup` sits in the RNA base chain of every group we
    define, and `base` walks that chain. An ID type -- Image, NodeTree --
    never reaches it, which is exactly the distinction that matters: an ID is
    assigned by pointer, a group has to be recursed into.
    """
    current = fixed
    while current is not None:
        if getattr(current, "identifier", "") == "PropertyGroup":
            return True
        current = getattr(current, "base", None)
    return False


def _read_group(owner):
    """One PropertyGroup as plain data, recursing into everything under it."""
    out = {}
    for prop in owner.bl_rna.properties:
        key = prop.identifier
        if key in _Skip.ALWAYS:
            continue

        if prop.type == 'POINTER':
            value = getattr(owner, key)
            if _inherits_property_group(prop.fixed_type):
                out[key] = ('group', _read_group(value))
            elif value is None:
                out[key] = ('id', None)
            elif isinstance(value, bpy.types.Image):
                # Store by name so an undo between Copy and Paste never leaves
                # a dead RNA wrapper that throws ReferenceError.
                out[key] = ('id', ('images', value.name))
            elif isinstance(value, bpy.types.NodeTree):
                out[key] = ('id', ('node_groups', value.name))
            else:
                out[key] = ('id', value)
            continue

        if prop.type == 'COLLECTION':
            out[key] = ('collection', [
                _read_group(item) for item in getattr(owner, key)
            ])
            continue

        if prop.is_readonly:
            continue

        value = getattr(owner, key)
        if prop.type in ('FLOAT', 'INT', 'BOOLEAN') and getattr(prop, "array_length", 0):
            value = tuple(value)
        out[key] = ('value', value)

    return out


def _resolve_id(raw):
    """Turn a stored `('images', name)` / `('node_groups', name)` back into an ID."""
    if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[0], str):
        collection_name, name = raw
        collection = getattr(bpy.data, collection_name, None)
        if collection is not None:
            return collection.get(name)
    return raw


def _is_linkable_image_path(path):
    """True for image slots that Linked Duplicate / Linked Paste keep shared."""
    if path == ("mask_image",):
        return True
    if path == ("mask_effects", "image"):
        return True
    return len(path) == 2 and path[0].startswith("ch_") and path[1] == "image"


def _write_group(owner, data, images, path=()):
    """Put `_read_group`'s output back onto a fresh PropertyGroup."""
    for key, (kind, value) in data.items():
        subpath = path + (key,)
        if kind == 'group':
            _write_group(getattr(owner, key), value, images, subpath)
        elif kind == 'collection':
            target = getattr(owner, key)
            target.clear()
            for item in value:
                _write_group(target.add(), item, images, subpath)
        elif kind == 'id':
            value = _resolve_id(value)
            if isinstance(value, bpy.types.Image):
                value = images(value, subpath)
            try:
                setattr(owner, key, value)
            except (AttributeError, TypeError):
                # A pointer whose poll refuses this datablock. Better a layer
                # missing one reference than no layer at all.
                pass
        else:
            try:
                setattr(owner, key, value)
            except (AttributeError, TypeError, ValueError):
                pass


# --- images -------------------------------------------------------------------


def duplicate_image(image, adopt=True):
    """An independent image with the same pixels. Never shares a buffer.

    `image.copy()` is used for everything but the pixels, so colour space,
    alpha mode and the rest come across without being listed here. The pixels
    are then written across by hand, because a GENERATED image's buffer is
    not part of what `copy()` copies -- it re-derives it from
    `generated_color`, and the result is a flat square with the painting gone.
    """
    if image is None:
        return None

    from . import udim

    clone = image.copy()
    clone.name = f"{image.name}_copy"

    channels = image.channels
    for tile in udim.tiles_of(image):
        width, height = udim.tile_size(image, tile)
        expected = width * height * channels
        if not expected:
            continue
        with udim.on_tile(image, tile) as source:
            if len(source.pixels) != expected:
                continue
            buffer = np.empty(expected, dtype=np.float32)
            source.pixels.foreach_get(buffer)
        with udim.on_tile(clone, tile) as target:
            # A GENERATED clone has to become the size it claims before its
            # buffer will accept anything; setting the source is what allocates.
            if target.size[0] != width or target.size[1] != height:
                target.scale(width, height)
            target.pixels.foreach_set(buffer)
            target.update()

    if image.packed_file:
        clone.pack()

    if adopt:
        from . import storage
        storage.adopt_new_image(clone)
    return clone


def image_ref_counts():
    """Count references to every layer/mask/effect paint image across materials."""
    counts = {}
    for material in bpy.data.materials:
        document = getattr(material, "paintr2", None)
        if document is None:
            continue
        for layer in document.layers:
            if layer.image is not None:
                ptr = layer.image.as_pointer()
                counts[ptr] = counts.get(ptr, 0) + 1
            if layer.mask_image is not None:
                ptr = layer.mask_image.as_pointer()
                counts[ptr] = counts.get(ptr, 0) + 1
            for stack in (layer.effects, layer.mask_effects):
                for effect in stack:
                    if effect.effect_type == 'PAINT' and effect.image is not None:
                        ptr = effect.image.as_pointer()
                        counts[ptr] = counts.get(ptr, 0) + 1
    return counts


def image_user_count(image, counts=None):
    """How many PaintR2 layer/mask/effect slots reference `image`."""
    if image is None:
        return 0
    if counts is None:
        counts = image_ref_counts()
    return counts.get(image.as_pointer(), 0)


def is_image_shared(image, counts=None):
    """True when `image` is referenced by more than one PaintR2 slot."""
    return image_user_count(image, counts) > 1


class _ImageCopies:
    """One copy per source image, so a layer and its mask stay distinct.

    Also so a layer copied twice in one paste -- a group holding two layers
    that share an image -- ends up sharing one copy rather than two, which is
    what it was before it was copied.

    When `linked=True`, mask images, mask PAINT effect images, and read-only
    FILL channel textures keep their original datablock pointer instead.
    """

    def __init__(self, adopt=True, linked=False):
        self._made = {}
        self._adopt = adopt
        self._linked = linked

    def __call__(self, image, path=()):
        if image is None:
            return None
        if self._linked and _is_linkable_image_path(path):
            return image
        key = image.as_pointer()
        if key not in self._made:
            self._made[key] = duplicate_image(image, adopt=self._adopt)
        return self._made[key]


# --- the clipboard ------------------------------------------------------------


def _collect_records(document, indices):
    """Snapshot the subtrees starting at `indices` as plain dicts.

    Returns `(records, ordered_indices)`.
    """
    if document is None:
        return [], []

    wanted = sorted(set(indices))
    covered = set()
    blocks = []
    for index in wanted:
        if index < 0 or index >= len(document.layers):
            continue
        if index in covered:
            continue
        span = list(document.subtree(index))
        covered.update(span)
        blocks.append(span)

    if not blocks:
        return [], []

    # Flattened back into stack order, so depth still describes the tree.
    ordered = sorted(position for block in blocks for position in block)

    # Depth is relative to the shallowest thing copied: a layer taken out of a
    # group pastes at the level it is dropped into, not at depth 2 in a stack
    # that has no group to hold it.
    base_depth = min(document.layers[position].depth for position in ordered)

    records = []
    for position in ordered:
        layer = document.layers[position]
        record = _read_group(layer)
        record['depth'] = ('value', layer.depth - base_depth)
        records.append(record)

    return records, ordered


def _insert_records(document, records, at, depth, linked=False, unique_name=None):
    """Insert previously captured `records` at `at` and base `depth`."""
    from . import prepare
    from . import storage

    images = _ImageCopies(adopt=False, linked=linked)
    material = document.id_data if isinstance(document.id_data, bpy.types.Material) else None

    made = []
    for offset, record in enumerate(records):
        layer = document.layers.add()
        _write_group(layer, record, images)
        layer.depth = depth + record['depth'][1]
        if unique_name is not None:
            layer.name = unique_name(document, layer.name)
        if material is not None:
            prepare.sync_layer_names(material, layer)
        document.layers.move(len(document.layers) - 1, at + offset)
        made.append(at + offset)

    for clone in images._made.values():
        storage.adopt_new_image(clone)

    document.active_index = at
    document.normalize()
    document.select_only(at)
    return [document.layers[i] for i in made if i < len(document.layers)]


def copy_layers(document, indices):
    """Put the subtrees starting at `indices` on the clipboard. Returns count.

    Whole subtrees: copying a group without its children would paste an empty
    folder. Indices already inside another copied group are dropped, so
    selecting a group *and* one of its children copies each layer once.
    """
    records, _ordered = _collect_records(document, indices)
    if not records:
        return 0

    global _layers, _source
    _layers = records
    _source = document.id_data.name if document.id_data else ""
    return len(_layers)


def has_content():
    return bool(_layers)


def count():
    return len(_layers)


def source_name():
    return _source


def clear():
    global _layers, _source
    _layers = []
    _source = ""


def paste_layers(document, unique_name=None, linked=False):
    """Paste the clipboard above the active layer. Returns the new layers.

    Everything lands at the active layer's depth, so pasting while a layer
    inside a group is selected pastes into that group -- which is where the
    click that selected it was pointing.
    """
    if document is None or not _layers:
        return []

    at = min(max(document.active_index, 0), max(0, len(document.layers) - 1))
    depth = document.layers[at].depth if len(document.layers) else 0
    return _insert_records(
        document, _layers, at, depth, linked=linked, unique_name=unique_name
    )


def duplicate_layers(document, indices, linked=False, unique_name=None):
    """Duplicate the selected subtrees above the topmost one without touching the clipboard."""
    records, ordered = _collect_records(document, indices)
    if not records:
        return []

    at = ordered[0]
    depth = document.layers[at].depth
    return _insert_records(
        document, records, at, depth, linked=linked, unique_name=unique_name
    )
