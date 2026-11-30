"""Index and verify HTTP byte-range extraction from 7z SFX archives.

Parses PE overlays and 7z headers using small HTTP Range requests, scans an
LZMA2 folder stream for dictionary-reset boundaries, and computes the minimal
byte range(s) needed to reconstruct a target file (even when the file spans
multiple LZMA2 reset blocks).
"""

from collections.abc import Callable
from dataclasses import dataclass
import lzma
import struct
import urllib.request
import zlib

_SEVENZ_SIGNATURE = b"7z\xbc\xaf\x27\x1c"
_BCJ_SAFETY_MARGIN = 16
_TRAILING_FLUSH_MARGIN = 16
_STREAM_CHUNK_SIZE = 256 * 1024

# 7z coder IDs mapped to declarative filter names understood by umu-protonfixes.
_LZMA2_CODER_ID = b"\x21"
_LZMA1_CODER_ID = b"\x03\x01\x01"
_DELTA_CODER_ID = b"\x03"
_BCJ_CODER_IDS: dict[bytes, str] = {
    b"\x03\x03\x01\x03": "x86",
    b"\x03\x03\x02\x05": "powerpc",
    b"\x03\x03\x04\x01": "ia64",
    b"\x03\x03\x05\x01": "arm",
    b"\x03\x03\x07\x01": "armthumb",
    b"\x03\x03\x08\x05": "sparc",
    b"\x0a": "arm64",
}
_FILTER_NAME_TO_LZMA_ID: dict[str, int] = {
    "lzma2": lzma.FILTER_LZMA2,
    "x86": lzma.FILTER_X86,
    "powerpc": lzma.FILTER_POWERPC,
    "ia64": lzma.FILTER_IA64,
    "arm": lzma.FILTER_ARM,
    "armthumb": lzma.FILTER_ARMTHUMB,
    "sparc": lzma.FILTER_SPARC,
    "delta": lzma.FILTER_DELTA,
}
if hasattr(lzma, "FILTER_ARM64"):
    _FILTER_NAME_TO_LZMA_ID["arm64"] = getattr(lzma, "FILTER_ARM64")


class UnsupportedArchiveError(RuntimeError):
    """Raised when an archive uses features unsupported for range extraction."""


@dataclass(frozen=True)
class CoderSpec:
    coder_id: bytes
    num_in: int
    num_out: int
    properties: bytes


@dataclass
class FolderInfo:
    coders: list[CoderSpec]
    binds: list[tuple[int, int]]
    num_packed: int
    unpack_sizes: list[int]
    crc: int | None = None


@dataclass(frozen=True)
class TargetFileInfo:
    name: str
    folder: FolderInfo
    folder_comp_offset: int
    folder_comp_size: int
    folder_unpack_size: int
    file_uncomp_offset: int
    file_size: int
    file_crc: int | None


@dataclass(frozen=True)
class RangeExtractPlan:
    target_name: str
    ranges: list[dict[str, int]]
    skip_bytes: int
    filters: list[dict[str, str | int]]
    range_data: bytes
    extracted_data: bytes


class _SevenZipReader:
    """Minimal reader for 7z binary header structures."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0

    def u8(self) -> int:
        val = self._data[self._pos]
        self._pos += 1
        return val

    def read(self, length: int) -> bytes:
        val = self._data[self._pos : self._pos + length]
        if len(val) != length:
            raise ValueError("Unexpected end of 7z header")
        self._pos += length
        return val

    def uint64(self) -> int:
        first = self.u8()
        mask = 0x80
        value = 0
        for i in range(8):
            if (first & mask) == 0:
                return value | ((first & (mask - 1)) << (8 * i))
            value |= self.u8() << (8 * i)
            mask >>= 1
        return value

    def bitvector(self, count: int) -> list[bool]:
        all_defined = self.u8()
        if all_defined:
            return [True] * count
        raw = self.read((count + 7) // 8)
        return [bool(raw[i // 8] & (0x80 >> (i % 8))) for i in range(count)]


def _decode_lzma2_dict_size(prop: int) -> int:
    if prop > 40:
        raise UnsupportedArchiveError(f"Invalid LZMA2 dictionary property: {prop}")
    if prop == 40:
        return 0xFFFFFFFF
    return (2 | (prop & 1)) << (prop // 2 + 11)


def _fetch_range(
    url: str,
    headers: dict[str, str],
    start: int,
    end: int,
    timeout: int = 30,
) -> bytes:
    req = urllib.request.Request(
        url, headers={**headers, "Range": f"bytes={start}-{end}"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 206:
            raise RuntimeError(
                f"Expected HTTP 206 for range {start}-{end}, got {resp.status}"
            )
        data = resp.read()
    expected_len = end - start + 1
    if len(data) != expected_len:
        raise RuntimeError(
            f"Short range read: expected {expected_len} bytes, got {len(data)}"
        )
    return data


def _find_7z_base(get_range: Callable[[int, int], bytes]) -> int:
    """Locate the 7z signature offset inside a PE SFX executable (or raw 7z)."""
    head = get_range(0, 4095)
    if head.startswith(_SEVENZ_SIGNATURE):
        return 0
    if head[:2] != b"MZ":
        raise UnsupportedArchiveError("File is neither a 7z archive nor a PE SFX")

    pe_off = struct.unpack_from("<I", head, 0x3C)[0]
    if pe_off + 24 > len(head):
        head = get_range(0, pe_off + 4095)
    if head[pe_off : pe_off + 4] != b"PE\x00\x00":
        raise UnsupportedArchiveError("Invalid PE signature in SFX")

    num_sections = struct.unpack_from("<H", head, pe_off + 6)[0]
    opt_size = struct.unpack_from("<H", head, pe_off + 20)[0]
    sec_off = pe_off + 24 + opt_size
    sec_table_end = sec_off + num_sections * 40
    if sec_table_end > len(head):
        head = get_range(0, sec_table_end - 1)

    overlay_off = 0
    for i in range(num_sections):
        entry_off = sec_off + i * 40
        raw_size, raw_ptr = struct.unpack_from("<II", head, entry_off + 16)
        overlay_off = max(overlay_off, raw_ptr + raw_size)

    probe = get_range(overlay_off, overlay_off + 65535)
    sig_pos = probe.find(_SEVENZ_SIGNATURE)
    if sig_pos == -1:
        raise UnsupportedArchiveError(
            f"7z signature not found near PE overlay offset {overlay_off:#x}"
        )
    return overlay_off + sig_pos


def _parse_streams_info(
    reader: _SevenZipReader,
) -> tuple[int, list[int], list[FolderInfo], list[int], list[int], list[int | None]]:
    pack_pos = 0
    pack_sizes: list[int] = []
    folders: list[FolderInfo] = []
    sub_counts: list[int] = []
    sub_sizes: list[int] = []
    sub_crcs: list[int | None] = []

    while True:
        nid = reader.u8()
        if nid == 0x00:
            break
        if nid == 0x06:  # kPackInfo
            pack_pos = reader.uint64()
            num_pack = reader.uint64()
            while (pnid := reader.u8()) != 0x00:
                if pnid == 0x09:  # kSize
                    pack_sizes = [reader.uint64() for _ in range(num_pack)]
                elif pnid == 0x0A:  # kCRC
                    for defined in reader.bitvector(num_pack):
                        if defined:
                            reader.read(4)
                else:
                    raise UnsupportedArchiveError(f"Unsupported PackInfo id {pnid:#x}")
        elif nid == 0x07:  # kUnpackInfo
            while (unid := reader.u8()) != 0x00:
                if unid == 0x0B:  # kFolder
                    num_folders = reader.uint64()
                    external = reader.u8()
                    if external != 0:
                        raise UnsupportedArchiveError("External folders are unsupported")
                    for _ in range(num_folders):
                        num_coders = reader.uint64()
                        coders: list[CoderSpec] = []
                        total_in = 0
                        total_out = 0
                        for _ in range(num_coders):
                            flags = reader.u8()
                            coder_id = reader.read(flags & 0x0F)
                            if flags & 0x10:
                                num_in = reader.uint64()
                                num_out = reader.uint64()
                            else:
                                num_in = num_out = 1
                            props = (
                                reader.read(reader.uint64()) if (flags & 0x20) else b""
                            )
                            coders.append(CoderSpec(coder_id, num_in, num_out, props))
                            total_in += num_in
                            total_out += num_out
                        num_binds = total_out - 1
                        binds = [
                            (reader.uint64(), reader.uint64()) for _ in range(num_binds)
                        ]
                        num_packed = total_in - num_binds
                        if num_packed > 1:
                            for _ in range(num_packed):
                                reader.uint64()
                        folders.append(FolderInfo(coders, binds, num_packed, []))
                elif unid == 0x0C:  # kCodersUnpackSize
                    for folder in folders:
                        total_out = sum(c.num_out for c in folder.coders)
                        folder.unpack_sizes = [
                            reader.uint64() for _ in range(total_out)
                        ]
                elif unid == 0x0A:  # kCRC
                    for folder, defined in zip(
                        folders, reader.bitvector(len(folders)), strict=True
                    ):
                        if defined:
                            folder.crc = struct.unpack("<I", reader.read(4))[0]
                else:
                    raise UnsupportedArchiveError(
                        f"Unsupported UnpackInfo id {unid:#x}"
                    )
        elif nid == 0x08:  # kSubStreamsInfo
            sub_counts = [1] * len(folders)
            while (snid := reader.u8()) != 0x00:
                if snid == 0x0D:  # kNumUnpackStream
                    sub_counts = [reader.uint64() for _ in range(len(folders))]
                elif snid == 0x09:  # kSize
                    sub_sizes = []
                    for folder, count in zip(folders, sub_counts, strict=True):
                        running = 0
                        for _ in range(count - 1):
                            size = reader.uint64()
                            sub_sizes.append(size)
                            running += size
                        bound_outs = {out_idx for _, out_idx in folder.binds}
                        final_out = next(
                            i
                            for i in range(len(folder.unpack_sizes))
                            if i not in bound_outs
                        )
                        sub_sizes.append(folder.unpack_sizes[final_out] - running)
                elif snid == 0x0A:  # kCRC
                    crc_count = sum(
                        0 if (count == 1 and folder.crc is not None) else count
                        for folder, count in zip(folders, sub_counts, strict=True)
                    )
                    bit_iter = iter(reader.bitvector(crc_count))
                    sub_crcs = []
                    for folder, count in zip(folders, sub_counts, strict=True):
                        if count == 1 and folder.crc is not None:
                            sub_crcs.append(folder.crc)
                        else:
                            for _ in range(count):
                                sub_crcs.append(
                                    struct.unpack("<I", reader.read(4))[0]
                                    if next(bit_iter)
                                    else None
                                )
                else:
                    raise UnsupportedArchiveError(
                        f"Unsupported SubStreamsInfo id {snid:#x}"
                    )
        else:
            raise UnsupportedArchiveError(f"Unsupported StreamsInfo id {nid:#x}")

    if not sub_counts and folders:
        sub_counts = [1] * len(folders)
    if not sub_sizes and folders:
        for folder in folders:
            bound_outs = {out_idx for _, out_idx in folder.binds}
            final_out = next(
                i for i in range(len(folder.unpack_sizes)) if i not in bound_outs
            )
            sub_sizes.append(folder.unpack_sizes[final_out])

    return pack_pos, pack_sizes, folders, sub_counts, sub_sizes, sub_crcs


def _decode_7z_main_header(
    get_range: Callable[[int, int], bytes], base: int
) -> bytes:
    start_hdr = get_range(base, base + 31)
    if start_hdr[:6] != _SEVENZ_SIGNATURE:
        raise UnsupportedArchiveError("Invalid 7z start header signature")
    _, _, _, next_off, next_size, _ = struct.unpack_from("<BBIQQI", start_hdr, 6)
    next_hdr = get_range(base + 32 + next_off, base + 32 + next_off + next_size - 1)

    reader = _SevenZipReader(next_hdr)
    hdr_type = reader.u8()
    if hdr_type == 0x01:  # Unencoded kHeader
        return next_hdr
    if hdr_type != 0x17:  # kEncodedHeader
        raise UnsupportedArchiveError(f"Unexpected 7z header type {hdr_type:#x}")

    epos, esizes, efolders, _, _, _ = _parse_streams_info(reader)
    if len(efolders) != 1 or len(efolders[0].coders) != 1:
        raise UnsupportedArchiveError("Complex encoded 7z headers are unsupported")

    enc_data = get_range(base + 32 + epos, base + 32 + epos + esizes[0] - 1)
    coder = efolders[0].coders[0]
    unpack_size = efolders[0].unpack_sizes[0]
    if coder.coder_id == _LZMA1_CODER_ID:
        alone_hdr = coder.properties + struct.pack("<Q", unpack_size)
        return lzma.decompress(alone_hdr + enc_data, format=lzma.FORMAT_ALONE)
    if coder.coder_id == _LZMA2_CODER_ID:
        dict_size = _decode_lzma2_dict_size(coder.properties[0])
        return lzma.decompress(
            enc_data,
            format=lzma.FORMAT_RAW,
            filters=[{"id": lzma.FILTER_LZMA2, "dict_size": dict_size}],
        )
    raise UnsupportedArchiveError(
        f"Unsupported encoded header coder {coder.coder_id.hex()}"
    )


def _locate_target_in_header(
    main_header: bytes, base: int, target_filename: str
) -> TargetFileInfo:
    reader = _SevenZipReader(main_header)
    if reader.u8() != 0x01:
        raise UnsupportedArchiveError("Decoded 7z main header missing kHeader marker")

    pack_pos = 0
    pack_sizes: list[int] = []
    folders: list[FolderInfo] = []
    sub_counts: list[int] = []
    sub_sizes: list[int] = []
    sub_crcs: list[int | None] = []
    names: list[str] = []
    empty_streams: list[bool] = []

    while (nid := reader.u8()) != 0x00:
        if nid == 0x04:  # kMainStreamsInfo
            pack_pos, pack_sizes, folders, sub_counts, sub_sizes, sub_crcs = (
                _parse_streams_info(reader)
            )
        elif nid == 0x05:  # kFilesInfo
            num_files = reader.uint64()
            empty_streams = [False] * num_files
            while (prop := reader.u8()) != 0x00:
                size = reader.uint64()
                pdata = reader.read(size)
                if prop == 0x11:  # kName
                    if pdata[0] != 0:
                        raise UnsupportedArchiveError("External filenames unsupported")
                    names = pdata[1:].decode("utf-16le").split("\x00")[:-1]
                elif prop == 0x0E:  # kEmptyStream
                    for i in range(num_files):
                        if pdata[i // 8] & (0x80 >> (i % 8)):
                            empty_streams[i] = True
        elif nid == 0x02:  # kArchiveProperties
            while reader.u8() != 0x00:
                reader.read(reader.uint64())
        else:
            raise UnsupportedArchiveError(f"Unsupported MainHeader id {nid:#x}")

    stream_files = [
        name for name, is_empty in zip(names, empty_streams, strict=True) if not is_empty
    ]
    target_lower = target_filename.lower()
    pack_idx = 0
    pack_abs_offset = base + 32 + pack_pos
    stream_idx = 0

    for folder, count in zip(folders, sub_counts, strict=True):
        folder_pack_sizes = pack_sizes[pack_idx : pack_idx + folder.num_packed]
        folder_start = pack_abs_offset
        pack_abs_offset += sum(folder_pack_sizes)
        pack_idx += folder.num_packed

        folder_sub_sizes = sub_sizes[stream_idx : stream_idx + count]
        folder_unpack_size = sum(folder_sub_sizes)
        for local_idx in range(count):
            fname = stream_files[stream_idx + local_idx]
            norm = fname.replace("\\", "/").lower()
            if norm == target_lower or norm.endswith(f"/{target_lower}"):
                if folder.num_packed != 1:
                    raise UnsupportedArchiveError(
                        f"Multi-stream folder (num_packed={folder.num_packed}) "
                        f"for {fname} is unsupported"
                    )
                file_crc = (
                    sub_crcs[stream_idx + local_idx]
                    if stream_idx + local_idx < len(sub_crcs)
                    else None
                )
                return TargetFileInfo(
                    name=fname,
                    folder=folder,
                    folder_comp_offset=folder_start,
                    folder_comp_size=folder_pack_sizes[0],
                    folder_unpack_size=folder_unpack_size,
                    file_uncomp_offset=sum(folder_sub_sizes[:local_idx]),
                    file_size=folder_sub_sizes[local_idx],
                    file_crc=file_crc,
                )
        stream_idx += count

    raise FileNotFoundError(f"Target file '{target_filename}' not found in 7z archive")


def _resolve_folder_coders(folder: FolderInfo) -> tuple[list[CoderSpec], bool]:
    """Return folder coders ordered from outer filter to inner LZMA2 coder.

    Python's ``lzma.FORMAT_RAW`` expects filters ordered from uncompressed
    output side to compressed input side (e.g. ``[BCJ_X86, LZMA2]``).
    """
    if any(c.num_in != 1 or c.num_out != 1 for c in folder.coders):
        raise UnsupportedArchiveError("Complex multi-in/out coders (e.g. BCJ2) unsupported")

    # In 7z binds, (in_idx, out_idx) connects coder out_idx's output into coder in_idx's input.
    bound_in_to_out = {in_idx: out_idx for in_idx, out_idx in folder.binds}
    bound_outs = set(bound_in_to_out.values())
    final_coders = [i for i in range(len(folder.coders)) if i not in bound_outs]
    if len(final_coders) != 1:
        raise UnsupportedArchiveError("Folder does not have a single linear coder chain")

    chain: list[CoderSpec] = []
    cur: int | None = final_coders[0]
    while cur is not None:
        chain.append(folder.coders[cur])
        cur = bound_in_to_out.get(cur)

    if not chain or chain[-1].coder_id != _LZMA2_CODER_ID:
        raise UnsupportedArchiveError(
            f"Innermost coder must be LZMA2, got {[c.coder_id.hex() for c in chain]}"
        )

    has_bcj = False
    for coder in chain[:-1]:
        if coder.coder_id in _BCJ_CODER_IDS:
            has_bcj = True
        elif coder.coder_id != _DELTA_CODER_ID:
            raise UnsupportedArchiveError(
                f"Unsupported filter coder {coder.coder_id.hex()}"
            )
    return chain, has_bcj


def _build_filter_specs(
    chain: list[CoderSpec], start_offset: int
) -> tuple[list[dict[str, str | int]], list[dict[str, int]]]:
    manifest_filters: list[dict[str, str | int]] = []
    lzma_filters: list[dict[str, int]] = []

    for coder in chain:
        if coder.coder_id == _LZMA2_CODER_ID:
            dict_size = _decode_lzma2_dict_size(coder.properties[0])
            manifest_filters.append({"id": "lzma2", "dict_size": dict_size})
            lzma_filters.append({"id": lzma.FILTER_LZMA2, "dict_size": dict_size})
        elif coder.coder_id in _BCJ_CODER_IDS:
            name = _BCJ_CODER_IDS[coder.coder_id]
            if name not in _FILTER_NAME_TO_LZMA_ID:
                raise UnsupportedArchiveError(
                    f"Filter '{name}' not supported by Python lzma"
                )
            manifest_filters.append({"id": name, "start_offset": start_offset})
            lzma_filters.append(
                {"id": _FILTER_NAME_TO_LZMA_ID[name], "start_offset": start_offset}
            )
        elif coder.coder_id == _DELTA_CODER_ID:
            dist = (coder.properties[0] + 1) if coder.properties else 1
            manifest_filters.append({"id": "delta", "dist": dist})
            lzma_filters.append({"id": lzma.FILTER_DELTA, "dist": dist})

    return manifest_filters, lzma_filters


def extract_from_lzma2_slice(
    range_data: bytes,
    lzma_filters: list[dict[str, int]],
    skip_bytes: int,
    file_size: int,
) -> bytes:
    """Decompress a sliced LZMA2 stream (spanning 1..N reset blocks) and extract file."""
    decompressor = lzma.LZMADecompressor(
        format=lzma.FORMAT_RAW, filters=lzma_filters
    )
    # Append LZMA2 end-of-payload marker (0x00) so LZMA2 and any BCJ filter flush cleanly.
    stream = memoryview(range_data + b"\x00")
    pos = 0
    skipped = 0
    output = bytearray()

    while len(output) < file_size:
        if decompressor.needs_input:
            if pos >= len(stream):
                break
            nxt = stream[pos : pos + _STREAM_CHUNK_SIZE]
            pos += len(nxt)
        else:
            nxt = b""

        if skipped < skip_bytes:
            chunk = decompressor.decompress(
                nxt, max_length=min(skip_bytes - skipped, 1024 * 1024)
            )
            skipped += len(chunk)
        else:
            chunk = decompressor.decompress(
                nxt, max_length=min(file_size - len(output), 1024 * 1024)
            )
            output.extend(chunk)

        if decompressor.eof and not chunk:
            break

    return bytes(output)


def _scan_lzma2_folder(
    url: str,
    headers: dict[str, str],
    target: TargetFileInfo,
    has_bcj: bool,
) -> tuple[int, int, int, bytes]:
    """Stream LZMA2 chunk headers to locate the minimal reset-aligned byte range.

    Handles files spanning any number of LZMA2 dictionary-reset blocks by
    collecting all contiguous compressed chunks from the last safe dictionary
    reset before ``file_uncomp_offset`` through the chunk that completes
    ``file_uncomp_offset + file_size`` (plus a small BCJ flush margin).
    """
    folder_start = target.folder_comp_offset
    folder_end = folder_start + target.folder_comp_size - 1
    req = urllib.request.Request(
        url, headers={**headers, "Range": f"bytes={folder_start}-{folder_end}"}
    )

    u_start = target.file_uncomp_offset
    u_end = u_start + target.file_size
    trailing_margin = _TRAILING_FLUSH_MARGIN if has_bcj else 0
    need_uncomp_end = min(u_end + trailing_margin, target.folder_unpack_size)
    bcj_lead_margin = _BCJ_SAFETY_MARGIN if has_bcj else 0

    buf = bytearray()
    comp_pos = 0
    uncomp_pos = 0
    chosen_reset: tuple[int, int] | None = None
    saved_chunks = bytearray()

    with urllib.request.urlopen(req, timeout=120) as resp:
        if resp.status != 206:
            raise RuntimeError(
                f"Expected HTTP 206 streaming folder, got {resp.status}"
            )

        def fill(needed: int) -> bool:
            while len(buf) < needed:
                data = resp.read(_STREAM_CHUNK_SIZE)
                if not data:
                    return False
                buf.extend(data)
            return True

        while uncomp_pos < need_uncomp_end:
            if not fill(1):
                raise RuntimeError("Unexpected EOF while scanning LZMA2 stream")
            ctrl = buf[0]
            if ctrl == 0x00:
                break
            if ctrl in (0x01, 0x02):
                if not fill(3):
                    raise RuntimeError("Truncated LZMA2 uncompressed chunk header")
                uc_size = struct.unpack_from(">H", buf, 1)[0] + 1
                total_len = 3 + uc_size
                is_dict_reset = ctrl == 0x01
            elif ctrl >= 0x80:
                reset_mode = (ctrl >> 5) & 0x03
                hdr_len = 6 if reset_mode >= 2 else 5
                if not fill(hdr_len):
                    raise RuntimeError("Truncated LZMA2 compressed chunk header")
                uc_size = (
                    ((ctrl & 0x1F) << 16) | struct.unpack_from(">H", buf, 1)[0]
                ) + 1
                comp_size = struct.unpack_from(">H", buf, 3)[0] + 1
                total_len = hdr_len + comp_size
                is_dict_reset = reset_mode == 3
            else:
                raise UnsupportedArchiveError(
                    f"Invalid LZMA2 control byte {ctrl:#x} at offset {comp_pos}"
                )

            if is_dict_reset and uncomp_pos <= u_start:
                # Only advance the starting reset if it leaves enough lead-in bytes
                # for a BCJ filter to resynchronize before the target file starts.
                if chosen_reset is None or (u_start - uncomp_pos) >= bcj_lead_margin:
                    chosen_reset = (comp_pos, uncomp_pos)
                    saved_chunks.clear()

            if not fill(total_len):
                raise RuntimeError("Truncated LZMA2 chunk payload")
            raw_chunk = bytes(buf[:total_len])
            del buf[:total_len]

            if chosen_reset is not None:
                saved_chunks.extend(raw_chunk)

            comp_pos += total_len
            uncomp_pos += uc_size

    if chosen_reset is None:
        raise UnsupportedArchiveError("No LZMA2 dictionary-reset chunk found in folder")

    reset_comp, reset_uncomp = chosen_reset
    abs_start = folder_start + reset_comp
    abs_end = folder_start + comp_pos - 1
    return abs_start, abs_end, reset_uncomp, bytes(saved_chunks)


def index_7z_sfx_file(
    url: str,
    headers: dict[str, str],
    target_filename: str,
) -> RangeExtractPlan:
    """Index ``target_filename`` inside a remote 7z SFX archive and verify CRC32."""

    def get_range(start: int, end: int) -> bytes:
        return _fetch_range(url, headers, start, end)

    base = _find_7z_base(get_range)
    main_header = _decode_7z_main_header(get_range, base)
    target = _locate_target_in_header(main_header, base, target_filename)
    chain, has_bcj = _resolve_folder_coders(target.folder)
    abs_start, abs_end, reset_uncomp, range_data = _scan_lzma2_folder(
        url, headers, target, has_bcj
    )

    manifest_filters, lzma_filters = _build_filter_specs(chain, reset_uncomp)
    skip_bytes = target.file_uncomp_offset - reset_uncomp
    extracted = extract_from_lzma2_slice(
        range_data, lzma_filters, skip_bytes, target.file_size
    )

    if len(extracted) != target.file_size:
        raise RuntimeError(
            f"Extracted size mismatch for {target.name}: "
            f"got {len(extracted)}, expected {target.file_size}"
        )
    if target.file_crc is not None:
        actual_crc = zlib.crc32(extracted) & 0xFFFFFFFF
        if actual_crc != target.file_crc:
            raise RuntimeError(
                f"CRC32 mismatch for {target.name}: "
                f"got {actual_crc:#010x}, expected {target.file_crc:#010x}"
            )

    return RangeExtractPlan(
        target_name=target.name,
        ranges=[{"start": abs_start, "end": abs_end}],
        skip_bytes=skip_bytes,
        filters=manifest_filters,
        range_data=range_data,
        extracted_data=extracted,
    )


__all__ = [
    "RangeExtractPlan",
    "UnsupportedArchiveError",
    "extract_from_lzma2_slice",
    "index_7z_sfx_file",
]
