"""Tests aimed at the parts most likely to be wrong (see DECISIONS.md, section 4).

Run:  python -m unittest -v test_decoder.py
"""
import os
import unittest

import decoder as d


# ---------- helpers: build frames byte by byte, exactly as the spec describes ----------

def weight_frame(seq, ts_ms, cells=(1232, 968, 1414, 1085)):
    body = bytes([12, 0x01, seq]) + ts_ms.to_bytes(2, "little")
    body += b"".join(c.to_bytes(2, "little", signed=True) for c in cells)
    return d.SYNC + body + bytes([d.xor_checksum(body)])


def status_frame(seq, ts_ms, faults=0, zeros=(1200, 980, 1410, 1105)):
    body = bytes([13, 0x02, seq]) + ts_ms.to_bytes(2, "little") + bytes([faults])
    body += b"".join(z.to_bytes(2, "little", signed=True) for z in zeros)
    return d.SYNC + body + bytes([d.xor_checksum(body)])


def damage(frame, index, value):
    """Overwrite one byte, keeping the old checksum, so the frame fails its check."""
    b = bytearray(frame)
    b[index] = value
    return bytes(b)


def run(stream):
    frames, problems = d.parse_frames(stream)
    d.add_elapsed_time(frames)
    d.relabel_false_syncs(frames, problems)
    return frames, problems, d.find_gaps(frames, problems)


# ---------- Test 1: resync after corruption (the bug we actually hit) ----------

class TestResync(unittest.TestCase):
    """Why: a damaged frame can contain A5 5A by chance. Our first parser counted that
    one frame twice (D5). A cut-short frame could also be mislabelled (D18)."""

    def test_fake_sync_inside_damaged_frame_counts_once(self):
        f8 = damage(weight_frame(8, 10100), 9, 0xA5)      # bytes 9-10 now read A5 5A ...
        f8 = damage(f8, 10, 0x5A)                          # ... inside the payload
        stream = status_frame(6, 9900) + weight_frame(7, 10000) + f8 + weight_frame(9, 10200)
        frames, problems, gaps = run(stream)
        self.assertEqual([f["seq"] for f in frames], [6, 7, 9])
        self.assertEqual([p["kind"] for p in problems], ["corrupt"])   # once, not twice
        self.assertEqual((gaps[0]["corrupt"], gaps[0]["dropped"]), (1, 0))

    def test_cut_short_frame_is_corrupt_not_dropped(self):
        stream = status_frame(6, 9900) + weight_frame(7, 10000) + weight_frame(8, 10100)[:8] \
            + weight_frame(9, 10200)
        frames, problems, gaps = run(stream)
        self.assertEqual([f["seq"] for f in frames], [6, 7, 9])
        self.assertEqual([p["kind"] for p in problems], ["corrupt"])   # relabelled (D18)
        self.assertEqual((gaps[0]["corrupt"], gaps[0]["dropped"]), (1, 0))


# ---------- Test 2: dropped vs corrupt, and the 255 -> 0 wrap ----------

class TestDropCounting(unittest.TestCase):
    """Why: easy to double count (a corrupt frame also leaves a sequence gap), and easy to
    get the wrap wrong (254 -> 1 is 2 missing, not -253)."""

    def test_true_drop(self):
        stream = status_frame(6, 9900) + weight_frame(7, 10000) + weight_frame(9, 10200)
        _, problems, gaps = run(stream)
        self.assertEqual(problems, [])
        self.assertEqual((gaps[0]["missing"], gaps[0]["corrupt"], gaps[0]["dropped"]), (1, 0, 1))
        self.assertTrue(gaps[0]["time_agrees"])

    def test_sequence_wrap(self):
        stream = status_frame(253, 9900) + weight_frame(254, 10000) + weight_frame(1, 10300)
        _, _, gaps = run(stream)
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]["dropped"], 2)            # 255 and 0 are missing
        self.assertTrue(gaps[0]["time_agrees"])

    def test_normal_wrap_is_not_a_gap(self):
        stream = status_frame(254, 9900) + weight_frame(255, 10000) + weight_frame(0, 10100)
        _, _, gaps = run(stream)
        self.assertEqual(gaps, [])

    def test_time_and_sequence_disagree_is_flagged(self):
        # sequence says nothing missing, but 0.5 s passed
        stream = status_frame(6, 9900) + weight_frame(7, 10000) + weight_frame(8, 10500)
        _, _, gaps = run(stream)
        self.assertEqual(len(gaps), 1)
        self.assertFalse(gaps[0]["time_agrees"])


# ---------- Test 3: kg conversion with status switching ----------

class TestKg(unittest.TestCase):
    """Why: every number in the CSV comes from this, it depends on which status frame is in
    force, and the brief's scale factor is ambiguous (D9). We pin the maths at 0.25 so the
    worked example can be checked exactly, whatever the final scale turns out to be."""

    def setUp(self):
        self.saved = d.SCALE_KG_PER_COUNT
        d.SCALE_KG_PER_COUNT = 0.25

    def tearDown(self):
        d.SCALE_KG_PER_COUNT = self.saved

    def test_worked_example(self):
        stream = status_frame(6, 9900) + weight_frame(7, 10000)
        frames, _ = d.parse_frames(stream)
        d.add_elapsed_time(frames)
        row = d.to_kg(frames)[0]
        self.assertEqual(row["cell_kg"], [8.0, -3.0, 1.0, -5.0])   # brief's per-cell values
        self.assertEqual(row["total_kg"], 1.0)

    def test_new_status_switches_offsets_and_drops_faulted_cell(self):
        stream = (status_frame(6, 9900) + weight_frame(7, 10000)
                  + status_frame(8, 10050, faults=0b0100, zeros=(1204, 980, 1410, 1105))
                  + weight_frame(9, 10100))
        frames, _ = d.parse_frames(stream)
        d.add_elapsed_time(frames)
        before, after = d.to_kg(frames)
        self.assertEqual(before["excluded_cells"], [])
        self.assertEqual(after["excluded_cells"], [3])
        self.assertIsNone(after["cell_kg"][2])
        self.assertEqual(after["cell_kg"][0], 7.0)                 # (1232 - 1204) * 0.25: new offset used
        self.assertEqual(after["total_kg"], 7.0 - 3.0 - 5.0)       # cell 3 left out

    def test_csv_flags_partial_rows_and_rows_after_a_gap(self):
        stream = (status_frame(6, 9900) + weight_frame(7, 10000)
                  + status_frame(8, 10050, faults=0b0100) + weight_frame(11, 10400))   # 9, 10 dropped
        frames, problems, gaps = run(stream)
        flags = d.row_flags(d.to_kg(frames), gaps)
        self.assertEqual(flags[0], "")
        self.assertEqual(flags[1], "partial: cell 3 excluded (fault flag); after gap: 2 dropped 0 corrupt")
        self.assertTrue(all("," not in f for f in flags))          # a flag never splits into two cells

    def test_weight_before_any_status_is_an_error(self):
        frames, _ = d.parse_frames(weight_frame(7, 10000))
        d.add_elapsed_time(frames)
        with self.assertRaises(ValueError):
            d.to_kg(frames)


# ---------- End to end on the real capture ----------

CAPTURE = os.environ.get("CAPTURE", "capture.bin")


@unittest.skipUnless(os.path.exists(CAPTURE), f"{CAPTURE} not found")
class TestRealCapture(unittest.TestCase):
    """Why: locks in the numbers we checked by hand, so a later change can't move them
    without someone noticing."""

    @classmethod
    def setUpClass(cls):
        with open(CAPTURE, "rb") as f:
            data = f.read()
        cls.frames, cls.problems, cls.gaps = run(data)
        cls.rows = d.to_kg(cls.frames)

    def test_counts(self):
        self.assertEqual(len(self.frames), 892)
        self.assertEqual(sum(1 for p in self.problems if p["kind"] == "corrupt"), 3)
        self.assertEqual(sum(g["dropped"] for g in self.gaps), 8)
        self.assertTrue(all(g["time_agrees"] for g in self.gaps))

    def test_time_range_through_wrap(self):
        self.assertEqual(self.frames[0]["t_s"], 0.0)
        self.assertAlmostEqual(self.frames[-1]["t_s"], 90.0)

    def test_unload(self):
        start, end, _ = d.find_unload(self.rows)
        self.assertEqual((start, end), (65.1, 80.1))

    def test_cell3_out_from_fault(self):
        self.assertTrue(all(r["excluded_cells"] == [3] for r in self.rows if r["t_s"] > 55.05))
        self.assertTrue(all(r["excluded_cells"] == [] for r in self.rows if r["t_s"] < 55.0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
