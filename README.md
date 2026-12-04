# Weigh bar stream decoder

Reads `capture.bin` (raw serial frames from a grain cart's load cell module), writes
`weights.csv` (`t_s,total_kg,flag`), and prints a summary: frames decoded, corrupt, dropped,
and when the cart was unloaded. Every caveat is printed and also written at the bottom
of the CSV. Why things are done the way they are is in **DECISIONS.md**.

## Run with Docker (nothing else to install)

```
docker build -t weighbar .
docker run --rm weighbar
```

That decodes the bundled capture and prints the summary. The CSV is written inside the
container and is thrown away when it exits. **To get the CSV and log in your current
folder**, ask for them:

```
docker run --rm -v "$(pwd)":/out weighbar capture.bin /out/weights.csv
```

Decode a different capture from your current folder:

```
docker run --rm -v "$(pwd)":/data weighbar /data/other_capture.bin /data/weights.csv
```

Run the tests:

```
docker run --rm --entrypoint python weighbar -m unittest -v test_decoder.py
```

## Run without Docker

Python 3.8 or newer, standard library only (tested on 3.12 and 3.13).

```
python decoder.py capture.bin            # writes weights.csv and rejected_frames.log here
python decoder.py capture.bin out.csv    # choose the CSV path; the log goes next to it
python -m unittest -v test_decoder.py
```

## Outputs

| File | What's in it |
|---|---|
| `weights.csv` | `t_s,total_kg,flag`, one row per good weight frame. `flag` is empty unless the row needs a caveat (e.g. `partial: cell 3 excluded (fault flag)`, `after gap: 3 dropped 0 corrupt`). Then `# NOTES` lines (skip with e.g. pandas `comment="#"`) |
| `rejected_frames.log` | every rejected frame: file offset, kind, reason, raw bytes in hex |
| stdout | the summary below |

## Result on the supplied capture

```
Frames decoded:   892  (889 weight, 3 status)
Corrupt:          3
Dropped (est.):   8
Time range:       0.0 s to 90.0 s  (1 timestamp wrap)
Unloaded:         65.1 s to 80.1 s
```

Things to know before reading the numbers:

- **From 55.1 s, `total_kg` is a partial sum**, and every one of those rows says so in the
  `flag` column. The module flagged cell 3 as faulted (it reads 32767 from then on), so
  it's left out. The ~4,300 kg step at 55 s is cell 3
  leaving the sum, not grain leaving the cart. No values are estimated.
- **Scale factor 0.5 kg/count, confirmed by the interviewer.** The brief's worked example
  uses 0.25; the formula's 0.5 is the correct one.
- **No rows are invented for missing frames.** Gaps in `t_s` are where frames were
  dropped or corrupt; the first row after each gap is flagged, and the notes list each one.

## Files

| File | Purpose |
|---|---|
| `decoder.py` | parser, drop counting, kg conversion, unload detection, CSV + summary |
| `test_decoder.py` | tests aimed at the riskiest parts (why: DECISIONS.md section 4) |
| `DECISIONS.md` | every decision, what was rejected, what confused us, AI use |
| `capture.bin` | the supplied capture (14,323 bytes) |
| `Dockerfile` | one-command run |
