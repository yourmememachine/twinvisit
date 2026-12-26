# Consent word check: what was measured

Synthetic English speakers (Piper libritts_r), Whisper small int8 run
through sherpa-onnx (the server uses faster-whisper), phrase followed
by a sentence, one third clean, one third 10 dB noise, one third
24 kb/s AAC. The matcher was tuned on a first set of 150 and checked on
a second set (`consent-heldout.tsv`).

| matcher | honest rejected (held out) | impostor accepted |
|---|---|---|
| v69, words in order | 17/90 (19%) | 0/60 |
| v71, anchored on the number | 9/90 (10%) | 0/60 |

An impostor line that happens to carry the right number passes the v71
words about 5% of the time (text simulation). The number is one of 90.
This checks words, never identity. Real voices and accents are
unmeasured. Keep `record` until `scripts/consent_eval.py` says ready.
