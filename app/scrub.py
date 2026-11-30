"""Copies of pictures and videos without the hidden data inside them, for files that are handed to other people (story packages).

Picture makers such as ComfyUI write the prompt and the whole workflow inside their PNG, MP4 and WebM files; cameras and editors add their own details.
Nothing is re-compressed here: the file is taken apart, only what is needed to show it is kept, and the picture and video data stay byte for byte as they were,
so the look, the animation and the sound are unchanged. The kind of file is told from its first bytes, not its name. A file that cannot be taken apart raises
ScrubError, so the caller can leave it out instead of sharing it uncleaned."""
import struct
import zlib


class ScrubError(ValueError):
    """The file could not be cleaned, so it must not be shared."""


def clean(data: bytes) -> bytes:
    """The same picture or video (PNG, JPEG, WebP, GIF, MP4 or WebM) without hidden data."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        work = _png
    elif data.startswith(b"\xff\xd8\xff"):
        work = _jpeg
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        work = _webp
    elif data[:6] in (b"GIF87a", b"GIF89a"):
        work = _gif
    elif data[4:8] == b"ftyp":
        work = _mp4
    elif data[:4] == b"\x1aE\xdf\xa3":
        work = _webm
    else:
        raise ScrubError("not a kind of picture or video that can be cleaned")
    try:
        return work(data)
    except ScrubError:
        raise
    except (IndexError, ValueError, struct.error, RecursionError):
        raise ScrubError("the file is damaged")


def _need(ok) -> None:
    if not ok:
        raise ScrubError("the file is damaged")


# ---------------- which way up a photo is shown (the one camera detail that changes how it looks) ----------------
def _orientation(exif: bytes) -> int:
    """The "orientation" number (2 to 8) in a block of camera details, or 0 when the picture is shown as stored."""
    if exif.startswith(b"Exif\x00\x00"):
        exif = exif[6:]
    try:
        end = {b"II": "<", b"MM": ">"}[exif[:2]]
        at = struct.unpack(end + "I", exif[4:8])[0]
        for i in range(struct.unpack(end + "H", exif[at:at + 2])[0]):
            entry = exif[at + 2 + 12 * i:at + 14 + 12 * i]
            if struct.unpack(end + "H", entry[:2])[0] == 0x0112:
                value = struct.unpack(end + "H", entry[8:10])[0]
                return value if 2 <= value <= 8 else 0
    except (KeyError, struct.error):
        pass
    return 0


def _only_orientation(value: int) -> bytes:
    """A new block of camera details that says which way up the picture goes, and nothing else."""
    return b"II*\x00" + struct.pack("<IHHHIHHI", 8, 1, 0x0112, 3, 1, value, 0, 0)


# ---------------- PNG (also animated) ----------------
# kept: what is needed to show the picture (size, pixels, see-through parts, colour, animation). Everything else, text chunks above all, is dropped.
_PNG_KEEP = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"iCCP", b"cICP", b"mDCv", b"cLLi", b"sBIT", b"bKGD", b"pHYs",
             b"acTL", b"fcTL", b"fdAT"}


def _png_chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def _png(data: bytes) -> bytes:
    out, pos = [data[:8]], 8
    while True:
        _need(pos + 12 <= len(data))
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        kind, end = data[pos + 4:pos + 8], pos + 12 + length
        _need(end <= len(data))
        if kind in _PNG_KEEP:
            out.append(data[pos:end])
        elif kind == b"eXIf" and (turn := _orientation(data[pos + 8:end - 4])):
            out.append(_png_chunk(kind, _only_orientation(turn)))
        if kind == b"IEND":
            return b"".join(out)                  # anything stuck on after the end is left behind
        pos = end


# ---------------- JPEG ----------------
def _jpeg(data: bytes) -> bytes:
    out, pos, turn, head = [], 2, 0, 0
    while pos < len(data):
        _need(data[pos] == 0xFF)
        while data[pos + 1] == 0xFF:
            pos += 1
        mark = data[pos + 1]
        if mark == 0xD9:
            break
        if mark == 0x01 or 0xD0 <= mark <= 0xD7:
            out.append(data[pos:pos + 2])
            pos += 2
            continue
        length = struct.unpack(">H", data[pos + 2:pos + 4])[0]
        end = pos + 2 + length
        _need(length >= 2 and end <= len(data))
        seg, body = data[pos:end], data[pos + 4:end]
        pos = end
        if mark == 0xE0:                          # APP0: only the plain JFIF header, without its little preview picture
            if body.startswith(b"JFIF\x00") and len(body) >= 14:
                out.append(b"\xff\xe0\x00\x10" + body[:12] + b"\x00\x00")
                head = len(out)
        elif mark == 0xE1:                        # APP1: camera details and XMP
            if body.startswith(b"Exif\x00\x00"):
                turn = turn or _orientation(body)
        elif mark == 0xE2:                        # APP2: the colour profile stays; extra pictures and other things go
            if body.startswith(b"ICC_PROFILE\x00"):
                out.append(seg)
        elif mark == 0xEE and body.startswith(b"Adobe"):
            out.append(seg)                       # says how the colours are stored
        elif 0xE0 <= mark <= 0xEF or mark == 0xFE:
            pass                                  # every other APP block and comments
        else:
            out.append(seg)
            if mark == 0xDA:                      # the compressed picture follows, up to the next real marker
                at = pos
                while True:
                    at = data.find(b"\xff", at)
                    if at < 0 or at + 1 >= len(data):
                        at = len(data)
                        break
                    nxt = data[at + 1]
                    if nxt == 0x00 or 0xD0 <= nxt <= 0xD7:
                        at += 2
                    elif nxt == 0xFF:
                        at += 1
                    else:
                        break
                out.append(data[pos:at])
                pos = at
    if turn:
        exif = b"Exif\x00\x00" + _only_orientation(turn)
        out.insert(head, b"\xff\xe1" + struct.pack(">H", len(exif) + 2) + exif)
    return b"\xff\xd8" + b"".join(out) + b"\xff\xd9"          # anything after the end (such as a second, hidden picture) is left behind


# ---------------- WebP (also animated) ----------------
def _riff_chunks(data: bytes, pos: int, end: int):
    while pos + 8 <= end:
        kind, size = data[pos:pos + 4], struct.unpack("<I", data[pos + 4:pos + 8])[0]
        _need(pos + 8 + size <= end)
        yield kind, data[pos + 8:pos + 8 + size]
        pos += 8 + size + (size & 1)


def _riff_chunk(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("<I", len(body)) + body + b"\x00" * (len(body) & 1)


def _webp(data: bytes) -> bytes:
    end = 8 + struct.unpack("<I", data[4:8])[0]
    _need(end <= len(data) + 1)
    out, turn, pictured = [], 0, False
    for kind, body in _riff_chunks(data, 12, min(end, len(data))):
        if kind == b"ANMF":                       # one frame of an animation: its own parts are filtered too
            _need(len(body) >= 16)
            body = body[:16] + b"".join(_riff_chunk(k, b) for k, b in _riff_chunks(body, 16, len(body)) if k in (b"ALPH", b"VP8 ", b"VP8L"))
        if kind in (b"VP8 ", b"VP8L", b"ANMF"):
            pictured = True
        if kind == b"EXIF":
            turn = _orientation(body)
        elif kind in (b"VP8X", b"VP8 ", b"VP8L", b"ALPH", b"ANIM", b"ANMF", b"ICCP"):
            out.append((kind, body))
    _need(pictured)
    if turn:
        out.append((b"EXIF", _only_orientation(turn)))
    for i, (kind, body) in enumerate(out):
        if kind == b"VP8X":                       # its list of what the file holds: no XMP, and camera details only if the line above kept them
            out[i] = (kind, bytes([body[0] & ~0x0C | (0x08 if turn else 0)]) + body[1:])
    new = b"WEBP" + b"".join(_riff_chunk(k, b) for k, b in out)
    return b"RIFF" + struct.pack("<I", len(new)) + new


# ---------------- GIF ----------------
def _gif_blocks(data: bytes, pos: int) -> int:
    """Where a run of data blocks ends (just after its closing zero)."""
    while data[pos]:
        pos += 1 + data[pos]
    return pos + 1


def _gif_table(flags: int) -> int:
    return 3 << ((flags & 7) + 1) if flags & 0x80 else 0


def _gif(data: bytes) -> bytes:
    pos = 13 + _gif_table(data[10])
    out = [data[:pos]]
    while pos < len(data) and data[pos] != 0x3B:
        start = pos
        if data[pos] == 0x2C:                     # a frame
            pos = _gif_blocks(data, pos + 10 + _gif_table(data[pos + 9]) + 1)
            keep = True
        else:
            _need(data[pos] == 0x21)
            label = data[pos + 1]
            pos = _gif_blocks(data, pos + 2)
            keep = label == 0xF9 or (label == 0xFF and data[start + 3:start + 14] in (b"NETSCAPE2.0", b"ANIMEXTS1.0", b"ICCRGBG1012"))   # timing, looping, colour
        _need(pos <= len(data))
        if keep:
            out.append(data[start:pos])
    return b"".join(out) + b"\x3b"


# ---------------- MP4 ----------------
# Hidden data is turned into empty space ("free" boxes filled with zeros) of the same size, so nothing in the file moves: the video's own tables
# point at fixed places.
_MP4_PARTS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf", b"moof", b"traf", b"mvex", b"mfra"}   # boxes with boxes inside
_MP4_HIDDEN = {b"udta", b"meta", b"uuid"}
_MP4_EMPTY = {b"free", b"skip", b"wide"}          # empty space can still hold old data
_MP4_TOP = {b"ftyp", b"moov", b"mdat", b"moof", b"mfra", b"sidx", b"ssix", b"styp", b"prft", b"pdin"} | _MP4_EMPTY
_MP4_DATED = {b"mvhd", b"tkhd", b"mdhd"}          # when the file and its tracks were made


def _mp4_boxes(buf: bytearray, pos: int, end: int, depth: int, seen: set) -> int:
    """Clean the boxes between pos and end; returns where the last whole box ends."""
    _need(depth < 12)
    while pos + 8 <= end:
        size, kind, head = struct.unpack(">I", buf[pos:pos + 4])[0], bytes(buf[pos + 4:pos + 8]), 8
        if size == 1:
            size, head = struct.unpack(">Q", buf[pos + 8:pos + 16])[0], 16
        elif size == 0:
            size = end - pos
        if depth and (size < head or pos + size > end) and not any(buf[pos:end]):
            break                                 # a few zeros of padding inside a box
        _need(head <= size <= end - pos)
        body = pos + head
        if depth == 0:
            seen.add(kind)
        if kind in _MP4_HIDDEN or kind in _MP4_EMPTY or (depth == 0 and kind not in _MP4_TOP):
            buf[pos + 4:pos + 8] = kind if kind in _MP4_EMPTY else b"free"
            buf[body:pos + size] = bytes(size - head)
        elif kind in _MP4_PARTS:
            _mp4_boxes(buf, body, pos + size, depth + 1, seen)
        elif kind in _MP4_DATED:
            n = 16 if buf[body] == 1 else 8
            _need(body + 4 + n <= pos + size)
            buf[body + 4:body + 4 + n] = bytes(n)
        pos += size
    return pos


def _mp4(data: bytes) -> bytes:
    buf, seen = bytearray(data), set()
    done = _mp4_boxes(buf, 0, len(buf), 0, seen)
    _need({b"ftyp", b"moov"} <= seen and len(buf) - done < 8)
    return bytes(buf[:done])


# ---------------- WebM ----------------
# The same idea as MP4: hidden parts become empty space ("Void") of exactly the same size.
_EBML, _SEGMENT, _VOID, _CRC = 0x1A45DFA3, 0x18538067, 0xEC, 0xBF
_SEEKHEAD, _INFO, _TRACKS, _TRACK, _CLUSTER, _CUES, _SEEK, _SEEKID = 0x114D9B74, 0x1549A966, 0x1654AE6B, 0xAE, 0x1F43B675, 0x1C53BB6B, 0x4DBB, 0x53AB
_SEGMENT_KEEP = {_SEEKHEAD, _INFO, _TRACKS, _CLUSTER, _CUES}      # tags (where ComfyUI puts its prompt), attached files, chapters and the rest go
_INFO_KEEP = {0x2AD7B1, 0x4489}                   # the time unit and the length; not the title, the programs used or the date
_TRACK_HIDDEN = {0x536E, 0x258688}                # a track's name and its codec's description
_CLUSTER_PARTS = {0xE7, 0xA3, 0xA0, 0xAB, 0xA7, 0x5854}          # what a cluster holds (needed when its size was never written down)


def _vint(data, pos: int, keep_marker: bool) -> tuple[int, int, bool]:
    """(number, its length in bytes, True when it is the "size not known" mark)."""
    first = data[pos]
    _need(first)
    n = 9 - first.bit_length()
    _need(pos + n <= len(data))
    value = int.from_bytes(data[pos:pos + n], "big")
    if keep_marker:
        return value, n, False
    value -= 1 << (7 * n)
    return value, n, value == (1 << (7 * n)) - 1


def _element(data, pos: int, end: int) -> tuple[int, int, int, bool]:
    """(id, where its content starts, where it ends, whether its size is unknown)."""
    ident, a, _ = _vint(data, pos, True)
    size, b, unknown = _vint(data, pos + a, False)
    body = pos + a + b
    stop = end if unknown else body + size
    _need(body <= stop <= end)
    return ident, body, stop, unknown


def _void(buf: bytearray, pos: int, stop: int) -> None:
    total = stop - pos
    _need(total >= 2)
    if total < 9:
        head = bytes([_VOID, 0x80 | (total - 2)])
    else:
        head = bytes([_VOID, 0x01]) + (total - 9).to_bytes(7, "big")
    buf[pos:stop] = head + bytes(total - len(head))


def _webm_inside(buf: bytearray, pos: int, end: int, hide) -> None:
    """Empty the children of an element that `hide` picks out. Its checksum goes too once something has changed, as it would no longer match."""
    sums, changed = [], False
    while pos < end:
        ident, body, stop, unknown = _element(buf, pos, end)
        _need(not unknown)
        if ident == _CRC:
            sums.append((pos, stop))
        elif ident != _VOID and hide(ident, body, stop):
            _void(buf, pos, stop)
            changed = True
        elif ident == _VOID:
            buf[body:stop] = bytes(stop - body)
        pos = stop
    if changed:
        for a, b in sums:
            _void(buf, a, b)


def _webm(data: bytes) -> bytes:
    buf = bytearray(data)
    _, _, pos, unknown = _element(buf, 0, len(buf))
    _need(not unknown)
    ident, body, end, open_ended = _element(buf, pos, len(buf))
    _need(ident == _SEGMENT)
    seen, pos = set(), body

    def track(ident, body, stop):
        if ident == _TRACK:
            _webm_inside(buf, body, stop, lambda i, *_: i in _TRACK_HIDDEN)
        return False

    def seek(ident, body, stop):          # the file's index must not keep pointing at parts that are now empty
        at = body
        while ident == _SEEK and at < stop:
            i, b, s, _ = _element(buf, at, stop)
            if i == _SEEKID:
                return int.from_bytes(buf[b:s], "big") not in _SEGMENT_KEEP
            at = s
        return False

    top_sums, top_changed, loose = [], False, False
    while pos < end:
        ident, body, stop, unknown = _element(buf, pos, end)
        if unknown:
            _need(ident == _CLUSTER)          # step inside it: its parts then come one by one
            loose = True
            seen.add(ident)
            pos = body
            continue
        if ident == _CRC:
            top_sums.append((pos, stop))
        elif ident == _VOID:
            buf[body:stop] = bytes(stop - body)
        elif loose and ident in _CLUSTER_PARTS:
            pass
        elif ident not in _SEGMENT_KEEP:
            _void(buf, pos, stop)
            top_changed = True
        else:
            seen.add(ident)
            if ident == _INFO:
                _webm_inside(buf, body, stop, lambda i, *_: i not in _INFO_KEEP)
            elif ident == _TRACKS:
                _webm_inside(buf, body, stop, track)
            elif ident == _SEEKHEAD:
                _webm_inside(buf, body, stop, seek)
        pos = stop
    if top_changed:
        for a, b in top_sums:
            _void(buf, a, b)
    _need({_TRACKS, _CLUSTER} <= seen)
    return bytes(buf if open_ended else buf[:end])           # anything after the end is left behind
