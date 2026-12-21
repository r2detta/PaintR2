# SPDX-License-Identifier: GPL-3.0-or-later
"""Talking to `paintr2_bake`, the mesh map baker that lives outside Blender.

Why there is an outside at all: Cycles' bake blocks Blender's main thread, so
the window freezes and the desktop offers to kill it; it holds the whole mesh
twice (Blender's copy and Cycles' BVH), which is 8.6 GB at eight million faces;
and it pays its ~0.8 s of setup once per map. A separate process fixes all
three by construction -- it can be watched, it can be killed, and it holds only
what it needs.

This module is the Blender half. It writes the mesh out in the layout
`PaintR2Bake/src/format.h` describes, runs the binary, and reads the maps back.
It deliberately knows nothing about operators or the UI: what it exposes is
`bake()`, and `ops/` decides how to wait for it.

**The Cycles path stays.** `meshmaps.py` is not replaced by this and does not
depend on it. With no binary built, `available()` returns None and everything
carries on as before -- which is also what happens on a machine we have not
shipped a binary for.
"""

import math
import os
import platform
import queue
import struct
import subprocess
import sys
import threading

import bmesh
import bpy
import numpy as np

# Mirrors `enum MapBit` in src/format.h. The two lists have to agree, and the
# magic below is what catches it when they stop.
MAP_BITS = {
    'AO': 1 << 0,
    'THICKNESS': 1 << 1,
    'POSITION': 1 << 2,
    'NORMAL': 1 << 3,
    'HEIGHT': 1 << 4,
    'CURVATURE': 1 << 5,
    'BENT_NORMAL': 1 << 6,
}

BIT_MAPS = {bit: name for name, bit in MAP_BITS.items()}

FLAG_FLIP_GREEN = 1 << 0
FLAG_AO_UNIFORM = 1 << 1
FLAG_AO_IGNORE_BACKFACE = 1 << 2

# Named slots in the header's `params` array, mirroring `src/format.h`. Named
# on both sides so neither counts positions by hand -- an off-by-one here is a
# parameter silently arriving as another parameter.
PARAM_EXTRUSION = 0
PARAM_RAY_DISTANCE = 1
PARAM_THICKNESS_REACH = 2
PARAM_HEIGHT_RANGE = 3
PARAM_CURVATURE_SCALE = 4
PARAM_AO_MIN_DISTANCE = 5
PARAM_AO_SPREAD = 6
PARAM_AO_ATTENUATION = 7
PARAM_CURVATURE_LOW = 8
PARAM_CURVATURE_HIGH = 9
PARAM_CURVATURE_ITERATIONS = 10
PARAM_CURVATURE_SMOOTH = 11

PARAM_COUNT = 16

ATTENUATION = {'NONE': 0.0, 'LINEAR': 1.0, 'SMOOTH': 2.0}

INPUT_MAGIC = b"PR2BAKE1"
OUTPUT_MAGIC = b"PR2MAPS1"
VERSION = 4

# `<` throughout: little-endian and unpadded, so the struct module and the C
# `#pragma pack(1)` describe the same bytes on any host.
_HEADER = struct.Struct("<8s5I16f5I")
_OUTPUT_HEADER = struct.Struct("<8s3I")

BINARY_NAME = "paintr2_bake"

# The platforms a baker is built for, as the folder under `bin/` that holds
# each one. Anything else -- Windows on ARM, an Intel Mac, Linux on ARM -- has
# no binary and bakes with Cycles.
PLATFORMS = ("linux-x64", "windows-x64", "macos-arm64")

_ARCHES = {
    "x86_64": "x64",
    "amd64": "x64",
    "arm64": "arm64",
    "aarch64": "arm64",
}


def platform_tag():
    """This machine's folder under `bin/` ("windows-x64"), or None.

    Asked before any file is, because a file being there proves nothing. On
    Windows `os.access(..., X_OK)` is true for any file that exists, and on
    macOS the executable bit is restored below -- so when one Linux binary sat
    in `bin/`, it looked runnable everywhere, the external baker was chosen,
    and the bake failed starting it instead of falling back to Cycles. One
    folder per platform means the only binary ever looked at is the one built
    for the machine asking.
    """
    if sys.platform.startswith("linux"):
        system = "linux"
    elif sys.platform == "win32":
        system = "windows"
    elif sys.platform == "darwin":
        system = "macos"
    else:
        return None
    arch = _ARCHES.get(platform.machine().lower())
    if arch is None:
        return None
    tag = f"{system}-{arch}"
    return tag if tag in PLATFORMS else None


def executable_name(tag):
    return BINARY_NAME + (".exe" if tag.startswith("windows") else "")


def candidates(tag):
    """Where the baker for `tag` would be, shipped or built, in order.

    `bin/<tag>/` inside the installed extension is what a user gets.
    `PaintR2Bake/bin/` beside the source tree is what a developer gets without
    installing anything.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    name = executable_name(tag)
    shipped = os.path.join(here, "bin", tag, name)
    if tag != "linux-x64":
        return (shipped,)
    # Only for the platform build.sh builds on. A source tree copied to a Mac
    # carries the Linux binary in PaintR2Bake/bin/ under the same name, and
    # that is exactly the mistake the folder per platform is there to rule out.
    return (
        shipped,
        os.path.join(os.path.dirname(here), "PaintR2Bake", "bin", name),
    )


def binary_path():
    """Where this machine's baker is, or None."""
    tag = platform_tag()
    if tag is None:
        return None

    for path in candidates(tag):
        if not os.path.isfile(path):
            continue
        if not os.access(path, os.X_OK):
            # A zip does not always carry the executable bit through, and an
            # extension is installed by unzipping. Restoring it here rather
            # than failing turns "the baker is missing" -- which is what the
            # caller would otherwise conclude -- back into "the baker works".
            try:
                os.chmod(path, os.stat(path).st_mode | 0o111)
            except OSError:
                continue
            if not os.access(path, os.X_OK):
                continue
        return path

    return None


def popen_options():
    """Extra `Popen` arguments for this platform.

    On Windows a console program started from a GUI one gets a console window
    of its own: without CREATE_NO_WINDOW every bake flashes a black window
    open and shut. The constant only exists in Windows' `subprocess`, hence
    the literal fallback.

    The baker's output is read as UTF-8 by the callers rather than in the
    locale's encoding: an error naming a path in C:\\Users\\Çağrı\\ is UTF-8,
    and Windows' code page would mangle it or stop the reader on a byte it
    has no letter for.
    """
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW",
                                         0x08000000)}
    return {}


def available():
    """The baker's path, or None. None is not an error -- it is the Cycles path."""
    return binary_path()


# --- getting a mesh out of Blender -------------------------------------------


def _evaluated(obj, depsgraph):
    """The object's mesh with its modifiers applied, and world-space matrices.

    A high-poly is usually a subdivision surface rather than eight million real
    vertices, and baking the unsubdivided cage would be a quiet wrong answer
    rather than a visible failure. `evaluated_get` is what makes the modifiers
    count.
    """
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    matrix = np.array(obj.matrix_world, dtype=np.float64)
    # A normal is a direction and rides the inverse transpose. Using the plain
    # matrix on a non-uniformly scaled object tilts every normal, and an AO
    # bake reads that as the surface facing somewhere it does not.
    normal_matrix = np.linalg.inv(matrix[:3, :3]).T
    return evaluated, mesh, matrix, normal_matrix


def _to_world(coords, matrix):
    return (coords @ matrix[:3, :3].T + matrix[:3, 3]).astype(np.float32)


def _directions_to_world(vectors, normal_matrix):
    world = vectors @ normal_matrix.T
    length = np.linalg.norm(world, axis=1, keepdims=True)
    return np.divide(world, np.maximum(length, 1e-12)).astype(np.float32)


def _triangulate_ngons(mesh):
    """Split every face past four corners, in place.

    `calc_tangents` is MikkTSpace and MikkTSpace is defined on tris and quads
    only: one n-gon anywhere on a model and the whole call aborts. That used to
    take the object out of the bake entirely -- `prepare` raised, the operator
    put the reason in its skipped list, and the report still opened with
    "Baked N map(s)", so the model that produced nothing was the one nobody
    looked at.

    The mesh here is the throwaway `to_mesh()` copy, so this is the same
    triangulation the renderer does on its way to the screen and the user's
    model never sees it. Quads are left alone -- MikkTSpace handles them, and
    cutting them would change the tangents on every model that was fine.
    """
    if not any(len(polygon.vertices) > 4 for polygon in mesh.polygons):
        return

    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        bmesh.ops.triangulate(
            bm, faces=[face for face in bm.faces if len(face.verts) > 4]
        )
        bm.to_mesh(mesh)
    finally:
        bm.free()


def material_slots(obj, material):
    """The slot indices that hold `material`, or None for "every face".

    None also when every slot holds it: then there is nothing to leave out,
    and the bake is byte for byte the one a model with one material always had.
    """
    if material is None:
        return None
    slots = [i for i, slot in enumerate(obj.material_slots)
             if slot.material == material]
    if len(slots) == len(obj.material_slots):
        return None
    return set(slots)


def _triangles_in(mesh, slots, tile=None):
    """A mask over `mesh.loop_triangles` of the ones in `slots` and on UDIM
    tile `tile`, or None when that is all of them."""
    if slots is None and tile is None:
        return None

    keep = np.ones(len(mesh.loop_triangles), dtype=bool)
    if slots is not None:
        indices = np.empty(len(mesh.loop_triangles), dtype=np.int32)
        mesh.loop_triangles.foreach_get("material_index", indices)
        keep &= np.isin(indices, list(slots))
    if tile is not None:
        keep &= _triangle_tiles(mesh) == tile
    return keep


def _triangle_tiles(mesh):
    """The UDIM tile of each loop triangle, by its middle; 0 off the grid."""
    from . import udim

    loops = np.empty(len(mesh.loop_triangles) * 3, dtype=np.int32)
    mesh.loop_triangles.foreach_get("loops", loops)
    uvs = np.empty(len(mesh.loops) * 2, dtype=np.float32)
    mesh.uv_layers.active.uv.foreach_get("vector", uvs)
    middles = np.floor(uvs.reshape(-1, 2)[loops].reshape(-1, 3, 2).mean(axis=1))
    middles = middles.astype(np.int32)
    return udim.tile_numbers(middles[:, 0], middles[:, 1])


def tile_offset(tile):
    """The UV corner of UDIM tile `tile`: 1002 is (1, 0), 1011 is (0, 1)."""
    index = tile - 1001
    return float(index % 10), float(index // 10)


def low_poly_soup(obj, depsgraph, slots=None, tile=None):
    """The low-poly as a triangle soup: 3 corners of position, normal, uv,
    tangent and bitangent sign.

    A soup rather than an indexed mesh, and the redundancy is the point. UVs
    and tangents live on corners, not on vertices -- a vertex on a seam carries
    two of each -- so an indexed form would need the vertices split first. The
    low-poly is low by definition, so paying three times for its data is
    cheaper than the code that would avoid it.

    Normals come from `corner_normals`, which is Blender's split normals: sharp
    edges and custom normals are respected. Vertex normals would smooth a
    hard-surface model's edges and the bake would disagree with the viewport.

    **The tangent is Blender's, not ours.** `calc_tangents()` runs MikkTSpace,
    which is the basis Blender's own shader will decode the normal map with. A
    tangent recomputed here from the UVs would be close and not identical, and
    the result of that is not an error message -- it is every dent lit slightly
    askew, on a map that looks right until it is next to one that is.

    `slots` keeps only the faces of those material slots (`material_slots`):
    a map belongs to a material, and the model's other materials have their
    own maps -- often over the same 0..1 square.

    `tile` keeps only the faces on that UDIM tile and moves their UVs back onto
    0..1, which is the only square the baker rasterises. One run per tile
    leaves the binary exactly as it is (D181).
    """
    evaluated, mesh, matrix, normal_matrix = _evaluated(obj, depsgraph)
    try:
        if not mesh.uv_layers.active:
            raise RuntimeError(f"{obj.name} has no UV map")

        _triangulate_ngons(mesh)

        mesh.calc_loop_triangles()
        triangles = len(mesh.loop_triangles)
        if triangles == 0:
            raise RuntimeError(f"{obj.name} has no faces")

        # Must precede reading `loops[].tangent`; without it every tangent is
        # zero and the normal map comes back flat rather than wrong, which is
        # at least a visible failure.
        mesh.calc_tangents(uvmap=mesh.uv_layers.active.name)

        loops = np.empty(triangles * 3, dtype=np.int32)
        mesh.loop_triangles.foreach_get("loops", loops)

        keep = _triangles_in(mesh, slots, tile)
        if keep is not None:
            loops = loops.reshape(-1, 3)[keep].reshape(-1)
            triangles = int(keep.sum())
            if triangles == 0:
                where = f" on tile {tile}" if tile is not None else ""
                raise RuntimeError(
                    f"{obj.name} has no faces of this material{where}"
                )

        loop_vertex = np.empty(len(mesh.loops), dtype=np.int32)
        mesh.loops.foreach_get("vertex_index", loop_vertex)

        coords = np.empty(len(mesh.vertices) * 3, dtype=np.float64)
        mesh.vertices.foreach_get("co", coords)
        coords = coords.reshape(-1, 3)

        corner_normals = np.empty(len(mesh.loops) * 3, dtype=np.float64)
        mesh.corner_normals.foreach_get("vector", corner_normals)
        corner_normals = corner_normals.reshape(-1, 3)

        tangents = np.empty(len(mesh.loops) * 3, dtype=np.float64)
        mesh.loops.foreach_get("tangent", tangents)
        tangents = tangents.reshape(-1, 3)

        signs = np.empty(len(mesh.loops), dtype=np.float32)
        mesh.loops.foreach_get("bitangent_sign", signs)

        uvs = np.empty(len(mesh.loops) * 2, dtype=np.float32)
        mesh.uv_layers.active.uv.foreach_get("vector", uvs)
        uvs = uvs.reshape(-1, 2)
        if tile is not None:
            uvs -= np.array(tile_offset(tile), dtype=np.float32)

        positions = _to_world(coords[loop_vertex[loops]], matrix)
        normals = _directions_to_world(corner_normals[loops], normal_matrix)
        # A tangent lies *in* the surface, so unlike a normal it rides the
        # plain matrix. Sending it through the inverse transpose would tilt it
        # out of the surface on any non-uniformly scaled object.
        world_tangents = tangents[loops] @ matrix[:3, :3].T
        length = np.linalg.norm(world_tangents, axis=1, keepdims=True)
        world_tangents = np.divide(world_tangents, np.maximum(length, 1e-12))

        soup = np.empty((triangles * 3, 12), dtype=np.float32)
        soup[:, 0:3] = positions
        soup[:, 3:6] = normals
        soup[:, 6:8] = uvs[loops]
        soup[:, 8:11] = world_tangents
        soup[:, 11] = signs[loops]
        return triangles, soup
    finally:
        evaluated.to_mesh_clear()


def high_poly_indexed(obj, depsgraph):
    """The high-poly as positions, normals and indices.

    Indexed here and not a soup, for the opposite reason: this is where the
    volume is. Sixteen million triangles as a soup is 774 MB of vertices before
    anything is traced; indexed it is 128 MB. It needs no UVs at all -- the
    low-poly owns those -- but it does need normals, because what a high-poly
    bake writes into the normal map is *this* surface's direction.
    """
    evaluated, mesh, matrix, normal_matrix = _evaluated(obj, depsgraph)
    try:
        mesh.calc_loop_triangles()
        triangles = len(mesh.loop_triangles)
        vertices = len(mesh.vertices)
        if triangles == 0 or vertices == 0:
            raise RuntimeError(f"{obj.name} has no faces to bake from")

        coords = np.empty(vertices * 3, dtype=np.float64)
        mesh.vertices.foreach_get("co", coords)
        positions = _to_world(coords.reshape(-1, 3), matrix)

        normals = np.empty(vertices * 3, dtype=np.float64)
        mesh.vertex_normals.foreach_get("vector", normals)
        normals = _directions_to_world(normals.reshape(-1, 3), normal_matrix)

        indices = np.empty(triangles * 3, dtype=np.int32)
        mesh.loop_triangles.foreach_get("vertices", indices)

        return vertices, triangles, positions, normals, indices.astype(np.uint32)
    finally:
        evaluated.to_mesh_clear()


def other_faces(obj, depsgraph, slots, tile=None):
    """The faces of `obj` *outside* `slots` (and `tile`), as (positions,
    indices), or None.

    Left out of the soup because they are another material's texture, they
    are still this model's surface and still shadow it -- so they go to the
    baker as occluders, which is what keeps AO the same as it was before the
    model was split by material. The faces on the other UDIM tiles are the
    same case: another run writes them, this one must still see them.
    """
    if slots is None and tile is None:
        return None
    evaluated, mesh, matrix, _normal_matrix = _evaluated(obj, depsgraph)
    try:
        mesh.calc_loop_triangles()
        keep = _triangles_in(mesh, slots, tile)
        if keep is None or keep.all():
            return None
        tris = np.empty(len(mesh.loop_triangles) * 3, dtype=np.int64)
        mesh.loop_triangles.foreach_get("vertices", tris)
        tris = tris.reshape(-1, 3)[~keep].reshape(-1)

        coords = np.empty(len(mesh.vertices) * 3, dtype=np.float64)
        mesh.vertices.foreach_get("co", coords)
        return _to_world(coords.reshape(-1, 3), matrix), tris
    finally:
        evaluated.to_mesh_clear()


def occluder_mesh(objects, depsgraph, extra=None):
    """Other models, as one indexed mesh that only stops AO rays.

    Positions and indices and nothing else -- no UVs, no normals. The baker
    shades nothing off these; it only asks whether a ray from the model being
    baked ran into one of them. Modifiers count, for the same reason they do
    on a high-poly: what is drawn next to the model is what shadows it.

    `extra` is one more (positions, indices) pair already in world space --
    `other_faces`.

    Returns (verts, tris, positions, indices), or None when there is nothing.
    """
    positions = []
    indices = []
    base = 0
    if extra is not None:
        extra_positions, extra_indices = extra
        positions.append(extra_positions)
        indices.append(extra_indices.astype(np.uint32))
        base = len(extra_positions)
    for obj in objects:
        evaluated, mesh, matrix, _normal_matrix = _evaluated(obj, depsgraph)
        try:
            mesh.calc_loop_triangles()
            triangles = len(mesh.loop_triangles)
            vertices = len(mesh.vertices)
            if triangles == 0 or vertices == 0:
                continue

            coords = np.empty(vertices * 3, dtype=np.float64)
            mesh.vertices.foreach_get("co", coords)
            positions.append(_to_world(coords.reshape(-1, 3), matrix))

            tris = np.empty(triangles * 3, dtype=np.int64)
            mesh.loop_triangles.foreach_get("vertices", tris)
            indices.append((tris + base).astype(np.uint32))
            base += vertices
        finally:
            evaluated.to_mesh_clear()

    if not indices:
        return None
    stacked = np.concatenate(indices)
    return base, len(stacked) // 3, np.concatenate(positions), stacked


# --- the wire ----------------------------------------------------------------


def write_input(path, low, high, size, samples, maps, params, flags=0,
                occluders=None):
    """Write the `.pr2b` the baker reads. `high` and `occluders` may be None.

    `occluders` is `occluder_mesh()`'s (verts, tris, positions, indices).
    """
    low_tris, soup = low

    if occluders is None or occluders[1] == 0:
        occ_verts = occ_tris = 0
        occ_pos = occ_idx = None
    else:
        occ_verts, occ_tris, occ_pos, occ_idx = occluders

    if high is None:
        high_verts = high_tris = 0
        high_pos = high_nrm = high_idx = None
    else:
        high_verts, high_tris, high_pos, high_nrm, high_idx = high

    padded = list(params) + [0.0] * (PARAM_COUNT - len(params))

    with open(path, "wb") as handle:
        handle.write(_HEADER.pack(
            INPUT_MAGIC, VERSION, size, samples, maps, flags,
            *padded[:PARAM_COUNT],
            low_tris, high_verts, high_tris, occ_verts, occ_tris,
        ))
        handle.write(soup.tobytes())
        if high is not None:
            handle.write(high_pos.tobytes())
            handle.write(high_nrm.tobytes())
            handle.write(high_idx.tobytes())
        if occ_tris:
            handle.write(occ_pos.tobytes())
            handle.write(occ_idx.tobytes())


# Tile runs whose Position must be moved into the whole model's box, by input
# path: (run lo, run span, model lo, model span). See `prepare`.
_REBOX = {}


def read_output(path):
    """Read a `.pr2m`. Returns {map name: (size, size, 4) float32}.

    A tile run's Position comes back in the box of that tile's faces, which is
    all the baker saw; it is moved into the model's here, before anyone reads
    it. `path` is the output path, the input's with `.pr2m` for `.pr2b`.
    """
    with open(path, "rb") as handle:
        magic, version, size, count = _OUTPUT_HEADER.unpack(
            handle.read(_OUTPUT_HEADER.size)
        )
        if magic != OUTPUT_MAGIC:
            raise RuntimeError("not a PaintR2 map file")
        if version != VERSION:
            raise RuntimeError(
                f"map file version {version}, this build speaks {VERSION}"
            )

        maps = {}
        texels = size * size * 4
        for _ in range(count):
            identifier = struct.unpack("<I", handle.read(4))[0]
            raw = np.frombuffer(
                handle.read(texels * 4), dtype=np.float32, count=texels
            )
            name = BIT_MAPS.get(identifier, f"UNKNOWN_{identifier}")
            maps[name] = raw.reshape(size, size, 4).copy()

    box = _REBOX.pop(path[:-5] + ".pr2b", None)
    if box is not None and 'POSITION' in maps:
        _rebox(maps['POSITION'], *box)
    return maps


def _rebox(pixels, run_lo, run_span, lo, span):
    """Re-normalise a Position map from one box into another, in place."""
    covered = pixels[..., 3] > 0.5
    world = pixels[..., :3] * run_span + run_lo
    pixels[..., :3] = np.where(
        covered[..., None], np.clip((world - lo) / span, 0.0, 1.0), pixels[..., :3]
    )


def run(binary, input_path, output_path, on_progress=None):
    """Run the baker to completion. Returns (ok, message).

    Progress arrives as `PROGRESS <fraction>` lines on stdout and is handed to
    `on_progress` as it comes, which is what lets a caller draw a bar instead
    of a frozen window. A failure is reported as `ERROR <text>` rather than as
    a return code alone, so what went wrong survives into Blender's report.
    """
    process = subprocess.Popen(
        [binary, input_path, output_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        **popen_options(),
    )

    message = ""
    for line in process.stdout:
        line = line.strip()
        if line.startswith("PROGRESS "):
            if on_progress is not None:
                try:
                    on_progress(float(line[9:]))
                except ValueError:
                    pass
        elif line.startswith("ERROR "):
            message = line[6:]
        elif line.startswith("DONE"):
            message = ""

    stderr = process.stderr.read()
    process.wait()

    if process.returncode != 0:
        return False, message or stderr.strip() or f"exit code {process.returncode}"
    return True, ""


# --- running it without freezing Blender -------------------------------------


class Job:
    """One baker process, watched from Blender's modal loop.

    The whole reason the baker is a separate program: this class can be polled
    from a modal operator, so Blender keeps drawing, keeps reporting progress
    and can be cancelled. Cycles' own bake blocks the main thread instead --
    the window stops answering and the desktop offers to kill it, which is the
    complaint that started this.

    Output is drained on a thread rather than polled from the pipe. A pipe that
    nobody reads fills at 64 KB and blocks the *writer*, so a baker printing
    progress would deadlock against a Blender that only checks it between
    timer ticks.
    """

    def __init__(self, binary, input_path, output_path):
        """Start the baker. Raises OSError when it cannot be started at all --
        a missing OpenCL runtime, a binary an antivirus took away -- and the
        caller falls back to Cycles on that (`ops/op_meshmaps.py`)."""
        self.input_path = input_path
        self.output_path = output_path
        self.progress = 0.0
        self.device = ""
        self.error = ""
        self.stats = ""
        self._lines = queue.Queue()

        self._process = subprocess.Popen(
            [binary, input_path, output_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            **popen_options(),
        )
        self._reader = threading.Thread(target=self._drain, daemon=True)
        self._reader.start()

    def _drain(self):
        for line in self._process.stdout:
            self._lines.put(line.strip())
        self._process.stdout.close()

    def poll(self):
        """Read whatever has arrived. True once the process has finished."""
        while True:
            try:
                line = self._lines.get_nowait()
            except queue.Empty:
                break
            if line.startswith("PROGRESS "):
                try:
                    self.progress = float(line[9:])
                except ValueError:
                    pass
            elif line.startswith("DEVICE "):
                self.device = line[7:]
            elif line.startswith("ERROR "):
                self.error = line[6:]
            elif line.startswith("STATS "):
                self.stats = line[6:]

        if self._process.poll() is None:
            return False

        if self._process.returncode != 0 and not self.error:
            self.error = (self._process.stderr.read().strip()
                          or f"exit code {self._process.returncode}")
        return True

    def cancel(self):
        """Stop the bake. The process is killed, not asked."""
        if self._process.poll() is None:
            self._process.kill()
            self._process.wait()

    def cleanup(self):
        for path in (self.input_path, self.output_path):
            try:
                os.unlink(path)
            except OSError:
                pass


def prepare(obj, high, directory, size, samples, maps, options,
            occluders=(), material=None, tile=None):
    """Write the input file for one object. Returns its path.

    `material` limits the bake to that material's faces -- the map is the
    material's, and the model's other faces stay on as occluders only.

    `occluders` are the other objects whose surfaces shadow this one's AO and
    bent normal -- see `meshmaps.occluders_for`. Nothing else reads them.

    `options` is a `meshmaps.BakeOptions`; taking it rather than a pile of
    numbers keeps the two backends reading the same settings, which is what
    makes switching between them a fair comparison instead of a surprise.

    `tile` bakes one UDIM tile: only its faces, their UVs moved onto 0..1.
    Two numbers the baker derives from what it is given would then come from
    that tile alone, so with no high-poly (whose box the tile does not change)
    they are fixed here: Thickness reaches as far as on the whole model, and
    Position is moved into the whole model's box on the way back in
    (`read_output`). Without that, every tile of the map is its own 0..1.
    """
    depsgraph = bpy.context.evaluated_depsgraph_get()
    slots = material_slots(obj, material)
    low = low_poly_soup(obj, depsgraph, slots, tile)
    packed = high_poly_indexed(high, depsgraph) if high is not None else None
    wants_occlusion = maps & (MAP_BITS['AO'] | MAP_BITS['BENT_NORMAL'])
    # With a high-poly the high-poly is the shape that shadows, all of it;
    # the low-poly's other faces would only shadow twice.
    rest = (other_faces(obj, depsgraph, slots, tile)
            if wants_occlusion and high is None else None)
    blockers = (occluder_mesh(occluders, depsgraph, extra=rest)
                if (occluders or rest is not None) and wants_occlusion
                else None)

    from . import meshmaps

    diagonal = meshmaps.bbox_diagonal(obj)

    params = [0.0] * PARAM_COUNT
    params[PARAM_EXTRUSION] = options.extrusion
    # The cage ray distance and the AO reach are two different numbers that
    # used to share this slot. They still do -- the projection pass reads it
    # for the cage, the trace pass for AO -- so a bake with a high-poly takes
    # the cage number and one without takes the AO number.
    params[PARAM_RAY_DISTANCE] = (
        options.ray_distance if high is not None
        else options.resolved_ao_distance(diagonal)
    )
    params[PARAM_HEIGHT_RANGE] = options.height_range
    params[PARAM_CURVATURE_SCALE] = options.resolved_curvature_radius(diagonal)
    params[PARAM_AO_MIN_DISTANCE] = options.ao_min_distance
    params[PARAM_AO_SPREAD] = math.radians(
        max(1.0, min(180.0, options.ao_spread)) * 0.5
    )
    params[PARAM_AO_ATTENUATION] = ATTENUATION.get(options.ao_attenuation, 0.0)
    params[PARAM_CURVATURE_LOW] = options.curvature_low
    params[PARAM_CURVATURE_HIGH] = options.curvature_high
    params[PARAM_CURVATURE_ITERATIONS] = float(max(0, options.curvature_iterations))
    params[PARAM_CURVATURE_SMOOTH] = float(max(0, options.curvature_smooth))

    key = (obj.name, material.name if material is not None else "", tile)
    path = os.path.join(directory, f"paintr2_{abs(hash(key)):x}.pr2b")

    if tile is not None and high is None:
        params[PARAM_THICKNESS_REACH] = diagonal * meshmaps.THICKNESS_REACH
        whole = low_poly_soup(obj, depsgraph, slots)[1][:, 0:3]
        part = low[1][:, 0:3]
        _REBOX[path] = (part.min(axis=0), _span(part), whole.min(axis=0), _span(whole))

    flags = 0
    if options.flip_green:
        flags |= FLAG_FLIP_GREEN
    if options.ao_distribution == 'UNIFORM':
        flags |= FLAG_AO_UNIFORM
    if options.ao_ignore_backface:
        flags |= FLAG_AO_IGNORE_BACKFACE

    write_input(path, low, packed, size, samples, maps, params, flags,
                occluders=blockers)
    return path


def _span(points):
    return np.maximum(points.max(axis=0) - points.min(axis=0), 1e-6)


def apply_maps(material, produced):
    """Turn the baker's arrays into Blender images, filled and stored.

    `material` owns them; `produced` is {map: {tile: pixels}}, every model's
    share already laid together with `meshmaps.merge_coverage`. The tile is
    None for a plain material, and a UDIM one gets a UDIM image with all of
    its tiles -- a tile no run produced stays empty rather than missing.

    The alpha the baker writes is its coverage mask, which is exactly what
    `dilate.fill` needs -- so the same filling the Cycles path uses runs here
    too, rather than a second implementation that could drift from it.
    """
    from . import dilate, meshmaps, storage, udim

    images = {}
    for identifier, tiles in produced.items():
        entry = meshmaps.entry_for(identifier)
        if entry is None or not tiles:
            continue
        size = next(iter(tiles.values())).shape[0]
        numbers = udim.tiles_for(material)
        if numbers is not None:
            numbers = sorted(set(numbers) | {t for t in tiles if t is not None})
        image = meshmaps._ensure_image(
            meshmaps.map_name(material, identifier), size, entry[2],
            float_buffer=entry[4], tiles=numbers,
        )
        dilate.blank(image)
        for tile, pixels in tiles.items():
            if tile is None and numbers is not None:
                continue  # a plain run cannot say which tile it was
            udim.write(image, tile, pixels)
        dilate.fill(image)
        storage.adopt_new_image(image)
        meshmaps._store(material, identifier, image)
        images[identifier] = image
    return images
