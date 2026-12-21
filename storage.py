# SPDX-License-Identifier: GPL-3.0-or-later
"""Keeping painted layers alive across saves.

The problem: a "generated" Blender image exists only in memory. Paint into it,
save the .blend, reopen -- and the paint is gone, because Blender never wrote
the pixels anywhere. Something has to give the image a home.

D25 picked the hybrid: by default each layer is written as a PNG into a folder
next to the .blend, and "Pack Layers" can pull them inside the .blend when a
single self-contained file is wanted.

    my_project.blend
    my_project_paintr2/
        Suzanne_paint.png
        Suzanne_paint_Paint_2.png

Measured on 5.2: `image.pack()` fails on a GENERATED image that has never been
written, so packing saves to disk first and then packs.
"""

import os

import bpy


FOLDER_SUFFIX = "_paintr2"
FILE_FORMAT = 'PNG'
EXTENSION = ".png"


def external_directory():
    """Folder next to the current .blend, or None if it was never saved."""
    blend_path = bpy.data.filepath
    if not blend_path:
        return None
    return os.path.splitext(blend_path)[0] + FOLDER_SUFFIX


def layer_images(material=None):
    """Every image a PaintR2 layer refers to, without duplicates.

    `material` narrows it to that material's layers.

    Masks included. They were not, and that was a hole: a mask created after
    the .blend was first saved got written once by `adopt_new_image` and then
    never again, so every stroke painted into it after that was lost on
    reload. A mask is painted work like any other.
    """
    seen = set()
    images = []

    for material in (bpy.data.materials if material is None else (material,)):
        document = getattr(material, "paintr2", None)
        if document is None:
            continue

        from . import effects as effects_mod

        for layer in document.layers:
            # Paint effects too: an image the brush can write into is painted
            # work, wherever in the layer it sits.
            for image in (layer.image, layer.mask_image,
                          *effects_mod.paint_images(layer)):
                if image is None:
                    continue
                key = image.as_pointer()
                if key in seen:
                    continue
                seen.add(key)
                images.append(image)

    return images


def _is_managed_path(filepath, directory):
    if not filepath or not directory:
        return False
    return (
        os.path.realpath(os.path.dirname(bpy.path.abspath(filepath)))
        == os.path.realpath(directory)
    )


def _needs_rename(image, directory):
    if image.packed_file is not None or not directory or not image.filepath_raw:
        return False
    if not _is_managed_path(image.filepath_raw, directory):
        return False
    return os.path.basename(bpy.path.abspath(image.filepath_raw)) != _file_name(image)


def _remove_old_files(old_path, new_path, image):
    from . import udim

    old_abs = bpy.path.abspath(old_path)
    new_abs = bpy.path.abspath(new_path)
    if old_abs == new_abs:
        return
    for other in bpy.data.images:
        if other == image or not other.filepath_raw:
            continue
        if bpy.path.abspath(other.filepath_raw) == old_abs:
            return
    if image.source == 'TILED' and "<UDIM>" in old_abs:
        for tile in udim.tiles_of(image):
            old_tile = old_abs.replace("<UDIM>", str(tile))
            new_tile = new_abs.replace("<UDIM>", str(tile))
            if (old_tile != new_tile and os.path.isfile(old_tile)
                    and os.path.isfile(new_tile)):
                try:
                    os.remove(old_tile)
                except OSError:
                    pass
    elif os.path.isfile(old_abs) and os.path.isfile(new_abs):
        try:
            os.remove(old_abs)
        except OSError:
            pass


def needs_saving(image):
    """True when losing this image would lose work."""
    if image.packed_file is not None:
        return False
    if image.is_dirty:
        return True
    # Never written anywhere: even unpainted, it only exists in memory. A UDIM
    # image never reads GENERATED, it says TILED from the start.
    if image.source in {'GENERATED', 'TILED'} and not image.filepath_raw:
        return True
    # A tile added to a UDIM image since it was written is in memory only, and
    # adding one does not make the image dirty (measured).
    if image.source == 'TILED' and any(t.is_generated_tile for t in image.tiles):
        return True
    directory = external_directory()
    return directory is not None and _needs_rename(image, directory)


def unsaved_images():
    return [image for image in layer_images() if needs_saving(image)]


# --- writing ----------------------------------------------------------------


def _file_name(image):
    """`Body_Base.png`, or `Body_Base.<UDIM>.png`: Blender expands that per tile."""
    tile = ".<UDIM>" if image.source == 'TILED' else ""
    return bpy.path.clean_name(image.name) + tile + EXTENSION


def save_image(image, directory):
    """Write `image` into `directory` as PNG. Returns the path."""
    os.makedirs(directory, exist_ok=True)

    path = os.path.join(directory, _file_name(image))

    image.filepath_raw = path
    image.file_format = FILE_FORMAT
    image.save()

    return path


def save_all(only_needed=True):
    """Write every layer image to the folder beside the .blend.

    Returns (saved_paths, error_message).
    """
    directory = external_directory()
    if directory is None:
        return [], "Save the .blend file first - layer images need a folder"

    saved = []
    failures = []

    for image in layer_images():
        if image.packed_file is not None:
            continue  # packed images carry their own pixels
        if only_needed and not needs_saving(image):
            continue

        try:
            old_path = image.filepath_raw if _needs_rename(image, directory) else ""
            new_path = save_image(image, directory)
            saved.append(new_path)
            if old_path:
                _remove_old_files(old_path, new_path, image)
        except (RuntimeError, OSError) as error:
            failures.append(f"{image.name}: {error}")

    if failures:
        return saved, "; ".join(failures)
    return saved, None


def _pack_via_temp(image):
    """Pack an image that has no file to pack from. True when it worked.

    **MEASURED on 5.2: `Image.pack()` on an image with an empty `filepath_raw`
    does nothing and raises nothing** -- it returns, `packed_file` stays None,
    and the only way to find out is to look. So the image is written to a
    throwaway file first, packed from it, and the filepath cleared again; the
    temporary file is removed either way.

    This is what makes Pack work on a .blend that has never been saved, which
    is exactly when someone reaches for it: with no folder beside the file,
    packing is the *only* place the pixels can go.
    """
    import shutil
    import tempfile

    folder = tempfile.mkdtemp(prefix="paintr2_pack_")
    path = os.path.join(folder, _file_name(image))
    previous_format = image.file_format
    previous_path = image.filepath_raw

    try:
        image.file_format = 'PNG'
        image.filepath_raw = path
        image.save()
        image.pack()
    finally:
        image.filepath_raw = "" if image.packed_file is not None else previous_path
        try:
            image.file_format = previous_format
        except (RuntimeError, TypeError):
            pass
        # A UDIM image left one file per tile behind it.
        shutil.rmtree(folder, ignore_errors=True)

    return image.packed_file is not None


def repack(image):
    """Pack `image` again, every tile, from what is in memory. True when it worked.

    For a UDIM image that was packed and has just been given a tile. Measured,
    two ways it goes wrong otherwise: a pack-only image keeps its old pack and
    `pack()` adds nothing to it, so the new tile is never packed; a packed
    image that also has a file is unpacked by the new tile instead. So: every
    tile is written to a throwaway folder from memory, the old pack is
    dropped, and the image is packed from those files.

    The folder is only removed once the pack has worked. If it has not, the
    image still points at it and the pixels are there to be saved.
    """
    import shutil
    import tempfile

    from . import udim

    for tile in udim.tiles_of(image):
        udim.read(image, tile)  # in memory before the old pack is dropped

    folder = tempfile.mkdtemp(prefix="paintr2_pack_")
    previous_format = image.file_format
    try:
        image.file_format = 'PNG'
        image.filepath_raw = os.path.join(folder, _file_name(image))
        image.save()
        if image.packed_file is not None:
            image.unpack(method='REMOVE')
        image.pack()
    finally:
        packed = image.packed_file is not None
        try:
            image.file_format = previous_format
        except (RuntimeError, TypeError):
            pass
        if packed:
            image.filepath_raw = ""
            shutil.rmtree(folder, ignore_errors=True)
        else:
            print(f"[PaintR2] {image.name} could not be packed again; its "
                  f"tiles are in {folder} until the .blend is saved")
    return packed


def pack_all():
    """Embed every layer image in the .blend.

    A GENERATED image cannot be packed directly. With a folder beside the
    .blend it is written there first; without one it goes through a temporary
    file, so packing works on an unsaved .blend too.
    """
    directory = external_directory()
    packed = []
    failures = []

    for image in layer_images():
        if image.packed_file is not None:
            continue

        try:
            if directory is not None and (
                image.source == 'GENERATED' or not image.filepath_raw
            ):
                save_image(image, directory)

            if image.filepath_raw:
                image.pack()

            # Never trust the call: `pack()` is silent about doing nothing.
            if image.packed_file is None:
                _pack_via_temp(image)

            if image.packed_file is None:
                failures.append(f"{image.name}: Blender would not pack it")
                continue

            packed.append(image.name)
        except (RuntimeError, OSError) as error:
            failures.append(f"{image.name}: {error}")

    return packed, ("; ".join(failures) if failures else None)


def packed_images():
    """Every layer image currently embedded in the .blend."""
    return [image for image in layer_images() if image.packed_file is not None]


def unpack_all():
    """Move packed layer images back out to the folder beside the .blend."""
    directory = external_directory()
    if directory is None:
        return [], "Save the .blend file first"

    os.makedirs(directory, exist_ok=True)
    unpacked = []
    failures = []

    for image in layer_images():
        if image.packed_file is None:
            continue
        try:
            image.unpack(method='WRITE_LOCAL')
            unpacked.append(image.name)
        except (RuntimeError, OSError) as error:
            failures.append(f"{image.name}: {error}")

    return unpacked, ("; ".join(failures) if failures else None)


def adopt_new_image(image):
    """Give a freshly created layer image a home on disk straight away.

    This is the main line of defence. An image written at creation time is
    already a FILE when the .blend is saved, so the .blend records a link to
    it instead of a GENERATED placeholder whose pixels are thrown away.

    Returns the path, or None when the .blend has no folder yet.
    """
    directory = external_directory()
    if directory is None:
        return None

    try:
        return save_image(image, directory)
    except (RuntimeError, OSError) as error:
        print(f"[PaintR2] could not write {image.name}: {error}")
        return None


# --- save handlers ----------------------------------------------------------
#
# Timing measured on 5.2, saving an unsaved file with "Save As":
#
#     save_pre :  bpy.data.filepath == ''                <- nowhere to write
#     save_post:  bpy.data.filepath == '/path/p.blend'   <- .blend already out
#
# So on a first save the images only get a filepath *after* the .blend has
# been written, and the file on disk still describes them as GENERATED --
# which means their pixels are gone on reload. `_relink_pending` catches that
# case and saves once more, now that the links exist.

_relink_pending = False
_resaving = False


def on_save_pre(*_args):
    global _relink_pending

    if external_directory() is None:
        _relink_pending = True
        return

    _flush("save")


def on_save_post(*_args):
    global _relink_pending, _resaving

    if _resaving or external_directory() is None:
        return

    saved = _flush("save")

    if not _relink_pending:
        return

    _relink_pending = False
    if not saved:
        return

    # The .blend was written before these images had filepaths. Write it once
    # more so it points at them.
    _resaving = True
    try:
        bpy.ops.wm.save_mainfile()
        print("[PaintR2] re-saved the .blend so it links the layer images")
    except RuntimeError as error:
        print(
            f"[PaintR2] layer images were written but the .blend still calls "
            f"them generated. Save again to link them. ({error})"
        )
    finally:
        _resaving = False


def _flush(reason):
    saved, error = save_all(only_needed=True)
    if error:
        print(f"[PaintR2] some layer images could not be saved on {reason}: {error}")
    elif saved:
        print(f"[PaintR2] wrote {len(saved)} layer image(s)")
    return saved
