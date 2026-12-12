"""Native xLights .fseq (v1 and v2) sequence reader + xlights_networks.xml importer.

Supports:
- FSEQ v1 (uncompressed)
- FSEQ v2 (uncompressed, zstd, and zlib compressed blocks)
- Sparse channel ranges
- Variable headers (e.g., embedded 'mf' media filename)
"""

from __future__ import annotations

import io
import logging
import os
import struct
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

try:
    import zstandard as zstd
except ImportError:  # pragma: no cover
    zstd = None

logger = logging.getLogger(__name__)


@dataclass
class FseqHeader:
    filepath: str
    major_version: int
    minor_version: int
    data_offset: int
    channel_count: int
    frame_count: int
    step_time_ms: int
    compression_type: int  # 0=none, 1=zstd, 2=zlib
    media_filename: Optional[str] = None

    @property
    def fps(self) -> float:
        return 1000.0 / max(1, self.step_time_ms)

    @property
    def duration_sec(self) -> float:
        return (self.frame_count * self.step_time_ms) / 1000.0


class FseqReader:
    """Fast streaming reader for xLights .fseq files with active block caching."""

    def __init__(self, filepath: str) -> None:
        self.filepath = filepath
        self._fp = open(filepath, "rb")
        self._blocks: List[Tuple[int, int, int]] = []  # (first_frame, file_offset, compressed_len)
        self._sparse_ranges: List[Tuple[int, int]] = []  # (start_ch, count)
        self._stored_frame_size: int = 0
        self._expanded_frame_size: int = 0
        self._zstd_dctx = zstd.ZstdDecompressor() if zstd is not None else None
        self._cached_block_idx: int = -1
        self._cached_block_data: bytes = b""
        self.header = self._parse_header()

    def close(self) -> None:
        if self._fp and not self._fp.closed:
            self._fp.close()

    def __enter__(self) -> "FseqReader":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _parse_header(self) -> FseqHeader:
        self._fp.seek(0)
        base = self._fp.read(28)
        if len(base) < 28 or base[0:4] != b"PSEQ":
            raise ValueError(f"Not a valid FSEQ file: {self.filepath}")

        data_offset, minor, major, hdr_len, ch_count, frame_count, step_ms, _flags = (
            struct.unpack_from("<HBBHIIBB", base, 4)
        )
        if step_ms == 0:
            step_ms = 25

        comp_type = 0
        comp_block_count = 0
        sparse_count = 0
        var_start = 28

        if major >= 2:
            ext = base[20:28] + self._fp.read(4)
            comp_raw, comp_blocks_lo, sparse_count, _flags2, _uid = struct.unpack("<BBBBQ", ext)
            comp_type = comp_raw & 0x0F
            comp_block_count = ((comp_raw & 0xF0) << 4) | comp_blocks_lo

            # In FSEQ v2.x, compression block table ALWAYS starts right after the 32-byte fixed header,
            # followed immediately by the sparse range table; hdr_len points to the variable headers (mf/sp).
            self._fp.seek(32)
            raw_blocks: List[Tuple[int, int]] = []
            for _ in range(comp_block_count):
                entry = self._fp.read(8)
                if len(entry) < 8:
                    break
                first_frame, length = struct.unpack("<II", entry)
                if length > 0:
                    raw_blocks.append((first_frame, length))

            file_cursor = data_offset
            for first_frame, length in raw_blocks:
                self._blocks.append((first_frame, file_cursor, length))
                file_cursor += length

            # Read sparse ranges (immediately following compression block table)
            for _ in range(sparse_count):
                sr = self._fp.read(6)
                if len(sr) < 6:
                    break
                start_ch = sr[0] | (sr[1] << 8) | (sr[2] << 16)
                cnt = sr[3] | (sr[4] << 8) | (sr[5] << 16)
                self._sparse_ranges.append((start_ch, cnt))

            # Variable headers begin at max(current pos, hdr_len)
            var_start = max(self._fp.tell(), hdr_len)
            self._fp.seek(var_start)

        if self._sparse_ranges:
            self._stored_frame_size = sum(cnt for _, cnt in self._sparse_ranges)
            self._expanded_frame_size = max(
                ch_count, max(start_ch + cnt for start_ch, cnt in self._sparse_ranges)
            )
        else:
            self._stored_frame_size = ch_count
            self._expanded_frame_size = ch_count

        # Parse variable headers (between tables and data_offset)
        media_filename = None
        while self._fp.tell() + 4 <= data_offset:
            vh = self._fp.read(4)
            if len(vh) < 4:
                break
            vlen, code = struct.unpack("<H2s", vh)
            if vlen < 4:
                break
            payload = self._fp.read(vlen - 4)
            if code == b"mf":
                media_filename = payload.rstrip(b"\x00").decode("utf-8", errors="ignore")

        return FseqHeader(
            filepath=self.filepath,
            major_version=major,
            minor_version=minor,
            data_offset=data_offset,
            channel_count=self._expanded_frame_size,
            frame_count=frame_count,
            step_time_ms=step_ms,
            compression_type=comp_type,
            media_filename=media_filename,
        )

    def _read_block(self, block_idx: int) -> bytes:
        if block_idx == self._cached_block_idx:
            return self._cached_block_data

        _first_frame, file_offset, comp_len = self._blocks[block_idx]
        self._fp.seek(file_offset)
        compressed = self._fp.read(comp_len)

        if self.header.compression_type == 1:
            if self._zstd_dctx is None:
                raise RuntimeError(
                    "zstandard package is required to play zstd-compressed .fseq v2 files. "
                    "Install with: pip install zstandard"
                )
            # Stream reader handles frames both with and without content size in zstd header
            with self._zstd_dctx.stream_reader(io.BytesIO(compressed)) as reader:
                data = reader.read()
        elif self.header.compression_type == 2:
            data = zlib.decompress(compressed)
        else:
            data = compressed

        self._cached_block_idx = block_idx
        self._cached_block_data = data
        return data

    def _find_block_index(self, frame_idx: int) -> int:
        # Binary search in self._blocks by first_frame
        lo, hi = 0, len(self._blocks) - 1
        ans = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            if self._blocks[mid][0] <= frame_idx:
                ans = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return ans

    def read_frame(self, frame_idx: int) -> bytes:
        """Return full channel bytes for frame_idx (0-based)."""
        if frame_idx < 0:
            frame_idx = 0
        if frame_idx >= self.header.frame_count:
            frame_idx = max(0, self.header.frame_count - 1)

        if self.header.compression_type == 0 or not self._blocks:
            offset = self.header.data_offset + frame_idx * self._stored_frame_size
            self._fp.seek(offset)
            raw = self._fp.read(self._stored_frame_size)
        else:
            bidx = self._find_block_index(frame_idx)
            block_first_frame = self._blocks[bidx][0]
            block_data = self._read_block(bidx)
            rel_frame = frame_idx - block_first_frame
            start = rel_frame * self._stored_frame_size
            end = start + self._stored_frame_size
            raw = block_data[start:end]

        if not self._sparse_ranges:
            return raw

        # Expand sparse frame into full channel array
        full = bytearray(self._expanded_frame_size)
        cursor = 0
        for start_ch, cnt in self._sparse_ranges:
            chunk = raw[cursor : cursor + cnt]
            full[start_ch : start_ch + len(chunk)] = chunk
            cursor += cnt
        return bytes(full)


def inspect_fseq(filepath: str) -> Dict[str, object]:
    """Quickly read .fseq metadata for the Web UI without decoding frames."""
    with FseqReader(filepath) as r:
        h = r.header
        comp_names = {0: "none", 1: "zstd", 2: "zlib"}
        return {
            "filename": os.path.basename(filepath),
            "version": f"{h.major_version}.{h.minor_version}",
            "channels": h.channel_count,
            "frames": h.frame_count,
            "step_time_ms": h.step_time_ms,
            "fps": round(h.fps, 2),
            "duration_sec": round(h.duration_sec, 2),
            "compression": comp_names.get(h.compression_type, str(h.compression_type)),
            "media_filename": h.media_filename,
        }


def parse_xlights_networks_xml(xml_text: str) -> List[Dict[str, object]]:
    """Parse xLights xlights_networks.xml to extract controller IPs, names, and channel starts."""
    root = ET.fromstring(xml_text)
    controllers: List[Dict[str, object]] = []
    running_start = 1

    for elem in root.findall(".//Controller"):
        name = elem.attrib.get("Name", "Controller")
        ip = elem.attrib.get("IP", "")
        channels = 0
        for net in elem.findall("network"):
            try:
                channels += int(net.attrib.get("MaxChannels", "0"))
            except ValueError:
                pass
        if channels <= 0:
            channels = 900
        controllers.append(
            {
                "name": name,
                "ip": ip,
                "fseq_start_channel": running_start,
                "channels": channels,
                "leds": channels // 3,
            }
        )
        running_start += channels

    return controllers
