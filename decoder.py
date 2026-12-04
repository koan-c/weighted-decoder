"""Weigh bar stream decoder.

Done so far: parse frames (D2-D6), unwrap time (D10), count drops (D11),
check gaps for hidden changes (D12), kg conversion (D13), unload (D14), CSV + summary.
"""

import math
import statistics

SYNC = b"\xA5\x5A"
LENGTH_FOR_TYPE = {0x01: 12, 0x02: 13}   # weight, status (see DECISIONS D2)
# D9: the brief's formula says 0.5, its worked example uses 0.25.
# Confirmed by the interviewer (Carl): use 0.5.
SCALE_KG_PER_COUNT = 0.5
FRAME_SIZES = (16, 17)                   # whole frame on the wire: 2 sync + 1 len + 12/13 + 1 checksum


def next_frame_confirms(data, i):
    """D5: a rejected sync at i is a REAL damaged frame only if the next frame's sync
    sits exactly where this frame would end (16 or 17 bytes later), or the file ends there.
    Returns the offset of that next sync / end of file, or None if nothing lines up."""
    for size in FRAME_SIZES:
        j = i + size
        if j == len(data) or data[j : j + 2] == SYNC:
            return j
    return None


def reject(data, i, reason, problems):
    """Record a rejected sync and return where to continue searching from."""
    nxt = next_frame_confirms(data, i)
    if nxt is not None:
        # Real frame, damaged in transit: count it once and skip its insides,
        # so any fake A5 5A buried in it is never looked at.
        problems.append({"offset": i, "kind": "corrupt", "reason": reason,
                         "raw": data[i:nxt]})          # the whole damaged frame
        return nxt
    # Nothing lines up after it, so this A5 5A was probably just data inside
    # another frame. Still reported (never silent), but not counted as a frame.
    problems.append({"offset": i, "kind": "false_sync", "reason": reason,
                     "raw": data[i : i + max(FRAME_SIZES)]})  # a frame's worth of bytes for context
    return i + 1                                    # resync one byte forward (D3)


def xor_checksum(data):
    """XOR every byte together. The module does this over Length..end of Payload."""
    result = 0
    for b in data:
        result ^= b
    return result


def parse_frames(data):
    """Walk the byte stream and return (frames, problems).

    frames   - list of dicts, one per frame that passed every check
    problems - list of dicts, one per rejected frame, with the byte offset and reason
    """
    frames = []
    problems = []
    i = 0

    while True:
        # 1. Find the next sync starting from position i.
        i = data.find(SYNC, i)
        if i == -1:
            break                                   # no more frames in the file

        # 2. Need at least sync(2) + length(1) to read the length.
        if i + 3 > len(data):
            problems.append({"offset": i, "kind": "truncated", "reason": "truncated at end of file",
                             "raw": data[i:]})
            break

        length = data[i + 2]
        frame_type = data[i + 3] if i + 3 < len(data) else None

        # 3. Length must match the type (12 for weight, 13 for status).
        if LENGTH_FOR_TYPE.get(frame_type) != length:
            i = reject(data, i, f"bad length/type ({length}, {frame_type})", problems)
            continue

        # 4. Is the whole frame actually in the file?
        end = i + 3 + length + 1                    # sync+len, body, checksum
        if end > len(data):
            problems.append({"offset": i, "kind": "truncated", "reason": "truncated at end of file",
                             "raw": data[i:]})
            break

        body = data[i + 2 : i + 3 + length]         # Length byte .. end of Payload
        checksum = data[i + 3 + length]

        # 5. Checksum must match.
        if xor_checksum(body) != checksum:
            i = reject(data, i, "checksum mismatch", problems)
            continue

        # 6. Good frame: pull out the header fields.
        seq = data[i + 4]
        timestamp_ms = int.from_bytes(data[i + 5 : i + 7], "little")
        payload = data[i + 7 : i + 3 + length]

        frames.append({
            "offset": i,
            "type": frame_type,
            "seq": seq,
            "timestamp_ms": timestamp_ms,
            "payload": payload,
        })
        i = end                                     # jump past this good frame

    return frames, problems


def add_elapsed_time(frames):
    """D10: undo the module's 16-bit timestamp wrap.

    The module's clock only counts to 65535 ms, then restarts at 0. Whenever a timestamp
    is smaller than the one before it, we assume one wrap happened and add another 65536
    from then on. Adds 't_s' (seconds since the first good frame) to every frame and
    returns the number of wraps found.
    """
    wraps = 0
    previous = None
    first_ms = None
    for f in frames:
        ts = f["timestamp_ms"]
        if previous is not None and ts < previous:
            wraps += 1
        previous = ts
        unwrapped_ms = ts + wraps * 65536
        if first_ms is None:
            first_ms = unwrapped_ms
        f["t_s"] = (unwrapped_ms - first_ms) / 1000
    return wraps


def relabel_false_syncs(frames, problems):
    """D18: a 'false sync' that sits where the sequence says a frame is missing was most
    likely a real frame that arrived damaged or cut short (D5 limits). Relabel it corrupt,
    at most as many as there are missing frames in that gap. Returns how many were relabelled."""
    relabelled = 0
    for a, b in zip(frames, frames[1:]):
        missing = (b["seq"] - a["seq"]) % 256 - 1
        if missing <= 0:
            continue
        inside = [p for p in problems if a["offset"] < p["offset"] < b["offset"]]
        room = missing - sum(1 for p in inside if p["kind"] == "corrupt")
        for p in inside:
            if room <= 0:
                break
            if p["kind"] == "false_sync":
                p["kind"] = "corrupt"
                p["reason"] += " (relabelled from false sync: sits in a sequence gap)"
                room -= 1
                relabelled += 1
    return relabelled


WEIGHT_PERIOD_S = 0.1     # weight frames arrive every 0.1 s
# A status frame's timing isn't in the spec. In this capture the first one sits a full
# 0.1 s before the first weight frame; the others sit halfway (0.05 s). Accept either.
STATUS_STEPS_S = (0.05, 0.1)
TIME_TOLERANCE_S = 0.03   # how far time may wander before we call it a disagreement


def find_gaps(frames, problems):
    """D11: find missing frames between consecutive good frames.

    Count by SEQUENCE (it exists to count frames), cross-check against TIME, and use
    FILE OFFSETS to tell 'arrived damaged' (corrupt frame in between) from 'never arrived'.
    Returns a list of gaps, one dict per place where something is missing or disagrees.
    """
    corrupt_offsets = [p["offset"] for p in problems if p["kind"] == "corrupt"]
    gaps = []

    for a, b in zip(frames, frames[1:]):
        seq_step = (b["seq"] - a["seq"]) % 256      # 255 -> 0 is a step of 1, not -255
        missing = seq_step - 1

        # What time step would we expect if exactly `missing` frames were lost?
        involves_status = a["type"] == 0x02 or b["type"] == 0x02
        last_steps = STATUS_STEPS_S if involves_status else (WEIGHT_PERIOD_S,)
        candidates = [missing * WEIGHT_PERIOD_S + step for step in last_steps]
        actual_dt = b["t_s"] - a["t_s"]
        expected_dt = min(candidates, key=lambda c: abs(actual_dt - c))   # closest allowed step
        time_agrees = abs(actual_dt - expected_dt) <= TIME_TOLERANCE_S

        if missing == 0 and time_agrees:
            continue                                # normal step, nothing to report

        # Corrupt frames sitting in the file between a and b arrived, just damaged.
        corrupt_here = sum(1 for off in corrupt_offsets if a["offset"] < off < b["offset"])
        dropped = missing - corrupt_here

        gaps.append({
            "t_before": a["t_s"], "t_after": b["t_s"],
            "offset_before": a["offset"], "offset_after": b["offset"],
            "seq_before": a["seq"], "seq_after": b["seq"],
            "missing": missing, "corrupt": corrupt_here, "dropped": dropped,
            "expected_dt": expected_dt, "actual_dt": actual_dt,
            "time_agrees": time_agrees and dropped >= 0,
        })
    return gaps


def raw_counts(frame):
    """The four signed 16-bit raw counts in a weight frame, cells 1 to 4 in order."""
    p = frame["payload"]
    return [int.from_bytes(p[2 * c : 2 * c + 2], "little", signed=True) for c in range(4)]


SIGMA_LIMIT = 3          # D12: flag a jump more than 3 sigma from the local trend
HISTORY_STEPS = 20       # how many clean steps before a gap set the local trend
MIN_HISTORY = 5          # fewer than this and we say so instead of guessing


def check_gaps_for_hidden_change(frames, gaps):
    """D12: did something change inside a gap that we couldn't see (e.g. a lost status frame)?

    For each healthy cell, take the last HISTORY_STEPS frame-to-frame steps before the gap.
    Their mean is the local trend (filling, emptying, or flat); their spread is sigma.
    Across a gap of n steps we expect   n * mean   give or take   SIGMA_LIMIT * sigma * sqrt(n).
    Adds 'suspect_cells' (list of (cell, z)) and 'history_note' to each gap.
    """
    weights = [f for f in frames if f["type"] == 0x01]
    position = {f["offset"]: i for i, f in enumerate(weights)}
    faulted = set()                                  # cells faulted per the latest status frame
    status_at = {}                                   # weight-frame index -> faulted set in force
    for f in frames:
        if f["type"] == 0x02:
            faulted = {c for c in range(4) if f["payload"][0] >> c & 1}
        else:
            status_at[position[f["offset"]]] = set(faulted)

    for g in gaps:
        g["suspect_cells"] = []
        g["history_note"] = ""
        after = position.get(g["offset_after"])
        before = position.get(g["offset_before"])
        if after is None or before is None:         # a status frame borders this gap
            g["history_note"] = "status frame borders gap; not checked"
            continue
        n = g["missing"] + 1                         # steps across the gap
        start = max(1, before - HISTORY_STEPS + 1)
        if before - start + 1 < MIN_HISTORY:
            g["history_note"] = "too little history before gap; not checked"
            continue
        a, b = raw_counts(weights[before]), raw_counts(weights[after])
        for c in range(4):
            if c in status_at[after]:
                continue                             # faulted cell: already untrusted (D7)
            steps = [raw_counts(weights[k])[c] - raw_counts(weights[k - 1])[c]
                     for k in range(start, before + 1)]
            mean, sigma = statistics.mean(steps), statistics.stdev(steps)
            if sigma == 0:
                continue
            z = (b[c] - a[c] - n * mean) / (sigma * math.sqrt(n))
            if abs(z) > SIGMA_LIMIT:
                g["suspect_cells"].append((c + 1, round(z, 1)))
    return gaps


def to_kg(frames, distrust=()):
    """D13: turn every weight frame into a total in kg.

    Keeps a 'current status' (faults + zero offsets) that each status frame replaces.
    Per cell:  kg = (raw - zero_offset) * SCALE_KG_PER_COUNT.  Faulted cells are left out
    of the total (D7) and listed in 'excluded_cells'.
    `distrust` is our own list of cells to leave out (1-based), on top of the module's
    flags (D17: a cell much noisier than the others when calm).
    Returns a list of dicts: t_s, total_kg, cell_kg, excluded_cells.
    """
    ours = {c - 1 for c in distrust}
    zeros = None
    faulted = set()
    rows = []
    for f in frames:
        if f["type"] == 0x02:
            p = f["payload"]
            faulted = {c for c in range(4) if p[0] >> c & 1} | ours
            zeros = [int.from_bytes(p[1 + 2 * c : 3 + 2 * c], "little", signed=True) for c in range(4)]
            continue
        if zeros is None:
            raise ValueError("weight frame before any status frame: no zero offsets known")
        raw = raw_counts(f)
        good = [c for c in range(4) if c not in faulted]
        cell_kg = [None if c in faulted else (raw[c] - zeros[c]) * SCALE_KG_PER_COUNT for c in range(4)]
        total = sum(cell_kg[c] for c in good)
        rows.append({"t_s": f["t_s"], "total_kg": total, "cell_kg": cell_kg,
                     "excluded_cells": [c + 1 for c in sorted(faulted)]})
    return rows


UNLOAD_SIGMA = 3          # D16: "falling" = faster than 3 sigma of what noise alone could do
UNLOAD_MIN_S = 4.0        # ...for at least 4 seconds straight
UNLOAD_MIN_SHARE = 0.5    # ...and the cart must lose at least half the weight it had when the fall began
RATE_WINDOW_S = 1.0       # rate measured over 1 s


def robust_noise(values):
    """D16: noise sigma of a series that may be filling or emptying.

    Take differences of differences: a steady fill or unload is a straight line, and a
    straight line's second difference is zero, so what's left is noise. Use the median
    absolute deviation so the few corners (start/end of fill/unload) don't skew it.
    For white noise, the second difference has sigma * sqrt(6), so divide that back out.
    """
    d2 = [values[i] - 2 * values[i - 1] + values[i - 2] for i in range(2, len(values))]
    if not d2:
        return 0.0
    med = statistics.median(d2)
    mad = statistics.median(abs(x - med) for x in d2)
    return 1.4826 * mad / math.sqrt(6)


def measure_noise(rows):
    """Noise sigma (kg) of the total and of each cell, using only runs of rows that are
    consecutive (no gap) and sum the same cells, so gaps and the 55 s step don't count."""
    runs, run = [], [rows[0]]
    for a, b in zip(rows, rows[1:]):
        if a["excluded_cells"] == b["excluded_cells"] and abs(b["t_s"] - a["t_s"] - 0.1) < 0.03:
            run.append(b)
        else:
            runs.append(run)
            run = [b]
    runs.append(run)

    def pooled(get):
        d2_sigmas = [(robust_noise([get(r) for r in run]), len(run)) for run in runs
                     if len(run) > 10 and all(get(r) is not None for r in run)]
        n = sum(k for _, k in d2_sigmas)
        return sum(s * k for s, k in d2_sigmas) / n if n else 0.0

    return {"total": pooled(lambda r: r["total_kg"]),
            "cells": [pooled(lambda r, c=c: r["cell_kg"][c]) for c in range(4)]}


def falling_now(past, row, noise):
    """Is the cart genuinely losing weight between `past` and `row` (about 1 s apart)?
    Total must fall faster than 3 sigma of rate noise, AND most healthy cells must fall
    too (a single sensor dying slowly would only move one cell)."""
    dt = row["t_s"] - past["t_s"]
    if past["excluded_cells"] != row["excluded_cells"] or dt <= 0:
        return False
    rate_sigma = noise["total"] * math.sqrt(2) / dt          # noise of (end - start) / dt
    if (row["total_kg"] - past["total_kg"]) / dt >= -UNLOAD_SIGMA * rate_sigma:
        return False
    healthy = [c for c in range(4) if row["cell_kg"][c] is not None]
    cells_falling = sum(
        1 for c in healthy
        if (row["cell_kg"][c] - past["cell_kg"][c]) / dt < -UNLOAD_SIGMA * noise["cells"][c] * math.sqrt(2) / dt)
    return cells_falling * 2 > len(healthy)                  # strict majority of healthy cells


def find_unload(rows, noise=None):
    """D16: find when the cart was unloaded. Returns (start_s, end_s, empty_kg) or None.
    end_s is None if the cart was still falling / not empty when the capture ended."""
    noise = noise or measure_noise(rows)
    empty_kg = UNLOAD_SIGMA * noise["total"]                 # 'empty' = within 3 sigma of zero
    i, j = 0, 0
    falling_since = None
    while i < len(rows):
        row = rows[i]
        while rows[j]["t_s"] < row["t_s"] - RATE_WINDOW_S:
            j += 1
        if falling_now(rows[j], row, noise):
            if falling_since is None:
                falling_since = i
            if row["t_s"] - rows[falling_since]["t_s"] >= UNLOAD_MIN_S:
                start_i = refine_start(rows, falling_since, noise)
                start_kg = rows[start_i]["total_kg"]
                end_i = next((k for k in range(i, len(rows)) if rows[k]["total_kg"] <= empty_kg), None)
                last_kg = rows[end_i if end_i is not None else -1]["total_kg"]
                if start_kg > 0 and (start_kg - last_kg) >= UNLOAD_MIN_SHARE * start_kg:
                    return (rows[start_i]["t_s"],
                            rows[end_i]["t_s"] if end_i is not None else None,
                            empty_kg)
                # fell for 4 s but lost too little: not an unload. Keep looking after it.
                falling_since = None
        else:
            falling_since = None
        i += 1
    return None


def refine_start(rows, i, noise):
    """The 1 s window confirms the fall a little late. Walk back frame by frame while each
    single step is still a clear fall; the unload starts at the last steady frame."""
    step_limit = UNLOAD_SIGMA * noise["total"] * math.sqrt(2)
    k = i
    while k > 0:
        a, b = rows[k - 1], rows[k]
        if a["excluded_cells"] != b["excluded_cells"] or b["total_kg"] - a["total_kg"] > -step_limit:
            break
        k -= 1
    return k


NOISY_CELL_RATIO = 3.0    # D17: a cell 3x noisier than the median of the others is distrusted


def find_noisy_cells(rows, noise=None):
    """D17: a cell the module says is healthy but which, with the fill/unload trend removed,
    wobbles more than NOISY_CELL_RATIO x the typical cell. Returns [(cell, its sigma, typical)]."""
    noise = noise or measure_noise(rows)
    sig = noise["cells"]
    noisy = []
    for c in range(4):
        others = [sig[k] for k in range(4) if k != c and sig[k] > 0]
        if sig[c] > 0 and others and sig[c] > NOISY_CELL_RATIO * statistics.median(others):
            noisy.append((c + 1, sig[c], statistics.median(others)))
    return noisy


def partial_ranges(rows):
    """Contiguous time ranges where some cells were left out of total_kg (D7/D8)."""
    ranges = []
    for row in rows:
        if not row["excluded_cells"]:
            continue
        if ranges and ranges[-1]["cells"] == row["excluded_cells"] and ranges[-1]["open"]:
            ranges[-1]["end"] = row["t_s"]
        else:
            ranges.append({"start": row["t_s"], "end": row["t_s"], "cells": row["excluded_cells"], "open": True})
    return ranges


def row_flags(rows, gaps):
    """D20: one short flag per CSV row, empty when the row needs no caveat.
    No commas inside a flag, so it always stays in one CSV cell."""
    after_gap = {round(g["t_after"], 3): g for g in gaps if g["missing"] > 0}
    flags = []
    for row in rows:
        tags = []
        if row["excluded_cells"]:
            cells = "+".join(str(c) for c in row["excluded_cells"])
            tags.append(f"partial: cell {cells} excluded (fault flag)")
        g = after_gap.get(round(row["t_s"], 3))
        if g:
            tags.append(f"after gap: {g['dropped']} dropped {g['corrupt']} corrupt")
        flags.append("; ".join(tags))
    return flags


def build_notes(rows, gaps, problems, scale, unload):
    """Every caveat a reader of the numbers needs, as plain sentences (D8: never silent)."""
    notes = []
    for r in partial_ranges(rows):
        cells = ", ".join(str(c) for c in r["cells"])
        notes.append(f"t_s {r['start']:.1f} to {r['end']:.1f}: total_kg is a PARTIAL sum. Cell(s) {cells} "
                     f"flagged faulted by the module's status frame, so excluded. Not an estimate; "
                     f"real weight is higher by whatever those cells carried.")
    notes.append(f"Scale factor {scale} kg/count, confirmed by the interviewer (the brief's worked "
                 f"example uses 0.25; the formula's 0.5 is correct).")
    for g in gaps:
        if g["dropped"] > 0:
            check = ("data across the gap shows no jump" if not g["suspect_cells"]
                     else "see the jump warning for this gap")
            notes.append(f"t_s {g['t_before']:.1f} to {g['t_after']:.1f}: {g['dropped']} frame(s) dropped, no rows "
                         f"for that time. Could have hidden a status frame; {check}.")
        if g["suspect_cells"]:
            notes.append(f"t_s {g['t_before']:.1f} to {g['t_after']:.1f}: jump > 3 sigma in cell(s) "
                         f"{g['suspect_cells']} across a gap. A status update may have been missed.")
        if not g["time_agrees"]:
            notes.append(f"t_s {g['t_before']:.1f} to {g['t_after']:.1f}: time and sequence disagree about this gap.")
    corrupt_gaps = [g for g in gaps if g["corrupt"] > 0]
    if corrupt_gaps:
        where = ", ".join(f"{g['t_before']:.1f}-{g['t_after']:.1f}" for g in corrupt_gaps)
        n = sum(g["corrupt"] for g in corrupt_gaps)
        notes.append(f"{n} corrupt frame(s) discarded, so no rows between t_s {where} "
                     f"(raw bytes in rejected_frames.log).")
    if unload and any(row["excluded_cells"] for row in rows if unload[0] <= row["t_s"] <= (unload[1] or 1e9)):
        notes.append("Unload times come from the weight TREND; kg values during the unload are partial sums.")
    return notes


if __name__ == "__main__":
    import os
    import sys
    path = sys.argv[1] if len(sys.argv) > 1 else "capture.bin"
    out_path = sys.argv[2] if len(sys.argv) > 2 else "weights.csv"
    with open(path, "rb") as f:
        data = f.read()

    frames, problems = parse_frames(data)
    wraps = add_elapsed_time(frames)
    relabelled = relabel_false_syncs(frames, problems)
    gaps = check_gaps_for_hidden_change(frames, find_gaps(frames, problems))
    rows = to_kg(frames)
    noisy = find_noisy_cells(rows)
    if noisy:                                  # D17: our own call, on top of the module's flags
        rows = to_kg(frames, distrust=[c for c, _, _ in noisy])
    noise = measure_noise(rows)
    unload = find_unload(rows, noise)
    notes = build_notes(rows, gaps, problems, SCALE_KG_PER_COUNT, unload)
    for c, sig, typ in noisy:
        notes.insert(0, f"Cell {c} excluded for the WHOLE capture by our own check: with the trend removed it "
                        f"wobbles {sig:.1f} kg vs {typ:.1f} kg typical (> {NOISY_CELL_RATIO:.0f}x). "
                        f"The module never flagged it; see DECISIONS D17.")

    # D8: two numeric columns, then the notes below the data, each line starting with '#'
    # so a CSV reader can skip them (e.g. pandas.read_csv(..., comment="#")).
    with open(out_path, "w") as out:
        # D20: third column, allowed by the interviewer, so every row says if it needs a caveat.
        out.write("t_s,total_kg,flag\n")
        for row, flag in zip(rows, row_flags(rows, gaps)):
            out.write(f"{row['t_s']:.1f},{row['total_kg']:.1f},{flag}\n")
        out.write("# NOTES\n")
        for n in notes:
            out.write(f"# {n.replace(',', ';')}\n")   # no commas: a note stays in one cell

    # D6: keep the actual rejected bytes so anyone can inspect what was thrown away.
    # The log goes in the same folder as the CSV, so one -v mount in Docker gets both.
    log_path = os.path.join(os.path.dirname(out_path), "rejected_frames.log")
    with open(log_path, "w") as log:
        log.write("offset\tkind\treason\traw_bytes_hex\n")
        for p in problems:
            log.write(f"{p['offset']}\t{p['kind']}\t{p['reason']}\t{p['raw'].hex(' ')}\n")

    weights = sum(1 for f in frames if f["type"] == 0x01)
    statuses = len(frames) - weights
    kinds = {k: sum(1 for p in problems if p["kind"] == k) for k in ("corrupt", "false_sync", "truncated")}
    dropped = sum(g["dropped"] for g in gaps if g["dropped"] > 0)

    print("=== Weigh bar stream summary ===")
    print(f"Frames decoded:   {len(frames)}  ({weights} weight, {statuses} status)")
    print(f"Corrupt:          {kinds['corrupt']}  (checksum or length failed; see rejected_frames.log)")
    if relabelled:
        print(f"                  of which {relabelled} first looked like false syncs but sit in a sequence gap (D18)")
    if kinds["false_sync"] or kinds["truncated"]:
        print(f"Also rejected:    {kinds['false_sync']} false sync(s), {kinds['truncated']} truncated at end of file")
    print(f"Dropped (est.):   {dropped}  (sequence gaps minus corrupt frames inside them; time agrees)")
    print(f"Time range:       {frames[0]['t_s']:.1f} s to {frames[-1]['t_s']:.1f} s  ({wraps} timestamp wrap)")
    if unload is None:
        print("Unloaded:         no unload found")
    elif unload[1] is None:
        print(f"Unloaded:         from {unload[0]:.1f} s, never reached empty before the capture ended")
    else:
        print(f"Unloaded:         {unload[0]:.1f} s to {unload[1]:.1f} s")
    print(f"Noise (measured): total sigma {noise['total']:.2f} kg; 'empty' means within {UNLOAD_SIGMA * noise['total']:.1f} kg of zero")
    print(f"CSV written:      {out_path}  ({len(rows)} rows); rejected bytes in {log_path}")
    print("Notes (also at the bottom of the CSV):")
    for n in notes:
        print(f"  - {n}")
