#!/usr/bin/env python3
"""
Generator of test cases for the EP2 (eachunks) memory manager, following the
exact binary and command formats found in ./testes/.

Generated test directory structure:
    <output_dir>/
        image.eachunk      # Binary memory image (little-endian uint32 header + blocks)
        Dump1.txt ...      # Binary dump files for INSERT commands
        comandos.txt       # Sequence of INSERT, REMOVE, INPUT, DEFRAG commands
        README.txt         # Human-readable summary of parameters and stats (optional)
        resposta.eachunk   # Reference output image (optional, via --generate-answer)
"""

from __future__ import annotations

import argparse
import bisect
import heapq
import math
import os
import random
import re
import string
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

UINT32_MAX = 0xFFFFFFFF
LINE_BUFFER_SAFE_MAX = 400  # C code uses LINE_BUFFER = 512

SIZE_UNITS = {
    "": 1,
    "B": 1,
    "KB": 1_000,
    "MB": 1_000_000,
    "GB": 1_000_000_000,
    "KIB": 1024,
    "MIB": 1024**2,
    "GIB": 1024**3,
    "K": 1_000,
    "M": 1_000_000,
    "G": 1_000_000_000,
}

SAMPLE_WORDS = [
    "eachunks", "memoria", "bloco", "dados", "teste", "so", "ep2", "chunk",
    "bestfit", "defrag", "offset", "buffer", "payload", "alpha", "beta",
    "gamma", "delta", "omega", "foi", "input", "write", "check", "ok",
    "sistema", "operacional", "segmento", "compactacao", "alocacao",
]


def parse_size(value: str) -> int:
    """Parse a byte size string like '1KB', '100KB', '1MB', '512KiB', or '4096'."""
    text = value.strip()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([a-zA-Z]*)", text)
    if not match:
        raise argparse.ArgumentTypeError(
            f"Invalid size '{value}'. Examples: 1000, 1KB, 100KB, 1MB, 10MiB"
        )
    num_str, unit_str = match.groups()
    unit_key = unit_str.upper()
    if unit_key not in SIZE_UNITS:
        raise argparse.ArgumentTypeError(
            f"Unknown size unit '{unit_str}'. Supported: B, KB, MB, GB, KiB, MiB, GiB"
        )
    size_bytes = int(round(float(num_str) * SIZE_UNITS[unit_key]))
    if size_bytes < 1 or size_bytes > UINT32_MAX:
        raise argparse.ArgumentTypeError(
            f"Size must be between 1 and {UINT32_MAX} bytes (got {size_bytes})."
        )
    return size_bytes


def format_size_label(size_bytes: int) -> str:
    """Create a clean label like '1KB', '100KB', '1MB', or '2500B'."""
    for suffix, factor in (("GB", 1_000_000_000), ("MB", 1_000_000), ("KB", 1_000)):
        if size_bytes >= factor and size_bytes % factor == 0:
            return f"{size_bytes // factor}{suffix}"
    for suffix, factor in (("GiB", 1024**3), ("MiB", 1024**2), ("KiB", 1024)):
        if size_bytes >= factor and size_bytes % factor == 0:
            return f"{size_bytes // factor}{suffix}"
    return f"{size_bytes}B"


def random_payload(rng: random.Random, length: int) -> bytes:
    """Generate random binary bytes whose last byte is non-zero (when length > 0)."""
    if length <= 0:
        return b""
    data = rng.randbytes(length)
    if data[-1] == 0:
        data = data[:-1] + bytes([rng.randint(1, 255)])
    return data


def random_input_text(rng: random.Random, target_len: int) -> str:
    """Generate printable ASCII text of exact length target_len without CR/LF/NUL."""
    if target_len <= 0:
        return ""
    if target_len <= 3:
        alphabet = string.ascii_letters + string.digits
        return "".join(rng.choice(alphabet) for _ in range(target_len))

    parts: List[str] = []
    curr_len = 0
    while curr_len < target_len:
        word = rng.choice(SAMPLE_WORDS)
        sep = " " if parts else ""
        addition = sep + word
        if curr_len + len(addition) <= target_len:
            parts.append(addition)
            curr_len += len(addition)
        else:
            rem = target_len - curr_len
            if parts and rem > 1:
                parts.append(" " + word[: rem - 1])
            else:
                alphabet = string.ascii_letters + string.digits
                parts.append("".join(rng.choice(alphabet) for _ in range(rem)))
            curr_len = target_len
    result = "".join(parts)
    # Avoid leading/trailing space so sscanf/line trimming behaves cleanly
    if result[0] == " ":
        result = "A" + result[1:]
    if result[-1] == " ":
        result = result[:-1] + "!"
    return result


@dataclass
class SimBlock:
    end: int
    bid: int
    tamanho_total: int
    tamanho_conteudo: int
    conteudo: Optional[bytearray] = None


@dataclass
class DumpSpec:
    filename: str
    tamanho_total: int
    tamanho_conteudo: int
    conteudo: Optional[bytes] = None


class MemorySimulator:
    """
    Exact Best-Fit + lowest-free-ID + compaction simulator matching eachunksMinimal.c.
    When track_content=False, only metadata is tracked (fast & low memory).
    When track_content=True, full block payloads are also maintained so
    resposta.eachunk can be emitted directly.
    """

    def __init__(self, tamanho_mem: int, track_content: bool = False) -> None:
        self.tamanho_mem = tamanho_mem
        self.track_content = track_content
        self.mem_livre = tamanho_mem
        self.blocks: Dict[int, SimBlock] = {}
        self.active_ids: List[int] = []
        self._id_pos: Dict[int, int] = {}

        # Sorted lists for fast coalescing and Best-Fit search
        self.free_by_end: List[Tuple[int, int]] = []    # (end, size)
        self.free_by_size: List[Tuple[int, int]] = []   # (size, end)

        # Min-heap of reusable IDs + high-water mark
        self._free_ids: List[int] = []
        self._next_id: int = 1
        self.max_blocos: int = 0

        # Telemetry
        self.explicit_defrags = 0
        self.compulsory_defrags = 0
        self.effective_inserts = 0
        self.failed_inserts = 0
        self.effective_removes = 0
        self.noop_removes = 0
        self.effective_inputs = 0
        self.noop_inputs = 0

    def load_initial_blocks(self, blocks: List[SimBlock]) -> None:
        """Initialize memory state from address-sorted non-overlapping blocks."""
        maior_id = max((b.bid for b in blocks), default=0)
        self.max_blocos = (self.tamanho_mem // 4) + 16 + maior_id

        used_ids = set()
        expected_end = 0
        for b in blocks:
            if b.end > expected_end:
                self._add_free(expected_end, b.end - expected_end)
            self.blocks[b.bid] = b
            self._id_pos[b.bid] = len(self.active_ids)
            self.active_ids.append(b.bid)
            used_ids.add(b.bid)
            self.mem_livre -= b.tamanho_total
            expected_end = b.end + b.tamanho_total

        if expected_end < self.tamanho_mem:
            self._add_free(expected_end, self.tamanho_mem - expected_end)

        self._next_id = maior_id + 1
        self._free_ids = [i for i in range(1, maior_id + 1) if i not in used_ids]
        heapq.heapify(self._free_ids)

    def _add_free(self, end: int, size: int) -> None:
        if size <= 0:
            return
        bisect.insort(self.free_by_end, (end, size))
        bisect.insort(self.free_by_size, (size, end))

    def _remove_free(self, end: int, size: int) -> None:
        idx_e = bisect.bisect_left(self.free_by_end, (end, size))
        self.free_by_end.pop(idx_e)
        idx_s = bisect.bisect_left(self.free_by_size, (size, end))
        self.free_by_size.pop(idx_s)

    def _peek_lowest_free_id(self) -> int:
        if self._free_ids:
            cand = self._free_ids[0]
        else:
            cand = self._next_id
        if cand >= self.max_blocos:
            return -1
        return cand

    def _pop_lowest_free_id(self) -> int:
        if self._free_ids:
            cand = self._free_ids[0]
            if cand >= self.max_blocos:
                return -1
            return heapq.heappop(self._free_ids)
        if self._next_id >= self.max_blocos:
            return -1
        cand = self._next_id
        self._next_id += 1
        return cand

    def _find_best_fit(self, size: int) -> Optional[Tuple[int, int]]:
        idx = bisect.bisect_left(self.free_by_size, (size, -1))
        if idx < len(self.free_by_size):
            fsize, fend = self.free_by_size[idx]
            return (fend, fsize)
        return None

    def defrag(self, compulsory: bool = False) -> None:
        ordered = sorted(self.blocks.values(), key=lambda b: b.end)
        pos = 0
        for b in ordered:
            b.end = pos
            pos += b.tamanho_total
        self.free_by_end.clear()
        self.free_by_size.clear()
        if pos < self.tamanho_mem:
            self._add_free(pos, self.tamanho_mem - pos)
        if compulsory:
            self.compulsory_defrags += 1
        else:
            self.explicit_defrags += 1

    def insert_dump(self, dump: DumpSpec) -> bool:
        if dump.tamanho_total == 0 or self.mem_livre < dump.tamanho_total:
            self.failed_inserts += 1
            return False
        if self._peek_lowest_free_id() == -1:
            self.failed_inserts += 1
            return False

        hole = self._find_best_fit(dump.tamanho_total)
        if hole is None:
            self.defrag(compulsory=True)
            hole = self._find_best_fit(dump.tamanho_total)
        if hole is None:
            self.failed_inserts += 1
            return False

        bid = self._pop_lowest_free_id()
        fend, fsize = hole
        self._remove_free(fend, fsize)
        if fsize > dump.tamanho_total:
            self._add_free(fend + dump.tamanho_total, fsize - dump.tamanho_total)

        payload = bytearray(dump.conteudo) if (self.track_content and dump.conteudo is not None) else None
        blk = SimBlock(
            end=fend,
            bid=bid,
            tamanho_total=dump.tamanho_total,
            tamanho_conteudo=dump.tamanho_conteudo,
            conteudo=payload,
        )
        self.blocks[bid] = blk
        self._id_pos[bid] = len(self.active_ids)
        self.active_ids.append(bid)
        self.mem_livre -= dump.tamanho_total
        self.effective_inserts += 1
        return True

    def remove_block(self, bid: int) -> bool:
        blk = self.blocks.pop(bid, None)
        if blk is None:
            self.noop_removes += 1
            return False

        # O(1) swap-remove from active_ids
        pos = self._id_pos.pop(bid)
        last_id = self.active_ids.pop()
        if pos < len(self.active_ids):
            self.active_ids[pos] = last_id
            self._id_pos[last_id] = pos

        heapq.heappush(self._free_ids, bid)
        self.mem_livre += blk.tamanho_total

        ini = blk.end
        tam = blk.tamanho_total

        # Coalesce with immediate left and right free blocks
        idx = bisect.bisect_left(self.free_by_end, (blk.end, 0))
        to_remove: List[Tuple[int, int]] = []
        if idx > 0:
            lend, lsize = self.free_by_end[idx - 1]
            if lend + lsize == blk.end:
                ini = lend
                tam += lsize
                to_remove.append((lend, lsize))
        if idx < len(self.free_by_end):
            rend, rsize = self.free_by_end[idx]
            if rend == blk.end + blk.tamanho_total:
                tam += rsize
                to_remove.append((rend, rsize))

        for fend, fsize in to_remove:
            self._remove_free(fend, fsize)
        self._add_free(ini, tam)
        self.effective_removes += 1
        return True

    def exec_input(self, bid: int, offset: int, text: str) -> bool:
        blk = self.blocks.get(bid)
        if blk is None:
            self.noop_inputs += 1
            return False
        raw = text.encode("ascii")
        length = len(raw)
        if length == 0 or offset < 0 or offset + length > blk.tamanho_total:
            self.noop_inputs += 1
            return False

        end_pos = offset + length
        if self.track_content:
            if blk.conteudo is None:
                blk.conteudo = bytearray()
            if end_pos > len(blk.conteudo):
                blk.conteudo.extend(b"\x00" * (end_pos - len(blk.conteudo)))
            blk.conteudo[offset:end_pos] = raw
        if end_pos > blk.tamanho_conteudo:
            blk.tamanho_conteudo = end_pos
        self.effective_inputs += 1
        return True

    def pick_random_active_id(self, rng: random.Random) -> Optional[int]:
        if not self.active_ids:
            return None
        return self.active_ids[rng.randrange(len(self.active_ids))]

    def pick_nonexistent_id(self, rng: random.Random) -> int:
        if self._free_ids and rng.random() < 0.6:
            return self._free_ids[rng.randrange(len(self._free_ids))]
        return self._next_id + rng.randint(1, 10)

    def write_image(self, path: Path) -> None:
        """Write current memory state to an .eachunk binary file."""
        if not self.track_content:
            raise RuntimeError("Cannot write answer image when track_content=False.")
        ordered = sorted(self.blocks.values(), key=lambda b: b.end)
        with open(path, "wb") as f:
            f.write(struct.pack("<I", self.tamanho_mem))
            for b in ordered:
                content = b.conteudo if b.conteudo is not None else bytearray()
                tcont = b.tamanho_conteudo
                while tcont > 0 and content[tcont - 1] == 0:
                    tcont -= 1
                f.write(struct.pack("<IIII", b.end, b.bid, b.tamanho_total, tcont))
                if tcont > 0:
                    f.write(content[:tcont])


def resolve_auto_block_bounds(
    mem_size: int,
    occupancy: float,
    initial_blocks: Optional[int],
    block_min: Optional[int],
    block_max: Optional[int],
) -> Tuple[int, int, Optional[int]]:
    """Choose sensible block size bounds scaled to mem_size and target count."""
    target_used = int(mem_size * occupancy)
    if target_used == 0 or (initial_blocks is not None and initial_blocks == 0):
        return (1, 1, 0)

    if initial_blocks is not None:
        avg = max(1, target_used // max(1, initial_blocks))
        bmin = block_min if block_min is not None else max(1, min(avg, max(4, avg // 4)))
        bmax = block_max if block_max is not None else max(bmin, min(mem_size, max(avg * 2, bmin)))
        bmin = max(1, min(bmin, mem_size))
        bmax = max(bmin, min(bmax, mem_size))
        return (bmin, bmax, initial_blocks)

    # Auto block sizing mimicking testes/teste_1KB, teste_100KB, teste_1MB
    default_min = max(4, min(64, mem_size // 100)) if mem_size >= 16 else 1
    if mem_size <= 4_000:
        default_max = max(default_min, mem_size // 12)
    elif mem_size <= 200_000:
        default_max = max(default_min, mem_size // 20)
    else:
        # Keeps large images rich in blocks without creating millions of tiny ones
        target_count = int(min(25_000, max(50, round(math.sqrt(mem_size) * 0.9))))
        avg = max(default_min, target_used // max(1, target_count))
        default_max = max(default_min, min(mem_size // 10, avg * 2))

    bmin = block_min if block_min is not None else default_min
    bmax = block_max if block_max is not None else default_max
    bmin = max(1, min(bmin, mem_size))
    bmax = max(bmin, min(bmax, mem_size))
    return (bmin, bmax, None)


def generate_initial_layout(
    rng: random.Random,
    mem_size: int,
    occupancy: float,
    fragmentation: float,
    block_min: int,
    block_max: int,
    target_blocks: Optional[int],
    content_min_ratio: float,
    content_max_ratio: float,
    keep_content: bool,
    image_path: Path,
) -> Tuple[List[SimBlock], int]:
    """
    Generate initial blocks, write image.eachunk directly to disk, and return
    (blocks_metadata, file_size_bytes).
    """
    target_used = int(mem_size * occupancy)
    sizes: List[int] = []
    used = 0

    if target_blocks == 0 or target_used == 0:
        sizes = []
    elif target_blocks is not None:
        # Generate up to target_blocks respecting mem_size and [block_min, block_max]
        max_possible = min(target_blocks, mem_size // max(1, block_min))
        remaining = min(mem_size, max(target_used, max_possible * block_min))
        for i in range(max_possible):
            left = max_possible - i - 1
            hi = min(block_max, remaining - left * block_min)
            lo = min(block_min, hi)
            if hi < 1:
                break
            if left == 0 and occupancy > 0:
                s = max(lo, min(hi, remaining))
            else:
                ideal = remaining / (left + 1)
                low_pick = max(lo, int(ideal * 0.4))
                high_pick = min(hi, max(low_pick, int(ideal * 1.6)))
                s = rng.randint(low_pick, high_pick)
            sizes.append(s)
            used += s
            remaining -= s
    else:
        while used < target_used:
            rem = target_used - used
            if rem < block_min:
                if not sizes and rem >= 1:
                    sizes.append(rem)
                    used += rem
                break
            hi = min(block_max, rem)
            s = rng.randint(block_min, hi)
            sizes.append(s)
            used += s

    n = len(sizes)
    total_free = mem_size - used
    gaps = [0] * (n + 1)

    if total_free > 0:
        if n == 0 or fragmentation <= 0.0:
            gaps[-1] = total_free
        else:
            spread_free = int(round(total_free * fragmentation))
            tail_free = total_free - spread_free
            # Exponential weights produce a realistic mix of small and large holes
            weights = [rng.expovariate(1.0) for _ in range(n + 1)]
            wsum = sum(weights)
            assigned = 0
            for i in range(n + 1):
                g = int(spread_free * (weights[i] / wsum))
                gaps[i] = g
                assigned += g
            # Distribute rounding remainder randomly
            rem = spread_free - assigned
            if rem > 0:
                gaps[rng.randrange(n + 1)] += rem
            gaps[-1] += tail_free

    # Shuffle unique IDs 1..n (matching teste_1KB, teste_100KB, teste_1MB)
    ids = list(range(1, n + 1))
    rng.shuffle(ids)

    blocks: List[SimBlock] = []
    addr = 0
    file_size = 4

    with open(image_path, "wb") as f:
        f.write(struct.pack("<I", mem_size))
        for i in range(n):
            addr += gaps[i]
            ttot = sizes[i]
            bid = ids[i]
            c_lo = int(math.floor(ttot * content_min_ratio))
            c_hi = int(math.ceil(ttot * content_max_ratio))
            c_lo = max(0, min(c_lo, ttot))
            c_hi = max(c_lo, min(c_hi, ttot))
            tcont = rng.randint(c_lo, c_hi)
            # Match existing testes where non-empty blocks generally carry >=1 byte
            if tcont == 0 and c_hi > 0 and content_min_ratio > 0:
                tcont = 1
            payload = random_payload(rng, tcont)

            f.write(struct.pack("<IIII", addr, bid, ttot, tcont))
            if tcont > 0:
                f.write(payload)
            file_size += 16 + tcont

            blocks.append(
                SimBlock(
                    end=addr,
                    bid=bid,
                    tamanho_total=ttot,
                    tamanho_conteudo=tcont,
                    conteudo=bytearray(payload) if keep_content else None,
                )
            )
            addr += ttot

    return blocks, file_size


def generate_dumps(
    rng: random.Random,
    output_dir: Path,
    mem_size: int,
    num_dumps: int,
    dump_min: Optional[int],
    dump_max: Optional[int],
    content_min_ratio: float,
    content_max_ratio: float,
    keep_content: bool,
) -> List[DumpSpec]:
    """Generate Dump1.txt .. DumpN.txt binary files."""
    if num_dumps <= 0:
        return []

    default_dmin = max(4, min(32, mem_size // 100)) if mem_size >= 16 else 1
    default_dmax = max(default_dmin, min(max(32, mem_size // 8), 65_536))
    dmin = dump_min if dump_min is not None else default_dmin
    dmax = dump_max if dump_max is not None else default_dmax
    dmin = max(1, min(dmin, mem_size))
    dmax = max(dmin, min(dmax, mem_size))

    dumps: List[DumpSpec] = []
    for i in range(1, num_dumps + 1):
        filename = f"Dump{i}.txt"
        if num_dumps == 1 or dmin == dmax:
            ttot = rng.randint(dmin, dmax)
        else:
            # Spread dumps across logarithmic bands from dmin to dmax so we get
            # small, medium, and large dumps for Best-Fit & compulsory defrag.
            frac_lo = (i - 1) / num_dumps
            frac_hi = i / num_dumps
            log_min = math.log(dmin)
            log_max = math.log(dmax)
            band_lo = max(dmin, int(round(math.exp(log_min + frac_lo * (log_max - log_min)))))
            band_hi = min(dmax, max(band_lo, int(round(math.exp(log_min + frac_hi * (log_max - log_min))))))
            ttot = rng.randint(band_lo, band_hi)

        c_lo = max(0, min(ttot, int(math.floor(ttot * content_min_ratio))))
        c_hi = max(c_lo, min(ttot, int(math.ceil(ttot * content_max_ratio))))
        tcont = rng.randint(c_lo, c_hi)
        if tcont == 0 and c_hi > 0 and content_min_ratio > 0:
            tcont = 1
        payload = random_payload(rng, tcont)

        dump_path = output_dir / filename
        with open(dump_path, "wb") as f:
            f.write(struct.pack("<II", ttot, tcont))
            if tcont > 0:
                f.write(payload)

        dumps.append(
            DumpSpec(
                filename=filename,
                tamanho_total=ttot,
                tamanho_conteudo=tcont,
                conteudo=payload if keep_content else None,
            )
        )

    return dumps


def generate_commands(
    rng: random.Random,
    sim: MemorySimulator,
    dumps: List[DumpSpec],
    num_commands: int,
    weights: Tuple[float, float, float, float],
    max_input_len: int,
    invalid_rate: float,
    commands_path: Path,
) -> Dict[str, int]:
    """Generate comandos.txt with weighted randomness across the 4 command types."""
    cmd_names = ["INSERT", "REMOVE", "INPUT", "DEFRAG"]
    counts = {name: 0 for name in cmd_names}
    w_insert, w_remove, w_input, w_defrag = weights

    lines: List[str] = []

    for _ in range(num_commands):
        cmd = rng.choices(cmd_names, weights=weights, k=1)[0]

        # If REMOVE/INPUT was picked while memory is empty, fall back to INSERT
        # when INSERT is enabled and we aren't intentionally emitting an invalid op.
        if cmd in ("REMOVE", "INPUT") and not sim.active_ids:
            if w_insert > 0 and dumps and rng.random() >= invalid_rate:
                cmd = "INSERT"

        if cmd == "INSERT":
            if not dumps:
                # Shouldn't happen because CLI ensures >=1 dump when w_insert > 0
                cmd = "DEFRAG"
            else:
                fitting = [d for d in dumps if d.tamanho_total <= sim.mem_livre]
                if fitting and rng.random() >= invalid_rate:
                    dump = rng.choice(fitting)
                else:
                    dump = rng.choice(dumps)
                sim.insert_dump(dump)
                lines.append(f"INSERT {dump.filename}\n")
                counts["INSERT"] += 1
                continue

        if cmd == "REMOVE":
            if sim.active_ids and rng.random() >= invalid_rate:
                bid = sim.pick_random_active_id(rng)
                assert bid is not None
            else:
                bid = sim.pick_nonexistent_id(rng)
            sim.remove_block(bid)
            lines.append(f"REMOVE {bid}\n")
            counts["REMOVE"] += 1

        elif cmd == "INPUT":
            make_invalid = (not sim.active_ids) or (rng.random() < invalid_rate)
            if not make_invalid:
                bid = sim.pick_random_active_id(rng)
                assert bid is not None
                blk = sim.blocks[bid]
                offset = rng.randrange(blk.tamanho_total)
                avail = blk.tamanho_total - offset
                text_len = rng.randint(1, min(max_input_len, avail))
                text = random_input_text(rng, text_len)
            else:
                if sim.active_ids and rng.random() < 0.7:
                    # Out-of-bounds INPUT on an existing block (like teste_1KB line 8)
                    bid = sim.pick_random_active_id(rng)
                    assert bid is not None
                    blk = sim.blocks[bid]
                    offset = rng.randint(0, blk.tamanho_total)
                    overflow_len = max(1, (blk.tamanho_total - offset) + rng.randint(1, 16))
                    text_len = min(max_input_len, overflow_len)
                    if offset + text_len <= blk.tamanho_total:
                        offset = blk.tamanho_total
                    text = random_input_text(rng, text_len)
                else:
                    bid = sim.pick_nonexistent_id(rng)
                    offset = rng.randint(0, 64)
                    text = random_input_text(rng, rng.randint(1, min(16, max_input_len)))

            sim.exec_input(bid, offset, text)
            lines.append(f"INPUT {bid} {hex(offset)} {text}\n")
            counts["INPUT"] += 1

        elif cmd == "DEFRAG":
            sim.defrag(compulsory=False)
            lines.append("DEFRAG\n")
            counts["DEFRAG"] += 1

    with open(commands_path, "w", encoding="ascii", newline="\n") as f:
        f.writelines(lines)

    return counts


def write_readme(
    readme_path: Path,
    args: argparse.Namespace,
    seed: int,
    mem_size: int,
    initial_blocks_count: int,
    initial_used: int,
    image_file_size: int,
    dumps: List[DumpSpec],
    cmd_counts: Dict[str, int],
    sim: MemorySimulator,
    answer_written: bool,
) -> None:
    """Write a README.txt describing the generated test case."""
    total_defrags = sim.explicit_defrags + sim.compulsory_defrags
    lines = [
        f"Teste gerado automaticamente por createTests.py (seed={seed}).",
        "",
        "Parametros da imagem inicial (image.eachunk):",
        f"  - Tamanho logico da memoria: {mem_size} bytes ({format_size_label(mem_size)})",
        f"  - Tamanho do arquivo image.eachunk: {image_file_size} bytes",
        f"  - Blocos iniciais: {initial_blocks_count} (ocupacao inicial: {initial_used}/{mem_size} bytes = {initial_used / mem_size * 100:.1f}%)",
        f"  - Fragmentacao configurada: {args.fragmentation:.2f}",
        "",
        f"Dumps gerados ({len(dumps)}):",
    ]
    for d in dumps:
        lines.append(
            f"  - {d.filename}: tamanho_total={d.tamanho_total}, tamanho_conteudo={d.tamanho_conteudo}"
        )
    lines.extend([
        "",
        f"Comandos gerados ({args.commands} total):",
        f"  - INSERT: {cmd_counts['INSERT']} (efetivos: {sim.effective_inserts}, ignorados/sem espaco: {sim.failed_inserts})",
        f"  - REMOVE: {cmd_counts['REMOVE']} (efetivos: {sim.effective_removes}, inexistentes: {sim.noop_removes})",
        f"  - INPUT:  {cmd_counts['INPUT']} (efetivos: {sim.effective_inputs}, invalidos/overflow: {sim.noop_inputs})",
        f"  - DEFRAG: {cmd_counts['DEFRAG']} (desfragmentacoes compulsorias adicionais: {sim.compulsory_defrags})",
        "",
    ])

    if total_defrags > 0:
        lines.append(
            f"Observacao: Este teste dispara {total_defrags} desfragmentacao(oes) "
            f"({sim.explicit_defrags} explicita(s), {sim.compulsory_defrags} compulsoria(s))."
        )
    else:
        lines.append(
            "Observacao: Nenhuma desfragmentacao ocorre neste teste; a saida e deterministica seguindo Best Fit."
        )

    if answer_written:
        lines.append(
            "Arquivo 'resposta.eachunk' gerado usando compactacao preservando ordem de enderecos (compativel com eachunksMinimal)."
        )

    with open(readme_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Create randomized EP2 (eachunks) test cases based on the ./testes format.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "-s", "--size",
        type=parse_size,
        default="100KB",
        help="Logical memory image size (e.g. 1KB, 100KB, 1MB, 10MB, 512KiB, 4096).",
    )
    parser.add_argument(
        "-c", "--commands",
        type=int,
        default=50,
        help="Total number of commands to generate in comandos.txt.",
    )
    parser.add_argument(
        "-w", "--weights",
        type=float,
        nargs=4,
        metavar=("INSERT", "REMOVE", "INPUT", "DEFRAG"),
        default=[0.40, 0.25, 0.25, 0.10],
        help="Relative random weights for the 4 command types (INSERT, REMOVE, INPUT, DEFRAG).",
    )
    parser.add_argument(
        "-o", "--output",
        type=Path,
        default=None,
        help="Output directory for the test case (overrides --name; defaults to ./testes/teste_<size>).",
    )
    parser.add_argument(
        "--name",
        type=str,
        default=None,
        help="Test subdirectory name inside ./testes/ when --output is not given.",
    )
    parser.add_argument(
        "--occupancy",
        type=float,
        default=0.5,
        help="Target initial memory occupancy ratio in [0.0, 1.0].",
    )
    parser.add_argument(
        "--initial-blocks",
        type=int,
        default=None,
        help="Target number of initial blocks in image.eachunk (auto-scaled if omitted).",
    )
    parser.add_argument(
        "--block-min",
        type=parse_size,
        default=None,
        help="Minimum tamanho_total of initial blocks (auto-scaled if omitted).",
    )
    parser.add_argument(
        "--block-max",
        type=parse_size,
        default=None,
        help="Maximum tamanho_total of initial blocks (auto-scaled if omitted).",
    )
    parser.add_argument(
        "--fragmentation",
        type=float,
        default=0.7,
        help="Initial free-space fragmentation in [0.0, 1.0] (0=packed, 1=spread across gaps).",
    )
    parser.add_argument(
        "--content-min-ratio",
        type=float,
        default=0.1,
        help="Minimum ratio of tamanho_conteudo / tamanho_total in [0.0, 1.0].",
    )
    parser.add_argument(
        "--content-max-ratio",
        type=float,
        default=1.0,
        help="Maximum ratio of tamanho_conteudo / tamanho_total in [0.0, 1.0].",
    )
    parser.add_argument(
        "-d", "--num-dumps",
        type=int,
        default=3,
        help="Number of Dump<k>.txt files to generate.",
    )
    parser.add_argument(
        "--dump-min",
        type=parse_size,
        default=None,
        help="Minimum tamanho_total for Dump files (auto-scaled if omitted).",
    )
    parser.add_argument(
        "--dump-max",
        type=parse_size,
        default=None,
        help="Maximum tamanho_total for Dump files (auto-scaled if omitted).",
    )
    parser.add_argument(
        "--max-input-len",
        type=int,
        default=48,
        help=f"Maximum text length for INPUT commands (1..{LINE_BUFFER_SAFE_MAX}).",
    )
    parser.add_argument(
        "--invalid-rate",
        type=float,
        default=0.05,
        help="Probability in [0.0, 1.0] of generating edge-case/invalid REMOVE, INPUT, or oversized INSERT commands.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Random seed for reproducible test generation.",
    )
    parser.add_argument(
        "--generate-answer",
        action="store_true",
        help="Also simulate execution and write resposta.eachunk.",
    )
    parser.add_argument(
        "--no-readme",
        action="store_true",
        help="Do not create README.txt in the test directory.",
    )
    return parser


def validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.commands < 0:
        parser.error("--commands must be >= 0.")
    if any(w < 0 for w in args.weights):
        parser.error("--weights values must be >= 0.")
    if args.commands > 0 and sum(args.weights) <= 0:
        parser.error("At least one weight in --weights must be > 0 when --commands > 0.")
    if not (0.0 <= args.occupancy <= 1.0):
        parser.error("--occupancy must be in [0.0, 1.0].")
    if not (0.0 <= args.fragmentation <= 1.0):
        parser.error("--fragmentation must be in [0.0, 1.0].")
    if not (0.0 <= args.content_min_ratio <= args.content_max_ratio <= 1.0):
        parser.error("Require 0.0 <= --content-min-ratio <= --content-max-ratio <= 1.0.")
    if not (0.0 <= args.invalid_rate <= 1.0):
        parser.error("--invalid-rate must be in [0.0, 1.0].")
    if args.initial_blocks is not None and args.initial_blocks < 0:
        parser.error("--initial-blocks must be >= 0.")
    if args.block_min is not None and args.block_max is not None and args.block_min > args.block_max:
        parser.error("--block-min cannot be greater than --block-max.")
    if args.dump_min is not None and args.dump_max is not None and args.dump_min > args.dump_max:
        parser.error("--dump-min cannot be greater than --dump-max.")
    if args.num_dumps < 0:
        parser.error("--num-dumps must be >= 0.")
    if args.commands > 0 and args.weights[0] > 0 and args.num_dumps == 0:
        parser.error("--num-dumps must be >= 1 when INSERT weight > 0.")
    if not (1 <= args.max_input_len <= LINE_BUFFER_SAFE_MAX):
        parser.error(f"--max-input-len must be between 1 and {LINE_BUFFER_SAFE_MAX}.")


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    validate_args(parser, args)

    seed = args.seed if args.seed is not None else random.SystemRandom().randint(0, 2**32 - 1)
    rng = random.Random(seed)

    if args.output is not None:
        output_dir = args.output
    else:
        script_dir = Path(__file__).resolve().parent
        folder_name = args.name if args.name else f"teste_{format_size_label(args.size)}"
        output_dir = script_dir / "testes" / folder_name

    output_dir.mkdir(parents=True, exist_ok=True)

    # Clean stale Dump*.txt files if reusing an existing output directory
    for old_dump in output_dir.glob("Dump*.txt"):
        old_dump.unlink()

    bmin, bmax, target_blocks = resolve_auto_block_bounds(
        mem_size=args.size,
        occupancy=args.occupancy,
        initial_blocks=args.initial_blocks,
        block_min=args.block_min,
        block_max=args.block_max,
    )

    image_path = output_dir / "image.eachunk"
    initial_blocks, image_file_size = generate_initial_layout(
        rng=rng,
        mem_size=args.size,
        occupancy=args.occupancy,
        fragmentation=args.fragmentation,
        block_min=bmin,
        block_max=bmax,
        target_blocks=target_blocks,
        content_min_ratio=args.content_min_ratio,
        content_max_ratio=args.content_max_ratio,
        keep_content=args.generate_answer,
        image_path=image_path,
    )
    initial_used = sum(b.tamanho_total for b in initial_blocks)

    dumps = generate_dumps(
        rng=rng,
        output_dir=output_dir,
        mem_size=args.size,
        num_dumps=args.num_dumps,
        dump_min=args.dump_min,
        dump_max=args.dump_max,
        content_min_ratio=args.content_min_ratio,
        content_max_ratio=args.content_max_ratio,
        keep_content=args.generate_answer,
    )

    sim = MemorySimulator(args.size, track_content=args.generate_answer)
    sim.load_initial_blocks(initial_blocks)

    commands_path = output_dir / "comandos.txt"
    cmd_counts = generate_commands(
        rng=rng,
        sim=sim,
        dumps=dumps,
        num_commands=args.commands,
        weights=tuple(args.weights),
        max_input_len=args.max_input_len,
        invalid_rate=args.invalid_rate,
        commands_path=commands_path,
    )

    if args.generate_answer:
        sim.write_image(output_dir / "resposta.eachunk")

    if not args.no_readme:
        write_readme(
            readme_path=output_dir / "README.txt",
            args=args,
            seed=seed,
            mem_size=args.size,
            initial_blocks_count=len(initial_blocks),
            initial_used=initial_used,
            image_file_size=image_file_size,
            dumps=dumps,
            cmd_counts=cmd_counts,
            sim=sim,
            answer_written=args.generate_answer,
        )

    print(f"Created test in: {output_dir}")
    print(f"  seed           : {seed}")
    print(f"  memory size    : {args.size} bytes ({format_size_label(args.size)})")
    print(f"  image.eachunk  : {image_file_size} bytes, {len(initial_blocks)} initial blocks ({initial_used / args.size * 100:.1f}% occupied)")
    print(f"  dumps          : {len(dumps)} ({', '.join(f'{d.filename}={d.tamanho_total}B' for d in dumps)})")
    print(
        f"  commands ({args.commands:d})  : "
        f"INSERT={cmd_counts['INSERT']} (ok={sim.effective_inserts}), "
        f"REMOVE={cmd_counts['REMOVE']} (ok={sim.effective_removes}), "
        f"INPUT={cmd_counts['INPUT']} (ok={sim.effective_inputs}), "
        f"DEFRAG={cmd_counts['DEFRAG']} (compulsory={sim.compulsory_defrags})"
    )
    if args.generate_answer:
        print(f"  resposta.eachunk: {(output_dir / 'resposta.eachunk').stat().st_size} bytes")

    return 0


if __name__ == "__main__":
    sys.exit(main())
