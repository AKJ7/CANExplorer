import json

import can
import pytest

from can_explorer.core.protocols import PROTOCOL_DECODERS, create_protocol_decoder
from can_explorer.core.protocols.bap import (
    BapDecoder,
    BapError,
    BapHeader,
    BapLabels,
    BapReassembler,
    label_skeleton,
    messages,
    summarize,
)

# A 39-byte message (BAP_RE's RDK StatusAll size): a start frame with 4 bytes, then five continuations of 7
PAYLOAD = bytes(range(1, 40))
HEADER = BapHeader(4, 0x07, 0x14)


def frame(data, can_id=0x6DD, timestamp=0.0, extended=False):
    return can.Message(arbitration_id=can_id, data=bytes(data), timestamp=timestamp, is_extended_id=extended)


def long_frames(channel=0, payload=PAYLOAD, can_id=0x6DD, sequences=None):
    start = bytes([0x80 | (channel << 4) | (len(payload) >> 8), len(payload) & 0xFF]) + HEADER.encode() + payload[:4]
    frames = [frame(start, can_id)]
    rest = payload[4:]
    for index in range(0, len(rest), 7):
        sequence = (sequences or {}).get(index // 7, index // 7)
        frames.append(frame(bytes([0xC0 | (channel << 4) | sequence]) + rest[index : index + 7], can_id))
    return frames


def test_header_examples_from_bap_re():
    assert BapHeader.parse(0x41, 0xD4) == BapHeader(4, 0x07, 0x14)  # Status, RDK
    assert BapHeader.parse(0x26, 0x93) == BapHeader(2, 0x1A, 0x13)  # SetGet, Side Assist
    assert BapHeader.parse(0x52, 0x95) == BapHeader(5, 0x0A, 0x15)  # StatusAck, parking
    assert BapHeader.parse(0x1C, 0xC1) == BapHeader(1, 0x33, 0x01)  # Get(All), eCall
    assert BapHeader(4, 0x07, 0x14).encode() == b'\x41\xd4'


def test_single_frame():
    decoder = BapDecoder()
    assert decoder.describe(frame(b'\x41\xd4\x01\x02')) == 'BAP LSG 0x07 · fn 0x14 · op 4: 01 02'
    assert decoder.describe(frame(b'\x1c\xc1')) == 'BAP LSG 0x33 · fn 0x01 · op 1: (no data)'
    assert decoder.describe(frame(b'\x41')) == 'BAP: frame too short for a header'
    assert decoder.describe(can.Message(arbitration_id=0x6DD, data=b'')) is None


def test_long_message():
    reassembler = BapReassembler()
    texts = [reassembler.feed(f) for f in long_frames()]
    assert texts[0][0] == 'BAP start ch 0: LSG 0x07 · fn 0x14 · op 4, 39 B, 4 so far'
    assert texts[1][0] == 'BAP continuation ch 0 #0: 11 of 39 B'
    message = texts[-1][1]
    assert message is not None and message.payload == PAYLOAD and message.frames == 6 and message.channel == 0
    assert texts[-1][0].startswith('BAP LSG 0x07 · fn 0x14 · op 4 [39 B in 6 frames, ch 0]: 01 02')
    assert all(m is None for _, m in texts[:-1])


def test_short_long_message_and_channels():
    reassembler = BapReassembler()
    text, message = reassembler.feed(frame(b'\x80\x03' + HEADER.encode() + b'\xaa\xbb\xcc'))
    assert message.payload == b'\xaa\xbb\xcc' and '[3 B in 1 frames, ch 0]' in text  # Whole in the start frame
    # Two channels interleaved on one identifier
    first, second = long_frames(0, bytes(11)), long_frames(1, bytes([7]) * 11)
    results = [reassembler.feed(f)[1] for f in (first[0], second[0], first[1], second[1])]
    assert results[2].payload == bytes(11) and results[3].payload == bytes([7]) * 11
    assert (results[2].channel, results[3].channel) == (0, 1)


def test_sequence_mismatch_is_shown_not_dropped():
    reassembler = BapReassembler()
    frames = long_frames(sequences={1: 5})
    texts = [reassembler.feed(f) for f in frames]
    assert '(sequence 5, expected 1)' in texts[2][0]
    # The decoder follows the sender's counter, so one wrong counter is two mismatches: the value and the jump back
    assert texts[-1][1].payload == PAYLOAD and texts[-1][1].sequence_errors == 2
    assert '2 sequence mismatch(es)' in texts[-1][0]


def test_continuation_without_start_restart_and_timeout():
    reassembler = BapReassembler(timeout=1.0)
    assert reassembler.feed(frame(b'\xc0\x01'))[0] == 'BAP continuation ch 0 #0 without a start'
    frames = long_frames()
    reassembler.feed(frames[0])
    assert 'dropped' in reassembler.feed(frames[0])[0]  # A new start replaces the unfinished message
    late = frame(frames[1].data, timestamp=5.0)
    reassembler.feed(frame(frames[0].data, timestamp=1.0))
    assert 'timed out' in reassembler.feed(late)[0]
    reassembler.feed(frame(frames[0].data))
    reassembler.reset()
    assert 'without a start' in reassembler.feed(frames[1])[0]


def test_labels_and_ids(tmp_path):
    path = tmp_path / 'bap.json'
    path.write_text(
        json.dumps(
            {
                'version': 1,
                'ids': ['6DD'],
                'opcodes': {'4': 'Status'},
                'lsg': {'07': {'name': 'Tyre pressure', 'functions': {'14': 'Pressures'}}},
            }
        ),
        encoding='utf-8',
    )
    labels = BapLabels.load(path)
    decoder = BapDecoder(labels=labels)
    assert decoder.describe(frame(b'\x41\xd4\x01')) == (
        'BAP Tyre pressure (LSG 0x07) · Pressures (fn 0x14) · Status (op 4): 01'
    )
    assert decoder.describe(frame(b'\x41\xd4\x01', can_id=0x3C0)) is None  # Not a BAP identifier
    assert BapDecoder(ids={0x3C0}, labels=labels).describe(frame(b'\x41\xd4', can_id=0x3C0)) is not None
    for bad, message in (
        ({'version': 2}, 'version'),
        ({'opcodes': {'8': 'x'}}, '0-7'),
        ({'lsg': {'40': {}}}, 'out of range'),
        ({'lsg': {'07': 'RDK'}}, 'must be an object'),
        ({'ids': ['zz']}, 'Invalid identifier'),
    ):
        with pytest.raises(BapError, match=message):
            BapLabels.from_dict(bad)
    with pytest.raises(BapError, match='Cannot read'):
        BapLabels.load(tmp_path / 'missing.json')


def test_summary_and_skeleton():
    labels = BapLabels.from_dict({'lsg': {'07': {'name': 'Tyre pressure'}}})
    traffic = [
        frame(b'\x41\xd4\x01'),
        frame(b'\x11\xd4'),
        *long_frames(),
        frame(b'\x1c\xc1', can_id=0x17333310, extended=True),
    ]
    traffic.append(frame(b'\x00\x01', can_id=0x3C0))  # Not BAP: left out by the identifier filter
    found = list(messages(traffic, {0x6DD, 0x17333310}, labels))
    rows = summarize(found, labels)
    assert [(r['lsg'], r['function'], r['count'], r['opcodes']) for r in rows] == [
        ('07', '14', 3, [1, 4]),
        ('33', '01', 1, [1]),
    ]
    assert rows[0]['name'] == 'Tyre pressure (LSG 0x07) · fn 0x14' and rows[0]['longest'] == 39
    assert rows[1]['ids'] == ['17333310']
    skeleton = label_skeleton(rows, labels)
    assert skeleton['ids'] == ['17333310', '6DD']
    assert skeleton['lsg']['07'] == {'name': 'Tyre pressure', 'functions': {'14': ''}}
    assert BapLabels.from_dict(skeleton).ids == {0x6DD, 0x17333310}  # Loads back


def test_registered():
    assert 'VW BAP' in PROTOCOL_DECODERS and 'VW KW1281' in PROTOCOL_DECODERS
    assert create_protocol_decoder('VW BAP').describe(frame(b'\x41\xd4')).startswith('BAP')
