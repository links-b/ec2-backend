"""Independent Zstandard frames with a row-major little-endian offset table."""
import os
from pathlib import Path

import numpy as np
import zstandard as zstd

from ec2_format import FRAMES, LAYERS, SHARD, TILE, WORLD, name_at
from ec2_snapshot_catalog import FORMAT as FORMAT

BLOCK = 256
SUFFIX = ".zstb"


def pack_name(row, col, layer):
    return f"{row:06d}-{col:06d}.{layer}{SUFFIX}"


def dimension(edge):
    return (edge + BLOCK - 1) // BLOCK


def write_pack(path, cells):
    height, width = cells.shape
    cols = dimension(width)
    offsets = [8 * (dimension(height) * cols + 1)]
    encoder = zstd.ZstdCompressor(level=1, write_checksum=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("wb") as out:
        out.seek(offsets[0])
        for row in range(0, height, BLOCK):
            raw_blocks = [cells[row:row + BLOCK, col:col + BLOCK].tobytes()
                          for col in range(0, width, BLOCK)]
            for frame in encoder.multi_compress_to_buffer(raw_blocks):
                offset = offsets[-1] + out.write(frame)
                offsets.append(offset)
        out.seek(0)
        out.write(np.asarray(offsets, dtype="<u8").tobytes())
        out.flush()
        os.fsync(out.fileno())
    temporary.replace(path)


def pread_exact(fd, size, offset):
    data = os.pread(fd, size, offset)
    if len(data) != size:
        raise ValueError(f"Truncated block file at byte {offset}")
    return data


def read_block(fd, decoder, row, col, dtype, edge=TILE):
    dim = dimension(edge)
    if not 0 <= row < dim or not 0 <= col < dim:
        raise ValueError("Block outside tile")
    index = 8 * (row * dim + col)
    start, end = (int(value) for value in np.frombuffer(pread_exact(fd, 16, index), dtype="<u8"))
    if not 8 * (dim ** 2 + 1) <= start < end <= os.fstat(fd).st_size:
        raise ValueError("Invalid block bounds")
    shape = (min(BLOCK, edge - row * BLOCK), min(BLOCK, edge - col * BLOCK))
    size = shape[0] * shape[1] * dtype.itemsize
    compressed_size = end - start
    # ZSTD_compressBound for a 256×256 block of the supported one/two-byte
    # layers is below the raw size plus 1024, including incompressible blocks.
    if compressed_size > size + 1024:
        raise ValueError("Compressed block exceeds its size limit")
    compressed = pread_exact(fd, compressed_size, start)
    frame = zstd.get_frame_parameters(compressed)
    if frame.content_size not in (size, zstd.CONTENTSIZE_UNKNOWN) or frame.window_size > BLOCK**2 * dtype.itemsize:
        raise ValueError("Invalid Zstandard block header")
    # python-zstandard applies max_output_size only when content size is unknown.
    payload = decoder.decompress(compressed, max_output_size=size, allow_extra_data=False)
    if len(payload) != size:
        raise ValueError("Invalid decoded block size")
    return np.frombuffer(payload, dtype=dtype).reshape(shape)


def read_tile_window(path, dtype, window, target):
    top, left, bottom, right = window
    decoder = zstd.ZstdDecompressor()
    with path.open("rb") as source:
        for row in range(top // BLOCK * BLOCK, bottom, BLOCK):
            for col in range(left // BLOCK * BLOCK, right, BLOCK):
                cells = read_block(source.fileno(), decoder, row // BLOCK, col // BLOCK, dtype)
                y, x = max(top, row), max(left, col)
                end_y, end_x = min(bottom, row + BLOCK), min(right, col + BLOCK)
                target[y - top:end_y - top, x - left:end_x - left] = cells[y - row:end_y - row, x - col:end_x - col]


def read_window(stamp, layer, row, col, height, width, root=FRAMES):
    if layer not in LAYERS or min(row, col) < 0 or min(height, width) <= 0 or max(row + height, col + width) > WORLD:
        raise ValueError("Invalid region or layer")
    folder = Path(root) / name_at(stamp)
    if not (folder / "index.json").is_file():
        raise FileNotFoundError(f"No complete snapshot at {folder}")
    dtype = np.dtype(LAYERS[layer]["dtype"])
    cells = np.empty((height, width), dtype=dtype)
    for r in range(row // TILE * TILE, row + height, TILE):
        for c in range(col // TILE * TILE, col + width, TILE):
            shard = folder / f"y{r // SHARD * SHARD:06d}-x{c // SHARD * SHARD:06d}"
            y, x = max(row, r), max(col, c)
            end_y, end_x = min(row + height, r + TILE), min(col + width, c + TILE)
            read_tile_window(shard / pack_name(r, c, layer), dtype, (y - r, x - c, end_y - r, end_x - c),
                             cells[y - row:end_y - row, x - col:end_x - col])
    return cells


def point_blocks(points):
    groups = {}
    for i, (row, col) in enumerate(points):
        tile_row, y = divmod(row, TILE)
        tile_col, x = divmod(col, TILE)
        block_row, y = divmod(y, BLOCK)
        block_col, x = divmod(x, BLOCK)
        key = (tile_row * TILE, tile_col * TILE, block_row, block_col)
        groups.setdefault(key, []).append((i, y, x))
    return groups


def read_points(folder, groups, count):
    if not (folder / "index.json").is_file():
        raise FileNotFoundError(folder)
    result = [{} for _ in range(count)]
    decoder = zstd.ZstdDecompressor()
    for (row, col, block_row, block_col), points in groups.items():
        shard = folder / f"y{row // SHARD * SHARD:06d}-x{col // SHARD * SHARD:06d}"
        for layer, info in LAYERS.items():
            with (shard / pack_name(row, col, layer)).open("rb") as source:
                values = read_block(source.fileno(), decoder, block_row, block_col, np.dtype(info["dtype"]))
            for i, y, x in points:
                value = int(values[y, x])
                result[i][layer] = None if value == info["nodata"] else value
    return result
