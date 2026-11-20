import logging
from io import BytesIO
from struct import unpack_from

from PIL import IcoImagePlugin, Image, ImageOps

IMAGE_FORMATS = ("PNG", "JPEG", "GIF", "WEBP", "ICO", "BMP")

logger = logging.getLogger(__name__)


def _check_size(size):
    width, height = size
    if width <= 0 or height <= 0 or width * height > 16 * 1024 * 1024:
        raise ValueError(f"Unsupported external image dimensions: {width}x{height}")


def _check_header(content):
    # GIF disposal buffers and ICO pixels can be allocated inside Image.open().
    if content.startswith((b"GIF87a", b"GIF89a")):
        width, height, flags = unpack_from("<HHB", content, 6)
        _check_size((width, height))
        offset = 13 + ((3 << ((flags & 7) + 1)) if flags & 128 else 0)
        while offset < len(content):
            marker = content[offset]
            offset += 1
            if marker == 0x2C:
                x, y, frame_width, frame_height = unpack_from("<HHHH", content, offset)
                _check_size((max(width, x + frame_width), max(height, y + frame_height)))
                return
            if marker != 0x21:
                break
            label = content[offset]
            offset += 1
            # Reject empty blocks that Pillow's application parser may read past.
            if not content[offset] or (label == 0xFF and (content[offset] != 11 or not content[offset + 12])):
                raise ValueError("Unsupported GIF extension")
            while content[offset]:
                offset += 1 + content[offset]
            offset += 1
        raise ValueError("Unsupported GIF header")
    if content.startswith(b"\0\0\1\0"):
        offset = IcoImagePlugin.IcoFile(BytesIO(content)).entry[0].offset
        with Image.open(BytesIO(content[offset:]), formats=("PNG", "DIB")) as frame:
            _check_size(frame.size)


def encode_image(content, *, output_format=None):
    """Encode the first frame without metadata, or warn and skip an invalid image."""
    try:
        _check_header(content)
        with Image.open(BytesIO(content), formats=IMAGE_FORMATS) as image:
            _check_size(image.size)
            fmt = output_format or {"GIF": "PNG", "ICO": "PNG", "BMP": "PNG", "MPO": "JPEG"}.get(
                image.format, image.format
            )
            pixels = ImageOps.exif_transpose(image).convert("RGB" if fmt == "JPEG" else "RGBA")
            pixels.info.clear()
            encoded = BytesIO()
            pixels.save(encoded, fmt)
        return encoded.getvalue(), "jpg" if fmt == "JPEG" else fmt.lower()
    except Exception as error:
        logger.warning("Skipping unsupported or invalid image (%s)", error)
        return None
