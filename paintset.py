# SPDX-License-Identifier: GPL-3.0-or-later
"""The paint set: which models this session is painting, and their high-polys.

A model is in the set because it says so itself (D185): "Set Models" writes a
custom property on the object,

    paintr2_paint = True

and everything the window shows comes from the objects of the active scene
that carry it with a true value. The object list, the material list, which
objects stay visible while the window is open, what an export walks -- all of
it is "who is marked", which is why this is a mark and not a selection: a
selection changes under you every time you click on the model. Setting the
property to 0 takes a model out without forgetting it was ever in.

Two collections sit beside the mark, named without ceremony:

    Paint        optional: where "Set Models" gathers the models when
                 "Use Collection" is on. Tidiness only -- being in it does
                 not put a model in the set, and leaving it does not take
                 one out.
    Paint_high   the high-polys the models bake detail from. This one is
                 still what makes a high-poly a high-poly.

High-poly pairing is a **name match inside the high collection**, and it is
deliberately strict:

    Paint / suzanne          <->  Paint_high / suzanne_high

* **The name matches.** `suzanne` looks for `suzanne_high` and for nothing
  else. No fuzzy matching, no "closest name", no case folding.

  One asymmetry, and it is deliberate: the *low* side may carry the naming
  convention it was exported with. `suzanne_low`, `suzanne_lowpoly`,
  `suzanne_lp` and Blender's own `suzanne_low.001` all look for
  `suzanne_high`, because the suffix is a label on the low-poly and not part
  of its identity. The high side stays exact -- that is where a wrong guess
  costs an hour.

Sub-collections inside either one are searched, so grouping inside
`Paint_high` is allowed.

This replaced the old `Bake_low` / `Bake2_low` / ... indexed pairs (D142).
The index existed so several unrelated bake sets could sit in one file; the
paint set is the session, and a session has one. What the index bought was a
second collection convention to learn beside this one.

Nothing here bakes and nothing here touches a material. It answers "who is in
the set" and "which high-poly, if any".
"""

import re

import bpy


PAINT = "Paint"
HIGH = "Paint_high"

# The custom property that puts an object in the paint set. An ID property on
# purpose, not a registered one: it shows under Object > Custom Properties,
# and can be added or cleared there by hand.
MARKER = "paintr2_paint"
PROXY_MARKER = "_paintr2_proxy"

# Suffixes a low-poly is allowed to carry and still be looked up by its base
# name. Longest first, so `_lowpoly` is not read as `_low` with `poly` left
# over. Matched without regard to case; what is built from the base is not.
LOW_SUFFIXES = ("_lowpoly", "_low_poly", "_low", "_lp")

# Blender's duplicate marker: `suzanne_low.001`. Stripped as well, so a
# duplicated low-poly still finds the high-poly it was duplicated from.
_DUPLICATE = re.compile(r"\.\d{3}$")


# --- the two collections ------------------------------------------------------


def paint_collection():
    """The `Paint` collection, or None when the set has not been made yet."""
    return bpy.data.collections.get(PAINT)


def high_collection():
    """The `Paint_high` collection, or None."""
    return bpy.data.collections.get(HIGH)


def _ensure(scene, name):
    """Get or make a collection linked under the scene's root collection."""
    collection = bpy.data.collections.get(name)
    if collection is None:
        collection = bpy.data.collections.new(name)

    if not _linked_anywhere(scene, collection):
        scene.collection.children.link(collection)
    return collection


def _linked_anywhere(scene, collection):
    """True when `collection` is already somewhere under this scene.

    Not only directly under the root: someone who dragged `Paint` inside
    another collection has said where they want it, and linking a second copy
    under the root would give them two.
    """
    for candidate in descendants(scene.collection):
        if collection.name in candidate.children:
            return True
    return False


def ensure_pair(context=None):
    """Make `Paint` and `Paint_high` if they are not there. Returns both.

    `Paint_high` is made alongside `Paint` rather than on demand: it is where
    the high-polys go, and an empty collection sitting in the outliner is the
    only thing that says so.
    """
    context = context or bpy.context
    scene = context.scene
    return _ensure(scene, PAINT), _ensure(scene, HIGH)


def ensure_high(context=None):
    """Make `Paint_high` alone, for a set that is not gathered in `Paint`."""
    context = context or bpy.context
    return _ensure(context.scene, HIGH)


# --- the mark -----------------------------------------------------------------


def is_marked(obj):
    """True when `obj` carries the marker with a true value."""
    try:
        return bool(obj.get(MARKER))
    except (AttributeError, ReferenceError, TypeError):
        return False


def mark(objects):
    """Put each object in the paint set. Returns the ones that were not in."""
    marked = []
    for obj in objects:
        if obj is None or is_marked(obj):
            continue
        obj[MARKER] = True
        marked.append(obj)
    return marked


def unmark(objects):
    """Remove the marker itself, not just its value."""
    for obj in objects:
        if obj is not None and MARKER in obj.keys():
            del obj[MARKER]


def migrate():
    """Mark what an older file kept in `Paint`. Once per scene.

    Before D185 the collection was the set, so a file from then has models in
    `Paint` and no marker on any of them. Run on file load and before "Set
    Models"; the flag on the scene is what keeps a later, deliberate removal
    of the marker from being undone. Returns the objects it marked.
    """
    pending = [
        scene for scene in bpy.data.scenes
        if hasattr(scene, "paintr2") and not scene.paintr2.paint_set_migrated
    ]
    if not pending:
        return []

    marked = []
    for obj in _meshes(paint_collection()):
        # A marker that is already there is an answer, even when it is 0.
        if MARKER not in obj.keys():
            obj[MARKER] = True
            marked.append(obj)

    for scene in pending:
        scene.paintr2.paint_set_migrated = True
    return marked


def move_into(objects, collection):
    """Unlink each object from everywhere it is, and link it here.

    A move, not a copy: an object linked into two collections would be found
    twice, and "which collection is this in" would stop having an answer --
    which is the whole basis of the pairing.
    """
    moved = []
    for obj in objects:
        if obj is None or collection is None:
            continue
        if obj.name in collection.objects:
            continue
        for parent in list(obj.users_collection):
            parent.objects.unlink(obj)
        collection.objects.link(obj)
        moved.append(obj)
    return moved


def move_out(objects, context=None):
    """Take objects out of the paint set.

    The way out of a paint session. Nothing about the material is undone --
    the stack, its images and the compiled shader all stay -- so this is
    "stop showing me this model", not "throw the painting away".

    The marker goes, and a model that was gathered in `Paint` goes back under
    the scene root; one that never was stays where it is.
    """
    context = context or bpy.context
    root = context.scene.collection
    gathered = paint_collection()

    removed = []
    for obj in objects:
        if obj is None or not in_set(obj):
            continue
        unmark([obj])
        if _under(obj, gathered):
            for parent in list(obj.users_collection):
                parent.objects.unlink(obj)
            root.objects.link(obj)
        removed.append(obj)
    return removed


# --- reading the set ----------------------------------------------------------


def descendants(collection):
    """`collection` and every collection nested under it."""
    seen = []
    stack = [collection]
    while stack:
        current = stack.pop()
        if current is None or current in seen:
            continue
        seen.append(current)
        stack.extend(current.children)
    return seen


def objects_in(collection):
    """Every object under `collection`, sub-collections included."""
    if collection is None:
        return []
    out = []
    for child in descendants(collection):
        out.extend(child.objects)
    return out


def _meshes(collection):
    """Mesh objects under `collection`, in a stable order.

    Sorted by name rather than left in collection order: the object list in
    the window is read down, and a list whose order depends on the order
    things were linked is a list that reorders itself when a model is taken
    out and put back.
    """
    seen = {}
    for obj in objects_in(collection):
        if obj.type == 'MESH':
            seen[obj.name] = obj
    return [seen[name] for name in sorted(seen)]


def paint_objects(scene=None):
    """The models being painted. This is the set the whole window works on.

    Marked meshes of the active scene, by name: the same stable order
    `_meshes` gives, for the same reason. A high-poly is never one of them,
    whatever it carries.
    """
    if scene is None:
        scene = getattr(bpy.context, "scene", None)
    if scene is None:
        return []

    high = _names_under(high_collection())
    seen = {}
    for obj in scene.objects:
        if obj.type != 'MESH' or not is_marked(obj):
            continue
        if obj.get(PROXY_MARKER):
            continue
        if any(parent.name in high for parent in obj.users_collection):
            continue
        seen[obj.name] = obj
    return [seen[name] for name in sorted(seen)]


def paint_materials(scene=None):
    """Unique materials referenced by models in the paint set, sorted by name."""
    seen = {}
    for obj in paint_objects(scene):
        for slot in obj.material_slots:
            material = slot.material
            if material is not None and material.name not in seen:
                seen[material.name] = material
    return [seen[name] for name in sorted(seen)]


def object_uses_material(obj, material):
    """True when `obj` is a mesh with `material` in at least one slot."""
    if obj is None or obj.type != 'MESH' or material is None:
        return False
    return any(slot.material == material for slot in obj.material_slots)


def is_paint_enabled(obj):
    """True when `obj` is ticked for painting (defaults to True)."""
    props = getattr(obj, "paintr2", None)
    return bool(getattr(props, "paint_enabled", True))


def paintable_objects(material, scene=None):
    """Models in the paint set that are ticked and use `material`."""
    if material is None:
        return []
    return [
        obj for obj in paint_objects(scene)
        if is_paint_enabled(obj) and object_uses_material(obj, material)
    ]


def high_objects():
    """The high-polys."""
    return _meshes(high_collection())


def _names_under(collection):
    if collection is None:
        return set()
    return {child.name for child in descendants(collection)}


def _under(obj, collection):
    names = _names_under(collection)
    return any(parent.name in names for parent in obj.users_collection)


def in_set(obj):
    """True when `obj` is one of the models being painted."""
    return (
        obj is not None
        and not obj.get(PROXY_MARKER)
        and is_marked(obj)
        and not is_high(obj)
    )


def is_high(obj):
    """True when `obj` is a high-poly rather than a model being painted."""
    return obj is not None and _under(obj, high_collection())


def in_session(obj):
    """True for anything the paint session owns: a model or its high-poly."""
    return in_set(obj) or is_high(obj)


# --- pairing ------------------------------------------------------------------


def base_names(name):
    """Every name `name` may be looked up under, most exact first.

    The object's own name is always first, so a low-poly literally called
    `crate` still finds `crate_high` and nothing has changed for anyone who
    was not using a suffix. After that come the conventional low-poly
    suffixes and Blender's duplicate marker, stripped in both orders.

    Duplicates are removed but the order is kept: the first match wins, and
    "first" has to mean "closest to what was typed".
    """
    name = name or ""
    candidates = [name]

    plain = _DUPLICATE.sub("", name)
    if plain != name:
        candidates.append(plain)

    for candidate in list(candidates):
        lowered = candidate.lower()
        for tail in LOW_SUFFIXES:
            if lowered.endswith(tail) and len(candidate) > len(tail):
                candidates.append(candidate[:-len(tail)])
                break

    seen = set()
    out = []
    for candidate in candidates:
        if candidate and candidate not in seen:
            seen.add(candidate)
            out.append(candidate)
    return out


class Partner:
    """The high-poly found for a low-poly, or the reason there is none."""

    __slots__ = ("object", "reason")

    def __init__(self, obj=None, reason=""):
        self.object = obj
        self.reason = reason

    def __bool__(self):
        return self.object is not None


def find_high(obj, suffix="_high"):
    """The high-poly `obj` bakes from, as a Partner."""
    if obj is None:
        return Partner(reason="no object")

    if is_high(obj):
        return Partner(reason=f"{obj.name} is in {HIGH}, not in the paint set")

    if not in_set(obj):
        return Partner(reason=f"{obj.name} is not in the paint set")

    collection = high_collection()
    if collection is None:
        return Partner(reason=f"{HIGH} does not exist")

    meshes = {candidate.name: candidate for candidate in _meshes(collection)}

    wanted = [base + suffix for base in base_names(obj.name)]
    for name in wanted:
        found = meshes.get(name)
        if found is not None:
            return Partner(found)

    tried = wanted[0] if len(wanted) == 1 else f"{wanted[0]} (or {len(wanted) - 1} more)"
    return Partner(reason=f"no mesh named {tried} in {HIGH}")


def status(obj, suffix="_high"):
    """One line for the sidebar: where this object stands. Never raises."""
    if obj is None or obj.type != 'MESH':
        return "", ""

    if is_high(obj):
        return HIGH, "This is a high-poly"

    if not in_set(obj):
        return "", "Not in the paint set - run Set Models"

    partner = find_high(obj, suffix)
    if partner:
        return PAINT, f"-> {partner.object.name}"
    return PAINT, partner.reason
