# DECISIONS.md

Running log, written while building — not after.
Note: the template box in the brief (page 5) was empty, so the headings below are our own,
based on what the brief says it looks at.

---

## 1. Decisions made

### D1 — Verify the base64 decode before trusting anything
- **What:** Decoded `capture.b64` with `base64 -d capture.b64 > capture.bin`, then checked
  the size with `wc -c capture.bin` → **14323 bytes**, matching the brief. First bytes
  `a5 5a 0d 02 00 cc` match the 48 bytes printed in the brief.
- **Why:** If the decode is wrong, every later number is wrong and nothing will tell us.
- **What went wrong on the way:** First size checks gave 19,352 (the base64 text itself)
  and 60,915 (a hex dump saved as text, not raw bytes). Lesson: check the size of the
  actual `.bin`, and make sure it holds raw bytes rather than a text rendering of them.

### D2 — Reject a frame early if the Length byte is impossible
- **What:** Length must be **12** (weight: 4 header bytes + 8 payload) or **13**
  (status: 4 + 9). Any other value means the frame is corrupt, even before we compute
  the checksum.
- **Why:** A damaged Length byte would make us read the wrong number of bytes and compute
  a checksum over garbage.
- **Rejected:** Trusting Length as-is and relying only on the checksum.

### D3 — After a bad frame, move forward ONE byte and search for `A5 5A` again
- **What:** When a frame fails (bad length, bad type, bad checksum, or truncated at end of
  file), we don't skip `Length` bytes ahead. We step forward by one byte and hunt for the
  next sync.
- **Why:** If the Length byte was the damaged part, jumping by it could skip straight over
  one or more good frames.
- **Rejected:** Skipping ahead by the (untrusted) Length value.
- **Known risk:** `A5 5A` can appear by chance inside a payload. The Length check (D2) and
  the checksum together make a false match very unlikely to survive.

### D4 — A frame cut off at the end of the file is discarded, but reported
- **What:** If the file ends partway through a frame, we don't decode it. It is listed in
  the output as "truncated at end of file".
- **Why:** Half a frame can't pass a checksum, and dropping it silently would hide it.

### D5 — A rejected sync only counts as a corrupt frame if the next frame lines up after it
- **What:** When a candidate frame fails, we check whether another `A5 5A` sits exactly
  16 or 17 bytes later (the two possible frame sizes), or the file ends there.
  - **Yes** → it was a real frame, damaged in transit. Count it as **corrupt** once, and
    jump to that next sync so we never look at the bytes inside it.
  - **No** → the `A5 5A` was probably just data. Report it as a **false sync** (not
    silent), don't count it as a frame, and step forward one byte (D3).
- **Why:** In this capture, the damaged frame at offset 7121 contains `A5 5A` inside a
  cell reading (offset 7131). The first version of the parser counted that one frame as
  two corrupt frames. With D5: 3 corrupt, 0 false syncs.
- **Known limit:** If a damaged frame is followed by a frame whose sync is *also* damaged,
  nothing lines up, and that frame is reported as a false sync instead of corrupt. The
  sequence-gap check (still to build) would then show it as a missing frame, so it is
  still surfaced, just labelled differently.
- **Known limit 2:** A frame that was *cut short* (bytes lost mid-frame, so the next sync
  arrives early) also fails the line-up test, so it is logged as a false sync rather
  than corrupt. Surfaced, but mislabelled. **Fixed by D18.**
- **Considered:** Using the sequence number to confirm. Rejected for this step because a
  damaged frame's sequence byte can itself be damaged; sync position doesn't depend on
  the frame's own contents.

### D6 — Keep the rejected bytes, not just a count
- **What:** Every rejection is written to `rejected_frames.log`: offset, kind (corrupt /
  false sync / truncated), reason, and the raw bytes in hex.
- **Why:** Anyone can check exactly what we threw away and why, instead of trusting a
  number. Cheap to do, and it makes "nothing silent" checkable.

### D7 — Faulted cell: report the partial sum of the good cells, flagged, never estimated
- **What:** When a status frame marks a cell as faulted, that cell's reading is left out
  of every weight frame until a status frame clears it. `total_kg` for those rows is the
  sum of the remaining good cells only, and the row is flagged as partial, naming the
  faulted cell and saying it comes from the module's own status flag.
- **In this capture:** cell 3 (fault bit 2) is flagged from about 55 s to the end of the
  capture and never clears. Only one cell ever faults.
- **Why:** The rest of the cart's weight is still measured; only one cell's share is
  unknown. A partial total is a real measurement with a known gap, not a guess.
- **Rejected:** Estimating cell 3 from its usual share of the total (scale the other three
  up). Too shaky: the fault covers the unload, which is exactly when grain shifts and the
  share changes. Also rejected: leaving `total_kg` blank, which throws away three good
  cells of real data.
- **Consequence:** Partial totals read low by whatever cell 3 is carrying, so unload
  detection after ~55 s must look at the *trend* of the partial total, not its absolute
  value.
- **CSV format:** see D8, superseded by D20.

### D8 — (SUPERSEDED by D20) Keep the CSV at two columns; explain partial rows in a summary note
- **What:** `t_s,total_kg` only, all numbers. Below the last data row, a note says which
  time range holds partial sums and why (cell 3 faulted per the module's status flag, so
  those totals exclude cell 3). The same note is printed in the stdout summary.
- **Why:** The brief specifies two columns; a reader or script expecting exactly that
  shouldn't break.
- **Rejected:** A third `flag` column on every row. Also rejected: writing "partial" into
  the `total_kg` cell itself, because the column would stop being pure numbers.
- **Format chosen:** the notes go under a `# NOTES` line, each line starting with `#`, so
  a CSV reader can skip them (e.g. pandas `comment="#"`).
- **Risks we accept:** A single row read on its own doesn't say it's partial; you need the
  note. A note at the bottom is easy to miss in a long file, and a CSV reader expecting
  only numbers will need to skip the note rows.

### D9 — Scale factor: 0.5, asked the interviewer, confirmed (RESOLVED)
- **What:** `SCALE_KG_PER_COUNT = 0.5`, defined once at the top of `decoder.py`. Emailed
  the interviewer (question #1) asking which value is correct; if the answer is 0.25,
  only that line changes.
- **Why 0.5:** It is what the written formula says. The worked example disagrees (its
  results only work with 0.25), so one of them is a typo; nothing in the capture can tell
  us which, because there is no known reference weight.
- **Consequence:** With 0.5, the worked example comes out at 2.0 kg, not the brief's
  1.0 kg. Any test against the worked example must account for this.
- **Status: resolved.** Carl (interviewer) confirmed **0.5**. The worked example in the
  brief is the one that's off.
- **Our reasons, as logged before the answer:** 0.5 is what the written formula says;
  the worked example was the only evidence for 0.25; the data couldn't decide (peak of
  ~16 t at 0.5 or ~8 t at 0.25, both believable for a grain cart). So we went with the
  formula, kept it as one constant so a wrong guess would be a one-line fix, and asked.
- **Tests:** the kg test still uses 0.25 *inside the test only*, because that's the
  only scale at which the brief's worked numbers (8, −3, 1, −5 → 1.0 kg) can be checked
  exactly. It tests the maths (offsets, faults, summing), not the scale.

### D10 — Undo the 16-bit timestamp wrap with our own running count
- **What:** Walk the good frames in order. Whenever a timestamp is *smaller* than the one
  before, count one wrap and add 65,536 ms to every timestamp from there on. `t_s` is
  measured from the first good frame.
- **Why:** The module's timestamp is a 16-bit field, so it can only reach 65,535 ms
  (~65.5 s) before restarting at 0. The capture starts at 29,900 ms, so it wraps once.
  Python integers have no such limit, so our running count never wraps.
- **Result:** 1 wrap, found between 35.6 s and 35.7 s. The time range comes out at
  0.0 s to 90.0 s, matching the brief's "90 seconds". Frames are normally 0.1 s apart.
- **Known limit 1:** If the line went dead for more than ~65.5 s, the clock could wrap
  unseen, and the gap would look much shorter than it really was. The sequence number
  can't catch it either (it wraps every 256 frames, ~25 s). Not possible in this capture.
- **Known limit 2:** A module reboot would also make the timestamp jump backwards and
  would be mistaken for a wrap. Nothing in this capture suggests a reboot.

### D11 — Count drops by sequence, cross-check with time, use file offsets to separate corrupt from dropped
- **What:** For every pair of consecutive good frames:
  - **Missing** = sequence step − 1, with the step taken modulo 256 (so 255 → 0 is normal).
  - **Corrupt** = how many logged corrupt frames sit in the file *between* the two good
    frames (by offset, not by their damaged sequence byte).
  - **Dropped** = missing − corrupt.
  - **Time check:** the time step should be about (missing × 0.1 s) + one normal step.
    If it isn't (tolerance 0.03 s), the spot is flagged as a disagreement, with both
    sequence numbers, both times and both file offsets, so anyone can go and look.
- **Why sequence first:** it exists to count frames, so a step of 3 means exactly 2
  missing. Time is the independent witness: it can jitter, and status frames don't sit on
  the 0.1 s grid.
- **Result:** 5 gaps. 3 gaps of one frame each, and each has exactly one corrupt frame
  inside it (so all 3 corrupt frames are accounted for, which also backs up D5). 2 real
  drops: 3 frames at 20.0–20.4 s and 5 frames at 70.0–70.6 s. **8 dropped in total.**
  0 disagreements between time and sequence.
- **Output wording:** "Dropped (est.)", because a drop is inferred from what is missing,
  not measured.
- **Known limits:** Frames lost before the first good frame or after the last can't be
  seen. A gap of 256+ frames (~25 s) would hide whole sequence wraps; time would catch
  that one, and it doesn't happen here.

### D12 — Check every gap for a hidden change (a status frame we might have lost), 3 sigma
- **Problem:** A dropped or corrupt frame leaves no type, so any gap *could* have been a
  status frame (a new fault or new zero offsets). The module sends status at irregular
  times (0, 55, 85 s here), so we can't predict when one is due.
- **What:** For each gap and each healthy cell, take the 20 frame-to-frame steps just
  before the gap. Their **mean** is the local trend (filling, emptying or flat) and their
  **standard deviation** is sigma. Across a gap of n steps we expect `n × mean`, give or
  take `3 × sigma × √n`. A bigger jump flags the gap: "status may have been missed".
  Faulted cells are skipped (already untrusted, D7).
- **Example:** At the 20.0–20.4 s gap (n = 4), cell 1 was rising ~30 counts per step, so
  we expect +119 ± 22. It actually rose +120 → normal.
- **Why 3 sigma, not 2:** Fewer false alarms. 2 sigma would flag about 1 normal gap in 20
  by chance; 3 sigma about 1 in 370. The cost: a small hidden change could slip under it.
- **Why local, not whole-capture:** The cart fills then empties, so the average step
  changes sign. A whole-capture average would make every unload gap look wrong.
- **Rejected:** Tracking min/max of each cell. During filling every reading sets a new
  max, so almost everything would be flagged. Also rejected: a fixed "biggest normal step"
  limit (first idea), in favour of a statistical one.
- **Result on this capture:** 0 of 5 gaps flagged (largest |z| = 1.7). Checked the check:
  adding +500 counts to cell 1 right after the 20 s gap gives z ≈ 70 and it is flagged.
- **Known limits:** √n assumes steps are independent, which load cell noise isn't
  exactly; it makes the band a little wider (more forgiving), not narrower. A change
  smaller than ~3 sigma (e.g. the 2–3 count re-zero at 55 s) can't be seen this way, but
  it's also only 1–1.5 kg per cell.

### D13 — Kilograms: one "current status" that each status frame replaces
- **What:** Walk the frames in order. A status frame replaces the current fault set and
  zero offsets. Each weight frame uses whatever status is current:
  `kg per cell = (raw − zero_offset) × SCALE_KG_PER_COUNT`, summed over non-faulted cells.
  So frames after 55 s use the re-zeroed offsets (1203, 978, 1410, 1108) and leave out
  cell 3.
- **Guard:** A weight frame before any status frame would have no zero offsets. The code
  stops with an error instead of guessing. (Doesn't happen here: the first frame is a
  status frame.)
- **Tare bit:** Bit 4 is never set in any of the 3 status frames, so the open question
  about what tare means doesn't affect this capture. Noted, not emailed.
- **Result (at 0.5):** empty (~0 kg) until ~10 s, fills to ~16,000 kg by ~40 s, holds,
  then at 55 s drops to ~11,680 kg. That drop is not grain leaving: it's cell 3 (about
  4,320 kg, ~27%) being removed from the total when it faults. Falls again ~65–80 s
  (the unload), ends near 0 kg.
- **Scale sanity check:** Peak is ~16 t at 0.5 or ~8 t at 0.25. Both are believable for a
  grain cart, so the data can't settle D9; the email stands.

### D14 — (SUPERSEDED by D16) Unload = falling faster than 100 kg/s for 4 s; ends within 6 kg of zero
- **Rule:** Measure the rate of change of `total_kg` over the last 1 s (smooths frame
  noise). Unloading starts once the rate stays below −100 kg/s for 4 s straight. It ends
  at the first frame where the total is ≤ 6 kg.
- **Why these numbers:** The real unload falls ~780 kg/s, and an empty cart wobbles by only
  a few kg, so 100 kg/s is far from both. 4 s (picked between 3 and 5) rules out short
  dips.
- **Why 6 kg (from the data, 3 sigma):** Empty cart, first 10 s: mean ≈ 0 kg,
  sigma ≈ 2.0 kg, range −4.5 to +5.5. 3 sigma = 6 kg. Empty after the unload (3 cells):
  sigma ≈ 1.7 kg, range −3.5 to +4.0, so it sits under 6 kg too.
- **Changed from 10 kg:** first picked 10 kg by feel; measuring showed that is ~5 sigma,
  looser than it needs to be. Moved to 3 sigma to match D12. Unload end is unchanged
  (80.1 s reads 2 kg). Trade-off: a lower line could end the unload a frame or two later
  if the empty reading drifts, but never earlier.
- **Trap avoided:** At 55 s the total drops 4,320 kg in one frame because cell 3 leaves the
  sum (D7), not because grain left. The rate is only measured between frames that sum the
  same cells, so that step is never counted as unloading.
- **Result:** **Unload 65.1 s to 80.1 s** (holds at ~11,680 kg partial until 65.1 s, ~2 kg
  by 80.1 s). The 5-frame drop at 70.0–70.6 s falls inside it and doesn't break it.
- **Caveat:** The whole unload happens while cell 3 is faulted, so the kg values during it
  are partial sums. The *timing* is still trustworthy because it comes from the trend.
- **Rejected:** "Any big single drop" (would fire at 55 s); "1,000 kg per 20 s" (first
  idea; far too gentle compared with the real ~780 kg/s, would also trigger on slow drift).

### D15 — Output: CSV + summary + notes, every caveat written down twice
- **CSV (`weights.csv`):** one row per good weight frame, `t_s` to 1 decimal, `total_kg` to
  1 decimal. Status frames don't get rows (they carry no weight). `t_s` counts from the
  first frame in the file, which is a status frame, so the first row is 0.1 s.
- **No rows invented:** where frames were dropped or corrupt there are simply no rows
  (e.g. nothing between 20.0 and 20.4 s). We don't fill gaps in, so no number in the CSV
  is an estimate.
- **Notes**, generated from the data (not typed by hand), at the bottom of the CSV *and*
  in the printed summary: partial-sum range and why, the provisional scale factor, each
  dropped run, the corrupt-frame times, and that unload kg values are partial.
- **Summary (stdout):** frames decoded, corrupt, dropped (est.), time range, unload range,
  then the notes. On this capture: 892 decoded, 3 corrupt, 8 dropped, unload 65.1–80.1 s.

### D16 — Unload thresholds come from measured noise, not from numbers tuned to this file
- **Problem (found playing devil's advocate):** D14's 100 kg/s and 6 kg fit this capture
  nicely, but they were picked by looking at it. A slower unload (e.g. 50 kg/s) would
  never be detected. Checked: the D14 code returns *no unload* on a made-up 50 kg/s
  unload.
- **Step 1, measure the noise without knowing where the unload is:** take the difference
  of differences of the weight. A steady fill or unload is a straight line, and a straight
  line's second difference is zero, so what's left is noise. Median absolute deviation
  keeps the few corners from skewing it. Measured only on gap-free runs that sum the same
  cells. **Result: total sigma = 2.00 kg**, matching the 2.0 kg measured by hand on the
  empty first 10 s, which backs the method up. Same thing done per cell.
- **Step 2, the rules, all in sigmas:**
  1. *Falling:* over 1 s, the total drops faster than 3 sigma of what noise alone could do.
  2. *Most healthy cells agree:* a strict majority of the healthy cells must each be
     falling past their own 3 sigma. Example: cells 1, 2, 4 all falling = unload; only
     cell 1 falling while 2 and 4 hold = a sick sensor, not an unload.
  3. *Sustained:* rules 1 and 2 hold for at least 4 s straight.
  4. *Big enough:* the cart loses at least half the weight it had when the fall began.
     Example: 16 t cart must lose 8 t; a 4 t cart only 2 t. Stops a sag or settling load
     from counting.
  5. *Empty:* within 3 sigma of zero (6.0 kg here, now computed, not typed in).
- **Result on this capture:** unchanged, **65.1 s to 80.1 s**.
- **Stress tests on made-up data (noise 1 kg per cell):**
  - slow unload, 50 kg/s over 80 s → found (20.4–99.9 s); D14 found nothing
  - one cell drifting to zero over 10 s, others flat → correctly *not* an unload
  - 10% sag, then hold → correctly *not* an unload
  - unload that stops with 40% still in the cart → found, reported as "never reached empty"
- **Known limits:** On a very slow unload the start is reported a little late (20.4 s vs a
  true 20.0 s), because single-frame steps are smaller than the noise and can't be walked
  back. Only the first unload in a capture is reported. If noise isn't roughly white, the
  √6 and √2 factors are approximate.
- **Checked in all three states (noise = trend-removed sigma, kg):**

  | Stretch | Cell 1 | Cell 2 | Cell 3 | Cell 4 | Total | Rate |
  |---|---|---|---|---|---|---|
  | Still, empty 0–10 s | 1.2 | 0.9 | 0.9 | 0.9 | 1.5 | −0.4 kg/s |
  | Filling 10.5–40 s | 0.9 | 0.9 | 0.9 | 0.9 | 2.1 | +533 kg/s |
  | Still, full 41–55 s | 1.2 | 0.9 | 1.2 | 0.9 | 2.4 | 0.0 kg/s |
  | Still, full 55–65 s (cell 3 out) | 0.9 | 0.9 | – | 0.9 | 1.5 | +0.1 kg/s |
  | Unloading 65–80 s | 1.2 | 0.6 | – | 0.9 | 1.8 | −779 kg/s |
  | Still, empty 80–90 s | 1.2 | 0.9 | – | 1.2 | 2.1 | +0.1 kg/s |

  Noise is about the same whether still, filling or unloading. The "falling" line is
  3 × 2.0 × √2 ≈ 8.5 kg/s: still stretches sit far inside it, the unload is ~90× past it,
  and filling goes the other way.
- **Considered:** min/max or fixed kg/s thresholds (tuned to one file); a fraction of the
  *peak* for rule 4 (rejected: the peak here includes cell 3, which drops out at 55 s, so
  the weight at the start of the fall is the fairer reference).

### D17 — A cell is only distrusted for noise if it wobbles when the trend is removed
- **Question:** Before its fault, cell 3's frame-to-frame steps were ~3× bigger than the
  other cells' (25 counts vs 7). Was it failing early, so its readings before 55 s are bad?
- **Rule (Martins):** If a cell is calm when the cart's weight isn't changing, trust it.
  If it isn't calm, discard it.
- **How "calm" is measured:** the same trend-cancelling noise measure as D16 (difference
  of differences), so a cell that is simply carrying more of the incoming grain doesn't
  look noisy. A healthy cell more than 3× noisier than the median of the other cells is
  left out of `total_kg` for the whole capture, and a note says so.
- **Finding:** With the trend removed, cell 3's noise is ~0.9 kg, the same as the others,
  in every stretch (empty 0–10 s, filling 12–38 s, full 42–55 s). Its big steps were
  trend: it was **filling faster**, probably because grain lands nearer that corner.
  → **Cell 3 is trusted before 55 s. Nothing is discarded on this capture.**
- **Checked the check:** made-up data with one cell 6× noisier is caught (6.6 kg vs
  1.0 kg typical).
- **Why 3× and whole-capture:** matches our other 3-sigma-style choices. Per-stretch
  checking was considered, but nothing here needs it.
- **Effect on the result if a cell were cut:** its share leaves `total_kg` from the start,
  like D7. Only the module's own flags, or this check, ever remove a cell.

### D18 — A "false sync" sitting in a sequence gap is relabelled corrupt
- **Problem:** D5's two limits (a frame cut short, or two damaged frames in a row) could
  file a real-but-broken frame as a "false sync". Its sequence number then looks unused,
  so the summary would count it as **dropped** instead of **corrupt**. Example: frames
  7, 8, 9, with 8 cut short after 8 bytes → reported 1 dropped, 0 corrupt. Wrong.
- **Fix:** For each sequence gap, if false syncs sit in the file between the two good
  frames, relabel them corrupt, up to the number of frames missing in that gap (minus any
  corrupt frames already there). The log line says it was relabelled.
- **Why it's safe:** It only moves frames from "dropped" to "corrupt" inside a gap the
  sequence already proves; it never creates or hides a frame, and weights don't change.
- **Tested:** the 7/8(cut short)/9 stream now gives 1 corrupt, 0 dropped; the same stream
  with 8 missing entirely still gives 0 corrupt, 1 dropped.
- **On this capture:** no change (0 false syncs), still 3 corrupt, 8 dropped.

### D19 — Docker: one command, output stays in the container unless asked for
- **What:** `python:3.12-slim` image with `decoder.py`, the tests and `capture.bin` copied
  in. `docker run --rm weighbar` decodes the bundled capture and prints the summary.
- **Output:** By default the CSV and log stay inside the container (and go when it exits);
  nothing is written to the reviewer's machine unasked. The README gives the
  `-v "$(pwd)":/out` command for anyone who wants the files. To make that one mount
  enough, `rejected_frames.log` is now written next to the CSV, not into the current folder.
- **Why no pip install:** standard library only, so the image has nothing to fetch beyond
  Python itself, and the no-Docker route needs only Python 3.8+.
- **Verified:** every non-Docker command in the README. The image itself could not be
  built in the AI's sandbox (no access to Docker Hub), so it was built and run on my own
  laptop before submitting.

### D20 — Add a third `flag` column (interviewer allowed it); keep the notes too
- **Question #2 to the interviewer:** may the CSV have a third column to flag rows that
  need a caveat? **Answer: yes**, as long as the reasons are logged here.
- **What:** `t_s,total_kg,flag`. `flag` is empty for a normal row. Otherwise:
  - `partial: cell 3 excluded (fault flag)` on every row where a cell is left out (D7)
  - `after gap: N dropped M corrupt` on the first row after missing frames (D11, D18)
  - both, separated by `; `, when both apply (e.g. 70.6 s)
  No commas inside a flag, so it always stays in one cell (tested).
- **Why we wanted it (the reason behind D8's risk):** with only two columns, a single
  row like `70.0,7862.5` doesn't tell you it's a partial sum; you had to find a note at
  the bottom of an ~890-row file. Example: the total falls 4,320 kg between 55.0 and
  55.1 s; with the flag, the 55.1 row itself says cell 3 was dropped, so nobody reads
  it as grain leaving the cart.
- **Why we didn't do it straight away (D8):** the brief asks for two columns, and a
  checker expecting exactly two could break. Asking first was cheaper than guessing.
- **Kept from D8:** the `# NOTES` block under the data and in the printed summary, for
  things that aren't about one row (scale factor, corrupt-frame list, unload caveat).
- **Rejected:** writing "partial" into the `total_kg` cell itself (column stops being
  numbers); a separate notes file (easy to miss).
- **Checked:** 889 data rows, all 3 fields; tests 14/14 pass.

---

## 2. Things in the brief or data that confused us

- **Scale factor conflict:** The formula says `weight_kg = (raw - zero) * 0.5`, but every
  line of the worked example uses `* 0.25`, and its results (8.0, -3.0, 1.0, -5.0, total
  1.0 kg) only work with 0.25. → *Emailed as question #1. Confirmed 0.5 (D9).*
- **Tare bit (status bit 4):** The spec says it means "tare is active" but never says how
  it changes the math. Never set in this capture (D13), so not worth an email.
- **Empty template:** The DECISIONS.md template in the PDF is blank.
- **Cell 3 pinned at 32767:** From 55 s on, cell 3 reads 32767 on every frame, the
  largest value a signed 16-bit number can hold. The sensor is saturated, which matches
  the status fault flag.
- **Cell 3 "noisier" before its fault: turned out to be false (see D17).** Its raw steps
  were bigger (typical 25 counts vs 7) because it was *filling faster*, not wobbling more.

---

## 3. Open questions (to decide as we build)


---

## 4. Tests (and why these ones)

Run: `python -m unittest -v test_decoder.py` (plain Python, nothing to install). Each
test builds its frames byte by byte from the spec, so it doesn't depend on the capture.

1. **Resync after corruption** (`TestResync`): a damaged frame with a fake `A5 5A` inside
   counts as one corrupt frame, not two; a cut-short frame counts as corrupt, not dropped.
   *Why:* this is the bug we actually hit (D5), and the limit we fixed later (D18).
2. **Dropped vs corrupt and the wrap** (`TestDropCounting`): a true drop; 254 → 1 is 2
   dropped; 255 → 0 is no gap; time vs sequence disagreement is flagged.
   *Why:* the easiest place to double count or get modulo arithmetic wrong (D11).
3. **kg conversion with status switching** (`TestKg`): the brief's worked example gives
   8, −3, 1, −5 → 1.0 kg; after a new status frame the new offsets are used and the
   faulted cell is left out; a weight frame before any status frame is an error; the
   `flag` column marks partial rows and rows after a gap, with no commas (D20).
   *Why:* every CSV number comes from this. Pinned at 0.25 inside the test so the worked
   example can be checked exactly while the scale factor is still open (D9).
4. **End to end on capture.bin** (`TestRealCapture`, skipped if the file isn't there):
   892 / 3 corrupt / 8 dropped, 0.0–90.0 s, unload 65.1–80.1 s, cell 3 out from 55 s.
   *Why:* locks in the numbers checked by hand so a later change can't move them silently.

**Would test next:** the 3-sigma gap check (D12) with an injected jump, the unload
detector on the made-up slow / sagging / drifting-cell carts (D16), and the noisy-cell
check (D17). All were checked by hand during the build but aren't in the test file yet.

## 5. AI use

- Using Claude (Anthropic) as a pair: it asks guiding questions, I make the calls, and it
  writes code that I review and must be able to explain line by line.
- **Where it got something wrong / needed correcting:**
  - The first parser version counted every rejected sync as a corrupt frame, so one
    damaged frame with a fake `A5 5A` inside it was counted twice. Caught by running it on
    the real capture and looking at offsets that were closer together than one frame
    length. Fixed by D5.
  - For the time check, it assumed every status frame sits halfway (0.05 s) between
    weight frames, based on the later ones. The first status frame actually sits a full
    0.1 s before the first weight frame, so the check raised a false disagreement at
    0.0 s. Fixed by accepting either spacing for status frames (the spec doesn't say).
  - The first unload detector reported the start as 64.3 s, using the start of the 1 s
    averaging window. The weight is actually flat until 65.1 s; the window just reached
    back before the fall. Caught by printing the raw kg around the start. Fixed by walking
    back frame by frame to the last steady frame.
  - It told us cell 3 looked "3× noisier" before its fault and might have been failing
    early, from raw step sizes that still included the fill trend. Once the trend was
    removed (D17), cell 3 was exactly as calm as the others; it was just filling faster.
    The earlier claim was written into this log and has been corrected.
