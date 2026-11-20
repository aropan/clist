import hashlib
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings

from utils.images import encode_image
from utils.requester import REQ, ExternalRequestError, UnsafeURL


def download_avatar(url, resource, *, checksum_header, previous_checksum):
    """Return the stored relative path and checksum after a successful download."""
    origins = resource.get_outbound_origins("avatars")
    checksum = None
    try:
        if checksum_header:
            try:
                headers = REQ.get_safe(url, method="HEAD", allowed_origins=origins).headers
            except UnsafeURL:
                raise
            except ExternalRequestError:
                pass
            else:
                checksum = headers.get(checksum_header)
                if checksum and checksum == previous_checksum:
                    return None

        response = REQ.get_safe(url, allowed_origins=origins)
        if response.status_code != 200:
            return None
        if checksum_header:
            checksum = response.headers.get(checksum_header) or checksum
        encoded = encode_image(response.content)
        if encoded is None:
            return None
        content, ext = encoded
    except ExternalRequestError:
        return None

    folder = re.sub(r"[./]", "_", resource.host)
    digest = hashlib.md5(url.encode()).hexdigest()
    relpath = Path("avatars", folder, digest[:2], digest[2:4], f"{digest[4:]}.{ext}")
    destination = Path(settings.MEDIA_ROOT) / relpath
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as tempdir:
        temporary = Path(tempdir) / "avatar"
        temporary.write_bytes(content)
        temporary.replace(destination)
    return str(relpath), checksum
