import os
import pathlib
import shutil
import subprocess
import tempfile
import zipfile
from contextlib import contextmanager
from io import BytesIO

import ebooklib.epub
from pdf2image import convert_from_path
from pdf2image.exceptions import PDFPageCountError
from PIL import Image
from PIL import ImageCms
from PIL import ImageOps
from PIL import UnidentifiedImageError
from pypdf import PdfReader
from pypdf import PdfWriter

from .failures import failure_reason
from .failures import last_line
from .thumbscropping import scale_and_crop
from .zip import find_html_entrypoint

# SMARTCROP UTILS
################################################################################

THUMBNAIL_SIZE = (400, 225)  # 16:9 aspect ratio
THUMBNAIL_RESIZE = {
    "width": THUMBNAIL_SIZE[0],
    "height": THUMBNAIL_SIZE[1],
    "maintain_aspect_ratio": True,
}
SRGB_PROFILE = ImageCms.createProfile("sRGB")


def scale_and_crop_thumbnail(image, size=THUMBNAIL_SIZE, crop="smart", **kwargs):
    """
    Scale and crop the PIL Image ``image`` to maximum dimensions of ``size``.
    By default, ``crop`` is set to "smart" which will crop the image down to size
    based on the entropy content of the pixels. The other options are:
    * Use ``crop="0,0"`` to crop from the left and top edges
    * Use ``crop=",0"`` to crop from the top edge.
    Optional keyword arguments:
    * ``zoom=X``: crop outer X% before starting
    * ``target``: recenter here before cropping (default center ``(50, 50)``)
    See the ``scale_and_crop`` docs in ``thumbscropping.py`` for more details.
    """
    return scale_and_crop(image, size, crop=crop, upscale=True, **kwargs)


def resize_image(image, width=None, height=None, maintain_aspect_ratio=True):
    """
    Letterboxing with both dimensions and ``maintain_aspect_ratio`` matches
    Studio's thumbnails (learningequality/studio#6351).
    """
    bound = max(width or image.width, height or image.height)
    image.draft(None, (bound, bound))
    icc_profile = image.info.get("icc_profile")
    ImageOps.exif_transpose(image, in_place=True)
    if icc_profile:
        image = _to_srgb(image, icc_profile)
    if image.mode.startswith("I"):
        image = image.convert("I").point(lambda v: v / 256).convert("L")
    image = image.convert("RGBA")
    size = (width or image.width, height or image.height)
    if not maintain_aspect_ratio:
        return image.resize(size, Image.LANCZOS)
    image.thumbnail(size, Image.LANCZOS)
    if not (width and height):
        return image
    canvas = Image.new("RGBA", size, (0, 0, 0, 0))
    canvas.paste(image, ((width - image.width) // 2, (height - image.height) // 2))
    return canvas


def _to_srgb(image, icc_profile):
    if image.mode == "P" or "transparency" in image.info:
        image = image.convert("RGBA")
    try:
        return ImageCms.profileToProfile(
            image,
            ImageCms.getOpenProfile(BytesIO(icc_profile)),
            SRGB_PROFILE,
            outputMode="RGBA" if image.mode == "RGBA" else "RGB",
        )
    except ImageCms.PyCMSError:
        return image


# THUMBNAILS FOR CONTENT KINDS
################################################################################


@contextmanager
def _thumbnail_errors(path):
    try:
        yield
    except ThumbnailGenerationError:
        raise
    except PDFPageCountError as e:
        # pdf2image puts pdfinfo's whole stderr in the message.
        reason = last_line(str(e)).replace(path, "the file")
        raise ThumbnailGenerationError(reason) from e
    except UnidentifiedImageError as e:
        raise ThumbnailGenerationError("not a recognized image") from e
    except Exception as e:
        raise ThumbnailGenerationError(failure_reason(e, path)) from e


def create_image_from_epub(epubfile, fpath_out, crop=None):
    """
    Generate a thumbnail image from `epubfile` and save it to `fpath_out`.
    Raises ThumbnailGenerationError if thumbnail extraction fails.
    """
    with _thumbnail_errors(epubfile):
        book = ebooklib.epub.read_epub(epubfile)
        # 1. try to get cover image from book metadata (content.opf)
        cover_item = None
        covers = book.get_metadata("http://www.idpf.org/2007/opf", "cover")
        if covers:
            cover_tuple = covers[0]  # ~= (None, {'name':'cover', 'content':'item1'})
            cover_item_id = cover_tuple[1]["content"]
            for item in book.items:
                if item.id == cover_item_id:
                    cover_item = item
        if cover_item:
            image_data = BytesIO(cover_item.get_content())
        else:
            # 2. fallback to get first image in the ePub file
            images = list(book.get_items_of_type(ebooklib.ITEM_IMAGE))
            if not images:
                raise ThumbnailGenerationError("the ePub contains no images")
            # TODO: get largest image of the bunch
            image_data = BytesIO(images[0].get_content())

        # Save image_data to fpath_out
        im = Image.open(image_data)
        im = scale_and_crop_thumbnail(im, crop=crop)
        im.save(fpath_out)


def create_image_from_zip(htmlfile, fpath_out, crop="smart"):
    """
    Create an image from the html5 zip at htmlfile and write result to fpath_out.
    Raises ThumbnailGenerationError if thumbnail extraction fails.
    """
    biggest_name = None
    size = 0
    with _thumbnail_errors(htmlfile):
        with zipfile.ZipFile(htmlfile, "r") as zf:
            # get the biggest (most pixels) image in the zip
            image_exts = ["png", "PNG", "jpeg", "JPEG", "jpg", "JPG"]
            for filename in zf.namelist():
                _, dotext = os.path.splitext(filename)
                ext = dotext[1:]
                if ext in image_exts:
                    with zf.open(filename) as fhandle:
                        image_data = fhandle.read()
                        with BytesIO(image_data) as bhandle:
                            img = Image.open(bhandle)
                            img_size = img.size[0] * img.size[1]
                            if img_size > size:
                                biggest_name = filename
                                size = img_size
            if biggest_name is None:
                raise ThumbnailGenerationError("the zip contains no images")
            with zf.open(biggest_name) as fhandle:
                image_data = fhandle.read()
                with BytesIO(image_data) as bhandle:
                    img = Image.open(bhandle)
                    img = scale_and_crop_thumbnail(img, crop=crop)
                    img.save(fpath_out)


CHROMIUM_BINARY_NAMES = [
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "chrome",
]


def find_chromium_binary():
    """Return a Chromium/Chrome binary path, or None. Honors ``RICECOOKER_CHROMIUM_PATH``, else searches PATH."""
    env_path = os.environ.get("RICECOOKER_CHROMIUM_PATH")
    if env_path:
        return env_path
    for name in CHROMIUM_BINARY_NAMES:
        path = shutil.which(name)
        if path:
            return path
    return None


def create_image_from_zip_screenshot(htmlfile, fpath_out, crop="smart"):
    """Render the html5 zip's entry point in headless Chromium and write a screenshot thumbnail to ``fpath_out``.

    Raises ChromiumUnavailableError if no binary is found (callers fall back), ThumbnailGenerationError on render failure.
    """
    binary = find_chromium_binary()
    if binary is None:
        raise ChromiumUnavailableError("No Chromium/Chrome binary found.")
    with _thumbnail_errors(htmlfile):
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            zipfile.ZipFile(htmlfile, "r") as zf,
        ):
            entry = find_html_entrypoint(zf.namelist())
            if entry is None:
                raise ThumbnailGenerationError("the zip contains no HTML entry point")
            zf.extractall(temp_dir)
            entry_abspath = os.path.join(temp_dir, *entry.split("/"))
            profile_dir = os.path.join(temp_dir, "_chromium_profile")
            shot_path = os.path.join(temp_dir, "shot.png")
            url = pathlib.Path(entry_abspath).as_uri()
            cmd = [
                binary,
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--hide-scrollbars",
                "--force-device-scale-factor=1",
                "--window-size=1600,900",
                "--virtual-time-budget=8000",
                "--user-data-dir={}".format(profile_dir),
                "--screenshot={}".format(shot_path),
                url,
            ]
            subprocess.run(cmd, capture_output=True, timeout=60, check=True)
            if not os.path.exists(shot_path):
                raise ThumbnailGenerationError("Chromium produced no screenshot")
            img = Image.open(shot_path)
            if img.getcolors(1) is not None:
                raise ThumbnailGenerationError("Chromium rendered a blank page")
            img = scale_and_crop_thumbnail(img, crop=crop)
            img.save(fpath_out)


def pdfinfo_pages_unparseable(error):
    # pdf2image 1.17.0 int()s every "Pages" line pdfinfo prints, keeping the last, and
    # raises PDFPageCountError inside `except ValueError`: int()'s ValueError when a line
    # failed to parse, a bare one when none was printed. Poppler before 26.07 prints
    # Info-dict values raw, so a metadata value can print its own "Pages" line.
    return isinstance(error.__context__, ValueError) and bool(error.__context__.args)


def _render_pdf_page(fpath_in, page_number):
    pdfinfo_error = None
    try:
        pages = convert_from_path(
            fpath_in, 500, first_page=page_number, last_page=page_number + 1
        )
        if pages:
            return pages[0]
    except PDFPageCountError as e:
        if not pdfinfo_pages_unparseable(e):
            raise
        pdfinfo_error = e
    writer = PdfWriter()
    try:
        writer.add_page(PdfReader(fpath_in).pages[max(page_number, 1) - 1])
    # pypdf raises assorted exception types on malformed input.
    except Exception as e:
        raise pdfinfo_error or e
    with tempfile.TemporaryDirectory() as tmp_dir:
        page_path = os.path.join(tmp_dir, "page.pdf")
        writer.write(page_path)
        return convert_from_path(page_path, 500)[0]


def create_image_from_pdf_page(fpath_in, fpath_out, page_number=0, crop=None):
    """
    Create an image from the pdf at fpath_in and write result to fpath_out.
    """
    with _thumbnail_errors(fpath_in):
        assert fpath_in.endswith("pdf"), "File must be in pdf format"
        page = _render_pdf_page(fpath_in, page_number)
        # resize
        page = scale_and_crop_thumbnail(page, zoom=10, crop=crop)
        page.save(fpath_out, "PNG")


# TILED THUMBNAILS FOR TOPIC NODES (FOLDERS)
################################################################################


def create_tiled_image(source_images, fpath_out):
    """
    Create a 16:9 tiled image from list of image paths provided in source_images
    and write result to fpath_out.
    """
    try:
        sizes = {1: 1, 4: 2, 9: 3, 16: 4, 25: 5, 36: 6, 49: 7}
        assert len(source_images) in sizes.keys(), (
            "Number of images must be a perfect square <= 49"
        )
        root = sizes[len(source_images)]

        images = list(map(Image.open, source_images))
        new_im = Image.new("RGBA", THUMBNAIL_SIZE)
        offset = (
            int(float(THUMBNAIL_SIZE[0]) / float(root)),
            int(float(THUMBNAIL_SIZE[1]) / float(root)),
        )

        index = 0
        for y_index in range(root):
            for x_index in range(root):
                im = scale_and_crop_thumbnail(images[index], size=offset)
                new_im.paste(im, (int(offset[0] * x_index), int(offset[1] * y_index)))
                index = index + 1
        new_im.save(fpath_out)
    except Exception as e:
        raise ThumbnailGenerationError("Failed due to {}".format(e))


def convert_image(filename, dest_dir=None, size=None, format="PNG"):
    """
    Converts an image to a specified output format. The converted image will have the same
    file basename as filename, but with the extension of the converted format.

    :param filename: Filename of image to covert.
    :param dest_dir: Destination directory for image, if None will save to same directory as filename.
    :param size: Tuple of size of new image, if None, image is not resized.
    :param format: File extension of format to convert to (e.g. PNG, JPG), Defaults to PNG.

    :returns: Path to converted file.
    """

    assert os.path.exists(filename), "Image file not found: {}".format(
        os.path.abspath(filename)
    )

    if not dest_dir:
        dest_dir = os.path.dirname(os.path.abspath(filename))

    dest_filename_base = os.path.basename(filename)
    base, ext = os.path.splitext(dest_filename_base)
    new_filename = base + ".{}".format(format.lower())
    dest_filename = os.path.join(dest_dir, new_filename)

    img = Image.open(filename)

    dest_img = img.convert("RGB")

    # resive image to thumbnail dimensions
    if size:
        dest_img = dest_img.resize(size, Image.LANCZOS)
    dest_img.save(dest_filename)

    return dest_filename


# EXCEPTIONS
################################################################################


class ThumbnailGenerationError(Exception):
    """
    Custom error returned when thumbnail extraction process fails.
    """


class ChromiumUnavailableError(Exception):
    """Raised when no Chromium/Chrome binary is available, so callers can fall back to a non-render thumbnail path."""
