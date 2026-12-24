"""
Decodes raw F1 25 and 2026 Season Pack UDP datagrams into Python dicts using f1_structs definitions.

Usage:
    from common.f1_decoder.packet_decoder import PacketDecoder

    decoder = PacketDecoder()
    result = decoder.decode(raw_udp_bytes)
    # result["m_packetId"] == 0  (Motion)
    # result["m_carMotionData"][0]["m_worldPositionX"] == 123.4
"""

from struct import error as StructError

from common.f1_decoder.packet_layout import PACKET_LAYOUTS
from common.f1_decoder.packet_layout import PACKET_LAYOUTS_2026
from common.f1_decoder.packet_layout import Segment
from common.f1_decoder.struct_parser import StructParser
from common.f1_structs.event import EVENT_COLLISION_2026
from common.f1_structs.event import EVENT_DETAILS
from common.f1_structs.header import PACKET_HEADER

_FORMATS = {2025: PACKET_LAYOUTS, 2026: PACKET_LAYOUTS_2026}


class PacketDecoder:
    """Decode F1 25 and 2026 Season Pack UDP packets into nested dictionaries."""

    def __init__(self) -> None:
        """Pre-compile StructParsers for all known field dicts."""
        self._header_parser = StructParser(PACKET_HEADER)
        self._parser_cache: dict[int, StructParser] = {}
        # Packet 3 reserves 45 bytes for the header, event code, and padded details union.
        self._packet_sizes = {
            (edition, packet_id): 45 if packet_id == 3 else sum(
                self._get_parser(segment).size * segment.count for segment in layout
            )
            for edition, packet_layouts in _FORMATS.items()
            for packet_id, layout in packet_layouts.items()
        }

    def decode_header(self, data: bytes) -> dict:
        """Decode just the packet header (29 bytes).

        Useful for routing packets by m_packetId without decoding the full body.
        """
        return self._header_parser.unpack(data)

    def decode(self, data: bytes) -> dict:
        """Decode a complete UDP datagram into a Python dict.

        The header fields are merged into the top-level dict.
        Array segments (count > 1) are nested as lists under their segment name.
        Scalar segments with merge=True are flattened into the top-level dict.
        Scalar segments with merge=False are nested under their segment name.

        Args:
            data: Raw UDP datagram bytes.

        Returns:
            Decoded packet as a dict.

        Raises:
            KeyError: The UDP format or the packet ID for that format is unsupported.
            StructError: The datagram length is invalid for its packet type.
        """
        # Peek at packet ID from the header
        header = self._header_parser.unpack(data)
        packet_id = header.get("m_packetId", -1)

        packet_format = header.get("m_packetFormat", 0)
        if packet_format not in _FORMATS:
            raise KeyError(f"Unsupported F1 UDP format {packet_format}")
        layout = _FORMATS.get(packet_format, {}).get(packet_id)
        if layout is None:
            raise KeyError(f"Unsupported {packet_format} UDP packet ID {packet_id}")
        if len(data) != self._packet_sizes[packet_format, packet_id]:
            raise StructError(f"Invalid size for {packet_format} UDP packet {packet_id}: {len(data)}")
        result = {}
        offset = 0

        for segment in layout:
            parser = self._get_parser(segment)
            if segment.count == 1:
                decoded = parser.unpack(data, offset)
                offset += parser.size
                if segment.merge:
                    result.update(decoded)
                else:
                    result[segment.name] = decoded
            else:
                items, offset = parser.unpack_array(data, offset, segment.count)
                result[segment.name] = items

        # Event packet details form a union whose layout depends on the event code.
        if packet_id == 3:
            event_code = result.get("m_eventStringCode", "")
            event_fields = EVENT_DETAILS.get(event_code)
            if event_code == "COLL" and packet_format == 2026:
                event_fields = EVENT_COLLISION_2026
            if event_fields:
                event_parser = self._parser_cache.get(id(event_fields))
                if event_parser is None:
                    event_parser = StructParser(event_fields)
                    self._parser_cache[id(event_fields)] = event_parser
                result.update(event_parser.unpack(data, offset))

        return result

    def _get_parser(self, segment: Segment) -> StructParser:
        """Get or create a cached StructParser for a segment's field dict."""
        key = id(segment.fields)
        if key not in self._parser_cache:
            self._parser_cache[key] = StructParser(segment.fields)
        return self._parser_cache[key]
