from typing import Any, Optional, TypeVar

import Metal

_WritableBuffer = TypeVar("_WritableBuffer", bytearray, memoryview)


def _has_object_references(view: memoryview) -> bool:
    # A cast to bytes can hide the underlying array's object references.
    dtype = getattr(view.obj, "dtype", None)
    if dtype is not None and hasattr(dtype, "hasobject"):
        return dtype.hasobject
    if isinstance(view.obj, bytearray):
        return False
    # Other exporters (e.g. ctypes) use the buffer format code O. Skip field names.
    fmt = memoryview(view.obj).format if view.obj is not None else view.format
    return any("O" in part for part in fmt.split(":")[::2])


def _byte_view(buffer: Any, *, writable: bool = False) -> memoryview:
    view = memoryview(buffer)
    if not view.c_contiguous:
        raise ValueError("Buffer must be C-contiguous")
    if writable and view.readonly:
        raise ValueError("Output buffer must be writable")
    if writable and _has_object_references(view):
        raise ValueError("Output buffer must not contain Python object references")
    return view.cast("B")


def _read_pixels(texture: Any, buffer: Any, *, snapshot: bool) -> memoryview:
    if texture.pixelFormat() not in (Metal.MTLPixelFormatBGRA8Unorm, Metal.MTLPixelFormatRGBA8Unorm):
        raise Exception("Not correct pixel format (expected MTLPixelFormatBGRA8Unorm or MTLPixelFormatRGBA8Unorm)")
    width, height = texture.width(), texture.height()
    row = width * 4
    size = row * height
    if snapshot and buffer is None:
        buffer = bytearray(size)
    view = _byte_view(buffer, writable=True)
    if view.nbytes != size:
        # Preserve the exception type of the 0.2.0 bytes API.
        error = Exception if snapshot else ValueError
        raise error(f"Incorrect buffer size (expected: {size}, actual: {view.nbytes})")
    texture.getBytes_bytesPerRow_bytesPerImage_fromRegion_mipmapLevel_slice_(
        view, row, size, Metal.MTLRegionMake2D(0, 0, width, height), 0, 0
    )
    return view


def create_mtl_texture(device: Any, width: int, height: int, pixel_format: int = Metal.MTLPixelFormatRGBA8Unorm) -> Any:
    """
    Create a Metal texture with the specified parameters.

    Parameters:
    - device (Any): The Metal device.
    - width (int): The width of the texture.
    - height (int): The height of the texture.
    - pixel_format (int): The pixel format of the texture (default: MTLPixelFormatRGBA8Unorm).

    Returns:
    - Any: The created Metal texture.
    """
    texture_descriptor = Metal.MTLTextureDescriptor.texture2DDescriptorWithPixelFormat_width_height_mipmapped_(
        pixel_format, width, height, False
    )

    return device.newTextureWithDescriptor_(texture_descriptor)


def copy_bytes_to_mtl_texture(data: bytes | bytearray | memoryview, texture: Any) -> None:
    """
    Copy packed four-byte pixels from a contiguous buffer to a Metal texture.

    Parameters:
    - data (bytes | bytearray | memoryview): Contiguous pixel data; channel order follows the texture format.
    - texture (Any): The target Metal texture to copy the pixel data into.
    """
    width, height = texture.width(), texture.height()
    view = _byte_view(data)
    expected = width * height * 4
    if view.nbytes < expected:
        raise ValueError(f"Buffer is too small (expected at least: {expected}, actual: {view.nbytes})")
    region = Metal.MTLRegionMake2D(0, 0, width, height)
    bytes_per_row = width * 4

    texture.replaceRegion_mipmapLevel_withBytes_bytesPerRow_(
        region,
        0,  # mipmapLevel
        view,
        bytes_per_row,
    )


def copy_mtl_texture_to_buffer(texture: Any, buffer: _WritableBuffer) -> _WritableBuffer:
    """Read RGBA8/BGRA8 pixels into a writable contiguous buffer and return it.

    Supply exactly width * height * 4 bytes. Wait for GPU writes before reading.
    For a GPU-written MTLStorageModeManaged texture, first encode synchronizeResource_(texture)
    on a blit command encoder and wait for that command buffer to complete.
    """
    _read_pixels(texture, buffer, snapshot=False)
    return buffer


def copy_mtl_texture_to_bytes(texture: Any, buffer: Optional[Any] = None) -> bytes:
    """
    Copy pixel data from a Metal texture to a bytes object.

    Parameters:
    - texture (Any): The source Metal texture to copy pixel data from.
    - buffer (Optional[Any]): Writable staging buffer. If None, a new buffer is created.

    Returns:
    - bytes: An independent immutable copy. Use copy_mtl_texture_to_buffer() to reuse storage without this copy.

    Raises:
    - Exception: If the pixel format of the texture is not MTLPixelFormatBGRA8Unorm or MTLPixelFormatRGBA8Unorm.
    - Exception: If the buffer size differs from width * height * 4 bytes.
    """
    return bytes(_read_pixels(texture, buffer, snapshot=True))
